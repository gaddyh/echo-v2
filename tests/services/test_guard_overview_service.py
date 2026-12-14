"""Unit tests for the Guard Overview product-reporting service.

Uses the fake-session pattern from test_guard_judges_service: SQL-substring
dispatch, no database. The unique-incident-vs-repeated-assessment semantics
(an ``alerted_incidents`` row per incident record, never per positive
assessment) and the fixed Today/7d/30d/Cumulative window boundaries are
verified at the query level here and end-to-end against Postgres in
tests/persistence/test_postgres_guard_overview.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from echo_v2.services.guard_overview_service import GuardOverviewService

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
        if "total_matching" in sql:
            key = "incident_count"
        elif "ORDER BY i.created_at DESC" in sql:
            key = "incident_list"
        elif "WITH first_sends" in sql:
            key = "latency"
        elif "GROUP BY alert_type" in sql:
            key = "incidents_by_type"
        elif "FROM alerted_incidents" in sql:
            key = "incidents_totals"
        elif "GROUP BY category" in sql:
            key = "exposure_categories"
        elif "guard_simple_assessments" in sql:
            key = "security_positives"
        elif "guard_exposure_assessments" in sql:
            key = "exposure_positives"
        elif "guard_newsletter_assessments" in sql:
            key = "newsletter_positives"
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
) -> tuple[GuardOverviewService, _SessionMaker]:
    maker = _SessionMaker(rows)
    return (
        GuardOverviewService(
            session_factory=maker,  # type: ignore[arg-type]
            clock=lambda: _NOW,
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
    assert result["period"] == "24h"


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
