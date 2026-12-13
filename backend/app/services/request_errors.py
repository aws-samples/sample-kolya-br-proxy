"""Turn malformed client input into a 400 instead of a 500.

Request schemas keep many fields loose (``Any`` / ``dict``) so new upstream
features pass through. A wrong shape - an int where text is expected, a
string where a list is - then surfaces as ``TypeError`` / ``AttributeError``
deep in translation, and the endpoints report it as a server error. The
translation entry points re-raise those as :class:`InvalidRequestError`, a
``ValueError`` the endpoints already answer with 400.
"""

import functools
import inspect
import re


class InvalidRequestError(ValueError):
    """The client's request has a shape the gateway cannot translate."""


_MALFORMED = (TypeError, AttributeError, KeyError, IndexError)


def reject_malformed(func):
    """Re-raise shape errors from a translation step as InvalidRequestError."""
    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs):
            try:
                return await func(*args, **kwargs)
            except _MALFORMED as e:
                raise InvalidRequestError(f"malformed request: {e}") from e

        return async_wrapper

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except _MALFORMED as e:
            raise InvalidRequestError(f"malformed request: {e}") from e

    return wrapper


# What a client sees for an upstream Bedrock error. Only a ValidationException
# carries the upstream reason: it describes the client's own request (an
# unsupported field, a thinking block that fails the history check, an empty
# text block), and without it the client cannot fix the request. Other codes
# keep a fixed message.
_BEDROCK_SAFE_MESSAGES = {
    "ValidationException": "Invalid request parameters",
    "AccessDeniedException": "Access denied to the requested model",
    "ThrottlingException": "Rate limit exceeded, please retry later",
    "ModelNotReadyException": "Model is temporarily unavailable",
    "ServiceUnavailableException": "Service temporarily unavailable",
}
_ARN = re.compile(r"arn:aws[\w-]*:[^\s\"',;)]+")
_ACCOUNT_ID = re.compile(r"(?<!\d)\d{12}(?!\d)")
_MAX_UPSTREAM_MESSAGE = 500


def bedrock_error_message(error_code: str, upstream_message: str | None) -> str:
    """Client-facing message for a Bedrock ``ClientError``.

    For a ValidationException the upstream reason is kept, with ARNs and AWS
    account IDs (the gateway's own account) masked and the length capped.
    """
    fallback = _BEDROCK_SAFE_MESSAGES.get(error_code, "Upstream service error")
    if error_code != "ValidationException" or not upstream_message:
        return fallback
    reason = _ARN.sub("<arn>", str(upstream_message))
    reason = _ACCOUNT_ID.sub("<account>", reason).strip()
    if len(reason) > _MAX_UPSTREAM_MESSAGE:
        reason = reason[:_MAX_UPSTREAM_MESSAGE] + "..."
    return f"{fallback}: {reason}" if reason else fallback
