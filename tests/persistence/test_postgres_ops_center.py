"""Postgres integration tests for the Echo Operations Center snapshot.

Covers the provider-neutral read model end-to-end: mixed WAHA + Baileys
fleets, worker states, inbox semantics (retryable vs exhausted, expired
leases, revisions), media metrics, Guard analysis, notifications,
management, AI costs, latency timestamps, and health-rule evaluation —
plus empty-database and no-WAHA-HTTP behavior.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from echo_v2.persistence.guard_chat_lock import PostgresGuardChatLock
from echo_v2.persistence.postgres_ops_metrics import PostgresOpsMetricsRepository
from echo_v2.persistence.postgres_waha_event_inbox import (
    PostgresWahaEventInboxRepository,
)
from echo_v2.services.ops_center_service import (
    OpsCenterService,
    OpsCenterSettings,
)
from echo_v2.services.ops_health_rules import OpsHealthRules

NOW = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)


class _FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment


async def _exec(session_factory, sql: str, params: dict | None = None) -> None:
    async with session_factory() as session:
        await session.execute(text(sql), params or {})
        await session.commit()


async def insert_user(session_factory, phone: str) -> str:
    user_id = uuid.uuid4()
    await _exec(
        session_factory,
        "INSERT INTO users (id, phone_number) VALUES (:id, :phone)",
        {"id": user_id, "phone": phone},
    )
    return str(user_id)


async def insert_connection(
    session_factory,
    user_id: str,
    provider: str,
    status: str,
    provider_connection_id: str | None = None,
) -> str:
    conn_id = uuid.uuid4()
    await _exec(
        session_factory,
        """
        INSERT INTO whatsapp_connections (
            id, user_id, provider, provider_connection_id, credentials,
            webhook_token_hash, connection_status)
        VALUES (:id, :user_id, :provider, :pcid, :cred, :hash, :status)
        """,
        {
            "id": conn_id,
            "user_id": user_id,
            "provider": provider,
            "pcid": provider_connection_id or f"echo-{uuid.uuid4()}",
            "cred": b"x",
            "hash": b"y",
            "status": status,
        },
    )
    return str(conn_id)


async def insert_message(
    session_factory,
    *,
    user_id: str,
    connection_id: str,
    chat_id: str,
    direction: str = "inbound",
    message_type: str = "text",
    provider_message_id: str | None = None,
    created_at: datetime | None = None,
) -> str:
    message_id = uuid.uuid4()
    await _exec(
        session_factory,
        """
        INSERT INTO messages (id, user_id, connection_id, chat_id,
            provider_message_id, direction, timestamp, message_type)
        VALUES (:id, :user_id, :conn, :chat, :pmid, :direction, :ts, :mtype)
        """,
        {
            "id": message_id,
            "user_id": user_id,
            "conn": connection_id,
            "chat": chat_id,
            "pmid": provider_message_id or str(uuid.uuid4()),
            "direction": direction,
            "ts": created_at or NOW - timedelta(hours=1),
            "mtype": message_type,
        },
    )
    return str(message_id)


async def insert_worker(
    session_factory,
    worker_id: str,
    *,
    health: str = "ok",
    last_seen_at: datetime | None = None,
    max_sessions: int = 10,
    active_sessions: int = 0,
    pending: int = 0,
    management_protocol: int = 1,
    resources: dict | None = None,
    delivery: dict | None = None,
) -> None:
    # ``last_seen_at=None`` (default) stamps DB now() so the worker's
    # heartbeat is fresh; the service derives age from the DB clock.
    seen_sql = ":seen" if last_seen_at is not None else "now()"
    await _exec(
        session_factory,
        f"""
        INSERT INTO waha_workers (worker_id, region, endpoint, max_sessions,
            active_sessions, agent_version, health, reported_heartbeat,
            last_seen_at, first_registered_at, pending, management_protocol,
            resources, resources_observed_at, delivery, delivery_observed_at)
        VALUES (:wid, 'il-1', 'https://w', :max, :active, '1.0.0', :health,
                {seen_sql}, {seen_sql}, {seen_sql}, :pending, :proto,
                CAST(:resources AS jsonb), :observed,
                CAST(:delivery AS jsonb), :delivery_observed)
        """,
        {
            "wid": worker_id,
            "max": max_sessions,
            "active": active_sessions,
            "health": health,
            "seen": last_seen_at,
            "pending": pending,
            "proto": management_protocol,
            "resources": (__import__("json").dumps(resources) if resources else None),
            "observed": NOW if resources else None,
            "delivery": (__import__("json").dumps(delivery) if delivery else None),
            "delivery_observed": NOW if delivery else None,
        },
    )


async def insert_inbox_row(
    session_factory,
    *,
    session: str,
    message_id: str,
    status: str = "pending",
    from_me: int = 0,
    is_real: int = 1,
    attempt_count: int = 0,
    revision: int = 1,
    lease_expires_at: datetime | None = None,
    whatsapp_timestamp: datetime | None = None,
    received_at: datetime | None = None,
    data: str = "{}",
) -> None:
    await _exec(
        session_factory,
        """
        INSERT INTO waha_event_inbox (session, message_id, chat_jid,
            whatsapp_timestamp, from_me, is_real, data, sha256, seq,
            agent_first_seen_at, first_received_at, last_updated_at, status,
            revision, batch_id, attempt_count, lease_expires_at)
        VALUES (:session, :mid, 'chat@c.us', :wts, :from_me, :is_real, :data,
                :sha, 1, :seen, :received, :received, :status, :revision,
                'batch-1', :attempts, :lease)
        """,
        {
            "session": session,
            "mid": message_id,
            "wts": whatsapp_timestamp or NOW - timedelta(minutes=5),
            "from_me": from_me,
            "is_real": is_real,
            "data": data,
            "sha": uuid.uuid4().hex + uuid.uuid4().hex,
            "seen": NOW - timedelta(minutes=5),
            "received": received_at or NOW - timedelta(minutes=4),
            "status": status,
            "revision": revision,
            "attempts": attempt_count,
            "lease": lease_expires_at,
        },
    )


def _service(session_factory, **overrides) -> OpsCenterService:
    settings = OpsCenterSettings(
        waha_heartbeat_timeout_seconds=90.0,
        waha_message_max_attempts=3,
        **overrides,
    )
    return OpsCenterService(
        session_factory=session_factory,
        settings=settings,
        clock=_FixedClock(NOW),
    )


async def test_live_analyzer_queue_counts_actual_locks_and_retry_states(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972500009001")
    other = await insert_user(session_factory, "+972500009002")
    later = NOW + timedelta(minutes=20)
    due = NOW - timedelta(seconds=5)
    # Same JID for different children is two independent Guard chats.
    rows = [
        (child, "same@lid", False, later, "fixed_parent_attention_quiet_period", 0),
        (other, "same@lid", False, due, "bounded_batch_backlog", 0),
        (child, "ready@g.us", True, due, None, 0),
        (child, "failure@g.us", True, due, "analysis_failure_backoff", 0),
        (child, "media@newsletter", True, later, "incomplete_media_evidence", 0),
        (child, "evidence@newsletter", False, due, "awaiting_evidence_retry", 0),
        (child, "completed@lid", False, due, "analysis_failure_backoff", 1),
        (child, "unscheduled@lid", False, None, None, 0),
        (child, "idle@lid", False, None, None, 1),
        (child, "excluded@lid", False, due, None, 0),
    ]
    for owner, jid, group, at, reason, checkpoint in rows:
        await _exec(
            session_factory,
            """
            INSERT INTO guard_chat_state
                (child_user_id, chat_id, is_group, activity_version,
                 last_analyzed_version, last_message_at, next_analysis_at,
                 next_analysis_reason)
            VALUES (:owner, :jid, :group, 1, :checkpoint, :now, :at, :reason)
            """,
            {
                "owner": owner,
                "jid": jid,
                "group": group,
                "checkpoint": checkpoint,
                "now": NOW,
                "at": at,
                "reason": reason,
            },
        )
    service = OpsCenterService(
        session_factory=session_factory,
        clock=_FixedClock(NOW),
        excluded_chat_ids=frozenset({"excluded@lid"}),
    )
    lock = PostgresGuardChatLock(session_factory)
    async with lock.try_acquire(child_user_id=child, chat_id="failure@g.us") as held:
        assert held
        snapshot = await service.live_analyzer_queue()
        assert snapshot["available"]
        assert snapshot["generated_at"] == NOW.isoformat()
        assert snapshot["channels"] == {
            "private": {
                "waiting": 3,
                "processing": 0,
                "locked": 0,
                "retry": 0,
                "ready": 1,
                "backlog": 1,
                "unscheduled": 1,
                "retry_due": 0,
                "pending": 3,
            },
            "group": {
                "waiting": 1,
                "processing": 1,
                "locked": 0,
                "retry": 0,
                "ready": 1,
                "backlog": 0,
                "unscheduled": 0,
                "retry_due": 0,
                "pending": 2,
            },
            "newsletter": {
                "waiting": 0,
                "processing": 0,
                "locked": 0,
                "retry": 2,
                "ready": 0,
                "backlog": 0,
                "unscheduled": 0,
                "retry_due": 1,
                "pending": 2,
            },
        }
        assert snapshot["total"] == {
            "waiting": 4,
            "processing": 1,
            "locked": 0,
            "retry": 2,
            "ready": 2,
            "backlog": 1,
            "unscheduled": 1,
            "retry_due": 1,
            "pending": 7,
        }
        # Real contention produces the worker's metadata-only event. The
        # chat moves to Locked, not both Locked and Processing.
        await _exec(
            session_factory,
            """
            INSERT INTO pipeline_events (event_name, pipeline, status,
                                         user_id_hash, chat_id_hash)
            VALUES ('guard.analysis.lock_busy', 'guard_analysis', 'skipped',
                    :child, 'failure@g.us')
            """,
            {"child": child},
        )
        contested = await service.live_analyzer_queue()
        assert contested["channels"]["group"]["processing"] == 0
        assert contested["channels"]["group"]["locked"] == 1
        assert contested["total"]["pending"] == 7
    # A historic lock-busy event cannot keep a released/reacquired chat locked.
    released = await service.live_analyzer_queue()
    assert released["channels"]["group"]["locked"] == 0
    assert released["channels"]["group"]["retry"] == 1
    async with lock.try_acquire(child_user_id=child, chat_id="failure@g.us") as held:
        assert held
        reacquired = await service.live_analyzer_queue()
        assert reacquired["channels"]["group"]["locked"] == 0
        assert reacquired["channels"]["group"]["processing"] == 1


async def test_live_analyzer_queue_empty_database(session_factory, clean_db) -> None:
    snapshot = await _service(session_factory).live_analyzer_queue()
    assert snapshot["available"]
    assert snapshot["total"] == dict.fromkeys(
        (
            "waiting",
            "processing",
            "locked",
            "retry",
            "ready",
            "backlog",
            "unscheduled",
            "retry_due",
            "pending",
        ),
        0,
    )
    assert set(snapshot["channels"]) == {"private", "group", "newsletter"}


async def test_snapshot_with_mixed_provider_fleet(session_factory, clean_db) -> None:
    waha_child = await insert_user(session_factory, "+972500000001")
    baileys_child = await insert_user(session_factory, "+972500000002")
    baileys_pairing = await insert_user(session_factory, "+972500000003")
    await insert_connection(
        session_factory, waha_child, "waha", "connected", "echo-waha-1"
    )
    await insert_connection(
        session_factory, baileys_child, "baileys", "connected", "b-conn-1"
    )
    await insert_connection(
        session_factory, baileys_pairing, "baileys", "pairing_required", "b-conn-2"
    )
    await insert_worker(
        session_factory,
        "worker-1",
        active_sessions=1,
        resources={"vm_cpu_percent": 41.5, "waha_version": "WWE-4.6"},
    )
    await _exec(
        session_factory,
        """
        INSERT INTO waha_sessions (session_name, user_id, worker_id, status,
            raw_status, last_status_at, event_seq, qr_updated_at, created_at)
        VALUES ('echo-waha-1', :user, 'worker-1', 'connected', 'WORKING',
                :now, 1, :now - interval '10 minutes',
                :now - interval '1 hour')
        """,
        {"user": waha_child, "now": NOW},
    )

    snapshot = await _service(session_factory).snapshot(period="24h")
    sections = snapshot["sections"]

    # --- providers: WAHA users appear, Baileys users keep appearing,
    # no double counting across multiple connection records.
    providers = sections["providers"]
    assert providers["available"] is True
    assert providers["connection_summary"]["total_users"] == 3
    by_name = {p["provider"]: p for p in providers["providers"]}
    assert by_name["waha"]["connected"] == 1
    assert by_name["baileys"]["connected"] == 1
    assert by_name["baileys"]["pairing_required"] == 1
    assert "green" not in by_name  # no rows → no fabricated provider

    # --- WAHA infrastructure: healthy worker, assigned (authoritative) vs
    # reported counts, resources present.
    waha = sections["waha_infrastructure"]
    assert waha["worker_summary"]["healthy"] == 1
    assert waha["worker_summary"]["assigned_sessions"] == 1
    worker = waha["workers"][0]
    assert worker["assigned_sessions"] == 1
    assert worker["reported_active_sessions"] == 1
    assert worker["resources_available"] is True
    assert worker["resources"]["vm_cpu_percent"] == 41.5

    # --- per-user health: monitoring health vs pairing separated.
    users = {u["user_id"]: u for u in sections["users"]["users"]}
    assert users[waha_child]["monitoring_health"] == "connected_processing"
    assert users[waha_child]["worker_id"] == "worker-1"
    assert users[baileys_child]["monitoring_health"] == "connected_processing"
    assert users[baileys_pairing]["monitoring_health"] == "awaiting_pairing"
    # Phone numbers are masked, names preferred.
    assert users[waha_child]["display_name"].endswith("****")
    assert users[waha_child]["display_name"].startswith("+97250")

    # Overview KPIs derived across sections.
    overview = sections["overview"]
    assert overview["monitored_users"] == 3
    assert overview["connected_users"] == 2
    assert overview["pairing_required_users"] == 1
    assert overview["healthy_workers"] == 1


async def test_snapshot_waha_session_failures_and_connecting(
    session_factory, clean_db
) -> None:
    """The failure dimension is separate from the lifecycle dimension:
    classified failure records (active vs recovered, original event
    preserved, required action per category) and connecting-state
    downtime (SELF_RECOVERABLE — never a failure record) both surface
    in the WAHA infrastructure section."""
    child = await insert_user(session_factory, "+972500000011")
    pairing_child = await insert_user(session_factory, "+972500000012")
    await insert_worker(session_factory, "worker-1")
    await _exec(
        session_factory,
        """
        INSERT INTO waha_sessions (session_name, user_id, worker_id, status,
            raw_status, last_status_at, event_seq, created_at)
        VALUES ('echo-failed', :user, 'worker-1', 'pairing_required',
                'FAILED', :now - interval '30 minutes', 3,
                :now - interval '2 hours'),
               ('echo-connecting', :user2, 'worker-1', 'connecting',
                'STARTING', :now - interval '20 minutes', 2,
                :now - interval '2 hours')
        """,
        {"user": child, "user2": pairing_child, "now": NOW},
    )
    await _exec(
        session_factory,
        """
        INSERT INTO waha_session_failures (session_name, occurred_at,
            event_type, worker_id, error_code, reason, category,
            notify_disconnected, recovered_at, resolution, created_at,
            updated_at)
        VALUES ('echo-failed', :now - interval '30 minutes', 'LoggedOut',
                'worker-1', 401, 'device removed', 'repair_required',
                TRUE, NULL, NULL, :now - interval '30 minutes',
                :now - interval '30 minutes'),
               ('echo-failed', :now - interval '3 hours', 'TemporaryBan',
                'worker-1', 101, NULL, 'other_failure', FALSE,
                :now - interval '2 hours', 'recovered',
                :now - interval '3 hours', :now - interval '2 hours'),
               ('echo-failed', :now - interval '1 hour', 'StreamReplaced',
                'worker-1', NULL, NULL, 'other_failure', FALSE,
                :now - interval '30 minutes', 'superseded',
                :now - interval '1 hour', :now - interval '30 minutes')
        """,
        {"now": NOW},
    )

    snapshot = await _service(session_factory).snapshot(period="24h")
    waha = snapshot["sections"]["waha_infrastructure"]

    failures = waha["session_failures"]
    assert len(failures["active"]) == 1
    active = failures["active"][0]
    assert active["session"] == "echo-failed"
    assert active["category"] == "repair_required"
    assert active["event"] == "LoggedOut"
    assert active["error_code"] == 401
    assert active["reason"] == "device removed"
    assert active["age_seconds"] is not None and active["age_seconds"] > 0
    assert active["required_action"] == ("parent must re-pair (credentials deleted)")
    # User attribution through the durable session assignment — the
    # Attention Required connection-health errors name the affected user.
    assert active["user_id"] == child
    assert active["display_name"] and "****" in active["display_name"]
    assert failures["active_by_category"] == {"repair_required": 1}
    assert len(failures["recovered"]) == 1
    recovered = failures["recovered"][0]
    assert recovered["category"] == "other_failure"
    assert recovered["downtime_seconds"] is not None
    assert recovered["downtime_seconds"] > 0
    # superseded records are distinct from actual recoveries: only
    # WORKING establishes recovery, a newer failure continued the downtime
    assert len(failures["superseded"]) == 1
    superseded = failures["superseded"][0]
    assert superseded["event"] == "StreamReplaced"
    assert superseded["category"] == "other_failure"

    connecting = waha["connecting_sessions"]
    assert connecting["stale_threshold_seconds"] == 600.0
    assert len(connecting["sessions"]) == 1
    entry = connecting["sessions"][0]
    assert entry["session"] == "echo-connecting"
    assert entry["connecting_seconds"] > 600
    assert entry["stale"] is True
    assert connecting["stale_count"] == 1
    assert entry["user_id"] == pairing_child
    assert entry["display_name"] and "****" in entry["display_name"]


async def test_snapshot_waha_delivery_health_dimensions(
    session_factory, clean_db
) -> None:
    """Worker, connection and delivery health are INDEPENDENT dimensions.

    Mixed agent fleet: worker-1 runs agent 1.1 (delivery telemetry),
    worker-2 an old agent (no delivery — unknown, never healthy, never
    zero). One session of worker-1 is terminally parked, one retries,
    one recovered (history, never an active problem), one is idle
    (inactivity is not a failure), and gaddy-test is an unassigned
    session living on the worker (the manually-linked-session case).
    An assigned session whose worker reports no delivery is explicitly
    unknown. A worker whose batches Echo rejects (old agent semantics:
    health=degraded with a FRESH heartbeat) is never offline."""
    terminal_child = await insert_user(session_factory, "+972500000021")
    retrying_child = await insert_user(session_factory, "+972500000022")
    recovered_child = await insert_user(session_factory, "+972500000023")
    unknown_child = await insert_user(session_factory, "+972500000024")
    manual_child = await insert_user(session_factory, "+972500000025")
    sessions = {
        "echo-terminal": terminal_child,
        "echo-retrying": retrying_child,
        "echo-recovered": recovered_child,
        "echo-idle": None,  # unassigned on the worker, no user
        "gaddy-test": None,  # manually linked below (no assignment row)
    }
    delivery = {
        "state": "degraded",
        "pending": 4,
        "parked": 2,
        "oldest_pending_age_s": 412.5,
        "last_delivered_at": 1795718136.4,
        "consecutive_failed_cycles": 1,
        "attempted": 200,
        "acked": 194,
        "failures": {
            "transient": 3,
            "auth": 0,
            "validation": 2,
            "oversized": 0,
            "unacked_200": 1,
        },
        "sessions": {
            "echo-terminal": {
                "state": "degraded",
                "pending": 0,
                "parked": 2,
                "oldest_pending_age_s": None,
                "last_delivered_at": 1795718136.4,
                "consecutive_failed_cycles": 0,
                "attempted": 10,
                "acked": 8,
                "scan_error": None,
            },
            "echo-retrying": {
                "state": "degraded",
                "pending": 4,
                "parked": 0,
                "oldest_pending_age_s": 412.5,
                "last_delivered_at": 1795718136.4,
                "consecutive_failed_cycles": 1,
                "attempted": 50,
                "acked": 46,
                "scan_error": None,
            },
            "echo-recovered": {
                "state": "ok",
                "pending": 0,
                "parked": 0,
                "oldest_pending_age_s": None,
                "last_delivered_at": 1795718136.4,
                "consecutive_failed_cycles": 0,
                "attempted": 140,
                "acked": 136,
                "scan_error": None,
            },
            "echo-idle": {
                "state": "ok",
                "pending": 0,
                "parked": 0,
                "oldest_pending_age_s": None,
                "last_delivered_at": None,
                "consecutive_failed_cycles": 0,
                "attempted": 0,
                "acked": 0,
                "scan_error": None,
            },
            "gaddy-test": {
                "state": "ok",
                "pending": 0,
                "parked": 0,
                "oldest_pending_age_s": None,
                "last_delivered_at": 1795718136.4,
                "consecutive_failed_cycles": 0,
                "attempted": 30,
                "acked": 30,
                "scan_error": None,
            },
        },
    }
    # worker-1: fresh heartbeat, health ok, full delivery telemetry.
    await insert_worker(
        session_factory, "worker-1", active_sessions=5, delivery=delivery
    )
    # worker-2: old agent (1.0) whose batch POSTs Echo rejects — the old
    # semantics flip health to degraded; the heartbeat stays fresh so the
    # worker is NEVER offline.
    await insert_worker(
        session_factory, "worker-2", health="degraded", active_sessions=1
    )
    for name, user in sessions.items():
        if user is None:
            continue
        await _exec(
            session_factory,
            """
            INSERT INTO waha_sessions (session_name, user_id, worker_id,
                status, raw_status, last_status_at, event_seq, created_at)
            VALUES (:name, :user, 'worker-1', 'connected', 'WORKING',
                    :now - interval '10 minutes', 1,
                    :now - interval '2 hours')
            """,
            {"name": name, "user": user, "now": NOW},
        )
    # unknown_child is assigned to worker-2 (old agent): no delivery
    # record — explicitly unknown.
    await _exec(
        session_factory,
        """
        INSERT INTO waha_sessions (session_name, user_id, worker_id, status,
            raw_status, last_status_at, event_seq, created_at)
        VALUES ('echo-legacy-agent', :user, 'worker-2', 'connected',
                'WORKING', :now - interval '10 minutes', 1,
                :now - interval '2 hours')
        """,
        {"user": unknown_child, "now": NOW},
    )
    # The manually linked session: a whatsapp_connections row without a
    # waha_sessions assignment (the gaddy-test shape).
    await insert_connection(
        session_factory, manual_child, "waha", "connected", "gaddy-test"
    )
    for user, name in (
        (terminal_child, "echo-terminal"),
        (retrying_child, "echo-retrying"),
        (recovered_child, "echo-recovered"),
        (unknown_child, "echo-legacy-agent"),
    ):
        await insert_connection(session_factory, user, "waha", "connected", name)

    snapshot = await _service(session_factory).snapshot(period="24h")
    sections = snapshot["sections"]

    # --- worker health: batch ingestion rejection never makes a worker
    # offline — worker-2 has a fresh heartbeat and is degraded, not
    # offline; worker-1 is healthy.
    waha = sections["waha_infrastructure"]
    by_worker = {w["worker_id"]: w for w in waha["workers"]}
    assert by_worker["worker-1"]["derived_availability"] == "healthy"
    assert by_worker["worker-2"]["derived_availability"] == "degraded"
    assert by_worker["worker-1"]["delivery_available"] is True
    assert by_worker["worker-2"]["delivery_available"] is False
    assert by_worker["worker-2"]["delivery_state"] == "unknown"
    assert waha["worker_summary"]["offline"] == 0
    assert waha["worker_summary"]["degraded"] == 1

    # --- delivery section: per-session classification.
    delivery_section = sections["waha_delivery"]
    assert delivery_section["available"] is True
    summary = delivery_section["summary"]
    assert summary["workers_reporting_delivery"] == 1
    assert summary["workers_registered"] == 2
    rows = {item["session"]: item for item in delivery_section["sessions"]}
    assert rows["echo-terminal"]["state"] == "terminal"
    assert rows["echo-terminal"]["parked"] == 2
    assert rows["echo-terminal"]["user_id"] == terminal_child
    assert rows["echo-retrying"]["state"] == "retrying"
    assert rows["echo-retrying"]["consecutive_failed_cycles"] == 1
    assert rows["echo-recovered"]["state"] == "recovered"
    assert rows["echo-idle"]["state"] == "healthy"
    assert rows["echo-idle"]["assigned"] is False  # on the worker, unassigned
    assert rows["gaddy-test"]["assigned"] is False
    assert rows["echo-legacy-agent"]["state"] == "unknown"
    assert rows["echo-legacy-agent"]["pending"] is None  # unknown, not zero
    assert summary["sessions_by_state"] == {
        "terminal": 1,
        "retrying": 1,
        "recovered": 1,
        "healthy": 2,
        "unknown": 1,
    }
    assert summary["unassigned_sessions"] == 2
    fleet = {item["worker_id"]: item for item in delivery_section["fleet"]}
    assert fleet["worker-1"]["state"] == "terminal"  # fleet parked > 0
    assert fleet["worker-1"]["failures"]["transient"] == 3

    # --- per-user delivery fields: assigned sessions read their
    # assigned worker; the manually linked session is located across
    # workers by session name (no assignment row).
    users = {u["user_id"]: u for u in sections["users"]["users"]}
    assert users[terminal_child]["delivery_state"] == "terminal"
    assert users[terminal_child]["delivery_parked"] == 2
    assert users[retrying_child]["delivery_state"] == "retrying"
    assert users[recovered_child]["delivery_state"] == "recovered"
    assert users[recovered_child]["delivery_recovered_retries"] == 4
    assert users[unknown_child]["delivery_state"] == "unknown"
    assert users[unknown_child]["delivery_available"] is False
    manual = users[manual_child]
    assert manual["worker_state"] == "unassigned"  # assignment gap is distinct
    assert manual["delivery_state"] == "healthy"  # delivery still known
    assert manual["delivery_worker_id"] == "worker-1"
    assert manual["delivery_last_delivered_at"] == 1795718136.4

    # --- health rules: only active problems raise issues; recovered,
    # idle, unknown and the unassigned-assignment gap raise nothing.
    from echo_v2.services.ops_health_rules import OpsHealthRules

    health = OpsHealthRules(OpsCenterSettings()).evaluate(snapshot)
    categories = {
        (i["category"], i.get("user_id") or i.get("worker_id"))
        for i in health["issues"]
    }
    assert ("agent_delivery_parked", terminal_child) in categories
    assert ("agent_delivery_retrying", retrying_child) in categories
    # No delivery issue is raised for recovered / idle / unknown /
    # unassigned sessions — exactly two delivery issues total.
    delivery_issues = [
        i for i in health["issues"] if i["category"].startswith("agent_delivery")
    ]
    assert len(delivery_issues) == 2


async def test_snapshot_inbox_semantics_and_latency(session_factory, clean_db) -> None:
    child = await insert_user(session_factory, "+972500000010")
    conn = await insert_connection(
        session_factory, child, "waha", "connected", "echo-waha-1"
    )
    await insert_worker(session_factory, "worker-1")

    # pending, processed (with latency timestamps), retryable failed,
    # exhausted failed, expired lease, revision > 1, non-real, phone-sent.
    repo = PostgresWahaEventInboxRepository(session_factory)
    await insert_inbox_row(
        session_factory, session="echo-waha-1", message_id="m-pending"
    )
    await insert_inbox_row(
        session_factory,
        session="echo-waha-1",
        message_id="m-retryable",
        status="failed",
        attempt_count=1,
    )
    await insert_inbox_row(
        session_factory,
        session="echo-waha-1",
        message_id="m-exhausted",
        status="failed",
        attempt_count=3,
    )
    await insert_inbox_row(
        session_factory,
        session="echo-waha-1",
        message_id="m-expired",
        status="processing",
        attempt_count=1,
        lease_expires_at=NOW - timedelta(minutes=5),
    )
    await insert_inbox_row(
        session_factory,
        session="echo-waha-1",
        message_id="m-revised",
        revision=2,
    )
    await insert_inbox_row(
        session_factory,
        session="echo-waha-1",
        message_id="m-nonreal",
        is_real=0,
    )
    await insert_inbox_row(
        session_factory,
        session="echo-waha-1",
        message_id="m-fromme",
        from_me=1,
    )
    # A processed row that also became a canonical message: claim +
    # complete via the repository so claimed_at/processed_at are set.
    await insert_inbox_row(
        session_factory,
        session="echo-waha-1",
        message_id="m-done",
        whatsapp_timestamp=NOW - timedelta(minutes=12),
        received_at=NOW - timedelta(minutes=11),
    )
    await insert_message(
        session_factory,
        user_id=child,
        connection_id=conn,
        chat_id="chat@c.us",
        provider_message_id="m-done",
    )
    claimed = await repo.claim_pending("consumer-1", batch_size=1, lease_seconds=60)
    done = [c for c in claimed if c.message.message_id == "m-done"]
    assert done
    assert await repo.complete_claimed(done[0])

    # One ingested batch event with delivery counters.
    await _exec(
        session_factory,
        """
        INSERT INTO pipeline_events (event_name, pipeline, status, duration_ms,
            metadata, created_at)
        VALUES ('waha.batch.ingested', 'waha_ingestion', 'success', 42.0,
                CAST(:meta AS jsonb), :at)
        """,
        {
            "meta": (
                '{"received": 7, "acked": 7, "inserted": 5, "duplicated": 2,'
                ' "updated": 0, "in_batch_dup": 1, "discarded_revisions": 0,'
                ' "body_bytes": 1024, "persistence_ms": 9.5}'
            ),
            "at": NOW - timedelta(hours=1),
        },
    )

    # Edit diagnostic outcomes: applied + every never-applicable class,
    # plus one retry exhaustion — the Ops Center surfaces the windowed
    # per-outcome totals (encrypted edits are UNRESOLVED EVIDENCE, never
    # successfully processed messages).
    for event_name, status in (
        ("waha.edit.outcome", "applied"),
        ("waha.edit.outcome", "applied"),
        ("waha.edit.outcome", "edit_encrypted"),
        ("waha.edit.outcome", "edit_unresolved"),
        ("waha.edit.outcome", "edit_missing_target"),
        ("waha.edit.retry_exhausted", "failed"),
    ):
        await _exec(
            session_factory,
            """
            INSERT INTO pipeline_events (event_name, pipeline, status,
                metadata, created_at)
            VALUES (:event_name, 'waha_ingestion', :status,
                    CAST(:meta AS jsonb), :at)
            """,
            {
                "event_name": event_name,
                "status": status,
                "meta": '{"chat_namespace": "group"}',
                "at": NOW - timedelta(hours=1),
            },
        )

    snapshot = await _service(session_factory).snapshot(period="24h")
    ingestion = snapshot["sections"]["ingestion"]
    assert ingestion["available"] is True
    waha = ingestion["waha_inbox"]
    assert waha["period"]["unique_rows"] == 8
    assert waha["period"]["real_messages"] == 7
    assert waha["period"]["non_real_events"] == 1
    assert waha["period"]["incoming"] == 7
    assert waha["period"]["phone_sent"] == 1
    assert waha["period"]["pending"] == 4
    assert waha["period"]["processed"] == 1
    assert waha["period"]["failed_retryable"] == 1
    assert waha["period"]["failed_exhausted"] == 1
    assert waha["period"]["expired_leases"] == 1
    assert waha["period"]["revised_rows"] == 1
    current = waha["current"]
    assert current["failed_exhausted"] == 1
    assert current["expired_leases"] == 1
    assert current["unknown_session_rows"] == 0

    delivery = waha["batch_delivery"]
    assert delivery["batches"] == 1
    assert delivery["message_rows_submitted"] == 7
    assert delivery["new_unique_rows"] == 5
    assert delivery["duplicate_deliveries"] == 2
    assert delivery["bytes_received"] == 1024

    latency = waha["latency"]
    assert latency["receipt_to_claim"]["samples"] >= 1
    assert latency["claim_to_completion"]["samples"] >= 1
    assert latency["whatsapp_to_receipt"]["samples"] >= 1

    # Edit outcomes: windowed per-outcome totals and the exhaustion
    # count — the encrypted/unresolved edits surface as unresolved
    # evidence, never as successfully processed messages.
    assert waha["edit_outcomes"] == [
        {"outcome": "applied", "count": 2},
        {"outcome": "edit_encrypted", "count": 1},
        {"outcome": "edit_missing_target", "count": 1},
        {"outcome": "edit_unresolved", "count": 1},
    ]
    assert waha["edit_retry_exhausted"] == 1
    assert latency["receipt_to_canonical_ingestion"]["samples"] == 1
    assert latency["whatsapp_to_receipt"]["p50_seconds"] is not None


async def test_snapshot_media_guard_notifications_management_costs(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972500000020")
    conn = await insert_connection(
        session_factory, child, "waha", "connected", "echo-waha-1"
    )
    await insert_worker(session_factory, "worker-1")
    await _exec(
        session_factory,
        """
        INSERT INTO waha_sessions (session_name, user_id, worker_id, status,
            raw_status, last_status_at, event_seq, qr_updated_at, created_at)
        VALUES ('echo-waha-1', :user, 'worker-1', 'connected', 'WORKING',
                :now, 1, :now - interval '20 minutes',
                :now - interval '1 hour')
        """,
        {"user": child, "now": NOW},
    )
    await _exec(
        session_factory,
        """
        INSERT INTO waha_commands (command_id, worker_id, session_name,
            action, status, created_at, claimed_at, completed_at, attempts)
        VALUES (gen_random_uuid(), 'worker-1', 'echo-waha-1',
                'create_and_start', 'completed', :c, :c2, :c3, 1)
        """,
        {
            "c": NOW - timedelta(hours=1),
            "c2": NOW - timedelta(minutes=59),
            "c3": NOW - timedelta(minutes=58),
        },
    )

    # Media: image completed, video failed terminal, audio pending.
    image = await insert_message(
        session_factory,
        user_id=child,
        connection_id=conn,
        chat_id="c@c.us",
        message_type="image",
    )
    video = await insert_message(
        session_factory,
        user_id=child,
        connection_id=conn,
        chat_id="c@c.us",
        message_type="video",
    )
    await insert_message(
        session_factory,
        user_id=child,
        connection_id=conn,
        chat_id="g@g.us",
        message_type="audio",
    )
    await _exec(
        session_factory,
        """
        INSERT INTO message_enrichments (id, message_id, enrichment_version,
            status, kind, attempts, created_at, updated_at)
        VALUES (gen_random_uuid(), :mid, 'v1', 'completed', 'media_summary', 1,
                :at, :at)
        """,
        {"mid": image, "at": NOW - timedelta(hours=1)},
    )
    await _exec(
        session_factory,
        """
        INSERT INTO message_enrichments (id, message_id, enrichment_version,
            status, kind, error, attempts, created_at, updated_at)
        VALUES (gen_random_uuid(), :mid, 'v1', 'terminal', 'media_summary',
                'WahaMediaDecryptError: mismatch', 3, :at, :at)
        """,
        {"mid": video, "at": NOW - timedelta(hours=1)},
    )
    await _exec(
        session_factory,
        """
        INSERT INTO pipeline_events (event_name, pipeline, status, duration_ms,
            error_type, metadata, created_at)
        VALUES ('media.enrichment.completed', 'media_enrichment', 'completed',
                1500.0, NULL, '{"kind": "media_summary"}', :at),
               ('media.enrichment.failed', 'media_enrichment', 'terminal',
                NULL, 'WahaMediaDecryptError', '{}', :at)
        """,
        {"at": NOW - timedelta(hours=1)},
    )

    # Guard: security assessments with real decision distribution,
    # exposure assessment, overdue scheduled work.
    await _exec(
        session_factory,
        """
        INSERT INTO guard_simple_assessments (id, child_user_id, connection_id,
            chat_id, chat_type, timezone, window_start, window_end,
            parent_should_know, child_role, summary, reason,
            evidence_message_ids, input_message_ids, model, prompt_version,
            analyzer_version, diagnostics, created_at)
        VALUES (gen_random_uuid(), :child, :conn, 'c@c.us', 'private',
                'Asia/Jerusalem', :ws, :we, TRUE, 'target', 's', 'r', '[]',
                '[]', 'gpt-5.6-luna', 'pv', 'av', '{}', :at),
               (gen_random_uuid(), :child, :conn, 'c@c.us', 'private',
                'Asia/Jerusalem', :ws, :we, FALSE, 'target', 's2', 'r2', '[]',
                '[]', 'gpt-5.6-luna', 'pv', 'av', '{}', :at),
               (gen_random_uuid(), :child, :conn, 'c@c.us', 'private',
                'Asia/Jerusalem', :ws, :we, NULL, 'unknown', 's3', 'r3', '[]',
                '[]', 'gpt-5.6-luna', 'pv', 'av', '{}', :at),
               (gen_random_uuid(), :child, :conn, 'c@c.us', 'private',
                'Asia/Jerusalem', :ws, :we, NULL, 'participant', 's4', 'r4', '[]',
                '[]', 'gpt-5.6-luna', 'pv', 'av', '{"semantic_uncertainty": true}', :at)
        """,
        {
            "child": child,
            "conn": conn,
            "ws": NOW - timedelta(hours=2),
            "we": NOW - timedelta(hours=1),
            "at": NOW - timedelta(hours=1),
        },
    )
    await _exec(
        session_factory,
        """
        INSERT INTO guard_exposure_assessments (id, child_user_id,
            connection_id, chat_id, chat_type, timezone, window_start,
            window_end, target_version, significant_exposure, category,
            summary, reason, evidence_message_ids, input_message_ids, model,
            prompt_version, analyzer_version, created_at)
        VALUES (gen_random_uuid(), :child, :conn, 'g@g.us', 'group',
                'Asia/Jerusalem', :ws, :we, 1, TRUE, 'bullying', 's', 'r',
                '[]', '[]', 'gpt-5.6-luna', 'pv', 'av', :at)
        """,
        {
            "child": child,
            "conn": conn,
            "ws": NOW - timedelta(hours=2),
            "we": NOW - timedelta(hours=1),
            "at": NOW - timedelta(hours=1),
        },
    )
    await _exec(
        session_factory,
        """
        INSERT INTO guard_chat_state (child_user_id, chat_id, chat_name,
            activity_version, last_message_at, last_analyzed_version,
            next_analysis_at, pending_since, is_group, created_at, updated_at)
        VALUES (:child, 'c@c.us', 'chat', 5, :at, 0, :due, :due, false,
                :at, :at)
        """,
        {
            "child": child,
            "at": NOW - timedelta(hours=1),
            "due": NOW - timedelta(minutes=30),
        },
    )

    # Notifications: Guard parent notifications are scheduled_actions with
    # the notification payload kinds (the Incident Tracker production flow).
    # The legacy evidence-diff delivery-outcome tables stay EMPTY — exactly
    # the production condition that hid sent notifications from the
    # dashboard. The feedback thank-you carries a provider message id but is
    # not a parent notification and must stay excluded from metrics.
    guardian = await insert_user(session_factory, "+972500000021")
    guardian2 = await insert_user(session_factory, "+972500000022")
    for kind, guardian_id, status, result, error in (
        (
            "guard_parent_attention",
            guardian,
            "succeeded",
            '{"sent": true, "provider_message_id": "wamid.test-1"}',
            None,
        ),
        ("guard_parent_attention", guardian, "succeeded", '{"skipped": true}', None),
        ("guard_parent_attention", guardian, "pending", None, None),
        (
            "guard_exposure_alert",
            guardian2,
            "failed",
            None,
            "no bot channel configured for SEND_BOT_MESSAGE",
        ),
        ("guard_exposure_alert", guardian2, "cancelled", None, "suppressed"),
        (
            "guard_parent_feedback_thank_you",
            guardian,
            "succeeded",
            '{"sent": true, "provider_message_id": "wamid.test-thanks"}',
            None,
        ),
    ):
        await _exec(
            session_factory,
            """
            INSERT INTO scheduled_actions (id, user_id, type, execute_at_utc,
                timezone, status, payload, result, error, created_at,
                updated_at, executed_at)
            VALUES (:id, :guardian, 'send_bot_message', :execute_at, 'UTC',
                    :status, CAST(:payload AS jsonb), CAST(:result AS jsonb),
                    :error, :created, :created,
                    CASE WHEN :status = 'pending' THEN NULL ELSE :executed END)
            """,
            {
                "id": uuid.uuid4(),
                "guardian": guardian_id,
                "execute_at": NOW - timedelta(minutes=30),
                "status": status,
                "payload": json.dumps(
                    {
                        "kind": kind,
                        "chat_id": "+972500000021",
                        "child_user_id": child,
                        "incident_id": "inc-1",
                    }
                ),
                "result": result,
                "error": error,
                "created": NOW - timedelta(hours=1),
                "executed": NOW - timedelta(minutes=59),
            },
        )
    await _exec(
        session_factory,
        """
        INSERT INTO alerted_incidents (id, child_user_id, chat_id, alert_type,
            summary, severity_summary, notified_severity_summary,
            evidence_message_ids, assessment_ids, last_seen_at, created_at,
            updated_at, notification_version)
        VALUES ('inc-1', :child, 'c@c.us', 'security', 'sum', 'sev', 'sev',
                '[]', '[]', :at, :at, :at, 2)
        """,
        {"child": child, "at": NOW - timedelta(hours=1)},
    )
    await _exec(
        session_factory,
        """
        INSERT INTO waiting_for_me_results (user_id, chat_id, target_version,
            decision, model, prompt_version, analyzer_version, created_at)
        VALUES (:child, 'wfm-chat', 1, 'waiting_for_me', 'gpt-5.6-luna',
                'wfm-prompt-v1', 'wfm-analyzer-v1', :at)
        """,
        {"child": child, "at": NOW - timedelta(hours=1)},
    )
    await _exec(
        session_factory,
        """
        INSERT INTO pipeline_events (event_name, pipeline, status, metadata, created_at)
        VALUES ('guard.analysis.completed', 'guard_analysis', 'committed',
                CAST(:security_meta AS jsonb), :at),
               ('guard.analysis.completed', 'guard_analysis', 'committed',
                CAST(:exposure_meta AS jsonb), :at)
        """,
        {
            "security_meta": '{"analyzer":"security","input_message_count":0,"empty_context":true,"llm_skipped":true}',
            "exposure_meta": '{"analyzer":"exposure","input_message_count":1,"empty_context":false}',
            "at": NOW - timedelta(hours=1),
        },
    )
    await _exec(
        session_factory,
        """
        INSERT INTO ai_usage_events (invocation_id, child_user_id, provider,
            operation, model, usage_type, prompt_tokens, completion_tokens,
            total_tokens, estimated_cost_usd, cost_source, status, duration_ms,
            created_at)
        VALUES (gen_random_uuid(), :child, 'openai', 'guard_security',
                'gpt-5.6-luna', 'tokens', 1000, 200, 1200, 0.001,
                'measured_usage_priced', 'success', 850.0, :at),
               (gen_random_uuid(), NULL, 'google', 'media_video',
                'gemini-3.5-flash-lite', 'tokens', 500, 100, 600, 0.0005,
                'measured_usage_priced', 'success', 2500.0, :at),
               (gen_random_uuid(), :child, 'openai', 'wfm_analyzer',
                'gpt-5.6-luna', 'tokens', 300, 50, 350, 0.002,
                'measured_usage_priced', 'success', NULL, :at),
               (gen_random_uuid(), :child, 'openai', 'summary_rewriter',
                'gpt-5.6-luna', 'tokens', 100, 20, 120, 0.001,
                'measured_usage_priced', 'success', 50.0, :recent),
               (gen_random_uuid(), :child, 'openai', 'time_parser',
                'gpt-5.6-luna', 'tokens', 100, 20, 120, 0.001,
                'measured_usage_priced', 'success', 50.0, :older)
        """,
        {
            "child": child,
            "at": NOW - timedelta(hours=1),
            "recent": NOW - timedelta(hours=13),
            "older": NOW - timedelta(hours=60),
        },
    )

    service = _service(session_factory)
    snapshot = await service.snapshot(period="24h")
    history = await service.ai_execution_history(period="24h", limit=1)
    assert len(history["items"]) == 1
    assert history["next_cursor"] is not None
    assert "child_user_id" not in history["items"][0]
    assert "logical_ref" not in history["items"][0]
    cursor = history["next_cursor"]
    next_page = await service.ai_execution_history(
        period="24h",
        limit=1,
        before_created_at=datetime.fromisoformat(cursor["created_at"]),
        before_id=cursor["id"],
    )
    assert len(next_page["items"]) == 1
    assert next_page["items"][0]["execution_id"] != history["items"][0]["execution_id"]
    sections = snapshot["sections"]

    media = sections["media"]
    by_type = {row["media_type"]: row for row in media["by_media_type"]}
    assert by_type["image"]["enriched"] == 1
    assert by_type["video"]["terminal"] == 1
    assert by_type["audio"]["pending"] == 0  # no enrichment row → skip
    assert by_type["audio"]["no_enrichment_row"] == 1
    failure_categories = {
        row["error_type"]: row["count"] for row in media["failure_categories"]
    }
    assert failure_categories["WahaMediaDecryptError"] == 1
    assert media["enrichment_latency_samples"] == 1

    guard = sections["guard_analysis"]
    assert guard["security"]["committed"] == 4
    assert guard["security"]["parent_should_know_true"] == 1
    assert guard["security"]["parent_should_know_false"] == 1
    assert guard["security"]["parent_should_know_null"] == 2
    assert guard["security"]["parent_should_know_semantic_uncertain"] == 1
    assert guard["security"]["parent_should_know_operational_uncertain"] == 1
    assert guard["exposure"]["committed"] == 1
    assert guard["exposure"]["significant_true"] == 1
    assert guard["scheduled"]["overdue"] == 1
    assert guard["scheduled"]["significantly_overdue"] == 1
    assert guard["wfm"]["committed"] == 1
    assert guard["wfm"]["waiting_for_me"] == 1
    assert guard["wfm_versions"][0]["prompt_version"] == "wfm-prompt-v1"
    security_events = next(
        row for row in guard["analysis_events"] if row["analyzer"] == "security"
    )
    assert security_events["empty_context_count"] == 1
    assert security_events["skipped_llm_count"] == 1
    assert (
        next(
            row
            for row in guard["ai_execution_metrics"]
            if row["operation"] == "wfm_analyzer"
        )["invocations"]
        == 1
    )

    notifications = sections["notifications"]
    # Regression: metrics derive from scheduled_actions (Incident Tracker
    # flow), never from the legacy delivery-outcome tables — which this
    # test deliberately leaves empty.
    assert notifications["summary"]["sent"] == 1
    assert notifications["summary"]["failed"] == 1
    assert notifications["summary"]["scheduled"] == 1
    assert notifications["summary"]["skipped"] == 1
    assert notifications["summary"]["cancelled"] == 1
    assert notifications["summary"]["indeterminate"] == 0
    assert "legacy_alert_evaluations" not in notifications
    assert "legacy_alerts" not in notifications
    security = {row["status"]: row for row in notifications["security_outcomes"]}
    assert set(security) == {"sent", "scheduled", "skipped"}
    assert security["sent"]["count"] == 1
    assert security["sent"]["delivery_p50_s"] is not None
    assert security["scheduled"]["oldest_scheduled_at"] is not None
    exposure = {row["status"]: row for row in notifications["exposure_outcomes"]}
    assert set(exposure) == {"failed", "cancelled"}
    assert exposure["failed"]["count"] == 1
    assert exposure["failed"]["last_failed_at"] is not None
    actions = {row["status"]: row for row in notifications["scheduled_actions"]}
    assert actions["succeeded"]["count"] == 3  # includes the feedback thank-you
    assert actions["pending"]["overdue_pending"] == 1
    assert notifications["incidents"]["re_notified"] == 1
    assert notifications["incidents_by_type"][0]["alert_type"] == "security"
    assert notifications["incidents_by_type"][0]["created"] == 1
    overview = sections["overview"]
    assert overview["notifications_sent_period"] == 1
    assert overview["notifications_failed_period"] == 1
    detail = await service.user_detail(child)
    assert {
        row["status"]: row["count"]
        for row in detail["notifications_7d"]["security_outcomes"]
    } == {"sent": 1, "scheduled": 1, "skipped": 1}
    assert {
        row["status"]: row["count"]
        for row in detail["notifications_7d"]["exposure_outcomes"]
    } == {"failed": 1, "cancelled": 1}
    assert detail["notifications_7d"]["incidents"]["total"] == 1

    management = sections["management"]
    assert management["session_statuses"][0]["status"] == "connected"
    assert management["onboarding"]["paired"] == 1
    commands = {
        (row["action"], row["status"]): row for row in management["commands_by_action"]
    }
    assert commands[("create_and_start", "completed")]["count"] == 1
    assert commands[("create_and_start", "completed")]["pickup_p50_s"] is not None

    costs = sections["ai_costs"]
    assert float(costs["overview"]["total_cost_usd"]) == pytest.approx(0.0045)
    assert costs["overview"]["calls"] == 4
    assert costs["overview"]["latency_p50_ms"] is not None
    assert costs["overview"]["reasoning_tokens"] is None
    assert costs["active_ai_users"] == 1
    assert costs["cost_per_active_ai_user_usd"] == pytest.approx(0.0045)
    assert costs["monthly_run_rate_usd"] == pytest.approx(0.0055 / 7 * 30, abs=1e-6)
    assert costs["monthly_run_rate_observed_days"] == 3
    assert any(row["price_version"] is None for row in costs["by_model"])

    users = {u["user_id"]: u for u in sections["users"]["users"]}
    assert users[child]["overdue_analyses"] == 1
    assert users[child]["media_discovered_period"] == 3
    assert users[child]["media_failed_period"] == 1
    assert users[child]["notifications_sent_period"] == 1


async def test_health_rules_flag_exhausted_retries_and_stale_workers(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972500000030")
    await insert_connection(session_factory, child, "waha", "connected", "echo-waha-1")
    await insert_worker(
        session_factory,
        "worker-stale",
        last_seen_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    await insert_inbox_row(
        session_factory,
        session="echo-waha-1",
        message_id="m-dead",
        status="failed",
        attempt_count=3,
    )
    old_media_message = await insert_message(
        session_factory,
        user_id=child,
        connection_id=await _scalar(
            session_factory,
            "SELECT id FROM whatsapp_connections LIMIT 1",
        ),
        chat_id="c@c.us",
        message_type="image",
    )
    await _exec(
        session_factory,
        """
        INSERT INTO message_enrichments (id, message_id, enrichment_version,
            status, kind, attempts, created_at, updated_at)
        VALUES (gen_random_uuid(), :mid, 'v1', 'pending',
                'media_summary', 0, :old, :old)
        """,
        {"mid": old_media_message, "old": NOW - timedelta(hours=48)},
    )

    service = _service(session_factory, media_url_expiry_seconds=86400)
    snapshot = await service.snapshot(period="24h")
    health = OpsHealthRules(service._settings).evaluate(snapshot)

    assert health["status"] == "critical"
    categories = {issue["category"] for issue in health["issues"]}
    assert "worker_offline" in categories
    assert "inbox_retries_exhausted" in categories
    assert "media_backlog_url_expiry" in categories
    stale = next(i for i in health["issues"] if i["category"] == "worker_offline")
    assert stale["worker_id"] == "worker-stale"
    assert "worker-stale" in stale["message"]


async def test_analyzer_failures_only_unrecovered_affect_status(
    session_factory, clean_db
) -> None:
    """The analyzer-failures health rule fires only on failures whose
    chat is STILL in the failure-retry loop. Windowed failures on chats
    that recovered (backoff reason cleared/replaced) remain statistics
    and never affect the overall status on their own."""
    failing_child = await insert_user(session_factory, "+972500000041")
    recovered_child = await insert_user(session_factory, "+972500000042")
    fresh = datetime.now(timezone.utc)
    for child, chat, reason in (
        (failing_child, "chat-stuck@lid", "analysis_failure_backoff"),
        (recovered_child, "chat-fixed@lid", None),
    ):
        await _exec(
            session_factory,
            """
            INSERT INTO guard_chat_state (child_user_id, chat_id,
                activity_version, last_analyzed_version, next_analysis_at,
                next_analysis_reason, last_message_at, created_at, updated_at)
            VALUES (:child, :chat, 2, 1, :next_at, :reason, :at, :at, :at)
            """,
            {
                "child": child,
                "chat": chat,
                "next_at": fresh + timedelta(minutes=5),
                "reason": reason,
                "at": fresh - timedelta(hours=1),
            },
        )
        for index in range(3):
            await _exec(
                session_factory,
                """
                INSERT INTO pipeline_events (event_name, pipeline, status,
                    error_type, user_id_hash, chat_id_hash, created_at)
                VALUES ('guard.analysis.failed', 'guard_analysis', 'failed',
                        'CognitiveAnalysisError', :child, :chat, :at)
                """,
                {
                    "child": child,
                    "chat": chat,
                    "at": fresh - timedelta(minutes=30 - index),
                },
            )

    service = _service(session_factory, analyzer_failure_threshold=5)
    snapshot = await service.snapshot(period="24h")
    guard = snapshot["sections"]["guard_analysis"]
    # Six windowed failures total, but only the still-backing-off chat's
    # three count as unrecovered.
    total = sum(
        row["count"]
        for row in guard["analysis_events"]
        if row["event_name"] == "guard.analysis.failed"
    )
    assert total == 6
    assert guard["unrecovered_analysis_failures"] == 3

    from echo_v2.services.ops_health_rules import OpsHealthRules

    health = OpsHealthRules(service._settings).evaluate(snapshot)
    assert not any(i["category"] == "analyzer_failures" for i in health["issues"])
    # Below the threshold (3 < 5): no issue even though some are
    # unrecovered. Raise the unrecovered population above the threshold
    # and the rule fires with the unrecovered count.
    guard["unrecovered_analysis_failures"] = 6
    health = OpsHealthRules(service._settings).evaluate(snapshot)
    issue = next(
        (i for i in health["issues"] if i["category"] == "analyzer_failures"),
        None,
    )
    assert issue is not None
    assert "6 Guard analysis failures are UNRECOVERED" in issue["message"]
    assert "6 total attempts" in issue["message"]


async def test_snapshot_empty_database_is_all_na_not_zero(
    session_factory, clean_db
) -> None:
    snapshot = await _service(session_factory).snapshot(period="24h")
    sections = snapshot["sections"]
    for name in (
        "providers",
        "waha_infrastructure",
        "users",
        "ingestion",
        "media",
        "guard_analysis",
        "notifications",
        "management",
        "ai_costs",
    ):
        assert sections[name]["available"] is True, name
    overview = sections["overview"]
    assert overview["monitored_users"] == 0
    assert overview["healthy_workers"] == 0
    assert sections["ai_costs"]["overview"]["total_cost_usd"] is None
    assert sections["ai_costs"]["monthly_run_rate_usd"] is None
    assert (
        sections["ai_costs"]["guard_user_economics"][
            "projected_total_monthly_per_child_usd"
        ]
        is None
    )
    # Provider with no rows still renders N/A backlog rather than zero.
    providers = sections["providers"]["providers"]
    assert providers == []
    health = OpsHealthRules().evaluate(snapshot)
    assert health["status"] == "healthy"
    assert health["issues"] == []


async def test_snapshot_section_failure_is_isolated(session_factory, clean_db) -> None:
    child = await insert_user(session_factory, "+972500000040")
    await insert_connection(session_factory, child, "waha", "connected", "echo-waha-1")

    class _BrokenMediaSection:
        async def __call__(self, session, since, now):
            raise RuntimeError("boom")

    service = _service(session_factory)
    service._media = _BrokenMediaSection()  # type: ignore[method-assign]
    snapshot = await service.snapshot(period="24h")
    sections = snapshot["sections"]
    assert sections["media"] == {"available": False, "error": "RuntimeError"}
    assert sections["providers"]["available"] is True
    health = OpsHealthRules().evaluate(snapshot)
    assert health["status"] == "warning"
    assert "media" in health["unavailable_sections"]


async def test_user_detail_drill_down(session_factory, clean_db) -> None:
    child = await insert_user(session_factory, "+972500000050")
    conn = await insert_connection(
        session_factory, child, "waha", "connected", "echo-waha-1"
    )
    await insert_message(
        session_factory, user_id=child, connection_id=conn, chat_id="c@c.us"
    )
    await insert_inbox_row(session_factory, session="echo-waha-1", message_id="m-1")

    detail = await _service(session_factory).user_detail(child)
    assert detail["available"] is True
    assert detail["user"]["phone_masked"].endswith("****")
    assert detail["connections"][0]["provider"] == "waha"
    assert detail["messages_7d"][0]["messages"] == 1
    assert detail["inbox"]["waha_inbox"][0]["status"] == "pending"

    missing = await _service(session_factory).user_detail(str(uuid.uuid4()))
    assert missing["available"] is False


async def test_ops_metrics_flush_and_series(session_factory, clean_db) -> None:
    repo = PostgresOpsMetricsRepository(session_factory)
    from echo_v2.persistence.ops_metrics import OpsMetricPoint

    bucket = NOW.replace(second=0, microsecond=0)
    await repo.flush(
        [
            OpsMetricPoint(
                bucket_start=bucket,
                metric="waha.batch.latency_ms",
                provider="waha",
                count=1,
                sum_ms=100.0,
                max_ms=100.0,
            ),
            OpsMetricPoint(
                bucket_start=bucket,
                metric="waha.inbox.pending",
                provider="waha",
                value=5,
            ),
        ]
    )
    # Concurrent flush to the same bucket merges (upsert-increment).
    await repo.flush(
        [
            OpsMetricPoint(
                bucket_start=bucket,
                metric="waha.batch.latency_ms",
                provider="waha",
                count=2,
                sum_ms=50.0,
                max_ms=300.0,
            ),
            OpsMetricPoint(
                bucket_start=bucket,
                metric="waha.inbox.pending",
                provider="waha",
                value=7,
            ),
        ]
    )
    latency = await repo.series(
        metric="waha.batch.latency_ms",
        since=bucket - timedelta(minutes=1),
        provider="waha",
    )
    assert latency[0].count == 3
    assert latency[0].sum_ms == pytest.approx(150.0)
    assert latency[0].max_ms == pytest.approx(300.0)
    gauge = await repo.series(
        metric="waha.inbox.pending",
        since=bucket - timedelta(minutes=1),
        provider="waha",
    )
    assert gauge[0].value == 7  # last write wins

    deleted = await repo.delete_before(bucket - timedelta(days=31))
    assert deleted == 0


async def _scalar(session_factory, sql: str):
    async with session_factory() as session:
        result = await session.execute(text(sql))
        return result.scalar()


async def test_error_view_merges_sanitizes_and_paginates(
    session_factory, clean_db
) -> None:
    from echo_v2.services.ops_error_view import OpsErrorView, OpsErrorViewSettings

    child = await insert_user(session_factory, "+972500000060")
    await insert_connection(session_factory, child, "waha", "connected", "echo-waha-1")
    await insert_worker(session_factory, "worker-1")
    # The error view windows against the real clock (it takes no injected
    # clock), so these rows must be fresh relative to it — the module-level
    # NOW fixture is frozen for the snapshot tests and would fall outside
    # the default 24h window as soon as the calendar moves past it.
    fresh = datetime.now(timezone.utc)
    # Two failed inbox rows (one exhausted), one with a messy error string.
    await insert_inbox_row(
        session_factory,
        session="echo-waha-1",
        message_id="m-1",
        status="failed",
        attempt_count=1,
        whatsapp_timestamp=fresh - timedelta(minutes=5),
        received_at=fresh - timedelta(minutes=4),
    )
    await insert_inbox_row(
        session_factory,
        session="echo-waha-1",
        message_id="m-2",
        status="failed",
        attempt_count=3,
        data="{}",
        whatsapp_timestamp=fresh - timedelta(minutes=5),
        received_at=fresh - timedelta(minutes=4),
    )
    await _exec(
        session_factory,
        """
        UPDATE waha_event_inbox
           SET last_error = :err
         WHERE message_id = 'm-1'
        """,
        {"err": "boom\nwith newlines and a very long " + "x" * 400},
    )
    await _exec(
        session_factory,
        """
        INSERT INTO ai_usage_events (invocation_id, provider, operation, model,
            usage_type, cost_source, status, error_type, created_at)
        VALUES (gen_random_uuid(), 'openai', 'guard_security', 'gpt-5.6-luna',
                'tokens', 'unknown', 'error', 'RateLimitError', :at)
        """,
        {"at": fresh - timedelta(hours=1)},
    )

    view = OpsErrorView(
        session_factory=session_factory,
        settings=OpsErrorViewSettings(waha_message_max_attempts=3),
    )
    result = await view.list_errors()
    assert result["available"] is True
    # Sanitization: no control characters, truncated description.
    for error in result["errors"]:
        assert "\n" not in (error["description"] or "")
        if error["description"]:
            assert len(error["description"]) <= 200
    states = {e["state"] for e in result["errors"]}
    assert "terminal" in states
    subsystems = {e["subsystem"] for e in result["errors"]}
    assert "waha_message_consumer" in subsystems
    assert "ai_provider" in subsystems
    assert result["total_in_window"] >= 3

    # Filtering by subsystem.
    filtered = await view.list_errors(subsystem="ai_provider")
    assert all(e["subsystem"] == "ai_provider" for e in filtered["errors"])

    # Pagination with a small page size returns disjoint pages.
    page1_result = await view.list_errors(limit=2)
    page1 = {e["description"] for e in page1_result["errors"]}
    page2 = await view.list_errors(limit=2, offset=2)
    assert page2["errors"]
    assert not (page1 & {e["description"] for e in page2["errors"]})

    # Aggregates by category.
    categories = {
        (a["subsystem"], a["category"]): a["count"] for a in result["aggregates"]
    }
    assert categories[("waha_message_consumer", "inbox_retry_exhausted")] == 1


async def test_error_view_survives_missing_connector_schema(
    session_factory, clean_db
) -> None:
    from echo_v2.services.ops_error_view import OpsErrorView

    view = OpsErrorView(session_factory=session_factory)
    result = await view.list_errors()
    assert result["available"] is True
    # The Baileys source is unavailable but the rest of the view still loads.
    assert isinstance(result["errors"], list)


async def test_ai_costs_cache_metrics(session_factory, clean_db) -> None:
    """Cache metrics: telemetry coverage, hit rates, eligible-only savings,
    price-version gating, and elapsed-time buckets."""
    from echo_v2.services.reporting.pricing_service import PricingService

    pv = PricingService().version()
    child = await insert_user(session_factory, "+972500000777")
    logical_ref = f"guard_security:{child}:chat-cache-1"

    # G1: one chat-scoped partition with mixed telemetry — cache hits, a
    # reported cache-write, a fallback row, a missing-telemetry row.
    g1 = [
        # (offset, prompt, completion, cached, usage_details, cost, cost_source,
        #  status, duration_ms)
        (
            timedelta(hours=3),
            10000,
            500,
            9000,
            '{"cache_write_tokens": 200}',
            0.001,
            "measured_usage_priced",
            "success",
            100.0,
        ),
        (
            timedelta(hours=2),
            10000,
            500,
            8000,
            "{}",
            0.0012,
            "measured_usage_priced",
            "success",
            300.0,
        ),
        (
            timedelta(minutes=90),
            None,
            None,
            None,
            "{}",
            0.0100,
            "fallback_estimate",
            "error",
            50.0,
        ),
        (
            timedelta(minutes=80),
            2000,
            100,
            None,
            "{}",
            0.0003,
            "measured_usage_priced",
            "success",
            60.0,
        ),
        (
            timedelta(minutes=40),
            5000,
            500,
            4500,
            "{}",
            0.0006,
            "measured_usage_priced",
            "success",
            200.0,
        ),
        (
            timedelta(minutes=5),
            5000,
            500,
            4000,
            "{}",
            0.00055,
            "measured_usage_priced",
            "success",
            250.0,
        ),
        (
            timedelta(minutes=4),
            3000,
            500,
            2500,
            "{}",
            0.0004,
            "measured_usage_priced",
            "success",
            150.0,
        ),
        (
            timedelta(seconds=150),
            3000,
            500,
            2000,
            "{}",
            0.00045,
            "measured_usage_priced",
            "success",
            120.0,
        ),
    ]
    rows_sql = []
    params: dict = {}
    for i, (off, p, c, ca, details, cost, cs, st, dur) in enumerate(g1):
        rows_sql.append(
            "(gen_random_uuid(), 'openai', 'guard_security', 'gpt-5.6-luna',"
            f" 'tokens', :p{i}, :c{i}, :ca{i}, :t{i}, CAST(:d{i} AS jsonb),"
            f" :cost{i}, '{cs}', '{st}', :dur{i}, :at{i}, :child, :lr,"
            f" '{pv}')"
        )
        params.update(
            {
                f"p{i}": p,
                f"c{i}": c,
                f"ca{i}": ca,
                f"t{i}": (p or 0) + (c or 0) if p is not None else None,
                f"d{i}": details,
                f"cost{i}": cost,
                f"dur{i}": dur,
                f"at{i}": NOW - off,
            }
        )
    params["child"] = child
    params["lr"] = logical_ref

    # G2: media_video — one row with no cache telemetry, one partial-usage row.
    g2 = [
        (timedelta(hours=1), 500, 100, None, 0.00005),
        (timedelta(minutes=50), 300, None, 20, 0.00002),
    ]
    for i, (off, p, c, ca, cost) in enumerate(g2):
        rows_sql.append(
            "(gen_random_uuid(), 'google', 'media_video',"
            " 'gemini-3.5-flash-lite', 'tokens',"
            f" :g2p{i}, :g2c{i}, :g2ca{i}, :g2t{i}, '{{}}'::jsonb,"
            f" :g2cost{i}, 'measured_usage_priced', 'success', NULL, :g2at{i},"
            f" NULL, NULL, '{pv}')"
        )
        params.update(
            {
                f"g2p{i}": p,
                f"g2c{i}": c,
                f"g2ca{i}": ca,
                f"g2t{i}": (p or 0) + (c or 0) if p is not None else None,
                f"g2cost{i}": cost,
                f"g2at{i}": NOW - off,
            }
        )

    # G3: historical price_version → token metrics shown, cost comparison N/A.
    g3 = [
        (timedelta(hours=1), 1000, 100, 500, 0.0002),
        (timedelta(minutes=30), 2000, 200, 1500, 0.0004),
    ]
    for i, (off, p, c, ca, cost) in enumerate(g3):
        rows_sql.append(
            "(gen_random_uuid(), 'openai', 'wfm_analyzer', 'gpt-5.6-luna',"
            " 'tokens',"
            f" :g3p{i}, :g3c{i}, :g3ca{i}, :g3t{i}, '{{}}'::jsonb,"
            f" :g3cost{i}, 'measured_usage_priced', 'success', 10.0, :g3at{i},"
            f" NULL, NULL, '2020-01-01.legacy')"
        )
        params.update(
            {
                f"g3p{i}": p,
                f"g3c{i}": c,
                f"g3ca{i}": ca,
                f"g3t{i}": p + c,
                f"g3cost{i}": cost,
                f"g3at{i}": NOW - off,
            }
        )

    # G4: unknown cost → telemetry counts, eligible/savings excluded.
    rows_sql.append(
        "(gen_random_uuid(), 'openai', 'summary_rewriter', 'gpt-5.6-luna',"
        " 'tokens', 500, 50, 100, 550, '{}'::jsonb, NULL, 'unknown',"
        " 'success', NULL, :u1at, NULL, NULL, :pv2)"
    )
    params["u1at"] = NOW - timedelta(hours=1)
    params["pv2"] = pv

    # Outside the window and non-token usage must not appear.
    rows_sql.append(
        "(gen_random_uuid(), 'openai', 'guard_security', 'gpt-5.6-luna',"
        " 'tokens', 999999, 1, 999999, 1000000, '{}'::jsonb, 9.0,"
        " 'measured_usage_priced', 'success', 1.0, :oldat, NULL, NULL, :pv3)"
    )
    params["oldat"] = NOW - timedelta(hours=60)
    params["pv3"] = pv
    rows_sql.append(
        "(gen_random_uuid(), 'modal', 'media_audio', 'whisper-large-v3',"
        " 'audio_seconds', NULL, NULL, NULL, NULL,"
        " '{\"audio_duration_seconds\": 60}'::jsonb, 0.006,"
        " 'fallback_estimate', 'success', NULL, :at, NULL, NULL, NULL)"
    )
    params["at"] = NOW - timedelta(hours=1)

    await _exec(
        session_factory,
        """
        INSERT INTO ai_usage_events (invocation_id, provider, operation, model,
            usage_type, prompt_tokens, completion_tokens, cached_tokens,
            total_tokens, usage_details, estimated_cost_usd, cost_source,
            status, duration_ms, created_at, child_user_id, logical_ref,
            price_version)
        VALUES """
        + ",\n".join(rows_sql),
        params,
    )

    costs = (await _service(session_factory).snapshot(period="24h"))["sections"][
        "ai_costs"
    ]
    rows = {
        (r["operation"], r["provider"], r["model"], r["price_version"]): r
        for r in costs["cache_metrics"]
    }
    assert set(rows) == {
        ("guard_security", "openai", "gpt-5.6-luna", pv),
        ("media_video", "google", "gemini-3.5-flash-lite", pv),
        ("wfm_analyzer", "openai", "gpt-5.6-luna", "2020-01-01.legacy"),
        ("summary_rewriter", "openai", "gpt-5.6-luna", pv),
    }

    sec = rows[("guard_security", "openai", "gpt-5.6-luna", pv)]
    assert sec["calls"] == 8
    assert sec["successful_calls"] == 7
    assert sec["failed_calls"] == 1
    assert sec["prompt_tokens"] == 38000
    assert sec["completion_tokens"] == 3100
    assert sec["cached_tokens"] == 30000
    assert sec["cache_write_tokens"] == 200
    assert sec["uncached_input_tokens"] == 7800
    # 6 of 8 calls reported cache telemetry (fallback + missing-telemetry
    # rows excluded); all 6 reported reads → request hit rate 1.0.
    assert sec["telemetry_calls"] == 6
    assert sec["telemetry_coverage"] == pytest.approx(0.75)
    assert sec["cache_hit_calls"] == 6
    # Token hit rate uses only calls that reported cache reads:
    # 30000 / (10000+10000+5000+5000+3000+3000) = 30000/36000.
    assert sec["token_cache_hit_rate"] == pytest.approx(0.833333)
    assert sec["request_cache_hit_rate"] == pytest.approx(1.0)
    # Eligible = telemetry + measured_usage_priced → the 6 priced rows.
    assert sec["eligible_calls"] == 6
    # no-cache: (36000*0.10 + 3000*0.50)/1e6 = 0.0051
    assert sec["cost_without_caching_usd"] == pytest.approx(0.0051)
    # actual: 0.001+0.0012+0.0006+0.00055+0.0004+0.00045 = 0.0042
    # (fallback 0.01 and missing-telemetry 0.0003 excluded from both sides)
    assert sec["actual_cost_usd"] == pytest.approx(0.0042)
    assert sec["cache_savings_usd"] == pytest.approx(0.0009)
    assert sec["cache_savings_pct"] == pytest.approx(17.6471)
    assert sec["latency_avg_ms"] == pytest.approx(153.75)
    assert sec["latency_p50_ms"] is not None

    vid = rows[("media_video", "google", "gemini-3.5-flash-lite", pv)]
    assert vid["calls"] == 2
    assert vid["cached_tokens"] == 20
    assert vid["uncached_input_tokens"] == 780
    # Only the partial-usage row reported cache telemetry.
    assert vid["telemetry_calls"] == 1
    assert vid["telemetry_coverage"] == pytest.approx(0.5)
    assert vid["request_cache_hit_rate"] == pytest.approx(1.0)
    # Token hit rate over read-telemetry rows only: 20/300.
    assert vid["token_cache_hit_rate"] == pytest.approx(0.066667)
    # Eligible = the one telemetry row: no-cache (300*0.10)/1e6 = 0.00003.
    assert vid["cost_without_caching_usd"] == pytest.approx(0.00003)
    assert vid["actual_cost_usd"] == pytest.approx(0.00002)
    assert vid["cache_savings_usd"] == pytest.approx(0.00001)

    wfm = rows[("wfm_analyzer", "openai", "gpt-5.6-luna", "2020-01-01.legacy")]
    assert wfm["calls"] == 2
    assert wfm["token_cache_hit_rate"] == pytest.approx(0.666667)
    assert wfm["request_cache_hit_rate"] == pytest.approx(1.0)
    # Historical price version → measured actual shown, comparison N/A.
    assert wfm["actual_cost_usd"] == pytest.approx(0.0006)
    assert wfm["cost_without_caching_usd"] is None
    assert wfm["cache_savings_usd"] is None
    assert wfm["cache_savings_pct"] is None

    rewrite = rows[("summary_rewriter", "openai", "gpt-5.6-luna", pv)]
    assert rewrite["calls"] == 1
    assert rewrite["telemetry_calls"] == 1
    assert rewrite["token_cache_hit_rate"] == pytest.approx(0.2)
    # Unknown-cost event: telemetry counts, eligible set is empty → N/A costs.
    assert rewrite["eligible_calls"] == 0
    assert rewrite["actual_cost_usd"] is None
    assert rewrite["cost_without_caching_usd"] is None
    assert rewrite["cache_savings_usd"] is None

    # Elapsed-time buckets: only G1's chat-scoped partition participates.
    buckets = {b["elapsed_bucket"]: b for b in costs["cache_elapsed_buckets"]}
    assert set(buckets) == {"over_60m", "30m_60m", "5m_15m", "1m_5m"}

    over = buckets["over_60m"]
    assert over["calls"] == 1 and over["telemetry_calls"] == 1
    assert over["token_cache_hit_rate"] == pytest.approx(0.8)
    # (10000*0.10 + 500*0.50)/1e6 = 0.00125 vs actual 0.0012
    assert over["cost_without_caching_usd"] == pytest.approx(0.00125)
    assert over["actual_cost_usd"] == pytest.approx(0.0012)
    assert over["cache_savings_usd"] == pytest.approx(0.00005)
    assert over["cache_savings_pct"] == pytest.approx(4.0)

    mid = buckets["30m_60m"]
    assert mid["calls"] == 3 and mid["telemetry_calls"] == 2
    assert mid["telemetry_coverage"] == pytest.approx(2 / 3)
    assert mid["token_cache_hit_rate"] == pytest.approx(0.85)
    assert mid["request_cache_hit_rate"] == pytest.approx(1.0)
    # Eligible: c5+c6 → (10000*0.10 + 1000*0.50)/1e6 = 0.0015 vs 0.00115
    assert mid["cost_without_caching_usd"] == pytest.approx(0.0015)
    assert mid["actual_cost_usd"] == pytest.approx(0.00115)
    assert mid["cache_savings_usd"] == pytest.approx(0.00035)
    assert mid["cache_savings_pct"] == pytest.approx(23.3333)

    miss = buckets["5m_15m"]
    assert miss["calls"] == 1 and miss["telemetry_calls"] == 0
    assert miss["request_cache_hit_rate"] is None
    assert miss["token_cache_hit_rate"] is None
    assert miss["telemetry_coverage"] == pytest.approx(0.0)
    assert miss["cost_without_caching_usd"] is None
    assert miss["actual_cost_usd"] is None

    recent = buckets["1m_5m"]
    assert recent["calls"] == 2 and recent["telemetry_calls"] == 2
    assert recent["token_cache_hit_rate"] == pytest.approx(0.75)
    # (6000*0.10 + 1000*0.50)/1e6 = 0.0011 vs 0.00085
    assert recent["cost_without_caching_usd"] == pytest.approx(0.0011)
    assert recent["actual_cost_usd"] == pytest.approx(0.00085)
    assert recent["cache_savings_usd"] == pytest.approx(0.00025)
    assert recent["cache_savings_pct"] == pytest.approx(22.7273)


async def test_ai_costs_elapsed_component_granularity(
    session_factory, clean_db
) -> None:
    """Elapsed buckets keep component/model/price-version granularity and
    group judge calls by cache_group (chat scope), not assessment ref."""
    from echo_v2.services.reporting.pricing_service import PricingService

    pv = PricingService().version()
    child_a = await insert_user(session_factory, "+972500000881")
    child_b = await insert_user(session_factory, "+972500000882")

    rows_sql: list[str] = []
    params: dict = {}

    def add(
        i: int,
        *,
        offset: timedelta,
        operation: str,
        model: str,
        prompt: int | None,
        completion: int | None,
        cached: int | None,
        cost: float | None,
        cost_source: str = "measured_usage_priced",
        status: str = "success",
        duration: float | None = 100.0,
        child: str | None = None,
        logical_ref: str | None = None,
        cache_group: str | None = None,
        price_version: str | None = None,
        provider: str = "openai",
    ) -> None:
        rows_sql.append(
            "(gen_random_uuid(),"
            f" :prov{i}, :op{i}, :model{i}, 'tokens',"
            f" :p{i}, :c{i}, :ca{i}, :t{i}, '{{}}'::jsonb, :cost{i},"
            f" '{cost_source}', '{status}', :dur{i}, :at{i},"
            f" :child{i}, :lr{i}, :cg{i}, :pv{i})"
        )
        params.update(
            {
                f"prov{i}": provider,
                f"op{i}": operation,
                f"model{i}": model,
                f"p{i}": prompt,
                f"c{i}": completion,
                f"ca{i}": cached,
                f"t{i}": (prompt or 0) + (completion or 0)
                if prompt is not None
                else None,
                f"cost{i}": cost,
                f"dur{i}": duration,
                f"at{i}": NOW - offset,
                f"child{i}": child,
                f"lr{i}": logical_ref,
                f"cg{i}": cache_group,
                f"pv{i}": price_version if price_version is not None else pv,
            }
        )

    i = 0
    # Security judge partition: same chat via cache_group, different
    # assessment-level logical_refs — must bucket together.
    add(
        i,
        offset=timedelta(minutes=50),
        operation="guard_security_judge",
        model="gpt-5.6-luna",
        prompt=1000,
        completion=100,
        cached=800,
        cost=0.0002,
        child=child_a,
        logical_ref="security:asm-1",
        cache_group="guard_security_judge:child-a:chat-x",
    )
    i += 1
    add(
        i,
        offset=timedelta(minutes=40),
        operation="guard_security_judge",
        model="gpt-5.6-luna",
        prompt=1000,
        completion=100,
        cached=600,
        cost=0.00025,
        child=child_a,
        logical_ref="security:asm-2",
        cache_group="guard_security_judge:child-a:chat-x",
    )
    i += 1
    add(
        i,
        offset=timedelta(minutes=35),
        operation="guard_security_judge",
        model="gpt-5.6-luna",
        prompt=2000,
        completion=200,
        cached=1000,
        cost=0.0005,
        child=child_a,
        logical_ref="security:asm-3",
        cache_group="guard_security_judge:child-a:chat-x",
        price_version="2020-01-01.legacy",
    )
    i += 1
    # Exposure judge, same child+chat: separate component partition.
    add(
        i,
        offset=timedelta(minutes=50),
        operation="guard_exposure_judge",
        model="gpt-5.6-luna",
        prompt=1000,
        completion=100,
        cached=700,
        cost=0.0002,
        child=child_a,
        logical_ref="exposure:asm-1",
        cache_group="guard_exposure_judge:child-a:chat-x",
    )
    i += 1
    add(
        i,
        offset=timedelta(minutes=45),
        operation="guard_exposure_judge",
        model="gpt-5.6-luna",
        prompt=1000,
        completion=100,
        cached=800,
        cost=0.0002,
        child=child_a,
        logical_ref="exposure:asm-2",
        cache_group="guard_exposure_judge:child-a:chat-x",
    )
    i += 1
    # Analyzer partition (cache_group NULL → logical_ref fallback),
    # including a reported cache miss (cached=0) and missing telemetry.
    add(
        i,
        offset=timedelta(minutes=50),
        operation="guard_security",
        model="gpt-5.6-luna",
        prompt=5000,
        completion=500,
        cached=4500,
        cost=0.001,
        child=child_a,
        logical_ref="gs:a:x",
    )
    i += 1
    add(
        i,
        offset=timedelta(minutes=40),
        operation="guard_security",
        model="gpt-5.6-luna",
        prompt=5000,
        completion=500,
        cached=0,
        cost=0.0011,
        child=child_a,
        logical_ref="gs:a:x",
    )
    i += 1
    add(
        i,
        offset=timedelta(minutes=39),
        operation="guard_security",
        model="gpt-5.6-luna",
        prompt=1000,
        completion=100,
        cached=None,
        cost=0.0002,
        child=child_a,
        logical_ref="gs:a:x",
    )
    i += 1
    # Same operation + logical_ref but a different model → separate rows.
    add(
        i,
        offset=timedelta(minutes=30),
        operation="guard_security",
        model="gpt-6-luna",
        prompt=5000,
        completion=500,
        cached=4000,
        cost=0.0012,
        child=child_a,
        logical_ref="gs:a:x",
    )
    i += 1
    add(
        i,
        offset=timedelta(minutes=20),
        operation="guard_security",
        model="gpt-6-luna",
        prompt=5000,
        completion=500,
        cached=3000,
        cost=0.0013,
        child=child_a,
        logical_ref="gs:a:x",
    )
    i += 1
    # Different chat (same child) and different child → first calls only,
    # so they must NOT appear in any elapsed bucket.
    add(
        i,
        offset=timedelta(minutes=40),
        operation="guard_security_judge",
        model="gpt-5.6-luna",
        prompt=1000,
        completion=100,
        cached=500,
        cost=0.0002,
        child=child_a,
        logical_ref="security:asm-9",
        cache_group="guard_security_judge:child-a:chat-y",
    )
    i += 1
    add(
        i,
        offset=timedelta(minutes=40),
        operation="guard_security_judge",
        model="gpt-5.6-luna",
        prompt=1000,
        completion=100,
        cached=500,
        cost=0.0002,
        child=child_b,
        logical_ref="security:asm-9",
        cache_group="guard_security_judge:child-b:chat-x",
    )
    i += 1

    await _exec(
        session_factory,
        """
        INSERT INTO ai_usage_events (invocation_id, provider, operation, model,
            usage_type, prompt_tokens, completion_tokens, cached_tokens,
            total_tokens, usage_details, estimated_cost_usd, cost_source,
            status, duration_ms, created_at, child_user_id, logical_ref,
            cache_group, price_version)
        VALUES """
        + ",\n".join(rows_sql),
        params,
    )

    costs = (await _service(session_factory).snapshot(period="24h"))["sections"][
        "ai_costs"
    ]
    comps = {
        (c["elapsed_bucket"], c["operation"], c["model"], c["price_version"]): c
        for c in costs["cache_elapsed_components"]
    }
    assert set(comps) == {
        ("5m_15m", "guard_security_judge", "gpt-5.6-luna", pv),
        ("5m_15m", "guard_security_judge", "gpt-5.6-luna", "2020-01-01.legacy"),
        ("5m_15m", "guard_exposure_judge", "gpt-5.6-luna", pv),
        ("5m_15m", "guard_security", "gpt-5.6-luna", pv),
        ("5m_15m", "guard_security", "gpt-6-luna", pv),
        ("1m_5m", "guard_security", "gpt-5.6-luna", pv),
    }

    # Judge rows bucketed by elapsed time despite distinct assessment refs.
    j2 = comps[("5m_15m", "guard_security_judge", "gpt-5.6-luna", pv)]
    assert j2["calls"] == 1
    assert j2["token_cache_hit_rate"] == pytest.approx(0.6)
    assert j2["request_cache_hit_rate"] == pytest.approx(1.0)
    assert j2["telemetry_coverage"] == pytest.approx(1.0)
    assert j2["latency_avg_ms"] == pytest.approx(100.0)
    # (1000*0.10 + 100*0.50)/1e6 = 0.00015 vs actual 0.00025
    assert j2["cost_without_caching_usd"] == pytest.approx(0.00015)
    assert j2["actual_cost_usd"] == pytest.approx(0.00025)
    assert j2["cache_savings_usd"] == pytest.approx(-0.0001)

    # Historical price_version: token metrics shown, cost comparison N/A.
    j3 = comps[("5m_15m", "guard_security_judge", "gpt-5.6-luna", "2020-01-01.legacy")]
    assert j3["calls"] == 1
    assert j3["token_cache_hit_rate"] == pytest.approx(0.5)
    assert j3["actual_cost_usd"] == pytest.approx(0.0005)
    assert j3["cost_without_caching_usd"] is None
    assert j3["cache_savings_usd"] is None

    # Reported cache miss (cached=0) counts as telemetry but not a hit.
    s2 = comps[("5m_15m", "guard_security", "gpt-5.6-luna", pv)]
    assert s2["calls"] == 1
    assert s2["telemetry_calls"] == 1
    assert s2["cache_hit_calls"] == 0
    assert s2["token_cache_hit_rate"] == pytest.approx(0.0)
    assert s2["request_cache_hit_rate"] == pytest.approx(0.0)

    # Missing telemetry (cached NULL) → N/A rates, excluded from coverage.
    s3 = comps[("1m_5m", "guard_security", "gpt-5.6-luna", pv)]
    assert s3["calls"] == 1
    assert s3["telemetry_calls"] == 0
    assert s3["telemetry_coverage"] == pytest.approx(0.0)
    assert s3["token_cache_hit_rate"] is None
    assert s3["request_cache_hit_rate"] is None
    assert s3["cost_without_caching_usd"] is None

    # Different model, same component+chat → separate component row.
    m2 = comps[("5m_15m", "guard_security", "gpt-6-luna", pv)]
    assert m2["calls"] == 1
    assert m2["token_cache_hit_rate"] == pytest.approx(0.6)

    # Exposure judge attributed to its own component.
    e2 = comps[("5m_15m", "guard_exposure_judge", "gpt-5.6-luna", pv)]
    assert e2["calls"] == 1
    assert e2["token_cache_hit_rate"] == pytest.approx(0.8)

    # Overview: token-weighted aggregation across components — hit rates
    # must be summed-token ratios, not averages of per-component rates.
    overview = {b["elapsed_bucket"]: b for b in costs["cache_elapsed_buckets"]}
    assert set(overview) == {"5m_15m", "1m_5m"}
    mid = overview["5m_15m"]
    assert mid["calls"] == 5
    assert mid["telemetry_calls"] == 5
    assert mid["cache_hit_calls"] == 4
    assert mid["request_cache_hit_rate"] == pytest.approx(0.8)
    # (600+1000+0+3000+800) / (1000+2000+5000+5000+1000) = 5400/14000
    assert mid["token_cache_hit_rate"] == pytest.approx(5400 / 14000)
    # Cost side covers only current-price-version eligible rows:
    # j2 + s2 + m2 + e2 (j3 legacy excluded).
    # no-cache: 0.00015 + 0.00075 + 0.00075 + 0.00015 = 0.0018
    assert mid["cost_without_caching_usd"] == pytest.approx(0.0018)
    assert mid["actual_cost_usd"] == pytest.approx(0.00285)
    assert mid["cache_savings_usd"] == pytest.approx(-0.00105)
    assert mid["cache_savings_pct"] == pytest.approx(-58.3333)

    recent = overview["1m_5m"]
    assert recent["calls"] == 1
    assert recent["telemetry_coverage"] == pytest.approx(0.0)
    assert recent["token_cache_hit_rate"] is None
    assert recent["cost_without_caching_usd"] is None


# --- Cognitive Analyzer per-stage accounting --------------------------------


async def _insert_cognitive_ledger(session_factory, child: str) -> None:
    """A representative cognitive ledger:

    - Batch A (today, 3h ago, alert): three successful stage calls plus a
      FAILED likelihood call (unknown tokens → fallback-priced, still
      billable), and its non-billable batch marker (no token columns, no
      cost — the totals live in usage_details).
    - Batch B (today, 2h ago, requires_review — semantic uncertainty,
      never a failure): two stage calls and its marker (same logical_ref
      as batch A → one approximate retry).
    - Batch C (today, 5h ago): a LEGACY-ERA marker row that still carries
      its recorded cost and tokens (pre-change rows keep their costs).
    - One guard_security row and one media row (outside the Guard scope),
    - One wfm row from LAST month (outside the month-to-date window).
    """
    stage_details = json.dumps(
        {
            "stage": "discovery",
            "schema_name": "situation_discovery",
            "parent_invocation_id": "11111111-1111-1111-1111-111111111111",
            "execution_mode": "production",
            "channel": "private",
            "ledger_role": "provider_call",
            "token_telemetry": "reported",
        }
    )
    mapping_details = json.dumps(
        {
            "stage": "latest_mapping",
            "schema_name": "message_mapping",
            "parent_invocation_id": "11111111-1111-1111-1111-111111111111",
            "execution_mode": "production",
            "channel": "private",
            "ledger_role": "provider_call",
            "token_telemetry": "reported",
        }
    )
    severity_details = json.dumps(
        {
            "stage": "severity",
            "schema_name": "severity_focal_harm_assessment",
            "parent_invocation_id": "11111111-1111-1111-1111-111111111111",
            "execution_mode": "production",
            "channel": "private",
            "ledger_role": "provider_call",
            "token_telemetry": "reported",
        }
    )
    likelihood_details = json.dumps(
        {
            "stage": "likelihood",
            "schema_name": "likelihood_focal_harm_assessment",
            "parent_invocation_id": "11111111-1111-1111-1111-111111111111",
            "execution_mode": "production",
            "channel": "private",
            "ledger_role": "provider_call",
            "token_telemetry": "missing",
        }
    )
    marker_a_details = json.dumps(
        {
            "cognitive_status": "ready",
            "cognitive_policy_decision": "alert",
            "cognitive_failure_code": None,
            "cognitive_calls_by_stage": {
                "situation_discovery": 1,
                "message_mapping": 1,
                "severity_focal_harm_assessment": 1,
                "likelihood_focal_harm_assessment": 1,
            },
            "cognitive_call_count": 4,
            "cognitive_input_tokens": 4500,
            "cognitive_output_tokens": 750,
            "ledger_role": "batch_marker",
        }
    )
    marker_b_details = json.dumps(
        {
            "cognitive_status": "requires_review",
            "cognitive_policy_decision": "review",
            "cognitive_calls_by_stage": {
                "situation_discovery": 1,
                "message_mapping": 1,
            },
            "cognitive_call_count": 2,
            "ledger_role": "batch_marker",
        }
    )
    await _exec(
        session_factory,
        """
        INSERT INTO ai_usage_events (invocation_id, provider, operation,
            model, usage_type, prompt_tokens, completion_tokens,
            cached_tokens, total_tokens, usage_details, estimated_cost_usd,
            cost_source, status, error_type, duration_ms, created_at,
            child_user_id, logical_ref, price_version)
        VALUES
            (gen_random_uuid(), 'openai', 'guard_cognitive_stage',
             'gpt-6-luna', 'tokens', 1000, 200, NULL, 1200,
             CAST(:d_stage AS jsonb), 0.001, 'measured_usage_priced',
             'success', NULL, 900.0, :at3h, :child, :lr_stage, 'pv-test'),
            (gen_random_uuid(), 'openai', 'guard_cognitive_stage',
             'gpt-6-luna', 'tokens', 2000, 300, NULL, 2300,
             CAST(:d_map AS jsonb), 0.002, 'measured_usage_priced',
             'success', NULL, 1100.0, :at3h, :child, :lr_stage, 'pv-test'),
            (gen_random_uuid(), 'openai', 'guard_cognitive_stage',
             'gpt-6-luna', 'tokens', 1500, 250, NULL, 1750,
             CAST(:d_sev AS jsonb), 0.0015, 'measured_usage_priced',
             'success', NULL, 1000.0, :at3h, :child, :lr_stage, 'pv-test'),
            (gen_random_uuid(), 'openai', 'guard_cognitive_stage',
             'gpt-6-luna', 'tokens', NULL, NULL, NULL, NULL,
             CAST(:d_lik AS jsonb), 0.0003, 'fallback_estimate',
             'error', 'ProviderError', 500.0, :at3h, :child, :lr_stage,
             'pv-test'),
            (gen_random_uuid(), 'openai', 'guard_cognitive',
             'gpt-6-luna', 'tokens', NULL, NULL, NULL, NULL,
             CAST(:d_mark_a AS jsonb), NULL, 'unknown',
             'success', NULL, 4000.0, :at3h, :child, :lr_batch, 'pv-test'),
            (gen_random_uuid(), 'openai', 'guard_cognitive_stage',
             'gpt-6-luna', 'tokens', 900, 150, NULL, 1050,
             CAST(:d_stage AS jsonb), 0.0009, 'measured_usage_priced',
             'success', NULL, 800.0, :at2h, :child, :lr_stage, 'pv-test'),
            (gen_random_uuid(), 'openai', 'guard_cognitive_stage',
             'gpt-6-luna', 'tokens', 1800, 250, NULL, 2050,
             CAST(:d_map AS jsonb), 0.0018, 'measured_usage_priced',
             'success', NULL, 950.0, :at2h, :child, :lr_stage, 'pv-test'),
            (gen_random_uuid(), 'openai', 'guard_cognitive',
             'gpt-6-luna', 'tokens', NULL, NULL, NULL, NULL,
             CAST(:d_mark_b AS jsonb), NULL, 'unknown',
             'success', NULL, 3000.0, :at2h, :child, :lr_batch, 'pv-test'),
            (gen_random_uuid(), 'openai', 'guard_cognitive',
             'gpt-6-luna', 'tokens', 5000, 800, NULL, 5800,
             '{}'::jsonb, 0.05, 'measured_usage_priced',
             'success', NULL, 5200.0, :at5h, :child, :lr_batch, 'pv-test'),
            (gen_random_uuid(), 'openai', 'guard_security',
             'gpt-5.6-luna', 'tokens', 1000, 200, NULL, 1200,
             '{}'::jsonb, 0.01, 'measured_usage_priced',
             'success', NULL, 850.0, :at3h, :child, :lr_sec, 'pv-test'),
            (gen_random_uuid(), 'google', 'media_video',
             'gemini-3.5-flash-lite', 'tokens', 500, 100, NULL, 600,
             '{}'::jsonb, 0.02, 'measured_usage_priced',
             'success', NULL, 2500.0, :at3h, :child, :lr_media, 'pv-test'),
            (gen_random_uuid(), 'openai', 'wfm_analyzer',
             'gpt-5.6-luna', 'tokens', 300, 50, NULL, 350,
             '{}'::jsonb, 0.5, 'measured_usage_priced',
             'success', NULL, 600.0, :at_last_month, :child, :lr_wfm,
             'pv-test')
        """,
        {
            "d_stage": stage_details,
            "d_map": mapping_details,
            "d_sev": severity_details,
            "d_lik": likelihood_details,
            "d_mark_a": marker_a_details,
            "d_mark_b": marker_b_details,
            "at3h": NOW - timedelta(hours=3),
            "at2h": NOW - timedelta(hours=2),
            "at5h": NOW - timedelta(hours=5),
            "at_last_month": NOW - timedelta(days=40),
            "child": child,
            "lr_stage": f"guard_cognitive_stage:{child}:chat-1",
            "lr_batch": f"guard_cognitive:{child}:chat-1",
            "lr_sec": f"guard_security:{child}:chat-1",
            "lr_media": f"media_video:{child}:chat-1",
            "lr_wfm": f"wfm_analyzer:{child}:chat-1",
        },
    )


async def test_ai_costs_cognitive_breakdown(session_factory, clean_db) -> None:
    child = await insert_user(session_factory, "+972500000888")
    await _insert_cognitive_ledger(session_factory, child)
    costs = (await _service(session_factory).snapshot(period="24h"))["sections"][
        "ai_costs"
    ]
    cb = costs["cognitive_breakdown"]

    # Per-stage aggregation over the ACTUAL model calls (rows, not
    # distinct stages — severity/likelihood ran once each here).
    def stage_rows(stage: str) -> list[dict]:
        return [r for r in cb["per_stage"] if r["stage"] == stage]

    discovery = stage_rows("discovery")
    assert len(discovery) == 1 and discovery[0]["calls"] == 2
    assert discovery[0]["input_tokens"] == 1900  # 1000 + 900
    assert discovery[0]["output_tokens"] == 350
    assert float(discovery[0]["cost_usd"]) == pytest.approx(0.0019)
    assert discovery[0]["errors"] == 0
    likelihood = stage_rows("likelihood")
    assert len(likelihood) == 1 and likelihood[0]["calls"] == 1
    assert likelihood[0]["errors"] == 1
    assert likelihood[0]["unknown_token_calls"] == 1
    # Billable failed call: estimated (fallback) cost, not zero/unknown.
    assert float(likelihood[0]["cost_usd"]) == pytest.approx(0.0003)
    # The stage table completes every canonical stage with true zeros
    # (the analyzer ran in-window) — never an invented stage.
    assert {r["stage"] for r in cb["per_stage"]} == {
        "discovery",
        "latest_mapping",
        "severity",
        "likelihood",
    } | (
        {
            "previous_mapping",
            "identity",
            "reality",
            "mode",
            "harm_identification",
            "parent_draft",
        }
    )
    # Cached tokens: unknown (NULL), never zero.
    assert all(
        r["cached_tokens"] is None for r in cb["per_stage"] if (r["calls"] or 0) > 0
    )

    # Batch-level metrics come from the marker rows only. Retries are NOT
    # approximated from chat references — normal subsequent-message
    # batches in the same chat are not retries, and no stable batch
    # identity is persisted (multiple same-chat markers here are all
    # legitimate batches).
    batches = cb["batches"]
    assert batches["batches"] == 3
    assert batches["failed_batches"] == 0
    assert batches["requires_review_batches"] == 1
    assert "retried_batches_approx" not in batches
    assert cb["model_calls"] == 6
    assert cb["calls_per_batch"] == 2.0

    # Daily trend over the stage calls (the operation filter interpolates
    # — a missing f-prefix here silently matched nothing).
    assert len(cb["daily"]) == 1
    assert cb["daily"][0]["calls"] == 6
    assert float(cb["daily"][0]["cost_usd"]) == pytest.approx(
        0.001 + 0.002 + 0.0015 + 0.0003 + 0.0009 + 0.0018
    )

    # Policy outcomes from the markers; the legacy-era marker (no
    # cognitive_status) is a batch but not an outcome row.
    outcomes = {(r["status"], r["policy_decision"]): r["count"] for r in cb["outcomes"]}
    assert outcomes == {("ready", "alert"): 1, ("requires_review", "review"): 1}

    by_channel = {r["channel"]: r for r in cb["by_channel"]}
    assert by_channel["private"]["calls"] == 6

    # No double counting: the two new-era markers carry no cost and no
    # token columns — the window's cognitive cost is the stage costs
    # plus the LEGACY marker's recorded cost (historical rows keep it).
    stage_cost = sum(
        float(r["cost_usd"] or 0)
        for r in cb["per_stage"]
        if r.get("cost_usd") is not None
    )
    assert stage_cost == pytest.approx(
        0.001 + 0.002 + 0.0015 + 0.0009 + 0.0018 + 0.0003
    )


async def test_ai_costs_calendar_windows(session_factory, clean_db) -> None:
    child = await insert_user(session_factory, "+972500000889")
    await _insert_cognitive_ledger(session_factory, child)
    costs = (await _service(session_factory).snapshot(period="24h"))["sections"][
        "ai_costs"
    ]
    calendar = costs["calendar"]

    # Today (UTC calendar day): everything inserted minus last month's row.
    # Non-billable batch markers are NOT model calls; the legacy-era
    # marker (no ledger_role) is a historical priced row and stays.
    today = calendar["today"]
    assert today["guard_batches"] == 3
    assert today["model_calls"] == 9  # 6 stage + legacy marker + security + media
    assert today["guard_model_calls"] == 8  # media excluded from Guard scope
    assert today["active_guard_children"] == 1
    # Guard cost today = stage costs + legacy marker + security; media
    # excluded (Guard scope), last-month WFM excluded (window).
    assert today["guard_cost_usd"] == pytest.approx(
        0.001 + 0.002 + 0.0015 + 0.0003 + 0.0009 + 0.0018 + 0.05 + 0.01
    )
    assert today["total_cost_usd"] == pytest.approx(today["guard_cost_usd"] + 0.02)
    assert today["guard_cost_per_batch_usd"] == pytest.approx(
        today["guard_cost_usd"] / 3
    )
    assert today["guard_cost_per_active_child_usd"] == pytest.approx(
        today["guard_cost_usd"]
    )

    # Month to date excludes the 40-day-old WFM row (last month).
    mtd = calendar["month_to_date"]
    assert mtd["guard_cost_usd"] == pytest.approx(today["guard_cost_usd"])
    assert mtd["guard_batches"] == 3
    # The all-time window DOES include last month's WFM cost.
    all_costs = (await _service(session_factory).snapshot(period="all"))["sections"][
        "ai_costs"
    ]
    assert all_costs["calendar"]["month_to_date"]["guard_cost_usd"] == pytest.approx(
        mtd["guard_cost_usd"]
    )
    assert all_costs["overview"]["total_cost_usd"] > today["total_cost_usd"]


async def test_cognitive_breakdown_empty_window_fabricates_nothing(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972500000890")
    # A single guard_security row — no cognitive rows at all.
    await _exec(
        session_factory,
        """
        INSERT INTO ai_usage_events (invocation_id, provider, operation,
            model, usage_type, prompt_tokens, completion_tokens, total_tokens,
            usage_details, estimated_cost_usd, cost_source, status,
            duration_ms, created_at, child_user_id)
        VALUES (gen_random_uuid(), 'openai', 'guard_security',
            'gpt-5.6-luna', 'tokens', 100, 20, 120, '{}'::jsonb, 0.001,
            'measured_usage_priced', 'success', 100.0,
            :at, :child)
        """,
        {"at": NOW - timedelta(hours=1), "child": child},
    )
    costs = (await _service(session_factory).snapshot(period="24h"))["sections"][
        "ai_costs"
    ]
    cb = costs["cognitive_breakdown"]
    # The analyzer did not run in the window: no fabricated zero stage
    # rows, counters are true zeros, ratios are N/A (never zero).
    assert cb["per_stage"] == []
    assert cb["model_calls"] == 0
    assert cb["calls_per_batch"] is None
    assert cb["batches"]["batches"] == 0
    assert cb["outcomes"] == []


async def test_monthly_projection_eligible_with_non_billable_markers(
    session_factory, clean_db
) -> None:
    """Non-billable cognitive batch markers are not provider calls: they
    must not break priced coverage (monthly projection eligibility), must
    not count as unknown-cost calls or model calls, and must not pollute
    provider latency metrics. Multiple same-chat markers are legitimate
    subsequent-message batches — never a retry signal. Historical priced
    rows keep their aggregate treatment."""
    child = await insert_user(session_factory, "+972500000891")
    marker_details = json.dumps(
        {
            "cognitive_status": "ready",
            "cognitive_policy_decision": "no_alert",
            "cognitive_call_count": 9,
            "ledger_role": "batch_marker",
        }
    )
    rows_sql = []
    params: dict = {"child": child}
    # Three active days of priced provider calls (guard_security), plus
    # two same-chat non-billable markers per day (legitimate batches) —
    # timestamps use the fixed test clock, not SQL now().
    for day in (3, 4, 5):
        rows_sql.append(
            "(gen_random_uuid(), 'openai', 'guard_security', 'gpt-5.6-luna',"
            " 'tokens', 1000, 200, NULL, 1200, '{}'::jsonb, 0.001,"
            " 'measured_usage_priced', 'success', 1200.0, "
            f":at{day}, :child, :lr_sec, 'pv-test')"
        )
        for seq in range(2):
            rows_sql.append(
                "(gen_random_uuid(), 'openai', 'guard_cognitive', 'gpt-6-luna',"
                " 'tokens', NULL, NULL, NULL, NULL,"
                f" CAST(:marker_d{day}_{seq} AS jsonb), NULL, 'unknown',"
                f" 'success', {9500 + seq * 100}.0,"
                f" :at{day}, :child, :lr_batch, 'pv-test')"
            )
            params[f"marker_d{day}_{seq}"] = marker_details
        params[f"at{day}"] = NOW - timedelta(days=day)
    params["lr_sec"] = f"guard_security:{child}:chat-1"
    params["lr_batch"] = f"guard_cognitive:{child}:chat-1"
    await _exec(
        session_factory,
        """
        INSERT INTO ai_usage_events (invocation_id, provider, operation,
            model, usage_type, prompt_tokens, completion_tokens,
            cached_tokens, total_tokens, usage_details, estimated_cost_usd,
            cost_source, status, duration_ms, created_at, child_user_id,
            logical_ref, price_version)
        VALUES """
        + ",\n".join(rows_sql),
        params,
    )
    costs = (await _service(session_factory).snapshot(period="7d"))["sections"][
        "ai_costs"
    ]
    overview = costs["overview"]
    cb = costs["cognitive_breakdown"]

    # Six same-chat markers are six legitimate batches — no retry metric.
    assert cb["batches"]["batches"] == 6
    assert "retried_batches_approx" not in cb["batches"]

    # Markers are not provider calls: not in the call count, not
    # unknown-cost calls, not latency samples (all ≤ 1200 ms here).
    assert overview["calls"] == 3
    assert overview["unknown_cost_calls"] == 0
    assert overview["priced_calls"] == 3
    assert overview["latency_p95_ms"] is not None
    assert float(overview["latency_p95_ms"]) <= 1200.0

    # Priced coverage holds with non-billable markers present — the
    # monthly projection stays ELIGIBLE (>= 3 active days).
    assert costs["monthly_run_rate_usd"] is not None
    assert costs["monthly_run_rate_observed_days"] == 3
    assert costs["monthly_run_rate_usd"] == round(0.003 / 7 * 30, 6)
    # The calendar model-call counts exclude the markers.
    assert costs["calendar"]["today"]["model_calls"] == 0  # all rows are 3+ days old


async def test_guard_monthly_per_child_projection_uses_matched_child_days(
    session_factory, clean_db
) -> None:
    guardian = await insert_user(session_factory, "+972500000892")
    old = await insert_user(session_factory, "+972500000893")
    new = await insert_user(session_factory, "+972500000894")
    for child, age in ((old, 10), (new, 2)):
        await insert_connection(session_factory, child, "waha", "connected")
        started = NOW - timedelta(days=age)
        await _exec(
            session_factory,
            """
            UPDATE whatsapp_connections SET created_at = :started
             WHERE user_id = :child
            """,
            {"child": child, "started": started},
        )
        await _exec(
            session_factory,
            """
            INSERT INTO guardian_child_links (
                guardian_user_id, child_user_id, status,
                guardian_authorized_at, safety_enabled_at, created_at
            ) VALUES (:guardian, :child, 'active', :started, :started, :started)
            """,
            {"guardian": guardian, "child": child, "started": started},
        )
    # Three active days, a quiet new child contributing only two days,
    # and one known-cost row per operation missing from the old scope.
    for user, operation, day, cost, details in (
        (old, "guard_pseudonymization", 5, 0.03, {}),
        (old, "guard_cognitive_judge", 4, 0.02, {}),
        (old, "guard_newsletter_v2", 3, 0.02, {}),
        (old, "guard_newsletter_judge", 3, 0.02, {}),
        (old, "media_audio", 3, 0.03, {}),
        (old, "guard_security_judge", 3, None, {}),
        (old, "guard_cognitive", 3, None, {"ledger_role": "batch_marker"}),
        (old, "wfm_analyzer", 3, 1.0, {}),
        (guardian, "guard_pseudonymization", 3, 1.0, {}),
        (new, "guard_pseudonymization", 3, 1.0, {}),
        (None, "media_video", 3, 0.05, {}),
    ):
        await _exec(
            session_factory,
            """
            INSERT INTO ai_usage_events (
                invocation_id, provider, operation, model, usage_type,
                usage_details, estimated_cost_usd, cost_source, status,
                created_at, child_user_id, price_version
            ) VALUES (gen_random_uuid(), 'openai', :operation, 'gpt-6-luna',
                'tokens', CAST(:details AS jsonb), :cost, :source, 'success',
                :at, :child, 'pv-test')
            """,
            {
                "operation": operation,
                "details": json.dumps(details),
                "cost": cost,
                "source": "unknown" if cost is None else "measured_usage_priced",
                "at": NOW - timedelta(days=day),
                "child": user,
            },
        )
    costs = (await _service(session_factory).snapshot(period="24h"))["sections"][
        "ai_costs"
    ]
    economics = costs["guard_user_economics"]
    assert economics["children"] == 2
    assert economics["child_days"] == 9
    assert economics["active_days"] == 3
    assert economics["calls"] == 6
    assert economics["unknown_cost_calls"] == 1
    assert float(economics["pipeline_cost"]) == pytest.approx(0.09)
    assert float(economics["attributed_cost"]) == pytest.approx(0.12)
    assert float(economics["unattributed_cost"]) == pytest.approx(0.05)
    assert economics["projected_pipeline_monthly_per_child_usd"] == 0.3
    assert economics["projected_total_monthly_per_child_usd"] == 0.4
    # Month-to-date Guard scope includes the new operations but not WFM/media.
    assert costs["calendar"]["month_to_date"]["guard_cost_usd"] == pytest.approx(2.09)


async def test_error_view_reports_pipeline_event_errors(
    session_factory, clean_db
) -> None:
    """The pipeline-events error source renders failed/terminal pipeline
    events with their error types and sanitized messages, mapped to the
    known subsystems (unknown pipelines pass through by name)."""
    from echo_v2.services.ops_error_view import OpsErrorView, OpsErrorViewSettings

    fresh = datetime.now(timezone.utc)
    await _exec(
        session_factory,
        """
        INSERT INTO pipeline_events (event_name, pipeline, status, message_id,
            error_type, error_message, created_at)
        VALUES
          ('message.parse', 'waha_ingestion', 'failed', NULL, 'ParseError',
           :msg, :at1),
          ('guard.batch', 'guard_analysis', 'terminal', NULL, 'AnalyzerFailure',
           NULL, :at2),
          ('custom.step', 'custom_pipeline', 'db', NULL, NULL, NULL, :at3),
          ('ignored.ok', 'waha_ingestion', 'succeeded', NULL, NULL, NULL, :at4)
        """,
        {
            "msg": "boom with\nnewlines",
            "at1": fresh - timedelta(minutes=5),
            "at2": fresh - timedelta(minutes=4),
            "at3": fresh - timedelta(minutes=3),
            "at4": fresh - timedelta(minutes=2),
        },
    )
    view = OpsErrorView(
        session_factory=session_factory,
        settings=OpsErrorViewSettings(waha_message_max_attempts=3),
    )
    result = await view.list_errors()
    assert result["available"] is True
    by_subsystem = {}
    for error in result["errors"]:
        by_subsystem.setdefault(error["subsystem"], []).append(error)
    assert {e["category"] for e in by_subsystem["waha_ingestion"]} == {"ParseError"}
    assert by_subsystem["waha_ingestion"][0]["state"] == "retryable"
    assert "\n" not in by_subsystem["waha_ingestion"][0]["description"]
    assert {e["category"] for e in by_subsystem["guard_analysis"]} == {
        "AnalyzerFailure"
    }
    assert by_subsystem["guard_analysis"][0]["state"] == "terminal"
    # Unknown pipelines render under their own name; succeeded events
    # never appear.
    assert "custom_pipeline" in by_subsystem
    assert all(
        e["category"] != "ignored.ok" and e["subsystem"] != "ignored"
        for e in result["errors"]
    )


async def test_newsletter_v2_semantic_counts(session_factory, clean_db) -> None:
    child = await insert_user(session_factory, "+15550009999")
    connection = await insert_connection(session_factory, child, "waha", "connected")
    for index, (state, decision, categories, severity, evidence, updated) in enumerate(
        [
            (
                "fully_assessed",
                True,
                ["violence", "violence", "sexual"],
                "high",
                "sufficient",
                NOW,
            ),
            ("partially_assessed", False, [], "none", "unavailable", NOW),
            ("awaiting_evidence", None, ["violence"], None, "pending", NOW),
            (
                "fully_assessed",
                True,
                ["violence"],
                "high",
                "sufficient",
                NOW - timedelta(days=2),
            ),
        ]
    ):
        await _exec(
            session_factory,
            """
            INSERT INTO newsletter_post_assessments
                (child_user_id, chat_id, connection_id, message_id, post_state,
                 parent_should_know, harm_categories, severity, evidence_status, updated_at)
            VALUES (:child, 'test@newsletter', :connection, :message_id, :state,
                    :decision, CAST(:categories AS jsonb), :severity, :evidence, :updated)
            """,
            {
                "child": child,
                "connection": connection,
                "message_id": str(index),
                "state": state,
                "decision": decision,
                "categories": json.dumps(categories),
                "severity": severity,
                "evidence": evidence,
                "updated": updated,
            },
        )
    async with session_factory() as session:
        result = await _service(session_factory)._newsletter_v2(
            session, NOW - timedelta(days=1), NOW
        )
    assert {
        (r["decision"], r["severity"], r["evidence_status"]): r["count"]
        for r in result["semantic_outcomes"]
    } == {
        ("alert", "high", "sufficient"): 1,
        ("no_alert", "none", "unavailable"): 1,
        ("unresolved", None, "pending"): 1,
    }
    assert {r["label"]: r["count"] for r in result["semantic_harms"]} == {
        "violence": 1,
        "sexual": 1,
    }


async def test_waha_upgrade_monitor_persists_and_attention_is_independent(
    session_factory, clean_db
) -> None:
    import base64
    import json

    import httpx

    from echo_v2.persistence.postgres_waha_upgrade_monitor import (
        PostgresWahaUpgradeMonitor,
        read_upgrade_checks,
    )
    from echo_v2.services.waha_upgrade_monitor import WahaUpgradeProbe

    await _exec(session_factory, "DELETE FROM waha_upgrade_checks")
    await insert_worker(session_factory, "worker-upgrade")
    await _exec(
        session_factory,
        'UPDATE waha_workers SET resources=\'{"waha_version":"2026.10.1"}\'::jsonb, '
        "resources_observed_at=:now, last_seen_at=:now WHERE worker_id='worker-upgrade'",
        {"now": NOW},
    )
    clock = _FixedClock(NOW)

    def respond(request):
        if request.url.host == "web.whatsapp.com":
            version = 1056491763 if clock.moment == NOW else 1056491764
            return httpx.Response(200, text=f'"client_revision":{version}')
        if request.url.path.endswith("/contents/versions.json"):
            version = (
                "2.3000.1060740457-alpha"
                if clock.moment == NOW
                else "2.3000.1060740458-alpha"
            )
            registry = {"currentVersion": version, "versions": []}
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(json.dumps(registry).encode()).decode(),
                },
            )
        if request.url.path.endswith("/releases/latest"):
            return httpx.Response(200, json={"tag_name": "2026.11.1"})
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        probe = WahaUpgradeProbe(client)
        monitor = PostgresWahaUpgradeMonitor(session_factory, clock=clock)
        assert await monitor.check_once(probe)
        assert not await monitor.check_once(probe)
        clock.moment += timedelta(hours=1)
        assert await monitor.check_once(probe)

    async with session_factory() as session:
        section = await read_upgrade_checks(session, NOW - timedelta(days=1))
    assert len(section["history"]) == 2
    assert section["latest"]["observation"]["whatsapp"]["changed"] is True
    assert section["latest"]["observation"]["wppconnect"]["changed"] is True
    assert section["history"][1]["observation"]["wppconnect"]["changed"] is None
    assert section["history"][1]["observation"]["waha_update_available"] is True
    snapshot = await OpsCenterService(
        session_factory=session_factory,
        clock=clock,
        upgrade_monitor_enabled=True,
    ).snapshot(period="24h")
    assert snapshot["sections"]["waha_upgrade_monitor"]["latest"] is not None

    def categories(wa, release, candidate, registry=False):
        snapshot = {
            "sections": {
                "waha_infrastructure": {
                    "available": True,
                    "session_failures": {
                        "active_by_category": {"upgrade_required": 1},
                        "active": [
                            {
                                "session": "echo-x",
                                "worker_id": "w-1",
                                "event": "ClientOutdated",
                                "error_code": 405,
                                "reason": None,
                                "category": "upgrade_required",
                                "occurred_at": "2026-12-26T00:00:00+00:00",
                                "age_seconds": 3600.0,
                                "required_action": ("upgrade the WAHA/GOWS deployment"),
                                "user_id": None,
                                "display_name": None,
                            }
                        ],
                    },
                    "connecting_sessions": {
                        "sessions": [],
                        "stale_threshold_seconds": 600.0,
                    },
                },
                "waha_upgrade_monitor": {
                    "available": True,
                    "latest": {
                        "observation": {
                            "whatsapp": {"changed": wa},
                            "wppconnect": {"changed": registry},
                            "waha_release": {"changed": release},
                            "waha_update_available": candidate,
                        }
                    },
                },
            }
        }
        return {
            issue["category"] for issue in OpsHealthRules().evaluate(snapshot)["issues"]
        }

    # Active upgrade-required failures raise through the per-user
    # connection-health rule (the session_failures block here carries
    # no users section, so its active record raises on its own); the
    # monitor observations stay distinct warnings.
    assert categories(False, False, False) == {"disconnected"}
    assert categories(True, False, False) == {
        "disconnected",
        "whatsapp_version_changed",
    }
    assert categories(False, True, False) == {"disconnected", "waha_release_available"}
    assert categories(False, False, True) == {"disconnected", "waha_release_available"}
    assert categories(False, False, False, True) == {
        "disconnected",
        "whatsapp_registry_changed",
    }
    await _exec(session_factory, "DELETE FROM waha_upgrade_checks")


async def _insert_message_full(
    session_factory,
    *,
    user_id: str,
    connection_id: str,
    timestamp: datetime,
    created_at: datetime | None = None,
) -> str:
    message_id = uuid.uuid4()
    await _exec(
        session_factory,
        """
        INSERT INTO messages (id, user_id, connection_id, chat_id,
            provider_message_id, direction, timestamp, message_type,
            created_at)
        VALUES (:id, :user_id, :conn, 'chat@c.us', :pmid, 'inbound', :ts,
                'text', COALESCE(:created, now()))
        """,
        {
            "id": message_id,
            "user_id": user_id,
            "conn": connection_id,
            "pmid": str(uuid.uuid4()),
            "ts": timestamp,
            "created": created_at,
        },
    )
    return str(message_id)


async def _age_connection_status(
    session_factory, connection_id: str, age: timedelta
) -> None:
    await _exec(
        session_factory,
        """
        UPDATE whatsapp_connections SET updated_at = :updated
         WHERE id = :id
        """,
        {"id": connection_id, "updated": NOW - age},
    )


async def test_users_connection_health_liveness_semantics(
    session_factory, clean_db
) -> None:
    """Connection health liveness (2026-12-26 review): the event-driven
    socket status is corroborated only by a message with a recent DEVICE
    timestamp on the SAME connection. An unchanged status with no
    corroborating activity is connection_unverified (unknown freshness,
    never unhealthy); a historical sync (old device timestamps ingested
    recently), delayed ingestion and messages from ANOTHER connection of
    the same user never falsely establish liveness."""
    quiet = await insert_user(session_factory, "+972500000101")
    active = await insert_user(session_factory, "+972500000102")
    synced = await insert_user(session_factory, "+972500000103")
    dual = await insert_user(session_factory, "+972500000104")

    quiet_conn = await insert_connection(
        session_factory, quiet, "baileys", "connected", "quiet-1"
    )
    active_conn = await insert_connection(
        session_factory, active, "baileys", "connected", "active-1"
    )
    synced_conn = await insert_connection(
        session_factory, synced, "baileys", "connected", "sync-1"
    )
    dual_dead = await insert_connection(
        session_factory, dual, "baileys", "connected", "dual-dead"
    )
    dual_alive = await insert_connection(
        session_factory, dual, "waha", "connected", "dual-alive"
    )
    await insert_worker(session_factory, "worker-dual", active_sessions=1)
    await _exec(
        session_factory,
        """
        INSERT INTO waha_sessions (session_name, user_id, worker_id, status,
            raw_status, last_status_at, event_seq, created_at)
        VALUES ('dual-alive', :user, 'worker-dual', 'connected', 'WORKING',
                :at, 1, :at)
        """,
        {"user": dual, "at": NOW - timedelta(hours=48)},
    )

    # All statuses unchanged for 48h (the production false-positive shape).
    for connection_id in (quiet_conn, active_conn, synced_conn, dual_dead, dual_alive):
        await _age_connection_status(
            session_factory, connection_id, timedelta(hours=48)
        )

    # quiet: no messages at all -> unverified (unknown freshness).
    # active: a message with a RECENT device timestamp -> corroborated.
    await _insert_message_full(
        session_factory,
        user_id=active,
        connection_id=active_conn,
        timestamp=NOW - timedelta(hours=2),
    )
    # synced: HISTORICAL SYNC — old device timestamps, ingested just now.
    await _insert_message_full(
        session_factory,
        user_id=synced,
        connection_id=synced_conn,
        timestamp=NOW - timedelta(days=30),
        created_at=NOW,
    )
    # dual: recent messages only through the LIVE connection; the dead
    # sibling connection of the same user gets nothing.
    await _insert_message_full(
        session_factory,
        user_id=dual,
        connection_id=dual_alive,
        timestamp=NOW - timedelta(hours=1),
    )

    snapshot = await _service(session_factory).snapshot(period="24h")
    users = {u["connection_id"]: u for u in snapshot["sections"]["users"]["users"]}
    assert users[quiet_conn]["monitoring_health"] == "connection_unverified"
    assert "not a confirmed failure" in (users[quiet_conn]["monitoring_health_reason"])
    assert users[quiet_conn]["recent_activity"] is False
    assert users[active_conn]["monitoring_health"] == "connected_processing"
    assert users[active_conn]["recent_activity"] is True
    # A historical sync never corroborates current socket liveness.
    assert users[synced_conn]["monitoring_health"] == "connection_unverified"
    assert users[synced_conn]["recent_activity"] is False
    # Per-connection liveness: the dead sibling stays unverified even
    # though the same user's other connection is demonstrably alive.
    assert users[dual_dead]["monitoring_health"] == "connection_unverified"
    assert users[dual_dead]["recent_activity"] is False
    assert users[dual_alive]["monitoring_health"] == "connected_processing"
    assert users[dual_alive]["recent_activity"] is True
    # The users section exposes the configured threshold.
    assert snapshot["sections"]["users"]["activity_freshness_seconds"] == (86400.0)


async def _seed_connection_lifecycle(
    session_factory,
    *,
    provider: str,
    status: str,
    established: bool,
    status_age: timedelta,
    recent_message: bool = False,
) -> tuple[str, str]:
    """Seed one user connection in the given lifecycle shape and return
    (user_id, connection_id). ``established`` marks a connection that
    verifiably worked before (WAHA: the session's durable
    last_working_at stamp; Baileys: last_authenticated_at — the same
    evidence the lifecycle classification and auth-loss notification
    use)."""
    user = await insert_user(session_factory, "+972500000120")
    await _exec(
        session_factory,
        "UPDATE users SET first_name = 'Casey' WHERE id = CAST(:id AS uuid)",
        {"id": user},
    )
    conn = await insert_connection(session_factory, user, provider, status, "case-1")
    await _age_connection_status(session_factory, conn, status_age)
    if provider == "waha":
        await insert_worker(session_factory, "worker-case", active_sessions=1)
        session_status = {
            "connected": "connected",
            "connecting": "connecting",
            "provisioning": "connecting",
            "unknown": "connected",
        }.get(status, status)
        await _exec(
            session_factory,
            """
            INSERT INTO waha_sessions (session_name, user_id, worker_id, status,
                raw_status, last_status_at, last_working_at, event_seq, created_at)
            VALUES ('case-1', :user, 'worker-case', :status, 'WORKING',
                    :at, :worked, 2, :at)
            """,
            {
                "user": user,
                "status": session_status,
                "at": NOW - status_age,
                "worked": (
                    NOW - status_age - timedelta(hours=1) if established else None
                ),
            },
        )
    elif established:
        await _exec(
            session_factory,
            """
            UPDATE whatsapp_connections SET last_authenticated_at = :at
             WHERE id = CAST(:id AS uuid)
            """,
            {"at": NOW - status_age - timedelta(hours=1), "id": conn},
        )
    if recent_message:
        await _insert_message_full(
            session_factory,
            user_id=user,
            connection_id=conn,
            timestamp=NOW - timedelta(hours=1),
        )
    return user, conn


# (id, status, established, recent message, status age, expected category,
#  expected severity) — the expectation is provider-independent: WAHA and
# Baileys reach the same classification through their own lifecycle
# evidence (WAHA: the session-scoped connecting list; Baileys: the
# connector's reconnect status age).
_LIFECYCLE_CASES = [
    ("connected-verified", "connected", True, True, timedelta(hours=1), None, None),
    (
        "connected-unverified",
        "connected",
        True,
        False,
        timedelta(hours=48),
        "connection_unverified",
        "warning",
    ),
    (
        "connecting-stalled-reconnect",
        "connecting",
        True,
        False,
        timedelta(minutes=20),
        "connecting_stale",
        "critical",
    ),
    (
        "connecting-within-budget",
        "connecting",
        True,
        False,
        timedelta(minutes=2),
        None,
        None,
    ),
    (
        "connecting-initial-onboarding",
        "connecting",
        False,
        False,
        timedelta(minutes=20),
        None,
        None,
    ),
    (
        "provisioning-stalled-reconnect",
        "provisioning",
        True,
        False,
        timedelta(minutes=20),
        "connecting_stale",
        "critical",
    ),
    (
        "pairing-re-established",
        "pairing_required",
        True,
        False,
        timedelta(minutes=30),
        "awaiting_pairing",
        "critical",
    ),
    (
        "pairing-initial",
        "pairing_required",
        False,
        False,
        timedelta(minutes=30),
        "initial_pairing",
        "warning",
    ),
    ("blocked", "blocked", True, False, timedelta(hours=2), "disconnected", "critical"),
    (
        "suspended",
        "suspended",
        True,
        False,
        timedelta(hours=2),
        "disconnected",
        "critical",
    ),
    (
        "degraded",
        "degraded",
        True,
        False,
        timedelta(hours=2),
        "disconnected",
        "critical",
    ),
    ("unknown-status", "unknown", True, False, timedelta(hours=2), None, None),
]


@pytest.mark.parametrize("provider", ["waha", "baileys"])
@pytest.mark.parametrize(
    "case_id,status,established,recent_message,status_age,category,severity",
    _LIFECYCLE_CASES,
    ids=[case[0] for case in _LIFECYCLE_CASES],
)
async def test_connection_attention_classifications_from_real_rows(
    session_factory,
    clean_db,
    provider: str,
    case_id: str,
    status: str,
    established: bool,
    recent_message: bool,
    status_age: timedelta,
    category: str | None,
    severity: str | None,
) -> None:
    """The connection-health classifications are verified against real
    persisted rows for BOTH providers and every connection state:
    confirmed failures (blocked/suspended/degraded, re-pairing of an
    established connection, session/socket mismatch) raise red errors;
    initial pairing and an unverified connection raise yellow warnings;
    stalled reconnections of established connections escalate beyond
    the recovery threshold while in-budget reconnects and initial
    onboarding never alert."""
    user, _ = await _seed_connection_lifecycle(
        session_factory,
        provider=provider,
        status=status,
        established=established,
        status_age=status_age,
        recent_message=recent_message,
    )
    service = _service(session_factory)
    snapshot = await service.snapshot(period="24h")
    health = OpsHealthRules(service._settings).evaluate(snapshot)
    connection_categories = {
        "disconnected",
        "awaiting_pairing",
        "initial_pairing",
        "connecting_stale",
        "connection_unverified",
    }
    matches = [
        (i["category"], i["severity"])
        for i in health["issues"]
        if i["category"] in connection_categories
    ]
    if category is None:
        assert matches == []
        return
    assert matches == [(category, severity)]
    issue = next(i for i in health["issues"] if i["category"] == category)
    assert issue["user_id"] == user


async def test_confirmed_failure_independent_of_worker_health(
    session_factory, clean_db
) -> None:
    """A WAHA user whose worker is OFFLINE while the connection is
    blocked raises BOTH the worker alert and the confirmed connection
    failure — the connection evaluation reads the connection's own
    lifecycle evidence, never the collapsed users-table classification
    (which classifies the worker dimension first and would mask the
    failure)."""
    child = await insert_user(session_factory, "+972500000121")
    conn = await insert_connection(
        session_factory, child, "waha", "blocked", "masked-1"
    )
    await insert_worker(
        session_factory, "worker-masked", last_seen_at=NOW - timedelta(hours=1)
    )
    await _exec(
        session_factory,
        """
        INSERT INTO waha_sessions (session_name, user_id, worker_id, status,
            raw_status, last_status_at, last_working_at, event_seq, created_at)
        VALUES ('masked-1', :user, 'worker-masked', 'blocked', 'FAILED',
                :at, :worked, 2, :at)
        """,
        {
            "user": child,
            "at": NOW - timedelta(hours=2),
            "worked": NOW - timedelta(hours=3),
        },
    )
    await _age_connection_status(session_factory, conn, timedelta(hours=2))

    service = _service(session_factory)
    snapshot = await service.snapshot(period="24h")
    # The users-table classification is masked by the worker dimension…
    row = next(
        u for u in snapshot["sections"]["users"]["users"] if u["user_id"] == child
    )
    assert row["monitoring_health"] == "worker_offline"
    # …but the health rules raise BOTH dimensions independently.
    health = OpsHealthRules(service._settings).evaluate(snapshot)
    categories = {(i["category"], i.get("user_id")) for i in health["issues"]}
    assert ("worker_offline", None) in categories
    assert ("disconnected", child) in categories
    blocked = next(i for i in health["issues"] if i["category"] == "disconnected")
    assert blocked["severity"] == "critical"
    assert "Connection status: blocked" in blocked["message"]


async def test_record_and_stalled_reconnect_deduplicated_for_same_session(
    session_factory, clean_db
) -> None:
    """A session with an active failure record that is ALSO stale
    connecting raises exactly ONE red error — the record's (it carries
    the failure reason, downtime since occurrence and required action);
    the stalled-reconnect alert never double-alerts the same session."""
    child = await insert_user(session_factory, "+972500000122")
    await insert_connection(session_factory, child, "waha", "connecting", "both-1")
    await insert_worker(session_factory, "worker-both", active_sessions=1)
    await _exec(
        session_factory,
        """
        INSERT INTO waha_sessions (session_name, user_id, worker_id, status,
            raw_status, last_status_at, last_working_at, event_seq, created_at)
        VALUES ('both-1', :user, 'worker-both', 'connecting', 'STARTING',
                :at, :worked, 2, :at)
        """,
        {
            "user": child,
            "at": NOW - timedelta(minutes=20),
            "worked": NOW - timedelta(hours=2),
        },
    )
    await _exec(
        session_factory,
        """
        INSERT INTO waha_session_failures (session_name, occurred_at,
            event_type, worker_id, error_code, reason, category,
            notify_disconnected, created_at, updated_at)
        VALUES ('both-1', :at, 'LoggedOut', 'worker-both', 401,
                'device removed', 'repair_required', TRUE, :at, :at)
        """,
        {"at": NOW - timedelta(minutes=25)},
    )

    service = _service(session_factory)
    snapshot = await service.snapshot(period="24h")
    health = OpsHealthRules(service._settings).evaluate(snapshot)
    connection_issues = [
        i
        for i in health["issues"]
        if i["category"]
        in (
            "disconnected",
            "awaiting_pairing",
            "connecting_stale",
            "connection_unverified",
        )
    ]
    # Exactly one alert for the session: the record-based one.
    assert len(connection_issues) == 1
    issue = connection_issues[0]
    assert issue["category"] == "awaiting_pairing"
    assert issue["user_id"] == child
    assert "LoggedOut: device removed" in issue["message"]
    assert "parent must re-pair (credentials deleted)" in issue["message"]


async def test_confirmed_connection_failures_raise_attention_errors_and_clear(
    session_factory, clean_db
) -> None:
    """Active, confirmed socket failures raise red (critical) Attention
    Required errors for both providers — reusing the connection-health
    lifecycle evidence and the durable WAHA failure records — while
    initial pairing and an unverified connection stay yellow warnings.
    Everything is derived on read, so verified recovery clears the
    errors automatically."""
    dana = await insert_user(session_factory, "+972500000110")
    alex = await insert_user(session_factory, "+972500000111")
    roni = await insert_user(session_factory, "+972500000112")
    maya = await insert_user(session_factory, "+972500000113")
    noa = await insert_user(session_factory, "+972500000114")
    ben = await insert_user(session_factory, "+972500000115")
    for user_id, name in (
        (dana, "Dana"),
        (alex, "Alex"),
        (roni, "Roni"),
        (maya, "Maya"),
        (noa, "Noa"),
        (ben, "Ben"),
    ):
        await _exec(
            session_factory,
            "UPDATE users SET first_name = :name WHERE id = CAST(:id AS uuid)",
            {"id": user_id, "name": name},
        )
    await insert_worker(session_factory, "worker-c", active_sessions=3)
    # Dana (WAHA): established connection that lost its pairing + a
    # durable repair_required record — one enriched error, never two.
    dana_conn = await insert_connection(
        session_factory, dana, "waha", "pairing_required", "echo-dana"
    )
    await _exec(
        session_factory,
        """
        INSERT INTO waha_sessions (session_name, user_id, worker_id, status,
            raw_status, last_status_at, last_working_at, event_seq, created_at)
        VALUES ('echo-dana', :user, 'worker-c', 'pairing_required', 'FAILED',
                :at, :worked, 3, :at)
        """,
        {
            "user": dana,
            "at": NOW - timedelta(minutes=30),
            "worked": NOW - timedelta(hours=3),
        },
    )
    await _exec(
        session_factory,
        """
        INSERT INTO waha_session_failures (session_name, occurred_at,
            event_type, worker_id, error_code, reason, category,
            notify_disconnected, created_at, updated_at)
        VALUES ('echo-dana', :at, 'LoggedOut', 'worker-c', 401,
                'device removed', 'repair_required', TRUE, :at, :at)
        """,
        {"at": NOW - timedelta(minutes=30)},
    )
    await _age_connection_status(session_factory, dana_conn, timedelta(minutes=30))
    # Alex (Baileys): confirmed failure without any record — the
    # lifecycle status carries the error alone.
    alex_conn = await insert_connection(
        session_factory, alex, "baileys", "blocked", "unv-b"
    )
    await _exec(
        session_factory,
        """
        UPDATE whatsapp_connections SET last_authenticated_at = :at
         WHERE id = CAST(:id AS uuid)
        """,
        {"at": NOW - timedelta(hours=3), "id": alex_conn},
    )
    await _age_connection_status(session_factory, alex_conn, timedelta(hours=2))
    # Roni (WAHA): established session whose self-recovery exceeded the
    # reconnect threshold.
    roni_conn = await insert_connection(
        session_factory, roni, "waha", "connecting", "echo-roni"
    )
    await _age_connection_status(session_factory, roni_conn, timedelta(minutes=20))
    await _exec(
        session_factory,
        """
        INSERT INTO waha_sessions (session_name, user_id, worker_id, status,
            raw_status, last_status_at, last_working_at, event_seq, created_at)
        VALUES ('echo-roni', :user, 'worker-c', 'connecting', 'STARTING',
                :at, :worked, 2, :at)
        """,
        {
            "user": roni,
            "at": NOW - timedelta(minutes=20),
            "worked": NOW - timedelta(hours=2),
        },
    )
    # Ben (Baileys): established connection whose connector reconnect
    # stalled beyond the recovery threshold.
    ben_conn = await insert_connection(
        session_factory, ben, "baileys", "connecting", "unv-ben"
    )
    await _exec(
        session_factory,
        """
        UPDATE whatsapp_connections SET last_authenticated_at = :at
         WHERE id = CAST(:id AS uuid)
        """,
        {"at": NOW - timedelta(hours=3), "id": ben_conn},
    )
    await _age_connection_status(session_factory, ben_conn, timedelta(minutes=20))
    # Maya (Baileys): unverified connection — a WARNING, never red.
    maya_conn = await insert_connection(
        session_factory, maya, "baileys", "connected", "unv-m"
    )
    await _age_connection_status(session_factory, maya_conn, timedelta(hours=48))
    # Noa (Baileys): initial pairing — onboarding, never a failure.
    noa_conn = await insert_connection(
        session_factory, noa, "baileys", "pairing_required", "unv-n"
    )
    await _age_connection_status(session_factory, noa_conn, timedelta(minutes=10))

    service = _service(session_factory)
    snapshot = await service.snapshot(period="24h")
    health = OpsHealthRules(service._settings).evaluate(snapshot)
    assert health["status"] == "critical"
    by_category: dict[str, list] = {}
    for issue in health["issues"]:
        by_category.setdefault(issue["category"], []).append(issue)
    # Dana: ONE enriched error (record + lifecycle status, no duplicate).
    dana_issues = by_category.get("awaiting_pairing", [])
    assert len(dana_issues) == 1
    dana_issue = dana_issues[0]
    assert dana_issue["severity"] == "critical"
    assert dana_issue["user_id"] == dana
    for expected in (
        "Dana",
        "waha",
        "Device pairing required",
        "LoggedOut: device removed",
        "Downtime 30m",
        "parent must re-pair (credentials deleted)",
    ):
        assert expected in dana_issue["message"]
    # Alex: lifecycle-carried error with reason, downtime, action.
    alex_issue = by_category["disconnected"][0]
    assert alex_issue["severity"] == "critical"
    assert alex_issue["user_id"] == alex
    for expected in (
        "Alex",
        "baileys",
        "Connection status: blocked",
        "Downtime 2h",
        "required action: investigate",
    ):
        assert expected in alex_issue["message"]
    # Roni and Ben: stalled reconnections (WAHA session mechanism and
    # Baileys connector status age) beyond the recovery threshold.
    stalled = {i["user_id"]: i for i in by_category["connecting_stale"]}
    assert set(stalled) == {roni, ben}
    roni_issue = stalled[roni]
    for expected in ("Roni", "20m", "10m", "Required action: investigate"):
        assert expected in roni_issue["message"]
    ben_issue = stalled[ben]
    for expected in ("Ben", "baileys", "20m", "10m", "connector reconnect"):
        assert expected in ben_issue["message"]
    # Maya and Noa: yellow warnings, explicitly not confirmed failures.
    maya_issue = by_category["connection_unverified"][0]
    assert maya_issue["severity"] == "warning"
    assert maya_issue["user_id"] == maya
    assert "NOT a confirmed failure" in maya_issue["message"]
    noa_issue = by_category["initial_pairing"][0]
    assert noa_issue["severity"] == "warning"
    assert noa_issue["user_id"] == noa
    assert "not a confirmed connection failure" in noa_issue["message"]

    # Verified recovery clears every error and warning automatically
    # (nothing is persisted by the rules; recovery is a WORKING
    # observation for the WAHA record, a status transition for the rest).
    await _exec(
        session_factory,
        """
        UPDATE waha_session_failures
           SET recovered_at = :at, resolution = 'recovered', updated_at = :at
         WHERE session_name = 'echo-dana' AND recovered_at IS NULL
        """,
        {"at": NOW - timedelta(minutes=1)},
    )
    await _exec(
        session_factory,
        """
        UPDATE whatsapp_connections
           SET connection_status = 'connected', updated_at = :at
         WHERE id IN (CAST(:dana AS uuid), CAST(:alex AS uuid),
                      CAST(:roni AS uuid), CAST(:ben AS uuid),
                      CAST(:noa AS uuid))
        """,
        {
            "at": NOW - timedelta(minutes=1),
            "dana": dana_conn,
            "alex": alex_conn,
            "roni": roni_conn,
            "ben": ben_conn,
            "noa": noa_conn,
        },
    )
    await _exec(
        session_factory,
        """
        UPDATE waha_sessions
           SET status = 'connected', last_status_at = :at,
               last_working_at = :at
         WHERE session_name IN ('echo-dana', 'echo-roni')
        """,
        {"at": NOW - timedelta(minutes=1)},
    )
    await _insert_message_full(
        session_factory,
        user_id=maya,
        connection_id=maya_conn,
        timestamp=NOW - timedelta(hours=2),
    )
    fresh = await _service(session_factory).snapshot(period="24h")
    cleared = OpsHealthRules(service._settings).evaluate(fresh)
    remaining = [
        i
        for i in cleared["issues"]
        if i["category"]
        in (
            "disconnected",
            "awaiting_pairing",
            "initial_pairing",
            "connecting_stale",
            "connection_unverified",
        )
    ]
    assert remaining == []


async def test_users_connection_health_session_mismatch_and_freshness(
    session_factory, clean_db
) -> None:
    """A non-connected WAHA session state while the connection says
    connected is a CONFIRMED failure (never silently healthy); a recent
    status change corroborates without any message activity."""
    mismatch = await insert_user(session_factory, "+972500000105")
    reconnected = await insert_user(session_factory, "+972500000106")
    mismatch_conn = await insert_connection(
        session_factory, mismatch, "waha", "connected", "waha-mismatch"
    )
    await insert_connection(
        session_factory, reconnected, "baileys", "connected", "b-fresh"
    )
    await insert_worker(session_factory, "worker-m", active_sessions=1)
    await _exec(
        session_factory,
        """
        INSERT INTO waha_sessions (session_name, user_id, worker_id, status,
            raw_status, last_status_at, event_seq, created_at)
        VALUES ('waha-mismatch', :user, 'worker-m', 'degraded', 'FAILED',
                :at, 1, :at)
        """,
        {"user": mismatch, "at": NOW - timedelta(minutes=10)},
    )
    # mismatch connection: status changed 10 minutes ago (fresh), session
    # state says degraded -> CONFIRMED failure despite the fresh change.
    await _age_connection_status(session_factory, mismatch_conn, timedelta(minutes=10))

    snapshot = await _service(session_factory).snapshot(period="24h")
    users = {u["user_id"]: u for u in snapshot["sections"]["users"]["users"]}
    assert users[mismatch]["monitoring_health"] == "disconnected"
    assert users[mismatch]["monitoring_health_reason"] == ("Session status: degraded")
    # reconnected: no messages, but the status CHANGED recently — the
    # state machine spoke, so the connected state is corroborated.
    assert users[reconnected]["monitoring_health"] == "connected_processing"
    assert users[reconnected]["status_age_seconds"] < 86400
