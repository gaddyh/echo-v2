"""Postgres integration tests for Guard parent feedback persistence.

Covers the production-critical guarantees: event idempotency on the inbound
message ID, latest-answer effective rating under concurrent and out-of-order
callbacks, exactly-one thank-you scheduling marker, transactional atomicity
with the thank-you scheduled action (via the UnitOfWork), retention cleanup,
and account-deletion cascades.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import text

from echo_v2.domain.guard_parent_feedback import GuardFeedbackRating
from echo_v2.domain.scheduling import (
    ScheduledAction,
    ScheduledActionStatus,
    ScheduledActionType,
)
from echo_v2.persistence.postgres_guard_parent_feedback import (
    PostgresGuardParentFeedbackRepository,
)
from echo_v2.persistence.postgres_scheduled_actions import (
    PostgresScheduledActionRepository,
)

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


def _ids(seed: str) -> tuple[str, str, str]:
    """(notification_action_id, guardian_user_id, child_user_id) UUIDs."""
    return (
        str(uuid.uuid5(uuid.NAMESPACE_DNS, f"action-{seed}")),
        str(uuid.uuid5(uuid.NAMESPACE_DNS, f"guardian-{seed}")),
        str(uuid.uuid5(uuid.NAMESPACE_DNS, f"child-{seed}")),
    )


async def _seed_pair(session_factory, seed: str) -> tuple[str, str, str]:
    """Insert guardian + child users with deterministic UUIDs."""
    action_id, guardian, child = _ids(seed)
    async with session_factory() as session:
        for user_id in (guardian, child):
            await session.execute(
                text(
                    "INSERT INTO users (id, phone_number) "
                    "VALUES (CAST(:id AS uuid), :phone) ON CONFLICT DO NOTHING"
                ).bindparams(
                    id=user_id,
                    phone=f"+9725{abs(hash((seed, user_id))) % 1000000000:09d}",
                )
            )
        await session.commit()
    return action_id, guardian, child


def _thank_you_action(guardian: str, notification_action_id: str) -> ScheduledAction:
    from echo_v2.services.guard_feedback_ids import scheduled_action_id

    request_id = f"guard-parent-feedback-thankyou:{notification_action_id}:{guardian}"
    return ScheduledAction(
        id=scheduled_action_id(guardian, request_id),
        user_id=guardian,
        type=ScheduledActionType.SEND_BOT_MESSAGE,
        execute_at_utc=NOW,
        timezone="UTC",
        status=ScheduledActionStatus.PENDING,
        payload={
            "kind": "guard_parent_feedback_thank_you",
            "chat_id": "+972500000001",
            "guardian_user_id": guardian,
            "notification_action_id": notification_action_id,
            "message": "תודה על המשוב! 💜",
            "idempotency_key": f"guard-parent-feedback-thankyou:{request_id}",
            "expires_at": (NOW + timedelta(hours=24)).isoformat(),
        },
    )


async def _process_one(
    uow_factory: Any,
    *,
    action_id: str,
    guardian: str,
    child: str,
    message_id: str,
    rating: GuardFeedbackRating,
) -> None:
    """The handler's UoW flow: record, create thank-you once, mark scheduled."""
    async with uow_factory() as uow:
        effective = await uow.guard_parent_feedback.record_response(
            notification_action_id=action_id,
            guardian_user_id=guardian,
            child_user_id=child,
            guard_type="security",
            assessment_id=None,
            rating=rating,
            inbound_message_id=message_id,
            provider_timestamp=NOW,
        )
        if not effective.thank_you_scheduled:
            await uow.scheduled_actions.create_once(
                _thank_you_action(guardian, action_id)
            )
            await uow.guard_parent_feedback.mark_thank_you_scheduled(
                notification_action_id=action_id, guardian_user_id=guardian
            )


async def test_record_response_creates_effective_and_event(
    session_factory, clean_db
) -> None:
    repo = PostgresGuardParentFeedbackRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "basic")
    effective = await repo.record_response(
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="security",
        assessment_id=None,
        rating=GuardFeedbackRating.HELPFUL,
        inbound_message_id="wamid.1",
        provider_timestamp=NOW,
    )
    assert effective.rating is GuardFeedbackRating.HELPFUL
    assert effective.thank_you_scheduled is False
    events = await repo.list_events(action_id)
    assert len(events) == 1
    assert events[0].inbound_message_id == "wamid.1"


async def test_duplicate_inbound_message_id_inserts_single_event(
    session_factory, clean_db
) -> None:
    repo = PostgresGuardParentFeedbackRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "dup")
    for _ in range(3):
        await repo.record_response(
            notification_action_id=action_id,
            guardian_user_id=guardian,
            child_user_id=child,
            guard_type="security",
            assessment_id=None,
            rating=GuardFeedbackRating.NOT_HELPFUL,
            inbound_message_id="wamid.SAME",
            provider_timestamp=NOW,
        )
    assert len(await repo.list_events(action_id)) == 1


async def test_out_of_order_and_equal_timestamps_latest_wins(
    session_factory, clean_db
) -> None:
    repo = PostgresGuardParentFeedbackRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "order")
    later = NOW + timedelta(minutes=5)
    # Later answer processed first.
    await repo.record_response(
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="exposure",
        assessment_id=None,
        rating=GuardFeedbackRating.NOT_HELPFUL,
        inbound_message_id="wamid.LATER",
        provider_timestamp=later,
    )
    # Earlier retried answer processed after — must not overwrite.
    await repo.record_response(
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="exposure",
        assessment_id=None,
        rating=GuardFeedbackRating.HELPFUL,
        inbound_message_id="wamid.EARLIER",
        provider_timestamp=NOW,
    )
    effective = await repo.get(
        notification_action_id=action_id, guardian_user_id=guardian
    )
    assert effective is not None
    assert effective.rating is GuardFeedbackRating.NOT_HELPFUL
    assert effective.inbound_message_id == "wamid.LATER"
    # Equal timestamps: greater message ID wins.
    await repo.record_response(
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="exposure",
        assessment_id=None,
        rating=GuardFeedbackRating.HELPFUL,
        inbound_message_id="wamid.ZZZ",
        provider_timestamp=later,
    )
    effective = await repo.get(
        notification_action_id=action_id, guardian_user_id=guardian
    )
    assert effective is not None
    assert effective.inbound_message_id == "wamid.ZZZ"
    assert effective.rating is GuardFeedbackRating.HELPFUL


async def test_concurrent_callbacks_single_effective_row_and_one_thank_you(
    session_factory, clean_db, unit_of_work_factory
) -> None:
    """Concurrent duplicate and changed answers converge to one effective
    row and one thank-you action — the FOR UPDATE row lock serializes."""
    repo = PostgresGuardParentFeedbackRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "concurrent")
    await asyncio.gather(
        _process_one(
            unit_of_work_factory,
            action_id=action_id,
            guardian=guardian,
            child=child,
            message_id="wamid.C1",
            rating=GuardFeedbackRating.HELPFUL,
        ),
        _process_one(
            unit_of_work_factory,
            action_id=action_id,
            guardian=guardian,
            child=child,
            message_id="wamid.C1",  # duplicate message ID
            rating=GuardFeedbackRating.HELPFUL,
        ),
        _process_one(
            unit_of_work_factory,
            action_id=action_id,
            guardian=guardian,
            child=child,
            message_id="wamid.C2",
            rating=GuardFeedbackRating.NOT_HELPFUL,
        ),
    )
    effective = await repo.get(
        notification_action_id=action_id, guardian_user_id=guardian
    )
    assert effective is not None
    assert effective.thank_you_scheduled is True
    events = await repo.list_events(action_id)
    assert len(events) == 2
    async with session_factory() as session:
        count = await session.execute(
            text(
                "SELECT count(*) FROM scheduled_actions "
                "WHERE payload->>'kind' = 'guard_parent_feedback_thank_you'"
            )
        )
        assert count.scalar() == 1


async def test_uow_rollback_leaves_neither_feedback_nor_thank_you(
    session_factory, clean_db, unit_of_work_factory
) -> None:
    """A crash between the feedback write and the thank-you creation rolls
    back both — no committed feedback without a queued thank-you."""
    repo = PostgresGuardParentFeedbackRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "atomic")
    uow = await unit_of_work_factory().__aenter__()
    try:
        await uow.guard_parent_feedback.record_response(
            notification_action_id=action_id,
            guardian_user_id=guardian,
            child_user_id=child,
            guard_type="security",
            assessment_id=None,
            rating=GuardFeedbackRating.HELPFUL,
            inbound_message_id="wamid.ATOMIC",
            provider_timestamp=NOW,
        )
        raise RuntimeError("crash before thank-you creation")
    except RuntimeError:
        await uow.__aexit__(RuntimeError, RuntimeError(), None)
    assert (
        await repo.get(notification_action_id=action_id, guardian_user_id=guardian)
        is None
    )
    assert await repo.list_events(action_id) == []


async def test_retention_cleanup_purges_events_and_effective_rows(
    session_factory, clean_db
) -> None:
    repo = PostgresGuardParentFeedbackRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "retention")
    await repo.record_response(
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="security",
        assessment_id=None,
        rating=GuardFeedbackRating.HELPFUL,
        inbound_message_id="wamid.OLD",
        provider_timestamp=NOW - timedelta(days=30),
    )
    deleted = await repo.delete_expired(cutoff=NOW + timedelta(days=1), limit=100)
    assert deleted >= 2  # one event + one effective row
    assert (
        await repo.get(notification_action_id=action_id, guardian_user_id=guardian)
        is None
    )
    assert await repo.list_events(action_id) == []
    # Bounded cleanup respects the limit.
    for i in range(5):
        await repo.record_response(
            notification_action_id=action_id,
            guardian_user_id=guardian,
            child_user_id=child,
            guard_type="security",
            assessment_id=None,
            rating=GuardFeedbackRating.HELPFUL,
            inbound_message_id=f"wamid.OLD{i}",
            provider_timestamp=NOW,
        )
    assert await repo.delete_expired(cutoff=NOW + timedelta(days=1), limit=2) == 2


async def test_account_deletion_cascades(session_factory, clean_db) -> None:
    """Guardian user deletion removes feedback rows (FK cascade)."""
    repo = PostgresGuardParentFeedbackRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "cascade")
    await repo.record_response(
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="security",
        assessment_id=None,
        rating=GuardFeedbackRating.HELPFUL,
        inbound_message_id="wamid.CASC",
        provider_timestamp=NOW,
    )
    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM users WHERE id = CAST(:id AS uuid)").bindparams(
                id=guardian
            )
        )
        await session.commit()
    assert (
        await repo.get(notification_action_id=action_id, guardian_user_id=guardian)
        is None
    )
    assert await repo.list_events(action_id) == []


async def test_no_fk_blocks_scheduled_action_cleanup(session_factory, clean_db) -> None:
    """Feedback has no FK to scheduled_actions — deleting the notification
    action row is never blocked by feedback records."""
    repo = PostgresGuardParentFeedbackRepository(session_factory)
    actions = PostgresScheduledActionRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "nofk")
    await actions.save(
        ScheduledAction(
            id=action_id,
            user_id=guardian,
            type=ScheduledActionType.SEND_BOT_MESSAGE,
            execute_at_utc=NOW,
            timezone="UTC",
            status=ScheduledActionStatus.SUCCEEDED,
            payload={
                "kind": "guard_parent_attention",
                "chat_id": "+972500000001",
                "guard_feedback_enabled": True,
                "selected_template": "guard_security_alert_he_v2",
            },
            executed_at=NOW,
        )
    )
    await repo.record_response(
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="security",
        assessment_id=None,
        rating=GuardFeedbackRating.HELPFUL,
        inbound_message_id="wamid.NOFK",
        provider_timestamp=NOW,
    )
    async with session_factory() as session:
        await session.execute(
            text(
                "DELETE FROM scheduled_actions WHERE id = CAST(:id AS uuid)"
            ).bindparams(id=action_id)
        )
        await session.commit()
    # Feedback metadata survives — its lifecycle is owned by retention.
    assert (
        await repo.get(notification_action_id=action_id, guardian_user_id=guardian)
        is not None
    )
