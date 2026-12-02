"""Self-learning recovery from "this model doesn't support the X field".

New Bedrock models (e.g. ``global.amazon.ergo-1.0``) reject sampling params
that no static list knows about yet. The client must learn the param from the
ValidationException, strip it, retry, and skip it on every later request.
"""

import json

import pytest
from botocore.exceptions import ClientError

from app.schemas.bedrock import BedrockMessage, BedrockRequest
from app.services import param_compat
from app.services.bedrock import BedrockClient

ERGO = "global.amazon.ergo-1.0"
CLAUDE_NEXT = "global.anthropic.claude-opus-4-6"  # keeps sampling statically


@pytest.fixture(autouse=True)
def _clean_registry():
    param_compat.reset()
    yield
    param_compat.reset()


def _request():
    return BedrockRequest(
        max_tokens=128,
        messages=[BedrockMessage(role="user", content="hi")],
        temperature=0.7,
        top_p=0.9,
        stop_sequences=["END"],
    )


def _validation(message: str) -> ClientError:
    return ClientError(
        {"Error": {"Code": "ValidationException", "Message": message}}, "Converse"
    )


@pytest.mark.parametrize(
    ("message", "param"),
    [
        (
            "This model doesn't support the temperature field. "
            "Remove temperature and try again.",
            "temperature",
        ),
        ("This model does not support the topP field.", "top_p"),
        ("`temperature` is deprecated for this model.", "temperature"),
        ("top_k: Extra inputs are not permitted", "top_k"),
        ("Unsupported parameter: 'stop_sequences'", "stop_sequences"),
        (
            "`temperature` and `top_p` cannot both be specified for this model.",
            "top_p",
        ),
        # Not droppable → never learned (must not drop real content).
        ("This model doesn't support the tools field.", None),
        ("messages: Extra inputs are not permitted", None),
        ("Input is too long for requested model.", None),
        ("", None),
    ],
)
def test_parse_unsupported_param(message, param):
    assert param_compat.parse_unsupported_param(message) == param


def test_learned_param_is_stripped_from_converse_params():
    assert (
        "temperature"
        in BedrockClient._build_converse_params(_request(), ERGO)["inferenceConfig"]
    )

    param_compat.learn(
        "amazon.ergo-1.0", "This model doesn't support the temperature field."
    )
    inference = BedrockClient._build_converse_params(_request(), ERGO)[
        "inferenceConfig"
    ]
    assert "temperature" not in inference
    assert inference["topP"] == 0.9  # only the learned param goes
    assert inference["stopSequences"] == ["END"]


def test_learning_is_keyed_without_inference_profile_prefix():
    param_compat.learn(
        "amazon.ergo-1.0", "This model doesn't support the temperature field."
    )
    for model_id in ("us.amazon.ergo-1.0", "amazon.ergo-1.0"):
        params = BedrockClient._build_converse_params(_request(), model_id)
        assert "temperature" not in params["inferenceConfig"]


def test_learned_param_is_stripped_from_additional_fields_without_mutation():
    req = _request()
    req.additional_model_request_fields = {"top_k": 40, "reasoning": "on"}
    param_compat.learn("amazon.ergo-1.0", "top_k: Extra inputs are not permitted")
    params = BedrockClient._build_converse_params(req, ERGO)
    assert params["additionalModelRequestFields"] == {"reasoning": "on"}
    assert req.additional_model_request_fields == {"top_k": 40, "reasoning": "on"}


def test_learned_param_is_stripped_from_anthropic_body():
    param_compat.learn(
        "anthropic.claude-opus-4-6", "This model doesn't support the top_p field."
    )
    body = BedrockClient._build_anthropic_body(_request(), model_id=CLAUDE_NEXT)
    assert "top_p" not in body
    assert body["temperature"] == 0.7


class _FakeMethod:
    """Stands in for client.converse: rejects whatever the model rejects."""

    def __init__(self, rejects: list[str]):
        self.rejects = rejects
        self.calls: list[dict] = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        inference = kwargs.get("inferenceConfig", {})
        body = json.loads(kwargs["body"]) if "body" in kwargs else {}
        for param, converse_key in (("temperature", "temperature"), ("top_p", "topP")):
            if param in self.rejects and (converse_key in inference or param in body):
                raise _validation(
                    f"This model doesn't support the {param} field. "
                    f"Remove {param} and try again."
                )
        return {"ok": True}


def _client() -> BedrockClient:
    return BedrockClient.__new__(BedrockClient)  # no AWS session needed


async def test_recovery_strips_and_retries_then_skips_next_time():
    client, req = _client(), _request()
    method = _FakeMethod(rejects=["temperature", "top_p"])
    kwargs = client._call_kwargs(req, ERGO, use_converse=True)

    assert await client._call_with_param_recovery(method, req, ERGO, True, kwargs) == {
        "ok": True
    }
    assert len(method.calls) == 3  # original, -temperature, -top_p
    assert "temperature" not in method.calls[-1]["inferenceConfig"]
    assert "topP" not in method.calls[-1]["inferenceConfig"]

    # Next request: learned up front, a single call.
    method.calls.clear()
    stale = client._call_kwargs(req, ERGO, use_converse=True)
    assert await client._call_with_param_recovery(method, req, ERGO, True, stale)
    assert len(method.calls) == 1


async def test_stale_payload_built_before_learning_is_rebuilt():
    client, req = _client(), _request()
    stale = client._call_kwargs(req, ERGO, use_converse=True)  # has temperature
    param_compat.learn(
        "amazon.ergo-1.0", "This model doesn't support the temperature field."
    )
    method = _FakeMethod(rejects=["temperature"])
    assert await client._call_with_param_recovery(method, req, ERGO, True, stale)
    assert len(method.calls) == 1


async def test_recovery_works_on_invoke_model_body():
    client, req = _client(), _request()
    method = _FakeMethod(rejects=["temperature"])
    kwargs = client._call_kwargs(req, CLAUDE_NEXT, use_converse=False)
    assert await client._call_with_param_recovery(
        method, req, CLAUDE_NEXT, False, kwargs
    )
    assert "temperature" not in json.loads(method.calls[-1]["body"])


async def test_unrelated_validation_error_is_raised_unchanged():
    client, req = _client(), _request()

    async def method(**_):
        raise _validation("Input is too long for requested model.")

    kwargs = client._call_kwargs(req, ERGO, use_converse=True)
    with pytest.raises(ClientError, match="too long"):
        await client._call_with_param_recovery(method, req, ERGO, True, kwargs)


async def test_retry_is_bounded_when_strip_does_not_help():
    client, req = _client(), _request()
    calls = 0

    async def method(**_):
        nonlocal calls
        calls += 1
        raise _validation("This model doesn't support the temperature field.")

    kwargs = client._call_kwargs(req, ERGO, use_converse=True)
    with pytest.raises(ClientError):
        await client._call_with_param_recovery(method, req, ERGO, True, kwargs)
    assert calls == 2
