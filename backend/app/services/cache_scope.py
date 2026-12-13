"""Per-key prompt cache scope shared by every model path.

All API keys reach Bedrock through the gateway's one AWS account, and the
prompt cache is per account, so identical prefixes from different keys would
hit each other's cache entries. Prefixing each key's prompt with a stable,
key-specific marker keeps cached prefixes from ever matching across keys
while leaving same-key caching intact.
"""

import hashlib

from app.core.config import get_settings


def _digest(scope: str) -> str:
    return hashlib.sha256(f"kbp-cache-scope:{scope}".encode()).hexdigest()


def isolation_enabled() -> bool:
    return bool(get_settings().PROMPT_CACHE_TENANT_ISOLATION)


def marker_text(scope: str) -> str:
    return f"[cache scope {_digest(scope)[:16]}]"


def cache_key(scope: str) -> str:
    return f"kbp-{_digest(scope)[:32]}"


def scope_responses_cache(body: dict, scope: str | None) -> None:
    """Scope an OpenAI Responses request body (Mantle or Runtime) to one key.

    GPT caching is implicit: the cached prefix runs tools, instructions,
    then input, with breakpoints at the end of the latest message (and on
    GPT-5.5 and earlier also every ~2,048 tokens). The marker goes first in
    ``instructions`` and first in ``input`` so every breakpoint after the
    tools sits behind it. ``prompt_cache_key`` is always set within the key's
    own partition: OpenAI documents it as separating cache reuse on GPT-5.6+,
    so a client must not pick another key's partition. A client's own
    ``prompt_cache_key`` (one per conversation or user, as OpenAI suggests
    for busy traffic) is kept as a sub-partition of the key's value.
    """
    if not scope or not isolation_enabled():
        return
    marker = marker_text(scope)

    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions:
        body["instructions"] = f"{marker}\n{instructions}"

    item = {"role": "developer", "content": [{"type": "input_text", "text": marker}]}
    current = body.get("input")
    if isinstance(current, str):
        body["input"] = [
            item,
            {"role": "user", "content": [{"type": "input_text", "text": current}]},
        ]
    elif isinstance(current, list):
        body["input"] = [item, *current]
    else:
        body["input"] = [item]

    scoped = cache_key(scope)
    client_key = body.get("prompt_cache_key")
    if isinstance(client_key, str) and client_key:
        digest = hashlib.sha256(client_key.encode()).hexdigest()[:16]
        scoped = f"{scoped}-{digest}"
    body["prompt_cache_key"] = scoped


def scope_gemini_cache(body: dict, scope: str | None) -> None:
    """Scope a Gemini generateContent body to one key.

    Gemini's implicit cache is per Google project, which every key shares,
    so the marker goes first in ``systemInstruction``. A request that uses an
    explicit ``cachedContent`` is left alone: the cached content carries its
    own system instruction and the API rejects one next to it.
    """
    if not scope or not isolation_enabled() or not isinstance(body, dict):
        return
    if body.get("cachedContent") or body.get("cached_content"):
        return
    marker = {"text": marker_text(scope)}
    key = "system_instruction" if "system_instruction" in body else "systemInstruction"
    system = body.get(key)
    if isinstance(system, dict) and isinstance(system.get("parts"), list):
        body[key] = {**system, "parts": [marker, *system["parts"]]}
    else:
        body[key] = {"parts": [marker]}
