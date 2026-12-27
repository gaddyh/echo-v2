"""Guard Overview — product-level read-only reporting for the Guard subsystem.

Complements the Operations Center (infrastructure health) with the product
questions: what Guard discovered, where its decisions may be wrong, how
accurate it is, whether it helps parents, and how efficiently it runs. This
service only aggregates what no existing API provides; notification delivery,
cost and health metrics are reused from the Operations Center snapshot, and
analyzer–judge agreement from the judge services. Grouped SELECTs only, no
writes; every section is isolated (a failing section returns
``{"available": false, "error": ...}`` like the Ops Center snapshot) and the
snapshot is cached ~15 s.

Semantic boundaries this service deliberately preserves:

- An incident is an Incident Tracker record (an ``alerted_incidents`` row
  produced by semantic deduplication), not necessarily a globally unique
  real-world event: independent security/exposure streams can both record
  the same underlying event, and separate chats never merge.
- Incidents are counted as rows, not positive assessments: repeated
  positive assessments matched to an open incident (SAME) never create a
  row, recurrences are separate linked rows, escalations bump
  ``notification_version`` on the same row.
- The consolidated category table counts unique incident records grouped by
  analyzer (``alert_type``) and the persisted ``category`` recorded when the
  incident was created. Categories are never recomputed, inferred from
  summaries, or backfilled; historical rows with a null category report as
  Unclassified, and ``Other`` (an analyzer judgment) stays distinct from
  Unclassified. Presentation rows consolidate analyzer categories whose
  meanings are compatible (e.g. Security ``violence`` and Newsletter
  ``extreme_violence`` both present as Violence); the original analyzer
  category is preserved in every drill-down.
- Assessment-level positive decisions are reported separately (collapsed
  detail on the page) so incidents and analyzer positives are never
  conflated.
- "All time" counts retained rows only (incidents are deleted only by
  account deletion cascade); all-time history beyond retained rows is
  not claimed.
- Notification "sent" is WhatsApp Business API acceptance (provider message
  id recorded); no device-delivery or read receipts exist anywhere in Echo.
- Connected users are Guard users only — monitored children with an
  ACTIVE guardian link — so the system owner/admin account (a guardian)
  and Waiting-For-Me-only users are excluded from both the numerator
  and the denominator; connectivity is the persisted WhatsApp session
  status, current state independent of the reporting period.
- Technical failures count unresolved LOGICAL OPERATIONS (child + chat
  analysis batches grouped by their ledger logical_ref), never individual
  failed attempts. Resolution is VERIFIED against the per-message
  processing checkpoint (``messages.guard_processed_at``) — a failure is
  resolved only when every message ingested before it was covered by
  committed analyses; a later successful ledger marker alone never
  resolves it (the analyzer records its marker before the worker
  commits, and an uncommitted or unrelated successful batch proves
  nothing about the failed backlog). Pending retries (the worker still
  schedules the retry) are distinguished from terminal failures, and
  per-attempt transient history stays in the Operations Center.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.domain.guard_exposure import ExposureCategory
from echo_v2.domain.guard_newsletter import NewsletterCategory
from echo_v2.domain.guard_simple import SecurityCategory
from echo_v2.evals.feedback_candidates import (
    InvestigationRejection,
    incident_review_stage_expectations,
    normalize_cognitive_stage_expectations,
    resolve_cognitive_ground_truth,
)
from echo_v2.services.guard_cognitive_taxonomy import (
    COGNITIVE_BATCH_OPERATION,
    COGNITIVE_COMMUNICATION_MODE_LABELS,
    COGNITIVE_CONVERSATION_ROLE_LABELS,
    COGNITIVE_EVENT_ROLE_LABELS,
    COGNITIVE_FEEDBACK_STAGES,
    COGNITIVE_LIKELIHOOD_LABELS,
    COGNITIVE_REALITY_LABELS,
    COGNITIVE_SEVERITY_LABELS,
    COGNITIVE_SITUATION_FIRST_HARM_ID,
)
from echo_v2.services.ops_center_service import (
    _NOTIFICATION_ACTION_FILTER_SQL,
    _NOTIFICATION_SENT_SQL,
    period_since,
)

__all__ = [
    "GUARD_HUMAN_FEEDBACK_CLASSIFICATIONS",
    "GUARD_HUMAN_FEEDBACK_SOURCES",
    "GUARD_OVERVIEW_CATEGORY_GROUPS",
    "GUARD_OVERVIEW_CATEGORY_VALUES",
    "GUARD_OVERVIEW_FAILURE_STATUSES",
    "GUARD_OVERVIEW_PERIODS",
    "GuardOverviewService",
]

_logger = logging.getLogger("echo_v2.services.guard_overview_service")

# Same period vocabulary and boundary semantics as the Guard judge services
# and the Ops Center snapshot ("today" = UTC calendar day, the rest rolling
# windows, "all" = retained data). The page selector offers 24h/7d/30d/all
# with last-24-hours as the default ("today" stays accepted for
# compatibility; an API call without an explicit period keeps "all").
GUARD_OVERVIEW_PERIODS = ("today", "24h", "7d", "30d", "all")
DEFAULT_PERIOD = "all"
GUARD_OVERVIEW_COGNITIVE_METRICS = (
    "batches_total",
    "batches_successful",
    "situations_total",
    "situations_with_harms",
    "situations_without_harms",
    "situations_unknown",
    "harms_total",
    "harms_complete",
    "harms_incomplete",
    "policy_alert",
    "policy_no_alert",
    "policy_review",
)


_UNCLASSIFIED = "unclassified"
_ANALYZERS = ("security", "exposure", "newsletter")
# Supported harm categories per analyzer, derived from the actual analyzer
# contracts at import time — the category table's rows and drill-down
# validation both come from these.
_ANALYZER_CATEGORIES: dict[str, frozenset[str]] = {
    "security": frozenset(item.value for item in SecurityCategory),
    "exposure": frozenset(item.value for item in ExposureCategory),
    "newsletter": frozenset(item.value for item in NewsletterCategory),
}

# Presentation rows for the consolidated incident-category table. Each row
# maps an analyzer to the single original analyzer-contract category it
# presents (None = the Unclassified row, i.e. historical null categories);
# analyzers absent from a row's mapping do not support that row (rendered
# "—", never 0). Derived from the actual analyzer contracts —
# incident_category_row_models() validates that every enum value is used
# exactly once, and tests pin the coverage.
_INCIDENT_CATEGORY_ROWS: tuple[tuple[str, str, dict[str, str | None]], ...] = (
    ("bullying", "Bullying", {"security": "bullying", "exposure": "bullying"}),
    (
        "violence",
        "Violence",
        {
            "security": "violence",
            "exposure": "violence",
            "newsletter": "extreme_violence",
        },
    ),
    ("coercion", "Coercion", {"security": "coercion", "exposure": "coercion"}),
    ("emotional_distress", "Emotional distress", {"security": "emotional_distress"}),
    ("unsafe_contact", "Unsafe contact", {"security": "unsafe_contact"}),
    (
        "sexual_harm",
        "Sexual harm / content",
        {
            "security": "sexual_harm",
            "exposure": "sexual_harm",
            "newsletter": "sexual_content",
        },
    ),
    ("boundary_violation", "Boundary violations", {"security": "boundary_violation"}),
    ("self_harm", "Self-harm content", {"newsletter": "self_harm"}),
    (
        "dangerous_challenge",
        "Dangerous challenges",
        {"newsletter": "dangerous_challenge"},
    ),
    ("gambling", "Gambling", {"newsletter": "gambling"}),
    ("drug_solicitation", "Drug solicitation", {"newsletter": "drug_solicitation"}),
    ("scam", "Scams", {"newsletter": "scam"}),
    ("other", "Other", {"security": "other", "newsletter": "other"}),
    ("unclassified", "Unclassified", {analyzer: None for analyzer in _ANALYZERS}),
)

GUARD_OVERVIEW_CATEGORY_GROUPS = frozenset(
    key for key, _label, _map in _INCIDENT_CATEGORY_ROWS
)


def incident_category_row_models() -> list[dict[str, Any]]:
    """Presentation row models for the consolidated category table.

    ``supported`` is derived from the actual analyzer contracts: a row
    supports an analyzer only when its mapped category is in that
    analyzer's category enum (Unclassified — null categories — is supported
    by every analyzer because historical rows predate categories). Raises
    ValueError when the mapping does not cover each analyzer's contract
    exactly once, so a contract change without a mapping update fails
    loudly instead of silently under-reporting rows.
    """
    rows: list[dict[str, Any]] = []
    seen: dict[str, set[str]] = {analyzer: set() for analyzer in _ANALYZERS}
    for key, label, mapping in _INCIDENT_CATEGORY_ROWS:
        cells: dict[str, dict[str, Any]] = {}
        for analyzer in _ANALYZERS:
            if analyzer not in mapping:
                cells[analyzer] = {"supported": False, "category": None}
                continue
            category = mapping[analyzer]
            if category is None:
                cells[analyzer] = {"supported": True, "category": _UNCLASSIFIED}
                continue
            if category not in _ANALYZER_CATEGORIES[analyzer]:
                raise ValueError(
                    f"incident category row {key!r} maps {analyzer} to unknown "
                    f"category {category!r}"
                )
            if category in seen[analyzer]:
                raise ValueError(
                    f"incident category {category!r} is presented by more than "
                    f"one row for {analyzer}"
                )
            seen[analyzer].add(category)
            cells[analyzer] = {"supported": True, "category": category}
        rows.append({"key": key, "label": label, "cells": cells})
    for analyzer, values in seen.items():
        missing = _ANALYZER_CATEGORIES[analyzer] - values
        if missing:
            raise ValueError(
                f"{analyzer} contract categories not presented by any row: "
                f"{sorted(missing)}"
            )
    return rows


GUARD_OVERVIEW_CATEGORY_VALUES = frozenset(
    value for categories in _ANALYZER_CATEGORIES.values() for value in categories
) | {_UNCLASSIFIED}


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

#: The batch-marker stage key counting per-situation identity calls — the
#: pinned runtime's schema name for the situation count on markers.
COGNITIVE_SITUATION_STAGE = "dual_identity"

#: Unresolved technical-failure drill-down statuses: a logical operation
#: whose latest batch attempt failed is either still scheduled for retry
#: (the worker's failure backoff — the ``analysis_failure_backoff``
#: scheduling reason — or new-activity scheduling) or terminal (nothing
#: schedules its reprocessing).
GUARD_OVERVIEW_FAILURE_STATUSES = ("terminal", "pending")

#: The human-confirmation classifications of the learning section. The
#: situation-level confirmations are mutually exclusive per reviewed
#: situation and are always HUMAN-confirmed analyzer correctness — never
#: judge opinions and never parent-perceived usefulness (a negative
#: parent rating is not a false-positive label). The incident-level
#: labels are BATCH-level verdicts (an incident review confirms the
#: incident's alert for the batch) and are presented separately — never
#: counted as situation confirmations.
GUARD_HUMAN_FEEDBACK_CLASSIFICATIONS = (
    "confirmed_correct",
    "confirmed_false_positive",
    "confirmed_false_negative",
    "insufficient_information",
    "incident_alert_confirmed",
    "incident_false_positive",
)

#: The feedback sources of the learning section's reviewed units.
GUARD_HUMAN_FEEDBACK_SOURCES = ("cognitive_judge", "incident_review")

#: The situation decision vocabulary of the cognitive analyzer (the
#: pinned runtime's policy outcomes minus the technical-failure one).
_SITUATION_DECISIONS = ("alert", "no_alert", "review")

# One row per failed logical operation (its ``guard_cognitive`` batch
# markers share the ``guard_cognitive:{child}:{chat}`` logical_ref):
# failed attempts in the window, the last failed attempt timestamp, the
# scheduled retry from the Guard chat state, and the child display name.
# Resolution is VERIFIED against the durable per-message checkpoint
# (``messages.guard_processed_at``), never inferred from a later
# successful ledger marker: a failed batch commits nothing, so its
# pending messages stayed pending, and they are only marked processed
# inside a committed analysis (the never-processed-without-analysis
# integrity contract). The failed attempt at ``last_failed_at`` is
# resolved iff every message of the chat ingested before that failure
# (``created_at <= last_failed_at``) is now processed — messages
# ingested later are a different backlog and never block resolution.
_UNRESOLVED_FAILURES_SQL = f"""
    WITH ops AS (
        SELECT e.logical_ref,
               count(*) AS failed_attempts,
               max(e.created_at) AS last_failed_at
          FROM ai_usage_events e
         WHERE e.operation = '{COGNITIVE_BATCH_OPERATION}'
           AND e.created_at >= :since
           AND e.logical_ref IS NOT NULL
           AND e.status = 'error'
         GROUP BY e.logical_ref
    )
    SELECT o.logical_ref,
           split_part(o.logical_ref, ':', 2) AS child_user_id,
           split_part(o.logical_ref, ':', 3) AS chat_id,
           o.failed_attempts, o.last_failed_at,
           NOT EXISTS (
               SELECT 1
                 FROM messages m
                WHERE m.user_id = split_part(o.logical_ref, ':', 2)::uuid
                  AND m.chat_id = split_part(o.logical_ref, ':', 3)
                  AND m.created_at <= o.last_failed_at
                  AND m.guard_processed_at IS NULL
           ) AS resolved,
           g.next_analysis_at AS retry_scheduled_at,
           g.next_analysis_reason AS retry_reason,
           u.first_name AS child_name,
           last_failure.code AS last_failure_code
      FROM ops o
      LEFT JOIN guard_chat_state g
        ON g.child_user_id = split_part(o.logical_ref, ':', 2)::uuid
       AND g.chat_id = split_part(o.logical_ref, ':', 3)
      LEFT JOIN users u ON u.id = split_part(o.logical_ref, ':', 2)::uuid
      LEFT JOIN LATERAL (
          SELECT e2.usage_details->>'cognitive_failure_code' AS code
            FROM ai_usage_events e2
           WHERE e2.operation = '{COGNITIVE_BATCH_OPERATION}'
             AND e2.logical_ref = o.logical_ref
             AND e2.status = 'error'
             AND e2.created_at >= :since
           ORDER BY e2.created_at DESC
           LIMIT 1
      ) last_failure ON TRUE
     ORDER BY o.last_failed_at DESC, o.logical_ref DESC
"""


def _classify_confirmation(analyzer_decision: str, human_decision: str) -> str:
    """Classify one human-confirmed situation outcome.

    The comparison is the three-valued situation decision (never a
    binary reduction): agreement confirms the analyzer; an alert the
    human rejects is a confirmed false positive; a no-alert/review the
    human resolves to alert is a confirmed false negative. A human
    ``review`` (semantic uncertainty) that disagrees with a
    determinable analyzer outcome is insufficient information — never a
    forced confirmation.
    """
    if human_decision == analyzer_decision:
        return "confirmed_correct"
    if analyzer_decision == "alert" and human_decision == "no_alert":
        return "confirmed_false_positive"
    if analyzer_decision in ("no_alert", "review") and human_decision == "alert":
        return "confirmed_false_negative"
    return "insufficient_information"


def _classify_failure_row(row: dict[str, Any]) -> str:
    """Classify one failed logical operation.

    ``resolved`` — the messages pending at the failed attempt were
    verifiably covered by committed analyses (the per-message
    checkpoint): a success marker alone never proves this, because the
    analyzer writes its ledger marker before the worker commits, and a
    later successful batch only counts once its committed analysis
    actually processed those messages. ``pending`` — unresolved, and
    the Guard chat state still schedules the operation (the worker's
    failure backoff or a bounded-backlog reschedule): a retry is
    pending, never terminal. ``terminal`` — unresolved with nothing
    scheduled: the operation will not be retried.
    """
    if row["resolved"]:
        return "resolved"
    if row["retry_scheduled_at"] is not None:
        return "pending"
    return "terminal"


def _correlate_harm_records(
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Correlate persisted harm-assessment records by harm identifier
    within each batch (its analysis context).

    Each row is one persisted assessment side: (batch, harm id,
    severity, likelihood) plus the batch's processed-situation count.
    Complete records pass through. A severity-only and a likelihood-only
    record for the same harm id are correlated into ONE complete record
    ONLY when the batch analyzed exactly one situation — the pinned
    runtime assigns sequential ids ``H1..Hn`` per situation, so within a
    single-situation batch a harm id uniquely identifies one harm and
    the two one-sided records are provably its two sides (the telemetry
    correlation artifact; the analyzer itself paired them internally).
    In a multi-situation batch the same id may belong to different
    situations, so no merge is attempted — one-sided records stay
    separate incomplete harms rather than risk pairing a severity from
    one situation with a likelihood from another. A side that was never
    observed stays missing, never fabricated.
    """
    by_batch: dict[str, dict[str, Any]] = {}
    for row in rows:
        batch = by_batch.setdefault(
            str(row["assessment_id"]), {"situations": None, "records": []}
        )
        batch["records"].append(
            {
                "harm_id": row["harm_id"],
                "severity": row["severity"],
                "likelihood": row["likelihood"],
            }
        )
        if row.get("batch_situations") is not None:
            batch["situations"] = int(row["batch_situations"])
    correlated: list[dict[str, Any]] = []
    for batch in by_batch.values():
        single_situation = batch["situations"] == 1
        by_harm: dict[str, list[dict[str, Any]]] = {}
        for record in batch["records"]:
            by_harm.setdefault(str(record["harm_id"]), []).append(record)
        for harm_records in by_harm.values():
            complete = [
                record
                for record in harm_records
                if record["severity"] is not None and record["likelihood"] is not None
            ]
            severity_only = [
                record
                for record in harm_records
                if record["severity"] is not None and record["likelihood"] is None
            ]
            likelihood_only = [
                record
                for record in harm_records
                if record["severity"] is None and record["likelihood"] is not None
            ]
            correlated.extend(complete)
            if (
                single_situation
                and len(severity_only) == 1
                and len(likelihood_only) == 1
            ):
                correlated.append(
                    {
                        "harm_id": severity_only[0]["harm_id"],
                        "severity": severity_only[0]["severity"],
                        "likelihood": likelihood_only[0]["likelihood"],
                    }
                )
            else:
                correlated.extend(severity_only)
                correlated.extend(likelihood_only)
    return correlated


def _validate_harm_labels(harms: list[dict[str, Any]]) -> None:
    """A persisted label outside the pinned runtime contract is drift —
    reported loudly (the section goes unavailable), never silently
    dropped or bucketed."""
    allowed_severity = frozenset(COGNITIVE_SEVERITY_LABELS) | {None}
    allowed_likelihood = frozenset(COGNITIVE_LIKELIHOOD_LABELS) | {None}
    for label in {record["severity"] for record in harms}:
        if label not in allowed_severity:
            raise ValueError(f"unknown cognitive severity label: {label!r}")
    for label in {record["likelihood"] for record in harms}:
        if label not in allowed_likelihood:
            raise ValueError(f"unknown cognitive likelihood label: {label!r}")


class GuardOverviewService:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        cache_seconds: float = 15.0,
        clock: Callable[[], datetime] | None = None,
        analysis_mode: str = "legacy",
    ) -> None:
        if analysis_mode not in (
            "legacy",
            "universal",
            "cognitive_shadow",
            "cognitive",
        ):
            raise ValueError(f"Unsupported analysis mode: {analysis_mode!r}")
        self._session_factory = session_factory
        self._cache_seconds = cache_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._analysis_mode = analysis_mode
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
        builders: list[tuple[str, Any]] = [
            ("incidents", self._incidents),
            ("categories", self._categories),
            ("assessments", self._assessments),
            ("feedback", self._feedback),
            ("latency", self._latency),
            ("monitoring", self._monitoring),
        ]
        if self._analysis_mode in ("cognitive", "cognitive_shadow"):
            builders.append(("cognitive", self._cognitive_taxonomy))
            builders.append(("learning", self._learning))
        async with self._session_factory() as session:
            for name, builder in builders:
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
            "analysis_mode": self._analysis_mode,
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
        category: str | None = None,
        category_group: str | None = None,
        window: str = "all",
        limit: int = 50,
        before_created_at: datetime | None = None,
        before_id: str | None = None,
    ) -> dict[str, Any]:
        """Read-only incident drill-down (newest first, cursor-paginated).

        The cursor is the (created_at, id) keyset of the last returned
        row — the same convention as the judge-evaluations browser — so
        cumulative counts beyond one page stay fully inspectable.

        ``category`` filters by the original analyzer category recorded
        when the incident was created (``unclassified`` = null category);
        ``category_group`` filters by a presentation row of the
        consolidated category table and expands to that row's per-analyzer
        original categories, so drill-downs always preserve the analyzer
        and original category behind a presented count.
        """
        now = self._clock()
        since = period_since(window, now) if window != "all" else None
        if window not in ("today", "24h", "7d", "30d", "all"):
            raise ValueError(f"invalid incident window: {window}")
        if (before_created_at is None) != (before_id is None):
            raise ValueError("cursor requires both before_created_at and before_id")
        if category is not None and category not in GUARD_OVERVIEW_CATEGORY_VALUES:
            raise ValueError(f"invalid incident category: {category}")
        if category_group is not None and category_group not in (
            GUARD_OVERVIEW_CATEGORY_GROUPS
        ):
            raise ValueError(f"invalid incident category group: {category_group}")
        if category is not None and category_group is not None:
            raise ValueError("category and category_group are mutually exclusive")
        filters = ["i.alert_type = :alert_type"] if alert_type else []
        params: dict[str, Any] = {
            "alert_type": alert_type,
            "since": since,
            "limit": min(max(limit, 1), 100),
            "before_created_at": before_created_at,
            "before_id": before_id,
        }
        if category is not None:
            if category == _UNCLASSIFIED:
                filters.append("i.category IS NULL")
            else:
                filters.append("i.category = :category")
                params["category"] = category
        if category_group is not None:
            mapping = next(
                mapping
                for key, _label, mapping in _INCIDENT_CATEGORY_ROWS
                if key == category_group
            )
            branches = []
            for index, (analyzer, group_category) in enumerate(mapping.items()):
                if alert_type is not None and analyzer != alert_type:
                    continue
                params[f"group_analyzer_{index}"] = analyzer
                if group_category is None:
                    branches.append(
                        f"(i.alert_type = :group_analyzer_{index} "
                        "AND i.category IS NULL)"
                    )
                else:
                    params[f"group_category_{index}"] = group_category
                    branches.append(
                        f"(i.alert_type = :group_analyzer_{index} "
                        f"AND i.category = :group_category_{index})"
                    )
            if branches:
                filters.append("(" + " OR ".join(branches) + ")")
            else:
                # No analyzer in this group matches the requested alert_type:
                # the filtered set is provably empty.
                filters.append("FALSE")
        if status == "open":
            filters.append("i.closed_at IS NULL")
        elif status == "closed":
            filters.append("i.closed_at IS NOT NULL")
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
                SELECT i.id, i.alert_type, i.category, i.child_user_id, i.chat_id,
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
            "category": category,
            "category_group": category_group,
            "window": window,
            "since": since,
            "total_matching": int(totals["total_matching"] or 0),
            "items": items,
            "next_cursor": next_cursor,
        }

    async def list_cognitive_metric(
        self, *, metric: str, window: str, limit: int = 50, offset: int = 0
    ) -> dict[str, Any]:
        """Read-only evidence for a Cognitive Analysis Summary card.

        Situations are counted as contributions per attempt or persisted
        assessment, not invented situation IDs. Historical unknowns are a
        difference between two populations; failure markers are evidence,
        not a guaranteed one-to-one match with missing persisted results.
        """
        if metric not in GUARD_OVERVIEW_COGNITIVE_METRICS:
            raise ValueError("invalid cognitive metric")
        if window not in GUARD_OVERVIEW_PERIODS:
            raise ValueError("invalid cognitive window")
        if self._analysis_mode not in ("cognitive", "cognitive_shadow"):
            raise ValueError("cognitive analysis unavailable")
        now = self._clock()
        since = period_since(window, now)
        params = {"since": since}
        items: list[dict[str, Any]] = []
        total_matching: int | None = None
        note = ""
        async with self._session_factory() as session:
            if metric in (
                "batches_total",
                "batches_successful",
                "situations_total",
                "situations_unknown",
                "policy_alert",
                "policy_no_alert",
                "policy_review",
            ):
                markers = await self._rows(
                    session,
                    f"""
                    SELECT e.id, e.created_at, e.child_user_id, u.first_name AS child_name,
                           split_part(e.logical_ref, ':', 3) AS chat_id,
                           e.status AS ledger_status,
                           e.usage_details->>'cognitive_status' AS status,
                           e.usage_details->>'cognitive_policy_decision' AS policy_decision,
                           e.usage_details->>'cognitive_failure_code' AS failure_code,
                           e.usage_details->'cognitive_failure_codes' AS failure_codes,
                           e.usage_details->'cognitive_failure_details' AS failure_details,
                           e.usage_details->'cognitive_calls_by_stage' AS stages,
                           coalesce((e.usage_details->'cognitive_calls_by_stage'
                             ->>'{COGNITIVE_SITUATION_STAGE}')::int, 0) AS situations
                      FROM ai_usage_events e
                      LEFT JOIN users u ON u.id = e.child_user_id
                     WHERE e.operation = '{COGNITIVE_BATCH_OPERATION}'
                       AND e.created_at >= :since
                     ORDER BY e.created_at DESC, e.id DESC
                    """,
                    params,
                )
                for row in markers:
                    count = 1
                    if (
                        metric == "batches_successful"
                        and row["ledger_status"] == "error"
                    ):
                        continue
                    if metric.startswith("situations_"):
                        count = int(row["situations"])
                        if not count:
                            continue
                        if (
                            metric == "situations_unknown"
                            and row["ledger_status"] != "error"
                        ):
                            continue
                    if metric.startswith("policy_"):
                        if row["status"] not in ("ready", "requires_review"):
                            continue
                        decision = metric.removeprefix("policy_")
                        if decision == "review":
                            if (
                                row["policy_decision"] != "review"
                                and row["status"] != "requires_review"
                            ):
                                continue
                        elif row["policy_decision"] != decision:
                            continue
                    items.append({**row, "count": count, "source": "attempt"})
                if metric.startswith("policy_"):
                    review_context = await self._rows(
                        session,
                        """
                        SELECT a.id AS assessment_id, a.created_at, a.child_user_id,
                               u.first_name AS child_name, a.chat_id, a.summary, a.reason,
                               a.diagnostics->>'cognitive_status' AS status,
                               a.diagnostics->>'cognitive_policy_decision' AS policy_decision
                          FROM guard_simple_assessments a
                          LEFT JOIN users u ON u.id = a.child_user_id
                         WHERE a.created_at >= :since
                           AND a.diagnostics->>'cognitive_status' IN ('ready', 'requires_review')
                           AND (a.diagnostics->>'cognitive_policy_decision' = :decision
                                OR (:decision = 'review'
                                    AND a.diagnostics->>'cognitive_status' = 'requires_review'))
                         ORDER BY a.created_at DESC, a.id DESC
                        """,
                        {**params, "decision": metric.removeprefix("policy_")},
                    )
                    items = [
                        {**row, "count": 0, "source": "review context"}
                        for row in review_context
                    ] + items
                if metric == "situations_unknown":
                    persisted = await self._one(
                        session,
                        f"""
                        SELECT coalesce(sum((a.diagnostics->'cognitive_calls_by_stage'
                                ->>'{COGNITIVE_SITUATION_STAGE}')::int), 0) AS situations
                          FROM guard_simple_assessments a
                         WHERE a.created_at >= :since
                           AND a.diagnostics->>'cognitive_status' IS NOT NULL
                        """,
                        params,
                    )
                    total_matching = sum(int(r["situations"]) for r in markers) - int(
                        persisted["situations"]
                    )
                    note = (
                        "Unknown is extracted minus persisted situations. Failed attempts "
                        "are diagnostic evidence, including attempts resolved later; "
                        "historical telemetry cannot prove an exact attempt-to-assessment "
                        "join. A difference below is not assigned to invented situations."
                    )
            else:
                assessments = await self._rows(
                    session,
                    f"""
                    SELECT a.id AS assessment_id, a.created_at, a.child_user_id,
                           u.first_name AS child_name, a.chat_id, a.chat_type,
                           a.window_start, a.window_end, a.summary, a.reason,
                           a.diagnostics->>'cognitive_status' AS status,
                           a.diagnostics->>'cognitive_policy_decision' AS policy_decision,
                           coalesce((a.diagnostics->'cognitive_calls_by_stage'
                             ->>'{COGNITIVE_SITUATION_STAGE}')::int, 0) AS situations,
                           a.diagnostics->'cognitive_harm_assessments' AS harm_records
                      FROM guard_simple_assessments a
                      LEFT JOIN users u ON u.id = a.child_user_id
                     WHERE a.created_at >= :since
                       AND a.diagnostics->>'cognitive_status' IS NOT NULL
                     ORDER BY a.created_at DESC, a.id DESC
                    """,
                    params,
                )
                for row in assessments:
                    records = row.get("harm_records") or []
                    row = {k: v for k, v in row.items() if k != "harm_records"}
                    harms = _correlate_harm_records(
                        [
                            {
                                "harm_id": record.get("harm_id"),
                                "severity": record.get("severity"),
                                "likelihood": record.get("likelihood"),
                                "assessment_id": row["assessment_id"],
                                "batch_situations": row["situations"],
                            }
                            for record in records
                        ]
                    )
                    _validate_harm_labels(harms)
                    if metric.startswith("situations_"):
                        with_harms = sum(
                            h["harm_id"] == COGNITIVE_SITUATION_FIRST_HARM_ID
                            for h in harms
                        )
                        count = (
                            with_harms
                            if metric == "situations_with_harms"
                            else int(row["situations"]) - with_harms
                        )
                        if count < 0:
                            raise ValueError(
                                "harm-bearing situations exceed persisted situations"
                            )
                        if count:
                            items.append(
                                {
                                    **row,
                                    "count": count,
                                    "source": "assessment",
                                    "harms": harms,
                                }
                            )
                    else:
                        for harm in harms:
                            complete = (
                                harm["severity"] is not None
                                and harm["likelihood"] is not None
                            )
                            if metric == "harms_complete" and not complete:
                                continue
                            if metric == "harms_incomplete" and complete:
                                continue
                            items.append({**row, **harm, "count": 1, "source": "harm"})
                if metric.startswith("situations_"):
                    note = "Rows are persisted analysis windows; count is the number of matching situations, not the number of windows."
        if metric.startswith("policy_"):
            note = (
                "Policy outcomes are batch markers, not incident records. "
                "Detailed situation reasoning may not be retained for these attempts."
            )
            note += (
                " Persisted review contexts are shown separately and do not "
                "contribute to the marker count; no exact historical join is assumed."
            )
        evidence_count = sum(int(item["count"]) for item in items)
        if total_matching is None:
            total_matching = evidence_count
        limit = min(max(limit, 1), 100)
        offset = max(offset, 0)
        page = items[offset : offset + limit]
        ids = sorted(
            {str(item["assessment_id"]) for item in page if item.get("assessment_id")}
        )
        if ids:
            async with self._session_factory() as session:
                links = await self._rows(
                    session,
                    """
                    WITH latest_judges AS (
                        SELECT DISTINCT ON (j.assessment_id, j.situation_key)
                               j.assessment_id::text AS assessment_id,
                               j.id::text AS evaluation_id, j.situation_key
                          FROM guard_judge_evaluations j
                         WHERE j.guard_type = 'cognitive'
                           AND j.judge_result IS NOT NULL
                           AND j.assessment_id::text = ANY(:ids)
                         ORDER BY j.assessment_id, j.situation_key, j.created_at DESC, j.id DESC
                    )
                    SELECT assessment_id, evaluation_id, situation_key, NULL::text AS incident_id
                      FROM latest_judges
                    UNION ALL
                    SELECT a.assessment_id, NULL::text, NULL::text, i.id::text
                      FROM alerted_incidents i
                      CROSS JOIN LATERAL jsonb_array_elements_text(i.assessment_ids) a(assessment_id)
                     WHERE i.alert_type = 'security' AND a.assessment_id = ANY(:ids)
                    """,
                    {"ids": ids},
                )
            by_assessment: dict[str, list[dict[str, Any]]] = {}
            for link in links:
                by_assessment.setdefault(link["assessment_id"], []).append(link)
            for item in page:
                item["review_links"] = by_assessment.get(
                    str(item.get("assessment_id")), []
                )
        return {
            "generated_at": now,
            "metric": metric,
            "window": window,
            "total_matching": total_matching,
            "evidence_count": evidence_count,
            "note": note,
            "items": page,
            "next_offset": offset + limit if offset + limit < len(items) else None,
        }

    async def list_technical_failures(
        self,
        *,
        status: str | None = None,
        window: str = "all",
        limit: int = 50,
        before_last_failed_at: datetime | None = None,
        before_ref: str | None = None,
    ) -> dict[str, Any]:
        """Read-only drill-down of unresolved technical failures.

        Lists the failed logical operations (child + chat analysis
        batches, grouped by their ``guard_cognitive`` ``logical_ref``) —
        never individual failed attempts — over the selected window,
        classified with the same rules as the Overview summary section
        (the same query), so the drill-down always matches the count it
        was opened from. Resolution is verified against the per-message
        processing checkpoint: an operation is resolved only when every
        message ingested before its last failed attempt is marked
        processed (covered by committed analyses) — a later successful
        ledger marker alone never resolves it (the analyzer writes its
        marker before the worker commits). ``status=terminal`` lists
        unresolved operations with no scheduled retry;
        ``status=pending`` lists unresolved operations the worker still
        has scheduled; without a status both unresolved populations are
        listed with their status per row. Resolved operations never
        appear here — attempt-level history stays in the Operations
        Center.
        """
        now = self._clock()
        if window not in ("today", "24h", "7d", "30d", "all"):
            raise ValueError(f"invalid technical-failure window: {window}")
        if status is not None and status not in GUARD_OVERVIEW_FAILURE_STATUSES:
            raise ValueError(f"invalid technical-failure status: {status}")
        if (before_last_failed_at is None) != (before_ref is None):
            raise ValueError(
                "cursor requires both before_last_failed_at and before_ref"
            )
        since = period_since(window, now) if window != "all" else None
        page_limit = min(max(limit, 1), 100)
        async with self._session_factory() as session:
            rows = await self._rows(
                session,
                _UNRESOLVED_FAILURES_SQL,
                {"since": period_since(window, now)},
            )
        unresolved = [row for row in rows if _classify_failure_row(row) != "resolved"]
        if status is not None:
            unresolved = [
                row for row in unresolved if _classify_failure_row(row) == status
            ]
        # total_matching always counts the whole filtered set, never "rows
        # after the cursor" (the incident drill-down convention).
        total_matching = len(unresolved)
        # Newest failure first (the section query's order); the cursor is the
        # (last_failed_at, logical_ref) keyset of the last returned row.
        if before_last_failed_at is not None and before_ref is not None:
            unresolved = [
                row
                for row in unresolved
                if (row["last_failed_at"], row["logical_ref"])
                < (before_last_failed_at, before_ref)
            ]
        page = unresolved[:page_limit]
        next_cursor = None
        if len(unresolved) > page_limit and page:
            last = page[-1]
            next_cursor = {
                "last_failed_at": last["last_failed_at"],
                "logical_ref": last["logical_ref"],
            }
        return {
            "generated_at": now,
            "status": status,
            "window": window,
            "since": since,
            "total_matching": total_matching,
            "items": [
                {
                    "logical_ref": row["logical_ref"],
                    "child_user_id": row["child_user_id"],
                    "chat_id": row["chat_id"],
                    "child_name": row["child_name"],
                    "status": _classify_failure_row(row),
                    "failed_attempts": int(row["failed_attempts"] or 0),
                    "last_failed_at": row["last_failed_at"],
                    "retry_scheduled_at": row["retry_scheduled_at"],
                    "retry_reason": row["retry_reason"],
                    "last_failure_code": row["last_failure_code"],
                }
                for row in page
            ],
            "next_cursor": next_cursor,
        }

    # -- human feedback learning (cognitive modes) ---------------------------

    async def _human_feedback_units(
        self, session: AsyncSession, since: datetime | None
    ) -> list[dict[str, Any]]:
        """Derive the reviewed human-feedback units, deduplicated.

        A unit is one reviewed situation: situation-level Cognitive
        Judge human reviews (identity ``(assessment, situation_key)`` —
        the latest review event per evaluation, then the latest review
        per situation, so repeated reviews, history edits and re-judged
        situations never double-count) and operator incident reviews
        (identity ``(incident, assessment)`` — the latest event per
        pair). An incident review carries no persisted situation key
        (incidents are batch-level), so it is its own unit — the
        drill-down shows each unit's level and source, and the count
        always equals the drill-down exactly. In cognitive modes the
        incident population is the current analyzers only (Cognitive
        assessments and Newsletter incidents); historical
        Security/Exposure/Universal reviews stay accessible through the
        regression-candidates view, never mixed into this population.
        """
        situation_rows = await self._rows(
            session,
            """
            WITH latest_events AS (
                SELECT DISTINCT ON (e.evaluation_id)
                    e.evaluation_id, e.human_verdict, e.ground_truth,
                    e.reviewer_user_id, e.created_at AS reviewed_at
                FROM guard_judge_review_events e
                WHERE e.event_type = 'human_review'
                ORDER BY e.evaluation_id, e.created_at DESC
            ), reviewed AS (
                SELECT le.evaluation_id, le.human_verdict, le.ground_truth,
                       le.reviewer_user_id, le.reviewed_at,
                       j.assessment_id, j.situation_key, j.analyzer_output,
                       j.judge_result, j.child_user_id,
                       (a.chat_id LIKE '%@g.us') AS is_group
                FROM latest_events le
                JOIN guard_judge_evaluations j ON j.id = le.evaluation_id
                LEFT JOIN guard_simple_assessments a ON a.id = j.assessment_id
                WHERE j.guard_type = 'cognitive'
            )
            SELECT DISTINCT ON (assessment_id, situation_key)
                   evaluation_id, human_verdict, ground_truth, reviewer_user_id,
                   reviewed_at, assessment_id, situation_key, analyzer_output,
                   judge_result, child_user_id, is_group,
                   u.first_name AS child_name
            FROM reviewed r
            LEFT JOIN users u ON u.id = r.child_user_id::uuid
            WHERE (CAST(:since AS timestamptz) IS NULL OR reviewed_at >= :since)
            ORDER BY assessment_id, situation_key, reviewed_at DESC
            """,
            {"since": since},
        )
        incident_rows = await self._rows(
            session,
            """
            WITH latest AS (
                SELECT r.*,
                       ROW_NUMBER() OVER (
                           PARTITION BY r.incident_id, r.assessment_id
                           ORDER BY r.created_at DESC
                       ) AS rn
                  FROM guard_incident_reviews r
            )
            SELECT l.id::text AS review_event_id, l.incident_id,
                   l.assessment_id::text AS assessment_id, l.guard_type,
                   l.verdict, l.ground_truth, l.corrections,
                   l.reviewer_user_id, l.created_at AS reviewed_at,
                   i.alert_type, i.child_user_id,
                   (a.diagnostics->>'cognitive_status') IS NOT NULL
                       AS assessment_cognitive,
                   u.first_name AS child_name
              FROM latest l
              JOIN alerted_incidents i ON i.id = l.incident_id
              LEFT JOIN guard_simple_assessments a
                ON l.guard_type = 'security' AND a.id::text = l.assessment_id
              LEFT JOIN users u ON u.id = i.child_user_id::uuid
             WHERE l.rn = 1
               AND (CAST(:since AS timestamptz) IS NULL OR l.created_at >= :since)
            """,
            {"since": since},
        )
        # The SQL above already selects the latest review per unit
        # (DISTINCT ON / ROW_NUMBER); this Python-side pass makes the
        # dedup semantics explicit and independent of the query engine —
        # the latest review per unit identity always wins.
        latest: dict[str, dict[str, Any]] = {}
        for row in situation_rows:
            key = f"situation:{row['assessment_id']}:{row['situation_key']}"
            prior = latest.get(key)
            if prior is None or (row["reviewed_at"], str(row["evaluation_id"])) > (
                prior["reviewed_at"],
                str(prior["evaluation_id"]),
            ):
                latest[key] = row
        incident_latest: dict[str, dict[str, Any]] = {}
        for row in incident_rows:
            if not (row["assessment_cognitive"] or row["alert_type"] == "newsletter"):
                continue
            key = f"incident:{row['incident_id']}:{row['assessment_id']}"
            prior = incident_latest.get(key)
            if prior is None or (row["reviewed_at"], str(row["review_event_id"])) > (
                prior["reviewed_at"],
                str(prior["review_event_id"]),
            ):
                incident_latest[key] = row
        units: list[dict[str, Any]] = []
        for row in latest.values():
            units.append(self._situation_unit(row))
        for row in incident_latest.values():
            units.append(self._incident_unit(row))
        units.sort(key=lambda unit: (unit["reviewed_at"], unit["unit_id"]))
        return units

    def _situation_unit(self, row: dict[str, Any]) -> dict[str, Any]:
        """One reviewed situation unit from a Cognitive Judge review."""
        verdict = str(row["human_verdict"])
        ground_truth = (
            row["ground_truth"] if isinstance(row["ground_truth"], dict) else {}
        )
        analyzer_output = row["analyzer_output"] or {}
        judge_result = row["judge_result"] or {}
        analyzer_decision = analyzer_output.get("analyzer_situation_decision")
        resolved = resolve_cognitive_ground_truth(
            verdict=verdict,
            ground_truth=ground_truth or None,
            analyzer_output=analyzer_output,
            judge_result=judge_result,
        )
        classification = "insufficient_information"
        human_decision = None
        if not isinstance(resolved, InvestigationRejection):
            human_decision = resolved.situation_decision
            if analyzer_decision in _SITUATION_DECISIONS and human_decision is not None:
                classification = _classify_confirmation(
                    analyzer_decision, human_decision
                )
        return {
            "kind": "situation",
            "unit_id": f"{row['assessment_id']}:{row['situation_key']}",
            "source": "cognitive_judge",
            "reviewed_at": row["reviewed_at"],
            "reviewer_user_id": str(row["reviewer_user_id"]),
            "child_user_id": str(row["child_user_id"]),
            "child_name": row["child_name"],
            "verdict": verdict,
            "classification": classification,
            "analyzer_decision": analyzer_decision,
            "judge_decision": judge_result.get("final_judgment"),
            "human_decision": human_decision,
            "stage_corrections": normalize_cognitive_stage_expectations(
                ground_truth.get("stage_corrections")
            ),
            "evaluation_id": str(row["evaluation_id"]),
            "incident_id": None,
            "assessment_id": str(row["assessment_id"]),
            "situation_key": row["situation_key"],
        }

    def _incident_unit(self, row: dict[str, Any]) -> dict[str, Any]:
        """One reviewed incident unit from an operator incident review.

        Batch-level feedback, kept strictly separate from situation-level
        reviews: the verdict confirms the incident's ALERT for the batch
        (alert confirmed / false positive) — no situation-level ground
        truth is invented from it. The structured corrections are
        stage-level human feedback and ride the unit; the explicit
        expected-policy correction is shown as the batch-level policy
        expectation, never as a situation decision.
        """
        verdict = str(row["verdict"])
        corrections = row["corrections"] if isinstance(row["corrections"], dict) else {}
        cognitive = bool(row["assessment_cognitive"])
        return {
            "kind": "incident",
            "unit_id": f"{row['incident_id']}:{row['assessment_id']}",
            "source": "incident_review",
            "reviewed_at": row["reviewed_at"],
            "reviewer_user_id": str(row["reviewer_user_id"]),
            "child_user_id": str(row["child_user_id"]),
            "child_name": row["child_name"],
            "verdict": verdict,
            "classification": (
                "incident_false_positive"
                if verdict == "false_positive"
                else "incident_alert_confirmed"
            ),
            "analyzer_decision": "alert",
            "judge_decision": None,
            "human_decision": None,
            "expected_policy_decision": (
                corrections.get("expected_policy_decision") if cognitive else None
            ),
            "stage_corrections": (
                incident_review_stage_expectations(corrections) if cognitive else None
            ),
            "evaluation_id": None,
            "incident_id": str(row["incident_id"]),
            "assessment_id": str(row["assessment_id"]),
            "situation_key": None,
        }

    async def _learning(
        self, session: AsyncSession, bounds: dict[str, Any]
    ) -> dict[str, Any]:
        """The centralized learning and feedback summary (cognitive modes).

        Three clearly-separated quality signals, never conflated: judge
        opinions (the Cognitive Judge's stage feedback — a model under
        evaluation, rendered in the investigation panels and the
        agreement matrix, never here), human-confirmed analyzer
        correctness (this section's confirmations) and parent-perceived
        notification usefulness (the parent feedback subsection — a
        rating is never an analyzer-correctness label). Batch-level
        incident reviews and situation-level reviews are counted and
        presented SEPARATELY — an incident review confirms the
        incident's alert for the batch and never invents situation-level
        ground truth. Targeted reviews are NOT representative samples:
        nothing here enters the representative sampling frame, the PPI
        estimates or the agreement matrices.
        """
        units = await self._human_feedback_units(session, bounds["since"])
        situations = [unit for unit in units if unit["kind"] == "situation"]
        incidents = [unit for unit in units if unit["kind"] == "incident"]
        by_classification = Counter(unit["classification"] for unit in situations)
        by_incident = Counter(unit["classification"] for unit in incidents)
        by_source = Counter(unit["source"] for unit in units)
        stage_situations: Counter[str] = Counter()
        stage_corrections: Counter[str] = Counter()
        for unit in units:
            stages = {
                stage
                for stage in (unit["stage_corrections"] or {})
                if (unit["stage_corrections"] or {})[stage]
            }
            for stage in stages:
                stage_situations[stage] += 1
                stage_corrections[stage] += len(unit["stage_corrections"][stage])
        return {
            "available": True,
            "human_summary": {
                "reviewed_situations": len(situations),
                "confirmed_correct": by_classification["confirmed_correct"],
                "confirmed_false_positives": by_classification[
                    "confirmed_false_positive"
                ],
                "confirmed_false_negatives": by_classification[
                    "confirmed_false_negative"
                ],
                "insufficient_information": by_classification[
                    "insufficient_information"
                ],
                "incident_reviews": len(incidents),
                "incident_alerts_confirmed": by_incident["incident_alert_confirmed"],
                "incident_false_positives": by_incident["incident_false_positive"],
                "units_with_stage_corrections": len(
                    {unit["unit_id"] for unit in units if unit["stage_corrections"]}
                ),
                "by_source": {
                    source: by_source.get(source, 0)
                    for source in GUARD_HUMAN_FEEDBACK_SOURCES
                },
            },
            "stage_corrections": [
                {
                    "stage": stage,
                    "situations": stage_situations.get(stage, 0),
                    "corrections": stage_corrections.get(stage, 0),
                }
                for stage in COGNITIVE_FEEDBACK_STAGES
            ],
            "notes": (
                "Reviewed situations are DEDUPLICATED SITUATION-LEVEL "
                "reviews: Cognitive Judge panel reviews, one per "
                "assessment + situation (repeated reviews and re-judged "
                "situations count once). Operator incident reviews are "
                "BATCH-LEVEL feedback and are counted separately — an "
                "incident review confirms the incident's alert for the "
                "batch (alert confirmed / false positive) and never "
                "invents situation-level ground truth; it is its own unit "
                "(incidents persist no situation key) and never merges "
                "with a situation review of the same batch. Situation "
                "confirmations (correct / false positive / false negative) "
                "are HUMAN-confirmed analyzer correctness, resolved "
                "exactly like the regression-candidate ground truth "
                "(explicit ground truth wins; analyzer_correct endorses "
                "the analyzer; judge_correct endorses the judge's final "
                "judgment) — never judge opinions and never parent "
                "usefulness. A human 'review' ground truth that disagrees "
                "with a determinable analyzer outcome counts as "
                "insufficient information, never a forced confirmation. "
                "Stage counts are human-confirmed corrections only — "
                "judge-suggested corrections stay in the investigation "
                "panels, clearly separate. False negatives are confirmed "
                "through situation-level reviews of no-alert/review "
                "situations (incident reviews only review alerts). "
                "Historical Security/Exposure/Universal reviews are "
                "excluded from this population (accessible via the "
                "regression-candidates view). Targeted reviews are not "
                "representative samples: nothing here enters the "
                "representative sampling frame, the PPI estimates or the "
                "analyzer-judge agreement matrices."
            ),
        }

    async def list_human_feedback(
        self,
        *,
        classification: str | None = None,
        stage: str | None = None,
        source: str | None = None,
        level: str | None = None,
        window: str = "all",
        limit: int = 50,
        before_reviewed_at: datetime | None = None,
        before_unit_id: str | None = None,
    ) -> dict[str, Any]:
        """Read-only drill-down of the reviewed human-feedback units.

        The exact population behind the learning section's counts (the
        same unit derivation and the same filters), so every chip count
        equals its drill-down total by construction. ``level`` selects
        the review granularity (``situation`` / ``incident`` — batch and
        situation reviews are never mixed into one count); a situation
        classification filter implies the situation level.
        """
        if window not in ("today", "24h", "7d", "30d", "all"):
            raise ValueError(f"invalid human-feedback window: {window}")
        if classification is not None and classification not in (
            GUARD_HUMAN_FEEDBACK_CLASSIFICATIONS
        ):
            raise ValueError(f"invalid classification: {classification}")
        if (
            stage is not None
            and stage != "any"
            and stage not in COGNITIVE_FEEDBACK_STAGES
        ):
            raise ValueError(f"invalid feedback stage: {stage}")
        if source is not None and source not in GUARD_HUMAN_FEEDBACK_SOURCES:
            raise ValueError(f"invalid feedback source: {source}")
        if level is not None and level not in ("situation", "incident"):
            raise ValueError(f"invalid feedback level: {level}")
        if (before_reviewed_at is None) != (before_unit_id is None):
            raise ValueError(
                "cursor requires both before_reviewed_at and before_unit_id"
            )
        now = self._clock()
        since = period_since(window, now) if window != "all" else None
        async with self._session_factory() as session:
            units = await self._human_feedback_units(session, since)
        if level is not None:
            units = [u for u in units if u["kind"] == level]
        if classification is not None:
            # Situation classifications apply to situation-level reviews
            # only; incident classifications to batch-level incident
            # reviews — the two granularities never mix in one count.
            units = [
                u
                for u in units
                if u["classification"] == classification
                and u["kind"]
                == (
                    "incident"
                    if classification.startswith("incident_")
                    else "situation"
                )
            ]
        if stage == "any":
            # The "units with stage corrections" chip: every unit
            # carrying at least one human-confirmed stage correction.
            units = [u for u in units if u["stage_corrections"]]
        elif stage is not None:
            units = [u for u in units if (u["stage_corrections"] or {}).get(stage)]
        if source is not None:
            units = [u for u in units if u["source"] == source]
        total_matching = len(units)
        # Newest review first; the cursor is the (reviewed_at, unit_id)
        # keyset of the last returned row (the incident drill-down
        # convention).
        ordered = sorted(
            units, key=lambda u: (u["reviewed_at"], u["unit_id"]), reverse=True
        )
        if before_reviewed_at is not None and before_unit_id is not None:
            cursor_key = (before_reviewed_at, before_unit_id)
            ordered = [
                u for u in ordered if (u["reviewed_at"], u["unit_id"]) < cursor_key
            ]
        page_limit = min(max(limit, 1), 100)
        page = ordered[:page_limit]
        next_cursor = None
        if len(ordered) > page_limit and page:
            last = page[-1]
            next_cursor = {
                "reviewed_at": last["reviewed_at"],
                "unit_id": last["unit_id"],
            }
        return {
            "generated_at": now,
            "classification": classification,
            "stage": stage,
            "source": source,
            "level": level,
            "window": window,
            "since": since,
            "total_matching": total_matching,
            "items": [
                {
                    **unit,
                    "reviewed_at": unit["reviewed_at"].isoformat(),
                }
                for unit in page
            ],
            "next_cursor": next_cursor,
        }

    async def list_parent_feedback(
        self,
        *,
        rating: str | None = None,
        window: str = "all",
        limit: int = 50,
        before_created_at: datetime | None = None,
        before_key: str | None = None,
    ) -> dict[str, Any]:
        """Read-only drill-down of parent helpful/not-helpful feedback.

        Parent feedback records with the rating, the parent and the
        monitored child, the associated incident (resolved through the
        notification action that carried the feedback buttons — the
        same payload the incident browser reads) and the correlated
        assessment. Parent feedback is PERCEIVED USEFULNESS: a rating is
        never an analyzer-correctness label, never ground truth and
        never a quality-estimation input. Clicking a record's incident
        opens the incident investigation (conversation, analyzer
        outputs, the actual notification, the Cognitive Judge
        evaluation and the operator review form).
        """
        if window not in ("today", "24h", "7d", "30d", "all"):
            raise ValueError(f"invalid parent-feedback window: {window}")
        if rating is not None and rating not in ("helpful", "not_helpful"):
            raise ValueError(f"invalid parent-feedback rating: {rating}")
        if (before_created_at is None) != (before_key is None):
            raise ValueError("cursor requires both before_created_at and before_key")
        now = self._clock()
        since = period_since(window, now) if window != "all" else None
        clauses = ["f.created_at >= :since"] if since else []
        params: dict[str, Any] = {"since": since, "limit": min(max(limit, 1), 100) + 1}
        if rating is not None:
            clauses.append("f.rating = :rating")
            params["rating"] = rating
        if before_created_at is not None and before_key is not None:
            clauses.append(
                "(f.created_at, f.guardian_user_id, f.notification_action_id) "
                "< (:before_created_at, :before_guardian, :before_action)"
            )
            guardian, action = before_key.split(":", 1)
            params["before_created_at"] = before_created_at
            params["before_guardian"] = guardian
            params["before_action"] = action
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        async with self._session_factory() as session:
            rows = await self._rows(
                session,
                f"""
                SELECT f.notification_action_id::text AS notification_action_id,
                       f.guardian_user_id::text AS guardian_user_id,
                       f.child_user_id::text AS child_user_id,
                       f.guard_type, f.assessment_id::text AS assessment_id,
                       f.rating, f.created_at,
                       g.first_name AS guardian_name,
                       c.first_name AS child_name,
                       a.payload->>'incident_id' AS incident_id
                  FROM guard_parent_feedback f
                  LEFT JOIN users g ON g.id = f.guardian_user_id::uuid
                  LEFT JOIN users c ON c.id = f.child_user_id::uuid
                  LEFT JOIN scheduled_actions a
                    ON a.id = f.notification_action_id::uuid
                 {where}
                 ORDER BY f.created_at DESC, f.guardian_user_id DESC,
                          f.notification_action_id DESC
                 LIMIT :limit
                """,
                params,
            )
            count_where = (
                "WHERE f.created_at >= :since"
                + (" AND f.rating = :rating" if rating is not None else "")
                if since
                else ("WHERE f.rating = :rating" if rating is not None else "")
            )
            totals = await self._one(
                session,
                f"""
                SELECT count(*) AS total_matching
                  FROM guard_parent_feedback f
                 {count_where}
                """,
                {"since": since, "rating": rating},
            )
        page_limit = min(max(limit, 1), 100)
        if before_created_at is not None and before_key is not None:
            # Idempotent with the SQL cursor clause — explicit semantics.
            guardian, action = before_key.split(":", 1)
            rows = [
                row
                for row in rows
                if (
                    row["created_at"],
                    row["guardian_user_id"],
                    row["notification_action_id"],
                )
                < (before_created_at, guardian, action)
            ]
        has_more = len(rows) > page_limit
        rows = rows[:page_limit]
        if rating is not None:
            # Idempotent with the SQL filter — explicit semantics.
            rows = [row for row in rows if row["rating"] == rating]
        next_cursor = None
        if has_more and rows:
            last = rows[-1]
            next_cursor = {
                "created_at": last["created_at"],
                "key": f"{last['guardian_user_id']}:{last['notification_action_id']}",
            }
        return {
            "generated_at": now,
            "rating": rating,
            "window": window,
            "since": since,
            "total_matching": int(totals["total_matching"] or 0),
            "items": rows,
            "next_cursor": next_cursor,
        }

    async def incident_detail(self, *, incident_id: str) -> dict[str, Any] | None:
        """Read-only single-incident drill-down for the Overview browser.

        Returns the stored conversation messages in chronological order
        (sender, timestamps, text) around the analyzer's evidence window
        with the incident's evidence messages highlighted, the analyzer
        reasoning and detected harms from the linked assessments
        (Security/Cognitive, Exposure and Newsletter streams), and the
        parent notification(s) scheduled for the incident with their
        rendered template copy. Works for every alert type — Cognitive
        incidents are Security-stream assessments carrying cognitive
        diagnostics. Returns ``None`` when the incident does not exist.
        """
        async with self._session_factory() as session:
            incidents = await self._rows(
                session,
                """
                SELECT i.id, i.alert_type, i.category, i.child_user_id, i.chat_id,
                       u.first_name AS child_name, g.chat_name,
                       i.summary, i.severity_summary, i.created_at, i.last_seen_at,
                       i.closed_at, i.related_incident_id, i.notification_version,
                       i.assessment_ids, i.evidence_message_ids
                  FROM alerted_incidents i
                  LEFT JOIN users u ON u.id = i.child_user_id::uuid
                  LEFT JOIN guard_chat_state g
                    ON g.child_user_id = i.child_user_id::uuid AND g.chat_id = i.chat_id
                 WHERE i.id = :incident_id
                """,
                {"incident_id": incident_id},
            )
            if not incidents:
                return None
            incident = incidents[0]
            assessment_ids = [
                str(value) for value in (incident["assessment_ids"] or [])
            ]
            evidence_ids = {
                str(value) for value in (incident["evidence_message_ids"] or [])
            }

            assessment_columns = """
                id, created_at, summary, reason, category, window_start,
                window_end, evidence_message_ids, input_message_ids, model,
                prompt_version, analyzer_version
            """
            assessments: list[dict[str, Any]] = []
            if assessment_ids:
                # The assessment's recorded participant-identity mode
                # (diagnostics at analysis time; NULL/unknown on
                # historical rows = legacy) drives incident-review
                # snapshot reconstruction — never the current global
                # configuration.
                identity_mode_column = "diagnostics->>'identity_mode' AS identity_mode"
                if incident["alert_type"] == "security":
                    rows = await self._rows(
                        session,
                        f"""
                        SELECT {assessment_columns}, parent_should_know, child_role,
                               {identity_mode_column},
                               diagnostics->>'cognitive_status' AS cognitive_status,
                               diagnostics->>'cognitive_policy_decision'
                                   AS cognitive_policy_decision,
                               diagnostics->'cognitive_harm_assessments'
                                   AS cognitive_harms,
                               diagnostics->'cognitive_event_role_counts'
                                   AS cognitive_event_role_counts,
                               diagnostics->'cognitive_reality_counts'
                                   AS cognitive_reality_counts,
                               diagnostics->'cognitive_communication_mode_counts'
                                   AS cognitive_communication_mode_counts
                          FROM guard_simple_assessments
                         WHERE id::text = ANY(:ids)
                         ORDER BY created_at
                        """,
                        {"ids": assessment_ids},
                    )
                elif incident["alert_type"] == "exposure":
                    rows = await self._rows(
                        session,
                        f"""
                        SELECT {assessment_columns}, significant_exposure,
                               {identity_mode_column}
                          FROM guard_exposure_assessments
                         WHERE id::text = ANY(:ids)
                         ORDER BY created_at
                        """,
                        {"ids": assessment_ids},
                    )
                else:
                    rows = await self._rows(
                        session,
                        f"""
                        SELECT {assessment_columns}, parent_should_know,
                               {identity_mode_column}
                          FROM guard_newsletter_assessments
                         WHERE id::text = ANY(:ids)
                         ORDER BY created_at
                        """,
                        {"ids": assessment_ids},
                    )
                for row in rows:
                    assessment = {
                        key: row[key]
                        for key in row
                        if key not in ("evidence_message_ids", "input_message_ids")
                    }
                    # The exact analyzer input and evidence identities are
                    # preserved per assessment: an incident may carry
                    # several assessments with different inputs, and each
                    # review must pin the reviewed assessment's own set.
                    assessment["evidence_message_ids"] = [
                        str(value) for value in (row["evidence_message_ids"] or [])
                    ]
                    assessment["input_message_ids"] = [
                        str(value) for value in (row["input_message_ids"] or [])
                    ]
                    assessment["evidence_count"] = len(
                        assessment["evidence_message_ids"]
                    )
                    assessment["input_count"] = len(assessment["input_message_ids"])
                    harms = row.get("cognitive_harms")
                    assessment["cognitive_harms"] = (
                        [
                            {
                                "harm_id": harm.get("harm_id"),
                                "severity": harm.get("severity"),
                                "likelihood": harm.get("likelihood"),
                            }
                            for harm in harms
                        ]
                        if isinstance(harms, list)
                        else None
                    )
                    assessments.append(assessment)

            # The conversation context: the analysis window(s) of the
            # incident's assessments (the calendar-day window the analyzer
            # saw), falling back to a range around the incident's own
            # timestamps when no assessment rows survive.
            window_starts = [
                row["window_start"] for row in assessments if row["window_start"]
            ]
            window_ends = [
                row["window_end"] for row in assessments if row["window_end"]
            ]
            window_start = (
                min(window_starts)
                if window_starts
                else incident["created_at"] - timedelta(hours=24)
            )
            window_end = (
                max(window_ends)
                if window_ends
                else max(
                    incident["last_seen_at"] or incident["created_at"],
                    incident["created_at"],
                )
                + timedelta(hours=1)
            )
            messages = await self._rows(
                session,
                """
                SELECT m.id::text, m.sender_name, m.sender_id, m.direction,
                       m.timestamp, m.created_at, m.message_type, m.text
                  FROM messages m
                 WHERE m.user_id = CAST(:child_user_id AS uuid)
                   AND m.chat_id = :chat_id
                   AND m.timestamp >= :window_start
                   AND m.timestamp <= :window_end
                 ORDER BY m.timestamp, m.created_at, m.id
                 LIMIT 301
                """,
                {
                    "child_user_id": incident["child_user_id"],
                    "chat_id": incident["chat_id"],
                    "window_start": window_start,
                    "window_end": window_end,
                },
            )
            messages_truncated = len(messages) > 300
            messages = messages[:300]

            # Cognitive Judge evaluations of the incident's situations
            # (when the judge is enabled and covered the assessment):
            # the situation-level judgments with their final decisions —
            # clickable into the shared investigation panel. Judge
            # opinions, never human-confirmed correctness.
            cognitive_judgments: list[dict[str, Any]] = []
            if assessment_ids and incident["alert_type"] == "security":
                cognitive_judgments = await self._rows(
                    session,
                    """
                    SELECT j.id::text AS evaluation_id,
                           j.assessment_id::text AS assessment_id,
                           j.situation_key, j.created_at, j.status,
                           j.judge_result->>'final_judgment' AS final_judgment,
                           j.analyzer_output->>'analyzer_situation_decision'
                               AS analyzer_decision,
                           (j.judge_result->>'final_agreement')::boolean
                               AS final_agreement,
                           j.judge_result->'responsible_stages'
                               AS responsible_stages
                      FROM guard_judge_evaluations j
                     WHERE j.guard_type = 'cognitive'
                       AND j.assessment_id::text = ANY(:ids)
                     ORDER BY j.created_at
                    """,
                    {"ids": assessment_ids},
                )

            notifications = await self._rows(
                session,
                f"""
                SELECT a.id::text, a.user_id::text AS guardian_user_id, a.status,
                       a.execute_at_utc, a.executed_at, a.created_at, a.error,
                       a.payload->>'kind' AS kind,
                       a.payload->'template'->>'name' AS template_name,
                       a.payload->'template'->>'language' AS template_language,
                       a.payload->'template'->'body_params'
                           AS template_body_params,
                       a.result->>'provider_message_id' AS provider_message_id
                  FROM scheduled_actions a
                 WHERE a.payload->>'incident_id' = :incident_id
                   AND {_NOTIFICATION_ACTION_FILTER_SQL}
                 ORDER BY a.created_at
                """,
                {"incident_id": incident_id},
            )
            # Escalation history: the parent this incident recurred from
            # (if any) and every later recurrence linked to this one.
            related_incidents = await self._rows(
                session,
                """
                SELECT c.id, c.alert_type, c.category, c.created_at, c.last_seen_at,
                       c.closed_at, c.notification_version, c.related_incident_id,
                       c.summary
                  FROM alerted_incidents c
                 WHERE c.id = COALESCE(:related, :incident_id)
                    OR c.related_incident_id = :incident_id
                 ORDER BY c.created_at
                """,
                {
                    "incident_id": incident_id,
                    "related": incident["related_incident_id"],
                },
            )
            # Operator review state: the LATEST incident review per
            # assessment (every edit appends an event, so the history is
            # preserved), plus the full per-assessment history counts.
            review_rows = await self._rows(
                session,
                """
                WITH latest AS (
                    SELECT r.*,
                           ROW_NUMBER() OVER (
                               PARTITION BY r.assessment_id
                               ORDER BY r.created_at DESC
                           ) AS rn
                      FROM guard_incident_reviews r
                     WHERE r.incident_id = :incident_id
                )
                SELECT l.id::text, l.assessment_id, l.verdict, l.ground_truth,
                       l.corrections, l.feedback_text,
                       l.reviewer_user_id::text AS reviewer_user_id,
                       l.created_at AS reviewed_at, counts.history_events
                  FROM latest l
                  JOIN (
                      SELECT assessment_id, count(*) AS history_events
                        FROM guard_incident_reviews
                       WHERE incident_id = :incident_id
                       GROUP BY 1
                  ) counts ON counts.assessment_id = l.assessment_id
                 WHERE l.rn = 1
                 ORDER BY l.created_at
                """,
                {"incident_id": incident_id},
            )

        for message in messages:
            message["evidence"] = message["id"] in evidence_ids
        return {
            "available": True,
            "incident": {
                key: incident[key]
                for key in incident
                if key not in ("assessment_ids", "evidence_message_ids")
            }
            | {"open": incident["closed_at"] is None},
            "assessments": assessments,
            "messages": messages,
            "messages_truncated": messages_truncated,
            "notifications": notifications,
            "related_incidents": related_incidents,
            "reviews": review_rows,
            "cognitive_judgments": cognitive_judgments,
            "notes": (
                "Messages are the stored conversation rows in the analysis "
                "window of the incident's assessments (chronological; "
                "evidence rows highlighted) — the same window the analyzer "
                "saw, never reconstructed. Assessment reasoning and harms "
                "come from the linked assessment rows (cognitive harms "
                "carry severity and likelihood). Notifications are the "
                "scheduled parent-notification actions for this incident "
                "with their rendered template copy and delivery status; "
                "guardian phone numbers are never exposed. Reviews are "
                "operator incident reviews (targeted investigations — never "
                "representative samples, never part of quality estimation); "
                "the latest per assessment is shown and every edit appends "
                "to the preserved history."
            ),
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

    async def _categories(
        self, session: AsyncSession, bounds: dict[str, Any]
    ) -> dict[str, Any]:
        """Consolidated incident-category table for the selected period.

        One grouped query counts unique incident records per
        (alert_type, category); the presentation rows then map those counts
        onto the analyzer contracts. Column totals come from the same
        grouped rows, so a mismatch between row sums and totals means an
        unmapped category value — reported as a section failure, never a
        silently mis-reconciled table.
        """
        grouped = await self._rows(
            session,
            """
            SELECT alert_type, category, count(*) AS count
              FROM alerted_incidents
             WHERE created_at >= :period_since
             GROUP BY alert_type, category
            """,
            {"period_since": bounds["since"]},
        )
        counts: dict[str, dict[str, int]] = {analyzer: {} for analyzer in _ANALYZERS}
        totals = {analyzer: 0 for analyzer in _ANALYZERS}
        for row in grouped:
            analyzer = row["alert_type"]
            category = row["category"] or _UNCLASSIFIED
            counts.setdefault(analyzer, {})[category] = int(row["count"] or 0)
            totals[analyzer] = totals.get(analyzer, 0) + int(row["count"] or 0)
        rows = incident_category_row_models()
        for row_model in rows:
            row_total = 0
            for analyzer, cell in row_model["cells"].items():
                if not cell["supported"]:
                    cell["count"] = None
                    continue
                cell["count"] = counts.get(analyzer, {}).get(cell["category"], 0)
                row_total += cell["count"]
            row_model["total"] = row_total
        for analyzer, analyzer_total in totals.items():
            presented = sum(
                cell["count"] or 0
                for row_model in rows
                for cell_analyzer, cell in row_model["cells"].items()
                if cell_analyzer == analyzer and cell["supported"]
            )
            if presented != analyzer_total:
                raise ValueError(
                    f"incident categories for {analyzer} do not reconcile: "
                    f"presented {presented} of {analyzer_total} incident records"
                )
        totals["total"] = sum(totals[analyzer] for analyzer in _ANALYZERS)
        return {
            "available": True,
            "rows": rows,
            "totals": totals,
            "notes": (
                "Counts are unique incident records in the selected period, "
                "grouped by analyzer and the harm category recorded when the "
                "incident was created. Related-but-distinct analyzer "
                "categories share a presentation row where their meanings "
                "are compatible (Violence includes Newsletter extreme "
                "violence; Sexual harm / content includes Newsletter sexual "
                "content) and every drill-down preserves the original "
                "analyzer category. Unclassified = historical records with "
                "no stored category; Other is an explicit analyzer "
                "judgment, never a synonym for Unclassified. — marks "
                "categories an analyzer's contract does not define. "
                "Analyzer-detected records, not human-confirmed events."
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
                "(assessment-level, not incident-level); incident-level "
                "category counts for all three analyzers are reported by "
                "the categories section."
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
        helpful = ratings.get("helpful", 0)
        not_helpful = ratings.get("not_helpful", 0)
        submitted = helpful + not_helpful
        return {
            "available": True,
            "ratings": ratings,
            "helpful": helpful,
            "not_helpful": not_helpful,
            # Share of applicable submitted ratings (only helpful /
            # not_helpful exist on the contract) that were helpful —
            # distinct from the cohort response rate below.
            "helpful_share": round(helpful / submitted, 4) if submitted else None,
            "feedback_eligible_sent": eligible,
            "feedback_rated": rated,
            "response_rate": round(rated / eligible, 4) if eligible else None,
            "notes": (
                "Ratings are parent feedback clicks (helpful / not_helpful) "
                "received in the period. Helpful share is helpful ratings "
                "divided by submitted ratings (helpful + not-helpful) — the "
                "opinion of parents who rated, not of all notified parents. "
                "Response rate is a cohort rate: of feedback-enabled "
                "notifications sent (provider-accepted) in the period, the "
                "fraction that received a rating — recent sends may not "
                "have had time to receive one, and only feedback-template "
                "sends can be rated."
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

    async def _monitoring(
        self, session: AsyncSession, bounds: dict[str, Any]
    ) -> dict[str, Any]:
        """Current connected users out of total Guard users.

        Guard users are the monitored children — users with an ACTIVE
        guardian link (consented Guard enrollment). This deliberately
        excludes the system owner/admin account (a guardian, never a
        child) and Waiting-For-Me-only users (connected accounts with no
        guardian link), from BOTH counts. Connectivity is the persisted
        WhatsApp session status (``whatsapp_connections.connection_status``,
        the same source of truth as the Operations Center connection
        summary): a Guard user counts as connected when any of their
        connections has status ``connected``. Current state — independent
        of the selected reporting period.
        """
        row = await self._one(
            session,
            """
            SELECT count(DISTINCT l.child_user_id) AS guard_users,
                   count(DISTINCT l.child_user_id) FILTER (
                       WHERE c.connection_status = 'connected') AS connected_users
              FROM guardian_child_links l
              LEFT JOIN whatsapp_connections c ON c.user_id = l.child_user_id
             WHERE l.status = 'active'
            """,
        )
        guard_users = int(row["guard_users"] or 0)
        connected_users = int(row["connected_users"] or 0)
        if connected_users > guard_users:
            raise ValueError("connected Guard users exceed total Guard users")
        return {
            "available": True,
            "guard_users": guard_users,
            "connected_users": connected_users,
            "disconnected_users": guard_users - connected_users,
            "notes": (
                "Guard users = children with an active guardian link "
                "(consented Guard enrollment) — the system owner/admin "
                "account (a guardian) and Waiting-For-Me-only users are "
                "excluded from both counts. Connected = at least one "
                "WhatsApp connection with persisted session status "
                "'connected'. Current state, independent of the selected "
                "reporting period."
            ),
        }

    async def _cognitive_taxonomy(
        self, session: AsyncSession, bounds: dict[str, Any]
    ) -> dict[str, Any]:
        """The Cognitive Analyzer's actual harm taxonomy (its category
        breakdown) plus the reconciled analysis/situation/harm summary
        for the active cognitive mode.

        Populations — critical for correct counting:

        - **Batch level** (analysis batches, technical failures,
          requires-review batches, extracted situations): the
          ``guard_cognitive`` batch marker rows in the AI usage ledger —
          one marker per analyzed window attempt, including technical
          failures (whose stages ran but whose analysis was never
          persisted). Extracted situations are the per-situation
          identity stage calls (``dual_identity``) summed over markers —
          a per-attempt count.
        - **Situation level**: situations with observed harms are the
          ``H1`` records — the pinned runtime assigns each situation's
          harms sequential ids ``H1..Hn``, so every harm-bearing
          situation contributes exactly one ``H1``. ``without_harms``
          covers only situations whose analysis PERSISTED (completed,
          no detected harms); situations inside technically-failed
          attempts are reported separately as ``unknown`` — their
          analysis never completed, so their harm status is unknown,
          never "no harms". A later successful batch in the same chat
          may have re-analyzed a failed attempt's pending messages
          (counted there as with/without harms — the per-attempt total
          counts both).
        - **Harm level** (severity, likelihood, their correlation): one
          record per assessed harm read from the persisted analysis
          results (Security-mapped rows only), correlated by the
          situation-local harm identifier within its batch — a
          severity-only and a likelihood-only record for the same harm
          id merge into ONE complete harm ONLY in a single-situation
          batch (where the harm id uniquely identifies one harm); in a
          multi-situation batch the same id may belong to different
          situations, so one-sided records stay separate incomplete
          harms. A side that was genuinely never observed stays
          missing (rendered unknown), never fabricated.
        - **Situation-level label axes** (identity/reality/
          communication-mode): each label occurrence in a per-situation
          list counts once — occurrences, not unique situations.
        - **Failure resolution** (``summary.failures``): failed LOGICAL
          OPERATIONS — child + chat analysis batches grouped by their
          ledger ``logical_ref`` — never individual failed attempts.
          Resolution is VERIFIED against the durable per-message
          checkpoint (``messages.guard_processed_at``), never inferred
          from a later successful ledger marker: a failed batch commits
          nothing, so its pending messages stayed pending, and they are
          only marked processed inside a committed analysis. The failed
          attempt at ``last_failed_at`` is resolved iff every message
          of the chat ingested before that failure is now processed —
          a success marker without a commit (the analyzer records its
          marker before the worker commits) or a later successful batch
          that did not cover those messages never resolves it. An
          unresolved operation is ``pending`` while the Guard chat
          state still schedules its analysis and ``terminal`` when
          nothing schedules its reprocessing. The Overview's primary
          technical-failures metric counts only unresolved terminal
          operations; attempt-level history stays in the Operations
          Center.
        - Policy outcomes come from the Operations Center snapshot
          (``ai_costs.cognitive_breakdown``), not from here; this section
          reconciles its own batch counts against the same marker rows.
        """
        since = bounds["since"]
        batches = await self._one(
            session,
            f"""
            SELECT count(*) AS total,
                   count(*) FILTER (WHERE status = 'error') AS technical_failures,
                   count(*) FILTER (
                       WHERE usage_details->>'cognitive_status' = 'requires_review'
                   ) AS requires_review,
                   coalesce(
                       sum((usage_details->'cognitive_calls_by_stage'
                            ->>'{COGNITIVE_SITUATION_STAGE}')::int), 0
                   ) AS situations
              FROM ai_usage_events
             WHERE operation = '{COGNITIVE_BATCH_OPERATION}'
               AND created_at >= :since
            """,
            {"since": since},
        )
        persisted = await self._one(
            session,
            f"""
            SELECT coalesce(
                       sum((a.diagnostics->'cognitive_calls_by_stage'
                            ->>'{COGNITIVE_SITUATION_STAGE}')::int), 0
                   ) AS situations
              FROM guard_simple_assessments a
             WHERE a.created_at >= :since
               AND a.diagnostics->>'cognitive_status' IS NOT NULL
            """,
            {"since": since},
        )
        harm_records = await self._rows(
            session,
            f"""
            SELECT a.id AS assessment_id, item->>'harm_id' AS harm_id,
                   item->>'severity' AS severity, item->>'likelihood' AS likelihood,
                   a.diagnostics->'cognitive_calls_by_stage'
                       ->>'{COGNITIVE_SITUATION_STAGE}' AS batch_situations
              FROM guard_simple_assessments a,
                   jsonb_array_elements(
                       a.diagnostics->'cognitive_harm_assessments') AS item
             WHERE a.created_at >= :since
               AND a.diagnostics->>'cognitive_status' IS NOT NULL
            """,
            {"since": since},
        )

        async def _label_counts(column: str) -> list[dict[str, Any]]:
            return await self._rows(
                session,
                f"""
                SELECT key AS label, sum((value)::int) AS count
                  FROM guard_simple_assessments a,
                       jsonb_each_text(a.diagnostics->'{column}')
                 WHERE a.created_at >= :since
                   AND a.diagnostics->>'cognitive_status' IS NOT NULL
                 GROUP BY key
                 ORDER BY 2 DESC
                """,
                {"since": since},
            )

        harms = _correlate_harm_records(harm_records)
        severity_counts: Counter[str | None] = Counter()
        likelihood_counts: Counter[str | None] = Counter()
        harm_pairs: Counter[tuple[str | None, str | None]] = Counter()
        for record in harms:
            severity_counts[record["severity"]] += 1
            likelihood_counts[record["likelihood"]] += 1
            harm_pairs[(record["severity"], record["likelihood"])] += 1
        total_harms = len(harms)
        complete = sum(
            1
            for record in harms
            if record["severity"] is not None and record["likelihood"] is not None
        )
        missing_severity = sum(1 for record in harms if record["severity"] is None)
        missing_likelihood = sum(1 for record in harms if record["likelihood"] is None)
        total_batches = int(batches["total"] or 0)
        technical_failures = int(batches["technical_failures"] or 0)
        total_situations = int(batches["situations"] or 0)
        persisted_situations = int(persisted["situations"] or 0)
        situations_with_harms = sum(
            1
            for record in harms
            if record["harm_id"] == COGNITIVE_SITUATION_FIRST_HARM_ID
        )
        failure_rows = await self._rows(
            session, _UNRESOLVED_FAILURES_SQL, {"since": since}
        )
        failure_status = Counter(_classify_failure_row(row) for row in failure_rows)
        _validate_harm_labels(harms)

        summary = {
            "batches": {
                "total": total_batches,
                "successful": total_batches - technical_failures,
                "technical_failures": technical_failures,
                "requires_review": int(batches["requires_review"] or 0),
            },
            # Failure resolution counts LOGICAL OPERATIONS (child + chat
            # analysis batches grouped by their ledger logical_ref), never
            # individual failed attempts, and only UNRESOLVED operations
            # are reported (resolved-by-verified-coverage operations are
            # excluded; attempt-level history stays in the Operations
            # Center). An unresolved operation is pending (the worker
            # still schedules its retry) or terminal (nothing schedules
            # its reprocessing).
            "failures": {
                "unresolved": failure_status["pending"] + failure_status["terminal"],
                "pending_retry": failure_status["pending"],
                "terminal": failure_status["terminal"],
            },
            "situations": {
                "total": total_situations,
                "with_harms": situations_with_harms,
                "without_harms": persisted_situations - situations_with_harms,
                "unknown": total_situations - persisted_situations,
            },
            "harms": {
                "total": total_harms,
                "complete": complete,
                "incomplete": total_harms - complete,
                "missing_severity": missing_severity,
                "missing_likelihood": missing_likelihood,
            },
        }
        # Numerical reconciliation — a violation is a section failure,
        # never silently dropped observations.
        if summary["batches"]["successful"] + technical_failures != total_batches:
            raise ValueError("cognitive batch summary does not reconcile")
        if sum(row["failed_attempts"] or 0 for row in failure_rows) != (
            technical_failures
        ):
            raise ValueError("cognitive failure resolution does not reconcile")
        if failure_status["resolved"] + summary["failures"]["unresolved"] != len(
            failure_rows
        ):
            raise ValueError("cognitive failure summary does not reconcile")
        if situations_with_harms > persisted_situations:
            raise ValueError("harm-bearing situations exceed persisted situations")
        if (
            summary["situations"]["with_harms"]
            + summary["situations"]["without_harms"]
            + summary["situations"]["unknown"]
            != total_situations
        ):
            raise ValueError("cognitive situation summary does not reconcile")
        if summary["situations"]["without_harms"] < 0 or (
            summary["situations"]["unknown"] < 0
        ):
            raise ValueError("persisted situations exceed extracted situations")
        if complete + summary["harms"]["incomplete"] != total_harms:
            raise ValueError("cognitive harm summary does not reconcile")
        if sum(harm_pairs.values()) != total_harms:
            raise ValueError("severity x likelihood cells do not sum to harms")
        if sum(severity_counts.values()) != total_harms:
            raise ValueError("severity distribution does not sum to harms")
        if sum(likelihood_counts.values()) != total_harms:
            raise ValueError("likelihood distribution does not sum to harms")

        return {
            "available": True,
            "summary": summary,
            "harm_pairs": [
                {"severity": severity, "likelihood": likelihood, "count": count}
                for (severity, likelihood), count in harm_pairs.items()
            ],
            "severity_counts": [
                {"severity": severity, "count": count}
                for severity, count in severity_counts.items()
            ],
            "likelihood_counts": [
                {"likelihood": likelihood, "count": count}
                for likelihood, count in likelihood_counts.items()
            ],
            "event_role_counts": await _label_counts("cognitive_event_role_counts"),
            "conversation_role_counts": await _label_counts(
                "cognitive_conversation_role_counts"
            ),
            "reality_counts": await _label_counts("cognitive_reality_counts"),
            "communication_mode_counts": await _label_counts(
                "cognitive_communication_mode_counts"
            ),
            # The exact supported values, derived from the pinned runtime
            # schemas — the page renders every supported row (a missing
            # label is a true zero), never an invented category.
            "label_sets": {
                "severity": list(COGNITIVE_SEVERITY_LABELS),
                "likelihood": list(COGNITIVE_LIKELIHOOD_LABELS),
                "event_role": list(COGNITIVE_EVENT_ROLE_LABELS),
                "conversation_role": list(COGNITIVE_CONVERSATION_ROLE_LABELS),
                "reality": list(COGNITIVE_REALITY_LABELS),
                "communication_mode": list(COGNITIVE_COMMUNICATION_MODE_LABELS),
            },
            "notes": (
                "The Cognitive Analyzer's harm taxonomy replaces the legacy "
                "Security/Exposure category breakdown while the cognitive "
                "analyzer is active (cognitive assessments carry no legacy "
                "category; Newsletter categories keep their own reporting). "
                "Severity and likelihood are per-harm labels correlated by "
                "harm identifier within each batch — a split severity-only/"
                "likelihood-only record pair is correlated into one harm only "
                "when the batch analyzed a single situation (where the harm "
                "id is unique); a side that was never observed reports "
                "unknown, never a fabricated value — and unknown is distinct "
                "from the explicit 'uncertain' label (semantic uncertainty). "
                "Analysis batches, situations and harms are distinct "
                "counting units: a batch extracts situations, situations "
                "carry harms, harms carry one severity and one likelihood "
                "assessment. Situations without harms cover only persisted "
                "(completed) analyses; situations inside technically-failed "
                "attempts are reported separately as unknown — their harm "
                "status is unknown, never 'no harms' (a later successful "
                "batch in the same chat may have re-analyzed a failed "
                "attempt's pending messages; the per-attempt situation total "
                "counts both). Identity, reality and communication-mode "
                "labels are per-situation occurrences (a situation may carry "
                "several). Harm counts are deduplicated across the two "
                "mapped assessment rows per batch (Security-mapped rows "
                "only). The frozen deterministic policy combines severity "
                "and likelihood; Echo never recomputes it — policy outcomes "
                "come from the Operations Center snapshot's cognitive "
                "breakdown and count the Cognitive Analyzer's private/group "
                "conversation batches only, while incident records include "
                "every alert stream (security, exposure, newsletter) — "
                "the two are different populations and need not match. "
                "Technical failures count unresolved logical operations "
                "(child + chat batches), never attempts: a failure is "
                "resolved only when every message ingested before it was "
                "covered by committed analyses (verified against the "
                "per-message processing checkpoint — a later successful "
                "ledger marker alone never resolves it, because the "
                "analyzer records its marker before the worker commits). "
                "Pending retries (a retry still scheduled) are "
                "distinguished from terminal ones, and attempt-level "
                "history stays in the Operations Center."
            ),
        }
