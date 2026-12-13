"""
Request/response translator between OpenAI and Bedrock formats.
"""

import time

from app.services.request_errors import reject_malformed
from app.services.system_messages import (
    order_after_next_user,
    stays_in_place,
    supports_mid_conversation_system,
)
from app.schemas.bedrock import BedrockMessage, BedrockRequest, BedrockResponse
from app.schemas.openai import (
    ChatCompletionChoice,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    UsageInfo,
)

# Bedrock/Converse stop_reason -> OpenAI finish_reason. OpenAI clients (e.g. pi)
# validate finish_reason against the spec's enum, so passing Bedrock values
# like "end_turn" through verbatim makes them error
# ("Provider finish_reason: end_turn"). Map to the allowed set instead.
_STOP_REASON_TO_FINISH_REASON = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "content_filtered": "content_filter",
    "guardrail_intervened": "content_filter",
}


def map_stop_reason_to_finish_reason(stop_reason: str | None) -> str:
    """Map a Bedrock stop_reason to a spec-valid OpenAI finish_reason."""
    if not stop_reason:
        return "stop"
    return _STOP_REASON_TO_FINISH_REASON.get(stop_reason, "stop")


# Bedrock accepts images up to 3.75 MB; leave headroom but stop runaway
# downloads well before they threaten pod memory.
MAX_REMOTE_IMAGE_BYTES = 10 * 1024 * 1024


class RequestTranslator:
    """Translates OpenAI requests to Bedrock format."""

    @staticmethod
    def _parse_base64_image(data_url: str):
        """
        Parse base64 encoded image from data URL.

        Args:
            data_url: Data URL like "data:image/jpeg;base64,..."

        Returns:
            BedrockContentPart with image data
        """
        from app.schemas.bedrock import BedrockContentPart

        # Parse data URL
        if not data_url.startswith("data:"):
            raise ValueError("Invalid data URL format")

        # Extract media type and base64 data
        header, data = data_url.split(",", 1)
        media_type = header.split(":")[1].split(";")[0]  # e.g., "image/jpeg"

        return BedrockContentPart(
            type="image",
            source={"type": "base64", "media_type": media_type, "data": data},
        )

    @staticmethod
    async def _fetch_and_encode_image(image_url: str):
        """Fetch a public image URL and encode it as a base64 content part.

        The URL comes from the request body, so it goes through
        fetch_public_url: public addresses only, no redirects, size-capped.
        """
        import base64

        from app.core.safe_fetch import UnsafeURLError, fetch_public_url
        from app.schemas.bedrock import BedrockContentPart

        try:
            body, content_type = await fetch_public_url(
                image_url,
                max_bytes=MAX_REMOTE_IMAGE_BYTES,
                content_type_prefix="image/",
            )
        except UnsafeURLError as e:
            raise ValueError(f"Failed to fetch image from URL: {e}") from e

        media_type = content_type.split(";", 1)[0].strip() or "image/jpeg"
        return BedrockContentPart(
            type="image",
            source={
                "type": "base64",
                "media_type": media_type,
                "data": base64.b64encode(body).decode("utf-8"),
            },
        )

    @staticmethod
    @reject_malformed
    async def openai_to_bedrock(request: ChatCompletionRequest) -> BedrockRequest:
        """
        Convert OpenAI chat completion request to Bedrock format.

        Args:
            request: OpenAI format request

        Returns:
            Bedrock format request
        """
        from app.schemas.bedrock import BedrockContentPart

        import logging

        logger = logging.getLogger(__name__)

        def cache_control_for(part) -> dict | None:
            cache_control = getattr(part, "cache_control", None)
            if cache_control is None:
                return None
            if hasattr(cache_control, "model_dump"):
                return cache_control.model_dump(exclude_none=True)
            return dict(cache_control)

        def merge_system_content(
            current: str | list[BedrockContentPart] | None,
            new: str | list[BedrockContentPart],
        ) -> str | list[BedrockContentPart]:
            if current is None:
                return new
            # Every system / developer message applies, in order. Plain
            # strings are joined; structured parts are kept when a client
            # marked an explicit cache boundary.
            if isinstance(current, str) and isinstance(new, str):
                return "\n\n".join(text for text in (current, new) if text)

            def as_parts(
                value: str | list[BedrockContentPart],
            ) -> list[BedrockContentPart]:
                if isinstance(value, str):
                    return [BedrockContentPart(type="text", text=value)]
                return list(value)

            previous_parts = as_parts(current)
            next_parts = as_parts(new)
            if previous_parts and next_parts and next_parts[0].text is not None:
                next_parts[0] = next_parts[0].model_copy(
                    update={"text": f"\n\n{next_parts[0].text}"}
                )
            return previous_parts + next_parts

        # Warn about ignored OpenAI parameters
        if request.n and request.n != 1:
            logger.warning(
                f"OpenAI parameter 'n' (n={request.n}) is not supported by Bedrock and will be ignored. "
                "Only single completion (n=1) is supported."
            )
        if request.presence_penalty and request.presence_penalty != 0.0:
            logger.warning(
                f"OpenAI parameter 'presence_penalty' ({request.presence_penalty}) is not supported by Bedrock and will be ignored."
            )
        if request.frequency_penalty and request.frequency_penalty != 0.0:
            logger.warning(
                f"OpenAI parameter 'frequency_penalty' ({request.frequency_penalty}) is not supported by Bedrock and will be ignored."
            )

        # Extract system message if present
        system_message = None
        messages = []
        # Index in ``messages`` of each system / developer message ->
        # (the form merged into top-level system, whether it is text only).
        system_slots: dict[int, tuple] = {}

        # Track tool_use IDs to validate tool_result blocks
        expected_tool_results = set()

        # Collect consecutive tool messages to merge into one user message
        i = 0
        while i < len(request.messages):
            msg = request.messages[i]

            # Handle tool role messages - collect all consecutive tool messages
            if msg.role == "tool":
                tool_results = []
                while i < len(request.messages) and request.messages[i].role == "tool":
                    tool_msg = request.messages[i]

                    # Only include tool results that have corresponding tool_use
                    if tool_msg.tool_call_id not in expected_tool_results:
                        logger.warning(
                            f"Dropping invalid tool result: tool_call_id={tool_msg.tool_call_id} has no corresponding tool_use. "
                            f"Expected tool_use IDs: {expected_tool_results}. "
                            "This tool result will be silently dropped from the Bedrock request."
                        )
                        i += 1
                        continue

                    # Extract text content from msg.content
                    content_text = ""
                    tool_cache_control = None
                    if isinstance(tool_msg.content, str):
                        content_text = tool_msg.content
                    elif isinstance(tool_msg.content, list):
                        # Extract text from ContentPart list
                        content_text = " ".join(
                            part.text
                            for part in tool_msg.content
                            if hasattr(part, "text") and part.text
                        )
                        # A client breakpoint on the tool output (agent loops
                        # mark the newest one) goes on the tool_result block.
                        tool_cache_control = next(
                            (
                                cache_control_for(part)
                                for part in reversed(tool_msg.content)
                                if cache_control_for(part)
                            ),
                            None,
                        )

                    tool_results.append(
                        BedrockContentPart(
                            type="tool_result",
                            tool_use_id=tool_msg.tool_call_id,
                            content=content_text,
                            cache_control=tool_cache_control,
                        )
                    )
                    expected_tool_results.discard(tool_msg.tool_call_id)
                    i += 1

                # Add all tool results as one user message (if any valid results)
                if tool_results:
                    messages.append(BedrockMessage(role="user", content=tool_results))
                continue

            # Handle assistant messages with tool_calls
            if msg.role == "assistant" and msg.tool_calls:
                # Check if next message(s) are tool results
                # If not, skip this assistant message with tool_calls to avoid validation error
                has_tool_results = False
                if i + 1 < len(request.messages):
                    next_msg = request.messages[i + 1]
                    if next_msg.role == "tool":
                        has_tool_results = True

                # Only include assistant message with tool_calls if followed by tool results
                if not has_tool_results:
                    logger.warning(
                        f"Skipping assistant message with tool_calls at index {i} "
                        "because it's not followed by tool results"
                    )
                    i += 1
                    continue

                # Track tool_use IDs for validation
                for tool_call in msg.tool_calls:
                    expected_tool_results.add(tool_call.id)
                # Convert tool_calls to Bedrock format
                import json

                content_parts = []
                # Add text content if present
                if msg.content:
                    if isinstance(msg.content, str):
                        content_parts.append(
                            BedrockContentPart(type="text", text=msg.content)
                        )
                    elif isinstance(msg.content, list):
                        # Extract text from ContentPart list
                        for part in msg.content:
                            if (
                                hasattr(part, "type")
                                and part.type == "text"
                                and hasattr(part, "text")
                            ):
                                content_parts.append(
                                    BedrockContentPart(
                                        type="text",
                                        text=part.text,
                                        cache_control=cache_control_for(part),
                                    )
                                )
                # Add tool_use blocks
                for tool_call in msg.tool_calls:
                    if tool_call.type == "function":
                        raw_arguments = tool_call.function.get("arguments", "{}")
                        try:
                            parsed_arguments = json.loads(raw_arguments)
                        except (TypeError, json.JSONDecodeError) as exc:
                            raise ValueError(
                                f"Invalid tool-call arguments for {tool_call.id}"
                            ) from exc
                        content_parts.append(
                            BedrockContentPart(
                                type="tool_use",
                                id=tool_call.id,
                                name=tool_call.function.get("name", ""),
                                input=parsed_arguments,
                            )
                        )
                messages.append(BedrockMessage(role="assistant", content=content_parts))
                i += 1
                continue

            # Handle both string and array content formats
            if isinstance(msg.content, list):
                # Multimodal format - preserve images and text
                content_parts = []
                for part in msg.content:
                    if part.type == "text" and part.text:
                        content_parts.append(
                            BedrockContentPart(
                                type="text",
                                text=part.text,
                                cache_control=cache_control_for(part),
                            )
                        )
                    elif part.type == "image_url" and part.image_url:
                        # Convert OpenAI image_url format to Bedrock format
                        image_url = part.image_url.get("url", "")
                        if image_url.startswith("data:"):
                            # Base64 encoded image
                            image_part = RequestTranslator._parse_base64_image(
                                image_url
                            )
                        else:
                            # URL-based image - fetch and convert to base64
                            image_part = (
                                await RequestTranslator._fetch_and_encode_image(
                                    image_url
                                )
                            )
                        image_part.cache_control = cache_control_for(part)
                        content_parts.append(image_part)

                if msg.role == "system":
                    # Preserve content blocks when a client selected an exact
                    # cache boundary; retain the legacy flattened form otherwise.
                    if any(part.cache_control for part in content_parts):
                        new_system_content = content_parts
                    else:
                        new_system_content = " ".join(
                            part.text
                            for part in content_parts
                            if part.type == "text" and part.text
                        )
                    text_only = bool(content_parts) and all(
                        part.type == "text" for part in content_parts
                    )
                    system_slots[len(messages)] = (new_system_content, text_only)
                    messages.append(
                        BedrockMessage(role="system", content=content_parts)
                    )
                else:
                    messages.append(
                        BedrockMessage(role=msg.role, content=content_parts)
                    )
                i += 1
                continue

            # String content format
            if msg.role == "system":
                system_slots[len(messages)] = (msg.content or "", bool(msg.content))
                messages.append(
                    BedrockMessage(role="system", content=msg.content or "")
                )
            else:
                messages.append(
                    BedrockMessage(role=msg.role, content=msg.content or "")
                )
            i += 1

        # System / developer messages: a Claude model that reads
        # mid-conversation system messages gets them in the conversation, so
        # a new instruction is appended to the prompt instead of rewriting
        # its start (app.services.system_messages). One placed right before
        # a user message moves to just after it, the nearest position the
        # API accepts. Everything else - leading ones, other positions the
        # API rejects, other models - is merged into the top-level system,
        # in order, as before.
        if supports_mid_conversation_system(request.model):
            order = order_after_next_user([m.role for m in messages])
        else:
            order = list(range(len(messages)))
        ordered = [messages[k] for k in order]
        slots = [system_slots.get(k) for k in order]
        in_place = stays_in_place([m.role for m in ordered], request.model)
        placed: list[BedrockMessage] = []
        for message, slot, keep in zip(ordered, slots, in_place):
            if slot is None:
                placed.append(message)
                continue
            merge_form, text_only = slot
            if keep and text_only:
                placed.append(message)
            else:
                system_message = merge_system_content(system_message, merge_form)
        messages = placed

        # Chat responses now carry Claude's reasoning as reasoning_content.
        # Adaptive thinking defaults to display "omitted" (empty text) on
        # Claude Opus 4.7 and later, and a Chat client has no other way to
        # ask for it, so show the summary unless the client chose a display.
        additional_fields = request.bedrock_additional_model_request_fields
        thinking = (additional_fields or {}).get("thinking")
        if (
            "claude" in request.model.lower()
            and isinstance(thinking, dict)
            and thinking.get("type") == "adaptive"
            and "display" not in thinking
        ):
            additional_fields = {
                **additional_fields,
                "thinking": {**thinking, "display": "summarized"},
            }

        # Build Bedrock request
        # Use temperature if provided, otherwise use top_p (but not both)
        bedrock_request = BedrockRequest(
            max_tokens=request.max_completion_tokens or request.max_tokens or 4096,
            messages=messages,
            temperature=request.temperature
            if request.temperature is not None
            else None,
            top_p=request.top_p
            if request.temperature is None and request.top_p is not None
            else None,
            system=system_message,
            # Pass through Bedrock-specific parameters
            guardrail_config=request.bedrock_guardrail_config,
            additional_model_request_fields=additional_fields,
            trace=request.bedrock_trace,
            performance_config=request.bedrock_performance_config,
            prompt_caching=request.bedrock_prompt_caching,
            prompt_variables=request.bedrock_prompt_variables,
            additional_model_response_field_paths=request.bedrock_additional_model_response_field_paths,
            request_metadata=request.bedrock_request_metadata,
            auto_cache=request.bedrock_auto_cache,
            cache_ttl=request.bedrock_cache_ttl,
        )

        # Debug logging
        import logging

        logger = logging.getLogger(__name__)
        logger.info(f"Bedrock request messages: {len(messages)} messages")
        for idx, msg in enumerate(messages):
            if isinstance(msg.content, list):
                content_types = [c.type for c in msg.content]
                logger.info(
                    f"  Message {idx}: role={msg.role}, content_types={content_types}"
                )
            else:
                logger.info(f"  Message {idx}: role={msg.role}, content=string")

        # Add stop sequences if provided
        if request.stop:
            if isinstance(request.stop, str):
                bedrock_request.stop_sequences = [request.stop]
            else:
                bedrock_request.stop_sequences = request.stop

        # response_format: a strict json_schema becomes Claude's
        # output_config.format (gated per model in the body builder). Bedrock
        # enforces every schema strictly, so non-strict schemas and
        # json_object, which Claude has no mode for, are not sent.
        response_format = request.response_format or {}
        if response_format.get("type") == "json_schema":
            json_schema = response_format.get("json_schema") or {}
            if json_schema.get("strict") and isinstance(
                json_schema.get("schema"), dict
            ):
                bedrock_request.response_format_schema = json_schema["schema"]
            else:
                logger.info("response_format json_schema without strict: not applied")
        elif response_format.get("type") == "json_object":
            logger.info("response_format json_object has no Bedrock equivalent")

        # Convert tools if provided
        if request.tools:
            from app.schemas.bedrock import BedrockTool

            bedrock_tools = []
            for tool in request.tools:
                if tool.get("type") == "function":
                    func = tool.get("function", {})
                    bedrock_tools.append(
                        BedrockTool(
                            name=func.get("name", ""),
                            description=func.get("description", ""),
                            input_schema=func.get("parameters", {}),
                            strict=func.get("strict"),
                            cache_control=tool.get("cache_control"),
                        )
                    )
            if bedrock_tools:
                bedrock_request.tools = bedrock_tools

        # Convert tool_choice if provided
        if request.tool_choice:
            if isinstance(request.tool_choice, str):
                if request.tool_choice == "auto":
                    bedrock_request.tool_choice = {"type": "auto"}
                elif request.tool_choice == "none":
                    bedrock_request.tool_choice = {"type": "none"}
                elif request.tool_choice == "required":
                    bedrock_request.tool_choice = {"type": "any"}
            elif isinstance(request.tool_choice, dict):
                # {"type": "function", "function": {"name": "..."}}
                if request.tool_choice.get("type") == "function":
                    func_name = request.tool_choice.get("function", {}).get("name")
                    if func_name:
                        bedrock_request.tool_choice = {
                            "type": "tool",
                            "name": func_name,
                        }

        return bedrock_request


class ResponseTranslator:
    """Translates Bedrock responses to OpenAI format."""

    @staticmethod
    def bedrock_to_openai(
        bedrock_response: BedrockResponse, model: str, request_id: str
    ) -> ChatCompletionResponse:
        """
        Convert Bedrock response to OpenAI format.

        Args:
            bedrock_response: Bedrock format response
            model: Model name used
            request_id: Unique request ID

        Returns:
            OpenAI format response
        """
        import json
        from app.schemas.openai import ToolCall

        # Extract text content and tool calls from Bedrock response
        content = ""
        tool_calls = []

        reasoning_parts = []
        for block in bedrock_response.content:
            if block.type == "thinking":
                # Claude thinking (empty text when display is "omitted").
                if block.thinking:
                    reasoning_parts.append(block.thinking)
                continue
            if block.type == "reasoning":
                if block.text:
                    reasoning_parts.append(block.text)
                continue
            if block.type == "text" and block.text:
                content += block.text
            elif block.type == "tool_use":
                # Convert Bedrock tool_use to OpenAI tool_call format
                tool_call = ToolCall(
                    id=block.id or f"call_{len(tool_calls)}",
                    type="function",
                    function={
                        "name": block.name or "",
                        "arguments": json.dumps(block.input or {}),
                    },
                )
                tool_calls.append(tool_call)

        # Create OpenAI format message
        message = ChatMessage(
            role="assistant",
            content=content if content else None,
            tool_calls=tool_calls if tool_calls else None,
            reasoning_content="".join(reasoning_parts) or None,
        )

        # Map Bedrock stop_reason to a spec-valid OpenAI finish_reason
        finish_reason = map_stop_reason_to_finish_reason(bedrock_response.stop_reason)

        # Create choice
        choice = ChatCompletionChoice(
            index=0,
            message=message,
            finish_reason=finish_reason,
        )

        # Create usage info
        from app.schemas.openai import PromptTokensDetails

        cache_creation = bedrock_response.usage.cache_creation_input_tokens or 0
        cache_read = bedrock_response.usage.cache_read_input_tokens or 0
        prompt_tokens_details = None
        if cache_creation or cache_read:
            prompt_tokens_details = PromptTokensDetails(
                cached_tokens=cache_read,
                cache_creation_tokens=cache_creation,
            )

        # OpenAI counts cached prompt tokens inside prompt_tokens
        # (cached_tokens is a subset); Bedrock reports them apart.
        input_tokens = (
            (bedrock_response.usage.input_tokens or 0) + cache_creation + cache_read
        )
        output_tokens = bedrock_response.usage.output_tokens or 0
        usage = UsageInfo(
            prompt_tokens=input_tokens,
            completion_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            prompt_tokens_details=prompt_tokens_details,
        )

        # Build OpenAI response
        return ChatCompletionResponse(
            id=request_id,
            created=int(time.time()),
            model=model,
            choices=[choice],
            usage=usage,
        )

    @staticmethod
    def create_stream_chunk(
        request_id: str,
        model: str,
        delta_content: str = "",
        finish_reason: str | None = None,
        tool_calls: list | None = None,
        reasoning_content: str = "",
    ) -> str:
        """
        Create OpenAI streaming response chunk in SSE format.

        Args:
            request_id: Unique request ID
            model: Model name
            delta_content: Content delta for this chunk
            finish_reason: Finish reason if stream is ending
            tool_calls: Tool calls delta for this chunk

        Returns:
            SSE formatted string
        """
        from app.schemas.openai import (
            ChatCompletionStreamChoice,
            ChatCompletionStreamResponse,
        )

        # Build delta
        delta = {}
        if reasoning_content:
            delta["reasoning_content"] = reasoning_content
        if delta_content:
            delta["content"] = delta_content
        if tool_calls:
            delta["tool_calls"] = tool_calls
        if finish_reason:
            delta["finish_reason"] = finish_reason

        # Create choice
        choice = ChatCompletionStreamChoice(
            index=0, delta=delta, finish_reason=finish_reason
        )

        # Create stream response
        chunk = ChatCompletionStreamResponse(
            id=request_id,
            created=int(time.time()),
            model=model,
            choices=[choice],
        )

        # Format as SSE
        return f"data: {chunk.model_dump_json()}\n\n"

    @staticmethod
    def create_stream_usage_chunk(
        request_id: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cache_creation_input_tokens: int = 0,
        cache_read_input_tokens: int = 0,
    ) -> str:
        """
        Create a final streaming chunk with usage information.

        Per OpenAI spec, this chunk has empty choices and includes usage.
        """
        from app.schemas.openai import (
            ChatCompletionStreamResponse,
            PromptTokensDetails,
            UsageInfo,
        )

        prompt_tokens_details = None
        if cache_creation_input_tokens or cache_read_input_tokens:
            prompt_tokens_details = PromptTokensDetails(
                cached_tokens=cache_read_input_tokens,
                cache_creation_tokens=cache_creation_input_tokens,
            )

        # prompt_tokens arrives as Bedrock's uncached input; OpenAI's
        # prompt_tokens includes the cached part.
        prompt_tokens = (
            prompt_tokens + cache_creation_input_tokens + cache_read_input_tokens
        )
        usage = UsageInfo(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            prompt_tokens_details=prompt_tokens_details,
        )

        chunk = ChatCompletionStreamResponse(
            id=request_id,
            created=int(time.time()),
            model=model,
            choices=[],
            usage=usage,
        )

        return f"data: {chunk.model_dump_json()}\n\n"

    @staticmethod
    def create_stream_done() -> str:
        """Create stream done marker."""
        return "data: [DONE]\n\n"
