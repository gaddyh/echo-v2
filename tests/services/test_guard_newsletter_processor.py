"""Tests for the Newsletter Guard processor (content-incident semantics)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_newsletter import NewsletterAssessment
from echo_v2.domain.media_enrichment import EnrichmentStatus, MessageEnrichment
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.persistence.guard_simple_repositories import (
    GuardProcessingIntegrityError,
)
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_newsletter_processor import GuardNewsletterProcessor
from echo_v2.services.media_enrichment import EnrichedMessage

pytestmark = pytest.mark.asyncio
BASE = datetime(2026, 12, 13, 8, tzinfo=timezone.utc)
CHANNEL = "channel@newsletter"


class FakeAnalyzer:
    def __init__(self, parent_should_know: bool | None = False) -> None:
        self.parent_should_know = parent_should_know
        self.conversations = []

    async def analyze(self, conversation) -> NewsletterAssessment:
        self.conversations.append(conversation)
        return NewsletterAssessment(
            parent_should_know=self.parent_should_know,
            summary="סיכום",
            evidence_message_ids=(
                (conversation.messages[0].id,) if conversation.messages else ()
            )
            if self.parent_should_know
            else (),
            reason="reason",
            model="test",
            prompt_version="newsletter-v1",
            analyzer_version="analyzer",
        )


class FakeTimezoneResolver:
    async def get_timezone(self, child_user_id: str) -> str | None:
        return "Asia/Jerusalem"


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


def channel_message(
    message_id: str, at: datetime, *, chat_id: str = CHANNEL, text: str | None = None
) -> Message:
    return Message(
        id=message_id,
        user_id="child",
        connection_id="connection",
        chat_id=chat_id,
        provider_message_id=f"provider-{message_id}",
        direction=MessageDirection.INBOUND,
        sender_id=chat_id,
        timestamp=at,
        text=message_id if text is None else text,
    )


def processor(
    analyzer: FakeAnalyzer | None = None,
    *,
    enrichment=None,
) -> GuardNewsletterProcessor:
    return GuardNewsletterProcessor(
        message_repo=InMemoryMessageRepository(),
        analyzer=analyzer or FakeAnalyzer(),
        timezone_resolver=FakeTimezoneResolver(),
        enrichment_service=enrichment,
    )


async def test_channel_chat_type_and_no_child_name_in_input() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE))
    await messages.mark_guard_processed([], processed_at=BASE)
    # mark m1 pending by saving fresh; use a fresh repo instead
    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE))
    analyzer = FakeAnalyzer(parent_should_know=False)
    proc = GuardNewsletterProcessor(
        message_repo=messages,
        analyzer=analyzer,
        timezone_resolver=FakeTimezoneResolver(),
    )
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="Shay",
        as_of=BASE + timedelta(minutes=5),
    )
    assert prepared is not None
    conversation = analyzer.conversations[0]
    # Channel contract: chat_type "channel", no child name serialized —
    # the builder receives an empty name even though the child has one.
    assert conversation.chat_type == "channel"
    assert conversation.child_name == ""
    assert all(not m.is_monitored_child for m in conversation.messages)
    assert prepared.newsletter_assessment.chat_type == "channel"
    # The configured name is still persisted for the notification.
    assert prepared.newsletter_assessment.child_name == "Shay"


async def test_no_identity_gate_even_without_child_name() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE))
    proc = GuardNewsletterProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(parent_should_know=False),
        timezone_resolver=FakeTimezoneResolver(),
    )
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="",  # no configured child name at all
        as_of=BASE + timedelta(minutes=5),
    )
    # Content-incident contract: no identity gate — the decision stands.
    assert prepared is not None
    assert prepared.newsletter_assessment.parent_should_know is False


async def test_no_pending_messages_returns_none() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE))
    await messages.mark_guard_processed(["m1"], processed_at=BASE)
    proc = GuardNewsletterProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(),
        timezone_resolver=FakeTimezoneResolver(),
    )
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="Shay",
        as_of=BASE + timedelta(minutes=5),
    )
    assert prepared is None


async def test_pending_media_without_text_evidence_defers() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE, text=""))
    proc = GuardNewsletterProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(),
        timezone_resolver=FakeTimezoneResolver(),
        enrichment_service=PendingMediaEnrichment(),
    )
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="Shay",
        as_of=BASE + timedelta(minutes=5),
    )
    assert prepared is not None
    assessment = prepared.newsletter_assessment
    assert assessment.parent_should_know is None
    assert assessment.reason == "incomplete_media_evidence"
    assert assessment.diagnostics["llm_skipped"] is True
    assert assessment.diagnostics["retryable_media_evidence"] is True
    assert assessment.diagnostics["next_media_retry_at"] is not None


async def test_empty_context_is_an_operational_null() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE))
    proc = GuardNewsletterProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(),
        timezone_resolver=FakeTimezoneResolver(),
    )
    # Drain the pending message so the window is empty but scheduled.
    await messages.mark_guard_processed(["m1"], processed_at=BASE)
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="Shay",
        as_of=BASE + timedelta(minutes=5),
    )
    assert prepared is None


async def test_first_detected_at_stamped_only_on_positive() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE))
    proc = GuardNewsletterProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(parent_should_know=True),
        timezone_resolver=FakeTimezoneResolver(),
    )
    as_of = BASE + timedelta(minutes=5)
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="Shay",
        as_of=as_of,
    )
    assert prepared is not None
    assert prepared.newsletter_assessment.parent_should_know is True
    assert prepared.newsletter_assessment.first_detected_at == as_of
    assert prepared.newsletter_assessment.last_evidence_at == BASE


async def test_builder_default_keeps_private_label_for_newsletters() -> None:
    # The Security arm's builder (default construction) must keep labeling
    # @newsletter chats "private" — the channel label appears ONLY on the
    # newsletter processor's builder (flag-off byte-identical behavior).
    from echo_v2.services.guard_conversation import SimpleGuardConversationBuilder

    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE))
    built = await SimpleGuardConversationBuilder(messages).build(
        child_user_id="child",
        child_name="Shay",
        connection_id="connection",
        chat_id=CHANNEL,
        timezone_name="Asia/Jerusalem",
        as_of=BASE + timedelta(minutes=5),
    )
    assert built.chat_type == "private"

    channel_builder = SimpleGuardConversationBuilder(
        messages, newsletter_channel_chat_type=True
    )
    built = await channel_builder.build(
        child_user_id="child",
        child_name="",
        connection_id="connection",
        chat_id=CHANNEL,
        timezone_name="Asia/Jerusalem",
        as_of=BASE + timedelta(minutes=5),
    )
    assert built.chat_type == "channel"


async def test_synced_channel_name_used_for_newsletter_assessment() -> None:
    """Newsletter rename regression: WAHA channel messages never carry a
    message-level name, so the synced name (from get_chat_metadata) is
    the display name on the assessment and its incidents."""
    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE))
    proc = GuardNewsletterProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(),
        timezone_resolver=FakeTimezoneResolver(),
    )
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="Shay",
        as_of=BASE + timedelta(minutes=5),
        chat_name="Synced Channel Name",
    )
    assert prepared is not None
    assert prepared.newsletter_conversation.chat_name == "Synced Channel Name"
    assert prepared.newsletter_assessment.chat_name == "Synced Channel Name"


async def test_newsletter_without_synced_name_falls_back_to_chat_id() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE))
    proc = GuardNewsletterProcessor(
        message_repo=messages,
        analyzer=FakeAnalyzer(),
        timezone_resolver=FakeTimezoneResolver(),
    )
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="Shay",
        as_of=BASE + timedelta(minutes=5),
    )
    assert prepared is not None
    assert prepared.newsletter_conversation.chat_name == CHANNEL


async def test_integrity_error_when_pending_missing_from_window() -> None:
    # The shared invariant backstop: a selected pending message missing
    # from the immutable analyzer input aborts the batch (stub builder —
    # the real builder's straggler re-anchoring makes this unreachable
    # through normal geometry, which is exactly why it is a backstop).
    from echo_v2.domain.guard_simple import (
        SimpleConversation,
        SimpleConversationMessage,
    )

    class DroppingBuilder:
        async def build(self, **kwargs):
            return SimpleConversation(
                child_user_id=kwargs["child_user_id"],
                child_name="",
                chat_id=kwargs["chat_id"],
                chat_type="channel",
                connection_id=kwargs["connection_id"],
                timezone="Asia/Jerusalem",
                window_start=BASE,
                window_end=BASE,
                monitored_child_role="child",
                messages=(SimpleConversationMessage("m1", "other", "text"),),
                pending_message_ids=("m1", "ghost"),
            )

    proc = GuardNewsletterProcessor(
        message_repo=InMemoryMessageRepository(),
        analyzer=FakeAnalyzer(),
        timezone_resolver=FakeTimezoneResolver(),
        conversation_builder=DroppingBuilder(),  # type: ignore[arg-type]
    )
    with pytest.raises(GuardProcessingIntegrityError):
        await proc.process_with_context(
            child_user_id="child",
            connection_id="connection",
            chat_id=CHANNEL,
            child_name="Shay",
            as_of=BASE + timedelta(minutes=5),
        )
