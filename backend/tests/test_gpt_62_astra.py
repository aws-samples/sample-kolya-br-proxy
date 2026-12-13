"""GPT-6.2 Astra: routes, grants, model-card pricing and the Ultrafast promotion.

Source: https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-6-2-astra.html
"""

from datetime import date
from decimal import Decimal

import pytest

from app.services.mantle_client import (
    _openai_to_responses,
    MantleClient,
    PromptCacheValidationError,
    validate_native_responses_cache,
    validate_responses_cache_markers,
)
from app.services.mantle_models import (
    get_mantle_model_regions,
    resolve_responses_model_id,
    select_granted_responses_model,
    should_use_responses_api,
)
from app.services.openai_gpt_catalog import TEXT_ONLY, resolve_gpt_route
from app.services.pricing import get_official_profile_pricing

MILLION = Decimal(1_000_000)


def _d(*values):
    return tuple(Decimal(v).normalize() for v in values)


def _per_million(rates):
    return tuple(
        (v * MILLION).normalize()
        for v in (rates.input, rates.cache_write, rates.cache_read, rates.output)
    )


@pytest.mark.parametrize(
    ("model_id", "endpoint_family", "scope"),
    [
        ("openai.gpt-6.2-astra", "mantle", "in-region"),
        ("us.openai.gpt-6.2-astra", "runtime", "us"),
        ("global.openai.gpt-6.2-astra", "runtime", "global"),
    ],
)
def test_all_three_ids_route_to_responses(model_id, endpoint_family, scope):
    route = resolve_gpt_route(model_id)

    assert route is not None
    assert route.model_id == model_id
    assert route.endpoint_family == endpoint_family
    assert route.scope == scope
    assert should_use_responses_api(model_id)


def test_bare_name_resolves_to_mantle_in_us_east_1():
    assert resolve_responses_model_id("gpt-6.2-astra") == "openai.gpt-6.2-astra"
    assert resolve_gpt_route("gpt-6.2-astra").model_id == "openai.gpt-6.2-astra"
    assert get_mantle_model_regions()["openai.gpt-6.2-astra"] == ["us-east-1"]


def test_unpublished_profile_has_no_route():
    assert resolve_gpt_route("eu.openai.gpt-6.2-astra") is None


def test_bare_request_uses_the_granted_profile_only():
    target = resolve_responses_model_id("gpt-6.2-astra")

    assert (
        select_granted_responses_model(target, ["global.openai.gpt-6.2-astra"])
        == "global.openai.gpt-6.2-astra"
    )
    assert (
        select_granted_responses_model(target, ["us.openai.gpt-6.2-astra"])
        == "us.openai.gpt-6.2-astra"
    )
    # A US grant never authorizes Global (or vice versa).
    assert (
        select_granted_responses_model(
            "global.openai.gpt-6.2-astra", ["us.openai.gpt-6.2-astra"]
        )
        is None
    )


@pytest.mark.parametrize(
    ("model_id", "short", "long"),
    [
        (
            "openai.gpt-6.2-astra",
            _d("8.80", "11", "0.44", "44"),
            _d("17.60", "22", "0.88", "66"),
        ),
        (
            "us.openai.gpt-6.2-astra",
            _d("8.80", "11", "0.44", "44"),
            _d("17.60", "22", "0.88", "66"),
        ),
        (
            "global.openai.gpt-6.2-astra",
            _d("8", "10", "0.40", "40"),
            _d("16", "20", "0.80", "60"),
        ),
    ],
)
def test_standard_pricing_matches_model_card(model_id, short, long):
    pricing = get_official_profile_pricing(model_id)

    assert pricing.long_context_threshold == 272_000
    assert _per_million(pricing.short) == short
    assert _per_million(pricing.long) == long


@pytest.mark.parametrize(
    ("model_id", "short", "long"),
    [
        (
            "openai.gpt-6.2-astra",
            _d("26.40", "33", "1.32", "132"),
            _d("52.80", "66", "2.64", "198"),
        ),
        (
            "global.openai.gpt-6.2-astra",
            _d("24", "30", "1.20", "120"),
            _d("48", "60", "2.40", "180"),
        ),
    ],
)
def test_ultrafast_is_3x_through_the_promotion(model_id, short, long):
    route = resolve_gpt_route(model_id)

    for day in (date(2026, 11, 29), date(2027, 2, 28)):
        pricing = route.pricing_for_tier("ultrafast", today=day)
        assert _per_million(pricing.short) == short
        assert _per_million(pricing.long) == long


def test_ultrafast_moves_to_6x_on_march_1_2027():
    route = resolve_gpt_route("global.openai.gpt-6.2-astra")
    pricing = route.pricing_for_tier("ultrafast", today=date(2027, 3, 1))

    assert _per_million(pricing.short) == _d("48", "60", "2.40", "240")
    assert route.pricing_for_tier("default", today=date(2027, 3, 1)) is route.pricing


def test_other_ultrafast_models_have_no_promotion():
    route = resolve_gpt_route("global.openai.gpt-6-astra")

    assert route.ultrafast_promo_pricing is None
    assert route.pricing_for_tier("ultrafast") is route.ultrafast_pricing


def test_canonical_ultrafast_stays_on_mantle_us_east_1():
    endpoint = MantleClient._endpoint("openai.gpt-6.2-astra", "ultrafast")

    assert endpoint.region == "us-east-1"
    assert "bedrock-mantle.us-east-1" in endpoint.url


def test_runtime_profiles_use_bedrock_runtime():
    endpoint = MantleClient._endpoint("global.openai.gpt-6.2-astra")

    assert endpoint.backend == "bedrock-runtime-responses"


def test_explicit_cache_capability_is_text_only():
    route = resolve_gpt_route("openai.gpt-6.2-astra")

    assert route.prompt_cache.explicit_content_types == TEXT_ONLY


def _native(part_type, **fields):
    return {
        "model": "openai.gpt-6.2-astra",
        "prompt_cache_options": {"mode": "explicit"},
        "input": [
            {
                "role": "user",
                "content": [
                    {
                        "type": part_type,
                        **fields,
                        "prompt_cache_breakpoint": {"mode": "explicit"},
                    }
                ],
            }
        ],
    }


def test_native_responses_text_breakpoint_is_accepted():
    validate_native_responses_cache(_native("input_text", text="hi"))


def test_native_responses_image_breakpoint_is_rejected():
    with pytest.raises(PromptCacheValidationError, match="input_image"):
        validate_native_responses_cache(
            _native("input_image", image_url="https://example.com/a.png")
        )


def _chat(part):
    return {
        "model": "global.openai.gpt-6.2-astra",
        "messages": [
            {
                "role": "user",
                "content": [{**part, "cache_control": {"type": "ephemeral"}}],
            }
        ],
    }


def test_chat_text_breakpoint_is_accepted():
    validate_responses_cache_markers(_chat({"type": "text", "text": "hi"}))


def test_chat_image_breakpoint_is_dropped_not_rejected():
    payload = _chat(
        {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}
    )
    validate_responses_cache_markers(payload)
    body = _openai_to_responses(payload)
    assert "prompt_cache_breakpoint" not in str(body["input"])
    assert "prompt_cache_options" not in body
