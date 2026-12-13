# Pyright cannot model this module's legacy SQLAlchemy Column attributes and
# callback-style background task manager. Remove after their typing migrations.
# pyright: reportGeneralTypeIssues=false, reportArgumentType=false, reportAttributeAccessIssue=false
"""
Anthropic Messages API compatible endpoint.
"""

import json
import logging
import time
import uuid
from decimal import Decimal
from typing import AsyncGenerator

from botocore.exceptions import ClientError, ParamValidationError
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.api.deps import get_current_token_flexible_streaming
from app.core.config import get_settings
from app.services.stream_usage_estimate import StreamUsageFallback
from app.core.stream_heartbeat import HEARTBEAT, with_heartbeat
from app.core.database import session_scope
from app.models.token import APIToken
from app.models.usage import UsageRecord
from app.schemas.anthropic import (
    AnthropicMessagesRequest,
)
from app.services.anthropic_translator import (
    AnthropicResponseTranslator,
)
from app.services.background_tasks import BackgroundTaskManager
from app.core.metrics import emit_request_metrics
from app.services.bedrock import BedrockClient, get_fallback_models
from app.services.gemini_client import is_gemini_model as _is_gemini_model
from app.services.request_errors import bedrock_error_message
from app.services.mantle_client import ResponsesRequestValidationError
from app.services.mantle_models import (
    resolve_responses_model_id,
    select_granted_responses_model,
    should_use_responses_api,
)
from app.services.pricing import ModelPricing
from app.services.trace_store import TraceRecord, TraceStore

router = APIRouter()
logger = logging.getLogger(__name__)
background_tasks = BackgroundTaskManager()


def _build_trace_request(
    request_data: AnthropicMessagesRequest, request_id: str, token: "APIToken"
) -> TraceRecord:
    """Build a TraceRecord from the incoming request (response fields filled later)."""

    def _serialize_system(sys):
        if sys is None:
            return None
        if isinstance(sys, str):
            return sys
        return [b.model_dump() if hasattr(b, "model_dump") else b for b in sys]

    def _serialize_messages(msgs):
        out = []
        for m in msgs:
            content = m.content
            if isinstance(content, list):
                content = [
                    b.model_dump() if hasattr(b, "model_dump") else b for b in content
                ]
            out.append({"role": m.role, "content": content})
        return out

    def _serialize_tools(tools):
        if not tools:
            return []
        return [t.model_dump() if hasattr(t, "model_dump") else t for t in tools]

    return TraceRecord(
        request_id=request_id,
        timestamp=time.time(),
        model=request_data.model,
        token_id=str(token.id),
        token_name=token.name or "",
        system=_serialize_system(request_data.system),
        messages=_serialize_messages(request_data.messages),
        tools=_serialize_tools(request_data.tools),
        thinking=request_data.thinking.model_dump() if request_data.thinking else None,
        max_tokens=request_data.max_tokens,
        temperature=request_data.temperature,
        stream=request_data.stream or False,
    )


@router.post("/messages")
async def create_message(
    request_data: AnthropicMessagesRequest,
    http_request: Request,
    token: APIToken = Depends(get_current_token_flexible_streaming),
):
    """
    Create a message (Anthropic Messages API compatible).

    This endpoint accepts Anthropic-format requests and proxies them to AWS Bedrock.
    Authentication is via x-api-key header.
    """
    request_id = f"msg_{uuid.uuid4().hex[:24]}"
    start_time = time.time()

    logger.info(
        f"Anthropic messages request: model={request_data.model}, "
        f"messages={len(request_data.messages)}, stream={request_data.stream}, "
        f"request_id={request_id}, token_id={token.id}",
    )

    try:
        from sqlalchemy import select
        from app.models.model import Model

        # Check all quota tiers (lifetime, monthly, daily).
        from app.services.quota import enforce_quota

        # Do the early reads in a short-lived session released before streaming.
        # An Anthropic stream can run for tens of seconds; holding this pooled
        # connection across it exhausts the pool under load.
        async with session_scope() as db:
            await enforce_quota(token, db)

            # Validate model access
            result = await db.execute(
                select(Model).where(
                    Model.token_id == token.id,
                    Model.is_active,
                    ~Model.is_deleted,
                )
            )
            token_models = result.scalars().all()
            allowed_model_names = [model.model_name for model in token_models]
        # Connection returned to the pool here — the stream below holds none.

        if not allowed_model_names:
            raise HTTPException(
                status_code=403,
                detail="Token does not have access to any models",
            )

        # GPT: authorize the exact Responses target without widening the
        # grant's residency/price scope (US vs Global vs In-Region).
        gpt_target = resolve_responses_model_id(request_data.model)
        if gpt_target is not None:
            granted_gpt = select_granted_responses_model(
                gpt_target, allowed_model_names
            )
            if granted_gpt is None:
                raise HTTPException(
                    status_code=403,
                    detail=f"Token does not have access to model: {gpt_target}. Allowed models: {allowed_model_names}",
                )
            request_data.model = granted_gpt
        else:

            def _normalize_model(name: str) -> str:
                import re

                for prefix in (
                    "global.anthropic.",
                    "us.anthropic.",
                    "eu.anthropic.",
                    "ap.anthropic.",
                    "anthropic.",
                ):
                    if name.startswith(prefix):
                        name = name[len(prefix) :]
                        break
                return re.sub(r"-v\d+(?::\d+)?$", "", name)

            normalized_requested = _normalize_model(request_data.model)
            normalized_allowed = {_normalize_model(m) for m in allowed_model_names}

            if normalized_requested not in normalized_allowed:
                raise HTTPException(
                    status_code=403,
                    detail=f"Token does not have access to model: {request_data.model}. Allowed models: {allowed_model_names}",
                )

            # Resolve to the Bedrock model name stored in DB (in case client sent a short Anthropic name)
            matched = next(
                (
                    m
                    for m in allowed_model_names
                    if _normalize_model(m) == normalized_requested
                ),
                None,
            )
            if matched and matched != request_data.model:
                request_data.model = matched

        # Route Gemini models to Google API
        if _is_gemini_model(request_data.model):
            return await _handle_gemini_via_anthropic(
                request_data=request_data,
                request_id=request_id,
                token=token,
                start_time=start_time,
            )

        # GPT routing is automatic and preserves the exact ID: canonical IDs
        # use Mantle Responses, US/Global profiles use Runtime Responses.
        responses_model = resolve_responses_model_id(request_data.model)
        use_responses = responses_model is not None and should_use_responses_api(
            responses_model
        )
        if use_responses:
            request_data.model = responses_model
            return await _handle_mantle_via_anthropic(
                request_data=request_data,
                request_id=request_id,
                token=token,
                start_time=start_time,
            )

        # Apply token-level prompt cache settings
        auto_cache = None
        cache_ttl = None
        if token.token_metadata:
            meta = token.token_metadata
            if "prompt_cache_enabled" in meta:
                auto_cache = meta["prompt_cache_enabled"]
            if "prompt_cache_ttl" in meta:
                cache_ttl = meta["prompt_cache_ttl"]

        bedrock_client = BedrockClient.get_instance()

        from app.services.anthropic_translator import (
            AnthropicRequestTranslator,
            forwarded_anthropic_betas,
            inline_remote_images,
        )

        # Claude on Bedrock takes base64 image sources only.
        await inline_remote_images(request_data)

        # Build a BedrockRequest for the invoke pipeline
        bedrock_request = AnthropicRequestTranslator.to_bedrock(request_data)
        bedrock_request.auto_cache = auto_cache
        bedrock_request.cache_ttl = cache_ttl
        bedrock_request.cache_scope = str(token.id)
        bedrock_request.anthropic_beta = (
            forwarded_anthropic_betas(http_request.headers.getlist("anthropic-beta"))
            or None
        )

        # Handle streaming
        if request_data.stream:
            return StreamingResponse(
                stream_anthropic_messages(
                    request_id=request_id,
                    model=request_data.model,
                    bedrock_request=bedrock_request,
                    bedrock_client=bedrock_client,
                    token=token,
                    start_time=start_time,
                    http_request=http_request,
                    cache_ttl=cache_ttl or get_settings().PROMPT_CACHE_TTL,
                    allowed_model_names=allowed_model_names,
                    request_data=request_data,
                ),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                },
            )

        # Non-streaming response
        bedrock_response = await bedrock_client.invoke(
            request_data.model, bedrock_request
        )

        # Translate response
        anthropic_response = AnthropicResponseTranslator.bedrock_to_anthropic(
            bedrock_response, request_data.model, request_id
        )

        # Extract cache token counts
        cache_creation_tokens = bedrock_response.usage.cache_creation_input_tokens or 0
        cache_read_tokens = bedrock_response.usage.cache_read_input_tokens or 0
        effective_cache_ttl = cache_ttl or get_settings().PROMPT_CACHE_TTL

        # Record usage asynchronously
        background_tasks.create_task(
            record_usage(
                token_id=token.id,
                user_id=token.user_id,
                model=request_data.model,
                request_id=request_id,
                prompt_tokens=anthropic_response.usage.input_tokens,
                completion_tokens=anthropic_response.usage.output_tokens,
                cache_creation_input_tokens=cache_creation_tokens,
                cache_read_input_tokens=cache_read_tokens,
                cache_ttl=effective_cache_ttl if cache_creation_tokens else None,
                cache_write_1h_tokens=(
                    bedrock_response.usage.cache_creation_1h_input_tokens
                ),
            ),
            task_name=f"record_usage_{request_id}",
        )

        duration = time.time() - start_time
        cache_info = ""
        if cache_creation_tokens:
            cache_info += f", cache_write={cache_creation_tokens}"
        if cache_read_tokens:
            cache_info += f", cache_read={cache_read_tokens}"
        logger.info(
            f"Anthropic messages successful: request_id={request_id}, "
            f"duration={round(duration, 3)}s, "
            f"input={anthropic_response.usage.input_tokens}, "
            f"output={anthropic_response.usage.output_tokens}"
            f"{cache_info}"
        )

        await emit_request_metrics(
            endpoint="/v1/messages",
            model=request_data.model,
            duration_s=round(duration, 3),
            input_tokens=anthropic_response.usage.input_tokens,
            output_tokens=anthropic_response.usage.output_tokens,
            status_code=200,
            is_streaming=False,
            cache_write_tokens=cache_creation_tokens,
            cache_read_tokens=cache_read_tokens,
        )

        # Record trace
        if TraceStore.is_enabled():
            trace_rec = _build_trace_request(request_data, request_id, token)
            trace_rec.duration_s = round(duration, 3)
            trace_rec.stop_reason = anthropic_response.stop_reason or ""
            trace_rec.input_tokens = anthropic_response.usage.input_tokens
            trace_rec.output_tokens = anthropic_response.usage.output_tokens
            trace_rec.cache_creation_input_tokens = cache_creation_tokens
            trace_rec.cache_read_input_tokens = cache_read_tokens
            trace_rec.response_content = [
                b.model_dump() if hasattr(b, "model_dump") else b
                for b in (anthropic_response.content or [])
            ]
            TraceStore.get_instance().add(trace_rec)

        return anthropic_response

    except HTTPException:
        raise
    except ResponsesRequestValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (ValueError, ParamValidationError) as e:
        logger.error(
            "Invalid request",
            extra={"request_id": request_id, "error": str(e)},
            exc_info=True,
        )
        raise HTTPException(status_code=400, detail="Invalid request")
    except ClientError as e:
        error_code = e.response.get("Error", {}).get("Code", "Unknown")
        error_message = e.response.get("Error", {}).get("Message", "")
        logger.error(
            f"Bedrock error: model={request_data.model}, request_id={request_id}, "
            f"code={error_code}, message={error_message}",
        )
        status_map = {
            "ValidationException": 400,
            "AccessDeniedException": 403,
            "ThrottlingException": 429,
            "ModelNotReadyException": 529,
            "ServiceUnavailableException": 529,
        }
        status_code = status_map.get(error_code, 502)
        raise HTTPException(
            status_code=status_code,
            detail=bedrock_error_message(error_code, error_message),
        )
    except Exception as e:
        logger.error(
            f"Anthropic messages failed: model={request_data.model}, request_id={request_id}, error={e}",
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail="Internal server error processing message request",
        )


async def stream_anthropic_messages(
    request_id: str,
    model: str,
    bedrock_request,
    bedrock_client: BedrockClient,
    token: APIToken,
    start_time: float,
    http_request: Request = None,
    cache_ttl: str = None,
    allowed_model_names: list[str] | None = None,
    request_data: AnthropicMessagesRequest | None = None,
) -> AsyncGenerator[str, None]:
    """
    Stream Anthropic Messages API responses.

    Converts Bedrock stream events to Anthropic SSE format:
    event: {event_type}
    data: {json}

    """
    settings = get_settings()
    ttft: float | None = None
    accumulated_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
    }
    last_heartbeat = time.time()
    client_disconnected = False
    usage_recorded = False
    usage_fallback = StreamUsageFallback()

    served = {"model": model}

    def _record_stream_usage():
        """Record usage once, from the tokens accumulated so far.

        Runs from ``finally`` so tokens are still accounted when the stream
        aborts mid-way (client disconnect or an exception after Bedrock has
        already produced — and been charged for — tokens). Idempotent via the
        ``usage_recorded`` guard so the normal and error paths don't double
        count.
        """
        nonlocal usage_recorded
        if usage_recorded:
            return
        # The final usage event may never have arrived (client disconnected
        # just before it); bill what was streamed rather than nothing.
        (
            accumulated_usage["input_tokens"],
            accumulated_usage["output_tokens"],
        ) = usage_fallback.resolve(
            accumulated_usage.get("input_tokens", 0),
            accumulated_usage.get("output_tokens", 0),
            bedrock_request,
        )
        total_input = accumulated_usage.get("input_tokens", 0)
        total_output = accumulated_usage.get("output_tokens", 0)
        total_cache_creation = accumulated_usage.get("cache_creation_input_tokens", 0)
        total_cache_read = accumulated_usage.get("cache_read_input_tokens", 0)
        if not any((total_input, total_output, total_cache_creation, total_cache_read)):
            # Nothing consumed (e.g. failure before message_start) → skip.
            return
        usage_recorded = True
        background_tasks.create_task(
            record_usage(
                token_id=token.id,
                user_id=token.user_id,
                # The model that served the stream (Level 2 failover may
                # have switched), so the tokens are priced at its rates.
                model=served["model"],
                request_id=request_id,
                prompt_tokens=total_input,
                completion_tokens=total_output,
                cache_creation_input_tokens=total_cache_creation,
                cache_read_input_tokens=total_cache_read,
                cache_ttl=cache_ttl if total_cache_creation else None,
                cache_write_1h_tokens=accumulated_usage.get(
                    "cache_creation_1h_input_tokens"
                ),
            ),
            task_name=f"record_usage_{request_id}",
        )

    # Accumulate response content blocks for trace
    trace_content_blocks: list[dict] = []
    trace_current_block: dict | None = None
    trace_chunks: list[str] = []
    trace_stop_reason = ""

    # Compute fallback models for stream failover
    fb_models = get_fallback_models(allowed_model_names or [], model)

    try:
        actual_model_emitted = False
        async for event in with_heartbeat(
            bedrock_client.invoke_stream(
                model, bedrock_request, fallback_models=fb_models
            ),
            settings.STREAM_HEARTBEAT_INTERVAL,
        ):
            if event is HEARTBEAT:
                yield 'event: ping\ndata: {"type": "ping"}\n\n'
                last_heartbeat = time.time()
                continue
            # Emit x-actual-model SSE comment on Level 2 degradation
            if event.actual_model and not actual_model_emitted:
                yield f": x-actual-model {event.actual_model}\n\n"
                actual_model_emitted = True
                served["model"] = event.actual_model
            # Check client disconnect
            current_time = time.time()
            if http_request and current_time - last_heartbeat > 1.0:
                if await http_request.is_disconnected():
                    client_disconnected = True
                    logger.info(
                        "Client disconnected, stopping stream",
                        extra={"request_id": request_id},
                    )
                    break

            # Send heartbeat as SSE comment
            if current_time - last_heartbeat > settings.STREAM_HEARTBEAT_INTERVAL:
                try:
                    yield ": heartbeat\n\n"
                except (BrokenPipeError, ConnectionResetError):
                    return
                last_heartbeat = current_time

            # Measure time to first content token
            if ttft is None and event.type == "content_block_delta":
                ttft = time.time() - start_time

            if event.type == "content_block_delta" and event.delta:
                usage_fallback.add_output(
                    event.delta.get("text")
                    or event.delta.get("thinking")
                    or event.delta.get("partial_json")
                    or event.delta.get("reasoning")
                )
            elif event.type == "message_delta" and event.usage:
                usage_fallback.final_usage_seen = True

            # Accumulate content for trace
            if event.type == "content_block_start" and event.content_block:
                cb = event.content_block
                trace_current_block = {"type": cb.type}
                trace_chunks = []
                if cb.type == "tool_use":
                    trace_current_block["id"] = cb.id or ""
                    trace_current_block["name"] = cb.name or ""
            elif (
                event.type == "content_block_delta"
                and event.delta
                and trace_current_block
            ):
                delta = event.delta
                chunk = (
                    delta.get("text")
                    or delta.get("thinking")
                    or delta.get("partial_json")
                    or delta.get("signature")
                    or ""
                )
                if chunk:
                    trace_chunks.append(chunk)
            elif event.type == "content_block_stop" and trace_current_block:
                joined = "".join(trace_chunks)
                btype = trace_current_block["type"]
                if btype == "text":
                    trace_current_block["text"] = joined
                elif btype == "thinking":
                    trace_current_block["thinking"] = joined
                elif btype == "tool_use":
                    try:
                        trace_current_block["input"] = json.loads(joined or "{}")
                    except (ValueError, TypeError):
                        trace_current_block["input"] = joined
                elif btype == "signature":
                    trace_current_block["signature"] = joined
                trace_content_blocks.append(trace_current_block)
                trace_current_block = None
            elif event.type == "message_delta" and event.delta:
                trace_stop_reason = event.delta.get("stop_reason", "")

            # Convert Bedrock event to Anthropic SSE events
            sse_events = AnthropicResponseTranslator.bedrock_stream_to_anthropic_events(
                event=event,
                model=model,
                request_id=request_id,
                accumulated_usage=accumulated_usage,
            )

            for sse_event in sse_events:
                yield sse_event
                last_heartbeat = current_time

        # Usage is recorded in the finally block (idempotent) so mid-stream
        # aborts still account already-consumed tokens. These totals are read
        # here for logging / metrics / trace.
        total_input = accumulated_usage.get("input_tokens", 0)
        total_output = accumulated_usage.get("output_tokens", 0)
        total_cache_creation = accumulated_usage.get("cache_creation_input_tokens", 0)
        total_cache_read = accumulated_usage.get("cache_read_input_tokens", 0)

        duration = time.time() - start_time
        cache_info = ""
        if total_cache_creation:
            cache_info += f", cache_write={total_cache_creation}"
        if total_cache_read:
            cache_info += f", cache_read={total_cache_read}"
        status_str = (
            "aborted (client disconnected)" if client_disconnected else "successful"
        )
        logger.info(
            f"Anthropic streaming {status_str}: request_id={request_id}, "
            f"duration={round(duration, 3)}s, "
            f"input={total_input}, output={total_output}"
            f"{cache_info}"
        )

        await emit_request_metrics(
            endpoint="/v1/messages",
            model=model,
            duration_s=round(duration, 3),
            input_tokens=total_input,
            output_tokens=total_output,
            status_code=200,
            is_streaming=True,
            ttft_s=round(ttft, 3) if ttft is not None else None,
            cache_write_tokens=total_cache_creation,
            cache_read_tokens=total_cache_read,
        )

        # Record trace
        if TraceStore.is_enabled() and request_data:
            trace_rec = _build_trace_request(request_data, request_id, token)
            trace_rec.duration_s = round(duration, 3)
            trace_rec.stop_reason = trace_stop_reason
            trace_rec.input_tokens = total_input
            trace_rec.output_tokens = total_output
            trace_rec.cache_creation_input_tokens = total_cache_creation
            trace_rec.cache_read_input_tokens = total_cache_read
            trace_rec.response_content = trace_content_blocks
            TraceStore.get_instance().add(trace_rec)

    except ClientError as e:
        error_code = e.response.get("Error", {}).get("Code", "Unknown")
        error_message = e.response.get("Error", {}).get("Message", "")
        logger.error(
            f"Bedrock streaming error: model={model}, request_id={request_id}, "
            f"code={error_code}, message={error_message}",
        )
        import json as _json

        error_type_map = {
            "ValidationException": "invalid_request_error",
            "AccessDeniedException": "permission_error",
            "ThrottlingException": "rate_limit_error",
            "ModelNotReadyException": "overloaded_error",
            "ServiceUnavailableException": "overloaded_error",
        }
        error_type = error_type_map.get(error_code, "api_error")
        error_data = {
            "type": "error",
            "error": {
                "type": error_type,
                "message": bedrock_error_message(error_code, error_message),
            },
        }
        yield f"event: error\ndata: {_json.dumps(error_data)}\n\n"
    except Exception as e:
        logger.error(
            f"Anthropic streaming failed: model={model}, request_id={request_id}, error={e}",
            exc_info=True,
        )
        import json as _json

        error_data = {
            "type": "error",
            "error": {"type": "server_error", "message": "Internal server error"},
        }
        yield f"event: error\ndata: {_json.dumps(error_data)}\n\n"
    finally:
        # Record usage for tokens already consumed on every exit path —
        # normal completion, client disconnect, or a mid-stream error after
        # Bedrock produced tokens. Idempotent, so the success path records once.
        _record_stream_usage()


async def record_usage(
    token_id: uuid.UUID,
    user_id: uuid.UUID,
    model: str,
    request_id: str,
    prompt_tokens: int,
    completion_tokens: int,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
    cache_ttl: str = None,
    cache_write_1h_tokens: int | None = None,
):
    """Record usage to database (same logic as OpenAI endpoint)."""
    from app.core.database import get_db

    async for db in get_db():
        try:
            # If pricing is missing (e.g. a new model without a price row), do
            # NOT drop the usage — record the token counts with cost_usd=0 and a
            # note so the tokens stay auditable and the cost can be back-filled.
            note = None
            pricing_service = ModelPricing(db=db)
            try:
                cost_usd = await pricing_service.calculate_cost(
                    model=model,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cache_creation_input_tokens=cache_creation_input_tokens,
                    cache_read_input_tokens=cache_read_input_tokens,
                    cache_ttl=cache_ttl,
                    cache_write_1h_tokens=cache_write_1h_tokens,
                )
            except ValueError as e:
                cost_usd = Decimal("0.0000")
                note = "pricing_missing"
                logger.error(
                    f"Pricing not available for model {model}, "
                    f"recording usage with cost_usd=0: {e}",
                    extra={"request_id": request_id, "model": model},
                )

            usage_record = UsageRecord(
                user_id=user_id,
                token_id=token_id,
                model=model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens
                + completion_tokens
                + cache_creation_input_tokens
                + cache_read_input_tokens,
                cache_creation_input_tokens=cache_creation_input_tokens,
                cache_read_input_tokens=cache_read_input_tokens,
                cost_usd=cost_usd,
                request_id=request_id,
                note=note,
            )

            db.add(usage_record)
            await db.commit()

            try:
                from app.services.alert import check_alerts_for_usage

                await check_alerts_for_usage(token_id=token_id, user_id=user_id, db=db)
            except Exception:
                logger.warning("Alert check failed", exc_info=True)

            logger.info(
                "Usage recorded",
                extra={
                    "request_id": request_id,
                    "user_id": str(user_id),
                    "cost_usd": round(cost_usd, 6),
                },
            )
        except Exception as e:
            logger.error(f"Failed to record usage: {e}", exc_info=True)
            await db.rollback()
        finally:
            await db.close()
        break


# ---------------------------------------------------------------------------
# Gemini routing via Anthropic Messages endpoint
# ---------------------------------------------------------------------------


async def _handle_gemini_via_anthropic(
    request_data: "AnthropicMessagesRequest",
    request_id: str,
    token: APIToken,
    start_time: float,
):
    """
    Forward a Gemini model request received on the Anthropic Messages endpoint.

    Converts Anthropic-format messages to Gemini native format, calls the
    Google API, and converts the response back to Anthropic format.
    """
    import httpx

    from app.services.gemini_client import (
        GeminiClient,
        extract_cached_tokens,
        is_gemini_configured,
    )

    if not is_gemini_configured():
        raise HTTPException(
            status_code=503,
            detail="Gemini API is not configured on this server",
        )

    # Same Anthropic → Chat-shaped conversion the Responses path uses, in its
    # Gemini mode; GeminiClient then builds generateContent (tools, images,
    # tool results, documents and sampling settings included).
    payload = _anthropic_to_openai_payload(request_data, for_gemini=True)

    if request_data.stream:
        return StreamingResponse(
            _stream_gemini_as_anthropic(
                payload=payload,
                request_id=request_id,
                model=request_data.model,
                token=token,
                start_time=start_time,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )

    # Non-streaming
    try:
        response_data = await GeminiClient.invoke(payload, cache_scope=str(token.id))
    except httpx.HTTPStatusError as e:
        raise HTTPException(
            status_code=e.response.status_code,
            detail=f"Gemini API error: status {e.response.status_code}",
        )

    # Convert OpenAI-format response to Anthropic format
    choices = response_data.get("choices", [])
    usage = response_data.get("usage", {})
    choice = choices[0] if choices else {}
    content, stop_reason = _openai_response_to_anthropic_content(
        choice.get("message") or {}, choice.get("finish_reason")
    )

    cached_tokens = extract_cached_tokens(response_data)
    prompt_tokens = usage.get("prompt_tokens", 0)
    completion_tokens = usage.get("completion_tokens", 0)
    non_cached_prompt = max(0, prompt_tokens - cached_tokens)

    # Record usage
    background_tasks.create_task(
        record_usage(
            token_id=token.id,
            user_id=token.user_id,
            model=request_data.model,
            request_id=request_id,
            prompt_tokens=non_cached_prompt,
            completion_tokens=completion_tokens,
            cache_read_input_tokens=cached_tokens,
        ),
        task_name=f"record_usage_{request_id}",
    )

    duration = time.time() - start_time
    logger.info(
        f"Anthropic→Gemini non-streaming done: request_id={request_id}, "
        f"duration={round(duration, 3)}s, "
        f"prompt={non_cached_prompt}, completion={completion_tokens}"
    )

    return {
        "id": request_id,
        "type": "message",
        "role": "assistant",
        "content": content,
        "model": request_data.model,
        "stop_reason": stop_reason,
        "usage": {
            "input_tokens": non_cached_prompt,
            "output_tokens": completion_tokens,
            "cache_read_input_tokens": cached_tokens,
        },
    }


async def _stream_gemini_as_anthropic(
    payload: dict,
    request_id: str,
    model: str,
    token: APIToken,
    start_time: float,
) -> AsyncGenerator[str, None]:
    """
    Stream Gemini response converted to Anthropic SSE format.

    The Gemini client yields OpenAI-format SSE chunks. Text streams as it
    arrives; tool calls are buffered and emitted as complete tool_use blocks
    after the text, so block lifecycles never overlap.
    """
    import json as _json
    from app.services.gemini_client import (
        GeminiClient,
        extract_cached_tokens_from_chunk,
    )

    total_prompt_tokens = 0
    total_completion_tokens = 0
    total_cached_tokens = 0
    next_block_index = 0
    text_block_index: int | None = None
    tool_calls: dict[int, dict[str, str]] = {}
    stop_reason = "end_turn"

    try:
        # Send message_start event
        yield (
            "event: message_start\n"
            f"data: {_json.dumps({'type': 'message_start', 'message': {'id': request_id, 'type': 'message', 'role': 'assistant', 'content': [], 'model': model, 'usage': {'input_tokens': 0, 'output_tokens': 0}}})}\n\n"
        )

        async for chunk in with_heartbeat(
            GeminiClient.invoke_stream(payload, cache_scope=str(token.id)),
            get_settings().STREAM_HEARTBEAT_INTERVAL,
        ):
            if chunk is HEARTBEAT:
                yield 'event: ping\ndata: {"type": "ping"}\n\n'
                continue
            for line in chunk.splitlines():
                if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                    continue

                try:
                    data = _json.loads(line[6:])
                except (ValueError, TypeError):
                    continue

                # Extract usage
                usage = data.get("usage")
                if usage:
                    total_prompt_tokens = usage.get(
                        "prompt_tokens", total_prompt_tokens
                    )
                    total_completion_tokens = usage.get(
                        "completion_tokens", total_completion_tokens
                    )
                    cached = extract_cached_tokens_from_chunk(data)
                    if cached is not None:
                        total_cached_tokens = cached

                choices = data.get("choices", [])
                if not choices:
                    continue
                choice = choices[0]
                stop_reason = _FINISH_REASON_TO_STOP_REASON.get(
                    choice.get("finish_reason"), stop_reason
                )
                delta = choice.get("delta") or {}

                text = delta.get("content")
                if isinstance(text, str) and text:
                    if text_block_index is None:
                        text_block_index = next_block_index
                        next_block_index += 1
                        yield (
                            "event: content_block_start\n"
                            f"data: {_json.dumps({'type': 'content_block_start', 'index': text_block_index, 'content_block': {'type': 'text', 'text': ''}})}\n\n"
                        )
                    yield (
                        "event: content_block_delta\n"
                        f"data: {_json.dumps({'type': 'content_block_delta', 'index': text_block_index, 'delta': {'type': 'text_delta', 'text': text}})}\n\n"
                    )

                for tool_call in delta.get("tool_calls") or []:
                    function = tool_call.get("function") or {}
                    buffered = tool_calls.setdefault(
                        int(tool_call.get("index", 0)),
                        {"id": "", "name": "", "arguments": ""},
                    )
                    if tool_call.get("id"):
                        buffered["id"] = tool_call["id"]
                    if function.get("name"):
                        buffered["name"] = function["name"]
                    if isinstance(function.get("arguments"), str):
                        buffered["arguments"] += function["arguments"]

        if tool_calls:
            stop_reason = "tool_use"

        if text_block_index is not None:
            yield (
                "event: content_block_stop\n"
                f"data: {_json.dumps({'type': 'content_block_stop', 'index': text_block_index})}\n\n"
            )

        for call_index in sorted(tool_calls):
            tool_call = tool_calls[call_index]
            block_index = next_block_index
            next_block_index += 1
            yield (
                "event: content_block_start\n"
                f"data: {_json.dumps({'type': 'content_block_start', 'index': block_index, 'content_block': {'type': 'tool_use', 'id': tool_call['id'], 'name': tool_call['name'], 'input': {}}})}\n\n"
            )
            if tool_call["arguments"]:
                yield (
                    "event: content_block_delta\n"
                    f"data: {_json.dumps({'type': 'content_block_delta', 'index': block_index, 'delta': {'type': 'input_json_delta', 'partial_json': tool_call['arguments']}})}\n\n"
                )
            yield (
                "event: content_block_stop\n"
                f"data: {_json.dumps({'type': 'content_block_stop', 'index': block_index})}\n\n"
            )

        # Send message_delta with usage
        # Input and cache usage are only known at the end of the stream, so
        # they go here (message_start had zeros); clients that track context
        # and cost read the final message_delta usage.
        final_usage = {
            "input_tokens": max(0, total_prompt_tokens - total_cached_tokens),
            "output_tokens": total_completion_tokens,
        }
        if total_cached_tokens:
            final_usage["cache_read_input_tokens"] = total_cached_tokens
        yield (
            "event: message_delta\n"
            f"data: {_json.dumps({'type': 'message_delta', 'delta': {'stop_reason': stop_reason}, 'usage': final_usage})}\n\n"
        )

        # Send message_stop
        yield (
            f"event: message_stop\ndata: {_json.dumps({'type': 'message_stop'})}\n\n"
        )

    except Exception as e:
        logger.error(
            f"Anthropic→Gemini streaming failed: model={model}, "
            f"request_id={request_id}, error={e}",
            exc_info=True,
        )
        yield (
            "event: error\n"
            f"data: {_json.dumps({'type': 'error', 'error': {'type': 'server_error', 'message': 'Internal server error'}})}\n\n"
        )

    # Record usage
    non_cached_prompt = max(0, total_prompt_tokens - total_cached_tokens)
    background_tasks.create_task(
        record_usage(
            token_id=token.id,
            user_id=token.user_id,
            model=model,
            request_id=request_id,
            prompt_tokens=non_cached_prompt,
            completion_tokens=total_completion_tokens,
            cache_read_input_tokens=total_cached_tokens,
        ),
        task_name=f"record_usage_{request_id}",
    )

    duration = time.time() - start_time
    logger.info(
        f"Anthropic→Gemini streaming done: request_id={request_id}, "
        f"duration={round(duration, 3)}s, "
        f"prompt={non_cached_prompt}, completion={total_completion_tokens}"
    )


# ---------------------------------------------------------------------------
# Mantle (OpenAI) routing via Anthropic Messages endpoint
# ---------------------------------------------------------------------------


def _block_dict(block) -> dict:
    if hasattr(block, "model_dump"):
        return block.model_dump(exclude_none=True)
    return block if isinstance(block, dict) else {}


# Claude reasoning blocks; other models can't read them, so they are dropped
# from history sent to GPT or Gemini.
_THINKING_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})

# OpenAI finish_reason → Anthropic stop_reason on the translated routes.
_FINISH_REASON_TO_STOP_REASON = {
    "length": "max_tokens",
    "content_filter": "refusal",
    "tool_calls": "tool_use",
}

# Anthropic effort → Responses reasoning.effort; "max" has no GPT level.
_EFFORT_TO_REASONING_EFFORT = {"max": "xhigh"}


def _document_part_for_gemini(raw: dict) -> dict:
    """Anthropic document block → a Chat-shaped part GeminiClient converts."""
    source = raw.get("source") or {}
    if source.get("type") == "base64" and source.get("data"):
        media_type = source.get("media_type", "application/pdf")
        # GeminiClient turns any data: URL into inlineData with its MIME type.
        return {
            "type": "image_url",
            "image_url": {"url": f"data:{media_type};base64,{source['data']}"},
        }
    if source.get("type") == "text":
        return {"type": "text", "text": source.get("data", "")}
    raise ResponsesRequestValidationError(
        "Gemini models accept Anthropic documents with base64 or text sources only"
    )


def _requested_effort(request_data: "AnthropicMessagesRequest") -> str | None:
    """Effort for the next reply: the last per-turn marker, else the top level."""
    effort = (request_data.output_config or {}).get("effort")
    for message in request_data.messages:
        marker = message.output_config or {}
        if message.role == "system" and isinstance(marker.get("effort"), str):
            effort = marker["effort"]
    if not isinstance(effort, str):
        return None
    return _EFFORT_TO_REASONING_EFFORT.get(effort, effort)


def _anthropic_input_content(
    blocks: list, separator: str, for_gemini: bool = False
) -> str | list[dict]:
    """Convert Anthropic text/image blocks (and documents for Gemini) to OpenAI input content."""
    raw_blocks = [_block_dict(block) for block in blocks]
    structured = any(
        block.get("type") != "text" or block.get("cache_control")
        for block in raw_blocks
    )
    if not structured:
        return separator.join(block.get("text", "") for block in raw_blocks)

    converted: list[dict] = []
    text_seen = False
    for raw in raw_blocks:
        block_type = raw.get("type")
        if block_type == "text":
            text = raw.get("text", "")
            if text_seen:
                text = f"{separator}{text}"
            part = {"type": "text", "text": text}
            if raw.get("cache_control"):
                part["cache_control"] = raw["cache_control"]
            converted.append(part)
            text_seen = True
        elif block_type == "image":
            source = raw.get("source") or {}
            if source.get("type") == "base64":
                image_url = (
                    f"data:{source.get('media_type', 'image/jpeg')};base64,"
                    f"{source.get('data', '')}"
                )
            elif source.get("type") == "url" and source.get("url"):
                image_url = source["url"]
            else:
                raise ValueError("Anthropic image source must be base64 or URL")
            part = {
                "type": "image_url",
                "image_url": {"url": image_url},
            }
            if raw.get("cache_control"):
                part["cache_control"] = raw["cache_control"]
            converted.append(part)
        elif block_type == "document" and for_gemini:
            converted.append(_document_part_for_gemini(raw))
        else:
            raise ResponsesRequestValidationError(
                f"Anthropic {block_type or 'unknown'} blocks are not supported "
                "for this model"
            )
    return converted


def _tool_result_content(raw: dict, for_gemini: bool = False) -> str | list[dict]:
    content = raw.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return _anthropic_input_content(content, separator="\n", for_gemini=for_gemini)
    return ""


def _anthropic_to_openai_messages(
    request_data: "AnthropicMessagesRequest",
    for_gemini: bool = False,
) -> list[dict]:
    """Convert Anthropic messages without dropping images or tool turns.

    Claude thinking blocks are dropped (other models can't read them).
    ``for_gemini`` skips the Responses-only rules on explicit cache
    breakpoints, which Gemini ignores, and converts document blocks.
    """
    openai_messages: list[dict] = []
    if request_data.system:
        system_content = (
            request_data.system
            if isinstance(request_data.system, str)
            else _anthropic_input_content(
                request_data.system, separator=" ", for_gemini=for_gemini
            )
        )
        if system_content:
            openai_messages.append({"role": "system", "content": system_content})

    for message in request_data.messages:
        if isinstance(message.content, str):
            openai_messages.append({"role": message.role, "content": message.content})
            continue

        raw_blocks = [_block_dict(block) for block in message.content]
        if message.role == "system":
            # A mid-conversation system message kept for its per-turn
            # output_config (see _requested_effort); keep any text it has.
            text_blocks = [block for block in raw_blocks if block.get("type") == "text"]
            if text_blocks:
                openai_messages.append(
                    {
                        "role": "system",
                        "content": _anthropic_input_content(
                            text_blocks, separator="\n", for_gemini=for_gemini
                        ),
                    }
                )
            continue
        if message.role == "assistant":
            raw_blocks = [
                block
                for block in raw_blocks
                if block.get("type") not in _THINKING_BLOCK_TYPES
            ]
            # A cache_control marker on assistant content has no Responses
            # equivalent; it is dropped (prune_responses_cache_markers).
            text_blocks = [block for block in raw_blocks if block.get("type") == "text"]
            unsupported = [
                block.get("type")
                for block in raw_blocks
                if block.get("type") not in {"text", "tool_use"}
            ]
            if unsupported:
                raise ResponsesRequestValidationError(
                    f"Anthropic {unsupported[0]} assistant blocks are not "
                    "supported for this model"
                )
            assistant: dict = {
                "role": "assistant",
                "content": "\n".join(block.get("text", "") for block in text_blocks),
            }
            tool_calls = []
            for block in raw_blocks:
                if block.get("type") == "tool_use":
                    tool_calls.append(
                        {
                            "id": block.get("id", ""),
                            "type": "function",
                            "function": {
                                "name": block.get("name", ""),
                                "arguments": json.dumps(block.get("input") or {}),
                            },
                        }
                    )
            if tool_calls:
                assistant["tool_calls"] = tool_calls
            openai_messages.append(assistant)
            continue

        pending_input: list[dict] = []

        def flush_input() -> None:
            if pending_input:
                openai_messages.append(
                    {
                        "role": "user",
                        "content": _anthropic_input_content(
                            list(pending_input), separator="\n", for_gemini=for_gemini
                        ),
                    }
                )
                pending_input.clear()

        for block in raw_blocks:
            block_type = block.get("type")
            if block_type in {"text", "image"} or (
                for_gemini and block_type == "document"
            ):
                pending_input.append(block)
            elif block_type == "tool_result":
                flush_input()
                tool_content = _tool_result_content(block, for_gemini=for_gemini)
                marker = block.get("cache_control")
                if marker and not for_gemini:
                    # Claude Code marks the newest tool_result; Responses takes
                    # the breakpoint on the function_call_output's output.
                    if isinstance(tool_content, str):
                        tool_content = [
                            {
                                "type": "text",
                                "text": tool_content,
                                "cache_control": marker,
                            }
                        ]
                    elif tool_content:
                        last = {"cache_control": marker, **tool_content[-1]}
                        tool_content = [*tool_content[:-1], last]
                openai_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": block.get("tool_use_id", ""),
                        "content": tool_content,
                    }
                )
            elif block_type in _THINKING_BLOCK_TYPES:
                continue
            else:
                raise ResponsesRequestValidationError(
                    f"Anthropic {block_type or 'unknown'} user blocks are not "
                    "supported for this model"
                )
        flush_input()

    return openai_messages


def _anthropic_to_openai_payload(
    request_data: "AnthropicMessagesRequest",
    for_gemini: bool = False,
) -> dict:
    """Build the Chat-shaped payload for the Responses or Gemini translator."""
    payload: dict = {
        "model": request_data.model,
        "messages": _anthropic_to_openai_messages(request_data, for_gemini=for_gemini),
        "max_tokens": request_data.max_tokens,
    }
    if request_data.temperature is not None:
        payload["temperature"] = request_data.temperature
    if request_data.top_p is not None:
        payload["top_p"] = request_data.top_p
    # Read by the Gemini translator; Responses has no equivalent.
    if request_data.top_k is not None:
        payload["top_k"] = request_data.top_k
    if request_data.stop_sequences:
        payload["stop"] = list(request_data.stop_sequences)
    if not for_gemini:
        effort = _requested_effort(request_data)
        if effort:
            payload["reasoning_effort"] = effort

    if request_data.tools:
        tools = []
        for tool in request_data.tools:
            if not tool.is_custom:
                raise ResponsesRequestValidationError(
                    f"Anthropic tool type '{tool.type}' is only supported on "
                    "Claude models"
                )
            # A marker on a tool definition has no Responses equivalent: the
            # tools are cached as part of any later breakpoint's prefix.
            function = {
                "name": tool.name,
                "description": tool.description or "",
                "parameters": tool.input_schema,
            }
            if tool.strict is not None:
                function["strict"] = tool.strict
            tools.append({"type": "function", "function": function})
        payload["tools"] = tools

    choice = request_data.tool_choice
    if isinstance(choice, dict):
        choice_type = choice.get("type")
        if choice_type in ("auto", "none"):
            payload["tool_choice"] = choice_type
        elif choice_type == "any":
            payload["tool_choice"] = "required"
        elif choice_type == "tool" and choice.get("name"):
            payload["tool_choice"] = {
                "type": "function",
                "function": {"name": choice["name"]},
            }
    return payload


def _openai_response_to_anthropic_content(
    message: dict, finish_reason: str | None = None
) -> tuple[list[dict], str]:
    """Convert one Chat-shaped assistant message back to Anthropic blocks."""
    content: list[dict] = []
    text = message.get("content")
    if isinstance(text, str) and text:
        content.append({"type": "text", "text": text})
    elif isinstance(text, list):
        # Image-output models (Gemini) return text and data: URL image parts.
        for part in text:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and part.get("text"):
                content.append({"type": "text", "text": part["text"]})
            elif part.get("type") == "image_url":
                url = (part.get("image_url") or {}).get("url", "")
                header, _, data = url.partition(",")
                if url.startswith("data:") and ";base64" in header and data:
                    content.append(
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": header[5:].split(";")[0],
                                "data": data,
                            },
                        }
                    )

    for tool_call in message.get("tool_calls") or []:
        function = tool_call.get("function") or {}
        arguments = function.get("arguments") or "{}"
        try:
            tool_input = json.loads(arguments)
        except (TypeError, ValueError):
            tool_input = {"_raw": str(arguments)}
        if not isinstance(tool_input, dict):
            tool_input = {"value": tool_input}
        content.append(
            {
                "type": "tool_use",
                "id": tool_call.get("id", ""),
                "name": function.get("name", ""),
                "input": tool_input,
            }
        )

    # An empty reply stays empty (as Claude returns it): an empty text block
    # is rejected when the client replays this turn, e.g. to Claude.
    if message.get("tool_calls"):
        stop_reason = "tool_use"
    else:
        stop_reason = _FINISH_REASON_TO_STOP_REASON.get(finish_reason, "end_turn")
    return content, stop_reason


async def _handle_mantle_via_anthropic(
    request_data: "AnthropicMessagesRequest",
    request_id: str,
    token: APIToken,
    start_time: float,
):
    """
    Forward a mantle (OpenAI) request received on the Anthropic endpoint.

    Converts Anthropic-format messages to OpenAI-style messages, calls the
    MantleClient (which translates to the Responses API and signs with SigV4),
    and converts the OpenAI-format response back to Anthropic format.
    """
    import httpx

    from app.services.mantle_client import (
        MantleClient,
        extract_cache_write_tokens,
        extract_cached_tokens,
        validate_responses_cache_markers,
    )

    payload = _anthropic_to_openai_payload(request_data)

    # Validate before constructing StreamingResponse so invalid requests return
    # HTTP 400 instead of opening an SSE stream and then emitting an error.
    validate_responses_cache_markers(payload)

    if request_data.stream:
        return StreamingResponse(
            _stream_mantle_as_anthropic(
                payload=payload,
                request_id=request_id,
                model=request_data.model,
                token=token,
                start_time=start_time,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )

    # Non-streaming
    try:
        response_data = await MantleClient.invoke(payload, cache_scope=str(token.id))
    except httpx.HTTPStatusError as e:
        raise HTTPException(
            status_code=e.response.status_code,
            detail=f"Bedrock Responses API error: status {e.response.status_code}",
        )

    choices = response_data.get("choices", [])
    usage = response_data.get("usage", {})
    response_message = choices[0].get("message", {}) if choices else {}
    content, stop_reason = _openai_response_to_anthropic_content(
        response_message, choices[0].get("finish_reason") if choices else None
    )

    cached_tokens = extract_cached_tokens(response_data)
    cache_write_tokens = extract_cache_write_tokens(response_data)
    prompt_tokens = usage.get("prompt_tokens", 0)
    completion_tokens = usage.get("completion_tokens", 0)
    non_cached_prompt = max(0, prompt_tokens - cached_tokens - cache_write_tokens)

    background_tasks.create_task(
        record_usage(
            token_id=token.id,
            user_id=token.user_id,
            model=request_data.model,
            request_id=request_id,
            prompt_tokens=non_cached_prompt,
            completion_tokens=completion_tokens,
            cache_creation_input_tokens=cache_write_tokens,
            cache_read_input_tokens=cached_tokens,
        ),
        task_name=f"record_usage_{request_id}",
    )

    duration = time.time() - start_time
    logger.info(
        f"Anthropic→Responses non-streaming done: duration={round(duration, 3)}s, "
        f"prompt={non_cached_prompt}, completion={completion_tokens}"
    )

    return {
        "id": request_id,
        "type": "message",
        "role": "assistant",
        "content": content,
        "model": request_data.model,
        "stop_reason": stop_reason,
        "usage": {
            "input_tokens": non_cached_prompt,
            "output_tokens": completion_tokens,
            "cache_creation_input_tokens": cache_write_tokens,
            "cache_read_input_tokens": cached_tokens,
        },
    }


async def _stream_mantle_as_anthropic(
    payload: dict,
    request_id: str,
    model: str,
    token: APIToken,
    start_time: float,
) -> AsyncGenerator[str, None]:
    """Convert OpenAI Responses SSE chunks to Anthropic streaming events."""
    import json as _json

    from app.services.mantle_client import (
        MantleClient,
        extract_cache_write_tokens_from_chunk,
        extract_cached_tokens_from_chunk,
    )

    total_prompt_tokens = 0
    total_completion_tokens = 0
    total_cached_tokens = 0
    total_cache_write_tokens = 0
    next_block_index = 0
    text_block_index: int | None = None
    tool_calls: dict[int, dict[str, str]] = {}
    stop_reason = "end_turn"
    usage_fallback = StreamUsageFallback()

    try:
        yield (
            "event: message_start\n"
            f"data: {_json.dumps({'type': 'message_start', 'message': {'id': request_id, 'type': 'message', 'role': 'assistant', 'content': [], 'model': model, 'usage': {'input_tokens': 0, 'output_tokens': 0}}})}\n\n"
        )

        async for chunk in with_heartbeat(
            MantleClient.invoke_stream(payload, cache_scope=str(token.id)),
            get_settings().STREAM_HEARTBEAT_INTERVAL,
        ):
            if chunk is HEARTBEAT:
                yield 'event: ping\ndata: {"type": "ping"}\n\n'
                continue
            for line in chunk.splitlines():
                if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                    continue
                try:
                    data = _json.loads(line[6:])
                except (ValueError, TypeError):
                    continue

                if data.get("error"):
                    raise RuntimeError("Upstream Bedrock Responses stream failed")

                usage = data.get("usage")
                if usage:
                    usage_fallback.final_usage_seen = True
                    total_prompt_tokens = usage.get(
                        "prompt_tokens", total_prompt_tokens
                    )
                    total_completion_tokens = usage.get(
                        "completion_tokens", total_completion_tokens
                    )
                    cached = extract_cached_tokens_from_chunk(data)
                    if cached is not None:
                        total_cached_tokens = cached
                    cache_write = extract_cache_write_tokens_from_chunk(data)
                    if cache_write is not None:
                        total_cache_write_tokens = cache_write

                choices = data.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                finish_reason = choice.get("finish_reason")
                if finish_reason == "tool_calls":
                    stop_reason = "tool_use"
                elif finish_reason == "length":
                    stop_reason = "max_tokens"

                delta = choice.get("delta") or {}
                usage_fallback.add_output(delta.get("reasoning_content"))
                text = delta.get("content")
                if isinstance(text, str):
                    usage_fallback.add_output(text)
                if isinstance(text, str) and text:
                    if text_block_index is None:
                        text_block_index = next_block_index
                        next_block_index += 1
                        yield (
                            "event: content_block_start\n"
                            f"data: {_json.dumps({'type': 'content_block_start', 'index': text_block_index, 'content_block': {'type': 'text', 'text': ''}})}\n\n"
                        )
                    yield (
                        "event: content_block_delta\n"
                        f"data: {_json.dumps({'type': 'content_block_delta', 'index': text_block_index, 'delta': {'type': 'text_delta', 'text': text}})}\n\n"
                    )

                for tool_call in delta.get("tool_calls") or []:
                    call_index = int(tool_call.get("index", 0))
                    function = tool_call.get("function") or {}
                    buffered = tool_calls.setdefault(
                        call_index, {"id": "", "name": "", "arguments": ""}
                    )
                    if tool_call.get("id"):
                        buffered["id"] = tool_call["id"]
                    if function.get("name"):
                        buffered["name"] = function["name"]
                    if isinstance(function.get("arguments"), str):
                        usage_fallback.add_output(function["arguments"])
                        buffered["arguments"] += function["arguments"]

        if tool_calls:
            stop_reason = "tool_use"

        if text_block_index is not None:
            yield (
                "event: content_block_stop\n"
                f"data: {_json.dumps({'type': 'content_block_stop', 'index': text_block_index})}\n\n"
            )

        # OpenAI may interleave deltas for parallel tool calls. Buffer them and
        # emit complete Anthropic blocks sequentially so block lifecycles never
        # overlap (start → deltas → stop for each index).
        for call_index in sorted(tool_calls):
            tool_call = tool_calls[call_index]
            block_index = next_block_index
            next_block_index += 1
            yield (
                "event: content_block_start\n"
                f"data: {_json.dumps({'type': 'content_block_start', 'index': block_index, 'content_block': {'type': 'tool_use', 'id': tool_call['id'], 'name': tool_call['name'], 'input': {}}})}\n\n"
            )
            if tool_call["arguments"]:
                yield (
                    "event: content_block_delta\n"
                    f"data: {_json.dumps({'type': 'content_block_delta', 'index': block_index, 'delta': {'type': 'input_json_delta', 'partial_json': tool_call['arguments']}})}\n\n"
                )
            yield (
                "event: content_block_stop\n"
                f"data: {_json.dumps({'type': 'content_block_stop', 'index': block_index})}\n\n"
            )
        # Input and cache usage are only known at the end of the stream, so
        # they go here (message_start had zeros); clients that track context
        # and cost read the final message_delta usage.
        final_usage = {
            "input_tokens": max(
                0,
                total_prompt_tokens - total_cached_tokens - total_cache_write_tokens,
            ),
            "output_tokens": total_completion_tokens,
        }
        if total_cached_tokens:
            final_usage["cache_read_input_tokens"] = total_cached_tokens
        if total_cache_write_tokens:
            final_usage["cache_creation_input_tokens"] = total_cache_write_tokens
        yield (
            "event: message_delta\n"
            f"data: {_json.dumps({'type': 'message_delta', 'delta': {'stop_reason': stop_reason}, 'usage': final_usage})}\n\n"
        )
        yield (
            f"event: message_stop\ndata: {_json.dumps({'type': 'message_stop'})}\n\n"
        )

    except Exception as error:
        logger.error(
            "Anthropic→Responses streaming failed: model=%s, error_type=%s",
            model,
            type(error).__name__,
        )
        yield (
            "event: error\n"
            f"data: {_json.dumps({'type': 'error', 'error': {'type': 'server_error', 'message': 'Internal server error'}})}\n\n"
        )
    finally:
        # No usage chunk seen (client left first): bill what was streamed.
        total_prompt_tokens, total_completion_tokens = usage_fallback.resolve(
            total_prompt_tokens, total_completion_tokens, payload
        )
        non_cached_prompt = max(
            0,
            total_prompt_tokens - total_cached_tokens - total_cache_write_tokens,
        )
        background_tasks.create_task(
            record_usage(
                token_id=token.id,
                user_id=token.user_id,
                model=model,
                request_id=request_id,
                prompt_tokens=non_cached_prompt,
                completion_tokens=total_completion_tokens,
                cache_creation_input_tokens=total_cache_write_tokens,
                cache_read_input_tokens=total_cached_tokens,
            ),
            task_name=f"record_usage_{request_id}",
        )

        duration = time.time() - start_time
        logger.info(
            f"Anthropic→Responses streaming finished: duration={round(duration, 3)}s, "
            f"prompt={non_cached_prompt}, completion={total_completion_tokens}"
        )
