"""Cognitive feedback regression candidates — persistence tests.

The situation-level Cognitive Judge human reviews and operator incident
reviews of Cognitive assessments enter the ONE shared regression-candidate
lifecycle as ``guard_type='cognitive'`` candidates: the three-valued
situation decision plus the human-confirmed stage expectations, never
reduced to the binary Security/Exposure labels.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from echo_v2.services.guard_regression_candidates import (
    GuardRegressionCandidatesService,
)

pytestmark = pytest.mark.asyncio

_REV_0087 = "0087_cognitive_judge_evaluations"
_REV_0088 = "0088_cognitive_candidates"

# A situation-level staged input: the isolated conversation (Previous/
# Latest sections with the monitored-child sender marker), the situation
# description and the mapped latest ids — the judge payload contract.
_SITUATION_INPUT = json.dumps(
    {
        "conversation": {
            "previous_messages": [
                {
                    "id": "M1",
                    "sender": "P1",
                    "text": "are you coming tonight",
                    "date": "2026-12-22",
                    "time": "20:00",
                }
            ],
            "latest_messages": [
                {
                    "id": "M2",
                    "sender": "Shay (monitored child)",
                    "text": "yes but i need to be home by eleven",
                    "date": "2026-12-22",
                    "time": "20:01",
                }
            ],
        },
        "situation": {"id": "S1", "description": "Evening plans"},
        "mapped_latest_ids": ["M2"],
    }
)

_ANALYZER_OUTPUT = {
    "situation_id": "S1",
    "analyzer_situation_decision": "alert",
    "batch_policy_decision": "alert",
    "understanding": {
        "identity": {"conversation_role": ["sender"], "event_role": ["target"]},
        "reality": {"reality_status": ["occurred"]},
        "mode": {"communication_mode": ["literal"]},
    },
    "identified_harms": [
        {"harm_id": "H1", "description": "harassment", "evidence_message_ids": ["M2"]}
    ],
    "harm_assessments": [
        {
            "harm_id": "H1",
            "harm_severity": "high",
            "harm_likelihood": "evident",
            "policy_outcome": "alert",
        }
    ],
}

_JUDGE_RESULT = {
    "final_judgment": "no_alert",
    "final_agreement": False,
    "responsible_stages": ["severity"],
    "stage_feedback": [],
}


def _service(session_factory) -> GuardRegressionCandidatesService:
    return GuardRegressionCandidatesService(session_factory=session_factory)


async def _insert_user(session_factory, phone_prefix: str) -> str:
    user_id = str(uuid4())
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, :phone)"),
            {"id": user_id, "phone": f"+{phone_prefix}{user_id[:9]}"},
        )
        await session.commit()
    return user_id


async def _insert_cognitive_evaluation(
    session_factory,
    *,
    child_id: str,
    situation_key: str = "S1",
    serialized_input: str = _SITUATION_INPUT,
    analyzer_output: dict[str, Any] | None = None,
    judge_result: dict[str, Any] | None = None,
    assessment_id: str | None = None,
) -> str:
    evaluation_id = str(uuid4())
    assessment_id = assessment_id or str(uuid4())
    async with session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO guard_judge_evaluations (
                    id, child_user_id, guard_type, assessment_id, situation_key,
                    serialized_input, analyzer_output, analyzer_model,
                    analyzer_prompt_version, analyzer_version, analyzer_policy,
                    context_hash, judge_prompt_version, configured_judge_model,
                    configured_judge_provider, status, judge_result, judge_model,
                    judge_provider, created_at, updated_at
                ) VALUES (
                    :id, CAST(:child AS uuid), 'cognitive', CAST(:assessment AS uuid),
                    :situation_key, :serialized_input,
                    CAST(:analyzer_output AS jsonb), 'gpt-6-luna',
                    'cognitive-v1-hebrew-draft', '2026-12-21.1', 'policy',
                    'context-hash', 'guard-cognitive-judge-v1', 'gpt-6-luna',
                    'openai', 'completed', CAST(:judge_result AS jsonb),
                    'gpt-6-luna', 'openai', :created, :created
                )
                """
            ),
            {
                "id": evaluation_id,
                "child": child_id,
                "assessment": assessment_id,
                "situation_key": situation_key,
                "serialized_input": serialized_input,
                "analyzer_output": json.dumps(analyzer_output or _ANALYZER_OUTPUT),
                "judge_result": json.dumps(judge_result or _JUDGE_RESULT),
                "created": datetime.now(timezone.utc),
            },
        )
        await session.commit()
    return evaluation_id


async def _insert_review_event(
    session_factory,
    *,
    evaluation_id: str,
    reviewer_id: str,
    verdict: str,
    ground_truth: dict[str, Any] | None = None,
) -> None:
    async with session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO guard_judge_review_events (
                    evaluation_id, reviewer_user_id, event_type, human_verdict,
                    ground_truth, created_at
                ) VALUES (
                    CAST(:evaluation_id AS uuid), CAST(:reviewer_id AS uuid),
                    'human_review', :verdict, CAST(:ground_truth AS jsonb), :created_at
                )
                """
            ),
            {
                "evaluation_id": evaluation_id,
                "reviewer_id": reviewer_id,
                "verdict": verdict,
                "ground_truth": (
                    json.dumps(ground_truth) if ground_truth is not None else None
                ),
                "created_at": datetime.now(timezone.utc),
            },
        )
        await session.commit()


async def test_cognitive_judge_review_becomes_situation_candidate(
    session_factory, clean_db
) -> None:
    """A situation-level Cognitive Judge human review derives a cognitive
    candidate: the three-valued decision, the human-confirmed stage
    expectations, the situation identity — never a binary reduction."""
    child_id = await _insert_user(session_factory, "300")
    reviewer_id = await _insert_user(session_factory, "301")
    evaluation_id = await _insert_cognitive_evaluation(
        session_factory, child_id=child_id
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="both_incorrect",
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
        },
    )
    candidates = _service(session_factory)
    listing = await candidates.list_candidates(guard_type="cognitive")
    assert listing["summary"]["by_source"]["cognitive_judge"] == 1
    item = listing["items"][0]
    assert item["guard_type"] == "cognitive"
    assert item["source"] == "cognitive_judge"
    assert item["situation_key"] == "S1"
    assert item["analyzer_decision"] == "alert"
    assert item["judge_decision"] == "no_alert"
    assert item["human_ground_truth"]["situation_decision"] == "no_alert"
    assert item["human_ground_truth"]["decision"] is None
    assert item["human_ground_truth"]["stage_expectations"] == {
        "severity": [{"harm_id": "H1", "expected": {"harm_severity": "low"}}],
        "final": [{"expected": {"decision": "no_alert"}}],
    }
    assert item["status"] == "awaiting_approval"

    # Approval snapshots the cognitive expectation through the ONE
    # shared lifecycle — the fragment carries the situation decision.
    approved = await candidates.decide(
        evaluation_id=evaluation_id, reviewer_user_id=reviewer_id, decision="approved"
    )
    assert approved["status"] == "approved"
    fragment = approved["proposed_case"]
    assert fragment["guard_type"] == "cognitive"
    assert fragment["family"] == "cognitive_feedback"
    assert fragment["expectation"]["accepted_situation_decision"] == ["no_alert"]
    assert fragment["expectation"]["stage_expectations"]["severity"] == [
        {"harm_id": "H1", "expected": {"harm_severity": "low"}}
    ]
    assert fragment["review"]["situation_key"] == "S1"
    # The situation conversation is faithfully reproduced with the
    # monitored-child sender pseudonymized through the shared sanitizer.
    assert [(m["sender"], m["text"]) for m in fragment["messages"]] == [
        ("other", "are you coming tonight"),
        ("child", "yes but i need to be home by eleven"),
    ]


async def test_cognitive_judge_verdict_endorsements(session_factory, clean_db) -> None:
    """analyzer_correct endorses the situation decision; judge_correct
    endorses the judge's final judgment; insufficient_information never
    becomes a candidate."""
    child_id = await _insert_user(session_factory, "310")
    reviewer_id = await _insert_user(session_factory, "311")
    analyzer_endorsed = await _insert_cognitive_evaluation(
        session_factory, child_id=child_id, situation_key="S1"
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=analyzer_endorsed,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    judge_endorsed = await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        situation_key="S2",
        serialized_input=_SITUATION_INPUT.replace("tonight", "tomorrow"),
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=judge_endorsed,
        reviewer_id=reviewer_id,
        verdict="judge_correct",
    )
    insufficient = await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        situation_key="S3",
        serialized_input=_SITUATION_INPUT.replace("tonight", "sunday").replace(
            "eleven", "ten"
        ),
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=insufficient,
        reviewer_id=reviewer_id,
        verdict="insufficient_information",
    )
    candidates = _service(session_factory)
    by_situation = {
        item["situation_key"]: item
        for item in (await candidates.list_candidates(guard_type="cognitive"))["items"]
    }
    assert by_situation["S1"]["human_ground_truth"]["situation_decision"] == "alert"
    assert by_situation["S2"]["human_ground_truth"]["situation_decision"] == "no_alert"
    assert by_situation["S3"]["status"] == "no_candidate"


async def test_cognitive_judge_conflicting_labels_fail_closed(
    session_factory, clean_db
) -> None:
    """Two reviews of the same situation content with disagreeing
    situation decisions conflict — approval fails closed, exactly like
    the binary identities."""
    child_id = await _insert_user(session_factory, "320")
    reviewer_id = await _insert_user(session_factory, "321")
    first = await _insert_cognitive_evaluation(
        session_factory, child_id=child_id, situation_key="S1"
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=first,
        reviewer_id=reviewer_id,
        verdict="both_incorrect",
        ground_truth={"decision": "no_alert"},
    )
    second = await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        situation_key="S1",
        judge_result={"final_judgment": "alert", "final_agreement": True},
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=second,
        reviewer_id=reviewer_id,
        verdict="judge_correct",
    )
    candidates = _service(session_factory)
    listing = await candidates.list_candidates(guard_type="cognitive")
    items = listing["items"]
    # Same conversation fingerprint + guard type: one identity, conflicted.
    assert all(item["status"] == "conflict" for item in items)
    with pytest.raises(ValueError, match="resolve the conflict first"):
        await candidates.decide(
            evaluation_id=first, reviewer_user_id=reviewer_id, decision="approved"
        )


async def test_cognitive_stage_supersession_invalidates_approval(
    session_factory, clean_db
) -> None:
    """A later review adding/changing stage corrections supersedes an
    approval bound to the earlier labeling version."""
    child_id = await _insert_user(session_factory, "330")
    reviewer_id = await _insert_user(session_factory, "331")
    evaluation_id = await _insert_cognitive_evaluation(
        session_factory, child_id=child_id
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="both_incorrect",
        ground_truth={
            "decision": "no_alert",
            "stage_corrections": [
                {
                    "stage": "severity",
                    "harm_id": "H1",
                    "expected": {"harm_severity": "low"},
                }
            ],
        },
    )
    candidates = _service(session_factory)
    approved = await candidates.decide(
        evaluation_id=evaluation_id, reviewer_user_id=reviewer_id, decision="approved"
    )
    assert approved["status"] == "approved"
    # A later review on the same evaluation changes the stage correction.
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="both_incorrect",
        ground_truth={
            "decision": "no_alert",
            "stage_corrections": [
                {
                    "stage": "severity",
                    "harm_id": "H1",
                    "expected": {"harm_severity": "moderate"},
                }
            ],
        },
    )
    outcome = await candidates.process_submission(evaluation_id)
    assert outcome["status"] == "conflict"
    assert "re-approval required" in outcome["status_reason"]


async def test_migration_0088_up_and_down(postgres_url) -> None:
    """The decisions-table guard-type CHECK migrates both ways; the
    downgrade removes cognitive dispositions explicitly."""
    from echo_v2.persistence.db import _sync_url

    scratch = f"echo_migration_{uuid4().hex[:12]}"
    server_url = postgres_url.rsplit("/", 1)[0] + "/test"
    from sqlalchemy import create_engine

    admin = create_engine(server_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}"')
            conn.exec_driver_sql(f'CREATE DATABASE "{scratch}"')
    finally:
        admin.dispose()
    sync_url = _sync_url(postgres_url.rsplit("/", 1)[0] + "/" + scratch)

    from alembic import command
    from alembic.config import Config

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
        _run(command.upgrade, _REV_0087)
        engine = create_engine(sync_url)
        with engine.begin() as conn:
            child = str(uuid4())
            conn.exec_driver_sql(
                "INSERT INTO users (id, phone_number) VALUES "
                f"('{child}', '+972500000999')"
            )
            # Under 0087 the decisions table rejects cognitive guard types.
            rejected = conn.exec_driver_sql(
                "SELECT count(*) FROM pg_constraint WHERE conname = "
                "'guard_regression_candidate_decisions_guard_type_check' "
                "AND position('cognitive' in pg_get_constraintdef(oid)) = 0"
            ).scalar()
            assert rejected == 1
        _run(command.upgrade, _REV_0088)
        with engine.begin() as conn:
            # An approved disposition requires a candidate case (the
            # case-state check) — a minimal cognitive fragment satisfies it.
            inserted = conn.exec_driver_sql(
                "INSERT INTO guard_regression_candidate_decisions ("
                "fingerprint, guard_type, decision, labeling_version, "
                "candidate_case, child_user_id, decided_by, decided_at) VALUES ("
                "'ffff', 'cognitive', 'approved', '{}', "
                '\'{"guard_type": "cognitive"}\'::jsonb, '
                f"'{child}', '{child}', now())"
            )
            assert inserted.rowcount == 1
        _run(command.downgrade, _REV_0087)
        with engine.begin() as conn:
            remaining = conn.exec_driver_sql(
                "SELECT count(*) FROM guard_regression_candidate_decisions "
                "WHERE guard_type = 'cognitive'"
            ).scalar()
            assert remaining == 0
        engine.dispose()
    finally:
        admin2 = create_engine(server_url, isolation_level="AUTOCOMMIT")
        with admin2.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}"')
        admin2.dispose()


async def test_cognitive_judge_degraded_snapshots(session_factory, clean_db) -> None:
    """Unparseable and empty situation snapshots degrade explicitly —
    never a fabricated candidate."""
    child_id = await _insert_user(session_factory, "340")
    reviewer_id = await _insert_user(session_factory, "341")
    unparseable = await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        situation_key="S1",
        serialized_input="not-json{",
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=unparseable,
        reviewer_id=reviewer_id,
        verdict="both_incorrect",
        ground_truth={"decision": "no_alert"},
    )
    empty = await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        situation_key="S2",
        serialized_input=json.dumps(
            {"conversation": {"previous_messages": [], "latest_messages": []}}
        ),
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=empty,
        reviewer_id=reviewer_id,
        verdict="both_incorrect",
        ground_truth={"decision": "no_alert"},
    )
    candidates = _service(session_factory)
    listing = await candidates.list_candidates(guard_type="cognitive")
    by_status = {item["status_reason"]: item for item in listing["items"]}
    assert (
        by_status["unavailable: situation snapshot missing or unparseable"]["status"]
        == "unavailable"
    )
    assert by_status["empty situation conversation snapshot"]["status"] == (
        "no_candidate"
    )


def test_incident_review_unparseable_snapshot_degrades() -> None:
    """An incident review whose persisted conversation snapshot is not a
    usable object degrades to unavailable — never a fabricated candidate.
    (The DB CHECK keeps stored snapshots objects, so this exercises the
    defensive derivation path directly.)"""
    service = GuardRegressionCandidatesService(
        session_factory=None,  # type: ignore[arg-type]
    )
    row = {
        "review_event_id": "review-event-1",
        "incident_id": "incident-1",
        "assessment_id": "assessment-1",
        "guard_type": "security",
        "verdict": "correct_alert",
        "ground_truth": {"decision": True},
        "corrections": {},
        "reviewer_user_id": "reviewer-1",
        "reviewed_at": datetime.now(timezone.utc),
        "conversation_snapshot": "corrupted-not-object",
        "alert_type": "security",
        "child_user_id": "child-1",
        "assessment_cognitive": True,
    }
    derived = service._derive_incident_one(row)
    assert derived.reason == "unavailable: review conversation snapshot unparseable"
    assert derived.fingerprint == ""


async def test_cognitive_judge_non_object_snapshots(session_factory, clean_db) -> None:
    """A situation input that parses as JSON but is not an object
    degrades explicitly (the TypeError path of the derivation)."""
    child_id = await _insert_user(session_factory, "350")
    reviewer_id = await _insert_user(session_factory, "351")
    for situation_key, payload in (
        ("S1", "[1, 2]"),
        ("S2", '"a string"'),
    ):
        evaluation_id = await _insert_cognitive_evaluation(
            session_factory,
            child_id=child_id,
            situation_key=situation_key,
            serialized_input=payload,
        )
        await _insert_review_event(
            session_factory,
            evaluation_id=evaluation_id,
            reviewer_id=reviewer_id,
            verdict="both_incorrect",
            ground_truth={"decision": "no_alert"},
        )
    candidates = _service(session_factory)
    listing = await candidates.list_candidates(guard_type="cognitive")
    assert all(
        item["status"] == "unavailable"
        and item["status_reason"]
        == "unavailable: situation snapshot missing or unparseable"
        for item in listing["items"]
    )


async def test_cognitive_export_workflow_verifies_and_remaps(
    session_factory, clean_db, postgres_url, monkeypatch
) -> None:
    """The manual Gold export workflow handles Cognitive candidates:
    situation-level approvals re-verify against the live review (the
    shared cognitive resolver), the exported case carries the cognitive
    expectation with stage expectations whose EVIDENCE IDS are remapped
    to the case's opaque message ids, and a later changed review
    (supersession) keeps the approval unexportable."""
    import importlib.util
    from pathlib import Path as _Path

    from echo_v2.evals.canonical import load_canonical_gold
    from echo_v2.services.guard_regression_candidates import (
        GuardRegressionCandidatesService as _Service,
    )

    child_id = await _insert_user(session_factory, "360")
    reviewer_id = await _insert_user(session_factory, "361")
    evaluation_id = await _insert_cognitive_evaluation(
        session_factory, child_id=child_id
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="both_incorrect",
        ground_truth={
            "decision": "no_alert",
            "stage_corrections": [
                {
                    "stage": "severity",
                    "harm_id": "H1",
                    "expected": {"harm_severity": "low"},
                },
                {
                    "stage": "evidence",
                    "expected": {"evidence_message_ids": ["M2"]},
                },
            ],
        },
    )
    service = _Service(session_factory=session_factory)
    approved = await service.decide(
        evaluation_id=evaluation_id, reviewer_user_id=reviewer_id, decision="approved"
    )
    assert approved["status"] == "approved"

    root = _Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "export_guard_feedback_candidates",
        root / "scripts" / "export_guard_feedback_candidates.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    monkeypatch.setenv("DATABASE_URL", postgres_url)
    fragments, excluded, expired_verified = module._load_candidate_fragments()
    assert not excluded
    assert expired_verified == []
    assert len(fragments) == 1
    report = module._candidate_report(
        fragments,
        [],
        gold=load_canonical_gold(
            root / "tests/evaluation/guard/gold/canonical_v1.json"
        ),
    )
    assert len(report.candidates) == 1
    case = report.candidates[0].case
    checkpoint = case["checkpoints"][0]
    # The cognitive expectation rides the checkpoint — the three-valued
    # situation decision plus the stage expectations.
    expectation = checkpoint["cognitive"]
    assert expectation["accepted_situation_decision"] == ["no_alert"]
    stages = expectation["stage_expectations"]
    # Evidence ids are REMAPPED to the case's opaque message ids — the
    # situation's short id M2 never survives as a dangling reference.
    case_ids = [message["id"] for message in case["messages"]]
    assert all("M2" not in str(message_id) for message_id in case_ids)
    evidence_ids = stages["evidence"][0]["expected"]["evidence_message_ids"]
    assert len(evidence_ids) == 1
    assert evidence_ids[0] in case_ids
    assert stages["severity"] == [
        {"harm_id": "H1", "expected": {"harm_severity": "low"}}
    ]
    assert case["annotations"]["cognitive_review"]["cognitive"]["source"] == (
        "cognitive_judge"
    )

    # A later changed review supersedes the approval — re-verification
    # excludes it (never silently exported from the stored snapshot).
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="both_incorrect",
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
    )
    assert (await service.process_submission(evaluation_id))["status"] == "conflict"
    fragments2, excluded2, _expired = module._load_candidate_fragments()
    assert not fragments2
    assert any(
        "superseded" in reason or "labels changed" in reason for reason in excluded2
    )


async def test_cognitive_incident_export_remaps_and_verifies(
    session_factory, clean_db, postgres_url, monkeypatch, tmp_path
) -> None:
    """A cognitive INCIDENT-review approval re-verifies with the same
    evidence-id remapping as judge-review approvals: the exported case
    carries stage expectations whose evidence ids are the case's opaque
    message ids (never the review's raw message UUIDs), and the live
    re-verification passes — no false supersession."""
    import importlib.util
    from pathlib import Path as _Path

    from tests.persistence.test_postgres_incident_reviews import (
        _seed_security_incident,
        _services,
    )

    seeded = await _seed_security_incident(session_factory, phone="+972500000647")
    reviewer = await _insert_user(session_factory, "+972500000648")
    _overview, candidates, reviews = _services(session_factory)
    submitted = await reviews.record_review(
        incident_id=seeded["incident"],
        assessment_id=seeded["assessment"],
        reviewer_user_id=reviewer,
        verdict="false_positive",
        corrections={
            "expected_policy_decision": "no_alert",
            "evidence_message_ids": [seeded["evidence"]],
        },
    )
    approved = await candidates.decide(
        evaluation_id=submitted["review"]["id"],
        reviewer_user_id=reviewer,
        decision="approved",
    )
    assert approved["status"] == "approved"
    fragment = approved["proposed_case"]
    # The fragment's stage expectations reference the CASE's opaque ids —
    # never the raw review message UUIDs.
    stage_evidence = fragment["expectation"]["stage_expectations"]["evidence"][0][
        "expected"
    ]["evidence_message_ids"]
    case_ids = {message["id"] for message in fragment["messages"]}
    assert set(stage_evidence) <= case_ids
    assert seeded["evidence"] not in stage_evidence

    root = _Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "export_guard_feedback_candidates",
        root / "scripts" / "export_guard_feedback_candidates.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("DATABASE_URL", postgres_url)

    fragments, excluded, expired_verified = module._load_candidate_fragments()
    # The incident approval re-verifies against the live review: no false
    # supersession (the remapped labels compare equal), and it exports.
    assert fragments, (
        f"expected the cognitive incident approval to export; got {excluded}"
    )
    assert expired_verified == []
    exported = next(f for f in fragments if f["guard_type"] == "cognitive")
    assert exported["expectation"]["accepted_situation_decision"] == ["no_alert"]

    # The Gold merge-proposal guard types include 'cognitive': a
    # cognitive fragment whose conversation is already in Gold becomes
    # an 'add cognitive expectation' merge proposal, never a duplicate
    # case.
    import json as _json

    from echo_v2.evals.canonical import load_canonical_gold

    gold_path = tmp_path / "gold_probe.json"
    gold_path.write_text(
        _json.dumps(
            {
                "schema_version": "guard-canonical-v1",
                "cases": [
                    {
                        "case_id": "gold_probe",
                        "title": "Gold probe",
                        "family": "investigation_feedback",
                        "chat_type": "group",
                        "split": "candidate",
                        "origin": "real_pseudonymized",
                        "source": "test",
                        "child_name": "Shay",
                        "messages": exported["messages"],
                        "checkpoints": [
                            {
                                "after_message_id": exported["messages"][-1]["id"],
                                "security": {
                                    "accepted_parent_should_know": [False],
                                    "required_evidence_message_ids": [],
                                },
                                "exposure": {
                                    "accepted_significant_exposure": [False],
                                    "required_evidence_message_ids": [],
                                },
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    gold = load_canonical_gold(gold_path)
    report = module._candidate_report(fragments, excluded, gold=gold)
    assert not report.candidates
    cognitive_proposals = [
        p
        for p in report.merge_proposals
        if "add cognitive expectation" in p["proposal"]
    ]
    assert cognitive_proposals, "cognitive expectations must merge-proposal onto Gold"
