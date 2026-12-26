"""Postgres-backed tests for isolated Baseline B assessment history."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_judge_evaluation import GuardJudgeJobPayload
from echo_v2.domain.guard_simple import ChildRole, SafetyAssessment, SecurityCategory
from echo_v2.persistence.guard_judge_evaluations import (
    PostgresGuardJudgeEvaluationRepository,
)
from echo_v2.persistence.postgres_chat import PostgresMessageRepository
from echo_v2.persistence.postgres_guard_simple import (
    PostgresGuardSimpleAssessmentRepository,
    _json_safe_diagnostics,
)
from echo_v2.ports.whatsapp import MessageDirection
from tests.persistence.conftest import insert_user

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 10, 16, 10, tzinfo=timezone.utc)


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
    child: str,
    connection_id: str,
    *,
    parent_should_know: bool | None,
    created_at: datetime,
    chat_id: str = "group@g.us",
    chat_name: str = "Class group",
    category: str | None = None,
) -> SafetyAssessment:
    return SafetyAssessment(
        child_user_id=child,
        connection_id=connection_id,
        chat_id=chat_id,
        chat_type="group",
        chat_name=chat_name,
        timezone="Asia/Jerusalem",
        window_start=NOW.replace(hour=0),
        window_end=NOW,
        parent_should_know=parent_should_know,
        child_role=ChildRole.TARGET,
        category=SecurityCategory(category) if category else None,
        summary="summary",
        reason="reason",
        evidence_message_ids=("message-1",) if parent_should_know else (),
        model="test",
        prompt_version="baseline-b-test",
        analyzer_version="baseline-b-test",
        created_at=created_at,
    )


async def test_assessment_commit_enqueues_judge_snapshot_atomically(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610691")
    connection_id = await connection(session_factory, child)
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, "
                "connection_id, pending_since, next_analysis_at, is_group) "
                "VALUES (:child, 'group@g.us', 1, :at, :connection, :at, :at, true)"
            ),
            {"child": child, "connection": connection_id, "at": NOW},
        )
        await session.commit()
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)
    job = GuardJudgeJobPayload(
        guard_type="security",
        serialized_input='{"messages":[{"id":"message-1","text":"test"}]}',
        analyzer_output={"parent_should_know": False, "evidence_message_ids": []},
        analyzer_model="analyzer-model",
        analyzer_prompt_version="prompt-v1",
        analyzer_version="analyzer-v1",
        analyzer_policy="policy",
        context_hash="snapshot-hash",
        judge_prompt_version="guard-security-judge-v1",
        judge_model="judge-model",
        judge_provider="openai",
    )

    outcome = await repository.commit_batch_outcome(
        child_user_id=child,
        chat_id="group@g.us",
        target_version=1,
        assessment=assessment(
            child,
            connection_id,
            parent_should_know=False,
            created_at=NOW,
        ),
        processed_message_ids=[],
        analyzed_at=NOW,
        judge_job=job,
    )

    status = outcome.status
    assessment_id = outcome.security_assessment_id
    assert status == "committed" and assessment_id
    [queued] = await PostgresGuardJudgeEvaluationRepository(session_factory).claim_due()
    assert queued.assessment_id == assessment_id
    assert queued.serialized_input == job.serialized_input
    assert queued.configured_judge_model == "judge-model"


async def test_judge_outbox_failure_does_not_rollback_security_assessment(
    session_factory, clean_db, monkeypatch
) -> None:
    """A judge-outbox enqueue failure is contained by a savepoint: the
    assessment AND the checkpoint still commit (judge sampling is
    best-effort by design), the batch is marked processed, and the judgment
    for this attempt is lost — there is no re-enqueue recovery; the outbox
    retry machinery only covers jobs that were durably enqueued."""
    from unittest.mock import AsyncMock

    import echo_v2.persistence.postgres_guard_simple as persistence_module

    child = await insert_user(session_factory, "+972546610693")
    connection_id = await connection(session_factory, child)
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, "
                "connection_id, pending_since, next_analysis_at, is_group) "
                "VALUES (:child, 'group@g.us', 1, :at, :connection, :at, :at, true)"
            ),
            {"child": child, "connection": connection_id, "at": NOW},
        )
        await session.commit()
    messages = PostgresMessageRepository(session_factory)
    message_ids = []
    for index in range(2):
        item = Message(
            id=str(uuid.uuid4()),
            user_id=child,
            connection_id=connection_id,
            chat_id="group@g.us",
            provider_message_id=f"judge-fail-{index}",
            direction=MessageDirection.INBOUND,
            sender_id="peer",
            timestamp=NOW - timedelta(minutes=2 - index),
            message_type="text",
            text=f"m{index}",
        )
        await messages.save(item)
        message_ids.append(item.id)
    monkeypatch.setattr(
        persistence_module,
        "enqueue_guard_judge_job",
        AsyncMock(side_effect=RuntimeError("outbox unavailable")),
    )
    assessment_repo = PostgresGuardSimpleAssessmentRepository(session_factory)
    outcome = await assessment_repo.commit_batch_outcome(
        child_user_id=child,
        chat_id="group@g.us",
        target_version=1,
        assessment=assessment(
            child, connection_id, parent_should_know=True, created_at=NOW
        ),
        processed_message_ids=message_ids,
        analyzed_at=NOW,
        judge_job=GuardJudgeJobPayload(
            guard_type="security",
            serialized_input='{"messages":[]}',
            analyzer_output={"parent_should_know": True},
            analyzer_model="model",
            analyzer_prompt_version="prompt",
            analyzer_version="analyzer",
            analyzer_policy="policy",
            context_hash="hash",
            judge_prompt_version="judge-prompt",
            judge_model="judge",
            judge_provider="openai",
        ),
    )
    status = outcome.status
    assessment_id = outcome.security_assessment_id
    assert status == "committed" and assessment_id
    assert await assessment_repo.get(assessment_id) is not None
    assert (
        await PostgresGuardJudgeEvaluationRepository(session_factory).claim_due() == []
    )
    # The checkpoint advanced despite the lost judge job: the batch is
    # fully marked and the schedule drained.
    assert (
        await messages.count_pending_for_guard(user_id=child, chat_id="group@g.us") == 0
    )
    async with session_factory() as session:
        schedule = (
            await session.execute(
                text(
                    "SELECT next_analysis_at, last_analyzed_version, "
                    "activity_version FROM guard_chat_state "
                    "WHERE child_user_id = :child AND chat_id = 'group@g.us'"
                ),
                {"child": child},
            )
        ).one()
    assert schedule.next_analysis_at is None
    assert schedule.last_analyzed_version == schedule.activity_version


async def _seed_group_state(session_factory, child: str, connection_id: str) -> None:
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, "
                "connection_id, pending_since, next_analysis_at, is_group) "
                "VALUES (:child, 'group@g.us', 1, :at, :connection, :at, :at, true)"
            ),
            {"child": child, "connection": connection_id, "at": NOW},
        )
        await session.commit()


def _exposure(child: str, connection_id: str, *, hash_value: str):
    from echo_v2.domain.guard_exposure import ExposureAssessment

    return ExposureAssessment(
        significant_exposure=False,
        category=None,
        summary="No significant event.",
        evidence_message_ids=(),
        reason="Ordinary conversation.",
        input_message_ids=("m1", "m2"),
        input_content_hash=hash_value,
        child_user_id=child,
        connection_id=connection_id,
        chat_id="group@g.us",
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


def _retryable(child: str, connection_id: str, *, hash_value: str) -> SafetyAssessment:
    from dataclasses import replace as dc_replace

    return dc_replace(
        assessment(child, connection_id, parent_should_know=None, created_at=NOW),
        input_message_ids=("m1", "m2"),
        input_content_hash=hash_value,
        diagnostics={
            "retryable_media_evidence": True,
            "next_media_retry_at": NOW + timedelta(minutes=5),
        },
    )


def _job(guard_type: str, *, context_hash: str) -> GuardJudgeJobPayload:
    return GuardJudgeJobPayload(
        guard_type=guard_type,
        serialized_input='{"messages":[{"id":"m1","text":"x"}]}',
        analyzer_output={},
        analyzer_model="model",
        analyzer_prompt_version="prompt",
        analyzer_version="analyzer",
        analyzer_policy="policy",
        context_hash=context_hash,
        judge_prompt_version="judge-prompt",
        judge_model="judge",
        judge_provider="openai",
    )


async def test_exposure_failure_rolls_back_the_whole_batch(
    session_factory, clean_db, monkeypatch
) -> None:
    """An exposure persistence failure inside the atomic batch commit rolls
    back the Security assessment, both judge jobs and the checkpoint — the
    batch stays pending and the retry starts clean (pre-fix: the Security
    row and its judge job were orphaned and the retry duplicated them)."""
    import echo_v2.persistence.postgres_guard_simple as module

    child = await insert_user(session_factory, "+972546610701")
    connection_id = await connection(session_factory, child)
    messages = PostgresMessageRepository(session_factory)
    message_ids = []
    for index in range(2):
        item = Message(
            id=str(uuid.uuid4()),
            user_id=child,
            connection_id=connection_id,
            chat_id="group@g.us",
            provider_message_id=f"p-{index}",
            direction=MessageDirection.INBOUND,
            sender_id="peer",
            timestamp=NOW - timedelta(minutes=2 - index),
            message_type="text",
            text=f"m{index}",
        )
        await messages.save(item)
        message_ids.append(item.id)
    await _seed_group_state(session_factory, child, connection_id)
    repo = PostgresGuardSimpleAssessmentRepository(session_factory)

    async def failing_exposure_insert(*args, **kwargs):
        raise RuntimeError("exposure insert failed")

    monkeypatch.setattr(module, "insert_exposure_in_session", failing_exposure_insert)

    with pytest.raises(RuntimeError, match="exposure insert failed"):
        await repo.commit_batch_outcome(
            child_user_id=child,
            chat_id="group@g.us",
            target_version=1,
            assessment=assessment(
                child, connection_id, parent_should_know=True, created_at=NOW
            ),
            processed_message_ids=message_ids,
            analyzed_at=NOW,
            judge_job=_job("security", context_hash="hash-1"),
            exposure_assessment=_exposure(child, connection_id, hash_value="hash-1"),
            exposure_judge_job=_job("exposure", context_hash="hash-1"),
        )

    # Full rollback: no assessments, no judge jobs, nothing marked.
    assert await repo.list_for_chat(child_user_id=child, chat_id="group@g.us") == []
    assert (
        await PostgresGuardJudgeEvaluationRepository(session_factory).claim_due() == []
    )
    assert await messages.count_pending_for_guard(
        user_id=child, chat_id="group@g.us"
    ) == len(message_ids)


async def test_unchanged_media_deferral_retry_adds_no_rows_or_judge_jobs(
    session_factory, clean_db
) -> None:
    """An unchanged media-deferral retry (same window ids and content hash)
    persists no new assessment rows and no new judge jobs."""
    from echo_v2.persistence.postgres_guard_exposure import (
        PostgresGuardExposureAssessmentRepository,
    )

    child = await insert_user(session_factory, "+972546610702")
    connection_id = await connection(session_factory, child)
    await _seed_group_state(session_factory, child, connection_id)
    repo = PostgresGuardSimpleAssessmentRepository(session_factory)
    exposure_repo = PostgresGuardExposureAssessmentRepository(session_factory)

    async def commit(hash_value: str):
        return await repo.commit_batch_outcome(
            child_user_id=child,
            chat_id="group@g.us",
            target_version=1,
            assessment=_retryable(child, connection_id, hash_value=hash_value),
            processed_message_ids=[],
            analyzed_at=NOW,
            judge_job=_job("security", context_hash=hash_value),
            exposure_assessment=_exposure(child, connection_id, hash_value=hash_value),
            exposure_judge_job=_job("exposure", context_hash=hash_value),
        )

    first = await commit("hash-A")
    second = await commit("hash-A")

    assert first.status == "deferred"
    assert second.status == "deferred"
    assert second.security_assessment_id == first.security_assessment_id
    assert second.exposure_assessment_id == first.exposure_assessment_id
    assert len(await repo.list_for_chat(child_user_id=child, chat_id="group@g.us")) == 1
    assert len(await exposure_repo.list_for_children(child_user_ids=[child])) == 1
    jobs = await PostgresGuardJudgeEvaluationRepository(session_factory).claim_due()
    assert {job.guard_type for job in jobs} == {"security", "exposure"}
    assert len(jobs) == 2


async def test_changed_media_deferral_retry_gets_new_rows_and_judgments(
    session_factory, clean_db
) -> None:
    """A materially changed retry (enrichment completed — different content
    hash) gets new immutable rows and fresh judge jobs; the earlier rows and
    their evaluation records stay untouched."""
    from echo_v2.persistence.postgres_guard_exposure import (
        PostgresGuardExposureAssessmentRepository,
    )

    child = await insert_user(session_factory, "+972546610703")
    connection_id = await connection(session_factory, child)
    await _seed_group_state(session_factory, child, connection_id)
    repo = PostgresGuardSimpleAssessmentRepository(session_factory)
    exposure_repo = PostgresGuardExposureAssessmentRepository(session_factory)

    async def commit(hash_value: str):
        return await repo.commit_batch_outcome(
            child_user_id=child,
            chat_id="group@g.us",
            target_version=1,
            assessment=_retryable(child, connection_id, hash_value=hash_value),
            processed_message_ids=[],
            analyzed_at=NOW,
            judge_job=_job("security", context_hash=hash_value),
            exposure_assessment=_exposure(child, connection_id, hash_value=hash_value),
            exposure_judge_job=_job("exposure", context_hash=hash_value),
        )

    first = await commit("hash-A")
    changed = await commit("hash-B")

    assert first.status == "deferred" and changed.status == "deferred"
    assert changed.security_assessment_id != first.security_assessment_id
    assert changed.exposure_assessment_id != first.exposure_assessment_id
    # The old rows remain untouched alongside the new ones.
    assert len(await repo.list_for_chat(child_user_id=child, chat_id="group@g.us")) == 2
    assert len(await exposure_repo.list_for_children(child_user_ids=[child])) == 2
    jobs = await PostgresGuardJudgeEvaluationRepository(session_factory).claim_due()
    assert len(jobs) == 4


async def test_unchanged_deferred_input_discards_new_analyzer_output(
    session_factory, clean_db
) -> None:
    """Identical deferred input (same window ids and content hash — the
    enrichment state is unchanged, so the media is still incomplete) carries
    no new information: a retry's differing analyzer output (LLM
    nondeterminism on the same incomplete evidence) is discarded and the
    first attempt's row is kept. The authoritative result arrives when the
    media resolves — enrichment state is part of the content hash, so the
    resolved attempt hashes differently and gets a new row plus a fresh
    judgment (previous test)."""
    from dataclasses import replace as dc_replace

    child = await insert_user(session_factory, "+972546610704")
    connection_id = await connection(session_factory, child)
    await _seed_group_state(session_factory, child, connection_id)
    repo = PostgresGuardSimpleAssessmentRepository(session_factory)

    first_attempt = dc_replace(
        _retryable(child, connection_id, hash_value="hash-A"),
        child_role=ChildRole.TARGET,
        summary="first attempt output",
    )
    # Same input, different analyzer output.
    second_attempt = dc_replace(
        first_attempt,
        child_role=ChildRole.BYSTANDER,
        summary="second attempt output",
    )

    first = await repo.commit_batch_outcome(
        child_user_id=child,
        chat_id="group@g.us",
        target_version=1,
        assessment=first_attempt,
        processed_message_ids=[],
        analyzed_at=NOW,
        judge_job=_job("security", context_hash="hash-A"),
    )
    second = await repo.commit_batch_outcome(
        child_user_id=child,
        chat_id="group@g.us",
        target_version=1,
        assessment=second_attempt,
        processed_message_ids=[],
        analyzed_at=NOW,
        judge_job=_job("security", context_hash="hash-A"),
    )

    assert first.status == "deferred" and second.status == "deferred"
    assert second.security_assessment_id == first.security_assessment_id
    # Exactly one row; it keeps the FIRST attempt's output.
    assert len(await repo.list_for_chat(child_user_id=child, chat_id="group@g.us")) == 1
    stored = await repo.get(first.security_assessment_id or "")
    assert stored is not None
    assert stored.child_role is ChildRole.TARGET
    assert stored.summary == "first attempt output"
    # And exactly one judge job — the second attempt enqueues nothing.
    jobs = await PostgresGuardJudgeEvaluationRepository(session_factory).claim_due()
    assert [job.guard_type for job in jobs] == ["security"]


async def test_assessments_are_isolated_and_resolution_is_separate(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610690")
    connection_id = await connection(session_factory, child)
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)

    result_id = await repository.save(
        assessment(child, connection_id, parent_should_know=True, created_at=NOW)
    )
    assert result_id
    await repository.save(
        assessment(
            child,
            connection_id,
            parent_should_know=None,
            created_at=NOW.replace(hour=10, minute=30),
        )
    )
    await repository.save(
        assessment(
            child,
            connection_id,
            parent_should_know=False,
            created_at=NOW.replace(hour=11),
        )
    )
    await repository.save(
        assessment(
            child,
            connection_id,
            parent_should_know=True,
            created_at=NOW.replace(hour=12),
            chat_id="other@g.us",
            chat_name="Other group",
        )
    )

    assert await repository.resolve(
        assessment_id=result_id, resolved_by="guardian", resolved_at=NOW
    )
    listed = await repository.list_for_chat(child_user_id=child, chat_id="group@g.us")
    assert len(listed) == 3
    assert listed[0].resolved_at == NOW
    assert listed[0].summary == "summary"
    filtered = await repository.list_for_children(
        child_user_ids=[child], chat_name="class", limit=10
    )
    assert len(filtered) == 3
    counts = await repository.count_for_children(
        child_user_ids=[child], chat_name="class"
    )
    assert counts == {"analyzed": 3, "yes": 1, "no": 1, "unknown": 1}
    uncertain = await repository.list_for_children(
        child_user_ids=[child], chat_name="class", decision="uncertain", limit=10
    )
    assert len(uncertain) == 1
    assert uncertain[0].parent_should_know is None


async def test_postgres_message_window_reports_bounds_connections_and_unknown_senders(
    session_factory, clean_db
) -> None:
    child = await insert_user(session_factory, "+972546610691")
    connection_id = await connection(session_factory, child)
    repository = PostgresMessageRepository(session_factory)
    await repository.save(
        Message(
            id=str(uuid.uuid4()),
            user_id=child,
            connection_id=connection_id,
            chat_id="chat@c.us",
            provider_message_id="window-1",
            direction=MessageDirection.INBOUND,
            sender_id=None,
            timestamp=NOW,
            text="unknown sender",
        )
    )

    window = await repository.list_for_chat_window(
        user_id=child,
        chat_id="chat@c.us",
        since=NOW.replace(hour=0),
        until=NOW + timedelta(microseconds=1),
        limit=100,
    )

    assert len(window.messages) == 1
    assert window.connection_ids == (connection_id,)
    assert window.unknown_sender_count == 1


def test_guard_diagnostics_are_json_safe() -> None:
    value = _json_safe_diagnostics(
        {
            "retry_at": NOW,
            "items": (NOW, {"nested": NOW}),
        }
    )
    assert value == {
        "retry_at": NOW.isoformat(),
        "items": [NOW.isoformat(), {"nested": NOW.isoformat()}],
    }


async def test_security_category_round_trip_and_check_constraint(
    session_factory, clean_db
) -> None:
    """The nullable category persists on positive assessments; false stays null;
    the check constraint rejects values outside the enum."""
    from dataclasses import replace as _replace

    from sqlalchemy import text

    child = await insert_user(session_factory, "+972546610695")
    connection_id = await connection(session_factory, child)
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)

    positive_id = await repository.save(
        assessment(
            child,
            connection_id,
            parent_should_know=True,
            created_at=NOW,
            category="coercion",
        )
    )
    negative_id = await repository.save(
        assessment(
            child,
            connection_id,
            parent_should_know=False,
            created_at=NOW.replace(hour=11),
        )
    )

    positive = await repository.get(positive_id)
    assert positive is not None
    assert positive.category is not None and positive.category.value == "coercion"
    negative = await repository.get(negative_id)
    assert negative is not None and negative.category is None

    # The batch-commit path persists the category too.
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, "
                "connection_id, pending_since, next_analysis_at, is_group) "
                "VALUES (:child, 'group@g.us', 1, :at, :connection, :at, :at, true)"
            ),
            {"child": child, "connection": connection_id, "at": NOW},
        )
        await session.commit()
    outcome = await repository.commit_batch_outcome(
        child_user_id=child,
        chat_id="group@g.us",
        target_version=1,
        assessment=_replace(
            assessment(child, connection_id, parent_should_know=True, created_at=NOW),
            category=SecurityCategory.BULLYING,
        ),
        processed_message_ids=[],
        analyzed_at=NOW,
    )
    committed = await repository.get(outcome.security_assessment_id or "")
    assert committed is not None
    assert committed.category is not None and committed.category.value == "bullying"

    # The check constraint admits only the reviewed Security categories
    # (the domain enum prevents this in code; the DB is the backstop).
    from echo_v2.persistence.orm import GuardSimpleAssessmentRow

    async with session_factory() as session:
        session.add(
            GuardSimpleAssessmentRow(
                child_user_id=child,
                connection_id=connection_id,
                chat_id="group@g.us",
                chat_type="group",
                chat_name="Class group",
                timezone="Asia/Jerusalem",
                window_start=NOW.replace(hour=0),
                window_end=NOW,
                parent_should_know=True,
                child_role="target",
                category="sexual_content",
                summary="summary",
                reason="reason",
                evidence_message_ids=["message-1"],
                input_message_ids=["message-1"],
                model="test",
                prompt_version="baseline-b-test",
                analyzer_version="baseline-b-test",
            )
        )
        with pytest.raises(Exception, match="guard_simple_assessments_category_check"):
            await session.commit()


# --- migration 0081 lifecycle -------------------------------------------------


async def test_analyzer_category_columns_migration_downgrade_and_upgrade(
    session_factory, engine, clean_db
) -> None:
    """Downgrade to 0080 drops the category columns; re-upgrade restores them
    with their check constraints, and pre-existing rows stay valid (null)."""
    import os

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    from echo_v2.persistence.db import alembic_config_path

    child = await insert_user(session_factory, "+972546610696")
    connection_id = await connection(session_factory, child)
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)
    saved_id = await repository.save(
        assessment(
            child,
            connection_id,
            parent_should_know=True,
            created_at=NOW,
            category="violence",
        )
    )

    cfg = Config(str(alembic_config_path()))
    cfg.set_main_option(
        "sqlalchemy.url", engine.url.render_as_string(hide_password=False)
    )
    saved_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = ""
    try:
        command.downgrade(cfg, "0080_guard_newsletter")

        async with engine.connect() as conn:
            simple_columns = await conn.run_sync(
                lambda sync: [
                    c["name"]
                    for c in inspect(sync).get_columns("guard_simple_assessments")
                ]
            )
            newsletter_columns = await conn.run_sync(
                lambda sync: [
                    c["name"]
                    for c in inspect(sync).get_columns("guard_newsletter_assessments")
                ]
            )
            incident_columns = await conn.run_sync(
                lambda sync: [
                    c["name"] for c in inspect(sync).get_columns("alerted_incidents")
                ]
            )
        assert "category" not in simple_columns
        assert "category" not in newsletter_columns
        assert "category" not in incident_columns

        command.upgrade(cfg, "head")

        async with engine.connect() as conn:
            simple_columns = await conn.run_sync(
                lambda sync: [
                    c["name"]
                    for c in inspect(sync).get_columns("guard_simple_assessments")
                ]
            )
            constraints = await conn.run_sync(
                lambda sync: {
                    c["name"]
                    for c in inspect(sync).get_check_constraints(
                        "guard_simple_assessments"
                    )
                }
            )
        assert "category" in simple_columns
        assert "guard_simple_assessments_category_check" in constraints

        # The row written before the downgrade survives and stays queryable.
        reloaded = await repository.get(saved_id)
        assert reloaded is not None
    finally:
        command.upgrade(cfg, "head")
        if saved_url is not None:
            os.environ["DATABASE_URL"] = saved_url
        else:
            os.environ.pop("DATABASE_URL", None)


async def _seed_pending_messages(session_factory, child: str, count: int) -> list[str]:
    from sqlalchemy import text

    ids: list[str] = []
    async with session_factory() as session:
        for i in range(count):
            message_id = str(uuid.uuid4())
            ids.append(message_id)
            await session.execute(
                text(
                    "INSERT INTO messages "
                    "(id, user_id, connection_id, chat_id, provider_message_id, "
                    "direction, timestamp, message_type, text) "
                    "VALUES (:id, :uid, "
                    "(SELECT connection_id FROM guard_chat_state "
                    " WHERE child_user_id = :uid AND chat_id = 'group@g.us'), "
                    "'group@g.us', :pid, 'inbound', :at, 'other', NULL)"
                ),
                {"id": message_id, "uid": child, "pid": f"p-{message_id}", "at": NOW},
            )
        await session.commit()
    return ids


async def test_commit_skipped_no_analyzable_content_marks_without_assessments(
    session_factory, clean_db
) -> None:
    """The contentless-skip commit: the messages are marked processed
    through the validated checkpoint, the schedule drains, and NO
    assessment rows are persisted (never a successful AI assessment,
    never a no_alert decision)."""
    child = await insert_user(session_factory, "+972546610699")
    connection_id = await connection(session_factory, child)
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, "
                "connection_id, pending_since, next_analysis_at, is_group) "
                "VALUES (:child, 'group@g.us', 1, :at, :connection, :at, :at, true)"
            ),
            {"child": child, "connection": connection_id, "at": NOW},
        )
        await session.commit()
    ids = await _seed_pending_messages(session_factory, child, 2)
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)

    outcome = await repository.commit_skipped_no_analyzable_content(
        child_user_id=child,
        chat_id="group@g.us",
        processed_message_ids=ids,
        analyzed_at=NOW,
    )

    assert outcome.status == "skipped_no_analyzable_content"
    assert outcome.security_assessment_id is None
    assert outcome.exposure_assessment_id is None
    assert outcome.checkpoint_status == "drained"
    assert outcome.remaining_pending == 0

    async with session_factory() as session:
        marked = await session.execute(
            text(
                "SELECT count(*) FROM messages WHERE id = ANY(:ids) "
                "AND guard_processed_at IS NOT NULL"
            ),
            {"ids": ids},
        )
        assert marked.scalar_one() == 2
        assessments = await session.execute(
            text(
                "SELECT count(*) FROM guard_simple_assessments "
                "WHERE child_user_id = :child"
            ),
            {"child": child},
        )
        assert assessments.scalar_one() == 0
        state = await session.execute(
            text(
                "SELECT next_analysis_at FROM guard_chat_state "
                "WHERE child_user_id = :child AND chat_id = 'group@g.us'"
            ),
            {"child": child},
        )
        assert state.scalar_one() is None


async def test_skip_preserves_previous_positive_decision(
    session_factory, clean_db
) -> None:
    """A contentless skip never resets the last semantic decision: after
    a committed positive assessment (last_parent_should_know=true),
    handling a contentless batch preserves the value on the chat
    state — the Ops Center keeps seeing the chat's last decision."""
    child = await insert_user(session_factory, "+972546610697")
    connection_id = await connection(session_factory, child)
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, "
                "connection_id, pending_since, next_analysis_at, is_group, "
                "last_parent_should_know) "
                "VALUES (:child, 'group@g.us', 1, :at, :connection, :at, :at, "
                "true, true)"
            ),
            {"child": child, "connection": connection_id, "at": NOW},
        )
        await session.commit()
    ids = await _seed_pending_messages(session_factory, child, 1)
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)

    outcome = await repository.commit_skipped_no_analyzable_content(
        child_user_id=child,
        chat_id="group@g.us",
        processed_message_ids=ids,
        analyzed_at=NOW,
    )

    assert outcome.status == "skipped_no_analyzable_content"
    async with session_factory() as session:
        preserved = await session.execute(
            text(
                "SELECT last_parent_should_know FROM guard_chat_state "
                "WHERE child_user_id = :child AND chat_id = 'group@g.us'"
            ),
            {"child": child},
        )
        # PRESERVED — not reset to null by the contentless skip.
        assert preserved.scalar_one() is True


async def test_commit_skipped_no_analyzable_content_integrity_error(
    session_factory, clean_db
) -> None:
    """A marking mismatch (an id that is not a pending message) rolls
    the whole transaction back — the checkpoint never advances after an
    incomplete handling."""
    child = await insert_user(session_factory, "+972546610698")
    connection_id = await connection(session_factory, child)
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_chat_state "
                "(child_user_id, chat_id, activity_version, last_message_at, "
                "connection_id, pending_since, next_analysis_at, is_group) "
                "VALUES (:child, 'group@g.us', 1, :at, :connection, :at, :at, true)"
            ),
            {"child": child, "connection": connection_id, "at": NOW},
        )
        await session.commit()
    real = await _seed_pending_messages(session_factory, child, 1)
    repository = PostgresGuardSimpleAssessmentRepository(session_factory)

    from echo_v2.persistence.guard_simple_repositories import (
        GuardProcessingIntegrityError,
    )

    with pytest.raises(GuardProcessingIntegrityError):
        await repository.commit_skipped_no_analyzable_content(
            child_user_id=child,
            chat_id="group@g.us",
            processed_message_ids=[real[0], str(uuid.uuid4())],
            analyzed_at=NOW,
        )
    async with session_factory() as session:
        unmarked = await session.execute(
            text(
                "SELECT count(*) FROM messages WHERE id = :id "
                "AND guard_processed_at IS NULL"
            ),
            {"id": real[0]},
        )
        assert unmarked.scalar_one() == 1
