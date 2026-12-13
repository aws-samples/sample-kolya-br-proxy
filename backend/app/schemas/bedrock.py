"""
AWS Bedrock API schemas for Claude models.
"""

from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, ConfigDict, Field


class BedrockContentPart(BaseModel):
    """Content part in Bedrock format (text, image, tool_use, tool_result, thinking, or redacted_thinking).

    Fields this model doesn't name (document ``title`` / ``context`` /
    ``citations``, ``search_result`` fields, server tool results, ...) are
    kept, so InvokeModel gets the block the client sent.
    """

    model_config = ConfigDict(extra="allow")

    type: str  # "text", "image", "tool_use", "tool_result", "thinking", "redacted_thinking"
    text: Optional[str] = None
    # Images: {"type": "base64", "media_type": "...", "data": "..."};
    # search_result blocks carry a plain string.
    source: Optional[Union[Dict[str, Any], str]] = None
    # For tool_use type
    id: Optional[str] = None
    name: Optional[str] = None
    input: Optional[Dict[str, Any]] = None
    # For tool_result type (a dict for server tool errors)
    tool_use_id: Optional[str] = None
    content: Optional[Union[str, List[Dict[str, Any]], Dict[str, Any]]] = None
    is_error: Optional[bool] = None
    # For thinking type
    thinking: Optional[str] = None
    signature: Optional[str] = None
    # For redacted_thinking type
    data: Optional[str] = None
    # Anthropic InvokeModel explicit prompt-cache marker
    cache_control: Optional[Dict[str, str]] = None


class BedrockMessage(BaseModel):
    """Message in Bedrock format."""

    role: str
    content: Union[
        str, List[BedrockContentPart]
    ]  # Support both string and array format
    # Per-turn settings on a mid-conversation system message (InvokeModel only).
    output_config: Optional[Dict[str, Any]] = None


class BedrockTool(BaseModel):
    """Tool definition in Bedrock format."""

    name: str
    description: str = ""
    input_schema: Dict[str, Any] = Field(default_factory=dict)
    strict: Optional[bool] = None
    cache_control: Optional[Dict[str, str]] = None
    # Tool search: the tool is loaded only when a search finds it.
    defer_loading: Optional[bool] = None
    # Anthropic-defined tool (bash_20250124, computer_*, toolsets, ...): the
    # client's definition, sent to InvokeModel unchanged.
    type: Optional[str] = None
    definition: Optional[Dict[str, Any]] = None


class BedrockRequest(BaseModel):
    """Bedrock API request for Claude models."""

    anthropic_version: str = "bedrock-2023-05-31"
    max_tokens: int = Field(default=4096, ge=1)
    messages: List[BedrockMessage]
    temperature: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    top_p: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    stop_sequences: Optional[List[str]] = None
    system: Optional[Union[str, List[BedrockContentPart]]] = None
    tools: Optional[List[BedrockTool]] = None
    tool_choice: Optional[Dict[str, Any]] = None
    # Advanced Bedrock parameters
    guardrail_config: Optional[Dict[str, Any]] = None
    additional_model_request_fields: Optional[Dict[str, Any]] = None
    trace: Optional[str] = None  # "ENABLED" or "DISABLED"
    performance_config: Optional[Dict[str, Any]] = None
    prompt_caching: Optional[Dict[str, Any]] = None
    prompt_variables: Optional[Dict[str, Any]] = None
    additional_model_response_field_paths: Optional[List[str]] = None
    request_metadata: Optional[Dict[str, str]] = None
    auto_cache: Optional[bool] = None
    cache_ttl: Optional[str] = None  # Per-request TTL override ("5m" or "1h")
    # Who the prompt cache is partitioned for (the API key). Set by the
    # gateway endpoints, never by the client.
    cache_scope: Optional[str] = Field(default=None, exclude=True)
    # Anthropic-only fields, read by the InvokeModel body builder and ignored
    # by Converse.
    output_config: Optional[Dict[str, Any]] = None
    anthropic_beta: Optional[List[str]] = None
    # JSON schema from an OpenAI response_format, sent as output_config.format
    # to Claude models with structured-output support.
    response_format_schema: Optional[Dict[str, Any]] = None


class BedrockContentBlock(BaseModel):
    """Content block in Bedrock response.

    Fields this model doesn't name (``citations`` on text, server tool
    result payloads, block types added later) are kept, so the Messages
    endpoint returns the block Claude produced.
    """

    model_config = ConfigDict(extra="allow")

    type: str  # "text", "tool_use", "image", "thinking", "redacted_thinking"
    text: Optional[str] = None
    # For tool_use type
    id: Optional[str] = None
    name: Optional[str] = None
    input: Optional[Dict[str, Any]] = None
    # For thinking type
    thinking: Optional[str] = None
    signature: Optional[str] = None
    # For redacted_thinking type
    data: Optional[str] = None


class BedrockUsage(BaseModel):
    """Usage information from Bedrock."""

    input_tokens: Optional[int] = 0
    output_tokens: Optional[int] = 0
    cache_creation_input_tokens: Optional[int] = 0
    cache_read_input_tokens: Optional[int] = 0
    # Subset of cache_creation_input_tokens written with the 1h TTL, from
    # InvokeModel's ``usage.cache_creation`` breakdown. None = not reported
    # (e.g. Converse), so billing falls back to the configured TTL.
    cache_creation_1h_input_tokens: Optional[int] = None


class BedrockResponse(BaseModel):
    """Bedrock API response."""

    id: str
    type: str
    role: str
    content: List[BedrockContentBlock]
    model: str
    stop_reason: Optional[str] = None
    stop_sequence: Optional[str] = None
    usage: BedrockUsage
    # Thinking blocks the API left out of the request, and why (beta
    # thinking-binding-controls); returned to the client unchanged.
    input_transformations: Optional[List[Dict[str, Any]]] = None


class BedrockStreamEvent(BaseModel):
    """Bedrock streaming event."""

    type: str
    index: Optional[int] = None
    delta: Optional[Dict[str, Any]] = None
    content_block: Optional[BedrockContentBlock] = None
    message: Optional[Dict[str, Any]] = None
    usage: Optional[BedrockUsage] = None
    # Set by failover logic when a different model served the request (Level 2)
    actual_model: Optional[str] = None
