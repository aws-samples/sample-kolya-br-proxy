"""
Gemini native API compatible endpoints.

Proxies requests from the Gemini SDK (google-generativeai) to the real
Google Gemini API.  Request and response bodies are passed through
verbatim — only authentication is swapped (proxy token → real API key).
"""

import json
import logging
import re
import time
import uuid
from decimal import Decimal
from typing import Any, AsyncGenerator, Dict, cast

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_current_token_from_gemini_key,
    get_current_token_from_gemini_key_streaming,
)
from app.core.database import get_db, session_scope
from app.models.model import Model
from app.models.token import APIToken
from app.models.usage import UsageRecord
from app.services.background_tasks import BackgroundTaskManager
from app.services.cache_scope import scope_gemini_cache
from app.services.gemini_client import (
    build_gemini_url_and_headers,
    gemini_output_tokens,
    is_gemini_configured,
)
from app.services.pricing import ModelPricing


_PROJECT_RE = re.compile(r"projects/[^/\s\"']+")
_SERVICE_ACCOUNT_RE = re.compile(r"[\w.+-]+@[\w-]+\.iam\.gserviceaccount\.com")
_PROJECT_WORD_RE = re.compile(r"\b(project)\s+[\w-]+", re.IGNORECASE)


def sanitize_gemini_error(raw: bytes | str, status_code: int) -> dict:
    """Upstream error in Google's shape, minus our provider identifiers.

    Callers keep ``code`` and ``status`` (SDKs branch on them) and a message
    with project IDs and service accounts redacted. ``details`` is dropped:
    it carries quota metadata such as ``consumer: projects/<number>``.
    """
    text = raw.decode(errors="replace") if isinstance(raw, bytes) else raw
    try:
        err = json.loads(text).get("error", {})
    except (ValueError, AttributeError):
        err = {}
    if not isinstance(err, dict):
        err = {}
    message = str(err.get("message") or "Upstream Gemini API error")
    message = _SERVICE_ACCOUNT_RE.sub("<service-account>", message)
    message = _PROJECT_RE.sub("projects/<redacted>", message)
    message = _PROJECT_WORD_RE.sub(r"\1 <redacted>", message)
    return {
        "error": {
            "code": err.get("code", status_code),
            "status": err.get("status", "UNKNOWN"),
            "message": message,
        }
    }


def _scoped_body(raw_body: bytes, scope: str) -> bytes:
    """The request body with the key's cache-scope marker, or as sent.

    Gemini's implicit cache is per Google project, shared by every key; the
    marker keeps one key's cached prefixes (and the cached-token counts that
    reveal them) away from the others. A body that isn't a JSON object goes
    through unchanged and Google reports the error.
    """
    try:
        body = json.loads(raw_body)
    except ValueError:
        return raw_body
    if not isinstance(body, dict):
        return raw_body
    scope_gemini_cache(body, scope)
    return json.dumps(body).encode()


router = APIRouter()
logger = logging.getLogger(__name__)
background_tasks = BackgroundTaskManager()


# ---------------------------------------------------------------------------
# Helper: extract model name from path param
# ---------------------------------------------------------------------------


def _normalize_model(model_path: str) -> str:
    """Extract clean model name from the path parameter.

    The Gemini SDK sends paths like ``gemini-2.5-flash`` or
    ``models/gemini-2.5-flash``.  We always strip the ``models/`` prefix
    so it matches the ``model_name`` stored in the DB.
    """
    return model_path.removeprefix("models/")


# ---------------------------------------------------------------------------
# Helper: validate token access (quota + model permission)
# ---------------------------------------------------------------------------


async def _validate_access(
    token: APIToken,
    model_name: str,
    db: AsyncSession,
) -> None:
    """Check quota and model permission.  Raises HTTPException on failure."""
    from app.services.quota import enforce_quota

    await enforce_quota(token, db)

    # Model permission check
    result = await db.execute(
        select(Model).where(
            Model.token_id == token.id,
            Model.is_active,
            ~Model.is_deleted,
        )
    )
    token_models = result.scalars().all()
    allowed = [m.model_name for m in token_models]

    if not allowed:
        raise HTTPException(
            status_code=403, detail="Token does not have access to any models"
        )

    if model_name not in allowed:
        raise HTTPException(
            status_code=403,
            detail=f"Token does not have access to model: {model_name}. Allowed models: {allowed}",
        )


# ---------------------------------------------------------------------------
# Helper: record usage (background)
# ---------------------------------------------------------------------------


async def _record_usage(
    token: APIToken,
    model: str,
    request_id: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
):
    """Record usage to DB (runs as background task)."""
    from app.core.database import get_db as _get_db

    non_cached_prompt = max(0, prompt_tokens - cached_tokens)
    token_row = cast(Any, token)

    async for db in _get_db():
        try:
            # Missing pricing → record tokens with cost_usd=0 + note instead of
            # dropping the usage, so it stays auditable and back-fillable.
            note = None
            pricing_service = ModelPricing(db=db)
            try:
                cost_usd = await pricing_service.calculate_cost(
                    model=model,
                    prompt_tokens=non_cached_prompt,
                    completion_tokens=completion_tokens,
                    cache_read_input_tokens=cached_tokens,
                )
            except ValueError as e:
                cost_usd = Decimal("0.0000")
                note = "pricing_missing"
                logger.error(
                    f"Pricing not available for model {model}, "
                    f"recording usage with cost_usd=0: {e}"
                )

            usage_record = UsageRecord(
                user_id=token_row.user_id,
                token_id=token_row.id,
                model=model,
                prompt_tokens=non_cached_prompt,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
                cache_read_input_tokens=cached_tokens,
                cost_usd=cost_usd,
                request_id=request_id,
                note=note,
            )
            db.add(usage_record)
            await db.commit()

            try:
                from app.services.alert import check_alerts_for_usage

                await check_alerts_for_usage(
                    token_id=token_row.id, user_id=token_row.user_id, db=db
                )
            except Exception:
                logger.warning("Alert check failed", exc_info=True)

            logger.info(
                "Gemini usage recorded",
                extra={"request_id": request_id, "cost_usd": round(cost_usd, 6)},
            )
        except Exception as e:
            logger.error(f"Failed to record Gemini usage: {e}", exc_info=True)
            await db.rollback()
        finally:
            await db.close()
        break


# ---------------------------------------------------------------------------
# POST /v1beta/models/{model}:generateContent
# ---------------------------------------------------------------------------


@router.api_route(
    "/models/{model_path:path}:generateContent",
    methods=["POST"],
)
async def generate_content(
    model_path: str,
    request: Request,
    token: APIToken = Depends(get_current_token_from_gemini_key),
    db: AsyncSession = Depends(get_db),
):
    """
    Non-streaming Gemini generateContent proxy.

    Authenticates using the proxy token, then forwards the raw request body
    to the real Google Gemini API and returns the response as-is.
    """
    if not is_gemini_configured():
        raise HTTPException(status_code=503, detail="Gemini API is not configured")

    model_name = _normalize_model(model_path)
    request_id = f"gemini-{uuid.uuid4().hex[:16]}"
    start_time = time.time()

    logger.info(
        f"Gemini generateContent: model={model_name}, "
        f"request_id={request_id}, token_id={token.id}"
    )

    await _validate_access(token, model_name, db)

    # Read raw body and forward (scoped to the key's cache partition)
    raw_body = _scoped_body(await request.body(), str(token.id))
    url, extra_headers = await build_gemini_url_and_headers(
        model_name, "generateContent"
    )

    try:
        headers = {"Content-Type": "application/json", **extra_headers}
        async with httpx.AsyncClient(timeout=3600) as client:
            resp = await client.post(
                url,
                headers=headers,
                content=raw_body,
            )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="Upstream Gemini API timed out")
    except httpx.ConnectError:
        raise HTTPException(status_code=502, detail="Cannot reach Gemini API")

    # Forward error responses as-is
    if resp.status_code != 200:
        logger.error(
            f"Gemini API error: status={resp.status_code}, body={resp.text[:500]}"
        )
        return JSONResponse(
            content=sanitize_gemini_error(resp.content, resp.status_code),
            status_code=resp.status_code,
        )

    # Parse response for usage billing
    resp_data = resp.json()
    usage_meta = resp_data.get("usageMetadata") or {}
    prompt_tokens = usage_meta.get("promptTokenCount", 0)
    completion_tokens = gemini_output_tokens(usage_meta)
    cached_tokens = usage_meta.get("cachedContentTokenCount", 0)

    background_tasks.create_task(
        _record_usage(
            token=token,
            model=model_name,
            request_id=request_id,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
        ),
        task_name=f"gemini_usage_{request_id}",
    )

    duration = time.time() - start_time
    cache_info = f", cached={cached_tokens}" if cached_tokens else ""
    logger.info(
        f"Gemini generateContent done: request_id={request_id}, "
        f"duration={round(duration, 3)}s, "
        f"prompt={prompt_tokens}, completion={completion_tokens}{cache_info}"
    )

    return JSONResponse(content=resp_data, status_code=200)


# ---------------------------------------------------------------------------
# POST /v1beta/models/{model}:streamGenerateContent
# ---------------------------------------------------------------------------


@router.api_route(
    "/models/{model_path:path}:streamGenerateContent",
    methods=["POST"],
)
async def stream_generate_content(
    model_path: str,
    request: Request,
    token: APIToken = Depends(get_current_token_from_gemini_key_streaming),
):
    """
    Streaming Gemini streamGenerateContent proxy.

    Authenticates, then streams the upstream SSE response through to the
    client.  Usage is extracted from the final chunk for billing.
    """
    if not is_gemini_configured():
        raise HTTPException(status_code=503, detail="Gemini API is not configured")

    model_name = _normalize_model(model_path)
    request_id = f"gemini-{uuid.uuid4().hex[:16]}"
    start_time = time.time()

    logger.info(
        f"Gemini streamGenerateContent: model={model_name}, "
        f"request_id={request_id}, token_id={token.id}"
    )

    # Short-lived session: the stream below can run for minutes and must not
    # hold a pooled connection (see get_current_token_streaming).
    async with session_scope() as db:
        await _validate_access(token, model_name, db)

    raw_body = _scoped_body(await request.body(), str(token.id))
    url, extra_headers = await build_gemini_url_and_headers(
        model_name,
        "streamGenerateContent",
    )
    url += "&alt=sse" if "?" in url else "?alt=sse"

    return StreamingResponse(
        _stream_proxy(
            url=url,
            raw_body=raw_body,
            extra_headers=extra_headers,
            model_name=model_name,
            request_id=request_id,
            token=token,
            start_time=start_time,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


async def _stream_proxy(
    url: str,
    raw_body: bytes,
    extra_headers: Dict[str, str],
    model_name: str,
    request_id: str,
    token: APIToken,
    start_time: float,
) -> AsyncGenerator[str, None]:
    """Forward the SSE stream from Google, extracting usage along the way."""
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens = 0
    usage_recorded = False

    def _record():
        """Record usage once, on any exit path (incl. client disconnect)."""
        nonlocal usage_recorded
        if usage_recorded or not (prompt_tokens or completion_tokens):
            return
        usage_recorded = True
        background_tasks.create_task(
            _record_usage(
                token=token,
                model=model_name,
                request_id=request_id,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cached_tokens=cached_tokens,
            ),
            task_name=f"gemini_usage_{request_id}",
        )

    try:
        async with httpx.AsyncClient(timeout=3600) as client:
            async with client.stream(
                "POST",
                url,
                headers={"Content-Type": "application/json", **extra_headers},
                content=raw_body,
            ) as resp:
                if resp.status_code != 200:
                    error_body = await resp.aread()
                    logger.error(
                        f"Gemini stream error: status={resp.status_code}, "
                        f"body={error_body[:500].decode(errors='replace')}"
                    )
                    sanitized = sanitize_gemini_error(error_body, resp.status_code)
                    yield f"data: {json.dumps(sanitized)}\n\n"
                    return

                async for line in resp.aiter_lines():
                    # Forward every line as-is (SSE format)
                    yield f"{line}\n"

                    # Extract usage from data lines for billing
                    if line.startswith("data: "):
                        try:
                            chunk_data = json.loads(line[6:])
                            usage_meta = chunk_data.get("usageMetadata") or {}
                            if usage_meta.get("totalTokenCount"):
                                prompt_tokens = usage_meta.get("promptTokenCount", 0)
                                completion_tokens = gemini_output_tokens(usage_meta)
                                cached_tokens = usage_meta.get(
                                    "cachedContentTokenCount", 0
                                )
                        except (json.JSONDecodeError, TypeError):
                            # Usage metadata is best-effort; the chunk itself
                            # was already forwarded to the client unchanged.
                            logger.debug(
                                "Skipping unparsable Gemini SSE usage line: "
                                f"request_id={request_id}"
                            )

    except httpx.TimeoutException:
        logger.error(f"Gemini stream timed out: request_id={request_id}")
        yield 'data: {"error": {"message": "Upstream timeout"}}\n\n'
    except Exception as e:
        logger.error(
            f"Gemini streaming failed: model={model_name}, "
            f"request_id={request_id}, error={e}",
            exc_info=True,
        )
        yield 'data: {"error": {"message": "Internal server error"}}\n\n'
    finally:
        # Record usage on every exit path — normal completion, client
        # disconnect, or a mid-stream error after Google produced tokens.
        _record()

    duration = time.time() - start_time
    cache_info = f", cached={cached_tokens}" if cached_tokens else ""
    logger.info(
        f"Gemini streaming done: request_id={request_id}, "
        f"duration={round(duration, 3)}s, "
        f"prompt={prompt_tokens}, completion={completion_tokens}{cache_info}"
    )
