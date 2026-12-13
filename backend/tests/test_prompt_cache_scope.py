"""The prompt cache is partitioned per API key.

Every key shares the gateway's AWS account, so without a per-key marker a
key could learn whether another key sent a given prefix from the
cache-read counters (pentest 2026-11-10).
"""

from types import SimpleNamespace

import pytest

from app.schemas.anthropic import AnthropicMessagesRequest
from app.services import bedrock as bedrock_mod
from app.services.anthropic_translator import AnthropicRequestTranslator
from app.services.bedrock import BedrockClient

CC = {"type": "ephemeral"}
MODEL = "anthropic.claude-haiku-5-5"


def _body(scope, *, tools=True, system="shared system prompt", auto_cache=True):
    payload = {
        "model": MODEL,
        "max_tokens": 16,
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
            {"role": "user", "content": "again"},
        ],
    }
    if system is not None:
        payload["system"] = system
    if tools:
        payload["tools"] = [
            {"name": "lookup", "description": "d", "input_schema": {"type": "object"}}
        ]
    req = AnthropicRequestTranslator.to_bedrock(
        AnthropicMessagesRequest.model_validate(payload)
    )
    req.auto_cache = auto_cache
    req.cache_scope = scope
    return BedrockClient._build_anthropic_body(req, model_id=MODEL)


def _breakpoints(body):
    return len(BedrockClient._collect_cache_blocks(body))


def test_different_keys_get_different_cached_prefixes():
    a, b = _body("key-a"), _body("key-b")
    assert a["system"][0]["text"].startswith("[cache scope ")
    assert a["system"][0] != b["system"][0]
    # Everything after the marker is identical, so only the marker differs.
    assert a["system"][1:] == b["system"][1:]


def test_same_key_keeps_a_stable_prefix():
    assert _body("key-a")["system"] == _body("key-a")["system"]


def test_tool_breakpoint_moves_onto_the_marker():
    body = _body("key-a")
    assert all("cache_control" not in t for t in body["tools"])
    # The tools entry now ends at the marker, so it caches tools + marker.
    assert "cache_control" in body["system"][0]
    assert "cache_control" in body["system"][-1]


def test_breakpoint_budget_not_exceeded():
    unscoped, scoped = _body(None), _body("key-a")
    assert _breakpoints(scoped) <= _breakpoints(unscoped) <= 4


def test_marker_added_when_client_sent_no_system():
    body = _body("key-a", system=None)
    assert body["system"][0]["text"].startswith("[cache scope ")
    # The moved tool breakpoint lands on the marker itself.
    assert body["system"][-1].get("cache_control") is not None


def test_marker_added_even_without_a_breakpoint():
    body = _body("key-a", tools=False, system=None, auto_cache=False)
    assert body["system"] == [{"type": "text", "text": body["system"][0]["text"]}]
    assert body["system"][0]["text"].startswith("[cache scope ")
    assert _breakpoints(body) == 0


def _strip_cache_control(value):
    if isinstance(value, dict):
        return {
            k: _strip_cache_control(v) for k, v in value.items() if k != "cache_control"
        }
    if isinstance(value, list):
        return [_strip_cache_control(v) for v in value]
    return value


def test_system_prefix_stable_when_breakpoints_come_and_go():
    """Turn 1 often has nothing to mark; turn 2 does. The prompt must not change."""
    first = _body("key-a", tools=False, system=None, auto_cache=True)
    req = AnthropicRequestTranslator.to_bedrock(
        AnthropicMessagesRequest.model_validate(
            {
                "model": MODEL,
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            }
        )
    )
    req.auto_cache = True
    req.cache_scope = "key-a"
    turn1 = BedrockClient._build_anthropic_body(req, model_id=MODEL)
    assert _breakpoints(turn1) == 0
    assert _breakpoints(first) > 0
    assert _strip_cache_control(turn1["system"]) == _strip_cache_control(
        first["system"]
    )


def test_moved_tool_breakpoint_does_not_cover_later_system_text():
    req = AnthropicRequestTranslator.to_bedrock(
        AnthropicMessagesRequest.model_validate(
            {
                "model": MODEL,
                "max_tokens": 16,
                "system": [
                    {"type": "text", "text": "static instructions"},
                    {"type": "text", "text": "Current time: 10:00"},
                ],
                "tools": [
                    {
                        "name": "lookup",
                        "description": "d",
                        "input_schema": {"type": "object"},
                        "cache_control": {"type": "ephemeral", "ttl": "1h"},
                    }
                ],
                "messages": [{"role": "user", "content": "hi"}],
            }
        )
    )
    req.auto_cache = False
    req.cache_scope = "key-a"
    body = BedrockClient._build_anthropic_body(req, model_id=MODEL)
    assert body["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert all("cache_control" not in block for block in body["system"][1:])
    assert _breakpoints(body) == 1


def test_client_breakpoint_on_user_message_is_scoped():
    req = AnthropicRequestTranslator.to_bedrock(
        AnthropicMessagesRequest.model_validate(
            {
                "model": MODEL,
                "max_tokens": 16,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "doc", "cache_control": CC}
                        ],
                    }
                ],
            }
        )
    )
    req.auto_cache = False
    req.cache_scope = "key-a"
    body = BedrockClient._build_anthropic_body(req, model_id=MODEL)
    assert body["system"][0]["text"].startswith("[cache scope ")


def test_isolation_can_be_disabled(monkeypatch):
    real = bedrock_mod.get_settings()
    monkeypatch.setattr(
        bedrock_mod,
        "get_settings",
        lambda: SimpleNamespace(
            PROMPT_CACHE_TENANT_ISOLATION=False,
            PROMPT_CACHE_AUTO_INJECT=real.PROMPT_CACHE_AUTO_INJECT,
            PROMPT_CACHE_TTL=real.PROMPT_CACHE_TTL,
        ),
    )
    body = _body("key-a")
    assert "[cache scope" not in str(body.get("system"))
    assert "cache_control" in body["tools"][-1]


@pytest.mark.parametrize("scope", [None, ""])
def test_no_scope_means_no_marker(scope):
    body = _body(scope)
    assert "[cache scope" not in str(body["system"])
