"""Retrospective, selected LangSmith evaluation-case publishing."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from echo_v2.domain.feedback import FeedbackVerdict, WaitingForMeFeedback
from echo_v2.domain.guard_judge_evaluation import GuardJudgeOutboxJob
from echo_v2.domain.waiting_for_me import WaitingForMeResult
from echo_v2.persistence.chat_repositories import WaitingForMeResultRepository
from echo_v2.persistence.evaluation_publications import (
    EvaluationPublication,
    EvaluationPublicationRepository,
)
from echo_v2.services.waiting_for_me_prompts import get_prompt

_logger = logging.getLogger("echo_v2.services.evaluation_publisher")


@dataclass(frozen=True)
class EvaluationPublisherSettings:
    enabled: bool = False
    content_export_approved: bool = False
    retention_verified: bool = False
    environment: str = "production"
    max_age_days: int = 7
    agreement_sample_rate: float = 0.01
    negative_feedback_enabled: bool = True
    positive_feedback_sample_rate: float = 0.0
    project_name: str = ""
    project_id: str = ""
    wfm_judge_queue_id: str = ""
    user_feedback_queue_id: str = ""

    @classmethod
    def from_env(cls) -> EvaluationPublisherSettings:
        environment = os.environ.get("ECHO_ENVIRONMENT", "production").strip().lower()
        max_age = _int_env("LANGSMITH_EVAL_MAX_AGE_DAYS", 7)
        agreement = _rate_env("LANGSMITH_EVAL_AGREEMENT_SAMPLE_RATE", 0.01)
        positive = _rate_env("LANGSMITH_EVAL_POSITIVE_FEEDBACK_SAMPLE_RATE", 0.0)
        if max_age is None or not 1 <= max_age <= 7:
            _logger.error("invalid LANGSMITH_EVAL_MAX_AGE_DAYS; publishing disabled")
            max_age = 0
        if agreement is None or positive is None:
            _logger.error(
                "invalid LangSmith evaluation sample rate; publishing disabled"
            )
            agreement = positive = -1.0
        return cls(
            enabled=_enabled_env("LANGSMITH_EVAL_PUBLISHING_ENABLED"),
            content_export_approved=_enabled_env(
                "LANGSMITH_EVAL_CONTENT_EXPORT_APPROVED"
            ),
            retention_verified=_enabled_env("LANGSMITH_EVAL_RETENTION_VERIFIED"),
            environment=environment,
            max_age_days=max_age,
            agreement_sample_rate=agreement,
            negative_feedback_enabled=_enabled_env(
                "LANGSMITH_EVAL_NEGATIVE_FEEDBACK_ENABLED", default=True
            ),
            positive_feedback_sample_rate=positive,
            project_name=os.environ.get("LANGSMITH_PROJECT", "").strip(),
            project_id=os.environ.get("LANGSMITH_PROJECT_ID", "").strip(),
            wfm_judge_queue_id=os.environ.get("JUDGE_ANNOTATION_QUEUE_ID", "").strip(),
            user_feedback_queue_id=os.environ.get(
                "USER_ANNOTATION_QUEUE_ID", ""
            ).strip(),
        )


class LangSmithEvaluationPublisher:
    def __init__(
        self,
        *,
        repository: EvaluationPublicationRepository,
        wfm_results: WaitingForMeResultRepository,
        settings: EvaluationPublisherSettings,
        client: Any | None = None,
    ) -> None:
        self._repository = repository
        self._wfm_results = wfm_results
        self._settings = settings
        self._client = client
        production_gate = (
            settings.environment in {"development", "test", "evaluation", "production"}
            and settings.content_export_approved
            and (settings.environment != "production" or settings.retention_verified)
        )
        api_ready = bool(os.environ.get("LANGSMITH_API_KEY", "").strip()) and bool(
            settings.project_name
        )
        self.enabled = bool(
            settings.enabled
            and settings.max_age_days > 0
            and _valid_rate(settings.agreement_sample_rate)
            and _valid_rate(settings.positive_feedback_sample_rate)
            and production_gate
            and api_ready
        )
        if settings.enabled and not self.enabled:
            _logger.warning(
                "LangSmith evaluation publishing requested but its configuration or "
                "production privacy/retention approval gate is not satisfied"
            )

    def can_publish_timestamp(self, execution_at: datetime) -> bool:
        return self.enabled and self._within_retention(execution_at)

    async def enqueue_wfm_judge(
        self,
        *,
        result_id: str,
        result: WaitingForMeResult,
        conversation: Any,
        judge_result: Any,
        execution_started_at: datetime,
    ) -> bool:
        if (
            not self.enabled
            or not conversation.messages
            or getattr(judge_result, "status", "success") != "success"
        ):
            return False
        if not self._within_retention(execution_started_at):
            return False
        try:
            score = float(judge_result.score)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(score) or not 0.0 <= score <= 1.0:
            return False
        if score <= 0.0:
            reason = "judge_disagreement"
        elif score >= 1.0:
            reason = "judge_agreement"
            if not _sampled(result_id, reason, self._settings.agreement_sample_rate):
                return False
        else:
            reason = "judge_uncertain"
        queue_ids = (
            (self._settings.wfm_judge_queue_id,)
            if self._settings.wfm_judge_queue_id
            else ()
        )
        messages = [
            (direction, _redact_text(text) or "", timestamp)
            for direction, text, timestamp in conversation.messages
        ]
        from echo_v2.services.chat_analysis_worker import ConversationInput
        from echo_v2.services.waiting_for_me_analyzer import _build_user_message

        safe_conversation = ConversationInput(
            user_id="evaluation",
            chat_id="evaluation",
            target_version=result.target_version,
            messages=messages,
        )
        input_value = {
            "system_prompt": get_prompt(result.prompt_version or "v0"),
            "user_message": _build_user_message(safe_conversation),
        }
        analyzer_output = _wfm_output(result)
        judge_output = {
            "score": score,
            "verdict": "correct"
            if score >= 1.0
            else "incorrect"
            if score <= 0.0
            else "uncertain",
            "explanation": _redact_text(judge_result.explanation),
        }
        signal_id = f"wfm-judge:{result_id}"
        payload = _case_payload(
            case_type="wfm",
            analyzer_input=input_value,
            analyzer_output=analyzer_output,
            judge_output=judge_output,
            metadata={
                "analyzer_model": result.model,
                "analyzer_prompt_version": result.prompt_version,
                "analyzer_version": result.analyzer_version,
                "target_version": result.target_version,
                "judge_model": self._judge_model(judge_result),
                "judge_prompt_version": getattr(judge_result, "prompt_version", None),
                "judge_label_status": "unverified_candidate",
                "original_execution_at": execution_started_at.isoformat(),
            },
            selection_reason=reason,
            signal={
                "signal_id": signal_id,
                "kind": reason,
                "score": score,
                "comment": _redact_text(judge_result.explanation),
            },
        )
        return await self._enqueue(
            case_key=f"wfm:{result_id}",
            case_type="wfm",
            payload=payload,
            queue_ids=queue_ids,
            execution_at=execution_started_at,
        )

    async def enqueue_user_feedback(self, feedback: WaitingForMeFeedback) -> bool:
        if not self.enabled:
            return False
        negative = feedback.verdict in {
            FeedbackVerdict.FALSE_POSITIVE,
            FeedbackVerdict.FALSE_NEGATIVE,
        }
        if negative and not self._settings.negative_feedback_enabled:
            return False
        if not negative:
            if feedback.verdict is not FeedbackVerdict.CORRECT:
                return False
            sample_key = (
                feedback.result_id or feedback.id or feedback.provider_message_id or ""
            )
            if not _sampled(
                sample_key,
                "positive-user-feedback",
                self._settings.positive_feedback_sample_rate,
            ):
                return False

        result = (
            await self._wfm_results.get_by_id(feedback.result_id)
            if feedback.result_id
            else None
        )
        if result is not None and result.created_at is not None:
            execution_at = result.created_at
        else:
            execution_at = feedback.created_at or datetime.now(timezone.utc)
        if not self._within_retention(execution_at):
            return False
        snapshot = (
            result.conversation_snapshot
            if result is not None
            else feedback.conversation_snapshot
        )
        if not snapshot or not snapshot.get("messages"):
            return False

        queue_ids = (
            (self._settings.user_feedback_queue_id,)
            if self._settings.user_feedback_queue_id
            else ()
        )
        signal_id = feedback.id or _stable_uuid(
            f"feedback:{feedback.user_id}:{feedback.result_id}:{feedback.provider_message_id}"
        )
        result_output = _wfm_result_output(result) if result is not None else None
        case_type = "wfm" if feedback.result_id else "wfm_user_feedback"
        analyzer_message = _snapshot_analyzer_message(snapshot.get("messages", []))
        if analyzer_message is None:
            return False
        analyzer_input = {
            "system_prompt": (
                get_prompt(result.prompt_version or "v0")
                if result is not None
                else None
            ),
            "user_message": analyzer_message,
        }
        payload = _case_payload(
            case_type=case_type,
            analyzer_input=analyzer_input,
            analyzer_output=result_output,
            judge_output=None,
            metadata={
                "analyzer_model": result.model if result is not None else None,
                "analyzer_prompt_version": (
                    result.prompt_version if result is not None else None
                ),
                "analyzer_version": result.analyzer_version
                if result is not None
                else None,
                "feedback_target_version": feedback.target_version,
                "user_feedback_status": "user_reported",
                "original_execution_at": execution_at.isoformat(),
            },
            selection_reason=f"user_{feedback.verdict.value}",
            signal={
                "signal_id": f"user-feedback:{signal_id}",
                "kind": f"user_{feedback.verdict.value}",
                "value": feedback.verdict.value,
            },
        )
        case_key = (
            f"wfm:{feedback.result_id}"
            if feedback.result_id
            else f"wfm-feedback:{signal_id}"
        )
        return await self._enqueue(
            case_key=case_key,
            case_type=case_type,
            payload=payload,
            queue_ids=queue_ids,
            execution_at=execution_at,
        )

    async def publish_guard_judgment(
        self,
        *,
        job: GuardJudgeOutboxJob,
        queue_id: str | None,
    ) -> tuple[str, str]:
        if not self.enabled:
            raise RuntimeError("LangSmith evaluation publishing is disabled")
        execution_at = job.created_at or datetime.now(timezone.utc)
        if not self._within_retention(execution_at):
            raise EvaluationCaseExpired(
                "Guard judge snapshot exceeded the export age limit"
            )
        if not job.judge_result:
            raise EvaluationCaseInvalid("Guard judge result is unavailable")
        score = _number(job.judge_result.get("score"))
        if score is None or not math.isfinite(score) or not 0.0 <= score <= 1.0:
            raise EvaluationCaseInvalid("Guard judge result has an invalid score")
        try:
            analyzer_input, evidence_ids = _safe_guard_input(job.serialized_input)
        except (TypeError, ValueError) as exc:
            raise EvaluationCaseInvalid("Guard analyzer input is invalid") from exc

        analyzer_output = _sanitize_export_value(
            job.analyzer_output, evidence_ids=evidence_ids
        )
        judge_output = _safe_guard_judge_output(job.judge_result, evidence_ids)
        selection_reason = _guard_selection_reason(job, analyzer_output)
        signal = {
            "signal_id": f"guard-judge:{job.guard_type}:{job.assessment_id}",
            "kind": selection_reason,
            "score": _number(job.judge_result.get("score")),
            "comment": _redact_text(job.judge_result.get("explanation")),
        }
        payload = _case_payload(
            case_type=f"guard_{job.guard_type}",
            analyzer_input={
                "production_analyzer_input": analyzer_input,
                "production_analyzer_user_message": json.dumps(
                    analyzer_input, ensure_ascii=False, separators=(",", ":")
                ),
                "production_analyzer_policy": job.analyzer_policy,
            },
            analyzer_output=analyzer_output,
            judge_output=judge_output,
            metadata={
                "analyzer_model": job.analyzer_model,
                "analyzer_prompt_version": job.analyzer_prompt_version,
                "analyzer_version": job.analyzer_version,
                "judge_model": job.configured_judge_model,
                "judge_prompt_version": job.judge_prompt_version,
                "judge_label_status": "unverified_candidate",
                "original_execution_at": execution_at.isoformat(),
            },
            selection_reason=selection_reason,
            signal=signal,
        )
        return await self._publish_case(
            case_key=f"guard:{job.guard_type}:{job.assessment_id}",
            payload=payload,
            queue_ids=(queue_id,) if queue_id else (),
            execution_at=execution_at,
            run_id=_stable_uuid(f"guard-judge:{job.id}"),
        )

    async def run_once(self, *, limit: int = 10) -> bool:
        now = datetime.now(timezone.utc)
        await self._repository.expire_due(now=now)
        await self._repository.cleanup_terminal_before(cutoff=now - timedelta(days=30))
        if not self.enabled:
            return False
        jobs = await self._repository.claim_due(limit=limit, lease_seconds=180)
        for job in jobs:
            try:
                if job.expires_at <= datetime.now(timezone.utc):
                    await self._repository.expire_due(now=datetime.now(timezone.utc))
                    continue
                await self._publish_outbox_job(job)
                await self._repository.mark_completed(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - isolate all SDK failures
                _logger.warning(
                    "evaluation publication failed case_id=%s error_type=%s",
                    job.id,
                    type(exc).__name__,
                )
                await self._repository.retry_or_fail(job, error=type(exc).__name__)
        return bool(jobs)

    async def run_loop(self) -> None:
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - cleanup loop must survive failures
                _logger.error(
                    "evaluation publication worker failed error_type=%s",
                    type(exc).__name__,
                )
            await asyncio.sleep(30)

    async def _enqueue(
        self,
        *,
        case_key: str,
        case_type: str,
        payload: dict[str, Any],
        queue_ids: tuple[str, ...],
        execution_at: datetime,
    ) -> bool:
        if not self._within_retention(execution_at):
            return False
        try:
            publication = await self._repository.enqueue_case(
                case_key=case_key,
                case_type=case_type,
                payload=payload,
                queue_ids=queue_ids,
                expires_at=execution_at + timedelta(days=self._settings.max_age_days),
            )
            return publication.status != "expired"
        except Exception as exc:  # noqa: BLE001 - core feedback must not fail
            _logger.error(
                "failed to persist evaluation publication candidate error_type=%s",
                type(exc).__name__,
            )
            return False

    async def _publish_outbox_job(self, job: EvaluationPublication) -> None:
        run_id = job.run_id or _stable_uuid(f"evaluation:{job.id}")
        start_time = job.run_start_time or _payload_start_time(job.payload)
        await self._publish_run(
            run_id=run_id,
            start_time=start_time,
            payload=job.payload,
            update_existing=job.run_id is not None,
        )
        if not await self._repository.mark_run_created(
            job,
            run_id=run_id,
            run_start_time=start_time,
        ):
            return
        for queue_id in job.queue_ids:
            if queue_id in job.queued_queue_ids:
                continue
            if not await self._queue_contains(queue_id, run_id):
                await self._add_to_queue(
                    queue_id=queue_id,
                    run_id=run_id,
                    start_time=start_time,
                )
            if not await self._repository.mark_queue_added(job, queue_id=queue_id):
                return
        await self._publish_feedback_signals(
            run_id=run_id,
            start_time=start_time,
            payload=job.payload,
        )

    async def _publish_case(
        self,
        *,
        case_key: str,
        payload: dict[str, Any],
        queue_ids: tuple[str, ...],
        execution_at: datetime,
        run_id: str,
    ) -> tuple[str, str]:
        if self._client is None:
            raise RuntimeError("LangSmith client is unavailable")
        if not self._within_retention(execution_at):
            raise EvaluationCaseExpired("evaluation case exceeded the export age limit")
        start_time = execution_at.isoformat()
        await self._publish_run(
            run_id=run_id,
            start_time=start_time,
            payload=payload,
            update_existing=False,
        )
        session_id = await self._project_id()
        await self._publish_feedback_signals(
            run_id=run_id,
            start_time=start_time,
            payload=payload,
            session_id=session_id,
        )
        for queue_id in queue_ids:
            if not await self._queue_contains(queue_id, run_id):
                await self._add_to_queue(
                    queue_id=queue_id,
                    run_id=run_id,
                    start_time=start_time,
                    session_id=session_id,
                )
        _logger.info(
            "published LangSmith evaluation case type=%s",
            payload["metadata"]["case_type"],
        )
        return run_id, start_time

    async def _publish_run(
        self,
        *,
        run_id: str,
        start_time: str,
        payload: dict[str, Any],
        update_existing: bool,
    ) -> None:
        client = self._get_client()
        started = _parse_datetime(start_time)
        metadata = payload["metadata"]
        outputs = payload["outputs"]
        if update_existing:
            await asyncio.to_thread(
                client.update_run,
                run_id,
                outputs=outputs,
                extra={"metadata": metadata},
                end_time=started,
            )
        else:
            await asyncio.to_thread(
                client.create_run,
                name=f"echo.evaluation.{metadata['case_type']}",
                inputs=payload["inputs"],
                run_type="chain",
                id=UUID(run_id),
                project_name=self._settings.project_name,
                start_time=started,
                end_time=started,
                outputs=outputs,
                extra={"metadata": metadata},
            )
        await asyncio.to_thread(client.flush)

    async def _publish_feedback_signals(
        self,
        *,
        run_id: str,
        start_time: str,
        payload: dict[str, Any],
        session_id: str | None = None,
    ) -> None:
        client = self._get_client()
        signals = payload.get("signals", [])
        if not signals:
            return
        if session_id is None:
            session_id = await self._project_id()
        if not session_id:
            raise RuntimeError("LANGSMITH_PROJECT_ID could not be resolved")
        from langsmith.utils import LangSmithNotFoundError

        for signal in signals:
            feedback_id = UUID(_stable_uuid(f"feedback:{signal['signal_id']}"))
            try:
                await asyncio.to_thread(client.read_feedback, feedback_id)
                continue
            except LangSmithNotFoundError:
                pass
            score = signal.get("score")
            value = signal.get("value")
            await asyncio.to_thread(
                client.create_feedback,
                run_id=run_id,
                trace_id=run_id,
                key=str(signal["kind"]),
                score=score,
                value=value,
                comment=signal.get("comment"),
                feedback_id=feedback_id,
                session_id=session_id,
                start_time=_parse_datetime(start_time),
                extend_trace_retention=False,
            )
        await asyncio.to_thread(client.flush)

    async def _queue_contains(self, queue_id: str, run_id: str) -> bool:
        client = self._get_client()
        list_items = client.annotation_queues.items.list
        for status in ("needs_my_review", "needs_others_review", "archived"):
            kwargs = {
                "queue_id": queue_id,
                "status": status,
                "item_type": "RUN",
                "page_size": 100,
            }
            cursor = (
                await list_items(**kwargs)
                if inspect.iscoroutinefunction(list_items)
                else await asyncio.to_thread(list_items, **kwargs)
            )
            if inspect.isawaitable(cursor):
                cursor = await cursor
            if hasattr(cursor, "__aiter__"):
                async for item in cursor:
                    if _item_run_id(item) == run_id:
                        return True
            else:
                items = await asyncio.to_thread(list, cursor)
                if any(_item_run_id(item) == run_id for item in items):
                    return True
        return False

    async def _add_to_queue(
        self,
        *,
        queue_id: str,
        run_id: str,
        start_time: str,
        session_id: str | None = None,
    ) -> None:
        client = self._get_client()
        project_id = session_id or await self._project_id()
        if not project_id:
            raise RuntimeError("LANGSMITH_PROJECT_ID is required for annotation queues")
        await client.annotation_queues.items.create(
            queue_id=queue_id,
            items=[
                {
                    "item_type": "RUN",
                    "run_id": run_id,
                    "project_id": project_id,
                    "start_time": start_time,
                }
            ],
            extend_trace_retention=False,
            timeout=30.0,
        )

    async def _project_id(self) -> str | None:
        if self._settings.project_id:
            return self._settings.project_id
        client = self._get_client()
        project = await asyncio.to_thread(
            client.read_project, project_name=self._settings.project_name
        )
        return str(project.id) if project is not None else None

    def _get_client(self) -> Any:
        if self._client is None:
            from langsmith import Client

            self._client = Client(
                hide_inputs=False,
                hide_outputs=False,
                hide_metadata=False,
                tracing_sampling_rate=1.0,
            )
        return self._client

    def _within_retention(self, execution_at: datetime) -> bool:
        now = datetime.now(timezone.utc)
        if execution_at.tzinfo is None:
            execution_at = execution_at.replace(tzinfo=timezone.utc)
        return (
            0
            <= (now - execution_at).total_seconds()
            <= self._settings.max_age_days * 86400
        )

    @staticmethod
    def _judge_model(result: Any) -> str | None:
        return getattr(result, "model", None)


class EvaluationCaseExpired(RuntimeError):
    pass


class EvaluationCaseInvalid(RuntimeError):
    pass


def _case_payload(
    *,
    case_type: str,
    analyzer_input: dict[str, Any],
    analyzer_output: dict[str, Any] | None,
    judge_output: dict[str, Any] | None,
    metadata: dict[str, Any],
    selection_reason: str,
    signal: dict[str, Any],
) -> dict[str, Any]:
    signals = [signal]
    outputs: dict[str, Any] = {
        "analyzer_output": analyzer_output,
        "judge_output": judge_output,
        "feedback_signals": [
            {key: value for key, value in signal.items() if key != "signal_id"}
        ],
    }
    return {
        "inputs": {"analyzer_type": case_type, "analyzer_input": analyzer_input},
        "outputs": outputs,
        "metadata": {
            **metadata,
            "case_type": case_type,
            "selection_reasons": [selection_reason],
            "input_redaction": "phones_emails_urls_secrets_and_structured_ids",
        },
        "signals": signals,
        "selection_reasons": [selection_reason],
    }


def _wfm_output(result: WaitingForMeResult) -> dict[str, Any]:
    return {
        "decision": result.decision.value,
        "next_owner": result.next_owner.value if result.next_owner else None,
        "open_obligation": _redact_text(result.open_obligation),
        "confidence": result.confidence,
        "reason": _redact_text(result.reason),
        "summary": _redact_text(result.summary),
        "target_version": result.target_version,
    }


def _wfm_result_output(result: WaitingForMeResult) -> dict[str, Any]:
    return _wfm_output(result)


def _snapshot_analyzer_message(messages: Any) -> str | None:
    if not isinstance(messages, list) or not messages:
        return None
    safe_messages: list[tuple[str, str, datetime]] = []
    for message in messages:
        if not isinstance(message, dict):
            return None
        timestamp = message.get("timestamp")
        if isinstance(timestamp, str):
            if timestamp.endswith("Z"):
                timestamp = f"{timestamp[:-1]}+00:00"
            try:
                timestamp = datetime.fromisoformat(timestamp)
            except ValueError:
                return None
        if not isinstance(timestamp, datetime):
            return None
        safe_messages.append(
            (
                str(message.get("direction") or ""),
                _redact_text(message.get("text")) or "",
                timestamp,
            )
        )
    from echo_v2.services.chat_analysis_worker import ConversationInput
    from echo_v2.services.waiting_for_me_analyzer import _build_user_message

    conversation = ConversationInput(
        user_id="evaluation",
        chat_id="evaluation",
        target_version=0,
        messages=safe_messages,
    )
    return _build_user_message(conversation)


def _safe_guard_input(serialized_input: str) -> tuple[dict[str, Any], dict[str, str]]:
    source = json.loads(serialized_input)
    if not isinstance(source, dict):
        raise TypeError("Guard input must be a JSON object")
    value: dict[str, Any] = {}
    child = source.get("monitored_child")
    if isinstance(child, dict):
        value["monitored_child"] = {"role": "child"}
    chat = source.get("chat")
    if isinstance(chat, dict):
        value["chat"] = {"type": chat.get("type")}
    window = source.get("window")
    if isinstance(window, dict):
        value["window"] = {
            key: window[key]
            for key in (
                "timezone",
                "start",
                "end",
                "truncated",
                "omitted_message_count",
            )
            if key in window
        }
    id_map: dict[str, str] = {}
    messages = source.get("messages")
    if isinstance(messages, list):
        safe_messages = []
        for index, message in enumerate(messages, 1):
            if not isinstance(message, dict):
                continue
            original_id = str(message.get("id", f"message-{index}"))
            replacement = f"message-{index:03d}"
            id_map[original_id] = replacement
            safe_messages.append(
                {
                    "id": replacement,
                    "sender": _safe_sender_role(message.get("sender")),
                    "text": _redact_text(message.get("text")),
                }
            )
        value["messages"] = safe_messages
    prior = source.get("unresolved_prior_concern")
    if isinstance(prior, dict):
        safe_prior = {
            key: prior[key]
            for key in (
                "parent_should_know",
                "child_role",
                "created_at",
                "first_detected_at",
                "last_evidence_at",
            )
            if key in prior
        }
        for field in ("summary", "reason"):
            if isinstance(prior.get(field), str):
                safe_prior[field] = _redact_text(prior[field])
        evidence_ids = prior.get("evidence_message_ids")
        if isinstance(evidence_ids, list):
            safe_prior["evidence_message_ids"] = [
                _map_evidence_id(id_map, str(value)) for value in evidence_ids
            ]
        value["unresolved_prior_concern"] = safe_prior
    return value, id_map


def _safe_guard_judge_output(
    judge_result: dict[str, Any], id_map: dict[str, str]
) -> dict[str, Any]:
    sanitized = _sanitize_export_value(judge_result, evidence_ids=id_map)
    return sanitized if isinstance(sanitized, dict) else {}


def _sanitize_export_value(
    value: Any,
    *,
    evidence_ids: dict[str, str],
    key: str = "",
) -> Any:
    private_fields = {
        "assessment_id",
        "chat_id",
        "child_user_id",
        "context_hash",
        "diagnostics",
        "evaluation_metadata",
        "id",
        "name",
        "phone",
        "phone_number",
        "sender_id",
        "sender_name",
        "user_id",
    }
    if isinstance(value, dict):
        return {
            name: _sanitize_export_value(item, evidence_ids=evidence_ids, key=name)
            for name, item in value.items()
            if name.lower() not in private_fields
        }
    if isinstance(value, (list, tuple)):
        if key.lower() in {"evidence_message_ids", "input_message_ids"}:
            return [_map_evidence_id(evidence_ids, str(item)) for item in value]
        return [
            _sanitize_export_value(item, evidence_ids=evidence_ids, key=key)
            for item in value
        ]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def _guard_selection_reason(
    job: GuardJudgeOutboxJob, analyzer_output: dict[str, Any]
) -> str:
    result = job.judge_result or {}
    verdict = result.get("verdict")
    correction = result.get("expected_correction")
    decision_key = (
        "parent_should_know" if job.guard_type == "security" else "significant_exposure"
    )
    analyzer_decision = analyzer_output.get(decision_key)
    if (
        isinstance(correction, dict)
        and correction.get("decision") is True
        and analyzer_decision is not True
    ):
        return "judge_potential_missed"
    if verdict == "incorrect":
        return "judge_disagreement"
    if verdict == "uncertain":
        return "judge_uncertain"
    return "random_audit"


def _safe_sender_role(value: Any) -> str:
    role = str(value or "").strip().lower()
    if role == "child":
        return "child"
    if role.startswith("other"):
        return "other"
    return "participant"


def _map_evidence_id(id_map: dict[str, str], value: str) -> str:
    return id_map.get(value, "evidence-not-in-input")


def _item_run_id(item: Any) -> str:
    if isinstance(item, dict):
        run_id = item.get("run_id")
        nested = item.get("item")
    else:
        run_id = getattr(item, "run_id", None)
        nested = getattr(item, "item", None)
    if run_id:
        return str(run_id)
    if isinstance(nested, dict):
        return str(nested.get("run_id", ""))
    return str(getattr(nested, "run_id", ""))


_URL_PATTERN = re.compile(r"https?://\S+", re.IGNORECASE)
_PHONE_PATTERN = re.compile(r"(?<!\w)\+?\d[\d ().-]{7,}\d(?!\w)")
_EMAIL_PATTERN = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
_BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_SECRET_LABEL_PATTERN = re.compile(
    r"(?i)\b(api[_ -]?key|access[_ -]?token|secret|password|token)\b"
    r"\s*(?:[:=]|\bis\b)\s*[^\s,;]+"
)
_SECRET_PREFIX_PATTERN = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AIza[A-Za-z0-9_-]{30,}|AKIA[A-Z0-9]{16})\b"
)


def _redact_text(value: str | None) -> str | None:
    if value is None:
        return None
    value = _URL_PATTERN.sub("[URL REDACTED]", value)
    value = _BEARER_PATTERN.sub("Bearer [SECRET REDACTED]", value)
    value = _SECRET_LABEL_PATTERN.sub(r"\1=[SECRET REDACTED]", value)
    value = _SECRET_PREFIX_PATTERN.sub("[SECRET REDACTED]", value)
    value = _EMAIL_PATTERN.sub("[EMAIL REDACTED]", value)
    return _PHONE_PATTERN.sub("[PHONE REDACTED]", value)


def _number(value: Any) -> float | None:
    return (
        float(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool)
        else None
    )


def _payload_start_time(payload: dict[str, Any]) -> str:
    return str(payload["metadata"]["original_execution_at"])


def _parse_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def _stable_uuid(value: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"echo-v2:{value}"))


def _sampled(key: str, reason: str, rate: float) -> bool:
    if rate <= 0.0:
        return False
    if rate >= 1.0:
        return True
    value = int.from_bytes(
        hashlib.sha256(f"{key}:{reason}".encode()).digest()[:8], "big"
    )
    return value / (2**64) < rate


def _enabled_env(name: str, *, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes"}


def _int_env(name: str, default: int) -> int | None:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        _logger.error("invalid %s", name)
        return None


def _rate_env(name: str, default: float) -> float | None:
    try:
        rate = float(os.environ.get(name, str(default)))
    except ValueError:
        _logger.error("invalid %s", name)
        return None
    if not 0 <= rate <= 1:
        _logger.error("invalid %s", name)
        return None
    return rate


def _valid_rate(rate: float) -> bool:
    return 0 <= rate <= 1
