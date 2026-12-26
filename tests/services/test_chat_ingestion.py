"""ChatIngestionService tests (in-memory repos, no Docker needed)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from echo_v2.persistence.chat_repositories import (
    InMemoryChatStateRepository,
    InMemoryIngestionRepository,
    InMemoryMessageRepository,
)
from echo_v2.ports.whatsapp import (
    ConnectionRef,
    MessageDirection,
    MessageKind,
    ProviderMessageEvent,
)
from echo_v2.services.chat_ingestion import ChatIngestionService

pytestmark = pytest.mark.asyncio


def _make_event(
    chat_id: str = "972501234567@c.us",
    provider_message_id: str = "msg-1",
    direction: MessageDirection = MessageDirection.INBOUND,
    text: str = "hello",
    timestamp: datetime = datetime(2026, 9, 10, 12, 0, 0, tzinfo=timezone.utc),
    sender_name: str | None = None,
    chat_name: str | None = None,
    is_group: bool | None = None,
) -> ProviderMessageEvent:
    return ProviderMessageEvent(
        event_id=f"incomingMessageReceived:green:conn1:{provider_message_id}",
        connection=ConnectionRef(provider="green", provider_connection_id="conn1"),
        chat_id=chat_id,
        provider_message_id=provider_message_id,
        direction=direction,
        source=None,
        timestamp=timestamp,
        kind=MessageKind.TEXT,
        text=text,
        sender_name=sender_name,
        chat_name=chat_name,
        is_group=is_group,
    )


def _make_service(
    *,
    quiet_period_seconds: float = 300.0,
    private_only: bool = True,
    excluded_chat_ids: frozenset[str] = frozenset(),
) -> ChatIngestionService:
    message_repo = InMemoryMessageRepository()
    chat_state_repo = InMemoryChatStateRepository()
    service = ChatIngestionService(
        InMemoryIngestionRepository(message_repo, chat_state_repo),
        quiet_period_seconds=quiet_period_seconds,
        private_only=private_only,
        excluded_chat_ids=excluded_chat_ids,
    )
    # Expose underlying repos for test assertions.
    service._chat_state_repo = chat_state_repo  # type: ignore[attr-defined]
    service._message_repo = message_repo  # type: ignore[attr-defined]
    return service


# --- New inbound message ---------------------------------------------------


async def test_eager_media_enrichment_runs_for_all_media_types():
    class _Enrichment:
        def __init__(self) -> None:
            self.messages = []

        async def enrich(self, messages):
            self.messages.extend(messages)
            return []

    enrichment = _Enrichment()
    message_repo = InMemoryMessageRepository()
    chat_state_repo = InMemoryChatStateRepository()
    service = ChatIngestionService(
        InMemoryIngestionRepository(message_repo, chat_state_repo),
        media_enrichment_service=enrichment,  # type: ignore[arg-type]
    )
    for kind in (
        MessageKind.AUDIO,
        MessageKind.IMAGE,
        MessageKind.VIDEO,
        MessageKind.DOCUMENT,
    ):
        event = _make_event(provider_message_id=f"{kind.value}-1")
        event = event.__class__(
            **{
                **event.__dict__,
                "kind": kind,
                "media_download_url": "https://media.test/item",
            }
        )
        assert await service.ingest_message(
            event, user_id="user-1", connection_id="connection"
        )
    assert [message.message_type for message in enrichment.messages] == [
        "audio",
        "image",
        "video",
        "document",
    ]


async def test_private_inbound_sender_name_becomes_chat_name():
    service = _make_service()
    event = _make_event(sender_name="Sara Henquin")

    await service.ingest_message(event, user_id="user-1", connection_id="conn-uuid-1")

    message = await service._message_repo.get_latest_inbound(
        user_id="user-1", chat_id="972501234567@c.us"
    )
    chat = await service._chat_state_repo.get("user-1", "972501234567@c.us")
    assert message is not None
    assert message.chat_name == "Sara Henquin"
    assert chat is not None
    assert chat.chat_name == "Sara Henquin"


async def test_group_sender_name_does_not_become_chat_name():
    service = _make_service(private_only=False)
    event = _make_event(chat_id="group@g.us", sender_name="Sara Henquin", is_group=True)

    await service.ingest_message(event, user_id="user-1", connection_id="conn-uuid-1")

    message = await service._message_repo.get_latest_inbound(
        user_id="user-1", chat_id="group@g.us"
    )
    assert message is not None
    assert message.chat_name is None


async def test_inbound_new_message_saves_and_schedules():
    service = _make_service()
    event = _make_event()

    inserted = await service.ingest_message(
        event, user_id="user-1", connection_id="conn-uuid-1"
    )
    assert inserted is True

    chat = await service._chat_state_repo.get("user-1", "972501234567@c.us")
    assert chat is not None
    assert chat.activity_version == 1
    assert chat.last_direction == MessageDirection.INBOUND
    assert chat.next_analysis_at is not None


async def test_inbound_next_analysis_at_uses_message_timestamp():
    service = _make_service(quiet_period_seconds=600)
    message_time = datetime(2026, 9, 10, 12, 0, 0, tzinfo=timezone.utc)
    event = _make_event(timestamp=message_time)

    await service.ingest_message(event, user_id="user-1", connection_id="conn-uuid-1")

    chat = await service._chat_state_repo.get("user-1", "972501234567@c.us")
    assert chat is not None
    assert chat.last_message_at == message_time
    assert chat.next_analysis_at == message_time + timedelta(seconds=600)


# --- Duplicate message -----------------------------------------------------


async def test_duplicate_message_is_noop():
    service = _make_service()
    event = _make_event()

    first = await service.ingest_message(
        event, user_id="user-1", connection_id="conn-uuid-1"
    )
    second = await service.ingest_message(
        event, user_id="user-1", connection_id="conn-uuid-1"
    )
    assert first is True
    assert second is False

    chat = await service._chat_state_repo.get("user-1", "972501234567@c.us")
    assert chat is not None
    assert chat.activity_version == 1  # not incremented on duplicate


# --- Outbound message ------------------------------------------------------


async def test_outbound_message_schedules_analysis():
    """Outbound messages also schedule analysis — direction alone does not
    determine resolution. The LLM decides whether the waiting state persists.
    """
    service = _make_service()
    inbound = _make_event(direction=MessageDirection.INBOUND)
    outbound = _make_event(
        direction=MessageDirection.OUTBOUND,
        provider_message_id="msg-2",
    )

    await service.ingest_message(inbound, user_id="user-1", connection_id="conn-uuid-1")
    await service.ingest_message(
        outbound, user_id="user-1", connection_id="conn-uuid-1"
    )

    chat = await service._chat_state_repo.get("user-1", "972501234567@c.us")
    assert chat is not None
    assert chat.activity_version == 2
    assert chat.last_direction == MessageDirection.OUTBOUND
    assert chat.next_analysis_at is not None  # outbound also schedules


async def test_older_new_message_is_persisted_without_moving_chat_head():
    service = _make_service(quiet_period_seconds=300)
    newest_time = datetime(2026, 9, 10, 12, 10, tzinfo=timezone.utc)
    older_time = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)

    await service.ingest_message(
        _make_event(provider_message_id="newest", timestamp=newest_time),
        user_id="user-1",
        connection_id="conn-uuid-1",
    )
    first = await service._chat_state_repo.get("user-1", "972501234567@c.us")
    assert first is not None

    assert (
        await service.ingest_message(
            _make_event(provider_message_id="late", timestamp=older_time),
            user_id="user-1",
            connection_id="conn-uuid-1",
        )
        is True
    )

    chat = await service._chat_state_repo.get("user-1", "972501234567@c.us")
    assert chat is not None
    assert chat.activity_version == first.activity_version
    assert chat.last_message_at == newest_time
    assert chat.next_analysis_at == newest_time + timedelta(minutes=5)
    stored = await service._message_repo.list_recent_for_chat(
        user_id="user-1", chat_id="972501234567@c.us"
    )
    assert {message.provider_message_id for message in stored} == {"newest", "late"}


async def test_newer_message_moves_chat_head_from_older_message():
    service = _make_service(quiet_period_seconds=300)
    older_time = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    newer_time = datetime(2026, 9, 10, 12, 10, tzinfo=timezone.utc)

    await service.ingest_message(
        _make_event(provider_message_id="older", timestamp=older_time),
        user_id="user-1",
        connection_id="conn-uuid-1",
    )
    await service.ingest_message(
        _make_event(provider_message_id="newer", timestamp=newer_time),
        user_id="user-1",
        connection_id="conn-uuid-1",
    )

    chat = await service._chat_state_repo.get("user-1", "972501234567@c.us")
    assert chat is not None
    assert chat.activity_version == 2
    assert chat.last_message_at == newer_time
    assert chat.next_analysis_at == newer_time + timedelta(minutes=5)


# --- Private-only filtering ------------------------------------------------


async def test_group_chat_skipped_when_private_only_true():
    service = _make_service(private_only=True)
    event = _make_event(chat_id="group-123@g.us")

    inserted = await service.ingest_message(
        event, user_id="user-1", connection_id="conn-uuid-1"
    )
    assert inserted is False

    chat = await service._chat_state_repo.get("user-1", "group-123@g.us")
    assert chat is None


async def test_group_chat_processed_when_private_only_false():
    service = _make_service(private_only=False)
    event = _make_event(chat_id="group-123@g.us")

    inserted = await service.ingest_message(
        event, user_id="user-1", connection_id="conn-uuid-1"
    )
    assert inserted is True

    chat = await service._chat_state_repo.get("user-1", "group-123@g.us")
    assert chat is not None
    assert chat.activity_version == 1


async def test_private_chat_processed_when_private_only_true():
    service = _make_service(private_only=True)
    event = _make_event(chat_id="972501234567@c.us")

    inserted = await service.ingest_message(
        event, user_id="user-1", connection_id="conn-uuid-1"
    )
    assert inserted is True


# --- Second inbound moves next_analysis_at forward --------------------------


async def test_second_inbound_moves_next_analysis_at_forward():
    """A second inbound message increments the version and pushes
    next_analysis_at forward."""
    service = _make_service(quiet_period_seconds=300)
    event1 = _make_event(
        provider_message_id="msg-1",
        timestamp=datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc),
    )
    event2 = _make_event(
        provider_message_id="msg-2",
        timestamp=datetime(2026, 9, 10, 12, 1, tzinfo=timezone.utc),
    )

    await service.ingest_message(event1, user_id="user-1", connection_id="conn-uuid-1")
    chat1 = await service._chat_state_repo.get("user-1", "972501234567@c.us")
    assert chat1 is not None
    first_next = chat1.next_analysis_at

    import asyncio

    await asyncio.sleep(0.01)

    await service.ingest_message(event2, user_id="user-1", connection_id="conn-uuid-1")
    chat2 = await service._chat_state_repo.get("user-1", "972501234567@c.us")
    assert chat2 is not None
    assert chat2.activity_version == 2
    assert chat2.next_analysis_at > first_next


# --- Duplicate does not change next_analysis_at -----------------------------


async def test_duplicate_does_not_change_next_analysis_at():
    """A duplicate message does not move next_analysis_at."""
    service = _make_service(quiet_period_seconds=300)
    event = _make_event(provider_message_id="msg-1")

    await service.ingest_message(event, user_id="user-1", connection_id="conn-uuid-1")
    chat1 = await service._chat_state_repo.get("user-1", "972501234567@c.us")
    assert chat1 is not None
    first_next = chat1.next_analysis_at

    # Send the same event again (duplicate).
    result = await service.ingest_message(
        event, user_id="user-1", connection_id="conn-uuid-1"
    )
    assert result is False

    chat2 = await service._chat_state_repo.get("user-1", "972501234567@c.us")
    assert chat2 is not None
    assert chat2.activity_version == 1  # unchanged
    assert chat2.next_analysis_at == first_next  # unchanged


# --- Transaction rollback (in-memory) ---------------------------------------


async def test_transaction_rollback_on_failure():
    """If the chat state update fails after the message is saved,
    the entire transaction should be a no-op (message not persisted either)."""

    class _FailingIngestionRepo:
        async def ingest_if_new(self, **kwargs):
            raise RuntimeError("ingestion failure")

    service = ChatIngestionService(
        _FailingIngestionRepo(),
        quiet_period_seconds=300,
        private_only=True,
    )
    event = _make_event()

    with pytest.raises(RuntimeError, match="ingestion failure"):
        await service.ingest_message(
            event, user_id="user-1", connection_id="conn-uuid-1"
        )


# --- excluded service chats (e.g. Echo bot's own chat) ----------------------


async def test_excluded_chat_id_is_not_ingested():
    """The Echo bot's own chat is excluded from ingestion entirely."""
    echo_chat_id = "972559937256@c.us"
    service = _make_service(excluded_chat_ids=frozenset({echo_chat_id}))
    event = _make_event(chat_id=echo_chat_id, text="שלח איש קשר כדי להתחיל")

    inserted = await service.ingest_message(
        event, user_id="user-1", connection_id="conn-uuid-1"
    )
    assert inserted is False

    chat = await service._chat_state_repo.get("user-1", echo_chat_id)
    assert chat is None
    messages = await service._message_repo.list_recent_for_chat(
        user_id="user-1", chat_id=echo_chat_id
    )
    assert messages == []


async def test_non_excluded_chat_id_is_ingested_normally():
    """Non-excluded chats are still ingested when excluded_chat_ids is set."""
    echo_chat_id = "972559937256@c.us"
    other_chat_id = "972501234567@c.us"
    service = _make_service(excluded_chat_ids=frozenset({echo_chat_id}))
    event = _make_event(chat_id=other_chat_id, text="hello")

    inserted = await service.ingest_message(
        event, user_id="user-1", connection_id="conn-uuid-1"
    )
    assert inserted is True

    chat = await service._chat_state_repo.get("user-1", other_chat_id)
    assert chat is not None
    assert chat.activity_version == 1


async def test_excluded_chat_skip_takes_precedence_over_private_only():
    """The excluded check runs before the private_only check."""
    echo_chat_id = "972559937256@c.us"
    service = _make_service(
        private_only=True,
        excluded_chat_ids=frozenset({echo_chat_id}),
    )
    event = _make_event(chat_id=echo_chat_id, text="reminder")

    inserted = await service.ingest_message(
        event, user_id="user-1", connection_id="conn-uuid-1"
    )
    assert inserted is False


# --- AI-assistant (@bot) chats route as private conversations -------------


async def test_bot_chat_routes_as_private_conversation():
    """An @bot chat (WhatsApp's AI-assistant namespace) is monitored
    like any private 1:1 chat: never filtered as a group (the suffix
    fallback only treats ``@g.us`` as a group), the quiet-period
    scheduling applies and the bot's push name becomes the chat
    display name."""
    service = _make_service()
    event = _make_event(
        chat_id="867051314767696@bot",
        sender_name="Meta AI",
        text="תשובת הבוט",
    )

    assert await service.ingest_message(
        event, user_id="user-1", connection_id="conn-uuid-1"
    )

    states = service._chat_state_repo._chats  # type: ignore[attr-defined]
    state = states[("user-1", "867051314767696@bot")]
    assert state.chat_name == "Meta AI"
    assert state.next_analysis_at is not None
    messages = service._message_repo._messages  # type: ignore[attr-defined]
    assert len(messages) == 1
    stored = next(iter(messages.values()))
    assert stored.chat_id == "867051314767696@bot"
    assert stored.text == "תשובת הבוט"


async def test_bot_chat_outbound_message_ingests_with_scheduling():
    """The monitored child's outgoing messages to the bot are ingested
    with the same private-chat scheduling (direction alone does not
    gate monitoring)."""
    service = _make_service()
    event = _make_event(
        chat_id="867051314767696@bot",
        provider_message_id="bot-out-1",
        direction=MessageDirection.OUTBOUND,
        text="ספר לי בדיחה",
    )

    assert await service.ingest_message(
        event, user_id="user-1", connection_id="conn-uuid-1"
    )
    states = service._chat_state_repo._chats  # type: ignore[attr-defined]
    state = states[("user-1", "867051314767696@bot")]
    assert state.last_direction == MessageDirection.OUTBOUND
    assert state.next_analysis_at is not None


async def test_bot_chat_arms_guard_analysis_as_private_chat():
    """Guard scheduling: an @bot chat arms on the standard private-chat
    quiet period (never the newsletter interval, never a group), and
    the persisted guard state is not a group."""
    from echo_v2.persistence.guard_repositories import (
        InMemoryGuardChatStateRepository,
        InMemoryGuardianChildLinkRepository,
    )

    messages = InMemoryMessageRepository()
    wfm_state = InMemoryChatStateRepository()
    guard_state = InMemoryGuardChatStateRepository()
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian",
        child_user_id="user-1",
        now=datetime(2026, 9, 10, 12, 0, 0, tzinfo=timezone.utc),
    )
    service = ChatIngestionService(
        InMemoryIngestionRepository(messages, wfm_state, guard_state),
        child_link_repo=links,
        guard_chat_state_repo=guard_state,
        guard_simple_enabled=True,
        guard_simple_quiet_period_seconds=300.0,
        newsletter_routing_enabled=True,
        newsletter_quiet_period_seconds=3600.0,
    )
    event = _make_event(
        chat_id="867051314767696@bot",
        provider_message_id="bot-guard-1",
        sender_name="Meta AI",
        text="תשובת הבוט",
    )

    assert await service.ingest_message(
        event, user_id="user-1", connection_id="conn-uuid-1"
    )
    state = await guard_state.get("user-1", "867051314767696@bot")
    assert state is not None
    assert state.is_group is False
    assert state.next_analysis_at == event.timestamp + timedelta(seconds=300)
    assert state.chat_name == "Meta AI"


# --- Bot MESSAGE_EDIT application -------------------------------------------


def _bot_event(
    message_id: str,
    *,
    text: str | None,
    target: str | None = None,
    at: datetime = datetime(2026, 9, 10, 12, 0, 0, tzinfo=timezone.utc),
) -> ProviderMessageEvent:
    event = _make_event(
        chat_id="867051314767696@bot",
        provider_message_id=message_id,
        sender_name="Meta AI",
        text=text,
        timestamp=at,
    )
    object.__setattr__(event, "edit_target_id", target)
    object.__setattr__(event, "edit_timestamp", at)
    return event


async def test_apply_message_edit_updates_target_text_and_rearms_analysis():
    """A winning bot edit replaces the target message's text in place —
    no new row — and re-arms the analysis queue (activity_version
    bumped, the quiet period scheduled from the edit's timestamp)."""
    service = _make_service()
    await service.ingest_message(
        _bot_event("3AF0", text="partial str"),
        user_id="user-1",
        connection_id="conn-uuid-1",
    )
    messages = service._message_repo._messages  # type: ignore[attr-defined]
    assert len(messages) == 1
    states = service._chat_state_repo._chats  # type: ignore[attr-defined]
    version_before = states[("user-1", "867051314767696@bot")].activity_version

    edit_at = datetime(2026, 9, 10, 12, 0, 5, tzinfo=timezone.utc)
    assert (
        await service.apply_message_edit(
            _bot_event(
                "EDIT-1",
                text="partial streamed answer, now complete",
                target="3AF0",
                at=edit_at,
            ),
            user_id="user-1",
            connection_id="conn-uuid-1",
        )
        == "applied"
    )

    assert len(messages) == 1  # no new conversational message
    stored = next(iter(messages.values()))
    assert stored.text == "partial streamed answer, now complete"
    state = states[("user-1", "867051314767696@bot")]
    assert state.activity_version == version_before + 1, "reanalysis scheduled"
    assert state.next_analysis_at == edit_at + timedelta(seconds=300)


async def test_apply_message_edit_older_edit_is_stale_never_regresses():
    """Ordering: an edit only wins when it is the same-or-newer edit of
    the target — an out-of-order or duplicate older edit returns
    ``stale`` and never overwrites a newer edit's final text."""
    service = _make_service()
    await service.ingest_message(
        _bot_event("3AF0", text="original"),
        user_id="user-1",
        connection_id="conn-uuid-1",
    )
    newer = datetime(2026, 9, 10, 12, 0, 10, tzinfo=timezone.utc)
    assert (
        await service.apply_message_edit(
            _bot_event("EDIT-2", text="final text", target="3AF0", at=newer),
            user_id="user-1",
            connection_id="conn-uuid-1",
        )
        == "applied"
    )
    older = datetime(2026, 9, 10, 12, 0, 5, tzinfo=timezone.utc)
    assert (
        await service.apply_message_edit(
            _bot_event("EDIT-1", text="stale intermediate", target="3AF0", at=older),
            user_id="user-1",
            connection_id="conn-uuid-1",
        )
        == "stale"
    )
    messages = service._message_repo._messages  # type: ignore[attr-defined]
    assert next(iter(messages.values())).text == "final text"


async def test_apply_message_edit_missing_target_returns_missing():
    """A missing target is reported, never silently dropped — the caller
    retries durably."""
    service = _make_service()
    assert (
        await service.apply_message_edit(
            _bot_event("EDIT-1", text="edited", target="UNKNOWN"),
            user_id="user-1",
            connection_id="conn-uuid-1",
        )
        == "missing"
    )


async def test_apply_message_edit_verified_empty_text_clears_the_target():
    """A VERIFIED empty-content edit (the parser emits ``""`` only for an
    explicit empty replacement value — an intentional removal such as a
    removed caption) is APPLIED as the new empty text and re-arms the
    analysis queue, never classified stale/contentless."""
    service = _make_service()
    await service.ingest_message(
        _bot_event("3AF0", text="captioned media text"),
        user_id="user-1",
        connection_id="conn-uuid-1",
    )
    messages = service._message_repo._messages  # type: ignore[attr-defined]
    states = service._chat_state_repo._chats  # type: ignore[attr-defined]
    version_before = states[("user-1", "867051314767696@bot")].activity_version

    edit_at = datetime(2026, 9, 10, 12, 0, 5, tzinfo=timezone.utc)
    assert (
        await service.apply_message_edit(
            _bot_event("EDIT-1", text="", target="3AF0", at=edit_at),
            user_id="user-1",
            connection_id="conn-uuid-1",
        )
        == "applied"
    )

    stored = next(iter(messages.values()))
    assert stored.text == ""
    state = states[("user-1", "867051314767696@bot")]
    assert state.activity_version == version_before + 1, "reanalysis scheduled"
    assert state.next_analysis_at == edit_at + timedelta(seconds=300)


async def test_apply_message_edit_without_text_is_a_contract_violation():
    """A ``None`` text with a resolved target is a parser-contract
    violation (the parser classifies non-extractable edits before
    application): it raises loudly — retried and visibly failed —
    instead of silently classifying potentially meaningful content as
    a stale no-op (the pre-fix behavior)."""
    service = _make_service()
    await service.ingest_message(
        _bot_event("3AF0", text="original"),
        user_id="user-1",
        connection_id="conn-uuid-1",
    )
    with pytest.raises(ValueError, match="no extractable text"):
        await service.apply_message_edit(
            _bot_event("EDIT-1", text=None, target="3AF0"),
            user_id="user-1",
            connection_id="conn-uuid-1",
        )
    messages = service._message_repo._messages  # type: ignore[attr-defined]
    assert next(iter(messages.values())).text == "original"


async def test_apply_message_edit_repends_guard_analysis():
    """A winning edit clears the target's guard-processed marker (the
    edited message re-enters the pending analysis batch) and bumps the
    GUARD queue — already-analyzed content is re-analyzed after an
    edit, never just stored."""
    from echo_v2.persistence.guard_repositories import (
        InMemoryGuardChatStateRepository,
        InMemoryGuardianChildLinkRepository,
    )

    messages = InMemoryMessageRepository()
    wfm_state = InMemoryChatStateRepository()
    guard_state = InMemoryGuardChatStateRepository()
    links = InMemoryGuardianChildLinkRepository()
    await links.upsert_active(
        guardian_user_id="guardian",
        child_user_id="user-1",
        now=datetime(2026, 9, 10, 12, 0, 0, tzinfo=timezone.utc),
    )
    service = ChatIngestionService(
        InMemoryIngestionRepository(messages, wfm_state, guard_state),
        child_link_repo=links,
        guard_chat_state_repo=guard_state,
        guard_simple_enabled=True,
        guard_simple_quiet_period_seconds=300.0,
    )
    await service.ingest_message(
        _bot_event("3AF0", text="original"),
        user_id="user-1",
        connection_id="conn-uuid-1",
    )
    target_id = next(iter(messages._messages.values())).id
    await messages.mark_guard_processed(
        [target_id], processed_at=datetime(2026, 9, 10, 12, 0, 1, tzinfo=timezone.utc)
    )
    assert (
        await messages.count_pending_for_guard(
            user_id="user-1", chat_id="867051314767696@bot"
        )
        == 0
    )
    state_before = await guard_state.get("user-1", "867051314767696@bot")

    edit_at = datetime(2026, 9, 10, 12, 0, 5, tzinfo=timezone.utc)
    assert (
        await service.apply_message_edit(
            _bot_event(
                "EDIT-1", text="edited distressing content", target="3AF0", at=edit_at
            ),
            user_id="user-1",
            connection_id="conn-uuid-1",
        )
        == "applied"
    )
    assert (
        await messages.count_pending_for_guard(
            user_id="user-1", chat_id="867051314767696@bot"
        )
        == 1
    ), "the edited message re-enters the pending batch"
    state_after = await guard_state.get("user-1", "867051314767696@bot")
    assert state_after is not None
    assert state_before is not None
    assert state_after.activity_version == state_before.activity_version + 1
    # The already-armed (earlier) deadline wins over a new one — the
    # same COALESCE semantics as message ingestion; the re-pended
    # message is included in that analysis.
    assert state_after.next_analysis_at is not None
    assert state_after.next_analysis_at <= edit_at + timedelta(seconds=300)
    assert state_after.pending_since is not None


async def test_apply_message_edit_identical_redelivery_is_idempotent():
    """Idempotency: an identical edit redelivered (same timestamp) is a
    stale no-op — the text stays correct and NO reanalysis is
    scheduled (the analysis queue is not bumped)."""
    service = _make_service()
    await service.ingest_message(
        _bot_event("3AF0", text="original"),
        user_id="user-1",
        connection_id="conn-uuid-1",
    )
    at = datetime(2026, 9, 10, 12, 0, 5, tzinfo=timezone.utc)
    assert (
        await service.apply_message_edit(
            _bot_event("EDIT-1", text="final text", target="3AF0", at=at),
            user_id="user-1",
            connection_id="conn-uuid-1",
        )
        == "applied"
    )
    states = service._chat_state_repo._chats  # type: ignore[attr-defined]
    version_after_apply = states[("user-1", "867051314767696@bot")].activity_version

    assert (
        await service.apply_message_edit(
            _bot_event("EDIT-1", text="final text", target="3AF0", at=at),
            user_id="user-1",
            connection_id="conn-uuid-1",
        )
        == "stale"
    )
    assert (
        states[("user-1", "867051314767696@bot")].activity_version
        == version_after_apply
    ), "an identical redelivery never triggers reanalysis"
    messages = service._message_repo._messages  # type: ignore[attr-defined]
    assert next(iter(messages.values())).text == "final text"


async def test_apply_message_edit_equal_timestamps_are_deterministic():
    """Equal edit timestamps resolve deterministically: the first
    processed edit wins; a different edit with the SAME timestamp is a
    stale no-op (never flip-flops on redelivery order)."""
    service = _make_service()
    await service.ingest_message(
        _bot_event("3AF0", text="original"),
        user_id="user-1",
        connection_id="conn-uuid-1",
    )
    at = datetime(2026, 9, 10, 12, 0, 5, tzinfo=timezone.utc)
    assert (
        await service.apply_message_edit(
            _bot_event("EDIT-1", text="first edit", target="3AF0", at=at),
            user_id="user-1",
            connection_id="conn-uuid-1",
        )
        == "applied"
    )
    assert (
        await service.apply_message_edit(
            _bot_event("EDIT-2", text="same-ms different edit", target="3AF0", at=at),
            user_id="user-1",
            connection_id="conn-uuid-1",
        )
        == "stale"
    )
    messages = service._message_repo._messages  # type: ignore[attr-defined]
    assert next(iter(messages.values())).text == "first edit"


async def test_apply_message_edit_cannot_cross_chats():
    """Chat scoping: an edit arriving in one chat never modifies a
    message of another chat (same connection, colliding message id) —
    the cross-chat edit is reported missing and retried, the other
    chat's message and queue untouched."""
    service = _make_service()
    other_chat_event = _make_event(
        chat_id="972508765432@s.whatsapp.net",
        provider_message_id="3AF0",
        sender_name="דנה",
        text="message in another chat",
    )
    await service.ingest_message(
        other_chat_event, user_id="user-1", connection_id="conn-uuid-1"
    )
    # The edit claims the bot chat but the target lives in another chat.
    edit = _make_event(
        chat_id="867051314767696@bot",
        provider_message_id="EDIT-1",
        sender_name="Meta AI",
        text="cross-chat attempt",
        timestamp=datetime(2026, 9, 10, 12, 0, 5, tzinfo=timezone.utc),
    )
    object.__setattr__(edit, "edit_target_id", "3AF0")
    object.__setattr__(
        edit, "edit_timestamp", datetime(2026, 9, 10, 12, 0, 5, tzinfo=timezone.utc)
    )

    assert (
        await service.apply_message_edit(
            edit, user_id="user-1", connection_id="conn-uuid-1"
        )
        == "missing"
    )
    messages = service._message_repo._messages  # type: ignore[attr-defined]
    assert next(iter(messages.values())).text == "message in another chat"
    assert next(iter(messages.values())).edited_at is None


async def test_apply_message_edit_preserves_identity_and_timestamp():
    """A winning edit replaces ONLY the text (and edit bookkeeping):
    the message's identity, direction, sender attribution, original
    timestamp and type are preserved."""
    service = _make_service()
    await service.ingest_message(
        _bot_event("3AF0", text="original"),
        user_id="user-1",
        connection_id="conn-uuid-1",
    )
    messages = service._message_repo._messages  # type: ignore[attr-defined]
    before = next(iter(messages.values()))

    at = datetime(2026, 9, 10, 12, 0, 5, tzinfo=timezone.utc)
    assert (
        await service.apply_message_edit(
            _bot_event("EDIT-1", text="edited", target="3AF0", at=at),
            user_id="user-1",
            connection_id="conn-uuid-1",
        )
        == "applied"
    )
    after = next(iter(messages.values()))
    assert after.id == before.id
    assert after.timestamp == before.timestamp
    assert after.direction == before.direction
    assert after.sender_id == before.sender_id
    assert after.sender_name == before.sender_name
    assert after.message_type == before.message_type
    assert after.text == "edited"
    assert after.edited_at == at
