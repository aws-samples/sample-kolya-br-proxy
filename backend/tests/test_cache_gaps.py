"""Prompt-cache gaps closed in one place.

- A 4th gateway breakpoint on the newest user turn of a conversation, so the
  latest tool result is cached on the request that carries it.
- A key with a 1-hour cache TTL lifts a client's 5-minute markers to 1 hour.
- ``defer_loading`` on custom tools reaches Claude (tool search).
- Converse checkpoints (``cachePoint``) for the Nova models that take them.
- Chat ``tool`` messages keep their ``cache_control``.
- Gemini requests carry the per-key cache-scope marker.
- A client's GPT ``prompt_cache_key`` is kept, inside the key's partition.
"""

import json


from app.api.gemini.endpoints.generate import _scoped_body
from app.schemas.anthropic import AnthropicMessagesRequest
from app.schemas.openai import ChatCompletionRequest
from app.services import cache_scope as cache_scope_mod
from app.services.anthropic_translator import AnthropicRequestTranslator
from app.services.bedrock import BedrockClient
from app.services.cache_scope import cache_key, marker_text, scope_gemini_cache
from app.services.gemini_client import _openai_to_gemini_payload
from app.services.mantle_client import _openai_to_responses
from app.services.translator import RequestTranslator

OPUS = "global.anthropic.claude-opus-5-5"
CC = {"type": "ephemeral"}


def _anthropic_body(
    messages, *, model=OPUS, auto_cache=True, cache_ttl=None, tools=None
):
    request = AnthropicRequestTranslator.to_bedrock(
        AnthropicMessagesRequest.model_validate(
            {
                "model": model,
                "max_tokens": 16,
                "system": "static system prompt",
                "tools": tools
                or [
                    {
                        "name": "read",
                        "description": "d",
                        "input_schema": {"type": "object"},
                    }
                ],
                "messages": messages,
            }
        )
    )
    request.auto_cache = auto_cache
    request.cache_ttl = cache_ttl
    request.cache_scope = "key-a"
    return BedrockClient._build_anthropic_body(request, model_id=model)


def _round(k):
    return [
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": f"t{k}", "name": "read", "input": {}}
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": f"t{k}", "content": f"r{k}"}
            ],
        },
    ]


def _loop(rounds):
    messages = [{"role": "user", "content": "go"}]
    for k in range(1, rounds + 1):
        messages += _round(k)
    return messages


# --- 4th gateway breakpoint ---------------------------------------------------


def test_newest_tool_result_is_cached_in_a_conversation():
    body = _anthropic_body(_loop(3))
    assert "cache_control" in body["messages"][-1]["content"][-1]
    assert "cache_control" in body["messages"][-2]["content"][-1]  # last assistant
    assert len(BedrockClient._collect_cache_blocks(body)) == 4


def test_single_request_gets_no_user_breakpoint():
    body = _anthropic_body([{"role": "user", "content": "go"}])
    assert all("cache_control" not in str(m) for m in body["messages"])


def test_next_turn_reads_the_previous_turns_newest_entry():
    """The new breakpoint lands 2 blocks after the previous request's."""
    first = _anthropic_body(_loop(3))
    second = _anthropic_body(_loop(4))

    def positions(body):
        flat = []
        for message in body["messages"]:
            content = message["content"]
            flat.extend(content if isinstance(content, list) else [content])
        return [
            i
            for i, b in enumerate(flat)
            if isinstance(b, dict) and "cache_control" in b
        ]

    assert positions(second)[-1] - positions(first)[-1] == 2


# --- TTL --------------------------------------------------------------------


def _marked_messages(ttl=None):
    marker = {"type": "ephemeral", **({"ttl": ttl} if ttl else {})}
    messages = _loop(1)
    messages[-1]["content"][-1]["cache_control"] = marker
    return messages


def test_one_hour_key_lifts_client_five_minute_markers():
    body = _anthropic_body(_marked_messages(), auto_cache=False, cache_ttl="1h")
    ttls = [
        b["cache_control"].get("ttl") for b in BedrockClient._collect_cache_blocks(body)
    ]
    assert ttls == ["1h"]


def test_client_markers_untouched_without_a_one_hour_key():
    body = _anthropic_body(_marked_messages(), auto_cache=False, cache_ttl=None)
    ttls = [
        b["cache_control"].get("ttl") for b in BedrockClient._collect_cache_blocks(body)
    ]
    assert ttls == [None]


# --- defer_loading ------------------------------------------------------------


DEFERRED = {
    "name": "rare",
    "description": "d",
    "input_schema": {"type": "object"},
    "defer_loading": True,
}
READ = {"name": "read", "description": "d", "input_schema": {"type": "object"}}


def test_defer_loading_reaches_claude_with_tool_search():
    tools = [
        {"type": "tool_search_tool_regex_20251119", "name": "tool_search_tool_regex"},
        READ,
        DEFERRED,
    ]
    body = _anthropic_body(_loop(1), tools=tools, auto_cache=False)
    assert "defer_loading" not in body["tools"][1]
    assert body["tools"][2]["defer_loading"] is True


def test_claude_code_deferred_tools_load_up_front_and_stay_stable():
    """Without tool search, Claude Code surfaces deferred tools with
    tool_addition, which InvokeModel doesn't take: the tool is loaded from
    the start, the block is removed, and the tool list never changes."""
    before = _anthropic_body(_loop(1), tools=[READ, DEFERRED], auto_cache=False)
    after_messages = _loop(1) + [
        {
            "role": "system",
            "content": [
                {
                    "type": "tool_addition",
                    "tool": {"type": "tool_reference", "name": "rare"},
                }
            ],
        }
    ]
    after = _anthropic_body(after_messages, tools=[READ, DEFERRED], auto_cache=False)
    assert all("defer_loading" not in tool for tool in before["tools"])
    assert before["tools"] == after["tools"]
    assert "tool_addition" not in json.dumps(after)


# --- Converse checkpoints -----------------------------------------------------


async def _converse(model, messages, **extra):
    request = await RequestTranslator.openai_to_bedrock(
        ChatCompletionRequest(model=model, messages=messages, **extra)
    )
    return BedrockClient._build_converse_params(request, model)


def _marked(text):
    return [{"type": "text", "text": text, "cache_control": CC}]


async def test_nova_gets_checkpoints_for_client_markers():
    params = await _converse(
        "us.amazon.nova-pro-v1:0",
        [
            {"role": "system", "content": _marked("system prompt")},
            {"role": "user", "content": _marked("question")},
        ],
    )
    assert params["system"][-1] == {"cachePoint": {"type": "default"}}
    assert params["messages"][0]["content"][-1] == {"cachePoint": {"type": "default"}}
    assert "ttl" not in json.dumps(params["system"])


async def test_nova_auto_checkpoint_after_a_long_system_prompt():
    params = await _converse(
        "amazon.nova-lite-v1:0",
        [
            {"role": "system", "content": "rule. " * 2000},
            {"role": "user", "content": "q"},
        ],
        bedrock_auto_cache=True,
    )
    assert params["system"][-1] == {"cachePoint": {"type": "default"}}


async def test_converse_models_without_caching_get_no_checkpoint():
    params = await _converse(
        "meta.llama4-maverick-17b-instruct-v1:0",
        [
            {"role": "system", "content": _marked("system prompt")},
            {"role": "user", "content": _marked("question")},
        ],
        bedrock_auto_cache=True,
    )
    assert "cachePoint" not in json.dumps(params)


# --- Chat tool messages ---------------------------------------------------------


async def test_chat_tool_message_marker_reaches_the_tool_result():
    request = await RequestTranslator.openai_to_bedrock(
        ChatCompletionRequest(
            model=OPUS,
            messages=[
                {"role": "user", "content": "go"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "read", "arguments": "{}"},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "c1",
                    "content": _marked("big output"),
                },
            ],
        )
    )
    tool_result = request.messages[-1].content[-1]
    assert tool_result.type == "tool_result"
    assert tool_result.cache_control == CC


# --- Gemini scope -----------------------------------------------------------------


def test_gemini_translated_body_is_scoped():
    body = _openai_to_gemini_payload(
        {
            "model": "gemini-3-pro",
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "hi"},
            ],
        }
    )
    scope_gemini_cache(body, "key-a")
    assert body["systemInstruction"]["parts"][0] == {"text": marker_text("key-a")}
    assert body["systemInstruction"]["parts"][1]["text"] == "sys"


def test_gemini_native_body_is_scoped_and_explicit_cache_left_alone():
    native = json.loads(
        _scoped_body(
            json.dumps(
                {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
            ).encode(),
            "key-a",
        )
    )
    assert native["systemInstruction"] == {"parts": [{"text": marker_text("key-a")}]}

    with_cache = {"cachedContent": "cachedContents/x", "contents": []}
    assert (
        json.loads(_scoped_body(json.dumps(with_cache).encode(), "key-a")) == with_cache
    )
    assert _scoped_body(b"not json", "key-a") == b"not json"


def test_gemini_scope_respects_isolation_setting(monkeypatch):
    monkeypatch.setattr(cache_scope_mod, "isolation_enabled", lambda: False)
    body = {"contents": []}
    scope_gemini_cache(body, "key-a")
    assert body == {"contents": []}


# --- GPT prompt_cache_key ---------------------------------------------------------


def test_chat_prompt_cache_key_reaches_responses_inside_the_key_partition():
    request = ChatCompletionRequest(
        model="openai.gpt-6-luna",
        messages=[{"role": "user", "content": "hi"}],
        prompt_cache_key="conversation-42",
    )
    body = _openai_to_responses(request.model_dump(exclude_none=True))
    assert body["prompt_cache_key"] == "conversation-42"
    cache_scope_mod.scope_responses_cache(body, "key-a")
    assert body["prompt_cache_key"].startswith(cache_key("key-a") + "-")
