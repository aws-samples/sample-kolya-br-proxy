"""
Google Gemini API client service.

Uses the native Gemini generateContent / streamGenerateContent API.
Supports two backends:
  1. AI Studio (personal API key) — generativelanguage.googleapis.com
  2. Vertex AI (GCP service account) — {region}-aiplatform.googleapis.com

Converts OpenAI-format requests to Gemini native format and responses back,
so the rest of the pipeline (chat.py, usage recording) remains unchanged.
"""

import asyncio
import json
import logging
import re
import time
import uuid
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# Google Gemini API base URL (v1beta) — AI Studio
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

# --- Vertex AI token cache ---

_vertex_cache: Dict[str, Any] = {
    "credentials": None,
    "token": None,
    "expires_at": 0,
}
_vertex_lock = asyncio.Lock()


async def _get_vertex_access_token() -> str:
    """Get an OAuth2 access token via Application Default Credentials (ADC).

    Credentials object is cached and reused; only .refresh() is called on
    expiry.  The refresh is run in a thread to avoid blocking the event loop.
    An asyncio.Lock prevents thundering-herd duplicate refreshes.
    """
    now = time.time()
    if _vertex_cache["token"] and now < _vertex_cache["expires_at"] - 60:
        return _vertex_cache["token"]

    async with _vertex_lock:
        now = time.time()
        if _vertex_cache["token"] and now < _vertex_cache["expires_at"] - 60:
            return _vertex_cache["token"]

        import google.auth
        import google.auth.transport.requests

        creds = _vertex_cache["credentials"]
        if creds is None:
            creds, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-platform"]
            )
            _vertex_cache["credentials"] = creds

        request_obj = google.auth.transport.requests.Request()
        await asyncio.to_thread(creds.refresh, request_obj)

        _vertex_cache["token"] = creds.token
        _vertex_cache["expires_at"] = (
            creds.expiry.timestamp() if creds.expiry else now + 3600
        )
        return _vertex_cache["token"]


def _vertex_url(project: str, region: str, model_id: str, method: str) -> str:
    """Build Vertex AI Gemini endpoint URL."""
    return (
        f"https://{region}-aiplatform.googleapis.com/v1/"
        f"projects/{project}/locations/{region}/"
        f"publishers/google/models/{model_id}:{method}"
    )


# --- Shared helpers ---


def is_gemini_configured() -> bool:
    """Return True if either AI Studio or Vertex AI is configured."""
    settings = get_settings()
    return bool(settings.GEMINI_API_KEY or settings.GCP_PROJECT_ID)


async def build_gemini_url_and_headers(
    model_id: str, method: str
) -> Tuple[str, Dict[str, str]]:
    """Return (url, extra_headers) for AI Studio or Vertex AI."""
    settings = get_settings()
    if settings.GCP_PROJECT_ID:
        url = _vertex_url(
            settings.GCP_PROJECT_ID, settings.GCP_REGION, model_id, method
        )
        token = await _get_vertex_access_token()
        return url, {"Authorization": f"Bearer {token}"}
    # Send the key as a header, not a ?key= query parameter: URLs end up in
    # httpx/proxy access logs, headers do not.
    url = f"{GEMINI_BASE_URL}/{model_id}:{method}"
    return url, {"x-goog-api-key": settings.GEMINI_API_KEY or ""}


# Gemini finishReason → OpenAI finish_reason
_FINISH_REASON_MAP: Dict[str, str] = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
    "MALFORMED_FUNCTION_CALL": "stop",
    "OTHER": "stop",
}


def is_gemini_model(model: str) -> bool:
    """Return True if model should be routed to Google Gemini API."""
    return model.startswith("gemini-") or model.startswith("models/gemini-")


def _make_friendly_name(model_id: str, display_name: str) -> str:
    """Build a clean friendly name from Google's displayName."""
    if display_name:
        return display_name
    parts = model_id.replace("gemini-", "").split("-")
    return "Gemini " + " ".join(p.capitalize() for p in parts)


_EXCLUDED_KEYWORDS = ("embed", "aqa", "retrieval")


def _format_model_entry(model_id: str, display_name: str) -> Optional[Dict]:
    """Validate and format a Gemini model ID into a UI-compatible dict.

    Returns None if the model should be filtered out (non-Gemini-2+, embedding, etc).
    """
    m = re.match(r"gemini-([0-9]+)", model_id)
    # pi-lens-ignore: unchecked-numeric-parse-python -- group is [0-9]+ by regex
    if not m or int(m.group(1)) < 2:
        return None
    if any(kw in model_id for kw in _EXCLUDED_KEYWORDS):
        return None
    friendly_name = _make_friendly_name(model_id, display_name)
    return {
        "model_id": model_id,
        "model_name": friendly_name,
        "friendly_name": friendly_name,
        "provider": "google",
        "is_cross_region": False,
        "cross_region_type": None,
        "streaming_supported": True,
    }


# ---------------------------------------------------------------------------
# Request conversion: OpenAI format → Gemini native
# ---------------------------------------------------------------------------

# Gemini 3 and later reject a function-call turn sent back without the
# thoughtSignature the model returned. Google documents this placeholder for
# turns whose real signature is not available; it costs some reasoning
# quality, so real signatures (round-tripped via extra_content) win.
_THOUGHT_SIGNATURE_PLACEHOLDER = "skip_thought_signature_validator"


def _requires_thought_signatures(model: str) -> bool:
    match = re.search(r"gemini-([0-9]+)", model or "")
    # pi-lens-ignore: unchecked-numeric-parse-python -- group is [0-9]+ by regex
    return bool(match) and int(match.group(1)) >= 3


def _tool_call_thought_signature(tool_call: Dict[str, Any]) -> Optional[str]:
    """Signature a client echoes back, in Google's OpenAI-compatible shape."""
    extra = tool_call.get("extra_content")
    google = extra.get("google") if isinstance(extra, dict) else None
    signature = google.get("thought_signature") if isinstance(google, dict) else None
    return signature if isinstance(signature, str) and signature else None


def _content_part_to_gemini(part: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a single OpenAI ContentPart dict to a Gemini Part dict."""
    ptype = part.get("type")
    if ptype == "text":
        return {"text": part.get("text", "")}
    if ptype == "image_url":
        url = (part.get("image_url") or {}).get("url", "")
        if url.startswith("data:"):
            # data:<mimeType>;base64,<data>
            header, _, b64 = url.partition(",")
            mime = header[5:].split(";")[0]  # strip "data:" and ";base64"
            return {"inlineData": {"mimeType": mime, "data": b64}}
        # Regular URL → fileData (infer MIME from extension)
        mime = "image/jpeg"
        for ext, m in [
            (".png", "image/png"),
            (".webp", "image/webp"),
            (".gif", "image/gif"),
            (".bmp", "image/bmp"),
        ]:
            if url.lower().endswith(ext):
                mime = m
                break
        return {"fileData": {"mimeType": mime, "fileUri": url}}
    # Unknown type — best-effort text fallback
    return {"text": str(part.get("text", ""))}


def _msg_content_to_parts(content: Any) -> List[Dict[str, Any]]:
    """Convert an OpenAI message content value (str or list) to Gemini parts."""
    if content is None:
        return []
    if isinstance(content, str):
        return [{"text": content}] if content else []
    if isinstance(content, list):
        return [_content_part_to_gemini(p) for p in content if isinstance(p, dict)]
    return [{"text": str(content)}]


def _openai_messages_to_gemini(
    messages: List[Dict[str, Any]],
    model: str = "",
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Convert OpenAI messages array to Gemini (systemInstruction, contents).

    Roles:
      system     → systemInstruction.parts
      user       → contents entry with role "user"
      assistant  → contents entry with role "model"
                   (tool_calls → functionCall parts, with their thoughtSignature)
      tool       → contents entry with role "user" and functionResponse parts
                   (consecutive tool messages are merged into one user turn)
    """
    needs_signature = _requires_thought_signatures(model)
    # Pre-build tool_call_id → function_name map from assistant messages
    tc_id_to_name: Dict[str, str] = {}
    for msg in messages:
        for tc in msg.get("tool_calls") or []:
            fn_name = (tc.get("function") or {}).get("name", "")
            tc_id_to_name[tc.get("id", "")] = fn_name

    system_parts: List[Dict[str, Any]] = []
    contents: List[Dict[str, Any]] = []

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content")
        tool_calls = msg.get("tool_calls")

        # ── system ──────────────────────────────────────────────────────────
        if role == "system":
            system_parts.extend(_msg_content_to_parts(content))
            continue

        # ── tool result ─────────────────────────────────────────────────────
        if role == "tool":
            tc_id = msg.get("tool_call_id", "")
            fn_name = tc_id_to_name.get(tc_id, tc_id)
            raw = content or ""
            if isinstance(raw, list):
                # Multimodal tool output: functionResponse carries the text.
                raw = "\n".join(
                    part.get("text", "")
                    for part in raw
                    if isinstance(part, dict) and part.get("type") == "text"
                )
            try:
                result = json.loads(raw) if isinstance(raw, str) else raw
            except (json.JSONDecodeError, TypeError):
                result = {"output": raw}
            if not isinstance(result, dict):
                result = {"output": result}

            fn_resp_part = {"functionResponse": {"name": fn_name, "response": result}}
            # Merge consecutive tool results into a single user turn
            if (
                contents
                and contents[-1].get("role") == "user"
                and contents[-1].get("parts")
                and "functionResponse" in contents[-1]["parts"][0]
            ):
                contents[-1]["parts"].append(fn_resp_part)
            else:
                contents.append({"role": "user", "parts": [fn_resp_part]})
            continue

        # ── user / assistant ─────────────────────────────────────────────────
        gemini_role = "model" if role == "assistant" else "user"
        parts: List[Dict[str, Any]] = _msg_content_to_parts(content)

        # Assistant tool calls → functionCall parts
        for tc in tool_calls or []:
            fn = tc.get("function") or {}
            args_raw = fn.get("arguments", "{}")
            try:
                args = json.loads(args_raw) if isinstance(args_raw, str) else args_raw
            except (json.JSONDecodeError, TypeError):
                args = {}
            call_part: Dict[str, Any] = {
                "functionCall": {"name": fn.get("name", ""), "args": args}
            }
            signature = _tool_call_thought_signature(tc)
            if signature:
                call_part["thoughtSignature"] = signature
            parts.append(call_part)

        call_parts = [part for part in parts if "functionCall" in part]
        if (
            needs_signature
            and call_parts
            and not any("thoughtSignature" in part for part in call_parts)
        ):
            # Only the first call of a parallel set carries the signature.
            call_parts[0]["thoughtSignature"] = _THOUGHT_SIGNATURE_PLACEHOLDER

        if not parts:
            parts = [{"text": ""}]

        contents.append({"role": gemini_role, "parts": parts})

    system_instruction = {"parts": system_parts} if system_parts else None
    return system_instruction, contents


def _openai_tools_to_gemini(
    tools: Optional[List[Dict[str, Any]]],
) -> Optional[List[Dict[str, Any]]]:
    """Convert OpenAI tools list to Gemini functionDeclarations format."""
    if not tools:
        return None
    declarations = []
    for tool in tools:
        if tool.get("type") == "function":
            fn = tool.get("function") or {}
            decl: Dict[str, Any] = {"name": fn.get("name", "")}
            if fn.get("description"):
                decl["description"] = fn["description"]
            if fn.get("parameters"):
                decl["parameters"] = fn["parameters"]
            declarations.append(decl)
    return [{"functionDeclarations": declarations}] if declarations else None


def _openai_tool_choice_to_gemini(
    tool_choice: Any,
) -> Optional[Dict[str, Any]]:
    """Convert OpenAI tool_choice to Gemini toolConfig."""
    if tool_choice is None:
        return None
    if tool_choice == "none":
        return {"functionCallingConfig": {"mode": "NONE"}}
    if tool_choice == "auto":
        return {"functionCallingConfig": {"mode": "AUTO"}}
    if tool_choice == "required":
        return {"functionCallingConfig": {"mode": "ANY"}}
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        fn_name = (tool_choice.get("function") or {}).get("name")
        cfg: Dict[str, Any] = {"mode": "ANY"}
        if fn_name:
            cfg["allowedFunctionNames"] = [fn_name]
        return {"functionCallingConfig": cfg}
    return None


def _openai_to_gemini_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Convert a full OpenAI chat completion payload dict to Gemini request body.

    Supported mappings:
      messages            → contents + systemInstruction
      max_completion_tokens / max_tokens → generationConfig.maxOutputTokens
      temperature         → generationConfig.temperature
      top_p               → generationConfig.topP
      top_k               → generationConfig.topK
      stop                → generationConfig.stopSequences
      response_format     → generationConfig.responseMimeType (+ responseJsonSchema)
      tools               → tools[].functionDeclarations
      tool_choice         → toolConfig.functionCallingConfig

    OpenAI-only fields (frequency_penalty, n, presence_penalty, etc.)
    are silently ignored — no filtering needed in the caller.
    """
    messages = payload.get("messages") or []
    system_instruction, contents = _openai_messages_to_gemini(
        messages, payload.get("model", "")
    )

    body: Dict[str, Any] = {"contents": contents}

    if system_instruction:
        body["systemInstruction"] = system_instruction

    # generationConfig
    gen: Dict[str, Any] = {}
    max_tokens = payload.get("max_completion_tokens") or payload.get("max_tokens")
    if max_tokens is not None:
        gen["maxOutputTokens"] = max_tokens
    if payload.get("temperature") is not None:
        gen["temperature"] = payload["temperature"]
    if payload.get("top_p") is not None:
        gen["topP"] = payload["top_p"]
    if payload.get("top_k") is not None:
        gen["topK"] = payload["top_k"]
    stop = payload.get("stop")
    if stop:
        gen["stopSequences"] = [stop] if isinstance(stop, str) else list(stop)
    response_format = payload.get("response_format") or {}
    if response_format.get("type") in ("json_object", "json_schema"):
        gen["responseMimeType"] = "application/json"
        schema = (response_format.get("json_schema") or {}).get("schema")
        if response_format.get("type") == "json_schema" and isinstance(schema, dict):
            gen["responseJsonSchema"] = schema
    if gen:
        body["generationConfig"] = gen

    # Tools
    gemini_tools = _openai_tools_to_gemini(payload.get("tools"))
    if gemini_tools:
        body["tools"] = gemini_tools

    tool_config = _openai_tool_choice_to_gemini(payload.get("tool_choice"))
    if tool_config:
        body["toolConfig"] = tool_config

    return body


# ---------------------------------------------------------------------------
# Response conversion: Gemini native → OpenAI format
# ---------------------------------------------------------------------------


def _map_finish_reason(reason: Optional[str]) -> Optional[str]:
    """Map a Gemini finishReason string to an OpenAI finish_reason string."""
    if not reason:
        return None
    return _FINISH_REASON_MAP.get(reason, "stop")


def _gemini_parts_to_openai(
    parts: List[Dict[str, Any]],
) -> Tuple[
    Optional[str],  # concatenated text (None if empty)
    Optional[List[Dict]],  # tool_calls list (None if absent)
    Optional[List[Dict]],  # image content parts (None if absent)
]:
    """
    Parse Gemini response parts into OpenAI-style (text, tool_calls, image_parts).

    - thought parts (internal reasoning) are skipped.
    - text parts are concatenated.
    - functionCall parts become OpenAI tool_calls.
    - inlineData parts become image_url content parts.
    """
    texts: List[str] = []
    tool_calls: List[Dict[str, Any]] = []
    image_parts: List[Dict[str, Any]] = []

    for part in parts:
        if part.get("thought"):
            continue  # skip internal reasoning tokens
        if "text" in part:
            texts.append(part["text"])
        elif "functionCall" in part:
            fc = part["functionCall"]
            tool_call: Dict[str, Any] = {
                "id": f"call_{uuid.uuid4().hex[:16]}",
                "type": "function",
                "function": {
                    "name": fc.get("name", ""),
                    "arguments": json.dumps(fc.get("args") or {}),
                },
            }
            if part.get("thoughtSignature"):
                # Google's OpenAI-compatible shape; clients echo it back.
                tool_call["extra_content"] = {
                    "google": {"thought_signature": part["thoughtSignature"]}
                }
            tool_calls.append(tool_call)
        elif "inlineData" in part:
            d = part["inlineData"]
            mime = d.get("mimeType", "image/png")
            data = d.get("data", "")
            image_parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{data}"},
                }
            )

    return (
        "".join(texts) if texts else None,
        tool_calls or None,
        image_parts or None,
    )


def gemini_output_tokens(usage_meta: Dict[str, Any]) -> int:
    """Output tokens Google bills: response candidates plus thinking.

    ``candidatesTokenCount`` leaves thinking out (``thoughtsTokenCount``);
    ``totalTokenCount`` is prompt + tool-use prompt + thoughts + candidates.
    """
    return _token_count(usage_meta.get("candidatesTokenCount")) + _token_count(
        usage_meta.get("thoughtsTokenCount")
    )


def _build_usage(usage_meta: Dict[str, Any]) -> Dict[str, Any]:
    """Build an OpenAI usage dict from a Gemini usageMetadata object.

    ``completion_tokens`` includes thinking tokens, as OpenAI counts
    reasoning tokens, and they are broken out in
    ``completion_tokens_details.reasoning_tokens``.
    """
    prompt = usage_meta.get("promptTokenCount", 0)
    completion = gemini_output_tokens(usage_meta)
    thoughts = _token_count(usage_meta.get("thoughtsTokenCount"))
    total = usage_meta.get("totalTokenCount", prompt + completion)
    cached = usage_meta.get("cachedContentTokenCount", 0)
    usage: Dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }
    if cached:
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    if thoughts:
        usage["completion_tokens_details"] = {"reasoning_tokens": thoughts}
    return usage


def _gemini_response_to_openai(
    native_resp: Dict[str, Any],
    model: str,
    request_id: str,
) -> Dict[str, Any]:
    """Convert a full Gemini GenerateContentResponse to OpenAI format."""
    candidates = native_resp.get("candidates") or []
    usage_meta = native_resp.get("usageMetadata") or {}

    choices = []
    for i, candidate in enumerate(candidates):
        parts = (candidate.get("content") or {}).get("parts") or []
        finish_reason_raw = candidate.get("finishReason")

        text, tool_calls, image_parts = _gemini_parts_to_openai(parts)

        # Build message content
        if image_parts:
            # Mixed: text + images as content array
            msg_content: Any = []
            if text:
                msg_content.append({"type": "text", "text": text})
            msg_content.extend(image_parts)
        elif tool_calls:
            # Text written alongside the calls stays; null when there is none.
            msg_content = text or None
        else:
            msg_content = text if text is not None else ""

        # Override finish_reason for tool calls
        if tool_calls and finish_reason_raw == "STOP":
            finish_reason = "tool_calls"
        else:
            finish_reason = _map_finish_reason(finish_reason_raw)

        message: Dict[str, Any] = {"role": "assistant", "content": msg_content}
        if tool_calls:
            message["tool_calls"] = tool_calls

        choices.append({"index": i, "message": message, "finish_reason": finish_reason})

    return {
        "id": request_id,
        "object": "chat.completion",
        # pi-lens-ignore: unchecked-numeric-parse-python -- time.time() is a float
        "created": int(time.time()),
        "model": model,
        "choices": choices,
        "usage": _build_usage(usage_meta),
    }


def _gemini_chunk_to_sse(
    chunk_data: Dict[str, Any],
    model: str,
    chunk_id: str,
    created: int,
    state: Optional[Dict[str, int]] = None,
) -> str:
    """
    Convert one parsed Gemini SSE chunk to OpenAI SSE line(s).
    Returns an empty string if there is nothing to emit.

    *state* carries the next tool-call index across the chunks of one stream,
    so calls arriving in separate chunks get distinct indexes.
    """
    if state is None:
        state = {}
    candidates = chunk_data.get("candidates") or []
    usage_meta = chunk_data.get("usageMetadata") or {}
    out: List[str] = []

    for i, candidate in enumerate(candidates):
        parts = (candidate.get("content") or {}).get("parts") or []
        finish_reason_raw = candidate.get("finishReason") or None

        text, tool_calls, image_parts = _gemini_parts_to_openai(parts)

        delta: Dict[str, Any] = {}
        if image_parts:
            content_list: List[Any] = []
            if text:
                content_list.append({"type": "text", "text": text})
            content_list.extend(image_parts)
            delta["content"] = content_list
        elif text is not None:
            delta["content"] = text
        if tool_calls:
            delta["tool_calls"] = []
            for tc in tool_calls:
                index = state.get("next_tool_call_index", 0)
                state["next_tool_call_index"] = index + 1
                delta["tool_calls"].append({"index": index, **tc})

        if tool_calls and finish_reason_raw == "STOP":
            finish_reason: Optional[str] = "tool_calls"
        else:
            finish_reason = _map_finish_reason(finish_reason_raw)

        chunk_obj: Dict[str, Any] = {
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": i, "delta": delta, "finish_reason": finish_reason}],
        }

        # Include usage on the final chunk (when totalTokenCount is available)
        if usage_meta.get("totalTokenCount"):
            chunk_obj["usage"] = _build_usage(usage_meta)

        out.append(f"data: {json.dumps(chunk_obj)}\n\n")

    return "".join(out)


# ---------------------------------------------------------------------------
# Cached-token helpers
# (operate on already-converted OpenAI-format dicts, unchanged by callers)
# ---------------------------------------------------------------------------


def extract_cached_tokens(response: dict) -> int:
    """
    Extract cached token count from an OpenAI-format response dict.

    Looks for usage.prompt_tokens_details.cached_tokens
    (set by _build_usage when cachedContentTokenCount > 0).
    """
    usage = response.get("usage", {})
    details = usage.get("prompt_tokens_details")
    if not details:
        return 0
    if isinstance(details, list):
        for item in details:
            if isinstance(item, dict) and "cached_tokens" in item:
                return _token_count(item["cached_tokens"])
    elif isinstance(details, dict):
        return _token_count(details.get("cached_tokens", 0))
    return 0


def _token_count(value: Any) -> int:
    """Upstream usage counts are advisory; malformed values count as 0."""
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


def extract_cached_tokens_from_chunk(data: dict) -> Optional[int]:
    """
    Extract cached token count from a streaming chunk's usage field.
    Returns None if no usage data is present in this chunk.
    """
    usage = data.get("usage")
    if not usage:
        return None
    return extract_cached_tokens({"usage": usage})


# ---------------------------------------------------------------------------
# GeminiClient
# ---------------------------------------------------------------------------


class GeminiClient:
    """Client for Google Gemini native generateContent API."""

    @classmethod
    async def list_models(cls) -> List[Dict]:
        """Fetch available Gemini models.

        Uses Vertex AI if GCP_PROJECT_ID is configured, otherwise AI Studio.
        Filters to Gemini 2+ models that support generateContent.
        """
        settings = get_settings()
        if settings.GCP_PROJECT_ID:
            return await cls._list_models_vertex(
                settings.GCP_PROJECT_ID, settings.GCP_REGION
            )
        return await cls._list_models_aistudio(settings.GEMINI_API_KEY or "")

    @classmethod
    async def _list_models_aistudio(cls, api_key: str) -> List[Dict]:
        """Fetch models from AI Studio (personal API key)."""
        headers = {"x-goog-api-key": api_key}
        params: Dict[str, Any] = {"pageSize": 100}
        models = []

        async with httpx.AsyncClient(timeout=30) as client:
            while True:
                resp = await client.get(GEMINI_BASE_URL, params=params, headers=headers)
                resp.raise_for_status()
                data = resp.json()

                for raw in data.get("models", []):
                    name = raw.get("name", "")
                    supported = raw.get("supportedGenerationMethods", [])
                    if "generateContent" not in supported:
                        continue
                    model_id = name.removeprefix("models/")
                    entry = _format_model_entry(model_id, raw.get("displayName", ""))
                    if entry:
                        models.append(entry)

                next_token = data.get("nextPageToken")
                if not next_token:
                    break
                params = {"pageSize": 100, "pageToken": next_token}

        models.sort(key=lambda m: m["model_id"])
        logger.info(f"Fetched {len(models)} Gemini models from AI Studio")
        return models

    @classmethod
    async def _list_models_vertex(cls, project: str, region: str) -> List[Dict]:
        """Fetch models from Vertex AI."""
        token = await _get_vertex_access_token()
        url = (
            f"https://{region}-aiplatform.googleapis.com/v1/"
            f"projects/{project}/locations/{region}/publishers/google/models"
        )
        models = []

        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                url,
                headers={"Authorization": f"Bearer {token}"},
            )
            resp.raise_for_status()
            data = resp.json()

            for raw in data.get("models", data.get("publisherModels", [])):
                name = raw.get("name", "")
                model_id = name.split("/")[-1] if "/" in name else name
                entry = _format_model_entry(model_id, raw.get("displayName", ""))
                if entry:
                    models.append(entry)

        models.sort(key=lambda m: m["model_id"])
        logger.info(f"Fetched {len(models)} Gemini models from Vertex AI ({region})")
        return models

    @classmethod
    async def invoke(cls, payload: dict, cache_scope: str | None = None) -> dict:
        """Non-streaming request to Gemini :generateContent endpoint."""
        from app.services.cache_scope import scope_gemini_cache

        model = payload.get("model", "")
        model_id = model.removeprefix("models/")
        gemini_body = _openai_to_gemini_payload(payload)
        scope_gemini_cache(gemini_body, cache_scope)
        request_id = f"chatcmpl-{uuid.uuid4().hex}"

        url, extra_headers = await build_gemini_url_and_headers(
            model_id, "generateContent"
        )
        headers = {"Content-Type": "application/json", **extra_headers}

        async with httpx.AsyncClient(timeout=3600) as client:
            resp = await client.post(url, headers=headers, json=gemini_body)

        if resp.status_code != 200:
            logger.error(
                f"Gemini API error: status={resp.status_code}, body={resp.text[:500]}"
            )
            raise httpx.HTTPStatusError(
                f"Gemini API returned {resp.status_code}: {resp.text[:200]}",
                request=resp.request,
                response=resp,
            )

        return _gemini_response_to_openai(resp.json(), model, request_id)

    @classmethod
    async def invoke_stream(
        cls, payload: dict, cache_scope: str | None = None
    ) -> AsyncGenerator[str, None]:
        """Streaming request to Gemini :streamGenerateContent endpoint."""
        from app.services.cache_scope import scope_gemini_cache

        model = payload.get("model", "")
        model_id = model.removeprefix("models/")

        url, extra_headers = await build_gemini_url_and_headers(
            model_id, "streamGenerateContent"
        )
        url += "&alt=sse" if "?" in url else "?alt=sse"
        headers = {"Content-Type": "application/json", **extra_headers}

        gemini_body = _openai_to_gemini_payload(payload)
        scope_gemini_cache(gemini_body, cache_scope)
        chunk_id = f"chatcmpl-{uuid.uuid4().hex}"
        # pi-lens-ignore: unchecked-numeric-parse-python -- time.time() is a float
        created = int(time.time())
        stream_state: Dict[str, int] = {}

        async with httpx.AsyncClient(timeout=3600) as client:
            async with client.stream(
                "POST",
                url,
                headers=headers,
                json=gemini_body,
            ) as resp:
                if resp.status_code != 200:
                    error_body = await resp.aread()
                    raise httpx.HTTPStatusError(
                        f"Gemini stream error {resp.status_code}: "
                        f"{error_body[:200].decode(errors='replace')}",
                        request=resp.request,
                        response=resp,
                    )

                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data: "):
                        continue
                    json_str = line[6:]
                    try:
                        chunk_data = json.loads(json_str)
                    except json.JSONDecodeError:
                        continue
                    sse = _gemini_chunk_to_sse(
                        chunk_data, model, chunk_id, created, stream_state
                    )
                    if sse:
                        yield sse

        yield "data: [DONE]\n\n"
