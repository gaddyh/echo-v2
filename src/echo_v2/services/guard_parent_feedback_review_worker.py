"""Durable delivery of Guard parent-feedback reviews to LangSmith.

One dedicated worker loop claims review jobs (lease + ``FOR UPDATE SKIP
LOCKED`` — the Guard judge-outbox pattern), recovers the original
assessment context, applies the privacy gates, and creates ONE explicit
LangSmith review run per eligible negative feedback event, then adds it
to the dedicated annotation queue. Works with ``LANGSMITH_TRACING=false``
— runs are created explicitly, never via production tracing, and no LLM
is invoked.

Failure isolation: a LangSmith outage (or a disabled/misconfigured
queue) never touches the WhatsApp webhook path — feedback is persisted
first and delivered asynchronously. Upload eligibility fails closed:
purged feedback, expired retention windows, or a missing assessment skip
the job permanently with an operational reason instead of sending data
to an external platform.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, cast

from echo_v2.domain.guard_parent_feedback_review import (
    GuardParentFeedbackReviewJob,
    review_run_id,
)
from echo_v2.persistence.guard_parent_feedback_repositories import (
    GuardParentFeedbackRepository,
)
from echo_v2.persistence.guard_parent_feedback_review_repositories import (
    GuardParentFeedbackReviewJobRepository,
)
from echo_v2.persistence.scheduled_actions import ScheduledActionRepository
from echo_v2.services.guard_parent_feedback_review_payload import (
    GuardFeedbackReviewContextResolver,
    GuardType,
    ReviewNotificationView,
    build_review_run_payload,
)

__all__ = [
    "GuardParentFeedbackReviewRetentionSweeper",
    "GuardParentFeedbackReviewWorker",
    "ReviewLangSmithClient",
    "remove_review_from_queue",
]

_logger = logging.getLogger("echo_v2.services.guard_parent_feedback_review")

REVIEW_RUN_NAME = "guard-parent-feedback-review"
REVIEW_RUN_TYPE = "chain"

_MAX_ATTEMPTS = 3
_QUEUE_STAGE_MAX_ATTEMPTS = 5
_BACKOFF_SECONDS = 30
_RETENTION_SWEEP_INTERVAL_SECONDS = 3600.0


class ReviewLangSmithClient(Protocol):
    """The narrow LangSmith client surface the review worker needs."""

    def read_run(self, run_id: str, load_child_runs: bool = False) -> Any: ...

    def create_run(
        self, name: str, inputs: dict[str, Any], run_type: str, **kwargs: Any
    ) -> None: ...

    def read_project(self, project_name: str) -> Any: ...

    def add_runs_to_annotation_queue(
        self,
        queue_id: str,
        *,
        runs: Sequence[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> None: ...

    def delete_run_from_annotation_queue(
        self, queue_id: str, *, run_id: str
    ) -> None: ...


def remove_review_from_queue(
    client: ReviewLangSmithClient, *, queue_id: str, run_id: str
) -> None:
    """Authorized deletion path: remove one review run from the queue.

    The installed LangSmith SDK (0.13.0) has no per-run deletion API —
    runs are removed from annotation queues here; full removal of the
    review data additionally requires deleting the review project
    (``client.delete_project``) or a workspace retention policy.
    """
    client.delete_run_from_annotation_queue(queue_id, run_id=run_id)


class GuardParentFeedbackReviewRetentionSweeper:
    """Retention-only loop for review jobs (no LangSmith client needed).

    Runs independently of the delivery flag so stale review jobs are
    always expired and terminal rows deleted on schedule — a privacy
    requirement, not an operational nicety.
    """

    def __init__(
        self,
        *,
        jobs: GuardParentFeedbackReviewJobRepository,
        feedback_retention_days: int,
        review_retention_days: int,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._jobs = jobs
        self._feedback_retention_days = feedback_retention_days
        self._review_retention_days = review_retention_days
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def sweep_once(self) -> int:
        now = self._clock()
        expired = await self._jobs.expire_before(
            cutoff=now - timedelta(days=self._feedback_retention_days)
        )
        deleted = await self._jobs.cleanup_terminal_before(
            cutoff=now - timedelta(days=self._review_retention_days)
        )
        if expired or deleted:
            _logger.info(
                "guard parent feedback review retention expired=%d deleted=%d",
                expired,
                deleted,
            )
        return expired + deleted

    async def run_loop(self) -> None:  # pragma: no cover
        while True:
            try:
                await self.sweep_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("guard parent feedback review retention failed")
            await asyncio.sleep(_RETENTION_SWEEP_INTERVAL_SECONDS)


class GuardParentFeedbackReviewWorker:
    """Deliver accepted negative parent feedback to human review."""

    def __init__(
        self,
        *,
        jobs: GuardParentFeedbackReviewJobRepository,
        actions: ScheduledActionRepository,
        feedback: GuardParentFeedbackRepository,
        context_resolver: GuardFeedbackReviewContextResolver,
        langsmith_client_factory: Callable[[], ReviewLangSmithClient],
        queue_id: str,
        project_name: str,
        feedback_retention_days: int,
        review_retention_days: int,
        poll_interval_seconds: float = 30.0,
        max_attempts: int = _MAX_ATTEMPTS,
        queue_stage_max_attempts: int = _QUEUE_STAGE_MAX_ATTEMPTS,
        backoff_seconds: int = _BACKOFF_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._jobs = jobs
        self._actions = actions
        self._feedback = feedback
        self._resolver = context_resolver
        self._client_factory = langsmith_client_factory
        self._queue_id = queue_id
        self._project_name = project_name
        self._feedback_retention_days = feedback_retention_days
        self._review_retention_days = review_retention_days
        self._poll_interval_seconds = poll_interval_seconds
        self._max_attempts = max_attempts
        self._queue_stage_max_attempts = queue_stage_max_attempts
        self._backoff_seconds = backoff_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._project_id: str | None = None
        self._retention_sweeper = GuardParentFeedbackReviewRetentionSweeper(
            jobs=jobs,
            feedback_retention_days=feedback_retention_days,
            review_retention_days=review_retention_days,
            clock=clock,
        )

    # --- loops --------------------------------------------------------------

    async def run_loop(self) -> None:  # pragma: no cover
        while True:
            try:
                processed = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("guard parent feedback review worker failed")
                processed = False
            if not processed:
                await asyncio.sleep(self._poll_interval_seconds)

    async def run_retention_loop(self) -> None:  # pragma: no cover
        """Retention sweep (delegates to the shared sweeper)."""
        await self._retention_sweeper.run_loop()

    async def run_once(self) -> bool:
        """Claim and deliver up to one due review job. Returns handled."""
        jobs = await self._jobs.claim_due(limit=1)
        for job in jobs:
            try:
                await self._deliver(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _logger.exception(
                    "guard parent feedback review delivery failed job_id=%s",
                    job.id,
                )
                await self._jobs.retry_or_fail(
                    job,
                    error=type(exc).__name__,
                    max_attempts=self._max_attempts,
                    backoff_seconds=self._backoff_seconds,
                )
        return bool(jobs)

    async def cleanup_expired(self) -> int:
        """Retention: expire stale non-terminal jobs, delete old terminal rows."""
        return await self._retention_sweeper.sweep_once()

    async def stats(self) -> dict[str, int]:
        return await self._jobs.stats()

    # --- delivery -----------------------------------------------------------

    async def _deliver(self, job: GuardParentFeedbackReviewJob) -> None:
        if job.guard_type not in ("security", "exposure"):
            await self._skip(job, reason=f"unknown_guard_type_{job.guard_type}")
            return
        # 1. Resolve the notification and the feedback state.
        action = await self._actions.get(job.notification_action_id)
        if action is None:
            await self._skip(job, reason="notification_missing")
            return
        feedback = await self._feedback.get(
            notification_action_id=job.notification_action_id,
            guardian_user_id=job.guardian_user_id,
        )
        if feedback is None:
            # The feedback row was purged by retention cleanup or account
            # deletion — the authorization basis for the upload is gone.
            # Privacy fail-closed: never upload.
            await self._skip(job, reason="feedback_purged")
            return
        base = action.executed_at or action.created_at
        if base is None or self._clock() > base + timedelta(
            days=self._feedback_retention_days
        ):
            await self._skip(job, reason="retention_expired")
            return

        # 2. Recover the original assessment context (no LLM calls).
        guard_type = cast("GuardType", job.guard_type)
        context = await self._resolver.resolve(
            guard_type=guard_type,
            assessment_id=job.assessment_id,
            child_user_id=job.child_user_id,
        )
        if context is None:
            await self._skip(job, reason="assessment_missing")
            return

        # 3. Sanitized review payload.
        template = action.payload.get("template") or {}
        notification = ReviewNotificationView(
            template_name=str(template.get("name", "")),
            language=str(template.get("language", "")),
            selected_template=(
                str(action.payload["selected_template"])
                if action.payload.get("selected_template")
                else None
            ),
            body_params=tuple(str(p) for p in template.get("body_params", [])),
            sent_at=action.executed_at,
        )
        payload = build_review_run_payload(
            context=context,
            guard_type=guard_type,
            notification=notification,
            feedback=feedback,
            triggering_rating="not_helpful",
            job_created_at=job.created_at,
        )

        client = self._client_factory()
        run_exists = job.langsmith_run_id is not None
        try:
            # 4. Create (or recover) the review run — idempotent.
            if job.langsmith_run_id is None:
                run_id, start_time = await self._ensure_run(
                    client, job=job, payload=payload
                )
                created = await self._jobs.mark_run_created(
                    job.id,
                    lease_token=job.lease_token or "",
                    langsmith_run_id=run_id,
                    queue_id=self._queue_id,
                )
                if not created:
                    _logger.warning(
                        "guard parent feedback review lost lease job_id=%s", job.id
                    )
                    return
                run_exists = True
            else:
                run_id = job.langsmith_run_id
                start_time = None

            # 5. Add the run to the annotation queue.
            await self._add_to_queue(client, run_id=run_id, start_time=start_time)
            completed = await self._jobs.mark_completed(
                job.id, lease_token=job.lease_token or ""
            )
            if completed:
                _logger.info(
                    "guard parent feedback review enqueued job_id=%s run_id=%s",
                    job.id,
                    run_id,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            queue_stage = run_exists
            _logger.exception(
                "guard parent feedback review upload failed job_id=%s queue_stage=%s",
                job.id,
                queue_stage,
            )
            await self._jobs.retry_or_fail(
                job,
                error=type(exc).__name__,
                max_attempts=(
                    self._queue_stage_max_attempts
                    if queue_stage
                    else self._max_attempts
                ),
                backoff_seconds=self._backoff_seconds,
                queue_stage=queue_stage,
            )

    async def _skip(self, job: GuardParentFeedbackReviewJob, *, reason: str) -> None:
        skipped = await self._jobs.skip(
            job.id, lease_token=job.lease_token or "", reason=reason
        )
        if skipped:
            _logger.info(
                "guard parent feedback review skipped job_id=%s reason=%s",
                job.id,
                reason,
            )

    async def _ensure_run(
        self,
        client: ReviewLangSmithClient,
        *,
        job: GuardParentFeedbackReviewJob,
        payload: dict[str, dict[str, Any]],
    ) -> tuple[str, datetime]:
        """Create the explicit review run with a stable identity.

        Returns ``(run_id, start_time)``. The run ID is deterministic per
        job, so a crash between run creation and the queue insertion (or
        a duplicate delivery attempt) can never produce a second run.
        """
        run_id = review_run_id(job.id)
        existing = await asyncio.to_thread(_read_run_quietly, client, run_id)
        if existing is not None:
            start = getattr(existing, "start_time", None) or self._clock()
            return run_id, _as_utc(start)
        start_time = self._clock()
        await asyncio.to_thread(
            client.create_run,
            REVIEW_RUN_NAME,
            payload["inputs"],
            REVIEW_RUN_TYPE,
            id=run_id,
            outputs=payload["outputs"],
            project_name=self._project_name,
            start_time=start_time,
            end_time=start_time,
            extra={"metadata": payload["metadata"]},
        )
        return run_id, start_time

    async def _add_to_queue(
        self,
        client: ReviewLangSmithClient,
        *,
        run_id: str,
        start_time: datetime | None,
    ) -> None:
        session_id = await self._resolve_project_id(client)
        if start_time is None:
            run = await asyncio.to_thread(client.read_run, run_id)
            start_time = _as_utc(getattr(run, "start_time", None) or self._clock())
        await asyncio.to_thread(
            client.add_runs_to_annotation_queue,
            self._queue_id,
            runs=[
                {
                    "run_id": run_id,
                    "session_id": session_id,
                    "start_time": start_time,
                }
            ],
        )

    async def _resolve_project_id(self, client: ReviewLangSmithClient) -> str:
        if self._project_id is None:
            project = await asyncio.to_thread(
                client.read_project, project_name=self._project_name
            )
            self._project_id = str(project.id)
        return self._project_id


def _read_run_quietly(client: ReviewLangSmithClient, run_id: str) -> Any:
    """Read a run; ``None`` only when it does not exist (yet).

    Anything else (outage, auth failure) propagates so the job retries
    with backoff instead of blindly re-creating the run.
    """
    from langsmith.utils import LangSmithNotFoundError

    try:
        return client.read_run(run_id)
    except LangSmithNotFoundError:
        return None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value
