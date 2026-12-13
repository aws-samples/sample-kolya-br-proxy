"""Thinking reaches the client intact, and stays visible across model switches.

- /v1/messages returns every block Claude produced, stream and non-stream:
  a streamed redacted_thinking block used to become an empty text block,
  which the client then replayed and got rejected.
- A budget_tokens request converted to adaptive thinking keeps its
  reasoning visible: adaptive defaults to display "omitted" on Claude Opus
  4.7 and later.
- /v1/chat/completions returns Claude thinking and Converse reasoning as
  ``reasoning_content``.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

from app.api.anthropic.endpoints.messages import _openai_response_to_anthropic_content
from app.api.v1.endpoints import chat as chat_module
from app.schemas.anthropic import AnthropicMessagesRequest
from app.schemas.bedrock import (
    BedrockContentBlock,
    BedrockRequest,
    BedrockResponse,
    BedrockStreamEvent,
    BedrockUsage,
)
from app.schemas.openai import ChatCompletionRequest
from app.services.anthropic_translator import (
    AnthropicRequestTranslator,
    AnthropicResponseTranslator,
)
from app.services.bedrock import BedrockClient
from app.services.translator import RequestTranslator, ResponseTranslator


def _sse(events):
    out = []
    usage = {}
    for raw in events:
        event = BedrockClient._anthropic_event_to_bedrock(raw)
        if event is None:
            continue
        for chunk in AnthropicResponseTranslator.bedrock_stream_to_anthropic_events(
            event=event, model="m", request_id="r", accumulated_usage=usage
        ):
            data = chunk.split("data: ", 1)[1]
            out.append(json.loads(data))
    return out


# --- /v1/messages streaming --------------------------------------------------


def test_streamed_redacted_thinking_keeps_its_data():
    out = _sse(
        [
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "redacted_thinking", "data": "ENCRYPTED"},
            },
            {"type": "content_block_stop", "index": 0},
        ]
    )
    assert out[0]["content_block"] == {"type": "redacted_thinking", "data": "ENCRYPTED"}


def test_streamed_unknown_block_and_delta_pass_through():
    out = _sse(
        [
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "some_new_block", "payload": {"a": 1}},
            },
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {
                    "type": "citations_delta",
                    "citation": {"type": "char_location", "cited_text": "x"},
                },
            },
        ]
    )
    assert out[0]["content_block"] == {"type": "some_new_block", "payload": {"a": 1}}
    assert out[1]["delta"]["type"] == "citations_delta"
    assert out[1]["delta"]["citation"]["cited_text"] == "x"


def test_streamed_thinking_and_tool_use_unchanged():
    out = _sse(
        [
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "SIG"},
            },
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "read",
                    "input": {},
                },
            },
        ]
    )
    assert out[0]["content_block"] == {"type": "thinking", "thinking": ""}
    assert out[1]["delta"] == {"type": "signature_delta", "signature": "SIG"}
    assert out[2]["content_block"] == {
        "type": "tool_use",
        "id": "toolu_1",
        "name": "read",
        "input": {},
    }


def test_streamed_stop_sequence_is_reported():
    out = _sse(
        [
            {
                "type": "message_delta",
                "delta": {"stop_reason": "stop_sequence", "stop_sequence": "END"},
                "usage": {"output_tokens": 3},
            }
        ]
    )
    assert out[0]["delta"] == {"stop_reason": "stop_sequence", "stop_sequence": "END"}


def test_converse_reasoning_is_not_streamed_as_a_messages_block():
    event = BedrockClient._converse_stream_event_to_bedrock(
        {
            "contentBlockDelta": {
                "contentBlockIndex": 0,
                "delta": {"reasoningContent": {"text": "hmm"}},
            }
        }
    )
    assert event.delta == {"reasoning": "hmm"}
    assert (
        AnthropicResponseTranslator.bedrock_stream_to_anthropic_events(
            event=event, model="m", request_id="r", accumulated_usage={}
        )
        == []
    )


# --- /v1/messages non-streaming ---------------------------------------------


def _response(content, **extra):
    return BedrockResponse(
        id="msg_1",
        type="message",
        role="assistant",
        content=[BedrockContentBlock(**block) for block in content],
        model="m",
        stop_reason=extra.pop("stop_reason", "end_turn"),
        usage=BedrockUsage(input_tokens=1, output_tokens=1),
        **extra,
    )


def test_non_stream_keeps_citations_unknown_blocks_and_transformations():
    citation = {"type": "char_location", "cited_text": "x", "document_index": 0}
    response = _response(
        [
            {"type": "thinking", "thinking": "", "signature": "SIG"},
            {"type": "text", "text": "Per the doc", "citations": [citation]},
            {"type": "some_new_block", "payload": {"a": 1}},
            {"type": "text", "text": "plain"},
        ],
        stop_reason="stop_sequence",
        stop_sequence="END",
        input_transformations=[{"type": "thinking_dropped", "reason": "x"}],
    )
    out = AnthropicResponseTranslator.bedrock_to_anthropic(response, "m", "r")
    body = out.model_dump(exclude_none=True)
    assert body["content"] == [
        {"type": "thinking", "thinking": "", "signature": "SIG"},
        {"type": "text", "text": "Per the doc", "citations": [citation]},
        {"type": "some_new_block", "payload": {"a": 1}},
        {"type": "text", "text": "plain"},
    ]
    assert body["stop_sequence"] == "END"
    assert body["input_transformations"] == [
        {"type": "thinking_dropped", "reason": "x"}
    ]


def test_non_stream_drops_converse_reasoning_from_messages():
    out = AnthropicResponseTranslator.bedrock_to_anthropic(
        _response(
            [{"type": "reasoning", "text": "hmm"}, {"type": "text", "text": "a"}]
        ),
        "m",
        "r",
    )
    assert [block.type for block in out.content] == ["text"]


def test_empty_gpt_or_gemini_reply_has_no_empty_text_block():
    assert _openai_response_to_anthropic_content({"content": ""}, "stop") == (
        [],
        "end_turn",
    )


# --- display after a model switch -------------------------------------------


def _body(model, thinking):
    request = AnthropicRequestTranslator.to_bedrock(
        AnthropicMessagesRequest.model_validate(
            {
                "model": model,
                "max_tokens": 4096,
                "thinking": thinking,
                "messages": [{"role": "user", "content": "hi"}],
            }
        )
    )
    request.auto_cache = False
    return BedrockClient._build_anthropic_body(request, model_id=model)


def test_budget_thinking_stays_visible_on_adaptive_only_models():
    body = _body(
        "global.anthropic.claude-opus-5-5", {"type": "enabled", "budget_tokens": 2000}
    )
    assert body["thinking"] == {"type": "adaptive", "display": "summarized"}


def test_client_display_choice_is_kept():
    body = _body(
        "global.anthropic.claude-opus-5-5",
        {"type": "enabled", "budget_tokens": 2000, "display": "omitted"},
    )
    assert body["thinking"] == {"type": "adaptive", "display": "omitted"}


def test_budget_models_are_unchanged():
    body = _body(
        "anthropic.claude-opus-4-6-v1", {"type": "enabled", "budget_tokens": 2000}
    )
    assert body["thinking"] == {"type": "enabled", "budget_tokens": 2000}


# --- /v1/chat/completions ----------------------------------------------------


def test_chat_returns_claude_thinking_as_reasoning_content():
    response = _response(
        [
            {"type": "thinking", "thinking": "Check a.py first.", "signature": "S"},
            {"type": "text", "text": "Done."},
        ]
    )
    message = (
        ResponseTranslator.bedrock_to_openai(response, "m", "r").choices[0].message
    )
    assert message.reasoning_content == "Check a.py first."
    assert message.content == "Done."


def test_chat_omitted_thinking_has_no_reasoning_content():
    response = _response(
        [
            {"type": "thinking", "thinking": "", "signature": "S"},
            {"type": "text", "text": "Done."},
        ]
    )
    message = (
        ResponseTranslator.bedrock_to_openai(response, "m", "r").choices[0].message
    )
    assert message.reasoning_content is None


def test_chat_returns_converse_reasoning():
    response = BedrockClient()._parse_converse_response(
        {
            "output": {
                "message": {
                    "content": [
                        {"reasoningContent": {"reasoningText": {"text": "think"}}},
                        {"text": "answer"},
                    ]
                }
            },
            "usage": {"inputTokens": 1, "outputTokens": 1},
            "stopReason": "end_turn",
        },
        "deepseek.r1-v1:0",
    )
    message = (
        ResponseTranslator.bedrock_to_openai(response, "m", "r").choices[0].message
    )
    assert message.reasoning_content == "think"
    assert message.content == "answer"


async def test_chat_adaptive_thinking_defaults_to_a_visible_summary():
    def request(model, thinking):
        return ChatCompletionRequest(
            model=model,
            messages=[{"role": "user", "content": "hi"}],
            bedrock_additional_model_request_fields={"thinking": thinking},
        )

    claude = await RequestTranslator.openai_to_bedrock(
        request("global.anthropic.claude-opus-5-5", {"type": "adaptive"})
    )
    assert claude.additional_model_request_fields["thinking"] == {
        "type": "adaptive",
        "display": "summarized",
    }
    chosen = await RequestTranslator.openai_to_bedrock(
        request(
            "global.anthropic.claude-opus-5-5",
            {"type": "adaptive", "display": "omitted"},
        )
    )
    assert chosen.additional_model_request_fields["thinking"]["display"] == "omitted"


async def test_chat_stream_emits_reasoning_content():
    events = [
        BedrockStreamEvent(type="message_start", message={"role": "assistant"}),
        BedrockStreamEvent(
            type="content_block_start",
            index=0,
            content_block=BedrockContentBlock(type="thinking"),
        ),
        BedrockStreamEvent(
            type="content_block_delta", index=0, delta={"thinking": "Plan: "}
        ),
        BedrockStreamEvent(
            type="content_block_delta", index=0, delta={"signature": "SIG"}
        ),
        BedrockStreamEvent(type="content_block_stop", index=0),
        BedrockStreamEvent(
            type="content_block_start",
            index=1,
            content_block=BedrockContentBlock(type="redacted_thinking", data="X"),
        ),
        BedrockStreamEvent(type="content_block_stop", index=1),
        BedrockStreamEvent(
            type="content_block_start",
            index=2,
            content_block=BedrockContentBlock(type="text"),
        ),
        BedrockStreamEvent(type="content_block_delta", index=2, delta={"text": "Hi"}),
        BedrockStreamEvent(type="content_block_stop", index=2),
        BedrockStreamEvent(type="message_delta", delta={"stop_reason": "end_turn"}),
    ]

    async def _stream(*args, **kwargs):
        for event in events:
            yield event

    bedrock_client = MagicMock()
    bedrock_client.invoke_stream = _stream
    token = MagicMock()
    token.id = "tok"
    token.user_id = "usr"

    deltas = []
    with (
        patch.object(chat_module, "emit_request_metrics", new=AsyncMock()),
        patch.object(chat_module.background_tasks, "create_task", new=MagicMock()),
    ):
        async for chunk in chat_module.stream_chat_completion(
            request_id="chatcmpl-test",
            model="global.anthropic.claude-opus-5-5",
            bedrock_request=BedrockRequest(max_tokens=16, messages=[]),
            bedrock_client=bedrock_client,
            token=token,
            start_time=0.0,
        ):
            for line in chunk.splitlines():
                if line.startswith("data: ") and line.strip() != "data: [DONE]":
                    payload = json.loads(line[6:])
                    for choice in payload.get("choices") or []:
                        if choice.get("delta"):
                            deltas.append(choice["delta"])

    assert {"reasoning_content": "Plan: "} in deltas
    assert {"content": "Hi"} in deltas
    assert not any("SIG" in json.dumps(delta) for delta in deltas)
