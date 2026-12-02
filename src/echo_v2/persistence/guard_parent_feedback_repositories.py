"""Guard parent feedback repository contracts and in-memory implementation."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable

from echo_v2.domain.guard_parent_feedback import (
    GuardFeedbackRating,
    GuardParentFeedback,
    GuardParentFeedbackEvent,
)

__all__ = [
    "GuardParentFeedbackRepository",
    "InMemoryGuardParentFeedbackRepository",
    "ordering_key",
]

# Ordering sentinel for events without a provider timestamp: they sort
# before any timestamped event, and the inbound message ID breaks ties.
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def ordering_key(
    provider_timestamp: datetime | None, inbound_message_id: str
) -> tuple[datetime, str]:
    """The latest-answer ordering key: ``(provider timestamp, message ID)``.

    Deterministic for equal timestamps — the lexicographically greater
    inbound message ID wins, so out-of-order webhook processing and retries
    always converge on the same effective rating.
    """
    ts = (
        provider_timestamp
        if provider_timestamp is not None and provider_timestamp.tzinfo is not None
        else _EPOCH
    )
    return ts, inbound_message_id


@runtime_checkable
class GuardParentFeedbackRepository(Protocol):
    """Persistence for parent usefulness feedback on Guard notifications."""

    async def record_response(
        self,
        *,
        notification_action_id: str,
        guardian_user_id: str,
        child_user_id: str,
        guard_type: str,
        assessment_id: str | None,
        rating: GuardFeedbackRating,
        inbound_message_id: str,
        provider_timestamp: datetime | None,
    ) -> GuardParentFeedback:
        """Record one inbound response and return the effective rating row.

        Idempotent on the inbound message ID: a duplicate webhook delivery
        inserts no new event. The effective row for the
        ``(notification_action_id, guardian_user_id)`` pair is updated only
        when this response wins the ``(provider timestamp, message ID)``
        ordering — an older retried click can never overwrite a newer
        answer.
        """
        ...

    async def mark_thank_you_scheduled(
        self,
        *,
        notification_action_id: str,
        guardian_user_id: str,
    ) -> None:
        """Mark the pair's single logical thank-you as scheduled.

        Idempotent; called in the same transaction as the
        ``create_once`` of the thank-you scheduled action.
        """
        ...

    async def get(
        self,
        *,
        notification_action_id: str,
        guardian_user_id: str,
    ) -> GuardParentFeedback | None:
        """Return the effective rating row for the pair, if any."""
        ...

    async def list_events(
        self, notification_action_id: str
    ) -> list[GuardParentFeedbackEvent]:
        """Return the response-event history for one notification."""
        ...

    async def delete_expired(self, *, cutoff: datetime, limit: int = 500) -> int:
        """Retention cleanup: delete events and effective rows older than cutoff.

        Deletes ``guard_parent_feedback_events`` rows with
        ``persisted_at < cutoff`` and ``guard_parent_feedback`` rows with
        ``updated_at < cutoff``. The handler's eligibility window uses the
        same cutoff base, so purged records cannot be recreated by delayed
        callbacks. Returns the number of deleted rows.
        """
        ...


class InMemoryGuardParentFeedbackRepository:
    """Process-local implementation for tests."""

    def __init__(self) -> None:
        self._events: dict[str, GuardParentFeedbackEvent] = {}
        self._rows: dict[tuple[str, str], GuardParentFeedback] = {}

    async def record_response(
        self,
        *,
        notification_action_id: str,
        guardian_user_id: str,
        child_user_id: str,
        guard_type: str,
        assessment_id: str | None,
        rating: GuardFeedbackRating,
        inbound_message_id: str,
        provider_timestamp: datetime | None,
    ) -> GuardParentFeedback:
        now = datetime.now(timezone.utc)
        if inbound_message_id not in self._events:
            self._events[inbound_message_id] = GuardParentFeedbackEvent(
                id=inbound_message_id,
                notification_action_id=notification_action_id,
                guardian_user_id=guardian_user_id,
                child_user_id=child_user_id,
                guard_type=guard_type,
                rating=rating,
                inbound_message_id=inbound_message_id,
                provider_timestamp=provider_timestamp,
                persisted_at=now,
            )
        # The stored event is the immutable identity — a duplicate delivery
        # never applies newly supplied (possibly conflicting) fields.
        stored = self._events[inbound_message_id]
        key = (notification_action_id, guardian_user_id)
        current = self._rows.get(key)
        if current is None:
            self._rows[key] = GuardParentFeedback(
                notification_action_id=notification_action_id,
                guardian_user_id=guardian_user_id,
                child_user_id=child_user_id,
                guard_type=guard_type,
                assessment_id=assessment_id,
                rating=stored.rating,
                inbound_message_id=stored.inbound_message_id,
                provider_timestamp=stored.provider_timestamp,
                thank_you_scheduled=False,
                created_at=now,
                updated_at=now,
            )
        elif ordering_key(
            stored.provider_timestamp, stored.inbound_message_id
        ) > ordering_key(current.provider_timestamp, current.inbound_message_id):
            self._rows[key] = GuardParentFeedback(
                notification_action_id=notification_action_id,
                guardian_user_id=guardian_user_id,
                child_user_id=child_user_id,
                guard_type=guard_type,
                assessment_id=assessment_id,
                rating=stored.rating,
                inbound_message_id=stored.inbound_message_id,
                provider_timestamp=stored.provider_timestamp,
                thank_you_scheduled=current.thank_you_scheduled,
                created_at=current.created_at,
                updated_at=now,
            )
        return self._rows[key]

    async def mark_thank_you_scheduled(
        self,
        *,
        notification_action_id: str,
        guardian_user_id: str,
    ) -> None:
        key = (notification_action_id, guardian_user_id)
        current = self._rows.get(key)
        if current is None:
            return
        self._rows[key] = replace(current, thank_you_scheduled=True)

    async def get(
        self,
        *,
        notification_action_id: str,
        guardian_user_id: str,
    ) -> GuardParentFeedback | None:
        return self._rows.get((notification_action_id, guardian_user_id))

    async def list_events(
        self, notification_action_id: str
    ) -> list[GuardParentFeedbackEvent]:
        return [
            event
            for event in self._events.values()
            if event.notification_action_id == notification_action_id
        ]

    async def delete_expired(self, *, cutoff: datetime, limit: int = 500) -> int:
        deleted = 0
        expired_message_ids = [
            mid for mid, event in self._events.items() if event.persisted_at < cutoff
        ]
        for message_id in expired_message_ids[:limit]:
            del self._events[message_id]
            deleted += 1
        expired_keys = [k for k, row in self._rows.items() if row.updated_at < cutoff]
        for key in expired_keys[: max(limit - deleted, 0)]:
            del self._rows[key]
            deleted += 1
        return deleted


_: GuardParentFeedbackRepository = InMemoryGuardParentFeedbackRepository()
