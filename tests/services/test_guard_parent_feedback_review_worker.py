"""GuardParentFeedbackReviewWorker — delivery, context recovery, privacy.

Deterministic tests with in-memory repositories and a fake LangSmith
client. No external API calls, no LLM calls.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from langsmith import NotFoundError
from langsmith.utils import LangSmithNotFoundError

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_exposure import ExposureAssessment
from echo_v2.domain.guard_parent_feedback import GuardFeedbackRating
from echo_v2.domain.guard_parent_feedback_review import review_run_id
from echo_v2.domain.guard_simple import (
    ChildRole,
    SafetyAssessment,
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.domain.scheduling import (
    ScheduledAction,
    ScheduledActionStatus,
    ScheduledActionType,
)
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.persistence.guard_exposure_repositories import (
    InMemoryGuardExposureAssessmentRepository,
)
from echo_v2.persistence.guard_judge_evaluations import (
    InMemoryGuardJudgeEvaluationRepository,
)
from echo_v2.persistence.guard_parent_feedback_repositories import (
    InMemoryGuardParentFeedbackRepository,
)
from echo_v2.persistence.guard_parent_feedback_review_repositories import (
    InMemoryGuardParentFeedbackReviewJobRepository,
)
from echo_v2.persistence.guard_simple_repositories import (
    InMemoryGuardSimpleAssessmentRepository,
)
from echo_v2.persistence.scheduled_actions import InMemoryScheduledActionRepository
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_parent_feedback_review_payload import (
    GuardFeedbackReviewContextResolver,
)
from echo_v2.services.guard_parent_feedback_review_worker import (
    GuardParentFeedbackReviewWorker,
    remove_review_from_queue,
)

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
GUARDIAN_ID = "11111111-1111-1111-1111-111111111111"
CHILD_ID = "33333333-3333-3333-3333-333333333333"
ASSESSMENT_ID = "44444444-4444-4444-4444-444444444444"
CHAT_ID = "972501112233@s.whatsapp.net"
CONNECTION_ID = "conn-1"
QUEUE_ID = "queue-123"
PROJECT = "echo-guard-parent-feedback-review"
TEMPLATE = "guard_security_alert_he_v2"

WINDOW_START = datetime(2026, 12, 2, 6, 0, tzinfo=timezone.utc)
WINDOW_END = datetime(2026, 12, 2, 11, 59, tzinfo=timezone.utc)


class _FakeRunsResource:
    """SmithDB-backed run retrieval fake (async, new NotFoundError)."""

    def __init__(self, client: FakeLangSmithClient) -> None:
        self._client = client

    async def retrieve(
        self,
        run_id: str,
        *,
        project_id: str,
        selects: Any = None,
        start_time: Any = None,
    ) -> Any:
        self._client.retrieve_calls.append(str(run_id))
        if str(run_id) in self._client.runs_store:
            return self._client.runs_store[str(run_id)]
        import httpx

        request = httpx.Request("GET", "https://api.test/runs/fake")
        response = httpx.Response(404, request=request)
        raise NotFoundError(f"run {run_id} not found", response=response, body=None)


class _FakeItemsResource:
    """Annotation-queue items API fake (create/list/delete_all)."""

    def __init__(self, client: FakeLangSmithClient) -> None:
        self._client = client

    async def create(
        self, queue_id: str, *, items: list[dict[str, Any]], **kwargs: Any
    ) -> Any:
        if self._client.fail_queue:
            raise ConnectionError("annotation queue unavailable")
        self._client.items_created.append((queue_id, [dict(item) for item in items]))

    async def delete_all(self, queue_id: str, *, item_ids: list[str]) -> Any:
        doomed = set(item_ids)
        self._client.deleted_item_ids.extend(item_ids)
        self._client.queue_items[:] = [
            item for item in self._client.queue_items if item["id"] not in doomed
        ]

    def list(
        self,
        queue_id: str,
        *,
        status: str,
        item_type: str | None = None,
        **kwargs: Any,
    ) -> Any:
        client = self._client

        async def _iterate() -> Any:
            for item in list(client.queue_items):
                if item["status"] != status:
                    continue
                if item_type is not None and item["item_type"] != item_type:
                    continue
                yield SimpleNamespace(**item)

        return _iterate()


class FakeLangSmithClient:
    def __init__(
        self,
        *,
        fail_create: bool = False,
        fail_queue: bool = False,
        project_missing: bool = False,
    ) -> None:
        self.fail_create = fail_create
        self.fail_queue = fail_queue
        # First-run behavior: the review project does not exist until the
        # first create_run implicitly creates it.
        self.project_missing = project_missing
        self.runs_store: dict[str, Any] = {}
        self.created: list[dict[str, Any]] = []
        self.items_created: list[tuple[str, list[dict[str, Any]]]] = []
        self.retrieve_calls: list[str] = []
        self.deleted_item_ids: list[str] = []
        # Queue items as flat dicts: id, item_type, run_id, project_id, status.
        self.queue_items: list[dict[str, Any]] = []
        self.runs_resource = _FakeRunsResource(self)
        self.items_resource = _FakeItemsResource(self)
        self.annotation_queues = SimpleNamespace(items=self.items_resource)

    @property
    def runs(self) -> _FakeRunsResource:
        return self.runs_resource

    def create_run(
        self, name: str, inputs: dict[str, Any], run_type: str, **kwargs: Any
    ) -> None:
        if self.fail_create:
            raise ConnectionError("langsmith create_run unavailable")
        run = SimpleNamespace(
            id=str(kwargs["id"]),
            name=name,
            start_time=kwargs.get("start_time"),
            inputs=inputs,
            outputs=kwargs.get("outputs"),
            extra=kwargs.get("extra"),
        )
        self.runs_store[str(kwargs["id"])] = run
        self.created.append({"run": run, "kwargs": kwargs})

    def read_project(self, project_name: str) -> Any:
        if self.project_missing and not self.created:
            raise LangSmithNotFoundError("project not found")
        return SimpleNamespace(id="proj-1", name=project_name)


class FakeEnrichmentReader:
    def __init__(self, rows: dict[str, dict[str, Any]] | None = None) -> None:
        self.rows = rows or {}

    async def latest_for_messages(
        self, message_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        return {mid: self.rows[mid] for mid in message_ids if mid in self.rows}


def chat_message(
    message_id: str,
    *,
    direction: MessageDirection = MessageDirection.INBOUND,
    sender_id: str | None = "972509999999",
    text: str = "hello",
    timestamp: datetime = WINDOW_END - timedelta(minutes=5),
) -> Message:
    return Message(
        id=message_id,
        user_id=CHILD_ID,
        connection_id=CONNECTION_ID,
        chat_id=CHAT_ID,
        provider_message_id=f"wamid.{message_id}",
        direction=direction,
        sender_id=sender_id,
        timestamp=timestamp,
        message_type="text",
        text=text,
    )


def messages_fixture() -> list[Message]:
    return [
        chat_message(
            "m1",
            sender_id="972509999999",
            text="היי מה קורה",
            timestamp=WINDOW_START + timedelta(minutes=5),
        ),
        chat_message(
            "m2",
            direction=MessageDirection.OUTBOUND,
            sender_id=None,
            text="טוב תודה",
            timestamp=WINDOW_START + timedelta(minutes=10),
        ),
        chat_message(
            "m3",
            sender_id="972509999999",
            text="נתראה מחר",
            timestamp=WINDOW_START + timedelta(minutes=30),
        ),
    ]


def security_assessment(*, input_content_hash: str | None = None) -> SafetyAssessment:
    return SafetyAssessment(
        parent_should_know=True,
        child_role=ChildRole.TARGET,
        summary="An adult is pressuring the child to meet.",
        evidence_message_ids=("m1", "m3"),
        reason="pattern of coercion",
        input_message_ids=("m1", "m2", "m3"),
        input_content_hash=input_content_hash,
        child_user_id=CHILD_ID,
        child_name="Secret Name",
        connection_id=CONNECTION_ID,
        chat_id=CHAT_ID,
        chat_type="private",
        chat_name="",
        timezone="Asia/Jerusalem",
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        model="gpt-5.6-luna",
        prompt_version="pv-1",
        analyzer_version="av-1",
        created_at=WINDOW_END,
        id=ASSESSMENT_ID,
    )


def expected_hash() -> str:
    from echo_v2.services.guard_simple_processor import _conversation_input_hash

    conversation = SimpleConversation(
        child_user_id=CHILD_ID,
        child_name="Secret Name",
        chat_id=CHAT_ID,
        chat_type="private",
        connection_id=CONNECTION_ID,
        timezone="Asia/Jerusalem",
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        monitored_child_role="child",
        chat_name="",
        messages=(
            SimpleConversationMessage(
                id="m1",
                sender="other",
                text="היי מה קורה",
                timestamp=WINDOW_START + timedelta(minutes=5),
            ),
            SimpleConversationMessage(
                id="m2",
                sender="child",
                text="טוב תודה",
                timestamp=WINDOW_START + timedelta(minutes=10),
            ),
            SimpleConversationMessage(
                id="m3",
                sender="other",
                text="נתראה מחר",
                timestamp=WINDOW_START + timedelta(minutes=30),
            ),
        ),
    )
    return _conversation_input_hash(conversation)


def notification_action(
    *, executed_at: datetime = NOW - timedelta(minutes=30)
) -> ScheduledAction:
    return ScheduledAction(
        id=str(uuid4()),
        user_id=GUARDIAN_ID,
        type=ScheduledActionType.SEND_BOT_MESSAGE,
        execute_at_utc=executed_at,
        timezone="UTC",
        status=ScheduledActionStatus.SUCCEEDED,
        payload={
            "kind": "guard_parent_attention",
            "chat_id": "972501234567",
            "guardian_user_id": GUARDIAN_ID,
            "child_user_id": CHILD_ID,
            "assessment_id": ASSESSMENT_ID,
            "template": {
                "name": TEMPLATE,
                "language": "he",
                "body_params": ["Secret Name", "An adult is pressuring the child."],
            },
            "selected_template": TEMPLATE,
            "guard_feedback_enabled": True,
        },
        created_at=executed_at,
        executed_at=executed_at,
    )


class World:
    """All in-memory dependencies for one worker test."""

    def __init__(
        self,
        *,
        assessment: SafetyAssessment | ExposureAssessment | None = None,
        messages: list[Message] | None = None,
        client: FakeLangSmithClient | None = None,
        feedback_retention_days: int = 90,
    ) -> None:
        self.actions = InMemoryScheduledActionRepository()
        self.feedback = InMemoryGuardParentFeedbackRepository()
        self.jobs = InMemoryGuardParentFeedbackReviewJobRepository()
        self.security = InMemoryGuardSimpleAssessmentRepository()
        self.exposure = InMemoryGuardExposureAssessmentRepository()
        self.judges = InMemoryGuardJudgeEvaluationRepository()
        self.messages_repo = InMemoryMessageRepository()
        self.enrichments = FakeEnrichmentReader()
        self.client = client or FakeLangSmithClient()
        self.action = notification_action()
        if assessment is not None:
            if isinstance(assessment, SafetyAssessment):
                self.security.assessments.append(assessment)
            else:
                self.exposure.assessments.append(assessment)
        for message in messages if messages is not None else messages_fixture():
            self.messages_repo._messages[
                (message.connection_id, message.provider_message_id)
            ] = message
        self.resolver = GuardFeedbackReviewContextResolver(
            security_assessments=self.security,
            exposure_assessments=self.exposure,
            judge_evaluations=self.judges,
            messages=self.messages_repo,
            enrichment_reader=self.enrichments,
        )
        self.feedback_retention_days = feedback_retention_days

    async def record_negative_feedback(
        self, *, rating: GuardFeedbackRating = GuardFeedbackRating.NOT_HELPFUL
    ) -> None:
        await self.feedback.record_response(
            notification_action_id=self.action.id,
            guardian_user_id=GUARDIAN_ID,
            child_user_id=CHILD_ID,
            guard_type="security",
            assessment_id=ASSESSMENT_ID,
            rating=rating,
            inbound_message_id="wamid.IN1",
            provider_timestamp=NOW - timedelta(minutes=10),
        )

    async def enqueue_review_job(self, **overrides: Any) -> str:
        await self.jobs.enqueue_negative_review(
            inbound_message_id=overrides.get("inbound_message_id", "wamid.IN1"),
            notification_action_id=self.action.id,
            guardian_user_id=GUARDIAN_ID,
            child_user_id=CHILD_ID,
            guard_type=overrides.get("guard_type", "security"),
            assessment_id=overrides.get("assessment_id", ASSESSMENT_ID),
        )
        job = next(iter(self.jobs._jobs.values()))
        return job.id

    def worker(self) -> GuardParentFeedbackReviewWorker:
        return GuardParentFeedbackReviewWorker(
            jobs=self.jobs,
            actions=self.actions,
            feedback=self.feedback,
            context_resolver=self.resolver,
            langsmith_client_factory=lambda: self.client,
            queue_id=QUEUE_ID,
            project_name=PROJECT,
            feedback_retention_days=self.feedback_retention_days,
            review_retention_days=90,
            backoff_seconds=0,
            clock=lambda: NOW,
        )


async def test_successful_delivery_creates_run_and_queue_entry() -> None:
    world = World(assessment=security_assessment(input_content_hash=expected_hash()))
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    job_id = await world.enqueue_review_job()
    worker = world.worker()

    assert await worker.run_once() is True
    job = world.jobs._jobs[job_id]
    assert job.status == "completed"
    assert job.langsmith_run_id == review_run_id(job_id)
    assert len(world.client.created) == 1
    run = world.client.created[0]["run"]
    assert run.name == "guard-parent-feedback-review"
    assert len(world.client.items_created) == 1
    queue_id, items = world.client.items_created[0]
    assert queue_id == QUEUE_ID
    assert items[0]["item_type"] == "RUN"
    assert items[0]["run_id"] == review_run_id(job_id)
    assert items[0]["project_id"] == "proj-1"
    assert items[0]["start_time"]


async def test_review_payload_is_sanitized_and_complete() -> None:
    world = World(assessment=security_assessment(input_content_hash=expected_hash()))
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    await world.enqueue_review_job()
    worker = world.worker()
    await worker.run_once()

    run = world.client.created[0]["run"]
    inputs = run.inputs
    snapshot = inputs["conversation_snapshot"]
    # No future messages leak into the snapshot (see messages_fixture).
    assert [m["id"] for m in snapshot["messages"]] == ["m1", "m2", "m3"]
    # The child's configured name, user ID and the raw chat ID never reach
    # LangSmith; display-name senders are pseudonymized to the role
    # vocabulary with the backend-derived flag preserved.
    assert snapshot["context"]["monitored_child"] == "monitored-child"
    assert "monitored_child" not in snapshot
    assert "chat" not in snapshot
    assert [m["sender"] for m in snapshot["messages"]] == ["other", "child", "other"]
    assert snapshot["messages"][1]["is_monitored_child"] is True
    assert "Secret Name" not in str(snapshot)
    assert CHILD_ID not in str(snapshot)
    assert CHAT_ID not in str(snapshot)
    assert inputs["monitored_child"]["name"] == "monitored-child"
    assert inputs["chat_type"] == "private"
    metadata = run.extra["metadata"]
    assert metadata["child_hash"]
    assert metadata["guardian_hash"]
    assert metadata["guard_type"] == "security"
    assert metadata["snapshot_completeness"] == "verified"
    assert metadata["provenance"] == "reconstructed_verified"
    assert metadata["analyzer_model"] == "gpt-5.6-luna"
    outputs = run.outputs
    assert outputs["analyzer_decision"]["parent_should_know"] is True
    assert outputs["analyzer_decision"]["child_role"] == "target"
    assert outputs["evidence_message_ids"] == ["m1", "m3"]
    # The notification's first body param (the child's name) is sanitized.
    assert outputs["notification"]["body_params"][0] == "monitored-child"
    assert outputs["parent_feedback"]["triggering_rating"] == "not_helpful"
    assert outputs["parent_feedback"]["effective_rating"] == "not_helpful"
    assert outputs["parent_feedback"]["feedback_changed"] is False


async def test_feedback_rating_change_is_exposed_not_interpreted() -> None:
    world = World(assessment=security_assessment(input_content_hash=expected_hash()))
    await world.actions.save(world.action)
    # Negative click then a change to helpful.
    await world.record_negative_feedback()
    await world.feedback.record_response(
        notification_action_id=world.action.id,
        guardian_user_id=GUARDIAN_ID,
        child_user_id=CHILD_ID,
        guard_type="security",
        assessment_id=ASSESSMENT_ID,
        rating=GuardFeedbackRating.HELPFUL,
        inbound_message_id="wamid.IN2",
        provider_timestamp=NOW - timedelta(minutes=5),
    )
    await world.enqueue_review_job()
    await world.worker().run_once()
    outputs = world.client.created[0]["run"].outputs
    assert outputs["parent_feedback"]["triggering_rating"] == "not_helpful"
    assert outputs["parent_feedback"]["effective_rating"] == "helpful"
    assert outputs["parent_feedback"]["feedback_changed"] is True


async def test_langsmith_outage_is_retried_without_escaping() -> None:
    world = World(assessment=security_assessment())
    world.client = FakeLangSmithClient(fail_create=True)
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    job_id = await world.enqueue_review_job()
    worker = world.worker()

    assert await worker.run_once() is True  # no exception escapes
    job = world.jobs._jobs[job_id]
    assert job.status == "pending"
    assert job.attempt_count == 1
    assert job.last_error == "ConnectionError"


async def test_retries_are_bounded() -> None:
    world = World(assessment=security_assessment())
    world.client = FakeLangSmithClient(fail_create=True)
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    job_id = await world.enqueue_review_job()
    worker = world.worker()
    for _ in range(3):
        # Reset next_attempt_at so each run_once can claim the job.
        job = world.jobs._jobs[job_id]
        world.jobs._jobs[job_id] = replace(job, next_attempt_at=NOW)
        await worker.run_once()
    job = world.jobs._jobs[job_id]
    assert job.status == "failed"
    assert job.attempt_count == 3


async def test_partial_success_persists_run_and_recovers_queue_stage() -> None:
    """Run creation succeeds, queue insertion fails — no duplicate runs."""
    world = World(assessment=security_assessment())
    world.client = FakeLangSmithClient(fail_queue=True)
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    job_id = await world.enqueue_review_job()
    worker = world.worker()

    await worker.run_once()
    job = world.jobs._jobs[job_id]
    assert job.status == "queue_pending"
    assert job.langsmith_run_id == review_run_id(job_id)
    assert len(world.client.created) == 1

    # Queue recovers: the retry only re-inserts into the queue.
    world.client.fail_queue = False
    world.jobs._jobs[job_id] = replace(job, next_attempt_at=NOW)
    await worker.run_once()
    job = world.jobs._jobs[job_id]
    assert job.status == "completed"
    assert len(world.client.created) == 1  # no duplicate run
    assert len(world.client.items_created) == 1


async def test_crash_after_run_creation_does_not_duplicate() -> None:
    """Run created remotely but run_id never persisted (crash window)."""
    world = World(assessment=security_assessment())
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    job_id = await world.enqueue_review_job()

    # Simulate the crash window: the run exists remotely under the stable
    # identity, but the job row never persisted it.
    from echo_v2.services.guard_parent_feedback_review_worker import (
        REVIEW_RUN_NAME,
        REVIEW_RUN_TYPE,
    )

    run_id = review_run_id(job_id)
    world.client.create_run(
        REVIEW_RUN_NAME,
        {"inputs": True},
        REVIEW_RUN_TYPE,
        id=run_id,
        outputs={},
        project_name=PROJECT,
        start_time=NOW,
        end_time=NOW,
        extra={"metadata": {}},
    )
    await world.worker().run_once()
    job = world.jobs._jobs[job_id]
    assert job.status == "completed"
    # The pre-existing run was adopted, not duplicated.
    assert len(world.client.created) == 1
    assert job.langsmith_run_id == run_id


async def test_restart_preserves_pending_work() -> None:
    world = World(assessment=security_assessment())
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    job_id = await world.enqueue_review_job()

    # A brand-new worker instance (process restart) picks up the job.
    await world.worker().run_once()
    assert world.jobs._jobs[job_id].status == "completed"


async def test_concurrent_claims_do_not_duplicate_delivery() -> None:
    world = World(assessment=security_assessment())
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    job_id = await world.enqueue_review_job()

    first = await world.jobs.claim_due()
    second = await world.jobs.claim_due()
    assert len(first) == 1
    assert second == []  # lease held — no concurrent claim
    # A lease-expired job becomes reclaimable (crashed worker recovery).
    world.jobs._jobs[job_id] = replace(
        world.jobs._jobs[job_id], lease_expires_at=NOW - timedelta(seconds=1)
    )
    reclaimed = await world.jobs.claim_due()
    assert len(reclaimed) == 1


async def test_purged_feedback_fails_closed() -> None:
    """Purged feedback rows must never reach LangSmith (privacy)."""
    world = World(assessment=security_assessment())
    await world.actions.save(world.action)
    # No feedback recorded — the retention purge removed it.
    job_id = await world.enqueue_review_job()
    await world.worker().run_once()
    job = world.jobs._jobs[job_id]
    assert job.status == "skipped"
    assert job.skip_reason == "feedback_purged"
    assert not world.client.created


async def test_expired_retention_window_fails_closed() -> None:
    world = World(assessment=security_assessment())
    world.action = notification_action(executed_at=NOW - timedelta(days=200))
    world.feedback_retention_days = 90
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    job_id = await world.enqueue_review_job()
    await world.worker().run_once()
    job = world.jobs._jobs[job_id]
    assert job.status == "skipped"
    assert job.skip_reason == "retention_expired"
    assert not world.client.created


async def test_missing_assessment_marks_context_unavailable() -> None:
    world = World(assessment=None)
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    job_id = await world.enqueue_review_job()
    await world.worker().run_once()
    job = world.jobs._jobs[job_id]
    assert job.status == "skipped"
    assert job.skip_reason == "assessment_missing"
    assert not world.client.created


async def test_missing_notification_skips() -> None:
    world = World(assessment=security_assessment())
    # No scheduled action saved.
    await world.record_negative_feedback()
    job_id = await world.enqueue_review_job()
    await world.worker().run_once()
    job = world.jobs._jobs[job_id]
    assert job.status == "skipped"
    assert job.skip_reason == "notification_missing"
    assert not world.client.created


async def test_unknown_guard_type_skips() -> None:
    world = World(assessment=security_assessment())
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    job_id = await world.enqueue_review_job(guard_type="weird")
    await world.worker().run_once()
    job = world.jobs._jobs[job_id]
    assert job.status == "skipped"
    assert job.skip_reason == "unknown_guard_type_weird"
    assert not world.client.created


async def test_exposure_assessment_resolves() -> None:
    exposure = ExposureAssessment(
        significant_exposure=True,
        category=None,
        summary="Group bullying pattern detected.",
        evidence_message_ids=("m1",),
        reason="repeated intimidation",
        input_message_ids=("m1", "m2", "m3"),
        input_content_hash=None,
        child_user_id=CHILD_ID,
        child_name="Secret Name",
        connection_id=CONNECTION_ID,
        chat_id=CHAT_ID,
        chat_type="group",
        timezone="Asia/Jerusalem",
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        model="gpt-5.6-luna",
        prompt_version="pv-1",
        analyzer_version="av-1",
        created_at=WINDOW_END,
        id=ASSESSMENT_ID,
    )
    world = World(assessment=exposure)
    world.action.payload["kind"] = "guard_exposure_alert"
    world.action.payload["exposure_assessment_id"] = ASSESSMENT_ID
    await world.actions.save(world.action)
    await world.feedback.record_response(
        notification_action_id=world.action.id,
        guardian_user_id=GUARDIAN_ID,
        child_user_id=CHILD_ID,
        guard_type="exposure",
        assessment_id=ASSESSMENT_ID,
        rating=GuardFeedbackRating.NOT_HELPFUL,
        inbound_message_id="wamid.IN1",
        provider_timestamp=NOW - timedelta(minutes=10),
    )
    await world.jobs.enqueue_negative_review(
        inbound_message_id="wamid.IN1",
        notification_action_id=world.action.id,
        guardian_user_id=GUARDIAN_ID,
        child_user_id=CHILD_ID,
        guard_type="exposure",
        assessment_id=ASSESSMENT_ID,
    )
    await world.worker().run_once()
    job = next(iter(world.jobs._jobs.values()))
    assert job.status == "completed"
    outputs = world.client.created[0]["run"].outputs
    assert outputs["analyzer_decision"]["significant_exposure"] is True
    assert "child_role" not in outputs["analyzer_decision"]
    metadata = world.client.created[0]["run"].extra["metadata"]
    assert metadata["guard_type"] == "exposure"
    assert metadata["snapshot_completeness"] == "incomplete"


async def test_no_future_messages_leak_into_snapshot() -> None:
    future = chat_message(
        "m-later",
        text="message after the assessment",
        timestamp=WINDOW_END + timedelta(hours=2),
    )
    world = World(assessment=security_assessment())
    world.messages_repo._messages[
        (future.connection_id, future.provider_message_id)
    ] = future
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    await world.enqueue_review_job()
    await world.worker().run_once()
    snapshot = world.client.created[0]["run"].inputs["conversation_snapshot"]
    ids = [m["id"] for m in snapshot["messages"]]
    assert "m-later" not in ids
    assert ids == ["m1", "m2", "m3"]


async def test_works_without_judge_snapshot() -> None:
    """No judge snapshot exists — reconstruction from messages suffices."""
    world = World(assessment=security_assessment(input_content_hash=expected_hash()))
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    await world.enqueue_review_job()
    await world.worker().run_once()
    metadata = world.client.created[0]["run"].extra["metadata"]
    assert metadata["provenance"] == "reconstructed_verified"
    assert metadata["snapshot_completeness"] == "verified"


async def test_legacy_prior_concern_context_is_not_presented_as_exact() -> None:
    """A legacy security assessment that saw an unresolved prior concern cannot
    have that context reconstructed — the snapshot is marked incomplete with an
    explicit provenance, never verified/exact historical input."""
    world = World(
        assessment=replace(
            security_assessment(input_content_hash=expected_hash()),
            diagnostics={"prior_concern_id": "legacy-prior-assessment"},
        )
    )
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    await world.enqueue_review_job()
    await world.worker().run_once()
    metadata = world.client.created[0]["run"].extra["metadata"]
    assert metadata["snapshot_completeness"] == "incomplete"
    assert metadata["provenance"] == "reconstructed_prior_context_dropped"


async def test_judge_snapshot_provides_exact_context() -> None:
    world = World(assessment=security_assessment())
    from echo_v2.domain.guard_judge_evaluation import GuardJudgeJobPayload

    payload = GuardJudgeJobPayload(
        guard_type="security",
        serialized_input=(
            '{"monitored_child":{"user_id":"child","name":"X","role":"child"},'
            '"chat":{"type":"private","id":"chat"},'
            '"timezone":"Asia/Jerusalem",'
            '"messages":[{"id":"m1","sender":"other","text":"judged text"}],'
            '"window":{}}'
        ),
        analyzer_output={},
        analyzer_model="m",
        analyzer_prompt_version="p",
        analyzer_version="a",
        analyzer_policy="",
        context_hash="",
        judge_prompt_version="jp",
        judge_model="jm",
        judge_provider="openai",
    )
    await world.judges.enqueue(
        child_user_id=CHILD_ID, assessment_id=ASSESSMENT_ID, payload=payload
    )
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    await world.enqueue_review_job()
    await world.worker().run_once()
    run = world.client.created[0]["run"]
    metadata = run.extra["metadata"]
    assert metadata["provenance"] == "judge_snapshot"
    assert metadata["snapshot_completeness"] == "exact"
    snapshot = run.inputs["conversation_snapshot"]
    assert snapshot["messages"][0]["text"] == "judged text"
    assert snapshot["timezone"] == "Asia/Jerusalem"
    assert "timezone" not in snapshot["window"]


async def test_missing_messages_marked_incomplete_not_fabricated() -> None:
    world = World(assessment=security_assessment(), messages=[])
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    await world.enqueue_review_job()
    await world.worker().run_once()
    run = world.client.created[0]["run"]
    metadata = run.extra["metadata"]
    assert metadata["snapshot_completeness"] == "incomplete"
    assert run.inputs["conversation_snapshot"]["messages"] == []


async def test_enrichment_drift_marks_incomplete() -> None:
    world = World(assessment=security_assessment(input_content_hash="stale"))
    world.enrichments.rows["m1"] = {
        "message_id": "m1",
        "enrichment_version": "2026-10-17.1",
        "status": "completed",
        "kind": "TRANSCRIPTION",
        "text": "drifted text",
        "error": None,
    }
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    await world.enqueue_review_job()
    await world.worker().run_once()
    metadata = world.client.created[0]["run"].extra["metadata"]
    assert metadata["snapshot_completeness"] == "incomplete"
    # The enrichment status is surfaced for the reviewer.
    enrichments = world.client.created[0]["run"].inputs["media_enrichments"]
    assert enrichments == [
        {"message_id": "m1", "status": "completed", "kind": "TRANSCRIPTION"}
    ]


async def test_retention_sweeper_expires_and_deletes() -> None:
    from echo_v2.services.guard_parent_feedback_review_worker import (
        GuardParentFeedbackReviewRetentionSweeper,
    )

    world = World()
    job_id = await world.enqueue_review_job()
    # Non-terminal job older than the feedback retention window (90d) but
    # younger than the review retention (200d): expires, not yet deleted.
    old = replace(world.jobs._jobs[job_id], created_at=NOW - timedelta(days=100))
    world.jobs._jobs[job_id] = old
    sweeper = GuardParentFeedbackReviewRetentionSweeper(
        jobs=world.jobs,
        feedback_retention_days=90,
        review_retention_days=200,
        clock=lambda: NOW,
    )
    assert await sweeper.sweep_once() == 1
    assert world.jobs._jobs[job_id].status == "expired"

    # Terminal rows older than the review retention are deleted.
    terminal = replace(
        world.jobs._jobs[job_id],
        status="completed",
        created_at=NOW - timedelta(days=400),
    )
    world.jobs._jobs[job_id] = terminal
    assert await sweeper.sweep_once() == 1
    assert job_id not in world.jobs._jobs


async def test_expired_jobs_are_not_delivered() -> None:
    world = World(assessment=security_assessment())
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    job_id = await world.enqueue_review_job()
    world.jobs._jobs[job_id] = replace(
        world.jobs._jobs[job_id], status="expired", skip_reason="retention_expired"
    )
    assert await world.worker().run_once() is False
    assert not world.client.created


async def test_remove_review_from_queue_uses_items_api() -> None:
    """Removal resolves the run's items across review statuses, then deletes."""
    client = FakeLangSmithClient()
    client.queue_items.extend(
        [
            {
                "id": "item-1",
                "item_type": "RUN",
                "run_id": "run-1",
                "project_id": "p",
                "status": "needs_my_review",
            },
            {
                "id": "item-2",
                "item_type": "RUN",
                "run_id": "run-2",
                "project_id": "p",
                "status": "needs_my_review",
            },
            {
                "id": "item-3",
                "item_type": "RUN",
                "run_id": "run-1",
                "project_id": "p",
                "status": "archived",
            },
            {
                "id": "item-4",
                "item_type": "THREAD",
                "run_id": "run-1",
                "project_id": "p",
                "status": "archived",
            },
        ]
    )
    removed = await remove_review_from_queue(client, queue_id=QUEUE_ID, run_id="run-1")
    assert removed == 2
    assert sorted(client.deleted_item_ids) == ["item-1", "item-3"]
    assert [item["id"] for item in client.queue_items] == ["item-2", "item-4"]


async def test_remove_review_from_queue_no_match_is_noop() -> None:
    client = FakeLangSmithClient()
    client.queue_items.append(
        {
            "id": "item-9",
            "item_type": "RUN",
            "run_id": "run-9",
            "project_id": "p",
            "status": "needs_my_review",
        }
    )
    removed = await remove_review_from_queue(client, queue_id=QUEUE_ID, run_id="run-1")
    assert removed == 0
    assert not client.deleted_item_ids
    assert len(client.queue_items) == 1


async def test_handler_never_calls_langsmith() -> None:
    """The webhook path persists jobs only — LangSmith is never contacted."""
    world = World(assessment=security_assessment())
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    await world.enqueue_review_job()
    assert not world.client.created
    assert not world.client.items_created
    assert not world.client.retrieve_calls


async def test_review_run_id_is_stable_per_job() -> None:
    assert review_run_id("job-1") == review_run_id("job-1")
    assert review_run_id("job-1") != review_run_id("job-2")


async def test_first_run_with_missing_project_creates_and_delivers() -> None:
    """First review ever: the project does not exist yet — delivery works.

    The eager project resolution returns None (not an error), the run
    existence check is skipped (no project → no prior run), create_run
    implicitly creates the project, and the queue item is addressed once
    the project becomes resolvable.
    """
    world = World(
        assessment=security_assessment(input_content_hash=expected_hash()),
        client=FakeLangSmithClient(project_missing=True),
    )
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    job_id = await world.enqueue_review_job()

    assert await world.worker().run_once() is True
    job = world.jobs._jobs[job_id]
    assert job.status == "completed"
    assert job.langsmith_run_id == review_run_id(job_id)
    assert len(world.client.created) == 1
    # No project → no prior run → the existence check was skipped.
    assert world.client.retrieve_calls == []
    queue_id, items = world.client.items_created[0]
    assert queue_id == QUEUE_ID
    assert items[0]["project_id"] == "proj-1"
    assert items[0]["run_id"] == review_run_id(job_id)


async def test_queue_insertion_retries_when_project_unresolvable() -> None:
    """Run created but the project UUID stays unresolvable — retry recovers.

    The queue item API addresses runs by project UUID; while resolution
    fails after run creation, the job sits in queue_pending with the run
    ID persisted, and the next attempt completes the insertion.
    """
    world = World(assessment=security_assessment())

    def _missing(project_name: str) -> Any:
        raise LangSmithNotFoundError("project not found")

    world.client.read_project = _missing  # type: ignore[method-assign]
    await world.actions.save(world.action)
    await world.record_negative_feedback()
    job_id = await world.enqueue_review_job()
    worker = world.worker()

    await worker.run_once()
    job = world.jobs._jobs[job_id]
    assert job.status == "queue_pending"
    assert job.langsmith_run_id == review_run_id(job_id)
    assert not world.client.items_created

    # The project becomes resolvable — the retry finishes the insertion.
    world.client.read_project = (  # type: ignore[method-assign]
        lambda project_name: SimpleNamespace(id="proj-1", name=project_name)
    )
    world.jobs._jobs[job_id] = replace(job, next_attempt_at=NOW)
    await worker.run_once()
    job = world.jobs._jobs[job_id]
    assert job.status == "completed"
    assert len(world.client.items_created) == 1
    _, items = world.client.items_created[0]
    assert items[0]["project_id"] == "proj-1"
    # No duplicate run was created across the two attempts.
    assert len(world.client.created) == 1
