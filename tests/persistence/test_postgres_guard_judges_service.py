from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from echo_v2.services.guard_judge import ExposureJudgeOutput, SecurityJudgeOutput
from echo_v2.services.guard_judges_service import (
    GuardJudgeRuntimeConfig,
    GuardJudgesService,
)

pytestmark = pytest.mark.asyncio


def _runtime(enabled: bool) -> GuardJudgeRuntimeConfig:
    return GuardJudgeRuntimeConfig(
        enabled=enabled,
        sampling_rate=0.0,
        provider="openai",
        model="gpt-5.4",
        reasoning_effort="medium",
        timeout_seconds=60,
        max_retries=1,
        snapshot_retention_days=30,
    )


async def _insert_production_judge_evaluation(session_factory, *, created_at=None):
    child_id, evaluation_id, assessment_id = map(str, (uuid4(), uuid4(), uuid4()))
    reviewer_id = str(uuid4())
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, :phone)"),
            {"id": child_id, "phone": f"+100{child_id[:9]}"},
        )
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, :phone)"),
            {"id": reviewer_id, "phone": f"+200{reviewer_id[:9]}"},
        )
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
                    :id, :child, 'security', :assessment,
                    :serialized_input, CAST(:analyzer_output AS jsonb),
                    'gpt-5.6-luna', 'security-prompt-v1', 'security-version-v1',
                    'saved production security policy', 'context-hash',
                    'judge-prompt-v1', 'gpt-5.4', 'openai', 'completed',
                    CAST(:judge_result AS jsonb), 'gpt-5.4', 'openai', :created, :created
                )
                """
            ),
            {
                "id": evaluation_id,
                "child": child_id,
                "assessment": assessment_id,
                "serialized_input": '{"monitored_child":{"name":"Ari"},"chat":{"type":"group"},"window":{"start":"2026-11-30T00:00:00+00:00","end":"2026-11-30T01:00:00+00:00"},"messages":[{"id":"message-1","sender":"Parent","text":"Please call me"}]}',
                "analyzer_output": '{"parent_should_know":false,"child_role":"target","summary":"A summary","reason":"Original analyzer reasoning","evidence_message_ids":[]}',
                "judge_result": '{"verdict":"incorrect","score":0.0,"failure_categories":["potential_false_negative","evidence_incomplete"],"explanation":"Judge explanation","expected_correction":{"decision":true,"child_role":"target","category":null,"evidence_message_ids":["message-1"]},"evidence_message_ids":["message-1"]}',
                "created": created_at or datetime.now(timezone.utc),
            },
        )
        await session.commit()
    return evaluation_id, assessment_id, child_id, reviewer_id


def _valid_judge_result(
    verdict: str,
    *,
    correction_decision: bool | None = None,
    has_correction: bool = True,
    guard_type: str = "security",
) -> dict[str, Any]:
    result = {
        "verdict": verdict,
        "score": {"correct": 1.0, "incorrect": 0.0, "uncertain": 0.5}[verdict],
        "failure_categories": ["potential_false_negative"]
        if verdict == "incorrect"
        else [],
        "explanation": "Persisted test evaluation.",
        "expected_correction": (
            {
                "decision": correction_decision,
                "category": None,
                "child_role": None,
                "evidence_message_ids": [],
            }
            if has_correction and verdict != "correct"
            else None
        ),
        "evidence_message_ids": [],
    }
    output_type = (
        SecurityJudgeOutput if guard_type == "security" else ExposureJudgeOutput
    )
    validated = output_type.model_validate(result).model_dump(mode="json")
    return {"guard_type": guard_type, **validated}


async def _insert_paired_evaluation(
    session_factory,
    *,
    child_id: str,
    connection_id: str,
    guard_type: str,
    analyzer_decision: bool | None,
    judge_result: dict[str, Any] | None,
    created_at: datetime,
    status: str = "completed",
    assessment_id: str | None = None,
    judge_prompt_version: str = "judge-v1",
) -> str:
    assessment_id = assessment_id or str(uuid4())
    evaluation_id = str(uuid4())
    async with session_factory() as session:
        if guard_type == "security":
            await session.execute(
                text(
                    """
                    INSERT INTO guard_simple_assessments (
                        id, child_user_id, connection_id, chat_id, chat_type,
                        timezone, window_start, window_end, parent_should_know,
                        child_role, summary, reason, evidence_message_ids,
                        input_message_ids, model, prompt_version, analyzer_version,
                        created_at
                    ) VALUES (
                        :id, :child, :connection, 'chat', 'private', 'UTC',
                        :created, :created, :decision, 'target', 'summary', 'reason',
                        '[]', '[]', 'analyzer', 'analyzer-v1', 'analyzer-v1', :created
                    ) ON CONFLICT (id) DO NOTHING
                    """
                ),
                {
                    "id": assessment_id,
                    "child": child_id,
                    "connection": connection_id,
                    "created": created_at,
                    "decision": analyzer_decision,
                },
            )
        else:
            await session.execute(
                text(
                    """
                    INSERT INTO guard_exposure_assessments (
                        id, child_user_id, connection_id, chat_id, chat_type,
                        timezone, window_start, window_end, target_version,
                        significant_exposure, summary, reason, evidence_message_ids,
                        input_message_ids, model, prompt_version, analyzer_version,
                        created_at
                    ) VALUES (
                        :id, :child, :connection, 'chat', 'group', 'UTC',
                        :created, :created, 1, :decision, 'summary', 'reason',
                        '[]', '[]', 'analyzer', 'analyzer-v1', 'analyzer-v1', :created
                    ) ON CONFLICT (id) DO NOTHING
                    """
                ),
                {
                    "id": assessment_id,
                    "child": child_id,
                    "connection": connection_id,
                    "created": created_at,
                    "decision": analyzer_decision,
                },
            )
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
                    :id, :child, :guard_type, :assessment_id, '{}', '{}',
                    'analyzer', 'analyzer-v1', 'analyzer-v1', 'policy', 'hash',
                    :judge_prompt_version, 'judge', 'openai', :status,
                    CAST(:judge_result AS jsonb), 'judge', 'openai', :created, :created
                )
                """
            ),
            {
                "id": evaluation_id,
                "child": child_id,
                "guard_type": guard_type,
                "assessment_id": assessment_id,
                "judge_prompt_version": judge_prompt_version,
                "status": status,
                "judge_result": json.dumps(judge_result) if judge_result else None,
                "created": created_at,
            },
        )
        await session.commit()
    return evaluation_id


async def test_postgres_agreement_matrix_and_cell_examples_use_eligible_latest_pairs(
    session_factory, clean_db
) -> None:
    child_id = str(uuid4())
    connection_id = str(uuid4())
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, '+10000000001')"),
            {"id": child_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO whatsapp_connections (
                    id, user_id, provider, provider_connection_id, credentials,
                    webhook_token_hash, connection_status
                ) VALUES (:id, :user, 'waha', 'agreement-test', 'x', 'y', 'connected')
                """
            ),
            {"id": connection_id, "user": child_id},
        )
        await session.commit()

    duplicate_assessment = str(uuid4())
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=True,
        judge_result=_valid_judge_result("incorrect", correction_decision=False),
        created_at=now - timedelta(hours=2),
        assessment_id=duplicate_assessment,
        judge_prompt_version="judge-v0",
    )
    latest_id = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=True,
        judge_result=_valid_judge_result("correct"),
        created_at=now - timedelta(hours=1),
        assessment_id=duplicate_assessment,
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=True,
        judge_result=_valid_judge_result("incorrect", correction_decision=None),
        created_at=now - timedelta(minutes=50),
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=None,
        judge_result=_valid_judge_result("uncertain", correction_decision=False),
        created_at=now - timedelta(minutes=40),
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=False,
        judge_result=_valid_judge_result("incorrect", correction_decision=True),
        created_at=now - timedelta(minutes=30),
        status="failed",
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=False,
        judge_result=_valid_judge_result("uncertain", has_correction=False),
        created_at=now - timedelta(minutes=20),
    )
    false_correct_id = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=False,
        judge_result=_valid_judge_result("correct"),
        created_at=now - timedelta(minutes=15),
    )
    null_correct_id = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=None,
        judge_result=_valid_judge_result("correct"),
        created_at=now - timedelta(minutes=12),
    )
    exposure_id = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="exposure",
        analyzer_decision=False,
        judge_result=_valid_judge_result("correct", guard_type="exposure"),
        created_at=now - timedelta(minutes=10),
    )
    service = GuardJudgesService(
        session_factory=session_factory,
        security=_runtime(enabled=True),
        exposure=_runtime(enabled=True),
        daily_cost_limit_usd=10,
    )

    matrix = await service.agreement_matrix(period="24h", now=now)
    assert matrix["matrices"]["security"]["total"] == 5
    assert matrix["matrices"]["security"]["unpaired_uncertain"] == 1
    assert matrix["matrices"]["exposure"]["total"] == 1
    assert len(matrix["matrices"]["security"]["cells"]) == 9
    security_cells = {
        (cell["analyzer_decision"], cell["judge_decision"]): cell["count"]
        for cell in matrix["matrices"]["security"]["cells"]
    }
    assert security_cells[("true", "true")] == 1
    assert security_cells[("false", "false")] == 1
    assert security_cells[("null", "null")] == 1
    assert security_cells[("true", "null")] == 1
    assert security_cells[("null", "false")] == 1
    assert sum(security_cells.values()) == matrix["matrices"]["security"]["total"]

    examples = await service.evaluations(
        period="24h",
        guard_type="security",
        analyzer_decision="true",
        judge_decision="true",
        now=now,
    )
    assert [item["evaluation_id"] for item in examples["items"]] == [latest_id]
    false_correct = await service.evaluations(
        period="24h",
        guard_type="security",
        analyzer_decision="false",
        judge_decision="false",
        now=now,
    )
    assert [item["evaluation_id"] for item in false_correct["items"]] == [
        false_correct_id
    ]
    null_correct = await service.evaluations(
        period="24h",
        guard_type="security",
        analyzer_decision="null",
        judge_decision="null",
        now=now,
    )
    assert [item["evaluation_id"] for item in null_correct["items"]] == [
        null_correct_id
    ]
    null_examples = await service.evaluations(
        period="24h",
        guard_type="security",
        analyzer_decision="true",
        judge_decision="null",
        now=now,
    )
    assert null_examples["items"][0]["judge_decision"] == "null"
    unpaired_examples = await service.evaluations(
        period="24h",
        guard_type="security",
        analyzer_decision="false",
        judge_decision="null",
        now=now,
    )
    assert unpaired_examples["items"] == []
    exposure_examples = await service.evaluations(
        period="24h",
        guard_type="exposure",
        analyzer_decision="false",
        judge_decision="false",
        now=now,
    )
    assert exposure_examples["items"][0]["evaluation_id"] == exposure_id
    filtered = await service.agreement_matrix(
        period="24h", guard_type="security", verdict="incorrect", now=now
    )
    assert filtered["matrices"]["security"]["total"] == 1
    assert filtered["matrices"]["exposure"]["total"] == 0


async def test_postgres_investigation_returns_exact_snapshot_and_audits_access(
    session_factory, clean_db
) -> None:
    (
        evaluation_id,
        assessment_id,
        _child,
        reviewer_id,
    ) = await _insert_production_judge_evaluation(session_factory)
    service = GuardJudgesService(
        session_factory=session_factory,
        security=_runtime(enabled=True),
        exposure=_runtime(enabled=True),
        daily_cost_limit_usd=10,
    )

    page = await service.evaluations(
        period="24h",
        guard_type="security",
        verdict="incorrect",
        potential_category="potential_false_negative",
    )
    assert [item["evaluation_id"] for item in page["items"]] == [evaluation_id]
    assert "serialized_input" not in page["items"][0]
    assert "analyzer_output" not in page["items"][0]

    detail = await service.evaluation_detail(
        evaluation_id=evaluation_id, reviewer_user_id=reviewer_id
    )
    assert detail is not None
    assert detail["assessment_id"] == assessment_id
    assert detail["serialized_input"] == (
        '{"monitored_child":{"name":"Ari"},"chat":{"type":"group"},'
        '"window":{"start":"2026-11-30T00:00:00+00:00",'
        '"end":"2026-11-30T01:00:00+00:00"},"messages":'
        '[{"id":"message-1","sender":"Parent","text":"Please call me"}]}'
    )
    assert detail["analyzer_output"]["reason"] == "Original analyzer reasoning"
    assert detail["judge_result"]["expected_correction"]["decision"] is True
    assert detail["langsmith_url"] is None
    assert detail["human_reviews"] == []

    assert await service.record_human_review(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        human_verdict="judge_correct",
    )
    reviewed = await service.evaluation_detail(
        evaluation_id=evaluation_id, reviewer_user_id=reviewer_id
    )
    assert reviewed is not None
    assert reviewed["human_reviews"][0]["human_verdict"] == "judge_correct"

    async with session_factory() as session:
        events = (
            (
                await session.execute(
                    text(
                        "SELECT event_type, count(*) AS count "
                        "FROM guard_judge_review_events GROUP BY event_type"
                    )
                )
            )
            .mappings()
            .all()
        )
    assert {row["event_type"]: row["count"] for row in events} == {
        "snapshot_viewed": 2,
        "human_review": 1,
    }
    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM guard_judge_evaluations WHERE id = :id"),
            {"id": evaluation_id},
        )
        await session.commit()
    assert (
        await service.evaluation_detail(
            evaluation_id=evaluation_id, reviewer_user_id=reviewer_id
        )
        is None
    )
    async with session_factory() as session:
        remaining_events = await session.scalar(
            text(
                "SELECT count(*) FROM guard_judge_review_events "
                "WHERE evaluation_id = :id"
            ),
            {"id": evaluation_id},
        )
    assert remaining_events == 0


async def test_postgres_investigation_respects_retention_and_deleted_snapshots(
    session_factory, clean_db
) -> None:
    (
        evaluation_id,
        _assessment_id,
        _child,
        reviewer_id,
    ) = await _insert_production_judge_evaluation(
        session_factory, created_at=datetime.now(timezone.utc) - timedelta(days=31)
    )
    service = GuardJudgesService(
        session_factory=session_factory,
        security=GuardJudgeRuntimeConfig(
            **{**_runtime(enabled=True).__dict__, "snapshot_retention_days": 30}
        ),
        exposure=_runtime(enabled=True),
        daily_cost_limit_usd=10,
    )

    assert (
        await service.evaluation_detail(
            evaluation_id=evaluation_id, reviewer_user_id=reviewer_id
        )
        is None
    )
    assert not await service.record_human_review(
        evaluation_id=evaluation_id,
        reviewer_user_id=reviewer_id,
        human_verdict="judge_correct",
    )
    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM guard_judge_evaluations WHERE id = :id"),
            {"id": evaluation_id},
        )
        await session.commit()
    assert (
        await service.evaluation_detail(
            evaluation_id=evaluation_id, reviewer_user_id=reviewer_id
        )
        is None
    )


async def test_postgres_dashboard_aggregates_empty_judge_tables_without_langsmith(
    session_factory, clean_db
) -> None:
    service = GuardJudgesService(
        session_factory=session_factory,
        security=_runtime(enabled=False),
        exposure=_runtime(enabled=False),
        daily_cost_limit_usd=10.0,
    )

    result = await service.snapshot(
        period="24h", now=datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
    )

    assert result["guards"]["security"]["statistics"]["eligible_assessments"] == 0
    assert result["guards"]["security"]["statistics"]["correct_percent"] is None
    assert result["guards"]["exposure"]["statistics"]["evaluated_assessments"] == 0
    assert result["guards"]["security"]["operations"]["pending_jobs"] == 0
    assert result["disagreements"] == []
