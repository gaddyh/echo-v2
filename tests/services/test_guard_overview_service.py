"""Unit tests for the Guard Overview product-reporting service.

Uses the fake-session pattern from test_guard_judges_service: SQL-substring
dispatch, no database. The unique-incident-vs-repeated-assessment semantics
(an ``alerted_incidents`` row per incident record, never per positive
assessment), the consolidated incident-category table, and the fixed
Today/7d/30d/Cumulative window boundaries are verified at the query level
here and end-to-end against Postgres in
tests/persistence/test_postgres_guard_overview.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

import pytest

from echo_v2.domain.guard_exposure import ExposureCategory
from echo_v2.domain.guard_newsletter import NewsletterCategory
from echo_v2.domain.guard_simple import SecurityCategory
from echo_v2.services import guard_overview_service
from echo_v2.services.guard_overview_service import (
    GuardOverviewService,
    incident_category_row_models,
)

_NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
_TODAY_SINCE = datetime(2026, 12, 14, 0, 0, 0, tzinfo=timezone.utc)
_WEEK_SINCE = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
_MONTH_SINCE = datetime(2026, 11, 14, 12, 0, 0, tzinfo=timezone.utc)
_PERIOD_SINCE_24H = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)


class _Mappings:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def all(self) -> list[dict[str, Any]]:
        return self._rows

    def one(self) -> dict[str, Any]:
        assert self._rows, "expected exactly one row"
        return self._rows[0]


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _Mappings:
        return _Mappings(self._rows)


_ONE_ROW_DEFAULTS: dict[str, list[dict[str, Any]]] = {
    "incidents_totals": [
        {
            "cumulative_retained": 0,
            "period": 0,
            "today": 0,
            "last_7d": 0,
            "last_30d": 0,
            "open": 0,
            "recurrences": 0,
            "re_notified": 0,
        }
    ],
    "security_positives": [
        {
            "period": 0,
            "today": 0,
            "last_7d": 0,
            "last_30d": 0,
            "cumulative": 0,
        }
    ],
    "exposure_positives": [
        {
            "period": 0,
            "today": 0,
            "last_7d": 0,
            "last_30d": 0,
            "cumulative": 0,
        }
    ],
    "newsletter_positives": [
        {
            "period": 0,
            "today": 0,
            "last_7d": 0,
            "last_30d": 0,
            "cumulative": 0,
        }
    ],
    "feedback_cohort": [{"eligible": 0, "rated": 0}],
    "latency": [{"p50_s": None, "p95_s": None, "notified_incidents": 0}],
    "incident_count": [{"total_matching": 0}],
    "incident_categories": [],
    "cognitive_batches": [
        {
            "total": 0,
            "technical_failures": 0,
            "requires_review": 0,
            "situations": 0,
        }
    ],
    "cognitive_failure_ops": [],
    "cognitive_persisted_situations": [{"situations": 0}],
    "cognitive_harm_records": [],
    "monitoring_totals": [{"guard_users": 0, "connected_users": 0}],
    "incident_assessments": [],
    "incident_messages": [],
    "incident_notifications": [],
    "incident_related": [],
    "incident_reviews": [],
    "cognitive_judgment_rows": [],
    "learning_situation_units": [],
    "learning_incident_units": [],
    "parent_feedback_list": [],
    "parent_feedback_count": [{"total_matching": 0}],
}


class _Session:
    def __init__(self, rows: dict[str, list[dict[str, Any]]]) -> None:
        self.rows = rows
        self.queries: list[str] = []
        self.params: list[dict[str, Any] | None] = []

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.queries.append(sql)
        self.params.append(params)
        if "FROM guard_parent_feedback f" in sql:
            key = (
                "parent_feedback_count"
                if "total_matching" in sql
                else "parent_feedback_list"
            )
        elif "j.guard_type = 'cognitive'" in sql and "ANY(:ids)" in sql:
            key = "cognitive_judgment_rows"
        elif "DISTINCT ON (assessment_id, situation_key)" in sql:
            key = "learning_situation_units"
        elif "assessment_cognitive" in sql:
            key = "learning_incident_units"
        elif "total_matching" in sql:
            key = "incident_count"
        elif "ORDER BY i.created_at DESC" in sql:
            key = "incident_list"
        elif "WHERE i.id = :incident_id" in sql:
            key = "incident_detail_row"
        elif "ANY(:ids)" in sql:
            key = "incident_assessments"
        elif "m.timestamp >= :window_start" in sql:
            key = "incident_messages"
        elif "payload->>'incident_id' = :incident_id" in sql:
            key = "incident_notifications"
        elif "FROM alerted_incidents c" in sql:
            key = "incident_related"
        elif "guard_incident_reviews" in sql:
            key = "incident_reviews"
        elif "WITH first_sends" in sql:
            key = "latency"
        elif "GROUP BY alert_type, category" in sql:
            key = "incident_categories"
        elif "GROUP BY alert_type" in sql:
            key = "incidents_by_type"
        elif "FROM alerted_incidents" in sql:
            key = "incidents_totals"
        elif "jsonb_array_elements" in sql:
            key = "cognitive_harm_records"
        elif "WITH ops AS" in sql:
            key = "cognitive_failure_ops"
        elif "ai_usage_events" in sql:
            key = "cognitive_batches"
        elif "cognitive_calls_by_stage" in sql:
            key = "cognitive_persisted_situations"
        elif "jsonb_each_text" in sql:
            if "cognitive_event_role_counts" in sql:
                key = "cognitive_event_role"
            elif "cognitive_conversation_role_counts" in sql:
                key = "cognitive_conversation_role"
            elif "cognitive_reality_counts" in sql:
                key = "cognitive_reality"
            else:
                key = "cognitive_communication_mode"
        elif "GROUP BY category" in sql:
            key = "exposure_categories"
        elif "guard_simple_assessments" in sql:
            key = "security_positives"
        elif "guard_exposure_assessments" in sql:
            key = "exposure_positives"
        elif "guard_newsletter_assessments" in sql:
            key = "newsletter_positives"
        elif "guardian_child_links" in sql:
            key = "monitoring_totals"
        elif "GROUP BY rating" in sql:
            key = "feedback_ratings"
        elif "LEFT JOIN guard_parent_feedback" in sql:
            key = "feedback_cohort"
        else:
            raise AssertionError(f"unexpected query: {sql}")
        rows = self.rows.get(key)
        if rows is None:
            rows = _ONE_ROW_DEFAULTS.get(key, [])
        return _Result(rows)

    async def rollback(self) -> None:
        pass


class _SessionMaker:
    """Sync-callable factory returning itself as an async context manager."""

    def __init__(self, rows: dict[str, list[dict[str, Any]]]) -> None:
        self.rows = rows
        self.sessions: list[_Session] = []

    def __call__(self) -> _SessionMaker:
        return self

    async def __aenter__(self) -> _Session:
        session = _Session(self.rows)
        self.sessions.append(session)
        return session

    async def __aexit__(self, *args: object) -> None:
        pass


def _service(
    rows: dict[str, list[dict[str, Any]]],
    *,
    analysis_mode: str = "legacy",
) -> tuple[GuardOverviewService, _SessionMaker]:
    maker = _SessionMaker(rows)
    return (
        GuardOverviewService(
            session_factory=maker,  # type: ignore[arg-type]
            clock=lambda: _NOW,
            analysis_mode=analysis_mode,
        ),
        maker,
    )


def _incident_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "cumulative_retained": 0,
        "period": 0,
        "today": 0,
        "last_7d": 0,
        "last_30d": 0,
        "open": 0,
        "recurrences": 0,
        "re_notified": 0,
    }
    row.update(overrides)
    return row


def _positive_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "period": 0,
        "today": 0,
        "last_7d": 0,
        "last_30d": 0,
        "cumulative_retained": 0,
    }
    row.update(overrides)
    return row


def _failure_op(**overrides: Any) -> dict[str, Any]:
    """One failed logical operation row (the failure-resolution query).

    ``resolved`` mirrors the query's coverage verification: every
    message of the chat ingested before the failure is marked processed
    (``messages.guard_processed_at``). A success marker alone never
    sets it."""
    row: dict[str, Any] = {
        "logical_ref": "guard_cognitive:child-1:chat-1@c.us",
        "child_user_id": "child-1",
        "chat_id": "chat-1@c.us",
        "failed_attempts": 1,
        "last_failed_at": _NOW - timedelta(hours=1),
        "resolved": False,
        "retry_scheduled_at": None,
        "retry_reason": None,
        "child_name": "Shay",
        "last_failure_code": "ProviderError",
    }
    row.update(overrides)
    return row


async def test_overview_counts_incident_rows_by_analyzer_with_fixed_windows() -> None:
    service, maker = _service(
        {
            "incidents_totals": [
                _incident_row(
                    cumulative_retained=6,
                    period=3,
                    today=2,
                    last_7d=4,
                    last_30d=5,
                    open=1,
                    recurrences=2,
                    re_notified=1,
                )
            ],
            "incidents_by_type": [
                {
                    "alert_type": "security",
                    **_incident_row(cumulative_retained=3, today=1, open=1),
                },
                {"alert_type": "exposure", **_incident_row(cumulative_retained=2)},
                {"alert_type": "newsletter", **_incident_row(cumulative_retained=1)},
            ],
            "security_positives": [_positive_row(cumulative_retained=9, today=3)],
            "exposure_positives": [_positive_row(cumulative_retained=4)],
            "newsletter_positives": [_positive_row(cumulative_retained=2)],
            "exposure_categories": [
                {
                    "category": "bullying",
                    **_positive_row(today=2, cumulative_retained=3),
                },
                {
                    "category": "violence",
                    **_positive_row(cumulative_retained=1),
                },
            ],
            "feedback_ratings": [
                {"rating": "helpful", "count": 2},
                {"rating": "not_helpful", "count": 1},
            ],
            "feedback_cohort": [{"eligible": 10, "rated": 3}],
            "latency": [{"p50_s": 65.0, "p95_s": 300.0, "notified_incidents": 3}],
        }
    )
    result = await service.overview(period="24h")
    incidents = result["sections"]["incidents"]
    assert incidents["available"] is True
    assert incidents["totals"] == {
        "cumulative_retained": 6,
        "period": 3,
        "today": 2,
        "last_7d": 4,
        "last_30d": 5,
        "open": 1,
        "recurrences": 2,
        "re_notified": 1,
    }
    assert set(incidents["by_type"]) == {"security", "exposure", "newsletter"}
    assert incidents["by_type"]["security"]["cumulative_retained"] == 3
    assessments = result["sections"]["assessments"]
    assert assessments["security"]["cumulative_retained"] == 9
    assert assessments["exposure_categories"]["bullying"]["today"] == 2
    assert assessments["exposure_categories"]["bullying"]["cumulative_retained"] == 3
    assert result["sections"]["feedback"]["response_rate"] == pytest.approx(0.3)
    latency = result["sections"]["latency"]
    assert latency["p50_s"] == 65.0 and latency["p95_s"] == 300.0
    # Window boundaries: UTC calendar day for Today, rolling 7d/30d, period
    # window from the shared period vocabulary.
    params = maker.sessions[0].params
    incident_params = next(
        p for p in params if p and p.get("today_since") == _TODAY_SINCE
    )
    assert incident_params["week_since"] == _WEEK_SINCE
    assert incident_params["month_since"] == _MONTH_SINCE
    assert incident_params["period_since"] == _PERIOD_SINCE_24H


async def test_overview_period_boundary_is_utc_midnight_for_today() -> None:
    service, maker = _service({})
    await service.overview(period="today")
    incident_params = next(
        p
        for p in maker.sessions[0].params
        if p and p.get("today_since") == _TODAY_SINCE
    )
    assert incident_params["period_since"] == _TODAY_SINCE


async def test_overview_invalid_period_falls_back_to_default() -> None:
    service, _maker = _service({})
    result = await service.overview(period="15m")
    assert result["period"] == "all"


async def test_overview_all_time_period_filters_by_epoch() -> None:
    service, maker = _service({"incidents_totals": [_incident_row()]})
    result = await service.overview(period="all")
    assert result["period"] == "all"
    incident_params = next(
        p
        for p in maker.sessions[0].params
        if p and p.get("today_since") == _TODAY_SINCE
    )
    # All time = retained data: the period window starts at the epoch so
    # every retained incident row falls inside it.
    assert incident_params["period_since"] == datetime(1970, 1, 1, tzinfo=timezone.utc)


def test_incident_category_rows_cover_analyzer_contracts() -> None:
    rows = incident_category_row_models()
    labels = [row["label"] for row in rows]
    assert len(rows) == 14
    # "Other" (an explicit analyzer judgment) stays distinct from
    # "Unclassified" (historical null categories).
    assert "Other" in labels and "Unclassified" in labels
    by_label = {row["label"]: row for row in rows}
    # Compatible-but-distinct categories share a presentation row and the
    # original analyzer category is preserved per cell.
    assert by_label["Violence"]["cells"]["newsletter"]["category"] == (
        "extreme_violence"
    )
    assert by_label["Sexual harm / content"]["cells"]["newsletter"]["category"] == (
        "sexual_content"
    )
    assert by_label["Sexual harm / content"]["cells"]["security"]["category"] == (
        "sexual_harm"
    )
    # Unclassified is supported by every analyzer (null categories).
    for analyzer in ("security", "exposure", "newsletter"):
        assert by_label["Unclassified"]["cells"][analyzer] == {
            "supported": True,
            "category": "unclassified",
        }
    # Every analyzer contract category is presented exactly once, and
    # unsupported cells never fabricate a category.
    presented = {analyzer: [] for analyzer in ("security", "exposure", "newsletter")}
    for row in rows:
        for analyzer, cell_data in row["cells"].items():
            if cell_data["supported"]:
                presented[analyzer].append(cell_data["category"])
    for analyzer, enum in (
        ("security", SecurityCategory),
        ("exposure", ExposureCategory),
        ("newsletter", NewsletterCategory),
    ):
        contract = {item.value for item in enum}
        assert set(presented[analyzer]) == contract | {"unclassified"}
        assert len(presented[analyzer]) == len(contract) + 1
    # Newsletter does not support Bullying; Security does not support Scams.
    assert by_label["Bullying"]["cells"]["newsletter"]["supported"] is False
    assert by_label["Scams"]["cells"]["security"]["supported"] is False


def test_incident_category_row_models_reject_drifted_mapping() -> None:
    # A mapping that leaves a contract category unpresented must fail
    # loudly instead of silently under-reporting rows.
    broken = (("bullying", "Bullying", {"security": "bullying"}),)
    with (
        patch.object(guard_overview_service, "_INCIDENT_CATEGORY_ROWS", broken),
        pytest.raises(ValueError, match="not presented by any row"),
    ):
        guard_overview_service.incident_category_row_models()


async def test_overview_categories_aggregate_and_reconcile() -> None:
    service, _maker = _service(
        {
            "incident_categories": [
                {"alert_type": "security", "category": "bullying", "count": 5},
                {"alert_type": "security", "category": "other", "count": 1},
                {"alert_type": "exposure", "category": "bullying", "count": 4},
                {"alert_type": "exposure", "category": None, "count": 5},
                {
                    "alert_type": "newsletter",
                    "category": "extreme_violence",
                    "count": 2,
                },
            ],
        }
    )
    result = await service.overview(period="7d")
    categories = result["sections"]["categories"]
    assert categories["available"] is True
    rows = {row["label"]: row for row in categories["rows"]}
    assert rows["Bullying"]["cells"]["security"]["count"] == 5
    assert rows["Bullying"]["cells"]["exposure"]["count"] == 4
    # Supported with no matching incidents reports a legitimate 0.
    assert rows["Bullying"]["cells"]["security"]["supported"] is True
    # Unsupported analyzers report None (rendered "—"), never 0.
    assert rows["Bullying"]["cells"]["newsletter"] == {
        "supported": False,
        "category": None,
        "count": None,
    }
    # Grouped presentation rows keep the original category per cell.
    assert rows["Violence"]["cells"]["newsletter"]["count"] == 2
    assert rows["Violence"]["cells"]["security"]["count"] == 0
    # Other and Unclassified stay distinct measures.
    assert rows["Other"]["cells"]["security"]["count"] == 1
    assert rows["Unclassified"]["cells"]["exposure"]["count"] == 5
    assert rows["Unclassified"]["total"] == 5
    # Row totals and column totals reconcile with the incident population.
    assert categories["totals"] == {
        "security": 6,
        "exposure": 9,
        "newsletter": 2,
        "total": 17,
    }
    for row in categories["rows"]:
        assert row["total"] == sum(cell["count"] or 0 for cell in row["cells"].values())
    assert (
        sum(row["total"] for row in categories["rows"]) == categories["totals"]["total"]
    )


async def test_overview_categories_unmapped_value_fails_section() -> None:
    service, _maker = _service(
        {
            "incident_categories": [
                {"alert_type": "security", "category": "not_a_category", "count": 3},
            ],
        }
    )
    result = await service.overview(period="7d")
    categories = result["sections"]["categories"]
    # A category value outside the presentation mapping is a reconciliation
    # failure — reported unavailable, never silently dropped.
    assert categories["available"] is False
    assert categories["error"] == "ValueError"
    assert result["sections"]["incidents"]["available"] is True


async def test_overview_counts_incident_rows_never_assessment_rows() -> None:
    service, maker = _service(
        {"incidents_totals": [_incident_row()], "incidents_by_type": []}
    )
    await service.overview()
    incident_queries = [
        q for q in maker.sessions[0].queries if "FROM alerted_incidents" in q
    ]
    assert incident_queries, "incident section must query alerted_incidents"
    for query in incident_queries:
        assert "guard_simple_assessments" not in query
        assert "guard_exposure_assessments" not in query
        assert "guard_newsletter_assessments" not in query
    assessment_queries = [
        q
        for q in maker.sessions[0].queries
        if "guard_simple_assessments" in q
        or "guard_exposure_assessments" in q
        or "guard_newsletter_assessments" in q
    ]
    assert assessment_queries, "assessment positives must be reported separately"
    for query in assessment_queries:
        assert "alerted_incidents" not in query


async def test_overview_zero_eligible_feedback_is_not_a_response_rate() -> None:
    service, _maker = _service(
        {"feedback_cohort": [{"eligible": 0, "rated": 0}], "feedback_ratings": []}
    )
    result = await service.overview()
    feedback = result["sections"]["feedback"]
    assert feedback["available"] is True
    assert feedback["response_rate"] is None
    assert feedback["ratings"] == {}


async def test_overview_latency_null_without_notified_incidents() -> None:
    service, _maker = _service(
        {"latency": [{"p50_s": None, "p95_s": None, "notified_incidents": 0}]}
    )
    result = await service.overview()
    latency = result["sections"]["latency"]
    assert latency["available"] is True
    assert latency["p50_s"] is None and latency["p95_s"] is None
    assert latency["notified_incidents"] == 0


async def test_overview_section_isolation_marks_only_failing_section() -> None:
    class _FailingLatencySession(_Session):
        async def execute(self, statement, params=None):
            if "WITH first_sends" in str(statement):
                raise RuntimeError("latency boom")
            return await super().execute(statement, params)

    class _FailingMaker(_SessionMaker):
        async def __aenter__(self) -> _FailingLatencySession:
            session = _FailingLatencySession(self.rows)
            self.sessions.append(session)
            return session

    maker = _FailingMaker({"incidents_totals": [_incident_row()]})
    service = GuardOverviewService(
        session_factory=maker,  # type: ignore[arg-type]
        clock=lambda: _NOW,
    )
    result = await service.overview()
    assert result["sections"]["latency"] == {
        "available": False,
        "error": "RuntimeError",
    }
    assert result["sections"]["incidents"]["available"] is True


async def test_overview_snapshot_is_cached_until_ttl_expires() -> None:
    service, maker = _service({"incidents_totals": [_incident_row()]})
    first = await service.overview(period="24h")
    second = await service.overview(period="24h")
    assert second is first
    assert len(maker.sessions) == 1


async def test_list_incidents_validates_window_and_applies_filters() -> None:
    service, maker = _service(
        {"incident_list": [], "incident_count": [{"total_matching": 0}]}
    )
    with pytest.raises(ValueError, match="invalid incident window"):
        await service.list_incidents(window="15m")
    await service.list_incidents(
        alert_type="newsletter", status="open", window="today", limit=500
    )
    session = maker.sessions[0]
    assert "i.alert_type = :alert_type" in session.queries[0]
    assert "i.closed_at IS NULL" in session.queries[0]
    assert session.params[0]["alert_type"] == "newsletter"
    assert session.params[0]["since"] == _TODAY_SINCE
    assert session.params[0]["limit"] == 101  # clamped max (100) + lookahead
    assert "ORDER BY i.created_at DESC" in session.queries[0]


async def test_list_incidents_returns_rows_and_total() -> None:
    row = {
        "id": "incident-1",
        "alert_type": "security",
        "child_user_id": "child-1",
        "chat_id": "chat-1",
        "child_name": "Shay",
        "summary": "summary",
        "severity_summary": "summary",
        "created_at": _NOW,
        "last_seen_at": _NOW,
        "closed_at": None,
        "related_incident_id": None,
        "notification_version": 2,
        "assessment_count": 3,
        "evidence_count": 5,
    }
    service, _maker = _service(
        {"incident_list": [row], "incident_count": [{"total_matching": 7}]}
    )
    result = await service.list_incidents(window="all", limit=50)
    assert result["total_matching"] == 7
    assert result["items"][0]["assessment_count"] == 3
    assert result["window"] == "all"
    assert result["since"] is None


async def test_list_incidents_paginates_by_cursor_with_stable_total() -> None:
    rows = [
        {
            "id": "incident-newest",
            "alert_type": "security",
            "child_user_id": "child-1",
            "chat_id": "chat-1",
            "child_name": "Shay",
            "summary": "s",
            "severity_summary": "s",
            "created_at": _NOW,
            "last_seen_at": _NOW,
            "closed_at": None,
            "related_incident_id": None,
            "notification_version": 1,
            "assessment_count": 1,
            "evidence_count": 1,
        },
        {
            "id": "incident-second",
            "alert_type": "security",
            "child_user_id": "child-1",
            "chat_id": "chat-1",
            "child_name": "Shay",
            "summary": "s",
            "severity_summary": "s",
            "created_at": _NOW - timedelta(hours=1),
            "last_seen_at": _NOW,
            "closed_at": None,
            "related_incident_id": None,
            "notification_version": 1,
            "assessment_count": 1,
            "evidence_count": 1,
        },
    ]
    service, maker = _service(
        {"incident_list": rows, "incident_count": [{"total_matching": 7}]}
    )
    result = await service.list_incidents(window="all", limit=1)
    # One extra row is fetched to detect the next page; only the first is
    # returned, and the cursor is the last returned row's keyset.
    assert [item["id"] for item in result["items"]] == ["incident-newest"]
    assert result["next_cursor"] == {"created_at": _NOW, "id": "incident-newest"}
    # total_matching counts the whole filtered set, never rows after the cursor.
    assert result["total_matching"] == 7
    session = maker.sessions[0]
    assert "ORDER BY i.created_at DESC, i.id DESC" in session.queries[0]
    count_sql = next(q for q in session.queries if "total_matching" in q)
    assert "(i.created_at, i.id) <" not in count_sql

    second = await service.list_incidents(
        window="all", limit=1, before_created_at=_NOW, before_id="incident-newest"
    )
    assert second["total_matching"] == 7
    assert (
        "(i.created_at, i.id) < (:before_created_at, :before_id)"
        in maker.sessions[1].queries[0]
    )
    assert maker.sessions[1].params[0]["before_created_at"] == _NOW
    assert maker.sessions[1].params[0]["before_id"] == "incident-newest"


async def test_list_incidents_cursor_requires_both_parts() -> None:
    service, _maker = _service({})
    with pytest.raises(ValueError, match="cursor requires both"):
        await service.list_incidents(before_created_at=_NOW)
    with pytest.raises(ValueError, match="cursor requires both"):
        await service.list_incidents(before_id="incident-1")


async def test_list_incidents_category_filters() -> None:
    service, maker = _service(
        {"incident_list": [], "incident_count": [{"total_matching": 0}]}
    )
    with pytest.raises(ValueError, match="invalid incident category"):
        await service.list_incidents(category="not_a_category")
    with pytest.raises(ValueError, match="invalid incident category group"):
        await service.list_incidents(category_group="not_a_group")
    with pytest.raises(ValueError, match="mutually exclusive"):
        await service.list_incidents(category="bullying", category_group="bullying")
    await service.list_incidents(
        alert_type="security", category="bullying", window="7d"
    )
    session = maker.sessions[0]
    assert "i.category = :category" in session.queries[0]
    assert session.params[0]["category"] == "bullying"
    assert session.params[0]["alert_type"] == "security"


async def test_list_incidents_unclassified_category_filters_nulls() -> None:
    service, maker = _service(
        {"incident_list": [], "incident_count": [{"total_matching": 0}]}
    )
    await service.list_incidents(category="unclassified", window="all")
    session = maker.sessions[0]
    assert "i.category IS NULL" in session.queries[0]
    assert "category" not in session.params[0]


async def test_list_incidents_category_group_expands_analyzer_categories() -> None:
    service, maker = _service(
        {"incident_list": [], "incident_count": [{"total_matching": 0}]}
    )
    await service.list_incidents(category_group="violence", window="all")
    session = maker.sessions[0]
    sql = session.queries[0]
    # The Violence presentation row drills into each analyzer's original
    # category (newsletter groups extreme_violence under Violence).
    assert (
        "(i.alert_type = :group_analyzer_0 AND i.category = :group_category_0)" in sql
    )
    assert (
        "(i.alert_type = :group_analyzer_1 AND i.category = :group_category_1)" in sql
    )
    assert (
        "(i.alert_type = :group_analyzer_2 AND i.category = :group_category_2)" in sql
    )
    assert " OR " in sql
    assert session.params[0]["group_analyzer_0"] == "security"
    assert session.params[0]["group_category_0"] == "violence"
    assert session.params[0]["group_analyzer_2"] == "newsletter"
    assert session.params[0]["group_category_2"] == "extreme_violence"
    count_sql = next(q for q in session.queries if "total_matching" in q)
    assert "i.category IS NULL" not in count_sql


async def test_list_incidents_category_group_nulls_and_empty_cross() -> None:
    service, maker = _service(
        {"incident_list": [], "incident_count": [{"total_matching": 0}]}
    )
    # The Unclassified group filters null categories across analyzers.
    await service.list_incidents(category_group="unclassified", window="all")
    sql = maker.sessions[0].queries[0]
    assert "AND i.category IS NULL)" in sql
    # A group with no cell for the requested analyzer is provably empty.
    await service.list_incidents(alert_type="newsletter", category_group="bullying")
    sql2 = maker.sessions[1].queries[0]
    assert " FALSE" in sql2


async def test_list_incidents_returns_original_category_per_row() -> None:
    row = {
        "id": "incident-1",
        "alert_type": "security",
        "category": "bullying",
        "child_user_id": "child-1",
        "chat_id": "chat-1",
        "child_name": "Shay",
        "summary": "summary",
        "severity_summary": "summary",
        "created_at": _NOW,
        "last_seen_at": _NOW,
        "closed_at": None,
        "related_incident_id": None,
        "notification_version": 1,
        "assessment_count": 1,
        "evidence_count": 1,
    }
    service, _maker = _service(
        {"incident_list": [row], "incident_count": [{"total_matching": 1}]}
    )
    result = await service.list_incidents(window="all", category="bullying")
    assert result["items"][0]["category"] == "bullying"
    assert result["category"] == "bullying"


async def test_overview_feedback_helpful_share_and_response_rate() -> None:
    service, _maker = _service(
        {
            "feedback_ratings": [
                {"rating": "helpful", "count": 2},
                {"rating": "not_helpful", "count": 1},
            ],
            "feedback_cohort": [{"eligible": 10, "rated": 3}],
        }
    )
    result = await service.overview(period="7d")
    feedback = result["sections"]["feedback"]
    assert feedback["helpful"] == 2
    assert feedback["not_helpful"] == 1
    # Helpful share is the share of submitted ratings, distinct from the
    # cohort response rate.
    assert feedback["helpful_share"] == pytest.approx(0.6667)
    assert feedback["response_rate"] == pytest.approx(0.3)


async def test_overview_feedback_zero_ratings_is_not_a_helpful_share() -> None:
    service, _maker = _service({"feedback_cohort": [{"eligible": 0, "rated": 0}]})
    result = await service.overview(period="7d")
    feedback = result["sections"]["feedback"]
    assert feedback["available"] is True
    assert feedback["helpful_share"] is None
    assert feedback["response_rate"] is None
    assert feedback["helpful"] == 0 and feedback["not_helpful"] == 0


# --- Cognitive mode (analyzer-aware taxonomy section) ------------------------


def test_overview_rejects_unknown_analysis_mode() -> None:
    with pytest.raises(ValueError, match="Unsupported analysis mode"):
        GuardOverviewService(session_factory=None, analysis_mode="cog")  # type: ignore[arg-type]


async def test_overview_legacy_mode_has_no_cognitive_section() -> None:
    service, maker = _service({})
    result = await service.overview(period="24h")
    assert "cognitive" not in result["sections"]
    assert result["analysis_mode"] == "legacy"
    # The legacy presentations stay byte-compatible: no taxonomy queries.
    assert all(
        "jsonb_array_elements" not in q for s in maker.sessions for q in s.queries
    )


def _harm(
    assessment_id: str,
    harm_id: str,
    severity: str | None,
    likelihood: str | None,
    batch_situations: int | None = 1,
) -> dict[str, Any]:
    return {
        "assessment_id": assessment_id,
        "harm_id": harm_id,
        "severity": severity,
        "likelihood": likelihood,
        "batch_situations": batch_situations,
    }


def _sorted_none_last(rows: list[dict[str, Any]], *fields: str) -> list[dict[str, Any]]:
    """Sort rows by the given fields, treating None as last (None is not
    comparable to str in Python 3)."""
    return sorted(rows, key=lambda row: tuple(row[f] or "\uffff" for f in fields))


async def test_overview_cognitive_mode_builds_the_reconciled_taxonomy_section() -> None:
    """The cognitive section reconciles three counting units — analysis
    batches, situations and harms — and correlates each harm's severity
    and likelihood by its harm identifier within the batch, merging a
    split severity/likelihood pair only where the batch analyzed a
    single situation (the harm id is unique there).

    Fixture batches (one Security-mapped assessment row per batch):
    - A: 2 situations, one harm (H1 high/evident) — complete.
    - B: 1 situation, H1 persisted as two one-sided records (the
      telemetry correlation artifact — merged here into one complete
      harm) plus a second harm H2 with a missing likelihood.
    - C: 1 situation, H1 with a missing severity.
    - D: 2 situations, no harms.
    - one technical failure whose one extracted situation never
      persisted an analysis (no assessment row at all).
    """
    rows = {
        "cognitive_batches": [
            {
                "total": 5,
                "technical_failures": 1,
                "requires_review": 1,
                "situations": 7,
            }
        ],
        "cognitive_failure_ops": [
            # The failed attempt's pending messages were covered by
            # committed analyses (verified against the per-message
            # checkpoint) — excluded from the Overview failure metric,
            # its situation stays unknown.
            _failure_op(
                failed_attempts=1,
                resolved=True,
            )
        ],
        "cognitive_persisted_situations": [{"situations": 6}],
        "cognitive_harm_records": [
            _harm("A", "H1", "high", "evident", batch_situations=2),
            _harm("B", "H1", "low", None, batch_situations=1),
            _harm("B", "H1", None, "possible", batch_situations=1),
            _harm("B", "H2", "moderate", None, batch_situations=1),
            _harm("C", "H1", None, "evident", batch_situations=1),
        ],
        "cognitive_event_role": [{"label": "target", "count": 3}],
        "cognitive_conversation_role": [{"label": "recipient", "count": 3}],
        "cognitive_reality": [{"label": "occurred", "count": 2}],
        "cognitive_communication_mode": [{"label": "literal", "count": 2}],
    }
    service, maker = _service(rows, analysis_mode="cognitive")
    result = await service.overview(period="24h")
    assert result["analysis_mode"] == "cognitive"
    section = result["sections"]["cognitive"]
    assert section["available"] is True
    summary = section["summary"]
    # Analysis level: total = successful + technical failures.
    assert summary["batches"] == {
        "total": 5,
        "successful": 4,
        "technical_failures": 1,
        "requires_review": 1,
    }
    # Failure resolution counts logical operations, never attempts: the
    # single failed attempt's backlog was verifiably covered by
    # committed analyses, so nothing is unresolved.
    assert summary["failures"] == {
        "unresolved": 0,
        "pending_retry": 0,
        "terminal": 0,
    }
    # Situation level: total = with harms + without harms + unknown. The
    # failed attempt's situation is unknown — never "without harms"
    # (its analysis never completed).
    assert summary["situations"] == {
        "total": 7,
        "with_harms": 3,
        "without_harms": 3,
        "unknown": 1,
    }
    # Harm level: total = complete + incomplete; the split H1 of batch B
    # is correlated into ONE complete harm, never counted twice.
    assert summary["harms"] == {
        "total": 4,
        "complete": 2,
        "incomplete": 2,
        "missing_severity": 1,
        "missing_likelihood": 1,
    }
    # Distributions include the unknown (missing) bucket and reconcile
    # with the matrix and the harm total.
    assert _sorted_none_last(section["severity_counts"], "severity") == [
        {"severity": "high", "count": 1},
        {"severity": "low", "count": 1},
        {"severity": "moderate", "count": 1},
        {"severity": None, "count": 1},
    ]
    assert _sorted_none_last(section["likelihood_counts"], "likelihood") == [
        {"likelihood": "evident", "count": 2},
        {"likelihood": "possible", "count": 1},
        {"likelihood": None, "count": 1},
    ]
    assert _sorted_none_last(section["harm_pairs"], "severity", "likelihood") == [
        {"severity": "high", "likelihood": "evident", "count": 1},
        {"severity": "low", "likelihood": "possible", "count": 1},
        {"severity": "moderate", "likelihood": None, "count": 1},
        {"severity": None, "likelihood": "evident", "count": 1},
    ]
    total_harms = summary["harms"]["total"]
    assert sum(row["count"] for row in section["harm_pairs"]) == total_harms
    assert sum(row["count"] for row in section["severity_counts"]) == total_harms
    assert sum(row["count"] for row in section["likelihood_counts"]) == total_harms
    # Situation-level label occurrences pass through as occurrences.
    assert section["event_role_counts"] == rows["cognitive_event_role"]
    assert section["conversation_role_counts"] == rows["cognitive_conversation_role"]
    assert section["reality_counts"] == rows["cognitive_reality"]
    assert section["communication_mode_counts"] == rows["cognitive_communication_mode"]
    # The exact supported values come from the pinned runtime schemas —
    # every supported row renders (never an invented category).
    assert set(section["label_sets"]) == {
        "severity",
        "likelihood",
        "event_role",
        "conversation_role",
        "reality",
        "communication_mode",
    }
    assert section["label_sets"]["severity"] == [
        "none",
        "low",
        "moderate",
        "high",
        "uncertain",
    ]
    assert section["label_sets"]["event_role"] == [
        "target",
        "actor",
        "participant",
        "witness",
        "uninvolved",
        "unknown",
    ]
    # Deduplication across mapped assessment rows: the taxonomy queries
    # read guard_simple_assessments only (one Security-mapped row per
    # batch) — never guard_exposure_assessments — and every query in the
    # section shares the selected period.
    for session in maker.sessions:
        for query, params in zip(session.queries, session.params, strict=False):
            if (
                "jsonb_array_elements" in query
                or "jsonb_each_text" in query
                or (
                    "cognitive_calls_by_stage" in query
                    and "guard_simple_assessments" in query
                )
            ):
                assert "guard_simple_assessments" in query
                assert "guard_exposure_assessments" not in query
                assert "cognitive_status" in query
            if "ai_usage_events" in query:
                assert "guard_cognitive" in query
            if (
                "jsonb_array_elements" in query
                or "ai_usage_events" in query
                or (
                    "cognitive_calls_by_stage" in query
                    and "guard_simple_assessments" in query
                )
            ):
                assert params == {"since": _PERIOD_SINCE_24H}


async def test_overview_cognitive_summary_survives_batches_without_situations() -> None:
    """Batches with no extracted situations (invalid input, early
    failures) and situations without harms report true zeros — never
    N/A, never fabricated rows."""
    rows = {
        "cognitive_batches": [
            {"total": 3, "technical_failures": 3, "requires_review": 0, "situations": 0}
        ],
        "cognitive_failure_ops": [
            # All three failed attempts belong to one stuck logical
            # operation with no scheduled retry — one terminal failure.
            _failure_op(failed_attempts=3)
        ],
        "cognitive_harm_records": [],
    }
    service, _maker = _service(rows, analysis_mode="cognitive")
    result = await service.overview(period="7d")
    section = result["sections"]["cognitive"]
    assert section["available"] is True
    assert section["summary"]["batches"] == {
        "total": 3,
        "successful": 0,
        "technical_failures": 3,
        "requires_review": 0,
    }
    assert section["summary"]["failures"] == {
        "unresolved": 1,
        "pending_retry": 0,
        "terminal": 1,
    }
    assert section["summary"]["situations"] == {
        "total": 0,
        "with_harms": 0,
        "without_harms": 0,
        "unknown": 0,
    }
    assert section["summary"]["harms"] == {
        "total": 0,
        "complete": 0,
        "incomplete": 0,
        "missing_severity": 0,
        "missing_likelihood": 0,
    }
    assert section["harm_pairs"] == []
    assert section["severity_counts"] == []
    assert section["likelihood_counts"] == []


async def test_overview_cognitive_failed_attempt_situations_are_unknown() -> None:
    """Situations extracted inside a technically-failed attempt never
    count as 'without harms' — their analysis never completed, so their
    harm status is reported separately as unknown."""
    rows = {
        "cognitive_batches": [
            {"total": 2, "technical_failures": 1, "requires_review": 0, "situations": 3}
        ],
        "cognitive_failure_ops": [
            _failure_op(
                retry_scheduled_at=_NOW + timedelta(minutes=5),
                retry_reason="analysis_failure_backoff",
            )
        ],
        "cognitive_persisted_situations": [{"situations": 2}],
        "cognitive_harm_records": [],
    }
    service, _maker = _service(rows, analysis_mode="cognitive")
    result = await service.overview(period="24h")
    section = result["sections"]["cognitive"]
    assert section["available"] is True
    assert section["summary"]["situations"] == {
        "total": 3,
        "with_harms": 0,
        "without_harms": 2,
        "unknown": 1,
    }


async def test_overview_cognitive_explicit_uncertainty_is_not_unknown() -> None:
    """The 'uncertain' label (explicit semantic uncertainty) is a
    distinct severity/likelihood value — never merged into the missing
    (unknown) bucket and never dropped from the distributions."""
    rows = {
        "cognitive_batches": [
            {"total": 1, "technical_failures": 0, "requires_review": 1, "situations": 1}
        ],
        "cognitive_persisted_situations": [{"situations": 1}],
        "cognitive_harm_records": [
            _harm("A", "H1", "uncertain", "uncertain"),
        ],
    }
    service, _maker = _service(rows, analysis_mode="cognitive")
    result = await service.overview(period="30d")
    section = result["sections"]["cognitive"]
    assert section["available"] is True
    assert section["summary"]["situations"] == {
        "total": 1,
        "with_harms": 1,
        "without_harms": 0,
        "unknown": 0,
    }
    assert section["summary"]["harms"] == {
        "total": 1,
        "complete": 1,
        "incomplete": 0,
        "missing_severity": 0,
        "missing_likelihood": 0,
    }
    assert section["severity_counts"] == [{"severity": "uncertain", "count": 1}]
    assert section["likelihood_counts"] == [{"likelihood": "uncertain", "count": 1}]
    assert section["harm_pairs"] == [
        {"severity": "uncertain", "likelihood": "uncertain", "count": 1}
    ]


async def test_overview_cognitive_multi_situation_split_records_stay_incomplete() -> (
    None
):
    """A multi-situation batch may carry the same harm id in different
    situations, so a complementary severity-only/likelihood-only pair is
    NOT correlated — the severity could belong to one situation and the
    likelihood to another. Both records stay separate incomplete harms
    (missing information, never a fabricated pairing)."""
    rows = {
        "cognitive_batches": [
            {"total": 1, "technical_failures": 0, "requires_review": 0, "situations": 2}
        ],
        "cognitive_persisted_situations": [{"situations": 2}],
        "cognitive_harm_records": [
            _harm("A", "H1", "low", None, batch_situations=2),
            _harm("A", "H1", None, "evident", batch_situations=2),
        ],
    }
    service, _maker = _service(rows, analysis_mode="cognitive")
    result = await service.overview(period="all")
    section = result["sections"]["cognitive"]
    assert section["available"] is True
    assert section["summary"]["harms"] == {
        "total": 2,
        "complete": 0,
        "incomplete": 2,
        "missing_severity": 1,
        "missing_likelihood": 1,
    }
    assert _sorted_none_last(section["severity_counts"], "severity") == [
        {"severity": "low", "count": 1},
        {"severity": None, "count": 1},
    ]
    assert _sorted_none_last(section["likelihood_counts"], "likelihood") == [
        {"likelihood": "evident", "count": 1},
        {"likelihood": None, "count": 1},
    ]


async def test_overview_cognitive_drifted_label_fails_section() -> None:
    """A persisted severity outside the pinned runtime contract is drift
    — the section goes unavailable, never silently drops the value."""
    rows = {
        "cognitive_batches": [
            {"total": 1, "technical_failures": 0, "requires_review": 0, "situations": 1}
        ],
        "cognitive_persisted_situations": [{"situations": 1}],
        "cognitive_harm_records": [_harm("A", "H1", "catastrophic", "evident")],
    }
    service, _maker = _service(rows, analysis_mode="cognitive")
    result = await service.overview(period="24h")
    assert result["sections"]["cognitive"] == {
        "available": False,
        "error": "ValueError",
    }
    # The other sections still built.
    assert result["sections"]["incidents"]["available"] is True


async def test_overview_cognitive_section_isolation() -> None:
    class _FailingTaxonomySession(_Session):
        async def execute(self, statement, params=None):
            sql = str(statement)
            if "jsonb_array_elements" in sql:
                raise RuntimeError("taxonomy query failed")
            return await super().execute(statement, params)

    class _FailingMaker(_SessionMaker):
        def __init__(self, rows):
            super().__init__(rows)

        async def __aenter__(self):
            session = _FailingTaxonomySession(self.rows)
            self.sessions.append(session)
            return session

    maker = _FailingMaker({})
    service = GuardOverviewService(
        session_factory=maker,  # type: ignore[arg-type]
        clock=lambda: _NOW,
        analysis_mode="cognitive_shadow",
    )
    result = await service.overview(period="24h")
    assert result["sections"]["cognitive"] == {
        "available": False,
        "error": "RuntimeError",
    }
    # The other sections still built.
    assert result["sections"]["incidents"]["available"] is True


# --- Monitoring (connected Guard users) ---------------------------------------


async def test_overview_monitoring_counts_connected_guard_users() -> None:
    """Connected users out of total Guard users: Guard users are the
    monitored children (active guardian links) — the admin/owner account
    (a guardian) and WFM-only users (no guardian link) are excluded from
    both counts, and connectivity is the persisted session status."""
    service, maker = _service(
        {"monitoring_totals": [{"guard_users": 8, "connected_users": 7}]}
    )
    result = await service.overview(period="24h")
    monitoring = result["sections"]["monitoring"]
    assert monitoring["available"] is True
    assert monitoring["guard_users"] == 8
    assert monitoring["connected_users"] == 7
    assert monitoring["disconnected_users"] == 1
    sql = next(
        query
        for session in maker.sessions
        for query in session.queries
        if "guardian_child_links" in query
    )
    # Population: ACTIVE guardian links only; connected = persisted
    # whatsapp session status 'connected'.
    assert "WHERE l.status = 'active'" in sql
    assert "c.connection_status = 'connected'" in sql
    assert "guardian_child_links l" in sql
    # Current state: the query never binds a reporting window.
    for session in maker.sessions:
        for query, params in zip(session.queries, session.params, strict=False):
            if "guardian_child_links" in query:
                assert params is None or params == {}


async def test_overview_monitoring_fails_loudly_when_connected_exceeds_total() -> None:
    service, _maker = _service(
        {"monitoring_totals": [{"guard_users": 2, "connected_users": 3}]}
    )
    result = await service.overview(period="24h")
    assert result["sections"]["monitoring"] == {
        "available": False,
        "error": "ValueError",
    }


# --- Technical-failure resolution + drill-down --------------------------------


async def test_overview_cognitive_failure_resolution_distinguishes_pending_terminal() -> (
    None
):
    """The failure metric counts unresolved LOGICAL OPERATIONS — a
    resolved operation (its pending messages verifiably covered by
    committed analyses) is excluded, repeated failed attempts of one
    operation count once, and unresolved operations split into pending
    (retry still scheduled) and terminal (nothing schedules the
    reprocessing)."""
    rows = {
        "cognitive_batches": [
            {"total": 9, "technical_failures": 6, "requires_review": 0, "situations": 0}
        ],
        "cognitive_failure_ops": [
            # Three failed attempts, all covered by committed analyses
            # afterwards: resolved, counted once, never as three
            # failures.
            _failure_op(
                logical_ref="guard_cognitive:child-1:chat-1@c.us",
                failed_attempts=3,
                resolved=True,
            ),
            # Unresolved with the worker's failure backoff scheduled.
            _failure_op(
                logical_ref="guard_cognitive:child-2:chat-2@g.us",
                failed_attempts=2,
                retry_scheduled_at=_NOW + timedelta(minutes=5),
                retry_reason="analysis_failure_backoff",
            ),
            # Unresolved with nothing scheduled — terminal.
            _failure_op(
                logical_ref="guard_cognitive:child-3:chat-3@lid",
                failed_attempts=1,
            ),
        ],
        "cognitive_harm_records": [],
    }
    service, _maker = _service(rows, analysis_mode="cognitive")
    result = await service.overview(period="24h")
    section = result["sections"]["cognitive"]
    assert section["available"] is True
    assert section["summary"]["failures"] == {
        "unresolved": 2,
        "pending_retry": 1,
        "terminal": 1,
    }


async def test_overview_cognitive_failure_reconciliation_fails_loudly() -> None:
    """Failed markers that the per-operation query cannot attribute (e.g.
    a marker without a logical_ref) are drift — the section goes
    unavailable instead of silently miscounting the failure metric."""
    rows = {
        "cognitive_batches": [
            {"total": 2, "technical_failures": 2, "requires_review": 0, "situations": 0}
        ],
        "cognitive_failure_ops": [_failure_op(failed_attempts=1)],
        "cognitive_harm_records": [],
    }
    service, _maker = _service(rows, analysis_mode="cognitive")
    result = await service.overview(period="24h")
    assert result["sections"]["cognitive"] == {
        "available": False,
        "error": "ValueError",
    }


async def test_list_technical_failures_matches_the_summary_counts() -> None:
    """Drill-down consistency: the terminal / pending-retry counts on the
    Overview equal the records listed after clicking them (same
    classification, same window), and resolved operations never appear."""
    ops = [
        _failure_op(
            logical_ref="guard_cognitive:child-2:chat-2@g.us",
            failed_attempts=2,
            retry_scheduled_at=_NOW + timedelta(minutes=5),
            retry_reason="analysis_failure_backoff",
        ),
        _failure_op(
            logical_ref="guard_cognitive:child-3:chat-3@lid",
            failed_attempts=1,
        ),
        _failure_op(
            logical_ref="guard_cognitive:child-1:chat-1@c.us",
            failed_attempts=3,
            resolved=True,
        ),
    ]
    service, _maker = _service({"cognitive_failure_ops": ops})
    terminal = await service.list_technical_failures(status="terminal", window="24h")
    assert terminal["total_matching"] == 1
    assert [item["logical_ref"] for item in terminal["items"]] == [
        "guard_cognitive:child-3:chat-3@lid"
    ]
    assert terminal["items"][0]["status"] == "terminal"
    assert terminal["items"][0]["failed_attempts"] == 1
    pending = await service.list_technical_failures(status="pending", window="24h")
    assert pending["total_matching"] == 1
    assert pending["items"][0]["status"] == "pending"
    assert pending["items"][0]["retry_scheduled_at"] == _NOW + timedelta(minutes=5)
    everything = await service.list_technical_failures(window="24h")
    assert everything["total_matching"] == 2
    assert {item["status"] for item in everything["items"]} == {"terminal", "pending"}


async def test_list_technical_failures_paginates_with_a_keyset_cursor() -> None:
    ops = [
        _failure_op(
            logical_ref=f"guard_cognitive:child-1:chat-{index}@c.us",
            last_failed_at=_NOW - timedelta(hours=index + 1),
        )
        for index in range(3)
    ]
    service, _maker = _service({"cognitive_failure_ops": ops})
    first = await service.list_technical_failures(window="7d", limit=2)
    assert first["total_matching"] == 3
    assert [item["logical_ref"] for item in first["items"]] == [
        "guard_cognitive:child-1:chat-0@c.us",
        "guard_cognitive:child-1:chat-1@c.us",
    ]
    assert first["next_cursor"] == {
        "last_failed_at": _NOW - timedelta(hours=2),
        "logical_ref": "guard_cognitive:child-1:chat-1@c.us",
    }
    # total_matching counts the whole filtered set, never rows after the
    # cursor (the incident drill-down convention).
    second = await service.list_technical_failures(
        window="7d",
        limit=2,
        before_last_failed_at=first["next_cursor"]["last_failed_at"],
        before_ref=first["next_cursor"]["logical_ref"],
    )
    assert second["total_matching"] == 3
    assert [item["logical_ref"] for item in second["items"]] == [
        "guard_cognitive:child-1:chat-2@c.us"
    ]
    assert second["next_cursor"] is None


async def test_list_technical_failures_validates_filters() -> None:
    service, _maker = _service({})
    with pytest.raises(ValueError, match="invalid technical-failure window"):
        await service.list_technical_failures(window="15m")
    with pytest.raises(ValueError, match="invalid technical-failure status"):
        await service.list_technical_failures(status="resolved")
    with pytest.raises(ValueError, match="cursor requires both"):
        await service.list_technical_failures(before_ref="guard_cognitive:a:b")


async def test_list_technical_failures_uses_the_selected_window() -> None:
    service, maker = _service({"cognitive_failure_ops": []})
    await service.list_technical_failures(window="7d")
    sql = next(
        query
        for session in maker.sessions
        for query in session.queries
        if "WITH ops AS" in query
    )
    assert "ai_usage_events" in sql
    assert "guard_cognitive" in sql
    for session in maker.sessions:
        for query, params in zip(session.queries, session.params, strict=False):
            if "WITH ops AS" in query:
                assert params == {"since": _NOW - timedelta(days=7)}


def test_failure_resolution_is_verified_against_the_message_checkpoint() -> None:
    """Resolution semantics at the query level: a failed attempt is
    resolved ONLY by verified per-message coverage — every message of
    the chat ingested before the failure (``messages.created_at <=
    last_failed_at``) must be marked processed
    (``guard_processed_at IS NOT NULL``). A later successful ledger
    marker is NEVER consulted: the analyzer writes its marker before
    the worker commits, so an uncommitted or unrelated successful
    invocation must not resolve a failure."""
    sql = guard_overview_service._UNRESOLVED_FAILURES_SQL
    # Resolution reads the per-message checkpoint...
    assert "guard_processed_at IS NULL" in sql
    assert "FROM messages m" in sql
    # ...bounded by ingestion before the failure (a backlog that
    # arrived after the failed attempt never blocks resolution)...
    assert "m.created_at <= o.last_failed_at" in sql
    # ...scoped to the failed operation's chat...
    assert "m.chat_id = split_part(o.logical_ref, ':', 3)" in sql
    # ...and decided by NOT EXISTS (no unprocessed pre-failure message).
    assert "NOT EXISTS" in sql
    # The marker-based heuristic is gone: no last-success comparison
    # and no status-based resolution of the operation.
    assert "last_success_at" not in sql
    assert "e.status <> 'error'" not in sql


async def test_incident_drilldown_count_matches_the_overview_period_count() -> None:
    """Hero drill-down consistency: the overview's period incident count
    and the drill-down's total_matching count the same population (rows
    with created_at >= the same window boundary, no other filters)."""
    service, maker = _service(
        {
            "incidents_totals": [_incident_row(period=4, cumulative_retained=6)],
            "incident_list": [],
            "incident_count": [{"total_matching": 4}],
        }
    )
    result = await service.overview(period="24h")
    hero_count = result["sections"]["incidents"]["totals"]["period"]
    drilldown = await service.list_incidents(window="24h")
    assert hero_count == drilldown["total_matching"] == 4
    totals_sql = next(
        query
        for session in maker.sessions
        for query in session.queries
        if "FROM alerted_incidents" in query and "GROUP BY" not in query
    )
    list_sql = next(
        query
        for session in maker.sessions
        for query in session.queries
        if "total_matching" in query
    )
    assert "created_at >= :period_since" in totals_sql
    assert "i.created_at >= :since" in list_sql
    # The hero drill-down carries no extra filters — the same population
    # the overview count aggregated.
    assert "i.alert_type = :alert_type" not in list_sql
    assert "i.closed_at IS NULL" not in list_sql
    assert "i.category = :category" not in list_sql


# --- Incident detail (single-incident drill-down) -----------------------------


def _incident_detail_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "inc-1",
        "alert_type": "security",
        "category": "bullying",
        "child_user_id": "child-1",
        "chat_id": "chat-1@c.us",
        "child_name": "Shay",
        "chat_name": "Best friends",
        "summary": "summary",
        "severity_summary": "summary",
        "created_at": _NOW - timedelta(hours=2),
        "last_seen_at": _NOW - timedelta(hours=1),
        "closed_at": None,
        "related_incident_id": None,
        "notification_version": 1,
        "assessment_ids": ["assessment-1"],
        "evidence_message_ids": ["m2"],
    }
    row.update(overrides)
    return row


async def test_incident_detail_returns_stored_messages_reasoning_and_notification() -> (
    None
):
    """The single-incident drill-down renders the STORED conversation
    (chronological messages with senders, timestamps and text; evidence
    highlighted), the analyzer reasoning and detected harms from the
    linked assessments, and the parent notification with its rendered
    template copy."""
    window_start = _NOW - timedelta(hours=3)
    window_end = _NOW - timedelta(hours=1, minutes=30)
    rows = {
        "incident_detail_row": [_incident_detail_row()],
        "incident_assessments": [
            {
                "id": "assessment-1",
                "created_at": _NOW - timedelta(hours=1, minutes=45),
                "parent_should_know": True,
                "child_role": "target",
                "category": "bullying",
                "summary": "Bullying messages detected",
                "reason": "Repeated insults directed at the child",
                "window_start": window_start,
                "window_end": window_end,
                "evidence_message_ids": ["m2"],
                "input_message_ids": ["m1", "m2", "m3"],
                "model": "gpt-6-luna",
                "prompt_version": "cognitive-v1-hebrew-draft",
                "cognitive_status": "ready",
                "cognitive_policy_decision": "alert",
                "cognitive_harms": [
                    {
                        "harm_id": "H1",
                        "severity": "high",
                        "likelihood": "evident",
                    }
                ],
            }
        ],
        "incident_messages": [
            {
                "id": "m1",
                "sender_name": "Peer",
                "sender_id": "peer-1",
                "direction": "inbound",
                "timestamp": _NOW - timedelta(hours=2, minutes=50),
                "created_at": _NOW - timedelta(hours=2, minutes=49),
                "message_type": "text",
                "text": "context message",
            },
            {
                "id": "m2",
                "sender_name": "Peer",
                "sender_id": "peer-1",
                "direction": "inbound",
                "timestamp": _NOW - timedelta(hours=2, minutes=40),
                "created_at": _NOW - timedelta(hours=2, minutes=39),
                "message_type": "text",
                "text": "evidence message",
            },
        ],
        "incident_notifications": [
            {
                "id": "action-1",
                "guardian_user_id": "guardian-1",
                "status": "succeeded",
                "execute_at_utc": _NOW - timedelta(hours=1, minutes=40),
                "executed_at": _NOW - timedelta(hours=1, minutes=39),
                "created_at": _NOW - timedelta(hours=1, minutes=44),
                "error": None,
                "kind": "guard_parent_attention",
                "template_name": "guard_parent_attention",
                "template_language": "he",
                "template_body_params": ["Shay", "Bullying messages detected"],
                "provider_message_id": "wamid.XYZ",
            }
        ],
        "incident_related": [
            {
                "id": "inc-1",
                "alert_type": "security",
                "category": "bullying",
                "created_at": _NOW - timedelta(hours=2),
                "last_seen_at": _NOW - timedelta(hours=1),
                "closed_at": None,
                "notification_version": 1,
                "related_incident_id": None,
                "summary": "summary",
            },
            {
                "id": "inc-recurrence",
                "alert_type": "security",
                "category": "bullying",
                "created_at": _NOW - timedelta(minutes=30),
                "last_seen_at": _NOW - timedelta(minutes=30),
                "closed_at": None,
                "notification_version": 1,
                "related_incident_id": "inc-1",
                "summary": "recurrence summary",
            },
        ],
        "incident_reviews": [
            {
                "id": "review-1",
                "assessment_id": "assessment-1",
                "verdict": "correct_alert_needs_improvement",
                "ground_truth": {
                    "decision": True,
                    "category": "bullying",
                    "child_role": None,
                    "source": "incident_review",
                },
                "corrections": {
                    "severity": "high",
                    "expected_policy_decision": "alert",
                },
                "feedback_text": "Right call, wrong severity framing",
                "reviewer_user_id": "admin-1",
                "reviewed_at": _NOW - timedelta(minutes=10),
                "history_events": 2,
            }
        ],
    }
    service, maker = _service(rows)
    detail = await service.incident_detail(incident_id="inc-1")
    assert detail is not None
    incident = detail["incident"]
    assert incident["open"] is True
    assert incident["child_name"] == "Shay"
    assert incident["chat_name"] == "Best friends"
    assert "assessment_ids" not in incident and "evidence_message_ids" not in incident
    # Stored messages, chronological, evidence flagged.
    assert [m["id"] for m in detail["messages"]] == ["m1", "m2"]
    assert [m["evidence"] for m in detail["messages"]] == [False, True]
    assert detail["messages"][0]["text"] == "context message"
    assert detail["messages"][1]["sender_name"] == "Peer"
    # Reasoning and detected harms from the linked assessment.
    assessment = detail["assessments"][0]
    assert assessment["summary"] == "Bullying messages detected"
    assert assessment["cognitive_policy_decision"] == "alert"
    assert assessment["cognitive_harms"] == [
        {"harm_id": "H1", "severity": "high", "likelihood": "evident"}
    ]
    assert assessment["evidence_count"] == 1 and assessment["input_count"] == 3
    # The parent notification with its rendered copy.
    notification = detail["notifications"][0]
    assert notification["template_body_params"] == [
        "Shay",
        "Bullying messages detected",
    ]
    assert notification["provider_message_id"] == "wamid.XYZ"
    # Escalation history: the incident itself plus its linked recurrence.
    assert [row["id"] for row in detail["related_incidents"]] == [
        "inc-1",
        "inc-recurrence",
    ]
    # The operator review state: latest per assessment with the
    # preserved-history count.
    review = detail["reviews"][0]
    assert review["assessment_id"] == "assessment-1"
    assert review["verdict"] == "correct_alert_needs_improvement"
    assert review["history_events"] == 2
    assert review["corrections"]["severity"] == "high"
    # The conversation window is the assessment's analysis window (the
    # window the analyzer saw) — never reconstructed.
    for session in maker.sessions:
        for query, params in zip(session.queries, session.params, strict=False):
            if "FROM messages m" in query:
                assert params == {
                    "child_user_id": "child-1",
                    "chat_id": "chat-1@c.us",
                    "window_start": window_start,
                    "window_end": window_end,
                }


async def test_incident_detail_reads_the_stream_specific_assessment_table() -> None:
    """Newsletter incidents read the Newsletter assessment table;
    Cognitive (Security-stream) incidents read the Security table with
    their cognitive diagnostics."""
    service, maker = _service(
        {
            "incident_detail_row": [
                _incident_detail_row(
                    alert_type="newsletter",
                    category="dangerous_challenge",
                    assessment_ids=["nl-1"],
                )
            ]
        }
    )
    detail = await service.incident_detail(incident_id="inc-1")
    assert detail is not None
    assessment_sql = next(
        query
        for session in maker.sessions
        for query in session.queries
        if "ANY(:ids)" in query
    )
    assert "guard_newsletter_assessments" in assessment_sql
    assert "guard_simple_assessments" not in assessment_sql


async def test_incident_detail_window_falls_back_without_assessments() -> None:
    """When no assessment rows survive, the conversation window falls
    back to a range around the incident's own timestamps."""
    service, maker = _service(
        {
            "incident_detail_row": [
                _incident_detail_row(assessment_ids=[], evidence_message_ids=[])
            ]
        }
    )
    detail = await service.incident_detail(incident_id="inc-1")
    assert detail is not None
    assert detail["assessments"] == []
    for session in maker.sessions:
        for params in session.params:
            if isinstance(params, dict) and "window_start" in params:
                assert params["window_start"] == _NOW - timedelta(hours=26)
                assert params["window_end"] == _NOW


async def test_incident_detail_missing_returns_none() -> None:
    service, _maker = _service({"incident_detail_row": []})
    assert await service.incident_detail(incident_id="nope") is None


def _situation_review_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "evaluation_id": "eval-1",
        "human_verdict": "both_incorrect",
        "ground_truth": {"decision": "no_alert"},
        "reviewer_user_id": "reviewer-1",
        "reviewed_at": _NOW - timedelta(hours=1),
        "assessment_id": "assessment-1",
        "situation_key": "S1",
        "analyzer_output": {"analyzer_situation_decision": "alert"},
        "judge_result": {"final_judgment": "no_alert"},
        "child_user_id": "child-1",
        "is_group": False,
        "child_name": "Shay",
    }
    row.update(overrides)
    return row


def _incident_review_unit_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "review_event_id": "review-event-1",
        "incident_id": "incident-1",
        "assessment_id": "assessment-9",
        "guard_type": "security",
        "verdict": "correct_alert",
        "ground_truth": {"decision": True},
        "corrections": {},
        "reviewer_user_id": "reviewer-1",
        "reviewed_at": _NOW - timedelta(hours=2),
        "alert_type": "security",
        "child_user_id": "child-1",
        "assessment_cognitive": True,
        "child_name": "Shay",
    }
    row.update(overrides)
    return row


async def test_learning_section_summarizes_and_reconciles() -> None:
    """The learning section counts deduplicated review units with
    exact classification reconciliation, and historical
    Security/Exposure incident reviews stay out of the cognitive-mode
    population."""
    rows = {
        "learning_situation_units": [
            # Confirmed false positive with two stage corrections
            # (severity + final) on one situation.
            _situation_review_row(
                ground_truth={
                    "decision": "no_alert",
                    "stage_corrections": [
                        {
                            "stage": "severity",
                            "harm_id": "H1",
                            "expected": {"harm_severity": "low"},
                        },
                        {"stage": "final", "expected": {"decision": "no_alert"}},
                    ],
                }
            ),
            # Confirmed false negative: analyzer no_alert, human alert.
            _situation_review_row(
                evaluation_id="eval-2",
                assessment_id="assessment-2",
                situation_key="S1",
                human_verdict="both_incorrect",
                ground_truth={
                    "decision": "alert",
                    "stage_corrections": [
                        {
                            "stage": "severity",
                            "harm_id": "H1",
                            "expected": {"harm_severity": "high"},
                        }
                    ],
                },
                analyzer_output={"analyzer_situation_decision": "no_alert"},
                judge_result={"final_judgment": "alert"},
                reviewed_at=_NOW - timedelta(minutes=30),
            ),
            # Confirmed correct: analyzer endorsement.
            _situation_review_row(
                evaluation_id="eval-3",
                assessment_id="assessment-3",
                situation_key="S2",
                human_verdict="analyzer_correct",
                ground_truth=None,
                analyzer_output={"analyzer_situation_decision": "review"},
                judge_result={"final_judgment": "review"},
                reviewed_at=_NOW - timedelta(minutes=10),
            ),
        ],
        "learning_incident_units": [
            # A cognitive incident review: false positive.
            _incident_review_unit_row(verdict="false_positive"),
            # A newsletter incident review: confirmed correct.
            _incident_review_unit_row(
                review_event_id="review-event-2",
                incident_id="incident-2",
                assessment_id="assessment-10",
                verdict="correct_alert",
                alert_type="newsletter",
                assessment_cognitive=False,
                corrections={"expected_policy_decision": "alert"},
            ),
            # A legacy security incident review: EXCLUDED from the
            # cognitive-mode learning population (historical isolation).
            _incident_review_unit_row(
                review_event_id="review-event-3",
                incident_id="incident-3",
                assessment_id="assessment-11",
                verdict="false_positive",
                alert_type="security",
                assessment_cognitive=False,
            ),
        ],
    }
    service, _maker = _service(rows, analysis_mode="cognitive")
    result = await service.overview(period="24h")
    learning = result["sections"]["learning"]
    assert learning["available"] is True
    summary = learning["human_summary"]
    # Situation-level counts cover ONLY the situation units; the
    # batch-level incident reviews are a separate group.
    assert summary["reviewed_situations"] == 3
    assert summary["confirmed_correct"] == 1
    assert summary["confirmed_false_positives"] == 1
    assert summary["confirmed_false_negatives"] == 1
    assert summary["insufficient_information"] == 0
    assert summary["incident_reviews"] == 2
    assert summary["incident_alerts_confirmed"] == 1
    assert summary["incident_false_positives"] == 1
    assert summary["units_with_stage_corrections"] == 2
    assert summary["by_source"] == {"cognitive_judge": 3, "incident_review": 2}
    stages = {row["stage"]: row for row in learning["stage_corrections"]}
    assert set(stages) == {
        "identity",
        "reality",
        "mode",
        "harm_identification",
        "severity",
        "likelihood",
        "evidence",
        "final",
    }
    assert stages["severity"]["situations"] == 2
    assert stages["final"]["situations"] == 1
    assert stages["identity"]["situations"] == 0


async def test_learning_section_deduplicates_repeated_reviews() -> None:
    """Repeated reviews of the same situation (history edits, re-judged
    situations) count once — the latest review wins, exactly like the
    candidate latest-label semantics."""
    rows = {
        "learning_situation_units": [
            # Two rows for the same (assessment, situation): the LATEST
            # review (false positive) is the current classification.
            _situation_review_row(
                human_verdict="analyzer_correct",
                ground_truth=None,
                reviewed_at=_NOW - timedelta(hours=3),
            ),
            _situation_review_row(reviewed_at=_NOW - timedelta(hours=1)),
        ]
    }
    service, _maker = _service(rows, analysis_mode="cognitive")
    result = await service.overview(period="24h")
    summary = result["sections"]["learning"]["human_summary"]
    assert summary["reviewed_situations"] == 1
    assert summary["confirmed_false_positives"] == 1
    assert summary["confirmed_correct"] == 0


async def test_learning_section_absent_in_legacy_mode() -> None:
    service, _maker = _service({}, analysis_mode="legacy")
    result = await service.overview(period="24h")
    assert "learning" not in result["sections"]


async def test_list_human_feedback_matches_the_summary_counts() -> None:
    """Every chip count equals its drill-down total by construction —
    the same unit derivation behind both."""
    situation_rows = [
        _situation_review_row(),
        _situation_review_row(
            evaluation_id="eval-2",
            assessment_id="assessment-2",
            situation_key="S1",
            human_verdict="analyzer_correct",
            ground_truth=None,
            reviewed_at=_NOW - timedelta(minutes=30),
        ),
    ]
    incident_rows = [
        _incident_review_unit_row(verdict="false_positive"),
    ]
    service, _maker = _service(
        {
            "learning_situation_units": situation_rows,
            "learning_incident_units": incident_rows,
        },
        analysis_mode="cognitive",
    )
    result = await service.overview(period="24h")
    summary = result["sections"]["learning"]["human_summary"]

    # Situation-level counts drill into the situation-level listing —
    # batch-level incident reviews never inflate them.
    situations_only = await service.list_human_feedback(level="situation", window="24h")
    assert situations_only["total_matching"] == summary["reviewed_situations"]
    incidents_only = await service.list_human_feedback(level="incident", window="24h")
    assert incidents_only["total_matching"] == summary["incident_reviews"]
    fp = await service.list_human_feedback(
        classification="confirmed_false_positive", window="24h"
    )
    assert fp["total_matching"] == summary["confirmed_false_positives"]
    incident_fp = await service.list_human_feedback(
        classification="incident_false_positive", window="24h"
    )
    assert incident_fp["total_matching"] == summary["incident_false_positives"]
    correct = await service.list_human_feedback(
        classification="confirmed_correct", window="24h"
    )
    assert correct["total_matching"] == summary["confirmed_correct"]
    by_source = await service.list_human_feedback(
        source="incident_review", window="24h"
    )
    assert by_source["total_matching"] == summary["by_source"]["incident_review"]
    # The stage drill-down lists exactly the situations with a stage
    # correction at that stage.
    severity = await service.list_human_feedback(stage="severity", window="24h")
    assert severity["total_matching"] == 0
    any_stage = await service.list_human_feedback(stage="any", window="24h")
    assert any_stage["total_matching"] == summary["units_with_stage_corrections"]
    # Invalid filters are rejected.
    with pytest.raises(ValueError, match="invalid classification"):
        await service.list_human_feedback(classification="confirmed_great")
    with pytest.raises(ValueError, match="invalid feedback stage"):
        await service.list_human_feedback(stage="discovery")
    with pytest.raises(ValueError, match="invalid feedback level"):
        await service.list_human_feedback(level="batch")
    with pytest.raises(ValueError, match="cursor requires"):
        await service.list_human_feedback(before_reviewed_at=_NOW, before_unit_id=None)


async def test_list_human_feedback_carries_investigation_links() -> None:
    """Situation units open the Cognitive Judge panel; incident units
    open the incident panel — the shared investigation surfaces."""
    service, _maker = _service(
        {
            "learning_situation_units": [_situation_review_row()],
            "learning_incident_units": [_incident_review_unit_row()],
        },
        analysis_mode="cognitive",
    )
    result = await service.list_human_feedback(window="all")
    by_unit = {item["unit_id"]: item for item in result["items"]}
    situation = by_unit["assessment-1:S1"]
    assert situation["evaluation_id"] == "eval-1"
    assert situation["incident_id"] is None
    assert situation["stage_corrections"] is None
    incident = by_unit["incident-1:assessment-9"]
    assert incident["incident_id"] == "incident-1"
    assert incident["evaluation_id"] is None
    assert incident["analyzer_decision"] == "alert"


async def test_list_parent_feedback_resolves_incidents_and_filters() -> None:
    rows = {
        "parent_feedback_list": [
            {
                "notification_action_id": "action-1",
                "guardian_user_id": "guardian-1",
                "child_user_id": "child-1",
                "guard_type": "security",
                "assessment_id": "assessment-1",
                "rating": "not_helpful",
                "created_at": _NOW - timedelta(hours=1),
                "guardian_name": "Parent",
                "child_name": "Shay",
                "incident_id": "incident-1",
            },
            {
                "notification_action_id": "action-2",
                "guardian_user_id": "guardian-1",
                "child_user_id": "child-1",
                "guard_type": "newsletter",
                "assessment_id": None,
                "rating": "helpful",
                "created_at": _NOW - timedelta(hours=2),
                "guardian_name": "Parent",
                "child_name": "Shay",
                "incident_id": None,
            },
        ],
        "parent_feedback_count": [{"total_matching": 2}],
    }
    service, _maker = _service(rows, analysis_mode="cognitive")
    result = await service.list_parent_feedback(window="24h")
    assert result["total_matching"] == 2
    assert [item["rating"] for item in result["items"]] == [
        "not_helpful",
        "helpful",
    ]
    negative = await service.list_parent_feedback(rating="not_helpful", window="24h")
    assert negative["total_matching"] == 2  # count comes from the fixture
    assert [item["rating"] for item in negative["items"]] == ["not_helpful"]
    # The rating filter is bound to BOTH the page query and the count
    # query (the fake session records the parameters verbatim).
    for session in _maker.sessions:
        for params in session.params:
            if isinstance(params, dict) and params.get("rating") is not None:
                assert params["rating"] == "not_helpful"
    # The incident link rides the notification action's payload — the
    # parent feedback drill-down reuses the incident investigation.
    assert result["items"][0]["incident_id"] == "incident-1"
    with pytest.raises(ValueError, match="invalid parent-feedback rating"):
        await service.list_parent_feedback(rating="maybe")
    with pytest.raises(ValueError, match="invalid parent-feedback window"):
        await service.list_parent_feedback(window="last-year")


async def test_learning_multiple_sources_same_assessment_stay_distinct() -> None:
    """A situation review and an incident review of the SAME assessment
    are distinct review units (situation granularity vs the incident's
    batch-level review — incidents persist no situation key), both
    listed, never merged and never dropped."""
    rows = {
        "learning_situation_units": [
            _situation_review_row(assessment_id="assessment-1")
        ],
        "learning_incident_units": [
            _incident_review_unit_row(
                assessment_id="assessment-1",
                verdict="false_positive",
                corrections={"expected_policy_decision": "no_alert"},
            )
        ],
    }
    service, maker = _service(rows, analysis_mode="cognitive")
    result = await service.overview(period="24h")
    summary = result["sections"]["learning"]["human_summary"]
    # Two units — one situation, one incident — counted SEPARATELY: no
    # double-counting, no merging of granularities, and the incident
    # review never inflates the reviewed-situations count.
    assert summary["reviewed_situations"] == 1
    assert summary["incident_reviews"] == 1
    assert summary["incident_false_positives"] == 1
    assert summary["by_source"] == {"cognitive_judge": 1, "incident_review": 1}
    units = await service.list_human_feedback(window="24h")
    assert sorted(item["unit_id"] for item in units["items"]) == [
        "assessment-1:S1",
        "incident-1:assessment-1",
    ]
    # The incident-review unit carries the cognitive stage corrections
    # from its structured review fields.
    incident_unit = next(item for item in units["items"] if item["kind"] == "incident")
    assert incident_unit["stage_corrections"] == {
        "final": [{"expected": {"decision": "no_alert"}}]
    }
    # Reporting-period consistency: the window flows to BOTH unit
    # queries (the drill-down and the summary share the period).
    for session in maker.sessions:
        for params in session.params:
            if isinstance(params, dict) and "since" in params:
                assert params["since"] == _NOW - timedelta(hours=24)
    # Quality-metric isolation: the human-feedback unit derivation (the
    # correctness signals) never touches the representative sampling
    # frame (PPI stays blind-label-only) and never reads parent
    # feedback — parent ratings are usefulness, not correctness.
    for session in maker.sessions:
        for query in session.queries:
            if "DISTINCT ON (assessment_id, situation_key)" in query or (
                "assessment_cognitive" in query
            ):
                assert "guard_review_samples" not in query
                assert "guard_parent_feedback" not in query


async def test_list_human_feedback_paginates_by_cursor() -> None:
    rows = {
        "learning_situation_units": [
            _situation_review_row(
                evaluation_id=f"eval-{index}",
                situation_key=f"S{index}",
                reviewed_at=_NOW - timedelta(minutes=index),
            )
            for index in range(3)
        ]
    }
    service, _maker = _service(rows, analysis_mode="cognitive")
    first = await service.list_human_feedback(window="all", limit=2)
    assert first["total_matching"] == 3
    assert [item["evaluation_id"] for item in first["items"]] == [
        "eval-0",
        "eval-1",
    ]
    assert first["next_cursor"] is not None
    second = await service.list_human_feedback(
        window="all",
        limit=2,
        before_reviewed_at=first["next_cursor"]["reviewed_at"],
        before_unit_id=first["next_cursor"]["unit_id"],
    )
    assert [item["evaluation_id"] for item in second["items"]] == ["eval-2"]
    assert second["next_cursor"] is None
    with pytest.raises(ValueError, match="invalid feedback source"):
        await service.list_human_feedback(source="parent")
    with pytest.raises(ValueError, match="invalid human-feedback window"):
        await service.list_human_feedback(window="last-year")


async def test_list_parent_feedback_paginates_by_cursor() -> None:
    def _row(index: int) -> dict[str, Any]:
        return {
            "notification_action_id": f"action-{index}",
            "guardian_user_id": "guardian-1",
            "child_user_id": "child-1",
            "guard_type": "security",
            "assessment_id": None,
            "rating": "helpful",
            "created_at": _NOW - timedelta(minutes=index),
            "guardian_name": "Parent",
            "child_name": "Shay",
            "incident_id": None,
        }

    service, _maker = _service(
        {"parent_feedback_list": [_row(index) for index in range(3)]},
        analysis_mode="cognitive",
    )
    first = await service.list_parent_feedback(window="all", limit=2)
    assert [item["notification_action_id"] for item in first["items"]] == [
        "action-0",
        "action-1",
    ]
    assert first["next_cursor"] is not None
    second = await service.list_parent_feedback(
        window="all",
        limit=2,
        before_created_at=first["next_cursor"]["created_at"],
        before_key=first["next_cursor"]["key"],
    )
    assert [item["notification_action_id"] for item in second["items"]] == ["action-2"]
    assert second["next_cursor"] is None
    with pytest.raises(ValueError, match="cursor requires"):
        await service.list_parent_feedback(before_created_at=_NOW, before_key=None)


async def test_learning_unit_dedup_and_missing_decisions() -> None:
    """Out-of-order rows resolve to the latest review (the Python dedup
    keeps the maximum reviewed_at), and a situation whose analyzer
    output carries no situation decision classifies as insufficient
    information — never a forced confirmation."""
    rows = {
        "learning_situation_units": [
            # Older review listed first (out of order).
            _situation_review_row(reviewed_at=_NOW - timedelta(hours=5)),
            # The newer review wins for the same unit.
            _situation_review_row(
                human_verdict="analyzer_correct",
                ground_truth=None,
                reviewed_at=_NOW - timedelta(hours=1),
            ),
            # An analyzer endorsement without a persisted situation
            # decision on the analyzer output.
            _situation_review_row(
                evaluation_id="eval-x",
                assessment_id="assessment-x",
                situation_key="S9",
                human_verdict="analyzer_correct",
                ground_truth=None,
                analyzer_output={},
                judge_result={},
            ),
        ],
        "learning_incident_units": [
            # Older incident review listed first (out of order).
            _incident_review_unit_row(reviewed_at=_NOW - timedelta(hours=4)),
            _incident_review_unit_row(
                verdict="false_positive", reviewed_at=_NOW - timedelta(hours=2)
            ),
        ],
    }
    service, _maker = _service(rows, analysis_mode="cognitive")
    result = await service.overview(period="24h")
    summary = result["sections"]["learning"]["human_summary"]
    # Two situation units (the newest review wins per unit — the two
    # same-unit rows collapse) plus one batch-level incident review,
    # counted separately; the missing-decision situation classifies as
    # insufficient information.
    assert summary["reviewed_situations"] == 2
    assert summary["incident_reviews"] == 1
    # The newest review of the deduplicated unit (analyzer_correct)
    # wins: one confirmation, no stale false positive.
    assert summary["confirmed_correct"] == 1
    assert summary["confirmed_false_positives"] == 0
    assert summary["insufficient_information"] == 1
    units = await service.list_human_feedback(window="24h")
    by_unit = {item["unit_id"]: item for item in units["items"]}
    assert by_unit["assessment-x:S9"]["classification"] == "insufficient_information"
    assert by_unit["assessment-x:S9"]["analyzer_decision"] is None
    assert by_unit["incident-1:assessment-9"]["verdict"] == "false_positive"


async def test_cognitive_metric_drilldown_counts_and_historical_unknowns() -> None:
    service, _ = _service({}, analysis_mode="cognitive")
    markers = [
        {
            "id": "error",
            "ledger_status": "error",
            "status": "unresolved",
            "policy_decision": "unresolved",
            "situations": 2,
        },
        {
            "id": "review",
            "ledger_status": "ok",
            "status": "requires_review",
            "policy_decision": "review",
            "situations": 2,
        },
        {
            "id": "alert",
            "ledger_status": "ok",
            "status": "ready",
            "policy_decision": "alert",
            "situations": 1,
        },
        {
            "id": "no_alert",
            "ledger_status": "ok",
            "status": "ready",
            "policy_decision": "no_alert",
            "situations": 1,
        },
    ]
    with (
        patch.object(
            service,
            "_rows",
            side_effect=lambda _session, sql, _params: (
                markers if "FROM ai_usage_events" in sql else []
            ),
        ),
        patch.object(service, "_one", return_value={"situations": 3}),
    ):
        counts = {
            "batches_total": 4,
            "batches_successful": 3,
            "situations_total": 6,
            "situations_unknown": 3,
            "policy_review": 1,
            "policy_alert": 1,
            "policy_no_alert": 1,
        }
        for metric, count in counts.items():
            result = await service.list_cognitive_metric(metric=metric, window="24h")
            assert result["total_matching"] == count
        unknown = await service.list_cognitive_metric(
            metric="situations_unknown", window="24h"
        )
        assert unknown["evidence_count"] == 2
        assert unknown["items"][0]["id"] == "error"
        assert unknown["note"]
        page = await service.list_cognitive_metric(
            metric="batches_total", window="24h", limit=1, offset=1
        )
        assert page["total_matching"] == 4
        assert page["items"][0]["id"] == "review"
        assert page["next_offset"] == 2


async def test_cognitive_metric_drilldown_uses_same_harm_correlation() -> None:
    service, _ = _service({}, analysis_mode="cognitive")
    assessments = [
        {
            "assessment_id": "a",
            "situations": 1,
            "harm_records": [
                {"harm_id": "H1", "severity": "high", "likelihood": None},
                {"harm_id": "H1", "severity": None, "likelihood": "evident"},
            ],
        },
        {
            "assessment_id": "b",
            "situations": 2,
            "harm_records": [
                {"harm_id": "H1", "severity": "uncertain", "likelihood": None},
            ],
        },
    ]
    links = [
        {
            "assessment_id": "a",
            "evaluation_id": "eval-1",
            "situation_key": "S1",
            "incident_id": None,
        }
    ]
    with patch.object(
        service,
        "_rows",
        side_effect=lambda _session, sql, _params: (
            links if "latest_judges" in sql else assessments
        ),
    ):
        for metric, count in {
            "harms_total": 2,
            "harms_complete": 1,
            "harms_incomplete": 1,
            "situations_with_harms": 2,
            "situations_without_harms": 1,
        }.items():
            result = await service.list_cognitive_metric(metric=metric, window="24h")
            assert result["total_matching"] == count
        incomplete = await service.list_cognitive_metric(
            metric="harms_incomplete", window="24h"
        )
        assert incomplete["items"][0]["severity"] == "uncertain"
        assert incomplete["items"][0]["likelihood"] is None
        assert incomplete["items"][0]["review_links"] == []
        complete = await service.list_cognitive_metric(
            metric="harms_complete", window="24h"
        )
        assert complete["items"][0]["review_links"] == links
    with pytest.raises(ValueError, match="invalid cognitive metric"):
        await service.list_cognitive_metric(metric="bad", window="24h")
    with pytest.raises(ValueError, match="invalid cognitive window"):
        await service.list_cognitive_metric(metric="harms_total", window="bad")
