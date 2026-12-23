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

from echo_v2.evals.feedback_candidates import assemble_investigation_fragments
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
_REV_0083 = "0083_representative_auxiliary"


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


def _gold_file(
    tmp_path: Path, decision: bool, *, exposure_category: str | None = None
) -> Path:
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
                            "expected_category": exposure_category,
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
    candidates = _service(
        session_factory,
        gold_path=str(_gold_file(tmp_path, True, exposure_category="bullying")),
    )

    listing = await candidates.list_candidates(guard_type="exposure")
    assert listing["summary"] == {
        "awaiting_approval": 0,
        "approved": 0,
        "conflicts": 0,
        "in_gold": 1,
        "rejected_or_unavailable": 0,
        "by_source": {
            "investigation": 1,
            "representative": 0,
            "incident_review": 0,
            "cognitive_judge": 0,
        },
        "by_population": {
            "current": {"awaiting_approval": 0, "approved": 0},
            "legacy": {"awaiting_approval": 0, "approved": 0},
        },
    }
    assert len(listing["items"]) == 1
    item = listing["items"][0]
    assert item["human_ground_truth"]["decision"] is True
    assert item["human_ground_truth"]["category"] == "bullying"

    # A Gold conversation WITHOUT the validated category label is NOT
    # fully represented: the candidate stays actionable (merge proposal),
    # never reported as already in Gold.
    partial = _service(session_factory, gold_path=str(_gold_file(tmp_path, True)))
    partial_listing = await partial.list_candidates(guard_type="exposure")
    assert partial_listing["summary"]["awaiting_approval"] == 1
    assert partial_listing["summary"]["in_gold"] == 0
    assert (
        "without this guard type's label"
        in (partial_listing["items"][0]["status_reason"])
    )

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
        "by_source": {
            "investigation": 0,
            "representative": 0,
            "incident_review": 0,
            "cognitive_judge": 0,
        },
        "by_population": {
            "current": {"awaiting_approval": 0, "approved": 0},
            "legacy": {"awaiting_approval": 0, "approved": 0},
        },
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


async def _insert_reviewed_sample(
    session_factory,
    *,
    evaluation_id: str,
    reviewer_id: str,
    label: str,
    guard_type: str = "security",
    analyzer_decision: str = "false",
    judge_decision: str = "true",
    reviewed_at: datetime | None = None,
    auxiliary_labels: dict[str, Any] | None = None,
) -> str:
    """Insert a reviewed representative sample + its label event.

    Mirrors what ``GuardReviewSamplingService.record_label`` persists:
    the append-only ``representative_review`` event and the latest-label
    projection on the sample row.
    """
    reviewed_at = reviewed_at or datetime.now(timezone.utc)
    sample_id = str(uuid4())
    auxiliary = json.dumps(auxiliary_labels) if auxiliary_labels is not None else None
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
                    evaluation_created_at, human_label, reviewer_user_id,
                    reviewed_at
                ) VALUES (
                    CAST(:sample_id AS uuid), CAST(:evaluation_id AS uuid),
                    (SELECT assessment_id FROM guard_judge_evaluations
                      WHERE id = CAST(:evaluation_id AS uuid)),
                    :guard_type, :analyzer_decision, :judge_decision,
                    'm', 'p', 'v', 'jp', 1.0, 'stratified-v1:test',
                    'reviewed', :reviewed_at, :reviewed_at, :label,
                    CAST(:reviewer_id AS uuid), :reviewed_at
                )
                """
            ),
            {
                "sample_id": sample_id,
                "evaluation_id": evaluation_id,
                "guard_type": guard_type,
                "analyzer_decision": analyzer_decision,
                "judge_decision": judge_decision,
                "reviewed_at": reviewed_at,
                "label": label,
                "reviewer_id": reviewer_id,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO guard_judge_review_events (
                    sample_id, reviewer_user_id, event_type, human_verdict,
                    ground_truth, created_at
                ) VALUES (
                    CAST(:sample_id AS uuid), CAST(:reviewer_id AS uuid),
                    'representative_review', :label,
                    CAST(:auxiliary AS jsonb), :reviewed_at
                )
                """
            ),
            {
                "sample_id": sample_id,
                "reviewer_id": reviewer_id,
                "label": label,
                "auxiliary": auxiliary,
                "reviewed_at": reviewed_at,
            },
        )
        await session.commit()
    return sample_id


_CHANNEL_INPUT = (
    '{"chat":{"type":"channel"},'
    '"window":{"start":"2026-12-01T00:00:00+00:00",'
    '"end":"2026-12-01T01:00:00+00:00"},"messages":'
    '[{"id":"message-1","sender":"Channel","text":"Community update"}]}'
)


async def test_representative_label_becomes_candidate(session_factory, clean_db):
    """A valid representative label immediately derives a decision-only
    candidate with representative source attribution."""
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_reviewed_sample(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        label="true",
    )
    candidates = _service(session_factory)
    listing = await candidates.list_candidates()
    assert listing["summary"]["by_source"] == {
        "investigation": 0,
        "representative": 1,
        "incident_review": 0,
        "cognitive_judge": 0,
    }
    assert len(listing["items"]) == 1
    item = listing["items"][0]
    assert item["source"] == "representative"
    assert item["sources"] == ["representative"]
    assert item["status"] == "awaiting_approval"
    # Decision-only ground truth: no child role inferred from the label.
    assert item["human_ground_truth"] == {
        "decision": True,
        "category": None,
        "child_role": None,
        "source": "representative",
        "provenance": {},
        "situation_decision": None,
        "stage_expectations": None,
    }
    assert item["verdict"] == "true"
    # Source filter narrows and validates.
    representative = await candidates.list_candidates(source="representative")
    assert len(representative["items"]) == 1
    investigation = await candidates.list_candidates(source="investigation")
    assert investigation["items"] == []
    with pytest.raises(ValueError, match="invalid candidate source"):
        await candidates.list_candidates(source="bogus")


async def test_representative_insufficient_information_no_candidate(
    session_factory,
    clean_db,
):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_reviewed_sample(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        label="insufficient_information",
    )
    listing = await _service(session_factory).list_candidates()
    assert listing["summary"]["rejected_or_unavailable"] == 1
    assert listing["items"][0]["status"] == "no_candidate"
    assert "insufficient_information" in listing["items"][0]["status_reason"]


async def test_cross_source_same_conversation_one_row_both_sources(
    session_factory,
    clean_db,
):
    """Both sources supporting one identity collapse to one row listing
    every source — never duplicate candidates."""
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    investigation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=investigation_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    representative_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_reviewed_sample(
        session_factory,
        evaluation_id=representative_id,
        reviewer_id=reviewer_id,
        label="false",
        reviewed_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    listing = await _service(session_factory).list_candidates()
    assert len(listing["items"]) == 1
    item = listing["items"][0]
    assert item["sources"] == ["investigation", "representative"]
    assert listing["summary"]["by_source"] == {
        "investigation": 1,
        "representative": 1,
        "incident_review": 0,
        "cognitive_judge": 0,
    }
    # Both source filters find the shared row.
    representative = await _service(session_factory).list_candidates(
        source="representative"
    )
    assert len(representative["items"]) == 1


async def test_cross_source_conflicting_labels_fail_closed(
    session_factory,
    clean_db,
):
    """Representative and investigation labels disagreeing for one
    (fingerprint, guard type) identity is a conflict requiring explicit
    reconciliation; approval fails closed."""
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    investigation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=investigation_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    representative_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_reviewed_sample(
        session_factory,
        evaluation_id=representative_id,
        reviewer_id=reviewer_id,
        label="true",
    )
    candidates = _service(session_factory)
    listing = await candidates.list_candidates()
    assert listing["summary"]["conflicts"] == 1
    assert all(item["status"] == "conflict" for item in listing["items"])
    with pytest.raises(ValueError, match="conflicting human ground truths"):
        await candidates.decide(
            evaluation_id=representative_id,
            reviewer_user_id=reviewer_id,
            decision="approved",
        )


async def test_representative_correction_supersedes_approval(
    session_factory,
    clean_db,
):
    """A representative label correction invalidates the bound approval
    (durable supersession) and requires re-approval."""
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    sample_id = await _insert_reviewed_sample(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        label="false",
    )
    candidates = _service(session_factory)
    approved = await candidates.decide(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert approved is not None
    assert approved["status"] == "approved"
    assert approved["source"] == "representative"
    async with session_factory() as session:
        labeling = (
            await session.execute(
                text(
                    "SELECT labeling_version FROM "
                    "guard_regression_candidate_decisions "
                    "WHERE fingerprint = :fingerprint AND guard_type = 'security'"
                ),
                {"fingerprint": approved["fingerprint"]},
            )
        ).scalar_one()
    assert labeling["sample_id"] == sample_id
    assert labeling["source"] == "representative"
    # Label correction: a new append-only event + updated projection.
    async with session_factory() as session:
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
        await session.execute(
            text(
                "UPDATE guard_review_samples SET human_label = 'true', "
                "reviewed_at = :reviewed_at WHERE id = CAST(:sample_id AS uuid)"
            ),
            {
                "sample_id": sample_id,
                "reviewed_at": datetime.now(timezone.utc) + timedelta(minutes=1),
            },
        )
        await session.commit()
    outcome = await candidates.process_submission(evaluation_id)
    assert outcome is not None
    assert outcome["status"] == "conflict"
    assert "re-approval required" in outcome["status_reason"]
    # Re-approval with the corrected label is possible after resolution.
    reapproved = await candidates.decide(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert reapproved is not None
    assert reapproved["status"] == "approved"
    assert reapproved["human_ground_truth"]["decision"] is True


async def test_decisions_never_mutate_representative_labels(
    session_factory,
    clean_db,
):
    """Approval writes only the disposition; the representative label and
    its append-only audit trail are untouched."""
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    sample_id = await _insert_reviewed_sample(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        label="true",
    )
    candidates = _service(session_factory)
    assert (
        await candidates.decide(
            evaluation_id=evaluation_id,
            reviewer_user_id=reviewer_id,
            decision="rejected",
            note="not a candidate",
        )
        is not None
    )
    async with session_factory() as session:
        sample = (
            await session.execute(
                text(
                    "SELECT human_label, reviewer_user_id::text, reviewed_at "
                    "FROM guard_review_samples WHERE id = CAST(:id AS uuid)"
                ),
                {"id": sample_id},
            )
        ).one()
        events = (
            await session.execute(
                text(
                    "SELECT count(*) FROM guard_judge_review_events "
                    "WHERE sample_id = CAST(:id AS uuid)"
                ),
                {"id": sample_id},
            )
        ).scalar_one()
    assert sample.human_label == "true"
    assert events == 1


async def test_newsletter_representative_candidate_channel_only(
    session_factory,
    clean_db,
):
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    channel_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        serialized_input=_CHANNEL_INPUT,
        guard_type="newsletter",
        analyzer_output={"parent_should_know": True, "reason": "update"},
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_reviewed_sample(
        session_factory,
        evaluation_id=channel_id,
        reviewer_id=reviewer_id,
        label="true",
        guard_type="newsletter",
    )
    group_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        serialized_input=_SECURITY_INPUT.replace(
            "Please call me", "Please call me newsletter group"
        ),
        guard_type="newsletter",
        analyzer_output={"parent_should_know": True, "reason": "update"},
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_reviewed_sample(
        session_factory,
        evaluation_id=group_id,
        reviewer_id=reviewer_id,
        label="true",
        guard_type="newsletter",
    )
    candidates = _service(session_factory)
    listing = await candidates.list_candidates(guard_type="newsletter")
    by_id = {item["evaluation_id"]: item for item in listing["items"]}
    assert by_id[channel_id]["status"] == "awaiting_approval"
    assert by_id[channel_id]["human_ground_truth"]["decision"] is True
    assert "non-channel" in by_id[group_id]["status_reason"]
    # The channel candidate approves with a decision-only expectation.
    approved = await candidates.decide(
        evaluation_id=channel_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert approved is not None
    expectation = approved["proposed_case"]["expectation"]
    assert expectation == {
        "accepted_parent_should_know": [True],
        "accepted_categories": None,
        "required_evidence_message_ids": [],
        "rationale": None,
    }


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


# --- focused regression tests for the review findings -----------------------


_NATURAL_NAMES_INPUT = (
    '{"context":{"chat_type":"group","monitored_child":"שי"},'
    '"window":{"start":"2026-12-14T00:00:00+00:00",'
    '"end":"2026-12-14T01:00:00+00:00"},"messages":['
    '{"id":"message-1","sender":"אמא של שי","text":"בוא הביתה עכשיו","is_monitored_child":false},'
    '{"id":"message-2","sender":"שי","text":"עוד חמש דקות","is_monitored_child":true}]}'
)


async def test_natural_names_production_snapshot_full_path(session_factory, clean_db):
    """Current production snapshots use context.chat_type (not chat.type).

    Complete path — human review through approval and canonical export —
    against a current production-shaped snapshot.
    """
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        serialized_input=_NATURAL_NAMES_INPUT,
        analyzer_output=_EXPOSURE_EVALUATION["analyzer_output"],
        judge_result=_EXPOSURE_EVALUATION["judge_result"],
        guard_type="exposure",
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
    # chat.type is absent (null); context.chat_type must be read instead.
    assert outcome["human_ground_truth"]["decision"] is True
    assert outcome["human_ground_truth"]["category"] == "bullying"
    assert outcome["status"] == "awaiting_approval"

    approved = await candidates.decide(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert approved is not None
    assert approved["status"] == "approved"
    fragment = approved["proposed_case"]
    assert fragment is not None
    # The canonical case fragment carries the group chat type read from
    # context.chat_type and pseudonymized senders.
    assert fragment["chat_type"] == "group"
    assert {message["sender"] for message in fragment["messages"]} == {
        "other",
        "child",
    }
    # Canonical export: the fragment assembles and validates.
    cases, conflicts = assemble_investigation_fragments([fragment])
    assert not conflicts
    assert len(cases) == 1
    checkpoint = cases[0].case["checkpoints"][0]
    assert checkpoint["exposure"]["accepted_significant_exposure"] == [True]
    assert checkpoint["exposure"]["expected_category"] == "bullying"


async def test_approve_reject_approve_transition(session_factory, clean_db):
    """A rejection must clear a prior approval's case snapshot (CHECK)."""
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
    assert approved is not None and approved["status"] == "approved"

    rejected = await candidates.decide(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        decision="rejected",
    )
    assert rejected is not None and rejected["status"] == "rejected"

    async with session_factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT decision, candidate_case "
                    "FROM guard_regression_candidate_decisions"
                )
            )
        ).one()
    # The rejection cleared the snapshot with SQL NULL (not JSON null) —
    # the case-state CHECK holds and the value reads back as SQL NULL.
    assert row.decision == "rejected"
    assert row.candidate_case is None

    reapproved = await candidates.decide(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert reapproved is not None and reapproved["status"] == "approved"
    assert reapproved["proposed_case"] is not None


async def test_decide_blocked_on_identity_conflict(session_factory, clean_db):
    """Approval must not bypass conflicting labels from another evaluation."""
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
    with pytest.raises(ValueError, match="conflicting human ground truths"):
        await candidates.decide(
            evaluation_id=first_id,
            reviewer_user_id=first_reviewer,
            decision="approved",
        )
    # The outcome view for either evaluation surfaces the same conflict.
    outcome = await candidates.outcome_for_evaluation(second_id)
    assert outcome is not None
    assert outcome["status"] == "conflict"


async def test_superseded_approval_durably_invalidated(session_factory, clean_db):
    """A superseded approval can never become exportable via expiry.

    process_submission (the synchronous post-review path) durably marks
    the approval superseded while the supersession is observable; the
    export honors the marker even after the evaluation expires.
    """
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
        human_verdict="analyzer_correct",
    )
    assert await candidates.process_submission(evaluation_id)
    assert (
        await candidates.decide(
            evaluation_id=evaluation_id,
            reviewer_user_id=reviewer_id,
            decision="approved",
        )
    ) is not None
    # A later corrected verdict supersedes the approval — process_submission
    # marks it durably.
    assert await judges.record_human_review(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        human_verdict="judge_correct",
    )
    outcome = await candidates.process_submission(evaluation_id)
    assert outcome is not None
    assert outcome["status"] == "conflict"
    async with session_factory() as session:
        labeling = (
            await session.execute(
                text(
                    "SELECT labeling_version FROM guard_regression_candidate_decisions"
                )
            )
        ).scalar_one()
    assert labeling["superseded"] is True

    # The source evaluation expires AFTER the supersession: the marker
    # keeps the approval unexportable (the export honors it, expired or
    # not).
    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM guard_judge_evaluations WHERE id = CAST(:id AS uuid)"),
            {"id": evaluation_id},
        )
        await session.commit()
    listing = await candidates.list_candidates()
    assert listing["summary"]["conflicts"] == 0
    assert listing["summary"]["approved"] == 0


async def test_chat_incompatible_candidate_not_approvable(session_factory, clean_db):
    """The canonical case is validated BEFORE approval, not only at export."""
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        serialized_input=_SECURITY_INPUT.replace('"type":"group"', '"type":"private"'),
        analyzer_output=_EXPOSURE_EVALUATION["analyzer_output"],
        judge_result=_EXPOSURE_EVALUATION["judge_result"],
        guard_type="exposure",
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        verdict="judge_correct",
    )
    candidates = _service(session_factory)
    detail = await candidates.candidate_detail(evaluation_id)
    assert detail is not None
    assert detail["proposed_case"] is None
    assert detail["proposed_case_valid"] is False
    assert "non-group chat" in detail["proposed_case_error"]
    assert detail["status"] == "no_candidate"
    with pytest.raises(ValueError, match="non-group chat"):
        await candidates.decide(
            evaluation_id=evaluation_id,
            reviewer_user_id=reviewer_id,
            decision="approved",
        )


def _export_script_module():
    """Import scripts/export_guard_feedback_candidates.py as a module."""
    import importlib.util

    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "export_guard_feedback_candidates",
        root / "scripts" / "export_guard_feedback_candidates.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_investigation_export_cli_path_fails_closed(
    session_factory, clean_db, postgres_url, tmp_path, monkeypatch
):
    """The actual --candidates CLI path: conflict + supersession
    enforcement and canonical Gold deduplication (merge proposals)."""
    from echo_v2.evals.canonical import load_canonical_gold

    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    # 1. A live, verified approval whose conversation is NOT in Gold.
    live_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        serialized_input=_SECURITY_INPUT,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=live_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    # 2. A live approval whose conversation IS in Gold (same messages as
    #    the gold probe) — must become a merge proposal, not a case.
    gold_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        serialized_input=_SECURITY_INPUT.replace(
            "Please call me", "Please call me variant 9"
        ),
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=gold_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    # 3. A conflicted identity: an approved candidate whose conversation
    #    later receives conflicting human labels from another evaluation —
    #    the export must fail closed even though a disposition exists
    #    (approval happened before the conflict emerged).
    conflict_a = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        serialized_input=_SECURITY_INPUT.replace(
            "Please call me", "Please call me conflict"
        ),
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=conflict_a,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    candidates = _service(session_factory)
    assert (
        await candidates.decide(
            evaluation_id=conflict_a,
            reviewer_user_id=reviewer_id,
            decision="approved",
        )
        is not None
    )
    conflict_b = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        serialized_input=_SECURITY_INPUT.replace(
            "Please call me", "Please call me conflict"
        ),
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
        evaluation_id=conflict_b,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    # 4. A superseded-then-expired approval — the durable marker keeps it
    #    unexportable even though its evaluation is gone.
    superseded_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        serialized_input=_SECURITY_INPUT.replace(
            "Please call me", "Please call me superseded"
        ),
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=superseded_id,
        reviewer_id=reviewer_id,
        verdict="analyzer_correct",
    )
    candidates = _service(session_factory)
    for evaluation_id in (live_id, gold_id, superseded_id):
        assert (
            await candidates.decide(
                evaluation_id=evaluation_id,
                reviewer_user_id=reviewer_id,
                decision="approved",
            )
            is not None
        )
    judges = GuardJudgesService(
        session_factory=session_factory,
        security=_runtime(),
        exposure=_runtime(),
        daily_cost_limit_usd=10,
    )
    assert await judges.record_human_review(
        evaluation_id=superseded_id,
        reviewer_user_id=reviewer_id,
        human_verdict="judge_correct",
    )
    assert await candidates.process_submission(superseded_id)
    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM guard_judge_evaluations WHERE id = CAST(:id AS uuid)"),
            {"id": superseded_id},
        )
        await session.commit()

    # Gold probe matching conversation 2 (sanitized senders: other/child
    # over the same texts).
    gold_path = _gold_file(tmp_path, True)
    import json as _json

    payload = _json.loads(gold_path.read_text())
    payload["cases"][0]["messages"] = [
        {"id": "g1", "sender": "Parent", "text": "Please call me variant 9"}
    ]
    payload["cases"][0]["checkpoints"] = [
        {
            "after_message_id": "g1",
            "security": {
                "accepted_parent_should_know": [False],
                "required_evidence_message_ids": [],
            },
            "exposure": {
                "accepted_significant_exposure": [True],
                "required_evidence_message_ids": [],
            },
        }
    ]
    gold_path.write_text(_json.dumps(payload), encoding="utf-8")
    gold = load_canonical_gold(gold_path)

    monkeypatch.setenv("DATABASE_URL", postgres_url)
    module = _export_script_module()
    fragments, excluded, expired_verified = module._load_candidate_fragments()
    report = module._candidate_report(fragments, excluded, gold=gold)

    case_ids = [candidate.case_id for candidate in report.candidates]
    rejection_reasons = [reason for _, reason in report.rejections]
    # The live, unconflicted, non-Gold approval exports as a candidate.
    assert len(report.candidates) == 1
    assert (
        report.candidates[0].case["annotations"]["investigation_review"]["security"][
            "verdict"
        ]
        == "analyzer_correct"
    )
    # The Gold conversation becomes a merge proposal (canonical dedup) —
    # never a duplicate case.
    assert len(report.merge_proposals) == 1
    assert "add security expectation" in report.merge_proposals[0]["proposal"]
    assert all("variant 9" not in case_id for case_id in case_ids)
    # The conflicted identity fails closed.
    assert any(
        "conflicting human ground truths" in reason for reason in rejection_reasons
    )
    # The superseded approval stays excluded despite its evaluation having
    # expired — and is NOT silently re-exported from the stored snapshot.
    assert any("superseded by a later review" in reason for reason in rejection_reasons)
    assert expired_verified == []
    # Exported annotations carry no production identifiers.
    annotation = report.candidates[0].case["annotations"]["investigation_review"][
        "security"
    ]
    assert "evaluation_id" not in annotation
    assert "reviewer_user_id" not in annotation
    # The combined dataset (gold + candidates) validates.
    from echo_v2.evals.feedback_candidates import validate_candidates_against_gold

    validate_candidates_against_gold(report, gold=gold)


async def test_representative_export_cli_path_verifies_current_label(
    session_factory, clean_db, postgres_url, tmp_path, monkeypatch
):
    """The --candidates CLI path re-verifies representative approvals
    against the CURRENT sample label; a corrected label supersedes the
    approval and is excluded, never silently exported."""
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    sample_id = await _insert_reviewed_sample(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        label="true",
    )
    candidates = _service(session_factory)
    approved = await candidates.decide(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert approved is not None
    # A Gold probe that does NOT share the candidate's conversation (the
    # candidate must export as a case, not a merge proposal).
    gold_path = _gold_file(tmp_path, True)
    payload = json.loads(gold_path.read_text())
    payload["cases"][0]["messages"] = [
        {"id": "g1", "sender": "Parent", "text": "Unrelated gold conversation"}
    ]
    payload["cases"][0]["checkpoints"] = [
        {
            "after_message_id": "g1",
            "security": {
                "accepted_parent_should_know": [True],
                "required_evidence_message_ids": [],
            },
            "exposure": {
                "accepted_significant_exposure": [True],
                "required_evidence_message_ids": [],
            },
        }
    ]
    gold_path.write_text(json.dumps(payload), encoding="utf-8")
    from echo_v2.evals.canonical import load_canonical_gold

    gold = load_canonical_gold(gold_path)

    monkeypatch.setenv("DATABASE_URL", postgres_url)
    module = _export_script_module()
    fragments, excluded, _expired = module._load_candidate_fragments()
    report = module._candidate_report(fragments, excluded, gold=gold)
    assert len(report.candidates) == 1
    case = report.candidates[0].case
    assert case["family"] == "representative_sampling"
    annotation = case["annotations"]["representative_review"]["security"]
    assert annotation["source"] == "representative"
    assert annotation["verdict"] == "true"
    assert case["checkpoints"][0]["security"]["accepted_parent_should_know"] == [True]

    # Label correction after approval: the current label no longer matches
    # the approved expectation — the export fails closed.
    async with session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO guard_judge_review_events (
                    sample_id, reviewer_user_id, event_type, human_verdict
                ) VALUES (
                    CAST(:sample_id AS uuid), CAST(:reviewer_id AS uuid),
                    'representative_review', 'false'
                )
                """
            ),
            {"sample_id": sample_id, "reviewer_id": reviewer_id},
        )
        await session.execute(
            text(
                "UPDATE guard_review_samples SET human_label = 'false' "
                "WHERE id = CAST(:sample_id AS uuid)"
            ),
            {"sample_id": sample_id},
        )
        await session.commit()
    fragments, excluded, _expired = module._load_candidate_fragments()
    report = module._candidate_report(fragments, excluded, gold=gold)
    assert report.candidates == []
    assert any("effective labels changed" in reason for _, reason in report.rejections)


async def test_migration_0083_up_and_down(postgres_url) -> None:
    """The auxiliary-label CHECK migrates both ways."""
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

    def _constraint() -> str:
        engine = create_engine(sync_url)
        try:
            with engine.begin() as conn:
                return conn.exec_driver_sql(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conname = 'guard_judge_review_events_ground_truth_check'"
                ).scalar_one()
        finally:
            engine.dispose()

    try:
        _run(command.upgrade, _REV_0082)
        before = _constraint()
        assert "representative_review" not in before
        assert "human_review" in before
        _run(command.upgrade, _REV_0083)
        after = _constraint()
        # representative_review events may carry an auxiliary object without
        # a decision key; human_review events keep the decision pairing.
        assert "representative_review" in after
        assert "(NOT (ground_truth ? 'decision'::text))" in after
        _run(command.downgrade, _REV_0082)
        reverted = _constraint()
        assert reverted == before
    finally:
        admin2 = create_engine(server_url, isolation_level="AUTOCOMMIT")
        with admin2.connect() as conn:
            conn.exec_driver_sql(
                f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                f"WHERE datname = '{scratch}' AND pid <> pg_backend_pid()"
            )
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}"')
        admin2.dispose()


async def test_representative_label_with_auxiliary_labels(session_factory, clean_db):
    """Auxiliary labels ride the same event workflow: validated on
    submission, append-only in history, and carried into the derived
    candidate — while the estimator stays binary."""
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output={
            "parent_should_know": True,
            "child_role": "target",
            "category": "bullying",
        },
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    sample_id = await _insert_reviewed_sample(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        label="true",
    )
    # The stored event carries no auxiliary payload yet.
    sampling = _sampling_service_stub(session_factory)
    with pytest.raises(ValueError, match="categories label positive decisions"):
        await sampling.record_label(
            sample_id=sample_id,
            reviewer_user_id=reviewer_id,
            label="false",
            category="bullying",
        )
    revealed = await sampling.record_label(
        sample_id=sample_id,
        reviewer_user_id=reviewer_id,
        label="true",
        category="coercion",
        child_role="bystander",
    )
    assert revealed is not None
    assert revealed["auxiliary_labels"] == {
        "category": "coercion",
        "child_role": "bystander",
    }
    assert revealed["label_history"][0]["auxiliary_labels"] == {
        "category": "coercion",
        "child_role": "bystander",
    }
    candidates = _service(session_factory)
    listing = await candidates.list_candidates()
    item = listing["items"][0]
    assert item["human_ground_truth"]["category"] == "coercion"
    assert item["human_ground_truth"]["child_role"] == "bystander"
    assert item["human_ground_truth"]["provenance"] == {
        "category": "representative",
        "child_role": "representative",
    }
    approved = await candidates.decide(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert approved is not None
    expectation = approved["proposed_case"]["expectation"]
    assert expectation["accepted_categories"] == ["coercion"]
    assert expectation["accepted_child_roles"] == ["bystander"]


def _sampling_service_stub(session_factory):
    from echo_v2.services.guard_review_sampling import (
        GuardReviewSamplingPolicy,
        GuardReviewSamplingService,
    )

    return GuardReviewSamplingService(
        session_factory=session_factory,
        policy=GuardReviewSamplingPolicy(ff_rate=1.0),
        security_retention_days=30,
        exposure_retention_days=30,
    )


async def test_cross_source_enrichment_one_candidate(session_factory, clean_db):
    """A representative decision-only label and a compatible
    investigation label with auxiliary values merge into ONE enriched
    candidate — missing auxiliary labels are not contradictions."""
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    investigation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=investigation_id,
        reviewer_id=reviewer_id,
        verdict="both_incorrect",
        ground_truth={"decision": True, "category": "bullying"},
    )
    representative_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_reviewed_sample(
        session_factory,
        evaluation_id=representative_id,
        reviewer_id=reviewer_id,
        label="true",
        reviewed_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    listing = await _service(session_factory).list_candidates()
    assert len(listing["items"]) == 1
    item = listing["items"][0]
    assert item["sources"] == ["investigation", "representative"]
    assert item["status"] == "awaiting_approval"
    # The enriched ground truth: decision from both, category from the
    # investigation, with field-level provenance preserved.
    assert item["human_ground_truth"]["decision"] is True
    assert item["human_ground_truth"]["category"] == "bullying"
    assert item["human_ground_truth"]["provenance"] == {"category": "explicit"}
    assert listing["summary"]["conflicts"] == 0
    # The enriched candidate approves with the category expectation.
    approved = await _service(session_factory).decide(
        evaluation_id=representative_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert approved is not None
    assert approved["status"] == "approved"
    assert approved["proposed_case"]["expectation"]["accepted_categories"] == [
        "bullying"
    ]


async def test_cross_source_explicit_category_conflict_fails_closed(
    session_factory,
    clean_db,
):
    """Two different explicitly-assigned categories for one identity are a
    conflict requiring reconciliation — compatible decisions do not save
    them."""
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    investigation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=investigation_id,
        reviewer_id=reviewer_id,
        verdict="both_incorrect",
        ground_truth={"decision": True, "category": "violence"},
    )
    representative_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_reviewed_sample(
        session_factory,
        evaluation_id=representative_id,
        reviewer_id=reviewer_id,
        label="true",
        auxiliary_labels={"category": "bullying"},
    )
    candidates = _service(session_factory)
    listing = await candidates.list_candidates()
    assert listing["summary"]["conflicts"] == 1
    assert all(item["status"] == "conflict" for item in listing["items"])
    with pytest.raises(ValueError, match="conflicting human ground truths"):
        await candidates.decide(
            evaluation_id=representative_id,
            reviewer_user_id=reviewer_id,
            decision="approved",
        )


async def test_enrichment_after_approval_requires_reapproval(
    session_factory,
    clean_db,
):
    """Approval binds to the effective labeling version: a later
    compatible enrichment (auxiliary label added by the other source)
    supersedes the approval and requires re-approval."""
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    representative_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_reviewed_sample(
        session_factory,
        evaluation_id=representative_id,
        reviewer_id=reviewer_id,
        label="true",
    )
    candidates = _service(session_factory)
    approved = await candidates.decide(
        evaluation_id=representative_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert approved is not None and approved["status"] == "approved"
    # A compatible investigation label with a category enriches the
    # identity AFTER the approval.
    investigation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    await _insert_review_event(
        session_factory,
        evaluation_id=investigation_id,
        reviewer_id=reviewer_id,
        verdict="both_incorrect",
        ground_truth={"decision": True, "category": "bullying"},
        created_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    outcome = await candidates.process_submission(investigation_id)
    assert outcome is not None
    assert outcome["status"] == "conflict"
    assert "re-approval required" in outcome["status_reason"]
    # Re-approval binds to the enriched effective labels.
    reapproved = await candidates.decide(
        evaluation_id=investigation_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert reapproved is not None and reapproved["status"] == "approved"
    assert reapproved["proposed_case"]["expectation"]["accepted_categories"] == [
        "bullying"
    ]


async def test_label_and_supersession_commit_atomically(session_factory, clean_db):
    """A representative label correction and the durable invalidation of
    the approval it supersedes commit in ONE transaction: a crash
    between them can never leave an un-marked superseded approval, and
    the invalidating UPDATE never clobbers a concurrent re-approval
    (optimistic labeling-version guard)."""
    child_id = await _insert_user(session_factory, "100")
    reviewer_id = await _insert_user(session_factory, "200")
    evaluation_id = await _insert_evaluation(
        session_factory,
        child_id=child_id,
        analyzer_output=_SECURITY_EVALUATION["analyzer_output"],
        judge_result=_SECURITY_EVALUATION["judge_result"],
    )
    sample_id = await _insert_reviewed_sample(
        session_factory,
        evaluation_id=evaluation_id,
        reviewer_id=reviewer_id,
        label="true",
    )
    candidates = _service(session_factory)
    sampling = _sampling_service_stub(session_factory)
    approved = await candidates.decide(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert approved is not None and approved["status"] == "approved"

    # A crashing correction: the label event is written, then the
    # transaction is rolled back BEFORE the reconciliation could run —
    # nothing may persist.
    async with sampling.session_factory() as session:
        partial = await sampling.record_label(
            sample_id=sample_id,
            reviewer_user_id=reviewer_id,
            label="false",
            session=session,
        )
        assert partial is not None and partial["human_label"] == "false"
        await session.rollback()
    listing = await candidates.list_candidates()
    assert listing["items"][0]["status"] == "approved"
    async with session_factory() as session:
        events = (
            await session.execute(
                text(
                    "SELECT count(*) FROM guard_judge_review_events "
                    "WHERE sample_id = CAST(:id AS uuid)"
                ),
                {"id": sample_id},
            )
        ).scalar_one()
    assert events == 1

    # The committed path: label + reconciliation land together.
    async with sampling.session_factory() as session:
        result = await sampling.record_label(
            sample_id=sample_id,
            reviewer_user_id=reviewer_id,
            label="false",
            session=session,
        )
        assert result is not None
        outcome = await candidates.process_submission(evaluation_id, session=session)
        await session.commit()
    assert outcome is not None
    assert outcome["status"] == "conflict"
    assert "re-approval required" in outcome["status_reason"]

    # Optimistic guard: a stale invalidation — one that read the OLD,
    # superseded labeling version before a concurrent re-approval landed —
    # matches zero rows and never clobbers the fresh approval.
    fingerprint = outcome["fingerprint"]
    superseded_version = (await candidates._dispositions())[
        (fingerprint, "security")
    ].labeling_version
    assert superseded_version.get("superseded") is True
    reapproved = await candidates.decide(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        decision="approved",
    )
    assert reapproved is not None and reapproved["status"] == "approved"
    async with session_factory() as session:
        stale_update = await session.execute(
            text(
                "UPDATE guard_regression_candidate_decisions "
                "SET labeling_version = CAST(:labeling_version AS jsonb), "
                "updated_at = :now "
                "WHERE fingerprint = :fingerprint AND guard_type = :guard_type "
                "AND labeling_version = CAST(:expected AS jsonb)"
            ),
            {
                "labeling_version": json.dumps(superseded_version),
                "now": datetime.now(timezone.utc),
                "fingerprint": fingerprint,
                "guard_type": "security",
                "expected": json.dumps(superseded_version),
            },
        )
        await session.commit()
    assert stale_update.rowcount == 0
    fresh = await candidates._dispositions()
    assert (
        fresh[(fingerprint, "security")].labeling_version.get("superseded") is not True
    )


async def test_non_object_serialized_input_degrades(session_factory, clean_db):
    """A serialized input that parses as JSON but is not an object
    degrades to unavailable — never a fabricated candidate (the
    TypeError path of the binary investigation derivation)."""
    child_id = await _insert_user(session_factory, "400")
    reviewer_id = await _insert_user(session_factory, "401")
    for payload in ("[1, 2]", '"a string"'):
        evaluation_id = await _insert_evaluation(
            session_factory,
            child_id=child_id,
            serialized_input=payload,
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
    assert listing["items"]
    assert all(
        item["status_reason"]
        == "unavailable: evaluation snapshot missing or unparseable"
        for item in listing["items"]
    )
