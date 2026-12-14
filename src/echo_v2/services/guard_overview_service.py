"""Guard Overview — product-level read-only reporting for the Guard subsystem.

Complements the Operations Center (infrastructure health) with the product
questions: what Guard discovered, what it might have missed, what value
parents received. This service only aggregates what no existing API
provides; notification delivery, cost and health metrics are reused from
the Operations Center snapshot, and analyzer–judge agreement from the
judge services. Grouped SELECTs only, no writes; every section is isolated
(a failing section returns ``{"available": false, "error": ...}`` like the
Ops Center snapshot) and the snapshot is cached ~15 s.

Semantic boundaries this service deliberately preserves:

- An incident is an Incident Tracker record (an ``alerted_incidents`` row
  produced by semantic deduplication), not necessarily a globally unique
  real-world event: independent security/exposure streams can both record
  the same underlying event, and separate chats never merge.
- Incidents are counted as rows, not positive assessments: repeated
  positive assessments matched to an open incident (SAME) never create a
  row, recurrences are separate linked rows, escalations bump
  ``notification_version`` on the same row.
- Assessment-level positive decisions are reported separately so incidents
  and analyzer positives are never conflated.
- "Cumulative" counts retained rows only (incidents are deleted only by
  account deletion cascade); all-time history beyond retained rows is
  not claimed.
- Notification "sent" is WhatsApp Business API acceptance (provider message
  id recorded); no device-delivery or read receipts exist anywhere in Echo.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.services.ops_center_service import (
    _NOTIFICATION_ACTION_FILTER_SQL,
    _NOTIFICATION_SENT_SQL,
    period_since,
)

__all__ = [
    "GUARD_OVERVIEW_PERIODS",
    "GuardOverviewService",
]

_logger = logging.getLogger("echo_v2.services.guard_overview_service")

# Same period vocabulary and boundary semantics as the Guard judge
# services and the Ops Center snapshot ("today" = UTC calendar day, the
# rest rolling windows).
GUARD_OVERVIEW_PERIODS = ("today", "24h", "7d", "30d")
DEFAULT_PERIOD = "24h"

_incident_windows_sql = """
    count(*) AS cumulative_retained,
    count(*) FILTER (WHERE created_at >= :period_since) AS period,
    count(*) FILTER (WHERE created_at >= :today_since) AS today,
    count(*) FILTER (WHERE created_at >= :week_since) AS last_7d,
    count(*) FILTER (WHERE created_at >= :month_since) AS last_30d,
    count(*) FILTER (WHERE closed_at IS NULL) AS open,
    count(*) FILTER (WHERE related_incident_id IS NOT NULL) AS recurrences,
    count(*) FILTER (WHERE notification_version > 1) AS re_notified
"""


class GuardOverviewService:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        cache_seconds: float = 15.0,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._cache_seconds = cache_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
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

    def _window_bounds(self, period: str, now: datetime) -> dict[str, Any]:
        return {"since": period_since(period, now), "now": now}

    @staticmethod
    def _counts(row: dict[str, Any], *exclude: str) -> dict[str, int]:
        return {key: int(row[key] or 0) for key in row if key not in exclude}

    def _fixed_windows(self, bounds: dict[str, Any]) -> dict[str, datetime]:
        now = bounds["now"]
        return {
            "period_since": bounds["since"],
            "today_since": period_since("today", now),
            "week_since": now - timedelta(days=7),
            "month_since": now - timedelta(days=30),
        }

    # -- public API -----------------------------------------------------------

    async def overview(self, *, period: str = DEFAULT_PERIOD) -> dict[str, Any]:
        if period not in GUARD_OVERVIEW_PERIODS:
            period = DEFAULT_PERIOD
        async with self._cache_lock:
            cached = self._cache.get(period)
            cached_at = self._cache_at.get(period)
            if (
                cached is not None
                and cached_at is not None
                and (self._clock() - cached_at).total_seconds() < self._cache_seconds
            ):
                return cached
        now = self._clock()
        bounds = self._window_bounds(period, now)
        sections: dict[str, dict[str, Any]] = {}
        async with self._session_factory() as session:
            for name, builder in (
                ("incidents", self._incidents),
                ("assessments", self._assessments),
                ("feedback", self._feedback),
                ("latency", self._latency),
            ):
                try:
                    sections[name] = await builder(session, bounds)
                except Exception as exc:  # noqa: BLE001 — section isolation
                    _logger.warning(
                        "guard overview section %s unavailable error=%s",
                        name,
                        type(exc).__name__,
                    )
                    try:
                        await session.rollback()
                    except Exception:  # noqa: BLE001, S110 — best-effort
                        pass
                    sections[name] = {"available": False, "error": type(exc).__name__}
        result = {
            "generated_at": now,
            "period": period,
            "period_since": bounds["since"],
            "sections": sections,
        }
        async with self._cache_lock:
            self._cache[period] = result
            self._cache_at[period] = self._clock()
        return result

    async def list_incidents(
        self,
        *,
        alert_type: str | None = None,
        status: str | None = None,
        window: str = "all",
        limit: int = 50,
        before_created_at: datetime | None = None,
        before_id: str | None = None,
    ) -> dict[str, Any]:
        """Read-only incident drill-down (newest first, cursor-paginated).

        The cursor is the (created_at, id) keyset of the last returned
        row — the same convention as the judge-evaluations browser — so
        cumulative counts beyond one page stay fully inspectable.
        """
        now = self._clock()
        since = period_since(window, now) if window != "all" else None
        if window not in ("today", "24h", "7d", "30d", "all"):
            raise ValueError(f"invalid incident window: {window}")
        if (before_created_at is None) != (before_id is None):
            raise ValueError("cursor requires both before_created_at and before_id")
        filters = ["i.alert_type = :alert_type"] if alert_type else []
        if status == "open":
            filters.append("i.closed_at IS NULL")
        elif status == "closed":
            filters.append("i.closed_at IS NOT NULL")
        params: dict[str, Any] = {
            "alert_type": alert_type,
            "since": since,
            "limit": min(max(limit, 1), 100),
            "before_created_at": before_created_at,
            "before_id": before_id,
        }
        clauses = []
        if since:
            clauses.append("i.created_at >= :since")
        clauses.extend(filters)
        # The cursor applies only to the page query — total_matching always
        # counts the whole filtered set, never "rows after the cursor".
        count_where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        if before_created_at is not None:
            clauses.append("(i.created_at, i.id) < (:before_created_at, :before_id)")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        async with self._session_factory() as session:
            # Fetch one extra row to detect further pages without a second
            # count-aware query per page.
            items = await self._rows(
                session,
                f"""
                SELECT i.id, i.alert_type, i.child_user_id, i.chat_id,
                       u.first_name AS child_name,
                       i.summary, i.severity_summary,
                       i.created_at, i.last_seen_at, i.closed_at,
                       i.related_incident_id, i.notification_version,
                       jsonb_array_length(i.assessment_ids) AS assessment_count,
                       jsonb_array_length(i.evidence_message_ids) AS evidence_count
                  FROM alerted_incidents i
                  LEFT JOIN users u ON u.id = i.child_user_id::uuid
                 {where}
                 ORDER BY i.created_at DESC, i.id DESC
                 LIMIT :limit
                """,
                {**params, "limit": params["limit"] + 1},
            )
            totals = await self._one(
                session,
                f"""
                SELECT count(*) AS total_matching
                  FROM alerted_incidents i
                 {count_where}
                """,
                params,
            )
        has_more = len(items) > params["limit"]
        items = items[: params["limit"]]
        next_cursor = None
        if has_more and items:
            last = items[-1]
            next_cursor = {"created_at": last["created_at"], "id": last["id"]}
        return {
            "generated_at": now,
            "alert_type": alert_type,
            "status": status,
            "window": window,
            "since": since,
            "total_matching": int(totals["total_matching"] or 0),
            "items": items,
            "next_cursor": next_cursor,
        }

    # -- sections -------------------------------------------------------------

    async def _incidents(
        self, session: AsyncSession, bounds: dict[str, Any]
    ) -> dict[str, Any]:
        params = self._fixed_windows(bounds)
        total = self._counts(
            await self._one(
                session,
                f"""
            SELECT {_incident_windows_sql}
              FROM alerted_incidents
        """,
                params,
            )
        )
        by_type_rows = await self._rows(
            session,
            f"""
            SELECT alert_type, {_incident_windows_sql}
              FROM alerted_incidents
             GROUP BY alert_type
            """,
            params,
        )
        by_type = {
            row["alert_type"]: self._counts(row, "alert_type") for row in by_type_rows
        }
        return {
            "available": True,
            "totals": total,
            "by_type": by_type,
            "notes": (
                "Counts are unique incident records (alerted_incidents rows) "
                "— an incident is an Incident Tracker record, not "
                "necessarily a globally unique real-world event: security "
                "and exposure streams are independent per child+chat, so "
                "one underlying event can produce more than one incident, "
                "and separate chats never merge. Repeated positive "
                "assessments matched to an open incident (SAME) create no "
                "row; recurrences are separate linked rows "
                "(related_incident_id); escalations re-notify the same row "
                "(notification_version > 1). Exposure counts are already "
                "net of security precedence on overlapping evidence. "
                "Cumulative = retained rows (deleted only by account "
                "deletion cascade) — not a claim about deleted accounts. "
                "These are analyzer-detected incidents, not human-"
                "confirmed discoveries."
            ),
        }

    async def _assessments(
        self, session: AsyncSession, bounds: dict[str, Any]
    ) -> dict[str, Any]:
        params = self._fixed_windows(bounds)

        async def _positives(table: str, column: str) -> dict[str, int]:
            return self._counts(
                await self._one(
                    session,
                    f"""
                    SELECT count(*) FILTER (WHERE created_at >= :period_since)
                               AS period,
                           count(*) FILTER (WHERE created_at >= :today_since)
                               AS today,
                           count(*) FILTER (WHERE created_at >= :week_since)
                               AS last_7d,
                           count(*) FILTER (WHERE created_at >= :month_since)
                               AS last_30d,
                           count(*) AS cumulative_retained
                      FROM {table}
                     WHERE {column} IS TRUE
                    """,
                    params,
                )
            )

        security = await _positives("guard_simple_assessments", "parent_should_know")
        exposure = await _positives(
            "guard_exposure_assessments", "significant_exposure"
        )
        newsletter = await _positives(
            "guard_newsletter_assessments", "parent_should_know"
        )
        category_rows = await self._rows(
            session,
            """
            SELECT category,
                   count(*) FILTER (WHERE created_at >= :period_since) AS period,
                   count(*) FILTER (WHERE created_at >= :today_since) AS today,
                   count(*) FILTER (WHERE created_at >= :week_since) AS last_7d,
                   count(*) FILTER (WHERE created_at >= :month_since) AS last_30d,
                   count(*) AS cumulative_retained
              FROM guard_exposure_assessments
             WHERE significant_exposure IS TRUE AND category IS NOT NULL
             GROUP BY category
            """,
            params,
        )
        categories = {
            row["category"]: self._counts(row, "category") for row in category_rows
        }
        return {
            "available": True,
            "security": security,
            "exposure": exposure,
            "newsletter": newsletter,
            "exposure_categories": categories,
            "notes": (
                "Assessment-level positive decisions (analyzer YES), kept "
                "separate from unique incident counts so repeated "
                "positives merged into one incident are never counted as "
                "new incidents. Exposure categories are the structured "
                "category column of positive exposure assessments "
                "(assessment-level, not incident-level); Security and "
                "Newsletter assessments now persist a supplementary "
                "category column, and incidents carry the creating "
                "assessment's category, but their category-level counts "
                "are not aggregated here yet (deliberately deferred to a "
                "follow-up change after the category EDD), so no other "
                "category-level counts exist."
            ),
        }

    async def _feedback(
        self, session: AsyncSession, bounds: dict[str, Any]
    ) -> dict[str, Any]:
        rating_rows = await self._rows(
            session,
            """
            SELECT rating, count(*) AS count
              FROM guard_parent_feedback
             WHERE created_at >= :since
             GROUP BY rating
            """,
            {"since": bounds["since"]},
        )
        ratings = {row["rating"]: int(row["count"]) for row in rating_rows}
        cohort = await self._one(
            session,
            f"""
            SELECT count(*) AS eligible,
                   count(*) FILTER (WHERE f.notification_action_id IS NOT NULL)
                       AS rated
              FROM scheduled_actions a
              LEFT JOIN guard_parent_feedback f
                 ON f.notification_action_id = a.id
             WHERE a.created_at >= :since
               AND {_NOTIFICATION_ACTION_FILTER_SQL}
               AND {_NOTIFICATION_SENT_SQL}
               AND a.payload->>'guard_feedback_enabled' = 'true'
            """,
            {"since": bounds["since"]},
        )
        eligible = int(cohort["eligible"] or 0)
        rated = int(cohort["rated"] or 0)
        return {
            "available": True,
            "ratings": ratings,
            "feedback_eligible_sent": eligible,
            "feedback_rated": rated,
            "response_rate": round(rated / eligible, 4) if eligible else None,
            "notes": (
                "Ratings are parent feedback clicks (helpful / not_helpful) "
                "received in the period. Response rate is a cohort rate: of "
                "feedback-enabled notifications sent (provider-accepted) in "
                "the period, the fraction that received a rating — recent "
                "sends may not have had time to receive one, and only "
                "feedback-template sends can be rated."
            ),
        }

    async def _latency(
        self, session: AsyncSession, bounds: dict[str, Any]
    ) -> dict[str, Any]:
        row = await self._one(
            session,
            f"""
            WITH first_sends AS (
                SELECT payload->>'incident_id' AS incident_id,
                       min(executed_at) AS executed_at
                  FROM scheduled_actions
                 WHERE {_NOTIFICATION_ACTION_FILTER_SQL}
                   AND status = 'succeeded'
                   AND result->>'provider_message_id' IS NOT NULL
                   AND executed_at IS NOT NULL
                 GROUP BY 1
            )
            SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (fs.executed_at - i.created_at)))
                       AS p50_s,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY
                       EXTRACT(EPOCH FROM (fs.executed_at - i.created_at)))
                       AS p95_s,
                   count(*) AS notified_incidents
              FROM alerted_incidents i
              JOIN first_sends fs ON fs.incident_id = i.id
             WHERE i.created_at >= :since
            """,
            {"since": bounds["since"]},
        )
        return {
            "available": True,
            "p50_s": float(row["p50_s"]) if row["p50_s"] is not None else None,
            "p95_s": float(row["p95_s"]) if row["p95_s"] is not None else None,
            "notified_incidents": int(row["notified_incidents"] or 0),
            "notes": (
                "For incidents created in the period: elapsed time from "
                "incident creation to the first provider-accepted "
                "notification send (provider acceptance, not device "
                "delivery). Incidents with no eligible guardian or a failed "
                "send are not included."
            ),
        }
