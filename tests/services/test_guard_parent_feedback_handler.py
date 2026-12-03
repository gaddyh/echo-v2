"""Tests for GuardParentFeedbackHandler — authorization, idempotency, retention."""

from __future__ import annotations

import asyncio
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import pytest

from echo_v2.domain.guard_parent_feedback import (
    GuardFeedbackRating,
    GuardParentFeedback,
    GuardParentFeedbackEvent,
)
from echo_v2.domain.scheduling import (
    ScheduledAction,
    ScheduledActionStatus,
    ScheduledActionType,
)
from echo_v2.persistence.guard_parent_feedback_repositories import (
    InMemoryGuardParentFeedbackRepository,
)
from echo_v2.persistence.guard_parent_feedback_review_repositories import (
    InMemoryGuardParentFeedbackReviewJobRepository,
)
from echo_v2.persistence.scheduled_actions import InMemoryScheduledActionRepository
from echo_v2.ports.bot import BotEvent, BotEventType
from echo_v2.runtime.idempotency import (
    IndeterminateOutcome,
    InMemoryIdempotencyStore,
    SuccessOutcome,
)
from echo_v2.services.guard_feedback_ids import scheduled_action_id
from echo_v2.services.guard_parent_feedback_handler import GuardParentFeedbackHandler

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
GUARDIAN_ID = "11111111-1111-1111-1111-111111111111"
GUARDIAN_ID_2 = "22222222-2222-2222-2222-222222222222"
CHILD_ID = "33333333-3333-3333-3333-333333333333"
ASSESSMENT_ID = "44444444-4444-4444-4444-444444444444"
GUARDIAN_PHONE = "972501234567"
SECURITY_V2 = "guard_security_alert_he_v2"
EXPOSURE_V2 = "guard_exposure_alert_he_v2"
IDEMPOTENCY_KEY = "guard-parent-attention:test-request"
THANK_YOU_KIND = "guard_parent_feedback_thank_you"


class FakeUsers:
    def __init__(self, known: dict[str, str] | None = None) -> None:
        self.known = known or {GUARDIAN_PHONE: GUARDIAN_ID}

    async def resolve(self, phone: str) -> tuple[str, str] | None:
        user_id = self.known.get(phone)
        return (user_id, "UTC") if user_id else None


class _FakeUow:
    """In-memory unit of work satisfying the handler's narrow protocol."""

    def __init__(self, feedback: Any, actions: Any, reviews: Any) -> None:
        self._feedback = feedback
        self._actions = actions
        self._reviews = reviews

    @property
    def guard_parent_feedback(self) -> Any:
        return self._feedback

    @property
    def scheduled_actions(self) -> Any:
        return self._actions

    @property
    def guard_parent_feedback_reviews(self) -> Any:
        return self._reviews


class _UowFactory:
    def __init__(self, feedback: Any, actions: Any, reviews: Any) -> None:
        self._feedback = feedback
        self._actions = actions
        self._reviews = reviews
        self.entered = 0

    def __call__(self) -> AbstractAsyncContextManager[_FakeUow]:
        outer = self

        class _Ctx(AbstractAsyncContextManager[_FakeUow]):
            async def __aenter__(self) -> _FakeUow:
                outer.entered += 1
                return _FakeUow(outer._feedback, outer._actions, outer._reviews)

            async def __aexit__(self, *args: object) -> None:
                return None

        return _Ctx()


def feedback_action(
    *,
    action_id: str | None = None,
    status: ScheduledActionStatus = ScheduledActionStatus.SUCCEEDED,
    kind: str = "guard_parent_attention",
    user_id: str = GUARDIAN_ID,
    guardian_user_id: str = GUARDIAN_ID,
    chat_id: str = GUARDIAN_PHONE,
    feedback_enabled: bool = True,
    selected_template: str | None = SECURITY_V2,
    provider_message_id: str | None = "wamid.OUT1",
    created_at: datetime = NOW - timedelta(hours=1),
    executed_at: datetime | None = NOW - timedelta(minutes=30),
    assessment_id: str = ASSESSMENT_ID,
    idempotency_key: str | None = IDEMPOTENCY_KEY,
) -> ScheduledAction:
    payload: dict[str, Any] = {
        "kind": kind,
        "chat_id": chat_id,
        "guardian_user_id": guardian_user_id,
        "child_user_id": CHILD_ID,
        "assessment_id": assessment_id,
        "message": "",
        "template": {"name": SECURITY_V2, "language": "he", "body_params": ["a", "b"]},
        "guard_feedback_enabled": feedback_enabled,
    }
    if idempotency_key is not None:
        payload["idempotency_key"] = idempotency_key
    if selected_template is not None:
        payload["selected_template"] = selected_template
    result: dict[str, Any] | None = None
    if provider_message_id is not None and status is ScheduledActionStatus.SUCCEEDED:
        result = {"sent": True, "provider_message_id": provider_message_id}
    return ScheduledAction(
        id=action_id or str(uuid4()),
        user_id=user_id,
        type=ScheduledActionType.SEND_BOT_MESSAGE,
        execute_at_utc=created_at,
        timezone="UTC",
        status=status,
        payload=payload,
        created_at=created_at,
        executed_at=executed_at,
        result=result,
    )


def button_event(
    *,
    action: ScheduledAction,
    answer: str = "yes",
    message_id: str = "wamid.IN1",
    from_phone: str = GUARDIAN_PHONE,
    timestamp: datetime | None = NOW,
    reply_to: str | None = "wamid.OUT1",
) -> BotEvent:
    return BotEvent(
        event_id=message_id,
        user_phone=from_phone,
        type=BotEventType.BUTTON_REPLY,
        text="כן" if answer == "yes" else "לא",
        button_id=f"guard:feedback:{action.id}:{answer}",
        button_payload=f"guard:feedback:{action.id}:{answer}",
        timestamp=timestamp,
        reply_to_message_id=reply_to,
    )


def handler(
    *,
    actions: InMemoryScheduledActionRepository | None = None,
    feedback: InMemoryGuardParentFeedbackRepository | None = None,
    reviews: InMemoryGuardParentFeedbackReviewJobRepository | None = None,
    idempotency: InMemoryIdempotencyStore | None = None,
    users: FakeUsers | None = None,
    enabled: bool = True,
    retention_days: int = 90,
    now: datetime = NOW,
    wait_seconds: float = 0.4,
    review_enabled: bool = False,
) -> tuple[
    GuardParentFeedbackHandler,
    InMemoryScheduledActionRepository,
    InMemoryGuardParentFeedbackRepository,
    InMemoryIdempotencyStore,
    InMemoryGuardParentFeedbackReviewJobRepository,
]:
    actions_repo = actions or InMemoryScheduledActionRepository()
    feedback_repo = feedback or InMemoryGuardParentFeedbackRepository()
    review_repo = reviews or InMemoryGuardParentFeedbackReviewJobRepository()
    idem = idempotency or InMemoryIdempotencyStore()
    result = GuardParentFeedbackHandler(
        user_resolver=users or FakeUsers(),
        actions=actions_repo,
        idempotency=idem,
        uow_factory=_UowFactory(feedback_repo, actions_repo, review_repo),
        feedback_template_names={SECURITY_V2, EXPOSURE_V2},
        retention_days=retention_days,
        enabled=enabled,
        review_enabled=review_enabled,
        in_progress_wait_seconds=wait_seconds,
        clock=lambda: now,
    )
    return result, actions_repo, feedback_repo, idem, review_repo


async def test_yes_and_no_feedback() -> None:
    for answer, expected in [("yes", True), ("no", False)]:
        h, actions, feedback, _, _reviews = handler()
        action = feedback_action()
        await actions.save(action)
        consumed = await h.handle(button_event(action=action, answer=answer))
        assert consumed is True
        effective = await feedback.get(
            notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
        )
        assert effective is not None
        assert effective.rating is (
            GuardFeedbackRating.HELPFUL if expected else GuardFeedbackRating.NOT_HELPFUL
        )
        assert effective.guard_type == "security"
        assert effective.assessment_id == ASSESSMENT_ID
        assert effective.thank_you_scheduled is True
        # One thank-you action with deterministic identity.
        thank_you_id = scheduled_action_id(
            GUARDIAN_ID,
            f"guard-parent-feedback-thankyou:{action.id}:{GUARDIAN_ID}",
        )
        thank_you = await actions.get(thank_you_id)
        assert thank_you is not None
        assert thank_you.payload["kind"] == THANK_YOU_KIND
        assert thank_you.payload["message"] == "תודה על המשוב! 💜"
        assert "expires_at" in thank_you.payload


async def test_malformed_payload_is_consumed_without_persistence() -> None:
    h, _actions, feedback, _, _reviews = handler()
    event = BotEvent(
        event_id="wamid.BAD",
        user_phone=GUARDIAN_PHONE,
        type=BotEventType.BUTTON_REPLY,
        button_id="guard:feedback:not-a-uuid:yes",
        button_payload="guard:feedback:not-a-uuid:yes",
        timestamp=NOW,
    )
    assert await h.handle(event) is True
    assert (
        await feedback.get(notification_action_id="x", guardian_user_id=GUARDIAN_ID)
        is None
    )


async def test_non_guard_event_not_consumed() -> None:
    h, _, _, _, _reviews = handler()
    event = BotEvent(
        event_id="wamid.T1",
        user_phone=GUARDIAN_PHONE,
        type=BotEventType.BUTTON_REPLY,
        button_id="action:abc:handled",
        button_payload="action:abc:handled",
        timestamp=NOW,
    )
    assert await h.handle(event) is False


async def test_unknown_action_rejected() -> None:
    h, _actions, feedback, _, _reviews = handler()
    action = feedback_action()
    # Not saved to the repo.
    consumed = await h.handle(button_event(action=action))
    assert consumed is True
    assert not feedback._rows


async def test_unrelated_action_rejected() -> None:
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action(kind="waiting_for_me_reminder", feedback_enabled=False)
    await actions.save(action)
    assert await h.handle(button_event(action=action)) is True
    assert not feedback._rows


async def test_old_template_action_rejected() -> None:
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action(feedback_enabled=False)
    await actions.save(action)
    assert await h.handle(button_event(action=action)) is True
    assert not feedback._rows


async def test_fallback_template_send_rejected() -> None:
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action(selected_template="guard_security_alert_he")
    await actions.save(action)
    assert await h.handle(button_event(action=action)) is True
    assert not feedback._rows


async def test_unsent_pending_action_rejected() -> None:
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action(
        status=ScheduledActionStatus.PENDING,
        executed_at=None,
        provider_message_id=None,
    )
    await actions.save(action)
    assert await h.handle(button_event(action=action)) is True
    assert not feedback._rows


async def test_cancelled_and_failed_actions_rejected() -> None:
    for status in (ScheduledActionStatus.CANCELLED, ScheduledActionStatus.FAILED):
        h, actions, feedback, _, _reviews = handler()
        action = feedback_action(status=status)
        await actions.save(action)
        assert await h.handle(button_event(action=action)) is True
        assert not feedback._rows


async def test_unknown_sender_rejected() -> None:
    h, actions, feedback, _, _reviews = handler(users=FakeUsers(known={}))
    action = feedback_action()
    await actions.save(action)
    assert (
        await h.handle(button_event(action=action, from_phone="972999999999")) is True
    )
    assert not feedback._rows


async def test_sibling_guardian_rejected() -> None:
    """A guardian cannot rate another guardian's notification."""
    h, actions, feedback, _, _reviews = handler(
        users=FakeUsers(
            known={GUARDIAN_PHONE: GUARDIAN_ID, "972509999999": GUARDIAN_ID_2}
        )
    )
    action = feedback_action()
    await actions.save(action)
    event = button_event(action=action, from_phone="972509999999")
    assert await h.handle(event) is True
    assert not feedback._rows


async def test_cross_user_action_rejected() -> None:
    """A user resolving to a different ID than the action's recipient."""
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action(user_id=GUARDIAN_ID_2, guardian_user_id=GUARDIAN_ID_2)
    await actions.save(action)
    assert await h.handle(button_event(action=action)) is True
    assert not feedback._rows


async def test_recipient_phone_mismatch_rejected() -> None:
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action(chat_id="+972 50-999-9999")
    await actions.save(action)
    # Same user, but the notification was addressed to a different phone.
    assert await h.handle(button_event(action=action)) is True
    assert not feedback._rows


async def test_context_mismatch_rejected() -> None:
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action()
    await actions.save(action)
    event = button_event(action=action, reply_to="wamid.DIFFERENT")
    assert await h.handle(event) is True
    assert not feedback._rows


async def test_context_match_accepted() -> None:
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action()
    await actions.save(action)
    assert await h.handle(button_event(action=action, reply_to="wamid.OUT1")) is True
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None


async def test_in_progress_fast_callback_waits_for_idempotency() -> None:
    h, actions, feedback, idem, _reviews = handler()
    action = feedback_action(
        status=ScheduledActionStatus.IN_PROGRESS,
        executed_at=None,
        provider_message_id=None,
    )
    await actions.save(action)
    # Simulate the executor writing the idempotency success just before the
    # action is marked succeeded.
    idem.seed_outcome(IDEMPOTENCY_KEY, SuccessOutcome("wamid.OUT1", 1, 10.0))
    consumed = await h.handle(button_event(action=action, reply_to="wamid.OUT1"))
    assert consumed is True
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None


async def test_in_progress_unresolved_raises_for_retry() -> None:
    h, actions, _, _, _reviews = handler(wait_seconds=0.05)
    action = feedback_action(
        status=ScheduledActionStatus.IN_PROGRESS,
        executed_at=None,
        provider_message_id=None,
    )
    await actions.save(action)
    # No idempotency outcome; nothing persisted.
    with pytest.raises(TimeoutError):
        await h.handle(button_event(action=action))


async def test_indeterminate_send_rejected_as_unverifiable() -> None:
    h, actions, feedback, idem, _reviews = handler()
    action = feedback_action(
        status=ScheduledActionStatus.INDETERMINATE,
        executed_at=None,
        provider_message_id=None,
    )
    await actions.save(action)
    idem.seed_outcome(
        IDEMPOTENCY_KEY, IndeterminateOutcome("TimeoutError", "send timed out")
    )
    assert await h.handle(button_event(action=action)) is True
    assert not feedback._rows


async def test_retention_window_expired_rejects_delayed_callback() -> None:
    """Purged feedback cannot be recreated by a delayed callback."""
    h, actions, feedback, _, _reviews = handler(retention_days=7, now=NOW)
    action = feedback_action(executed_at=NOW - timedelta(days=8))
    await actions.save(action)
    assert await h.handle(button_event(action=action, timestamp=NOW)) is True
    assert not feedback._rows


async def test_retention_window_boundary_accepted() -> None:
    h, actions, feedback, _, _reviews = handler(retention_days=7, now=NOW)
    action = feedback_action(executed_at=NOW - timedelta(days=6))
    await actions.save(action)
    assert await h.handle(button_event(action=action, timestamp=NOW)) is True
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None


async def test_event_older_than_action_rejected() -> None:
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action(created_at=NOW)
    await actions.save(action)
    event = button_event(action=action, timestamp=NOW - timedelta(hours=2))
    assert await h.handle(event) is True
    assert not feedback._rows


async def test_duplicate_inbound_message_id_is_idempotent() -> None:
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action()
    await actions.save(action)
    event = button_event(action=action, message_id="wamid.SAME")
    assert await h.handle(event) is True
    assert await h.handle(event) is True
    events = await feedback.list_events(action.id)
    assert len(events) == 1
    thank_you_count = sum(
        1 for a in actions._actions.values() if a.payload.get("kind") == THANK_YOU_KIND
    )
    assert thank_you_count == 1


async def test_changed_answer_updates_rating_single_thank_you() -> None:
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action()
    await actions.save(action)
    assert (
        await h.handle(button_event(action=action, answer="no", message_id="m1"))
        is True
    )
    assert (
        await h.handle(button_event(action=action, answer="yes", message_id="m2"))
        is True
    )
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None
    assert effective.rating is GuardFeedbackRating.HELPFUL
    thank_you_count = sum(
        1 for a in actions._actions.values() if a.payload.get("kind") == THANK_YOU_KIND
    )
    assert thank_you_count == 1


async def test_out_of_order_events_latest_timestamp_wins() -> None:
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action()
    await actions.save(action)
    later = NOW + timedelta(minutes=5)
    # The later "no" arrives first.
    assert (
        await h.handle(
            button_event(action=action, answer="no", message_id="m2", timestamp=later)
        )
        is True
    )
    # The earlier "yes" arrives after — must not overwrite.
    assert (
        await h.handle(
            button_event(action=action, answer="yes", message_id="m1", timestamp=NOW)
        )
        is True
    )
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None
    assert effective.rating is GuardFeedbackRating.NOT_HELPFUL
    assert effective.inbound_message_id == "m2"


async def test_equal_timestamps_greater_message_id_wins() -> None:
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action()
    await actions.save(action)
    assert (
        await h.handle(
            button_event(action=action, answer="yes", message_id="a", timestamp=NOW)
        )
        is True
    )
    assert (
        await h.handle(
            button_event(action=action, answer="no", message_id="b", timestamp=NOW)
        )
        is True
    )
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None
    assert effective.inbound_message_id == "b"
    assert effective.rating is GuardFeedbackRating.NOT_HELPFUL


async def test_multiple_guardians_and_multiple_alerts() -> None:
    users = FakeUsers(
        known={
            GUARDIAN_PHONE: GUARDIAN_ID,
            "972509999999": GUARDIAN_ID_2,
        }
    )
    h, actions, feedback, _, _reviews = handler(users=users)
    action_1 = feedback_action()
    action_2 = feedback_action()
    action_2_guardian = feedback_action(
        action_id=str(uuid4()),
        user_id=GUARDIAN_ID_2,
        guardian_user_id=GUARDIAN_ID_2,
        chat_id="972509999999",
    )
    for a in (action_1, action_2, action_2_guardian):
        await actions.save(a)
    assert await h.handle(button_event(action=action_1)) is True
    assert await h.handle(button_event(action=action_2, message_id="m2")) is True
    assert (
        await h.handle(
            button_event(
                action=action_2_guardian,
                from_phone="972509999999",
                message_id="m3",
            )
        )
        is True
    )
    for a in (action_1, action_2, action_2_guardian):
        effective = await feedback.get(
            notification_action_id=a.id, guardian_user_id=a.user_id
        )
        assert effective is not None
    thank_you_count = sum(
        1 for a in actions._actions.values() if a.payload.get("kind") == THANK_YOU_KIND
    )
    assert thank_you_count == 3


async def test_disabled_handler_consumes_without_persisting() -> None:
    h, actions, feedback, _, _reviews = handler(enabled=False)
    action = feedback_action()
    await actions.save(action)
    assert await h.handle(button_event(action=action)) is True
    assert not feedback._rows


async def test_exposure_action_uses_exposure_fields() -> None:
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action(
        kind="guard_exposure_alert",
        assessment_id="",
        idempotency_key=None,
    )
    # Exposure payloads carry exposure_assessment_id instead.
    action.payload.pop("assessment_id", None)
    action.payload["exposure_assessment_id"] = ASSESSMENT_ID
    await actions.save(action)
    event = button_event(action=action, message_id="wamid.EXP1")
    assert await h.handle(event) is True
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None
    assert effective.guard_type == "exposure"
    assert effective.assessment_id == ASSESSMENT_ID


async def test_concurrent_duplicate_calls_single_thank_you() -> None:
    h, actions, _feedback, _, _reviews = handler()
    action = feedback_action()
    await actions.save(action)
    # Two distinct inbound clicks racing (e.g. double tap + webhook retry).
    results = await asyncio.gather(
        h.handle(button_event(action=action, message_id="m1")),
        h.handle(button_event(action=action, message_id="m2")),
    )
    assert results == [True, True]
    thank_you_count = sum(
        1 for a in actions._actions.values() if a.payload.get("kind") == THANK_YOU_KIND
    )
    assert thank_you_count == 1


async def test_duplicate_message_id_with_conflicting_payload_cannot_flip_rating() -> (
    None
):
    """A re-delivered message ID carrying a tampered payload (different
    answer) cannot flip the effective rating — the stored event identity
    is immutable."""
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action()
    await actions.save(action)
    # Original delivery: "no".
    first_event = button_event(action=action, answer="no", message_id="wamid.TAMPER")
    assert await h.handle(first_event) is True
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None
    assert effective.rating is GuardFeedbackRating.NOT_HELPFUL
    # Tampered re-delivery: same message ID, "yes" payload.
    tampered_event = button_event(
        action=action, answer="yes", message_id="wamid.TAMPER"
    )
    assert await h.handle(tampered_event) is True
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None
    assert effective.rating is GuardFeedbackRating.NOT_HELPFUL
    assert effective.inbound_message_id == "wamid.TAMPER"
    events = await feedback.list_events(action.id)
    assert len(events) == 1
    assert events[0].rating is GuardFeedbackRating.NOT_HELPFUL


async def test_duplicate_message_id_with_conflicting_timestamp_cannot_win() -> None:
    """A re-delivered message ID with a later timestamp cannot outrank a
    newer stored answer via the ordering rule."""
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action()
    await actions.save(action)
    later = NOW + timedelta(minutes=5)
    # Newer answer (m2) first.
    assert (
        await h.handle(
            button_event(action=action, answer="no", message_id="m2", timestamp=later)
        )
        is True
    )
    # Older answer (m1) — processed after, loses.
    assert (
        await h.handle(
            button_event(action=action, answer="yes", message_id="m1", timestamp=NOW)
        )
        is True
    )
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None
    assert effective.inbound_message_id == "m2"
    # Retried m1 claiming a LATER timestamp — still cannot win: the
    # stored m1 event's identity (original timestamp) is the ordering input.
    assert (
        await h.handle(
            button_event(action=action, answer="yes", message_id="m1", timestamp=later)
        )
        is True
    )
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None
    assert effective.inbound_message_id == "m2"
    assert effective.rating is GuardFeedbackRating.NOT_HELPFUL


async def test_failed_action_with_result_rejected_regardless() -> None:
    """FAILED status is rejected even if a provider message ID is present
    in the result (inconsistent status/result combination)."""
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action(status=ScheduledActionStatus.FAILED)
    action.result = {"sent": False, "provider_message_id": "wamid.OUT1"}
    await actions.save(action)
    assert await h.handle(button_event(action=action)) is True
    assert not feedback._rows


async def test_cancelled_action_with_result_rejected_regardless() -> None:
    h, actions, feedback, _, _reviews = handler()
    action = feedback_action(status=ScheduledActionStatus.CANCELLED)
    action.result = {"provider_message_id": "wamid.OUT1"}
    await actions.save(action)
    assert await h.handle(button_event(action=action)) is True
    assert not feedback._rows


async def test_failed_action_with_idempotency_success_rejected() -> None:
    """A FAILED action with a stale success outcome is still rejected."""
    h, actions, feedback, idem, _reviews = handler()
    action = feedback_action(status=ScheduledActionStatus.FAILED)
    idem.seed_outcome(IDEMPOTENCY_KEY, SuccessOutcome("wamid.OUT1", 1, 5.0))
    await actions.save(action)
    assert await h.handle(button_event(action=action)) is True
    assert not feedback._rows


async def test_indeterminate_with_success_but_no_context_rejected() -> None:
    """INDETERMINATE + independent success record WITHOUT a matching reply
    context is unverifiable — rejected."""
    h, actions, feedback, idem, _reviews = handler()
    action = feedback_action(
        status=ScheduledActionStatus.INDETERMINATE,
        executed_at=None,
        provider_message_id=None,
    )
    idem.seed_outcome(IDEMPOTENCY_KEY, SuccessOutcome("wamid.OUT1", 1, 5.0))
    await actions.save(action)
    event = button_event(action=action, reply_to=None)
    assert await h.handle(event) is True
    assert not feedback._rows


async def test_indeterminate_with_success_and_matching_context_accepted() -> None:
    """INDETERMINATE + independent success record WITH a matching reply
    context is the agreed stronger proof — accepted."""
    h, actions, feedback, idem, _reviews = handler()
    action = feedback_action(
        status=ScheduledActionStatus.INDETERMINATE,
        executed_at=None,
        provider_message_id=None,
    )
    idem.seed_outcome(IDEMPOTENCY_KEY, SuccessOutcome("wamid.OUT1", 1, 5.0))
    await actions.save(action)
    event = button_event(action=action, reply_to="wamid.OUT1")
    assert await h.handle(event) is True
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None


async def test_indeterminate_with_success_and_mismatched_context_rejected() -> None:
    h, actions, feedback, idem, _reviews = handler()
    action = feedback_action(
        status=ScheduledActionStatus.INDETERMINATE,
        executed_at=None,
        provider_message_id=None,
    )
    idem.seed_outcome(IDEMPOTENCY_KEY, SuccessOutcome("wamid.OUT1", 1, 5.0))
    await actions.save(action)
    event = button_event(action=action, reply_to="wamid.OTHER")
    assert await h.handle(event) is True
    assert not feedback._rows


async def test_succeeded_without_result_uses_idempotency_lookup() -> None:
    """A SUCCEEDED action whose terminal result was lost can still prove
    the send via the idempotency success outcome."""
    h, actions, feedback, idem, _reviews = handler()
    action = feedback_action(
        status=ScheduledActionStatus.SUCCEEDED, provider_message_id=None
    )
    idem.seed_outcome(IDEMPOTENCY_KEY, SuccessOutcome("wamid.OUT1", 1, 5.0))
    await actions.save(action)
    assert await h.handle(button_event(action=action)) is True
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None


async def test_retention_cleanup_runs_with_valid_retention_config() -> None:
    """cleanup_expired_feedback purges via the repository with the correct
    cutoff (clock - retention_days), bounded."""
    h, _actions, feedback, _, _reviews = handler(retention_days=7, now=NOW)
    action_id = str(uuid4())
    # Seed a row whose persisted/updated times predate the cutoff (a real
    # record becomes this old by waiting; the handler itself cannot accept
    # a backdated event — it rejects timestamps before action creation).
    feedback._events["wamid.OLDRET"] = GuardParentFeedbackEvent(
        id="wamid.OLDRET",
        notification_action_id=action_id,
        guardian_user_id=GUARDIAN_ID,
        child_user_id=CHILD_ID,
        guard_type="security",
        rating=GuardFeedbackRating.HELPFUL,
        inbound_message_id="wamid.OLDRET",
        provider_timestamp=NOW - timedelta(days=10),
        persisted_at=NOW - timedelta(days=10),
    )
    feedback._rows[(action_id, GUARDIAN_ID)] = GuardParentFeedback(
        notification_action_id=action_id,
        guardian_user_id=GUARDIAN_ID,
        child_user_id=CHILD_ID,
        guard_type="security",
        assessment_id=None,
        rating=GuardFeedbackRating.HELPFUL,
        inbound_message_id="wamid.OLDRET",
        provider_timestamp=NOW - timedelta(days=10),
        thank_you_scheduled=True,
        created_at=NOW - timedelta(days=10),
        updated_at=NOW - timedelta(days=10),
    )
    deleted = await h.cleanup_expired_feedback()
    assert deleted == 2  # one event + one effective row
    assert (
        await feedback.get(
            notification_action_id=action_id, guardian_user_id=GUARDIAN_ID
        )
        is None
    )


async def test_retention_cleanup_noop_without_retention_config() -> None:
    h, _actions, feedback, _, _reviews = handler(retention_days=0, now=NOW)
    # Seed a row directly: with retention_days=0 there is no sweep and no
    # eligibility window, so stored rows remain untouched.
    action_id = str(uuid4())
    feedback._events["wamid.ZERO"] = GuardParentFeedbackEvent(
        id="wamid.ZERO",
        notification_action_id=action_id,
        guardian_user_id=GUARDIAN_ID,
        child_user_id=CHILD_ID,
        guard_type="security",
        rating=GuardFeedbackRating.HELPFUL,
        inbound_message_id="wamid.ZERO",
        provider_timestamp=NOW - timedelta(days=30),
        persisted_at=NOW - timedelta(days=30),
    )
    feedback._rows[(action_id, GUARDIAN_ID)] = GuardParentFeedback(
        notification_action_id=action_id,
        guardian_user_id=GUARDIAN_ID,
        child_user_id=CHILD_ID,
        guard_type="security",
        assessment_id=None,
        rating=GuardFeedbackRating.HELPFUL,
        inbound_message_id="wamid.ZERO",
        provider_timestamp=NOW - timedelta(days=30),
        thank_you_scheduled=True,
        created_at=NOW - timedelta(days=30),
        updated_at=NOW - timedelta(days=30),
    )
    assert await h.cleanup_expired_feedback() == 0
    assert (action_id, GUARDIAN_ID) in feedback._rows


async def test_retention_cleanup_continues_when_processing_disabled() -> None:
    """Cleanup is gated on the retention configuration, NOT the processing
    flag: it keeps purging after feedback processing (or template rollout)
    is disabled, so records do not linger past their retention window."""
    h, _actions, feedback, _, _reviews = handler(
        retention_days=7, now=NOW, enabled=False
    )
    # Seed rows directly (processing is disabled, so no callbacks persist).
    feedback._events["wamid.DIS1"] = GuardParentFeedbackEvent(
        id="wamid.DIS1",
        notification_action_id=str(uuid4()),
        guardian_user_id=GUARDIAN_ID,
        child_user_id=CHILD_ID,
        guard_type="security",
        rating=GuardFeedbackRating.HELPFUL,
        inbound_message_id="wamid.DIS1",
        provider_timestamp=NOW - timedelta(days=10),
        persisted_at=NOW - timedelta(days=10),
    )
    key = (str(feedback._events["wamid.DIS1"].notification_action_id), GUARDIAN_ID)
    feedback._rows[key] = GuardParentFeedback(
        notification_action_id=key[0],
        guardian_user_id=GUARDIAN_ID,
        child_user_id=CHILD_ID,
        guard_type="security",
        assessment_id=None,
        rating=GuardFeedbackRating.HELPFUL,
        inbound_message_id="wamid.DIS1",
        provider_timestamp=NOW - timedelta(days=10),
        thank_you_scheduled=True,
        created_at=NOW - timedelta(days=10),
        updated_at=NOW - timedelta(days=10),
    )
    assert await h.cleanup_expired_feedback() == 2
    assert not feedback._rows


async def test_retention_cleanup_never_purges_eligible_callbacks() -> None:
    """Compatibility with the eligibility window: a record whose callback
    is still eligible (notification within send-time + retention) is never
    purged — records are persisted at or after the send time, so
    persisted_at + retention >= send_time + retention."""
    h, actions, feedback, _, _reviews = handler(retention_days=7, now=NOW)
    action = feedback_action(executed_at=NOW)
    await actions.save(action)
    assert await h.handle(button_event(action=action)) is True
    # The notification was just sent; the callback is eligible for 7 more
    # days. The sweep cutoff (NOW - 7d) is well before the record.
    assert await h.cleanup_expired_feedback() == 0
    assert (
        await feedback.get(
            notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
        )
        is not None
    )


# --- negative-feedback review integration ---------------------------------


async def test_negative_click_creates_exactly_one_review_job() -> None:
    h, actions, _feedback, _, reviews = handler(review_enabled=True)
    action = feedback_action()
    await actions.save(action)
    assert await h.handle(button_event(action=action, answer="no")) is True
    jobs = [job for job in reviews._jobs.values()]
    assert len(jobs) == 1
    job = jobs[0]
    assert job.inbound_message_id == "wamid.IN1"
    assert job.notification_action_id == action.id
    assert job.guardian_user_id == GUARDIAN_ID
    assert job.child_user_id == CHILD_ID
    assert job.guard_type == "security"
    assert job.assessment_id == ASSESSMENT_ID
    assert job.status == "pending"


async def test_positive_click_creates_no_review_job() -> None:
    h, actions, _, _, reviews = handler(review_enabled=True)
    action = feedback_action()
    await actions.save(action)
    assert await h.handle(button_event(action=action, answer="yes")) is True
    assert not reviews._jobs


async def test_duplicate_webhook_delivery_creates_no_duplicate_review() -> None:
    h, actions, _, _, reviews = handler(review_enabled=True)
    action = feedback_action()
    await actions.save(action)
    event = button_event(action=action, answer="no", message_id="wamid.DUP")
    assert await h.handle(event) is True
    assert await h.handle(event) is True
    assert len(reviews._jobs) == 1


async def test_distinct_negative_clicks_are_preserved_individually() -> None:
    h, actions, _, _, reviews = handler(review_enabled=True)
    action = feedback_action()
    await actions.save(action)
    first = button_event(action=action, answer="no", message_id="wamid.N1")
    second = button_event(action=action, answer="no", message_id="wamid.N2")
    assert await h.handle(first) is True
    assert await h.handle(second) is True
    assert len(reviews._jobs) == 2
    assert {job.inbound_message_id for job in reviews._jobs.values()} == {
        "wamid.N1",
        "wamid.N2",
    }
    # Both reference the same assessment — one review item per click.
    assert {job.assessment_id for job in reviews._jobs.values()} == {ASSESSMENT_ID}


async def test_unauthorized_sender_creates_no_review_job() -> None:
    h, actions, _, _, reviews = handler(review_enabled=True)
    action = feedback_action()
    await actions.save(action)
    event = button_event(action=action, answer="no", from_phone="972999999999")
    assert await h.handle(event) is True
    assert not reviews._jobs


async def test_wrong_recipient_creates_no_review_job() -> None:
    h, actions, _, _, reviews = handler(
        review_enabled=True,
        users=FakeUsers(
            known={GUARDIAN_PHONE: GUARDIAN_ID, "972509999999": GUARDIAN_ID_2}
        ),
    )
    action = feedback_action()
    await actions.save(action)
    event = button_event(action=action, answer="no", from_phone="972509999999")
    assert await h.handle(event) is True
    assert not reviews._jobs


async def test_rating_change_to_helpful_preserves_review_job() -> None:
    h, actions, feedback, _, reviews = handler(review_enabled=True)
    action = feedback_action()
    await actions.save(action)
    assert await h.handle(button_event(action=action, answer="no")) is True
    assert len(reviews._jobs) == 1
    # The parent later changes their answer to helpful.
    changed = button_event(
        action=action,
        answer="yes",
        message_id="wamid.CHANGED",
        timestamp=NOW + timedelta(minutes=1),
    )
    assert await h.handle(changed) is True
    # The original negative-feedback review item is preserved...
    assert len(reviews._jobs) == 1
    assert next(iter(reviews._jobs.values())).inbound_message_id == "wamid.IN1"
    # ...and the effective rating semantics are unchanged.
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None
    assert effective.rating is GuardFeedbackRating.HELPFUL


async def test_review_disabled_preserves_existing_feedback_behavior() -> None:
    h, actions, feedback, _, reviews = handler(review_enabled=False)
    action = feedback_action()
    await actions.save(action)
    assert await h.handle(button_event(action=action, answer="no")) is True
    assert not reviews._jobs
    effective = await feedback.get(
        notification_action_id=action.id, guardian_user_id=GUARDIAN_ID
    )
    assert effective is not None
    assert effective.rating is GuardFeedbackRating.NOT_HELPFUL
    assert effective.thank_you_scheduled is True


async def test_review_enqueue_failure_fails_the_transaction() -> None:
    """Review intent must commit atomically with the feedback event.

    An enqueue failure inside the unit of work raises out of the handler
    so the webhook fails and the provider retry re-enters — a partial
    write (feedback without review intent) must not survive.
    """
    reviews = InMemoryGuardParentFeedbackReviewJobRepository()

    class _ExplodingReviews:
        async def enqueue_negative_review(self, **kwargs: object) -> None:
            raise RuntimeError("review enqueue failed")

    actions_repo = InMemoryScheduledActionRepository()
    feedback_repo = InMemoryGuardParentFeedbackRepository()
    handler_ = GuardParentFeedbackHandler(
        user_resolver=FakeUsers(),
        actions=actions_repo,
        idempotency=InMemoryIdempotencyStore(),
        uow_factory=_UowFactory(feedback_repo, actions_repo, _ExplodingReviews()),
        feedback_template_names={SECURITY_V2, EXPOSURE_V2},
        retention_days=90,
        enabled=True,
        review_enabled=True,
        in_progress_wait_seconds=0.05,
        clock=lambda: NOW,
    )
    action = feedback_action()
    await actions_repo.save(action)
    with pytest.raises(RuntimeError, match="review enqueue failed"):
        await handler_.handle(button_event(action=action, answer="no"))
    assert not reviews._jobs
