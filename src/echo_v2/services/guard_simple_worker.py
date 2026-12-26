"""Live Baseline B worker using the existing Guard activity queue."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Literal, Protocol

from echo_v2.domain.guard import GuardChatState
from echo_v2.domain.guard_exposure import ExposureAssessment
from echo_v2.domain.guard_judge_evaluation import (
    GuardJudgeEvaluation,
    GuardJudgeJobPayload,
    GuardJudgeOutboxJob,
    GuardJudgeVerdict,
)
from echo_v2.domain.guard_newsletter import NewsletterAssessment
from echo_v2.domain.guard_simple import SafetyAssessment, SimpleConversation
from echo_v2.domain.pipeline_event import PipelineEvent
from echo_v2.observability.tracing import tracing_client
from echo_v2.persistence.guard_chat_lock import GuardChatLock
from echo_v2.persistence.guard_exposure_repositories import (
    GuardExposureAssessmentRepository,
)
from echo_v2.persistence.guard_judge_evaluations import GuardJudgeEvaluationRepository
from echo_v2.persistence.guard_repositories import GuardChatStateRepository
from echo_v2.persistence.guard_simple_repositories import (
    GuardAnalysisContextConflictError,
    GuardSimpleAssessmentCommitRepository,
)
from echo_v2.persistence.pipeline_events import PipelineEventRepository
from echo_v2.services.guard_cognitive_judge import (
    CognitiveJudge,
    CognitiveJudgeEvaluation,
)
from echo_v2.services.guard_conversation_payload import serialize_production_input
from echo_v2.services.guard_judge import GuardJudge
from echo_v2.services.guard_newsletter_processor import (
    GuardNewsletterPreparedAnalysis,
    GuardNewsletterProcessor,
)
from echo_v2.services.guard_newsletter_v2 import (
    GuardNewsletterV2Processor,
    NewsletterV2PreparedAnalysis,
)
from echo_v2.services.guard_simple_processor import (
    GuardSimplePreparedAnalysis,
    GuardSimpleProcessor,
)
from echo_v2.services.guard_universal_analyzer import UNIVERSAL_GUARD_PROMPT
from echo_v2.services.guard_universal_processor import (
    GuardUniversalPreparedAnalysis,
    GuardUniversalProcessor,
    GuardUniversalSkippedAnalysis,
)

_logger = logging.getLogger("echo_v2.services.guard_simple_worker")

# Fixed backoff for chats whose analysis failed: a persistently failing chat
# keeps its original past-due schedule and would otherwise occupy the head
# of every list_due poll (ORDER BY next_analysis_at, LIMIT n), starving
# healthy chats. Retries continue at this cadence.
_FAILURE_RETRY_SECONDS = 300.0


def _cognitive_shadow_event_metadata(diagnostics: dict[str, Any]) -> dict[str, Any]:
    """Dimension-level shadow-evaluation fields for the completion event.

    Present only for ``cognitive_shadow`` batches — the cognitive run is
    evaluation telemetry and never affects the authoritative decision.
    """
    shadow = diagnostics.get("cognitive_shadow")
    if not isinstance(shadow, dict):
        return {}
    return {
        "cognitive_shadow_status": shadow.get("status"),
        "cognitive_shadow_policy_decision": shadow.get("policy_decision"),
        "cognitive_shadow_parent_should_know": shadow.get("parent_should_know"),
        "cognitive_shadow_failure_code": shadow.get("failure_code"),
    }


@asynccontextmanager
async def _always_acquired() -> AsyncIterator[bool]:
    yield True


def _observed_edit_revisions(
    conversation: SimpleConversation,
) -> dict[str, datetime | None]:
    """The per-message ``edited_at`` values the analysis READ with the
    batch — the checkpoint's edit fence, over EVERY message the
    analysis consumed.

    The fence covers the pending selection AND the previously-processed
    context window (the analyzer consumed both): the analysis commit
    marks the pending messages processed only when every observed
    message's current ``edited_at`` still equals the observed value — a
    message edited after the analysis read it (a concurrent edit
    application cleared ``guard_processed_at`` and rewrote the text)
    fails the fence, the whole outcome rolls back and the retry
    re-analyzes the edited content — an edit is never incorrectly
    checkpointed as analyzed, and no assessment built on stale context
    is ever persisted. Normal message ingestion never touches
    ``edited_at``, so concurrent ingestion stays unaffected.
    """
    return {message.id: message.edited_at for message in conversation.messages}


class ChildNameResolver(Protocol):
    async def get_user_info_by_id(
        self, user_id: str
    ) -> tuple[str, str | None] | None: ...


class ParentAttentionDelivery(Protocol):
    async def evaluate_committed(
        self, *, assessment: SafetyAssessment, assessment_id: str
    ) -> str: ...

    async def reconcile_pending(self, *, limit: int) -> int: ...

    async def mark_evaluation_failed(
        self, *, assessment_id: str, error: str
    ) -> None: ...


class ExposureDelivery(Protocol):
    async def cancel_overlapping_security(
        self, assessment: SafetyAssessment
    ) -> int: ...

    async def evaluate_committed(
        self,
        *,
        assessment: ExposureAssessment,
        assessment_id: str,
        security_assessment: SafetyAssessment | None = None,
    ) -> str: ...

    async def reconcile_pending(self, *, limit: int) -> int: ...

    async def mark_evaluation_failed(
        self, *, assessment_id: str, error: str
    ) -> None: ...


class IncidentEvaluator(Protocol):
    async def evaluate_security(
        self, *, assessment: SafetyAssessment, assessment_id: str
    ) -> str: ...

    async def evaluate_exposure(
        self,
        *,
        assessment: ExposureAssessment,
        assessment_id: str,
        security_assessment: SafetyAssessment | None = None,
    ) -> str: ...

    async def evaluate_newsletter(
        self, *, assessment: NewsletterAssessment, assessment_id: str
    ) -> str: ...

    async def reconcile_pending(self, *, limit: int) -> int: ...

    async def mark_evaluation_failed(
        self, *, assessment_id: str, error: str
    ) -> None: ...


class GuardSimpleAnalysisWorker:
    def __init__(
        self,
        *,
        state_repo: GuardChatStateRepository,
        processor: GuardSimpleProcessor | None = None,
        commit_repo: GuardSimpleAssessmentCommitRepository,
        users: ChildNameResolver,
        exposure_repo: GuardExposureAssessmentRepository | None = None,
        delivery: ParentAttentionDelivery | None = None,
        exposure_delivery: ExposureDelivery | None = None,
        incident_evaluator: IncidentEvaluator | None = None,
        poll_interval_seconds: float = 10.0,
        analysis_concurrency: int = 1,
        excluded_chat_ids: frozenset[str] = frozenset(),
        pipeline_events: PipelineEventRepository | None = None,
        security_judge: GuardJudge | None = None,
        exposure_judge: GuardJudge | None = None,
        newsletter_judge: GuardJudge | None = None,
        cognitive_judge: CognitiveJudge | None = None,
        security_judge_sample_rate: float = 1.0,
        exposure_judge_sample_rate: float = 1.0,
        newsletter_judge_sample_rate: float = 1.0,
        cognitive_judge_sample_rate: float = 1.0,
        random_audit_sample_rate: float = 0.05,
        potential_missed_queue_id: str = "",
        disagreement_queue_id: str = "",
        random_audit_queue_id: str = "",
        langsmith_project_id: str = "",
        judge_evaluations: GuardJudgeEvaluationRepository | None = None,
        daily_cost_limit_usd: float | None = 10.0,
        judge_job_lease_seconds: int = 300,
        judge_retention_days: int = 30,
        chat_lock: GuardChatLock | None = None,
        newsletter_processor: GuardNewsletterProcessor | None = None,
        newsletter_v2_processor: GuardNewsletterV2Processor | None = None,
        universal_processor: GuardUniversalProcessor | None = None,
    ) -> None:
        self._state = state_repo
        self._processor = processor
        self._commit = commit_repo
        self._exposure = exposure_repo
        self._users = users
        self._delivery = delivery
        self._exposure_delivery = exposure_delivery
        self._incident_evaluator = incident_evaluator
        self._poll_interval = poll_interval_seconds
        if analysis_concurrency < 1:
            raise ValueError("analysis_concurrency must be at least 1")
        if analysis_concurrency > 1 and chat_lock is None:
            raise ValueError("concurrent Guard analysis requires a per-chat lock")
        self._analysis_concurrency = analysis_concurrency
        self._analysis_slots = asyncio.Semaphore(analysis_concurrency)
        self._excluded = excluded_chat_ids
        self._pipeline_events = pipeline_events
        self._chat_lock = chat_lock
        # Newsletter routing: ``newsletter_processor=None`` (feature off)
        # keeps this worker byte-identical to the pre-newsletter behavior —
        # the routing branch is never taken and newsletters stay on the
        # Security path exactly as before.
        self._newsletter_processor = newsletter_processor
        # Newsletter V2 routing: ``newsletter_v2_processor=None`` (feature
        # off, GUARD_NEWSLETTER_ANALYZER_V2_ENABLED=false) keeps this
        # worker byte-identical — the branch below is never taken. When
        # wired, V2 REPLACES the v1 newsletter arm for @newsletter chats
        # (per-post decisions through the pinned GuardMyTeen runtime).
        self._newsletter_v2_processor = newsletter_v2_processor
        # Universal mode: wired ONLY when GUARD_ANALYSIS_MODE=universal —
        # None keeps the legacy Security/Exposure path exactly as before,
        # and mutual exclusion is by construction (the legacy analyzers are
        # not instantiated in universal mode).
        self._universal_processor = universal_processor
        if processor is None and universal_processor is None:
            raise ValueError("The worker requires a legacy or universal processor")
        for rate in (
            security_judge_sample_rate,
            exposure_judge_sample_rate,
            newsletter_judge_sample_rate,
            cognitive_judge_sample_rate,
            random_audit_sample_rate,
        ):
            if not 0.0 <= rate <= 1.0:
                raise ValueError("judge sample rates must be between 0 and 1")
        self._security_judge = security_judge
        self._exposure_judge = exposure_judge
        self._newsletter_judge = newsletter_judge
        # The situation-level Cognitive Judge (guard_type='cognitive'):
        # None keeps cognitive batches unjudged exactly as before.
        self._cognitive_judge = cognitive_judge
        self._security_judge_sample_rate = security_judge_sample_rate
        self._exposure_judge_sample_rate = exposure_judge_sample_rate
        self._newsletter_judge_sample_rate = newsletter_judge_sample_rate
        self._cognitive_judge_sample_rate = cognitive_judge_sample_rate
        self._random_audit_sample_rate = random_audit_sample_rate
        self._potential_missed_queue_id = potential_missed_queue_id
        self._disagreement_queue_id = disagreement_queue_id
        self._random_audit_queue_id = random_audit_queue_id
        if daily_cost_limit_usd is not None and daily_cost_limit_usd < 0:
            raise ValueError("daily_cost_limit_usd must be non-negative")
        if judge_job_lease_seconds <= 0:
            raise ValueError("judge_job_lease_seconds must be positive")
        if judge_retention_days < 1:
            raise ValueError("judge_retention_days must be positive")
        self._judge_retention_days = judge_retention_days
        self._last_judge_retention_sweep: datetime | None = None
        self._langsmith_project_id = langsmith_project_id
        self._judge_evaluations = judge_evaluations
        self._judge_job_lease_seconds = judge_job_lease_seconds
        self._daily_cost_limit = (
            Decimal(str(daily_cost_limit_usd))
            if daily_cost_limit_usd is not None
            else None
        )
        self._judge_call_semaphore = asyncio.Semaphore(1)
        self._judge_tasks: set[asyncio.Task[None]] = set()
        # Chats whose latest analysis hit the context revision fence and
        # were rejected atomically (in-process telemetry state only): the
        # edit's own re-arm owns the retry schedule, and the next
        # successful commit for one of these chats is recorded as a
        # reanalysis-after-conflict (successful reanalysis observability).
        # Best-effort enrichment — lost on restart, never a guarantee.
        self._reanalysis_followup: set[tuple[str, str]] = set()

    async def _record_event(self, event: PipelineEvent) -> None:
        """Best-effort analysis telemetry; never breaks the worker loop."""
        if self._pipeline_events is None:
            return
        try:
            await self._pipeline_events.record(event)
        except Exception:
            _logger.exception(
                "guard analysis telemetry failed event_name=%s", event.event_name
            )

    def _pop_reanalysis_followup(self, child_user_id: str, chat_id: str) -> bool:
        """Whether this chat's previous analysis hit the revision fence.

        Check-and-discard: the flag set by the context-conflict handler
        marks that the chat's last analysis was rejected atomically, so
        this successful commit IS the reanalysis with the updated
        context — recorded as ``reanalysis_after_edit_conflict`` on the
        completion event (successful-reanalysis observability).
        """
        key = (child_user_id, chat_id)
        if key not in self._reanalysis_followup:
            return False
        self._reanalysis_followup.discard(key)
        return True

    def set_delivery(self, delivery: ParentAttentionDelivery) -> None:
        self._delivery = delivery

    def set_exposure_delivery(self, delivery: ExposureDelivery) -> None:
        self._exposure_delivery = delivery

    def set_incident_evaluator(self, evaluator: IncidentEvaluator) -> None:
        self._incident_evaluator = evaluator

    async def _process_due_chat(self, chat: GuardChatState) -> None:
        """Own one slot through the existing per-chat lock, commit and retry."""
        if chat.chat_id in self._excluded:
            return
        async with self._analysis_slots:
            try:
                await self._process(chat)
            except asyncio.CancelledError:
                raise
            except GuardAnalysisContextConflictError:
                # An EXPECTED concurrency conflict (a message the
                # analysis consumed — pending or context — was edited
                # while the batch was in flight), not a technical
                # failure: the commit already rejected the obsolete
                # outcome atomically (no assessment rows, no judge
                # jobs, no notifications), so nothing here needs the
                # failure backoff. The edit's own re-arm owns the
                # retry schedule; the next successful analysis of this
                # chat is recorded as a reanalysis-after-conflict.
                self._reanalysis_followup.add((chat.child_user_id, chat.chat_id))
                await self._record_event(
                    PipelineEvent(
                        event_name="guard.analysis.stale_context",
                        pipeline="guard_analysis",
                        status="conflict",
                        user_id_hash=chat.child_user_id,
                        chat_id_hash=chat.chat_id,
                        metadata={
                            "retry_owner": "edit_rearm",
                            "activity_version_at_conflict": chat.activity_version,
                        },
                    )
                )
                _logger.info(
                    "guard analysis rejected on context revision conflict "
                    "child_user_id=%s chat_id=%s version=%d — will re-analyze "
                    "with the updated context",
                    chat.child_user_id,
                    chat.chat_id,
                    chat.activity_version,
                )
            except Exception:
                _logger.exception(
                    "error processing Baseline B chat %s/%s",
                    chat.child_user_id,
                    chat.chat_id,
                )
                await self._defer_failed_chat(chat)

    async def run_once(self, *, limit: int = 20) -> bool:
        due = await self._state.list_due(datetime.now(timezone.utc), limit=limit)
        if due:
            _logger.info("guard simple poll due_count=%d limit=%d", len(due), limit)
        touched = bool(due)
        if self._analysis_concurrency == 1:
            # Preserve the original serial operation and ordering by default.
            for chat in due:
                await self._process_due_chat(chat)
        else:
            tasks = [asyncio.create_task(self._process_due_chat(chat)) for chat in due]
            try:
                await asyncio.gather(*tasks)
            finally:
                # gather propagates a child's cancellation without necessarily
                # cancelling its siblings. Do not leave work running after
                # run_once exits (including shutdown while waiting for slots).
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        if self._incident_evaluator is not None:
            # Incident Tracker is active — skip legacy reconciliation to avoid
            # duplicate alerts from the old evidence-diff delivery path.
            # Operators must drain pending legacy delivery records before
            # enabling the tracker (see AGENTS.md cutover policy).
            recovered = await self._incident_evaluator.reconcile_pending(limit=limit)
            touched = touched or recovered > 0
        else:
            if self._delivery is not None:
                recovered = await self._delivery.reconcile_pending(limit=limit)
                touched = touched or recovered > 0
            if self._exposure_delivery is not None:
                recovered = await self._exposure_delivery.reconcile_pending(limit=limit)
                touched = touched or recovered > 0
        dispatched = await self._dispatch_judge_jobs()
        return touched or dispatched

    async def run_loop(self) -> None:  # pragma: no cover - lifecycle loop
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("Baseline B worker loop error")
            await asyncio.sleep(self._poll_interval)

    async def _defer_failed_chat(self, chat: GuardChatState) -> None:
        """Best-effort failure backoff so a persistently failing chat cannot
        starve the poll queue. Reuses the existing scheduling mechanism;
        retries continue at the fixed cadence."""
        now = datetime.now(timezone.utc)
        try:
            deferred = await self._state.defer_analysis(
                chat.child_user_id,
                chat.chat_id,
                chat.activity_version,
                retry_at=now + timedelta(seconds=_FAILURE_RETRY_SECONDS),
                reason="analysis_failure_backoff",
                analyzed_at=now,
            )
            if deferred:
                _logger.info(
                    "guard simple failure backoff child_user_id=%s chat_id=%s "
                    "retry_in_seconds=%s",
                    chat.child_user_id,
                    chat.chat_id,
                    _FAILURE_RETRY_SECONDS,
                )
        except Exception:
            _logger.exception(
                "failed to defer failing chat %s/%s",
                chat.child_user_id,
                chat.chat_id,
            )

    async def _process(self, chat: GuardChatState) -> str:
        user_info = await self._users.get_user_info_by_id(chat.child_user_id)
        child_name = user_info[1] if user_info and user_info[1] else ""
        _logger.info(
            "guard simple analysis start child_user_id=%s chat_id=%s version=%d",
            chat.child_user_id,
            chat.chat_id,
            chat.activity_version,
        )
        started = time.perf_counter()
        lock = (
            self._chat_lock.try_acquire(
                child_user_id=chat.child_user_id, chat_id=chat.chat_id
            )
            if self._chat_lock is not None
            else _always_acquired()
        )
        async with lock as acquired:
            if not acquired:
                _logger.info(
                    "guard analysis lock busy child_user_id=%s chat_id=%s",
                    chat.child_user_id,
                    chat.chat_id,
                )
                await self._record_event(
                    PipelineEvent(
                        event_name="guard.analysis.lock_busy",
                        pipeline="guard_analysis",
                        status="skipped",
                        user_id_hash=chat.child_user_id,
                        chat_id_hash=chat.chat_id,
                    )
                )
                return "locked"
            return await self._process_locked(chat, child_name, started)

    async def _process_locked(
        self, chat: GuardChatState, child_name: str, started: float
    ) -> str:
        if not chat.connection_id:
            raise ValueError("Baseline B chat has no monitored connection")
        # Newsletter routing: a deterministic JID-suffix branch, taken only
        # when the feature is on (a newsletter processor is wired). The
        # newsletter analyzer REPLACES the Security analysis for channels —
        # it never runs alongside it.
        if self._newsletter_v2_processor is not None and chat.chat_id.endswith(
            "@newsletter"
        ):
            return await self._process_newsletter_v2_locked(chat, child_name, started)
        if self._newsletter_processor is not None and chat.chat_id.endswith(
            "@newsletter"
        ):
            return await self._process_newsletter_locked(chat, child_name, started)
        if self._universal_processor is not None:
            return await self._process_universal_locked(chat, child_name, started)
        assert self._processor is not None
        prepared: GuardSimplePreparedAnalysis | None = None
        try:
            prepared = await self._processor.process_with_context(
                child_user_id=chat.child_user_id,
                connection_id=chat.connection_id,
                chat_id=chat.chat_id,
                child_name=child_name,
                include_exposure=self._exposure is not None and chat.is_group,
                target_version=chat.activity_version,
                chat_name=chat.chat_name,
            )
            if prepared is None:
                drained = await self._commit.drain_if_no_pending(
                    chat.child_user_id,
                    chat.chat_id,
                    analyzed_at=datetime.now(timezone.utc),
                )
                _logger.info(
                    "guard simple idle drain child_user_id=%s chat_id=%s drained=%s",
                    chat.child_user_id,
                    chat.chat_id,
                    drained,
                )
                return "drained" if drained else "idle"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._record_event(
                PipelineEvent(
                    event_name="guard.analysis.failed",
                    pipeline="guard_analysis",
                    status="failed",
                    error_type=type(exc).__name__,
                    user_id_hash=chat.child_user_id,
                    chat_id_hash=chat.chat_id,
                )
            )
            raise
        assert prepared is not None
        assessment = prepared.security_assessment
        exposure = prepared.exposure_assessment
        analysis_ms = (time.perf_counter() - started) * 1000
        assessment = replace(
            assessment, chat_type="group" if chat.is_group else "private"
        )
        security_judge_job = self._make_judge_job(
            guard_type="security",
            judge=self._security_judge,
            sample_rate=self._security_judge_sample_rate,
            assessment=assessment,
            conversation=prepared.security_conversation,
            sample_key=f"{chat.child_user_id}:{chat.chat_id}:{chat.activity_version}",
        )
        exposure_judge_job = (
            self._make_judge_job(
                guard_type="exposure",
                judge=self._exposure_judge,
                sample_rate=self._exposure_judge_sample_rate,
                assessment=exposure,
                conversation=prepared.exposure_conversation,
                sample_key=f"{chat.child_user_id}:{chat.chat_id}:{chat.activity_version}",
            )
            if exposure is not None and prepared.exposure_conversation is not None
            else None
        )
        _logger.info(
            "guard simple assessment prepared child_user_id=%s chat_id=%s parent_should_know=%s reason=%s input_count=%d",
            chat.child_user_id,
            chat.chat_id,
            assessment.parent_should_know,
            assessment.reason,
            len(assessment.input_message_ids),
        )
        outcome = await self._commit.commit_batch_outcome(
            child_user_id=chat.child_user_id,
            chat_id=chat.chat_id,
            target_version=chat.activity_version,
            assessment=assessment,
            processed_message_ids=list(
                prepared.security_conversation.pending_message_ids
            ),
            observed_edited_at=_observed_edit_revisions(prepared.security_conversation),
            analyzed_at=datetime.now(timezone.utc),
            judge_job=security_judge_job,
            exposure_assessment=exposure,
            exposure_judge_job=exposure_judge_job,
            parent_should_know=assessment.parent_should_know,
        )
        status = outcome.status
        assessment_id = outcome.security_assessment_id
        if status not in {"committed", "completed", "deferred"}:
            _logger.info(
                "Baseline B analysis %s for %s/%s version=%d (not persisted)",
                status,
                chat.child_user_id,
                chat.chat_id,
                chat.activity_version,
            )
            return status
        exposure_id = outcome.exposure_assessment_id
        _logger.info(
            "guard batch committed child_user_id=%s chat_id=%s status=%s checkpoint=%s remaining=%d",
            chat.child_user_id,
            chat.chat_id,
            status,
            outcome.checkpoint_status,
            outcome.remaining_pending,
        )
        if (
            status in {"committed", "completed"}
            and assessment_id
            and self._incident_evaluator is not None
        ):
            try:
                await self._incident_evaluator.evaluate_security(
                    assessment=assessment,
                    assessment_id=assessment_id,
                )
            except Exception as exc:
                await self._incident_evaluator.mark_evaluation_failed(
                    assessment_id=assessment_id,
                    error=str(exc),
                )
                raise
        elif (
            status in {"committed", "completed"}
            and assessment_id
            and self._delivery is not None
        ):
            try:
                await self._delivery.evaluate_committed(
                    assessment=assessment,
                    assessment_id=assessment_id,
                )
            except Exception as exc:
                await self._delivery.mark_evaluation_failed(
                    assessment_id=assessment_id,
                    error=str(exc),
                )
                raise
        if exposure_id and exposure is not None:
            if self._incident_evaluator is not None:
                try:
                    await self._incident_evaluator.evaluate_exposure(
                        assessment=exposure,
                        assessment_id=exposure_id,
                        security_assessment=assessment,
                    )
                except Exception as exc:
                    await self._incident_evaluator.mark_evaluation_failed(
                        assessment_id=exposure_id,
                        error=str(exc),
                    )
                    raise
            elif self._exposure_delivery is not None:
                try:
                    await self._exposure_delivery.evaluate_committed(
                        assessment=exposure,
                        assessment_id=exposure_id,
                        security_assessment=assessment,
                    )
                except Exception as exc:
                    await self._exposure_delivery.mark_evaluation_failed(
                        assessment_id=exposure_id,
                        error=str(exc),
                    )
                    raise
        _logger.info(
            "Baseline B analysis %s for %s/%s version=%d result=%s parent_should_know=%s",
            status,
            chat.child_user_id,
            chat.chat_id,
            chat.activity_version,
            assessment_id,
            assessment.parent_should_know,
        )
        await self._record_event(
            PipelineEvent(
                event_name="guard.analysis.completed",
                pipeline="guard_analysis",
                status=status,
                duration_ms=analysis_ms,
                user_id_hash=chat.child_user_id,
                chat_id_hash=chat.chat_id,
                metadata={
                    "analyzer": "security",
                    "model": assessment.model,
                    "chat_type": assessment.chat_type,
                    "parent_should_know": assessment.parent_should_know,
                    "input_message_count": len(assessment.input_message_ids),
                    "empty_context": not assessment.input_message_ids,
                    "llm_skipped": bool(
                        (assessment.diagnostics or {}).get("llm_skipped")
                    ),
                    "reanalysis_after_edit_conflict": (
                        self._pop_reanalysis_followup(chat.child_user_id, chat.chat_id)
                    ),
                },
            )
        )
        if exposure is not None and exposure_id:
            await self._record_event(
                PipelineEvent(
                    event_name="guard.analysis.completed",
                    pipeline="guard_analysis",
                    status=status,
                    duration_ms=analysis_ms,
                    user_id_hash=chat.child_user_id,
                    chat_id_hash=chat.chat_id,
                    metadata={
                        "analyzer": "exposure",
                        "model": exposure.model,
                        "chat_type": exposure.chat_type,
                        "significant_exposure": exposure.significant_exposure,
                        "category": exposure.category,
                        "input_message_count": len(exposure.input_message_ids),
                        "empty_context": not exposure.input_message_ids,
                        "llm_skipped": bool(
                            (exposure.diagnostics or {}).get("llm_skipped")
                        ),
                    },
                )
            )
        return status

    async def _process_universal_locked(
        self, chat: GuardChatState, child_name: str, started: float
    ) -> str:
        """Universal routing arm — mirrors ``_process_locked`` with one LLM call.

        Reuses the same worker machinery (per-chat advisory lock, failure
        backoff, drain, atomic commit, judge outbox, incident evaluation,
        telemetry) with the Universal processor. One frozen-analyzer call
        per eligible batch replaces the Security and Exposure analyzers —
        the mapped assessments and their judge jobs commit atomically with
        the checkpoint through the unchanged ``commit_batch_outcome``.
        """
        assert self._universal_processor is not None
        if not chat.connection_id:
            raise ValueError("Baseline B chat has no monitored connection")
        prepared: (
            GuardUniversalPreparedAnalysis | GuardUniversalSkippedAnalysis | None
        ) = None
        try:
            prepared = await self._universal_processor.process_with_context(
                child_user_id=chat.child_user_id,
                connection_id=chat.connection_id,
                chat_id=chat.chat_id,
                child_name=child_name,
                target_version=chat.activity_version,
                chat_name=chat.chat_name,
            )
            if prepared is None:
                drained = await self._commit.drain_if_no_pending(
                    chat.child_user_id,
                    chat.chat_id,
                    analyzed_at=datetime.now(timezone.utc),
                )
                _logger.info(
                    "universal idle drain child_user_id=%s chat_id=%s drained=%s",
                    chat.child_user_id,
                    chat.chat_id,
                    drained,
                )
                return "drained" if drained else "idle"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._record_event(
                PipelineEvent(
                    event_name="guard.analysis.failed",
                    pipeline="guard_analysis",
                    status="failed",
                    error_type=type(exc).__name__,
                    user_id_hash=chat.child_user_id,
                    chat_id_hash=chat.chat_id,
                )
            )
            raise
        if isinstance(prepared, GuardUniversalSkippedAnalysis):
            # Contentless batch: handled without any analyzer call, never
            # recorded as a successful AI assessment or a no_alert
            # decision — a distinct operational outcome. The commit marks
            # the messages processed through the same validated
            # checkpoint (reschedule the backlog or drain), and the
            # event records aggregate dimensions only (counts, never
            # content).
            outcome = await self._commit.commit_skipped_no_analyzable_content(
                child_user_id=chat.child_user_id,
                chat_id=chat.chat_id,
                processed_message_ids=list(prepared.skipped_message_ids),
                observed_edited_at=_observed_edit_revisions(prepared.conversation),
                analyzed_at=datetime.now(timezone.utc),
            )
            if outcome.status == "missing":
                _logger.info(
                    "universal contentless skip missing state for %s/%s",
                    chat.child_user_id,
                    chat.chat_id,
                )
                return outcome.status
            await self._record_event(
                PipelineEvent(
                    event_name="guard.analysis.skipped",
                    pipeline="guard_analysis",
                    status="skipped_no_analyzable_content",
                    user_id_hash=chat.child_user_id,
                    chat_id_hash=chat.chat_id,
                    metadata={
                        "reason": prepared.reason,
                        "skipped_message_count": len(prepared.skipped_message_ids),
                        "checkpoint": outcome.checkpoint_status,
                        "remaining_pending": outcome.remaining_pending,
                    },
                )
            )
            _logger.info(
                "universal contentless batch handled child_user_id=%s chat_id=%s "
                "skipped=%d checkpoint=%s remaining=%d",
                chat.child_user_id,
                chat.chat_id,
                len(prepared.skipped_message_ids),
                outcome.checkpoint_status,
                outcome.remaining_pending,
            )
            return "skipped_no_analyzable_content"
        assert prepared is not None
        assessment = replace(
            prepared.security_assessment,
            chat_type="group" if chat.is_group else "private",
        )
        exposure = prepared.exposure_assessment
        analysis_ms = (time.perf_counter() - started) * 1000
        universal_input = prepared.universal_input
        diagnostics = assessment.diagnostics or {}
        cognitive_mode = diagnostics.get("analysis_mode") == "cognitive"
        # Cognitive batches stay unenrolled for the Security/Exposure
        # judges: those judges are contracted to the Universal/legacy
        # analyzer policies, and their verdicts on cognitive decisions
        # must never be presented as cognitive accuracy. The
        # situation-level Cognitive Judge (guard_type='cognitive')
        # reviews the cognitive reasoning itself, one job per completed
        # situation — never blocking or influencing the authoritative
        # decision. The existing sampling/review infrastructure is
        # unchanged for universal populations.
        if cognitive_mode:
            security_judge_job = None
            exposure_judge_job = None
            # Cognitive Judge enrollment is best-effort: a job-build
            # failure (policy serialization, malformed situation
            # payloads, sampling internals) never blocks, modifies or
            # delays the authoritative analysis commit or parent
            # alerts — the situations stay unjudged and surface as
            # missing judge coverage instead.
            try:
                cognitive_judge_jobs = self._make_cognitive_judge_jobs(
                    prepared=prepared, chat=chat
                )
            except Exception:
                _logger.exception(
                    "Cognitive judge enrollment failed child_user_id=%s "
                    "chat_id=%s; the analysis and alert are unaffected",
                    chat.child_user_id,
                    chat.chat_id,
                )
                cognitive_judge_jobs = None
        else:
            cognitive_judge_jobs = None
            # Judge snapshots must carry the exact analyzer policy the batch
            # ran under — group batches run the exposure-threshold variant.
            analyzer_policy = (
                prepared.analyzer_run.prompt
                if prepared.analyzer_run is not None
                else UNIVERSAL_GUARD_PROMPT
            )
            security_judge_job = self._make_judge_job(
                guard_type="security",
                judge=self._security_judge,
                sample_rate=self._security_judge_sample_rate,
                assessment=assessment,
                conversation=prepared.conversation,
                sample_key=f"{chat.child_user_id}:{chat.chat_id}:{chat.activity_version}",
                serialized_input=universal_input.serialized
                if universal_input.serialized
                else None,
                analyzer_policy=analyzer_policy,
                evidence_ids=[
                    universal_input.id_to_short[message_id]
                    for message_id in assessment.evidence_message_ids
                    if message_id in universal_input.id_to_short
                ]
                or None,
            )
            # The exposure judge's design population is groups; private-chat
            # Exposure assessments stay unjudged (reported separately,
            # excluded from judge-based PPI estimates) until compatibility
            # is validated.
            exposure_judge_job = (
                self._make_judge_job(
                    guard_type="exposure",
                    judge=self._exposure_judge,
                    sample_rate=self._exposure_judge_sample_rate,
                    assessment=exposure,
                    conversation=prepared.conversation,
                    sample_key=f"{chat.child_user_id}:{chat.chat_id}:{chat.activity_version}",
                    serialized_input=universal_input.serialized
                    if universal_input.serialized
                    else None,
                    analyzer_policy=analyzer_policy,
                    evidence_ids=[
                        universal_input.id_to_short[message_id]
                        for message_id in exposure.evidence_message_ids
                        if message_id in universal_input.id_to_short
                    ]
                    or None,
                )
                if chat.is_group
                else None
            )
        _logger.info(
            "universal assessment prepared child_user_id=%s chat_id=%s "
            "parent_should_know=%s notification_type=%s reason=%s input_count=%d",
            chat.child_user_id,
            chat.chat_id,
            assessment.parent_should_know,
            (assessment.diagnostics or {}).get("notification_type"),
            assessment.reason,
            len(assessment.input_message_ids),
        )
        outcome = await self._commit.commit_batch_outcome(
            child_user_id=chat.child_user_id,
            chat_id=chat.chat_id,
            target_version=chat.activity_version,
            assessment=assessment,
            processed_message_ids=list(prepared.conversation.pending_message_ids),
            observed_edited_at=_observed_edit_revisions(prepared.conversation),
            analyzed_at=datetime.now(timezone.utc),
            judge_job=security_judge_job,
            exposure_assessment=exposure,
            exposure_judge_job=exposure_judge_job,
            parent_should_know=assessment.parent_should_know,
            cognitive_judge_jobs=cognitive_judge_jobs,
        )
        status = outcome.status
        assessment_id = outcome.security_assessment_id
        if status not in {"committed", "completed", "deferred"}:
            _logger.info(
                "Universal analysis %s for %s/%s version=%d (not persisted)",
                status,
                chat.child_user_id,
                chat.chat_id,
                chat.activity_version,
            )
            return status
        exposure_id = outcome.exposure_assessment_id
        _logger.info(
            "universal batch committed child_user_id=%s chat_id=%s status=%s "
            "checkpoint=%s remaining=%d",
            chat.child_user_id,
            chat.chat_id,
            status,
            outcome.checkpoint_status,
            outcome.remaining_pending,
        )
        if (
            status in {"committed", "completed"}
            and assessment_id
            and self._incident_evaluator is not None
        ):
            try:
                await self._incident_evaluator.evaluate_security(
                    assessment=assessment,
                    assessment_id=assessment_id,
                )
            except Exception as exc:
                await self._incident_evaluator.mark_evaluation_failed(
                    assessment_id=assessment_id,
                    error=str(exc),
                )
                raise
        elif (
            status in {"committed", "completed"}
            and assessment_id
            and self._delivery is not None
        ):
            try:
                await self._delivery.evaluate_committed(
                    assessment=assessment,
                    assessment_id=assessment_id,
                )
            except Exception as exc:
                await self._delivery.mark_evaluation_failed(
                    assessment_id=assessment_id,
                    error=str(exc),
                )
                raise
        if exposure_id and exposure is not None:
            if self._incident_evaluator is not None:
                try:
                    await self._incident_evaluator.evaluate_exposure(
                        assessment=exposure,
                        assessment_id=exposure_id,
                        security_assessment=assessment,
                    )
                except Exception as exc:
                    await self._incident_evaluator.mark_evaluation_failed(
                        assessment_id=exposure_id,
                        error=str(exc),
                    )
                    raise
            elif self._exposure_delivery is not None:
                try:
                    await self._exposure_delivery.evaluate_committed(
                        assessment=exposure,
                        assessment_id=exposure_id,
                        security_assessment=assessment,
                    )
                except Exception as exc:
                    await self._exposure_delivery.mark_evaluation_failed(
                        assessment_id=exposure_id,
                        error=str(exc),
                    )
                    raise
        _logger.info(
            "Universal analysis %s for %s/%s version=%d result=%s "
            "parent_should_know=%s",
            status,
            chat.child_user_id,
            chat.chat_id,
            chat.activity_version,
            assessment_id,
            assessment.parent_should_know,
        )
        # One execution event per batch (never one per mapped row).
        await self._record_event(
            PipelineEvent(
                event_name="guard.analysis.completed",
                pipeline="guard_analysis",
                status=status,
                duration_ms=analysis_ms,
                user_id_hash=chat.child_user_id,
                chat_id_hash=chat.chat_id,
                metadata={
                    "analyzer": "cognitive" if cognitive_mode else "universal",
                    "model": assessment.model,
                    "prompt_version": assessment.prompt_version,
                    "chat_type": assessment.chat_type,
                    "parent_should_know": assessment.parent_should_know,
                    "notification_type": diagnostics.get("notification_type"),
                    "input_message_count": len(assessment.input_message_ids),
                    "empty_context": not assessment.input_message_ids,
                    "llm_skipped": bool(diagnostics.get("llm_skipped")),
                    "cognitive_status": diagnostics.get("cognitive_status"),
                    "cognitive_policy_decision": diagnostics.get(
                        "cognitive_policy_decision"
                    ),
                    "cognitive_failure_code": diagnostics.get("cognitive_failure_code"),
                    "cognitive_call_count": diagnostics.get("cognitive_call_count"),
                    "reanalysis_after_edit_conflict": (
                        self._pop_reanalysis_followup(chat.child_user_id, chat.chat_id)
                    ),
                    **_cognitive_shadow_event_metadata(diagnostics),
                },
            )
        )
        return status

    async def _process_newsletter_locked(
        self, chat: GuardChatState, child_name: str, started: float
    ) -> str:
        """Newsletter routing arm — mirrors ``_process_locked`` for channels.

        Reuses the same worker machinery (per-chat advisory lock, failure
        backoff, drain, judge outbox, telemetry) with the newsletter
        processor and commit path. Newsletter must REPLACE the Security
        analysis for channels, never run alongside it.
        """
        assert self._newsletter_processor is not None
        if not chat.connection_id:
            raise ValueError("Baseline B chat has no monitored connection")
        prepared: GuardNewsletterPreparedAnalysis | None = None
        try:
            prepared = await self._newsletter_processor.process_with_context(
                child_user_id=chat.child_user_id,
                connection_id=chat.connection_id,
                chat_id=chat.chat_id,
                child_name=child_name,
                target_version=chat.activity_version,
                chat_name=chat.chat_name,
            )
            if prepared is None:
                drained = await self._commit.drain_if_no_pending(
                    chat.child_user_id,
                    chat.chat_id,
                    analyzed_at=datetime.now(timezone.utc),
                )
                _logger.info(
                    "newsletter idle drain child_user_id=%s chat_id=%s drained=%s",
                    chat.child_user_id,
                    chat.chat_id,
                    drained,
                )
                return "drained" if drained else "idle"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._record_event(
                PipelineEvent(
                    event_name="guard.analysis.failed",
                    pipeline="guard_analysis",
                    status="failed",
                    error_type=type(exc).__name__,
                    user_id_hash=chat.child_user_id,
                    chat_id_hash=chat.chat_id,
                )
            )
            raise
        assert prepared is not None
        assessment = prepared.newsletter_assessment
        analysis_ms = (time.perf_counter() - started) * 1000
        newsletter_judge_job = self._make_judge_job(
            guard_type="newsletter",
            judge=self._newsletter_judge,
            sample_rate=self._newsletter_judge_sample_rate,
            assessment=assessment,
            conversation=prepared.newsletter_conversation,
            sample_key=f"{chat.child_user_id}:{chat.chat_id}:{chat.activity_version}",
        )
        _logger.info(
            "newsletter assessment prepared child_user_id=%s chat_id=%s parent_should_know=%s reason=%s input_count=%d",
            chat.child_user_id,
            chat.chat_id,
            assessment.parent_should_know,
            assessment.reason,
            len(assessment.input_message_ids),
        )
        outcome = await self._commit.commit_newsletter_outcome(
            child_user_id=chat.child_user_id,
            chat_id=chat.chat_id,
            assessment=assessment,
            processed_message_ids=list(
                prepared.newsletter_conversation.pending_message_ids
            ),
            analyzed_at=datetime.now(timezone.utc),
            judge_job=newsletter_judge_job,
            parent_should_know=assessment.parent_should_know,
        )
        status = outcome.status
        assessment_id = outcome.newsletter_assessment_id
        if status not in {"committed", "completed", "deferred"}:
            _logger.info(
                "Newsletter analysis %s for %s/%s version=%d (not persisted)",
                status,
                chat.child_user_id,
                chat.chat_id,
                chat.activity_version,
            )
            return status
        _logger.info(
            "newsletter batch committed child_user_id=%s chat_id=%s status=%s checkpoint=%s remaining=%d",
            chat.child_user_id,
            chat.chat_id,
            status,
            outcome.checkpoint_status,
            outcome.remaining_pending,
        )
        if (
            status in {"committed", "completed"}
            and assessment_id
            and self._incident_evaluator is not None
        ):
            try:
                await self._incident_evaluator.evaluate_newsletter(
                    assessment=assessment,
                    assessment_id=assessment_id,
                )
            except Exception as exc:
                await self._incident_evaluator.mark_evaluation_failed(
                    assessment_id=assessment_id,
                    error=str(exc),
                )
                raise
        _logger.info(
            "Newsletter analysis %s for %s/%s version=%d result=%s parent_should_know=%s",
            status,
            chat.child_user_id,
            chat.chat_id,
            chat.activity_version,
            assessment_id,
            assessment.parent_should_know,
        )
        await self._record_event(
            PipelineEvent(
                event_name="guard.analysis.completed",
                pipeline="guard_analysis",
                status=status,
                duration_ms=analysis_ms,
                user_id_hash=chat.child_user_id,
                chat_id_hash=chat.chat_id,
                metadata={
                    "analyzer": "newsletter",
                    "model": assessment.model,
                    "chat_type": assessment.chat_type,
                    "parent_should_know": assessment.parent_should_know,
                    "input_message_count": len(assessment.input_message_ids),
                    "empty_context": not assessment.input_message_ids,
                    "llm_skipped": bool(
                        (assessment.diagnostics or {}).get("llm_skipped")
                    ),
                },
            )
        )
        return status

    async def _process_newsletter_v2_locked(
        self, chat: GuardChatState, child_name: str, started: float
    ) -> str:
        """Newsletter V2 routing arm — per-post analysis via the pinned runtime.

        Mirrors ``_process_newsletter_locked`` (per-chat advisory lock,
        failure backoff, judge outbox, incident evaluation, telemetry)
        with the V2 processor and its atomic window commit: only
        completed posts are marked processed; awaiting-evidence posts
        stay pending and reschedule the chat to their bounded retry.
        """
        assert self._newsletter_v2_processor is not None
        if not chat.connection_id:
            raise ValueError("Baseline B chat has no monitored connection")
        prepared: NewsletterV2PreparedAnalysis | None = None
        try:
            prepared = await self._newsletter_v2_processor.process_with_context(
                child_user_id=chat.child_user_id,
                connection_id=chat.connection_id,
                chat_id=chat.chat_id,
                child_name=child_name,
                target_version=chat.activity_version,
                chat_name=chat.chat_name,
            )
            if prepared is None:
                drained = await self._commit.drain_if_no_pending(
                    chat.child_user_id,
                    chat.chat_id,
                    analyzed_at=datetime.now(timezone.utc),
                )
                _logger.info(
                    "newsletter v2 idle drain child_user_id=%s chat_id=%s drained=%s",
                    chat.child_user_id,
                    chat.chat_id,
                    drained,
                )
                return "drained" if drained else "idle"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._record_event(
                PipelineEvent(
                    event_name="guard.analysis.failed",
                    pipeline="guard_analysis",
                    status="failed",
                    error_type=type(exc).__name__,
                    user_id_hash=chat.child_user_id,
                    chat_id_hash=chat.chat_id,
                    metadata={"analyzer": "newsletter_v2"},
                )
            )
            raise
        assert prepared is not None
        assessment = prepared.assessment
        analysis_ms = (time.perf_counter() - started) * 1000
        newsletter_judge_job = (
            self._make_judge_job(
                guard_type="newsletter",
                judge=self._newsletter_judge,
                sample_rate=self._newsletter_judge_sample_rate,
                assessment=assessment,
                conversation=prepared.conversation,
                sample_key=f"{chat.child_user_id}:{chat.chat_id}:{chat.activity_version}",
            )
            if assessment is not None
            else None
        )
        outcome = await self._commit.commit_newsletter_v2_outcome(
            child_user_id=chat.child_user_id,
            chat_id=chat.chat_id,
            assessment=assessment,
            post_assessments=list(prepared.posts),
            processed_message_ids=list(prepared.completed_message_ids),
            awaiting_retry_at=prepared.next_retry_at,
            analyzed_at=datetime.now(timezone.utc),
            judge_job=newsletter_judge_job,
            parent_should_know=(
                assessment.parent_should_know if assessment is not None else None
            ),
        )
        status = outcome.status
        assessment_id = outcome.newsletter_assessment_id
        if status not in {"committed", "completed", "deferred"}:
            _logger.info(
                "Newsletter v2 analysis %s for %s/%s version=%d (not persisted)",
                status,
                chat.child_user_id,
                chat.chat_id,
                chat.activity_version,
            )
            return status
        _logger.info(
            "newsletter v2 window committed child_user_id=%s chat_id=%s status=%s checkpoint=%s remaining=%d completed_posts=%d awaiting_posts=%d",
            chat.child_user_id,
            chat.chat_id,
            status,
            outcome.checkpoint_status,
            outcome.remaining_pending,
            len(prepared.completed_message_ids),
            len(prepared.awaiting_message_ids),
        )
        if (
            status == "committed"
            and assessment_id
            and assessment is not None
            and self._incident_evaluator is not None
        ):
            try:
                await self._incident_evaluator.evaluate_newsletter(
                    assessment=assessment,
                    assessment_id=assessment_id,
                )
            except Exception as exc:
                await self._incident_evaluator.mark_evaluation_failed(
                    assessment_id=assessment_id,
                    error=str(exc),
                )
                raise
        diagnostics = prepared.diagnostics or {}
        await self._record_event(
            PipelineEvent(
                event_name="guard.analysis.completed",
                pipeline="guard_analysis",
                status=status,
                duration_ms=analysis_ms,
                user_id_hash=chat.child_user_id,
                chat_id_hash=chat.chat_id,
                metadata={
                    "analyzer": "newsletter_v2",
                    "model": assessment.model if assessment else "none",
                    "chat_type": "channel",
                    "parent_should_know": (
                        assessment.parent_should_know if assessment else None
                    ),
                    "input_message_count": len(prepared.awaiting_message_ids)
                    + len(prepared.completed_message_ids),
                    "completed_post_count": len(prepared.completed_message_ids),
                    "awaiting_post_count": len(prepared.awaiting_message_ids),
                    "post_state_counts": diagnostics.get("post_state_counts"),
                    "links_total": diagnostics.get("links_total"),
                    "links_fetched": diagnostics.get("links_fetched"),
                    "links_cache_hits": diagnostics.get("links_cache_hits"),
                    "model_calls": diagnostics.get("model_calls"),
                    "latency_p50_ms": _percentile(
                        diagnostics.get("call_latencies_ms") or [], 50
                    ),
                    "latency_p95_ms": _percentile(
                        diagnostics.get("call_latencies_ms") or [], 95
                    ),
                },
            )
        )
        return status

    def _make_judge_job(
        self,
        *,
        guard_type: Literal["security", "exposure", "newsletter"],
        judge: GuardJudge | None,
        sample_rate: float,
        assessment: SafetyAssessment | ExposureAssessment | NewsletterAssessment,
        conversation: SimpleConversation,
        sample_key: str,
        serialized_input: str | None = None,
        analyzer_policy: str | None = None,
        evidence_ids: list[str] | None = None,
    ) -> GuardJudgeJobPayload | None:
        if (
            judge is None
            or self._judge_evaluations is None
            or not conversation.messages
            or assessment.model == "none"
            or (assessment.diagnostics or {}).get("llm_skipped")
            or not _sampled(sample_key, guard_type, sample_rate)
        ):
            return None
        # Newsletter binary judge contract: operational nulls stay at the
        # backend boundary and are never enrolled for judgment — only
        # valid binary analyzer assessments produce judge jobs.
        if guard_type == "newsletter":
            if not isinstance(assessment, NewsletterAssessment):
                raise TypeError("Newsletter judge requires NewsletterAssessment")
            if assessment.parent_should_know is None:
                return None
        try:
            if serialized_input is None:
                # Default: the exact legacy production serialization.
                serialized_input = serialize_production_input(
                    conversation, guard_type=guard_type
                )
            analyzer_output = _assessment_output(assessment, guard_type)
            if evidence_ids is not None:
                # Universal jobs carry the short evidence ids the model
                # actually cited (matching the serialized input).
                analyzer_output["evidence_message_ids"] = list(evidence_ids)
            return GuardJudgeJobPayload(
                guard_type=guard_type,
                serialized_input=serialized_input,
                analyzer_output=analyzer_output,
                analyzer_model=assessment.model,
                analyzer_prompt_version=assessment.prompt_version,
                analyzer_version=assessment.analyzer_version,
                analyzer_policy=analyzer_policy or _production_policy(guard_type),
                context_hash=hashlib.sha256(
                    serialized_input.encode("utf-8")
                ).hexdigest(),
                judge_prompt_version=judge.prompt_version,
                judge_model=judge.model,
                judge_provider=judge.provider,
            )
        except Exception:
            _logger.exception(
                "failed to prepare Guard %s judge job; preserving assessment",
                guard_type,
            )
            return None

    def _make_cognitive_judge_jobs(
        self,
        *,
        prepared: GuardUniversalPreparedAnalysis,
        chat: GuardChatState,
    ) -> list[GuardJudgeJobPayload] | None:
        """One Cognitive Judge job per completed situation in the batch.

        Judge every situation — including situations with no identified
        harms — under the configurable sample rate (100% coverage by
        default). The jobs carry the situation's isolated analyzer input
        and complete stage outputs, and enroll atomically with the
        mapped assessments through ``commit_batch_outcome``. A job-build
        failure never touches the assessment: the situations stay
        unjudged (reported as missing coverage), never fabricated.
        """
        judge = self._cognitive_judge
        if (
            judge is None
            or self._judge_evaluations is None
            or not prepared.judge_situations
        ):
            return None
        try:
            from echo_v2.services.guard_cognitive_analyzer import (
                cognitive_judge_policy,
            )

            policy = cognitive_judge_policy()
        except Exception:
            _logger.exception(
                "failed to build the cognitive judge policy; cognitive "
                "situations stay unjudged"
            )
            return None
        assessment = prepared.security_assessment
        jobs: list[GuardJudgeJobPayload] = []
        for situation in prepared.judge_situations:
            situation_key = situation.get("situation_key")
            serialized_input = situation.get("serialized_input")
            analyzer_output = situation.get("analyzer_output")
            if (
                not isinstance(situation_key, str)
                or not situation_key
                or not isinstance(serialized_input, str)
                or not isinstance(analyzer_output, dict)
            ):
                continue
            if not _sampled(
                f"{chat.child_user_id}:{chat.activity_version}:{situation_key}",
                "cognitive",
                self._cognitive_judge_sample_rate,
            ):
                continue
            try:
                jobs.append(
                    GuardJudgeJobPayload(
                        guard_type="cognitive",
                        situation_key=situation_key,
                        serialized_input=serialized_input,
                        analyzer_output=analyzer_output,
                        analyzer_model=assessment.model,
                        analyzer_prompt_version=assessment.prompt_version,
                        analyzer_version=assessment.analyzer_version,
                        analyzer_policy=policy,
                        context_hash=hashlib.sha256(
                            serialized_input.encode("utf-8")
                        ).hexdigest(),
                        judge_prompt_version=judge.prompt_version,
                        judge_model=judge.model,
                        judge_provider=judge.provider,
                    )
                )
            except Exception:
                _logger.exception(
                    "failed to prepare Cognitive judge job situation=%s; "
                    "preserving assessment",
                    situation_key,
                )
        return jobs or None

    async def _dispatch_judge_jobs(self) -> bool:
        if (
            self._judge_evaluations is None
            or (
                self._security_judge is None
                and self._exposure_judge is None
                and self._newsletter_judge is None
                and self._cognitive_judge is None
            )
            or self._judge_tasks
        ):
            return False
        jobs = await self._judge_evaluations.claim_due(
            limit=1, lease_seconds=self._judge_job_lease_seconds
        )
        for job in jobs:
            task = asyncio.create_task(self._evaluate_judge_job(job))
            self._judge_tasks.add(task)
            task.add_done_callback(self._judge_task_done)
        return bool(jobs)

    def _judge_task_done(self, task: asyncio.Task[None]) -> None:
        self._judge_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            _logger.error(
                "unhandled Guard judge task error",
                exc_info=(type(error), error, error.__traceback__),
            )

    async def _evaluate_judge_job(self, job: GuardJudgeOutboxJob) -> None:
        assert self._judge_evaluations is not None
        if job.judge_result is not None:
            await self._route_saved_judgment(job)
            return
        if job.guard_type == "cognitive":
            await self._evaluate_cognitive_judge_job(job)
            return

        judge = (
            self._security_judge
            if job.guard_type == "security"
            else (
                self._exposure_judge
                if job.guard_type == "exposure"
                else self._newsletter_judge
            )
        )
        if (
            judge is None
            or judge.model != job.configured_judge_model
            or judge.provider != job.configured_judge_provider
            or judge.prompt_version != job.judge_prompt_version
        ):
            await self._judge_evaluations.skip(
                job, reason="configured judge changed or disabled"
            )
            await self._record_judge_event(job, status="skipped")
            return

        async with self._judge_call_semaphore:
            try:
                estimated_call_cost = judge.estimate_max_call_cost(
                    serialized_input=job.serialized_input,
                    analyzer_output=job.analyzer_output,
                    analyzer_policy=job.analyzer_policy,
                )
                reserved_cost = estimated_call_cost * 2 * (judge.max_retries + 1)
                if not await self._judge_evaluations.reserve_daily_budget(
                    job,
                    daily_limit_usd=(
                        float(self._daily_cost_limit)
                        if self._daily_cost_limit is not None
                        else None
                    ),
                    reservation_usd=reserved_cost,
                ):
                    deferred = await self._judge_evaluations.defer_for_budget(job)
                    if deferred:
                        await self._record_judge_event(
                            job, status="cost_limit_deferred"
                        )
                    return
                result = await judge.evaluate(
                    serialized_input=job.serialized_input,
                    analyzer_output=job.analyzer_output,
                    assessment_id=job.assessment_id,
                    analyzer_model=job.analyzer_model,
                    analyzer_prompt_version=job.analyzer_prompt_version,
                    analyzer_version=job.analyzer_version,
                    analyzer_policy=job.analyzer_policy,
                    policy_version=job.analyzer_prompt_version,
                    context_hash=job.context_hash,
                    session_id=self._langsmith_project_id or None,
                    # New-format inputs carry no identifiers; the scope is
                    # passed out-of-band for usage-ledger grouping.
                    child_user_id=job.child_user_id,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _logger.exception(
                    "Guard %s judge failed assessment_id=%s",
                    job.guard_type,
                    job.assessment_id,
                )
                await self._judge_evaluations.retry_or_fail(
                    job,
                    error=type(exc).__name__,
                    max_attempts=2,
                    backoff_seconds=30,
                )
                await self._record_judge_event(job, status="failed", error=exc)
                return

        queue_id = self._annotation_queue_for_result(result, job)
        if not result.run_id or not result.run_start_time:
            queue_id = None
        try:
            saved = await self._judge_evaluations.save_judgment(
                job.id,
                lease_token=job.lease_token or "",
                result=_judge_result_payload(result),
                judge_model=result.model,
                judge_provider=result.provider,
                judge_run_id=result.run_id,
                judge_run_start_time=result.run_start_time,
                latency_ms=result.latency_ms or 0,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                total_tokens=result.total_tokens,
                estimated_cost_usd=result.estimated_cost_usd,
                price_version=result.price_version,
                queue_id=queue_id,
            )
            if not saved:
                _logger.warning(
                    "Guard judge lost lease before result save job_id=%s", job.id
                )
                return
        except Exception as exc:
            _logger.exception("failed to persist Guard judge result job_id=%s", job.id)
            await self._judge_evaluations.retry_or_fail(
                job,
                error=type(exc).__name__,
                max_attempts=2,
                backoff_seconds=30,
            )
            await self._record_judge_event(
                job, status="result_persist_failed", error=exc
            )
            return
        if result.run_id:
            try:
                await asyncio.to_thread(
                    tracing_client.create_feedback,
                    run_id=result.run_id,
                    key=f"guard_{job.guard_type}_judge_verdict",
                    score=result.score,
                    comment=result.explanation,
                    session_id=self._langsmith_project_id or None,
                )
            except Exception:
                _logger.exception("Guard judge LangSmith feedback failed")
        await self._record_judge_event(
            job,
            status="completed" if queue_id is None else "judged",
            result=result,
        )

    async def _evaluate_cognitive_judge_job(self, job: GuardJudgeOutboxJob) -> None:
        """Evaluate one situation-level Cognitive Judge outbox job.

        Same outbox semantics as the binary judges — lease, budget
        reservation, bounded retry, result persistence and annotation-
        queue routing — with the situation-level judge contract. The
        verdict is non-blocking telemetry and never influences the
        authoritative analyzer decision.
        """
        assert self._judge_evaluations is not None
        judge = self._cognitive_judge
        if (
            judge is None
            or judge.model != job.configured_judge_model
            or judge.provider != job.configured_judge_provider
            or judge.prompt_version != job.judge_prompt_version
        ):
            await self._judge_evaluations.skip(
                job, reason="configured judge changed or disabled"
            )
            await self._record_cognitive_judge_event(job, status="skipped")
            return

        async with self._judge_call_semaphore:
            try:
                estimated_call_cost = judge.estimate_max_call_cost(
                    serialized_input=job.serialized_input,
                    analyzer_output=job.analyzer_output,
                    analyzer_policy=job.analyzer_policy,
                )
                reserved_cost = estimated_call_cost * 2 * (judge.max_retries + 1)
                if not await self._judge_evaluations.reserve_daily_budget(
                    job,
                    daily_limit_usd=(
                        float(self._daily_cost_limit)
                        if self._daily_cost_limit is not None
                        else None
                    ),
                    reservation_usd=reserved_cost,
                ):
                    deferred = await self._judge_evaluations.defer_for_budget(job)
                    if deferred:
                        await self._record_cognitive_judge_event(
                            job, status="cost_limit_deferred"
                        )
                    return
                result = await judge.evaluate(
                    serialized_input=job.serialized_input,
                    analyzer_output=job.analyzer_output,
                    assessment_id=job.assessment_id,
                    analyzer_model=job.analyzer_model,
                    analyzer_prompt_version=job.analyzer_prompt_version,
                    analyzer_version=job.analyzer_version,
                    analyzer_policy=job.analyzer_policy,
                    policy_version=job.analyzer_prompt_version,
                    context_hash=job.context_hash,
                    situation_key=job.situation_key or "",
                    session_id=self._langsmith_project_id or None,
                    child_user_id=job.child_user_id,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _logger.exception(
                    "Guard cognitive judge failed assessment_id=%s situation=%s",
                    job.assessment_id,
                    job.situation_key,
                )
                await self._judge_evaluations.retry_or_fail(
                    job,
                    error=type(exc).__name__,
                    max_attempts=2,
                    backoff_seconds=30,
                )
                await self._record_cognitive_judge_event(
                    job, status="failed", error=exc
                )
                return

        queue_id = self._cognitive_queue_for_result(result)
        if not result.run_id or not result.run_start_time:
            queue_id = None
        try:
            saved = await self._judge_evaluations.save_judgment(
                job.id,
                lease_token=job.lease_token or "",
                result=result.judge_result_payload(),
                judge_model=result.model,
                judge_provider=result.provider,
                judge_run_id=result.run_id,
                judge_run_start_time=result.run_start_time,
                latency_ms=result.latency_ms or 0,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                total_tokens=result.total_tokens,
                estimated_cost_usd=result.estimated_cost_usd,
                price_version=result.price_version,
                queue_id=queue_id,
            )
            if not saved:
                _logger.warning(
                    "Guard cognitive judge lost lease before result save job_id=%s",
                    job.id,
                )
                return
        except Exception as exc:
            _logger.exception(
                "failed to persist Guard cognitive judge result job_id=%s", job.id
            )
            await self._judge_evaluations.retry_or_fail(
                job,
                error=type(exc).__name__,
                max_attempts=2,
                backoff_seconds=30,
            )
            await self._record_cognitive_judge_event(
                job, status="result_persist_failed", error=exc
            )
            return
        if result.run_id:
            try:
                await asyncio.to_thread(
                    tracing_client.create_feedback,
                    run_id=result.run_id,
                    key="guard_cognitive_judge_final_judgment",
                    score=1.0 if result.final_agreement else 0.0,
                    comment=result.explanation,
                    session_id=self._langsmith_project_id or None,
                )
            except Exception:
                _logger.exception("Guard cognitive judge LangSmith feedback failed")
        await self._record_cognitive_judge_event(
            job,
            status="completed" if queue_id is None else "judged",
            result=result,
        )

    def _cognitive_queue_for_result(
        self, result: CognitiveJudgeEvaluation
    ) -> str | None:
        """Annotation-queue routing for one judged situation.

        Potential-missed queue: the judge's final judgment is alert
        while the analyzer's situation decision is not (the situation-
        level analogue of the binary judges' potential false negative).
        Disagreement queue: any other final-decision disagreement.
        Random audit: sampled agreement.
        """
        if (
            result.final_judgment == "alert"
            and result.analyzer_situation_decision != "alert"
        ):
            return self._potential_missed_queue_id or None
        if not result.final_agreement:
            return self._disagreement_queue_id or None
        return (
            self._random_audit_queue_id
            if _sampled(
                f"{result.assessment_id}:{result.situation_key}",
                "cognitive:audit",
                self._random_audit_sample_rate,
            )
            else None
        )

    async def _record_cognitive_judge_event(
        self,
        job: GuardJudgeOutboxJob,
        *,
        status: str,
        result: CognitiveJudgeEvaluation | None = None,
        error: Exception | None = None,
    ) -> None:
        await self._record_event(
            PipelineEvent(
                event_name=(
                    "guard.judge.failed"
                    if error is not None
                    else "guard.judge.completed"
                    if result is not None
                    else "guard.judge.queue"
                    if status.startswith("queue_")
                    else "guard.judge.skipped"
                ),
                pipeline="guard_judge",
                status=status,
                duration_ms=result.latency_ms if result is not None else None,
                error_type=type(error).__name__ if error else None,
                user_id_hash=job.child_user_id,
                metadata={
                    "guard_type": job.guard_type,
                    "assessment_id": job.assessment_id,
                    "situation_key": job.situation_key,
                    "final_judgment": result.final_judgment if result else None,
                    "final_agreement": result.final_agreement if result else None,
                    "responsible_stages": list(result.responsible_stages)
                    if result
                    else [],
                    "judge_model": result.model
                    if result
                    else job.configured_judge_model,
                    "judge_provider": result.provider
                    if result
                    else job.configured_judge_provider,
                    "judge_prompt_version": job.judge_prompt_version,
                    "analyzer_model": job.analyzer_model,
                    "analyzer_prompt_version": job.analyzer_prompt_version,
                    "analyzer_version": job.analyzer_version,
                    "context_hash": job.context_hash,
                    "run_id": result.run_id if result else job.judge_run_id,
                    "total_tokens": result.total_tokens if result else None,
                    "estimated_cost_usd": result.estimated_cost_usd if result else None,
                    "price_version": result.price_version if result else None,
                    "queue_id": job.queue_id,
                },
            )
        )

    async def _route_saved_judgment(self, job: GuardJudgeOutboxJob) -> None:
        assert self._judge_evaluations is not None
        if not job.queue_id or not job.judge_run_id or not job.judge_run_start_time:
            await self._judge_evaluations.mark_completed(
                job.id, lease_token=job.lease_token or ""
            )
            return
        try:
            await tracing_client.annotation_queues.items.create(
                queue_id=job.queue_id,
                items=[
                    {
                        "item_type": "RUN",
                        "run_id": job.judge_run_id,
                        "project_id": self._langsmith_project_id,
                        "start_time": job.judge_run_start_time,
                    }
                ],
                timeout=30.0,
            )
            completed = await self._judge_evaluations.mark_completed(
                job.id, lease_token=job.lease_token or ""
            )
            if completed:
                await self._record_judge_event(job, status="queue_routed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _logger.exception(
                "Guard judge annotation queue submission failed queue_id=%s",
                job.queue_id,
            )
            await self._judge_evaluations.retry_or_fail(
                job,
                error=type(exc).__name__,
                max_attempts=3,
                backoff_seconds=30,
                queue_stage=True,
            )
            await self._record_judge_event(job, status="queue_failed", error=exc)

    def _annotation_queue_for_result(
        self, result: GuardJudgeEvaluation, job: GuardJudgeOutboxJob
    ) -> str | None:
        correction = result.expected_correction
        analyzer_decision = (
            job.analyzer_output["significant_exposure"]
            if job.guard_type == "exposure"
            else job.analyzer_output["parent_should_know"]
        )
        if (
            correction is not None
            and correction.decision is True
            and analyzer_decision is not True
        ):
            return self._potential_missed_queue_id or None
        if result.verdict != GuardJudgeVerdict.CORRECT:
            return self._disagreement_queue_id or None
        return (
            self._random_audit_queue_id
            if _sampled(
                job.assessment_id,
                f"{job.guard_type}:audit",
                self._random_audit_sample_rate,
            )
            else None
        )

    async def _record_judge_event(
        self,
        job: GuardJudgeOutboxJob,
        *,
        status: str,
        result: GuardJudgeEvaluation | None = None,
        error: Exception | None = None,
    ) -> None:
        await self._record_event(
            PipelineEvent(
                event_name=(
                    "guard.judge.failed"
                    if error is not None
                    else "guard.judge.completed"
                    if result is not None
                    else "guard.judge.queue"
                    if status.startswith("queue_")
                    else "guard.judge.skipped"
                ),
                pipeline="guard_judge",
                status=status,
                duration_ms=result.latency_ms if result is not None else None,
                error_type=type(error).__name__ if error else None,
                user_id_hash=job.child_user_id,
                metadata={
                    "guard_type": job.guard_type,
                    "assessment_id": job.assessment_id,
                    "verdict": result.verdict.value if result else None,
                    "score": result.score if result else None,
                    "failure_categories": list(result.failure_categories)
                    if result
                    else [],
                    "judge_model": result.model
                    if result
                    else job.configured_judge_model,
                    "judge_provider": result.provider
                    if result
                    else job.configured_judge_provider,
                    "judge_prompt_version": job.judge_prompt_version,
                    "analyzer_model": job.analyzer_model,
                    "analyzer_prompt_version": job.analyzer_prompt_version,
                    "analyzer_version": job.analyzer_version,
                    "context_hash": job.context_hash,
                    "run_id": result.run_id if result else job.judge_run_id,
                    "total_tokens": result.total_tokens if result else None,
                    "estimated_cost_usd": result.estimated_cost_usd if result else None,
                    "price_version": result.price_version if result else None,
                    "queue_id": job.queue_id,
                },
            )
        )

    async def cleanup_judge_evaluations(self) -> int:
        if self._judge_evaluations is None:
            return 0
        now = datetime.now(timezone.utc)
        if self._last_judge_retention_sweep is not None and (
            now - self._last_judge_retention_sweep < timedelta(hours=24)
        ):
            return 0
        try:
            deleted = await self._judge_evaluations.cleanup_terminal_before(
                cutoff=now - timedelta(days=self._judge_retention_days),
                limit=500,
            )
        except Exception:
            _logger.exception("Guard judge retention cleanup failed")
            return 0
        self._last_judge_retention_sweep = now
        if deleted:
            _logger.info("Guard judge retention cleanup deleted_rows=%d", deleted)
        return deleted

    async def run_retention_loop(self) -> None:  # pragma: no cover - lifecycle loop
        while True:
            await self.cleanup_judge_evaluations()
            await asyncio.sleep(3600)

    async def drain_judge_tasks(self, timeout_seconds: float = 5.0) -> None:
        if not self._judge_tasks:
            return
        _, pending = await asyncio.wait(self._judge_tasks, timeout=timeout_seconds)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


def _judge_result_payload(result: GuardJudgeEvaluation) -> dict[str, Any]:
    correction = result.expected_correction
    return {
        "guard_type": result.guard_type,
        "verdict": result.verdict.value,
        "score": result.score,
        "failure_categories": list(result.failure_categories),
        "explanation": result.explanation,
        "expected_correction": (
            {
                "decision": correction.decision,
                "category": correction.category,
                "child_role": correction.child_role,
                "evidence_message_ids": list(correction.evidence_message_ids),
                **(
                    {"operational_deferral": correction.operational_deferral}
                    if getattr(correction, "operational_deferral", None) is not None
                    else {}
                ),
            }
            if correction is not None
            else None
        ),
        "evidence_message_ids": list(result.evidence_message_ids),
        "model": result.model,
        "provider": result.provider,
        "prompt_version": result.prompt_version,
        "assessment_id": result.assessment_id,
        "run_id": result.run_id,
        "run_start_time": result.run_start_time,
        "latency_ms": result.latency_ms,
        "prompt_tokens": result.prompt_tokens,
        "completion_tokens": result.completion_tokens,
        "total_tokens": result.total_tokens,
        "estimated_cost_usd": result.estimated_cost_usd,
        "price_version": result.price_version,
        "metadata": result.metadata,
    }


def _sampled(assessment_id: str, guard_type: str, rate: float) -> bool:
    if rate <= 0:
        return False
    if rate >= 1:
        return True
    digest = hashlib.sha256(f"{guard_type}:{assessment_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / (2**64) < rate


def _assessment_output(
    assessment: SafetyAssessment | ExposureAssessment | NewsletterAssessment,
    guard_type: Literal["security", "exposure", "newsletter"],
) -> dict[str, Any]:
    if guard_type == "security":
        if not isinstance(assessment, SafetyAssessment):
            raise TypeError("Security judge requires SafetyAssessment")
        return {
            "parent_should_know": assessment.parent_should_know,
            "child_role": assessment.child_role.value,
            "category": assessment.category.value if assessment.category else None,
            "summary": assessment.summary,
            "evidence_message_ids": list(assessment.evidence_message_ids),
            "reason": assessment.reason,
            "model": assessment.model,
            "prompt_version": assessment.prompt_version,
            "analyzer_version": assessment.analyzer_version,
            "diagnostics": _json_safe(assessment.diagnostics),
        }
    if guard_type == "newsletter":
        if not isinstance(assessment, NewsletterAssessment):
            raise TypeError("Newsletter judge requires NewsletterAssessment")
        return {
            "parent_should_know": assessment.parent_should_know,
            "category": assessment.category.value if assessment.category else None,
            "summary": assessment.summary,
            "evidence_message_ids": list(assessment.evidence_message_ids),
            "reason": assessment.reason,
            "model": assessment.model,
            "prompt_version": assessment.prompt_version,
            "analyzer_version": assessment.analyzer_version,
            "diagnostics": _json_safe(assessment.diagnostics),
        }
    if not isinstance(assessment, ExposureAssessment):
        raise TypeError("Exposure judge requires ExposureAssessment")
    return {
        "significant_exposure": assessment.significant_exposure,
        "category": assessment.category.value if assessment.category else None,
        "summary": assessment.summary,
        "evidence_message_ids": list(assessment.evidence_message_ids),
        "reason": assessment.reason,
        "model": assessment.model,
        "prompt_version": assessment.prompt_version,
        "analyzer_version": assessment.analyzer_version,
        "diagnostics": _json_safe(assessment.diagnostics),
    }


def _json_safe(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _production_policy(
    guard_type: Literal["security", "exposure", "newsletter"],
) -> str:
    if guard_type == "security":
        from echo_v2.services.guard_simple_analyzer import _SYSTEM_PROMPT
    elif guard_type == "newsletter":
        from echo_v2.services.guard_newsletter_analyzer import _SYSTEM_PROMPT
    else:
        from echo_v2.services.guard_exposure_analyzer import _SYSTEM_PROMPT
    return _SYSTEM_PROMPT


__all__ = [
    "ChildNameResolver",
    "GuardSimpleAnalysisWorker",
    "IncidentEvaluator",
    "ParentAttentionDelivery",
]


def _percentile(values: list[float], percentile: float) -> float | None:
    """Nearest-rank percentile over a small latency list (None when empty)."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, min(len(ordered), round(percentile / 100 * len(ordered))))
    return float(ordered[rank - 1])
