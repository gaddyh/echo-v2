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
    operational_deferral: str | None = None,
    validate_schema: bool = True,
) -> dict[str, Any]:
    """Build a persisted-shape judge result.

    ``validate_schema=False`` reproduces historical (pre-v5) persisted
    output — e.g. a bare null correction, which the current Security
    schema rejects but persisted rows are never rewritten. Security
    null corrections under the v5 contract must pass
    ``operational_deferral`` alongside ``correction_decision=None``.
    """
    correction: dict[str, Any] | None = None
    if has_correction and verdict != "correct":
        correction = {
            "decision": correction_decision,
            "category": None,
            "child_role": None,
            "evidence_message_ids": [],
        }
        if operational_deferral is not None:
            correction["operational_deferral"] = operational_deferral
    result = {
        "verdict": verdict,
        "score": {"correct": 1.0, "incorrect": 0.0, "uncertain": 0.5}[verdict],
        "failure_categories": ["potential_false_negative"]
        if verdict == "incorrect"
        else [],
        "explanation": "Persisted test evaluation.",
        "expected_correction": correction,
        "evidence_message_ids": [],
    }
    if not validate_schema:
        return {"guard_type": guard_type, **result}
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
    assessment_diagnostics: dict[str, Any] | None = None,
    assessment_reason: str = "reason",
    assessment_identity_verified: bool = True,
    analyzer_prompt_version: str = "analyzer-v1",
    analyzer_version: str = "analyzer-v1",
    insert_assessment: bool = True,
) -> str:
    assessment_id = assessment_id or str(uuid4())
    evaluation_id = str(uuid4())
    async with session_factory() as session:
        if insert_assessment:
            if guard_type == "security":
                await session.execute(
                    text(
                        """
                    INSERT INTO guard_simple_assessments (
                        id, child_user_id, connection_id, chat_id, chat_type,
                        timezone, window_start, window_end, parent_should_know,
                        child_role, summary, reason, evidence_message_ids,
                        input_message_ids, model, prompt_version,
                        analyzer_version, identity_verified, diagnostics,
                        created_at
                    ) VALUES (
                        :id, :child, :connection, 'chat', 'private', 'UTC',
                        :created, :created, :decision, 'target', 'summary',
                        :reason, '[]', '[]', 'analyzer', :prompt_version,
                        :analyzer_version, :identity_verified,
                        CAST(:diagnostics AS jsonb), :created
                    ) ON CONFLICT (id) DO NOTHING
                    """
                    ),
                    {
                        "id": assessment_id,
                        "child": child_id,
                        "connection": connection_id,
                        "created": created_at,
                        "decision": analyzer_decision,
                        "reason": assessment_reason,
                        "identity_verified": assessment_identity_verified,
                        "prompt_version": analyzer_prompt_version,
                        "analyzer_version": analyzer_version,
                        "diagnostics": (
                            json.dumps(assessment_diagnostics)
                            if assessment_diagnostics is not None
                            else None
                        ),
                    },
                )
            else:
                await session.execute(
                    text(
                        """
                    INSERT INTO guard_exposure_assessments (
                        id, child_user_id, connection_id, chat_id, chat_type,
                        timezone, window_start, window_end, target_version,
                        significant_exposure, summary, reason,
                        evidence_message_ids, input_message_ids, model,
                        prompt_version, analyzer_version, diagnostics,
                        created_at
                    ) VALUES (
                        :id, :child, :connection, 'chat', 'group', 'UTC',
                        :created, :created, 1, :decision, 'summary', :reason,
                        '[]', '[]', 'analyzer', :prompt_version,
                        :analyzer_version, CAST(:diagnostics AS jsonb),
                        :created
                    ) ON CONFLICT (id) DO NOTHING
                    """
                    ),
                    {
                        "id": assessment_id,
                        "child": child_id,
                        "connection": connection_id,
                        "created": created_at,
                        "decision": analyzer_decision,
                        "reason": assessment_reason,
                        "prompt_version": analyzer_prompt_version,
                        "analyzer_version": analyzer_version,
                        "diagnostics": (
                            json.dumps(assessment_diagnostics)
                            if assessment_diagnostics is not None
                            else None
                        ),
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
                    'analyzer', :analyzer_prompt_version, :analyzer_version,
                    'policy', 'hash', :judge_prompt_version, 'judge', 'openai',
                    :status, CAST(:judge_result AS jsonb), 'judge', 'openai',
                    :created, :created
                )
                """
            ),
            {
                "id": evaluation_id,
                "child": child_id,
                "guard_type": guard_type,
                "assessment_id": assessment_id,
                "judge_prompt_version": judge_prompt_version,
                "analyzer_prompt_version": analyzer_prompt_version,
                "analyzer_version": analyzer_version,
                "status": status,
                "judge_result": json.dumps(judge_result) if judge_result else None,
                "created": created_at,
            },
        )
        await session.commit()
    return evaluation_id


async def test_postgres_agreement_matrix_is_binary_and_reconciles_population(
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

    tri_state_security = {
        "analyzer_prompt_version": "baseline-b-v5-tri-state-ambiguity",
        "analyzer_version": "2026-11-28.1",
    }
    tri_state_exposure = {
        "analyzer_prompt_version": "exposure-shadow-v2-hebrew-summary",
        "analyzer_version": "2026-10-21.1",
    }
    semantic_diagnostics = {
        "truncated": False,
        "omitted_message_count": 0,
        "incomplete_media_evidence": False,
        "semantic_uncertainty": True,
    }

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
        judge_result=_valid_judge_result(
            "incorrect", correction_decision=None, validate_schema=False
        ),
        created_at=now - timedelta(minutes=50),
    )
    semantic_correct_id = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=None,
        judge_result=_valid_judge_result("correct"),
        created_at=now - timedelta(minutes=45),
        assessment_diagnostics=dict(semantic_diagnostics),
        **tri_state_security,
    )
    semantic_corrected_id = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=None,
        judge_result=_valid_judge_result("uncertain", correction_decision=False),
        created_at=now - timedelta(minutes=42),
        assessment_diagnostics=dict(semantic_diagnostics),
        **tri_state_security,
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=None,
        judge_result=_valid_judge_result("correct"),
        created_at=now - timedelta(minutes=40),
        assessment_diagnostics={"empty_context": True},
        assessment_reason="The current-day context is empty.",
        **tri_state_security,
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=None,
        judge_result=_valid_judge_result("correct"),
        created_at=now - timedelta(minutes=38),
        assessment_diagnostics={"truncated": False},
        **tri_state_security,
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=None,
        judge_result=_valid_judge_result("correct"),
        created_at=now - timedelta(minutes=36),
        assessment_diagnostics={"truncated": False},
        analyzer_prompt_version="baseline-b-v6-binary",
        analyzer_version="2026-12-10.1",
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
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=False,
        judge_result={
            "guard_type": "security",
            "verdict": "incorrect",
            "score": 0.0,
            "failure_categories": ["potential_false_negative"],
            "explanation": "Legacy judge output without a correction.",
            "expected_correction": None,
            "evidence_message_ids": [],
        },
        created_at=now - timedelta(minutes=18),
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=False,
        judge_result=_valid_judge_result("incorrect", correction_decision=True),
        created_at=now - timedelta(minutes=16),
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
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=False,
        judge_result=None,
        created_at=now - timedelta(minutes=14),
        status="failed",
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=False,
        judge_result=None,
        created_at=now - timedelta(minutes=13),
        status="pending",
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=False,
        judge_result=_valid_judge_result("correct"),
        created_at=now - timedelta(minutes=12),
        status="queue_pending",
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=False,
        judge_result=_valid_judge_result("correct"),
        created_at=now - timedelta(minutes=11),
        insert_assessment=False,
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
    exposure_semantic_id = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="exposure",
        analyzer_decision=None,
        judge_result=_valid_judge_result("correct", guard_type="exposure"),
        created_at=now - timedelta(minutes=8),
        assessment_diagnostics={
            "truncated": False,
            "omitted_message_count": 0,
            "incomplete_media_evidence": False,
        },
        **tri_state_exposure,
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="exposure",
        analyzer_decision=None,
        judge_result=_valid_judge_result("correct", guard_type="exposure"),
        created_at=now - timedelta(minutes=6),
        assessment_diagnostics={"incomplete_media_evidence": True},
        assessment_reason="incomplete_media_evidence_could_change_negative",
        **tri_state_exposure,
    )
    service = GuardJudgesService(
        session_factory=session_factory,
        security=_runtime(enabled=True),
        exposure=_runtime(enabled=True),
        daily_cost_limit_usd=10,
    )

    matrix = await service.agreement_matrix(period="24h", now=now)
    security = matrix["matrices"]["security"]
    assert security["population"] == 15
    assert security["population_basis"] == "latest_judge_evaluation_per_assessment"
    assert security["total"] == 5
    assert security["reconciled_semantic_null"] == 2
    security_cells = {
        (cell["analyzer_decision"], cell["judge_decision"]): cell["count"]
        for cell in security["cells"]
    }
    assert set(security_cells) == {
        ("true", "true"),
        ("true", "false"),
        ("false", "true"),
        ("false", "false"),
    }
    assert security_cells[("true", "true")] == 1
    assert security_cells[("true", "false")] == 0
    assert security_cells[("false", "true")] == 1
    assert security_cells[("false", "false")] == 3
    assert security["excluded"] == [
        {
            "reason": "execution_failure",
            "count": 1,
            "analyzer_decisions": {"false": 1},
        },
        {
            "reason": "judgment_pending",
            "count": 1,
            "analyzer_decisions": {"false": 1},
        },
        {
            "reason": "judgment_not_completed",
            "count": 1,
            "analyzer_decisions": {"false": 1},
        },
        {
            "reason": "missing_assessment",
            "count": 1,
            "analyzer_decisions": {"null": 1},
        },
        {
            "reason": "analyzer_operational_null",
            "count": 2,
            "analyzer_decisions": {"null": 2},
        },
        {
            "reason": "analyzer_unclassified_null",
            "count": 1,
            "analyzer_decisions": {"null": 1},
        },
        {
            "reason": "judge_null_correction",
            "count": 1,
            "analyzer_decisions": {"true": 1},
        },
        {
            "reason": "judge_uncertain_no_correction",
            "count": 1,
            "analyzer_decisions": {"false": 1},
        },
        {
            "reason": "judge_incorrect_no_correction",
            "count": 1,
            "analyzer_decisions": {"false": 1},
        },
    ]
    assert (
        security["total"] + sum(entry["count"] for entry in security["excluded"])
        == security["population"]
    )
    exposure = matrix["matrices"]["exposure"]
    assert exposure["population"] == 3
    assert exposure["total"] == 2
    assert exposure["reconciled_semantic_null"] == 1
    exposure_cells = {
        (cell["analyzer_decision"], cell["judge_decision"]): cell["count"]
        for cell in exposure["cells"]
    }
    assert exposure_cells[("false", "false")] == 2
    assert exposure_cells[("true", "true")] == 0
    assert exposure["excluded"] == [
        {
            "reason": "analyzer_operational_null",
            "count": 1,
            "analyzer_decisions": {"null": 1},
        }
    ]
    assert (
        exposure["total"] + sum(entry["count"] for entry in exposure["excluded"])
        == exposure["population"]
    )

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
        false_correct_id,
        semantic_corrected_id,
        semantic_correct_id,
    ]
    semantic_item = next(
        item
        for item in false_correct["items"]
        if item["evaluation_id"] == semantic_correct_id
    )
    assert semantic_item["analyzer_null_kind"] == "semantic"
    # Excluded rows are browsed by their exclusion reason, never as paired
    # decision rows: a null analyzer decision cannot land in a matrix cell.
    operational_nulls = await service.evaluations(
        period="24h",
        guard_type="security",
        exclusion_reason="analyzer_operational_null",
        now=now,
    )
    assert len(operational_nulls["items"]) == 2
    unclassified_nulls = await service.evaluations(
        period="24h",
        guard_type="security",
        exclusion_reason="analyzer_unclassified_null",
        now=now,
    )
    assert len(unclassified_nulls["items"]) == 1
    assert all(
        item["analyzer_null_kind"] != "semantic"
        for item in operational_nulls["items"] + unclassified_nulls["items"]
    )
    assert all(
        item["exclusion_reason"] is not None
        for item in operational_nulls["items"] + unclassified_nulls["items"]
    )
    paired_null = await service.evaluations(
        period="24h",
        guard_type="security",
        analyzer_decision="null",
        now=now,
    )
    assert paired_null["items"] == []
    null_corrections = await service.evaluations(
        period="24h",
        guard_type="security",
        exclusion_reason="judge_null_correction",
        now=now,
    )
    assert [item["analyzer_decision"] for item in null_corrections["items"]] == ["true"]
    assert all(item["judge_decision"] == "null" for item in null_corrections["items"])
    exposure_examples = await service.evaluations(
        period="24h",
        guard_type="exposure",
        analyzer_decision="false",
        judge_decision="false",
        now=now,
    )
    assert [item["evaluation_id"] for item in exposure_examples["items"]] == [
        exposure_semantic_id,
        exposure_id,
    ]
    filtered = await service.agreement_matrix(
        period="24h", guard_type="security", verdict="incorrect", now=now
    )
    filtered_security = filtered["matrices"]["security"]
    assert filtered_security["population"] == 3
    assert filtered_security["total"] == 1
    assert filtered_security["excluded"] == [
        {
            "reason": "judge_null_correction",
            "count": 1,
            "analyzer_decisions": {"true": 1},
        },
        {
            "reason": "judge_incorrect_no_correction",
            "count": 1,
            "analyzer_decisions": {"false": 1},
        },
    ]
    assert filtered["matrices"]["exposure"]["population"] == 0


async def test_postgres_matrix_reports_exclusion_composition_and_null_correction_drill(
    session_factory, clean_db
) -> None:
    """Production failure pattern (2026-12-12 Mika incident).

    A binary-contract Security analyzer ``true`` decision judged ``incorrect``
    with a JSON-null proposed decision is excluded as ``judge_null_correction``
    — it is never a decision-disagreement cell — and the exclusion entry must
    expose its analyzer-decision composition so positive decisions hidden in
    exclusions stay visible and reachable.
    """
    child_id = str(uuid4())
    connection_id = str(uuid4())
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, '+10000000003')"),
            {"id": child_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO whatsapp_connections (
                    id, user_id, provider, provider_connection_id, credentials,
                    webhook_token_hash, connection_status
                ) VALUES (:id, :user, 'waha', 'null-correction-test', 'x', 'y',
                          'connected')
                """
            ),
            {"id": connection_id, "user": child_id},
        )
        await session.commit()

    binary_contract = {
        "analyzer_prompt_version": "baseline-b-v8-natural-names",
        "analyzer_version": "2026-12-12.1",
    }
    true_null_corrected_id = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=True,
        judge_result=_valid_judge_result(
            "incorrect", correction_decision=None, validate_schema=False
        ),
        created_at=now - timedelta(minutes=30),
        **binary_contract,
    )
    false_null_corrected_id = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=False,
        judge_result=_valid_judge_result(
            "incorrect",
            correction_decision=None,
            operational_deferral="unverified_identity",
        ),
        created_at=now - timedelta(minutes=25),
        **binary_contract,
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=False,
        judge_result=_valid_judge_result("correct"),
        created_at=now - timedelta(minutes=20),
        **binary_contract,
    )
    service = GuardJudgesService(
        session_factory=session_factory,
        security=_runtime(enabled=True),
        exposure=_runtime(enabled=True),
        daily_cost_limit_usd=10,
    )

    matrix = await service.agreement_matrix(period="24h", now=now)
    security = matrix["matrices"]["security"]
    assert security["population"] == 3
    assert security["total"] == 1
    cells = {
        (cell["analyzer_decision"], cell["judge_decision"]): cell["count"]
        for cell in security["cells"]
    }
    assert cells[("true", "false")] == 0
    assert cells[("true", "true")] == 0
    assert cells[("false", "true")] == 0
    assert cells[("false", "false")] == 1
    assert security["excluded"] == [
        {
            "reason": "judge_null_correction",
            "count": 2,
            "analyzer_decisions": {"true": 1, "false": 1},
        }
    ]
    assert (
        security["total"] + sum(entry["count"] for entry in security["excluded"])
        == security["population"]
    )

    null_corrected = await service.evaluations(
        period="24h",
        guard_type="security",
        exclusion_reason="judge_null_correction",
        now=now,
    )
    assert {item["evaluation_id"] for item in null_corrected["items"]} == {
        true_null_corrected_id,
        false_null_corrected_id,
    }
    assert all(
        item["exclusion_reason"] == "judge_null_correction"
        for item in null_corrected["items"]
    )
    true_only = await service.evaluations(
        period="24h",
        guard_type="security",
        exclusion_reason="judge_null_correction",
        analyzer_decision="true",
        now=now,
    )
    assert [item["evaluation_id"] for item in true_only["items"]] == [
        true_null_corrected_id
    ]
    assert true_only["items"][0]["analyzer_decision"] == "true"
    assert true_only["items"][0]["judge_decision"] == "null"
    # The judge proposed no binary decision, so the null-corrected rows are
    # never decision-disagreement pairs: every paired drill-through (cell
    # clicks and analyzer-only decision filters) excludes them.
    cell_drill = await service.evaluations(
        period="24h",
        guard_type="security",
        analyzer_decision="true",
        judge_decision="false",
        now=now,
    )
    assert cell_drill["items"] == []
    analyzer_only = await service.evaluations(
        period="24h",
        guard_type="security",
        analyzer_decision="true",
        now=now,
    )
    assert analyzer_only["items"] == []


async def test_postgres_agreement_matrix_selects_latest_evaluation_before_eligibility(
    session_factory, clean_db
) -> None:
    child_id = str(uuid4())
    connection_id = str(uuid4())
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, '+10000000002')"),
            {"id": child_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO whatsapp_connections (
                    id, user_id, provider, provider_connection_id, credentials,
                    webhook_token_hash, connection_status
                ) VALUES (:id, :user, 'waha', 'latest-eval-test', 'x', 'y', 'connected')
                """
            ),
            {"id": connection_id, "user": child_id},
        )
        await session.commit()

    superseded_true = str(uuid4())
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=True,
        judge_result=_valid_judge_result("correct"),
        created_at=now - timedelta(hours=3),
        assessment_id=superseded_true,
        judge_prompt_version="judge-v0",
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=True,
        judge_result=None,
        created_at=now - timedelta(hours=1),
        assessment_id=superseded_true,
        status="failed",
    )
    superseded_false = str(uuid4())
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=False,
        judge_result=_valid_judge_result("correct"),
        created_at=now - timedelta(hours=3),
        assessment_id=superseded_false,
        judge_prompt_version="judge-v0",
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=False,
        judge_result=None,
        created_at=now - timedelta(hours=1),
        assessment_id=superseded_false,
        status="pending",
    )
    skipped_assessment = str(uuid4())
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=True,
        judge_result=_valid_judge_result("correct"),
        created_at=now - timedelta(hours=3),
        assessment_id=skipped_assessment,
        judge_prompt_version="judge-v0",
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="security",
        analyzer_decision=True,
        judge_result=None,
        created_at=now - timedelta(minutes=30),
        assessment_id=skipped_assessment,
        status="skipped",
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        guard_type="exposure",
        analyzer_decision=None,
        judge_result=_valid_judge_result("correct", guard_type="exposure"),
        created_at=now - timedelta(minutes=25),
        analyzer_prompt_version="exposure-shadow-v2-hebrew-summary",
        analyzer_version="2026-10-21.1",
    )
    service = GuardJudgesService(
        session_factory=session_factory,
        security=_runtime(enabled=True),
        exposure=_runtime(enabled=True),
        daily_cost_limit_usd=10,
    )

    matrix = await service.agreement_matrix(period="24h", now=now)
    security = matrix["matrices"]["security"]
    assert security["population_basis"] == "latest_judge_evaluation_per_assessment"
    assert security["population"] == 3
    assert security["total"] == 0
    assert security["reconciled_semantic_null"] == 0
    security_cells = {
        (cell["analyzer_decision"], cell["judge_decision"]): cell["count"]
        for cell in security["cells"]
    }
    assert security_cells[("true", "true")] == 0
    assert security_cells[("false", "false")] == 0
    assert security["excluded"] == [
        {
            "reason": "execution_failure",
            "count": 1,
            "analyzer_decisions": {"true": 1},
        },
        {
            "reason": "judgment_skipped",
            "count": 1,
            "analyzer_decisions": {"true": 1},
        },
        {
            "reason": "judgment_pending",
            "count": 1,
            "analyzer_decisions": {"false": 1},
        },
    ]
    assert (
        security["total"] + sum(entry["count"] for entry in security["excluded"])
        == security["population"]
    )
    exposure = matrix["matrices"]["exposure"]
    assert exposure["population"] == 1
    assert exposure["total"] == 0
    assert exposure["reconciled_semantic_null"] == 0
    assert exposure["excluded"] == [
        {
            "reason": "analyzer_unclassified_null",
            "count": 1,
            "analyzer_decisions": {"null": 1},
        }
    ]
    assert (
        exposure["total"] + sum(entry["count"] for entry in exposure["excluded"])
        == exposure["population"]
    )

    for analyzer, judge in (("true", "true"), ("false", "false")):
        drill_through = await service.evaluations(
            period="24h",
            guard_type="security",
            analyzer_decision=analyzer,
            judge_decision=judge,
            now=now,
        )
        assert drill_through["items"] == []
    exposure_null = await service.evaluations(
        period="24h",
        guard_type="exposure",
        exclusion_reason="analyzer_unclassified_null",
        now=now,
    )
    assert len(exposure_null["items"]) == 1
    assert exposure_null["items"][0]["analyzer_null_kind"] == "unclassified"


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
