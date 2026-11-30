"""Unit tests for OpsCenterService user-health classification, caching,
and helpers that need no database (pure logic paths)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from echo_v2.services.ops_center_service import (
    PERIOD_SECONDS,
    OpsCenterService,
    OpsCenterSettings,
    _mask_phone,
)


def _service() -> OpsCenterService:
    return OpsCenterService(
        session_factory=None,  # type: ignore[arg-type]
        settings=OpsCenterSettings(),
    )


def test_user_health_worker_unavailable() -> None:
    service = _service()
    health, reason = service._user_health(
        provider="waha",
        connection_status="connected",
        status_age=10.0,
        worker_available=False,
        pending=0,
        exhausted=0,
        expired_leases=0,
    )
    assert health == "worker_unavailable"
    assert "stale" in reason


def test_user_health_disconnected_statuses() -> None:
    service = _service()
    for status in ("blocked", "suspended", "degraded"):
        health, reason = service._user_health(
            provider="baileys",
            connection_status=status,
            status_age=10.0,
            worker_available=True,
            pending=0,
            exhausted=0,
            expired_leases=0,
        )
        assert health == "disconnected"
        assert status in reason


def test_user_health_pairing_and_provisioning() -> None:
    service = _service()
    assert (
        service._user_health(
            provider="baileys",
            connection_status="pairing_required",
            status_age=1.0,
            worker_available=True,
            pending=0,
            exhausted=0,
            expired_leases=0,
        )[0]
        == "awaiting_pairing"
    )
    assert (
        service._user_health(
            provider="baileys",
            connection_status="connecting",
            status_age=1.0,
            worker_available=True,
            pending=0,
            exhausted=0,
            expired_leases=0,
        )[0]
        == "provisioning"
    )


def test_user_health_backlog_and_failures_before_staleness() -> None:
    service = _service()
    assert (
        service._user_health(
            provider="baileys",
            connection_status="connected",
            status_age=10.0,
            worker_available=True,
            pending=0,
            exhausted=2,
            expired_leases=0,
        )[0]
        == "processing_failures"
    )
    assert (
        service._user_health(
            provider="baileys",
            connection_status="connected",
            status_age=10.0,
            worker_available=True,
            pending=3,
            exhausted=0,
            expired_leases=1,
        )[0]
        == "ingestion_backlog"
    )


def test_user_health_stale_then_unknown() -> None:
    service = _service()
    assert (
        service._user_health(
            provider="baileys",
            connection_status="connected",
            status_age=90000.0,
            worker_available=True,
            pending=0,
            exhausted=0,
            expired_leases=0,
        )[0]
        == "status_stale"
    )
    assert service._user_health(
        provider="baileys",
        connection_status="unknown",
        status_age=None,
        worker_available=True,
        pending=0,
        exhausted=0,
        expired_leases=0,
    ) == ("unknown", "Connection status: unknown")


async def test_ai_execution_history_is_bounded_filtered_and_privacy_safe() -> None:
    from decimal import Decimal

    class Mappings:
        def all(self):
            return rows

    class Result:
        def mappings(self):
            return Mappings()

    class Session:
        async def execute(self, statement, params):
            nonlocal query, query_params
            query = str(statement)
            query_params = params
            return Result()

    class Context:
        async def __aenter__(self):
            return Session()

        async def __aexit__(self, *args):
            return None

    rows = [
        {
            "execution_id": f"invocation-{i}",
            "created_at": datetime(2026, 11, 27, 12 - i, tzinfo=timezone.utc),
            "component": "guard_security",
            "provider": "openai",
            "model": "gpt-6-luna",
            "status": "success",
            "duration_ms": 20.0,
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "cached_tokens": 5,
            "total_tokens": 110,
            "estimated_cost_usd": Decimal("0.001"),
            "cost_source": "measured_usage_priced",
            "price_version": "2026-11",
            "error_type": None,
        }
        for i in range(3)
    ]
    query = ""
    query_params = {}
    service = OpsCenterService(
        session_factory=lambda: Context(),  # type: ignore[arg-type]
        clock=lambda: datetime(2026, 11, 27, 12, tzinfo=timezone.utc),
    )

    result = await service.ai_execution_history(
        period="24h", component="guard_security", limit=2
    )

    assert len(result["items"]) == 2
    assert result["next_cursor"] == {
        "created_at": "2026-11-27T11:00:00+00:00",
        "id": "invocation-1",
    }
    assert query_params["limit"] == 3
    assert query_params["component"] == "guard_security"
    assert "child_user_id" not in query.lower()
    assert "logical_ref" not in query.lower()
    assert "serialized_input" not in query.lower()
    assert "conversation_snapshot" not in query.lower()
    assert "assessment decision and ID" in result["unavailable_fields"][0]
    assert "error_message" not in result["items"][0]


def test_mask_phone() -> None:
    assert _mask_phone("+972500000001") == "+97250000****"
    assert _mask_phone("1234") == "****"
    assert _mask_phone(None) == "unknown"


def test_period_table_and_default() -> None:
    assert set(PERIOD_SECONDS) == {"15m", "1h", "24h", "7d", "30d"}
    assert PERIOD_SECONDS["15m"] == 900


def test_snapshot_cache_returns_same_object_within_ttl() -> None:
    """The snapshot cache is exercised end-to-end in the Postgres tests;
    here we verify the clock-driven cache semantics with a stubbed build."""
    import asyncio

    service = _service()
    now = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)
    service._clock = lambda: now  # type: ignore[method-assign]
    built: list[dict] = []

    async def fake_build(**kwargs):
        built.append(kwargs)
        return {"sections": {}, "generated_at": now.isoformat()}

    service._build_snapshot = fake_build  # type: ignore[method-assign]

    async def run() -> None:
        first = await service.snapshot(period="24h")
        second = await service.snapshot(period="24h")
        assert first is second
        assert len(built) == 1
        # A different filter combination misses the cache.
        await service.snapshot(period="24h", provider="waha")
        assert len(built) == 2
        # Advancing the clock past the TTL rebuilds.
        advanced = now + timedelta(seconds=30)
        service._clock = lambda: advanced  # type: ignore[method-assign]
        third = await service.snapshot(period="24h")
        assert third is not first
        assert len(built) == 3

    asyncio.run(run())
