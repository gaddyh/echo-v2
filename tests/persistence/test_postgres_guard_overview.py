"""Postgres integration tests for the Guard Overview service.

Verifies the product-reporting semantics end-to-end against a migrated
testcontainer database: unique incident records vs repeated positive
assessments, analyzer breakdown including Newsletter, exposure category
counts, fixed Today/7d/30d/Cumulative window boundaries (UTC calendar day
vs rolling windows), notification-status semantics for feedback cohorts,
incident-to-notification latency, and zero-vs-unavailable states.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from echo_v2.services.guard_overview_service import GuardOverviewService

pytestmark = pytest.mark.asyncio

# Fixed clock: Monday 2026-12-14 12:00 UTC. Today (UTC) starts at
# 2026-12-14 00:00; the 24h period starts at 2026-12-13 12:00.
NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)


async def _exec(session_factory, sql: str, params: dict | None = None) -> None:
    async with session_factory() as session:
        await session.execute(text(sql), params or {})
        await session.commit()


async def _insert_user(session_factory, phone: str, first_name: str) -> str:
    user_id = uuid.uuid4()
    await _exec(
        session_factory,
        "INSERT INTO users (id, phone_number, first_name) VALUES (:id, :phone, :name)",
        {"id": user_id, "phone": phone, "name": first_name},
    )
    return str(user_id)


async def _insert_connection(
    session_factory, user_id: str, status: str = "connected"
) -> str:
    conn_id = uuid.uuid4()
    await _exec(
        session_factory,
        """
        INSERT INTO whatsapp_connections (
            id, user_id, provider, provider_connection_id, credentials,
            webhook_token_hash, connection_status)
        VALUES (:id, :user_id, 'waha', :pcid, :cred, :hash, :status)
        """,
        {
            "id": conn_id,
            "user_id": user_id,
            "pcid": f"echo-{uuid.uuid4()}",
            "cred": b"x",
            "hash": b"y",
            "status": status,
        },
    )
    return str(conn_id)


async def _insert_incident(
    session_factory,
    *,
    incident_id: str,
    child: str,
    alert_type: str,
    created_at: datetime,
    closed_at: datetime | None = None,
    related_incident_id: str | None = None,
    notification_version: int = 1,
    assessment_ids: list[str] | None = None,
    evidence_ids: list[str] | None = None,
    category: str | None = None,
) -> None:
    await _exec(
        session_factory,
        """
        INSERT INTO alerted_incidents (id, child_user_id, chat_id, alert_type,
            category, summary, severity_summary, notified_severity_summary,
            evidence_message_ids, assessment_ids, last_seen_at, closed_at,
            related_incident_id, notification_version, created_at, updated_at)
        VALUES (:id, :child, :chat, :alert_type, :category, 'summary',
                'summary', 'summary', CAST(:evidence AS jsonb),
                CAST(:assessments AS jsonb), :at, :closed, :related, :version,
                :at, :at)
        """,
        {
            "id": incident_id,
            "child": child,
            "chat": "c@c.us",
            "alert_type": alert_type,
            "category": category,
            "evidence": json.dumps(evidence_ids or []),
            "assessments": json.dumps(assessment_ids or []),
            "at": created_at,
            "closed": closed_at,
            "related": related_incident_id,
            "version": notification_version,
        },
    )


def _service(session_factory) -> GuardOverviewService:
    return GuardOverviewService(session_factory=session_factory, clock=lambda: NOW)


async def test_incident_counts_are_unique_records_not_assessments(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory, "+972500000101", "Shay")
    conn = await _insert_connection(session_factory, child)

    # Two positive assessments today are merged into ONE open incident
    # (SAME match): the tracker keeps one record with both assessment ids.
    await _insert_incident(
        session_factory,
        incident_id="inc-open",
        child=child,
        alert_type="security",
        created_at=NOW - timedelta(hours=2),
        assessment_ids=[
            "11111111-1111-1111-1111-111111111111",
            "22222222-2222-2222-2222-222222222222",
        ],
        evidence_ids=["m1", "m2", "m3"],
    )
    # Escalation: same row re-notified (no new incident record).
    await _insert_incident(
        session_factory,
        incident_id="inc-escalated",
        child=child,
        alert_type="security",
        created_at=NOW - timedelta(days=3),
        notification_version=2,
    )
    # A recurrence is a NEW linked row (created after the 30d window's
    # parent, both outside the rolling windows but inside cumulative).
    await _insert_incident(
        session_factory,
        incident_id="inc-old",
        child=child,
        alert_type="security",
        created_at=NOW - timedelta(days=40),
        closed_at=NOW - timedelta(days=39),
    )
    await _insert_incident(
        session_factory,
        incident_id="inc-recurrence",
        child=child,
        alert_type="security",
        created_at=NOW - timedelta(days=35),
        closed_at=NOW - timedelta(days=34),
        related_incident_id="inc-old",
    )
    # One exposure incident (independent stream, closed) and one newsletter
    # incident: the by-analyzer breakdown must include all three types.
    await _insert_incident(
        session_factory,
        incident_id="inc-exposure",
        child=child,
        alert_type="exposure",
        created_at=NOW - timedelta(days=10),
        closed_at=NOW - timedelta(days=9),
    )
    await _insert_incident(
        session_factory,
        incident_id="inc-newsletter",
        child=child,
        alert_type="newsletter",
        created_at=NOW - timedelta(days=5),
    )
    # Boundary case: yesterday 11:00 — inside 7d/30d/cumulative, outside
    # Today (UTC midnight) and outside the 24h period (starts 12:00).
    await _insert_incident(
        session_factory,
        incident_id="inc-boundary",
        child=child,
        alert_type="security",
        created_at=NOW - timedelta(days=1, hours=1),
    )

    # Assessments: repeated positives must NOT inflate incident counts.
    await _exec(
        session_factory,
        """
        INSERT INTO guard_simple_assessments (id, child_user_id, connection_id,
            chat_id, chat_type, timezone, window_start, window_end,
            parent_should_know, child_role, summary, reason,
            evidence_message_ids, input_message_ids, model, prompt_version,
            analyzer_version, diagnostics, created_at)
        VALUES ('11111111-1111-1111-1111-111111111111', :child, :conn,
                'c@c.us', 'private', 'Asia/Jerusalem', :ws, :we, TRUE,
                'target', 's', 'r', '["m1"]', '[]', 'gpt-5.6-luna', 'pv',
                'av', '{}', :today),
               ('22222222-2222-2222-2222-222222222222', :child, :conn,
                'c@c.us', 'private', 'Asia/Jerusalem', :ws, :we, TRUE,
                'target', 's', 'r', '["m2","m3"]', '[]', 'gpt-5.6-luna',
                'pv', 'av', '{}', :today),
               (gen_random_uuid(), :child, :conn, 'c@c.us', 'private',
                'Asia/Jerusalem', :ws, :we, FALSE, 'target', 's', 'r', '[]',
                '[]', 'gpt-5.6-luna', 'pv', 'av', '{}', :today),
               (gen_random_uuid(), :child, :conn, 'c@c.us', 'private',
                'Asia/Jerusalem', :ws, :we, TRUE, 'target', 's', 'r', '[]',
                '[]', 'gpt-5.6-luna', 'pv', 'av', '{}', :week),
               (gen_random_uuid(), :child, :conn, 'c@c.us', 'private',
                'Asia/Jerusalem', :ws, :we, TRUE, 'target', 's', 'r', '[]',
                '[]', 'gpt-5.6-luna', 'pv', 'av', '{}', :month)
        """,
        {
            "child": child,
            "conn": conn,
            "ws": NOW - timedelta(hours=3),
            "we": NOW - timedelta(hours=2),
            "today": NOW - timedelta(hours=2),
            "week": NOW - timedelta(days=6),
            "month": NOW - timedelta(days=31),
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
                '[]', '[]', 'gpt-5.6-luna', 'pv', 'av', :today),
               (gen_random_uuid(), :child, :conn, 'g@g.us', 'group',
                'Asia/Jerusalem', :ws, :we, 2, TRUE, 'violence', 's', 'r',
                '[]', '[]', 'gpt-5.6-luna', 'pv', 'av', :week8),
               (gen_random_uuid(), :child, :conn, 'g@g.us', 'group',
                'Asia/Jerusalem', :ws, :we, 3, FALSE, NULL, 's', 'r',
                '[]', '[]', 'gpt-5.6-luna', 'pv', 'av', :today)
        """,
        {
            "child": child,
            "conn": conn,
            "ws": NOW - timedelta(hours=3),
            "we": NOW - timedelta(hours=2),
            "today": NOW - timedelta(hours=2),
            "week8": NOW - timedelta(days=8),
        },
    )

    service = _service(session_factory)
    result = await service.overview(period="24h")

    incidents = result["sections"]["incidents"]
    assert incidents["available"] is True
    assert incidents["totals"] == {
        "cumulative_retained": 7,
        "period": 1,
        "today": 1,
        "last_7d": 4,
        "last_30d": 5,
        "open": 4,
        "recurrences": 1,
        "re_notified": 1,
    }
    assert incidents["by_type"]["security"]["cumulative_retained"] == 5
    assert incidents["by_type"]["exposure"]["cumulative_retained"] == 1
    assert incidents["by_type"]["newsletter"]["cumulative_retained"] == 1
    assert incidents["by_type"]["security"]["today"] == 1
    assert incidents["by_type"]["security"]["last_7d"] == 3
    assert incidents["by_type"]["security"]["last_30d"] == 3

    assessments = result["sections"]["assessments"]
    assert assessments["available"] is True
    # Two positive assessments today merged into one incident: positives
    # show 2, incidents show 1 — the two measures stay distinct.
    assert assessments["security"]["today"] == 2
    assert assessments["security"]["last_7d"] == 3
    assert assessments["security"]["last_30d"] == 3
    assert assessments["security"]["cumulative_retained"] == 4
    assert assessments["exposure"]["today"] == 1
    assert assessments["exposure"]["cumulative_retained"] == 2
    assert assessments["exposure_categories"]["bullying"] == {
        "period": 1,
        "today": 1,
        "last_7d": 1,
        "last_30d": 1,
        "cumulative_retained": 1,
    }
    assert assessments["exposure_categories"]["violence"]["cumulative_retained"] == 1
    assert assessments["exposure_categories"]["violence"]["last_30d"] == 1
    assert assessments["exposure_categories"]["violence"]["last_7d"] == 0
    assert assessments["newsletter"]["cumulative_retained"] == 0

    # Drill-down: today's security incidents are exactly the one record.
    listed = await service.list_incidents(alert_type="security", window="today")
    assert [item["id"] for item in listed["items"]] == ["inc-open"]
    assert listed["total_matching"] == 1
    assert listed["items"][0]["child_name"] == "Shay"
    assert listed["items"][0]["assessment_count"] == 2
    assert listed["items"][0]["evidence_count"] == 3
    # Drill-down: all retained incidents, newest first.
    all_listed = await service.list_incidents(window="all")
    assert all_listed["total_matching"] == 7
    assert [item["id"] for item in all_listed["items"]] == [
        "inc-open",
        "inc-boundary",
        "inc-escalated",
        "inc-newsletter",
        "inc-exposure",
        "inc-recurrence",
        "inc-old",
    ]
    # Drill-down: open-only status filter.
    open_listed = await service.list_incidents(status="open", window="all")
    assert sorted(item["id"] for item in open_listed["items"]) == [
        "inc-boundary",
        "inc-escalated",
        "inc-newsletter",
        "inc-open",
    ]


async def test_empty_database_returns_legitimate_zero_not_unavailable(
    session_factory, clean_db
) -> None:
    service = _service(session_factory)
    result = await service.overview(period="7d")
    incidents = result["sections"]["incidents"]
    assert incidents["available"] is True
    assert incidents["totals"]["cumulative_retained"] == 0
    assert incidents["totals"]["today"] == 0
    assert incidents["by_type"] == {}
    assessments = result["sections"]["assessments"]
    assert assessments["security"]["cumulative_retained"] == 0
    assert assessments["exposure_categories"] == {}
    # No feedback-enabled sends: the response rate is unavailable (None),
    # never a fabricated 0%.
    feedback = result["sections"]["feedback"]
    assert feedback["available"] is True
    assert feedback["response_rate"] is None
    assert feedback["feedback_eligible_sent"] == 0
    latency = result["sections"]["latency"]
    assert latency["available"] is True
    assert latency["p50_s"] is None and latency["p95_s"] is None
    assert latency["notified_incidents"] == 0


async def test_feedback_cohort_and_incident_notification_latency(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory, "+972500000102", "Dana")
    guardian = await _insert_user(session_factory, "+972500000103", "Parent")
    # One incident created 2h ago; its notification was provider-accepted
    # 30 minutes later (latency 1800s).
    await _insert_incident(
        session_factory,
        incident_id="inc-latency",
        child=child,
        alert_type="security",
        created_at=NOW - timedelta(hours=2),
    )

    def _action(
        action_id: str,
        *,
        kind: str,
        status: str,
        result: str | None,
        incident_id: str,
        feedback_enabled: bool,
        executed: bool,
    ) -> dict[str, object]:
        return {
            "id": action_id,
            "guardian": guardian,
            "kind": kind,
            "status": status,
            "result": result,
            "incident_id": incident_id,
            "feedback_enabled": feedback_enabled,
            "executed": executed,
        }

    rows = [
        # Two feedback-enabled sent notifications; one is rated helpful.
        _action(
            "aaaaaaaa-0000-0000-0000-000000000001",
            kind="guard_parent_attention",
            status="succeeded",
            result='{"sent": true, "provider_message_id": "wamid.1"}',
            incident_id="inc-latency",
            feedback_enabled=True,
            executed=True,
        ),
        _action(
            "aaaaaaaa-0000-0000-0000-000000000002",
            kind="guard_parent_attention",
            status="succeeded",
            result='{"sent": true, "provider_message_id": "wamid.2"}',
            incident_id="other-incident",
            feedback_enabled=True,
            executed=True,
        ),
        # A non-feedback-enabled send: excluded from the cohort denominator.
        _action(
            "aaaaaaaa-0000-0000-0000-000000000003",
            kind="guard_exposure_alert",
            status="succeeded",
            result='{"sent": true, "provider_message_id": "wamid.3"}',
            incident_id="other-incident",
            feedback_enabled=False,
            executed=True,
        ),
        # Pending and failed notifications keep their own labels.
        _action(
            "aaaaaaaa-0000-0000-0000-000000000004",
            kind="guard_newsletter_alert",
            status="pending",
            result=None,
            incident_id="other-incident",
            feedback_enabled=True,
            executed=False,
        ),
        _action(
            "aaaaaaaa-0000-0000-0000-000000000005",
            kind="guard_parent_attention",
            status="failed",
            result=None,
            incident_id="other-incident",
            feedback_enabled=True,
            executed=False,
        ),
    ]
    for row in rows:
        payload: dict[str, object] = {
            "kind": row["kind"],
            "chat_id": "+972500000103",
            "child_user_id": child,
            "incident_id": row["incident_id"],
        }
        if row["feedback_enabled"]:
            payload["guard_feedback_enabled"] = True
        await _exec(
            session_factory,
            """
            INSERT INTO scheduled_actions (id, user_id, type, execute_at_utc,
                timezone, status, payload, result, created_at, updated_at,
                executed_at)
            VALUES (:id, :guardian, 'send_bot_message', :execute_at, 'UTC',
                    :status, CAST(:payload AS jsonb), CAST(:result AS jsonb),
                    :created, :created, :executed)
            """,
            {
                "id": row["id"],
                "guardian": row["guardian"],
                "execute_at": NOW - timedelta(hours=2),
                "status": row["status"],
                "payload": json.dumps(payload),
                "result": row["result"],
                "created": NOW - timedelta(hours=1, minutes=50),
                "executed": (NOW - timedelta(minutes=90) if row["executed"] else None),
            },
        )
    # The helpful rating on the first feedback-enabled send.
    await _exec(
        session_factory,
        """
        INSERT INTO guard_parent_feedback (notification_action_id,
            guardian_user_id, child_user_id, guard_type, rating,
            inbound_message_id, created_at, updated_at)
        VALUES ('aaaaaaaa-0000-0000-0000-000000000001', :guardian, :child,
                'security', 'helpful', 'inbound-1', :at, :at)
        """,
        {"guardian": guardian, "child": child, "at": NOW - timedelta(minutes=30)},
    )

    service = _service(session_factory)
    result = await service.overview(period="24h")

    feedback = result["sections"]["feedback"]
    assert feedback["available"] is True
    assert feedback["ratings"] == {"helpful": 1}
    assert feedback["helpful"] == 1 and feedback["not_helpful"] == 0
    # Helpful share: 100% of the one submitted rating.
    assert feedback["helpful_share"] == 1.0
    # Cohort: 2 feedback-enabled provider-accepted sends, 1 rated.
    assert feedback["feedback_eligible_sent"] == 2
    assert feedback["feedback_rated"] == 1
    assert feedback["response_rate"] == 0.5

    latency = result["sections"]["latency"]
    assert latency["available"] is True
    assert latency["notified_incidents"] == 1
    assert latency["p50_s"] == pytest.approx(1800.0)
    assert latency["p95_s"] == pytest.approx(1800.0)


async def test_category_table_counts_unique_incidents_and_reconciles(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory, "+972500000105", "Tali")
    conn = await _insert_connection(session_factory, child)
    # Two positive assessments (SAME match) merged into ONE security
    # bullying incident: the category table must count 1 record, not 2.
    await _insert_incident(
        session_factory,
        incident_id="inc-bullying",
        child=child,
        alert_type="security",
        created_at=NOW - timedelta(hours=2),
        category="bullying",
        assessment_ids=[
            "11111111-1111-1111-1111-111111111111",
            "22222222-2222-2222-2222-222222222222",
        ],
    )
    await _exec(
        session_factory,
        """
        INSERT INTO guard_simple_assessments (id, child_user_id, connection_id,
            chat_id, chat_type, timezone, window_start, window_end,
            parent_should_know, child_role, summary, reason,
            evidence_message_ids, input_message_ids, model, prompt_version,
            analyzer_version, diagnostics, category, created_at)
        VALUES ('11111111-1111-1111-1111-111111111111', :child, :conn,
                'c@c.us', 'private', 'Asia/Jerusalem', :ws, :we, TRUE,
                'target', 's', 'r', '["m1"]', '[]', 'gpt-5.6-luna', 'pv',
                'av', '{}', 'bullying', :at),
               ('22222222-2222-2222-2222-222222222222', :child, :conn,
                'c@c.us', 'private', 'Asia/Jerusalem', :ws, :we, TRUE,
                'target', 's', 'r', '["m2"]', '[]', 'gpt-5.6-luna', 'pv',
                'av', '{}', 'bullying', :at)
        """,
        {
            "child": child,
            "conn": conn,
            "ws": NOW - timedelta(hours=3),
            "we": NOW - timedelta(hours=2),
            "at": NOW - timedelta(hours=2),
        },
    )
    # Other analyzer/category combinations across periods.
    await _insert_incident(
        session_factory,
        incident_id="inc-exposure-bullying",
        child=child,
        alert_type="exposure",
        created_at=NOW - timedelta(days=3),
        category="bullying",
    )
    await _insert_incident(
        session_factory,
        incident_id="inc-newsletter-violence",
        child=child,
        alert_type="newsletter",
        created_at=NOW - timedelta(days=4),
        category="extreme_violence",
    )
    # Other (explicit analyzer judgment) vs Unclassified (historical null).
    await _insert_incident(
        session_factory,
        incident_id="inc-security-other",
        child=child,
        alert_type="security",
        created_at=NOW - timedelta(days=5),
        category="other",
    )
    await _insert_incident(
        session_factory,
        incident_id="inc-historical-null",
        child=child,
        alert_type="security",
        created_at=NOW - timedelta(days=40),
        closed_at=NOW - timedelta(days=39),
    )
    await _insert_incident(
        session_factory,
        incident_id="inc-newsletter-null",
        child=child,
        alert_type="newsletter",
        created_at=NOW - timedelta(days=6),
    )

    service = _service(session_factory)
    result = await service.overview(period="all")

    categories = result["sections"]["categories"]
    assert categories["available"] is True
    rows = {row["label"]: row for row in categories["rows"]}

    # Unique incident records, never repeated-assessment inflation.
    assert rows["Bullying"]["cells"]["security"]["count"] == 1
    assert rows["Bullying"]["cells"]["exposure"]["count"] == 1
    assert rows["Bullying"]["cells"]["newsletter"]["supported"] is False
    assert rows["Bullying"]["cells"]["newsletter"]["count"] is None
    # Grouped presentation: newsletter extreme_violence presents as Violence.
    assert rows["Violence"]["cells"]["newsletter"]["count"] == 1
    # Other and Unclassified stay distinct.
    assert rows["Other"]["cells"]["security"]["count"] == 1
    assert rows["Other"]["total"] == 1
    assert rows["Unclassified"]["cells"]["security"]["count"] == 1
    assert rows["Unclassified"]["cells"]["newsletter"]["count"] == 1
    assert rows["Unclassified"]["total"] == 2
    # Supported categories with zero incidents report 0, not N/A.
    assert rows["Coercion"]["cells"]["security"]["count"] == 0
    assert rows["Coercion"]["cells"]["security"]["supported"] is True
    # Column totals reconcile with the incident population.
    assert categories["totals"] == {
        "security": 3,
        "exposure": 1,
        "newsletter": 2,
        "total": 6,
    }
    for row in categories["rows"]:
        assert row["total"] == sum(cell["count"] or 0 for cell in row["cells"].values())

    # Rolling period: only the last-7-days incidents remain.
    rolling = await service.overview(period="7d")
    rolling_rows = {
        row["label"]: row for row in rolling["sections"]["categories"]["rows"]
    }
    assert rolling_rows["Bullying"]["cells"]["security"]["count"] == 1
    assert rolling_rows["Bullying"]["cells"]["exposure"]["count"] == 1
    assert rolling_rows["Violence"]["cells"]["newsletter"]["count"] == 1
    assert rolling_rows["Other"]["cells"]["security"]["count"] == 1
    assert rolling_rows["Unclassified"]["cells"]["security"]["count"] == 0
    assert rolling_rows["Unclassified"]["cells"]["newsletter"]["count"] == 1
    assert rolling["sections"]["categories"]["totals"] == {
        "security": 2,
        "exposure": 1,
        "newsletter": 2,
        "total": 5,
    }

    # Drill-down: analyzer + original category + period preserved.
    bullying = await service.list_incidents(
        alert_type="security", category="bullying", window="all"
    )
    assert [item["id"] for item in bullying["items"]] == ["inc-bullying"]
    assert bullying["items"][0]["category"] == "bullying"
    # Drill-down: the Violence group expands to the newsletter category.
    violence = await service.list_incidents(category_group="violence", window="all")
    assert [item["id"] for item in violence["items"]] == ["inc-newsletter-violence"]
    # Drill-down: Unclassified filters historical null categories.
    unclassified = await service.list_incidents(category="unclassified", window="all")
    assert sorted(item["id"] for item in unclassified["items"]) == [
        "inc-historical-null",
        "inc-newsletter-null",
    ]
    # Drill-down: rolling window excludes the 40-day-old unclassified record.
    unclassified_7d = await service.list_incidents(category="unclassified", window="7d")
    assert [item["id"] for item in unclassified_7d["items"]] == ["inc-newsletter-null"]


async def test_incident_drilldown_paginates_beyond_one_page(
    session_factory, clean_db
) -> None:
    child = await _insert_user(session_factory, "+972500000104", "Roni")
    # Five incidents with distinct creation times (ties broken by id DESC).
    for index in range(5):
        await _insert_incident(
            session_factory,
            incident_id=f"inc-page-{index}",
            child=child,
            alert_type="security",
            created_at=NOW - timedelta(hours=index),
        )
    service = _service(session_factory)
    first = await service.list_incidents(window="all", limit=2)
    assert [item["id"] for item in first["items"]] == ["inc-page-0", "inc-page-1"]
    assert first["next_cursor"] is not None
    assert first["total_matching"] == 5  # whole set, not rows after the cursor

    second = await service.list_incidents(
        window="all",
        limit=2,
        before_created_at=first["next_cursor"]["created_at"],
        before_id=first["next_cursor"]["id"],
    )
    assert [item["id"] for item in second["items"]] == ["inc-page-2", "inc-page-3"]
    assert second["total_matching"] == 5

    third = await service.list_incidents(
        window="all",
        limit=2,
        before_created_at=second["next_cursor"]["created_at"],
        before_id=second["next_cursor"]["id"],
    )
    assert [item["id"] for item in third["items"]] == ["inc-page-4"]
    assert third["next_cursor"] is None
    seen = {item["id"] for page in (first, second, third) for item in page["items"]}
    assert seen == {f"inc-page-{index}" for index in range(5)}


# --- Cognitive mode: reconciled analysis/situation/harm taxonomy ----------


async def _insert_cognitive_marker(
    session_factory,
    *,
    child: str,
    status: str,
    cognitive_status: str,
    policy: str,
    situations: int,
    harms: list[dict],
    created_at: datetime,
    chat: str = "c@c.us",
    failure_code: str | None = None,
) -> None:
    await _exec(
        session_factory,
        """
        INSERT INTO ai_usage_events (invocation_id, provider, operation, model,
            usage_type, usage_details, estimated_cost_usd, cost_source, status,
            duration_ms, created_at, child_user_id, logical_ref, price_version)
        VALUES (:inv, 'openai', 'guard_cognitive', 'gpt-6-luna', 'tokens',
            CAST(:d AS jsonb), NULL, 'unknown', :status, 6800.0, :at, :child,
            :lr, 'test')
        """,
        {
            "inv": uuid.uuid4(),
            "status": status,
            "at": created_at,
            "child": child,
            "lr": f"guard_cognitive:{child}:{chat}",
            "d": json.dumps(
                {
                    "ledger_role": "batch_marker",
                    "cognitive_status": cognitive_status,
                    "cognitive_policy_decision": policy,
                    **(
                        {"cognitive_failure_code": failure_code} if failure_code else {}
                    ),
                    "cognitive_calls_by_stage": {
                        "situation_discovery": 1,
                        "message_mapping": 1,
                        "dual_identity": situations,
                        "reality_axis": situations,
                        "mode_axis": situations,
                        "harm_identification": situations,
                        "severity_focal_harm_assessment": len(harms),
                        "likelihood_focal_harm_assessment": len(harms),
                    },
                }
            ),
        },
    )


async def _insert_cognitive_assessment_pair(
    session_factory,
    *,
    child: str,
    conn: str,
    chat: str,
    diagnostics: str,
    created_at: datetime,
    review: bool = False,
) -> None:
    """One Security-mapped and one Exposure-mapped row carrying the SAME
    cognitive diagnostics — exactly what every cognitive batch persists."""
    reason = "requires_review" if review else "Cognitive policy decision"
    await _exec(
        session_factory,
        """
        INSERT INTO guard_simple_assessments (id, child_user_id, connection_id,
            chat_id, chat_type, timezone, window_start, window_end,
            parent_should_know, child_role, summary, reason,
            evidence_message_ids, input_message_ids, model, prompt_version,
            analyzer_version, diagnostics, created_at)
        VALUES (gen_random_uuid(), :child, :conn, :chat, 'private',
                'Asia/Jerusalem', :ws, :we, NULL, 'target', '', :reason,
                '[]', '[]', 'gpt-6-luna',
                'cognitive-v1-hebrew-draft', '2026-12-21.1',
                CAST(:d AS jsonb), :at)
        """,
        {
            "child": child,
            "conn": conn,
            "chat": chat,
            "reason": reason,
            "d": diagnostics,
            "ws": created_at - timedelta(hours=1),
            "we": created_at,
            "at": created_at,
        },
    )
    await _exec(
        session_factory,
        """
        INSERT INTO guard_exposure_assessments (id, child_user_id,
            connection_id, chat_id, chat_type, timezone, window_start,
            window_end, target_version, significant_exposure, category,
            summary, reason, evidence_message_ids, input_message_ids, model,
            prompt_version, analyzer_version, diagnostics, created_at)
        VALUES (gen_random_uuid(), :child, :conn, :chat, 'private',
                'Asia/Jerusalem', :ws, :we, 1, FALSE, NULL, '', :reason,
                '[]', '[]', 'gpt-6-luna', 'cognitive-v1-hebrew-draft',
                '2026-12-21.1', CAST(:d AS jsonb), :at)
        """,
        {
            "child": child,
            "conn": conn,
            "chat": chat,
            "reason": reason,
            "d": diagnostics,
            "ws": created_at - timedelta(hours=1),
            "we": created_at,
            "at": created_at,
        },
    )


async def test_cognitive_taxonomy_reconciles_batches_situations_and_harms(
    session_factory, clean_db
) -> None:
    """Every cognitive batch persists one Security-mapped and one
    Exposure-mapped row carrying the SAME cognitive diagnostics — the
    taxonomy section must count each batch once (Security rows only),
    correlate each harm's severity and likelihood by its harm identifier
    within the batch (a split record pair merges ONLY in a
    single-situation batch, where the harm id is unique; in a
    multi-situation batch complementary one-sided records stay separate
    incomplete harms), keep genuinely-missing assessment sides as
    unknown, and reconcile the analysis/situation/harm summary against
    the batch markers — with situations inside technically-failed
    attempts reported as unknown, never "without harms"."""
    child = await _insert_user(session_factory, "+972500000321", "Noa")
    conn = await _insert_connection(session_factory, child)
    today = NOW - timedelta(hours=2)
    week = NOW - timedelta(days=6)

    def diagnostics(harms: list[dict], situations: int) -> str:
        return json.dumps(
            {
                "analysis_mode": "cognitive",
                "cognitive_status": "ready",
                "cognitive_policy_decision": "no_alert",
                "cognitive_calls_by_stage": {
                    "situation_discovery": 1,
                    "message_mapping": 1,
                    "dual_identity": situations,
                    "harm_identification": situations,
                    "severity_focal_harm_assessment": len(harms),
                    "likelihood_focal_harm_assessment": len(harms),
                },
                "cognitive_harm_assessments": harms,
                "cognitive_event_role_counts": {"target": 1},
                "cognitive_conversation_role_counts": {"recipient": 1},
                "cognitive_reality_counts": {"occurred": 1},
                "cognitive_communication_mode_counts": {"literal": 1},
            }
        )

    # Batch 1 (today, ONE situation): H1 with a complete pair plus H2
    # persisted as a split (severity-only + likelihood-only) record pair —
    # the known telemetry correlation artifact, merged here because the
    # harm id is unique within a single-situation batch.
    batch1_harms = [
        {"harm_id": "H1", "severity": "high", "likelihood": "evident"},
        {"harm_id": "H2", "severity": "low", "likelihood": None},
        {"harm_id": "H2", "severity": None, "likelihood": "possible"},
    ]
    await _insert_cognitive_marker(
        session_factory,
        child=child,
        status="success",
        cognitive_status="ready",
        policy="no_alert",
        situations=1,
        harms=batch1_harms[:1] + [batch1_harms[1]],
        created_at=today,
    )
    await _insert_cognitive_assessment_pair(
        session_factory,
        child=child,
        conn=conn,
        chat="c@c.us",
        diagnostics=diagnostics(batch1_harms, 1),
        created_at=today,
    )
    # Batch 2 (today, TWO situations): complementary one-sided records
    # sharing the harm id — the same id may belong to different
    # situations, so they are NOT correlated; both stay incomplete.
    batch2_harms = [
        {"harm_id": "H1", "severity": "low", "likelihood": None},
        {"harm_id": "H1", "severity": None, "likelihood": "evident"},
    ]
    await _insert_cognitive_marker(
        session_factory,
        child=child,
        status="success",
        cognitive_status="ready",
        policy="no_alert",
        situations=2,
        harms=batch2_harms,
        created_at=today,
    )
    await _insert_cognitive_assessment_pair(
        session_factory,
        child=child,
        conn=conn,
        chat="c@c.us",
        diagnostics=diagnostics(batch2_harms, 2),
        created_at=today,
    )
    # Batch 3 (week-old, requires review, TWO situations): one harm
    # covering one situation; the other situation has no harms.
    batch3_harms = [{"harm_id": "H1", "severity": "moderate", "likelihood": "likely"}]
    await _insert_cognitive_marker(
        session_factory,
        child=child,
        status="success",
        cognitive_status="requires_review",
        policy="review",
        situations=2,
        harms=batch3_harms,
        created_at=week,
    )
    await _insert_cognitive_assessment_pair(
        session_factory,
        child=child,
        conn=conn,
        chat="c@c.us",
        diagnostics=diagnostics(batch3_harms, 2),
        created_at=week,
        review=True,
    )
    # Batch 4 (today): a technical failure — one situation was extracted
    # before the analysis failed; no assessment rows persist, so that
    # situation's harm status is unknown.
    await _insert_cognitive_marker(
        session_factory,
        child=child,
        status="error",
        cognitive_status="unresolved",
        policy="unresolved",
        situations=1,
        harms=[],
        created_at=today,
    )
    # A non-cognitive operational-null security row (llm_skipped — backend
    # gate, no analyzer call) that must be excluded everywhere.
    await _exec(
        session_factory,
        """
        INSERT INTO guard_simple_assessments (id, child_user_id, connection_id,
            chat_id, chat_type, timezone, window_start, window_end,
            parent_should_know, child_role, summary, reason,
            evidence_message_ids, input_message_ids, model, prompt_version,
            analyzer_version, diagnostics, created_at)
        VALUES (gen_random_uuid(), :child, :conn, 'c@c.us', 'private',
                'Asia/Jerusalem', :ws, :we, NULL, 'target', 's', 'r',
                '[]', '[]', 'none', 'none', 'none',
                CAST(:skipped AS jsonb), :at)
        """,
        {
            "child": child,
            "conn": conn,
            "ws": NOW - timedelta(hours=3),
            "we": NOW - timedelta(hours=2),
            "at": today,
            "skipped": json.dumps({"analysis_mode": "cognitive", "llm_skipped": True}),
        },
    )

    service = GuardOverviewService(
        session_factory=session_factory,
        clock=lambda: NOW,
        analysis_mode="cognitive",
    )
    result = await service.overview(period="30d")
    section = result["sections"]["cognitive"]
    assert section["available"] is True
    summary = section["summary"]
    # Analysis level: 4 batches = 3 successful (2 ready + 1 requires
    # review) + 1 technical failure.
    assert summary["batches"] == {
        "total": 4,
        "successful": 3,
        "technical_failures": 1,
        "requires_review": 1,
    }
    # Failure resolution: the fixture seeds no chat messages, so the
    # failed attempt's backlog is vacuously covered — nothing unresolved
    # (resolution is verified against the per-message checkpoint; the
    # marker-based cases are covered by the dedicated failure tests).
    assert summary["failures"] == {
        "unresolved": 0,
        "pending_retry": 0,
        "terminal": 0,
    }
    # Situation level: 1 + 2 + 2 + 1 extracted situations; the four H1
    # records mark four harm-bearing situations; batch 3's second
    # situation has no harms; the failed attempt's situation is unknown.
    assert summary["situations"] == {
        "total": 6,
        "with_harms": 4,
        "without_harms": 1,
        "unknown": 1,
    }
    for level, keys in {
        "batches": ("total", "successful"),
        "situations": ("total", "with_harms", "without_harms", "unknown"),
        "harms": ("total", "complete", "incomplete"),
    }.items():
        for key in keys:
            detail = await service.list_cognitive_metric(
                metric=f"{level}_{key}", window="30d"
            )
            assert detail["total_matching"] == summary[level][key]
            assert detail["evidence_count"] == summary[level][key]
    review = await service.list_cognitive_metric(metric="policy_review", window="30d")
    assert review["total_matching"] == 1
    unknown = await service.list_cognitive_metric(
        metric="situations_unknown", window="30d"
    )
    # Recovered historical attempt is still inspectable, even when the
    # unresolved technical failures count is zero.
    assert unknown["items"][0]["ledger_status"] == "error"
    # Harm level: batch 1's split pair correlates into ONE complete harm
    # (single-situation batch); batch 2's complementary records stay two
    # incomplete harms (multi-situation batch — no fabricated pairing);
    # batch 3's harm is complete.
    assert summary["harms"] == {
        "total": 5,
        "complete": 3,
        "incomplete": 2,
        "missing_severity": 1,
        "missing_likelihood": 1,
    }

    def pairs(rows, key):
        return {(r[key], r["count"]) for r in rows}

    # Deduplicated across the two mapped rows per batch and reconciled:
    # matrix, severity and likelihood all sum to the harm total.
    assert pairs(section["severity_counts"], "severity") == {
        ("high", 1),
        ("low", 2),
        ("moderate", 1),
        (None, 1),
    }
    assert pairs(section["likelihood_counts"], "likelihood") == {
        ("evident", 2),
        ("possible", 1),
        ("likely", 1),
        (None, 1),
    }
    assert {
        (r["severity"], r["likelihood"], r["count"]) for r in section["harm_pairs"]
    } == {
        ("high", "evident", 1),
        ("low", "possible", 1),
        ("low", None, 1),
        (None, "evident", 1),
        ("moderate", "likely", 1),
    }
    total = summary["harms"]["total"]
    assert sum(r["count"] for r in section["harm_pairs"]) == total
    assert sum(r["count"] for r in section["severity_counts"]) == total
    assert sum(r["count"] for r in section["likelihood_counts"]) == total
    # Situation-level label occurrences — deduplicated the same way, and
    # the llm_skipped row (no cognitive diagnostics) contributes nothing.
    assert pairs(section["event_role_counts"], "label") == {("target", 3)}
    assert pairs(section["conversation_role_counts"], "label") == {("recipient", 3)}
    assert pairs(section["reality_counts"], "label") == {("occurred", 3)}
    assert pairs(section["communication_mode_counts"], "label") == {("literal", 3)}
    # The exact supported values ship with the section (pinned schemas).
    assert section["label_sets"]["severity"] == [
        "none",
        "low",
        "moderate",
        "high",
        "uncertain",
    ]

    # The 24h window covers only today's batches — the week-old batch and
    # the llm_skipped row stay out. The failed attempt's situation stays
    # unknown; batch 2's complementary records stay incomplete.
    recent = await service.overview(period="24h")
    recent_section = recent["sections"]["cognitive"]
    assert recent_section["available"] is True
    assert recent_section["summary"]["batches"] == {
        "total": 3,
        "successful": 2,
        "technical_failures": 1,
        "requires_review": 0,
    }
    assert recent_section["summary"]["situations"] == {
        "total": 4,
        "with_harms": 3,
        "without_harms": 0,
        "unknown": 1,
    }
    assert recent_section["summary"]["harms"] == {
        "total": 4,
        "complete": 2,
        "incomplete": 2,
        "missing_severity": 1,
        "missing_likelihood": 1,
    }
    assert pairs(recent_section["severity_counts"], "severity") == {
        ("high", 1),
        ("low", 2),
        (None, 1),
    }

    # Legacy mode keeps the current presentation — no cognitive section.
    legacy = GuardOverviewService(
        session_factory=session_factory,
        clock=lambda: NOW,
    )
    legacy_result = await legacy.overview(period="30d")
    assert "cognitive" not in legacy_result["sections"]
    assert legacy_result["sections"]["categories"]["available"] is True


# --- Connected Guard users (monitoring section) ------------------------------


async def _insert_guardian_link(
    session_factory, guardian: str, child: str, status: str = "active"
) -> None:
    await _exec(
        session_factory,
        """
        INSERT INTO guardian_child_links (guardian_user_id, child_user_id, status)
        VALUES (:guardian, :child, :status)
        """,
        {"guardian": guardian, "child": child, "status": status},
    )


async def test_monitoring_counts_connected_guard_users(
    session_factory, clean_db
) -> None:
    """Connected users out of total Guard users: the population is the
    monitored children with an ACTIVE guardian link — the system
    owner/admin account (a guardian with its own WhatsApp connection)
    and Waiting-For-Me-only users (connected accounts with no guardian
    link) are excluded from BOTH counts, and connectivity is the
    persisted WhatsApp session status."""
    # The system owner/admin: a guardian whose own account also has a
    # connected WhatsApp session — excluded from both counts.
    admin = await _insert_user(session_factory, "+972500000401", "Owner")
    await _insert_connection(session_factory, admin)
    # A Guard child with a connected session.
    child_a = await _insert_user(session_factory, "+972500000402", "Shay")
    await _insert_connection(session_factory, child_a)
    await _insert_guardian_link(session_factory, admin, child_a)
    # A Guard child whose session is not connected (pairing required).
    child_b = await _insert_user(session_factory, "+972500000403", "Dana")
    await _insert_connection(session_factory, child_b, status="pairing_required")
    await _insert_guardian_link(session_factory, admin, child_b)
    # A second connected Guard child under another guardian.
    guardian = await _insert_user(session_factory, "+972500000404", "Parent")
    child_c = await _insert_user(session_factory, "+972500000405", "Roni")
    await _insert_connection(session_factory, child_c)
    await _insert_guardian_link(session_factory, guardian, child_c)
    # A Waiting-For-Me-only user: connected session, no guardian link.
    wfm_only = await _insert_user(session_factory, "+972500000406", "Wfm")
    await _insert_connection(session_factory, wfm_only)
    # A child whose guardian link is still pending — not yet a Guard user.
    child_pending = await _insert_user(session_factory, "+972500000407", "Eli")
    await _insert_connection(session_factory, child_pending)
    await _insert_guardian_link(session_factory, admin, child_pending, status="pending")

    service = _service(session_factory)
    for period in ("24h", "all"):
        result = await service.overview(period=period)
        monitoring = result["sections"]["monitoring"]
        assert monitoring["available"] is True
        assert monitoring["guard_users"] == 3
        assert monitoring["connected_users"] == 2
        assert monitoring["disconnected_users"] == 1

    # An empty deployment reports true zeros, never unavailable.
    empty_service = _service(session_factory)
    await _exec(
        session_factory,
        "DELETE FROM guardian_child_links WHERE child_user_id = ANY(:ids)",
        {"ids": [child_a, child_b, child_c, child_pending]},
    )
    result = await empty_service.overview(period="24h")
    monitoring = result["sections"]["monitoring"]
    assert monitoring["available"] is True
    assert monitoring["guard_users"] == 0
    assert monitoring["connected_users"] == 0
    assert monitoring["disconnected_users"] == 0


# --- Technical-failure resolution (unresolved logical operations) ------------


async def _insert_message(
    session_factory,
    *,
    child: str,
    conn: str,
    chat: str,
    created_at: datetime,
    processed_at: datetime | None = None,
    provider_message_id: str | None = None,
) -> None:
    """One message row with its Guard processing checkpoint.

    ``processed_at`` mirrors ``messages.guard_processed_at`` — NULL means
    the message is still pending Guard analysis (only a committed batch
    marks it, per the never-processed-without-analysis contract)."""
    await _exec(
        session_factory,
        """
        INSERT INTO messages (id, user_id, connection_id, chat_id,
            provider_message_id, direction, timestamp, message_type,
            guard_processed_at, created_at)
        VALUES (:id, :child, :conn, :chat, :pmid, 'inbound', :at, 'text',
            :processed, :at)
        """,
        {
            "id": uuid.uuid4(),
            "child": child,
            "conn": conn,
            "chat": chat,
            "pmid": provider_message_id or f"pm-{uuid.uuid4()}",
            "at": created_at,
            "processed": processed_at,
        },
    )


async def _insert_chat_state(
    session_factory,
    *,
    child: str,
    chat: str,
    next_analysis_at: datetime | None = None,
    next_analysis_reason: str | None = None,
) -> None:
    await _exec(
        session_factory,
        """
        INSERT INTO guard_chat_state (child_user_id, chat_id, last_message_at,
            next_analysis_at, next_analysis_reason)
        VALUES (:child, :chat, :at, :next_at, :reason)
        """,
        {
            "child": child,
            "chat": chat,
            "at": NOW - timedelta(hours=2),
            "next_at": next_analysis_at,
            "reason": next_analysis_reason,
        },
    )


async def test_cognitive_failure_resolution_and_drilldown_match(
    session_factory, clean_db
) -> None:
    """The Overview technical-failures metric counts unresolved LOGICAL
    OPERATIONS (child + chat batches), never attempts: a failure is
    resolved only when every message ingested before it was covered by
    committed analyses (verified against the per-message checkpoint —
    the successful retry marker below is not what resolves it), and
    repeated failed attempts count once. Unresolved operations split
    into pending (the worker still schedules a retry) and terminal
    (nothing schedules the reprocessing), and the drill-down lists
    exactly the population behind each count."""
    resolved_child = await _insert_user(session_factory, "+972500000411", "Noa")
    pending_child = await _insert_user(session_factory, "+972500000412", "Roni")
    terminal_child = await _insert_user(session_factory, "+972500000413", "Dana")
    resolved_conn = await _insert_connection(session_factory, resolved_child)
    pending_conn = await _insert_connection(session_factory, pending_child)
    terminal_conn = await _insert_connection(session_factory, terminal_child)
    # Two failed attempts, then a successful retry of the same operation
    # whose committed analysis processed the pending messages (marked
    # after the failure): resolved — one operation, never two failures.
    await _insert_message(
        session_factory,
        child=resolved_child,
        conn=resolved_conn,
        chat="resolved@c.us",
        created_at=NOW - timedelta(hours=4),
        processed_at=NOW - timedelta(hours=2),
    )
    await _insert_message(
        session_factory,
        child=resolved_child,
        conn=resolved_conn,
        chat="resolved@c.us",
        created_at=NOW - timedelta(hours=3, minutes=30),
        processed_at=NOW - timedelta(hours=2),
    )
    await _insert_cognitive_marker(
        session_factory,
        child=resolved_child,
        status="error",
        cognitive_status="unresolved",
        policy="unresolved",
        situations=1,
        harms=[],
        created_at=NOW - timedelta(hours=3),
        chat="resolved@c.us",
        failure_code="ProviderError",
    )
    await _insert_cognitive_marker(
        session_factory,
        child=resolved_child,
        status="error",
        cognitive_status="unresolved",
        policy="unresolved",
        situations=1,
        harms=[],
        created_at=NOW - timedelta(hours=2, minutes=45),
        chat="resolved@c.us",
        failure_code="ProviderError",
    )
    await _insert_cognitive_marker(
        session_factory,
        child=resolved_child,
        status="success",
        cognitive_status="ready",
        policy="no_alert",
        situations=1,
        harms=[],
        created_at=NOW - timedelta(hours=2),
        chat="resolved@c.us",
    )
    # Unresolved, but the worker's failure backoff still schedules the
    # retry — pending, never terminal. The failed batch's pending
    # messages remain unprocessed (guard_processed_at NULL).
    await _insert_message(
        session_factory,
        child=pending_child,
        conn=pending_conn,
        chat="pending@g.us",
        created_at=NOW - timedelta(hours=2),
        processed_at=None,
    )
    await _insert_cognitive_marker(
        session_factory,
        child=pending_child,
        status="error",
        cognitive_status="unresolved",
        policy="unresolved",
        situations=1,
        harms=[],
        created_at=NOW - timedelta(hours=1),
        chat="pending@g.us",
        failure_code="DeadlineExceeded",
    )
    await _insert_chat_state(
        session_factory,
        child=pending_child,
        chat="pending@g.us",
        next_analysis_at=NOW + timedelta(minutes=5),
        next_analysis_reason="analysis_failure_backoff",
    )
    # Unresolved with nothing scheduling its reprocessing — terminal.
    await _insert_message(
        session_factory,
        child=terminal_child,
        conn=terminal_conn,
        chat="terminal@lid",
        created_at=NOW - timedelta(minutes=45),
        processed_at=None,
    )
    await _insert_cognitive_marker(
        session_factory,
        child=terminal_child,
        status="error",
        cognitive_status="unresolved",
        policy="unresolved",
        situations=1,
        harms=[],
        created_at=NOW - timedelta(minutes=30),
        chat="terminal@lid",
        failure_code="ProviderError",
    )

    service = GuardOverviewService(
        session_factory=session_factory,
        clock=lambda: NOW,
        analysis_mode="cognitive",
    )
    result = await service.overview(period="24h")
    section = result["sections"]["cognitive"]
    assert section["available"] is True
    assert section["summary"]["failures"] == {
        "unresolved": 2,
        "pending_retry": 1,
        "terminal": 1,
    }

    # Drill-down: each count opens exactly its own population, with the
    # operation's identity, attempt count and classification per row.
    terminal = await service.list_technical_failures(status="terminal", window="24h")
    assert terminal["total_matching"] == 1
    assert terminal["items"][0]["child_name"] == "Dana"
    assert terminal["items"][0]["chat_id"] == "terminal@lid"
    assert terminal["items"][0]["failed_attempts"] == 1
    assert terminal["items"][0]["last_failure_code"] == "ProviderError"
    assert terminal["items"][0]["retry_scheduled_at"] is None
    pending = await service.list_technical_failures(status="pending", window="24h")
    assert pending["total_matching"] == 1
    assert pending["items"][0]["child_name"] == "Roni"
    assert pending["items"][0]["retry_scheduled_at"] == NOW + timedelta(minutes=5)
    assert pending["items"][0]["retry_reason"] == "analysis_failure_backoff"
    everything = await service.list_technical_failures(window="24h")
    assert everything["total_matching"] == 2
    assert {item["status"] for item in everything["items"]} == {"terminal", "pending"}
    # The resolved operation never appears in the unresolved drill-down.
    assert all(
        item["child_name"] != "Noa"
        for item in everything["items"] + terminal["items"] + pending["items"]
    )
    # A narrower window excludes the older failures entirely.
    tight = await service.list_technical_failures(window="30d")
    assert tight["total_matching"] == 2


async def test_failure_resolution_requires_coverage_not_success_markers(
    session_factory, clean_db
) -> None:
    """Regression: a later SUCCESSFUL cognitive batch in the same chat
    never resolves a failure by itself. The analyzer writes its ledger
    marker before the worker commits, so a success marker can exist for
    an invocation whose result was never committed, or for a batch that
    did not cover the failed attempt's pending messages. Resolution is
    proven only by the per-message processing checkpoint
    (``messages.guard_processed_at``)."""
    uncommitted_child = await _insert_user(session_factory, "+972500000421", "Noa")
    covered_child = await _insert_user(session_factory, "+972500000422", "Roni")
    markerless_child = await _insert_user(session_factory, "+972500000423", "Dana")
    latebacklog_child = await _insert_user(session_factory, "+972500000424", "Eli")
    uncommitted_conn = await _insert_connection(session_factory, uncommitted_child)
    covered_conn = await _insert_connection(session_factory, covered_child)
    markerless_conn = await _insert_connection(session_factory, markerless_child)
    latebacklog_conn = await _insert_connection(session_factory, latebacklog_child)

    async def _failure(child: str, chat: str, at: datetime) -> None:
        await _insert_cognitive_marker(
            session_factory,
            child=child,
            status="error",
            cognitive_status="unresolved",
            policy="unresolved",
            situations=1,
            harms=[],
            created_at=at,
            chat=chat,
            failure_code="ProviderError",
        )

    # 1) A failed batch, then a SUCCESS MARKER in the same chat whose
    # invocation was never committed (the pending messages stay
    # unprocessed) — the failure must stay unresolved even though a
    # later successful marker exists. The chat is still scheduled, so
    # it is pending, never resolved.
    await _insert_message(
        session_factory,
        child=uncommitted_child,
        conn=uncommitted_conn,
        chat="uncommitted@c.us",
        created_at=NOW - timedelta(hours=5),
        processed_at=None,
    )
    await _failure(uncommitted_child, "uncommitted@c.us", NOW - timedelta(hours=4))
    await _insert_cognitive_marker(
        session_factory,
        child=uncommitted_child,
        status="success",
        cognitive_status="ready",
        policy="no_alert",
        situations=1,
        harms=[],
        created_at=NOW - timedelta(hours=3, minutes=30),
        chat="uncommitted@c.us",
    )
    await _insert_chat_state(
        session_factory,
        child=uncommitted_child,
        chat="uncommitted@c.us",
        next_analysis_at=NOW + timedelta(minutes=5),
        next_analysis_reason="analysis_failure_backoff",
    )

    # 2) The same shape, but the later successful batch's committed
    # analysis processed the failed batch's pending messages — resolved.
    await _insert_message(
        session_factory,
        child=covered_child,
        conn=covered_conn,
        chat="covered@c.us",
        created_at=NOW - timedelta(hours=5),
        processed_at=NOW - timedelta(hours=3),
    )
    await _failure(covered_child, "covered@c.us", NOW - timedelta(hours=4))
    await _insert_cognitive_marker(
        session_factory,
        child=covered_child,
        status="success",
        cognitive_status="ready",
        policy="no_alert",
        situations=1,
        harms=[],
        created_at=NOW - timedelta(hours=3),
        chat="covered@c.us",
    )

    # 3) Coverage WITHOUT any success marker (marker writes are
    # best-effort telemetry — the commit is the truth): the committed
    # retry processed the messages but its marker never persisted.
    # Resolved by coverage alone.
    await _insert_message(
        session_factory,
        child=markerless_child,
        conn=markerless_conn,
        chat="markerless@c.us",
        created_at=NOW - timedelta(hours=5),
        processed_at=NOW - timedelta(hours=2),
    )
    await _failure(markerless_child, "markerless@c.us", NOW - timedelta(hours=4))

    # 4) The failed batch's messages were covered, but a NEW message
    # arrived after the failure and is still pending — a different
    # backlog, never blocking resolution of the failed operation.
    await _insert_message(
        session_factory,
        child=latebacklog_child,
        conn=latebacklog_conn,
        chat="latebacklog@c.us",
        created_at=NOW - timedelta(hours=5),
        processed_at=NOW - timedelta(hours=3),
    )
    await _failure(latebacklog_child, "latebacklog@c.us", NOW - timedelta(hours=4))
    await _insert_message(
        session_factory,
        child=latebacklog_child,
        conn=latebacklog_conn,
        chat="latebacklog@c.us",
        created_at=NOW - timedelta(hours=2),
        processed_at=None,
    )

    service = GuardOverviewService(
        session_factory=session_factory,
        clock=lambda: NOW,
        analysis_mode="cognitive",
    )
    result = await service.overview(period="24h")
    section = result["sections"]["cognitive"]
    assert section["available"] is True
    assert section["summary"]["failures"] == {
        "unresolved": 1,
        "pending_retry": 1,
        "terminal": 0,
    }

    # The uncommitted success is the only unresolved operation — the
    # marker-based heuristic would have wrongly resolved it.
    pending = await service.list_technical_failures(status="pending", window="24h")
    assert [item["chat_id"] for item in pending["items"]] == ["uncommitted@c.us"]
    terminal = await service.list_technical_failures(status="terminal", window="24h")
    assert terminal["total_matching"] == 0
    everything = await service.list_technical_failures(window="24h")
    assert everything["total_matching"] == 1
    assert everything["items"][0]["child_name"] == "Noa"
    # All other operations (covered, markerless, late-backlog) are
    # resolved by verified coverage and never listed.
    assert {item["chat_id"] for item in everything["items"]} == {"uncommitted@c.us"}


async def test_cognitive_unattributable_failed_marker_fails_section_loudly(
    session_factory, clean_db
) -> None:
    """A failed batch marker the per-operation query cannot attribute
    (here: no logical_ref) is drift — the section goes unavailable instead
    of silently undercounting the failure metric."""
    child = await _insert_user(session_factory, "+972500000414", "Shay")
    await _insert_cognitive_marker(
        session_factory,
        child=child,
        status="error",
        cognitive_status="unresolved",
        policy="unresolved",
        situations=1,
        harms=[],
        created_at=NOW - timedelta(hours=1),
    )
    await _exec(
        session_factory,
        "UPDATE ai_usage_events SET logical_ref = NULL WHERE operation = 'guard_cognitive'",
        {},
    )
    service = GuardOverviewService(
        session_factory=session_factory,
        clock=lambda: NOW,
        analysis_mode="cognitive",
    )
    result = await service.overview(period="24h")
    assert result["sections"]["cognitive"] == {
        "available": False,
        "error": "ValueError",
    }
