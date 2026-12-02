from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langsmith.utils import LangSmithNotFoundError

from echo_v2.domain.feedback import FeedbackVerdict, WaitingForMeFeedback
from echo_v2.domain.guard_judge_evaluation import GuardJudgeOutboxJob
from echo_v2.domain.waiting_for_me import (
    NextOwner,
    WaitingForMeDecision,
    WaitingForMeResult,
)
from echo_v2.persistence.evaluation_publications import EvaluationPublication
from echo_v2.services.analysis_judge import JudgeResult
from echo_v2.services.chat_analysis_worker import ConversationInput
from echo_v2.services.evaluation_publisher import (
    EvaluationCaseExpired,
    EvaluationCaseInvalid,
    EvaluationPublisherSettings,
    LangSmithEvaluationPublisher,
    _map_evidence_id,
    _number,
    _parse_datetime,
    _redact_text,
    _safe_sender_role,
    _sampled,
    _snapshot_analyzer_message,
    _stable_uuid,
)

NOW = datetime.now(timezone.utc) - timedelta(minutes=1)


def test_publisher_helper_edge_cases():
    assert _safe_sender_role("child") == "child"
    assert _safe_sender_role("other_2") == "other"
    assert _safe_sender_role("person@example.test") == "participant"
    assert _map_evidence_id({"m1": "message-001"}, "m1") == "message-001"
    assert _map_evidence_id({}, "unknown") == "evidence-not-in-input"
    assert _number(False) is None
    assert _number("0.4") is None
    assert _number(0.4) == 0.4
    assert _safe_sender_role(None) == "participant"
    assert _parse_datetime(NOW.isoformat()) == NOW
    assert _parse_datetime(NOW.replace(tzinfo=None).isoformat()).tzinfo == timezone.utc
    assert _snapshot_analyzer_message([]) is None
    assert (
        _snapshot_analyzer_message([{"direction": "inbound", "text": "missing time"}])
        is None
    )
    assert (
        _snapshot_analyzer_message(
            [{"direction": "inbound", "text": "Hi", "timestamp": NOW.isoformat()}]
        )
        == f"Conversation:\n[{NOW.strftime('%Y-%m-%d %H:%M')}] them: Hi"
    )
    assert _stable_uuid("same") == _stable_uuid("same")
    assert _sampled("case", "disagreement", 0.0) is False
    assert _sampled("case", "disagreement", 1.0) is True
    assert _sampled("case", "agreement", 0.5) in {True, False}
    assert _redact_text(None) is None
    redacted = _redact_text(
        "Phone +972501234567 email private@example.test https://example.test Bearer abc123 "
        "API_KEY=sk-12345678901234567890 password is exposed-value"
    )
    assert redacted is not None
    assert "972501234567" not in redacted
    assert "https://example.test" not in redacted
    assert "private@example.test" not in redacted
    assert "abc123" not in redacted
    assert "sk-12345678901234567890" not in redacted


@pytest.fixture(autouse=True)
def _langsmith_environment(monkeypatch):
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-test-key")


class InMemoryPublicationRepository:
    def __init__(self) -> None:
        self.rows: dict[str, EvaluationPublication] = {}

    async def enqueue_case(
        self, *, case_key, case_type, payload, queue_ids, expires_at
    ):
        existing = self.rows.get(case_key)
        if existing is None:
            row = EvaluationPublication(
                id=str(uuid4()),
                case_key=case_key,
                case_type=case_type,
                payload=deepcopy(payload),
                queue_ids=tuple(queue_ids),
                queued_queue_ids=(),
                status="pending",
                revision=1,
                attempt_count=0,
                next_attempt_at=NOW,
                lease_expires_at=None,
                lease_token=None,
                run_id=None,
                run_start_time=None,
                created_at=NOW,
                expires_at=expires_at,
            )
            self.rows[case_key] = row
            return row
        signals = list(existing.payload.get("signals", []))
        known = {signal["signal_id"] for signal in signals}
        signals.extend(
            signal
            for signal in payload.get("signals", [])
            if signal["signal_id"] not in known
        )
        merged = deepcopy(existing.payload)
        merged["signals"] = signals
        merged["selection_reasons"] = list(
            dict.fromkeys(
                [
                    *merged.get("selection_reasons", []),
                    *payload.get("selection_reasons", []),
                ]
            )
        )
        merged["outputs"]["feedback_signals"] = [
            {key: value for key, value in signal.items() if key != "signal_id"}
            for signal in signals
        ]
        merged["outputs"]["judge_output"] = payload["outputs"].get(
            "judge_output"
        ) or existing.payload["outputs"].get("judge_output")
        revision = existing.revision + (
            len(signals) != len(existing.payload.get("signals", []))
        )
        row = EvaluationPublication(
            **{
                **existing.__dict__,
                "payload": merged,
                "queue_ids": tuple(dict.fromkeys([*existing.queue_ids, *queue_ids])),
                "revision": revision,
                "status": "pending"
                if revision != existing.revision
                else existing.status,
                "expires_at": min(existing.expires_at, expires_at),
            }
        )
        self.rows[case_key] = row
        return row

    async def claim_due(self, *, limit=10, lease_seconds=120):
        jobs = []
        for key, row in list(self.rows.items()):
            if row.status not in {"pending", "running"} or row.expires_at <= NOW:
                continue
            if len(jobs) >= limit:
                break
            token = str(uuid4())
            row = EvaluationPublication(
                **{
                    **row.__dict__,
                    "status": "running",
                    "attempt_count": row.attempt_count + 1,
                    "lease_token": token,
                    "lease_expires_at": NOW + timedelta(seconds=lease_seconds),
                }
            )
            self.rows[key] = row
            jobs.append(row)
        return jobs

    async def mark_run_created(self, job, *, run_id, run_start_time):
        row = self.rows[job.case_key]
        self.rows[job.case_key] = EvaluationPublication(
            **{**row.__dict__, "run_id": run_id, "run_start_time": run_start_time}
        )
        return True

    async def mark_queue_added(self, job, *, queue_id):
        row = self.rows[job.case_key]
        self.rows[job.case_key] = EvaluationPublication(
            **{
                **row.__dict__,
                "queued_queue_ids": tuple(
                    dict.fromkeys([*row.queued_queue_ids, queue_id])
                ),
            }
        )
        return True

    async def mark_completed(self, job):
        row = self.rows[job.case_key]
        status = "completed" if row.revision == job.revision else "pending"
        self.rows[job.case_key] = EvaluationPublication(
            **{
                **row.__dict__,
                "status": status,
                "lease_token": None,
                "lease_expires_at": None,
            }
        )
        return True

    async def retry_or_fail(self, job, *, error, max_attempts=5, backoff_seconds=60):
        row = self.rows[job.case_key]
        self.rows[job.case_key] = EvaluationPublication(
            **{
                **row.__dict__,
                "status": "failed" if job.attempt_count >= max_attempts else "pending",
                "lease_token": None,
                "lease_expires_at": None,
            }
        )
        return True

    async def cleanup_terminal_before(self, *, cutoff, limit=500):
        return 0

    async def expire_due(self, *, now):
        count = 0
        for key, row in list(self.rows.items()):
            if row.expires_at <= now:
                self.rows[key] = EvaluationPublication(
                    **{
                        **row.__dict__,
                        "payload": {},
                        "queue_ids": (),
                        "queued_queue_ids": (),
                        "status": "expired",
                    }
                )
                count += 1
        return count


class FakeItems:
    def __init__(self) -> None:
        self.items: dict[str, list[dict]] = {}
        self.create_calls: list[dict] = []

    async def list(self, *, queue_id, status, item_type, **kwargs):
        async def items():
            for item in self.items.get(queue_id, []):
                yield item

        return items()

    async def create(self, *, queue_id, items, extend_trace_retention, timeout):
        self.create_calls.append(
            {
                "queue_id": queue_id,
                "items": items,
                "extend_trace_retention": extend_trace_retention,
            }
        )
        self.items.setdefault(queue_id, []).extend(deepcopy(items))
        return {"items": items}


class FakeClient:
    def __init__(self) -> None:
        self.runs: dict[str, dict] = {}
        self.feedback: dict[str, dict] = {}
        self.annotation_queues = SimpleNamespace(items=FakeItems())
        self.flushes = 0
        self.fail_create_run = False

    def create_run(self, *, id, **kwargs) -> None:
        if self.fail_create_run:
            raise RuntimeError("LangSmith unavailable")
        self.runs[str(id)] = deepcopy(kwargs)

    def update_run(self, run_id, **kwargs) -> None:
        self.runs[str(run_id)].update(deepcopy(kwargs))

    def create_feedback(self, *, feedback_id, **kwargs) -> None:
        self.feedback[str(feedback_id)] = deepcopy(kwargs)

    def read_feedback(self, feedback_id):
        if str(feedback_id) not in self.feedback:
            raise LangSmithNotFoundError("not found")
        return self.feedback[str(feedback_id)]

    def flush(self) -> None:
        self.flushes += 1

    def read_project(self, *, project_name):
        return SimpleNamespace(id="project-id", name=project_name)


class FakeWfmResults:
    def __init__(self, result: WaitingForMeResult | None) -> None:
        self.result = result

    async def get_by_id(self, _result_id: str):
        return self.result


def _settings(**changes) -> EvaluationPublisherSettings:
    values = {
        "enabled": True,
        "content_export_approved": True,
        "retention_verified": True,
        "environment": "test",
        "max_age_days": 7,
        "agreement_sample_rate": 0.01,
        "negative_feedback_enabled": True,
        "positive_feedback_sample_rate": 0.0,
        "project_name": "echo-test",
        "project_id": "project-id",
        "wfm_judge_queue_id": "judge-queue",
        "user_feedback_queue_id": "user-queue",
    }
    values.update(changes)
    return EvaluationPublisherSettings(**values)


def _publisher(repo=None, client=None, results=None, **settings):
    return LangSmithEvaluationPublisher(
        repository=repo or InMemoryPublicationRepository(),
        wfm_results=results or FakeWfmResults(None),
        settings=_settings(**settings),
        client=client or FakeClient(),
    )


def _wfm_result(created_at=NOW):
    return WaitingForMeResult(
        decision=WaitingForMeDecision.WAITING_FOR_ME,
        next_owner=NextOwner.USER,
        open_obligation="reply to a request",
        confidence=0.91,
        reason="The other person asked a question.",
        summary="Reply is pending.",
        target_version=4,
        conversation_snapshot={
            "messages": [
                {
                    "direction": "inbound",
                    "text": "Can you send the file?",
                    "timestamp": NOW.isoformat(),
                }
            ]
        },
        model="analyzer-model",
        prompt_version="v4.1",
        analyzer_version="analyzer-v7",
        created_at=created_at,
    )


def _conversation():
    return ConversationInput(
        user_id="private-user-id",
        chat_id="private-chat-id",
        target_version=4,
        messages=[("inbound", "Can you send the file?", NOW)],
    )


def test_settings_defaults_and_invalid_environment_values_fail_closed(monkeypatch):
    from echo_v2.services.evaluation_publisher import EvaluationPublisherSettings

    for name in (
        "LANGSMITH_EVAL_PUBLISHING_ENABLED",
        "LANGSMITH_EVAL_CONTENT_EXPORT_APPROVED",
        "LANGSMITH_EVAL_RETENTION_VERIFIED",
        "LANGSMITH_EVAL_MAX_AGE_DAYS",
        "LANGSMITH_EVAL_AGREEMENT_SAMPLE_RATE",
        "LANGSMITH_EVAL_POSITIVE_FEEDBACK_SAMPLE_RATE",
        "LANGSMITH_EVAL_NEGATIVE_FEEDBACK_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = EvaluationPublisherSettings.from_env()
    assert not settings.enabled
    assert settings.max_age_days == 7
    assert settings.agreement_sample_rate == 0.01
    assert settings.positive_feedback_sample_rate == 0.0
    assert settings.negative_feedback_enabled

    monkeypatch.setenv("ECHO_ENVIRONMENT", "evaluation")
    monkeypatch.setenv("LANGSMITH_EVAL_PUBLISHING_ENABLED", "true")
    monkeypatch.setenv("LANGSMITH_EVAL_CONTENT_EXPORT_APPROVED", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "evaluation-project")
    monkeypatch.setenv("LANGSMITH_PROJECT_ID", "project-id")
    enabled = EvaluationPublisherSettings.from_env()
    assert enabled.enabled
    assert enabled.content_export_approved
    assert enabled.environment == "evaluation"
    assert enabled.project_id == "project-id"

    monkeypatch.setenv("LANGSMITH_EVAL_MAX_AGE_DAYS", "30")
    monkeypatch.setenv("LANGSMITH_EVAL_AGREEMENT_SAMPLE_RATE", "nan")
    invalid = EvaluationPublisherSettings.from_env()
    assert invalid.max_age_days == 0
    assert invalid.agreement_sample_rate < 0
    monkeypatch.setenv("LANGSMITH_EVAL_MAX_AGE_DAYS", "not-an-integer")
    monkeypatch.setenv("LANGSMITH_EVAL_AGREEMENT_SAMPLE_RATE", "not-a-rate")
    parse_error = EvaluationPublisherSettings.from_env()
    assert parse_error.max_age_days == 0
    assert parse_error.agreement_sample_rate < 0
    assert not LangSmithEvaluationPublisher(
        repository=InMemoryPublicationRepository(),
        wfm_results=FakeWfmResults(None),
        settings=invalid,
        client=FakeClient(),
    ).enabled


def test_publisher_uses_dedicated_unmasked_client_only_after_gating(
    monkeypatch: pytest.MonkeyPatch,
):
    created: list[dict[str, object]] = []
    client = FakeClient()

    def fake_client(**kwargs):
        created.append(kwargs)
        return client

    monkeypatch.setattr("langsmith.Client", fake_client)
    publisher = _publisher()
    publisher._client = None
    assert publisher.enabled
    assert publisher._get_client() is client
    assert created == [
        {
            "hide_inputs": False,
            "hide_outputs": False,
            "hide_metadata": False,
            "tracing_sampling_rate": 1.0,
        }
    ]


def test_production_publishing_fails_closed_without_retention_approval(monkeypatch):
    monkeypatch.setenv("LANGSMITH_API_KEY", "test-key")
    publisher = _publisher(
        environment="production",
        enabled=True,
        content_export_approved=True,
        retention_verified=False,
    )
    assert not publisher.enabled


def test_timestamp_gate_rejects_future_and_stale_cases():
    publisher = _publisher()
    assert publisher.can_publish_timestamp(NOW)
    assert not publisher.can_publish_timestamp(NOW - timedelta(days=8))
    assert not publisher.can_publish_timestamp(
        datetime.now(timezone.utc) + timedelta(seconds=1)
    )


def test_run_loop_sleeps_and_can_be_cancelled(monkeypatch: pytest.MonkeyPatch):
    repo = InMemoryPublicationRepository()
    publisher = _publisher(repo=repo, enabled=False)

    async def cancel_sleep(_seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(
        "echo_v2.services.evaluation_publisher.asyncio.sleep", cancel_sleep
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(publisher.run_loop())


def test_worker_expires_claimed_content_before_external_submission():
    class ExpiredClaimRepository(InMemoryPublicationRepository):
        async def claim_due(self, *, limit=10, lease_seconds=120):
            return [
                EvaluationPublication(
                    id=str(uuid4()),
                    case_key="expired",
                    case_type="wfm",
                    payload={},
                    queue_ids=(),
                    queued_queue_ids=(),
                    status="running",
                    revision=1,
                    attempt_count=1,
                    next_attempt_at=NOW,
                    lease_expires_at=NOW + timedelta(seconds=30),
                    lease_token="lease",
                    run_id=None,
                    run_start_time=None,
                    created_at=NOW - timedelta(days=8),
                    expires_at=NOW - timedelta(seconds=1),
                )
            ]

    client = FakeClient()
    publisher = _publisher(repo=ExpiredClaimRepository(), client=client)
    assert asyncio.run(publisher.run_once(limit=1))
    assert not client.runs
    assert not client.feedback
    assert not client.annotation_queues.items.create_calls


def test_candidate_persistence_failure_does_not_propagate():
    class FailingRepository(InMemoryPublicationRepository):
        async def enqueue_case(self, **_kwargs):
            raise RuntimeError("database unavailable")

    publisher = _publisher(repo=FailingRepository())
    assert not asyncio.run(
        publisher.enqueue_wfm_judge(
            result_id="db-failure",
            result=_wfm_result(),
            conversation=_conversation(),
            judge_result=JudgeResult(score=0.0, explanation="disagreement"),
            execution_started_at=NOW,
        )
    )


def test_disabled_publisher_makes_no_remote_calls():
    repo = InMemoryPublicationRepository()
    client = FakeClient()
    publisher = _publisher(repo=repo, client=client, enabled=False)
    assert not asyncio.run(
        publisher.enqueue_wfm_judge(
            result_id="disabled",
            result=_wfm_result(),
            conversation=_conversation(),
            judge_result=JudgeResult(score=0.0, explanation="disagreement"),
            execution_started_at=NOW,
        )
    )
    assert not asyncio.run(publisher.run_once())
    assert not repo.rows
    assert not client.runs
    assert not client.feedback
    assert not client.annotation_queues.items.create_calls
    feedback = WaitingForMeFeedback(
        id="disabled-feedback",
        user_id="synthetic",
        chat_id="synthetic",
        result_id=None,
        target_version=None,
        verdict=FeedbackVerdict.FALSE_POSITIVE,
        conversation_snapshot={
            "messages": [
                {
                    "direction": "inbound",
                    "text": "synthetic",
                    "timestamp": NOW.isoformat(),
                }
            ]
        },
        created_at=NOW,
        expires_at=NOW + timedelta(days=1),
    )
    assert not asyncio.run(publisher.enqueue_user_feedback(feedback))


def test_wfm_disagreement_enqueues_retrospectively_and_uses_existing_queue():
    repo = InMemoryPublicationRepository()
    client = FakeClient()
    publisher = _publisher(repo=repo, client=client)
    result = _wfm_result()
    judge = JudgeResult(
        score=0.0,
        explanation="The analyzer missed the expected action.",
        status="success",
        model="judge-model",
        prompt_version="wfm-judge-v1",
    )

    assert asyncio.run(
        publisher.enqueue_wfm_judge(
            result_id="result-1",
            result=result,
            conversation=_conversation(),
            judge_result=judge,
            execution_started_at=NOW,
        )
    )
    assert not client.runs
    assert asyncio.run(publisher.run_once(limit=1))

    row = repo.rows["wfm:result-1"]
    assert row.status == "completed"
    assert len(client.runs) == 1
    run_id, run = next(iter(client.runs.items()))
    assert run["name"] == "echo.evaluation.wfm"
    assert run["start_time"] == run["end_time"]
    assert run["inputs"]["analyzer_type"] == "wfm"
    assert run["inputs"]["analyzer_input"]["user_message"] == (
        f"Conversation:\n[{NOW.strftime('%Y-%m-%d %H:%M')}] them: Can you send the file?"
    )
    assert run["outputs"]["analyzer_output"]["decision"] == "waiting_for_me"
    assert run["outputs"]["judge_output"]["verdict"] == "incorrect"
    assert "private-user-id" not in str(run)
    assert client.feedback
    assert all(
        feedback["extend_trace_retention"] is False
        for feedback in client.feedback.values()
    )
    assert all(
        feedback["trace_id"] == run_id and feedback["session_id"] == "project-id"
        for feedback in client.feedback.values()
    )
    assert all(
        call["extend_trace_retention"] is False
        for call in client.annotation_queues.items.create_calls
    )
    queue_item = client.annotation_queues.items.create_calls[0]["items"][0]
    assert queue_item["run_id"] == run_id
    assert queue_item["project_id"] == "project-id"
    assert queue_item["start_time"] == NOW.isoformat()

    uncertain_repo = InMemoryPublicationRepository()
    uncertain_client = FakeClient()
    uncertain_publisher = _publisher(
        repo=uncertain_repo,
        client=uncertain_client,
        agreement_sample_rate=0.0,
    )
    assert asyncio.run(
        uncertain_publisher.enqueue_wfm_judge(
            result_id="uncertain-case",
            result=result,
            conversation=_conversation(),
            judge_result=JudgeResult(score=0.5, explanation="uncertain"),
            execution_started_at=NOW,
        )
    )
    asyncio.run(uncertain_publisher.run_once(limit=1))
    assert (
        next(iter(uncertain_client.runs.values()))["outputs"]["judge_output"]["verdict"]
        == "uncertain"
    )


def test_wfm_rejects_invalid_scores_without_publishing():
    repo = InMemoryPublicationRepository()
    publisher = _publisher(repo=repo)
    for score in (None, float("nan"), float("inf"), -0.1, 1.1):
        assert not asyncio.run(
            publisher.enqueue_wfm_judge(
                result_id=f"invalid-{score}",
                result=_wfm_result(),
                conversation=_conversation(),
                judge_result=SimpleNamespace(
                    score=score, explanation="invalid", status="success"
                ),
                execution_started_at=NOW,
            )
        )
    assert not repo.rows


def test_wfm_agreement_sampling_and_judge_failures_are_independent():
    repo = InMemoryPublicationRepository()
    publisher = _publisher(
        repo=repo,
        agreement_sample_rate=0.0,
    )
    good_result = _wfm_result()
    agreement = JudgeResult(score=1.0, explanation="Correct", status="success")
    failed = JudgeResult(score=0.5, explanation="provider timeout", status="failed")
    invalid = JudgeResult(score=0.5, explanation="invalid JSON", status="invalid")

    assert not asyncio.run(
        publisher.enqueue_wfm_judge(
            result_id="agreement",
            result=good_result,
            conversation=_conversation(),
            judge_result=agreement,
            execution_started_at=NOW,
        )
    )
    assert not asyncio.run(
        publisher.enqueue_wfm_judge(
            result_id="failed",
            result=good_result,
            conversation=_conversation(),
            judge_result=failed,
            execution_started_at=NOW,
        )
    )
    assert not asyncio.run(
        publisher.enqueue_wfm_judge(
            result_id="invalid",
            result=good_result,
            conversation=_conversation(),
            judge_result=invalid,
            execution_started_at=NOW,
        )
    )
    assert not repo.rows


def test_user_feedback_creates_a_standalone_run_without_trace_context():
    repo = InMemoryPublicationRepository()
    client = FakeClient()
    publisher = _publisher(repo=repo, client=client)
    feedback = WaitingForMeFeedback(
        id=None,
        user_id="synthetic-user",
        chat_id="synthetic-chat",
        result_id=None,
        target_version=1,
        verdict=FeedbackVerdict.FALSE_POSITIVE,
        conversation_snapshot={
            "messages": [
                {
                    "direction": "inbound",
                    "text": "Synthetic user feedback case.",
                    "timestamp": NOW.isoformat(),
                }
            ]
        },
        provider_message_id="synthetic-event",
        created_at=NOW,
        expires_at=NOW + timedelta(days=1),
    )
    assert asyncio.run(publisher.enqueue_user_feedback(feedback))
    assert asyncio.run(publisher.run_once(limit=1))
    assert len(client.runs) == 1
    run = next(iter(client.runs.values()))
    assert run["name"] == "echo.evaluation.wfm_user_feedback"
    assert "parent_run_id" not in run
    assert "synthetic-user" not in str(run)


def test_feedback_controls_allow_selected_positive_and_disable_negative():
    negative_repo = InMemoryPublicationRepository()
    negative_publisher = _publisher(
        repo=negative_repo,
        negative_feedback_enabled=False,
    )
    negative = WaitingForMeFeedback(
        id="negative-disabled",
        user_id="synthetic-user",
        chat_id="synthetic-chat",
        result_id=None,
        target_version=1,
        verdict=FeedbackVerdict.FALSE_POSITIVE,
        conversation_snapshot={"messages": [{"text": "synthetic"}]},
        provider_message_id="synthetic-event",
        created_at=NOW,
        expires_at=NOW + timedelta(days=7),
    )
    assert not asyncio.run(negative_publisher.enqueue_user_feedback(negative))
    assert not negative_repo.rows

    positive_repo = InMemoryPublicationRepository()
    positive_client = FakeClient()
    positive_publisher = _publisher(
        repo=positive_repo,
        client=positive_client,
        results=FakeWfmResults(_wfm_result()),
        positive_feedback_sample_rate=1.0,
    )
    positive = replace(
        negative,
        id="positive-enabled",
        result_id="positive-result",
        verdict=FeedbackVerdict.CORRECT,
    )
    assert asyncio.run(positive_publisher.enqueue_user_feedback(positive))
    assert asyncio.run(positive_publisher.run_once(limit=1))
    assert len(positive_client.runs) == 1
    assert positive_client.feedback


def test_user_feedback_merges_with_judge_case_without_duplicate_run_or_queue():
    repo = InMemoryPublicationRepository()
    client = FakeClient()
    result = _wfm_result()
    publisher = _publisher(repo=repo, client=client, results=FakeWfmResults(result))
    judge = JudgeResult(score=0.0, explanation="Judge disagreement", status="success")
    asyncio.run(
        publisher.enqueue_wfm_judge(
            result_id="shared-result",
            result=result,
            conversation=_conversation(),
            judge_result=judge,
            execution_started_at=NOW,
        )
    )
    feedback = WaitingForMeFeedback(
        id="feedback-id-1",
        user_id="private-user-id",
        chat_id="private-chat-id",
        result_id="shared-result",
        target_version=4,
        verdict=FeedbackVerdict.FALSE_POSITIVE,
        provider_message_id="private-provider-event-id",
        created_at=NOW + timedelta(minutes=1),
        expires_at=NOW + timedelta(days=90),
    )
    asyncio.run(publisher.enqueue_user_feedback(feedback))
    asyncio.run(publisher.run_once(limit=1))
    asyncio.run(publisher.enqueue_user_feedback(feedback))
    asyncio.run(publisher.run_once(limit=1))

    assert len(client.runs) == 1
    assert len(client.feedback) == 2
    assert len(client.annotation_queues.items.create_calls) == 2
    assert (
        len(
            {
                item["items"][0]["run_id"]
                for item in client.annotation_queues.items.create_calls
            }
        )
        == 1
    )
    outputs = next(iter(client.runs.values()))["outputs"]
    assert {signal["kind"] for signal in outputs["feedback_signals"]} == {
        "judge_disagreement",
        "user_false_positive",
    }


def test_empty_wfm_context_and_positive_feedback_default_are_not_published():
    repo = InMemoryPublicationRepository()
    result = _wfm_result()
    publisher = _publisher(repo=repo, results=FakeWfmResults(result))
    assert not asyncio.run(
        publisher.enqueue_wfm_judge(
            result_id="empty",
            result=result,
            conversation=ConversationInput(
                user_id="u", chat_id="c", target_version=1, messages=[]
            ),
            judge_result=JudgeResult(score=0.0, explanation="disagreement"),
            execution_started_at=NOW,
        )
    )
    positive = WaitingForMeFeedback(
        id="positive-id",
        user_id="synthetic-user",
        chat_id="synthetic-chat",
        result_id="positive-result",
        target_version=1,
        verdict=FeedbackVerdict.CORRECT,
        provider_message_id="synthetic-event",
        created_at=NOW,
        expires_at=NOW + timedelta(days=7),
    )
    assert not asyncio.run(publisher.enqueue_user_feedback(positive))
    assert not repo.rows


def test_user_feedback_missing_snapshot_and_unsupported_verdicts_are_skipped():
    publisher = _publisher(results=FakeWfmResults(None))
    feedback = WaitingForMeFeedback(
        id=None,
        user_id="synthetic-user",
        chat_id="synthetic-chat",
        result_id=None,
        target_version=1,
        verdict=FeedbackVerdict.FALSE_NEGATIVE,
        provider_message_id="synthetic-event",
        created_at=NOW,
        expires_at=NOW + timedelta(days=1),
    )
    assert not asyncio.run(publisher.enqueue_user_feedback(feedback))
    unsupported = SimpleNamespace(verdict="unsupported")
    assert not asyncio.run(publisher.enqueue_user_feedback(unsupported))


def test_user_feedback_for_expired_result_is_not_published():
    old_result = _wfm_result(NOW - timedelta(days=8))
    repo = InMemoryPublicationRepository()
    publisher = _publisher(repo=repo, results=FakeWfmResults(old_result))
    feedback = WaitingForMeFeedback(
        id="old-feedback",
        user_id="synthetic-user",
        chat_id="synthetic-chat",
        result_id="expired-result",
        target_version=1,
        verdict=FeedbackVerdict.FALSE_POSITIVE,
        provider_message_id="synthetic-event",
        created_at=NOW,
        expires_at=NOW + timedelta(days=7),
    )
    assert not asyncio.run(publisher.enqueue_user_feedback(feedback))
    assert not repo.rows


def test_expired_content_is_not_enqueued_or_reconstructed():
    repo = InMemoryPublicationRepository()
    publisher = _publisher(repo=repo, client=FakeClient())
    old = NOW - timedelta(days=8)
    assert not asyncio.run(
        publisher.enqueue_wfm_judge(
            result_id="expired",
            result=_wfm_result(old),
            conversation=_conversation(),
            judge_result=JudgeResult(score=0.0, explanation="disagreement"),
            execution_started_at=old,
        )
    )
    assert not repo.rows


def test_queue_lookup_handles_async_and_sync_paginated_clients():
    repo = InMemoryPublicationRepository()
    client = FakeClient()
    publisher = _publisher(repo=repo, client=client)
    client.annotation_queues.items.items["queue"] = [{"run_id": "existing-run"}]
    assert asyncio.run(publisher._queue_contains("queue", "existing-run"))
    client.annotation_queues.items.items["queue"] = [
        {"run_id": f"run-{index}"} for index in range(125)
    ] + [{"run_id": "beyond-first-page"}]
    assert asyncio.run(publisher._queue_contains("queue", "beyond-first-page"))
    assert not asyncio.run(publisher._queue_contains("queue", "missing-run"))

    class SyncItems:
        def list(self, **_kwargs):
            return [{"run_id": "sync-run"}]

    client.annotation_queues.items = SyncItems()
    assert asyncio.run(publisher._queue_contains("queue", "sync-run"))


def test_project_fallback_reads_configured_project() -> None:
    client = FakeClient()
    publisher = _publisher(client=client, project_id="")
    assert asyncio.run(publisher._project_id()) == "project-id"


def test_queue_add_requires_a_project_id(monkeypatch: pytest.MonkeyPatch):
    publisher = _publisher(project_id="")
    client = publisher._client
    client.read_project = lambda **_kwargs: None
    with pytest.raises(RuntimeError, match="LANGSMITH_PROJECT_ID"):
        asyncio.run(
            publisher._add_to_queue(
                queue_id="queue",
                run_id="run-id",
                start_time=NOW.isoformat(),
            )
        )


def test_guard_selected_case_is_published_when_no_queue_is_configured():
    repo = InMemoryPublicationRepository()
    client = FakeClient()
    publisher = _publisher(repo=repo, client=client)
    job = GuardJudgeOutboxJob(
        id=str(uuid4()),
        child_user_id="private-child-id",
        guard_type="security",
        assessment_id="assessment-no-queue",
        serialized_input=json.dumps(
            {"messages": [], "monitored_child": {"role": "child"}}
        ),
        analyzer_output={"parent_should_know": False},
        analyzer_model="analyzer-model",
        analyzer_prompt_version="analyzer-prompt",
        analyzer_version="analyzer-version",
        analyzer_policy="Safety policy",
        context_hash="context-hash",
        judge_prompt_version="judge-prompt",
        configured_judge_model="judge-model",
        configured_judge_provider="openai",
        status="queue_pending",
        attempt_count=0,
        queue_attempt_count=0,
        created_at=None,
        judge_result={"verdict": "incorrect", "score": 0.0, "explanation": "missed"},
        queue_id=None,
    )
    run_id, _ = asyncio.run(publisher.publish_guard_judgment(job=job, queue_id=None))
    assert run_id in client.runs
    assert client.feedback
    assert not client.annotation_queues.items.create_calls


def test_guard_publisher_rejects_expired_and_invalid_judge_results():
    publisher = _publisher()
    base_job = GuardJudgeOutboxJob(
        id=str(uuid4()),
        child_user_id="private-child-id",
        guard_type="security",
        assessment_id="assessment",
        serialized_input=json.dumps({"messages": []}),
        analyzer_output={"parent_should_know": False},
        analyzer_model="analyzer-model",
        analyzer_prompt_version="analyzer-prompt",
        analyzer_version="analyzer-version",
        analyzer_policy="policy",
        context_hash="unused",
        judge_prompt_version="judge-prompt",
        configured_judge_model="judge-model",
        configured_judge_provider="openai",
        status="queue_pending",
        attempt_count=0,
        queue_attempt_count=0,
        created_at=NOW,
        judge_result={"verdict": "incorrect", "score": 0.0},
    )
    with pytest.raises(EvaluationCaseExpired):
        asyncio.run(
            publisher.publish_guard_judgment(
                job=replace(base_job, created_at=NOW - timedelta(days=8)),
                queue_id=None,
            )
        )
    with pytest.raises(EvaluationCaseInvalid, match="invalid score"):
        asyncio.run(
            publisher.publish_guard_judgment(
                job=replace(base_job, judge_result={"score": float("nan")}),
                queue_id=None,
            )
        )
    with pytest.raises(EvaluationCaseInvalid, match="unavailable"):
        asyncio.run(
            publisher.publish_guard_judgment(
                job=replace(base_job, judge_result=None),
                queue_id=None,
            )
        )
    with pytest.raises(RuntimeError, match="disabled"):
        asyncio.run(
            _publisher(enabled=False).publish_guard_judgment(
                job=base_job,
                queue_id=None,
            )
        )


def test_guard_selection_reason_distinguishes_disagreement_uncertainty_and_audit():
    from echo_v2.services.evaluation_publisher import _guard_selection_reason

    base_job = GuardJudgeOutboxJob(
        id=str(uuid4()),
        child_user_id="child",
        guard_type="security",
        assessment_id="assessment",
        serialized_input="{}",
        analyzer_output={"parent_should_know": True},
        analyzer_model="model",
        analyzer_prompt_version="prompt",
        analyzer_version="version",
        analyzer_policy="policy",
        context_hash="unused",
        judge_prompt_version="judge-prompt",
        configured_judge_model="judge-model",
        configured_judge_provider="openai",
        status="queue_pending",
        attempt_count=0,
        queue_attempt_count=0,
        created_at=NOW,
    )
    assert (
        _guard_selection_reason(
            replace(base_job, judge_result={"verdict": "incorrect"}),
            {"parent_should_know": True},
        )
        == "judge_disagreement"
    )
    assert (
        _guard_selection_reason(
            replace(base_job, judge_result={"verdict": "uncertain"}),
            {"parent_should_know": True},
        )
        == "judge_uncertain"
    )
    assert (
        _guard_selection_reason(
            replace(base_job, judge_result={"verdict": "correct"}),
            {"parent_should_know": True},
        )
        == "random_audit"
    )
    assert (
        _guard_selection_reason(
            replace(
                base_job,
                judge_result={
                    "verdict": "uncertain",
                    "expected_correction": {"decision": True},
                },
            ),
            {"parent_should_know": False},
        )
        == "judge_potential_missed"
    )


def test_guard_case_redacts_ids_phones_urls_and_preserves_evidence_mapping():
    repo = InMemoryPublicationRepository()
    client = FakeClient()
    publisher = _publisher(repo=repo, client=client)
    payload = {
        "messages": [
            {
                "id": "private-message-id",
                "sender": "private-sender-id",
                "text": "Call 972501234567, https://example.test/private, or Bearer abc123secret",
            }
        ],
        "monitored_child": {
            "user_id": "private-child-id",
            "name": "Private Name",
            "role": "child",
        },
        "chat": {"type": "private", "id": "private-chat-id"},
    }
    job = GuardJudgeOutboxJob(
        id=str(uuid4()),
        child_user_id="private-child-id",
        guard_type="security",
        assessment_id="assessment-private",
        serialized_input=json.dumps(payload),
        analyzer_output={
            "parent_should_know": False,
            "summary": "Sensitive 972501234567 summary",
            "reason": "The message mentions https://example.test/private",
            "diagnostics": {"user_id": "private-child-id"},
            "evidence_message_ids": ["private-message-id"],
        },
        analyzer_model="analyzer-model",
        analyzer_prompt_version="analyzer-prompt",
        analyzer_version="analyzer-version",
        analyzer_policy="Safety policy",
        context_hash="context-hash",
        judge_prompt_version="judge-prompt",
        configured_judge_model="judge-model",
        configured_judge_provider="openai",
        status="queue_pending",
        attempt_count=0,
        queue_attempt_count=0,
        created_at=NOW,
        judge_result={
            "verdict": "incorrect",
            "score": 0.0,
            "explanation": "Phone 972501234567 was missed.",
            "evidence_message_ids": ["private-message-id"],
            "expected_correction": {
                "decision": True,
                "evidence_message_ids": ["private-message-id"],
            },
        },
        queue_id="guard-queue",
    )

    run_id, _ = asyncio.run(
        publisher.publish_guard_judgment(job=job, queue_id="guard-queue")
    )
    run = client.runs[run_id]
    rendered = str(run)
    assert "private-child-id" not in rendered
    assert "Private Name" not in rendered
    assert "private-chat-id" not in rendered
    assert "private-message-id" not in rendered
    assert "private-sender-id" not in rendered
    assert "972501234567" not in rendered
    assert "https://example.test" not in rendered
    assert "abc123secret" not in rendered
    assert run["outputs"]["analyzer_output"]["evidence_message_ids"] == ["message-001"]
    assert (
        client.annotation_queues.items.create_calls[0]["extend_trace_retention"]
        is False
    )


def test_outbox_retry_detects_queue_item_created_before_local_ack():
    repo = InMemoryPublicationRepository()
    client = FakeClient()
    publisher = _publisher(repo=repo, client=client)
    assert asyncio.run(
        publisher.enqueue_wfm_judge(
            result_id="queue-retry",
            result=_wfm_result(),
            conversation=_conversation(),
            judge_result=JudgeResult(score=0.0, explanation="disagreement"),
            execution_started_at=NOW,
        )
    )
    row = repo.rows["wfm:queue-retry"]
    run_id = _stable_uuid(f"evaluation:{row.id}")
    client.annotation_queues.items.items["judge-queue"] = [{"run_id": run_id}]

    assert asyncio.run(publisher.run_once(limit=1))
    assert len(client.runs) == 1
    assert not client.annotation_queues.items.create_calls
    assert repo.rows["wfm:queue-retry"].queued_queue_ids == ("judge-queue",)


def test_failed_langsmith_publication_retries_without_propagating_to_caller():
    repo = InMemoryPublicationRepository()
    client = FakeClient()
    client.fail_create_run = True
    publisher = _publisher(repo=repo, client=client)
    asyncio.run(
        publisher.enqueue_wfm_judge(
            result_id="result-retry",
            result=_wfm_result(),
            conversation=_conversation(),
            judge_result=JudgeResult(score=0.0, explanation="wrong"),
            execution_started_at=NOW,
        )
    )
    assert asyncio.run(publisher.run_once(limit=1))
    row = repo.rows["wfm:result-retry"]
    assert row.status == "pending"
    assert row.attempt_count == 1
    client.fail_create_run = False
    asyncio.run(publisher.run_once(limit=1))
    completed = repo.rows["wfm:result-retry"]
    assert completed.status == "completed"
    assert completed.run_id is not None
    assert len(client.runs) == 1
