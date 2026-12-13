"""Mid-conversation ``role: "system"`` messages stay where the client put them.

On Claude models that read them (Opus 4.8 / 5 / 5.5, Sonnet 5.5, Haiku 5.5,
Fable 5.x), moving one into the top-level ``system`` field rewrites the start
of the prompt: the prompt cache is written again from scratch and, with
preserved thinking, every earlier thinking block fails the history check.
Other models, and positions the API rejects, keep the old merge.
"""

import json

import pytest

from app.schemas.anthropic import AnthropicMessagesRequest
from app.schemas.bedrock import BedrockMessage, BedrockRequest
from app.schemas.openai import ChatCompletionRequest
from app.services.anthropic_translator import AnthropicRequestTranslator
from app.services.bedrock import BedrockClient
from app.services.request_errors import bedrock_error_message
from app.services.system_messages import supports_mid_conversation_system
from app.services.translator import RequestTranslator

OPUS_55 = "global.anthropic.claude-opus-5-5"


def _anthropic(model, messages, **extra):
    return AnthropicMessagesRequest.model_validate(
        {"model": model, "max_tokens": 64, "messages": messages, **extra}
    )


def _invoke_body(request: AnthropicMessagesRequest, model_id: str) -> dict:
    bedrock_request = AnthropicRequestTranslator.to_bedrock(request)
    bedrock_request.auto_cache = False
    return BedrockClient._build_anthropic_body(bedrock_request, model_id=model_id)


CONVERSATION = [
    {"role": "user", "content": "read a.py"},
    {"role": "assistant", "content": "done"},
    {"role": "user", "content": "now b.py"},
    {"role": "system", "content": "Be terse from now on."},
]


@pytest.mark.parametrize(
    "model, expected",
    [
        ("claude-opus-5-5", True),
        ("global.anthropic.claude-opus-5-5", True),
        ("us.anthropic.claude-opus-5", True),
        ("anthropic.claude-opus-4-8", True),
        ("anthropic.claude-sonnet-5-5", True),
        ("anthropic.claude-haiku-5-5", True),
        ("global.anthropic.claude-fable-5-2", True),
        ("global.anthropic.claude-mythos-5-2", True),
        ("anthropic.claude-sonnet-5", False),
        ("anthropic.claude-opus-4-6-v1", False),
        ("anthropic.claude-haiku-4-5-20251001-v1:0", False),
        (
            "arn:aws:bedrock:us-west-2:123456789012:inference-profile/claude-opus-5-5",
            False,
        ),
        ("openai.gpt-5.6-sol", False),
        ("gemini-3-pro", False),
    ],
)
def test_supported_models(model, expected):
    assert supports_mid_conversation_system(model) is expected


def test_supported_model_keeps_system_message_in_place():
    request = _anthropic(OPUS_55, CONVERSATION, system="You are a coder.")
    assert [m.role for m in request.messages] == ["user", "assistant", "user", "system"]
    assert request.system == "You are a coder."

    body = _invoke_body(request, OPUS_55)
    assert body["system"] == "You are a coder."
    assert body["messages"][-1] == {
        "role": "system",
        "content": "Be terse from now on.",
    }


def test_new_system_message_only_appends_to_the_prompt():
    """Turn N+1 starts with turn N's body: the cached prefix survives."""
    turn_n = _invoke_body(_anthropic(OPUS_55, CONVERSATION[:3], system="S"), OPUS_55)
    later = CONVERSATION + [{"role": "assistant", "content": "ok"}]
    later.append({"role": "user", "content": "c.py"})
    turn_next = _invoke_body(_anthropic(OPUS_55, later, system="S"), OPUS_55)
    assert turn_next["system"] == turn_n["system"]
    assert turn_next["messages"][: len(turn_n["messages"])] == turn_n["messages"]


@pytest.mark.parametrize(
    "messages",
    [
        # first in the array
        [{"role": "system", "content": "ctx"}, {"role": "user", "content": "hi"}],
        # a user message right after it
        [
            {"role": "user", "content": "hi"},
            {"role": "system", "content": "ctx"},
            {"role": "user", "content": "again"},
        ],
        # right after an assistant turn
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
            {"role": "system", "content": "ctx"},
        ],
    ],
)
def test_positions_the_api_rejects_are_still_merged(messages):
    request = _anthropic(OPUS_55, messages, system="S")
    assert all(m.role != "system" for m in request.messages)
    assert request.system == "ctx\n\nS"


@pytest.mark.parametrize(
    "model",
    ["anthropic.claude-sonnet-5", "anthropic.claude-opus-4-6-v1", "openai.gpt-5.6-sol"],
)
def test_other_models_keep_the_merge(model):
    request = _anthropic(model, CONVERSATION, system="S")
    assert all(m.role != "system" for m in request.messages)
    assert request.system == "Be terse from now on.\n\nS"


def test_per_turn_effort_message_stays_everywhere():
    messages = CONVERSATION[:3] + [
        {"role": "system", "content": [], "output_config": {"effort": "low"}}
    ]
    request = _anthropic("anthropic.claude-sonnet-5", messages)
    assert request.messages[-1].output_config == {"effort": "low"}


@pytest.mark.parametrize("block_type", ["tool_addition", "tool_removal"])
def test_tool_change_only_system_message_is_removed(block_type):
    """Claude Code sends these; InvokeModel doesn't take them (no 422)."""
    messages = CONVERSATION[:3] + [
        {
            "role": "system",
            "content": [
                {"type": block_type, "tool": {"type": "tool_reference", "name": "x"}}
            ],
        }
    ]
    request = _anthropic(OPUS_55, messages)
    assert [m.role for m in request.messages] == ["user", "assistant", "user"]


def test_tool_change_blocks_are_removed_and_text_kept():
    messages = CONVERSATION[:3] + [
        {
            "role": "system",
            "content": [
                {"type": "text", "text": "Grep is available now."},
                {
                    "type": "tool_addition",
                    "tool": {"type": "tool_reference", "name": "grep"},
                },
            ],
        }
    ]
    body = _invoke_body(_anthropic(OPUS_55, messages), OPUS_55)
    assert body["messages"][-1]["role"] == "system"
    assert body["messages"][-1]["content"] == [
        {"type": "text", "text": "Grep is available now."}
    ]
    assert "tool_addition" not in json.dumps(body)


def test_fallback_to_a_model_without_support_merges_in_the_body():
    request = _anthropic(OPUS_55, CONVERSATION, system="You are a coder.")
    body = _invoke_body(request, "anthropic.claude-opus-4-6-v1")
    assert all(m["role"] != "system" for m in body["messages"])
    assert body["system"] == "You are a coder.\n\nBe terse from now on."


def test_fallback_merge_keeps_cache_control_blocks():
    bedrock_request = BedrockRequest(
        max_tokens=16,
        system=[{"type": "text", "text": "S", "cache_control": {"type": "ephemeral"}}],
        messages=[
            BedrockMessage(role="user", content="hi"),
            BedrockMessage(role="system", content=[{"type": "text", "text": "late"}]),
        ],
    )
    bedrock_request.auto_cache = False
    body = BedrockClient._build_anthropic_body(
        bedrock_request, model_id="anthropic.claude-opus-4-6-v1"
    )
    assert body["system"] == [
        {"type": "text", "text": "S", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "\n\nlate"},
    ]
    assert [m["role"] for m in body["messages"]] == ["user"]


# --- /v1/chat/completions ---------------------------------------------------


async def _chat(model, messages):
    return await RequestTranslator.openai_to_bedrock(
        ChatCompletionRequest(model=model, messages=messages)
    )


CHAT = [
    {"role": "developer", "content": "You are a coder."},
    {"role": "user", "content": "read a.py"},
    {"role": "assistant", "content": "done"},
    {"role": "user", "content": "now b.py"},
    {"role": "developer", "content": "Be terse."},
]


async def test_chat_mid_conversation_developer_message_stays_for_claude():
    request = await _chat(OPUS_55, CHAT)
    assert request.system == "You are a coder."
    assert [m.role for m in request.messages] == ["user", "assistant", "user", "system"]
    body = BedrockClient._build_anthropic_body(request, model_id=OPUS_55)
    assert body["messages"][-1] == {"role": "system", "content": "Be terse."}


async def test_chat_other_models_keep_the_merge():
    request = await _chat("anthropic.claude-opus-4-6-v1", CHAT)
    assert request.system == "You are a coder.\n\nBe terse."
    assert all(m.role != "system" for m in request.messages)


async def test_chat_system_after_assistant_is_merged():
    request = await _chat(
        OPUS_55,
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
            {"role": "system", "content": "late"},
        ],
    )
    assert request.system == "late"
    assert [m.role for m in request.messages] == ["user", "assistant"]


async def test_chat_developer_before_user_moves_after_it():
    """OpenAI clients put the reminder before the user turn it applies to."""
    history = [
        {"role": "system", "content": "You are a coder."},
        {"role": "user", "content": "read a.py"},
        {"role": "assistant", "content": "done"},
        {"role": "developer", "content": "Be terse."},
        {"role": "user", "content": "now b.py"},
    ]
    turn = await _chat(OPUS_55, history)
    assert turn.system == "You are a coder."
    assert [m.role for m in turn.messages] == ["user", "assistant", "user", "system"]
    assert turn.messages[2].content == "now b.py"

    later = history + [
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "c.py"},
    ]
    next_turn = await _chat(OPUS_55, later)
    first = BedrockClient._build_anthropic_body(turn, model_id=OPUS_55)
    second = BedrockClient._build_anthropic_body(next_turn, model_id=OPUS_55)
    assert second["system"] == first["system"]
    assert second["messages"][: len(first["messages"])] == first["messages"]


async def test_chat_developer_before_user_on_other_models_is_merged():
    history = [
        {"role": "user", "content": "read a.py"},
        {"role": "assistant", "content": "done"},
        {"role": "developer", "content": "Be terse."},
        {"role": "user", "content": "now b.py"},
    ]
    request = await _chat("anthropic.claude-opus-4-6-v1", history)
    assert request.system == "Be terse."
    assert [m.role for m in request.messages] == ["user", "assistant", "user"]


# --- upstream error messages ------------------------------------------------


def test_validation_error_reason_reaches_the_client():
    message = bedrock_error_message(
        "ValidationException",
        "messages.1.content.0: thinking block cannot be modified",
    )
    assert message == (
        "Invalid request parameters: messages.1.content.0: thinking block "
        "cannot be modified"
    )


def test_validation_error_masks_account_and_arns():
    message = bedrock_error_message(
        "ValidationException",
        "Invocation of model ID arn:aws:bedrock:us-west-2:123456789012:"
        "inference-profile/global.anthropic.claude-opus-5-5 failed for "
        "account 123456789012",
    )
    assert "123456789012" not in message
    assert "arn:aws" not in message
    assert "<arn>" in message and "<account>" in message


def test_other_bedrock_errors_keep_fixed_messages():
    assert (
        bedrock_error_message("AccessDeniedException", "User arn:aws:iam::1:role/x")
        == "Access denied to the requested model"
    )
    assert bedrock_error_message("Weird", "details") == "Upstream service error"
    assert bedrock_error_message("ValidationException", "") == (
        "Invalid request parameters"
    )


def test_long_validation_reason_is_capped():
    message = bedrock_error_message("ValidationException", "x" * 5000)
    assert len(message) < 600
