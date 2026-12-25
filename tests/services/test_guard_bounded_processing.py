"""Bounded incremental Guard message processing + per-chat analysis locking.

Covers the GUARD_MAX_NEW_MESSAGES / GUARD_SIMPLE_MESSAGE_CAP contract:
batches of at most 40 new (unprocessed) messages, analyzed against at most
50 same-local-day messages ending at the last selected message, with
day-by-day backlog draining, per-chat serialization and safe draining of
due-but-empty chats.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_exposure import ExposureAssessment, ExposureCategory
from echo_v2.domain.guard_simple import (
    ChildRole,
    SafetyAssessment,
    SimpleConversation,
)
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.persistence.guard_chat_lock import InMemoryGuardChatLock
from echo_v2.persistence.guard_exposure_repositories import (
    InMemoryGuardExposureAssessmentRepository,
)
from echo_v2.persistence.guard_repositories import InMemoryGuardChatStateRepository
from echo_v2.persistence.guard_simple_repositories import (
    GuardProcessingIntegrityError,
    InMemoryGuardSimpleAssessmentCommitRepository,
    InMemoryGuardSimpleAssessmentRepository,
)
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_simple_processor import GuardSimpleProcessor
from echo_v2.services.guard_simple_worker import GuardSimpleAnalysisWorker

pytestmark = pytest.mark.asyncio

TIMEZONE = "Asia/Jerusalem"
# 2026-10-16 12:00 UTC == 15:00 local (IDT, UTC+3). The local day started at
# 2026-10-15 21:00 UTC, so every seeded timestamp below stays on Oct 16 local.
BASE = datetime(2026, 10, 16, 12, tzinfo=timezone.utc)
CHAT = "chat@c.us"
GROUP = "group@g.us"


class FakeUsers:
    async def get_user_info_by_id(self, user_id: str):
        return "+972501234567", "Shay"


class FakeTimezoneResolver:
    async def get_timezone(self, child_user_id: str) -> str | None:
        return TIMEZONE


class RecordingAnalyzer:
    """Security analyzer that records every conversation it analyzes."""

    def __init__(self, parent_should_know: bool | None = False) -> None:
        self.parent_should_know = parent_should_know
        self.conversations: list[SimpleConversation] = []
        self.hooks: list = []

    async def analyze(self, conversation: SimpleConversation) -> SafetyAssessment:
        for hook in self.hooks:
            await hook()
        self.conversations.append(conversation)
        return SafetyAssessment(
            parent_should_know=self.parent_should_know,
            child_role=ChildRole.TARGET
            if self.parent_should_know is True
            else ChildRole.PARTICIPANT,
            summary="assessment",
            evidence_message_ids=(
                (conversation.messages[0].id,) if conversation.messages else ()
            ),
            reason="reason",
            model="test",
            prompt_version="prompt",
            analyzer_version="analyzer",
        )


class FailingAnalyzer:
    async def analyze(self, conversation):
        raise RuntimeError("analysis failed")


def message(
    message_id: str,
    at: datetime,
    *,
    chat_id: str = CHAT,
    sender_id: str | None = "peer",
    direction: MessageDirection = MessageDirection.INBOUND,
) -> Message:
    return Message(
        id=message_id,
        user_id="child",
        connection_id="connection",
        chat_id=chat_id,
        provider_message_id=f"provider-{chat_id}-{message_id}",
        direction=direction,
        sender_id=sender_id,
        timestamp=at,
        text=message_id,
    )


def at(index: int) -> datetime:
    """Monotonic same-local-day timestamp for a message index."""
    return BASE - timedelta(minutes=(100 - index) * 5)


async def seed(repo: InMemoryMessageRepository, count: int, *, start: int = 0) -> None:
    for index in range(start, start + count):
        await repo.save(message(f"m{index}", at(index)))


async def make_due(
    states: InMemoryGuardChatStateRepository, *, chat_id: str = CHAT
) -> object:
    return await states.upsert_on_message(
        child_user_id="child",
        chat_id=chat_id,
        observed_at=BASE,
        next_analysis_at=BASE,
        pending_since=BASE,
        connection_id="connection",
        is_group=chat_id.endswith("@g.us"),
    )


def make_worker(
    *,
    states: InMemoryGuardChatStateRepository,
    messages: InMemoryMessageRepository,
    assessments: InMemoryGuardSimpleAssessmentRepository,
    analyzer,
    chat_lock: InMemoryGuardChatLock | None = None,
    exposure_repo: InMemoryGuardExposureAssessmentRepository | None = None,
    exposure_analyzer=None,
    conversation_builder=None,
) -> GuardSimpleAnalysisWorker:
    processor = GuardSimpleProcessor(
        message_repo=messages,
        analyzer=analyzer,
        exposure_analyzer=exposure_analyzer,
        assessment_repo=assessments,
        timezone_resolver=FakeTimezoneResolver(),
        conversation_builder=conversation_builder,
    )
    return GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=processor,
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states,
            assessments,
            messages=messages,
            exposure_assessments=exposure_repo,
        ),
        users=FakeUsers(),
        exposure_repo=exposure_repo,
        chat_lock=chat_lock,
    )


async def processed_ids(repo: InMemoryMessageRepository) -> set[str]:
    return set(repo._guard_processed)


# --- batch + window arithmetic ------------------------------------------------


async def test_initial_analysis_without_previous_context() -> None:
    messages = InMemoryMessageRepository()
    await seed(messages, 5)
    analyzer = RecordingAnalyzer()
    states = InMemoryGuardChatStateRepository()
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=InMemoryGuardSimpleAssessmentRepository(),
        analyzer=analyzer,
    )

    status = await worker._process(await make_due(states))

    assert status == "committed"
    conversation = analyzer.conversations[0]
    assert [item.id for item in conversation.messages] == [f"m{i}" for i in range(5)]
    assert conversation.pending_message_ids == tuple(f"m{i}" for i in range(5))


@pytest.mark.parametrize("pending", [1, 20, 39])
async def test_partial_batches_combine_new_with_previous_context(pending: int) -> None:
    messages = InMemoryMessageRepository()
    await seed(messages, 49)
    await messages.mark_guard_processed([f"m{i}" for i in range(49)], processed_at=BASE)
    await seed(messages, pending, start=49)
    analyzer = RecordingAnalyzer()
    states = InMemoryGuardChatStateRepository()
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=InMemoryGuardSimpleAssessmentRepository(),
        analyzer=analyzer,
    )

    status = await worker._process(await make_due(states))

    assert status == "committed"
    conversation = analyzer.conversations[0]
    expected_total = 49 + pending
    assert len(conversation.messages) == 50
    assert [item.id for item in conversation.messages] == [
        f"m{i}" for i in range(expected_total - 50, expected_total)
    ]
    assert conversation.pending_message_ids == tuple(
        f"m{i}" for i in range(49, expected_total)
    )


async def test_full_batch_of_40_new_plus_10_previous() -> None:
    messages = InMemoryMessageRepository()
    await seed(messages, 10)
    await messages.mark_guard_processed([f"m{i}" for i in range(10)], processed_at=BASE)
    await seed(messages, 40, start=10)
    analyzer = RecordingAnalyzer()
    states = InMemoryGuardChatStateRepository()
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=InMemoryGuardSimpleAssessmentRepository(),
        analyzer=analyzer,
    )

    status = await worker._process(await make_due(states))

    assert status == "committed"
    conversation = analyzer.conversations[0]
    assert [item.id for item in conversation.messages] == [f"m{i}" for i in range(50)]
    assert conversation.pending_message_ids == tuple(f"m{i}" for i in range(10, 50))


async def test_backlog_of_75_drains_in_two_batches_without_new_messages() -> None:
    messages = InMemoryMessageRepository()
    # Sufficient previous context: 10 processed messages precede the backlog.
    await seed(messages, 10)
    await messages.mark_guard_processed([f"m{i}" for i in range(10)], processed_at=BASE)
    await seed(messages, 75, start=10)
    analyzer = RecordingAnalyzer()
    states = InMemoryGuardChatStateRepository()
    assessments = InMemoryGuardSimpleAssessmentRepository()
    worker = make_worker(
        states=states, messages=messages, assessments=assessments, analyzer=analyzer
    )

    first = await worker._process(await make_due(states))
    assert first == "committed"
    first_conversation = analyzer.conversations[0]
    assert [item.id for item in first_conversation.messages] == [
        f"m{i}" for i in range(50)
    ]
    assert first_conversation.pending_message_ids == tuple(
        f"m{i}" for i in range(10, 50)
    )
    state = await states.get("child", CHAT)
    assert state is not None
    # Backlog remains: the next run is scheduled without new incoming messages.
    assert state.next_analysis_at is not None
    assert state.next_analysis_reason == "bounded_batch_backlog"

    second = await worker._process(await make_due(states))
    assert second == "committed"
    second_conversation = analyzer.conversations[1]
    assert [item.id for item in second_conversation.messages] == [
        f"m{i}" for i in range(35, 85)
    ]
    assert second_conversation.pending_message_ids == tuple(
        f"m{i}" for i in range(50, 85)
    )

    state = await states.get("child", CHAT)
    assert state is not None
    assert state.next_analysis_at is None
    assert state.last_analyzed_version == state.activity_version
    # No skipped unprocessed messages: every backlog message was marked.
    assert await processed_ids(messages) == {f"m{i}" for i in range(85)}
    assert await messages.count_pending_for_guard(user_id="child", chat_id=CHAT) == 0


async def test_message_arriving_during_analysis_stays_pending_and_scheduled() -> None:
    messages = InMemoryMessageRepository()
    await seed(messages, 3)
    analyzer = RecordingAnalyzer()
    late = message("late", BASE - timedelta(minutes=1))

    async def arrive_during_analysis() -> None:
        await messages.save(late)

    analyzer.hooks.append(arrive_during_analysis)
    states = InMemoryGuardChatStateRepository()
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=InMemoryGuardSimpleAssessmentRepository(),
        analyzer=analyzer,
    )

    first = await worker._process(await make_due(states))
    assert first == "committed"
    first_conversation = analyzer.conversations[0]
    assert "late" not in [item.id for item in first_conversation.messages]
    assert await processed_ids(messages) == {"m0", "m1", "m2"}

    # The arrival keeps the chat scheduled; the next run processes it.
    second = await worker._process(await make_due(states))
    assert second == "committed"
    assert [item.id for item in analyzer.conversations[1].messages] == [
        "m0",
        "m1",
        "m2",
        "late",
    ]
    assert await processed_ids(messages) == {"m0", "m1", "m2", "late"}


# --- failure, retry and locking ------------------------------------------------


async def test_failed_analysis_leaves_messages_pending_and_releases_lock() -> None:
    messages = InMemoryMessageRepository()
    await seed(messages, 3)
    states = InMemoryGuardChatStateRepository()
    lock = InMemoryGuardChatLock()
    analyzer = RecordingAnalyzer()

    failing = make_worker(
        states=states,
        messages=messages,
        assessments=InMemoryGuardSimpleAssessmentRepository(),
        analyzer=FailingAnalyzer(),
        chat_lock=lock,
    )

    with pytest.raises(RuntimeError):
        await failing._process(await make_due(states))

    # Nothing marked, schedule untouched, lock released for the retry.
    assert await processed_ids(messages) == set()
    state = await states.get("child", CHAT)
    assert state is not None
    assert state.next_analysis_at is not None

    retry = make_worker(
        states=states,
        messages=messages,
        assessments=InMemoryGuardSimpleAssessmentRepository(),
        analyzer=analyzer,
        chat_lock=lock,
    )
    assert await retry._process(await make_due(states)) == "committed"
    assert await processed_ids(messages) == {"m0", "m1", "m2"}


async def test_concurrent_workers_on_same_chat_skip_while_lock_held() -> None:
    messages = InMemoryMessageRepository()
    await seed(messages, 2)
    lock = InMemoryGuardChatLock()
    states = InMemoryGuardChatStateRepository()
    assessments = InMemoryGuardSimpleAssessmentRepository()
    analyzer = RecordingAnalyzer()
    inside_analysis = asyncio.Event()

    async def wait_until_released() -> None:
        inside_analysis.set()
        await asyncio.sleep(0.05)

    analyzer.hooks.append(wait_until_released)
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=assessments,
        analyzer=analyzer,
        chat_lock=lock,
    )
    events = []

    class RecordingEvents:
        async def record(self, event):
            events.append(event)

    worker._pipeline_events = RecordingEvents()
    first = asyncio.create_task(worker._process(await make_due(states)))
    await inside_analysis.wait()
    second = await worker._process(await make_due(states))
    assert second == "locked"
    busy_events = [e for e in events if e.event_name == "guard.analysis.lock_busy"]
    assert len(busy_events) == 1
    assert busy_events[0].status == "skipped"
    assert busy_events[0].chat_id_hash == CHAT
    assert await first == "committed"
    assert len(analyzer.conversations) == 1
    assert len(assessments.assessments) == 1


async def test_different_chats_lock_independently() -> None:
    lock = InMemoryGuardChatLock()
    async with lock.try_acquire(child_user_id="child", chat_id=CHAT) as first:
        assert first
        async with lock.try_acquire(child_user_id="child", chat_id=GROUP) as second:
            assert second
        async with lock.try_acquire(child_user_id="other", chat_id=CHAT) as third:
            assert third
    async with lock.try_acquire(child_user_id="child", chat_id=CHAT) as reacquired:
        assert reacquired


async def test_concurrent_processing_of_different_chats() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(message("a1", BASE - timedelta(minutes=10), chat_id=CHAT))
    await messages.save(message("g1", BASE - timedelta(minutes=10), chat_id=GROUP))
    lock = InMemoryGuardChatLock()
    states = InMemoryGuardChatStateRepository()
    analyzer = RecordingAnalyzer()
    both_analyzing = asyncio.Event()
    analyzing_count = 0

    async def barrier() -> None:
        nonlocal analyzing_count
        analyzing_count += 1
        if analyzing_count == 2:
            both_analyzing.set()
        await asyncio.wait_for(both_analyzing.wait(), timeout=1)

    analyzer.hooks.append(barrier)
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=InMemoryGuardSimpleAssessmentRepository(),
        analyzer=analyzer,
        chat_lock=lock,
    )
    results = await asyncio.gather(
        worker._process(await make_due(states, chat_id=CHAT)),
        worker._process(await make_due(states, chat_id=GROUP)),
    )
    assert results == ["committed", "committed"]
    assert {conversation.chat_id for conversation in analyzer.conversations} == {
        CHAT,
        GROUP,
    }


# --- determinism and day scoping ------------------------------------------------


async def test_identical_timestamps_are_deterministic_and_never_skipped() -> None:
    messages = InMemoryMessageRepository()
    same = BASE - timedelta(minutes=10)
    # Same timestamp: save order (created_at) breaks the tie deterministically.
    await messages.save(message("tie-a", same))
    await messages.save(message("tie-b", same))
    await messages.save(message("tie-c", same))
    await messages.mark_guard_processed(["tie-a"], processed_at=BASE)
    analyzer = RecordingAnalyzer()
    states = InMemoryGuardChatStateRepository()
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=InMemoryGuardSimpleAssessmentRepository(),
        analyzer=analyzer,
    )

    assert await worker._process(await make_due(states)) == "committed"
    conversation = analyzer.conversations[0]
    # The processed same-timestamp message is included as context (tie-break
    # by created_at), and both pending messages are marked processed.
    assert [item.id for item in conversation.messages] == ["tie-a", "tie-b", "tie-c"]
    assert conversation.pending_message_ids == ("tie-b", "tie-c")
    assert await processed_ids(messages) == {"tie-a", "tie-b", "tie-c"}


async def test_previous_day_backlog_uses_that_days_context_only() -> None:
    messages = InMemoryMessageRepository()
    yesterday = BASE - timedelta(days=1)
    await messages.save(message("y1", yesterday - timedelta(minutes=30)))
    await messages.save(message("y2", yesterday - timedelta(minutes=20)))
    await messages.save(message("t1", BASE - timedelta(minutes=30)))
    await messages.save(message("t2", BASE - timedelta(minutes=20)))
    analyzer = RecordingAnalyzer()
    states = InMemoryGuardChatStateRepository()
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=InMemoryGuardSimpleAssessmentRepository(),
        analyzer=analyzer,
    )

    first = await worker._process(await make_due(states))
    assert first == "committed"
    # First batch: yesterday's pending messages with yesterday-only context —
    # no cross-day mixing, nothing discarded at midnight.
    first_conversation = analyzer.conversations[0]
    assert [item.id for item in first_conversation.messages] == ["y1", "y2"]
    assert first_conversation.pending_message_ids == ("y1", "y2")

    second = await worker._process(await make_due(states))
    assert second == "committed"
    # Second batch: today's messages with today-only context (no carry-over).
    second_conversation = analyzer.conversations[1]
    assert [item.id for item in second_conversation.messages] == ["t1", "t2"]
    assert await processed_ids(messages) == {"y1", "y2", "t1", "t2"}


async def test_midnight_quiet_period_crossover_analyzes_own_day() -> None:
    """A 23:58 message scheduled at 00:03 is analyzed with ITS day window —
    not silently dropped by the current-day-only rule."""
    messages = InMemoryMessageRepository()
    late_night = datetime(2026, 10, 16, 20, 58, tzinfo=timezone.utc)  # 23:58 local
    await messages.save(message("late-night", late_night))
    analyzer = RecordingAnalyzer()
    states = InMemoryGuardChatStateRepository()
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=InMemoryGuardSimpleAssessmentRepository(),
        analyzer=analyzer,
    )

    assert await worker._process(await make_due(states)) == "committed"
    conversation = analyzer.conversations[0]
    assert [item.id for item in conversation.messages] == ["late-night"]
    # Window start is local midnight (21:00 UTC) of the message's own day.
    assert conversation.window_start == datetime(
        2026, 10, 15, 21, 0, tzinfo=timezone.utc
    )


# --- drain, integrity, exposure durability -------------------------------------


async def test_due_chat_without_pending_drains_silently() -> None:
    messages = InMemoryMessageRepository()
    await seed(messages, 3)
    await messages.mark_guard_processed([f"m{i}" for i in range(3)], processed_at=BASE)
    analyzer = RecordingAnalyzer()
    states = InMemoryGuardChatStateRepository()
    assessments = InMemoryGuardSimpleAssessmentRepository()
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=assessments,
        analyzer=analyzer,
    )

    status = await worker._process(await make_due(states))

    assert status == "drained"
    assert analyzer.conversations == []
    assert assessments.assessments == []
    state = await states.get("child", CHAT)
    assert state is not None
    assert state.next_analysis_at is None
    assert state.last_analyzed_version == state.activity_version


async def test_drain_refuses_to_clear_schedule_when_pending_exists() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(message("m0", BASE))
    states = InMemoryGuardChatStateRepository()
    await make_due(states)
    commit = InMemoryGuardSimpleAssessmentCommitRepository(
        states, InMemoryGuardSimpleAssessmentRepository(), messages=messages
    )

    assert await commit.drain_if_no_pending("child", CHAT, analyzed_at=BASE) is False
    state = await states.get("child", CHAT)
    assert state is not None
    assert state.next_analysis_at is not None


async def test_partial_marking_is_an_integrity_failure() -> None:
    messages = InMemoryMessageRepository()
    await seed(messages, 2)
    await messages.mark_guard_processed(["m1"], processed_at=BASE)
    states = InMemoryGuardChatStateRepository()
    await make_due(states)
    commit = InMemoryGuardSimpleAssessmentCommitRepository(
        states, InMemoryGuardSimpleAssessmentRepository(), messages=messages
    )

    with pytest.raises(GuardProcessingIntegrityError):
        await commit.advance_processing_checkpoint(
            child_user_id="child",
            chat_id=CHAT,
            processed_message_ids=["m0", "m1"],
            analyzed_at=BASE,
        )
    # Nothing new was marked.
    assert await processed_ids(messages) == {"m1"}


async def test_out_of_order_straggler_is_reanchored_and_eventually_processed() -> None:
    """A late out-of-order pending message older than ≥ cap newer same-day
    messages cannot fit in the capped window ending at the batch boundary.
    Pre-fix this raised GuardProcessingIntegrityError on every run; the
    batch must be reduced to the straggler (which the re-anchored window
    always contains), and the remaining pendings must drain afterwards."""
    messages = InMemoryMessageRepository()
    await messages.save(message("straggler", at(0)))
    for index in range(1, 56):
        await messages.save(message(f"m{index}", at(index)))
    await messages.mark_guard_processed(
        [f"m{index}" for index in range(1, 56)], processed_at=BASE
    )
    for index in (90, 91, 92):
        await messages.save(message(f"p{index}", at(index)))
    analyzer = RecordingAnalyzer()
    states = InMemoryGuardChatStateRepository()
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=InMemoryGuardSimpleAssessmentRepository(),
        analyzer=analyzer,
    )

    assert await worker._process(await make_due(states)) == "committed"
    conversation = analyzer.conversations[0]
    assert conversation.pending_message_ids == ("straggler",)
    assert [item.id for item in conversation.messages] == ["straggler"]
    assert len(conversation.messages) <= 50
    assert "straggler" in await processed_ids(messages)

    # The dropped pendings anchor the next batch and are processed normally.
    assert await worker._process(await make_due(states)) == "committed"
    second = analyzer.conversations[1]
    assert set(second.pending_message_ids) == {"p90", "p91", "p92"}
    assert await processed_ids(messages) >= {
        "straggler",
        "p90",
        "p91",
        "p92",
    }


async def test_media_retry_deferral_keeps_batch_pending_for_retry() -> None:
    from dataclasses import replace as dc_replace

    from echo_v2.domain.media_enrichment import EnrichmentStatus, MessageEnrichment
    from echo_v2.services.guard_conversation import SimpleGuardConversationBuilder
    from echo_v2.services.media_enrichment import EnrichedMessage

    class ToggleableEnrichment:
        def __init__(self) -> None:
            self.pending = True

        async def enrich(self, messages):
            return [
                EnrichedMessage(
                    message=item,
                    enrichment=(
                        MessageEnrichment(
                            message_id=item.id,
                            enrichment_version="test-media",
                            status=EnrichmentStatus.PENDING,
                            next_retry_at=item.timestamp + timedelta(minutes=5),
                        )
                        if self.pending
                        else None
                    ),
                    effective_text=item.text or "",
                )
                for item in messages
            ]

    messages = InMemoryMessageRepository()
    media = dc_replace(message("media", BASE - timedelta(minutes=5)), text=None)
    await messages.save(media)
    enrichment = ToggleableEnrichment()
    builder = SimpleGuardConversationBuilder(messages, enrichment_service=enrichment)
    analyzer = RecordingAnalyzer()
    states = InMemoryGuardChatStateRepository()
    assessments = InMemoryGuardSimpleAssessmentRepository()
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=assessments,
        analyzer=analyzer,
        conversation_builder=builder,
    )

    first = await worker._process(await make_due(states))
    assert first == "deferred"
    # The deferral marks nothing — the whole batch stays pending for retry.
    assert await processed_ids(messages) == set()
    state = await states.get("child", CHAT)
    assert state is not None
    assert state.next_analysis_at == BASE - timedelta(minutes=5) + timedelta(minutes=5)
    assert state.next_analysis_reason == "incomplete_media_evidence"

    # An unchanged retry persists no new rows and no new judge jobs.
    assert len(assessments.assessments) == 1
    second = await worker._process(await make_due(states))
    assert second == "deferred"
    assert len(assessments.assessments) == 1

    # The retry re-selects the same batch and marks it once media resolves.
    enrichment.pending = False
    assert await worker._process(await make_due(states)) == "committed"
    assert await processed_ids(messages) == {"media"}


async def test_exposure_persistence_failure_rolls_back_the_whole_batch() -> None:
    """An exposure persistence failure inside the atomic batch commit rolls
    back the Security assessment, the exposure assessment, the judge jobs
    and the checkpoint — the batch stays pending and the retry starts clean
    (pre-fix: the Security row was orphaned and the retry duplicated it)."""
    messages = InMemoryMessageRepository()
    await messages.save(message("g1", BASE - timedelta(minutes=10), chat_id=GROUP))
    states = InMemoryGuardChatStateRepository()
    assessments = InMemoryGuardSimpleAssessmentRepository()

    class FailingExposureRepository(InMemoryGuardExposureAssessmentRepository):
        async def save(self, assessment):
            raise RuntimeError("exposure persistence failed")

    class FakeExposureAnalyzer:
        async def analyze(self, conversation):
            return ExposureAssessment(
                significant_exposure=True,
                category=ExposureCategory.BULLYING,
                summary="summary",
                evidence_message_ids=("g1",),
                reason="reason",
                model="test",
                prompt_version="prompt",
                analyzer_version="analyzer",
            )

    worker = make_worker(
        states=states,
        messages=messages,
        assessments=assessments,
        analyzer=RecordingAnalyzer(),
        exposure_repo=FailingExposureRepository(states),
        exposure_analyzer=FakeExposureAnalyzer(),
    )

    with pytest.raises(RuntimeError, match="exposure persistence failed"):
        await worker._process(await make_due(states, chat_id=GROUP))

    # Full rollback: nothing persisted, nothing marked, still scheduled.
    assert assessments.assessments == []
    assert await processed_ids(messages) == set()
    state = await states.get("child", GROUP)
    assert state is not None
    assert state.next_analysis_at is not None


# --- analyzer-input integrity (selected ⊆ analyzed) -----------------------------


async def test_straggler_behind_cap_reduces_batch_and_drains() -> None:
    """A pending message with >= 50 later same-day messages can never fit in
    the capped window ending at the boundary — the batch must be reduced to
    the straggler (which the re-anchored window always contains) and the
    remaining pendings must drain afterwards; a message is never marked
    processed without analysis."""
    messages = InMemoryMessageRepository()
    await messages.save(message("s0", BASE))
    for index in range(1, 51):
        await messages.save(message(f"p{index}", BASE + timedelta(minutes=index)))
    await messages.mark_guard_processed(
        [f"p{index}" for index in range(1, 51)], processed_at=BASE
    )
    for index in range(1, 40):
        await messages.save(message(f"s{index}", BASE + timedelta(minutes=50 + index)))
    analyzer = RecordingAnalyzer()
    states = InMemoryGuardChatStateRepository()
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=InMemoryGuardSimpleAssessmentRepository(),
        analyzer=analyzer,
    )

    # The batch reduces to the straggler instead of aborting the run.
    assert await worker._process(await make_due(states)) == "committed"
    first = analyzer.conversations[0]
    assert first.pending_message_ids == ("s0",)
    assert [item.id for item in first.messages] == ["s0"]
    assert len(first.messages) <= 50
    assert await processed_ids(messages) == {f"p{index}" for index in range(1, 51)} | {
        "s0"
    }

    # The dropped pendings anchor the next batch and drain normally.
    assert await worker._process(await make_due(states)) == "committed"
    second = analyzer.conversations[1]
    assert set(second.pending_message_ids) == {f"s{index}" for index in range(1, 40)}
    assert await processed_ids(messages) == {f"p{index}" for index in range(1, 51)} | {
        "s0"
    } | {f"s{index}" for index in range(1, 40)}


async def test_out_of_order_race_between_selection_and_window_heals_on_retry() -> None:
    """A message landing between pending selection and window loading can
    push a selected message out of the capped window — the batch reduces to
    the straggler, then the retry re-selects (including the latecomer) and
    drains everything."""

    class RaceInjectingRepository(InMemoryMessageRepository):
        def __init__(self, latecomer: Message) -> None:
            super().__init__()
            self._race_latecomer = latecomer
            self.injected = False

        async def list_for_chat_window(self, **kwargs):
            if not self.injected:
                self.injected = True
                await self.save(self._race_latecomer)
            return await super().list_for_chat_window(**kwargs)

    messages = RaceInjectingRepository(
        message("latecomer", BASE + timedelta(minutes=5))
    )
    await messages.save(message("s0", BASE))
    for index in range(1, 11):
        await messages.save(message(f"p{index}", BASE + timedelta(minutes=index)))
    await messages.mark_guard_processed(
        [f"p{index}" for index in range(1, 11)], processed_at=BASE
    )
    for index in range(1, 40):
        await messages.save(message(f"s{index}", BASE + timedelta(minutes=10 + index)))
    analyzer = RecordingAnalyzer()
    states = InMemoryGuardChatStateRepository()
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=InMemoryGuardSimpleAssessmentRepository(),
        analyzer=analyzer,
    )

    # First run: the injected latecomer pushes s0 out of the 50-cap window;
    # the batch reduces to s0 instead of aborting.
    pre_marked = {f"p{index}" for index in range(1, 11)}
    assert await worker._process(await make_due(states)) == "committed"
    assert messages.injected
    first = analyzer.conversations[0]
    assert first.pending_message_ids == ("s0",)
    assert await processed_ids(messages) == pre_marked | {"s0"}

    # Retry heals: the latecomer is now selected and the window contains it.
    assert await worker._process(await make_due(states)) == "committed"
    second = analyzer.conversations[1]
    assert "latecomer" in second.pending_message_ids
    assert set(second.pending_message_ids) == {"latecomer"} | {
        f"s{index}" for index in range(1, 40)
    }
    assert await processed_ids(messages) == pre_marked | {
        "s0",
        "latecomer",
        *(f"s{index}" for index in range(1, 40)),
    }
    assert await messages.count_pending_for_guard(user_id="child", chat_id=CHAT) == 0


# --- late (out-of-order) arrivals in drained chats -------------------------------


async def test_late_message_in_drained_chat_is_scheduled_and_processed() -> None:
    """A late out-of-order message arriving in a fully drained chat must be
    scheduled (not stranded) and processed by the next worker run."""
    from echo_v2.services.guard_taxonomy import GuardDecision

    messages = InMemoryMessageRepository()
    await seed(messages, 3)
    await messages.mark_guard_processed(
        [f"m{index}" for index in range(3)], processed_at=BASE
    )
    states = InMemoryGuardChatStateRepository()
    state = await make_due(states)
    await states.mark_processed(
        "child",
        CHAT,
        state.activity_version,
        decision=GuardDecision.NONE,
        analyzed_at=BASE,
    )
    drained = await states.get("child", CHAT)
    assert drained is not None
    assert drained.next_analysis_at is None

    late = message("late", BASE - timedelta(hours=2))
    await messages.save(late)
    await states.upsert_on_message(
        child_user_id="child",
        chat_id=CHAT,
        observed_at=late.timestamp,
        next_analysis_at=late.timestamp + timedelta(minutes=5),
        pending_since=late.timestamp,
        next_analysis_reason="fixed_parent_attention_quiet_period",
        connection_id="connection",
    )
    state = await states.get("child", CHAT)
    assert state is not None
    assert state.next_analysis_at == late.timestamp + timedelta(minutes=5)
    assert state.activity_version == drained.activity_version + 1
    assert state.last_message_at == BASE  # head unchanged

    analyzer = RecordingAnalyzer()
    worker = make_worker(
        states=states,
        messages=messages,
        assessments=InMemoryGuardSimpleAssessmentRepository(),
        analyzer=analyzer,
    )
    assert await worker.run_once()
    assert [item.id for item in analyzer.conversations[0].messages] == [
        "m0",
        "m1",
        "m2",
        "late",
    ]
    assert await processed_ids(messages) == {"m0", "m1", "m2", "late"}
    state = await states.get("child", CHAT)
    assert state is not None
    assert state.next_analysis_at is None
