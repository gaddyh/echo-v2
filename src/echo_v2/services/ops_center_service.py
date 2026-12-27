"""Echo Operations Center — the single read model for operational health.

One snapshot answers: are workers healthy, are users connected, are
messages reaching Echo, are they processed, is media analyzed, are Guard
analyzers keeping up, are parent notifications delivered, where are
failures, and what does it cost.

Design rules (see the Operations Center spec):

* **Read-only grouped SQL.** No N+1 loops — every section is a handful of
  ``GROUP BY`` queries over indexed windows. Raw JSON payloads
  (``waha_event_inbox.data``) are never scanned.
* **Sections fail independently.** Each section is built inside
  ``_section``; a failing query marks only that section ``unavailable``.
* **Current state vs. windowed telemetry.** Worker health, inbox backlog
  and command state always reflect *now*, regardless of the selected
  historical period; windowed counters cover the selected period only.
* **Never fabricate.** Missing values are ``None`` (rendered N/A), never
  zero. Notifications are labeled "sent (provider accepted)" — no device
  delivery receipts exist anywhere in Echo.
* **No side effects.** No WAHA HTTP calls, no management commands, no
  writes. Safe to refresh every 15-30 seconds; a short-lived snapshot
  cache keeps repeated refreshes cheap.

Health rules live in :mod:`echo_v2.services.ops_health_rules` and are
evaluated against the assembled snapshot — an explicit, configurable
worst-of status rather than "the API responded".
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.services.guard_cognitive_taxonomy import (
    COGNITIVE_BATCH_OPERATION,
    COGNITIVE_STAGE_KEYS,
    COGNITIVE_STAGE_OPERATION,
    GUARD_AI_OPERATIONS,
)
from echo_v2.services.reporting.pricing_service import PricingService

__all__ = [
    "PERIOD_ALL",
    "PERIOD_SECONDS",
    "PERIOD_TODAY",
    "SUPPORTED_PERIODS",
    "OpsCenterService",
    "OpsCenterSettings",
    "classify_agent_delivery",
    "period_since",
]

_logger = logging.getLogger("echo_v2.services.ops_center_service")


def classify_agent_delivery(record: dict[str, Any] | None) -> tuple[str, str]:
    """Classify one agent-reported delivery record (per session or fleet).

    Echo-side derivation over the agent 1.1 ``delivery`` snapshot. The
    states deliberately separate **active problems** from history:

    * ``terminal`` — parked messages exist on the worker: the agent
      stopped retrying them (validation-rejected after bounded attempts,
      or a single oversized message). Unresolved terminal failure —
      requires intervention; the messages are retained on the worker.
    * ``retrying`` — temporary retries in progress (consecutive failed
      delivery cycles, or the agent's own degraded state: backlog older
      than its stale threshold). May self-heal; watch, do not page.
    * ``degraded`` — the session's local gows.db failed to open/read
      (``scan_error``): a worker-side data problem for that session.
    * ``recovered`` — currently healthy, but delivery retries happened
      since the agent started (attempted > acked + pending + parked):
      historical failures that got through — informational, NEVER an
      active problem.
    * ``healthy`` — no issues and no retry history in the current agent
      run.
    * ``unknown`` — no delivery telemetry (pre-1.1 agent, session not
      discovered by any worker, or ambiguous attribution). Unknown is
      never healthy and never zero.

    Message inactivity is not a delivery state: an idle session (no
    attempts, nothing pending) is ``healthy`` — a child not using
    WhatsApp is not a monitoring failure.
    """
    if not record:
        return "unknown", "no agent delivery telemetry"
    parked = record.get("parked") or 0
    pending = record.get("pending") or 0
    consecutive = record.get("consecutive_failed_cycles") or 0
    if parked > 0:
        reason = (
            f"{parked} message(s) parked on the worker — terminal delivery "
            "failure (validation-rejected or oversized; the agent will not "
            "retry them)"
        )
        return "terminal", reason
    if record.get("scan_error"):
        return "degraded", f"session storage scan error: {record['scan_error']}"
    if consecutive > 0 or record.get("state") == "degraded":
        if consecutive > 0:
            reason = (
                f"{consecutive} consecutive delivery cycle(s) without an ACK "
                "— temporary retries in progress"
            )
            return "retrying", reason
        return "retrying", "delivery degraded (stale pending backlog)"
    recovered = max(
        0,
        (record.get("attempted") or 0) - (record.get("acked") or 0) - pending - parked,
    )
    if recovered > 0:
        return (
            "recovered",
            f"{recovered} delivery retry/retries recovered since agent start",
        )
    return "healthy", "no active delivery issues"


# The operational to-do per canonical WAHA failure category. Mirrors the
# recovery policy: infrastructure upgrades and parental re-pairing are
# distinct actions, and only verified credential loss asks the parent.
_WAHA_FAILURE_ACTIONS = {
    "upgrade_required": "upgrade the WAHA/GOWS deployment",
    "repair_required": "parent must re-pair (credentials deleted)",
    "other_failure": "investigate (original error preserved)",
}

PERIOD_SECONDS: dict[str, int] = {
    "15m": 15 * 60,
    "1h": 60 * 60,
    "24h": 24 * 60 * 60,
    "7d": 7 * 24 * 60 * 60,
    "30d": 30 * 24 * 60 * 60,
}
DEFAULT_PERIOD = "24h"
# "today" is the UTC calendar day — the same boundary semantics as the
# Guard judge reporting periods — so product-facing dashboards can share
# one period selector with judge reporting. Rolling periods stay
# second-based; nothing else about windowed sections changes.
PERIOD_TODAY = "today"
# "all" is the retained-data window: it aggregates everything still stored
# (rows are deleted only by retention/cleanup), not a claim about deleted
# history. Product-facing dashboards use it as "All time"; the Operations
# Center page itself keeps its rolling-period selector unchanged.
PERIOD_ALL = "all"
SUPPORTED_PERIODS = frozenset(PERIOD_SECONDS) | {PERIOD_TODAY, PERIOD_ALL}
_ALL_TIME_SINCE = datetime(1970, 1, 1, tzinfo=timezone.utc)


def period_since(period: str, now: datetime) -> datetime:
    """Start of the reporting window for a snapshot period."""
    if period == PERIOD_TODAY:
        return datetime.combine(now.date(), time.min, tzinfo=timezone.utc)
    if period == PERIOD_ALL:
        return _ALL_TIME_SINCE
    return now - timedelta(
        seconds=PERIOD_SECONDS.get(period, PERIOD_SECONDS[DEFAULT_PERIOD])
    )


# Sync/catch-up label threshold: a WhatsApp message received more than this
# long after its device timestamp is historical sync, not live delivery.
_SYNC_LAG_SECONDS = 600

# Guard parent-notification delivery observability. Notifications are
# scheduled_actions rows (send_bot_message / send_whatsapp_message) whose
# payload ``kind`` marks them as Guard notifications — feedback
# acknowledgments (guard_parent_feedback_thank_you) and other bot sends are
# NOT notifications. Provider acceptance is the scheduler-recorded
# ``result.provider_message_id``; no device delivery or read receipts are
# captured anywhere in Echo.
_NOTIFICATION_KINDS = (
    "guard_parent_attention",
    "guard_exposure_alert",
    "guard_newsletter_alert",
)
_NOTIFICATION_KINDS_SQL = ", ".join(f"'{kind}'" for kind in _NOTIFICATION_KINDS)
# The Guard-product AI cost scope — every operation the Guard pipeline
# spends on AI (including pseudonymization and judges), excluding media
# enrichment, WFM and utility operations.
_GUARD_AI_OPERATIONS_SQL = ", ".join(f"'{op}'" for op in GUARD_AI_OPERATIONS)
_GUARD_MEDIA_OPERATIONS_SQL = (
    "'media_audio', 'media_image', 'media_video', 'media_document', 'media_link'"
)
# Non-billable cognitive batch markers (``ledger_role='batch_marker'``)
# are batch dimension records, not provider calls: excluded from
# provider-call counts, unknown-cost counts, priced-coverage denominators,
# provider latency metrics and the monthly projection eligibility.
# Historical pre-change marker rows carry no ``ledger_role`` and keep
# their recorded costs — they stay in every aggregate.
_EXCLUDE_BATCH_MARKERS_SQL = (
    "(usage_details->>'ledger_role' IS DISTINCT FROM 'batch_marker')"
)
_NOTIFICATION_ACTION_FILTER_SQL = (
    "type IN ('send_bot_message', 'send_whatsapp_message') "
    f"AND payload->>'kind' IN ({_NOTIFICATION_KINDS_SQL})"
)
# A notification the provider accepted (provider message id recorded).
_NOTIFICATION_SENT_SQL = (
    "status = 'succeeded' AND result->>'provider_message_id' IS NOT NULL"
)
# Outcome classification for a notification scheduled action: succeeded with
# a provider message id = sent; succeeded without one = skipped (completed
# without a provider send, e.g. an expired send window); pending/in_progress
# = scheduled; failed/cancelled/indeterminate keep their own labels so every
# action status stays visible.
_NOTIFICATION_OUTCOME_SQL = """
    CASE
        WHEN status = 'succeeded' AND result->>'provider_message_id' IS NOT NULL
            THEN 'sent'
        WHEN status = 'succeeded' THEN 'skipped'
        WHEN status IN ('pending', 'in_progress') THEN 'scheduled'
        ELSE status
    END
"""

# Cache-telemetry SQL fragments shared by the ai_costs cache queries.
# ``_CACHE_WRITE_N_SQL`` extracts provider-reported cache-write tokens from
# usage_details (0 when absent); ``_HAS_CACHE_TELEMETRY_SQL`` is true when
# the provider reported cache usage at all (cached reads OR cache writes) —
# ``cached_tokens IS NOT NULL`` alone means cache-read telemetry was
# reported, where a reported 0 is a miss rather than missing data;
# ``_CACHE_ELIGIBLE_SQL`` selects events eligible for the cost comparison:
# cache telemetry present AND a measured-usage price (fallback estimates and
# unknown-cost events are excluded from both sides of the savings math).
_CACHE_WRITE_N_SQL = """
    CASE WHEN usage_details->>'cache_write_tokens' ~ '^[0-9]+$'
         THEN (usage_details->>'cache_write_tokens')::bigint
         ELSE 0 END
"""
_HAS_CACHE_TELEMETRY_SQL = """
    (cached_tokens IS NOT NULL
     OR usage_details->>'cache_write_tokens' ~ '^[0-9]+$')
"""
_CACHE_ELIGIBLE_SQL = """
    has_cache_telemetry AND cost_source = 'measured_usage_priced'
"""

_CACHE_ELAPSED_BUCKET_ORDER = [
    "under_1m",
    "1m_5m",
    "5m_15m",
    "15m_30m",
    "30m_60m",
    "over_60m",
]


def _new_elapsed_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "telemetry_calls": 0,
        "cache_hit_calls": 0,
        "prompt_tokens": 0,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "uncached_input_tokens": 0,
        "read_telemetry_prompt_tokens": 0,
        "read_telemetry_cached_tokens": 0,
        "_no_cache_usd": 0.0,
        "_actual_usd": 0.0,
        "_cost_rows": 0,
    }


@dataclass(frozen=True)
class OpsCenterSettings:
    """Thresholds for derived state and health rules (all configurable)."""

    waha_heartbeat_timeout_seconds: float = 90.0
    waha_message_max_attempts: int = 10
    waha_message_lease_seconds: int = 60
    waha_command_max_attempts: int = 5
    waha_command_lease_seconds: int = 120
    #: Reconnect recovery budget for stalled RECONNECTIONS of established
    #: connections — shared by both providers (WAHA: whatsmeow
    #: auto-reconnect sessions; Baileys: connector reconnect status age).
    waha_connecting_stale_seconds: float = 600.0
    #: How recent a positive liveness signal (message activity, a status
    #: change, or a verified-working stamp) must be for an event-driven
    #: connected socket status to be considered corroborated. Older than
    #: this with no corroborating signal, a connected connection is
    #: UNVERIFIED (unknown freshness) — never unhealthy: the socket
    #: status we already receive is event-driven, and absence of events
    #: is not evidence of a failure.
    connection_activity_freshness_seconds: float = 86400.0
    baileys_message_max_attempts: int = 10
    baileys_lease_seconds: int = 60
    inbox_backlog_warning_seconds: float = 3600.0
    analysis_overdue_seconds: float = 600.0
    analyzer_failure_threshold: int = 5
    analysis_backlog_threshold: int = 20
    cognitive_failure_rate_warning: float = 0.2
    notification_overdue_seconds: float = 900.0
    media_url_expiry_seconds: float = 86400.0
    expired_lease_grace_seconds: float = 300.0
    snapshot_cache_seconds: float = 15.0
    #: Echo user UUIDs the owner explicitly exempted from the
    #: awaiting-account-verification Ops Center warning (e.g. the owner's
    #: own canary/test account, intentionally connected without a
    #: guardian link so it can never verify). Verification itself is
    #: untouched — only the health warning is suppressed.
    verification_exempt_user_ids: frozenset[str] = frozenset()


class OpsCenterService:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: OpsCenterSettings | None = None,
        clock: Callable[[], datetime] | None = None,
        ai_runtime_config: dict[str, Any] | None = None,
        pricing: PricingService | None = None,
        excluded_chat_ids: frozenset[str] = frozenset(),
        upgrade_monitor_enabled: bool = False,
    ) -> None:
        self._upgrade_monitor_enabled = upgrade_monitor_enabled
        self._session_factory = session_factory
        self._excluded_chat_ids = excluded_chat_ids
        self._settings = settings or OpsCenterSettings()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._ai_runtime_config = ai_runtime_config or {}
        self._pricing = pricing if pricing is not None else PricingService()
        self._cache: dict[str, dict[str, Any]] = {}
        self._cache_at: dict[str, datetime] = {}
        self._cache_lock = asyncio.Lock()

    # -- query helpers ------------------------------------------------------

    async def _rows(
        self, session: AsyncSession, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        result = await session.execute(text(sql), params or {})
        return [dict(row) for row in result.mappings().all()]

    async def _one(
        self, session: AsyncSession, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        result = await session.execute(text(sql), params or {})
        return dict(result.mappings().one())

    # -- public API -----------------------------------------------------------

    async def snapshot(
        self,
        *,
        period: str = DEFAULT_PERIOD,
        provider: str = "all",
        worker_id: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        key = f"{period}|{provider}|{worker_id or ''}|{user_id or ''}"
        async with self._cache_lock:
            cached = self._cache.get(key)
            cached_at = self._cache_at.get(key)
            if (
                cached is not None
                and cached_at is not None
                and (self._clock() - cached_at).total_seconds()
                < self._settings.snapshot_cache_seconds
            ):
                return cached
        result = await self._build_snapshot(
            period=period, provider=provider, worker_id=worker_id, user_id=user_id
        )
        async with self._cache_lock:
            self._cache[key] = result
            self._cache_at[key] = self._clock()
        return result

    async def live_analyzer_queue(self) -> dict[str, Any]:
        """Current Guard chat backlog, independent of historical filters.

        The SQL reproduces guard_chat_lock._lock_key (first 15 SHA-256 hex
        digits, UTF-8). A failed lock attempt is current contention only
        while the same lock is still held, not a historic failure. The
        worker uses try-lock, so "locked" means it was skipped due to an
        occupied lock, not that a DB transaction is blocked.
        """
        now = self._clock()
        channels = ("private", "group", "newsletter")
        states = ("waiting", "processing", "locked", "retry")
        keys = (*states, "ready", "backlog", "unscheduled", "retry_due", "pending")
        counts = {channel: dict.fromkeys(keys, 0) for channel in channels}
        try:
            async with self._session_factory() as session:
                rows = await self._rows(
                    session,
                    """
                    WITH active_locks AS (
                        SELECT DISTINCT
                               (l.classid::bigint << 32) | l.objid::bigint AS lock_key,
                               a.xact_start AS acquired_since
                          FROM pg_locks l
                          LEFT JOIN pg_stat_activity a ON a.pid = l.pid
                         WHERE l.locktype = 'advisory'
                           AND l.granted AND l.mode = 'ExclusiveLock' AND l.objsubid = 1
                           AND l.database = (SELECT oid FROM pg_database
                                            WHERE datname = current_database())
                    ), classified AS (
                        SELECT CASE WHEN c.chat_id LIKE '%@newsletter' THEN 'newsletter'
                                    WHEN c.is_group THEN 'group'
                                    ELSE 'private' END AS channel,
                               CASE
                                 WHEN l.lock_key IS NOT NULL AND EXISTS (
                                     SELECT 1 FROM pipeline_events e
                                      WHERE e.pipeline = 'guard_analysis'
                                        AND e.event_name = 'guard.analysis.lock_busy'
                                        AND e.status = 'skipped'
                                        AND e.user_id_hash = c.child_user_id::text
                                        AND e.chat_id_hash = c.chat_id
                                        AND e.created_at >= l.acquired_since
                                 ) THEN 'locked'
                                 WHEN l.lock_key IS NOT NULL THEN 'processing'
                                 WHEN c.next_analysis_at IS NOT NULL
                                      AND c.next_analysis_reason IN (
                                     'analysis_failure_backoff',
                                     'incomplete_media_evidence',
                                     'awaiting_evidence_retry'
                                 ) THEN 'retry'
                                 ELSE 'waiting'
                               END AS state,
                               c.next_analysis_at, c.next_analysis_reason
                          FROM guard_chat_state c
                          LEFT JOIN active_locks l ON l.lock_key =
                              CAST(('x' || left(encode(sha256(convert_to(
                                  'guard-analysis:' || c.child_user_id::text ||
                                  ':' || c.chat_id, 'UTF8')), 'hex'), 15))
                                  AS bit(60))::bigint
                         WHERE c.activity_version > c.last_analyzed_version
                           AND c.chat_id <> ALL(CAST(:excluded AS text[]))
                    )
                    SELECT channel, state, count(*) AS count,
                           count(*) FILTER (WHERE state = 'waiting'
                               AND next_analysis_at <= :now) AS ready,
                           count(*) FILTER (WHERE state = 'waiting'
                               AND next_analysis_reason = 'bounded_batch_backlog'
                               AND next_analysis_at <= :now) AS backlog,
                           count(*) FILTER (WHERE state = 'waiting'
                               AND next_analysis_at IS NULL) AS unscheduled,
                           count(*) FILTER (WHERE state = 'retry'
                               AND next_analysis_at <= :now) AS retry_due
                      FROM classified GROUP BY channel, state
                    """,
                    {"now": now, "excluded": sorted(self._excluded_chat_ids)},
                )
        except Exception:
            _logger.exception("live analyzer queue query failed")
            return {"available": False, "generated_at": now.isoformat()}
        for row in rows:
            channel_counts = counts[row["channel"]]
            channel_counts[row["state"]] = row["count"]
            channel_counts["pending"] += row["count"]
            for key in ("ready", "backlog", "unscheduled", "retry_due"):
                channel_counts[key] += row[key]
        return {
            "available": True,
            "generated_at": now.isoformat(),
            "channels": counts,
            "total": {
                key: sum(counts[channel][key] for channel in channels) for key in keys
            },
        }

    async def user_detail(self, user_id: str) -> dict[str, Any]:
        """Per-user drill-down (operational detail, no raw message content)."""
        now = self._clock()
        since = now - timedelta(days=7)
        async with self._session_factory() as session:
            user = await self._user_row(session, user_id)
            if user is None:
                return {"available": False, "reason": "user not found"}
            return {
                "available": True,
                "user": user,
                "connections": await self._connections_for_user(session, user_id),
                "messages_7d": await self._user_messages(session, user_id, since),
                "inbox": await self._user_inbox(session, user_id),
                "analyses_7d": await self._user_analyses(session, user_id, since),
                "notifications_7d": await self._user_notifications(
                    session, user_id, since
                ),
            }

    async def ai_execution_history(
        self,
        *,
        period: str = DEFAULT_PERIOD,
        component: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        status: str | None = None,
        error_type: str | None = None,
        limit: int = 50,
        before_created_at: datetime | None = None,
        before_id: str | None = None,
    ) -> dict[str, Any]:
        """Return a bounded, privacy-safe page of recorded provider attempts."""
        now = self._clock()
        since = now - timedelta(
            seconds=PERIOD_SECONDS.get(period, PERIOD_SECONDS[DEFAULT_PERIOD])
        )
        limit = min(max(limit, 1), 100)
        async with self._session_factory() as session:
            rows = await self._rows(
                session,
                """
                SELECT invocation_id::text AS execution_id, created_at,
                       operation AS component, provider, model, status,
                       duration_ms, prompt_tokens, completion_tokens,
                       cached_tokens, total_tokens, estimated_cost_usd,
                       cost_source, price_version, error_type
                  FROM ai_usage_events
                 WHERE created_at >= :since
                   AND (CAST(:component AS text) IS NULL OR operation = :component)
                   AND (CAST(:provider AS text) IS NULL OR provider = :provider)
                   AND (CAST(:model AS text) IS NULL OR model = :model)
                   AND (CAST(:status AS text) IS NULL OR status = :status)
                   AND (CAST(:error_type AS text) IS NULL OR error_type = :error_type)
                   AND (CAST(:before_created_at AS timestamptz) IS NULL
                        OR (created_at, invocation_id) <
                           (:before_created_at, CAST(:before_id AS uuid)))
                 ORDER BY created_at DESC, invocation_id DESC
                 LIMIT :limit
                """,
                {
                    "since": since,
                    "component": component,
                    "provider": provider,
                    "model": model,
                    "status": status,
                    "error_type": error_type,
                    "before_created_at": before_created_at,
                    "before_id": before_id,
                    "limit": limit + 1,
                },
            )
        has_more = len(rows) > limit
        rows = rows[:limit]
        for row in rows:
            row["created_at"] = row["created_at"].isoformat()
            if row["estimated_cost_usd"] is not None:
                row["estimated_cost_usd"] = float(row["estimated_cost_usd"])
        next_cursor = None
        if has_more and rows:
            last = rows[-1]
            next_cursor = {
                "created_at": last["created_at"],
                "id": last["execution_id"],
            }
        return {
            "available": True,
            "period": period if period in PERIOD_SECONDS else DEFAULT_PERIOD,
            "items": rows,
            "next_cursor": next_cursor,
            "unavailable_fields": [
                "assessment decision and ID: no invocation-to-assessment link",
                "prompt version: not linked to the billable invocation",
                "judge verdict: not joined to the billable invocation",
                "failure details: raw provider error text is withheld",
                "LangSmith link: no local trace link is persisted for provider attempts",
            ],
        }

    # -- snapshot assembly ------------------------------------------------------

    async def _build_snapshot(
        self,
        *,
        period: str,
        provider: str,
        worker_id: str | None,
        user_id: str | None,
    ) -> dict[str, Any]:
        now = self._clock()
        since = period_since(period, now)
        seconds: int | None = (
            int((now - since).total_seconds())
            if period == PERIOD_TODAY
            else PERIOD_SECONDS.get(period, PERIOD_SECONDS[DEFAULT_PERIOD])
        )
        if period == PERIOD_ALL:
            seconds = None
        sections: dict[str, Any] = {}

        async with self._session_factory() as session:
            for name, builder, kwargs in (
                ("providers", self._providers, {}),
                (
                    "waha_infrastructure",
                    self._waha_infrastructure,
                    {"worker_id": worker_id},
                ),
                (
                    "waha_delivery",
                    self._waha_delivery,
                    {"worker_id": worker_id},
                ),
                ("users", self._users_section, {"user_id": user_id}),
                ("ingestion", self._ingestion, {}),
                ("media", self._media, {}),
                ("guard_analysis", self._guard_analysis, {}),
                ("newsletter_v2", self._newsletter_v2, {}),
                ("notifications", self._notifications, {}),
                ("management", self._management, {}),
                ("ai_costs", self._ai_costs, {}),
            ):
                try:
                    sections[name] = await builder(session, since, now, **kwargs)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # Roll back so one failing query cannot poison the
                    # session for the remaining sections (a Postgres error
                    # aborts the transaction until rollback).
                    try:
                        await session.rollback()
                    except Exception:  # noqa: BLE001, S110 — best-effort
                        pass
                    _logger.exception("ops center section failed section=%s", name)
                    sections[name] = {"available": False, "error": type(exc).__name__}

        if self._upgrade_monitor_enabled:
            from echo_v2.persistence.postgres_waha_upgrade_monitor import (
                read_upgrade_checks,
            )

            try:
                async with self._session_factory() as session:
                    sections["waha_upgrade_monitor"] = await read_upgrade_checks(
                        session, since
                    )
            except Exception as exc:
                _logger.exception("WAHA upgrade monitor snapshot failed")
                sections["waha_upgrade_monitor"] = {
                    "available": False,
                    "error": type(exc).__name__,
                }

        sections["overview"] = self._overview(sections)
        return {
            "generated_at": now.isoformat(),
            "period": period if period in SUPPORTED_PERIODS else DEFAULT_PERIOD,
            "period_seconds": seconds,
            "filters": {
                "provider": provider,
                "worker_id": worker_id,
                "user_id": user_id,
            },
            "settings": {
                "waha_heartbeat_timeout_seconds": (
                    self._settings.waha_heartbeat_timeout_seconds
                ),
                "waha_message_max_attempts": self._settings.waha_message_max_attempts,
                "waha_command_max_attempts": self._settings.waha_command_max_attempts,
                "baileys_message_max_attempts": (
                    self._settings.baileys_message_max_attempts
                ),
            },
            "ai_runtime_config": self._ai_runtime_config,
            "sections": sections,
        }

    # -- overview ----------------------------------------------------------------

    def _overview(self, sections: dict[str, Any]) -> dict[str, Any]:
        providers = sections.get("providers") or {}
        waha = sections.get("waha_infrastructure") or {}
        ingestion = sections.get("ingestion") or {}
        guard = sections.get("guard_analysis") or {}
        notifications = sections.get("notifications") or {}
        costs = sections.get("ai_costs") or {}
        connection_summary = providers.get("connection_summary", {})
        inbox = ingestion.get("waha_inbox", {}).get("current", {})
        baileys = ingestion.get("baileys_inbox", {}).get("current", {})
        worker_summary = waha.get("worker_summary", {})

        def _opt(value: Any) -> int | None:
            return value if value is not None else None

        return {
            "available": providers.get("available", False),
            # Current-state counters
            "monitored_users": connection_summary.get("total_users"),
            "connected_users": connection_summary.get("connected"),
            "disconnected_users": connection_summary.get("disconnected"),
            "pairing_required_users": connection_summary.get("pairing_required"),
            "stale_status_users": connection_summary.get("stale"),
            "healthy_workers": worker_summary.get("healthy"),
            "unavailable_workers": (
                (worker_summary.get("offline") or 0)
                + (worker_summary.get("degraded") or 0)
                if waha.get("available")
                else None
            ),
            # Windowed counters (selected period)
            "messages_received_period": providers.get("messages_period", {}).get(
                "total"
            ),
            "guard_analyses_committed_period": (
                (guard.get("security", {}).get("committed") or 0)
                + (guard.get("exposure", {}).get("committed") or 0)
                if guard.get("available")
                else None
            ),
            "notifications_sent_period": notifications.get("summary", {}).get("sent"),
            "notifications_failed_period": notifications.get("summary", {}).get(
                "failed"
            ),
            "estimated_ai_cost_period": costs.get("overview", {}).get("total_cost_usd"),
            # Current backlog (always live)
            "messages_pending_processing": (
                _opt(
                    (inbox.get("pending") or 0)
                    + (inbox.get("failed_retryable") or 0)
                    + (inbox.get("processing") or 0)
                    + (baileys.get("unprocessed") or 0)
                )
                if ingestion.get("available")
                else None
            ),
            "messages_failed_exhausted": (
                _opt(
                    (inbox.get("failed_exhausted") or 0)
                    + (baileys.get("failed_exhausted") or 0)
                )
                if ingestion.get("available")
                else None
            ),
            "overdue_guard_chats": guard.get("scheduled", {}).get("overdue"),
        }

    # -- provider health -----------------------------------------------------------

    async def _providers(
        self, session: AsyncSession, since: datetime, now: datetime
    ) -> dict[str, Any]:
        rows = await self._rows(
            session,
            """
            SELECT c.provider,
                   count(*) AS assigned,
                   count(DISTINCT c.user_id) AS users,
                   count(*) FILTER (WHERE c.connection_status = 'connected')
                       AS connected,
                   count(*) FILTER (WHERE c.connection_status = 'pairing_required')
                       AS pairing_required,
                   count(*) FILTER (WHERE c.connection_status IN
                       ('provisioning', 'connecting')) AS provisioning,
                   count(*) FILTER (WHERE c.connection_status IN
                       ('degraded', 'blocked', 'suspended', 'unknown'))
                       AS degraded_or_blocked,
                   count(*) FILTER (WHERE c.updated_at < :stale_cutoff
                       AND c.connection_status <> 'connected') AS stale,
                   max(c.updated_at) AS last_status_change
              FROM whatsapp_connections c
             GROUP BY c.provider
             ORDER BY c.provider
            """,
            {"stale_cutoff": now - timedelta(hours=1)},
        )
        msg_rows = await self._rows(
            session,
            """
            SELECT conn.provider,
                   count(*) AS messages,
                   count(*) FILTER (WHERE m.direction = 'inbound') AS incoming,
                   count(*) FILTER (WHERE m.direction = 'outbound') AS phone_sent,
                   count(*) FILTER (WHERE m.chat_id LIKE '%@g.us') AS group_messages,
                   count(*) FILTER (WHERE m.chat_id NOT LIKE '%@g.us')
                       AS private_messages,
                   max(m.timestamp) AS last_whatsapp_at,
                   max(m.created_at) AS last_ingested_at,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (m.created_at - m.timestamp)))
                       AS device_to_ingest_p50_s,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (m.created_at - m.timestamp)))
                       AS device_to_ingest_p95_s
              FROM messages m
              JOIN whatsapp_connections conn ON conn.id = m.connection_id
             WHERE m.created_at >= :since
             GROUP BY conn.provider
            """,
            {"since": since},
        )
        by_provider = {row["provider"]: row for row in msg_rows}
        waha_backlog = await self._waha_inbox_current(session)
        baileys_backlog = await self._baileys_backlog(session)

        providers = []
        for row in rows:
            provider = row["provider"]
            messages = by_provider.get(provider, {})
            backlog = (
                waha_backlog
                if provider == "waha"
                else baileys_backlog
                if provider == "baileys"
                else None
            )
            providers.append(
                {
                    "provider": provider,
                    "assigned_connections": row["assigned"],
                    "users": row["users"],
                    "connected": row["connected"],
                    "pairing_required": row["pairing_required"],
                    "provisioning": row["provisioning"],
                    "degraded_or_blocked": row["degraded_or_blocked"],
                    "stale": row["stale"],
                    "last_status_change": row["last_status_change"],
                    "messages_period": messages.get("messages"),
                    "incoming_period": messages.get("incoming"),
                    "phone_sent_period": messages.get("phone_sent"),
                    "group_messages_period": messages.get("group_messages"),
                    "private_messages_period": messages.get("private_messages"),
                    "last_whatsapp_at": messages.get("last_whatsapp_at"),
                    "last_ingested_at": messages.get("last_ingested_at"),
                    "device_to_ingest_p50_s": messages.get("device_to_ingest_p50_s"),
                    "device_to_ingest_p95_s": messages.get("device_to_ingest_p95_s"),
                    "pending_backlog": backlog.get("pending") if backlog else None,
                    "failed_backlog": (
                        (backlog.get("failed_retryable") or 0)
                        + (backlog.get("failed_exhausted") or 0)
                        if backlog
                        else None
                    ),
                    "oldest_pending_at": (
                        backlog.get("oldest_pending_at") if backlog else None
                    ),
                }
            )
        summary = {
            key: sum(row[key] or 0 for row in rows)
            for key in ("assigned", "connected", "pairing_required", "stale")
        }
        summary["disconnected"] = sum(
            (row["degraded_or_blocked"] or 0) + (row["provisioning"] or 0)
            for row in rows
        )
        summary["total_users"] = sum(row["users"] or 0 for row in rows)
        return {
            "available": True,
            "providers": providers,
            "connection_summary": summary,
            "messages_period": {
                "total": sum(row["messages"] or 0 for row in msg_rows),
                "incoming": sum(row["incoming"] or 0 for row in msg_rows),
                "phone_sent": sum(row["phone_sent"] or 0 for row in msg_rows),
            },
            "provider_neutrality_note": (
                "Backlog semantics differ per provider: WAHA counts its own "
                "inbox rows, Baileys counts the connector inbox. Missing "
                "values are N/A, not zero. Message volume alone says "
                "nothing about reliability."
            ),
        }

    async def _waha_inbox_current(self, session: AsyncSession) -> dict[str, Any]:
        return await self._one(
            session,
            """
            SELECT count(*) FILTER (WHERE status = 'pending') AS pending,
                   count(*) FILTER (WHERE status = 'failed'
                       AND attempt_count < :max_attempts) AS failed_retryable,
                   count(*) FILTER (WHERE status = 'failed'
                       AND attempt_count >= :max_attempts) AS failed_exhausted,
                   count(*) FILTER (WHERE status = 'processing') AS processing,
                   min(first_received_at) FILTER (
                       WHERE status IN ('pending', 'failed')) AS oldest_pending_at
              FROM waha_event_inbox
            """,
            {"max_attempts": self._settings.waha_message_max_attempts},
        )

    async def _baileys_backlog(self, session: AsyncSession) -> dict[str, Any]:
        try:
            return await self._one(
                session,
                """
                SELECT count(*) FILTER (WHERE processed_at IS NULL
                       AND event_type = 'message') AS pending,
                       0 AS failed_retryable,
                       count(*) FILTER (EXISTS (
                           SELECT 1 FROM baileys_connector_event_processing p
                            WHERE p.inbox_id = whatsapp_connector.event_inbox.id
                              AND p.status = 'failed'
                              AND p.attempt_count >= :max_attempts))
                           AS failed_exhausted,
                       min(received_at) FILTER (WHERE processed_at IS NULL)
                           AS oldest_pending_at
                  FROM whatsapp_connector.event_inbox
                 WHERE received_at >= now() - interval '30 days'
                """,
                {"max_attempts": self._settings.baileys_message_max_attempts},
            )
        except Exception as exc:  # noqa: BLE001 — optional connector schema
            _logger.warning(
                "baileys connector inbox unavailable error=%s", type(exc).__name__
            )
            try:
                await session.rollback()
            except Exception:  # noqa: BLE001, S110 — best-effort
                pass
            return {
                "pending": None,
                "failed_retryable": None,
                "failed_exhausted": None,
                "oldest_pending_at": None,
            }

    # -- WAHA infrastructure ----------------------------------------------------------

    async def _waha_infrastructure(
        self,
        session: AsyncSession,
        since: datetime,
        now: datetime,
        *,
        worker_id: str | None = None,
    ) -> dict[str, Any]:
        worker_rows = await self._rows(
            session,
            """
            SELECT w.worker_id, w.region, w.max_sessions, w.active_sessions,
                   w.agent_version, w.health, w.last_seen_at,
                   w.first_registered_at, w.pending, w.management_protocol,
                   w.resources, w.resources_observed_at,
                   w.delivery, w.delivery_observed_at,
                   EXTRACT(EPOCH FROM (now() - w.last_seen_at))
                       AS heartbeat_age_seconds
              FROM waha_workers w
             WHERE (CAST(:worker_id AS text) IS NULL OR w.worker_id = :worker_id)
             ORDER BY w.worker_id
            """,
            {"worker_id": worker_id},
        )
        assigned_rows = await self._rows(
            session,
            """
            SELECT worker_id, count(*) AS assigned,
                   count(*) FILTER (WHERE pending_effect IS NOT NULL)
                       AS pending_effects
              FROM waha_sessions
             GROUP BY worker_id
            """,
        )
        assigned_by_worker = {row["worker_id"]: row for row in assigned_rows}
        command_rows = await self._rows(
            session,
            """
            SELECT worker_id,
                   count(*) FILTER (WHERE status = 'pending') AS pending,
                   count(*) FILTER (WHERE status = 'claimed') AS claimed,
                   count(*) FILTER (WHERE status = 'claimed'
                       AND lease_expires_at < now()) AS expired_leases,
                   count(*) FILTER (WHERE status = 'failed') AS failed,
                   count(*) FILTER (WHERE status = 'completed') AS completed,
                   min(created_at) FILTER (WHERE status IN ('pending', 'claimed'))
                       AS oldest_outstanding_at
              FROM waha_commands
             GROUP BY worker_id
            """,
        )
        commands_by_worker = {row["worker_id"]: row for row in command_rows}

        workers = []
        for row in worker_rows:
            wid = row["worker_id"]
            assigned_sessions = int(assigned_by_worker.get(wid, {}).get("assigned", 0))
            cmd = commands_by_worker.get(wid, {})
            heartbeat_age = row["heartbeat_age_seconds"]
            available = (
                heartbeat_age is not None
                and heartbeat_age <= self._settings.waha_heartbeat_timeout_seconds
            )
            # Worker health states: offline = stale Echo-side heartbeat
            # (availability is heartbeat freshness only — an agent whose
            # batch POSTs Echo rejects keeps heartbeating and is never
            # offline); healthy/degraded/starting come from the agent's
            # worker dimension (agent 1.1: process + local WAHA API +
            # session storage, never Echo POST outcomes). "unknown" is the
            # assignment view (a session's worker missing from the
            # registry) — see the users section.
            derived = (
                "healthy"
                if available and row["health"] == "ok"
                else "offline"
                if not available
                else "degraded"
                if row["health"] == "degraded"
                else "starting"
            )
            delivery = row["delivery"] or None
            delivery_state, delivery_reason = classify_agent_delivery(delivery)
            workers.append(
                {
                    "worker_id": wid,
                    "region": row["region"],
                    "agent_version": row["agent_version"],
                    "management_protocol": row["management_protocol"],
                    "management_capable": row["management_protocol"] >= 1,
                    "reported_health": row["health"],
                    "derived_availability": derived,
                    "heartbeat_age_seconds": heartbeat_age,
                    "first_registered_at": row["first_registered_at"],
                    "max_sessions": row["max_sessions"],
                    "assigned_sessions": assigned_sessions,
                    "reported_active_sessions": row["active_sessions"],
                    "capacity_utilization": (
                        round(assigned_sessions / row["max_sessions"], 3)
                        if row["max_sessions"]
                        else None
                    ),
                    "session_count_mismatch": (
                        abs(assigned_sessions - row["active_sessions"])
                        if row["active_sessions"] is not None
                        else None
                    ),
                    "reported_pending_backlog": row["pending"],
                    "pending_commands": cmd.get("pending", 0),
                    "claimed_commands": cmd.get("claimed", 0),
                    "expired_command_leases": cmd.get("expired_leases", 0),
                    "failed_commands": cmd.get("failed", 0),
                    "completed_commands": cmd.get("completed", 0),
                    "oldest_outstanding_command_at": cmd.get("oldest_outstanding_at"),
                    "sessions_with_pending_effects": assigned_by_worker.get(
                        wid, {}
                    ).get("pending_effects", 0),
                    "resources": row["resources"],
                    "resources_observed_at": row["resources_observed_at"],
                    "resources_available": row["resources"] is not None,
                    # Agent 1.1 delivery dimension — independent of worker
                    # health; NULL (no telemetry) stays unknown, never
                    # healthy and never zero.
                    "delivery_available": delivery is not None,
                    "delivery_state": delivery_state,
                    "delivery_reason": delivery_reason,
                    "delivery_pending": (delivery or {}).get("pending"),
                    "delivery_parked": (delivery or {}).get("parked"),
                    "delivery_oldest_pending_age_s": (delivery or {}).get(
                        "oldest_pending_age_s"
                    ),
                    "delivery_last_delivered_at": (delivery or {}).get(
                        "last_delivered_at"
                    ),
                    "delivery_consecutive_failed_cycles": (delivery or {}).get(
                        "consecutive_failed_cycles"
                    ),
                    "delivery_observed_at": row["delivery_observed_at"],
                }
            )

        eligible = [
            w
            for w in workers
            if w["derived_availability"] == "healthy" and w["management_capable"]
        ]
        summary = {
            "registered": len(workers),
            "healthy": sum(
                1 for w in workers if w["derived_availability"] == "healthy"
            ),
            "starting": sum(
                1 for w in workers if w["derived_availability"] == "starting"
            ),
            "degraded": sum(
                1 for w in workers if w["derived_availability"] == "degraded"
            ),
            "offline": sum(
                1 for w in workers if w["derived_availability"] == "offline"
            ),
            "management_capable": sum(1 for w in workers if w["management_capable"]),
            "eligible_capacity": sum(w["max_sessions"] for w in eligible),
            "assigned_sessions": sum(w["assigned_sessions"] for w in eligible),
            "eligible_workers": len(eligible),
        }
        summary["remaining_capacity"] = max(
            0, summary["eligible_capacity"] - summary["assigned_sessions"]
        )
        summary["capacity_exhausted"] = (
            summary["eligible_workers"] > 0 and summary["remaining_capacity"] == 0
        )
        session_failures = await self._waha_session_failures(session, since, now)
        connecting = await self._waha_connecting_sessions(session, now)
        return {
            "available": True,
            "worker_summary": summary,
            "workers": workers,
            "session_failures": session_failures,
            "connecting_sessions": connecting,
            "notes": {
                "assigned_vs_reported": (
                    "Echo-assigned session count (waha_sessions) is "
                    "authoritative for allocation; agent-reported active "
                    "sessions is observational. Significant mismatches are "
                    "highlighted."
                ),
                "resources": (
                    "Resource metrics come from the optional agent "
                    "registration contract; missing telemetry shows N/A "
                    "and is not itself a health issue (unknown, not "
                    "critical)."
                ),
                "session_failures": (
                    "Classified WhatsApp session failures "
                    "(WAHA_FAILURE_CLASSIFICATION_ENABLED). Active = no "
                    "WORKING observed since the failure; recovered = a "
                    "WORKING was observed (actual recovery — superseded "
                    "records, where a newer failure continued the downtime, "
                    "are listed separately). SELF_RECOVERABLE interruptions "
                    "never reach this table — they surface as "
                    "connecting-state downtime below."
                ),
                "connecting_sessions": (
                    "Sessions in connecting state (whatsmeow "
                    "auto-reconnect in progress — SELF_RECOVERABLE "
                    "downtime). Stale = connecting longer than "
                    "WAHA_CONNECTING_STALE_SECONDS."
                ),
                "worker_health": (
                    "Worker health: offline = stale heartbeat (availability "
                    "is heartbeat freshness only — an agent whose batches "
                    "Echo rejects keeps heartbeating and is never offline); "
                    "healthy/degraded/starting = the agent's worker "
                    "dimension (process + local WAHA API + storage, agent "
                    "1.1: never derived from Echo batch POST outcomes); "
                    "unknown = a session's worker missing from the "
                    "registry (shown per user)."
                ),
                "delivery": (
                    "Delivery health is an independent dimension (agent "
                    "1.1 heartbeat); workers without the telemetry show "
                    "unknown, never healthy. See the WAHA delivery panel."
                ),
            },
        }

    async def _waha_delivery(
        self,
        session: AsyncSession,
        since: datetime,
        now: datetime,
        *,
        worker_id: str | None = None,
    ) -> dict[str, Any]:
        """Agent-reported delivery health (worker → Echo message delivery).

        The agent 1.1 heartbeat carries fleet + per-session delivery
        metrics independently of worker health and of Echo-side inbox
        processing. This section lists every session the workers know
        about (assigned Echo sessions AND unassigned sessions living on
        a worker — e.g. a manually linked session before its assignment
        row exists) plus every Echo assignment whose delivery telemetry
        is missing (explicitly unknown). Recovered historical retries are
        reported but never as active problems; idle sessions (no
        attempts, nothing pending) are healthy — message inactivity is
        not a delivery failure.
        """
        worker_rows = await self._rows(
            session,
            """
            SELECT worker_id, agent_version, delivery, delivery_observed_at
              FROM waha_workers
             WHERE (CAST(:worker_id AS text) IS NULL OR worker_id = :worker_id)
             ORDER BY worker_id
            """,
            {"worker_id": worker_id},
        )
        assignment_rows = await self._rows(
            session,
            """
            SELECT s.session_name, s.worker_id, s.user_id::text AS user_id,
                   u.first_name, u.phone_number
              FROM waha_sessions s
              JOIN users u ON u.id = s.user_id
             WHERE (CAST(:worker_id AS text) IS NULL OR s.worker_id = :worker_id)
            """,
            {"worker_id": worker_id},
        )
        assignments = {row["session_name"]: row for row in assignment_rows}

        sessions: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for worker in worker_rows:
            delivery = worker["delivery"] or None
            if delivery is None:
                continue
            for name, record in (delivery.get("sessions") or {}).items():
                key = (worker["worker_id"], name)
                seen.add(key)
                assignment = assignments.get(name)
                state, reason = classify_agent_delivery(record)
                sessions.append(
                    {
                        "session": name,
                        "worker_id": worker["worker_id"],
                        "user_id": assignment["user_id"] if assignment else None,
                        "display_name": (
                            assignment["first_name"]
                            or _mask_phone(assignment["phone_number"])
                            if assignment
                            else None
                        ),
                        "assigned": assignment is not None,
                        "state": state,
                        "reason": reason,
                        **{
                            field: record.get(field)
                            for field in (
                                "pending",
                                "parked",
                                "oldest_pending_age_s",
                                "last_delivered_at",
                                "consecutive_failed_cycles",
                                "attempted",
                                "acked",
                                "scan_error",
                            )
                        },
                    }
                )
        # Echo assignments with no worker-reported record: explicitly
        # unknown (never healthy, never zero) — covers agents that do
        # not report delivery and sessions whose worker lost the local
        # session DB.
        for name, assignment in assignments.items():
            key = (assignment["worker_id"], name)
            if key in seen:
                continue
            sessions.append(
                {
                    "session": name,
                    "worker_id": assignment["worker_id"],
                    "user_id": assignment["user_id"],
                    "display_name": (
                        assignment["first_name"]
                        or _mask_phone(assignment["phone_number"])
                    ),
                    "assigned": True,
                    "state": "unknown",
                    "reason": "no delivery record from the assigned worker",
                    "pending": None,
                    "parked": None,
                    "oldest_pending_age_s": None,
                    "last_delivered_at": None,
                    "consecutive_failed_cycles": None,
                    "attempted": None,
                    "acked": None,
                    "scan_error": None,
                }
            )
        sessions.sort(key=lambda item: (item["state"] != "terminal", item["session"]))

        fleet = [
            {
                "worker_id": worker["worker_id"],
                "agent_version": worker["agent_version"],
                "state": classify_agent_delivery(worker["delivery"] or None)[0],
                **{
                    field: (worker["delivery"] or {}).get(field)
                    for field in (
                        "pending",
                        "parked",
                        "oldest_pending_age_s",
                        "last_delivered_at",
                        "consecutive_failed_cycles",
                        "attempted",
                        "acked",
                        "failures",
                    )
                },
                "delivery_observed_at": worker["delivery_observed_at"],
            }
            for worker in worker_rows
        ]
        by_state: dict[str, int] = {}
        for item in sessions:
            by_state[item["state"]] = by_state.get(item["state"], 0) + 1
        return {
            "available": True,
            "fleet": fleet,
            "sessions": sessions,
            "summary": {
                "workers_reporting_delivery": sum(
                    1 for worker in worker_rows if worker["delivery"] is not None
                ),
                "workers_registered": len(worker_rows),
                "sessions_total": len(sessions),
                "sessions_by_state": by_state,
                "unassigned_sessions": sum(
                    1 for item in sessions if not item["assigned"]
                ),
            },
            "notes": (
                "Agent 1.1 delivery telemetry: an independent dimension "
                "from worker health and from Echo-side inbox processing. "
                "terminal = parked messages the agent will not retry "
                "(operator intervention); retrying = temporary retries in "
                "progress; recovered = historical retries that got through "
                "(informational, never an active problem); unknown = no "
                "telemetry (pre-1.1 agents or a session its worker does "
                "not report) — never assumed healthy or zero. Idle "
                "sessions are healthy: message inactivity is not a "
                "delivery failure. No message content, identifiers or "
                "credentials are included."
            ),
        }

    async def _waha_session_failures(
        self, session: AsyncSession, since: datetime, now: datetime
    ) -> dict[str, Any]:
        """Classified session failures: active + recently recovered.

        Active failures (recovered_at IS NULL) are the operational to-do
        list; recovered ones inside the reporting window show the
        downtime duration (recovered_at - occurred_at) for
        after-the-fact review. Correlation columns (worker, agent
        version, event) support grouping worker-wide or version-wide
        outages instead of per-session incident noise.
        """
        active_rows = await self._rows(
            session,
            """
            SELECT f.session_name, f.worker_id, f.event_type, f.error_code,
                   f.expire_seconds, f.reason, f.category, f.occurred_at,
                   EXTRACT(EPOCH FROM (:now - f.occurred_at))
                       AS age_seconds,
                   w.agent_version,
                   s.user_id::text AS user_id,
                   u.first_name, u.phone_number
              FROM waha_session_failures f
              LEFT JOIN waha_workers w ON w.worker_id = f.worker_id
              LEFT JOIN waha_sessions s ON s.session_name = f.session_name
              LEFT JOIN users u ON u.id = s.user_id
             WHERE f.recovered_at IS NULL
             ORDER BY f.occurred_at
            """,
            {"now": now},
        )
        recovered_rows = await self._rows(
            session,
            """
            SELECT f.session_name, f.worker_id, f.event_type, f.error_code,
                   f.category, f.occurred_at, f.recovered_at, f.resolution,
                   EXTRACT(EPOCH FROM (f.recovered_at - f.occurred_at))
                       AS downtime_seconds
              FROM waha_session_failures f
             WHERE f.recovered_at IS NOT NULL AND f.recovered_at >= :since
               AND f.resolution = 'recovered'
             ORDER BY f.recovered_at DESC
             LIMIT 200
            """,
            {"since": since},
        )
        superseded_rows = await self._rows(
            session,
            """
            SELECT f.session_name, f.worker_id, f.event_type, f.category,
                   f.occurred_at, f.recovered_at AS superseded_at
              FROM waha_session_failures f
             WHERE f.recovered_at IS NOT NULL AND f.recovered_at >= :since
               AND f.resolution = 'superseded'
             ORDER BY f.recovered_at DESC
             LIMIT 200
            """,
            {"since": since},
        )
        active = [
            {
                "session": row["session_name"],
                "worker_id": row["worker_id"],
                "agent_version": row["agent_version"],
                "event": row["event_type"] or None,
                "error_code": row["error_code"],
                "expire_seconds": row["expire_seconds"],
                "reason": row["reason"],
                "category": row["category"],
                "occurred_at": row["occurred_at"],
                "age_seconds": row["age_seconds"],
                "required_action": _WAHA_FAILURE_ACTIONS.get(
                    row["category"], "investigate"
                ),
                # User attribution through the durable session assignment
                # (a session on a worker without an assignment row stays
                # unattributed — never guessed).
                "user_id": row["user_id"],
                "display_name": (
                    row["first_name"] or _mask_phone(row["phone_number"])
                    if row["user_id"]
                    else None
                ),
            }
            for row in active_rows
        ]
        recovered = [
            {
                "session": row["session_name"],
                "worker_id": row["worker_id"],
                "event": row["event_type"] or None,
                "error_code": row["error_code"],
                "category": row["category"],
                "occurred_at": row["occurred_at"],
                "recovered_at": row["recovered_at"],
                "downtime_seconds": row["downtime_seconds"],
            }
            for row in recovered_rows
        ]
        superseded = [
            {
                "session": row["session_name"],
                "worker_id": row["worker_id"],
                "event": row["event_type"] or None,
                "category": row["category"],
                "occurred_at": row["occurred_at"],
                "superseded_at": row["superseded_at"],
            }
            for row in superseded_rows
        ]
        by_category: dict[str, int] = {}
        for item in active:
            by_category[item["category"]] = by_category.get(item["category"], 0) + 1
        return {
            "active": active,
            "recovered": recovered,
            "superseded": superseded,
            "active_by_category": by_category,
        }

    async def _waha_connecting_sessions(
        self, session: AsyncSession, now: datetime
    ) -> dict[str, Any]:
        """SELF_RECOVERABLE downtime in progress (connecting sessions).

        whatsmeow auto-reconnects through EOF / resets / stream 503
        without ever producing a FAILED status — the only visible
        symptom is a session stuck in connecting. Sessions connecting
        longer than the staleness threshold are escalated here.
        """
        stale_seconds = self._settings.waha_connecting_stale_seconds
        rows = await self._rows(
            session,
            """
            SELECT s.session_name, s.worker_id, s.last_status_at,
                   EXTRACT(EPOCH FROM (:now - s.last_status_at))
                       AS connecting_seconds,
                   s.user_id::text AS user_id,
                   s.last_working_at,
                   u.first_name, u.phone_number
              FROM waha_sessions s
              LEFT JOIN users u ON u.id = s.user_id
             WHERE s.status = 'connecting' AND s.last_status_at IS NOT NULL
             ORDER BY s.last_status_at
            """,
            {"now": now},
        )
        items = [
            {
                "session": row["session_name"],
                "worker_id": row["worker_id"],
                "connecting_seconds": row["connecting_seconds"],
                "since": row["last_status_at"],
                "stale": (
                    row["connecting_seconds"] is not None
                    and row["connecting_seconds"] > stale_seconds
                ),
                # The same ever_connected evidence the lifecycle
                # classification uses: a session that has verifiably
                # WORKED before is reconnecting; one that never did is
                # still onboarding.
                "established": row["last_working_at"] is not None,
                "user_id": row["user_id"],
                "display_name": (
                    row["first_name"] or _mask_phone(row["phone_number"])
                    if row["user_id"]
                    else None
                ),
            }
            for row in rows
        ]
        return {
            "sessions": items,
            "stale_count": sum(1 for item in items if item["stale"]),
            "stale_threshold_seconds": stale_seconds,
        }

    # -- per-user monitoring health ------------------------------------------------------

    async def _users_section(
        self,
        session: AsyncSession,
        since: datetime,
        now: datetime,
        *,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        connections = await self._rows(
            session,
            """
            SELECT c.id, c.user_id::text AS user_id, c.provider,
                   c.provider_connection_id, c.connection_status,
                   c.provider_raw_status, c.updated_at, c.created_at,
                   c.last_authenticated_at, u.phone_number, u.first_name
              FROM whatsapp_connections c
              JOIN users u ON u.id = c.user_id
             WHERE (CAST(:user_id AS text) IS NULL OR c.user_id::text = :user_id)
             ORDER BY c.updated_at DESC
            """,
            {"user_id": user_id},
        )
        msg_stats = {
            row["user_id"]: row
            for row in await self._rows(
                session,
                """
                SELECT m.user_id::text AS user_id, count(*) AS messages,
                       count(*) FILTER (WHERE m.direction = 'inbound')
                           AS incoming,
                       count(*) FILTER (WHERE m.direction = 'outbound')
                           AS phone_sent,
                       count(*) FILTER (WHERE m.chat_id LIKE '%@g.us')
                           AS group_messages,
                       max(m.timestamp) AS last_whatsapp_at,
                       max(m.created_at) AS last_ingested_at
                  FROM messages m
                 WHERE m.created_at >= :since
                 GROUP BY m.user_id
                """,
                {"since": since},
            )
        }
        media_stats = {
            row["user_id"]: row
            for row in await self._rows(
                session,
                """
                SELECT m.user_id::text AS user_id,
                       count(*) FILTER (WHERE m.message_type IN
                           ('image', 'video', 'audio', 'document'))
                           AS media_discovered,
                       count(*) FILTER (WHERE EXISTS (
                           SELECT 1 FROM message_enrichments e
                            WHERE e.message_id = m.id
                              AND e.status = 'completed')) AS media_enriched,
                       count(*) FILTER (WHERE EXISTS (
                           SELECT 1 FROM message_enrichments e
                            WHERE e.message_id = m.id
                              AND e.status IN ('failed', 'terminal')))
                           AS media_failed
                  FROM messages m
                 WHERE m.created_at >= :since
                 GROUP BY m.user_id
                """,
                {"since": since},
            )
        }
        inbox_stats = await self._waha_inbox_by_session(session)
        session_rows = await self._rows(
            session,
            """
            SELECT s.session_name, s.user_id::text AS user_id, s.worker_id,
                   s.status AS session_status, s.raw_status, s.last_status_at,
                   s.last_working_at, s.account_phone, s.account_identity_at,
                   s.created_at AS allocated_at
              FROM waha_sessions s
            """,
        )
        # Connection liveness, independent of the selected display window:
        # a message with a DEVICE timestamp within the configured freshness
        # threshold corroborates that CONNECTION's event-driven socket
        # status. Keyed per connection and using the device timestamp —
        # never the ingestion time — so historical syncs (old messages
        # ingested recently), delayed ingestion and messages from ANOTHER
        # connection of the same user can never falsely establish current
        # socket liveness. Absence of activity is NOT evidence of a
        # failure (never marked unhealthy).
        activity_freshness = self._settings.connection_activity_freshness_seconds
        activity_cutoff = now - timedelta(seconds=activity_freshness)
        activity_stats = {
            row["connection_id"]: row["last_activity_at"]
            for row in await self._rows(
                session,
                """
                SELECT m.connection_id::text AS connection_id,
                       max(m.timestamp) AS last_activity_at
                  FROM messages m
                 WHERE m.timestamp >= :cutoff
                 GROUP BY 1
                """,
                {"cutoff": activity_cutoff},
            )
        }
        session_by_user = {row["user_id"]: row for row in session_rows}
        worker_rows = await self._rows(
            session,
            """
            SELECT worker_id, health, delivery,
                   EXTRACT(EPOCH FROM (now() - last_seen_at))
                       AS heartbeat_age
              FROM waha_workers
            """,
        )
        workers = {row["worker_id"]: row for row in worker_rows}
        # Delivery records by session name across all workers — used for
        # manually linked sessions (no waha_sessions assignment row, so
        # the owning worker is not known from the assignment) and for
        # attribution ambiguity detection.
        delivery_by_session: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for row in worker_rows:
            for name, record in ((row["delivery"] or {}).get("sessions") or {}).items():
                delivery_by_session.setdefault(name, []).append(
                    (row["worker_id"], record)
                )
        verified_links = await self._rows(
            session,
            """
            SELECT child_user_id::text AS child_user_id, count(*) AS active_links
              FROM guardian_child_links
             WHERE status = 'active'
             GROUP BY child_user_id
            """,
        )
        verified_children = {row["child_user_id"] for row in verified_links}
        security_stats = {
            row["child_user_id"]: row
            for row in await self._rows(
                session,
                """
                SELECT child_user_id::text AS child_user_id, count(*) AS committed,
                       max(created_at) AS last_at,
                       count(*) FILTER (WHERE parent_should_know IS TRUE)
                           AS psk_true
                  FROM guard_simple_assessments
                 WHERE created_at >= :since
                 GROUP BY child_user_id
                """,
                {"since": since},
            )
        }
        exposure_stats = {
            row["child_user_id"]: row
            for row in await self._rows(
                session,
                """
                SELECT child_user_id::text AS child_user_id, count(*) AS committed,
                       max(created_at) AS last_at,
                       count(*) FILTER (WHERE significant_exposure IS TRUE)
                           AS significant
                  FROM guard_exposure_assessments
                 WHERE created_at >= :since
                 GROUP BY child_user_id
                """,
                {"since": since},
            )
        }
        chat_stats = {
            row["child_user_id"]: row
            for row in await self._rows(
                session,
                """
                SELECT child_user_id::text AS child_user_id,
                       count(*) FILTER (WHERE next_analysis_at IS NOT NULL
                           AND next_analysis_at <= now()
                           AND activity_version > last_analyzed_version)
                           AS overdue,
                       count(*) FILTER (WHERE next_analysis_at IS NOT NULL)
                           AS scheduled,
                       max(last_analysis_at) AS last_analysis_at
                  FROM guard_chat_state
                 GROUP BY child_user_id
                """,
            )
        }
        incident_stats = {
            row["child_user_id"]: row["incidents"]
            for row in await self._rows(
                session,
                """
                SELECT child_user_id, count(*) AS incidents
                  FROM alerted_incidents
                 WHERE created_at >= :since
                 GROUP BY child_user_id
                """,
                {"since": since},
            )
        }
        notification_stats = {
            row["child_user_id"]: row["sent"]
            for row in await self._rows(
                session,
                f"""
                SELECT payload->>'child_user_id' AS child_user_id,
                       count(*) AS sent
                  FROM scheduled_actions
                 WHERE created_at >= :since
                   AND {_NOTIFICATION_ACTION_FILTER_SQL}
                   AND {_NOTIFICATION_SENT_SQL}
                 GROUP BY 1
                """,
                {"since": since},
            )
        }

        rows = []
        for conn in connections:
            uid = conn["user_id"]
            msg = msg_stats.get(uid, {})
            media = media_stats.get(uid, {})
            session_row = session_by_user.get(uid)
            inbox = (
                inbox_stats.get(conn["provider_connection_id"], {})
                if conn["provider"] == "waha"
                else {}
            )
            sec = security_stats.get(uid, {})
            exp = exposure_stats.get(uid, {})
            chat = chat_stats.get(uid, {})
            worker = workers.get(session_row["worker_id"]) if session_row else None
            # Distinct worker states — never one collapsed "down" flag: a
            # manually-linked session has NO waha_sessions assignment (the
            # worker state is unknown, not down); a registered worker can
            # be degraded (fresh heartbeat, health != ok) or offline
            # (stale heartbeat); a missing worker row for an existing
            # assignment is a registry mismatch.
            if conn["provider"] != "waha":
                worker_state = None
            elif session_row is None:
                worker_state = "unassigned"
            elif worker is None:
                worker_state = "unknown_worker"
            elif worker["heartbeat_age"] is None or (
                worker["heartbeat_age"] > self._settings.waha_heartbeat_timeout_seconds
            ):
                worker_state = "offline"
            else:
                worker_state = {
                    "ok": "healthy",
                    "degraded": "degraded",
                    "starting": "starting",
                }.get(worker["health"], "degraded")
            worker_available = worker_state == "healthy"
            # Delivery health: an independent dimension from worker and
            # connection health. Assigned sessions read their assigned
            # worker's record; manually linked sessions (no assignment
            # row) are located across workers by session name — exactly
            # one owner is required, otherwise the metric is unknown.
            if conn["provider"] != "waha":
                delivery_record: dict[str, Any] | None = None
                delivery_worker_id = None
            elif session_row is not None:
                worker_delivery = (worker or {}).get("delivery") or {}
                delivery_record = (worker_delivery.get("sessions") or {}).get(
                    session_row["session_name"]
                )
                delivery_worker_id = session_row["worker_id"]
            else:
                matches = delivery_by_session.get(conn["provider_connection_id"], [])
                if len(matches) == 1:
                    delivery_worker_id, delivery_record = matches[0]
                else:
                    delivery_worker_id = None
                    delivery_record = None
            delivery_state, delivery_reason = classify_agent_delivery(delivery_record)
            delivery_recovered = (
                max(
                    0,
                    (delivery_record.get("attempted") or 0)
                    - (delivery_record.get("acked") or 0)
                    - (delivery_record.get("pending") or 0)
                    - (delivery_record.get("parked") or 0),
                )
                if delivery_record
                else None
            )
            pending = (inbox.get("pending") or 0) + (inbox.get("failed_retryable") or 0)
            exhausted = inbox.get("failed_exhausted") or 0
            expired = inbox.get("expired_leases") or 0
            status_age = (
                (now - conn["updated_at"]).total_seconds()
                if conn["updated_at"]
                else None
            )
            last_ingest = msg.get("last_ingested_at")
            # The socket/session status we already receive (event-driven,
            # mirrored onto the connection): the PRIMARY source of
            # connection health. For WAHA it is the agent-reported session
            # state with its durable verified-working stamp; for Baileys
            # the connector's connection-state events. A non-connected
            # session/socket state is a CONFIRMED failure; an old unchanged
            # state is unknown freshness, never a failure on its own.
            socket_status = (
                session_row["session_status"]
                if conn["provider"] == "waha" and session_row is not None
                else None
            )
            last_verified_working = (
                session_row["last_working_at"]
                if conn["provider"] == "waha" and session_row is not None
                else None
            )
            freshness = self._settings.connection_activity_freshness_seconds
            last_activity = activity_stats.get(str(conn["id"]))
            recent_activity = (
                last_activity is not None
                and (now - last_activity).total_seconds() <= freshness
            )
            status_changed_recently = status_age is not None and status_age <= (
                freshness
            )
            verified_working_recently = (
                last_verified_working is not None
                and (now - last_verified_working).total_seconds() <= freshness
            )
            monitoring_health, health_reason = self._user_health(
                provider=conn["provider"],
                connection_status=conn["connection_status"],
                status_age=status_age,
                worker_state=worker_state,
                pending=pending,
                exhausted=exhausted,
                expired_leases=expired,
                socket_status=socket_status,
                recent_activity=recent_activity,
                status_changed_recently=status_changed_recently,
                verified_working_recently=verified_working_recently,
            )
            inactive_hours = (
                (now - last_ingest).total_seconds() / 3600 if last_ingest else None
            )
            rows.append(
                {
                    "user_id": uid,
                    "display_name": conn["first_name"]
                    or _mask_phone(conn["phone_number"]),
                    "provider": conn["provider"],
                    "connection_id": str(conn["id"]),
                    "worker_id": session_row["worker_id"] if session_row else None,
                    "worker_state": worker_state
                    if conn["provider"] == "waha"
                    else None,
                    "worker_available": (
                        worker_available if conn["provider"] == "waha" else None
                    ),
                    # Delivery health (agent 1.1): independent of worker
                    # and connection health; unknown when the worker
                    # reports no telemetry — never healthy, never zero.
                    "delivery_state": (
                        delivery_state if conn["provider"] == "waha" else None
                    ),
                    "delivery_reason": (
                        delivery_reason if conn["provider"] == "waha" else None
                    ),
                    "delivery_worker_id": (
                        delivery_worker_id if conn["provider"] == "waha" else None
                    ),
                    "delivery_available": (
                        delivery_record is not None
                        if conn["provider"] == "waha"
                        else None
                    ),
                    "delivery_pending": (
                        delivery_record.get("pending") if delivery_record else None
                    ),
                    "delivery_parked": (
                        delivery_record.get("parked") if delivery_record else None
                    ),
                    "delivery_oldest_pending_age_s": (
                        delivery_record.get("oldest_pending_age_s")
                        if delivery_record
                        else None
                    ),
                    "delivery_last_delivered_at": (
                        delivery_record.get("last_delivered_at")
                        if delivery_record
                        else None
                    ),
                    "delivery_consecutive_failed_cycles": (
                        delivery_record.get("consecutive_failed_cycles")
                        if delivery_record
                        else None
                    ),
                    "delivery_recovered_retries": delivery_recovered,
                    "persisted_status": conn["connection_status"],
                    "provider_raw_status": conn["provider_raw_status"],
                    "status_age_seconds": status_age,
                    # Last status CHANGE (event-driven) vs last VERIFIED
                    # connection state: distinct concepts — the socket
                    # status is not periodically verified, so an old
                    # status change means unknown freshness, never a
                    # failure on its own.
                    "socket_status": socket_status,
                    "last_status_change_at": conn["updated_at"],
                    "last_verified_working_at": last_verified_working,
                    "recent_activity": recent_activity,
                    "last_authenticated_at": conn["last_authenticated_at"],
                    "connection_created_at": (
                        session_row["allocated_at"]
                        if session_row
                        else conn["created_at"]
                    ),
                    "messages_period": msg.get("messages", 0),
                    "incoming_period": msg.get("incoming", 0),
                    "phone_sent_period": msg.get("phone_sent", 0),
                    "group_messages_period": msg.get("group_messages", 0),
                    "last_whatsapp_at": msg.get("last_whatsapp_at"),
                    "last_ingested_at": last_ingest,
                    "inbox_pending": inbox.get("pending", 0) if inbox else 0,
                    "inbox_failed_retryable": (
                        inbox.get("failed_retryable", 0) if inbox else 0
                    ),
                    "inbox_failed_exhausted": (
                        inbox.get("failed_exhausted", 0) if inbox else 0
                    ),
                    "inbox_expired_leases": (
                        inbox.get("expired_leases", 0) if inbox else 0
                    ),
                    "oldest_pending_at": inbox.get("oldest_pending_at"),
                    "media_discovered_period": media.get("media_discovered", 0),
                    "media_failed_period": media.get("media_failed", 0),
                    "last_security_analysis_at": sec.get("last_at"),
                    "last_exposure_analysis_at": exp.get("last_at"),
                    "scheduled_analyses": chat.get("scheduled", 0),
                    "overdue_analyses": chat.get("overdue", 0),
                    "alerts_period": incident_stats.get(uid, 0),
                    "notifications_sent_period": notification_stats.get(uid, 0),
                    # Separated operational states — a connected session is NOT
                    # necessarily verified, and verification is NOT monitoring.
                    "whatsapp_connected": conn["connection_status"] == "connected",
                    "account_identity_at": (
                        session_row.get("account_identity_at") if session_row else None
                    ),
                    "account_identity_available": bool(
                        session_row and session_row.get("account_phone")
                    ),
                    "child_verified": uid in verified_children,
                    "guard_monitoring_active": bool(
                        sec.get("last_at")
                        or exp.get("last_at")
                        or (chat.get("scheduled", 0) or 0) > 0
                        or (chat.get("overdue", 0) or 0) > 0
                    ),
                    "monitoring_health": monitoring_health,
                    "monitoring_health_reason": health_reason,
                    "inactive_hours": inactive_hours,
                    "message_activity": (
                        "active"
                        if inactive_hours is not None and inactive_hours < 24
                        else "inactive"
                        if inactive_hours is not None
                        else "no_messages"
                    ),
                }
            )
        return {
            "available": True,
            "users": rows,
            "activity_freshness_seconds": activity_freshness,
            "notes": (
                "Message inactivity is reported separately from monitoring "
                "health — a child not using WhatsApp is not an ingestion "
                "failure. Connection health uses the event-driven "
                "socket/session status: without a recent activity, status "
                "change or verified-working stamp (within "
                "activity_freshness_seconds) a connected connection is "
                "UNVERIFIED, never unhealthy. Drill into a user row for "
                "detail; no raw message content is exposed here."
            ),
        }

    def _user_health(
        self,
        *,
        provider: str,
        connection_status: str,
        status_age: float | None,
        worker_state: str | None,
        pending: int,
        exhausted: int,
        expired_leases: int,
        socket_status: str | None = None,
        recent_activity: bool = False,
        status_changed_recently: bool = False,
        verified_working_recently: bool = False,
    ) -> tuple[str, str]:
        if provider == "waha" and worker_state != "healthy":
            # Distinct worker conditions — never one collapsed "down":
            # a missing waha_sessions assignment (manually-linked
            # session), a stale heartbeat and a degraded-but-alive
            # worker are different operational situations.
            if worker_state == "unassigned":
                return (
                    "worker_unassigned",
                    (
                        "No WAHA session assignment (manually-linked session) — "
                        "worker state unknown"
                    ),
                )
            if worker_state == "unknown_worker":
                return "worker_offline", "Assigned WAHA worker is not registered"
            if worker_state == "offline":
                return "worker_offline", "Assigned WAHA worker heartbeat is stale"
            if worker_state == "degraded":
                return "worker_degraded", "Assigned WAHA worker reports degraded health"
            if worker_state == "starting":
                return "worker_starting", "Assigned WAHA worker is starting"
        if connection_status in ("blocked", "suspended", "degraded"):
            return "disconnected", f"Connection status: {connection_status}"
        if connection_status == "pairing_required":
            return "awaiting_pairing", "Device pairing required"
        if connection_status in ("provisioning", "connecting"):
            return "provisioning", "Onboarding in progress"
        if exhausted > 0:
            return (
                "processing_failures",
                f"{exhausted} inbox message(s) exhausted retries",
            )
        if pending > 0 or expired_leases > 0:
            return (
                "ingestion_backlog",
                f"{pending} pending, {expired_leases} expired leases",
            )
        if connection_status == "connected":
            # PRIMARY source: the socket/session status we already
            # receive. A non-connected session state while the connection
            # says connected is a CONFIRMED failure (never silently
            # healthy).
            if socket_status is not None and socket_status != "connected":
                return (
                    "disconnected",
                    f"Session status: {socket_status}",
                )
            # The socket status is EVENT-DRIVEN, not periodically
            # verified: absence of status changes or messages is not
            # evidence of a failure. Positive liveness signals — recent
            # message activity, a recent status change, or a recent
            # verified-working stamp (WAHA) — corroborate the connected
            # state; without any of them the freshness is UNKNOWN, a
            # distinct state from both healthy and confirmed failure.
            if recent_activity or status_changed_recently or verified_working_recently:
                return "connected_processing", "Connected"
            return (
                "connection_unverified",
                (
                    "Socket status is event-driven and not recently "
                    "re-confirmed (no messages, status changes or verified-"
                    "working stamps in the freshness window) — unknown "
                    "freshness, not a confirmed failure"
                ),
            )
        return "unknown", f"Connection status: {connection_status}"

    async def _waha_inbox_by_session(self, session: AsyncSession) -> dict[str, Any]:
        rows = await self._rows(
            session,
            """
            SELECT session,
                   count(*) FILTER (WHERE status = 'pending') AS pending,
                   count(*) FILTER (WHERE status = 'processing') AS processing,
                   count(*) FILTER (WHERE status = 'failed'
                       AND attempt_count < :max_attempts) AS failed_retryable,
                   count(*) FILTER (WHERE status = 'failed'
                       AND attempt_count >= :max_attempts) AS failed_exhausted,
                   count(*) FILTER (WHERE status = 'processing'
                       AND lease_expires_at < now()) AS expired_leases,
                   min(first_received_at) FILTER (
                       WHERE status IN ('pending', 'failed'))
                       AS oldest_pending_at
              FROM waha_event_inbox
             GROUP BY session
            """,
            {"max_attempts": self._settings.waha_message_max_attempts},
        )
        return {row["session"]: row for row in rows}

    # -- message ingestion ----------------------------------------------------------------

    async def _ingestion(
        self, session: AsyncSession, since: datetime, now: datetime
    ) -> dict[str, Any]:
        current = await self._one(
            session,
            """
            SELECT count(*) AS unique_rows,
                   count(*) FILTER (WHERE is_real = 1) AS real_messages,
                   count(*) FILTER (WHERE is_real = 0) AS non_real_events,
                   count(*) FILTER (WHERE from_me = 0) AS incoming,
                   count(*) FILTER (WHERE from_me = 1) AS phone_sent,
                   count(*) FILTER (WHERE status = 'pending') AS pending,
                   count(*) FILTER (WHERE status = 'processing') AS processing,
                   count(*) FILTER (WHERE status = 'processed') AS processed,
                   count(*) FILTER (WHERE status = 'failed'
                       AND attempt_count < :max_attempts) AS failed_retryable,
                   count(*) FILTER (WHERE status = 'failed'
                       AND attempt_count >= :max_attempts) AS failed_exhausted,
                   count(*) FILTER (WHERE status = 'processing'
                       AND lease_expires_at < now()) AS expired_leases,
                   count(*) FILTER (WHERE revision > 1) AS revised_rows,
                   min(first_received_at) FILTER (
                       WHERE status IN ('pending', 'failed'))
                       AS oldest_retryable_at,
                   min(first_received_at) FILTER (
                       WHERE status = 'failed'
                       AND attempt_count >= :max_attempts) AS oldest_exhausted_at
              FROM waha_event_inbox
             WHERE first_received_at >= :since
            """,
            {
                "max_attempts": self._settings.waha_message_max_attempts,
                "since": since,
            },
        )
        current_all = await self._one(
            session,
            """
            SELECT count(*) FILTER (WHERE status = 'pending') AS pending,
                   count(*) FILTER (WHERE status = 'processing') AS processing,
                   count(*) FILTER (WHERE status = 'failed'
                       AND attempt_count < :max_attempts) AS failed_retryable,
                   count(*) FILTER (WHERE status = 'failed'
                       AND attempt_count >= :max_attempts) AS failed_exhausted,
                   count(*) FILTER (WHERE status = 'processing'
                       AND lease_expires_at < now()) AS expired_leases,
                   min(first_received_at) FILTER (
                       WHERE status IN ('pending', 'failed')) AS oldest_pending_at,
                   count(*) FILTER (WHERE NOT EXISTS (
                       SELECT 1 FROM whatsapp_connections c
                        WHERE c.provider = 'waha'
                          AND c.provider_connection_id = waha_event_inbox.session))
                       AS unknown_session_rows
              FROM waha_event_inbox
            """,
            {"max_attempts": self._settings.waha_message_max_attempts},
        )
        batch_stats = await self._one(
            session,
            """
            SELECT count(*) AS batches,
                   coalesce(sum((metadata->>'received')::bigint), 0)
                       AS message_rows_submitted,
                   coalesce(sum((metadata->>'inserted')::bigint), 0)
                       AS new_unique_rows,
                   coalesce(sum((metadata->>'duplicated')::bigint), 0)
                       AS duplicate_deliveries,
                   coalesce(sum((metadata->>'updated')::bigint), 0)
                       AS updated_revisions,
                   coalesce(sum((metadata->>'in_batch_dup')::bigint), 0)
                       AS in_batch_duplicates,
                   coalesce(sum((metadata->>'discarded_revisions')::bigint), 0)
                       AS discarded_revisions,
                   coalesce(sum((metadata->>'body_bytes')::bigint), 0)
                       AS bytes_received,
                   coalesce(sum((metadata->>'persistence_ms')
                       ::double precision), 0) AS persistence_ms_total,
                   percentile_cont(0.5) WITHIN GROUP (
                       ORDER BY duration_ms) AS request_p50_ms,
                   percentile_cont(0.95) WITHIN GROUP (
                       ORDER BY duration_ms) AS request_p95_ms
              FROM pipeline_events
             WHERE event_name = 'waha.batch.ingested' AND created_at >= :since
            """,
            {"since": since},
        )
        rejected_rows = await self._rows(
            session,
            """
            SELECT event_name, status, count(*) AS count
              FROM pipeline_events
             WHERE pipeline = 'waha_ingestion'
               AND event_name IN ('waha.batch.rejected', 'waha.batch.failed',
                                  'waha.register.failed', 'waha.auth.rejected')
               AND created_at >= :since
             GROUP BY event_name, status
            """,
            {"since": since},
        )
        rejected = {
            f"{row['event_name']}:{row['status']}": row["count"]
            for row in rejected_rows
        }
        latency_queries = (
            (
                "whatsapp_to_receipt",
                """
                SELECT count(*) AS samples,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY lag_s) AS p50,
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY lag_s) AS p95,
                       count(*) FILTER (WHERE lag_s > :sync_lag) AS sync_rows
                  FROM (SELECT EXTRACT(EPOCH FROM
                              (first_received_at - whatsapp_timestamp)) AS lag_s
                          FROM waha_event_inbox
                         WHERE first_received_at >= :since
                           AND status = 'processed') t
                """,
            ),
            (
                "agent_discovery_to_receipt",
                """
                SELECT count(*) AS samples,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY lag_s) AS p50,
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY lag_s) AS p95,
                       NULL::bigint AS sync_rows
                  FROM (SELECT EXTRACT(EPOCH FROM
                              (first_received_at - agent_first_seen_at)) AS lag_s
                          FROM waha_event_inbox
                         WHERE first_received_at >= :since) t
                """,
            ),
            (
                "receipt_to_claim",
                """
                SELECT count(*) AS samples,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY lag_s) AS p50,
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY lag_s) AS p95,
                       NULL::bigint AS sync_rows
                  FROM (SELECT EXTRACT(EPOCH FROM
                              (claimed_at - first_received_at)) AS lag_s
                          FROM waha_event_inbox
                         WHERE claimed_at >= :since) t
                """,
            ),
            (
                "claim_to_completion",
                """
                SELECT count(*) AS samples,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY lag_s) AS p50,
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY lag_s) AS p95,
                       NULL::bigint AS sync_rows
                  FROM (SELECT EXTRACT(EPOCH FROM
                              (processed_at - claimed_at)) AS lag_s
                          FROM waha_event_inbox
                         WHERE processed_at >= :since) t
                """,
            ),
            (
                "receipt_to_canonical_ingestion",
                """
                SELECT count(*) AS samples,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY lag_s) AS p50,
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY lag_s) AS p95,
                       NULL::bigint AS sync_rows
                  FROM (SELECT EXTRACT(EPOCH FROM
                              (m.created_at - i.first_received_at)) AS lag_s
                          FROM waha_event_inbox i
                          JOIN whatsapp_connections c
                            ON c.provider = 'waha'
                           AND c.provider_connection_id = i.session
                          JOIN messages m
                            ON m.connection_id = c.id
                           AND m.provider_message_id = i.message_id
                         WHERE i.status = 'processed'
                           AND i.first_received_at >= :since) t
                """,
            ),
        )
        latency: dict[str, Any] = {}
        for name, sql in latency_queries:
            row = await self._one(
                session,
                sql,
                {"since": since, "sync_lag": _SYNC_LAG_SECONDS},
            )
            latency[name] = {
                "samples": row["samples"],
                "p50_seconds": row["p50"],
                "p95_seconds": row["p95"],
                "sync_rows": row["sync_rows"],
            }
        baileys = await self._baileys_ingestion(session, since)
        trends = await self._ingestion_trends(session, since, now)
        edit_outcomes = await self._rows(
            session,
            """
            SELECT status AS outcome, count(*) AS count
              FROM pipeline_events
             WHERE pipeline = 'waha_ingestion'
               AND event_name = 'waha.edit.outcome'
               AND created_at >= :since
             GROUP BY status ORDER BY count DESC, status
            """,
            {"since": since},
        )
        edit_retry_exhausted = await self._one(
            session,
            """
            SELECT count(*) AS exhausted
              FROM pipeline_events
             WHERE pipeline = 'waha_ingestion'
               AND event_name = 'waha.edit.retry_exhausted'
               AND created_at >= :since
            """,
            {"since": since},
        )
        return {
            "available": True,
            "waha_inbox": {
                "period": current,
                "current": current_all,
                "batch_delivery": batch_stats,
                "rejected": rejected,
                "latency": latency,
                "edit_outcomes": edit_outcomes,
                "edit_retry_exhausted": edit_retry_exhausted["exhausted"],
                "notes": (
                    "Windowed counters cover the selected period; 'current' "
                    "keys are live state. whatsapp_to_receipt and "
                    "agent_discovery_to_receipt are affected by device/agent "
                    "clock skew; sync_rows counts historical catch-up (over "
                    "10 min device lag) — do not read it as live-delivery "
                    "latency. claim_to_completion needs rows processed "
                    "after the claimed_at/processed_at columns were added; "
                    "older rows have no sample. edit_outcomes are the "
                    "diagnostic edit results: edit_encrypted rows are "
                    "UNRESOLVED EVIDENCE (end-to-end-encrypted replacement "
                    "content the provider cannot currently supply — under "
                    "investigation in the WAHA/GOWS lab), never successfully "
                    "processed messages; edit_unresolved/edit_unsupported/"
                    "edit_malformed/edit_missing_target are edits that can "
                    "never be applied to a target."
                ),
            },
            "baileys_inbox": baileys,
            "trends": trends,
        }

    async def _baileys_ingestion(
        self, session: AsyncSession, since: datetime
    ) -> dict[str, Any]:
        try:
            inbox = await self._rows(
                session,
                """
                SELECT event_type, count(*) AS received,
                       count(*) FILTER (WHERE processed_at IS NULL) AS unprocessed,
                       min(received_at) FILTER (WHERE processed_at IS NULL)
                           AS oldest_unprocessed_at,
                       max(received_at) AS last_received_at
                  FROM whatsapp_connector.event_inbox
                 WHERE received_at >= :since
                 GROUP BY event_type
                """,
                {"since": since},
            )
        except Exception as exc:  # noqa: BLE001 — optional connector schema
            _logger.warning("baileys inbox query failed error=%s", type(exc).__name__)
            try:
                await session.rollback()
            except Exception:  # noqa: BLE001, S110 — best-effort
                pass
            inbox = []
        ledger = await self._rows(
            session,
            """
            SELECT status,
                   count(*) FILTER (WHERE attempt_count >= :max_attempts)
                       AS exhausted,
                   count(*) AS total,
                   max(updated_at) AS last_updated_at,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (processed_at - claimed_at)))
                       AS claim_to_processed_p50_s,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (processed_at - claimed_at)))
                       AS claim_to_processed_p95_s
              FROM baileys_connector_event_processing
             WHERE updated_at >= :since
             GROUP BY status
            """,
            {
                "max_attempts": self._settings.baileys_message_max_attempts,
                "since": since,
            },
        )
        current = await self._one(
            session,
            """
            SELECT count(*) FILTER (WHERE status = 'claimed') AS claimed,
                   count(*) FILTER (WHERE status = 'claimed'
                       AND claimed_at < now() - :lease_seconds * interval '1 second')
                       AS expired_claims,
                   count(*) FILTER (WHERE status = 'failed'
                       AND attempt_count < :max_attempts) AS failed_retryable,
                   count(*) FILTER (WHERE status = 'failed'
                       AND attempt_count >= :max_attempts) AS failed_exhausted,
                   count(*) FILTER (WHERE notification_state = 'pending')
                       AS notifications_pending
              FROM baileys_connector_event_processing
            """,
            {
                "max_attempts": self._settings.baileys_message_max_attempts,
                "lease_seconds": self._settings.baileys_lease_seconds,
            },
        )
        canonical = await self._one(
            session,
            """
            SELECT count(*) AS samples,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY lag_s) AS p50,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY lag_s) AS p95
              FROM (SELECT EXTRACT(EPOCH FROM (m.created_at - m.timestamp)) AS lag_s
                      FROM messages m
                      JOIN whatsapp_connections c ON c.id = m.connection_id
                     WHERE c.provider = 'baileys' AND m.created_at >= :since) t
            """,
            {"since": since},
        )
        return {
            "available": True,
            "period": inbox,
            "ledger": ledger,
            "current": current,
            "receipt_to_canonical_p50_s": canonical["p50"],
            "receipt_to_canonical_p95_s": canonical["p95"],
            "receipt_to_canonical_samples": canonical["samples"],
            "equivalence_notes": (
                "Baileys receipts come from the connector-owned inbox "
                "(processed_at marked by Echo); WAHA owns its inbox rows. "
                "Revision/retry semantics differ; treat counters as "
                "per-provider, not cross-provider comparable."
            ),
        }

    async def _ingestion_trends(
        self, session: AsyncSession, since: datetime, now: datetime
    ) -> dict[str, Any]:
        """Historical throughput / outcome / latency / backlog trends.

        Buckets adapt to the window: hourly up to 48h, daily beyond.
        Backlog history comes from the ``ops_metrics`` sampled gauges —
        empty until the metrics recorder has been running (shown as an
        explicit empty state, never fabricated).
        """
        span = (now - since).total_seconds()
        bucket = "hour" if span <= 48 * 3600 else "day"
        throughput = await self._rows(
            session,
            f"""
            SELECT date_trunc('{bucket}', m.created_at) AS bucket,
                   c.provider AS provider,
                   count(*) AS messages,
                   count(*) FILTER (WHERE m.direction = 'inbound') AS incoming,
                   count(*) FILTER (WHERE m.direction = 'outbound') AS phone_sent
              FROM messages m
              JOIN whatsapp_connections c ON c.id = m.connection_id
             WHERE m.created_at >= :since
             GROUP BY 1, 2
             ORDER BY 1, 2
            """,
            {"since": since},
        )
        outcomes = await self._rows(
            session,
            f"""
            SELECT date_trunc('{bucket}', first_received_at) AS bucket,
                   status, count(*) AS count
              FROM waha_event_inbox
             WHERE first_received_at >= :since
             GROUP BY 1, 2
             ORDER BY 1
            """,
            {"since": since},
        )
        latency_trend = await self._rows(
            session,
            f"""
            SELECT date_trunc('{bucket}', created_at) AS bucket,
                   count(*) AS batches,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)
                       AS p50_ms,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                       AS p95_ms
              FROM pipeline_events
             WHERE event_name = 'waha.batch.ingested'
               AND created_at >= :since
             GROUP BY 1
             ORDER BY 1
            """,
            {"since": since},
        )
        error_trend = await self._rows(
            session,
            f"""
            SELECT date_trunc('{bucket}', created_at) AS bucket,
                   count(*) AS failures
              FROM pipeline_events
             WHERE status IN ('failed', 'terminal', 'rejected')
               AND created_at >= :since
             GROUP BY 1
             ORDER BY 1
            """,
            {"since": since},
        )
        backlog_rows = await self._rows(
            session,
            """
            SELECT bucket_start AS bucket, metric, value
              FROM ops_metrics
             WHERE metric IN ('waha.inbox.pending', 'waha.inbox.failed',
                              'waha.worker.pending')
               AND bucket_start >= :since
             ORDER BY bucket_start
            """,
            {"since": since},
        )
        return {
            "bucket": bucket,
            "throughput": throughput,
            "inbox_outcomes": outcomes,
            "batch_latency": latency_trend,
            "pipeline_failures": error_trend,
            "backlog_gauges": backlog_rows,
            "notes": (
                "backlog_gauges come from ops_metrics samples collected "
                "by the metrics recorder — empty until it has been "
                "running; no historical backlog is fabricated from "
                "current state."
            ),
        }

    # -- media processing -------------------------------------------------------------------

    async def _media(
        self, session: AsyncSession, since: datetime, now: datetime
    ) -> dict[str, Any]:
        by_type = await self._rows(
            session,
            """
            SELECT m.message_type AS media_type,
                   count(*) AS discovered,
                   count(*) FILTER (WHERE EXISTS (
                       SELECT 1 FROM message_enrichments e
                        WHERE e.message_id = m.id
                          AND e.status = 'completed')) AS enriched,
                   count(*) FILTER (WHERE EXISTS (
                       SELECT 1 FROM message_enrichments e
                        WHERE e.message_id = m.id
                          AND e.status = 'pending')) AS pending,
                   count(*) FILTER (WHERE EXISTS (
                       SELECT 1 FROM message_enrichments e
                        WHERE e.message_id = m.id
                          AND e.status = 'processing')) AS processing,
                   count(*) FILTER (WHERE EXISTS (
                       SELECT 1 FROM message_enrichments e
                        WHERE e.message_id = m.id
                          AND e.status = 'failed')) AS failed,
                   count(*) FILTER (WHERE EXISTS (
                       SELECT 1 FROM message_enrichments e
                        WHERE e.message_id = m.id
                          AND e.status = 'terminal')) AS terminal,
                   count(*) FILTER (WHERE NOT EXISTS (
                       SELECT 1 FROM message_enrichments e
                        WHERE e.message_id = m.id)) AS no_enrichment_row
              FROM messages m
             WHERE m.created_at >= :since
               AND m.message_type IN ('image', 'video', 'audio', 'document')
             GROUP BY m.message_type
            """,
            {"since": since},
        )
        by_kind = await self._rows(
            session,
            """
            SELECT e.kind, e.status, count(*) AS count
              FROM message_enrichments e
              JOIN messages m ON m.id = e.message_id
             WHERE m.created_at >= :since
             GROUP BY e.kind, e.status
            """,
            {"since": since},
        )
        current = await self._rows(
            session,
            """
            SELECT status, count(*) AS count, min(created_at) AS oldest_at,
                   max(attempts) AS max_attempts_seen,
                   min(next_retry_at) AS next_retry_at
              FROM message_enrichments
             WHERE status IN ('pending', 'processing', 'failed')
             GROUP BY status
            """,
        )
        failure_categories = await self._rows(
            session,
            """
            SELECT error_type, count(*) AS count
              FROM pipeline_events
             WHERE event_name = 'media.enrichment.failed'
               AND created_at >= :since
             GROUP BY error_type
             ORDER BY count DESC
            """,
            {"since": since},
        )
        latency = await self._one(
            session,
            """
            SELECT count(*) AS samples,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)
                       AS p50,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                       AS p95
              FROM pipeline_events
             WHERE event_name = 'media.enrichment.completed'
               AND created_at >= :since
            """,
            {"since": since},
        )
        oldest_pending = next(
            (row["oldest_at"] for row in current if row["status"] == "pending"), None
        )
        return {
            "available": True,
            "by_media_type": by_type,
            "by_enrichment_kind": by_kind,
            "current_backlog": current,
            "oldest_pending_at": oldest_pending,
            "failure_categories": failure_categories,
            "enrichment_latency_p50_ms": latency["p50"],
            "enrichment_latency_p95_ms": latency["p95"],
            "enrichment_latency_samples": latency["samples"],
            "notes": (
                "Success-rate denominator: media messages with an "
                "enrichment row (completed + failed + terminal). "
                "no_enrichment_row counts media with no enrichment "
                "version — intentionally skipped (no target) or not yet "
                "discovered; best-effort. Download latency is inside "
                "enrichment latency (no separate stage timing — N/A). "
                "WahaMediaDownloadError / WahaMediaDecryptError / "
                "WahaMediaUnavailableError classify retrieval vs "
                "decryption; older events only show WahaMediaError. HTTP "
                "status codes, cache-hit counters, explicit media expiry, and "
                "retrieval-vs-AI substage latency are not persisted."
            ),
        }

    # -- newsletter v2 ---------------------------------------------------------------------------

    async def _newsletter_v2(
        self, session: AsyncSession, since: datetime, now: datetime
    ) -> dict[str, Any]:
        """Newsletter V2 (per-post analyzer) operational dimensions.

        Link-inspection success/failure and cache-hit rates come from
        the ``newsletter.link.inspection`` pipeline events; post states
        from ``newsletter_post_assessments``; analyzer tokens, calls and
        costs from the AI usage ledger (operation ``guard_newsletter_v2``
        plus link image inspections). No message content is ever read.
        """
        link_outcomes = await self._rows(
            session,
            """
            SELECT status, count(*) AS count,
                   avg(CASE WHEN metadata->>'cache_hit' = 'true'
                       THEN 1.0 ELSE 0.0 END) AS cache_hit_rate,
                   avg(CASE WHEN metadata->>'attempt' ~ '^[0-9]+$'
                       THEN (metadata->>'attempt')::numeric END) AS avg_attempts
              FROM pipeline_events
             WHERE event_name = 'newsletter.link.inspection'
               AND created_at >= :since
             GROUP BY status
            """,
            {"since": since},
        )
        link_latency = await self._one(
            session,
            """
            SELECT count(*) AS samples,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)
                       AS p50,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                       AS p95
              FROM pipeline_events
             WHERE event_name = 'newsletter.link.inspection'
               AND created_at >= :since
            """,
            {"since": since},
        )
        link_errors = await self._rows(
            session,
            """
            SELECT metadata->>'error_code' AS error_code, count(*) AS count
              FROM pipeline_events
             WHERE event_name = 'newsletter.link.inspection'
               AND status = 'terminal'
               AND created_at >= :since
             GROUP BY metadata->>'error_code'
             ORDER BY count DESC
            """,
            {"since": since},
        )
        post_states = await self._rows(
            session,
            """
            SELECT post_state, count(*) AS count,
                   count(*) FILTER (WHERE next_retry_at IS NOT NULL
                       AND next_retry_at <= now()) AS retry_due
              FROM newsletter_post_assessments
             GROUP BY post_state
            """,
        )
        recovery = await self._one(
            session,
            """
            SELECT count(*) FILTER (WHERE post_state IN
                       ('fully_assessed', 'partially_assessed')
                     AND attempts > 1) AS recovered_after_retry,
                   count(*) FILTER (WHERE post_state
                       = 'semantically_unresolved') AS unresolved,
                   count(*) FILTER (WHERE post_state
                       = 'terminally_unavailable') AS terminal
              FROM newsletter_post_assessments
            """,
        )
        semantic_outcomes = await self._rows(
            session,
            """
            SELECT CASE
                       WHEN post_state IN ('fully_assessed', 'partially_assessed')
                            AND parent_should_know IS TRUE THEN 'alert'
                       WHEN post_state IN ('fully_assessed', 'partially_assessed')
                            AND parent_should_know IS FALSE THEN 'no_alert'
                       ELSE 'unresolved'
                   END AS decision, severity, evidence_status, count(*) AS count
              FROM newsletter_post_assessments
             WHERE updated_at >= :since AND updated_at <= :now
             GROUP BY 1, severity, evidence_status
             ORDER BY 1, severity, evidence_status
            """,
            {"since": since, "now": now},
        )
        semantic_harms = await self._rows(
            session,
            """
            SELECT category.label, count(DISTINCT p.id) AS count
              FROM newsletter_post_assessments p
              CROSS JOIN LATERAL jsonb_array_elements_text(p.harm_categories)
                  AS category(label)
             WHERE p.updated_at >= :since AND p.updated_at <= :now
               AND p.post_state IN ('fully_assessed', 'partially_assessed')
               AND p.parent_should_know IS NOT NULL
             GROUP BY category.label
             ORDER BY count DESC, category.label
            """,
            {"since": since, "now": now},
        )
        window_stats = await self._rows(
            session,
            """
            SELECT metadata->>'analyzer' AS analyzer, status,
                   count(*) AS count,
                   count(*) FILTER (WHERE metadata->>'parent_should_know'
                       = 'true') AS positive_windows,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)
                       AS latency_p50_ms,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                       AS latency_p95_ms
              FROM pipeline_events
             WHERE pipeline = 'guard_analysis'
               AND metadata->>'analyzer' = 'newsletter_v2'
               AND created_at >= :since
             GROUP BY metadata->>'analyzer', status
            """,
            {"since": since},
        )
        analyzer_usage = await self._rows(
            session,
            """
            SELECT operation, model, count(*) AS calls,
                   sum(prompt_tokens) AS prompt_tokens,
                   sum(completion_tokens) AS completion_tokens,
                   sum(estimated_cost_usd) AS estimated_cost_usd
              FROM ai_usage_events
             WHERE operation IN ('guard_newsletter_v2', 'media_image')
               AND created_at >= :since
             GROUP BY operation, model
             ORDER BY calls DESC
            """,
            {"since": since},
        )
        return {
            "available": True,
            "link_outcomes": link_outcomes,
            "link_latency_p50_ms": link_latency["p50"],
            "link_latency_p95_ms": link_latency["p95"],
            "link_latency_samples": link_latency["samples"],
            "link_terminal_error_codes": link_errors,
            "post_states": post_states,
            "recovery": recovery,
            "window_stats": window_stats,
            "semantic_outcomes": semantic_outcomes,
            "semantic_harms": semantic_harms,
            "analyzer_usage": analyzer_usage,
            "notes": (
                "Post states are cumulative (all time); link outcomes, "
                "latency and usage are period-scoped. Shared-cache hit "
                "rate counts eligibility-screened public links only. "
                "recovered_after_retry counts posts completed on a later "
                "attempt (attempts > 1). Analyzer tokens and costs come "
                "from the AI usage ledger (guard_newsletter_v2 rows; "
                "media_image rows are link image inspections)."
            ),
        }

    # -- guard analysis ------------------------------------------------------------------------

    async def _guard_analysis(
        self, session: AsyncSession, since: datetime, now: datetime
    ) -> dict[str, Any]:
        security = await self._one(
            session,
            """
            SELECT count(*) AS committed,
                   count(*) FILTER (WHERE parent_should_know IS TRUE)
                       AS parent_should_know_true,
                   count(*) FILTER (WHERE parent_should_know IS FALSE)
                       AS parent_should_know_false,
                   count(*) FILTER (WHERE parent_should_know IS NULL)
                       AS parent_should_know_null,
                   count(*) FILTER (
                       WHERE parent_should_know IS NULL
                         AND diagnostics->>'semantic_uncertainty' = 'true'
                   ) AS parent_should_know_semantic_uncertain,
                   count(*) FILTER (
                       WHERE parent_should_know IS NULL
                         AND coalesce(diagnostics->>'semantic_uncertainty', 'false') <> 'true'
                   ) AS parent_should_know_operational_uncertain,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (created_at - window_end)))
                       AS analysis_delay_p50_s,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (created_at - window_end)))
                       AS analysis_delay_p95_s
              FROM guard_simple_assessments
             WHERE created_at >= :since
            """,
            {"since": since},
        )
        security_versions = await self._rows(
            session,
            """
            SELECT model, prompt_version, analyzer_version, count(*) AS count
              FROM guard_simple_assessments
             WHERE created_at >= :since
             GROUP BY model, prompt_version, analyzer_version
            """,
            {"since": since},
        )
        exposure = await self._one(
            session,
            """
            SELECT count(*) AS committed,
                   count(*) FILTER (WHERE significant_exposure IS TRUE)
                       AS significant_true,
                   count(*) FILTER (WHERE significant_exposure IS FALSE)
                       AS significant_false,
                   count(*) FILTER (WHERE significant_exposure IS NULL)
                       AS significant_null
              FROM guard_exposure_assessments
             WHERE created_at >= :since
            """,
            {"since": since},
        )
        exposure_categories = await self._rows(
            session,
            """
            SELECT category, count(*) AS count
              FROM guard_exposure_assessments
             WHERE created_at >= :since
             GROUP BY category
            """,
            {"since": since},
        )
        newsletter = await self._one(
            session,
            """
            SELECT count(*) AS committed,
                   count(*) FILTER (WHERE parent_should_know IS TRUE)
                       AS parent_should_know_true,
                   count(*) FILTER (WHERE parent_should_know IS FALSE)
                       AS parent_should_know_false,
                   count(*) FILTER (WHERE parent_should_know IS NULL)
                       AS parent_should_know_null,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (created_at - window_end)))
                       AS analysis_delay_p50_s,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (created_at - window_end)))
                       AS analysis_delay_p95_s
              FROM guard_newsletter_assessments
             WHERE created_at >= :since
            """,
            {"since": since},
        )
        newsletter_versions = await self._rows(
            session,
            """
            SELECT model, prompt_version, analyzer_version, count(*) AS count
              FROM guard_newsletter_assessments
             WHERE created_at >= :since
             GROUP BY model, prompt_version, analyzer_version
             ORDER BY count DESC
            """,
            {"since": since},
        )
        security_roles = await self._rows(
            session,
            """
            SELECT child_role, count(*) AS count
              FROM guard_simple_assessments
             WHERE created_at >= :since
             GROUP BY child_role
             ORDER BY count DESC
            """,
            {"since": since},
        )
        exposure_versions = await self._rows(
            session,
            """
            SELECT model, prompt_version, analyzer_version, count(*) AS count
              FROM guard_exposure_assessments
             WHERE created_at >= :since
             GROUP BY model, prompt_version, analyzer_version
             ORDER BY count DESC
            """,
            {"since": since},
        )
        decision_trends = await self._rows(
            session,
            """
            SELECT date_trunc('day', created_at) AS day, 'security' AS analyzer,
                   CASE parent_should_know WHEN true THEN 'true'
                       WHEN false THEN 'false' ELSE 'null' END AS decision,
                   model, prompt_version, analyzer_version, count(*) AS count
              FROM guard_simple_assessments
             WHERE created_at >= :since
             GROUP BY 1, 3, model, prompt_version, analyzer_version
            UNION ALL
            SELECT date_trunc('day', created_at) AS day, 'exposure' AS analyzer,
                   CASE significant_exposure WHEN true THEN 'true'
                       WHEN false THEN 'false' ELSE 'null' END AS decision,
                   model, prompt_version, analyzer_version, count(*) AS count
              FROM guard_exposure_assessments
             WHERE created_at >= :since
             GROUP BY 1, 3, model, prompt_version, analyzer_version
            UNION ALL
            SELECT date_trunc('day', created_at) AS day, 'newsletter' AS analyzer,
                   CASE parent_should_know WHEN true THEN 'true'
                       WHEN false THEN 'false' ELSE 'null' END AS decision,
                   model, prompt_version, analyzer_version, count(*) AS count
              FROM guard_newsletter_assessments
             WHERE created_at >= :since
             GROUP BY 1, 3, model, prompt_version, analyzer_version
            UNION ALL
            SELECT date_trunc('day', created_at) AS day, 'wfm' AS analyzer,
                   decision, model, prompt_version, analyzer_version,
                   count(*) AS count
              FROM waiting_for_me_results
             WHERE created_at >= :since
             GROUP BY 1, decision, model, prompt_version, analyzer_version
             ORDER BY day, analyzer, decision
            """,
            {"since": since},
        )
        wfm = await self._one(
            session,
            """
            SELECT count(*) AS committed,
                   count(*) FILTER (WHERE decision = 'waiting_for_me') AS waiting_for_me,
                   count(*) FILTER (WHERE decision = 'not_waiting_for_me') AS not_waiting_for_me,
                   count(*) FILTER (WHERE decision = 'uncertain') AS uncertain,
                   count(DISTINCT user_id) AS monitored_users
              FROM waiting_for_me_results
             WHERE created_at >= :since
            """,
            {"since": since},
        )
        wfm_versions = await self._rows(
            session,
            """
            SELECT model, prompt_version, analyzer_version, count(*) AS count
              FROM waiting_for_me_results
             WHERE created_at >= :since
             GROUP BY model, prompt_version, analyzer_version
             ORDER BY count DESC
            """,
            {"since": since},
        )
        ai_attempts = await self._rows(
            session,
            """
            SELECT operation, status, count(*) AS count,
                   sum(prompt_tokens) AS prompt_tokens,
                   sum(completion_tokens) AS completion_tokens,
                   sum(cached_tokens) AS cached_tokens,
                   sum(total_tokens) AS total_tokens,
                   sum(estimated_cost_usd) AS estimated_cost_usd,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)
                       AS latency_p50_ms,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                       AS latency_p95_ms
              FROM ai_usage_events
             WHERE operation IN ('guard_security', 'guard_exposure',
                                 'guard_newsletter', 'guard_incident_match',
                                 'guard_universal', 'guard_cognitive',
                                 'wfm_analyzer')
               AND created_at >= :since
             GROUP BY operation, status
            """,
            {"since": since},
        )
        ai_execution_metrics = await self._rows(
            session,
            """
            SELECT operation, count(*) AS invocations,
                   count(estimated_cost_usd) AS priced_invocations,
                   count(*) FILTER (WHERE status = 'success') AS successful,
                   count(*) FILTER (WHERE status = 'error') AS failed,
                   sum(prompt_tokens) AS prompt_tokens,
                   sum(completion_tokens) AS completion_tokens,
                   sum(cached_tokens) AS cached_tokens,
                   sum(estimated_cost_usd) AS estimated_cost_usd,
                   avg(duration_ms) AS average_latency_ms,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                       AS p95_latency_ms
              FROM ai_usage_events
             WHERE operation IN (
                   'guard_security', 'guard_exposure', 'guard_newsletter',
                   'guard_universal', 'guard_cognitive', 'wfm_analyzer')
               AND created_at >= :since
             GROUP BY operation
            """,
            {"since": since},
        )
        analysis_events = await self._rows(
            session,
            """
            SELECT event_name, metadata->>'analyzer' AS analyzer, status,
                   count(*) AS count,
                   count(*) FILTER (
                       WHERE metadata->>'empty_context' = 'true'
                   ) AS empty_context_count,
                   count(*) FILTER (
                       WHERE metadata->>'llm_skipped' = 'true'
                   ) AS skipped_llm_count,
                   count(*) FILTER (WHERE metadata ? 'llm_skipped')
                       AS llm_skip_samples,
                   avg(CASE WHEN metadata->>'input_message_count' ~ '^[0-9]+$'
                       THEN (metadata->>'input_message_count')::numeric END)
                       AS average_context_messages,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)
                       AS latency_p50_ms,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                       AS latency_p95_ms
              FROM pipeline_events
             WHERE pipeline = 'guard_analysis' AND created_at >= :since
             GROUP BY event_name, metadata->>'analyzer', status
            """,
            {"since": since},
        )
        # UNRECOVERED failures: windowed guard.analysis.failed events on
        # chats that are CURRENTLY still in the failure-retry loop
        # (guard_chat_state.next_analysis_reason = 'analysis_failure_backoff'
        # — the worker's fixed 5-minute backoff). A chat that recovered
        # (a later successful analysis drained its backlog) or was
        # resolved operationally has the reason cleared or replaced, so
        # its failures stay windowed statistics and never affect the
        # overall health status on their own.
        unrecovered_failures = await self._one(
            session,
            """
            SELECT count(*) AS unrecovered
              FROM pipeline_events e
              JOIN guard_chat_state c
                ON c.child_user_id::text = e.user_id_hash
               AND c.chat_id = e.chat_id_hash
             WHERE e.pipeline = 'guard_analysis'
               AND e.event_name = 'guard.analysis.failed'
               AND e.created_at >= :since
               AND c.next_analysis_reason = 'analysis_failure_backoff'
            """,
            {"since": since},
        )
        scheduled = await self._one(
            session,
            """
            SELECT count(*) FILTER (WHERE next_analysis_at IS NOT NULL)
                       AS scheduled,
                   count(*) FILTER (WHERE next_analysis_at IS NOT NULL
                       AND next_analysis_at <= now()
                       AND activity_version > last_analyzed_version) AS overdue,
                   count(*) FILTER (WHERE next_analysis_at IS NOT NULL
                       AND next_analysis_at <= now()
                       AND activity_version > last_analyzed_version
                       AND next_analysis_at
                           < now() - :overdue_seconds * interval '1 second')
                       AS significantly_overdue,
                   min(next_analysis_at) AS oldest_due_at,
                   min(pending_since) AS oldest_pending_since
              FROM guard_chat_state
            """,
            {"overdue_seconds": self._settings.analysis_overdue_seconds},
        )
        legacy_attempts = await self._rows(
            session,
            """
            SELECT status, count(*) AS count,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (finished_at - started_at)))
                       AS latency_p50_s,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (finished_at - started_at)))
                       AS latency_p95_s
              FROM guard_analysis_attempts
             WHERE started_at >= :since
             GROUP BY status
            """,
            {"since": since},
        )
        skipped_contentless = await self._one(
            session,
            """
            SELECT count(*) AS skipped_batches,
                   coalesce(sum(CASE WHEN metadata->>'skipped_message_count'
                                     ~ '^[0-9]+$'
                                THEN (metadata->>'skipped_message_count')::bigint
                                ELSE 0 END), 0) AS skipped_messages
              FROM pipeline_events
             WHERE pipeline = 'guard_analysis'
               AND event_name = 'guard.analysis.skipped'
               AND created_at >= :since
            """,
            {"since": since},
        )
        return {
            "available": True,
            "security": security,
            "security_versions": security_versions,
            "exposure": exposure,
            "exposure_categories": exposure_categories,
            "newsletter": newsletter,
            "newsletter_versions": newsletter_versions,
            "security_roles": security_roles,
            "exposure_versions": exposure_versions,
            "decision_trends": decision_trends,
            "wfm": wfm,
            "wfm_versions": wfm_versions,
            "ai_call_attempts": ai_attempts,
            "ai_execution_metrics": ai_execution_metrics,
            "analysis_events": analysis_events,
            "skipped_contentless": skipped_contentless,
            "unrecovered_analysis_failures": unrecovered_failures["unrecovered"],
            "scheduled": scheduled,
            "legacy_attempts": legacy_attempts,
            "notes": (
                "Committed = an assessment row was written. AI call "
                "attempts (ai_usage_events) count billable provider calls "
                "including retries — an attempt is not a committed "
                "assessment. analysis_delay = created_at - window_end "
                "(last message in window to committed assessment). "
                "legacy_attempts cover the legacy worker's "
                "guard_analysis_attempts table only (empty under Guard "
                "Simple). Stale/superseded commits leave no assessment "
                "row — only legacy attempts record 'stale'. Uncertain "
                "assessments are valid analyzer outcomes, not analyzer "
                "failures."
            ),
        }

    # -- parent notifications ---------------------------------------------------------------------

    async def _notifications(
        self, session: AsyncSession, since: datetime, now: datetime
    ) -> dict[str, Any]:
        async def outcome_stats(kind: str) -> list[dict[str, Any]]:
            return await self._rows(
                session,
                f"""
                SELECT {_NOTIFICATION_OUTCOME_SQL} AS status,
                       count(*) AS count,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY
                           EXTRACT(EPOCH FROM (executed_at - created_at)))
                           FILTER (WHERE {_NOTIFICATION_SENT_SQL})
                           AS delivery_p50_s,
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY
                           EXTRACT(EPOCH FROM (executed_at - created_at)))
                           FILTER (WHERE {_NOTIFICATION_SENT_SQL})
                           AS delivery_p95_s,
                       min(created_at) AS oldest_scheduled_at,
                       max(executed_at) FILTER (WHERE status = 'failed')
                           AS last_failed_at
                  FROM scheduled_actions
                 WHERE created_at >= :since
                   AND {_NOTIFICATION_ACTION_FILTER_SQL}
                   AND payload->>'kind' = :kind
                 GROUP BY 1
                """,
                {"since": since, "kind": kind},
            )

        security_outcomes = await outcome_stats("guard_parent_attention")
        exposure_outcomes = await outcome_stats("guard_exposure_alert")
        newsletter_outcomes = await outcome_stats("guard_newsletter_alert")
        scheduled_actions = await self._rows(
            session,
            """
            SELECT status, count(*) AS count,
                   min(execute_at_utc) FILTER (WHERE status = 'pending')
                       AS oldest_pending_at,
                   count(*) FILTER (WHERE status = 'pending'
                       AND execute_at_utc
                           < now() - :overdue * interval '1 second')
                       AS overdue_pending,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (executed_at - created_at)))
                       AS total_latency_p50_s,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (executed_at - created_at)))
                       AS total_latency_p95_s
              FROM scheduled_actions
             WHERE created_at >= :since
               AND type IN ('send_bot_message', 'send_whatsapp_message')
             GROUP BY status
            """,
            {
                "since": since,
                "overdue": self._settings.notification_overdue_seconds,
            },
        )
        incidents = await self._one(
            session,
            """
            SELECT count(*) AS created,
                   count(*) FILTER (WHERE closed_at IS NULL) AS open,
                   count(*) FILTER (WHERE related_incident_id IS NOT NULL)
                       AS recurrences,
                   count(*) FILTER (WHERE notification_version > 1)
                       AS re_notified
              FROM alerted_incidents
             WHERE created_at >= :since
            """,
            {"since": since},
        )
        incidents_by_type = await self._rows(
            session,
            """
            SELECT alert_type, count(*) AS created,
                   count(*) FILTER (WHERE closed_at IS NULL) AS open,
                   count(*) FILTER (WHERE related_incident_id IS NOT NULL)
                       AS recurrences,
                   count(*) FILTER (WHERE notification_version > 1)
                       AS re_notified
              FROM alerted_incidents
             WHERE created_at >= :since
             GROUP BY alert_type
            """,
            {"since": since},
        )

        def _status_count(rows: list[dict[str, Any]], status: str) -> int:
            return sum(row["count"] for row in rows if row["status"] == status)

        all_outcomes = security_outcomes + exposure_outcomes + newsletter_outcomes
        return {
            "available": True,
            "security_outcomes": security_outcomes,
            "exposure_outcomes": exposure_outcomes,
            "newsletter_outcomes": newsletter_outcomes,
            "scheduled_actions": scheduled_actions,
            "incidents": incidents,
            "incidents_by_type": incidents_by_type,
            "summary": {
                "sent": _status_count(all_outcomes, "sent"),
                "scheduled": _status_count(all_outcomes, "scheduled"),
                "failed": _status_count(all_outcomes, "failed"),
                "skipped": _status_count(all_outcomes, "skipped"),
                "cancelled": _status_count(all_outcomes, "cancelled"),
                "indeterminate": _status_count(all_outcomes, "indeterminate"),
            },
            "notes": (
                "Metrics count Guard parent notifications only — "
                "scheduled_actions with kind guard_parent_attention, "
                "guard_exposure_alert or guard_newsletter_alert; feedback "
                "acknowledgments and other "
                "bot sends are excluded here but still visible under "
                "Scheduled send actions. 'sent' means the WhatsApp Business "
                "API accepted the send (the scheduler records the provider "
                "message id on the action) — no device delivery or read "
                "receipts are captured anywhere in Echo. 'skipped' sends "
                "completed without a provider send (e.g. an expired send "
                "window). Duplicate-incident suppression counts are not "
                "persisted by the incident matcher; recurrences (linked "
                "incidents) and re-notifications (notification_version > 1) "
                "are shown instead. All sends go through the independent bot "
                "infrastructure, never through monitored WAHA accounts."
            ),
        }

    # -- WAHA management & onboarding ----------------------------------------------------------------

    async def _management(
        self, session: AsyncSession, since: datetime, now: datetime
    ) -> dict[str, Any]:
        session_statuses = await self._rows(
            session,
            """
            SELECT status, count(*) AS count,
                   count(*) FILTER (WHERE pending_effect IS NOT NULL)
                       AS pending_effects,
                   max(last_status_at) AS last_status_at
              FROM waha_sessions
             GROUP BY status
            """,
        )
        raw_statuses = await self._rows(
            session,
            """
            SELECT raw_status, count(*) AS count
              FROM waha_sessions
             WHERE raw_status IS NOT NULL
             GROUP BY raw_status
            """,
        )
        commands_by_action = await self._rows(
            session,
            """
            SELECT action, status, count(*) AS count, max(attempts)
                       AS max_attempts,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (claimed_at - created_at)))
                       AS pickup_p50_s,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (claimed_at - created_at)))
                       AS pickup_p95_s,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (completed_at - claimed_at)))
                       AS execution_p50_s,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (completed_at - claimed_at)))
                       AS execution_p95_s,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (completed_at - created_at)))
                       AS total_p50_s,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (completed_at - created_at)))
                       AS total_p95_s
              FROM waha_commands
             WHERE created_at >= :since
             GROUP BY action, status
            """,
            {"since": since},
        )
        current = await self._one(
            session,
            """
            SELECT count(*) FILTER (WHERE status = 'pending') AS pending,
                   count(*) FILTER (WHERE status = 'claimed') AS claimed,
                   count(*) FILTER (WHERE status = 'claimed'
                       AND lease_expires_at < now()) AS expired_leases,
                   count(*) FILTER (WHERE status = 'failed'
                       AND last_error = 'attempt limit reached') AS exhausted,
                   min(created_at) FILTER (WHERE status IN ('pending', 'claimed'))
                       AS oldest_outstanding_at
              FROM waha_commands
            """,
        )
        onboarding = await self._one(
            session,
            """
            SELECT count(*) AS attempts,
                   count(*) FILTER (WHERE qr_updated_at IS NOT NULL) AS qr_ready,
                   count(*) FILTER (WHERE status = 'connected') AS working,
                   count(*) FILTER (WHERE status = 'connected'
                       AND qr_updated_at IS NOT NULL) AS paired,
                   count(*) FILTER (WHERE status IN
                       ('provisioning', 'connecting', 'pairing_required')
                       AND created_at < now() - :stale_hours * interval '1 hour')
                       AS stuck,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (qr_updated_at - created_at)))
                       AS allocation_to_qr_p50_s,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (qr_updated_at - created_at)))
                       AS allocation_to_qr_p95_s,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (last_status_at - qr_updated_at)))
                       AS qr_to_working_p50_s,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (last_status_at - qr_updated_at)))
                       AS qr_to_working_p95_s
              FROM waha_sessions
             WHERE created_at >= :since
            """,
            {"since": since, "stale_hours": 24},
        )
        failed_commands = await self._rows(
            session,
            """
            SELECT worker_id, action, count(*) AS count
              FROM waha_commands
             WHERE status = 'failed' AND created_at >= :since
             GROUP BY worker_id, action
             ORDER BY count DESC
             LIMIT 20
            """,
            {"since": since},
        )
        return {
            "available": True,
            "session_statuses": session_statuses,
            "raw_statuses": raw_statuses,
            "commands_by_action": commands_by_action,
            "commands_current": current,
            "failed_commands_by_worker": failed_commands,
            "onboarding": onboarding,
            "notes": (
                "Onboarding durations derive from surviving timestamps "
                "(created_at -> qr_updated_at -> last_status_at); "
                "last_status_at reflects the latest lifecycle event, so "
                "qr_to_working is approximate when later events overwrote "
                "the WORKING transition. Command pickup latency uses the "
                "latest claim (claimed_at is overwritten per attempt). "
                "Read-only dashboard — no management actions, no QR "
                "images or token hashes are ever exposed."
            ),
        }

    # -- AI usage and costs -----------------------------------------------------------------------

    async def _ai_costs(
        self, session: AsyncSession, since: datetime, now: datetime
    ) -> dict[str, Any]:
        overview = await self._one(
            session,
            f"""
            SELECT sum(estimated_cost_usd) AS total_cost_usd,
                   count(*) AS calls,
                   count(*) FILTER (WHERE status = 'success') AS successful_calls,
                   count(*) FILTER (WHERE status = 'error') AS failed_calls,
                   count(estimated_cost_usd) AS priced_calls,
                   count(*) FILTER (WHERE cost_source = 'unknown') AS unknown_cost_calls,
                   coalesce(sum(prompt_tokens), 0) AS prompt_tokens,
                   coalesce(sum(completion_tokens), 0) AS completion_tokens,
                   coalesce(sum(cached_tokens), 0) AS cached_tokens,
                   CASE WHEN count(*) FILTER (
                       WHERE usage_details->>'reasoning_tokens' ~ '^[0-9]+$'
                   ) > 0 THEN sum(CASE WHEN usage_details->>'reasoning_tokens'
                       ~ '^[0-9]+$' THEN (usage_details->>'reasoning_tokens')::bigint
                       ELSE 0 END) END AS reasoning_tokens,
                   count(DISTINCT logical_ref) AS logical_operations,
                   avg(duration_ms) AS latency_avg_ms,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)
                       AS latency_p50_ms,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                       AS latency_p95_ms
              FROM ai_usage_events
             WHERE created_at >= :since
               AND {_EXCLUDE_BATCH_MARKERS_SQL}
            """,
            {"since": since},
        )
        by_provider = await self._rows(
            session,
            f"""
            SELECT provider, count(*) AS calls,
                   sum(estimated_cost_usd) AS cost_usd,
                   coalesce(sum(total_tokens), 0) AS total_tokens
              FROM ai_usage_events
             WHERE created_at >= :since
               AND {_EXCLUDE_BATCH_MARKERS_SQL}
             GROUP BY provider
            """,
            {"since": since},
        )
        by_operation = await self._rows(
            session,
            f"""
            SELECT operation, count(*) AS calls,
                   sum(estimated_cost_usd) AS cost_usd
              FROM ai_usage_events
             WHERE created_at >= :since
               AND {_EXCLUDE_BATCH_MARKERS_SQL}
             GROUP BY operation
             ORDER BY cost_usd DESC
            """,
            {"since": since},
        )
        by_model = await self._rows(
            session,
            f"""
            SELECT provider, model, price_version, count(*) AS calls,
                   sum(estimated_cost_usd) AS cost_usd,
                   coalesce(sum(prompt_tokens), 0) AS prompt_tokens,
                   coalesce(sum(completion_tokens), 0) AS completion_tokens,
                   coalesce(sum(cached_tokens), 0) AS cached_tokens
              FROM ai_usage_events
             WHERE created_at >= :since
               AND {_EXCLUDE_BATCH_MARKERS_SQL}
             GROUP BY provider, model, price_version
             ORDER BY cost_usd DESC
            """,
            {"since": since},
        )
        by_cost_source = await self._rows(
            session,
            f"""
            SELECT cost_source, count(*) AS calls,
                   sum(estimated_cost_usd) AS cost_usd
              FROM ai_usage_events
             WHERE created_at >= :since
               AND {_EXCLUDE_BATCH_MARKERS_SQL}
             GROUP BY cost_source
             ORDER BY cost_usd DESC NULLS LAST
            """,
            {"since": since},
        )
        cache_metrics = await self._cache_metrics(session, since)
        cache_components, cache_elapsed = await self._cache_elapsed_metrics(
            session, since
        )
        cognitive_breakdown = await self._cognitive_breakdown(session, since)
        calendar = await self._calendar_windows(session, now)
        guard_user_economics = await self._guard_user_economics(session, now)
        by_child = await self._rows(
            session,
            f"""
            SELECT child_user_id::text AS child_user_id, count(*) AS calls,
                   coalesce(sum(estimated_cost_usd), 0) AS cost_usd
              FROM ai_usage_events
             WHERE created_at >= :since AND child_user_id IS NOT NULL
               AND {_EXCLUDE_BATCH_MARKERS_SQL}
             GROUP BY child_user_id
             ORDER BY cost_usd DESC
             LIMIT 50
            """,
            {"since": since},
        )
        daily = await self._rows(
            session,
            f"""
            SELECT date_trunc('day', created_at) AS day, count(*) AS calls,
                   sum(estimated_cost_usd) AS cost_usd,
                   sum(total_tokens) AS total_tokens
              FROM ai_usage_events
             WHERE created_at >= :since
               AND {_EXCLUDE_BATCH_MARKERS_SQL}
             GROUP BY 1
             ORDER BY 1
            """,
            {"since": since},
        )
        run_rate = await self._one(
            session,
            f"""
            SELECT sum(estimated_cost_usd) AS cost_usd,
                   count(*) AS calls,
                   count(estimated_cost_usd) AS priced_calls,
                   count(DISTINCT date_trunc('day', created_at)) AS active_days
              FROM ai_usage_events
             WHERE created_at >= :since
               AND {_EXCLUDE_BATCH_MARKERS_SQL}
            """,
            {"since": now - timedelta(days=7)},
        )
        committed = (
            await session.execute(
                text(
                    """
                    SELECT (SELECT count(*) FROM guard_simple_assessments
                             WHERE created_at >= :since)
                         + (SELECT count(*) FROM guard_exposure_assessments
                             WHERE created_at >= :since)
                         + (SELECT count(*) FROM guard_newsletter_assessments
                             WHERE created_at >= :since)
                    """
                ),
                {"since": since},
            )
        ).scalar() or 0
        monitored = (
            await session.execute(
                text("SELECT count(DISTINCT user_id) FROM whatsapp_connections")
            )
        ).scalar() or 0
        active_ai_users = (
            await session.execute(
                text(
                    "SELECT count(DISTINCT child_user_id) FROM ai_usage_events "
                    "WHERE created_at >= :since AND child_user_id IS NOT NULL"
                ),
                {"since": since},
            )
        ).scalar() or 0
        total_cost = (
            float(overview["total_cost_usd"])
            if overview["total_cost_usd"] is not None
            else None
        )
        return {
            "available": True,
            "overview": overview,
            "by_provider": by_provider,
            "by_operation": by_operation,
            "by_model": by_model,
            "by_cost_source": by_cost_source,
            "cache_metrics": cache_metrics,
            "cache_elapsed_buckets": cache_elapsed,
            "cache_elapsed_components": cache_components,
            "by_child": by_child,
            "daily": daily,
            "cognitive_breakdown": cognitive_breakdown,
            "calendar": calendar,
            "guard_user_economics": guard_user_economics,
            "monitored_users": int(monitored),
            "active_ai_users": int(active_ai_users),
            "cost_per_monitored_user_usd": (
                round(total_cost / monitored, 6)
                if total_cost is not None and monitored
                else None
            ),
            "cost_per_active_ai_user_usd": (
                round(total_cost / active_ai_users, 6)
                if total_cost is not None and active_ai_users
                else None
            ),
            "cost_per_execution_usd": (
                round(total_cost / int(overview["calls"]), 6)
                if total_cost is not None
                and overview.get("calls")
                and overview.get("priced_calls") == overview.get("calls")
                else None
            ),
            "cost_per_priced_execution_usd": (
                round(total_cost / int(overview["priced_calls"]), 6)
                if total_cost is not None and overview.get("priced_calls")
                else None
            ),
            "monthly_run_rate_usd": (
                round(float(run_rate["cost_usd"]) / 7 * 30, 6)
                if run_rate["cost_usd"] is not None
                and run_rate["active_days"] >= 3
                and run_rate["priced_calls"] == run_rate["calls"]
                else None
            ),
            "monthly_run_rate_observed_days": int(run_rate["active_days"] or 0),
            "cost_per_committed_analysis_usd": (
                round(total_cost / committed, 6)
                if total_cost is not None and committed
                else None
            ),
            "notes": (
                "estimated_cost_usd is list-price exposure from the "
                "versioned pricing.yaml (measured usage), NOT the billed "
                "amount — see AGENTS.md incentivized tier. Retries are "
                "approximated by calls - logical_operations (logical_ref "
                "groups related attempts; best-effort). Model latency "
                "requires call sites passing duration_ms; older rows have "
                "no sample (N/A). Cost per monitored user uses current connection count; active AI users are distinct attributed child IDs in-window, while total cost includes unattributed operations. Infrastructure/VM costs are not in Echo. "
                "cache_metrics covers token-usage calls in the selected "
                "period grouped by component/provider/model/price_version. "
                "cached_tokens/cache_write_tokens are provider-reported; "
                "rows without cache telemetry have NULL cached_tokens and "
                "are excluded from telemetry denominators (not counted as "
                "misses). token_cache_hit_rate uses only calls that "
                "reported cache-read telemetry; request_cache_hit_rate uses "
                "calls that reported any cache telemetry; "
                "telemetry_coverage is the share of calls with telemetry. "
                "Cost comparisons (cost_without_caching_usd vs "
                "actual_cost_usd -> cache_savings_*) cover exactly the same "
                "eligible events — cache telemetry present AND "
                "cost_source='measured_usage_priced' (fallback estimates and "
                "unknown-cost events excluded) — and only when the group's "
                "price_version matches the active pricing config, so "
                "savings never mix pricing eras (mismatched versions show "
                "N/A). All costs are list-price ESTIMATES from pricing.yaml "
                "— NOT provider-invoiced amounts (see the incentivized-tier "
                "note in AGENTS.md). cache_elapsed_buckets buckets calls by "
                "elapsed time since the previous invocation sharing "
                "child_user_id + coalesce(cache_group, logical_ref) + "
                "operation + provider + model — cache_group is the dedicated "
                "chat-scoped key for call sites whose logical_ref is not "
                "chat-scoped (e.g. judges keyed by assessment_id); "
                "logical_ref is the fallback. Rows with neither are "
                "excluded, as are first calls per partition. "
                "cache_elapsed_components preserves the same metrics per "
                "elapsed_bucket × component × provider × model × "
                "price_version (with latency); cache_elapsed_buckets is the "
                "token-weighted aggregate per bucket. Cost fields cover "
                "current-price-version eligible events only."
            ),
        }

    async def _cognitive_breakdown(
        self, session: AsyncSession, since: datetime
    ) -> dict[str, Any]:
        """Cognitive Analyzer per-stage usage, costs and outcomes.

        One ``guard_cognitive_stage`` ledger row exists per actual model
        call (priced; cached tokens are populated only when the provider
        reports them, otherwise NULL); the non-billable
        ``guard_cognitive`` marker rows carry the batch dimensions
        (end-to-end latency, policy outcome, failure codes). Stage metrics
        are call-level; batch latency comes from the marker rows only —
        stages run in parallel and are never summed.
        """
        per_stage = await self._rows(
            session,
            f"""
            SELECT usage_details->>'stage' AS stage, model, count(*) AS calls,
                   sum(prompt_tokens) AS input_tokens,
                   sum(cached_tokens) AS cached_tokens,
                   sum(completion_tokens) AS output_tokens,
                   sum(estimated_cost_usd) AS cost_usd,
                   avg(duration_ms) AS latency_avg_ms,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                       AS latency_p95_ms,
                   count(*) FILTER (WHERE status = 'error') AS errors,
                   count(*) FILTER (
                       WHERE usage_details->>'token_telemetry' = 'missing'
                   ) AS unknown_token_calls
              FROM ai_usage_events
             WHERE operation = '{COGNITIVE_STAGE_OPERATION}' AND created_at >= :since
             GROUP BY 1, 2
             ORDER BY cost_usd DESC NULLS LAST
            """,
            {"since": since},
        )
        # Complete the stage table with zero-count canonical stages when
        # the cognitive analyzer ran in-window — a missing stage is then a
        # true zero. With no stage rows at all the analyzer did not run in
        # the window: no fabricated zero rows, per-row NULLs (cached
        # tokens, latency without samples) stay NULL.
        if per_stage:
            seen_stages = {row["stage"] for row in per_stage}
            for stage in COGNITIVE_STAGE_KEYS:
                if stage not in seen_stages:
                    per_stage.append(
                        {
                            "stage": stage,
                            "model": None,
                            "calls": 0,
                            "input_tokens": 0,
                            "cached_tokens": None,
                            "output_tokens": 0,
                            "cost_usd": None,
                            "latency_avg_ms": None,
                            "latency_p95_ms": None,
                            "errors": 0,
                            "unknown_token_calls": 0,
                        }
                    )
        by_channel = await self._rows(
            session,
            f"""
            SELECT usage_details->>'channel' AS channel, count(*) AS calls,
                   sum(estimated_cost_usd) AS cost_usd
              FROM ai_usage_events
             WHERE operation = '{COGNITIVE_STAGE_OPERATION}' AND created_at >= :since
             GROUP BY 1
             ORDER BY 1
            """,
            {"since": since},
        )
        daily = await self._rows(
            session,
            f"""
            SELECT date_trunc('day', created_at) AS day, count(*) AS calls,
                   sum(estimated_cost_usd) AS cost_usd,
                   sum(prompt_tokens) AS input_tokens,
                   sum(completion_tokens) AS output_tokens
              FROM ai_usage_events
             WHERE operation = '{COGNITIVE_STAGE_OPERATION}' AND created_at >= :since
             GROUP BY 1
             ORDER BY 1
            """,
            {"since": since},
        )
        stage_errors = await self._rows(
            session,
            f"""
            SELECT usage_details->>'stage' AS stage, count(*) AS errors,
                   sum(estimated_cost_usd) AS cost_usd
              FROM ai_usage_events
             WHERE operation = '{COGNITIVE_STAGE_OPERATION}' AND created_at >= :since
               AND status = 'error'
             GROUP BY 1
             ORDER BY 2 DESC
            """,
            {"since": since},
        )
        batches = await self._one(
            session,
            f"""
            SELECT count(*) AS batches,
                   count(*) FILTER (WHERE status = 'error') AS failed_batches,
                   count(*) FILTER (
                       WHERE usage_details->>'cognitive_status' = 'requires_review'
                   ) AS requires_review_batches,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)
                       AS batch_latency_p50_ms,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                       AS batch_latency_p95_ms
              FROM ai_usage_events
             WHERE operation = '{COGNITIVE_BATCH_OPERATION}' AND created_at >= :since
            """,
            {"since": since},
        )
        outcomes = await self._rows(
            session,
            f"""
            SELECT usage_details->>'cognitive_status' AS status,
                   usage_details->>'cognitive_policy_decision' AS policy_decision,
                   count(*) AS count
              FROM ai_usage_events
             WHERE operation = '{COGNITIVE_BATCH_OPERATION}' AND created_at >= :since
               AND usage_details->>'cognitive_status' IS NOT NULL
             GROUP BY 1, 2
             ORDER BY 3 DESC
            """,
            {"since": since},
        )
        failure_codes = await self._rows(
            session,
            f"""
            SELECT usage_details->>'cognitive_failure_code' AS failure_code,
                   count(*) AS count
              FROM ai_usage_events
             WHERE operation = '{COGNITIVE_BATCH_OPERATION}' AND created_at >= :since
               AND usage_details->>'cognitive_failure_code' IS NOT NULL
             GROUP BY 1
             ORDER BY 2 DESC
            """,
            {"since": since},
        )
        # Model distribution across stage calls (client-side over the
        # per-stage rows — one row per stage × model).
        by_model: dict[str, dict[str, Any]] = {}
        for row in per_stage:
            model = row.get("model")
            if not model:
                continue
            entry = by_model.setdefault(
                model, {"model": model, "calls": 0, "cost_usd": None}
            )
            entry["calls"] += int(row["calls"] or 0)
            if row.get("cost_usd") is not None:
                entry["cost_usd"] = (entry["cost_usd"] or 0) + float(row["cost_usd"])
        model_calls = sum(entry["calls"] for entry in by_model.values())
        batch_count = int(batches["batches"] or 0)
        return {
            "per_stage": per_stage,
            "by_model": sorted(by_model.values(), key=lambda r: -(r["cost_usd"] or 0)),
            "by_channel": by_channel,
            "daily": daily,
            "stage_errors": stage_errors,
            "batches": batches,
            "outcomes": outcomes,
            "failure_codes": failure_codes,
            "model_calls": model_calls,
            "calls_per_batch": (
                round(model_calls / batch_count, 2) if batch_count else None
            ),
            "notes": (
                "Per-stage metrics are individual model calls "
                "(guard_cognitive_stage rows, priced); batch metrics come from "
                "the non-billable guard_cognitive marker rows — end-to-end "
                "batch latency is the marker's duration (stages run in "
                "parallel and are never summed). cached_tokens is provider-reported; "
                "historical or missing telemetry is NULL (unknown, not zero). "
                "unknown_token_calls counts "
                "calls whose token usage is unknown (failed calls priced "
                "via fallback assumptions — estimates, not measurements). "
                "Retries are not separately countable: no stable batch "
                "identity is persisted, and normal subsequent-message "
                "batches in the same chat are not retries — failed batches "
                "(retried by the worker's fixed 300 s backoff) are the "
                "retryable signal, never a chat-reference approximation. "
                "Non-billable markers are excluded from provider-call, "
                "unknown-cost, latency and projection-eligibility metrics; "
                "historical pre-change batch rows keep their recorded "
                "costs."
            ),
        }

    async def _calendar_windows(
        self, session: AsyncSession, now: datetime
    ) -> dict[str, Any]:
        """Fixed calendar-window aggregates (UTC conventions).

        Independent of the selected snapshot period: ``today`` is the UTC
        calendar day and ``month_to_date`` runs from the UTC month start.
        The Guard scope is the Guard-pipeline operation set; analyzed
        batches are cognitive batch marker rows (one per analyzed window).
        """
        windows: dict[str, Any] = {}
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        for name, start in (
            ("today", datetime.combine(now.date(), time.min, tzinfo=timezone.utc)),
            ("month_to_date", month_start),
        ):
            totals = await self._one(
                session,
                f"""
                SELECT sum(estimated_cost_usd) AS total_cost_usd,
                       count(*) AS model_calls
                  FROM ai_usage_events
                 WHERE created_at >= :since
                   AND {_EXCLUDE_BATCH_MARKERS_SQL}
                """,
                {"since": start},
            )
            guard = await self._one(
                session,
                f"""
                SELECT sum(estimated_cost_usd) AS guard_cost_usd,
                       count(*) AS guard_model_calls,
                       sum(estimated_cost_usd) FILTER (WHERE child_user_id IS NOT NULL)
                           AS attributed_guard_cost_usd,
                       count(DISTINCT child_user_id) AS active_guard_children
                  FROM ai_usage_events
                 WHERE operation IN ({_GUARD_AI_OPERATIONS_SQL})
                   AND created_at >= :since
                   AND {_EXCLUDE_BATCH_MARKERS_SQL}
                """,
                {"since": start},
            )
            batches = await self._one(
                session,
                f"""
                SELECT count(*) AS guard_batches
                  FROM ai_usage_events
                 WHERE operation = '{COGNITIVE_BATCH_OPERATION}' AND created_at >= :since
                """,
                {"since": start},
            )
            guard_cost = (
                float(guard["guard_cost_usd"])
                if guard["guard_cost_usd"] is not None
                else None
            )
            batch_count = int(batches["guard_batches"] or 0)
            windows[name] = {
                "since": start,
                "total_cost_usd": (
                    float(totals["total_cost_usd"])
                    if totals["total_cost_usd"] is not None
                    else None
                ),
                "model_calls": int(totals["model_calls"] or 0),
                "guard_cost_usd": guard_cost,
                "guard_model_calls": int(guard["guard_model_calls"] or 0),
                "active_guard_children": int(guard["active_guard_children"] or 0),
                "guard_batches": batch_count,
                "guard_cost_per_batch_usd": (
                    round(guard_cost / batch_count, 6)
                    if guard_cost is not None and batch_count
                    else None
                ),
                "guard_cost_per_active_child_usd": (
                    round(
                        float(guard["attributed_guard_cost_usd"])
                        / int(guard["active_guard_children"]),
                        6,
                    )
                    if guard["attributed_guard_cost_usd"] is not None
                    and guard["active_guard_children"]
                    else None
                ),
            }
        return windows

    async def _guard_user_economics(
        self, session: AsyncSession, now: datetime
    ) -> dict[str, Any]:
        """Trailing seven-day known AI spend / enrolled, provisioned child-days.

        A child contributes elapsed time since both enrollment and first
        connection creation (bounded by the window), including quiet days.
        Current active links are deduplicated; this approximates exposure,
        not historical socket uptime. Only costs attributable to the same
        cohort and exposure interval enter the numerator. Unattributed
        usage is reported separately rather than assigned to children.
        """
        row = await self._one(
            session,
            f"""
            WITH enrollment AS (
                SELECT child_user_id, min(coalesce(
                    safety_enabled_at, guardian_authorized_at, created_at
                )) AS enrolled_at
                  FROM guardian_child_links
                 WHERE status = 'active'
                 GROUP BY child_user_id
            ), connections AS (
                SELECT user_id, min(created_at) AS provisioned_at
                  FROM whatsapp_connections
                 GROUP BY user_id
            ), cohort AS (
                SELECT child_user_id,
                       greatest(enrolled_at, provisioned_at,
                                CAST(:start AS timestamptz)) AS observed_since
                  FROM enrollment JOIN connections ON user_id = child_user_id
                 WHERE greatest(enrolled_at, provisioned_at) < :now
            ), scoped AS (
                SELECT e.*
                  FROM ai_usage_events e
                 WHERE e.created_at >= :start AND e.created_at < :now
                   AND (operation IN ({_GUARD_AI_OPERATIONS_SQL})
                        OR operation IN ({_GUARD_MEDIA_OPERATIONS_SQL}))
                   AND {_EXCLUDE_BATCH_MARKERS_SQL}
            ), attributed AS (
                SELECT e.*
                  FROM scoped e JOIN cohort c USING (child_user_id)
                 WHERE e.created_at >= c.observed_since
            )
            SELECT (SELECT count(*) FROM cohort) AS children,
                   (SELECT sum(extract(epoch FROM
                       (CAST(:now AS timestamptz) - observed_since)) / 86400)
                      FROM cohort) AS child_days,
                   count(*) AS calls,
                   count(*) FILTER (WHERE estimated_cost_usd IS NULL)
                       AS unknown_cost_calls,
                   count(DISTINCT (created_at AT TIME ZONE 'UTC')::date)
                       FILTER (WHERE operation IN ({_GUARD_AI_OPERATIONS_SQL}))
                       AS active_days,
                   sum(estimated_cost_usd)
                       FILTER (WHERE operation IN ({_GUARD_AI_OPERATIONS_SQL}))
                       AS pipeline_cost,
                   sum(estimated_cost_usd)
                       FILTER (WHERE operation IN ({_GUARD_MEDIA_OPERATIONS_SQL}))
                       AS media_cost,
                   sum(estimated_cost_usd) AS attributed_cost,
                   (SELECT sum(estimated_cost_usd) FROM scoped
                     WHERE child_user_id IS NULL) AS unattributed_cost
              FROM attributed
            """,
            {"start": now - timedelta(days=7), "now": now},
        )
        child_days = float(row["child_days"] or 0)
        eligible = child_days > 0 and int(row["active_days"] or 0) >= 3

        def projected(cost: Any) -> float | None:
            return (
                round(float(cost) / child_days * 30, 6)
                if eligible and cost is not None
                else None
            )

        return {
            **row,
            "child_days": round(child_days, 3),
            "projected_pipeline_monthly_per_child_usd": projected(row["pipeline_cost"]),
            "projected_total_monthly_per_child_usd": projected(row["attributed_cost"]),
            "window_days": 7,
        }

    async def _cache_metrics(
        self, session: AsyncSession, since: datetime
    ) -> list[dict[str, Any]]:
        """Prompt-cache efficiency per AI component, provider, model, price version.

        Hit rates are computed only over calls with cache telemetry;
        ``telemetry_coverage`` reports what share of calls had telemetry at
        all. Cost comparisons use only cache-eligible events
        (``_CACHE_ELIGIBLE_SQL``) recorded under the current price version —
        see :meth:`_cache_cost_fields`. See the ``ai_costs`` notes.
        """
        rows = await self._rows(
            session,
            f"""
            WITH scoped AS (
                SELECT operation, provider, model, price_version, status,
                       prompt_tokens, completion_tokens, cached_tokens,
                       estimated_cost_usd, cost_source, duration_ms,
                       {_CACHE_WRITE_N_SQL} AS cache_write_n,
                       {_HAS_CACHE_TELEMETRY_SQL} AS has_cache_telemetry
                  FROM ai_usage_events
                 WHERE created_at >= :since
                   AND usage_type = 'tokens'
                   AND {_EXCLUDE_BATCH_MARKERS_SQL}
            )
            SELECT operation, provider, model, price_version,
                   count(*) AS calls,
                   count(*) FILTER (WHERE status = 'success')
                       AS successful_calls,
                   count(*) FILTER (WHERE status = 'error') AS failed_calls,
                   coalesce(sum(prompt_tokens), 0) AS prompt_tokens,
                   coalesce(sum(completion_tokens), 0) AS completion_tokens,
                   coalesce(sum(cached_tokens), 0) AS cached_tokens,
                   coalesce(sum(cache_write_n), 0) AS cache_write_tokens,
                   coalesce(sum(
                       CASE WHEN prompt_tokens IS NULL THEN 0
                            ELSE greatest(
                                prompt_tokens
                                - coalesce(cached_tokens, 0)
                                - cache_write_n, 0)
                       END), 0) AS uncached_input_tokens,
                   count(*) FILTER (WHERE has_cache_telemetry)
                       AS telemetry_calls,
                   count(*) FILTER (WHERE cached_tokens > 0)
                       AS cache_hit_calls,
                   coalesce(sum(prompt_tokens)
                            FILTER (WHERE cached_tokens IS NOT NULL), 0)
                       AS read_telemetry_prompt_tokens,
                   coalesce(sum(cached_tokens)
                            FILTER (WHERE cached_tokens IS NOT NULL), 0)
                       AS read_telemetry_cached_tokens,
                   count(*) FILTER (WHERE {_CACHE_ELIGIBLE_SQL})
                       AS eligible_calls,
                   coalesce(sum(prompt_tokens)
                            FILTER (WHERE {_CACHE_ELIGIBLE_SQL}), 0)
                       AS eligible_prompt_tokens,
                   coalesce(sum(completion_tokens)
                            FILTER (WHERE {_CACHE_ELIGIBLE_SQL}), 0)
                       AS eligible_completion_tokens,
                   coalesce(sum(cached_tokens)
                            FILTER (WHERE {_CACHE_ELIGIBLE_SQL}), 0)
                       AS eligible_cached_tokens,
                   coalesce(sum(cache_write_n)
                            FILTER (WHERE {_CACHE_ELIGIBLE_SQL}), 0)
                       AS eligible_cache_write_tokens,
                   sum(estimated_cost_usd)
                       FILTER (WHERE {_CACHE_ELIGIBLE_SQL})
                       AS eligible_cost_usd,
                   avg(duration_ms) AS latency_avg_ms,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)
                       AS latency_p50_ms,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                       AS latency_p95_ms
              FROM scoped
             GROUP BY operation, provider, model, price_version
             ORDER BY eligible_cost_usd DESC NULLS LAST, calls DESC
            """,
            {"since": since},
        )
        metrics: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            self._cache_rate_fields(item)
            item.update(self._cache_cost_fields(**self._eligible_cost_args(item)))
            metrics.append(item)
        return metrics

    @staticmethod
    def _cache_rate_fields(item: dict[str, Any]) -> None:
        """Token/request hit rates + telemetry coverage from summed columns.

        ``token_cache_hit_rate`` is cached reads over input tokens summed
        only over calls that reported cache-read telemetry (token-weighted,
        never an average of per-call rates). ``request_cache_hit_rate`` is
        calls with cached tokens over calls with any cache telemetry.
        ``telemetry_coverage`` is the share of calls reporting telemetry.
        """
        calls = int(item.get("calls") or 0)
        telemetry_calls = int(item.get("telemetry_calls") or 0)
        cache_hit_calls = int(item.get("cache_hit_calls") or 0)
        read_prompt = int(item.get("read_telemetry_prompt_tokens") or 0)
        read_cached = int(item.get("read_telemetry_cached_tokens") or 0)
        item["token_cache_hit_rate"] = (
            round(read_cached / read_prompt, 6) if read_prompt > 0 else None
        )
        item["request_cache_hit_rate"] = (
            round(cache_hit_calls / telemetry_calls, 6) if telemetry_calls > 0 else None
        )
        item["telemetry_coverage"] = (
            round(telemetry_calls / calls, 6) if calls > 0 else None
        )

    @staticmethod
    def _eligible_cost_args(item: dict[str, Any]) -> dict[str, Any]:
        """Map a grouped cache-metrics row to :meth:`_cache_cost_fields` args."""
        return {
            "provider": item["provider"],
            "model": item["model"],
            "price_version": item["price_version"],
            "prompt_tokens": int(item["eligible_prompt_tokens"] or 0),
            "completion_tokens": int(item["eligible_completion_tokens"] or 0),
            "cached_tokens": int(item["eligible_cached_tokens"] or 0),
            "cache_write_tokens": int(item["eligible_cache_write_tokens"] or 0),
            "cost_usd": item["eligible_cost_usd"],
        }

    async def _cache_elapsed_metrics(
        self, session: AsyncSession, since: datetime
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Cache efficiency by elapsed time since the previous invocation.

        Returns ``(components, overview)``. ``components`` preserves the
        ``elapsed_bucket × operation × provider × model × price_version``
        grouping so each analyzer/judge can be compared independently;
        ``overview`` aggregates each bucket across components (token-weighted
        hit rates, summed savings).

        "Previous" means the prior ``ai_usage_events`` row sharing
        ``(child_user_id, coalesce(cache_group, logical_ref), operation,
        provider, model)`` — ``cache_group`` is the dedicated chat-scoped key
        (set by call sites whose ``logical_ref`` is not chat-scoped, e.g.
        judges); otherwise ``logical_ref`` is used. Rows with neither are
        excluded, as are first calls per partition. See the ``ai_costs``
        notes for cost-field semantics.
        """
        rows = await self._rows(
            session,
            f"""
            WITH ordered AS (
                SELECT child_user_id,
                       coalesce(cache_group, logical_ref) AS cache_partition,
                       operation, provider, model, price_version,
                       prompt_tokens, completion_tokens,
                       cached_tokens, estimated_cost_usd, cost_source,
                       duration_ms, created_at, invocation_id,
                       lag(created_at) OVER (
                           PARTITION BY child_user_id,
                                        coalesce(cache_group, logical_ref),
                                        operation, provider, model
                           ORDER BY created_at, invocation_id
                       ) AS prev_created_at,
                       {_CACHE_WRITE_N_SQL} AS cache_write_n,
                       {_HAS_CACHE_TELEMETRY_SQL} AS has_cache_telemetry
                  FROM ai_usage_events
                 WHERE created_at >= :since
                   AND usage_type = 'tokens'
                   AND (cache_group IS NOT NULL OR logical_ref IS NOT NULL)
                   AND {_EXCLUDE_BATCH_MARKERS_SQL}
            ), bucketed AS (
                SELECT *,
                       CASE
                           WHEN prev_created_at IS NULL THEN NULL
                           WHEN extract(epoch FROM
                                        created_at - prev_created_at) < 60
                               THEN 'under_1m'
                           WHEN extract(epoch FROM
                                        created_at - prev_created_at) < 300
                               THEN '1m_5m'
                           WHEN extract(epoch FROM
                                        created_at - prev_created_at) < 900
                               THEN '5m_15m'
                           WHEN extract(epoch FROM
                                        created_at - prev_created_at) < 1800
                               THEN '15m_30m'
                           WHEN extract(epoch FROM
                                        created_at - prev_created_at) < 3600
                               THEN '30m_60m'
                           ELSE 'over_60m'
                       END AS elapsed_bucket
                  FROM ordered
            )
            SELECT elapsed_bucket, operation, provider, model, price_version,
                   count(*) AS calls,
                   count(*) FILTER (WHERE has_cache_telemetry)
                       AS telemetry_calls,
                   count(*) FILTER (WHERE cached_tokens > 0)
                       AS cache_hit_calls,
                   coalesce(sum(prompt_tokens), 0) AS prompt_tokens,
                   coalesce(sum(cached_tokens), 0) AS cached_tokens,
                   coalesce(sum(cache_write_n), 0) AS cache_write_tokens,
                   coalesce(sum(
                       CASE WHEN prompt_tokens IS NULL THEN 0
                            ELSE greatest(
                                prompt_tokens
                                - coalesce(cached_tokens, 0)
                                - cache_write_n, 0)
                       END), 0) AS uncached_input_tokens,
                   coalesce(sum(prompt_tokens)
                            FILTER (WHERE cached_tokens IS NOT NULL), 0)
                       AS read_telemetry_prompt_tokens,
                   coalesce(sum(cached_tokens)
                            FILTER (WHERE cached_tokens IS NOT NULL), 0)
                       AS read_telemetry_cached_tokens,
                   count(*) FILTER (WHERE {_CACHE_ELIGIBLE_SQL})
                       AS eligible_calls,
                   coalesce(sum(prompt_tokens)
                            FILTER (WHERE {_CACHE_ELIGIBLE_SQL}), 0)
                       AS eligible_prompt_tokens,
                   coalesce(sum(completion_tokens)
                            FILTER (WHERE {_CACHE_ELIGIBLE_SQL}), 0)
                       AS eligible_completion_tokens,
                   coalesce(sum(cached_tokens)
                            FILTER (WHERE {_CACHE_ELIGIBLE_SQL}), 0)
                       AS eligible_cached_tokens,
                   coalesce(sum(cache_write_n)
                            FILTER (WHERE {_CACHE_ELIGIBLE_SQL}), 0)
                       AS eligible_cache_write_tokens,
                   sum(estimated_cost_usd)
                       FILTER (WHERE {_CACHE_ELIGIBLE_SQL})
                       AS eligible_cost_usd,
                   avg(duration_ms) AS latency_avg_ms,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)
                       AS latency_p50_ms,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                       AS latency_p95_ms
              FROM bucketed
             WHERE elapsed_bucket IS NOT NULL
             GROUP BY elapsed_bucket, operation, provider, model, price_version
             ORDER BY calls DESC
            """,
            {"since": since},
        )
        components: list[dict[str, Any]] = []
        buckets: dict[str, dict[str, Any]] = {}
        for row in rows:
            item = dict(row)
            self._cache_rate_fields(item)
            item.update(self._cache_cost_fields(**self._eligible_cost_args(item)))
            components.append(item)
            # Overview accumulates the same token sums (token-weighted hit
            # rates) and only cost fields from rows whose price_version
            # matched the active rate card — identical eligible events on
            # both sides of the savings comparison.
            agg = buckets.setdefault(item["elapsed_bucket"], _new_elapsed_bucket())
            for key in (
                "calls",
                "telemetry_calls",
                "cache_hit_calls",
                "prompt_tokens",
                "cached_tokens",
                "cache_write_tokens",
                "uncached_input_tokens",
                "read_telemetry_prompt_tokens",
                "read_telemetry_cached_tokens",
            ):
                agg[key] += int(item[key] or 0)
            if item["cost_without_caching_usd"] is not None:
                agg["_no_cache_usd"] += item["cost_without_caching_usd"]
                agg["_actual_usd"] += item["actual_cost_usd"] or 0.0
                agg["_cost_rows"] += 1
        overview: list[dict[str, Any]] = []
        for name in _CACHE_ELAPSED_BUCKET_ORDER:
            bucket = buckets.get(name)
            if bucket is None:
                continue
            agg = bucket
            item = {
                "elapsed_bucket": name,
                "calls": agg["calls"],
                "telemetry_calls": agg["telemetry_calls"],
                "cache_hit_calls": agg["cache_hit_calls"],
                "prompt_tokens": agg["prompt_tokens"],
                "cached_tokens": agg["cached_tokens"],
                "cache_write_tokens": agg["cache_write_tokens"],
                "uncached_input_tokens": agg["uncached_input_tokens"],
                "read_telemetry_prompt_tokens": agg["read_telemetry_prompt_tokens"],
                "read_telemetry_cached_tokens": agg["read_telemetry_cached_tokens"],
            }
            self._cache_rate_fields(item)
            if agg["_cost_rows"]:
                no_cache = agg["_no_cache_usd"]
                actual = agg["_actual_usd"]
                item["cost_without_caching_usd"] = no_cache
                item["actual_cost_usd"] = actual
                item["cache_savings_usd"] = no_cache - actual
                item["cache_savings_pct"] = (
                    round((no_cache - actual) / no_cache * 100, 4)
                    if no_cache > 0
                    else None
                )
            else:
                item["cost_without_caching_usd"] = None
                item["actual_cost_usd"] = None
                item["cache_savings_usd"] = None
                item["cache_savings_pct"] = None
            overview.append(item)
        # Stable component ordering: bucket order, then calls desc.
        bucket_rank = {name: i for i, name in enumerate(_CACHE_ELAPSED_BUCKET_ORDER)}
        components.sort(
            key=lambda x: (bucket_rank.get(x["elapsed_bucket"], 99), -x["calls"])
        )
        return components, overview

    def _cache_cost_fields(
        self,
        *,
        provider: Any,
        model: Any,
        price_version: Any,
        prompt_tokens: int,
        completion_tokens: int,
        cached_tokens: int,
        cache_write_tokens: int,
        cost_usd: Any,
    ) -> dict[str, Any]:
        """Cost comparison over the eligible subset at one price version.

        ``cost_without_caching_usd`` re-prices the eligible token totals at
        the ordinary input rate (cached reads and cache-write premiums
        removed). ``actual_cost_usd`` is the stored measured cost of the same
        eligible events. Both sides cover exactly the same events and — when
        ``price_version`` matches the active pricing config — the same rate
        card, so savings never mix pricing eras. Events recorded under a
        different (or missing) ``price_version`` yield ``None`` for the
        no-cache side and savings rather than silently comparing rates.
        """
        actual = float(cost_usd) if cost_usd is not None else None
        fields: dict[str, Any] = {
            "cost_without_caching_usd": None,
            "actual_cost_usd": actual,
            "cache_savings_usd": None,
            "cache_savings_pct": None,
        }
        if (
            price_version is None
            or price_version != self._pricing.version()
            or prompt_tokens + completion_tokens + cached_tokens + cache_write_tokens
            <= 0
        ):
            return fields
        no_cache_cost, _ = self._pricing.estimate_token_cost(
            provider=str(provider),
            model=str(model),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=0,
            cache_write_tokens=0,
        )
        if no_cache_cost is None or actual is None:
            return fields
        no_cache = float(no_cache_cost)
        fields["cost_without_caching_usd"] = no_cache
        fields["cache_savings_usd"] = no_cache - actual
        fields["cache_savings_pct"] = (
            round((no_cache - actual) / no_cache * 100, 4) if no_cache > 0 else None
        )
        return fields

    # -- user drill-down helpers ---------------------------------------------------------------------

    async def _user_row(
        self, session: AsyncSession, user_id: str
    ) -> dict[str, Any] | None:
        rows = await self._rows(
            session,
            """
            SELECT u.id::text AS user_id, u.phone_number, u.first_name,
                   u.timezone, u.onboarding_status, u.created_at
              FROM users u
             WHERE u.id::text = :user_id
            """,
            {"user_id": user_id},
        )
        if not rows:
            return None
        data = dict(rows[0])
        data["phone_masked"] = _mask_phone(data.pop("phone_number"))
        return data

    async def _connections_for_user(
        self, session: AsyncSession, user_id: str
    ) -> list[dict[str, Any]]:
        return await self._rows(
            session,
            """
            SELECT provider, connection_status, provider_raw_status,
                   updated_at, created_at, last_authenticated_at
              FROM whatsapp_connections
             WHERE user_id::text = :user_id
             ORDER BY updated_at DESC
            """,
            {"user_id": user_id},
        )

    async def _user_messages(
        self, session: AsyncSession, user_id: str, since: datetime
    ) -> list[dict[str, Any]]:
        return await self._rows(
            session,
            """
            SELECT date_trunc('day', created_at) AS day, count(*) AS messages,
                   count(*) FILTER (WHERE direction = 'inbound') AS incoming,
                   count(*) FILTER (WHERE direction = 'outbound') AS phone_sent,
                   count(*) FILTER (WHERE chat_id LIKE '%@g.us') AS group_messages
              FROM messages
             WHERE user_id::text = :user_id AND created_at >= :since
             GROUP BY 1
             ORDER BY 1
            """,
            {"user_id": user_id, "since": since},
        )

    async def _user_inbox(self, session: AsyncSession, user_id: str) -> dict[str, Any]:
        rows = await self._rows(
            session,
            """
            SELECT i.status, count(*) AS count,
                   min(i.first_received_at) FILTER (
                       WHERE i.status IN ('pending', 'failed')) AS oldest_at
              FROM waha_event_inbox i
              JOIN whatsapp_connections c
                ON c.provider = 'waha'
               AND c.provider_connection_id = i.session
             WHERE c.user_id::text = :user_id
             GROUP BY i.status
            """,
            {"user_id": user_id},
        )
        return {"waha_inbox": rows}

    async def _user_analyses(
        self, session: AsyncSession, user_id: str, since: datetime
    ) -> dict[str, Any]:
        security = await self._one(
            session,
            """
            SELECT count(*) AS committed,
                   count(*) FILTER (WHERE parent_should_know IS TRUE)
                       AS parent_should_know_true,
                   count(*) FILTER (WHERE parent_should_know IS FALSE)
                       AS parent_should_know_false,
                   count(*) FILTER (WHERE parent_should_know IS NULL)
                       AS parent_should_know_null,
                   count(*) FILTER (
                       WHERE parent_should_know IS NULL
                         AND diagnostics->>'semantic_uncertainty' = 'true'
                   ) AS parent_should_know_semantic_uncertain,
                   count(*) FILTER (
                       WHERE parent_should_know IS NULL
                         AND coalesce(diagnostics->>'semantic_uncertainty', 'false') <> 'true'
                   ) AS parent_should_know_operational_uncertain,
                   max(created_at) AS last_at
              FROM guard_simple_assessments
             WHERE child_user_id::text = :user_id AND created_at >= :since
            """,
            {"user_id": user_id, "since": since},
        )
        exposure = await self._one(
            session,
            """
            SELECT count(*) AS committed,
                   count(*) FILTER (WHERE significant_exposure IS TRUE)
                       AS significant_true,
                   count(*) FILTER (WHERE significant_exposure IS FALSE)
                       AS significant_false,
                   count(*) FILTER (WHERE significant_exposure IS NULL)
                       AS significant_null,
                   max(created_at) AS last_at
              FROM guard_exposure_assessments
             WHERE child_user_id::text = :user_id AND created_at >= :since
            """,
            {"user_id": user_id, "since": since},
        )
        chats = await self._rows(
            session,
            """
            SELECT chat_id, chat_name, is_group,
                   activity_version - last_analyzed_version
                       AS pending_version_delta,
                   next_analysis_at, last_analysis_at,
                   (next_analysis_at <= now()
                       AND activity_version > last_analyzed_version) AS overdue
              FROM guard_chat_state
             WHERE child_user_id::text = :user_id
               AND (next_analysis_at IS NOT NULL
                    OR activity_version > last_analyzed_version)
            """,
            {"user_id": user_id},
        )
        return {
            "security": security,
            "exposure": exposure,
            "pending_chats": chats,
        }

    async def _user_notifications(
        self, session: AsyncSession, user_id: str, since: datetime
    ) -> dict[str, Any]:
        async def outcome_stats(kind: str) -> list[dict[str, Any]]:
            return await self._rows(
                session,
                f"""
                SELECT {_NOTIFICATION_OUTCOME_SQL} AS status,
                       count(*) AS count, max(updated_at) AS last_at
                  FROM scheduled_actions
                 WHERE created_at >= :since
                   AND {_NOTIFICATION_ACTION_FILTER_SQL}
                   AND payload->>'child_user_id' = :user_id
                   AND payload->>'kind' = :kind
                 GROUP BY 1
                """,
                {"user_id": user_id, "since": since, "kind": kind},
            )

        security = await outcome_stats("guard_parent_attention")
        exposure = await outcome_stats("guard_exposure_alert")
        newsletter = await outcome_stats("guard_newsletter_alert")
        incidents = await self._one(
            session,
            """
            SELECT count(*) AS total,
                   count(*) FILTER (WHERE closed_at IS NULL) AS open
              FROM alerted_incidents
             WHERE child_user_id = :user_id AND created_at >= :since
            """,
            {"user_id": user_id, "since": since},
        )
        return {
            "security_outcomes": security,
            "exposure_outcomes": exposure,
            "newsletter_outcomes": newsletter,
            "incidents": incidents,
        }


def _mask_phone(phone: str | None) -> str:
    if not phone:
        return "unknown"
    return phone[:-4] + "****" if len(phone) > 4 else "****"
