"""Provider prompt-cache telemetry extraction and ledger persistence.

Covers the cache-usage helpers shared by every AI call site, plus the
recorder path that persists ``cached_tokens`` and ``cache_write_tokens``
into ``ai_usage_events`` for the Operations Center cache report.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from echo_v2.domain.ai_usage_event import AiCostSource, AiUsageStatus, AiUsageType
from echo_v2.services.reporting.ai_usage_recorder import (
    AiUsageRecorder,
    UsageContext,
    UsagePayload,
    extract_cache_usage,
    extract_cache_write_tokens,
    extract_cached_tokens,
)
from echo_v2.services.reporting.pricing_service import PricingService


def _recorder(repo: AsyncMock | None = None) -> AiUsageRecorder:
    return AiUsageRecorder(repo=repo or AsyncMock(), pricing=PricingService())


# -- extract_cached_tokens -----------------------------------------------------


def test_openai_cached_tokens_from_prompt_tokens_details() -> None:
    usage = SimpleNamespace(
        prompt_tokens=1000,
        completion_tokens=50,
        total_tokens=1050,
        prompt_tokens_details=SimpleNamespace(cached_tokens=800),
    )
    assert extract_cached_tokens(usage) == 800


def test_openai_cached_tokens_from_dict_payload() -> None:
    usage = {
        "prompt_tokens": 1000,
        "prompt_tokens_details": {"cached_tokens": 250},
    }
    assert extract_cached_tokens(usage) == 250


def test_openai_zero_cached_tokens_is_reported_zero_not_missing() -> None:
    """A reported 0 (cache miss) must stay distinct from missing telemetry."""
    usage = SimpleNamespace(
        prompt_tokens=100,
        prompt_tokens_details=SimpleNamespace(cached_tokens=0),
    )
    assert extract_cached_tokens(usage) == 0


def test_openai_missing_prompt_tokens_details_is_unavailable() -> None:
    usage = SimpleNamespace(prompt_tokens=100, completion_tokens=10)
    assert extract_cached_tokens(usage) is None


def test_openai_details_without_cached_field_is_unavailable() -> None:
    usage = SimpleNamespace(
        prompt_tokens=100,
        prompt_tokens_details=SimpleNamespace(audio_tokens=3),
    )
    assert extract_cached_tokens(usage) is None


def test_gemini_cached_content_token_count() -> None:
    usage = SimpleNamespace(
        prompt_token_count=500,
        candidates_token_count=20,
        cached_content_token_count=400,
        total_token_count=520,
    )
    assert extract_cached_tokens(usage) == 400


def test_anthropic_style_cache_read_tokens() -> None:
    usage = SimpleNamespace(
        input_tokens=100,
        output_tokens=10,
        cache_read_input_tokens=90,
    )
    assert extract_cached_tokens(usage) == 90


def test_normalized_usage_cached_tokens_attribute() -> None:
    """Normalized carriers (e.g. guard_judge) expose a top-level field."""
    usage = SimpleNamespace(prompt_tokens=10, cached_tokens=7)
    assert extract_cached_tokens(usage) == 7


def test_none_usage_is_unavailable() -> None:
    assert extract_cached_tokens(None) is None


# -- extract_cache_write_tokens -------------------------------------------------


def test_openai_cache_write_tokens() -> None:
    usage = SimpleNamespace(
        prompt_tokens=1000,
        prompt_tokens_details=SimpleNamespace(
            cached_tokens=300, cache_write_tokens=200
        ),
    )
    assert extract_cache_write_tokens(usage) == 200


def test_anthropic_style_cache_creation_tokens() -> None:
    usage = SimpleNamespace(cache_creation_input_tokens=150)
    assert extract_cache_write_tokens(usage) == 150


def test_cache_write_missing_is_none() -> None:
    usage = SimpleNamespace(
        prompt_tokens=100,
        prompt_tokens_details=SimpleNamespace(cached_tokens=0),
    )
    assert extract_cache_write_tokens(usage) is None


def test_cache_write_none_usage() -> None:
    assert extract_cache_write_tokens(None) is None


# -- extract_cache_usage --------------------------------------------------------


def test_extract_cache_usage_full_hit() -> None:
    usage = SimpleNamespace(
        prompt_tokens=1000,
        prompt_tokens_details=SimpleNamespace(cached_tokens=900, cache_write_tokens=50),
    )
    cached, details = extract_cache_usage(usage)
    assert cached == 900
    assert details == {"cache_write_tokens": 50}


def test_extract_cache_usage_no_writes() -> None:
    usage = SimpleNamespace(
        prompt_tokens=100,
        prompt_tokens_details=SimpleNamespace(cached_tokens=40),
    )
    cached, details = extract_cache_usage(usage)
    assert cached == 40
    assert details == {}


def test_extract_cache_usage_no_telemetry() -> None:
    cached, details = extract_cache_usage(SimpleNamespace(prompt_tokens=10))
    assert cached is None
    assert details == {}


# -- recorder persistence --------------------------------------------------------


async def test_recorder_persists_cached_and_cache_write_tokens() -> None:
    repo = AsyncMock()
    recorder = _recorder(repo)
    ctx = UsageContext(
        operation="guard_security",
        provider="openai",
        model="gpt-5.6-luna",
    )
    payload = UsagePayload(
        usage_type=AiUsageType.TOKENS,
        status=AiUsageStatus.SUCCESS,
        prompt_tokens=1000,
        completion_tokens=100,
        cached_tokens=800,
        total_tokens=1100,
        usage_details={"cache_write_tokens": 100},
        invocation_id=uuid4(),
    )
    await recorder.record(ctx, payload)
    event = repo.record.call_args[0][0]
    assert event.cached_tokens == 800
    assert event.usage_details["cache_write_tokens"] == 100
    assert event.cost_source == AiCostSource.MEASURED_USAGE_PRICED
    # gpt-5.6-luna: input 0.10, cached 0.01, write 0.125, output 0.50 /M.
    # non_cached = 1000 - 800 - 100 = 100
    # cost = 100*0.10 + 800*0.01 + 100*0.125 + 100*0.50 per million
    expected = (
        Decimal(100) * Decimal("0.10")
        + Decimal(800) * Decimal("0.01")
        + Decimal(100) * Decimal("0.125")
        + Decimal(100) * Decimal("0.50")
    ) / Decimal(1_000_000)
    assert event.estimated_cost_usd == expected


async def test_recorder_cached_hit_cheaper_than_no_cache() -> None:
    """Same tokens with cached reads cost less than without (no double count)."""
    repo = AsyncMock()
    recorder = _recorder(repo)
    ctx = UsageContext(
        operation="guard_security",
        provider="openai",
        model="gpt-5.6-luna",
    )
    base = {
        "usage_type": AiUsageType.TOKENS,
        "status": AiUsageStatus.SUCCESS,
        "prompt_tokens": 10_000,
        "completion_tokens": 500,
        "total_tokens": 10_500,
        "invocation_id": uuid4(),
    }
    await recorder.record(ctx, UsagePayload(**base, cached_tokens=9_000))
    hit_cost = repo.record.call_args[0][0].estimated_cost_usd
    await recorder.record(ctx, UsagePayload(**{**base, "invocation_id": uuid4()}))
    miss_cost = repo.record.call_args[0][0].estimated_cost_usd
    assert hit_cost is not None and miss_cost is not None
    assert hit_cost < miss_cost


async def test_recorder_zero_cached_tokens_priced_as_miss() -> None:
    """Reported zero cached tokens prices identically to no telemetry."""
    repo = AsyncMock()
    recorder = _recorder(repo)
    ctx = UsageContext(
        operation="guard_security",
        provider="openai",
        model="gpt-5.6-luna",
    )
    base = {
        "usage_type": AiUsageType.TOKENS,
        "status": AiUsageStatus.SUCCESS,
        "prompt_tokens": 1000,
        "completion_tokens": 100,
        "total_tokens": 1100,
    }
    await recorder.record(
        ctx, UsagePayload(**base, cached_tokens=0, invocation_id=uuid4())
    )
    zero_cost = repo.record.call_args[0][0].estimated_cost_usd
    await recorder.record(ctx, UsagePayload(**base, invocation_id=uuid4()))
    none_cost = repo.record.call_args[0][0].estimated_cost_usd
    assert zero_cost == none_cost


async def test_recorder_historical_payload_without_cache_fields() -> None:
    """Pre-telemetry payloads (no cached_tokens, empty details) still record."""
    repo = AsyncMock()
    recorder = _recorder(repo)
    ctx = UsageContext(
        operation="media_link",
        provider="openai",
        model="gpt-5.4-mini",
    )
    payload = UsagePayload(
        usage_type=AiUsageType.TOKENS,
        status=AiUsageStatus.SUCCESS,
        prompt_tokens=500,
        completion_tokens=80,
        total_tokens=580,
        invocation_id=uuid4(),
    )
    await recorder.record(ctx, payload)
    event = repo.record.call_args[0][0]
    assert event.cached_tokens is None
    assert event.usage_details == {}
    assert event.cost_source == AiCostSource.MEASURED_USAGE_PRICED
