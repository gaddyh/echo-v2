"""Postgres-backed tests for Exposure Guard shadow persistence."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from echo_v2.domain.guard_exposure import ExposureAssessment, ExposureCategory
from echo_v2.domain.guard_judge_evaluation import GuardJudgeJobPayload
from echo_v2.domain.guard_simple import ChildRole, SafetyAssessment
from echo_v2.domain.parent_attention import ParentAttentionOutcomeStatus
from echo_v2.persistence.guard_exposure_delivery import (
    ExposureDeliveryOutcome,
    ExposureDeliveryState,
)
from echo_v2.persistence.guard_judge_evaluations import (
    PostgresGuardJudgeEvaluationRepository,
)
from echo_v2.persistence.postgres_guard_exposure import (
    PostgresGuardExposureAssessmentRepository,
    _json_safe,
)
from echo_v2.persistence.postgres_guard_exposure_delivery import (
    PostgresExposureDeliveryRepository,
)
from echo_v2.persistence.postgres_guard_simple import (
    PostgresGuardSimpleAssessmentRepository,
)
from tests.persistence.conftest import insert_user

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 10, 18, 10, tzinfo=timezone.utc)


async def connection(session_factory, user_id: str) -> str:
    from sqlalchemy import text

    async with session_factory() as session:
        result = await session.execute(
            text(
                "INSERT INTO whatsapp_connections "
                "(user_id, provider, provider_connection_id, credentials, "
                "webhook_token_hash, connection_status) "
                "VALUES (:uid, 'baileys', :pid, :creds, :hash, 'connected') RETURNING id"
            ),
            {"uid": user_id, "pid": str(uuid.uuid4()), "creds": b"x", "hash": b"x"},
        )
        value = str(result.scalar_one())
        await session.commit()
        return value


def assessment(
    child: str, connection_id: str, *, decision: bool | None
) -> ExposureAssessment:
    return ExposureAssessment(
        significant_exposure=decision,
        category=ExposureCategory.BULLYING if decision else None,
        summary="Repeated targeting." if decision else "No significant event.",
        evidence_message_ids=("m1",) if decision else (),
        reason="Targeted humiliation." if decision else "Ordinary conversation.",
        input_message_ids=("m1", "m2"),
        input_content_hash="hash",
        child_user_id=child,
        connection_id=connection_id,
        chat_id="class@g.us",
        chat_type="group",
        chat_name="Class group",
        timezone="UTC",
        window_start=NOW.replace(hour=0),
        window_end=NOW,
        target_version=1,
        model="test",
        prompt_version="test",
        analyzer_version="test",
        created_at=NOW,
    )


def security_assessment(child: str, connection_id: str) -> SafetyAssessment:
    return SafetyAssessment(
        parent_should_know=False,
        child_role=ChildRole.PARTICIPANT,
        summary="No concern.",
        evidence_message_ids=(),
        reason="Ordinary conversation.",
        input_message_ids=("m1", "m2"),
        input_content_hash="hash",
        child_user_id=child,
        connection_id=connection_id,
        chat_id="class@g.us",
        chat_type="group",
        chat_name="Class group",
        timezone="UTC",
        window_start=NOW.replace(hour=0),
        window_end=NOW,
        model="test",
        prompt_version="test",
        analyzer_version="test",
        created_at=NOW,
    )


async def test_exposure_commit_enqueues_judge_job_atomically(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610692")
    connection_id = await connection(session_factory, child)
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, "
                "connection_id, pending_since, next_analysis_at, is_group) "
                "VALUES (:child, 'class@g.us', 1, :at, :connection, :at, :at, true)"
            ),
            {"child": child, "connection": connection_id, "at": NOW},
        )
        await session.commit()
    payload = GuardJudgeJobPayload(
        guard_type="exposure",
        serialized_input='{"messages":[{"id":"m1","text":"group"}]}',
        analyzer_output={"significant_exposure": False, "evidence_message_ids": []},
        analyzer_model="exposure-model",
        analyzer_prompt_version="exposure-prompt-v1",
        analyzer_version="exposure-analyzer-v1",
        analyzer_policy="exposure policy",
        context_hash="snapshot-hash",
        judge_prompt_version="guard-exposure-judge-v1",
        judge_model="judge-model",
        judge_provider="openai",
    )
    outcome = await PostgresGuardSimpleAssessmentRepository(
        session_factory
    ).commit_batch_outcome(
        child_user_id=child,
        chat_id="class@g.us",
        target_version=1,
        assessment=security_assessment(child, connection_id),
        exposure_assessment=assessment(child, connection_id, decision=False),
        processed_message_ids=[],
        analyzed_at=NOW,
        exposure_judge_job=payload,
    )

    assert outcome.status == "committed"
    assert outcome.exposure_assessment_id
    [job] = await PostgresGuardJudgeEvaluationRepository(session_factory).claim_due()
    assert job.assessment_id == outcome.exposure_assessment_id
    assert job.guard_type == "exposure"
    assert job.serialized_input == payload.serialized_input


async def test_exposure_json_safe_diagnostics() -> None:
    assert _json_safe({"time": NOW, "items": (NOW,)}) == {
        "time": NOW.isoformat(),
        "items": [NOW.isoformat()],
    }
    assert _json_safe("plain") == "plain"


async def test_exposure_repository_round_trip_and_queries(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610690")
    connection_id = await connection(session_factory, child)
    repository = PostgresGuardExposureAssessmentRepository(session_factory)

    saved_id = await repository.save(assessment(child, connection_id, decision=True))
    await repository.save(assessment(child, connection_id, decision=False))
    await repository.save(
        replace(assessment(child, connection_id, decision=None), id=str(uuid.uuid4()))
    )
    loaded = await repository.get(saved_id)
    listed = await repository.list_for_children(
        child_user_ids=[child],
        chat_id="class@g.us",
        decision="yes",
        limit=10,
    )
    counts = await repository.count_for_children(child_user_ids=[child])
    assert await repository.get("00000000-0000-0000-0000-000000000000") is None
    assert await repository.list_for_children(child_user_ids=[], limit=10) == []
    assert await repository.list_for_children(
        child_user_ids=[child], decision="no", limit=10
    )
    assert await repository.list_for_children(
        child_user_ids=[child], decision="unknown", limit=10
    )
    await repository.list_for_children(
        child_user_ids=[child],
        before=(NOW, saved_id),
        limit=10,
        created_after=NOW.replace(hour=0),
        created_before=NOW.replace(hour=23),
    )

    assert loaded is not None and loaded.category is ExposureCategory.BULLYING
    assert listed[0].id == saved_id
    assert counts == {"analyzed": 3, "yes": 1, "no": 1, "unknown": 1}


async def test_exposure_delivery_repository_round_trip_and_overlap(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610692")
    guardian = await insert_user(session_factory, "+972546610693")
    connection_id = await connection(session_factory, child)
    exposure_repo = PostgresGuardExposureAssessmentRepository(session_factory)
    assessment_id = await exposure_repo.save(
        assessment(child, connection_id, decision=True)
    )
    repository = PostgresExposureDeliveryRepository(session_factory)

    state = ExposureDeliveryState(
        guardian_user_id=guardian,
        child_user_id=child,
        chat_id="class@g.us",
        last_scheduled_assessment_id=assessment_id,
        last_scheduled_evidence_ids=("m1",),
        updated_at=NOW,
    )
    assert await repository.reserve_state(state)
    assert not await repository.reserve_state(
        replace(state, last_scheduled_evidence_ids=("m1", "m2"))
    )
    loaded_state = await repository.get_state(
        guardian_user_id=guardian, child_user_id=child, chat_id="class@g.us"
    )
    assert loaded_state is not None
    assert loaded_state.last_scheduled_evidence_ids == state.last_scheduled_evidence_ids
    assert loaded_state.last_scheduled_assessment_id == assessment_id
    await repository.save_state(replace(state, last_scheduled_evidence_ids=("m2",)))

    outcome = ExposureDeliveryOutcome(
        assessment_id=assessment_id,
        child_user_id=child,
        chat_id="class@g.us",
        evidence_message_ids=("m1", "m2"),
        status=ParentAttentionOutcomeStatus.SCHEDULED,
        reason="scheduled",
        guardian_user_id=guardian,
        created_at=NOW,
        updated_at=NOW,
    )
    await repository.save_outcome(outcome)
    loaded_outcome = await repository.get_outcome(
        assessment_id, guardian_user_id=guardian
    )
    assert loaded_outcome is not None
    assert loaded_outcome.evidence_message_ids == outcome.evidence_message_ids
    assert loaded_outcome.status is outcome.status
    assert loaded_outcome.reason == outcome.reason
    assert loaded_outcome.updated_at is not None
    overlapping = await repository.list_overlapping(
        guardian_user_id=guardian,
        child_user_id=child,
        chat_id="class@g.us",
        evidence_message_ids=("m2",),
        pending_only=True,
    )
    assert len(overlapping) == 1
    assert overlapping[0].assessment_id == assessment_id
    reconcilable = await repository.list_reconcilable(limit=10)
    assert len(reconcilable) == 1
    assert reconcilable[0].assessment_id == assessment_id
    await repository.save_outcome(
        replace(outcome, status=ParentAttentionOutcomeStatus.SENT, reason="sent")
    )
    assert await repository.list_reconcilable(limit=10) == []


async def test_exposure_commit_requires_existing_guard_state(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610691")
    connection_id = await connection(session_factory, child)
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, connection_id, is_group) "
                "VALUES (:child, :chat, 1, :at, :connection, true)"
            ),
            {
                "child": child,
                "chat": "class@g.us",
                "at": NOW,
                "connection": connection_id,
            },
        )
        await session.commit()
    repo = PostgresGuardSimpleAssessmentRepository(session_factory)

    async def commit(chat: str, version: int) -> tuple[str, str | None]:
        outcome = await repo.commit_batch_outcome(
            child_user_id=child,
            chat_id=chat,
            target_version=version,
            assessment=security_assessment(child, connection_id),
            exposure_assessment=assessment(child, connection_id, decision=True),
            processed_message_ids=[],
            analyzed_at=NOW,
        )
        return outcome.status, outcome.exposure_assessment_id

    status, item_id = await commit("class@g.us", 1)
    # Version drift during analysis is benign under the per-chat lock — the
    # Exposure result for a committed batch must not be dropped.
    drifted_status, drifted_id = await commit("class@g.us", 99)
    missing_status, missing_id = await commit("absent@g.us", 1)
    assert status == "committed" and item_id
    assert (drifted_status, drifted_id) == ("committed", drifted_id)
    assert (missing_status, missing_id) == ("missing", None)
