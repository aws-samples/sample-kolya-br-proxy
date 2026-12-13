# Pyright cannot model this module's legacy SQLAlchemy Column attributes or
# callback-style background task manager. Remove after their typing migrations.
# pyright: reportGeneralTypeIssues=false, reportArgumentType=false, reportAttributeAccessIssue=false
"""
OpenAI-compatible chat completions endpoint.
"""

import logging
import time
import uuid
from decimal import Decimal
from typing import AsyncGenerator

from botocore.exceptions import ClientError, ParamValidationError
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

import httpx

from app.api.deps import get_current_token_streaming
from app.core.config import get_settings
from app.services.stream_usage_estimate import StreamUsageFallback
from app.core.stream_heartbeat import HEARTBEAT, with_heartbeat
from app.services.openai_gpt_catalog import is_ultrafast
from app.core.database import get_db, session_scope
from app.models.token import APIToken
from app.models.usage import UsageRecord
from app.schemas.openai import (
    ChatCompletionRequest,
    ErrorDetail,
    ErrorResponse,
)
from app.services.background_tasks import BackgroundTaskManager
from app.services.bedrock import (
    BedrockClient,
    get_fallback_models,
    match_allowed_model,
)
from app.services.gemini_client import (
    GeminiClient,
    is_gemini_configured,
    is_gemini_model as _is_gemini_model,
    extract_cached_tokens,
    extract_cached_tokens_from_chunk,
)
from app.services.mantle_client import (
    MantleClient,
    extract_cache_write_tokens as _mantle_extract_cache_write_tokens,
    extract_cache_write_tokens_from_chunk as _mantle_extract_cache_write_tokens_from_chunk,
    extract_cached_tokens as _mantle_extract_cached_tokens,
    extract_cached_tokens_from_chunk as _mantle_extract_cached_tokens_from_chunk,
    ResponsesRequestValidationError,
    validate_responses_cache_markers,
)
from app.services.mantle_models import (
    resolve_responses_model_id,
    select_granted_responses_model,
    should_use_responses_api,
)
from app.core.metrics import emit_request_metrics
from app.services.pricing import ModelPricing
from app.services.translator import (
    RequestTranslator,
    ResponseTranslator,
    map_stop_reason_to_finish_reason,
)

router = APIRouter()
logger = logging.getLogger(__name__)
background_tasks = BackgroundTaskManager()


@router.post("/chat/completions")
async def create_chat_completion(
    request_data: ChatCompletionRequest,
    http_request: Request,
    token: APIToken = Depends(get_current_token_streaming),
):
    """
    Create a chat completion (OpenAI compatible).

    This endpoint accepts OpenAI-format requests and proxies them to AWS Bedrock.
    Supports Bedrock-specific parameters via:
    - Request body fields with bedrock_* prefix
    - Request headers with X-Bedrock-* prefix
    """
    request_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    start_time = time.time()

    # Extract Bedrock-specific parameters from headers (X-Bedrock-* headers)
    # Headers override request body if both are present
    import json

    # Special handling for guardrail headers (combine into guardrail_config)
    guardrail_id = http_request.headers.get("x-bedrock-guardrail-id")
    guardrail_version = http_request.headers.get("x-bedrock-guardrail-version")
    if guardrail_id:
        guardrail_config = {"guardrailIdentifier": guardrail_id}
        if guardrail_version:
            guardrail_config["guardrailVersion"] = guardrail_version
        request_data.bedrock_guardrail_config = guardrail_config
        logger.info(f"Applied guardrail config from headers: {guardrail_config}")

    # Process other Bedrock headers
    for header_name, header_value in http_request.headers.items():
        header_lower = header_name.lower()
        if header_lower.startswith("x-bedrock-"):
            # Skip guardrail headers (already processed)
            if header_lower in [
                "x-bedrock-guardrail-id",
                "x-bedrock-guardrail-version",
            ]:
                continue

            # Map header name to schema field name
            if header_lower == "x-bedrock-trace":
                param_name = "bedrock_trace"
                setattr(request_data, param_name, header_value)
                logger.info(f"Applied Bedrock trace from header: {header_value}")
            elif header_lower == "x-bedrock-additional-fields":
                # Parse JSON for additional fields
                try:
                    parsed_value = json.loads(header_value)
                    request_data.bedrock_additional_model_request_fields = parsed_value
                    logger.info(
                        f"Applied additional model request fields from header: {parsed_value}"
                    )
                except json.JSONDecodeError as e:
                    logger.warning(
                        f"Failed to parse X-Bedrock-Additional-Fields as JSON: {e}"
                    )
            elif header_lower == "x-bedrock-performance-config":
                # Parse JSON for performance config
                try:
                    parsed_value = json.loads(header_value)
                    request_data.bedrock_performance_config = parsed_value
                    logger.info(
                        f"Applied performance config from header: {parsed_value}"
                    )
                except json.JSONDecodeError as e:
                    logger.warning(
                        f"Failed to parse X-Bedrock-Performance-Config as JSON: {e}"
                    )
            elif header_lower == "x-bedrock-prompt-caching":
                # Parse JSON for prompt caching
                try:
                    parsed_value = json.loads(header_value)
                    request_data.bedrock_prompt_caching = parsed_value
                    logger.info(f"Applied prompt caching from header: {parsed_value}")
                except json.JSONDecodeError as e:
                    logger.warning(
                        f"Failed to parse X-Bedrock-Prompt-Caching as JSON: {e}"
                    )
            elif header_lower == "x-bedrock-prompt-variables":
                try:
                    parsed_value = json.loads(header_value)
                    request_data.bedrock_prompt_variables = parsed_value
                    logger.info(f"Applied prompt variables from header: {parsed_value}")
                except json.JSONDecodeError as e:
                    logger.warning(
                        f"Failed to parse X-Bedrock-Prompt-Variables as JSON: {e}"
                    )
            elif header_lower == "x-bedrock-response-field-paths":
                try:
                    parsed_value = json.loads(header_value)
                    request_data.bedrock_additional_model_response_field_paths = (
                        parsed_value
                    )
                    logger.info(
                        f"Applied response field paths from header: {parsed_value}"
                    )
                except json.JSONDecodeError as e:
                    logger.warning(
                        f"Failed to parse X-Bedrock-Response-Field-Paths as JSON: {e}"
                    )
            elif header_lower == "x-bedrock-auto-cache":
                request_data.bedrock_auto_cache = header_value.lower() in (
                    "true",
                    "1",
                    "yes",
                )
            elif header_lower == "x-bedrock-request-metadata":
                try:
                    parsed_value = json.loads(header_value)
                    request_data.bedrock_request_metadata = parsed_value
                    logger.info(f"Applied request metadata from header: {parsed_value}")
                except json.JSONDecodeError as e:
                    logger.warning(
                        f"Failed to parse X-Bedrock-Request-Metadata as JSON: {e}"
                    )

    # Apply token-level prompt cache settings (lower priority than request-level)
    if token.token_metadata:
        meta = token.token_metadata
        if request_data.bedrock_auto_cache is None and "prompt_cache_enabled" in meta:
            request_data.bedrock_auto_cache = meta["prompt_cache_enabled"]
        if request_data.bedrock_cache_ttl is None and "prompt_cache_ttl" in meta:
            request_data.bedrock_cache_ttl = meta["prompt_cache_ttl"]

    # Log request with full details for debugging
    logger.info(
        f"Chat completion request received: model={request_data.model}, "
        f"messages={len(request_data.messages)}, stream={request_data.stream}, "
        f"request_id={request_id}, token_id={token.id}",
    )

    try:
        from sqlalchemy import select
        from app.models.model import Model

        # Check all quota tiers (lifetime, monthly, daily)
        from app.services.quota import enforce_quota

        # Do the quota + model-access reads in a short-lived session that is
        # released before any Bedrock call. The stream below can run for tens of
        # seconds; if we held this connection across it, the pool would be
        # exhausted under load long before Bedrock is reached (the source of the
        # 100-concurrency HTTP 500s). Everything the request needs downstream is
        # copied out as plain values so nothing is read off a closed session.
        async with session_scope() as db:
            await enforce_quota(token, db)

            # Validate model access by querying the models table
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

        # If no models are associated with this token, deny all access
        if not allowed_model_names:
            raise HTTPException(
                status_code=403,
                detail="Token does not have access to any models",
            )

        # GPT: resolve the exact Responses target, then authorize it against the
        # token's grants without widening residency/price scope (see
        # select_granted_responses_model). Other models keep the gateway's
        # existing model-grant compatibility rules.
        responses_model = resolve_responses_model_id(request_data.model)
        if responses_model is not None:
            granted_model = select_granted_responses_model(
                responses_model, allowed_model_names
            )
        else:
            granted_model = match_allowed_model(request_data.model, allowed_model_names)
        if granted_model is None:
            raise HTTPException(
                status_code=403,
                detail=f"Token does not have access to model: {responses_model or request_data.model}. Allowed models: {allowed_model_names}",
            )

        use_responses = responses_model is not None and should_use_responses_api(
            granted_model
        )
        request_data.model = granted_model

        # Route Gemini models to Google API directly
        if _is_gemini_model(request_data.model):
            return await _handle_gemini_request(
                request_data=request_data,
                request_id=request_id,
                token=token,
                start_time=start_time,
            )

        # GPT routing is automatic: canonical IDs use Mantle Responses and
        # US/Global profiles use Runtime Responses. Never Converse, which
        # would discard explicit prompt-cache markers.
        if use_responses:
            return await _handle_mantle_request(
                request_data=request_data,
                request_id=request_id,
                token=token,
                start_time=start_time,
            )

        # Get singleton Bedrock client
        bedrock_client = BedrockClient.get_instance()

        # Translate request
        bedrock_request = await RequestTranslator.openai_to_bedrock(request_data)
        bedrock_request.cache_scope = str(token.id)

        # Handle streaming
        if request_data.stream:
            return StreamingResponse(
                stream_chat_completion(
                    request_id=request_id,
                    model=request_data.model,
                    bedrock_request=bedrock_request,
                    bedrock_client=bedrock_client,
                    token=token,
                    start_time=start_time,
                    http_request=http_request,
                    cache_ttl=request_data.bedrock_cache_ttl
                    or get_settings().PROMPT_CACHE_TTL,
                    allowed_model_names=allowed_model_names,
                ),
                media_type="text/event-stream",
            )

        # Non-streaming response
        bedrock_response = await bedrock_client.invoke(
            request_data.model, bedrock_request
        )

        # Translate response
        openai_response = ResponseTranslator.bedrock_to_openai(
            bedrock_response, request_data.model, request_id
        )

        # Extract cache token counts from bedrock response
        cache_creation_tokens = bedrock_response.usage.cache_creation_input_tokens or 0
        cache_read_tokens = bedrock_response.usage.cache_read_input_tokens or 0

        # Determine effective cache TTL for pricing
        effective_cache_ttl = (
            request_data.bedrock_cache_ttl or get_settings().PROMPT_CACHE_TTL
        )

        # Record usage asynchronously (don't block response)
        background_tasks.create_task(
            record_usage(
                token_id=token.id,
                user_id=token.user_id,
                model=request_data.model,
                request_id=request_id,
                prompt_tokens=openai_response.usage.prompt_tokens,
                completion_tokens=openai_response.usage.completion_tokens,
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
            f"Chat completion successful: request_id={request_id}, "
            f"duration={round(duration, 3)}s, "
            f"prompt={openai_response.usage.prompt_tokens}, "
            f"completion={openai_response.usage.completion_tokens}"
            f"{cache_info}"
        )

        await emit_request_metrics(
            endpoint="/v1/chat/completions",
            model=request_data.model,
            duration_s=round(duration, 3),
            input_tokens=openai_response.usage.prompt_tokens,
            output_tokens=openai_response.usage.completion_tokens,
            status_code=200,
            is_streaming=False,
            cache_write_tokens=cache_creation_tokens,
            cache_read_tokens=cache_read_tokens,
        )

        return openai_response

    except HTTPException:
        raise
    except ResponsesRequestValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (ValueError, ParamValidationError) as e:
        logger.error(
            "Invalid request",
            extra={
                "request_id": request_id,
                "error": str(e),
                "model": request_data.model,
            },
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
            "ModelNotReadyException": 503,
            "ServiceUnavailableException": 503,
        }
        safe_messages = {
            "ValidationException": "Invalid request parameters",
            "AccessDeniedException": "Access denied to the requested model",
            "ThrottlingException": "Rate limit exceeded, please retry later",
            "ModelNotReadyException": "Model is temporarily unavailable",
            "ServiceUnavailableException": "Service temporarily unavailable",
        }
        status_code = status_map.get(error_code, 502)
        raise HTTPException(
            status_code=status_code,
            detail=safe_messages.get(error_code, "Upstream service error"),
        )
    except Exception as e:
        logger.error(
            f"Chat completion failed: model={request_data.model}, request_id={request_id}, error={e}",
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail="Internal server error processing chat completion",
        )


async def _handle_gemini_request(
    request_data: ChatCompletionRequest,
    request_id: str,
    token: APIToken,
    start_time: float,
):
    """
    Forward a chat completion request to Google Gemini native API.

    Converts OpenAI-format payload to Gemini GenerateContentRequest internally;
    all bedrock_* and OpenAI-only fields are ignored by the converter.
    """
    if not is_gemini_configured():
        raise HTTPException(
            status_code=503,
            detail="Gemini API is not configured on this server",
        )

    payload = request_data.model_dump(exclude_none=True)

    if request_data.stream:
        return StreamingResponse(
            stream_gemini_completion(
                payload=payload,
                request_id=request_id,
                model=request_data.model,
                token=token,
                start_time=start_time,
            ),
            media_type="text/event-stream",
        )

    # Non-streaming
    try:
        response_data = await GeminiClient.invoke(payload)
    except httpx.HTTPStatusError as e:
        logger.error(f"Gemini API error: {e}")
        raise HTTPException(
            status_code=e.response.status_code,
            detail=f"Gemini API error: status {e.response.status_code}",
        )

    # Extract usage including cached tokens for auto-cache billing
    usage = response_data.get("usage", {})
    prompt_tokens = usage.get("prompt_tokens", 0)
    completion_tokens = usage.get("completion_tokens", 0)
    cached_tokens = extract_cached_tokens(response_data)
    # Gemini reports prompt_tokens as total including cached; adjust to non-cached only
    non_cached_prompt = max(0, prompt_tokens - cached_tokens)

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
    cache_info = f", cached={cached_tokens}" if cached_tokens else ""
    logger.info(
        f"Gemini completion successful: request_id={request_id}, "
        f"duration={round(duration, 3)}s, "
        f"prompt={non_cached_prompt}, completion={completion_tokens}{cache_info}"
    )

    return response_data


async def stream_gemini_completion(
    payload: dict,
    request_id: str,
    model: str,
    token: APIToken,
    start_time: float,
) -> AsyncGenerator[str, None]:
    """
    Stream a Gemini completion via the native streamGenerateContent API.

    GeminiClient.invoke_stream yields OpenAI-format SSE chunks; we forward them
    verbatim and extract usage from any chunk that carries a usage object.
    """
    import json as _json

    settings = get_settings()
    total_prompt_tokens = 0
    total_completion_tokens = 0
    total_cached_tokens = 0
    last_heartbeat = time.time()

    try:
        async for chunk in with_heartbeat(
            GeminiClient.invoke_stream(payload), settings.STREAM_HEARTBEAT_INTERVAL
        ):
            if chunk is HEARTBEAT:
                yield ": heartbeat\n\n"
                last_heartbeat = time.time()
                continue
            current_time = time.time()

            # Send heartbeat if idle too long
            if current_time - last_heartbeat > settings.STREAM_HEARTBEAT_INTERVAL:
                yield ": heartbeat\n\n"
                last_heartbeat = current_time

            # Forward OpenAI-format SSE chunk produced by invoke_stream
            yield chunk
            last_heartbeat = current_time

            # Extract usage for billing (appears on the final content chunk)
            for line in chunk.splitlines():
                if line.startswith("data: ") and line.strip() != "data: [DONE]":
                    try:
                        data = _json.loads(line[6:])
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
                    except Exception:
                        pass

    except httpx.HTTPStatusError as e:
        logger.error(
            f"Gemini stream error: model={model}, request_id={request_id}, "
            f"status={e.response.status_code}",
            exc_info=True,
        )
        error_response = ErrorResponse(
            error=ErrorDetail(
                message=f"Gemini API error: status {e.response.status_code}",
                type="server_error",
                code=str(e.response.status_code),
            )
        )
        yield f"data: {error_response.model_dump_json()}\n\n"
    except Exception as e:
        logger.error(
            f"Gemini streaming failed: model={model}, request_id={request_id}, error={e}",
            exc_info=True,
        )
        error_response = ErrorResponse(
            error=ErrorDetail(
                message="Internal server error",
                type="server_error",
                code="internal_error",
            )
        )
        yield f"data: {error_response.model_dump_json()}\n\n"

    # Adjust prompt tokens to exclude cached
    non_cached_prompt = max(0, total_prompt_tokens - total_cached_tokens)

    # Record usage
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
    cache_info = f", cached={total_cached_tokens}" if total_cached_tokens else ""
    logger.info(
        f"Gemini streaming successful: request_id={request_id}, "
        f"duration={round(duration, 3)}s, "
        f"prompt={non_cached_prompt}, completion={total_completion_tokens}{cache_info}"
    )


async def _handle_mantle_request(
    request_data: ChatCompletionRequest,
    request_id: str,
    token: APIToken,
    start_time: float,
):
    """
    Forward a chat completion request to AWS mantle (OpenAI models).

    Converts the OpenAI ChatCompletions payload to the Responses API internally;
    the request is routed (and SigV4-signed) to the model's region automatically.
    """
    payload = request_data.model_dump(exclude_none=True)
    # Validate before constructing StreamingResponse so invalid requests return
    # HTTP 400 rather than a successful SSE stream containing an error event.
    validate_responses_cache_markers(payload)

    if request_data.stream:
        return StreamingResponse(
            stream_mantle_completion(
                payload=payload,
                request_id=request_id,
                model=request_data.model,
                token=token,
                start_time=start_time,
            ),
            media_type="text/event-stream",
        )

    # Non-streaming
    try:
        response_data = await MantleClient.invoke(payload, cache_scope=str(token.id))
    except httpx.HTTPStatusError as e:
        logger.error(
            "Bedrock Responses API error: model=%s, status=%s",
            request_data.model,
            e.response.status_code,
        )
        raise HTTPException(
            status_code=e.response.status_code,
            detail=f"Bedrock Responses API error: status {e.response.status_code}",
        )

    # Extract usage including cached tokens for billing.
    usage = response_data.get("usage", {})
    prompt_tokens = usage.get("prompt_tokens", 0)
    completion_tokens = usage.get("completion_tokens", 0)
    cached_tokens = _mantle_extract_cached_tokens(response_data)
    cache_write_tokens = _mantle_extract_cache_write_tokens(response_data)
    # Responses input_tokens includes read, write, and uncached categories.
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
            # Bill the tier AWS reports it served; fall back to the request.
            service_tier=response_data.get("service_tier") or request_data.service_tier,
        ),
        task_name=f"record_usage_{request_id}",
    )

    duration = time.time() - start_time
    cache_info = ""
    if cache_write_tokens:
        cache_info += f", cache_write={cache_write_tokens}"
    if cached_tokens:
        cache_info += f", cached={cached_tokens}"
    logger.info(
        f"Responses completion successful: duration={round(duration, 3)}s, "
        f"prompt={non_cached_prompt}, completion={completion_tokens}{cache_info}"
    )

    return response_data


async def stream_mantle_completion(
    payload: dict,
    request_id: str,
    model: str,
    token: APIToken,
    start_time: float,
) -> AsyncGenerator[str, None]:
    """
    Stream a mantle (OpenAI) completion via the Responses API.

    MantleClient.invoke_stream yields OpenAI-format SSE chunks; we forward them
    verbatim and extract usage from any chunk that carries a usage object.
    """
    import json as _json

    settings = get_settings()
    total_prompt_tokens = 0
    total_completion_tokens = 0
    total_cached_tokens = 0
    total_cache_write_tokens = 0
    served_tier = payload.get("service_tier")
    last_heartbeat = time.time()
    usage_fallback = StreamUsageFallback()

    try:
        async for chunk in with_heartbeat(
            MantleClient.invoke_stream(payload, cache_scope=str(token.id)),
            settings.STREAM_HEARTBEAT_INTERVAL,
        ):
            if chunk is HEARTBEAT:
                yield ": heartbeat\n\n"
                last_heartbeat = time.time()
                continue
            current_time = time.time()

            # Send heartbeat if idle too long
            if current_time - last_heartbeat > settings.STREAM_HEARTBEAT_INTERVAL:
                yield ": heartbeat\n\n"
                last_heartbeat = current_time

            # Extract usage before yielding so disconnects at the final chunk
            # cannot skip billing in the finally block.
            for line in chunk.splitlines():
                if line.startswith("data: ") and line.strip() != "data: [DONE]":
                    try:
                        data = _json.loads(line[6:])
                        if data.get("service_tier"):
                            served_tier = data["service_tier"]
                        for choice in data.get("choices") or []:
                            delta = choice.get("delta") or {}
                            usage_fallback.add_output(delta.get("content"))
                            usage_fallback.add_output(delta.get("reasoning_content"))
                            for call in delta.get("tool_calls") or []:
                                usage_fallback.add_output(
                                    (call.get("function") or {}).get("arguments")
                                )
                        usage = data.get("usage")
                        if usage:
                            usage_fallback.final_usage_seen = True
                            total_prompt_tokens = usage.get(
                                "prompt_tokens", total_prompt_tokens
                            )
                            total_completion_tokens = usage.get(
                                "completion_tokens", total_completion_tokens
                            )
                            cached = _mantle_extract_cached_tokens_from_chunk(data)
                            if cached is not None:
                                total_cached_tokens = cached
                            cache_write = _mantle_extract_cache_write_tokens_from_chunk(
                                data
                            )
                            if cache_write is not None:
                                total_cache_write_tokens = cache_write
                    except Exception:
                        pass

            # Forward OpenAI-format SSE chunk produced by invoke_stream.
            yield chunk
            last_heartbeat = current_time

    except httpx.HTTPStatusError as e:
        logger.error(
            "Responses stream error: model=%s, status=%s",
            model,
            e.response.status_code,
        )
        error_response = ErrorResponse(
            error=ErrorDetail(
                message=f"Bedrock Responses API error: status {e.response.status_code}",
                type="server_error",
                code=str(e.response.status_code),
            )
        )
        yield f"data: {error_response.model_dump_json()}\n\n"
    except Exception as error:
        logger.error(
            "Responses streaming failed: model=%s, error_type=%s",
            model,
            type(error).__name__,
        )
        error_response = ErrorResponse(
            error=ErrorDetail(
                message="Internal server error",
                type="server_error",
                code="internal_error",
            )
        )
        yield f"data: {error_response.model_dump_json()}\n\n"

    finally:
        # Record usage even when the downstream client closes the generator at
        # a yielded chunk after upstream usage has already been parsed. If the
        # usage chunk never came, bill what was streamed.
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
                service_tier=served_tier,
            ),
            task_name=f"record_usage_{request_id}",
        )

        duration = time.time() - start_time
        cache_info = ""
        if total_cache_write_tokens:
            cache_info += f", cache_write={total_cache_write_tokens}"
        if total_cached_tokens:
            cache_info += f", cached={total_cached_tokens}"
        logger.info(
            f"Responses streaming finished: duration={round(duration, 3)}s, "
            f"prompt={non_cached_prompt}, "
            f"completion={total_completion_tokens}{cache_info}"
        )


async def stream_chat_completion(
    request_id: str,
    model: str,
    bedrock_request,
    bedrock_client: BedrockClient,
    token: APIToken,
    start_time: float,
    http_request: Request | None = None,
    cache_ttl: str | None = None,
    allowed_model_names: list[str] | None = None,
) -> AsyncGenerator[str, None]:
    """
    Stream chat completion responses with heartbeat to keep connection alive.

    Args:
        request_id: Unique request ID
        model: Model name
        bedrock_request: Bedrock format request
        bedrock_client: Bedrock client instance
        token: API token
        start_time: Request start time
        http_request: Original HTTP request (for disconnect detection)
        cache_ttl: Effective cache TTL for pricing calculation
        allowed_model_names: Token's allowed models (for failover)

    Yields:
        SSE formatted response chunks
    """
    settings = get_settings()
    ttft: float | None = None
    total_input_tokens = 0
    total_output_tokens = 0
    total_cache_creation_tokens = 0
    total_cache_read_tokens = 0
    total_cache_write_1h_tokens: int | None = None
    last_heartbeat = time.time()
    client_disconnected = False
    usage_recorded = False
    usage_fallback = StreamUsageFallback()

    def _record_stream_usage():
        """Record usage once, from the tokens seen so far.

        Runs from ``finally`` so tokens are still accounted when the stream
        aborts mid-way (client disconnect or an exception after Bedrock has
        already produced — and been charged for — tokens). Idempotent via the
        ``usage_recorded`` guard so the normal and error paths don't double
        count.
        """
        nonlocal usage_recorded, total_input_tokens, total_output_tokens
        if usage_recorded:
            return
        # The final usage event may never have arrived (client disconnected
        # just before it); bill what was streamed rather than nothing.
        total_input_tokens, total_output_tokens = usage_fallback.resolve(
            total_input_tokens, total_output_tokens, bedrock_request
        )
        if not any(
            (
                total_input_tokens,
                total_output_tokens,
                total_cache_creation_tokens,
                total_cache_read_tokens,
            )
        ):
            # Nothing consumed (e.g. failure before message_start) → skip.
            return
        usage_recorded = True
        background_tasks.create_task(
            record_usage(
                token_id=token.id,
                user_id=token.user_id,
                model=model,
                request_id=request_id,
                prompt_tokens=total_input_tokens,
                completion_tokens=total_output_tokens,
                cache_creation_input_tokens=total_cache_creation_tokens,
                cache_read_input_tokens=total_cache_read_tokens,
                cache_ttl=cache_ttl if total_cache_creation_tokens else None,
                cache_write_1h_tokens=total_cache_write_1h_tokens,
            ),
            task_name=f"record_usage_{request_id}",
        )

    # Track tool use state for streaming
    tool_use_blocks = {}  # {index: {"id": ..., "name": ..., "input": ""}}
    thinking_blocks = set()  # indices of thinking content blocks to skip
    stop_reason = None  # captured from message_delta (Converse maps here too)
    finish_sent = False  # whether the finish_reason chunk was already emitted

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
                yield ": heartbeat\n\n"
                last_heartbeat = time.time()
                continue
            # Emit x-actual-model SSE comment on Level 2 degradation
            if event.actual_model and not actual_model_emitted:
                yield f": x-actual-model {event.actual_model}\n\n"
                actual_model_emitted = True
            # Check client disconnect (throttled to avoid overhead on every chunk)
            current_time = time.time()
            if http_request and current_time - last_heartbeat > 1.0:
                if await http_request.is_disconnected():
                    client_disconnected = True
                    logger.info(
                        "Client disconnected, stopping Bedrock stream",
                        extra={"request_id": request_id},
                    )
                    break

            # Send heartbeat comment if no data for a while (keeps connection alive)
            if current_time - last_heartbeat > settings.STREAM_HEARTBEAT_INTERVAL:
                try:
                    yield ": heartbeat\n\n"
                except (BrokenPipeError, ConnectionResetError) as conn_err:
                    logger.warning(
                        "Client disconnected during heartbeat",
                        extra={"request_id": request_id, "error": str(conn_err)},
                    )
                    return
                last_heartbeat = current_time

            # Handle different event types
            if event.type == "message_start":
                # Anthropic InvokeModel streams input_tokens in message_start
                if event.usage:
                    total_input_tokens = event.usage.input_tokens or 0
                    total_cache_creation_tokens = (
                        event.usage.cache_creation_input_tokens or 0
                    )
                    total_cache_read_tokens = event.usage.cache_read_input_tokens or 0
                    if event.usage.cache_creation_1h_input_tokens is not None:
                        total_cache_write_1h_tokens = (
                            event.usage.cache_creation_1h_input_tokens
                        )

            elif event.type == "content_block_start":
                # Track content block start
                if event.index is not None:
                    if event.content_block and event.content_block.type == "thinking":
                        # Its deltas stream as reasoning_content.
                        thinking_blocks.add(event.index)
                        continue
                    if event.content_block and event.content_block.type == "tool_use":
                        # Initialize tool use block
                        tool_use_blocks[event.index] = {
                            "id": event.content_block.id or f"call_{event.index}",
                            "name": event.content_block.name or "",
                            "input": "",
                        }
                        # Send tool call start
                        chunk = ResponseTranslator.create_stream_chunk(
                            request_id=request_id,
                            model=model,
                            tool_calls=[
                                {
                                    "index": event.index,
                                    "id": tool_use_blocks[event.index]["id"],
                                    "type": "function",
                                    "function": {
                                        "name": tool_use_blocks[event.index]["name"],
                                        "arguments": "",
                                    },
                                }
                            ],
                        )
                        yield chunk
                        last_heartbeat = current_time

            elif event.type == "content_block_delta":
                # Thinking (Claude) and reasoning (Converse) stream as
                # reasoning_content; signatures stay server-side.
                reasoning_text = None
                if event.delta:
                    if event.index is not None and event.index in thinking_blocks:
                        reasoning_text = event.delta.get("thinking")
                    else:
                        reasoning_text = event.delta.get("reasoning")
                if reasoning_text is not None or (
                    event.index is not None and event.index in thinking_blocks
                ):
                    if reasoning_text:
                        usage_fallback.add_output(reasoning_text)
                        if ttft is None:
                            ttft = time.time() - start_time
                        yield ResponseTranslator.create_stream_chunk(
                            request_id=request_id,
                            model=model,
                            reasoning_content=reasoning_text,
                        )
                        last_heartbeat = current_time
                    continue
                # Measure time to first content token
                if ttft is None:
                    ttft = time.time() - start_time
                # Stream content delta
                if event.delta and "text" in event.delta:
                    usage_fallback.add_output(event.delta["text"])
                    chunk = ResponseTranslator.create_stream_chunk(
                        request_id=request_id,
                        model=model,
                        delta_content=event.delta["text"],
                    )
                    yield chunk
                    last_heartbeat = current_time  # Reset heartbeat on data
                elif event.delta and "partial_json" in event.delta:
                    # Tool use input delta
                    if event.index is not None and event.index in tool_use_blocks:
                        partial_json = event.delta["partial_json"]
                        usage_fallback.add_output(partial_json)
                        tool_use_blocks[event.index]["input"] += partial_json
                        # Send tool call arguments delta
                        chunk = ResponseTranslator.create_stream_chunk(
                            request_id=request_id,
                            model=model,
                            tool_calls=[
                                {
                                    "index": event.index,
                                    "function": {"arguments": partial_json},
                                }
                            ],
                        )
                        yield chunk
                        last_heartbeat = current_time

            elif event.type == "content_block_stop":
                # Content block finished
                if event.index is not None and event.index in thinking_blocks:
                    thinking_blocks.discard(event.index)
                    continue

            elif event.type == "message_delta":
                # Anthropic InvokeModel sends output tokens here. ConverseStream
                # sends both input and output tokens in its trailing metadata,
                # which the Bedrock adapter also maps to message_delta.
                if event.usage:
                    if event.usage.output_tokens is not None:
                        usage_fallback.final_usage_seen = True
                    total_input_tokens = event.usage.input_tokens or total_input_tokens
                    total_output_tokens = (
                        event.usage.output_tokens or total_output_tokens
                    )
                    total_cache_creation_tokens = (
                        event.usage.cache_creation_input_tokens
                        or total_cache_creation_tokens
                    )
                    total_cache_read_tokens = (
                        event.usage.cache_read_input_tokens or total_cache_read_tokens
                    )
                # Map stop_reason. Converse maps its ``messageStop`` here too,
                # and the trailing ``metadata`` event also arrives as a
                # message_delta (with no delta) — don't let it clobber a
                # stop_reason we already captured.
                new_stop_reason = (
                    event.delta.get("stop_reason") if event.delta else None
                )
                if new_stop_reason:
                    # Keep the raw Bedrock stop_reason; it's mapped to a
                    # spec-valid OpenAI finish_reason only at emission time.
                    stop_reason = new_stop_reason

            elif event.type == "message_stop":
                finish_reason = map_stop_reason_to_finish_reason(
                    stop_reason or ("tool_use" if tool_use_blocks else None)
                )
                chunk = ResponseTranslator.create_stream_chunk(
                    request_id=request_id,
                    model=model,
                    finish_reason=finish_reason,
                )
                yield chunk
                finish_sent = True

        if not client_disconnected:
            # Converse streams (runtime backend) don't surface a message_stop
            # event, so the finish_reason chunk isn't emitted inside the loop.
            # Send it here so OpenAI clients (e.g. pi) don't error with
            # "Stream ended without finish_reason".
            if not finish_sent:
                finish_reason = map_stop_reason_to_finish_reason(
                    stop_reason or ("tool_use" if tool_use_blocks else None)
                )
                yield ResponseTranslator.create_stream_chunk(
                    request_id=request_id,
                    model=model,
                    finish_reason=finish_reason,
                )

            # Send usage chunk before done marker (OpenAI spec)
            yield ResponseTranslator.create_stream_usage_chunk(
                request_id=request_id,
                model=model,
                prompt_tokens=total_input_tokens,
                completion_tokens=total_output_tokens,
                cache_creation_input_tokens=total_cache_creation_tokens,
                cache_read_input_tokens=total_cache_read_tokens,
            )

            # Send done marker
            yield ResponseTranslator.create_stream_done()

        duration = time.time() - start_time
        cache_info = ""
        if total_cache_creation_tokens:
            cache_info += f", cache_write={total_cache_creation_tokens}"
        if total_cache_read_tokens:
            cache_info += f", cache_read={total_cache_read_tokens}"
        status = (
            "aborted (client disconnected)" if client_disconnected else "successful"
        )
        logger.info(
            f"Streaming chat completion {status}: request_id={request_id}, "
            f"duration={round(duration, 3)}s, "
            f"prompt={total_input_tokens}, "
            f"completion={total_output_tokens}"
            f"{cache_info}"
        )

        await emit_request_metrics(
            endpoint="/v1/chat/completions",
            model=model,
            duration_s=round(duration, 3),
            input_tokens=total_input_tokens,
            output_tokens=total_output_tokens,
            status_code=200,
            is_streaming=True,
            ttft_s=round(ttft, 3) if ttft is not None else None,
            cache_write_tokens=total_cache_creation_tokens,
            cache_read_tokens=total_cache_read_tokens,
        )

    except ClientError as e:
        error_code = e.response.get("Error", {}).get("Code", "Unknown")
        error_message = e.response.get("Error", {}).get("Message", "")
        logger.error(
            f"Bedrock streaming error: model={model}, request_id={request_id}, "
            f"code={error_code}, message={error_message}",
        )
        safe_messages = {
            "ValidationException": "Invalid request parameters",
            "AccessDeniedException": "Access denied to the requested model",
            "ThrottlingException": "Rate limit exceeded, please retry later",
            "ModelNotReadyException": "Model is temporarily unavailable",
            "ServiceUnavailableException": "Service temporarily unavailable",
        }
        error_response = ErrorResponse(
            error=ErrorDetail(
                message=safe_messages.get(error_code, "Upstream service error"),
                type=error_code,
                code=error_code,
            )
        )
        yield f"data: {error_response.model_dump_json()}\n\n"
    except Exception as e:
        logger.error(
            f"Streaming failed: model={model}, request_id={request_id}, error={e}",
            exc_info=True,
        )
        error_response = ErrorResponse(
            error=ErrorDetail(
                message="Internal server error",
                type="server_error",
                code="internal_error",
            )
        )
        yield f"data: {error_response.model_dump_json()}\n\n"
    finally:
        # Record usage for tokens already consumed on every exit path —
        # normal completion, client disconnect, or a mid-stream error after
        # Bedrock produced tokens. Idempotent, so the success path (which also
        # reaches here) records exactly once.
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
    cache_ttl: str | None = None,
    service_tier: str | None = None,
    cache_write_1h_tokens: int | None = None,
):
    """
    Record usage to database.

    Args:
        token_id: API token ID
        user_id: User ID
        model: Model name
        request_id: Request ID
        prompt_tokens: Number of prompt tokens (excludes cache tokens)
        completion_tokens: Number of completion tokens
        cache_creation_input_tokens: Tokens written to prompt cache
        cache_read_input_tokens: Tokens read from prompt cache
        cache_ttl: Cache TTL for write pricing ("5m" → 1.25x, "1h" → 2.0x)
        service_tier: Tier that served the request ("ultrafast" bills the
            model-card Ultrafast rates; anything else bills Standard)
        cache_write_1h_tokens: Cache-write tokens Bedrock reports at the 1h
            TTL; overrides cache_ttl for write pricing when given
    """
    # Create new db session for background task
    async for db in get_db():
        try:
            # Calculate cost using actual model pricing from the database.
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
                    service_tier=service_tier,
                    cache_write_1h_tokens=cache_write_1h_tokens,
                )
                if is_ultrafast(service_tier):
                    note = "service_tier=ultrafast"
            except ValueError as e:
                cost_usd = Decimal("0.0000")
                note = "pricing_missing"
                logger.error(
                    f"Pricing not available for model {model}, "
                    f"recording usage with cost_usd=0: {e}",
                    extra={"request_id": request_id, "model": model},
                )

            # Create usage record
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
        break  # Only use first session
