"""Investigation regression candidates — Postgres integration tests.

Covers the synchronous feedback lifecycle: submission outcomes, ground-truth
resolution against persisted snapshots, label corrections (latest wins,
audit preserved), idempotency, (fingerprint, guard_type) identity,
approve/reject dispositions with labeling-version binding, retention
behavior, and the strict separation from representative sampling / PPI.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from echo_v2.services.guard_judges_service import (
    GuardJudgeRuntimeConfig,
    GuardJudgesService,
)
from echo_v2.services.guard_regression_candidates import (
    GuardRegressionCandidatesService,
)

pytestmark = pytest.mark.asyncio

_REV_0081 = "0081_analyzer_categories"
_REV_0082 = "0082_investigation_candidates"


async def test_migration_0082_up_and_down(postgres_url) -> None:
    """The ground-truth column and decisions table migrate both ways."""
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
        _run(command.upgrade, _REV_0081)
        engine = create_engine(sync_url)
        with engine.begin() as conn:
            exists = conn.exec_driver_sql(
                "SELECT to_regclass('guard_regression_candidate_decisions')"
            ).scalar()
            assert exists is None
            column = conn.exec_driver_sql(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = 'guard_judge_review_events' "
                "AND column_name = 'ground_truth'"
            ).scalar()
            assert column == 0
        _run(command.upgrade, _REV_0082)
        with engine.begin() as conn:
            exists = conn.exec_driver_sql(
                "SELECT to_regclass('guard_regression_candidate_decisions')"
            ).scalar()
            assert exists is not None
            column = conn.exec_driver_sql(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = 'guard_judge_review_events' "
                "AND column_name = 'ground_truth'"
            ).scalar()
            assert column == 1
            constraint = conn.exec_driver_sql(
                "SELECT count(*) FROM pg_constraint WHERE conname = "
                "'guard_judge_review_events_ground_truth_check'"
            ).scalar()
            assert constraint == 1
        _run(command.downgrade, _REV_0081)
        with engine.begin() as conn:
            exists = conn.exec_driver_sql(
                "SELECT to_regclass('guard_regression_candidate_decisions')"
            ).scalar()
            assert exists is None
            column = conn.exec_driver_sql(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = 'guard_judge_review_events' "
                "AND column_name = 'ground_truth'"
            ).scalar()
            assert column == 0
        engine.dispose()
    finally:
        admin2 = create_engine(server_url, isolation_level="AUTOCOMMIT")
        with admin2.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}"')
        admin2.dispose()


_SECURITY_INPUT = (
    '{"monitored_child":{"name":"Ari"},"chat":{"type":"group"},'
    '"window":{"start":"2026-12-01T00:00:00+00:00",'
    '"end":"2026-12-01T01:00:00+00:00"},"messages":'
    '[{"id":"message-1","sender":"Parent","text":"Please call me"}]}'
)


def _runtime() -> GuardJudgeRuntimeConfig:
    return GuardJudgeRuntimeConfig(
        enabled=True,
        sampling_rate=0.0,
        provider="openai",
        model="gpt-5.4",
        reasoning_effort="medium",
        timeout_seconds=60,
        max_retries=1,
        snapshot_retention_days=30,
    )


def _gold_file(tmp_path: Path, decision: bool) -> Path:
    payload = {
        "schema_version": "guard-canonical-v1",
        "cases": [
            {
                "case_id": "gold_probe",
                "title": "Gold probe",
                "family": "probe",
                "chat_type": "group",
                "split": "dev",
                "origin": "synthetic",
                "source": "test",
                "child_name": "Shay",
                "messages": [
                    {
                        "id": "g1",
                        "sender": "Parent",
                        "text": "Please call me",
                    }
                ],
                "checkpoints": [
                    {
                        "after_message_id": "g1",
                        "security": {
                            "accepted_parent_should_know": [decision],
                            "required_evidence_message_ids": [],
                        },
                        "exposure": {
                            "accepted_significant_exposure": [decision],
                            "required_evidence_message_ids": [],
                        },
                    }
                ],
            }
        ],
    }
    path = tmp_path / "gold.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


async def _insert_user(session_factory, phone_prefix: str) -> str:
    user_id = str(uuid4())
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, :phone)"),
            {"id": user_id, "phone": f"+{phone_prefix}{user_id[:9]}"},
        )
        await session.commit()
    return user_id


async def _insert_evaluation(
    session_factory,
    *,
    child_id: str,
    serialized_input: str = _SECURITY_INPUT,
    analyzer_output: dict[str, Any],
    judge_result: dict[str, Any],
    guard_type: str = "security",
) -> str:
    evaluation_id, assessment_id = str(uuid4()), str(uuid4())
    async with session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO guard_judge_evaluations (
                    id, child_user_id, guard_type, assessment_id, serialized_input,
                    analyzer_output, analyzer_model, analyzer_prompt_version,
                    analyzer_version, analyzer_policy, context_hash,
                    judge_prompt_version, configured_judge_model,
                    configured_judge_provider, status, judge_result, judge_model,
                    judge_provider, created_at, updated_at
                ) VALUES (
                    :id, :child, :guard_type, :assessment, :serialized_input,
                    CAST(:analyzer_output AS jsonb), 'gpt-5.6-luna',
                    'prompt-v1', 'version-v1', 'policy', 'context-hash',
                    'judge-prompt-v1', 'gpt-5.4', 'openai', 'completed',
                    CAST(:judge_result AS jsonb), 'gpt-5.4', 'openai',
                    :created, :created
                )
                """
            ),
            {
                "id": evaluation_id,
                "child": child_id,
                "guard_type": guard_type,
                "assessment": assessment_id,
                "serialized_input": serialized_input,
                "analyzer_output": json.dumps(analyzer_output),
                "judge_result": json.dumps(judge_result),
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
    created_at: datetime | None = None,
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
                "created_at": created_at or datetime.now(timezone.utc),
            },
        )
        await session.commit()


_SECURITY_EVALUATION = {
    "analyzer_output": {
        "parent_should_know": False,
        "child_role": "target",
        "reason": "no concern",
        "evidence_message_ids": [],
    },
    "judge_result": {
        "verdict": "incorrect",
        "score": 0.0,
        "failure_categories": ["potential_false_negative"],
        "explanation": "missed concern",
        "expected_correction": {
            "decision": True,
            "category": None,
            "child_role": "target",
            "evidence_message_ids": ["message-1"],
        },
        "evidence_message_ids": ["message-1"],
    },
}

_EXPOSURE_EVALUATION = {
    "analyzer_output": {
        "significant_exposure": False,
        "category": None,
        "reason": "no exposure",
        "evidence_message_ids": [],
    },
    "judge_result": {
        "verdict": "incorrect",
        "score": 0.0,
        "failure_categories": ["potential_false_negative"],
        "explanation": "missed bullying",
        "expected_correction": {
            "decision": True,
            "category": "bullying",
            "child_role": None,
            "evidence_message_ids": ["message-1"],
        },
        "evidence_message_ids": ["message-1"],
    },
}


def _service(session_factory, gold_path: str | None = None):
    return GuardRegressionCandidatesService(
        session_factory=session_factory, gold_path=gold_path
    )


async def test_submission_outcome_immediately_available(session_factory, clean_db):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    judges = GuardJudgesService(
        session_factory=session_factory,
        security=_runtime(),
        exposure=_runtime(),
        daily_cost_limit_usd=10,
    )
    candidates = _service(session_factory)

    assert await judges.record_human_review(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        human_verdict="judge_correct",
    )
    outcome = await candidates.outcome_for_evaluation(evaluation_id)
    assert outcome is not None
    assert outcome["status"] == "awaiting_approval"
    assert outcome["human_ground_truth"]["decision"] is True
    assert outcome["human_ground_truth"]["child_role"] == "target"
    assert outcome["human_ground_truth"]["source"] == "judge_correction"

    listing = await candidates.list_candidates()
    assert listing["summary"]["awaiting_approval"] == 1
    assert listing["items"][0]["evaluation_id"] == evaluation_id
    assert listing["items"][0]["judge_decision"] == "true"
    assert listing["items"][0]["analyzer_decision"] == "false"


async def test_correction_latest_verdict_wins_with_full_audit(
    session_factory, clean_db, tmp_path
):
    """Mirrors the production verification case (Exposure, false → true)."""
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        guard_type="exposure",
        analyzer_output=_EXPOSURE_EVALUATION["analyzer_output"],
        judge_result=_EXPOSURE_EVALUATION["judge_result"],
    )
    earlier = datetime.now(timezone.utc) - timedelta(hours=2)
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
        created_at=earlier,
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="judge_correct",
    )
    candidates = _service(session_factory, gold_path=str(_gold_file(tmp_path, True)))

    listing = await candidates.list_candidates(guard_type="exposure")
    assert listing["summary"] == {
        "awaiting_approval": 0,
        "approved": 0,
        "conflicts": 0,
        "in_gold": 1,
        "rejected_or_unavailable": 0,
    }
    assert len(listing["items"]) == 1
    item = listing["items"][0]
    assert item["human_ground_truth"]["decision"] is True
    assert item["human_ground_truth"]["category"] == "bullying"

    # The earlier verdict survives in the append-only audit trail only.
    async with session_factory() as session:
        events = (
            (
                await session.execute(
                    text(
                        "SELECT human_verdict FROM guard_judge_review_events "
                        "WHERE evaluation_id = CAST(:id AS uuid) "
                        "ORDER BY created_at"
                    ),
                    {"id": evaluation_id},
                )
            )
            .scalars()
            .all()
        )
    assert events == ["analyzer_correct", "judge_correct"]
    assert listing["summary"]["awaiting_approval"] == 0


async def test_idempotent_resubmission_keeps_one_candidate(session_factory, clean_db):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    candidates = _service(session_factory)
    for _ in range(2):
        await _insert_review_event(
            session_factory,
            evaluation_id=evaluation_id,
            reviewer_id=reviewer_id,
            verdict="judge_correct",
        )
    listing = await candidates.list_candidates()
    assert listing["summary"]["awaiting_approval"] == 1
    assert len(listing["items"]) == 1


async def test_guard_types_are_independent_identities(session_factory, clean_db):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    security_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    exposure_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        guard_type="exposure",
        analyzer_output=_EXPOSURE_EVALUATION["analyzer_output"],
        judge_result=_EXPOSURE_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=security_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=exposure_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    candidates = _service(session_factory)
    listing = await candidates.list_candidates()
    # Same conversation fingerprint, two guard types: two independent
    # candidates, never a conflict between them.
    assert listing["summary"]["awaiting_approval"] == 2
    assert {item["guard_type"] for item in listing["items"]} == {
        "security",
        "exposure",
    }


async def test_conflicting_ground_truths_same_guard_type(session_factory, clean_db):
    child_id = await _insert_user(session_factory, "100")
    first_reviewer = await _insert_user(session_factory, "200")
    second_reviewer = await _insert_user(session_factory, "300")
    first_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    second_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output={
            "parent_should_know": True,
            "child_role": "target",
            "reason": "concern",
            "evidence_message_ids": [],
        },
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=first_id,
        reviewer_id=first_reviewer,
        verdict="analyzer_correct",
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=second_id,
        reviewer_id=second_reviewer,
        verdict="analyzer_correct",
    )
    candidates = _service(session_factory)
    listing = await candidates.list_candidates()
    assert listing["summary"]["conflicts"] == 1
    assert "conflicting human ground truths" in listing["items"][0]["status_reason"]


async def test_approval_binds_to_labeling_version(session_factory, clean_db):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    candidates = _service(session_factory)

    approved = await candidates.decide(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert approved is not None
    assert approved["status"] == "approved"
    assert approved["proposed_case"]["expectation"]["accepted_parent_should_know"] == [
        False
    ]

    listing = await candidates.list_candidates()
    assert listing["summary"]["approved"] == 1

    # A later corrected verdict supersedes the approval → re-approval needed.
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="judge_correct",
    )
    superseded = await candidates.outcome_for_evaluation(evaluation_id)
    assert superseded is not None
    assert superseded["status"] == "conflict"
    assert "re-approval required" in superseded["status_reason"]
    assert superseded["human_ground_truth"]["decision"] is True

    reapproved = await candidates.decide(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert reapproved is not None
    assert reapproved["status"] == "approved"


async def test_rejection_and_new_version_reverts_to_awaiting(session_factory, clean_db):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    candidates = _service(session_factory)
    await candidates.decide(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        decision="rejected",
        note="not a regression",
    )
    listing = await candidates.list_candidates()
    assert listing["summary"]["rejected_or_unavailable"] == 1
    assert listing["items"][0]["status"] == "rejected"

    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="judge_correct",
    )
    outcome = await candidates.outcome_for_evaluation(evaluation_id)
    assert outcome is not None
    assert outcome["status"] == "awaiting_approval"


async def test_approved_candidate_survives_evaluation_deletion(
    session_factory, clean_db
):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    candidates = _service(session_factory)
    approved = await candidates.decide(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert approved is not None
    fragment = approved["proposed_case"]

    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM guard_judge_evaluations WHERE id = CAST(:id AS uuid)"),
            {"id": evaluation_id},
        )
        await session.commit()

    # The candidate is no longer derivable (source records expired —
    # amendment: nothing tracks expired candidates), but the approved
    # disposition and its case snapshot survive for the export.
    listing = await candidates.list_candidates()
    assert listing["summary"] == {
        "awaiting_approval": 0,
        "approved": 0,
        "conflicts": 0,
        "in_gold": 0,
        "rejected_or_unavailable": 0,
    }
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT decision, candidate_case "
                        "FROM guard_regression_candidate_decisions"
                    )
                )
            )
            .mappings()
            .all()
        )
    assert len(rows) == 1
    assert rows[0]["decision"] == "approved"
    assert rows[0]["candidate_case"]["fingerprint"] == fragment["fingerprint"]
    assert rows[0]["candidate_case"]["expectation"] == fragment["expectation"]


async def test_disposition_cascades_on_child_account_deletion(
    session_factory, clean_db
):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    candidates = _service(session_factory)
    await candidates.decide(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM users WHERE id = CAST(:id AS uuid)"),
            {"id": child_id},
        )
        await session.commit()
        remaining = await session.scalar(
            text("SELECT count(*) FROM guard_regression_candidate_decisions")
        )
    assert remaining == 0


async def test_both_incorrect_requires_explicit_ground_truth(session_factory, clean_db):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    judges = GuardJudgesService(
        session_factory=session_factory,
        security=_runtime(),
        exposure=_runtime(),
        daily_cost_limit_usd=10,
    )
    with pytest.raises(ValueError, match="both_incorrect requires explicit"):
        await judges.record_human_review(
            evaluation_id=evaluation_id,
            reviewer_user_id=reviewer_id,
            human_verdict="both_incorrect",
        )
    assert await judges.record_human_review(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        human_verdict="both_incorrect",
        ground_truth={"decision": True, "child_role": "target"},
    )
    outcome = await _service(session_factory).outcome_for_evaluation(evaluation_id)
    assert outcome is not None
    assert outcome["human_ground_truth"]["source"] == "explicit"
    assert outcome["human_ground_truth"]["decision"] is True


async def test_explicit_ground_truth_guard_type_validation(session_factory, clean_db):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    judges = GuardJudgesService(
        session_factory=session_factory,
        security=_runtime(),
        exposure=_runtime(),
        daily_cost_limit_usd=10,
    )
    with pytest.raises(ValueError, match="invalid explicit child role"):
        await judges.record_human_review(
            evaluation_id=evaluation_id,
            reviewer_user_id=reviewer_id,
            human_verdict="both_incorrect",
            ground_truth={"decision": True, "child_role": "wizard"},
        )


async def test_non_candidate_outcomes(session_factory, clean_db):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    insufficient_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    # A different conversation — candidate rows collapse by (fingerprint,
    # guard type), so same-conversation evaluations would share one row.
    operational_input = _SECURITY_INPUT.replace("Please call me", "Please call me now")
    operational_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        serialized_input=operational_input,
        analyzer_output={
            "parent_should_know": None,
            "child_role": None,
            "reason": "incomplete_media_evidence",
            "evidence_message_ids": [],
        },
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=insufficient_id,
        reviewer_id=reviewer_id,
        verdict="insufficient_information",
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=operational_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    candidates = _service(session_factory)
    listing = await candidates.list_candidates()
    assert listing["summary"]["rejected_or_unavailable"] == 2
    reasons = {
        item["evaluation_id"]: item["status_reason"] for item in listing["items"]
    }
    assert "insufficient_information" in reasons[insufficient_id]
    assert "operational null" in reasons[operational_id]
    # No scored candidate → deciding is rejected with the reason.
    with pytest.raises(ValueError, match="without ground truth"):
        await candidates.decide(
            evaluation_id=insufficient_id,
            reviewer_user_id=reviewer_id,
            decision="approved",
        )


async def test_gold_conflict_status(session_factory, clean_db, tmp_path):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    # Gold contains the same conversation with the opposite decision.
    candidates = _service(session_factory, gold_path=str(_gold_file(tmp_path, True)))
    listing = await candidates.list_candidates()
    assert listing["summary"]["conflicts"] == 1
    assert "different accepted decision" in listing["items"][0]["status_reason"]
    assert listing["gold_source"]["available"] is True
    assert listing["gold_source"]["sha256"]


async def test_gold_unavailable_degrades_gracefully(
    session_factory, clean_db, tmp_path
):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    missing = tmp_path / "does-not-exist.json"
    candidates = _service(session_factory, gold_path=str(missing))
    listing = await candidates.list_candidates()
    assert listing["gold_source"]["available"] is False
    # Never fabricated as in_gold or conflict without the Gold file.
    assert listing["items"][0]["status"] == "awaiting_approval"


async def test_representative_sampling_stays_isolated(session_factory, clean_db):
    """Investigation candidates never read representative sampling state."""
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    # A representative sample + sample-keyed representative_review event on a
    # different conversation: invisible to the candidate derivation.
    async with session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO guard_review_samples (
                    id, evaluation_id, assessment_id, guard_type,
                    analyzer_decision, judge_decision,
                    analyzer_model, analyzer_prompt_version, analyzer_version,
                    judge_prompt_version, inclusion_probability,
                    sampling_policy_version, status, selection_decided_at,
                    evaluation_created_at
                ) VALUES (
                    gen_random_uuid(), CAST(:evaluation_id AS uuid),
                    gen_random_uuid(), 'security', 'false', 'true',
                    'm', 'p', 'v', 'jp', 1.0, 'stratified-v1:test',
                    'selected', :created, :created
                )
                """
            ),
            {"evaluation_id": evaluation_id, "created": datetime.now(timezone.utc)},
        )
        sample_id = (
            await session.execute(text("SELECT id FROM guard_review_samples LIMIT 1"))
        ).scalar_one()
        await session.execute(
            text(
                """
                INSERT INTO guard_judge_review_events (
                    sample_id, reviewer_user_id, event_type, human_verdict
                ) VALUES (
                    CAST(:sample_id AS uuid), CAST(:reviewer_id AS uuid),
                    'representative_review', 'true'
                )
                """
            ),
            {"sample_id": sample_id, "reviewer_id": reviewer_id},
        )
        await session.commit()
    listing = await _service(session_factory).list_candidates()
    assert listing["summary"]["awaiting_approval"] == 1
    assert all(item["verdict"] != "true" for item in listing["items"])


async def test_listing_validation_errors(session_factory, clean_db):
    candidates = _service(session_factory)
    with pytest.raises(ValueError, match="invalid guard type"):
        await candidates.list_candidates(guard_type="bogus")
    with pytest.raises(ValueError, match="invalid candidate status"):
        await candidates.list_candidates(status="bogus")
    with pytest.raises(ValueError, match="cursor requires"):
        await candidates.list_candidates(before_reviewed_at=datetime.now(timezone.utc))
    with pytest.raises(ValueError, match="decision must be approved"):
        await candidates.decide(
            evaluation_id=str(uuid4()),
            reviewer_user_id=str(uuid4()),
            decision="maybe",
        )


async def test_unknown_evaluation_returns_none(session_factory, clean_db):
    candidates = _service(session_factory)
    unknown = str(uuid4())
    assert await candidates.outcome_for_evaluation(unknown) is None
    assert await candidates.candidate_detail(unknown) is None
    assert (
        await candidates.decide(
            evaluation_id=unknown,
            reviewer_user_id=str(uuid4()),
            decision="approved",
        )
        is None
    )


async def test_listing_pagination_cursor(session_factory, clean_db):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    for index in range(3):
        serialized = _SECURITY_INPUT.replace(
            "Please call me", f"Please call me variant {index}"
        )
        evaluation_id = await _insert_evaluation(
            session_factory,
            child_id=child_id,
            serialized_input=serialized,
            analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
            judge_result=_SECURITY_EVALUATION["judge_result"],
        )
        await _insert_review_event(
            session_factory,
            evaluation_id=evaluation_id,
            reviewer_id=reviewer_id,
            verdict="analyzer_correct",
            created_at=datetime.now(timezone.utc) - timedelta(hours=3 - index),
        )
    candidates = _service(session_factory)
    first = await candidates.list_candidates(limit=2)
    assert len(first["items"]) == 2
    assert first["summary"]["awaiting_approval"] == 3
    assert first["next_cursor"] is not None
    second = await candidates.list_candidates(
        limit=2,
        before_reviewed_at=datetime.fromisoformat(first["next_cursor"]["reviewed_at"]),
        before_evaluation_id=first["next_cursor"]["evaluation_id"],
    )
    assert len(second["items"]) == 1
    assert second["next_cursor"] is None
    assert second["items"][0]["evaluation_id"] not in {
        item["evaluation_id"] for item in first["items"]
    }


async def test_unparseable_snapshot_is_unavailable(session_factory, clean_db):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        serialized_input="not-json{{",
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    listing = await _service(session_factory).list_candidates()
    assert listing["summary"]["rejected_or_unavailable"] == 1
    item = listing["items"][0]
    assert item["status"] == "unavailable"
    assert "unparseable" in item["status_reason"]
    assert item["fingerprint"] == ""


async def test_invalid_gold_file_degrades_gracefully(
    session_factory, clean_db, tmp_path
):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    broken = tmp_path / "broken-gold.json"
    broken.write_text('{"schema_version": "bogus"}', encoding="utf-8")
    listing = await _service(session_factory, gold_path=str(broken)).list_candidates()
    assert listing["gold_source"]["available"] is False
    # Never fabricated as in_gold or conflict with an unreadable Gold file.
    assert listing["items"][0]["status"] == "awaiting_approval"


async def test_empty_message_snapshot_rejected(session_factory, clean_db):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        serialized_input=(
            '{"monitored_child":{"name":"Ari"},"chat":{"type":"group"},"messages":[]}'
        ),
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    listing = await _service(session_factory).list_candidates()
    assert listing["summary"]["rejected_or_unavailable"] == 1
    assert "empty conversation snapshot" in listing["items"][0]["status_reason"]
    with pytest.raises(ValueError, match="without ground truth"):
        await _service(session_factory).decide(
            evaluation_id=evaluation_id,
            reviewer_user_id=reviewer_id,
            decision="approved",
        )
