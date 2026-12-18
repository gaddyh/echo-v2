"""Newsletter scheduling tests for ChatIngestionService (60-minute arming)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.persistence.chat_repositories import (
    InMemoryChatStateRepository,
    InMemoryIngestionRepository,
    InMemoryMessageRepository,
)
from echo_v2.persistence.guard_repositories import (
    InMemoryGuardChatStateRepository,
    InMemoryGuardianChildLinkRepository,
)
from echo_v2.ports.whatsapp import (
    ConnectionRef,
    MessageDirection,
    MessageKind,
    ProviderMessageEvent,
)
from echo_v2.services.chat_ingestion import ChatIngestionService

pytestmark = pytest.mark.asyncio
BASE = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)


def _event(
    chat_id: str,
    provider_message_id: str,
    at: datetime,
    *,
    sender_name: str | None = None,
) -> ProviderMessageEvent:
    return ProviderMessageEvent(
        event_id=f"incomingMessageReceived:green:conn1:{provider_message_id}",
        connection=ConnectionRef(provider="green", provider_connection_id="conn1"),
        chat_id=chat_id,
        provider_message_id=provider_message_id,
        direction=MessageDirection.INBOUND,
        source=None,
        timestamp=at,
        kind=MessageKind.TEXT,
        text="post",
        is_group=False,
        sender_name=sender_name,
    )


def _service(
    *,
    newsletter_routing_enabled: bool,
    newsletter_quiet_period_seconds: float = 3600.0,
    guard_simple_quiet_period_seconds: float = 300.0,
) -> InMemoryGuardChatStateRepository:
    messages = InMemoryMessageRepository()
    wfm_state = InMemoryChatStateRepository()
    guard_state = InMemoryGuardChatStateRepository()
    links = InMemoryGuardianChildLinkRepository()
    return_global = guard_state

    async def _build() -> ChatIngestionService:
        await links.upsert_active(
            guardian_user_id="guardian", child_user_id="child", now=BASE
        )
        return ChatIngestionService(
            InMemoryIngestionRepository(messages, wfm_state, guard_state),
            child_link_repo=links,
            guard_chat_state_repo=guard_state,
            guard_simple_enabled=True,
            guard_simple_quiet_period_seconds=guard_simple_quiet_period_seconds,
            newsletter_routing_enabled=newsletter_routing_enabled,
            newsletter_quiet_period_seconds=newsletter_quiet_period_seconds,
        )

    # Stash the coroutine for the test to run (keeps the helper sync).
    _service._build = _build  # type: ignore[attr-defined]
    return return_global


async def _make_service(
    *,
    newsletter_routing_enabled: bool,
    newsletter_quiet_period_seconds: float = 3600.0,
    guard_simple_quiet_period_seconds: float = 300.0,
) -> tuple[ChatIngestionService, InMemoryGuardChatStateRepository]:
    guard_state = _service(
        newsletter_routing_enabled=newsletter_routing_enabled,
        newsletter_quiet_period_seconds=newsletter_quiet_period_seconds,
        guard_simple_quiet_period_seconds=guard_simple_quiet_period_seconds,
    )
    service = await _service._build()  # type: ignore[attr-defined]
    return service, guard_state


async def test_newsletter_arms_on_60_minute_interval_when_enabled() -> None:
    service, guard_state = await _make_service(
        newsletter_routing_enabled=True, newsletter_quiet_period_seconds=3600.0
    )
    assert await service.ingest_message(
        _event("channel@newsletter", "n1", BASE), user_id="child", connection_id="c"
    )
    state = await guard_state.get("child", "channel@newsletter")
    assert state is not None
    assert state.next_analysis_at == BASE + timedelta(seconds=3600)


async def test_flag_off_arms_newsletters_on_the_default_quiet_period() -> None:
    service, guard_state = await _make_service(
        newsletter_routing_enabled=False, guard_simple_quiet_period_seconds=300.0
    )
    assert await service.ingest_message(
        _event("channel@newsletter", "n1", BASE), user_id="child", connection_id="c"
    )
    state = await guard_state.get("child", "channel@newsletter")
    assert state is not None
    assert state.next_analysis_at == BASE + timedelta(seconds=300)


async def test_non_newsletter_chats_keep_the_default_interval_when_enabled() -> None:
    service, guard_state = await _make_service(
        newsletter_routing_enabled=True, guard_simple_quiet_period_seconds=300.0
    )
    assert await service.ingest_message(
        _event("dm@lid", "d1", BASE), user_id="child", connection_id="c"
    )
    state = await guard_state.get("child", "dm@lid")
    assert state is not None
    assert state.next_analysis_at == BASE + timedelta(seconds=300)


async def test_earliest_deadline_wins_for_later_newsletter_messages() -> None:
    """A later message never pushes an armed deadline out (max-delay bound)."""
    service, guard_state = await _make_service(
        newsletter_routing_enabled=True, newsletter_quiet_period_seconds=3600.0
    )
    assert await service.ingest_message(
        _event("channel@newsletter", "n1", BASE), user_id="child", connection_id="c"
    )
    # A second message arrives 20 minutes later — the armed deadline
    # (BASE + 60m) must not move to BASE + 20m + 60m.
    assert await service.ingest_message(
        _event("channel@newsletter", "n2", BASE + timedelta(minutes=20)),
        user_id="child",
        connection_id="c",
    )
    state = await guard_state.get("child", "channel@newsletter")
    assert state is not None
    assert state.next_analysis_at == BASE + timedelta(seconds=3600)


async def test_newsletter_push_name_never_becomes_the_chat_name() -> None:
    """WAHA channel messages may carry a push name (whatsmeow sets it on
    newsletter envelopes); it labels the message sender, NOT the channel.
    The authoritative channel name comes from the chat-metadata sync, so
    ingestion must never let a push name occupy ``chat_name`` — the
    non-null upsert would overwrite the synchronized name."""
    service, guard_state = await _make_service(newsletter_routing_enabled=True)
    assert await service.ingest_message(
        _event("channel@newsletter", "n1", BASE, sender_name="Random Push Name"),
        user_id="child",
        connection_id="c",
    )
    state = await guard_state.get("child", "channel@newsletter")
    assert state is not None
    assert state.chat_name is None


async def test_newsletter_push_name_cannot_overwrite_synced_channel_name() -> None:
    """Regression: a synchronized channel name (get_chat_metadata result)
    is authoritative — a subsequent newsletter message carrying a push
    name must not replace it on the chat-state upsert."""
    service, guard_state = await _make_service(newsletter_routing_enabled=True)
    assert await service.ingest_message(
        _event("channel@newsletter", "n1", BASE),
        user_id="child",
        connection_id="c",
    )
    # the chat-metadata sync resolves the name
    assert (
        await guard_state.set_chat_names(
            "child", {"channel@newsletter": "Synced Channel Name"}
        )
        == 1
    )
    # a later channel message carries an unrelated push name
    assert await service.ingest_message(
        _event(
            "channel@newsletter",
            "n2",
            BASE + timedelta(minutes=10),
            sender_name="Not The Channel Name",
        ),
        user_id="child",
        connection_id="c",
    )
    state = await guard_state.get("child", "channel@newsletter")
    assert state is not None
    assert state.chat_name == "Synced Channel Name"
