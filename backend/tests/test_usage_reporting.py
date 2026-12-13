"""Usage the gateway reports and bills.

- Gemini thinking tokens (``thoughtsTokenCount``) are output tokens: Google
  bills them, and ``candidatesTokenCount`` leaves them out.
- OpenAI-shaped usage for Claude counts cached prompt tokens inside
  ``prompt_tokens`` (``cached_tokens`` is a subset), as OpenAI does.
- Streamed /v1/messages answers from GPT report input and cache tokens in
  the final ``message_delta``; the stream starts before they are known.
"""

import json
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch
from uuid import uuid4

import pytest

from app.api.anthropic.endpoints import messages
from app.models.token import APIToken
from app.schemas.bedrock import BedrockContentBlock, BedrockResponse, BedrockUsage
from app.services.gemini_client import _build_usage, gemini_output_tokens
from app.services.mantle_client import MantleClient
from app.services.mantle_client import _build_usage as responses_build_usage
from app.services.translator import ResponseTranslator


def test_gemini_thinking_tokens_count_as_output():
    meta = {
        "promptTokenCount": 5000,
        "candidatesTokenCount": 20,
        "thoughtsTokenCount": 800,
        "totalTokenCount": 5820,
    }
    assert gemini_output_tokens(meta) == 820
    usage = _build_usage(meta)
    assert usage["completion_tokens"] == 820
    assert usage["total_tokens"] == 5820
    assert usage["prompt_tokens"] + usage["completion_tokens"] == usage["total_tokens"]
    assert usage["completion_tokens_details"] == {"reasoning_tokens": 800}


def test_gemini_without_thinking_is_unchanged():
    usage = _build_usage(
        {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15}
    )
    assert usage == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


def _claude_response():
    return BedrockResponse(
        id="msg_1",
        type="message",
        role="assistant",
        content=[BedrockContentBlock(type="text", text="hi")],
        model="m",
        stop_reason="end_turn",
        usage=BedrockUsage(
            input_tokens=12,
            output_tokens=50,
            cache_creation_input_tokens=300,
            cache_read_input_tokens=9000,
        ),
    )


def test_chat_prompt_tokens_include_cached_tokens():
    usage = ResponseTranslator.bedrock_to_openai(_claude_response(), "m", "r").usage
    assert usage.prompt_tokens == 12 + 300 + 9000
    assert usage.total_tokens == usage.prompt_tokens + 50
    assert usage.prompt_tokens_details.cached_tokens == 9000
    assert usage.prompt_tokens_details.cached_tokens <= usage.prompt_tokens


def test_chat_stream_usage_chunk_includes_cached_tokens():
    chunk = ResponseTranslator.create_stream_usage_chunk(
        request_id="r",
        model="m",
        prompt_tokens=12,
        completion_tokens=50,
        cache_creation_input_tokens=300,
        cache_read_input_tokens=9000,
    )
    usage = json.loads(chunk[len("data: ") :])["usage"]
    assert usage["prompt_tokens"] == 9312
    assert usage["total_tokens"] == 9362
    assert usage["prompt_tokens_details"]["cached_tokens"] == 9000


class _CaptureTasks:
    def create_task(self, coro, task_name="background_task"):
        coro.close()


def _capture_record_usage(captured):
    def fake_record_usage(**kwargs):
        captured.append(kwargs)

        async def complete():
            return None

        return complete()

    return fake_record_usage


@pytest.mark.asyncio
async def test_messages_gpt_stream_reports_input_and_cache_usage():
    usage = responses_build_usage(
        {
            "input_tokens": 5000,
            "output_tokens": 120,
            "input_tokens_details": {"cached_tokens": 4096, "cache_write_tokens": 0},
        }
    )

    async def stream(_payload, **_kwargs):
        yield f"data: {json.dumps({'usage': usage, 'choices': []})}\n\n"

    recorded = []
    events = []
    with (
        patch.object(MantleClient, "invoke_stream", stream),
        patch.object(messages, "record_usage", _capture_record_usage(recorded)),
        patch.object(messages, "background_tasks", _CaptureTasks()),
    ):
        async for raw in messages._stream_mantle_as_anthropic(
            payload={},
            request_id="req-usage",
            model="openai.gpt-5.6",
            token=cast(APIToken, SimpleNamespace(id=uuid4(), user_id=uuid4())),
            start_time=0.0,
        ):
            for line in raw.splitlines():
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))

    final = [e for e in events if e.get("type") == "message_delta"][-1]
    assert final["usage"] == {
        "input_tokens": 904,
        "output_tokens": 120,
        "cache_read_input_tokens": 4096,
    }
    assert recorded[0]["prompt_tokens"] == 904
    assert recorded[0]["cache_read_input_tokens"] == 4096
