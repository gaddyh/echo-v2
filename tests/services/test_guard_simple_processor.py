"""Tests for Baseline B daily windows and prior-concern context."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_exposure import ExposureAssessment, ExposureCategory
from echo_v2.domain.guard_simple import ChildRole, SafetyAssessment
from echo_v2.domain.media_enrichment import EnrichmentStatus, MessageEnrichment
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.persistence.guard_simple_repositories import (
    InMemoryGuardSimpleAssessmentRepository,
)
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_conversation import SimpleGuardConversationBuilder
from echo_v2.services.guard_simple_processor import GuardSimpleProcessor
from echo_v2.services.media_enrichment import EnrichedMessage

pytestmark = pytest.mark.asyncio
BASE = datetime(2026, 10, 16, 8, tzinfo=timezone.utc)


class FakeAnalyzer:
    def __init__(self, parent_should_know: bool | None = False) -> None:
        self.parent_should_know = parent_should_know
        self.conversations = []

    async def analyze(self, conversation):
        self.conversations.append(conversation)
        return SafetyAssessment(
            parent_should_know=self.parent_should_know,
            child_role=ChildRole.TARGET
            if self.parent_should_know
            else ChildRole.PARTICIPANT,
            summary="assessment",
            evidence_message_ids=(conversation.messages[0].id,)
            if conversation.messages
            else (),
            reason="reason",
            model="test",
            prompt_version="prompt",
            analyzer_version="analyzer",
        )


class FakeExposureAnalyzer:
    def __init__(self) -> None:
        self.conversations = []

    async def analyze(self, conversation):
        self.conversations.append(conversation)
        return ExposureAssessment(
            significant_exposure=True,
            category=ExposureCategory.BULLYING,
            summary="Another participant is repeatedly targeted.",
            evidence_message_ids=(conversation.messages[0].id,)
            if conversation.messages
            else (),
            reason="Repeated targeted humiliation.",
            model="test",
            prompt_version="prompt",
            analyzer_version="analyzer",
        )


class FailingExposureAnalyzer:
    async def analyze(self, conversation):
        raise RuntimeError("temporary exposure failure")


class PendingMediaEnrichment:
    async def enrich(self, messages):
        return [
            EnrichedMessage(
                message=item,
                enrichment=MessageEnrichment(
                    message_id=item.id,
                    enrichment_version="test-media",
                    status=EnrichmentStatus.PENDING,
                    next_retry_at=item.timestamp + timedelta(minutes=5)
                    if item.timestamp
                    else None,
                ),
                effective_text=item.text or "",
            )
            for item in messages
        ]


class FakeTimezoneResolver:
    def __init__(self, value: str | None) -> None:
        self.value = value

    async def get_timezone(self, child_user_id: str) -> str | None:
        return self.value


def message(
    message_id: str,
    at: datetime,
    *,
    direction: MessageDirection = MessageDirection.INBOUND,
    sender_id: str | None = "sender",
    chat_id: str = "group@g.us",
) -> Message:
    return Message(
        id=message_id,
        user_id="child",
        connection_id="connection",
        chat_id=chat_id,
        provider_message_id=f"provider-{message_id}",
        direction=direction,
        sender_id=sender_id,
        timestamp=at,
        text=message_id,
    )


async def test_builder_selects_oldest_pending_and_ends_window_at_boundary() -> None:
    messages = InMemoryMessageRepository()
    for index in range(101):
        await messages.save(message(f"m{index}", BASE - timedelta(minutes=index)))
    await messages.save(message("yesterday", BASE - timedelta(days=1)))
    # Yesterday's message was already processed by a previous run.
    await messages.mark_guard_processed(["yesterday"], processed_at=BASE)

    built = await SimpleGuardConversationBuilder(
        messages, max_messages=100, max_new_messages=40
    ).build(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        timezone_name="Asia/Jerusalem",
        as_of=BASE,
    )

    # The batch is the 40 OLDEST pending messages of the day, oldest first.
    assert built.pending_message_ids == tuple(
        f"m{index}" for index in range(100, 60, -1)
    )
    # The window ends at the boundary (m61), not at the newest message (m0).
    assert [item.id for item in built.messages] == [
        f"m{index}" for index in range(100, 60, -1)
    ]
    assert built.window_end == BASE - timedelta(minutes=61)
    assert not built.truncated
    assert all(item.id != "yesterday" for item in built.messages)


async def test_invalid_timezone_falls_back_to_pilot_timezone() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(message("m1", BASE))

    built = await SimpleGuardConversationBuilder(messages).build(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="chat@c.us",
        timezone_name="not/a-zone",
        as_of=BASE,
    )

    assert built.timezone == "Asia/Jerusalem"


async def test_incomplete_media_without_text_is_unknown() -> None:
    messages = InMemoryMessageRepository()
    media = replace(message("media", BASE, sender_id="classmate"), text=None)
    await messages.save(media)
    builder = SimpleGuardConversationBuilder(
        messages,
        enrichment_service=PendingMediaEnrichment(),
    )
    analyzer = FakeAnalyzer(True)
    processor = GuardSimpleProcessor(
        message_repo=messages,
        analyzer=analyzer,
        assessment_repo=InMemoryGuardSimpleAssessmentRepository(),
        conversation_builder=builder,
    )

    result = await processor.process(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        as_of=BASE,
    )

    assert result.parent_should_know is None
    assert result.reason == "incomplete_media_evidence"
    assert result.diagnostics["llm_skipped"] is True
    assert analyzer.conversations == []


async def test_exposure_receives_identical_conversation() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(message("m1", BASE, sender_id="classmate"))
    assessments = InMemoryGuardSimpleAssessmentRepository()
    await assessments.save(
        SafetyAssessment(
            parent_should_know=True,
            child_role=ChildRole.TARGET,
            summary="Prior child concern",
            evidence_message_ids=("old",),
            reason="prior",
            child_user_id="child",
            connection_id="connection",
            chat_id="group@g.us",
            created_at=BASE - timedelta(days=1),
        )
    )
    security = FakeAnalyzer(False)
    exposure = FakeExposureAnalyzer()
    processor = GuardSimpleProcessor(
        message_repo=messages,
        analyzer=security,
        exposure_analyzer=exposure,
        assessment_repo=assessments,
    )

    child_result, exposure_result = await processor.process_with_exposure(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        as_of=BASE,
    )

    assert child_result.parent_should_know is False
    assert exposure_result is not None and exposure_result.significant_exposure is True
    assert exposure.conversations[0] == security.conversations[0]


async def test_exposure_assessment_carries_child_and_chat_names() -> None:
    """The exposure alert template's first body parameter is the child's
    name (PR #162 contract). The processor is the only production source of
    that name — it must propagate the resolved name into the assessment."""
    messages = InMemoryMessageRepository()
    await messages.save(
        replace(message("m1", BASE, sender_id="classmate"), chat_name="הכיתה שלנו")
    )
    processor = GuardSimpleProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(False),
        exposure_analyzer=FakeExposureAnalyzer(),
        assessment_repo=InMemoryGuardSimpleAssessmentRepository(),
    )

    _child, exposure_result = await processor.process_with_exposure(
        child_user_id="child",
        child_name="שי",
        connection_id="connection",
        chat_id="group@g.us",
        as_of=BASE,
    )

    assert exposure_result is not None
    assert exposure_result.child_name == "שי"
    assert exposure_result.chat_name == "הכיתה שלנו"


async def test_exposure_assessment_carries_child_name_via_judge_context() -> None:
    """process_with_context (the judge path) shares the same propagation."""
    messages = InMemoryMessageRepository()
    await messages.save(message("m1", BASE, sender_id="classmate"))
    processor = GuardSimpleProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(False),
        exposure_analyzer=FakeExposureAnalyzer(),
        assessment_repo=InMemoryGuardSimpleAssessmentRepository(),
    )

    prepared = await processor.process_with_context(
        child_user_id="child",
        child_name="שי",
        connection_id="connection",
        chat_id="group@g.us",
        include_exposure=True,
        as_of=BASE,
    )

    assert prepared.exposure_assessment is not None
    assert prepared.exposure_assessment.child_name == "שי"


async def test_synced_chat_name_takes_precedence_over_stale_message_names() -> None:
    """Rename regression: the chat-state name (kept fresh by the WAHA
    chat-metadata sync) wins over historical message-level names, so a
    renamed group is reflected on the next assessment even when the
    window still holds messages carrying the old name."""
    messages = InMemoryMessageRepository()
    await messages.save(
        replace(message("m1", BASE, sender_id="classmate"), chat_name="Old Name")
    )
    processor = GuardSimpleProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(False),
        assessment_repo=InMemoryGuardSimpleAssessmentRepository(),
    )

    prepared = await processor.process_with_context(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        include_exposure=False,
        as_of=BASE,
        chat_name="Renamed Group",
    )

    assert prepared is not None
    assert prepared.security_conversation.chat_name == "Renamed Group"
    assert prepared.security_assessment.chat_name == "Renamed Group"


async def test_builder_falls_back_to_message_name_then_chat_id() -> None:
    """Without a synced name the historical precedence is preserved:
    latest non-empty message-level name, then the raw chat id."""
    messages = InMemoryMessageRepository()
    await messages.save(
        replace(message("m1", BASE, sender_id="classmate"), chat_name="Message Name")
    )
    builder = SimpleGuardConversationBuilder(messages)

    from_message = await builder.build(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        timezone_name="Asia/Jerusalem",
        as_of=BASE,
    )
    assert from_message.chat_name == "Message Name"

    unnamed = await builder.build(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        timezone_name="Asia/Jerusalem",
        as_of=BASE,
        chat_name=None,
    )
    assert unnamed.chat_name == "Message Name"
    assert unnamed.chat_name is not None

    # an explicitly empty synced name falls through the same way
    empty = await builder.build(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        timezone_name="Asia/Jerusalem",
        as_of=BASE,
        chat_name="",
    )
    assert empty.chat_name == "Message Name"


async def test_builder_chat_id_fallback_when_no_name_anywhere() -> None:
    """WAHA group with no synced name and unnamed messages shows the id."""
    messages = InMemoryMessageRepository()
    await messages.save(message("m1", BASE, sender_id="classmate"))
    built = await SimpleGuardConversationBuilder(messages).build(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        timezone_name="Asia/Jerusalem",
        as_of=BASE,
    )
    assert built.chat_name == "group@g.us"


async def test_exposure_failure_becomes_unknown_without_affecting_child() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(message("m1", BASE, sender_id="classmate"))
    processor = GuardSimpleProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(False),
        exposure_analyzer=FailingExposureAnalyzer(),
        assessment_repo=InMemoryGuardSimpleAssessmentRepository(),
    )
    child_result, exposure_result = await processor.process_with_exposure(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        as_of=BASE,
    )
    assert child_result.parent_should_know is False
    assert exposure_result is not None
    assert exposure_result.significant_exposure is None
    assert exposure_result.reason == "exposure_analyzer_failed"


async def test_private_chat_does_not_run_exposure_analyzer() -> None:
    exposure = FakeExposureAnalyzer()
    processor = GuardSimpleProcessor(
        message_repo=InMemoryMessageRepository(),
        analyzer=FakeAnalyzer(False),
        exposure_analyzer=exposure,
        assessment_repo=InMemoryGuardSimpleAssessmentRepository(),
    )
    _, exposure_result = await processor.process_with_exposure(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="private@c.us",
        as_of=BASE,
    )
    assert exposure_result is None
    assert exposure.conversations == []


async def test_group_can_concern_child_without_child_authored_message() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(message("m1", BASE, sender_id="classmate"))

    built = await SimpleGuardConversationBuilder(messages).build(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        timezone_name="Asia/Jerusalem",
        as_of=BASE + timedelta(minutes=1),
    )

    assert built.identity_verified
    assert built.messages[0].sender == "other"


async def test_missing_sender_attribution_fails_closed() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(message("m1", BASE, sender_id=None))
    analyzer = FakeAnalyzer(True)
    assessments = InMemoryGuardSimpleAssessmentRepository()
    processor = GuardSimpleProcessor(
        message_repo=messages,
        analyzer=analyzer,
        assessment_repo=assessments,
        timezone_resolver=FakeTimezoneResolver("Asia/Jerusalem"),
    )

    result = await processor.process(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        as_of=BASE + timedelta(minutes=1),
    )

    assert result.parent_should_know is None
    assert result.child_role is ChildRole.UNKNOWN
    assert not result.identity_verified
    assert result.input_message_ids == ("m1",)
    assert result.input_content_hash
    assert assessments.assessments == []


async def _store_prior_day_assessment(
    assessments: InMemoryGuardSimpleAssessmentRepository,
    *,
    parent_should_know: bool | None,
    diagnostics: dict | None = None,
) -> None:
    await assessments.save(
        SafetyAssessment(
            parent_should_know=parent_should_know,
            child_role=ChildRole.TARGET
            if parent_should_know
            else ChildRole.PARTICIPANT,
            summary="Yesterday's concern",
            evidence_message_ids=("old",),
            reason="prior",
            child_user_id="child",
            connection_id="connection",
            chat_id="group@g.us",
            created_at=BASE - timedelta(days=1),
            first_detected_at=BASE - timedelta(days=2),
            last_evidence_at=BASE - timedelta(days=1),
            diagnostics=diagnostics or {},
        )
    )


async def test_previous_day_unresolved_true_is_not_injected_as_context() -> None:
    """Analyzer decisions depend exclusively on the current day's conversation."""
    with_history = InMemoryGuardSimpleAssessmentRepository()
    await _store_prior_day_assessment(with_history, parent_should_know=True)
    without_history = InMemoryGuardSimpleAssessmentRepository()
    messages = InMemoryMessageRepository()
    await messages.save(message("m1", BASE, sender_id="classmate"))
    analyzer_with = FakeAnalyzer(False)
    analyzer_without = FakeAnalyzer(False)

    result_with = await GuardSimpleProcessor(
        message_repo=messages,
        analyzer=analyzer_with,
        assessment_repo=with_history,
    ).process(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        as_of=BASE + timedelta(minutes=1),
    )
    result_without = await GuardSimpleProcessor(
        message_repo=messages,
        analyzer=analyzer_without,
        assessment_repo=without_history,
    ).process(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        as_of=BASE + timedelta(minutes=1),
    )

    assert analyzer_with.conversations[0] == analyzer_without.conversations[0]
    assert result_with.parent_should_know is False
    assert result_without.parent_should_know is False
    assert result_with.diagnostics == result_without.diagnostics
    assert "prior_concern_id" not in result_with.diagnostics


async def test_previous_day_semantic_uncertainty_is_not_carried() -> None:
    """The previous-day uncertainty bridge is gone: legacy uncertain rows have
    no effect on the current day's analysis."""
    assessments = InMemoryGuardSimpleAssessmentRepository()
    await _store_prior_day_assessment(
        assessments,
        parent_should_know=None,
        diagnostics={"semantic_uncertainty": True},
    )
    messages = InMemoryMessageRepository()
    await messages.save(message("m1", BASE, sender_id="classmate"))
    analyzer = FakeAnalyzer(False)

    result = await GuardSimpleProcessor(
        message_repo=messages,
        analyzer=analyzer,
        assessment_repo=assessments,
    ).process(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        as_of=BASE + timedelta(minutes=1),
    )

    assert result.parent_should_know is False
    assert "prior_concern_id" not in result.diagnostics
    assert "semantic_uncertainty" not in result.diagnostics


async def test_first_detected_at_no_longer_inherits_across_days() -> None:
    """A fresh positive detection stamps the current observation time; the
    cross-day first_detected_at chain is the Incident Tracker's own concern."""
    assessments = InMemoryGuardSimpleAssessmentRepository()
    await _store_prior_day_assessment(assessments, parent_should_know=True)
    messages = InMemoryMessageRepository()
    await messages.save(message("m1", BASE, sender_id="classmate"))
    as_of = BASE + timedelta(minutes=1)

    result = await GuardSimpleProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(True),
        assessment_repo=assessments,
    ).process(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        as_of=as_of,
    )

    assert result.parent_should_know is True
    assert result.first_detected_at == as_of
    assert result.last_evidence_at == BASE


async def test_day_rollover_window_isolated_from_assessment_history() -> None:
    """Yesterday's pending messages are processed first with only that day's
    context; today's messages are analyzed with today-only context (no
    cross-day mixing) regardless of any stored assessment history."""
    assessments = InMemoryGuardSimpleAssessmentRepository()
    await _store_prior_day_assessment(assessments, parent_should_know=True)
    messages = InMemoryMessageRepository()
    await messages.save(message("yesterday", BASE - timedelta(days=1)))
    await messages.save(message("today-1", BASE, sender_id="classmate"))
    await messages.save(
        message("today-2", BASE + timedelta(minutes=1), sender_id="classmate")
    )
    analyzer = FakeAnalyzer(False)
    processor = GuardSimpleProcessor(
        message_repo=messages,
        analyzer=analyzer,
        assessment_repo=assessments,
    )

    first = await processor.process(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        as_of=BASE + timedelta(minutes=2),
    )
    assert first is not None
    assert [item.id for item in analyzer.conversations[0].messages] == ["yesterday"]

    # The checkpoint advance marks the processed batch; the next run drains
    # today's messages with today-only context.
    await messages.mark_guard_processed(["yesterday"], processed_at=BASE)
    second = await processor.process(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        as_of=BASE + timedelta(minutes=2),
    )
    assert second is not None
    assert [item.id for item in analyzer.conversations[1].messages] == [
        "today-1",
        "today-2",
    ]


async def test_processor_result_independent_of_stored_history() -> None:
    """Stored history (unresolved, uncertain, resolved) never changes the
    current-day assessment fields."""
    with_history = InMemoryGuardSimpleAssessmentRepository()
    await _store_prior_day_assessment(with_history, parent_should_know=True)
    await _store_prior_day_assessment(
        with_history,
        parent_should_know=None,
        diagnostics={"semantic_uncertainty": True},
    )
    without_history = InMemoryGuardSimpleAssessmentRepository()
    messages = InMemoryMessageRepository()
    await messages.save(message("m1", BASE, sender_id="classmate"))

    fields = (
        "parent_should_know",
        "summary",
        "reason",
        "evidence_message_ids",
        "input_message_ids",
        "input_content_hash",
        "window_start",
        "window_end",
    )
    results = []
    for repo in (with_history, without_history):
        result = await GuardSimpleProcessor(
            message_repo=messages,
            analyzer=FakeAnalyzer(True),
            assessment_repo=repo,
        ).process(
            child_user_id="child",
            child_name="Shay",
            connection_id="connection",
            chat_id="group@g.us",
            as_of=BASE + timedelta(minutes=1),
        )
        results.append(result)
    assert all(
        getattr(results[0], field) == getattr(results[1], field) for field in fields
    )
    assert results[0].diagnostics == results[1].diagnostics


async def test_negative_with_incomplete_media_is_deferred_not_committed() -> None:
    """O3 Security: a model negative on incomplete media is downgraded to an
    operational null (retryable), never committed as a confident negative."""
    messages = InMemoryMessageRepository()
    await messages.save(message("media", BASE, sender_id="classmate"))
    builder = SimpleGuardConversationBuilder(
        messages,
        enrichment_service=PendingMediaEnrichment(),
    )
    processor = GuardSimpleProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(False),
        assessment_repo=InMemoryGuardSimpleAssessmentRepository(),
        conversation_builder=builder,
    )

    result = await processor.process(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        as_of=BASE,
    )

    assert result.parent_should_know is None
    assert result.reason == "incomplete_media_evidence"
    assert (
        result.summary
        == "Media evidence is incomplete; the conversation will be retried."
    )
    assert result.diagnostics["retryable_media_evidence"] is True


async def test_positive_survives_incomplete_media_downgrade() -> None:
    """O3 Security: only non-positive answers are deferred — a model positive
    with incomplete media is preserved (media does not block true)."""
    messages = InMemoryMessageRepository()
    await messages.save(message("media", BASE, sender_id="classmate"))
    builder = SimpleGuardConversationBuilder(
        messages,
        enrichment_service=PendingMediaEnrichment(),
    )
    processor = GuardSimpleProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(True),
        assessment_repo=InMemoryGuardSimpleAssessmentRepository(),
        conversation_builder=builder,
    )

    result = await processor.process(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        as_of=BASE,
    )

    assert result.parent_should_know is True


async def test_missing_child_name_fails_closed() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(message("m1", BASE))
    processor = GuardSimpleProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(True),
        assessment_repo=InMemoryGuardSimpleAssessmentRepository(),
    )

    result = await processor.process(
        child_user_id="child",
        connection_id="connection",
        chat_id="group@g.us",
        child_name="",
        as_of=BASE,
    )

    assert result.parent_should_know is None
    assert not result.identity_verified


async def test_empty_day_is_unknown_and_does_not_create_false_result() -> None:
    """A due chat with no pending messages produces no assessment at all —
    an empty inbox is not an assessment."""
    messages = InMemoryMessageRepository()
    analyzer = FakeAnalyzer(False)
    assessments = InMemoryGuardSimpleAssessmentRepository()
    processor = GuardSimpleProcessor(
        message_repo=messages,
        analyzer=analyzer,
        assessment_repo=assessments,
    )

    result = await processor.process(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="chat@c.us",
        as_of=BASE,
    )

    assert result is None
    assert analyzer.conversations == []


async def test_processor_rejects_non_positive_message_cap() -> None:
    with pytest.raises(ValueError, match="max_messages"):
        GuardSimpleProcessor(
            message_repo=InMemoryMessageRepository(),
            analyzer=FakeAnalyzer(),
            assessment_repo=InMemoryGuardSimpleAssessmentRepository(),
            max_messages=0,
        )


async def test_invalid_configured_timezone_uses_fallback() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(message("m1", BASE))
    analyzer = FakeAnalyzer()
    processor = GuardSimpleProcessor(
        message_repo=messages,
        analyzer=analyzer,
        assessment_repo=InMemoryGuardSimpleAssessmentRepository(),
        timezone_resolver=FakeTimezoneResolver("not/a-timezone"),
    )

    result = await processor.process(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id="group@g.us",
        as_of=BASE + timedelta(minutes=1),
    )

    assert result.timezone == "Asia/Jerusalem"


async def test_in_memory_history_can_list_and_resolve_assessments() -> None:
    repository = InMemoryGuardSimpleAssessmentRepository()
    assessment = SafetyAssessment(
        parent_should_know=True,
        child_role=ChildRole.TARGET,
        summary="concern",
        evidence_message_ids=("m1",),
        reason="reason",
        child_user_id="child",
        chat_id="chat@c.us",
        created_at=BASE,
    )
    assessment_id = await repository.save(assessment)

    assert (
        len(await repository.list_for_chat(child_user_id="child", chat_id="chat@c.us"))
        == 1
    )
    assert (
        await repository.resolve(assessment_id="missing", resolved_by="tester") is False
    )
    assert await repository.resolve(assessment_id=assessment_id, resolved_by="tester")
    resolved = await repository.get(assessment_id)
    assert resolved is not None and resolved.resolved_by == "tester"
