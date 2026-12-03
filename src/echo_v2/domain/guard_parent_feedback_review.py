"""Domain contracts for the Guard parent-feedback negative review loop.

A *review job* is the durable intent to deliver one accepted negative
(``not_helpful``) parent feedback event to the dedicated LangSmith
annotation queue for human review. One job per distinct feedback click —
keyed by the inbound WhatsApp message ID, the same idempotency boundary
as ``guard_parent_feedback_events``.

The job row deliberately carries NO conversation content. The original
assessment context (conversation snapshot, analyzer output, notification
content) is recovered asynchronously by the delivery worker from existing
persistence — never from current conversation state — and only a
sanitized, privacy-gated projection ever leaves the database.

A negative parent response is a *product usefulness* signal about the
notification. It is NOT an analyzer correctness label; the human reviewer
decides correctness in the annotation queue.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

__all__ = [
    "REVIEW_JOB_STATUSES",
    "GuardParentFeedbackReviewJob",
    "review_run_id",
]

# Durable-delivery lifecycle, modeled on the Guard judge outbox:
#
# * ``pending``      — awaiting the first delivery attempt.
# * ``running``      — claimed by a worker under a lease.
# * ``queue_pending`` — the LangSmith review run exists; only the
#   annotation-queue insertion remains (recoverable after a crash).
# * ``completed``    — the run was added to the annotation queue.
# * ``failed``       — bounded retries exhausted (transient errors).
# * ``skipped``      — permanently not deliverable (``skip_reason``).
# * ``expired``      — older than the feedback review retention window;
#   uploading it would violate the retention policy.
REVIEW_JOB_STATUSES = (
    "pending",
    "running",
    "queue_pending",
    "completed",
    "failed",
    "skipped",
    "expired",
)

# Terminal states for retention cleanup.
REVIEW_JOB_TERMINAL_STATUSES = ("completed", "failed", "skipped", "expired")

# Review schema version stamped on every LangSmith review run's metadata.
# Bumped when the review payload shape changes in a way that breaks the
# annotation rubric or the candidate export.
REVIEW_SCHEMA_VERSION = "guard-parent-feedback-review-v1"

# Deterministic LangSmith run identity: stable per review job so a
# retried delivery can never create a duplicate remote run.
_REVIEW_RUN_ID_NAMESPACE = "echo-guard-parent-feedback-review"


@dataclass(frozen=True)
class GuardParentFeedbackReviewJob:
    """One durable negative-feedback review delivery job."""

    id: str
    inbound_message_id: str
    notification_action_id: str
    guardian_user_id: str
    child_user_id: str
    guard_type: str
    assessment_id: str | None
    status: str
    attempt_count: int = 0
    queue_attempt_count: int = 0
    next_attempt_at: datetime | None = None
    lease_expires_at: datetime | None = None
    lease_token: str | None = None
    langsmith_run_id: str | None = None
    queue_id: str | None = None
    skip_reason: str | None = None
    last_error: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


def review_run_id(job_id: str) -> str:
    """Stable LangSmith run UUID for one review job.

    Reused across delivery retries so a crash between run creation and
    queue insertion — or a duplicate delivery attempt — can never produce
    a second remote run for the same feedback event.
    """
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, f"{_REVIEW_RUN_ID_NAMESPACE}:{job_id}"))
