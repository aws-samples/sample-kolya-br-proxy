"""
OpenAI API compatible request/response schemas.
"""

from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from app.schemas.common import ModelId


class PromptCacheControl(BaseModel):
    """Anthropic-compatible explicit prompt-cache marker."""

    type: Literal["ephemeral"]
    ttl: Optional[Literal["5m", "1h"]] = None


class ContentPart(BaseModel):
    """Content part for multimodal messages."""

    type: Literal["text", "image_url"]
    text: Optional[str] = None
    image_url: Optional[Dict[str, str]] = None
    cache_control: Optional[PromptCacheControl] = None


class ToolCall(BaseModel):
    """Tool call in OpenAI format.

    Vendor fields are kept so they round-trip, e.g. Gemini's
    ``extra_content.google.thought_signature``.
    """

    model_config = ConfigDict(extra="allow")

    id: str
    type: Literal["function"] = "function"
    function: Dict[str, Any]  # {"name": "...", "arguments": "..."}


class ChatMessage(BaseModel):
    """Chat message in OpenAI format."""

    role: Literal["system", "user", "assistant", "tool"]
    content: Optional[Union[str, List[ContentPart]]] = (
        None  # Support both string and array format
    )
    name: Optional[str] = None
    tool_calls: Optional[List[ToolCall]] = None
    tool_call_id: Optional[str] = None  # For tool role messages
    # Model reasoning (Claude thinking, Converse reasoningContent) on
    # responses; ignored when a client sends it back.
    reasoning_content: Optional[str] = None

    @field_validator("role", mode="before")
    @classmethod
    def _normalize_developer_role(cls, value: Any) -> Any:
        # OpenAI reasoning models (and clients like pi) send the newer
        # "developer" role in place of "system". Bedrock has no such role, so
        # collapse it to "system" before the Literal check — the downstream
        # translator already extracts system messages into the Converse
        # ``system`` field.
        if value == "developer":
            return "system"
        return value


class ChatCompletionRequest(BaseModel):
    """OpenAI chat completion request with Bedrock extension support."""

    model: ModelId
    messages: List[ChatMessage]
    # Sampling fields have no default: a field the client didn't send is not
    # sent upstream, so the model's own default applies and models that
    # reject the field never see it.
    temperature: Optional[float] = Field(default=None, ge=0.0, le=2.0)
    top_p: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    n: Optional[int] = Field(default=None, ge=1)
    stream: Optional[bool] = False
    stop: Optional[Union[str, List[str]]] = None
    max_tokens: Optional[int] = Field(default=None, ge=1)
    # Newer OpenAI name for max_tokens; wins when both are set.
    max_completion_tokens: Optional[int] = Field(default=None, ge=1)
    presence_penalty: Optional[float] = Field(default=None, ge=-2.0, le=2.0)
    frequency_penalty: Optional[float] = Field(default=None, ge=-2.0, le=2.0)
    user: Optional[str] = None
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Optional[Union[str, Dict[str, Any]]] = None
    response_format: Optional[Dict[str, Any]] = None
    # GPT models (Responses API reasoning.effort).
    reasoning_effort: Optional[str] = None
    # Bedrock service tier, e.g. "ultrafast" (GPT-6 Astra / GPT-6.1 Sol).
    # Forwarded to the Responses API and used to bill the served tier.
    service_tier: Optional[str] = None
    # GPT (Responses): the client's cache partition, kept inside the API
    # key's own partition (app.services.cache_scope).
    prompt_cache_key: Optional[str] = None

    # Bedrock-specific extensions (bedrock_* prefix)
    bedrock_guardrail_config: Optional[Dict[str, Any]] = None
    bedrock_additional_model_request_fields: Optional[Dict[str, Any]] = None
    bedrock_trace: Optional[str] = None
    bedrock_performance_config: Optional[Dict[str, Any]] = None
    bedrock_prompt_caching: Optional[Dict[str, Any]] = None
    bedrock_prompt_variables: Optional[Dict[str, Any]] = None
    bedrock_additional_model_response_field_paths: Optional[List[str]] = None
    bedrock_request_metadata: Optional[Dict[str, str]] = None
    bedrock_auto_cache: Optional[bool] = None  # None = use server default
    bedrock_cache_ttl: Optional[str] = None  # Per-request TTL override ("5m" or "1h")

    @model_validator(mode="after")
    def _validate_cache_breakpoint_limit(self):
        count = sum(
            1
            for message in self.messages
            if isinstance(message.content, list)
            for part in message.content
            if part.cache_control is not None
        )
        count += sum(
            1
            for tool in self.tools or []
            if isinstance(tool, dict) and tool.get("cache_control")
        )
        if count > 4:
            raise ValueError("At most 4 prompt cache breakpoints are allowed")
        return self


class ChatCompletionChoice(BaseModel):
    """Single completion choice."""

    index: int
    message: ChatMessage
    finish_reason: Optional[str] = None


class PromptTokensDetails(BaseModel):
    """Breakdown of prompt token usage (OpenAI compatible)."""

    cached_tokens: int = 0
    cache_creation_tokens: int = 0


class UsageInfo(BaseModel):
    """Token usage information."""

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    prompt_tokens_details: Optional[PromptTokensDetails] = None


class ChatCompletionResponse(BaseModel):
    """OpenAI chat completion response."""

    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: List[ChatCompletionChoice]
    usage: UsageInfo


class ChatCompletionStreamChoice(BaseModel):
    """Streaming completion choice delta."""

    index: int
    delta: Dict[str, Any]
    finish_reason: Optional[str] = None


class ChatCompletionStreamResponse(BaseModel):
    """OpenAI streaming response chunk."""

    id: str
    object: Literal["chat.completion.chunk"] = "chat.completion.chunk"
    created: int
    model: str
    choices: List[ChatCompletionStreamChoice]
    usage: Optional[UsageInfo] = None


class ModelInfo(BaseModel):
    """Model information."""

    id: str
    object: Literal["model"] = "model"
    created: int
    owned_by: str


class ModelListResponse(BaseModel):
    """List of available models."""

    object: Literal["list"] = "list"
    data: List[ModelInfo]


class ErrorDetail(BaseModel):
    """Error detail in OpenAI format."""

    message: str
    type: str
    param: Optional[str] = None
    code: Optional[str] = None


class ErrorResponse(BaseModel):
    """OpenAI error response."""

    error: ErrorDetail
