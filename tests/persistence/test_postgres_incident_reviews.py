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
    sender_id: str | None = None,
    text_body: str = "message text",
    processed_at: datetime | None = None,
    direction: str = "inbound",
) -> str:
    message_id = uuid.uuid4()
    await _exec(
        session_factory,
        """
        INSERT INTO messages (id, user_id, connection_id, chat_id,
            provider_message_id, direction, sender_name, sender_id, timestamp,
            message_type, text, guard_processed_at, created_at)
        VALUES (:id, :child, :conn, :chat, :pmid, :direction, :sender, :sid, :at,
                'text', :body, :processed, :at)
        """,
        {
            "id": message_id,
            "child": child,
            "conn": conn,
            "chat": chat,
            "pmid": f"pm-{uuid.uuid4()}",
            "direction": direction,
            "sender": sender_name,
            "sid": sender_id,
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


def _identity_diagnostics(identity_mode: str) -> str:
    """Non-cognitive assessment diagnostics carrying the recorded
    participant-identity mode (the Phase 1 recorder contract)."""
    return json.dumps({"identity_mode": identity_mode})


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
        "context": context,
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
    # A Cognitive incident review derives a COGNITIVE candidate — the
    # three-valued situation decision, never a binary security label.
    # The situation decision comes ONLY from the operator's explicit
    # expected-policy correction (this review supplies 'alert'); the
    # batch-level verdict never invents situation-level ground truth,
    # and no analyzer situation decision is fabricated for the batch.
    assert item["guard_type"] == "cognitive"
    assert item["analyzer_decision"] is None
    assert item["judge_decision"] is None
    assert item["human_ground_truth"]["situation_decision"] == "alert"
    assert item["human_ground_truth"]["decision"] is None
    # The structured corrections become the stage expectations.
    assert item["human_ground_truth"]["stage_expectations"] == {
        "severity": [{"expected": {"harm_severity": "moderate"}}],
        "evidence": [{"expected": {"evidence_message_ids": [seeded["evidence"]]}}],
        "final": [{"expected": {"decision": "alert"}}],
    }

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
    # The edited review carries no explicit expected-policy correction,
    # so it yields no situation-level candidate (batch-level feedback
    # never invents situation truth) — and the prior approval is
    # DURABLY superseded: it can never export again.
    assert edited["candidate"]["status"] == "no_candidate"
    async with session_factory() as session:
        superseded = (
            (
                await session.execute(
                    text(
                        "SELECT labeling_version->>'superseded' "
                        "FROM guard_regression_candidate_decisions "
                        "WHERE guard_type = 'cognitive'"
                    )
                )
            )
            .scalars()
            .first()
        )
    assert superseded == "true"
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

    # The review snapshot is the reviewed assessment's EXACT analyzer
    # input (input_message_ids, in order, its own evidence), with
    # upstream identities preserved verbatim — never the combined
    # incident window, never reconstructed from the live chat state.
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
    assert snapshot["chat"]["type"] == "private"
    assert [m["id"] for m in snapshot["messages"]] == [
        seeded["context"],
        seeded["evidence"],
    ]
    assert [m["text"] for m in snapshot["messages"]] == [
        "context message",
        "evidence message",
    ]
    assert snapshot["review"]["evidence_message_ids"] == [seeded["evidence"]]
    assert snapshot["monitored_child"]["user_id"] == seeded["child"]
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
    with pytest.raises(ValueError, match="outside the reviewed assessment"):
        await reviews.record_review(
            incident_id=seeded["incident"],
            assessment_id=seeded["assessment"],
            reviewer_user_id=reviewer,
            verdict="correct_alert",
            corrections={"evidence_message_ids": ["not-a-message"]},
        )
    # Cognitive situation-understanding corrections validate against the
    # pinned runtime's label sets.
    with pytest.raises(ValueError, match="invalid reality correction"):
        await reviews.record_review(
            incident_id=seeded["incident"],
            assessment_id=seeded["assessment"],
            reviewer_user_id=reviewer,
            verdict="correct_alert",
            corrections={"reality": "imagined"},
        )
    with pytest.raises(ValueError, match="invalid communication_mode correction"):
        await reviews.record_review(
            incident_id=seeded["incident"],
            assessment_id=seeded["assessment"],
            reviewer_user_id=reviewer,
            verdict="correct_alert",
            corrections={"communication_mode": "ironic"},
        )
    # Stage corrections apply to cognitive judge reviews only.
    with pytest.raises(ValueError, match="stage corrections apply"):
        await reviews.record_review(
            incident_id=seeded["incident"],
            assessment_id=seeded["assessment"],
            reviewer_user_id=reviewer,
            verdict="correct_alert",
            ground_truth={"decision": True, "stage_corrections": []},
        )
    # Valid reality/mode corrections are accepted and ride the review.
    submitted = await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="correct_alert",
        corrections={"reality": "ongoing", "communication_mode": "sarcasm"},
    )
    assert submitted["review"]["corrections"]["reality"] == "ongoing"
    assert submitted["review"]["corrections"]["communication_mode"] == "sarcasm"


async def test_review_snapshot_is_assessment_specific_input(
    session_factory, clean_db
) -> None:
    """Each review snapshot is the SELECTED assessment's exact
    input_message_ids in its own order with its own evidence — not the
    combined incident window. An incident carrying two assessments with
    overlapping-but-different inputs pins two distinct snapshots."""
    child = await _insert_user(session_factory, "+972500000610", "Noa")
    conn = await _insert_connection(session_factory, child)
    chat = "multi@lid"
    m = {}
    for index, (minutes, sender) in enumerate(
        [(50, "Peer"), (40, "Peer"), (30, "Other"), (20, "Peer")]
    ):
        m[f"m{index}"] = await _insert_message(
            session_factory,
            child=child,
            conn=conn,
            chat=chat,
            created_at=NOW - timedelta(minutes=minutes),
            sender_name=sender,
            text_body=f"message {index}",
        )
    first = await _insert_security_assessment(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=45),
        evidence=[m["m1"]],
        # The analyzer input order is preserved verbatim — m0 first.
        inputs=[m["m0"], m["m1"], m["m2"]],
        window_start=NOW - timedelta(hours=2),
        window_end=NOW - timedelta(minutes=45),
        diagnostics=_cognitive_diagnostics(
            [{"harm_id": "H1", "severity": "high", "likelihood": "evident"}]
        ),
    )
    second = await _insert_security_assessment(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=15),
        evidence=[m["m3"]],
        inputs=[m["m2"], m["m3"]],
        window_start=NOW - timedelta(minutes=60),
        window_end=NOW - timedelta(minutes=15),
        diagnostics=_cognitive_diagnostics(
            [{"harm_id": "H1", "severity": "moderate", "likelihood": "likely"}]
        ),
    )
    incident = f"inc-{uuid.uuid4()}"
    await _insert_incident(
        session_factory,
        incident_id=incident,
        child=child,
        chat=chat,
        alert_type="security",
        assessment_ids=[first, second],
        created_at=NOW - timedelta(minutes=15),
        evidence_ids=[m["m1"], m["m3"]],
    )
    reviewer = await _insert_user(session_factory, "+972500000690", "Reviewer")
    overview, _candidates, reviews = _services(session_factory)

    # The detail exposes each assessment's own input and evidence ids.
    detail = await overview.incident_detail(incident_id=incident)
    by_id = {str(row["id"]): row for row in detail["assessments"]}
    assert by_id[first]["input_message_ids"] == [m["m0"], m["m1"], m["m2"]]
    assert by_id[first]["evidence_message_ids"] == [m["m1"]]
    assert by_id[second]["input_message_ids"] == [m["m2"], m["m3"]]

    first_review = await reviews.record_review(
        incident_id=incident,
        assessment_id=first,
        reviewer_user_id=reviewer,
        verdict="correct_alert",
    )
    second_review = await reviews.record_review(
        incident_id=incident,
        assessment_id=second,
        reviewer_user_id=reviewer,
        verdict="false_positive",
    )
    async with session_factory() as session:
        rows = {
            row["assessment_id"]: row["conversation_snapshot"]
            for row in (
                (
                    await session.execute(
                        text(
                            "SELECT assessment_id, conversation_snapshot "
                            "FROM guard_incident_reviews WHERE incident_id = :i",
                        ),
                        {"i": incident},
                    )
                )
                .mappings()
                .all()
            )
        }
    assert [msg["id"] for msg in rows[first]["messages"]] == [
        m["m0"],
        m["m1"],
        m["m2"],
    ]
    assert rows[first]["review"]["evidence_message_ids"] == [m["m1"]]
    assert [msg["id"] for msg in rows[second]["messages"]] == [m["m2"], m["m3"]]
    assert rows[second]["review"]["evidence_message_ids"] == [m["m3"]]
    assert first_review["review"]["id"] != second_review["review"]["id"]


async def test_review_refused_when_input_messages_missing(
    session_factory, clean_db
) -> None:
    """Missing analyzer input messages are detected explicitly: the
    review is refused rather than pinning an unfaithful snapshot."""
    child = await _insert_user(session_factory, "+972500000611", "Roni")
    conn = await _insert_connection(session_factory, child)
    chat = "missing@lid"
    stored = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=30),
        text_body="stored message",
    )
    vanished = str(uuid.uuid4())
    assessment = await _insert_security_assessment(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=20),
        evidence=[stored],
        inputs=[stored, vanished],
        window_start=NOW - timedelta(hours=1),
        window_end=NOW - timedelta(minutes=20),
        diagnostics=_cognitive_diagnostics([]),
    )
    incident = f"inc-{uuid.uuid4()}"
    await _insert_incident(
        session_factory,
        incident_id=incident,
        child=child,
        chat=chat,
        alert_type="security",
        assessment_ids=[assessment],
        created_at=NOW - timedelta(minutes=20),
        evidence_ids=[stored],
    )
    reviewer = await _insert_user(session_factory, "+972500000689", "Reviewer")
    _overview, _candidates, reviews = _services(session_factory)
    with pytest.raises(ValueError, match="1 of the reviewed assessment's 2"):
        await reviews.record_review(
            incident_id=incident,
            assessment_id=assessment,
            reviewer_user_id=reviewer,
            verdict="correct_alert",
        )
    # Nothing was recorded.
    history = await reviews.review_history(
        incident_id=incident, assessment_id=assessment
    )
    assert history is None


async def test_review_snapshot_preserves_upstream_identities(
    session_factory, clean_db
) -> None:
    """Upstream identities are preserved verbatim (no local
    pseudonymization): message IDs, per-message sender_id (distinct
    participants with the SAME display name stay distinct), the display
    name as provided, the direction (outbound = the monitored child)
    and the authoritative monitored_child block. Identity is never
    inferred from display names."""
    child = await _insert_user(session_factory, "+972500000612", "Dana")
    conn = await _insert_connection(session_factory, child)
    chat = "identity@lid"
    first_peer = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=40),
        sender_name="Alex",
        sender_id="peer-1@s.whatsapp.net",
        text_body="first participant",
    )
    second_peer = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=30),
        sender_name="Alex",
        sender_id="peer-2@s.whatsapp.net",
        text_body="second participant with the same display name",
    )
    child_message = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=20),
        sender_name="Alex",
        sender_id="child-device@s.whatsapp.net",
        text_body="sent by the monitored child",
    )
    # The child's message is outbound (authoritative device identity) —
    # fix the seeded direction for that row.
    await _exec(
        session_factory,
        "UPDATE messages SET direction = 'outbound' WHERE id = CAST(:id AS uuid)",
        {"id": child_message},
    )
    assessment = await _insert_security_assessment(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=10),
        evidence=[first_peer],
        inputs=[first_peer, second_peer, child_message],
        window_start=NOW - timedelta(hours=1),
        window_end=NOW - timedelta(minutes=10),
        diagnostics=_cognitive_diagnostics([]),
    )
    incident = f"inc-{uuid.uuid4()}"
    await _insert_incident(
        session_factory,
        incident_id=incident,
        child=child,
        chat=chat,
        alert_type="security",
        assessment_ids=[assessment],
        created_at=NOW - timedelta(minutes=10),
        evidence_ids=[first_peer],
    )
    reviewer = await _insert_user(session_factory, "+972500000688", "Reviewer")
    _overview, _candidates, reviews = _services(session_factory)
    await reviews.record_review(
        incident_id=incident,
        assessment_id=assessment,
        reviewer_user_id=reviewer,
        verdict="correct_alert",
    )
    async with session_factory() as session:
        snapshot = (
            (
                await session.execute(
                    text(
                        "SELECT conversation_snapshot FROM guard_incident_reviews "
                        "WHERE incident_id = :i"
                    ),
                    {"i": incident},
                )
            )
            .mappings()
            .one()["conversation_snapshot"]
        )
    messages = snapshot["messages"]
    # Distinct participants remain distinct: same display name, three
    # distinct sender identities (two peers + the child), message ids
    # preserved verbatim.
    sender_ids = [msg["sender_id"] for msg in messages]
    assert len(set(sender_ids)) == 3
    assert [msg["id"] for msg in messages] == [
        first_peer,
        second_peer,
        child_message,
    ]
    assert all(msg["sender"] == "Alex" for msg in messages)
    # The authoritative monitored-child identity: the outbound message
    # and the monitored_child block carry it — never display names.
    assert messages[2]["direction"] == "outbound"
    assert messages[0]["direction"] == "inbound"
    assert snapshot["monitored_child"] == {
        "user_id": child,
        "name": "Dana",
    }


async def test_review_and_candidate_supersession_are_atomic(
    session_factory, clean_db
) -> None:
    """The review insert and the regression-candidate reconciliation
    share ONE transaction (the representative-review pattern): a
    rollback leaves NEITHER the review event NOR the supersession
    invalidation of a previously approved candidate."""
    seeded = await _seed_security_incident(session_factory, phone="+972500000613")
    reviewer = await _insert_user(session_factory, "+972500000687", "Reviewer")
    _overview, candidates, reviews = _services(session_factory)
    first = await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="correct_alert",
        corrections={"expected_policy_decision": "alert"},
    )
    approved = await candidates.decide(
        evaluation_id=first["review"]["id"],
        reviewer_user_id=reviewer,
        decision="approved",
    )
    assert approved["status"] == "approved"

    # A second review that would supersede the approval, executed inside
    # a caller-owned transaction that is ROLLED BACK.
    service = reviews
    async with service.session_factory() as session:
        try:
            await service.record_review(
                incident_id=seeded["incident"],
                assessment_id=seeded["assessment"],
                reviewer_user_id=reviewer,
                verdict="false_positive",
                corrections={"situation_understanding": "banter"},
                session=session,
            )
        finally:
            await session.rollback()
    # Neither the new review event nor the supersession happened.
    history = await service.review_history(
        incident_id=seeded["incident"], assessment_id=seeded["assessment"]
    )
    assert [row["verdict"] for row in history["history"]] == ["correct_alert"]
    still = await candidates.outcome_for_evaluation(first["review"]["id"])
    assert still["status"] == "approved"
    # The committed path (own transaction) works unchanged.
    second = await service.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="false_positive",
        corrections={
            "expected_policy_decision": "no_alert",
            "situation_understanding": "banter",
        },
    )
    assert second["candidate"]["status"] == "conflict"


async def test_verdict_policy_decision_ground_truth_consistency(
    session_factory, clean_db
) -> None:
    """The overall verdict, the expected policy decision correction and
    the structured ground truth must be mutually consistent."""
    seeded = await _seed_security_incident(session_factory, phone="+972500000614")
    reviewer = await _insert_user(session_factory, "+972500000686", "Reviewer")
    _overview, _candidates, reviews = _services(session_factory)
    base = {
        "incident_id": seeded["incident"],
        "assessment_id": seeded["assessment"],
        "reviewer_user_id": reviewer,
    }
    with pytest.raises(ValueError, match="contradicts the overall verdict"):
        await reviews.record_review(
            **base,
            verdict="correct_alert",
            corrections={"expected_policy_decision": "no_alert"},
        )
    with pytest.raises(ValueError, match="contradicts the overall verdict"):
        await reviews.record_review(
            **base,
            verdict="false_positive",
            corrections={"expected_policy_decision": "alert"},
        )
    with pytest.raises(ValueError, match="contradicts the overall verdict"):
        await reviews.record_review(
            **base,
            verdict="false_positive",
            ground_truth={"decision": True},
        )
    # 'review' is a valid-but-unresolved expectation — compatible with
    # either verdict, and a matching explicit ground truth is accepted.
    accepted = await reviews.record_review(
        **base,
        verdict="correct_alert_needs_improvement",
        corrections={"expected_policy_decision": "review"},
        ground_truth={"decision": True, "category": "bullying"},
    )
    assert accepted is not None
    assert accepted["review"]["ground_truth"]["decision"] is True


async def test_incident_reviews_retention_cascades(session_factory, clean_db) -> None:
    """Retention semantics: incident reviews (and their stored
    conversation snapshots) live exactly as long as their incident —
    the incident FK cascades on incident deletion (child-account removal
    deletes incidents explicitly through the removal script, which
    reaches these rows through the same cascade); deleting a reviewer's
    account removes their review events (the reviewer FK cascade, the
    guard_judge_review_events convention); nothing else deletes them
    (no TTL)."""
    seeded = await _seed_security_incident(session_factory, phone="+972500000615")
    reviewer = await _insert_user(session_factory, "+972500000685", "Reviewer")
    _overview, _candidates, reviews = _services(session_factory)
    await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="correct_alert",
    )

    async def _count(incident_id: str | None = None) -> int:
        async with session_factory() as session:
            return int(
                (
                    await session.execute(
                        text(
                            "SELECT count(*) FROM guard_incident_reviews"
                            " WHERE (CAST(:i AS text) IS NULL"
                            " OR incident_id = CAST(:i AS text))"
                        ),
                        {"i": incident_id},
                    )
                ).scalar_one()
            )

    assert await _count() == 1
    # Deleting the incident removes its reviews and snapshots (the
    # child-account removal script deletes incidents explicitly — the
    # reviews cascade from there).
    await _exec(
        session_factory,
        "DELETE FROM alerted_incidents WHERE id = :id",
        {"id": seeded["incident"]},
    )
    assert await _count() == 0

    # Deleting the reviewer's account removes their review events while
    # the incident (and any other reviewer's reviews) survive.
    seeded = await _seed_security_incident(session_factory, phone="+972500000616")
    other_reviewer = await _insert_user(session_factory, "+972500000683", "Other")
    await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="correct_alert",
    )
    await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=other_reviewer,
        verdict="correct_alert",
    )
    assert await _count() == 2
    await _exec(
        session_factory,
        "DELETE FROM users WHERE id = CAST(:id AS uuid)",
        {"id": reviewer},
    )
    assert await _count() == 1
    remaining = await reviews.review_history(
        incident_id=seeded["incident"], assessment_id=seeded["assessment"]
    )
    assert [row["reviewer_user_id"] for row in remaining["history"]] == [other_reviewer]


async def test_approved_gold_candidate_reproduces_the_reviewed_input(
    session_factory, clean_db
) -> None:
    """The exported Gold candidate faithfully reproduces the original
    reviewed analyzer input: same messages, same order, same senders
    and texts, evidence preserved — only the message IDs are remapped
    to the opaque per-case ids."""
    seeded = await _seed_security_incident(session_factory, phone="+972500000617")
    reviewer = await _insert_user(session_factory, "+972500000684", "Reviewer")
    overview, candidates, reviews = _services(session_factory)
    submitted = await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="correct_alert",
        corrections={"category": "bullying", "expected_policy_decision": "alert"},
    )
    approved = await candidates.decide(
        evaluation_id=submitted["review"]["id"],
        reviewer_user_id=reviewer,
        decision="approved",
    )
    assert approved["status"] == "approved"
    fragment = approved["proposed_case"]

    # The exact reviewed analyzer input, in order, with senders/texts.
    detail = await overview.incident_detail(incident_id=seeded["incident"])
    assessment = detail["assessments"][0]
    input_ids = assessment["input_message_ids"]
    messages_by_id = {message["id"]: message for message in detail["messages"]}
    expected = [
        (messages_by_id[value]["sender_name"], messages_by_id[value]["text"])
        for value in input_ids
    ]
    assert [(m["sender"], m["text"]) for m in fragment["messages"]] == expected
    assert len(fragment["messages"]) == len(input_ids)
    # IDs are opaque per-case remappings, stable and distinct.
    fragment_ids = [m["id"] for m in fragment["messages"]]
    assert len(set(fragment_ids)) == len(fragment_ids)
    assert all(
        fragment_id != original
        for fragment_id, original in zip(fragment_ids, input_ids, strict=True)
    )
    # The persisted approval snapshot (what the export reads) matches.
    async with session_factory() as session:
        stored = (
            (
                await session.execute(
                    text(
                        "SELECT candidate_case FROM "
                        "guard_regression_candidate_decisions "
                        "WHERE fingerprint = :f AND guard_type = 'cognitive'"
                    ),
                    {"f": fragment["fingerprint"]},
                )
            )
            .mappings()
            .one()["candidate_case"]
        )
    assert [(m["sender"], m["text"]) for m in stored["messages"]] == expected
    assert stored["review"]["incident_id"] == seeded["incident"]
    assert stored["review"]["assessment_id"] == seeded["assessment"]


async def test_cognitive_incident_review_without_explicit_policy_is_batch_level(
    session_factory, clean_db
) -> None:
    """A Cognitive incident review WITHOUT an explicit expected-policy
    correction is BATCH-level feedback: it yields no situation-level
    ground truth (never invented from the verdict) — but its structured
    stage corrections are preserved, and its batch-level verdict shows
    in the learning section's separate incident group."""
    seeded = await _seed_security_incident(session_factory, phone="+972500000627")
    reviewer = await _insert_user(session_factory, "+972500000628", "R")
    _overview, candidates, reviews = _services(session_factory)
    submitted = await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="false_positive",
        corrections={"severity": "low"},
    )
    assert submitted is not None
    candidate = submitted["candidate"]
    # No situation-level ground truth is invented from the batch verdict.
    assert candidate["status"] == "no_candidate"
    assert candidate["status_reason"] == (
        "batch-level incident feedback — no situation-level ground truth "
        "without an explicit expected policy decision"
    )
    assert candidate["human_ground_truth"] is None
    # The batch-level review IS counted in the learning section — as an
    # incident review, never as a reviewed situation.
    overview = _overview
    learning = await overview.overview(period="all")
    summary = learning["sections"]["learning"]["human_summary"]
    assert summary["incident_reviews"] == 1
    assert summary["incident_false_positives"] == 1
    assert summary["reviewed_situations"] == 0
    units = await overview.list_human_feedback(level="incident", window="all")
    assert units["total_matching"] == 1
    unit = units["items"][0]
    assert unit["classification"] == "incident_false_positive"
    # The structured stage corrections ride the unit (human-confirmed
    # feedback) even though no situation decision was invented.
    assert unit["stage_corrections"] == {
        "severity": [{"expected": {"harm_severity": "low"}}]
    }
    assert unit["human_decision"] is None
    assert candidates is not None


async def test_incident_review_service_validation_branches(
    session_factory, clean_db
) -> None:
    """The incident review service's remaining validation branches: the
    newsletter channel classification, the category/child-role fills
    from corrections into the explicit ground truth, the no-input-ids
    refusal, and the string-payload _same_payload fallback."""
    seeded = await _seed_security_incident(session_factory, phone="+972500000637")
    reviewer = await _insert_user(session_factory, "+972500000638", "R")
    _overview, candidates, reviews = _services(session_factory)

    # Category and child-role corrections fill the explicit ground truth
    # (the review event carries them even when no ground truth was
    # supplied explicitly).
    submitted = await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="correct_alert",
        corrections={"category": "bullying", "child_role": "target"},
    )
    assert submitted["review"]["ground_truth"]["category"] == "bullying"
    assert submitted["review"]["ground_truth"]["child_role"] == "target"
    assert candidates is not None

    # An assessment with NO recorded analyzer input ids refuses the
    # review (the snapshot cannot be pinned faithfully).
    child = await _insert_user(session_factory, "+972500000639", "Noa")
    conn = await _insert_connection(session_factory, child)
    no_input = await _insert_security_assessment(
        session_factory,
        child=child,
        conn=conn,
        chat="empty@lid",
        created_at=NOW - timedelta(hours=2),
        evidence=[],
        inputs=[],
        window_start=NOW - timedelta(hours=3),
        window_end=NOW - timedelta(hours=2),
        diagnostics=_cognitive_diagnostics([]),
    )
    async with session_factory() as session:
        incident_row = (
            (
                await session.execute(
                    text(
                        "INSERT INTO alerted_incidents (id, alert_type, child_user_id,"
                        " chat_id, summary, severity_summary, created_at,"
                        " last_seen_at, assessment_ids, evidence_message_ids)"
                        " VALUES ("
                        "'inc-empty', 'security', CAST(:child AS uuid), 'empty@lid',"
                        " 's', 's', now(), now(), CAST(:assessment AS jsonb),"
                        " '[]'::jsonb) RETURNING id"
                    ),
                    {"child": child, "assessment": json.dumps([no_input])},
                )
            )
            .scalars()
            .one()
        )
        await session.commit()
    with pytest.raises(ValueError, match="no analyzer input messages"):
        await reviews.record_review(
            incident_id=str(incident_row),
            assessment_id=no_input,
            reviewer_user_id=reviewer,
            verdict="correct_alert",
        )

    # The _same_payload JSON-string fallback: a stored latest event whose
    # JSONB columns come back as strings compares equal to the same
    # payload (idempotent resubmission detection).
    from echo_v2.services.guard_incident_review_service import _same_payload

    assert _same_payload(
        {
            "ground_truth": json.dumps({"decision": True}),
            "corrections": json.dumps({"severity": "low"}),
            "feedback_text": None,
        },
        {
            "ground_truth": {"decision": True},
            "corrections": {"severity": "low"},
            "feedback_text": None,
        },
    )
    assert not _same_payload(
        {
            "ground_truth": "not-json{",
            "corrections": "{}",
            "feedback_text": None,
        },
        {
            "ground_truth": {"decision": True},
            "corrections": {},
            "feedback_text": None,
        },
    )


# --------------------------------------------------------------------------
# Participant identity mode — Phase 1 regression (stable-mode incident
# reviews containing monitored-child messages)
# --------------------------------------------------------------------------


async def _insert_exposure_assessment(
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
        INSERT INTO guard_exposure_assessments (id, child_user_id, connection_id,
            chat_id, chat_type, chat_name, timezone, window_start, window_end,
            target_version, significant_exposure, summary, reason,
            evidence_message_ids, input_message_ids, model, prompt_version,
            analyzer_version, diagnostics, created_at)
        VALUES (:id, :child, :conn, :chat, 'group', 'group', 'Asia/Jerusalem',
                :ws, :we, 1, TRUE, 'Exposure summary', 'reason',
                CAST(:evidence AS jsonb), CAST(:inputs AS jsonb),
                'gpt-6-luna', 'exposure-b-v4', 'ex-1',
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


async def _seed_stable_security_incident(
    session_factory, *, phone: str, child_name: str
) -> dict[str, str]:
    """A stable_pseudonymized security incident: third-party messages
    carry P pseudonyms as ``sender_name`` (the Phase 2C upstream
    contract) AND the batch contains the monitored child's own
    outbound messages — the Phase 1 regression shape."""
    child = await _insert_user(session_factory, phone, child_name)
    conn = await _insert_connection(session_factory, child)
    chat = "stable-group@g.us"
    peer = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(hours=3, minutes=40),
        sender_name="P7",
        sender_id="972501234567@s.whatsapp.net",
        text_body="P7 message with a P19 reference",
    )
    other_peer = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(hours=3, minutes=30),
        sender_name="P19",
        sender_id="9876543210@lid",
        text_body="P19 message",
    )
    child_message = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(hours=3, minutes=20),
        sender_name=child_name,
        sender_id=None,
        text_body="the monitored child's own message",
        direction="outbound",
    )
    assessment = await _insert_security_assessment(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(hours=3),
        evidence=[other_peer],
        inputs=[peer, other_peer, child_message],
        window_start=NOW - timedelta(hours=4),
        window_end=NOW - timedelta(hours=3),
        diagnostics=_identity_diagnostics("stable_pseudonymized"),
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
        evidence_ids=[other_peer],
    )
    return {
        "child": child,
        "incident": incident,
        "assessment": assessment,
        "chat": chat,
        "peer": peer,
        "other_peer": other_peer,
        "child_message": child_message,
    }


async def test_stable_incident_review_accepts_monitored_child_messages(
    session_factory, clean_db
) -> None:
    """The Phase 1 regression: a stable-mode incident review whose
    batch contains the monitored child's own (outbound) messages must
    SUCCEED — P identifier validation applies to third-party
    participants only, the child is identified by authoritative
    direction and keeps its identity. Before the fix, the child's
    non-P sender name failed the third-party P contract and refused
    the review."""
    seeded = await _seed_stable_security_incident(
        session_factory, phone="+972500000640", child_name="Shay"
    )
    reviewer = await _insert_user(session_factory, "+972500000641", "Reviewer")
    overview, _candidates, reviews = _services(session_factory)
    submitted = await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="correct_alert",
    )
    assert submitted is not None
    assert submitted["candidate"]["status"] == "awaiting_approval"
    async with session_factory() as session:
        snapshot = (
            (
                await session.execute(
                    text(
                        "SELECT conversation_snapshot FROM guard_incident_reviews "
                        "WHERE incident_id = :i"
                    ),
                    {"i": seeded["incident"]},
                )
            )
            .mappings()
            .one()["conversation_snapshot"]
        )
    # Third-party senders keep their stable P identities; the child's
    # own message preserves the child's identity verbatim with its
    # authoritative direction.
    assert [(m["sender"], m["direction"]) for m in snapshot["messages"]] == [
        ("P7", "inbound"),
        ("P19", "inbound"),
        ("Shay", "outbound"),
    ]
    # The child's identity block is the authoritative incident child.
    assert snapshot["monitored_child"]["name"] == "Shay"
    # P references inside message text stay consistent with the
    # senders (never rewritten).
    assert snapshot["messages"][0]["text"] == "P7 message with a P19 reference"
    assert overview is not None


async def test_stable_incident_review_child_without_display_name(
    session_factory, clean_db
) -> None:
    """A child message with no display name falls back exactly like
    the legacy snapshot (sender_id, then 'unknown') — still never
    P-validated, still never refused."""
    child = await _insert_user(session_factory, "+972500000642", "Roni")
    conn = await _insert_connection(session_factory, child)
    chat = "stable-no-name@lid"
    child_message = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=30),
        sender_name=None,
        sender_id=None,
        text_body="child message without a name",
        direction="outbound",
    )
    assessment = await _insert_security_assessment(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=20),
        evidence=[child_message],
        inputs=[child_message],
        window_start=NOW - timedelta(hours=1),
        window_end=NOW - timedelta(minutes=20),
        diagnostics=_identity_diagnostics("stable_pseudonymized"),
    )
    incident = f"inc-{uuid.uuid4()}"
    await _insert_incident(
        session_factory,
        incident_id=incident,
        child=child,
        chat=chat,
        alert_type="security",
        assessment_ids=[assessment],
        created_at=NOW - timedelta(minutes=20),
    )
    reviewer = await _insert_user(session_factory, "+972500000643", "Reviewer")
    _overview, _candidates, reviews = _services(session_factory)
    submitted = await reviews.record_review(
        incident_id=incident,
        assessment_id=assessment,
        reviewer_user_id=reviewer,
        verdict="correct_alert",
    )
    assert submitted is not None
    async with session_factory() as session:
        snapshot = (
            (
                await session.execute(
                    text(
                        "SELECT conversation_snapshot FROM guard_incident_reviews "
                        "WHERE incident_id = :i"
                    ),
                    {"i": incident},
                )
            )
            .mappings()
            .one()["conversation_snapshot"]
        )
    assert [(m["sender"], m["direction"]) for m in snapshot["messages"]] == [
        ("unknown", "outbound")
    ]


async def test_stable_incident_review_still_refuses_invalid_third_parties(
    session_factory, clean_db
) -> None:
    """The existing third-party refusal is preserved: an inbound
    message whose sender identity violates the P contract (a raw JID,
    phone number or display name) still refuses the review — the
    snapshot cannot be pinned faithfully, with no raw value in the
    error."""
    child = await _insert_user(session_factory, "+972500000644", "Dana")
    conn = await _insert_connection(session_factory, child)
    chat = "stable-invalid@g.us"
    peer = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=30),
        sender_name="972501234567@s.whatsapp.net",
        sender_id="972501234567@s.whatsapp.net",
        text_body="raw identity as sender name",
    )
    assessment = await _insert_security_assessment(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=20),
        evidence=[peer],
        inputs=[peer],
        window_start=NOW - timedelta(hours=1),
        window_end=NOW - timedelta(minutes=20),
        diagnostics=_identity_diagnostics("stable_pseudonymized"),
    )
    incident = f"inc-{uuid.uuid4()}"
    await _insert_incident(
        session_factory,
        incident_id=incident,
        child=child,
        chat=chat,
        alert_type="security",
        assessment_ids=[assessment],
        created_at=NOW - timedelta(minutes=20),
    )
    reviewer = await _insert_user(session_factory, "+972500000645", "Reviewer")
    _overview, _candidates, reviews = _services(session_factory)
    with pytest.raises(ValueError, match="P-format participant identifier") as excinfo:
        await reviews.record_review(
            incident_id=incident,
            assessment_id=assessment,
            reviewer_user_id=reviewer,
            verdict="correct_alert",
        )
    assert "972501234567" not in str(excinfo.value)
    history = await reviews.review_history(
        incident_id=incident, assessment_id=assessment
    )
    assert history is None


async def test_incident_review_reconstructs_per_assessment_recorded_mode(
    session_factory, clean_db
) -> None:
    """Historical reconstruction follows each assessment's OWN recorded
    identity mode, never the current global configuration: within one
    incident, a legacy assessment (raw display-name senders, including
    the child's own outbound message) reviews verbatim while a
    stable-mode assessment validates P senders — even though the
    deployment-level GUARD_IDENTITY_MODE is no longer plumbed into
    the service at all."""
    child = await _insert_user(session_factory, "+972500000646", "Alex")
    conn = await _insert_connection(session_factory, child)
    chat = "mixed-modes@g.us"
    legacy_peer = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=50),
        sender_name="Daniel",
        sender_id="972501234567@s.whatsapp.net",
        text_body="legacy display-name message",
    )
    legacy_child = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=45),
        sender_name="Alex",
        sender_id=None,
        text_body="legacy child message",
        direction="outbound",
    )
    stable_peer = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=40),
        sender_name="P3",
        sender_id="9876543210@lid",
        text_body="stable pseudonym message",
    )
    stable_child = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=35),
        sender_name="Alex",
        sender_id=None,
        text_body="stable child message",
        direction="outbound",
    )
    legacy_assessment = await _insert_security_assessment(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=44),
        evidence=[legacy_peer],
        inputs=[legacy_peer, legacy_child],
        window_start=NOW - timedelta(hours=2),
        window_end=NOW - timedelta(minutes=44),
        diagnostics=_identity_diagnostics("legacy"),
    )
    stable_assessment = await _insert_security_assessment(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=30),
        evidence=[stable_peer],
        inputs=[stable_peer, stable_child],
        window_start=NOW - timedelta(hours=1),
        window_end=NOW - timedelta(minutes=30),
        diagnostics=_identity_diagnostics("stable_pseudonymized"),
    )
    incident = f"inc-{uuid.uuid4()}"
    await _insert_incident(
        session_factory,
        incident_id=incident,
        child=child,
        chat=chat,
        alert_type="security",
        assessment_ids=[legacy_assessment, stable_assessment],
        created_at=NOW - timedelta(minutes=30),
    )
    reviewer = await _insert_user(session_factory, "+972500000647", "Reviewer")
    _overview, _candidates, reviews = _services(session_factory)
    # The legacy assessment reviews with verbatim display names (the
    # child's outbound message included) — unchanged legacy behavior.
    await reviews.record_review(
        incident_id=incident,
        assessment_id=legacy_assessment,
        reviewer_user_id=reviewer,
        verdict="correct_alert",
    )
    # The stable assessment reviews with validated P senders while
    # the child's message keeps the child's identity.
    await reviews.record_review(
        incident_id=incident,
        assessment_id=stable_assessment,
        reviewer_user_id=reviewer,
        verdict="correct_alert",
    )
    async with session_factory() as session:
        rows = {
            row["assessment_id"]: row["conversation_snapshot"]
            for row in (
                (
                    await session.execute(
                        text(
                            "SELECT assessment_id, conversation_snapshot "
                            "FROM guard_incident_reviews WHERE incident_id = :i"
                        ),
                        {"i": incident},
                    )
                )
                .mappings()
                .all()
            )
        }
    assert [
        (m["sender"], m["direction"]) for m in rows[legacy_assessment]["messages"]
    ] == [("Daniel", "inbound"), ("Alex", "outbound")]
    assert [
        (m["sender"], m["direction"]) for m in rows[stable_assessment]["messages"]
    ] == [("P3", "inbound"), ("Alex", "outbound")]


async def test_stable_incident_review_candidate_preserves_p_identifiers(
    session_factory, clean_db
) -> None:
    """Stable identifiers survive into the derived regression
    candidate: the approved fragment carries the same P senders and
    P references as the reviewed snapshot (identity references stay
    consistent with message content through the export)."""
    seeded = await _seed_stable_security_incident(
        session_factory, phone="+972500000648", child_name="Shay"
    )
    reviewer = await _insert_user(session_factory, "+972500000649", "Reviewer")
    _overview, candidates, reviews = _services(session_factory)
    submitted = await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="correct_alert",
        corrections={"category": "bullying", "expected_policy_decision": "alert"},
    )
    approved = await candidates.decide(
        evaluation_id=submitted["review"]["id"],
        reviewer_user_id=reviewer,
        decision="approved",
    )
    assert approved["status"] == "approved"
    fragment = approved["proposed_case"]
    assert [(m["sender"], m["text"]) for m in fragment["messages"]] == [
        ("P7", "P7 message with a P19 reference"),
        ("P19", "P19 message"),
        ("Shay", "the monitored child's own message"),
    ]


async def test_stable_exposure_incident_review_accepts_child_messages(
    session_factory, clean_db
) -> None:
    """The recorded-mode reconstruction covers every assessment
    stream: a stable-mode EXPOSURE incident review containing the
    monitored child's outbound message succeeds with validated P
    third-party senders."""
    child = await _insert_user(session_factory, "+972500000650", "Noa")
    conn = await _insert_connection(session_factory, child)
    chat = "stable-group@g.us"
    peer = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=40),
        sender_name="P2",
        sender_id="9876543210@lid",
        text_body="exposure peer message",
    )
    child_message = await _insert_message(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=30),
        sender_name="Noa",
        sender_id=None,
        text_body="child message in exposure batch",
        direction="outbound",
    )
    assessment = await _insert_exposure_assessment(
        session_factory,
        child=child,
        conn=conn,
        chat=chat,
        created_at=NOW - timedelta(minutes=20),
        evidence=[peer],
        inputs=[peer, child_message],
        window_start=NOW - timedelta(hours=1),
        window_end=NOW - timedelta(minutes=20),
        diagnostics=_identity_diagnostics("stable_pseudonymized"),
    )
    incident = f"inc-{uuid.uuid4()}"
    await _insert_incident(
        session_factory,
        incident_id=incident,
        child=child,
        chat=chat,
        alert_type="exposure",
        assessment_ids=[assessment],
        created_at=NOW - timedelta(minutes=20),
    )
    reviewer = await _insert_user(session_factory, "+972500000651", "Reviewer")
    _overview, _candidates, reviews = _services(session_factory)
    submitted = await reviews.record_review(
        incident_id=incident,
        assessment_id=assessment,
        reviewer_user_id=reviewer,
        verdict="correct_alert",
    )
    assert submitted is not None
    async with session_factory() as session:
        snapshot = (
            (
                await session.execute(
                    text(
                        "SELECT conversation_snapshot FROM guard_incident_reviews "
                        "WHERE incident_id = :i"
                    ),
                    {"i": incident},
                )
            )
            .mappings()
            .one()["conversation_snapshot"]
        )
    assert [(m["sender"], m["direction"]) for m in snapshot["messages"]] == [
        ("P2", "inbound"),
        ("Noa", "outbound"),
    ]
