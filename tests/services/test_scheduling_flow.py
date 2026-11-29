"""Tests for the SchedulingFlowService state machine."""

from __future__ import annotations

import pytest

from echo_v2.domain.scheduling import ScheduledActionType
from echo_v2.persistence.contacts import InMemoryContactRepository
from echo_v2.persistence.conversation_state import InMemoryConversationStateRepository
from echo_v2.persistence.scheduled_actions import InMemoryScheduledActionRepository
from echo_v2.persistence.user_resolver import InMemoryUserResolver
from echo_v2.ports.bot import BotContact, BotEvent, BotEventType
from echo_v2.runtime.idempotency import InMemoryIdempotencyStore
from echo_v2.services.scheduling import SchedulingService
from echo_v2.services.scheduling_flow import SchedulingFlowService
from echo_v2.services.time_parser import CombinedTimeParser

# --- fakes -----------------------------------------------------------------


class FakeBot:
    """Records sent messages."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_text(self, user_phone: str, text: str) -> None:
        self.sent.append((user_phone, text))


class FakeMessaging:
    """Not called in these tests, but needed for SchedulingService."""

    async def send_message(self, connection, chat_id, message) -> str:
        return "MSG_FAKE"


class FakeConnectionRepo:
    async def get_by_user(self, user_id: str):
        return None


def _make_flow_service(
    *,
    user_phone: str = "972500000001",
    user_id: str = "user-1",
    timezone: str = "Asia/Jerusalem",
    with_contacts: bool = False,
) -> tuple[SchedulingFlowService, FakeBot, InMemoryScheduledActionRepository]:
    bot = FakeBot()
    state_repo = InMemoryConversationStateRepository()
    action_repo = InMemoryScheduledActionRepository()
    scheduling_service = SchedulingService(
        action_repo=action_repo,
        connection_repo=FakeConnectionRepo(),
        messaging=FakeMessaging(),
        idempotency_store=InMemoryIdempotencyStore(),
    )
    user_resolver = InMemoryUserResolver()
    user_resolver.add_user(user_phone, user_id, timezone)
    time_parser = CombinedTimeParser(llm_parser=None)

    contact_repo = InMemoryContactRepository() if with_contacts else None
    flow = SchedulingFlowService(
        bot=bot,
        state_repo=state_repo,
        scheduling_service=scheduling_service,
        time_parser=time_parser,
        user_resolver=user_resolver,
        contact_repo=contact_repo,
    )
    return flow, bot, action_repo


def _contact_event(
    phone: str = "972526610653",
    name: str = "Dana",
    user_phone: str = "972500000001",
    event_id: str = "wamid.C1",
) -> BotEvent:
    return BotEvent(
        event_id=event_id,
        user_phone=user_phone,
        type=BotEventType.CONTACT,
        contact=BotContact(phone=phone, name=name),
    )


def _text_event(
    text: str,
    event_id: str = "wamid.T1",
    user_phone: str = "972500000001",
) -> BotEvent:
    return BotEvent(
        event_id=event_id,
        user_phone=user_phone,
        type=BotEventType.TEXT,
        text=text,
    )


# --- step 1: contact -------------------------------------------------------


async def test_contact_starts_flow():
    flow, bot, _ = _make_flow_service()
    await flow.handle(_contact_event(name="Dana"))

    assert len(bot.sent) == 1
    phone, msg = bot.sent[0]
    assert phone == "972500000001"
    assert "Dana" in msg
    # State should be AWAITING_MESSAGE.
    ctx = await flow._state_repo.get("user-1")
    assert ctx.state.name == "AWAITING_MESSAGE"
    assert ctx.recipient_phone == "972526610653@c.us"


async def test_contact_replaces_existing_recipient():
    """Sending a new vCard in AWAITING_MESSAGE replaces the old recipient."""
    flow, _bot, _ = _make_flow_service()
    await flow.handle(_contact_event(name="Dana", phone="972526610653"))
    await flow.handle(_contact_event(name="Bob", phone="972555555555"))

    ctx = await flow._state_repo.get("user-1")
    assert ctx.recipient_name == "Bob"
    assert ctx.recipient_phone == "972555555555@c.us"


# --- step 2: message text --------------------------------------------------


async def test_text_in_idle_asks_for_contact():
    flow, bot, _ = _make_flow_service()
    await flow.handle(_text_event("hello"))

    assert len(bot.sent) == 1
    assert "איש קשר" in bot.sent[0][1] or "contact" in bot.sent[0][1].lower()


async def test_message_text_transitions_to_awaiting_time():
    flow, bot, _ = _make_flow_service()
    await flow.handle(_contact_event(name="Dana"))
    bot.sent.clear()

    await flow.handle(_text_event("hey, can you call me?"))

    ctx = await flow._state_repo.get("user-1")
    assert ctx.state.name == "AWAITING_TIME"
    assert ctx.message == "hey, can you call me?"
    assert "מתי" in bot.sent[0][1] or "when" in bot.sent[0][1].lower()


# --- step 3: time ----------------------------------------------------------


async def test_time_creates_scheduled_action():
    flow, bot, action_repo = _make_flow_service()
    await flow.handle(_contact_event(name="Dana"))
    await flow.handle(_text_event("call me please"))
    bot.sent.clear()

    # Use a relative time to avoid clock dependency.
    await flow.handle(_text_event("בעוד שעה", event_id="wamid.T2"))

    actions = await action_repo.list_pending("user-1")
    assert len(actions) == 1
    action = actions[0]
    assert action.type is ScheduledActionType.SEND_WHATSAPP_MESSAGE
    assert action.payload["chat_id"] == "972526610653@c.us"
    assert action.payload["message"] == "call me please"

    # Flow state should be cleared.
    ctx = await flow._state_repo.get("user-1")
    assert ctx.state.name == "IDLE"

    # Confirmation sent.
    assert len(bot.sent) == 1
    assert "✅" in bot.sent[0][1]


async def test_time_parse_failure_asks_to_rephrase():
    flow, bot, _ = _make_flow_service()
    await flow.handle(_contact_event(name="Dana"))
    await flow.handle(_text_event("call me"))
    bot.sent.clear()

    await flow.handle(_text_event("sometime next week maybe", event_id="wamid.T2"))

    # Should still be in AWAITING_TIME.
    ctx = await flow._state_repo.get("user-1")
    assert ctx.state.name == "AWAITING_TIME"
    # Should have sent a rephrase request.
    assert len(bot.sent) == 1


# --- cancel ----------------------------------------------------------------


async def test_cancel_resets_to_idle():
    flow, bot, _ = _make_flow_service()
    await flow.handle(_contact_event(name="Dana"))
    await flow.handle(_text_event("call me"))

    await flow.handle(_text_event("בטל", event_id="wamid.CANCEL"))

    ctx = await flow._state_repo.get("user-1")
    assert ctx.state.name == "IDLE"
    assert "בוטל" in bot.sent[-1][1]


# --- unknown user ----------------------------------------------------------


async def test_unknown_user_gets_message():
    flow, bot, _ = _make_flow_service()
    await flow.handle(_text_event("hi", user_phone="999999999999"))

    assert len(bot.sent) == 1
    assert "connect" in bot.sent[0][1].lower() or "know" in bot.sent[0][1].lower()


# --- contacts: save + name lookup ------------------------------------------


async def test_vcard_saves_contact():
    """Sending a vCard saves the contact for future name-based lookup."""
    flow, _bot, _ = _make_flow_service(with_contacts=True)
    await flow.handle(_contact_event(name="Dana", phone="972526610653"))

    # Contact should be saved in the repo.
    contact = await flow._contact_repo.find_by_name("user-1", "Dana")  # type: ignore[union-attr]
    assert contact is not None
    assert contact.display_name == "Dana"
    assert contact.phone_number == "972526610653@c.us"


async def test_name_lookup_starts_flow():
    """After sending a vCard once, typing the name starts the flow."""
    flow, bot, _ = _make_flow_service(with_contacts=True)
    # First: send vCard to save the contact.
    await flow.handle(
        _contact_event(name="Dana", phone="972526610653", event_id="wamid.V1")
    )

    # Reset state to IDLE (simulating a completed or cancelled flow).
    await flow._state_repo.delete("user-1")

    # Now just type "Dana" — should find the contact and start the flow.
    await flow.handle(_text_event("Dana", event_id="wamid.NAME1"))

    ctx = await flow._state_repo.get("user-1")
    assert ctx.state.name == "AWAITING_MESSAGE"
    assert ctx.recipient_name == "Dana"
    assert ctx.recipient_phone == "972526610653@c.us"
    assert "Dana" in bot.sent[-1][1]


async def test_name_lookup_case_insensitive_and_partial():
    """Name lookup is case-insensitive and supports partial prefix match."""
    flow, _bot, _ = _make_flow_service(with_contacts=True)
    await flow.handle(
        _contact_event(name="Dana Smith", phone="972526610653", event_id="wamid.V1")
    )
    await flow._state_repo.delete("user-1")

    # Partial + lowercase: "dana" matches "Dana Smith"
    await flow.handle(_text_event("dana", event_id="wamid.NAME2"))

    ctx = await flow._state_repo.get("user-1")
    assert ctx.state.name == "AWAITING_MESSAGE"
    assert ctx.recipient_name == "Dana Smith"


async def test_unknown_name_in_idle_prompts_for_contact():
    """Typing an unknown name in IDLE prompts to send a contact."""
    flow, bot, _ = _make_flow_service(with_contacts=True)
    await flow.handle(_text_event("random person", event_id="wamid.UNKNOWN"))

    ctx = await flow._state_repo.get("user-1")
    assert ctx.state.name == "IDLE"
    assert "איש קשר" in bot.sent[-1][1]


async def test_no_contact_repo_text_in_idle_prompts_for_contact():
    """Without a contact repo, text in IDLE still prompts for a contact."""
    flow, bot, _ = _make_flow_service(with_contacts=False)
    await flow.handle(_text_event("Dana", event_id="wamid.NOREPO"))

    ctx = await flow._state_repo.get("user-1")
    assert ctx.state.name == "IDLE"
    assert "איש קשר" in bot.sent[-1][1]


# --- self-reminder ("לי") flow ---------------------------------------------


async def test_li_starts_reminder_flow():
    """Typing 'לי' starts a self-reminder flow."""
    flow, bot, _ = _make_flow_service()
    await flow.handle(_text_event("לי", event_id="wamid.LI1"))

    ctx = await flow._state_repo.get("user-1")
    assert ctx.state.name == "AWAITING_MESSAGE"
    assert ctx.is_reminder is True
    assert ctx.recipient_phone == "972500000001"  # user's own phone
    assert "מה להזכיר" in bot.sent[-1][1]


async def test_reminder_flow_completes_with_send_bot_message():
    """The 'לי' flow creates a SEND_BOT_MESSAGE action, not SEND_WHATSAPP_MESSAGE."""
    flow, bot, action_repo = _make_flow_service()
    await flow.handle(_text_event("לי", event_id="wamid.LI1"))
    await flow.handle(_text_event("call the doctor", event_id="wamid.LI2"))
    await flow.handle(_text_event("in 1 hour", event_id="wamid.LI3"))

    actions = await action_repo.list_pending("user-1")
    assert len(actions) == 1
    assert actions[0].type.value == "send_bot_message"
    assert actions[0].payload["chat_id"] == "972500000001"
    assert actions[0].payload["message"] == "call the doctor"
    # Confirmation should say "תזכורת" not "מתוזמן ל..."
    assert "תזכורת" in bot.sent[-1][1]


async def test_reminder_flow_asks_when_to_remind():
    """The 'לי' flow asks 'מתי להזכיר לך?' not 'מתי לשלוח?'."""
    flow, bot, _ = _make_flow_service()
    await flow.handle(_text_event("לי", event_id="wamid.LI1"))
    await flow.handle(_text_event("buy milk", event_id="wamid.LI2"))

    assert "מתי להזכיר" in bot.sent[-1][1]


# --- _phone_to_chat_id normalization (used for Echo bot exclusion) ----------


def test_phone_to_chat_id_strips_plus_and_appends_suffix():
    from echo_v2.services.scheduling_flow import _phone_to_chat_id

    assert _phone_to_chat_id("+972559937256") == "972559937256@c.us"


def test_phone_to_chat_id_strips_spaces_and_hyphens():
    from echo_v2.services.scheduling_flow import _phone_to_chat_id

    assert _phone_to_chat_id("+972 559-937-256") == "972559937256@c.us"


def test_phone_to_chat_id_passes_through_existing_chat_id():
    from echo_v2.services.scheduling_flow import _phone_to_chat_id

    assert _phone_to_chat_id("972559937256@c.us") == "972559937256@c.us"


def test_phone_to_chat_id_default_phone_matches_default_echo_bot_chat():
    """The default ECHO_BOT_PHONE config normalizes to the canonical chat_id."""
    from echo_v2.services.scheduling_flow import _phone_to_chat_id

    assert _phone_to_chat_id("972559937256") == "972559937256@c.us"


async def test_base_conversation_state_repo_get_raises_not_implemented():
    """The base ConversationStateRepository.get raises NotImplementedError."""
    from echo_v2.persistence.conversation_state import ConversationStateRepository

    repo = ConversationStateRepository()
    with pytest.raises(NotImplementedError):
        await repo.get("user-1")


# --- _is_cancel helper ------------------------------------------------------


def test_is_cancel_none_returns_false():
    from echo_v2.services.scheduling_flow import _is_cancel

    assert _is_cancel(None) is False


def test_is_cancel_empty_string_returns_false():
    from echo_v2.services.scheduling_flow import _is_cancel

    assert _is_cancel("") is False


def test_is_cancel_non_cancel_text_returns_false():
    from echo_v2.services.scheduling_flow import _is_cancel

    assert _is_cancel("hello") is False


def test_is_cancel_cancel_keyword_returns_true():
    from echo_v2.services.scheduling_flow import _is_cancel

    assert _is_cancel("cancel") is True
    assert _is_cancel("בטל") is True


# --- edge cases -------------------------------------------------------------


async def test_non_text_non_contact_event_is_ignored():
    """A BUTTON_REPLY event (not TEXT/CONTACT) is silently ignored."""
    flow, bot, _ = _make_flow_service()
    event = BotEvent(
        event_id="evt-btn",
        user_phone="972500000001",
        type=BotEventType.BUTTON_REPLY,
        text=None,
    )
    await flow.handle(event)
    # Nothing should be sent.
    assert len(bot.sent) == 0


async def test_contact_event_with_none_contact_is_ignored():
    """A CONTACT event with contact=None is silently ignored."""
    flow, bot, _ = _make_flow_service()
    event = BotEvent(
        event_id="evt-contact-none",
        user_phone="972500000001",
        type=BotEventType.CONTACT,
        contact=None,
    )
    await flow.handle(event)
    assert len(bot.sent) == 0


async def test_contact_save_failure_does_not_break_flow():
    """If contact_repo.save raises, the flow still continues."""
    from unittest.mock import AsyncMock

    flow, bot, _ = _make_flow_service(with_contacts=True)
    # Make save raise an exception.
    flow._contact_repo.save = AsyncMock(side_effect=RuntimeError("db down"))  # type: ignore[union-attr]
    await flow.handle(_contact_event(name="Dana", phone="972526610653"))

    # Flow should still transition to AWAITING_MESSAGE.
    ctx = await flow._state_repo.get("user-1")
    assert ctx.state.name == "AWAITING_MESSAGE"
    assert ctx.recipient_name == "Dana"
    # Confirmation should still be sent.
    assert len(bot.sent) == 1


async def test_empty_text_in_awaiting_time_is_ignored():
    """Empty/whitespace text in AWAITING_TIME is ignored (no action taken)."""
    flow, bot, _ = _make_flow_service()
    await flow.handle(_contact_event(name="Dana"))
    await flow.handle(_text_event("call me"))
    bot.sent.clear()

    # Send empty text.
    await flow.handle(_text_event("   ", event_id="wamid.EMPTY"))

    # Should still be in AWAITING_TIME, nothing sent.
    ctx = await flow._state_repo.get("user-1")
    assert ctx.state.name == "AWAITING_TIME"
    assert len(bot.sent) == 0
