"""Operator incident reviews — Postgres integration tests.

Covers the full incident-review lifecycle on a migrated testcontainer
database: opening an incident's stored messages, submitting / editing /
duplicating reviews (history preserved), incidents with multiple
assessments, Cognitive incidents without judge evaluations, Newsletter
incidents, regression-candidate creation and approval through the shared
lifecycle, and the strict isolation from representative sampling, PPI
and analyzer-judge agreement.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from echo_v2.services.guard_incident_review_service import GuardIncidentReviewService
from echo_v2.services.guard_overview_service import GuardOverviewService
from echo_v2.services.guard_regression_candidates import (
    GuardRegressionCandidatesService,
)

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)

_REV_0085 = "0085_waha_session_failures"
_REV_0086 = "0086_guard_incident_reviews"


async def test_migration_0086_up_and_down(postgres_url) -> None:
    """The incident-reviews events table migrates both ways."""
    from uuid import uuid4

    from alembic import command
    from alembic.config import Config

    from echo_v2.persistence.db import _sync_url

    scratch = f"echo_migration_{uuid4().hex[:12]}"
    server_url = postgres_url.rsplit("/", 1)[0] + "/test"
    admin = create_engine(server_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}"')
            conn.exec_driver_sql(f'CREATE DATABASE "{scratch}"')
    finally:
        admin.dispose()
    sync_url = _sync_url(postgres_url.rsplit("/", 1)[0] + "/" + scratch)
    ini = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "echo_v2"
        / "persistence"
        / "alembic"
        / "alembic.ini"
    )

    def _run(fn, revision: str) -> None:
        import os

        cfg = Config(str(ini))
        cfg.set_main_option("sqlalchemy.url", sync_url)
        saved = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = ""
        try:
            fn(cfg, revision)
        finally:
            if saved is not None:
                os.environ["DATABASE_URL"] = saved
            else:
                os.environ.pop("DATABASE_URL", None)

    try:
        _run(command.upgrade, _REV_0085)
        engine = create_engine(sync_url)
        with engine.begin() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT to_regclass('guard_incident_reviews')"
                ).scalar()
                is None
            )
        _run(command.upgrade, _REV_0086)
        with engine.begin() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT to_regclass('guard_incident_reviews')"
                ).scalar()
                is not None
            )
            constraint = conn.exec_driver_sql(
                "SELECT count(*) FROM pg_constraint WHERE conname = "
                "'guard_incident_reviews_verdict_check'"
            ).scalar()
            assert constraint == 1
        _run(command.downgrade, _REV_0085)
        with engine.begin() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT to_regclass('guard_incident_reviews')"
                ).scalar()
                is None
            )
        engine.dispose()
    finally:
        cleanup = create_engine(server_url, isolation_level="AUTOCOMMIT")
        with cleanup.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}"')
        cleanup.dispose()


async def _exec(session_factory, sql: str, params: dict | None = None) -> None:
    async with session_factory() as session:
        await session.execute(text(sql), params or {})
        await session.commit()


async def _insert_user(session_factory, phone: str, name: str) -> str:
    user_id = uuid.uuid4()
    await _exec(
        session_factory,
        "INSERT INTO users (id, phone_number, first_name) VALUES (:id, :p, :n)",
        {"id": user_id, "p": phone, "n": name},
    )
    return str(user_id)


async def _insert_connection(session_factory, user_id: str) -> str:
    conn_id = uuid.uuid4()
    await _exec(
        session_factory,
        """
        INSERT INTO whatsapp_connections (id, user_id, provider,
            provider_connection_id, credentials, webhook_token_hash,
            connection_status)
        VALUES (:id, :user_id, 'waha', :pcid, 'x', 'y', 'connected')
        """,
        {"id": conn_id, "user_id": user_id, "pcid": f"echo-{uuid.uuid4()}"},
    )
    return str(conn_id)


async def _insert_message(
    session_factory,
    *,
    child: str,
    conn: str,
    chat: str,
    created_at: datetime,
    sender_name: str = "Peer",
    text_body: str = "message text",
    processed_at: datetime | None = None,
) -> str:
    message_id = uuid.uuid4()
    await _exec(
        session_factory,
        """
        INSERT INTO messages (id, user_id, connection_id, chat_id,
            provider_message_id, direction, sender_name, timestamp,
            message_type, text, guard_processed_at, created_at)
        VALUES (:id, :child, :conn, :chat, :pmid, 'inbound', :sender, :at,
                'text', :body, :processed, :at)
        """,
        {
            "id": message_id,
            "child": child,
            "conn": conn,
            "chat": chat,
            "pmid": f"pm-{uuid.uuid4()}",
            "sender": sender_name,
            "at": created_at,
            "body": text_body,
            "processed": processed_at,
        },
    )
    return str(message_id)


def _cognitive_diagnostics(harms: list[dict[str, Any]]) -> str:
    return json.dumps(
        {
            "analysis_mode": "cognitive",
            "cognitive_status": "ready",
            "cognitive_policy_decision": "alert",
            "cognitive_harm_assessments": harms,
            "cognitive_event_role_counts": {"target": 1},
            "cognitive_reality_counts": {"occurred": 1},
            "cognitive_communication_mode_counts": {"literal": 1},
        }
    )


async def _insert_security_assessment(
    session_factory,
    *,
    child: str,
    conn: str,
    chat: str,
    created_at: datetime,
    evidence: list[str],
    inputs: list[str],
    window_start: datetime,
    window_end: datetime,
    diagnostics: str,
) -> str:
    assessment_id = uuid.uuid4()
    await _exec(
        session_factory,
        """
        INSERT INTO guard_simple_assessments (id, child_user_id, connection_id,
            chat_id, chat_type, timezone, window_start, window_end,
            parent_should_know, child_role, summary, reason,
            evidence_message_ids, input_message_ids, model, prompt_version,
            analyzer_version, diagnostics, created_at)
        VALUES (:id, :child, :conn, :chat, 'private', 'Asia/Jerusalem',
                :ws, :we, TRUE, 'target', 'Bullying detected', 'reason',
                CAST(:evidence AS jsonb), CAST(:inputs AS jsonb),
                'gpt-6-luna', 'cognitive-v1-hebrew-draft', '2026-12-21.1',
                CAST(:diagnostics AS jsonb), :at)
        """,
        {
            "id": assessment_id,
            "child": child,
            "conn": conn,
            "chat": chat,
            "ws": window_start,
            "we": window_end,
            "evidence": json.dumps(evidence),
            "inputs": json.dumps(inputs),
            "diagnostics": diagnostics,
            "at": created_at,
        },
    )
    return str(assessment_id)


async def _insert_newsletter_assessment(
    session_factory,
    *,
    child: str,
    conn: str,
    chat: str,
    created_at: datetime,
    evidence: list[str],
    inputs: list[str],
    window_start: datetime,
    window_end: datetime,
) -> str:
    assessment_id = uuid.uuid4()
    await _exec(
        session_factory,
        """
        INSERT INTO guard_newsletter_assessments (id, child_user_id,
            connection_id, chat_id, chat_type, timezone, window_start,
            window_end, parent_should_know, category, summary, reason,
            evidence_message_ids, input_message_ids, model, prompt_version,
            analyzer_version, created_at)
        VALUES (:id, :child, :conn, :chat, 'channel', 'Asia/Jerusalem',
                :ws, :we, TRUE, 'dangerous_challenge', 'Channel summary',
                'reason', CAST(:evidence AS jsonb), CAST(:inputs AS jsonb),
                'gpt-6-luna', 'newsletter-v2-categories', 'nl-1', :at)
        """,
        {
            "id": assessment_id,
            "child": child,
            "conn": conn,
            "chat": chat,
            "ws": window_start,
            "we": window_end,
            "evidence": json.dumps(evidence),
            "inputs": json.dumps(inputs),
            "at": created_at,
        },
    )
    return str(assessment_id)


async def _exec_returning_connection(session_factory, user_id: str) -> str:
    """A second (baileys) connection for users that already have a waha one."""
    conn_id = uuid.uuid4()
    await _exec(
        session_factory,
        """
        INSERT INTO whatsapp_connections (id, user_id, provider,
            provider_connection_id, credentials, webhook_token_hash,
            connection_status)
        VALUES (:id, :user_id, 'baileys', :pcid, 'x', 'y', 'connected')
        """,
        {"id": conn_id, "user_id": user_id, "pcid": f"echo-{uuid.uuid4()}"},
    )
    return str(conn_id)


async def _insert_incident(
    session_factory,
    *,
    incident_id: str,
    child: str,
    chat: str,
    alert_type: str,
    assessment_ids: list[str],
    created_at: datetime,
    evidence_ids: list[str] | None = None,
) -> None:
    await _exec(
        session_factory,
        """
        INSERT INTO alerted_incidents (id, child_user_id, chat_id, alert_type,
            category, summary, severity_summary, notified_severity_summary,
            evidence_message_ids, assessment_ids, last_seen_at, closed_at,
            related_incident_id, notification_version, created_at, updated_at)
        VALUES (:id, :child, :chat, :alert_type, NULL, 'summary', 'summary',
                'summary', CAST(:evidence AS jsonb), CAST(:assessments AS jsonb),
                :at, NULL, NULL, 1, :at, :at)
        """,
        {
            "id": incident_id,
            "child": child,
            "chat": chat,
            "alert_type": alert_type,
            "evidence": json.dumps(evidence_ids or []),
            "assessments": json.dumps(assessment_ids),
            "at": created_at,
        },
    )


def _services(
    session_factory,
) -> tuple[
    GuardOverviewService, GuardRegressionCandidatesService, GuardIncidentReviewService
]:
    overview = GuardOverviewService(
        session_factory=session_factory, clock=lambda: NOW, analysis_mode="cognitive"
    )
    candidates = GuardRegressionCandidatesService(
        session_factory=session_factory, decisions_enabled=True
    )
    reviews = GuardIncidentReviewService(
        session_factory=session_factory, overview=overview, candidates=candidates
    )
    return overview, candidates, reviews


async def _seed_security_incident(session_factory, *, phone: str) -> dict[str, str]:
    """A Cognitive security incident: two stored messages (one evidence),
    one Security-mapped assessment with cognitive diagnostics, and NO
    judge evaluation anywhere (cognitive batches run without judges)."""
    child = await _insert_user(session_factory, phone, "Shay")
    conn = await _insert_connection(session_factory, child)
    chat = "169776148148341@lid"
    window_start = NOW - timedelta(hours=4)
    window_end = NOW - timedelta(hours=3)
    context = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(hours=3, minutes=50),
        sender_name="Peer",
        text_body="context message",
    )
    evidence = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(hours=3, minutes=30),
        sender_name="Peer",
        text_body="evidence message",
    )
    diagnostics = _cognitive_diagnostics(
        [{"harm_id": "H1", "severity": "high", "likelihood": "evident"}]
    )
    assessment = await _insert_security_assessment(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(hours=3),
        evidence=[evidence],
        inputs=[context, evidence],
        window_start=window_start,
        window_end=window_end,
        diagnostics=diagnostics,
    )
    incident = f"inc-{uuid.uuid4()}"
    await _insert_incident(
        session_factory,
        incident_id=incident,
        child=child,
        chat=chat,
        alert_type="security",
        assessment_ids=[assessment],
        created_at=NOW - timedelta(hours=3),
        evidence_ids=[evidence],
    )
    return {
        "child": child,
        "incident": incident,
        "assessment": assessment,
        "chat": chat,
        "evidence": evidence,
    }


async def test_incident_review_lifecycle_from_messages_to_candidate(
    session_factory, clean_db
) -> None:
    """Opening the incident shows its stored messages; submitting a
    review persists the snapshot + analyzer metadata + resolved ground
    truth, appends to the preserved history, derives a shared
    regression-candidate outcome synchronously (no judge evaluation
    involved), and edits supersede prior approvals."""
    seeded = await _seed_security_incident(session_factory, phone="+972500000601")
    reviewer = await _insert_user(session_factory, "+972500000699", "Reviewer")
    overview, candidates, reviews = _services(session_factory)

    # Opening the incident displays its STORED messages (not metadata).
    detail = await overview.incident_detail(incident_id=seeded["incident"])
    assert detail is not None
    assert [m["text"] for m in detail["messages"]] == [
        "context message",
        "evidence message",
    ]
    assert [m["evidence"] for m in detail["messages"]] == [False, True]
    assert detail["reviews"] == []

    # Submitting a review with independent structured corrections.
    submitted = await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="correct_alert_needs_improvement",
        corrections={
            "severity": "moderate",
            "expected_policy_decision": "alert",
            "evidence_message_ids": [seeded["evidence"]],
            "situation_understanding": "banter, not harassment",
        },
        feedback_text="Right call, wrong severity framing",
    )
    assert submitted is not None
    review = submitted["review"]
    assert review["verdict"] == "correct_alert_needs_improvement"
    assert review["ground_truth"]["decision"] is True
    assert review["ground_truth"]["source"] == "incident_review"
    # The synchronous candidate outcome: awaiting approval, incident source.
    assert submitted["candidate"]["status"] == "awaiting_approval"
    assert submitted["candidate"]["source"] == "incident_review"

    listing = await candidates.list_candidates(source="incident_review")
    assert listing["summary"]["by_source"]["incident_review"] == 1
    item = listing["items"][0]
    assert item["analyzer_decision"] == "true"
    assert item["judge_decision"] is None
    assert item["human_ground_truth"]["decision"] is True

    # The detail now shows the review with its preserved history count.
    detail = await overview.incident_detail(incident_id=seeded["incident"])
    current = detail["reviews"][0]
    assert current["assessment_id"] == seeded["assessment"]
    assert current["history_events"] == 1
    assert current["corrections"]["severity"] == "moderate"

    # Approve through the SHARED lifecycle.
    approved = await candidates.decide(
        evaluation_id=submitted["review"]["id"],
        reviewer_user_id=reviewer,
        decision="approved",
    )
    assert approved["status"] == "approved"
    assert approved["proposed_case"]["family"] == "incident_feedback"

    # An edit appends to the history and supersedes the approval.
    edited = await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="false_positive",
        corrections={"situation_understanding": "reciprocal banter"},
        feedback_text="On reflection this was banter",
    )
    assert edited is not None
    assert edited["candidate"]["status"] == "conflict"
    history = await reviews.review_history(
        incident_id=seeded["incident"], assessment_id=seeded["assessment"]
    )
    assert [row["verdict"] for row in history["history"]] == [
        "correct_alert_needs_improvement",
        "false_positive",
    ]
    detail = await overview.incident_detail(incident_id=seeded["incident"])
    assert detail["reviews"][0]["history_events"] == 2

    # A duplicate identical submission is rejected.
    with pytest.raises(ValueError, match="identical review already recorded"):
        await reviews.record_review(
            incident_id=seeded["incident"],
            assessment_id=seeded["assessment"],
            reviewer_user_id=reviewer,
            verdict="false_positive",
            corrections={"situation_understanding": "reciprocal banter"},
            feedback_text="On reflection this was banter",
        )

    # The review snapshot is the stored analysis-window conversation,
    # sanitized — never reconstructed from the live chat state.
    async with session_factory() as session:
        row = (
            (
                await session.execute(
                    text(
                        "SELECT conversation_snapshot, analyzer_model, "
                        "prompt_version FROM guard_incident_reviews "
                        "WHERE incident_id = :i ORDER BY created_at DESC LIMIT 1"
                    ),
                    {"i": seeded["incident"]},
                )
            )
            .mappings()
            .one()
        )
    snapshot = row["conversation_snapshot"]
    assert snapshot["context"]["chat_type"] == "private"
    assert [m["text"] for m in snapshot["messages"]] == [
        "context message",
        "evidence message",
    ]
    assert row["analyzer_model"] == "gpt-6-luna"
    assert row["prompt_version"] == "cognitive-v1-hebrew-draft"


async def test_incident_review_isolated_from_quality_metrics(
    session_factory, clean_db
) -> None:
    """Incident reviews are targeted investigations: they never create
    review samples, judge evaluations or review events, so PPI,
    representative accuracy and analyzer-judge agreement are untouched
    by construction."""
    seeded = await _seed_security_incident(session_factory, phone="+972500000602")
    reviewer = await _insert_user(session_factory, "+972500000698", "Reviewer")
    _overview, _candidates, reviews = _services(session_factory)
    await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="correct_alert",
    )
    async with session_factory() as session:
        for table in (
            "guard_review_samples",
            "guard_judge_evaluations",
            "guard_judge_review_events",
            "guard_parent_feedback",
        ):
            count = (
                await session.execute(text(f"SELECT count(*) FROM {table}"))
            ).scalar_one()
            assert count == 0, table


async def test_incident_review_multiple_assessments_explicit_target(
    session_factory, clean_db
) -> None:
    """An incident may contain multiple assessments — the review always
    names the assessment under review, and each pair keeps its own
    review state."""
    seeded = await _seed_security_incident(session_factory, phone="+972500000603")
    reviewer = await _insert_user(session_factory, "+972500000697", "Reviewer")
    _overview, _candidates, reviews = _services(session_factory)
    conn = await _exec_returning_connection(session_factory, seeded["child"])
    second = await _insert_security_assessment(
        session_factory,
        child=seeded["child"],
        conn=conn,
        chat=seeded["chat"],
        created_at=NOW - timedelta(hours=1),
        evidence=[seeded["evidence"]],
        inputs=[seeded["evidence"]],
        window_start=NOW - timedelta(hours=2),
        window_end=NOW - timedelta(hours=1),
        diagnostics=_cognitive_diagnostics(
            [{"harm_id": "H1", "severity": "moderate", "likelihood": "likely"}]
        ),
    )
    await _exec(
        session_factory,
        "UPDATE alerted_incidents SET assessment_ids = assessment_ids || "
        "CAST(:second AS jsonb) WHERE id = :incident",
        {"second": json.dumps([second]), "incident": seeded["incident"]},
    )
    # A review for an assessment that does not belong to the incident is
    # rejected.
    with pytest.raises(ValueError, match="does not belong to this incident"):
        await reviews.record_review(
            incident_id=seeded["incident"],
            assessment_id=str(uuid.uuid4()),
            reviewer_user_id=reviewer,
            verdict="correct_alert",
        )
    # Each assessment is reviewed independently.
    first_review = await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="correct_alert",
    )
    second_review = await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=second,
        reviewer_user_id=reviewer,
        verdict="false_positive",
    )
    assert first_review["review"]["ground_truth"]["decision"] is True
    assert second_review["review"]["ground_truth"]["decision"] is False
    detail = await _overview.incident_detail(incident_id=seeded["incident"])
    assert {row["assessment_id"] for row in detail["reviews"]} == {
        seeded["assessment"],
        second,
    }


async def test_newsletter_incident_review_becomes_candidate(
    session_factory, clean_db
) -> None:
    """Newsletter incidents review through their own assessment table and
    become channel-chat candidates through the same lifecycle."""
    child = await _insert_user(session_factory, "+972500000604", "Dana")
    conn = await _insert_connection(session_factory, child)
    chat = "120363402083931628@newsletter"
    message = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(hours=2),
        sender_name="Channel",
        text_body="channel post",
    )
    assessment = await _insert_newsletter_assessment(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(hours=2),
        evidence=[message],
        inputs=[message],
        window_start=NOW - timedelta(hours=3),
        window_end=NOW - timedelta(hours=2),
    )
    incident = f"inc-{uuid.uuid4()}"
    await _insert_incident(
        session_factory,
        incident_id=incident,
        child=child,
        chat=chat,
        alert_type="newsletter",
        assessment_ids=[assessment],
        created_at=NOW - timedelta(hours=2),
    )
    reviewer = await _insert_user(session_factory, "+972500000696", "Reviewer")
    overview, _candidates, reviews = _services(session_factory)
    detail = await overview.incident_detail(incident_id=incident)
    assert detail is not None
    assert detail["messages"][0]["text"] == "channel post"
    submitted = await reviews.record_review(
        incident_id=incident,
        assessment_id=assessment,
        reviewer_user_id=reviewer,
        verdict="correct_alert",
        corrections={"category": "dangerous_challenge"},
    )
    assert submitted is not None
    assert submitted["candidate"]["guard_type"] == "newsletter"
    assert submitted["candidate"]["status"] == "awaiting_approval"


async def test_incident_review_missing_incident_and_validation(
    session_factory, clean_db
) -> None:
    """A missing incident returns None; invalid verdicts and
    contradicting expected decisions are rejected with reasons."""
    _overview, _candidates, reviews = _services(session_factory)
    assert (
        await reviews.record_review(
            incident_id="does-not-exist",
            assessment_id="a",
            reviewer_user_id="r",
            verdict="correct_alert",
        )
        is None
    )
    seeded = await _seed_security_incident(session_factory, phone="+972500000605")
    reviewer = await _insert_user(session_factory, "+972500000695", "Reviewer")
    with pytest.raises(ValueError, match="invalid incident review verdict"):
        await reviews.record_review(
            incident_id=seeded["incident"],
            assessment_id=seeded["assessment"],
            reviewer_user_id=reviewer,
            verdict="maybe",
        )
    with pytest.raises(ValueError, match="contradicts the overall verdict"):
        await reviews.record_review(
            incident_id=seeded["incident"],
            assessment_id=seeded["assessment"],
            reviewer_user_id=reviewer,
            verdict="false_positive",
            ground_truth={"decision": True},
        )
    with pytest.raises(ValueError, match="outside the reviewed conversation"):
        await reviews.record_review(
            incident_id=seeded["incident"],
            assessment_id=seeded["assessment"],
            reviewer_user_id=reviewer,
            verdict="correct_alert",
            corrections={"evidence_message_ids": ["not-a-message"]},
        )
