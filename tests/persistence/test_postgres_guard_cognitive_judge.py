"""Postgres tests for the situation-level Cognitive Judge outbox + reporting.

Covers migration 0087 semantics (nullable ``situation_key``, the
``'cognitive'`` guard type, the per-situation expression unique index
that preserves assessment-level dedup for the binary guards), the
cognitive agreement matrix and drill-down SQL, situation-aware human
review ground truth, and population isolation from the binary judges.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from echo_v2.domain.guard_judge_evaluation import GuardJudgeJobPayload
from echo_v2.persistence.guard_judge_evaluations import (
    PostgresGuardJudgeEvaluationRepository,
    enqueue_guard_judge_job,
)
from echo_v2.services.guard_judges_service import (
    GuardJudgeRuntimeConfig,
    GuardJudgesService,
)
from tests.persistence.conftest import insert_user

pytestmark = pytest.mark.asyncio


def _runtime() -> GuardJudgeRuntimeConfig:
    return GuardJudgeRuntimeConfig(
        enabled=True,
        sampling_rate=1.0,
        provider="openai",
        model="gpt-5.4",
        reasoning_effort="medium",
        timeout_seconds=60,
        max_retries=1,
        snapshot_retention_days=30,
    )


def _service(session_factory) -> GuardJudgesService:
    return GuardJudgesService(
        session_factory=session_factory,
        security=_runtime(),
        exposure=_runtime(),
        daily_cost_limit_usd=None,
        cognitive=_runtime(),
    )


def cognitive_payload(situation_key: str | None) -> GuardJudgeJobPayload:
    return GuardJudgeJobPayload(
        guard_type="cognitive",
        situation_key=situation_key,
        serialized_input='{"situation":{"id":"S1"}}',
        analyzer_output={"analyzer_situation_decision": "alert"},
        analyzer_model="cognitive-model",
        analyzer_prompt_version="cognitive-v1-hebrew-draft",
        analyzer_version="2026-12-21.1",
        analyzer_policy="{}",
        context_hash="ctx",
        judge_prompt_version="guard-cognitive-judge-v1",
        judge_model="cognitive-judge-model",
        judge_provider="openai",
    )


async def _seed_connection(session_factory, child_id: str) -> str:
    connection_id = str(uuid4())
    async with session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO whatsapp_connections (
                    id, user_id, provider, provider_connection_id, credentials,
                    webhook_token_hash, connection_status
                ) VALUES (:id, :user, 'waha', :provider_id, 'x', 'y', 'connected')
                """
            ),
            {
                "id": connection_id,
                "user": child_id,
                "provider_id": f"cognitive-{connection_id[:8]}",
            },
        )
        await session.commit()
    return connection_id


async def _seed_assessment(
    session_factory,
    child_id: str,
    connection_id: str,
    *,
    diagnostics: dict[str, Any] | None = None,
) -> str:
    assessment_id = str(uuid4())
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO guard_simple_assessments (
                    id, child_user_id, connection_id, chat_id, chat_type,
                    timezone, window_start, window_end, parent_should_know,
                    child_role, summary, reason, evidence_message_ids,
                    input_message_ids, model, prompt_version,
                    analyzer_version, diagnostics, created_at
                ) VALUES (
                    :id, :child, :connection, 'chat', 'group', 'UTC',
                    :created, :created, true, 'target', 'summary', 'reason',
                    '[]', '[]', 'cognitive-model', 'cognitive-v1-hebrew-draft',
                    '2026-12-21.1', CAST(:diagnostics AS jsonb), :created
                )
                """
            ),
            {
                "id": assessment_id,
                "child": child_id,
                "connection": connection_id,
                "created": now,
                "diagnostics": (
                    json.dumps(diagnostics) if diagnostics is not None else None
                ),
            },
        )
        await session.commit()
    return assessment_id


async def _insert_cognitive_evaluation(
    session_factory,
    *,
    child_id: str,
    assessment_id: str,
    situation_key: str | None,
    status: str = "completed",
    analyzer_decision: str = "alert",
    judge_result: dict[str, Any] | None = None,
    created_at: datetime | None = None,
    judge_prompt_version: str = "guard-cognitive-judge-v1",
) -> str:
    evaluation_id = str(uuid4())
    created = created_at or datetime.now(timezone.utc)
    analyzer_output = json.dumps({"analyzer_situation_decision": analyzer_decision})
    async with session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO guard_judge_evaluations (
                    id, child_user_id, guard_type, assessment_id, situation_key,
                    serialized_input, analyzer_output, analyzer_model,
                    analyzer_prompt_version, analyzer_version, analyzer_policy,
                    context_hash, judge_prompt_version, configured_judge_model,
                    configured_judge_provider, status, judge_result,
                    judge_model, judge_provider, created_at, updated_at
                ) VALUES (
                    :id, :child, 'cognitive', :assessment_id, :situation_key,
                    '{}', CAST(:analyzer_output AS jsonb), 'cognitive-model',
                    'cognitive-v1-hebrew-draft', '2026-12-21.1', '{}',
                    'ctx', :judge_prompt_version, 'judge-model', 'openai',
                    :status, CAST(:judge_result AS jsonb), 'judge-model',
                    'openai', :created, :created
                )
                """
            ),
            {
                "id": evaluation_id,
                "child": child_id,
                "assessment_id": assessment_id,
                "situation_key": situation_key,
                "analyzer_output": analyzer_output,
                "judge_prompt_version": judge_prompt_version,
                "status": status,
                "judge_result": json.dumps(judge_result) if judge_result else None,
                "created": created,
            },
        )
        await session.commit()
    return evaluation_id


def _judge_result(
    final_judgment: str,
    analyzer_decision: str,
    *,
    stage_feedback: list[dict[str, Any]] | None = None,
    responsible_stages: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "guard_type": "cognitive",
        "final_judgment": final_judgment,
        "analyzer_situation_decision": analyzer_decision,
        "final_agreement": final_judgment == analyzer_decision,
        "explanation": "Judge explanation.",
        "responsible_stages": responsible_stages or [],
        "stage_feedback": stage_feedback or [],
        "evidence_message_ids": [],
        "model": "judge-model",
        "provider": "openai",
        "prompt_version": "guard-cognitive-judge-v1",
    }


async def test_cognitive_jobs_dedup_per_situation(session_factory, clean_db):
    # The expression unique index discriminates per situation: S1 and S2
    # under the same assessment both persist; a repeated S1 payload is a
    # no-op; a NULL situation_key still dedups at assessment level.
    child_id = await insert_user(session_factory)
    connection_id = await _seed_connection(session_factory, child_id)
    assessment_id = await _seed_assessment(session_factory, child_id, connection_id)
    other_assessment = str(uuid4())
    async with session_factory() as session:
        for key in ("S1", "S2", "S1"):
            await enqueue_guard_judge_job(
                session,
                child_user_id=child_id,
                assessment_id=assessment_id,
                payload=cognitive_payload(key),
            )
        await enqueue_guard_judge_job(
            session,
            child_user_id=child_id,
            assessment_id=other_assessment,
            payload=cognitive_payload(None),
        )
        await enqueue_guard_judge_job(
            session,
            child_user_id=child_id,
            assessment_id=other_assessment,
            payload=cognitive_payload(None),
        )
        # The deployed worker's exact enqueue form: a 4-column INSERT
        # (no situation_key — '' server default) arbitrated by
        # ON CONFLICT ON CONSTRAINT — must keep working after the
        # migration widened the constraint to 5 columns.
        for _ in range(2):
            await session.execute(
                text(
                    """
                    INSERT INTO guard_judge_evaluations (
                        id, child_user_id, guard_type, assessment_id,
                        serialized_input, analyzer_output, analyzer_model,
                        analyzer_prompt_version, analyzer_version,
                        analyzer_policy, context_hash, judge_prompt_version,
                        configured_judge_model, configured_judge_provider,
                        status
                    ) VALUES (
                        :id, :child, 'security', :assessment_id,
                        '{}', '{}', 'm', 'p', 'v', 'policy', 'h',
                        'guard-security-judge-v1', 'j', 'openai', 'pending'
                    )
                    ON CONFLICT ON CONSTRAINT
                        guard_judge_evaluations_assessment_key
                    DO NOTHING
                    """
                ),
                {
                    "id": str(uuid4()),
                    "child": child_id,
                    "assessment_id": assessment_id,
                },
            )
        await session.commit()
    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT guard_type, situation_key FROM guard_judge_evaluations "
                    "ORDER BY guard_type, situation_key NULLS FIRST"
                )
            )
        ).all()
    # The legacy sentinel is '' (NOT NULL default), never NULL; the
    # old-worker insert deduped to exactly one row.
    assert [(row.guard_type, row.situation_key) for row in rows] == [
        ("cognitive", ""),
        ("cognitive", "S1"),
        ("cognitive", "S2"),
        ("security", ""),
    ]


async def test_cognitive_dedup_scoped_to_guard_type_and_prompt_version(
    session_factory, clean_db
):
    # A different judge prompt version re-enrolls the same situation; a
    # binary security job on the same assessment does not collide.
    child_id = await insert_user(session_factory)
    connection_id = await _seed_connection(session_factory, child_id)
    assessment_id = await _seed_assessment(session_factory, child_id, connection_id)
    async with session_factory() as session:
        for version in ("guard-cognitive-judge-v1", "guard-cognitive-judge-v2"):
            payload = replace(cognitive_payload("S1"), judge_prompt_version=version)
            await enqueue_guard_judge_job(
                session,
                child_user_id=child_id,
                assessment_id=assessment_id,
                payload=payload,
            )
        security = GuardJudgeJobPayload(
            guard_type="security",
            serialized_input="{}",
            analyzer_output={"parent_should_know": False},
            analyzer_model="m",
            analyzer_prompt_version="p",
            analyzer_version="v",
            analyzer_policy="policy",
            context_hash="h",
            judge_prompt_version="guard-security-judge-v1",
            judge_model="j",
            judge_provider="openai",
        )
        await enqueue_guard_judge_job(
            session,
            child_user_id=child_id,
            assessment_id=assessment_id,
            payload=security,
        )
        await session.commit()
    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT guard_type, judge_prompt_version, situation_key "
                    "FROM guard_judge_evaluations ORDER BY guard_type"
                )
            )
        ).all()
    assert len(rows) == 3
    assert sum(row.guard_type == "cognitive" for row in rows) == 2


async def test_cognitive_claim_and_judgment_roundtrip(session_factory, clean_db):
    child_id = await insert_user(session_factory)
    connection_id = await _seed_connection(session_factory, child_id)
    assessment_id = await _seed_assessment(session_factory, child_id, connection_id)
    async with session_factory() as session:
        await enqueue_guard_judge_job(
            session,
            child_user_id=child_id,
            assessment_id=assessment_id,
            payload=cognitive_payload("S2"),
        )
        await session.commit()
    repository = PostgresGuardJudgeEvaluationRepository(session_factory)
    [job] = await repository.claim_due()
    assert job.guard_type == "cognitive"
    assert job.situation_key == "S2"
    saved = await repository.save_judgment(
        job.id,
        lease_token=job.lease_token or "",
        result=_judge_result("alert", "alert"),
        judge_model="judge-model",
        judge_provider="openai",
        judge_run_id=None,
        judge_run_start_time=None,
        latency_ms=20.0,
        prompt_tokens=500,
        completion_tokens=100,
        total_tokens=600,
        estimated_cost_usd=0.002,
        price_version="prices-v1",
        queue_id=None,
    )
    assert saved
    snapshot = await repository.latest_snapshot_for_assessment(
        guard_type="cognitive", assessment_id=assessment_id
    )
    assert snapshot is not None
    assert snapshot.situation_key == "S2"
    assert snapshot.judge_result["final_judgment"] == "alert"


async def test_cognitive_agreement_matrix_counts_situations_stages_exclusions(
    session_factory, clean_db
):
    child_id = await insert_user(session_factory)
    connection_id = await _seed_connection(session_factory, child_id)
    assessment_id = await _seed_assessment(session_factory, child_id, connection_id)
    now = datetime.now(timezone.utc)

    def stages(*flags: bool) -> list[dict[str, Any]]:
        return [
            {
                "stage": stage,
                "agreement": flag,
                "expected_correction": None,
                "reasoning": "r",
                "evidence_message_ids": [],
            }
            for stage, flag in zip(("identity", "severity"), flags, strict=True)
        ]

    # Analyzer alert × judge alert (agreeing; both stages agree).
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S1",
        analyzer_decision="alert",
        judge_result=_judge_result("alert", "alert", stage_feedback=stages(True, True)),
        created_at=now - timedelta(minutes=30),
    )
    # Analyzer alert × judge no_alert (disagreeing; severity disagrees).
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S2",
        analyzer_decision="alert",
        judge_result=_judge_result(
            "no_alert",
            "alert",
            stage_feedback=stages(True, False),
            responsible_stages=["severity"],
        ),
        created_at=now - timedelta(minutes=25),
    )
    # Analyzer review × judge review (semantic uncertainty is judged).
    review_assessment = await _seed_assessment(session_factory, child_id, connection_id)
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=review_assessment,
        situation_key="S1",
        analyzer_decision="review",
        judge_result=_judge_result("review", "review"),
        created_at=now - timedelta(minutes=20),
    )
    # Excluded: pending (never counted as disagreement) and failed.
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S3",
        status="pending",
        judge_result=None,
        created_at=now - timedelta(minutes=15),
    )
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S4",
        status="failed",
        judge_result=None,
        created_at=now - timedelta(minutes=10),
    )
    # Latest-per-situation wins: an older S1 judgment under an older
    # judge prompt does not double-count.
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S1",
        analyzer_decision="no_alert",
        judge_result=_judge_result("no_alert", "no_alert"),
        created_at=now - timedelta(hours=2),
        judge_prompt_version="guard-cognitive-judge-v0",
    )

    service = _service(session_factory)
    matrix = (await service.cognitive_agreement_matrix(period="24h"))["matrices"][
        "cognitive"
    ]
    cells = {
        (cell["analyzer_decision"], cell["judge_decision"]): cell["count"]
        for cell in matrix["cells"]
    }
    assert cells[("alert", "alert")] == 1
    assert cells[("alert", "no_alert")] == 1
    assert cells[("review", "review")] == 1
    assert matrix["total"] == 3
    assert matrix["population"] == 5
    excluded = {entry["reason"]: entry["count"] for entry in matrix["excluded"]}
    assert excluded == {"judgment_pending": 1, "execution_failure": 1}
    stage_agreement = matrix["stage_agreement"]
    assert stage_agreement["identity"] == {
        "evaluations": 2,
        "disagreements": 0,
        "agreements": 2,
        "agreement_rate": 100.0,
    }
    assert stage_agreement["severity"]["disagreements"] == 1
    assert stage_agreement["severity"]["agreements"] == 1


async def test_cognitive_evaluations_filters(session_factory, clean_db):
    child_id = await insert_user(session_factory)
    connection_id = await _seed_connection(session_factory, child_id)
    assessment_id = await _seed_assessment(session_factory, child_id, connection_id)
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S1",
        analyzer_decision="alert",
        judge_result=_judge_result(
            "alert",
            "alert",
            stage_feedback=[
                {
                    "stage": "severity",
                    "agreement": False,
                    "expected_correction": {"severity": "high"},
                    "reasoning": "r",
                    "evidence_message_ids": [],
                }
            ],
        ),
    )
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S2",
        analyzer_decision="no_alert",
        judge_result=_judge_result("no_alert", "no_alert"),
    )
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S3",
        status="pending",
        judge_result=None,
    )
    service = _service(session_factory)

    disagreeing = await service.cognitive_evaluations(
        period="24h", analyzer_decision="alert", judge_decision="alert"
    )
    assert len(disagreeing["items"]) == 1
    assert disagreeing["items"][0]["situation_key"] == "S1"

    by_stage = await service.cognitive_evaluations(period="24h", stage="severity")
    assert [item["situation_key"] for item in by_stage["items"]] == ["S1"]
    no_stage_hits = await service.cognitive_evaluations(period="24h", stage="identity")
    assert no_stage_hits["items"] == []

    excluded = await service.cognitive_evaluations(
        period="24h", exclusion_reason="judgment_pending"
    )
    assert [item["situation_key"] for item in excluded["items"]] == ["S3"]

    everything = await service.cognitive_evaluations(period="24h")
    assert len(everything["items"]) == 3


async def test_cognitive_rows_stay_out_of_binary_populations(session_factory, clean_db):
    child_id = await insert_user(session_factory)
    connection_id = await _seed_connection(session_factory, child_id)
    assessment_id = await _seed_assessment(session_factory, child_id, connection_id)
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S1",
        analyzer_decision="alert",
        judge_result=_judge_result("alert", "alert"),
    )
    service = _service(session_factory)
    binary_matrix = await service.agreement_matrix(period="24h")
    assert binary_matrix["matrices"]["security"]["total"] == 0
    binary_evaluations = await service.evaluations(period="24h")
    assert binary_evaluations["items"] == []


async def test_cognitive_evaluation_detail_and_human_review(session_factory, clean_db):
    child_id = await insert_user(session_factory)
    connection_id = await _seed_connection(session_factory, child_id)
    assessment_id = await _seed_assessment(session_factory, child_id, connection_id)
    evaluation_id = await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S2",
        analyzer_decision="no_alert",
        judge_result=_judge_result("alert", "no_alert"),
    )
    reviewer_id = await insert_user(session_factory, phone="+972500000001")
    service = _service(session_factory)

    detail = await service.evaluation_detail(
        evaluation_id=evaluation_id, reviewer_user_id=reviewer_id
    )
    assert detail is not None
    assert detail["situation_key"] == "S2"
    assert detail["guard_type"] == "cognitive"
    assert detail["judge_result"]["final_judgment"] == "alert"

    # Cognitive ground truth is the three-valued situation decision.
    assert await service.record_human_review(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        human_verdict="judge_correct",
        ground_truth={"decision": "alert"},
    )
    detail = await service.evaluation_detail(
        evaluation_id=evaluation_id, reviewer_user_id=reviewer_id
    )
    assert detail is not None
    assert detail["human_reviews"][0]["ground_truth"] == {"decision": "alert"}

    with pytest.raises(ValueError, match="alert/no_alert/review"):
        await service.record_human_review(
            evaluation_id=evaluation_id,
            reviewer_user_id=reviewer_id,
            human_verdict="both_incorrect",
            ground_truth={"decision": "correct"},
        )
    with pytest.raises(ValueError, match="category or child role"):
        await service.record_human_review(
            evaluation_id=evaluation_id,
            reviewer_user_id=reviewer_id,
            human_verdict="both_incorrect",
            ground_truth={"decision": "review", "category": "bullying"},
        )


async def test_cognitive_judgment_counts_regardless_of_queue_delivery(
    session_factory, clean_db
):
    # A persisted, valid final judgment counts in the matrix whatever
    # its LangSmith delivery state — queue_pending (delivery pending)
    # and even a terminal queue-stage 'failed' row keep their judgment
    # in the semantic population. Only a missing judge_result is
    # 'pending'.
    child_id = await insert_user(session_factory)
    connection_id = await _seed_connection(session_factory, child_id)
    assessment_id = await _seed_assessment(session_factory, child_id, connection_id)
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S1",
        status="queue_pending",
        analyzer_decision="alert",
        judge_result=_judge_result("alert", "alert"),
    )
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S2",
        status="failed",  # terminal LangSmith delivery failure
        analyzer_decision="no_alert",
        judge_result=_judge_result("no_alert", "no_alert"),
    )
    service = _service(session_factory)
    matrix = (await service.cognitive_agreement_matrix(period="24h"))["matrices"][
        "cognitive"
    ]
    cells = {
        (cell["analyzer_decision"], cell["judge_decision"]): cell["count"]
        for cell in matrix["cells"]
    }
    assert cells[("alert", "alert")] == 1
    assert cells[("no_alert", "no_alert")] == 1
    assert matrix["total"] == 2
    assert matrix["excluded"] == []
    assert matrix["coverage"]["judged_situations"] == 2


async def test_cognitive_drill_down_reconciles_with_matrix(session_factory, clean_db):
    # Every matrix cell, stage disagreement count and exclusion count
    # must equal the matching drill-down result — exactly the same
    # population, no more and no fewer rows.
    child_id = await insert_user(session_factory)
    connection_id = await _seed_connection(session_factory, child_id)
    assessment_id = await _seed_assessment(session_factory, child_id, connection_id)
    now = datetime.now(timezone.utc)
    disagreement = [
        {
            "stage": "severity",
            "agreement": False,
            "expected_correction": None,
            "reasoning": "r",
            "evidence_message_ids": [],
        }
    ]
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S1",
        analyzer_decision="alert",
        judge_result=_judge_result("alert", "alert", stage_feedback=disagreement),
        created_at=now - timedelta(minutes=30),
    )
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S2",
        analyzer_decision="no_alert",
        judge_result=_judge_result("alert", "no_alert"),
        created_at=now - timedelta(minutes=25),
    )
    # An excluded row whose decisions would land in a cell (missing
    # assessment): counted in the exclusion bucket, never in cells, and
    # never in a cell drill.
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=str(uuid4()),  # no such assessment row
        situation_key="S3",
        analyzer_decision="alert",
        judge_result=_judge_result("alert", "alert"),
        created_at=now - timedelta(minutes=20),
    )
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S4",
        status="pending",
        judge_result=None,
        created_at=now - timedelta(minutes=15),
    )
    service = _service(session_factory)
    matrix = (await service.cognitive_agreement_matrix(period="24h"))["matrices"][
        "cognitive"
    ]
    # Cell reconciliation.
    for cell in matrix["cells"]:
        items = await service.cognitive_evaluations(
            period="24h",
            analyzer_decision=cell["analyzer_decision"],
            judge_decision=cell["judge_decision"],
            limit=100,
        )
        assert len(items["items"]) == cell["count"], cell
    # Stage reconciliation.
    for stage, stats in matrix["stage_agreement"].items():
        items = await service.cognitive_evaluations(
            period="24h", stage=stage, limit=100
        )
        assert len(items["items"]) == stats["disagreements"], stage
    # Exclusion reconciliation.
    for entry in matrix["excluded"]:
        items = await service.cognitive_evaluations(
            period="24h", exclusion_reason=entry["reason"], limit=100
        )
        assert len(items["items"]) == entry["count"], entry


async def test_cognitive_coverage_reports_never_enrolled_situations(
    session_factory, clean_db
):
    # Coverage is measured against ALL completed cognitive situations
    # (the persisted situation-count dimension) — situations whose
    # enrollment failed or never happened shrink the coverage number
    # instead of silently disappearing from the population.
    child_id = await insert_user(session_factory)
    connection_id = await _seed_connection(session_factory, child_id)
    assessment_id = await _seed_assessment(
        session_factory,
        child_id,
        connection_id,
        diagnostics={
            "cognitive_status": "ready",
            "cognitive_policy_decision": "alert",
            "cognitive_situation_count": 3,
        },
    )
    # Only two of the three situations ever enrolled; both were judged.
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S1",
        analyzer_decision="alert",
        judge_result=_judge_result("alert", "alert"),
    )
    await _insert_cognitive_evaluation(
        session_factory,
        child_id=child_id,
        assessment_id=assessment_id,
        situation_key="S2",
        analyzer_decision="no_alert",
        judge_result=_judge_result("no_alert", "no_alert"),
    )
    service = _service(session_factory)
    matrix = (await service.cognitive_agreement_matrix(period="24h"))["matrices"][
        "cognitive"
    ]
    coverage = matrix["coverage"]
    assert coverage["completed_batches"] == 1
    assert coverage["completed_situations"] == 3
    assert coverage["enrolled_situations"] == 2
    assert coverage["judged_situations"] == 2
    assert coverage["never_enrolled_situations"] == 1
    assert coverage["judge_coverage_percent"] == pytest.approx(66.67, abs=0.01)
