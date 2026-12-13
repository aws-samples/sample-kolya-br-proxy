"""
Anthropic Messages API compatible request/response schemas.
"""

from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.schemas.common import ModelId


# --- Request schemas ---


def _text_value(value: Any) -> str:
    # Called from model validators, so a ValueError becomes a 4xx.
    if not isinstance(value, str):
        raise ValueError("text content must be a string")
    return value


def _extract_text(content: Any) -> str:
    """Flatten Anthropic content (str or list of text blocks) into plain text.

    Used to hoist ``system`` messages — which may carry either a bare string or
    a list of ``{"type": "text", "text": ...}`` blocks — into the top-level
    ``system`` field. Non-text blocks are ignored.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts: List[str] = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type", "text") == "text" and block.get("text"):
                    texts.append(_text_value(block["text"]))
            elif isinstance(block, str):
                texts.append(block)
            else:
                text = getattr(block, "text", None)
                if text:
                    texts.append(_text_value(text))
        return "\n".join(texts)
    return str(content)


def _content_has_cache_control(content: Any) -> bool:
    if not isinstance(content, list):
        return False
    for block in content:
        if isinstance(block, dict):
            if block.get("cache_control"):
                return True
        elif getattr(block, "cache_control", None):
            return True
    return False


def _structured_system_blocks(contents: List[Any]) -> List[Dict[str, Any]]:
    """Merge system sources while preserving marked content-block boundaries."""
    merged: List[Dict[str, Any]] = []
    for content in contents:
        source_blocks: List[Dict[str, Any]] = []
        if isinstance(content, str):
            if content:
                source_blocks.append({"type": "text", "text": content})
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    raw = block
                elif hasattr(block, "model_dump"):
                    raw = block.model_dump(exclude_none=True)
                else:
                    continue
                if raw.get("type", "text") != "text":
                    continue
                text = raw.get("text", "")
                if source_blocks:
                    text = f"\n{text}"
                converted = {"type": "text", "text": text}
                if raw.get("cache_control"):
                    converted["cache_control"] = raw["cache_control"]
                if text or converted.get("cache_control"):
                    source_blocks.append(converted)
        else:
            text = _extract_text(content)
            if text:
                source_blocks.append({"type": "text", "text": text})

        if merged and source_blocks:
            source_blocks[0]["text"] = f"\n\n{source_blocks[0]['text']}"
        merged.extend(source_blocks)
    return merged


class AnthropicTextContent(BaseModel):
    """Text content block."""

    type: Literal["text"] = "text"
    text: str
    cache_control: Optional[Dict[str, str]] = None


class AnthropicImageSource(BaseModel):
    """Image source for Anthropic format."""

    type: Literal["base64", "url"] = "base64"
    media_type: Optional[str] = None
    data: Optional[str] = None
    url: Optional[str] = None


class AnthropicImageContent(BaseModel):
    """Image content block."""

    type: Literal["image"] = "image"
    source: AnthropicImageSource
    cache_control: Optional[Dict[str, str]] = None


class AnthropicToolUseContent(BaseModel):
    """Tool use content block (in assistant messages)."""

    type: Literal["tool_use"] = "tool_use"
    id: str
    name: str
    input: Dict[str, Any]
    cache_control: Optional[Dict[str, str]] = None


class AnthropicToolResultContent(BaseModel):
    """Tool result content block (in user messages)."""

    type: Literal["tool_result"] = "tool_result"
    tool_use_id: str
    content: Optional[Union[str, List[Dict[str, Any]]]] = None
    is_error: Optional[bool] = None
    cache_control: Optional[Dict[str, str]] = None


class AnthropicThinkingContent(BaseModel):
    """Thinking content block."""

    type: Literal["thinking"] = "thinking"
    thinking: str = ""
    signature: Optional[str] = None


class AnthropicRedactedThinkingContent(BaseModel):
    """Redacted thinking content block."""

    type: Literal["redacted_thinking"] = "redacted_thinking"
    data: str


# Union of all content block types
AnthropicContentBlock = Union[
    AnthropicTextContent,
    AnthropicImageContent,
    AnthropicToolUseContent,
    AnthropicToolResultContent,
    AnthropicThinkingContent,
    AnthropicRedactedThinkingContent,
    Dict[str, Any],  # Fallback for unknown types
]


class AnthropicMessage(BaseModel):
    """Message in Anthropic format.

    Some clients (notably Claude Code) inject a ``system`` message into the
    ``messages`` array instead of the top-level ``system`` field. ``role``
    accepts ``system`` so those requests parse; ``AnthropicMessagesRequest``
    then hoists such messages into the top-level ``system`` field. The one
    exception is a system message that carries ``output_config`` (per-turn
    effort, a Bedrock beta): it only means something where the client put it,
    so it stays in ``messages``.
    """

    role: Literal["user", "assistant", "system"]
    content: Union[str, List[AnthropicContentBlock]]
    output_config: Optional[Dict[str, Any]] = None


class AnthropicToolDefinition(BaseModel):
    """Tool definition in Anthropic format.

    Custom tools carry ``name`` and ``input_schema``. Anthropic-defined tools
    (``bash_20250124``, ``text_editor_*``, ``memory_*``, ``computer_*``,
    toolsets, ...) carry a ``type`` instead and are forwarded to Claude as
    sent, which is why unknown fields are kept.
    """

    model_config = ConfigDict(extra="allow")

    type: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None
    input_schema: Optional[Dict[str, Any]] = None
    cache_control: Optional[Dict[str, str]] = None
    strict: Optional[bool] = None

    @property
    def is_custom(self) -> bool:
        return self.type in (None, "custom")

    @model_validator(mode="after")
    def _require_custom_tool_fields(self):
        if self.is_custom and (not self.name or self.input_schema is None):
            raise ValueError("custom tools require name and input_schema")
        return self


class AnthropicSystemBlock(BaseModel):
    """System content block."""

    type: Literal["text"] = "text"
    text: str
    cache_control: Optional[Dict[str, str]] = None


class AnthropicThinkingConfig(BaseModel):
    """Thinking configuration.

    Fields beyond ``type`` and ``budget_tokens`` (``display``,
    ``block_binding``, and whatever Anthropic adds next) are kept and
    forwarded unchanged; ``type`` is a plain string for the same reason.
    """

    model_config = ConfigDict(extra="allow")

    type: str = "enabled"
    budget_tokens: Optional[int] = None


class AnthropicMessagesRequest(BaseModel):
    """Anthropic Messages API request."""

    model: ModelId
    messages: List[AnthropicMessage]
    max_tokens: int = Field(ge=1)
    system: Optional[Union[str, List[AnthropicSystemBlock]]] = None
    temperature: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    top_p: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    top_k: Optional[int] = Field(default=None, ge=0)
    stop_sequences: Optional[List[str]] = None
    stream: Optional[bool] = False
    tools: Optional[List[AnthropicToolDefinition]] = None
    tool_choice: Optional[Dict[str, Any]] = None
    disable_parallel_tool_use: Optional[bool] = None
    metadata: Optional[Dict[str, Any]] = None
    thinking: Optional[AnthropicThinkingConfig] = None
    # effort / format / task_budget; forwarded to Claude unchanged.
    output_config: Optional[Dict[str, Any]] = None

    @model_validator(mode="before")
    @classmethod
    def _hoist_system_messages(cls, data: Any) -> Any:
        """Move ``system`` role messages into the top-level ``system`` field.

        Some clients (e.g. Claude Code) put a ``system`` message inside the
        ``messages`` array rather than the top-level ``system`` field, which
        older models reject. To stay compatible, pull those out and prepend
        their text to ``system``.

        A system message that carries ``output_config`` stays where it is:
        it is a per-turn setting (Bedrock's per-turn effort beta) that only
        applies at its position, and hoisting it would drop the setting.
        """
        if not isinstance(data, dict):
            return data
        messages = data.get("messages")
        if not isinstance(messages, list):
            return data

        system_contents: List[Any] = []
        kept: List[Any] = []
        for msg in messages:
            if (
                isinstance(msg, dict)
                and msg.get("role") == "system"
                and not msg.get("output_config")
            ):
                system_contents.append(msg.get("content"))
            else:
                kept.append(msg)
        if not system_contents:
            return data

        # Prepend hoisted system content to any existing top-level system.
        existing = data.get("system")
        all_system_content = list(system_contents)
        if existing:
            all_system_content.append(existing)

        if any(_content_has_cache_control(item) for item in all_system_content):
            data["system"] = _structured_system_blocks(all_system_content)
        else:
            parts = [_extract_text(item) for item in all_system_content]
            data["system"] = "\n\n".join(part for part in parts if part)
        data["messages"] = kept
        return data

    @model_validator(mode="after")
    def _validate_cache_breakpoint_limit(self):
        count = 0
        if isinstance(self.system, list):
            count += sum(1 for block in self.system if block.cache_control is not None)
        for message in self.messages:
            if isinstance(message.content, list):
                count += sum(
                    1
                    for block in message.content
                    if (
                        block.get("cache_control")
                        if isinstance(block, dict)
                        else getattr(block, "cache_control", None)
                    )
                    is not None
                )
        count += sum(1 for tool in self.tools or [] if tool.cache_control is not None)
        if count > 4:
            raise ValueError("At most 4 prompt cache breakpoints are allowed")
        return self


# --- Response schemas ---


class AnthropicUsage(BaseModel):
    """Usage information in Anthropic format."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: Optional[int] = None
    cache_read_input_tokens: Optional[int] = None


class AnthropicResponseTextContent(BaseModel):
    """Text content block in response.

    Extra fields (``citations``) are kept when Claude returns them.
    """

    model_config = ConfigDict(extra="allow")

    type: Literal["text"] = "text"
    text: str


class AnthropicResponseToolUseContent(BaseModel):
    """Tool use content block in response."""

    type: Literal["tool_use"] = "tool_use"
    id: str
    name: str
    input: Dict[str, Any]


class AnthropicResponseThinkingContent(BaseModel):
    """Thinking content block in response."""

    type: Literal["thinking"] = "thinking"
    thinking: str
    signature: Optional[str] = None


class AnthropicResponseRedactedThinkingContent(BaseModel):
    """Redacted thinking content block in response."""

    type: Literal["redacted_thinking"] = "redacted_thinking"
    data: str


AnthropicResponseContentBlock = Union[
    AnthropicResponseTextContent,
    AnthropicResponseToolUseContent,
    AnthropicResponseThinkingContent,
    AnthropicResponseRedactedThinkingContent,
    Dict[str, Any],  # Block types the gateway doesn't model, returned as sent
]


class AnthropicMessagesResponse(BaseModel):
    """Anthropic Messages API response.

    Extra top-level fields (``input_transformations``) are kept when Claude
    returns them.
    """

    model_config = ConfigDict(extra="allow")

    id: str
    type: Literal["message"] = "message"
    role: Literal["assistant"] = "assistant"
    content: List[AnthropicResponseContentBlock]
    model: str
    stop_reason: Optional[str] = None
    stop_sequence: Optional[str] = None
    usage: AnthropicUsage


# --- Streaming event schemas ---


class AnthropicStreamMessageStart(BaseModel):
    """message_start streaming event."""

    type: Literal["message_start"] = "message_start"
    message: AnthropicMessagesResponse


class AnthropicStreamContentBlockStart(BaseModel):
    """content_block_start streaming event."""

    type: Literal["content_block_start"] = "content_block_start"
    index: int
    content_block: Dict[str, Any]


class AnthropicStreamContentBlockDelta(BaseModel):
    """content_block_delta streaming event."""

    type: Literal["content_block_delta"] = "content_block_delta"
    index: int
    delta: Dict[str, Any]


class AnthropicStreamContentBlockStop(BaseModel):
    """content_block_stop streaming event."""

    type: Literal["content_block_stop"] = "content_block_stop"
    index: int


class AnthropicStreamMessageDelta(BaseModel):
    """message_delta streaming event."""

    type: Literal["message_delta"] = "message_delta"
    delta: Dict[str, Any]
    usage: Optional[AnthropicUsage] = None


class AnthropicStreamMessageStop(BaseModel):
    """message_stop streaming event."""

    type: Literal["message_stop"] = "message_stop"


class AnthropicStreamPing(BaseModel):
    """ping streaming event."""

    type: Literal["ping"] = "ping"


# --- Error schemas ---


class AnthropicErrorDetail(BaseModel):
    """Anthropic error detail."""

    type: str
    message: str


class AnthropicErrorResponse(BaseModel):
    """Anthropic error response."""

    type: Literal["error"] = "error"
    error: AnthropicErrorDetail
