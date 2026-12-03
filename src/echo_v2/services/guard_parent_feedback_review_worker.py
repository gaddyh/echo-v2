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
from collections.abc import Callable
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


class _RunsResource(Protocol):
    """The SmithDB-backed run retrieval surface (async)."""

    async def retrieve(
        self,
        run_id: str,
        *,
        project_id: str,
        selects: Any = None,
        start_time: Any = None,
    ) -> Any: ...


class _AnnotationQueueItemsResource(Protocol):
    """The annotation-queue items API surface (SmithDB-backed).

    ``list`` is declared last: a method named ``list`` shadows the
    builtin in the class-body annotations that follow it.
    """

    async def create(
        self, queue_id: str, *, items: list[dict[str, Any]], **kwargs: Any
    ) -> Any: ...

    async def delete_all(self, queue_id: str, *, item_ids: list[str]) -> Any: ...

    def list(
        self,
        queue_id: str,
        *,
        status: str,
        item_type: str | None = None,
        **kwargs: Any,
    ) -> Any: ...


class _AnnotationQueuesResource(Protocol):
    @property
    def items(self) -> _AnnotationQueueItemsResource: ...


class ReviewLangSmithClient(Protocol):
    """The narrow LangSmith client surface the review worker needs.

    Run retrieval and queue insertion use the SmithDB-backed APIs
    (``client.runs.retrieve``, ``client.annotation_queues.items.*``) —
    the legacy ``read_run`` / annotation-queue run endpoints are
    deprecated. ``create_run`` and ``read_project`` remain sync direct
    ``Client`` methods (not deprecated).
    """

    def create_run(
        self, name: str, inputs: dict[str, Any], run_type: str, **kwargs: Any
    ) -> None: ...

    def read_project(self, project_name: str) -> Any: ...

    @property
    def runs(self) -> _RunsResource: ...

    @property
    def annotation_queues(self) -> _AnnotationQueuesResource: ...


async def remove_review_from_queue(
    client: ReviewLangSmithClient, *, queue_id: str, run_id: str
) -> int:
    """Authorized deletion path: remove the queue items for one review run.

    The items API deletes by item ID, so the items referencing the run are
    resolved first (across every review status) and then removed. This
    removes the run from reviewer workflows ONLY — it does NOT delete the
    underlying run or its sensitive data; full removal still requires
    deleting the review project or a workspace retention policy.

    Returns the number of removed queue items.
    """
    item_ids: list[str] = []
    for status in ("needs_my_review", "needs_others_review", "archived"):
        async for item in client.annotation_queues.items.list(
            queue_id, status=status, item_type="RUN"
        ):
            if str(getattr(item, "run_id", "") or "") == run_id:
                item_ids.append(str(item.id))
    if item_ids:
        await client.annotation_queues.items.delete_all(queue_id, item_ids=item_ids)
    return len(item_ids)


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
            # Resolve the review project eagerly — the SmithDB-backed
            # retrieve and queue-item APIs address runs by project UUID.
            # On the very first review the project does not exist yet;
            # resolution returns None and the run creation below creates
            # the project implicitly.
            project_id = await self._resolve_project_id(client)
            # 4. Create (or recover) the review run — idempotent.
            if job.langsmith_run_id is None:
                run_id, start_time = await self._ensure_run(
                    client, job=job, payload=payload, project_id=project_id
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
        project_id: str | None,
    ) -> tuple[str, datetime]:
        """Create the explicit review run with a stable identity.

        Returns ``(run_id, start_time)``. The run ID is deterministic per
        job, so a crash between run creation and the queue insertion (or
        a duplicate delivery attempt) can never produce a second run.
        When the project is not resolvable yet (the very first review),
        no prior run can exist and the existence check is skipped —
        ``create_run`` creates the project implicitly.
        """
        run_id = review_run_id(job.id)
        if project_id is not None:
            existing = await _retrieve_run_quietly(
                client, run_id=run_id, project_id=project_id
            )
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
        project_id = await self._resolve_project_id(client)
        if project_id is None:
            # The review run exists only inside its project; the items
            # API addresses it by project UUID. Retryable — the project
            # becomes resolvable once the run creation is indexed.
            raise RuntimeError("review project uuid not resolvable")
        if start_time is None:
            run = await client.runs.retrieve(
                run_id,
                project_id=project_id,
                selects=["ID", "START_TIME"],
            )
            start_time = _as_utc(getattr(run, "start_time", None) or self._clock())
        await client.annotation_queues.items.create(
            self._queue_id,
            items=[
                {
                    "item_type": "RUN",
                    "run_id": run_id,
                    "project_id": project_id,
                    "start_time": _iso(start_time),
                }
            ],
        )

    async def _resolve_project_id(self, client: ReviewLangSmithClient) -> str | None:
        """Resolve the review project UUID, or ``None`` when it does not exist.

        ``read_project`` is a direct ``Client`` method and keeps raising
        the legacy not-found exception; a missing project (the very
        first review) is not an error — ``create_run`` creates it. Only
        successful resolutions are cached.
        """
        if self._project_id is None:
            from langsmith.utils import LangSmithNotFoundError

            try:
                project = await asyncio.to_thread(
                    client.read_project, project_name=self._project_name
                )
            except LangSmithNotFoundError:
                return None
            self._project_id = str(project.id)
        return self._project_id


async def _retrieve_run_quietly(
    client: ReviewLangSmithClient, *, run_id: str, project_id: str
) -> Any:
    """Retrieve a run; ``None`` only when it does not exist (yet).

    The SmithDB-backed methods raise the new ``langsmith.NotFoundError``.
    Anything else (outage, auth failure) propagates so the job retries
    with backoff instead of blindly re-creating the run.
    """
    from langsmith import NotFoundError

    try:
        return await client.runs.retrieve(
            run_id, project_id=project_id, selects=["ID", "START_TIME"]
        )
    except NotFoundError:
        return None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _iso(value: datetime) -> str:
    """RFC3339 form for the queue-item lookup keys."""
    return _as_utc(value).isoformat()
