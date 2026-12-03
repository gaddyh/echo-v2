"""Postgres tests for Guard alert state and atomic creation."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from echo_v2.domain.guard_alert import (
    GuardAlert,
    GuardAlertEvaluation,
    GuardAlertEvaluationOutcome,
    GuardAlertKind,
    GuardAlertStatus,
    GuardThresholdStateStatus,
)
from echo_v2.domain.scheduling import (
    ScheduledAction,
    ScheduledActionStatus,
    ScheduledActionType,
)
from echo_v2.persistence.guard_alert_repositories import PostgresGuardAlertRepository
from echo_v2.persistence.postgres_scheduled_actions import (
    PostgresScheduledActionRepository,
)
from echo_v2.persistence.unit_of_work import PostgresUnitOfWork
from tests.persistence.conftest import insert_user

pytestmark = pytest.mark.asyncio


async def test_guard_alert_and_action_commit_atomically(
    session_factory, clean_db
) -> None:
    guardian = await insert_user(session_factory, "+972546610661")
    child = await insert_user(session_factory, "+972546610662")
    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        connection_id = str(
            (
                await session.execute(
                    text(
                        "INSERT INTO whatsapp_connections "
                        "(user_id, provider, provider_connection_id, credentials, "
                        "webhook_token_hash, connection_status) "
                        "VALUES (:uid, 'baileys', :pid, :creds, :hash, 'connected') RETURNING id"
                    ),
                    {
                        "uid": child,
                        "pid": str(uuid.uuid4()),
                        "creds": b"x",
                        "hash": b"x",
                    },
                )
            ).scalar_one()
        )
        result_id = str(
            (
                await session.execute(
                    text(
                        "INSERT INTO guard_analysis_results "
                        "(child_user_id, connection_id, chat_id, target_version, signals, "
                        "categories, confidence, reason, evidence_message_ids, decision, "
                        "model, prompt_version, analyzer_version, taxonomy_version) "
                        "VALUES (:child, :connection, :chat, 1, :signals, :categories, "
                        "0.9, 'reason', :evidence, 'concerning', 'test', 'p', 'a', 'v1') "
                        "RETURNING id"
                    ),
                    {
                        "child": child,
                        "connection": connection_id,
                        "chat": "chat@c.us",
                        "signals": '["location_request"]',
                        "categories": '["suspicious_contact"]',
                        "evidence": '["m1"]',
                    },
                )
            ).scalar_one()
        )
        await session.commit()

    action = ScheduledAction(
        id=str(uuid.uuid4()),
        user_id=guardian,
        type=ScheduledActionType.SEND_BOT_MESSAGE,
        execute_at_utc=now,
        timezone="UTC",
        status=ScheduledActionStatus.PENDING,
        payload={"kind": "guard_alert", "chat_id": "+972546610661"},
    )
    alert = GuardAlert(
        id=str(uuid.uuid4()),
        analysis_result_id=result_id,
        guardian_user_id=guardian,
        child_user_id=child,
        chat_id="chat@c.us",
        kind=GuardAlertKind.NOTIFY,
        categories=("suspicious_contact",),
        summary="A potentially concerning pattern was detected.",
        policy_reason="threshold",
        policy_version="test",
        status=GuardAlertStatus.SCHEDULED,
        scheduled_action_id=action.id,
        logical_event_key="guard:test:event-1",
        threshold_family="suspicious_contact_location_or_meeting",
        episode_start_version=1,
        detected_at=now,
        expires_at=now + timedelta(hours=1),
        created_at=now,
        metadata={"session_id": "session-guardian", "review_token": "raw-token"},
    )

    async with PostgresUnitOfWork(session_factory) as uow:
        state = await uow.guard_alerts.get_threshold_state(
            child_user_id=child,
            chat_id="chat@c.us",
            threshold_family=alert.threshold_family,
        )
        assert state.status.value == "inactive"
        _, created = await uow.scheduled_actions.create_once(action)
        assert created is True
        assert await uow.guard_alerts.save_alert(alert) is True
        loaded = await uow.guard_alerts.get_by_session_id(
            session_id="session-guardian", guardian_user_id=guardian
        )
        assert loaded is not None and loaded.id == alert.id
        assert (
            await uow.guard_alerts.get_by_session_id(
                session_id="session-guardian", guardian_user_id=child
            )
            is None
        )
        assert (
            await uow.guard_alerts.save_evaluation(
                GuardAlertEvaluation(
                    analysis_result_id=result_id,
                    guardian_user_id=guardian,
                    child_user_id=child,
                    chat_id="chat@c.us",
                    target_version=1,
                    policy_version="test",
                    outcome=GuardAlertEvaluationOutcome.SCHEDULED,
                    evaluated_at=now,
                    alert_id=alert.id,
                )
            )
            is True
        )
        assert (
            len(
                await uow.guard_alerts.list_alerts_for_chat(
                    child_user_id=child, chat_id="chat@c.us"
                )
            )
            == 1
        )
        assert (
            len(
                await uow.guard_alerts.list_evaluations_for_chat(
                    child_user_id=child, chat_id="chat@c.us"
                )
            )
            == 1
        )

    async with session_factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT a.id, s.id FROM guard_alerts a "
                    "JOIN scheduled_actions s ON s.id = a.scheduled_action_id "
                    "WHERE a.logical_event_key = 'guard:test:event-1'"
                )
            )
        ).first()
        assert row is not None


# --- Standalone (session-factory) mode ---------------------------------------
#
# The tests above exercise the repository through the UnitOfWork's shared
# session. The tests below construct it directly, so every call owns its
# session: the context manager commits on success and rolls back on error.


async def _seed_alert_context(
    session_factory, guardian: str, child: str, now: datetime
) -> tuple[str, str]:
    """Seed a connection + analysis result; return (connection_id, result_id)."""
    async with session_factory() as session:
        connection_id = str(
            (
                await session.execute(
                    text(
                        "INSERT INTO whatsapp_connections "
                        "(user_id, provider, provider_connection_id, credentials, "
                        "webhook_token_hash, connection_status) "
                        "VALUES (:uid, 'baileys', :pid, :creds, :hash, 'connected') "
                        "RETURNING id"
                    ),
                    {
                        "uid": child,
                        "pid": str(uuid.uuid4()),
                        "creds": b"x",
                        "hash": b"x",
                    },
                )
            ).scalar_one()
        )
        result_id = str(
            (
                await session.execute(
                    text(
                        "INSERT INTO guard_analysis_results "
                        "(child_user_id, connection_id, chat_id, target_version, signals, "
                        "categories, confidence, reason, evidence_message_ids, decision, "
                        "model, prompt_version, analyzer_version, taxonomy_version) "
                        "VALUES (:child, :connection, :chat, 1, :signals, :categories, "
                        "0.9, 'reason', :evidence, 'concerning', 'test', 'p', 'a', 'v1') "
                        "RETURNING id"
                    ),
                    {
                        "child": child,
                        "connection": connection_id,
                        "chat": "chat@c.us",
                        "signals": '["location_request"]',
                        "categories": '["suspicious_contact"]',
                        "evidence": '["m1"]',
                    },
                )
            ).scalar_one()
        )
        await session.commit()
    return connection_id, result_id


async def _seed_scheduled_action(session_factory, guardian: str, now: datetime) -> str:
    action = ScheduledAction(
        id=str(uuid.uuid4()),
        user_id=guardian,
        type=ScheduledActionType.SEND_BOT_MESSAGE,
        execute_at_utc=now,
        timezone="UTC",
        status=ScheduledActionStatus.PENDING,
        payload={"kind": "guard_alert", "chat_id": "chat@c.us"},
    )
    await PostgresScheduledActionRepository(session_factory).create_once(action)
    return action.id


def _make_alert(
    *, result_id: str, guardian: str, child: str, action_id: str, now: datetime
) -> GuardAlert:
    return GuardAlert(
        id=str(uuid.uuid4()),
        analysis_result_id=result_id,
        guardian_user_id=guardian,
        child_user_id=child,
        chat_id="chat@c.us",
        kind=GuardAlertKind.NOTIFY,
        categories=("suspicious_contact",),
        summary="A potentially concerning pattern was detected.",
        policy_reason="threshold",
        policy_version="test",
        status=GuardAlertStatus.SCHEDULED,
        scheduled_action_id=action_id,
        logical_event_key=f"guard:standalone:{uuid.uuid4()}",
        threshold_family="suspicious_contact_location_or_meeting",
        episode_start_version=1,
        detected_at=now,
        expires_at=now + timedelta(hours=1),
        created_at=now,
        metadata={"session_id": "session-standalone"},
    )


async def test_guard_alert_repo_standalone_threshold_states(
    session_factory, clean_db
) -> None:
    """Threshold state lifecycle through the standalone (own-session) repo."""
    child = await insert_user(session_factory, "+972546610861")
    repo = PostgresGuardAlertRepository(session_factory)
    now = datetime.now(timezone.utc)

    state = await repo.get_threshold_state(
        child_user_id=child,
        chat_id="chat@c.us",
        threshold_family="suspicious_contact_location_or_meeting",
    )
    assert state.status is GuardThresholdStateStatus.INACTIVE
    assert state.last_processed_version == 0
    assert state.non_actionable_count == 0
    assert state.episode_start_version is None

    activated = replace(
        state,
        status=GuardThresholdStateStatus.ACTIVE,
        current_kind=GuardAlertKind.NOTIFY,
        episode_start_version=3,
        last_processed_version=3,
        last_supporting_version=2,
        last_supporting_at=now,
        non_actionable_count=1,
        non_actionable_since=now,
        updated_at=now,
    )
    await repo.save_threshold_state(activated)

    # The upsert is committed — visible from a fresh session.
    listed = await repo.list_threshold_states(child_user_id=child, chat_id="chat@c.us")
    assert len(listed) == 1
    saved = listed[0]
    assert saved.status is GuardThresholdStateStatus.ACTIVE
    assert saved.current_kind is GuardAlertKind.NOTIFY
    assert saved.episode_start_version == 3
    assert saved.last_processed_version == 3
    assert saved.last_supporting_version == 2
    assert saved.non_actionable_count == 1

    # A second family gets its own row; other chats list nothing.
    await repo.get_threshold_state(
        child_user_id=child, chat_id="chat@c.us", threshold_family="other_family"
    )
    assert (
        len(await repo.list_threshold_states(child_user_id=child, chat_id="chat@c.us"))
        == 2
    )
    assert (
        await repo.list_threshold_states(child_user_id=child, chat_id="nope@c.us") == []
    )


async def test_guard_alert_repo_standalone_evaluation_and_alert(
    session_factory, clean_db
) -> None:
    """Evaluations, alerts by event key, and status updates (own-session mode)."""
    guardian = await insert_user(session_factory, "+972546610871")
    child = await insert_user(session_factory, "+972546610872")
    now = datetime.now(timezone.utc)
    _, result_id = await _seed_alert_context(session_factory, guardian, child, now)
    action_id = await _seed_scheduled_action(session_factory, guardian, now)
    alert = _make_alert(
        result_id=result_id,
        guardian=guardian,
        child=child,
        action_id=action_id,
        now=now,
    )
    repo = PostgresGuardAlertRepository(session_factory)

    # Alerts dedup on logical_event_key — the replay inserts nothing.
    assert await repo.save_alert(alert) is True
    assert await repo.save_alert(alert) is True  # rowcount is -1 under psycopg3
    assert (await repo.get_by_event_key(alert.logical_event_key)).id == alert.id

    # Evaluations dedup on (analysis_result_id, guardian_user_id).
    assert await repo.get_evaluation(result_id, guardian) is None
    evaluation = GuardAlertEvaluation(
        analysis_result_id=result_id,
        guardian_user_id=guardian,
        child_user_id=child,
        chat_id="chat@c.us",
        target_version=1,
        policy_version="test",
        outcome=GuardAlertEvaluationOutcome.SCHEDULED,
        evaluated_at=now,
        alert_id=alert.id,
    )
    assert await repo.save_evaluation(evaluation) is True
    assert await repo.save_evaluation(evaluation) is True  # rowcount is -1
    loaded = await repo.get_evaluation(result_id, guardian)
    assert loaded is not None
    assert loaded.outcome is GuardAlertEvaluationOutcome.SCHEDULED
    assert loaded.alert_id == alert.id
    assert loaded.evaluated_at.replace(microsecond=0) == now.replace(microsecond=0)
    assert await repo.get_evaluation(result_id, child) is None
    assert (
        len(
            await repo.list_evaluations_for_chat(
                child_user_id=child, chat_id="chat@c.us"
            )
        )
        == 1
    )

    # get_by_event_key finds the saved alert; unknown keys return None.
    found = await repo.get_by_event_key(alert.logical_event_key)
    assert found is not None
    assert found.id == alert.id
    assert await repo.get_by_event_key("guard:standalone:missing") is None

    # update_alert_status persists from the standalone repo's own session.
    await repo.update_alert_status(alert.id, GuardAlertStatus.SUPPRESSED.value)
    after = await repo.get_by_event_key(alert.logical_event_key)
    assert after is not None
    assert after.status is GuardAlertStatus.SUPPRESSED


async def test_guard_alert_repo_standalone_error_rolls_back(
    session_factory, clean_db
) -> None:
    """A failing statement in an owned session rolls back and re-raises."""
    repo = PostgresGuardAlertRepository(session_factory)

    with pytest.raises(SQLAlchemyError):
        await repo.get_threshold_state(
            child_user_id="not-a-uuid",
            chat_id="chat@c.us",
            threshold_family="suspicious_contact_location_or_meeting",
        )

    # Nothing was persisted by the rolled-back transaction.
    async with session_factory() as session:
        count = await session.execute(
            text("SELECT count(*) FROM guard_threshold_state")
        )
        assert int(count.scalar_one()) == 0
