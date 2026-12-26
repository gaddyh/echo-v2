"""Unit tests for OpsCenterService user-health classification, delivery
classification, caching, and helpers that need no database (pure logic
paths)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.services.ops_center_service import (
    PERIOD_SECONDS,
    OpsCenterService,
    OpsCenterSettings,
    _mask_phone,
    classify_agent_delivery,
)


def _service() -> OpsCenterService:
    return OpsCenterService(
        session_factory=None,  # type: ignore[arg-type]
        settings=OpsCenterSettings(),
    )


async def test_live_analyzer_queue_unavailable_on_query_failure() -> None:
    result = await _service().live_analyzer_queue()
    assert result["available"] is False
    assert "generated_at" in result
    assert "channels" not in result


def test_user_health_worker_states_are_distinct() -> None:
    """A missing assignment, a stale heartbeat, a degraded-but-alive
    worker and a starting worker are DISTINCT operational states —
    never one collapsed "Worker down"."""
    service = _service()
    cases = {
        "unassigned": ("worker_unassigned", "assignment"),
        "unknown_worker": ("worker_offline", "not registered"),
        "offline": ("worker_offline", "stale"),
        "degraded": ("worker_degraded", "degraded health"),
        "starting": ("worker_starting", "starting"),
        "healthy": None,
    }
    for state, expected in cases.items():
        health, reason = service._user_health(
            provider="waha",
            connection_status="connected",
            status_age=10.0,
            worker_state=state,
            pending=0,
            exhausted=0,
            expired_leases=0,
        )
        if expected is None:
            # A healthy worker never raises a worker condition; the
            # connected session continues to the normal statuses.
            assert health not in {
                "worker_unassigned",
                "worker_offline",
                "worker_degraded",
                "worker_starting",
            }
            continue
        assert health == expected[0], state
        assert expected[1] in reason, state


def test_user_health_disconnected_statuses() -> None:
    service = _service()
    for status in ("blocked", "suspended", "degraded"):
        health, reason = service._user_health(
            provider="baileys",
            connection_status=status,
            status_age=10.0,
            worker_state=None,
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
            worker_state=None,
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
            worker_state=None,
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
            worker_state=None,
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
            worker_state=None,
            pending=3,
            exhausted=0,
            expired_leases=1,
        )[0]
        == "ingestion_backlog"
    )


def test_user_health_unchanged_status_is_unverified_not_stale() -> None:
    """Production regression (2026-12-26): a continuously-connected
    session never refreshes whatsapp_connections.updated_at, so the old
    >24h rule marked HEALTHY, ACTIVE connections as "Stale status"
    (all four production connections were flagged while messages were
    arriving). The socket status is event-driven: with no recent
    activity, status change or verified-working stamp the freshness is
    UNKNOWN — a distinct state, never a failure."""
    service = _service()
    assert service._user_health(
        provider="baileys",
        connection_status="connected",
        status_age=90000.0,
        worker_state=None,
        pending=0,
        exhausted=0,
        expired_leases=0,
    ) == (
        "connection_unverified",
        (
            "Socket status is event-driven and not recently "
            "re-confirmed (no messages, status changes or verified-"
            "working stamps in the freshness window) — unknown "
            "freshness, not a confirmed failure"
        ),
    )


def test_user_health_activity_corroborates_connected_status() -> None:
    """Message activity is positive liveness evidence: an unchanged but
    active connection (the production false-positive shape — 48h status
    age, messages minutes ago) stays healthy."""
    service = _service()
    assert service._user_health(
        provider="baileys",
        connection_status="connected",
        status_age=172800.0,
        worker_state=None,
        pending=0,
        exhausted=0,
        expired_leases=0,
        recent_activity=True,
    ) == ("connected_processing", "Connected")


def test_user_health_recent_status_change_corroborates() -> None:
    """A recent status CHANGE is fresh evidence the state machine spoke:
    healthy without any message activity."""
    service = _service()
    assert service._user_health(
        provider="baileys",
        connection_status="connected",
        status_age=3600.0,
        worker_state=None,
        pending=0,
        exhausted=0,
        expired_leases=0,
        status_changed_recently=True,
    ) == ("connected_processing", "Connected")


def test_user_health_verified_working_stamp_corroborates() -> None:
    """WAHA's durable verified-working stamp (last_working_at) is a
    liveness signal independent of message activity."""
    service = _service()
    assert service._user_health(
        provider="waha",
        connection_status="connected",
        status_age=172800.0,
        worker_state="healthy",
        pending=0,
        exhausted=0,
        expired_leases=0,
        verified_working_recently=True,
    ) == ("connected_processing", "Connected")


def test_user_health_session_status_mismatch_is_confirmed_failure() -> None:
    """The socket/session status is the PRIMARY source: a non-connected
    session state while the connection says connected is a CONFIRMED
    failure — never silently healthy."""
    service = _service()
    assert service._user_health(
        provider="waha",
        connection_status="connected",
        status_age=60.0,
        worker_state="healthy",
        pending=0,
        exhausted=0,
        expired_leases=0,
        socket_status="degraded",
        recent_activity=True,
    ) == ("disconnected", "Session status: degraded")


def test_user_health_socket_corroborated_session_stays_healthy() -> None:
    service = _service()
    assert service._user_health(
        provider="waha",
        connection_status="connected",
        status_age=172800.0,
        worker_state="healthy",
        pending=0,
        exhausted=0,
        expired_leases=0,
        socket_status="connected",
        recent_activity=True,
    ) == ("connected_processing", "Connected")


def test_user_health_failure_classifications_preserved() -> None:
    """The existing failure classifications are unchanged: self-
    recoverable reconnect (provisioning/connecting), re-pairing
    required (pairing_required) and other failures (blocked/
    suspended/degraded) — with liveness signals present, so only the
    classification itself decides."""
    service = _service()
    for status, expected in (
        ("pairing_required", "awaiting_pairing"),
        ("provisioning", "provisioning"),
        ("connecting", "provisioning"),
        ("blocked", "disconnected"),
        ("suspended", "disconnected"),
        ("degraded", "disconnected"),
    ):
        assert (
            service._user_health(
                provider="baileys",
                connection_status=status,
                status_age=60.0,
                worker_state=None,
                pending=0,
                exhausted=0,
                expired_leases=0,
                recent_activity=True,
                status_changed_recently=True,
            )[0]
            == expected
        )


def test_user_health_unknown_then_unknown() -> None:
    assert _service()._user_health(
        provider="baileys",
        connection_status="unknown",
        status_age=None,
        worker_state=None,
        pending=0,
        exhausted=0,
        expired_leases=0,
    ) == ("unknown", "Connection status: unknown")


# --- agent 1.1 delivery classification ---------------------------------------------


def _record(**overrides: object) -> dict:
    record: dict = {
        "state": "ok",
        "pending": 0,
        "parked": 0,
        "oldest_pending_age_s": None,
        "last_delivered_at": None,
        "consecutive_failed_cycles": 0,
        "attempted": 10,
        "acked": 10,
        "scan_error": None,
    }
    record.update(overrides)
    return record


def test_delivery_unknown_when_no_telemetry() -> None:
    """Pre-1.1 agents report nothing: unknown — never healthy, never zero."""
    assert classify_agent_delivery(None) == ("unknown", "no agent delivery telemetry")
    assert classify_agent_delivery({}) == ("unknown", "no agent delivery telemetry")


def test_delivery_idle_session_is_healthy_not_a_failure() -> None:
    """Message inactivity is not a delivery failure: a session with no
    attempts and nothing pending classifies healthy."""
    state, reason = classify_agent_delivery(
        _record(attempted=0, acked=0, last_delivered_at=None)
    )
    assert state == "healthy"
    assert reason == "no active delivery issues"


def test_delivery_terminal_when_messages_parked() -> None:
    state, reason = classify_agent_delivery(_record(parked=3))
    assert state == "terminal"
    assert "3 message(s) parked" in reason
    assert "will not" in reason


def test_delivery_retrying_distinguishes_temporary_retries() -> None:
    state, reason = classify_agent_delivery(_record(consecutive_failed_cycles=2))
    assert state == "retrying"
    assert "2 consecutive delivery cycle(s)" in reason
    # The agent's own degraded state (stale pending backlog) without
    # parked messages is also a temporary retry.
    state, _ = classify_agent_delivery(
        _record(state="degraded", oldest_pending_age_s=412.0, pending=2)
    )
    assert state == "retrying"


def test_delivery_scan_error_is_degraded() -> None:
    state, reason = classify_agent_delivery(
        _record(scan_error="unable to open database file")
    )
    assert state == "degraded"
    assert "unable to open database file" in reason


def test_delivery_recovered_history_is_not_an_active_problem() -> None:
    """Retries that got through are recovered (informational), never an
    active problem — attempted > acked + pending + parked."""
    state, reason = classify_agent_delivery(
        _record(attempted=15, acked=10, pending=0, parked=0)
    )
    assert state == "recovered"
    assert "5 delivery retry/retries recovered" in reason
    # A young in-flight backlog is healthy, not recovered: the pending
    # messages account for the attempt/ack gap.
    state, _ = classify_agent_delivery(_record(attempted=15, acked=10, pending=5))
    assert state == "healthy"


def test_delivery_parked_takes_precedence_over_retries() -> None:
    """Parked messages are the worst active condition: terminal even
    while retries also run."""
    state, _ = classify_agent_delivery(
        _record(parked=1, consecutive_failed_cycles=3, attempted=9, acked=0)
    )
    assert state == "terminal"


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


def test_cache_cost_fields_current_price_version() -> None:
    """Savings compare no-cache vs actual over the same eligible events."""
    service = _service()
    fields = service._cache_cost_fields(
        provider="openai",
        model="gpt-5.6-luna",
        price_version=service._pricing.version(),
        prompt_tokens=10_000,
        completion_tokens=500,
        cached_tokens=8_000,
        cache_write_tokens=0,
        cost_usd=0.0012,
    )
    # no-cache: (10000*0.10 + 500*0.50)/1e6 = 0.00125
    assert fields["cost_without_caching_usd"] == pytest.approx(0.00125)
    assert fields["actual_cost_usd"] == pytest.approx(0.0012)
    assert fields["cache_savings_usd"] == pytest.approx(0.00005)
    assert fields["cache_savings_pct"] == pytest.approx(4.0)


def test_cache_cost_fields_historical_price_version_is_na() -> None:
    """Events under a different price_version never mix rate cards."""
    service = _service()
    fields = service._cache_cost_fields(
        provider="openai",
        model="gpt-5.6-luna",
        price_version="2020-01-01.legacy",
        prompt_tokens=10_000,
        completion_tokens=500,
        cached_tokens=8_000,
        cache_write_tokens=0,
        cost_usd=0.0012,
    )
    assert fields["cost_without_caching_usd"] is None
    assert fields["cache_savings_usd"] is None
    assert fields["cache_savings_pct"] is None
    # The measured actual is still factual and shown.
    assert fields["actual_cost_usd"] == pytest.approx(0.0012)


def test_cache_cost_fields_missing_version_or_empty_usage() -> None:
    service = _service()
    for kwargs in (
        {"price_version": None},
        {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
        },
    ):
        base = {
            "provider": "openai",
            "model": "gpt-5.6-luna",
            "price_version": service._pricing.version(),
            "prompt_tokens": 10,
            "completion_tokens": 1,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "cost_usd": 0.0001,
        }
        base.update(kwargs)
        fields = service._cache_cost_fields(**base)
        assert fields["cost_without_caching_usd"] is None
        assert fields["cache_savings_usd"] is None


def test_cache_cost_fields_unknown_model() -> None:
    service = _service()
    fields = service._cache_cost_fields(
        provider="openai",
        model="not-a-real-model",
        price_version=service._pricing.version(),
        prompt_tokens=100,
        completion_tokens=10,
        cached_tokens=0,
        cache_write_tokens=0,
        cost_usd=None,
    )
    assert fields["cost_without_caching_usd"] is None
    assert fields["actual_cost_usd"] is None
