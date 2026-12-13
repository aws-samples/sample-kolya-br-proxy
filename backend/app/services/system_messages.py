"""Where a mid-conversation ``role: "system"`` message goes on its way to Claude.

Claude models that support mid-conversation system messages read them where
the client put them, and leaving them there keeps the prompt-cache prefix and
every replayed thinking block valid. Moving one into the top-level ``system``
field rewrites the start of the prompt: the whole cache is written again, and
on models with preserved thinking (Claude Opus 5.5, Sonnet 5.5, Haiku 5.5,
Fable 5.1 and later) every earlier thinking block fails the history check.

A system message stays in place only when the target model accepts it and the
API's placement rules hold; otherwise it is merged into the top-level
``system`` field, as the gateway always did.
"""

from typing import Iterable, List, Sequence, Tuple

# Claude families whose InvokeModel API takes ``role: "system"`` messages
# inside ``messages`` (Anthropic docs, "Mid-conversation system messages").
# Claude Sonnet 5 does not. On InvokeModel the docs also leave out ARN model
# IDs and the older Mythos models, so those keep the merge.
_SUPPORTED_CLAUDE_PATTERNS = (
    "opus-4-8",
    "opus-5",  # Claude Opus 5 and Claude Opus 5.5
    "sonnet-5-5",
    "haiku-5-5",
    "fable-5",  # Claude Fable 5, 5.1 and 5.2
    "mythos-5-1",
    "mythos-5-2",
)

# Mid-conversation tool changes. Claude on Bedrock InvokeModel doesn't take
# them, and dropping them would leave a withdrawn tool callable.
TOOL_CHANGE_BLOCK_TYPES = frozenset({"tool_addition", "tool_removal"})

TOOL_CHANGES_UNSUPPORTED = (
    "tool_addition / tool_removal blocks (mid-conversation tool changes) are "
    "not supported: Claude on Amazon Bedrock InvokeModel does not accept "
    "them. Declare the tools in `tools` instead."
)


def supports_mid_conversation_system(model: str | None) -> bool:
    """Whether *model* reads ``role: "system"`` messages inside ``messages``."""
    name = (model or "").lower()
    if "claude" not in name or name.startswith("arn:"):
        return False
    return any(pattern in name for pattern in _SUPPORTED_CLAUDE_PATTERNS)


def _system_runs(roles: Sequence[str]) -> Iterable[Tuple[int, int]]:
    """Yield ``(start, end)`` for each run of consecutive system messages."""
    index = 0
    while index < len(roles):
        if roles[index] != "system":
            index += 1
            continue
        end = index
        while end < len(roles) and roles[end] == "system":
            end += 1
        yield index, end
        index = end


def _placement_ok(roles: Sequence[str], start: int, end: int) -> bool:
    """The API's placement rule for a run of system messages.

    The run must follow a ``user`` turn (so it is never first and never sits
    between a ``tool_use`` and its ``tool_result``) and must precede an
    ``assistant`` turn or end the array; a ``user`` message right after it
    is a 400.
    """
    if start == 0 or roles[start - 1] != "user":
        return False
    return end == len(roles) or roles[end] == "assistant"


def stays_in_place(roles: Sequence[str], model: str | None) -> List[bool]:
    """Per message: True for a system message that stays where it is.

    Non-system messages are always False. Callers still decide what to do
    with system messages that carry ``output_config`` (per-turn effort),
    which the gateway leaves in place whatever this returns.
    """
    keep = [False] * len(roles)
    if not supports_mid_conversation_system(model):
        return keep
    for start, end in _system_runs(roles):
        if _placement_ok(roles, start, end):
            for index in range(start, end):
                keep[index] = True
    return keep


def order_after_next_user(roles: Sequence[str]) -> List[int]:
    """Message order that puts a mid-conversation system run after the next user turn.

    OpenAI-style clients put a developer / system message right before the
    user message it applies to (``[..., assistant, developer, user]``). The
    Anthropic API rejects a system message followed by a user message, so
    the run moves to just after that user message
    (``[..., assistant, user, developer]``). Every later request reorders the
    same way, so the rendered history only ever grows at the end. Leading
    system messages (before any other message) are not moved: they belong to
    the top-level system.
    """
    order: List[int] = []
    index = 0
    seen_other = False
    while index < len(roles):
        if roles[index] != "system":
            seen_other = True
            order.append(index)
            index += 1
            continue
        end = index
        while end < len(roles) and roles[end] == "system":
            end += 1
        if seen_other and end < len(roles) and roles[end] == "user":
            order.append(end)
            order.extend(range(index, end))
            index = end + 1
            continue
        order.extend(range(index, end))
        index = end
    return order


def has_tool_change_block(content) -> bool:
    """Whether message *content* carries a tool_addition / tool_removal block."""
    if not isinstance(content, list):
        return False
    for block in content:
        block_type = (
            block.get("type")
            if isinstance(block, dict)
            else getattr(block, "type", None)
        )
        if block_type in TOOL_CHANGE_BLOCK_TYPES:
            return True
    return False
