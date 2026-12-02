"""Domain contracts for Guard parent usefulness feedback.

Parent feedback records whether the guardian perceived a specific Guard
notification as useful. It is a *product* signal about a notification, not a
correctness label for the analyzer or the judge — it must never be mixed with
operator review feedback (``guard_analysis_feedback``) or LLM judge verdicts.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum


class GuardFeedbackRating(str, Enum):
    HELPFUL = "helpful"
    NOT_HELPFUL = "not_helpful"


@dataclass(frozen=True)
class GuardParentFeedbackEvent:
    """One immutable inbound quick-reply response from a guardian.

    One row per distinct inbound WhatsApp message ID — the append-only
    history of every response click. The effective rating for a
    notification-recipient pair is the event with the greatest
    ``(provider timestamp, inbound message ID)`` ordering, so webhook
    retries and out-of-order processing can never resurrect an older
    answer.
    """

    id: str
    notification_action_id: str
    guardian_user_id: str
    child_user_id: str
    guard_type: str
    rating: GuardFeedbackRating
    inbound_message_id: str
    provider_timestamp: datetime | None
    persisted_at: datetime


@dataclass(frozen=True)
class GuardParentFeedback:
    """The single effective rating for one notification-recipient pair.

    Keyed by ``(notification_action_id, guardian_user_id)`` — exactly one row
    per guardian per notification, regardless of how many times they tapped
    or changed their answer.
    """

    notification_action_id: str
    guardian_user_id: str
    child_user_id: str
    guard_type: str
    assessment_id: str | None
    rating: GuardFeedbackRating
    inbound_message_id: str
    provider_timestamp: datetime | None
    thank_you_scheduled: bool
    created_at: datetime
    updated_at: datetime


__all__ = [
    "GuardFeedbackRating",
    "GuardParentFeedback",
    "GuardParentFeedbackEvent",
]
