"""
Request/response translator between Anthropic Messages API and Bedrock formats.

Since Bedrock Anthropic models natively use the Messages API format,
most of the translation is near-passthrough. The main work is in
streaming event format conversion.
"""

import logging
from typing import Any

from app.services.request_errors import reject_malformed
from app.schemas.anthropic import (
    AnthropicImageContent,
    AnthropicImageSource,
    AnthropicMessagesRequest,
    AnthropicMessagesResponse,
    AnthropicResponseRedactedThinkingContent,
    AnthropicResponseTextContent,
    AnthropicResponseThinkingContent,
    AnthropicResponseToolUseContent,
    AnthropicUsage,
)
from app.schemas.bedrock import (
    BedrockContentPart,
    BedrockMessage,
    BedrockRequest,
    BedrockResponse,
    BedrockStreamEvent,
    BedrockTool,
)

logger = logging.getLogger(__name__)

# anthropic-beta values forwarded to InvokeModel as ``anthropic_beta``: the
# betas AWS documents for the fields this proxy forwards (per-turn effort,
# thinking.block_binding, thinking.display "updates", the legacy effort
# wrapper and computer_20251124). Anything else a client sends
# (claude-code-*, oauth-*, ...) is still dropped, so an unsupported beta can't
# turn a request that works today into a 400.
FORWARDED_ANTHROPIC_BETAS = frozenset(
    {
        "effort-2025-11-24",
        "mid-conversation-output-config-2026-07-01",
        "mid-conversation-effort-2026-08-01",
        "per-turn-control-2026-07-01",
        "per-message-effort-2026-07-01",
        "thinking-binding-controls-2026-08-01",
        "thinking-display-updates-2026-08-18",
        "computer-use-2025-11-24",
    }
)


def forwarded_anthropic_betas(header_values: list[str]) -> list[str]:
    """Return the allowlisted betas from ``anthropic-beta`` header values."""
    betas: list[str] = []
    for value in header_values:
        for beta in value.split(","):
            beta = beta.strip()
            if beta in FORWARDED_ANTHROPIC_BETAS and beta not in betas:
                betas.append(beta)
    return betas


async def inline_remote_images(request: AnthropicMessagesRequest) -> None:
    """Replace URL image sources with fetched base64 data, in place.

    Claude on Bedrock accepts base64 image sources only. Covers images in
    message content and inside ``tool_result`` content. The fetch goes
    through the same public-URL guard and size cap as the chat endpoint.
    """
    from app.services.translator import RequestTranslator

    async def inline(source: dict) -> dict:
        fetched = await RequestTranslator._fetch_and_encode_image(source["url"])
        return fetched.source

    def is_url_source(source: Any) -> bool:
        return (
            isinstance(source, dict)
            and source.get("type") == "url"
            and isinstance(source.get("url"), str)
        )

    for message in request.messages:
        if not isinstance(message.content, list):
            continue
        for block in message.content:
            if isinstance(block, AnthropicImageContent):
                if block.source.type == "url" and block.source.url:
                    fetched = await inline({"url": block.source.url})
                    block.source = AnthropicImageSource(**fetched)
                continue
            if isinstance(block, dict):
                block_type, nested = block.get("type"), block.get("content")
                if block_type == "image" and is_url_source(block.get("source")):
                    block["source"] = await inline(block["source"])
            else:
                block_type = getattr(block, "type", None)
                nested = getattr(block, "content", None)
            if block_type != "tool_result" or not isinstance(nested, list):
                continue
            for item in nested:
                if (
                    isinstance(item, dict)
                    and item.get("type") == "image"
                    and is_url_source(item.get("source"))
                ):
                    item["source"] = await inline(item["source"])


class AnthropicRequestTranslator:
    """Translates Anthropic Messages API requests to Bedrock format."""

    @staticmethod
    @reject_malformed
    def to_bedrock(request: AnthropicMessagesRequest) -> BedrockRequest:
        """
        Convert Anthropic Messages API request to internal BedrockRequest.

        The formats are very similar since Bedrock Anthropic models use
        the Messages API natively. Main conversion is structural.
        """
        # Convert messages
        messages = []
        for msg in request.messages:
            if isinstance(msg.content, str):
                messages.append(
                    BedrockMessage(
                        role=msg.role,
                        content=msg.content,
                        output_config=msg.output_config,
                    )
                )
            elif isinstance(msg.content, list):
                parts = []
                for block in msg.content:
                    if isinstance(block, dict):
                        part_dict = block
                    else:
                        part_dict = block.model_dump(exclude_none=True)

                    block_type = part_dict.get("type")

                    if block_type == "text":
                        parts.append(
                            BedrockContentPart(
                                type="text",
                                text=part_dict.get("text", ""),
                                cache_control=part_dict.get("cache_control"),
                            )
                        )
                    elif block_type == "image":
                        source = part_dict.get("source") or {}
                        if source.get("type", "base64") == "base64":
                            source = {
                                "type": "base64",
                                "media_type": source.get("media_type", "image/jpeg"),
                                "data": source.get("data", ""),
                            }
                        # Other source types pass through unchanged; the
                        # endpoint inlines URL images first (Bedrock only
                        # takes base64).
                        parts.append(
                            BedrockContentPart(
                                type="image",
                                source=source,
                                cache_control=part_dict.get("cache_control"),
                            )
                        )
                    elif block_type == "tool_use":
                        parts.append(
                            BedrockContentPart(
                                type="tool_use",
                                id=part_dict.get("id", ""),
                                name=part_dict.get("name", ""),
                                input=part_dict.get("input", {}),
                                cache_control=part_dict.get("cache_control"),
                            )
                        )
                    elif block_type == "tool_result":
                        content_val = part_dict.get("content", "")
                        parts.append(
                            BedrockContentPart(
                                type="tool_result",
                                tool_use_id=part_dict.get("tool_use_id", ""),
                                content=content_val
                                if isinstance(content_val, (str, list))
                                else str(content_val),
                                is_error=part_dict.get("is_error"),
                                cache_control=part_dict.get("cache_control"),
                            )
                        )
                    elif block_type == "thinking":
                        parts.append(
                            BedrockContentPart(
                                type="thinking",
                                thinking=part_dict.get("thinking", ""),
                                signature=part_dict.get("signature"),
                            )
                        )
                    elif block_type == "redacted_thinking":
                        parts.append(
                            BedrockContentPart(
                                type="redacted_thinking",
                                data=part_dict.get("data", ""),
                            )
                        )
                    else:
                        # Unknown type (document, search_result, ...): pass
                        # through with all its fields.
                        parts.append(part_dict)

                messages.append(
                    BedrockMessage(
                        role=msg.role, content=parts, output_config=msg.output_config
                    )
                )

        # Preserve structured system blocks so explicit cache markers survive.
        system_content = None
        if request.system:
            if isinstance(request.system, str):
                system_content = request.system
            elif isinstance(request.system, list):
                if any(block.cache_control for block in request.system):
                    system_content = [
                        BedrockContentPart(
                            type="text",
                            text=block.text,
                            cache_control=block.cache_control,
                        )
                        for block in request.system
                    ]
                else:
                    system_content = " ".join(block.text for block in request.system)

        # Build additional_model_request_fields for thinking, top_k, etc.
        additional_fields = {}
        if request.thinking:
            thinking_dict = request.thinking.model_dump(exclude_none=True)
            additional_fields["thinking"] = thinking_dict
        if request.top_k is not None:
            additional_fields["top_k"] = request.top_k

        if request.disable_parallel_tool_use is not None:
            additional_fields["disable_parallel_tool_use"] = (
                request.disable_parallel_tool_use
            )

        # Convert tools
        bedrock_tools = None
        if request.tools:
            # defer_loading only means something next to a tool search tool.
            # Without one (Claude Code announces deferred tools with
            # tool_addition, which InvokeModel doesn't take), deferred tools
            # are loaded up front so they stay callable and the tool list
            # never changes mid-conversation.
            has_tool_search = any(
                (tool.type or "").startswith("tool_search_tool")
                for tool in request.tools
            )
            bedrock_tools = []
            for tool in request.tools:
                if tool.is_custom:
                    bedrock_tools.append(
                        BedrockTool(
                            name=tool.name,
                            description=tool.description or "",
                            input_schema=tool.input_schema,
                            strict=tool.strict,
                            cache_control=tool.cache_control,
                            defer_loading=(
                                has_tool_search
                                and (tool.model_extra or {}).get("defer_loading")
                                is True
                            )
                            or None,
                        )
                    )
                else:
                    bedrock_tools.append(
                        BedrockTool(
                            name=tool.name or "",
                            type=tool.type,
                            definition=tool.model_dump(exclude_none=True),
                            cache_control=tool.cache_control,
                        )
                    )

        bedrock_request = BedrockRequest(
            max_tokens=request.max_tokens,
            messages=messages,
            temperature=request.temperature,
            top_p=request.top_p,
            system=system_content,
            stop_sequences=request.stop_sequences,
            tools=bedrock_tools,
            tool_choice=request.tool_choice,
            additional_model_request_fields=additional_fields
            if additional_fields
            else None,
            output_config=request.output_config,
        )

        logger.info(
            f"Anthropic→Bedrock: {len(messages)} messages, model={request.model}"
        )
        return bedrock_request

    @staticmethod
    def to_bedrock_with_passthrough(request: AnthropicMessagesRequest) -> dict:
        """
        Build the raw Anthropic Messages API body for direct passthrough to
        invoke_model. This preserves cache_control markers and other native fields
        that would be lost in the BedrockRequest conversion.

        Returns a dict that can be passed to _build_anthropic_body logic or
        directly to invoke_model.
        """
        body = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": request.max_tokens,
        }

        # Messages - serialize directly preserving all fields
        messages = []
        for msg in request.messages:
            if isinstance(msg.content, str):
                messages.append({"role": msg.role, "content": msg.content})
            elif isinstance(msg.content, list):
                parts = []
                for block in msg.content:
                    if isinstance(block, dict):
                        part = dict(block)
                    else:
                        part = block.model_dump(exclude_none=True)
                    parts.append(part)
                messages.append({"role": msg.role, "content": parts})
        body["messages"] = messages

        # System
        if request.system:
            if isinstance(request.system, str):
                body["system"] = request.system
            elif isinstance(request.system, list):
                body["system"] = [
                    block.model_dump(exclude_none=True) for block in request.system
                ]

        # Optional fields
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.top_p is not None:
            body["top_p"] = request.top_p
        if request.top_k is not None:
            body["top_k"] = request.top_k
        if request.stop_sequences:
            body["stop_sequences"] = request.stop_sequences

        # Tools
        if request.tools:
            tools = []
            for tool in request.tools:
                tool_dict = {
                    "name": tool.name,
                    "input_schema": tool.input_schema,
                }
                if tool.description:
                    tool_dict["description"] = tool.description
                if tool.cache_control:
                    tool_dict["cache_control"] = tool.cache_control
                tools.append(tool_dict)
            body["tools"] = tools

        if request.tool_choice:
            body["tool_choice"] = request.tool_choice

        # Thinking
        if request.thinking:
            body["thinking"] = request.thinking.model_dump(exclude_none=True)

        # Metadata
        if request.metadata:
            body["metadata"] = request.metadata

        return body


class AnthropicResponseTranslator:
    """Translates Bedrock responses to Anthropic Messages API format."""

    @staticmethod
    def bedrock_to_anthropic(
        bedrock_response: BedrockResponse, model: str, request_id: str
    ) -> AnthropicMessagesResponse:
        """Convert Bedrock response to Anthropic Messages API format."""
        content = []

        for block in bedrock_response.content:
            if block.type == "text" and block.text:
                citations = (block.model_extra or {}).get("citations")
                extra = {"citations": citations} if citations else {}
                content.append(AnthropicResponseTextContent(text=block.text, **extra))
            elif block.type == "tool_use":
                content.append(
                    AnthropicResponseToolUseContent(
                        id=block.id or "",
                        name=block.name or "",
                        input=block.input or {},
                    )
                )
            elif block.type == "thinking":
                if block.thinking is not None:
                    content.append(
                        AnthropicResponseThinkingContent(
                            thinking=block.thinking,
                            signature=block.signature,
                        )
                    )
            elif block.type == "redacted_thinking":
                if block.data is not None:
                    content.append(
                        AnthropicResponseRedactedThinkingContent(data=block.data)
                    )
            elif block.type not in ("text", "reasoning"):
                # Block types this gateway doesn't model: returned as sent.
                # ("reasoning" is a non-Claude model's reasoning from
                # Converse; as a block it would be replayed and rejected.)
                content.append(block.model_dump(exclude_none=True))

        usage = AnthropicUsage(
            input_tokens=bedrock_response.usage.input_tokens or 0,
            output_tokens=bedrock_response.usage.output_tokens or 0,
            cache_creation_input_tokens=bedrock_response.usage.cache_creation_input_tokens
            or None,
            cache_read_input_tokens=bedrock_response.usage.cache_read_input_tokens
            or None,
        )

        extra = {}
        if bedrock_response.input_transformations is not None:
            extra["input_transformations"] = bedrock_response.input_transformations
        return AnthropicMessagesResponse(
            id=bedrock_response.id or request_id,
            content=content,
            model=model,
            stop_reason=bedrock_response.stop_reason,
            stop_sequence=bedrock_response.stop_sequence,
            usage=usage,
            **extra,
        )

    @staticmethod
    def create_stream_event(event_type: str, data: dict) -> str:
        """Create an Anthropic SSE formatted event.

        Anthropic format: "event: {type}\\ndata: {json}\\n\\n"
        """
        import json

        return f"event: {event_type}\ndata: {json.dumps(data)}\n\n"

    @staticmethod
    def bedrock_stream_to_anthropic_events(
        event: BedrockStreamEvent,
        model: str,
        request_id: str,
        accumulated_usage: dict,
    ) -> list[str]:
        """
        Convert a BedrockStreamEvent to Anthropic SSE event string(s).

        Args:
            event: Bedrock stream event
            model: Model name
            request_id: Request ID
            accumulated_usage: Mutable dict tracking usage across events

        Returns:
            List of SSE formatted strings
        """
        import json

        results = []

        if event.type == "message_start":
            # Collect input usage
            if event.usage:
                accumulated_usage["input_tokens"] = event.usage.input_tokens or 0
                accumulated_usage["cache_creation_input_tokens"] = (
                    event.usage.cache_creation_input_tokens or 0
                )
                accumulated_usage["cache_read_input_tokens"] = (
                    event.usage.cache_read_input_tokens or 0
                )
                if event.usage.cache_creation_1h_input_tokens is not None:
                    accumulated_usage["cache_creation_1h_input_tokens"] = (
                        event.usage.cache_creation_1h_input_tokens
                    )

            # Build message_start with initial message object
            usage_dict = {
                "input_tokens": accumulated_usage.get("input_tokens", 0),
                "output_tokens": 0,
            }
            cache_create = accumulated_usage.get("cache_creation_input_tokens", 0)
            cache_read = accumulated_usage.get("cache_read_input_tokens", 0)
            if cache_create:
                usage_dict["cache_creation_input_tokens"] = cache_create
            if cache_read:
                usage_dict["cache_read_input_tokens"] = cache_read

            message_data = {
                "type": "message_start",
                "message": {
                    "id": request_id,
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": model,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": usage_dict,
                },
            }
            results.append(
                f"event: message_start\ndata: {json.dumps(message_data)}\n\n"
            )

            # Send ping after message_start
            results.append(f"event: ping\ndata: {json.dumps({'type': 'ping'})}\n\n")

        elif event.type == "content_block_start":
            content_block: dict[str, Any] = {}
            if event.content_block:
                if isinstance(event.content_block, dict):
                    content_block = dict(event.content_block)
                else:
                    # Every field of the block as Claude sent it
                    # (redacted_thinking ``data``, newer block types).
                    content_block = event.content_block.model_dump(exclude_none=True)

                # Add default fields based on type
                block_type = content_block.get("type", "text")
                if block_type == "text" and "text" not in content_block:
                    content_block["text"] = ""
                elif block_type == "tool_use" and "input" not in content_block:
                    content_block["input"] = {}
                elif block_type == "thinking" and "thinking" not in content_block:
                    content_block["thinking"] = ""

            data = {
                "type": "content_block_start",
                "index": event.index or 0,
                "content_block": content_block,
            }
            results.append(f"event: content_block_start\ndata: {json.dumps(data)}\n\n")

        elif event.type == "content_block_delta":
            if event.delta and "reasoning" in event.delta:
                # A non-Claude model's reasoning (Converse): Chat clients get
                # it as reasoning_content; Messages clients don't get it as a
                # block they would replay.
                return results
            delta = {}
            if event.delta:
                if "text" in event.delta:
                    delta = {"type": "text_delta", "text": event.delta["text"]}
                elif "partial_json" in event.delta:
                    delta = {
                        "type": "input_json_delta",
                        "partial_json": event.delta["partial_json"],
                    }
                elif "thinking" in event.delta:
                    delta = {
                        "type": "thinking_delta",
                        "thinking": event.delta["thinking"],
                    }
                elif "signature" in event.delta:
                    delta = {
                        "type": "signature_delta",
                        "signature": event.delta["signature"],
                    }
                elif isinstance(event.delta.get("raw"), dict):
                    # citations_delta and newer delta types, as sent.
                    delta = event.delta["raw"]

            data = {
                "type": "content_block_delta",
                "index": event.index or 0,
                "delta": delta,
            }
            results.append(f"event: content_block_delta\ndata: {json.dumps(data)}\n\n")

        elif event.type == "content_block_stop":
            data = {
                "type": "content_block_stop",
                "index": event.index or 0,
            }
            results.append(f"event: content_block_stop\ndata: {json.dumps(data)}\n\n")

        elif event.type == "message_delta":
            # Anthropic InvokeModel reports output usage here; ConverseStream's
            # trailing metadata reports both input and output usage here.
            if event.usage:
                accumulated_usage["input_tokens"] = (
                    event.usage.input_tokens or accumulated_usage.get("input_tokens", 0)
                )
                accumulated_usage["output_tokens"] = (
                    event.usage.output_tokens
                    or accumulated_usage.get("output_tokens", 0)
                )
                accumulated_usage["cache_creation_input_tokens"] = (
                    event.usage.cache_creation_input_tokens
                    or accumulated_usage.get("cache_creation_input_tokens", 0)
                )
                accumulated_usage["cache_read_input_tokens"] = (
                    event.usage.cache_read_input_tokens
                    or accumulated_usage.get("cache_read_input_tokens", 0)
                )
                if event.usage.cache_creation_1h_input_tokens is not None:
                    accumulated_usage["cache_creation_1h_input_tokens"] = (
                        event.usage.cache_creation_1h_input_tokens
                    )

            stop_reason = event.delta.get("stop_reason") if event.delta else None
            stop_sequence = event.delta.get("stop_sequence") if event.delta else None

            usage_dict = {"output_tokens": accumulated_usage.get("output_tokens", 0)}

            data = {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": stop_sequence},
                "usage": usage_dict,
            }
            results.append(f"event: message_delta\ndata: {json.dumps(data)}\n\n")

        elif event.type == "message_stop":
            data = {"type": "message_stop"}
            results.append(f"event: message_stop\ndata: {json.dumps(data)}\n\n")

        return results
