"""Self-learning registry of request params a Bedrock model rejects.

Bedrock models keep changing which optional knobs they accept. Newer
reasoning models (Claude post-4.6, xAI Grok, Amazon Ergo, GPT-5.x, ...)
reject sampling params with a ``ValidationException`` such as::

    This model doesn't support the temperature field. Remove temperature
    and try again.

Static allow/deny lists (``BedrockClient._is_no_sampling_model``) go stale
every time a new model ships. This module is the safety net behind them:
when Bedrock rejects a param, the client parses the error, records the
param for that model, strips it, and retries. Every later request to that
model skips the param up front, so the extra round trip happens once per
model, param and process.

Only a fixed set of *optional* knobs can be learned (sampling and stop
sequences). Dropping them changes output style, never correctness, so an
unexpected error message can never make the proxy silently drop
``messages``, ``tools`` or anything else that matters.
"""

from __future__ import annotations

import logging
import re
import threading

logger = logging.getLogger(__name__)

# Normalised (lowercase, no underscores) spelling → canonical snake_case.
_DROPPABLE = {
    "temperature": "temperature",
    "topp": "top_p",
    "topk": "top_k",
    "stopsequences": "stop_sequences",
}

_Q = r"[`'\"]?"
_NAME = r"([A-Za-z_]+)"
_PATTERNS = (
    # "This model doesn't support the temperature field."
    re.compile(rf"(?:doesn'?t|does not|do not) support (?:the )?{_Q}{_NAME}{_Q}", re.I),
    # "`temperature` is deprecated for this model" / "top_k is not supported"
    re.compile(
        rf"{_Q}{_NAME}{_Q} (?:is|are) (?:deprecated|not supported|unsupported)", re.I
    ),
    # "top_k: Extra inputs are not permitted"
    re.compile(rf"{_Q}{_NAME}{_Q}: Extra inputs are not permitted", re.I),
    # "Unsupported parameter: 'temperature'" / "unknown field `top_k`"
    re.compile(
        rf"(?:unsupported|unknown|unrecognized) (?:parameter|field)s?:? {_Q}{_NAME}{_Q}",
        re.I,
    ),
)
# "`temperature` and `top_p` cannot both be specified" → keep temperature.
_MUTUALLY_EXCLUSIVE = re.compile(
    rf"{_Q}temperature{_Q} and {_Q}top_?p{_Q} cannot both be specified", re.I
)

_learned: dict[str, set[str]] = {}
_lock = threading.Lock()


def _canonical(name: str) -> str | None:
    return _DROPPABLE.get(name.replace("_", "").lower())


def parse_unsupported_param(message: str) -> str | None:
    """Return the canonical droppable param named in a Bedrock error, if any."""
    if not message:
        return None
    if _MUTUALLY_EXCLUSIVE.search(message):
        return "top_p"
    for pattern in _PATTERNS:
        for match in pattern.finditer(message):
            param = _canonical(match.group(1))
            if param:
                return param
    return None


def learn(model_key: str, message: str) -> str | None:
    """Record the param *message* says *model_key* rejects.

    Returns the param (new or already known), or ``None`` when the message
    names no droppable param. Callers bound their own retries.
    """
    param = parse_unsupported_param(message)
    if param is None:
        return None
    with _lock:
        known = _learned.setdefault(model_key, set())
        if param in known:
            return param
        known.add(param)
    logger.warning(
        "Learned unsupported param: model=%s param=%s (will strip and retry)",
        model_key,
        param,
    )
    return param


def unsupported(model_key: str) -> frozenset[str]:
    """Params learned so far for *model_key*."""
    with _lock:
        return frozenset(_learned.get(model_key, ()))


def reset() -> None:
    """Forget everything (tests)."""
    with _lock:
        _learned.clear()


_CONVERSE_INFERENCE_KEYS = {
    "temperature": "temperature",
    "top_p": "topP",
    "stop_sequences": "stopSequences",
}


def strip_anthropic_body(body: dict, params: frozenset[str]) -> list[str]:
    """Remove *params* from an invoke_model (Anthropic Messages) body."""
    removed = [p for p in params if body.pop(p, None) is not None]
    return removed


def strip_converse_params(params_dict: dict, params: frozenset[str]) -> list[str]:
    """Remove *params* from Converse / ConverseStream kwargs (copy-on-write)."""
    removed: list[str] = []
    inference = params_dict.get("inferenceConfig")
    if isinstance(inference, dict):
        for p in params:
            key = _CONVERSE_INFERENCE_KEYS.get(p)
            if key and inference.pop(key, None) is not None:
                removed.append(p)
    extra = params_dict.get("additionalModelRequestFields")
    if isinstance(extra, dict):
        hits = [k for k in extra if _canonical(k) in params]
        if hits:
            params_dict["additionalModelRequestFields"] = {
                k: v for k, v in extra.items() if k not in hits
            }
            removed.extend(_canonical(k) for k in hits)
    return removed
