"""Guard parent-feedback review job repository contracts and in-memory double."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Protocol, runtime_checkable
from uuid import uuid4

from echo_v2.domain.guard_parent_feedback_review import (
    REVIEW_JOB_TERMINAL_STATUSES,
    GuardParentFeedbackReviewJob,
)

__all__ = [
    "GuardParentFeedbackReviewJobRepository",
    "InMemoryGuardParentFeedbackReviewJobRepository",
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


@runtime_checkable
class GuardParentFeedbackReviewJobRepository(Protocol):
    """Durable jobs delivering accepted negative feedback to human review."""

    async def enqueue_negative_review(
        self,
        *,
        inbound_message_id: str,
        notification_action_id: str,
        guardian_user_id: str,
        child_user_id: str,
        guard_type: str,
        assessment_id: str | None,
    ) -> None:
        """Idempotently enqueue one review job for a negative feedback click.

        Called inside the same unit-of-work transaction as the feedback
        event insert. ``ON CONFLICT (inbound_message_id) DO NOTHING`` — a
        repeated webhook delivery enqueues nothing, while distinct
        negative clicks (different inbound message IDs) each get their own
        job even when they reference the same assessment.
        """
        ...

    async def claim_due(
        self, *, limit: int = 5, lease_seconds: int = 300
    ) -> list[GuardParentFeedbackReviewJob]:
        """Claim due jobs under a fresh lease (``FOR UPDATE SKIP LOCKED``)."""
        ...

    async def mark_run_created(
        self,
        job_id: str,
        *,
        lease_token: str,
        langsmith_run_id: str,
        queue_id: str,
    ) -> bool:
        """Persist the remote run ID and move to ``queue_pending``.

        Lease-fenced; once this succeeds, retries only re-attempt the
        annotation-queue insertion, never run creation. The lease is kept
        so the claiming worker can finish the queue insertion in the
        same iteration; an expired lease lets another worker reclaim the
        ``queue_pending`` job and resume at the queue stage.
        """
        ...

    async def mark_completed(self, job_id: str, *, lease_token: str) -> bool:
        """Lease-fenced terminal success after queue insertion."""
        ...

    async def skip(self, job_id: str, *, lease_token: str, reason: str) -> bool:
        """Lease-fenced permanent non-delivery (``skip_reason`` records why).

        Used for privacy blocks, missing context/assessment, purged
        feedback (retention fail-closed) and other permanent conditions.
        """
        ...

    async def retry_or_fail(
        self,
        job: GuardParentFeedbackReviewJob,
        *,
        error: str,
        max_attempts: int,
        backoff_seconds: int,
        queue_stage: bool = False,
    ) -> bool:
        """Lease-fenced bounded retry with flat backoff.

        ``queue_stage`` retries only the queue-insertion stage (the run
        already exists). Exhausted attempts become ``failed``.
        """
        ...

    async def expire_before(self, *, cutoff: datetime) -> int:
        """Mark non-terminal jobs older than ``cutoff`` as ``expired``.

        Retention fail-closed: a job whose feedback data has aged out of
        the review retention window must never be uploaded later.
        """
        ...

    async def cleanup_terminal_before(
        self, *, cutoff: datetime, limit: int = 500
    ) -> int:
        """Delete terminal rows older than ``cutoff`` (bounded batches)."""
        ...

    async def stats(self) -> dict[str, int]:
        """Operational counters: jobs by status plus skips by reason."""
        ...


class InMemoryGuardParentFeedbackReviewJobRepository:
    """Process-local implementation for tests."""

    def __init__(self) -> None:
        self._jobs: dict[str, GuardParentFeedbackReviewJob] = {}

    async def enqueue_negative_review(
        self,
        *,
        inbound_message_id: str,
        notification_action_id: str,
        guardian_user_id: str,
        child_user_id: str,
        guard_type: str,
        assessment_id: str | None,
    ) -> None:
        if any(
            job.inbound_message_id == inbound_message_id for job in self._jobs.values()
        ):
            return
        job_id = str(uuid4())
        self._jobs[job_id] = GuardParentFeedbackReviewJob(
            id=job_id,
            inbound_message_id=inbound_message_id,
            notification_action_id=notification_action_id,
            guardian_user_id=guardian_user_id,
            child_user_id=child_user_id,
            guard_type=guard_type,
            assessment_id=assessment_id,
            status="pending",
            next_attempt_at=_now(),
            created_at=_now(),
            updated_at=_now(),
        )

    async def claim_due(
        self, *, limit: int = 5, lease_seconds: int = 300
    ) -> list[GuardParentFeedbackReviewJob]:
        now = _now()
        claimed: list[GuardParentFeedbackReviewJob] = []
        for job in sorted(
            self._jobs.values(), key=lambda j: (j.next_attempt_at or now, j.id)
        ):
            if len(claimed) >= limit:
                break
            if job.status not in ("pending", "queue_pending", "running"):
                continue
            if job.next_attempt_at is not None and job.next_attempt_at > now:
                continue
            if job.lease_expires_at is not None and job.lease_expires_at > now:
                continue
            if job.lease_expires_at is not None and job.lease_expires_at > now:
                continue
            is_queue_stage = job.status == "queue_pending"
            claimed.append(
                GuardParentFeedbackReviewJob(
                    **{
                        **job.__dict__,
                        "status": "running",
                        "lease_token": str(uuid4()),
                        "lease_expires_at": now + timedelta(seconds=lease_seconds),
                        "attempt_count": (
                            job.attempt_count
                            if is_queue_stage
                            else job.attempt_count + 1
                        ),
                        "queue_attempt_count": (
                            job.queue_attempt_count + 1
                            if is_queue_stage
                            else job.queue_attempt_count
                        ),
                    }
                )
            )
            self._jobs[job.id] = claimed[-1]
        return claimed

    def _fenced(
        self, job_id: str, lease_token: str
    ) -> GuardParentFeedbackReviewJob | None:
        job = self._jobs.get(job_id)
        if (
            job is None
            or job.status not in ("running", "queue_pending")
            or job.lease_token != lease_token
            or job.lease_expires_at is None
            or job.lease_expires_at <= _now()
        ):
            return None
        return job

    async def mark_run_created(
        self,
        job_id: str,
        *,
        lease_token: str,
        langsmith_run_id: str,
        queue_id: str,
    ) -> bool:
        job = self._fenced(job_id, lease_token)
        if job is None:
            return False
        self._jobs[job_id] = GuardParentFeedbackReviewJob(
            **{
                **job.__dict__,
                "langsmith_run_id": langsmith_run_id,
                "queue_id": queue_id,
                "status": "queue_pending",
                "next_attempt_at": _now(),
                "updated_at": _now(),
            }
        )
        return True

    async def mark_completed(self, job_id: str, *, lease_token: str) -> bool:
        job = self._fenced(job_id, lease_token)
        if job is None:
            return False
        self._jobs[job_id] = GuardParentFeedbackReviewJob(
            **{
                **job.__dict__,
                "status": "completed",
                "lease_token": None,
                "lease_expires_at": None,
                "last_error": None,
                "updated_at": _now(),
            }
        )
        return True

    async def skip(self, job_id: str, *, lease_token: str, reason: str) -> bool:
        job = self._fenced(job_id, lease_token)
        if job is None:
            return False
        self._jobs[job_id] = GuardParentFeedbackReviewJob(
            **{
                **job.__dict__,
                "status": "skipped",
                "skip_reason": reason,
                "lease_token": None,
                "lease_expires_at": None,
                "updated_at": _now(),
            }
        )
        return True

    async def retry_or_fail(
        self,
        job: GuardParentFeedbackReviewJob,
        *,
        error: str,
        max_attempts: int,
        backoff_seconds: int,
        queue_stage: bool = False,
    ) -> bool:
        current = self._fenced(job.id, job.lease_token or "")
        if current is None:
            return False
        attempts = current.queue_attempt_count if queue_stage else current.attempt_count
        status = "queue_pending" if queue_stage else "pending"
        self._jobs[job.id] = GuardParentFeedbackReviewJob(
            **{
                **current.__dict__,
                "status": status if attempts < max_attempts else "failed",
                "last_error": error[:500],
                "lease_token": None,
                "lease_expires_at": None,
                "next_attempt_at": _now() + timedelta(seconds=backoff_seconds),
                "updated_at": _now(),
            }
        )
        return True

    async def expire_before(self, *, cutoff: datetime) -> int:
        expired = 0
        for job_id, job in list(self._jobs.items()):
            if (
                job.status not in REVIEW_JOB_TERMINAL_STATUSES
                and job.created_at is not None
                and job.created_at < cutoff
            ):
                self._jobs[job_id] = GuardParentFeedbackReviewJob(
                    **{
                        **job.__dict__,
                        "status": "expired",
                        "skip_reason": "retention_expired",
                        "lease_token": None,
                        "lease_expires_at": None,
                        "updated_at": _now(),
                    }
                )
                expired += 1
        return expired

    async def cleanup_terminal_before(
        self, *, cutoff: datetime, limit: int = 500
    ) -> int:
        doomed = [
            job_id
            for job_id, job in self._jobs.items()
            if job.status in REVIEW_JOB_TERMINAL_STATUSES
            and job.created_at is not None
            and job.created_at < cutoff
        ][:limit]
        for job_id in doomed:
            del self._jobs[job_id]
        return len(doomed)

    async def stats(self) -> dict[str, int]:
        counters: dict[str, int] = {}
        for job in self._jobs.values():
            counters[f"status_{job.status}"] = (
                counters.get(f"status_{job.status}", 0) + 1
            )
            if job.status == "skipped" and job.skip_reason:
                key = f"skipped_{job.skip_reason}"
                counters[key] = counters.get(key, 0) + 1
        return counters


_: GuardParentFeedbackReviewJobRepository = (
    InMemoryGuardParentFeedbackReviewJobRepository()
)
