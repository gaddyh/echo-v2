"""Tests for SchedulingService: idempotent send, status transitions, no double-send."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from echo_v2.domain.scheduling import (
    ScheduledAction,
    ScheduledActionStatus,
    ScheduledActionType,
)
from echo_v2.observability import InMemoryEventSink
from echo_v2.persistence.scheduled_actions import InMemoryScheduledActionRepository
from echo_v2.persistence.whatsapp_connections import (
    InMemoryWhatsAppConnectionRepository,
    StoredConnection,
)
from echo_v2.ports.whatsapp import (
    ConnectionRef,
    ConnectionStatus,
    ProviderCredentials,
    WhatsAppMessaging,
)
from echo_v2.runtime.errors import IndeterminateError, PermanentError
from echo_v2.runtime.idempotency import InMemoryIdempotencyStore
from echo_v2.services.scheduling import SchedulingService

# --- fakes -----------------------------------------------------------------


class FakeMessaging:
    """Records send calls; can be configured to fail."""

    def __init__(
        self,
        *,
        msg_id: str = "MSG_1",
        fail_with: Exception | None = None,
    ) -> None:
        self.msg_id = msg_id
        self.fail_with = fail_with
        self.send_count = 0
        self.calls: list[tuple[ConnectionRef, str, str]] = []

    async def send_message(
        self,
        connection: ConnectionRef,
        chat_id: str,
        message: str,
    ) -> str:
        self.send_count += 1
        self.calls.append((connection, chat_id, message))
        if self.fail_with is not None:
            raise self.fail_with
        return self.msg_id


def _make_connection_repo(
    user_id: str = "user-1",
) -> InMemoryWhatsAppConnectionRepository:
    repo = InMemoryWhatsAppConnectionRepository()
    repo._by_ref[("green", "123")] = StoredConnection(
        user_id=user_id,
        ref=ConnectionRef("green", "123"),
        credentials=ProviderCredentials(b"api-tok"),
        webhook_token_hash=b"\x00" * 32,
        status=ConnectionStatus.CONNECTED,
    )
    repo._by_user[user_id] = ("green", "123")
    return repo


def _make_service(
    *,
    messaging: FakeMessaging | None = None,
    idempotency: InMemoryIdempotencyStore | None = None,
    connection_repo: InMemoryWhatsAppConnectionRepository | None = None,
    event_sink: InMemoryEventSink | None = None,
    user_id: str = "user-1",
) -> tuple[SchedulingService, FakeMessaging, InMemoryIdempotencyStore]:
    messaging = messaging or FakeMessaging()
    idempotency = idempotency or InMemoryIdempotencyStore()
    connection_repo = connection_repo or _make_connection_repo(user_id)
    sink = event_sink or InMemoryEventSink()
    service = SchedulingService(
        action_repo=InMemoryScheduledActionRepository(),
        connection_repo=connection_repo,
        messaging=messaging,
        idempotency_store=idempotency,
        event_sink=sink,
    )
    return service, messaging, idempotency


def _make_pending_action(
    *,
    id: str = "act-1",
    user_id: str = "user-1",
    payload: dict[str, Any] | None = None,
) -> ScheduledAction:
    return ScheduledAction(
        id=id,
        user_id=user_id,
        type=ScheduledActionType.SEND_WHATSAPP_MESSAGE,
        execute_at_utc=datetime(2026, 9, 5, 8, tzinfo=timezone.utc),
        timezone="Asia/Jerusalem",
        status=ScheduledActionStatus.IN_PROGRESS,
        payload=payload or {"chat_id": "972@c.us", "message": "hello"},
    )


# --- protocol check --------------------------------------------------------


def test_fake_messaging_satisfies_port():
    assert isinstance(FakeMessaging(), WhatsAppMessaging)


# --- create / list / cancel ------------------------------------------------


async def test_create_persists_pending_action():
    service, _, _ = _make_service()
    action = await service.create(
        user_id="user-1",
        type=ScheduledActionType.SEND_WHATSAPP_MESSAGE,
        execute_at_utc=datetime(2026, 9, 5, 8, tzinfo=timezone.utc),
        timezone_name="Asia/Jerusalem",
        payload={"chat_id": "972@c.us", "message": "hi"},
    )
    assert action.status is ScheduledActionStatus.PENDING
    assert action.id  # uuid assigned
    pending = await service.list_pending("user-1")
    assert len(pending) == 1
    assert pending[0].id == action.id


async def test_cancel_pending_action():
    service, _, _ = _make_service()
    action = await service.create(
        user_id="user-1",
        type=ScheduledActionType.SEND_WHATSAPP_MESSAGE,
        execute_at_utc=datetime(2026, 9, 5, 8, tzinfo=timezone.utc),
        timezone_name="Asia/Jerusalem",
        payload={"chat_id": "972@c.us", "message": "hi"},
    )
    assert await service.cancel(action.id, "user-1") is True
    assert await service.cancel(action.id, "user-1") is False  # already cancelled


# --- execute: success ------------------------------------------------------


async def test_execute_sends_and_marks_succeeded():
    service, messaging, _ = _make_service()
    action = _make_pending_action()
    await service._action_repo.save(action)

    msg_id = await service.execute(action)
    assert msg_id == "MSG_1"
    assert messaging.send_count == 1

    fetched = await service._action_repo.get("act-1")
    assert fetched.status is ScheduledActionStatus.SUCCEEDED
    assert fetched.result == {"provider_message_id": "MSG_1"}
    assert fetched.executed_at is not None


async def test_execute_resolves_connection_at_execution_time():
    service, messaging, _ = _make_service()
    action = _make_pending_action()
    await service._action_repo.save(action)

    await service.execute(action)
    conn_ref, chat_id, message = messaging.calls[0]
    assert conn_ref == ConnectionRef("green", "123")
    assert chat_id == "972@c.us"
    assert message == "hello"


# --- execute: idempotency prevents double-send ----------------------------


async def test_execute_replay_does_not_resend():
    """Calling execute twice on the same action must not send twice."""
    service, messaging, _ = _make_service()
    action = _make_pending_action()
    await service._action_repo.save(action)

    first = await service.execute(action)
    # Second call: the idempotency store has a cached SUCCESS outcome.
    second = await service.execute(action)
    assert first == second == "MSG_1"
    assert messaging.send_count == 1


async def test_execute_after_restart_replays_cached_success():
    """Simulate a restart: new service instance, same idempotency store."""
    idempotency = InMemoryIdempotencyStore()
    service1, messaging, _ = _make_service(idempotency=idempotency)
    action = _make_pending_action()
    await service1._action_repo.save(action)
    await service1.execute(action)

    # New service with the SAME idempotency store (simulating persistent store).
    service2, _, _ = _make_service(
        messaging=messaging,
        idempotency=idempotency,
    )
    # Re-save the action (new service has a fresh in-memory action repo).
    await service2._action_repo.save(action)
    msg_id = await service2.execute(action)
    assert msg_id == "MSG_1"
    assert messaging.send_count == 1  # still only one send


# --- execute: indeterminate ------------------------------------------------


async def test_execute_indeterminate_marks_action_and_reraises():
    from echo_v2.integrations.green.client import GreenApiIndeterminateError

    messaging = FakeMessaging(fail_with=GreenApiIndeterminateError("timeout"))
    service, _, _ = _make_service(messaging=messaging)
    action = _make_pending_action()
    await service._action_repo.save(action)

    with pytest.raises(IndeterminateError):
        await service.execute(action)

    fetched = await service._action_repo.get("act-1")
    assert fetched.status is ScheduledActionStatus.INDETERMINATE
    assert fetched.error is not None


async def test_execute_indeterminate_replay_does_not_resend():
    """A second execute after indeterminate replays the indeterminate outcome."""
    from echo_v2.integrations.green.client import GreenApiIndeterminateError

    messaging = FakeMessaging(fail_with=GreenApiIndeterminateError("timeout"))
    service, _, _ = _make_service(messaging=messaging)
    action = _make_pending_action()
    await service._action_repo.save(action)

    with pytest.raises(IndeterminateError):
        await service.execute(action)
    assert messaging.send_count == 1

    # Second call: idempotency store replays INDETERMINATE, does not call Green.
    with pytest.raises(IndeterminateError):
        await service.execute(action)
    assert messaging.send_count == 1


# --- execute: permanent failure -------------------------------------------


async def test_execute_permanent_failure_marks_failed_and_reraises():
    from echo_v2.integrations.green.client import GreenApiError

    messaging = FakeMessaging(fail_with=GreenApiError("bad request"))
    service, _, _ = _make_service(messaging=messaging)
    action = _make_pending_action()
    await service._action_repo.save(action)

    with pytest.raises(PermanentError):
        await service.execute(action)

    fetched = await service._action_repo.get("act-1")
    assert fetched.status is ScheduledActionStatus.FAILED
    assert fetched.error is not None


# --- execute: missing connection ------------------------------------------


async def test_execute_no_connection_marks_failed():
    service, _, _ = _make_service(
        connection_repo=InMemoryWhatsAppConnectionRepository()
    )
    action = _make_pending_action()
    await service._action_repo.save(action)

    with pytest.raises(PermanentError):
        await service.execute(action)

    fetched = await service._action_repo.get("act-1")
    assert fetched.status is ScheduledActionStatus.FAILED


# --- execute: bad payload --------------------------------------------------


async def test_execute_missing_chat_id_marks_failed():
    service, _, _ = _make_service()
    action = _make_pending_action(payload={"message": "hi"})  # no chat_id
    await service._action_repo.save(action)

    with pytest.raises(PermanentError):
        await service.execute(action)

    fetched = await service._action_repo.get("act-1")
    assert fetched.status is ScheduledActionStatus.FAILED


# --- execute: unsupported type ---------------------------------------------


async def test_execute_unsupported_type_raises_value_error():
    service, _, _ = _make_service()
    action = ScheduledAction(
        id="act-1",
        user_id="user-1",
        type=ScheduledActionType.SEND_REMINDER,
        execute_at_utc=datetime(2026, 9, 5, 8, tzinfo=timezone.utc),
        timezone="Asia/Jerusalem",
        status=ScheduledActionStatus.IN_PROGRESS,
        payload={"message": "reminder"},
    )
    await service._action_repo.save(action)

    with pytest.raises(ValueError):
        await service.execute(action)


# --- idempotency key shape -------------------------------------------------


async def test_idempotency_key_includes_user_and_action_id():
    """The idempotency key must be deterministic per logical action."""
    service, _, idempotency = _make_service()
    action = _make_pending_action(id="act-xyz")
    await service._action_repo.save(action)
    await service.execute(action)

    cached = await idempotency.get("whatsapp:send:user-1:act-xyz")
    assert cached is not None
    assert cached.value == "MSG_1"


# --- SEND_BOT_MESSAGE (self-reminders) -------------------------------------


class FakeBot:
    """Records bot sends; can be configured to fail."""

    def __init__(self, *, fail_with: Exception | None = None) -> None:
        self.fail_with = fail_with
        self.sent: list[tuple[str, str]] = []
        self.template_sends: list[tuple[str, str, str, list[str], str | None]] = []

    async def send_text(self, user_phone: str, text: str) -> None:
        self.sent.append((user_phone, text))
        if self.fail_with is not None:
            raise self.fail_with

    async def send_template(
        self,
        user_phone: str,
        template_name: str,
        language: str,
        body_params: list[str],
        *,
        url_suffix: str | None = None,
        quick_reply_payload: str | None = None,
        quick_reply_payloads: list[str] | None = None,
    ) -> str:
        self.template_sends.append(
            (
                user_phone,
                template_name,
                language,
                body_params,
                url_suffix,
                quick_reply_payload,
                quick_reply_payloads,
            )
        )
        if self.fail_with is not None:
            raise self.fail_with
        return "wamid.TEMPLATE"


def _make_bot_service(
    *,
    bot: FakeBot | None = None,
    user_id: str = "user-1",
) -> tuple[SchedulingService, FakeBot]:
    bot = bot or FakeBot()
    service = SchedulingService(
        action_repo=InMemoryScheduledActionRepository(),
        connection_repo=_make_connection_repo(user_id),
        messaging=FakeMessaging(),
        idempotency_store=InMemoryIdempotencyStore(),
        event_sink=InMemoryEventSink(),
        bot_channel=bot,
    )
    return service, bot


def _make_bot_action(
    *,
    id: str = "bot-act-1",
    user_id: str = "user-1",
    payload: dict[str, Any] | None = None,
) -> ScheduledAction:
    return ScheduledAction(
        id=id,
        user_id=user_id,
        type=ScheduledActionType.SEND_BOT_MESSAGE,
        execute_at_utc=datetime(2026, 9, 5, 8, tzinfo=timezone.utc),
        timezone="Asia/Jerusalem",
        status=ScheduledActionStatus.IN_PROGRESS,
        payload=payload or {"chat_id": "972500000001", "message": "reminder!"},
    )


async def test_bot_send_succeeds():
    """SEND_BOT_MESSAGE sends via the bot channel and marks succeeded."""
    service, bot = _make_bot_service()
    action = _make_bot_action()
    await service._action_repo.save(action)
    result = await service.execute(action)

    assert result == "bot_sent"
    assert len(bot.sent) == 1
    assert bot.sent[0] == ("972500000001", "reminder!")

    actions = await service._action_repo.list_pending("user-1")
    assert len(actions) == 0  # action was marked succeeded


async def test_guard_bot_send_is_suppressed_before_provider_call():
    service, bot = _make_bot_service()

    async def reject(_payload: dict[str, Any]) -> bool:
        return False

    service.set_guard_send_validator(reject)
    action = _make_bot_action(
        payload={
            "kind": "guard_alert",
            "chat_id": "972500000001",
            "message": "alert",
            "guardian_user_id": "guardian",
            "child_user_id": "child",
            "expires_at": "2099-01-01T00:00:00+00:00",
        }
    )
    await service._action_repo.save(action)

    assert await service.execute(action) == "guard_alert_suppressed"
    assert bot.sent == []
    fetched = await service._action_repo.get(action.id)
    assert fetched is not None
    assert fetched.status is ScheduledActionStatus.CANCELLED


async def test_bot_send_no_bot_channel_fails():
    """SEND_BOT_MESSAGE without a bot channel configured fails."""
    service, _ = _make_bot_service(bot=None)  # type: ignore[arg-type]
    # Override: no bot channel
    service._bot_channel = None
    action = _make_bot_action()
    await service._action_repo.save(action)

    with pytest.raises(PermanentError):
        await service.execute(action)


async def test_bot_send_failure_marks_failed():
    """If the bot send fails, the action is marked indeterminate."""
    bot = FakeBot(fail_with=RuntimeError("bot down"))
    service, _ = _make_bot_service(bot=bot)
    action = _make_bot_action()
    await service._action_repo.save(action)

    with pytest.raises(IndeterminateError):
        await service.execute(action)

    # Action should be marked indeterminate (irreversible write — unknown outcome).
    actions = await service._action_repo.list_pending("user-1")
    assert len(actions) == 0  # not pending anymore

    fetched = await service._action_repo.get("bot-act-1")
    assert fetched.status is ScheduledActionStatus.INDETERMINATE


# --- SEND_BOT_MESSAGE with buttons (snooze reminders) ---------------------


class FakeBotWithButtons(FakeBot):
    """FakeBot that also records send_buttons calls."""

    def __init__(self, *, fail_with: Exception | None = None) -> None:
        super().__init__(fail_with=fail_with)
        self.button_sends: list[tuple[str, str, list[dict]]] = []

    async def send_buttons(
        self,
        user_phone: str,
        *,
        body_text: str,
        buttons: list[dict],
    ) -> str:
        self.button_sends.append((user_phone, body_text, buttons))
        if self.fail_with is not None:
            raise self.fail_with
        return "wamid.BUTTONS"


async def test_bot_send_with_buttons_succeeds():
    """SEND_BOT_MESSAGE with buttons payload sends via send_buttons."""
    service, bot = _make_bot_service(bot=FakeBotWithButtons())
    action = _make_bot_action(
        payload={
            "chat_id": "972500000001",
            "message": "🔔 תזכורת: דנה עדיין ממתין.",
            "buttons": [
                {"id": "action:abc:handled", "title": "טופל"},
                {"id": "action:abc:snooze:1h", "title": "נודניק עוד שעה"},
            ],
        },
    )
    await service._action_repo.save(action)
    result = await service.execute(action)

    assert result == "wamid.BUTTONS"
    assert len(bot.button_sends) == 1
    phone, body, buttons = bot.button_sends[0]
    assert phone == "972500000001"
    assert "תזכורת" in body
    assert len(buttons) == 2

    fetched = await service._action_repo.get("bot-act-1")
    assert fetched.status is ScheduledActionStatus.SUCCEEDED
    assert fetched.result == {"sent": True, "provider_message_id": "wamid.BUTTONS"}


async def test_bot_send_with_buttons_failure_marks_failed():
    """If send_buttons fails, the action is marked failed."""
    bot = FakeBotWithButtons(fail_with=RuntimeError("buttons down"))
    service, _ = _make_bot_service(bot=bot)
    action = _make_bot_action(
        payload={
            "chat_id": "972500000001",
            "message": "reminder",
            "buttons": [{"id": "b1", "title": "OK"}],
        },
    )
    await service._action_repo.save(action)

    with pytest.raises(IndeterminateError):
        await service.execute(action)

    fetched = await service._action_repo.get("bot-act-1")
    assert fetched.status is ScheduledActionStatus.INDETERMINATE


async def test_bot_send_missing_chat_id_fails():
    """SEND_BOT_MESSAGE without chat_id fails."""
    service, _ = _make_bot_service()
    action = _make_bot_action(payload={"message": "hi"})
    await service._action_repo.save(action)

    with pytest.raises(PermanentError, match="missing chat_id"):
        await service.execute(action)


async def test_bot_send_buttons_missing_message_fails():
    """SEND_BOT_MESSAGE with buttons but no message fails."""
    service, _ = _make_bot_service(bot=FakeBotWithButtons())
    action = _make_bot_action(
        payload={"chat_id": "972500000001", "buttons": [{"id": "b1", "title": "OK"}]}
    )
    await service._action_repo.save(action)

    with pytest.raises(PermanentError, match="missing message for buttons"):
        await service.execute(action)


async def test_bot_send_missing_message_fails():
    """SEND_BOT_MESSAGE without message (and no buttons) fails."""
    service, _ = _make_bot_service()
    action = _make_bot_action(payload={"chat_id": "972500000001"})
    await service._action_repo.save(action)

    with pytest.raises(PermanentError, match="missing message"):
        await service.execute(action)


# --- SEND_BOT_MESSAGE with template (snooze reminders) ---------------------


async def test_bot_send_with_template_succeeds():
    """SEND_BOT_MESSAGE with a template payload sends via send_template."""
    service, bot = _make_bot_service()
    action = _make_bot_action(
        payload={
            "chat_id": "972500000001",
            "template": {
                "name": "snooze_reminder_v1",
                "language": "he",
                "body_params": ["דנה לוי"],
                "url_suffix": "raw-token-abc",
            },
        },
    )
    await service._action_repo.save(action)
    result = await service.execute(action)

    assert result == "wamid.TEMPLATE"
    assert len(bot.template_sends) == 1
    phone, name, lang, params, url_suffix, _, _ = bot.template_sends[0]
    assert phone == "972500000001"
    assert name == "snooze_reminder_v1"
    assert lang == "he"
    assert params == ["דנה לוי"]
    assert url_suffix == "raw-token-abc"

    fetched = await service._action_repo.get("bot-act-1")
    assert fetched.status is ScheduledActionStatus.SUCCEEDED
    assert fetched.result == {"sent": True, "provider_message_id": "wamid.TEMPLATE"}


async def test_bot_send_with_template_no_url_suffix_succeeds():
    """Template send without url_suffix still succeeds."""
    service, bot = _make_bot_service()
    action = _make_bot_action(
        payload={
            "chat_id": "972500000001",
            "template": {
                "name": "snooze_reminder_v1",
                "language": "he",
                "body_params": ["דנה לוי"],
                "url_suffix": None,
            },
        },
    )
    await service._action_repo.save(action)
    result = await service.execute(action)

    assert result == "wamid.TEMPLATE"
    _, _, _, _, url_suffix, _, _ = bot.template_sends[0]
    assert url_suffix is None


async def test_bot_send_with_template_failure_marks_failed():
    """If send_template fails, the action is marked indeterminate."""
    bot = FakeBot(fail_with=RuntimeError("template down"))
    service, _ = _make_bot_service(bot=bot)
    action = _make_bot_action(
        payload={
            "chat_id": "972500000001",
            "template": {
                "name": "snooze_reminder_v1",
                "language": "he",
                "body_params": ["דנה לוי"],
            },
        },
    )
    await service._action_repo.save(action)

    with pytest.raises(IndeterminateError):
        await service.execute(action)

    fetched = await service._action_repo.get("bot-act-1")
    assert fetched.status is ScheduledActionStatus.INDETERMINATE


# --- SEND_BOT_MESSAGE with send_validator (snooze reminder self-validation) --


async def test_bot_send_validator_skips_when_returns_false():
    """When send_validator returns False, the send is skipped."""
    bot = FakeBotWithButtons()
    service, _ = _make_bot_service(bot=bot)

    async def validator(payload: dict) -> bool:
        return False

    service._send_validator = validator
    action = _make_bot_action(
        payload={
            "kind": "waiting_for_me_reminder",
            "active_id": "active-1",
            "target_version": 1,
            "expected_snoozed_until": "2026-09-05T10:00:00+00:00",
            "chat_id": "972500000001",
            "message": "🔔 תזכורת",
            "buttons": [{"id": "b1", "title": "טופל"}],
        },
    )
    await service._action_repo.save(action)
    result = await service.execute(action)

    assert result == "bot_skipped"
    assert len(bot.button_sends) == 0  # nothing sent

    fetched = await service._action_repo.get("bot-act-1")
    assert fetched.status is ScheduledActionStatus.SUCCEEDED
    assert fetched.result == {"skipped": True}


async def test_bot_send_validator_passes_when_returns_true():
    """When send_validator returns True, the send proceeds normally."""
    bot = FakeBotWithButtons()
    service, _ = _make_bot_service(bot=bot)

    async def validator(payload: dict) -> bool:
        return True

    service._send_validator = validator
    action = _make_bot_action(
        payload={
            "kind": "waiting_for_me_reminder",
            "active_id": "active-1",
            "target_version": 1,
            "expected_snoozed_until": "2026-09-05T10:00:00+00:00",
            "chat_id": "972500000001",
            "message": "🔔 תזכורת",
            "buttons": [{"id": "b1", "title": "טופל"}],
        },
    )
    await service._action_repo.save(action)
    result = await service.execute(action)

    assert result == "wamid.BUTTONS"
    assert len(bot.button_sends) == 1


async def test_bot_send_validator_not_called_for_non_reminder():
    """send_validator is not called for non-reminder SEND_BOT_MESSAGE."""
    bot = FakeBot()
    service, _ = _make_bot_service(bot=bot)

    called = []

    async def validator(payload: dict) -> bool:
        called.append(True)
        return False

    service._send_validator = validator
    action = _make_bot_action(
        payload={"chat_id": "972500000001", "message": "hello"},
    )
    await service._action_repo.save(action)
    result = await service.execute(action)

    assert result == "bot_sent"
    assert len(called) == 0  # validator not called
    assert len(bot.sent) == 1


async def test_bot_send_no_validator_sends_normally():
    """Without a send_validator, reminders send normally."""
    bot = FakeBotWithButtons()
    service, _ = _make_bot_service(bot=bot)
    # No send_validator set.
    action = _make_bot_action(
        payload={
            "kind": "waiting_for_me_reminder",
            "active_id": "active-1",
            "target_version": 1,
            "expected_snoozed_until": "2026-09-05T10:00:00+00:00",
            "chat_id": "972500000001",
            "message": "🔔 תזכורת",
            "buttons": [{"id": "b1", "title": "טופל"}],
        },
    )
    await service._action_repo.save(action)
    result = await service.execute(action)

    assert result == "wamid.BUTTONS"
    assert len(bot.button_sends) == 1


async def test_bot_send_permanent_error_marks_failed():
    """If the bot send raises PermanentError, the action is marked FAILED."""
    bot = FakeBot(fail_with=PermanentError("permanent bot failure"))
    service, _ = _make_bot_service(bot=bot)
    action = _make_bot_action()
    await service._action_repo.save(action)

    with pytest.raises(PermanentError):
        await service.execute(action)

    fetched = await service._action_repo.get("bot-act-1")
    assert fetched.status is ScheduledActionStatus.FAILED
    assert fetched.error is not None


async def test_bot_send_operation_returns_bot_sent_when_bot_is_none():
    """_bot_send_operation returns 'bot_sent' when bot channel is None."""
    from echo_v2.services.scheduling import _BotSendInput

    service, _ = _make_bot_service()
    service._bot_channel = None
    result = await service._bot_send_operation(
        _BotSendInput(chat_id="972@c.us", message="hi")
    )
    assert result == "bot_sent"


# --- Guard parent feedback template selection / persistence -----------------


def _feedback_bot_action(
    *,
    kind: str = "guard_parent_attention",
    extra_payload: dict[str, Any] | None = None,
) -> ScheduledAction:
    payload: dict[str, Any] = {
        "kind": kind,
        "chat_id": "972500000001",
        "guardian_user_id": "user-1",
        "child_user_id": "child-1",
        "message": "",
        "template": {
            "name": "guard_security_alert_he_v2",
            "language": "he",
            "body_params": ["Shay", "summary"],
            "quick_reply_payloads": [
                "guard:feedback:bot-act-1:yes",
                "guard:feedback:bot-act-1:no",
            ],
        },
        "feedback_fallback_template": {
            "name": "guard_security_alert_he",
            "language": "he",
            "body_params": ["Shay", "summary"],
        },
        "guard_feedback_enabled": True,
        "idempotency_key": "bot:send:user-1:bot-act-1",
    }
    payload.update(extra_payload or {})
    return _make_bot_action(payload=payload)


async def test_feedback_template_sent_when_active():
    """v2 template with quick replies is sent while feedback is effective."""
    service, bot = _make_bot_service()
    service.set_guard_feedback_template_active(lambda: True)
    action = _feedback_bot_action()
    await service._action_repo.save(action)
    await service.execute(action)

    assert len(bot.template_sends) == 1
    _phone, name, _lang, _params, _url, _qr, payloads = bot.template_sends[0]
    assert name == "guard_security_alert_he_v2"
    assert payloads == ["guard:feedback:bot-act-1:yes", "guard:feedback:bot-act-1:no"]
    # The actually-selected template is persisted on the action payload
    # (crash/rollback safe proof for the callback handler).
    fetched = await service._action_repo.get("bot-act-1")
    assert fetched is not None
    assert fetched.payload["selected_template"] == "guard_security_alert_he_v2"


async def test_feedback_template_falls_back_when_inactive():
    """Queued v2 actions send the old template when feedback is disabled."""
    service, bot = _make_bot_service()
    service.set_guard_feedback_template_active(lambda: False)
    action = _feedback_bot_action()
    await service._action_repo.save(action)
    await service.execute(action)

    assert len(bot.template_sends) == 1
    _phone, name, _lang, _params, _url, _qr, payloads = bot.template_sends[0]
    assert name == "guard_security_alert_he"
    assert payloads is None
    fetched = await service._action_repo.get("bot-act-1")
    assert fetched is not None
    assert fetched.payload["selected_template"] == "guard_security_alert_he"


async def test_feedback_template_falls_back_when_unset():
    """Without a selector wired, v2 actions fall back to the old template."""
    service, _bot = _make_bot_service()
    action = _feedback_bot_action()
    await service._action_repo.save(action)
    await service.execute(action)

    assert _bot.template_sends[0][1] == "guard_security_alert_he"
    assert _bot.template_sends[0][6] is None


async def test_selected_template_persistence_respects_claim_ownership():
    """A stale worker after lease recovery writes nothing; the new owner wins."""
    service, _bot = _make_bot_service()
    service.set_guard_feedback_template_active(lambda: True)
    action = _feedback_bot_action()
    action.status = ScheduledActionStatus.PENDING
    action.claimed_at = None
    await service._action_repo.save(action)
    claimed = await service._action_repo.claim_due(
        action.execute_at_utc, lease_seconds=0
    )
    assert claimed is not None
    stale_claimed_at = claimed.claimed_at

    # Lease expires; another worker recovers and re-claims the action.
    recovered = await service._action_repo.recover_stale(
        claimed.execute_at_utc + timedelta(seconds=1), lease_seconds=0
    )
    assert recovered == 1
    re_claim_time = action.execute_at_utc + timedelta(seconds=10)
    re_claimed = await service._action_repo.claim_due(re_claim_time, lease_seconds=300)
    assert re_claimed is not None and re_claimed.id == "bot-act-1"
    assert re_claimed.claimed_at == re_claim_time
    assert re_claimed.claimed_at != stale_claimed_at

    # The new owner persists the selected template.
    assert (
        await service._action_repo.record_selected_template(
            "bot-act-1", re_claimed.claimed_at, "guard_security_alert_he_v2"
        )
        is True
    )
    # The stale worker's write is a no-op — different claimed_at ownership.
    assert (
        await service._action_repo.record_selected_template(
            "bot-act-1", stale_claimed_at, "guard_security_alert_he"
        )
        is False
    )
    fetched = await service._action_repo.get("bot-act-1")
    assert fetched is not None
    assert fetched.payload["selected_template"] == "guard_security_alert_he_v2"


async def test_selected_template_persistence_rejects_terminal_actions():
    service, _bot = _make_bot_service()
    action = _feedback_bot_action()
    action.status = ScheduledActionStatus.SUCCEEDED
    await service._action_repo.save(action)
    assert (
        await service._action_repo.record_selected_template(
            "bot-act-1", action.claimed_at, "guard_security_alert_he_v2"
        )
        is False
    )


async def test_thank_you_action_expires_outside_service_window():
    """An expired guard feedback thank-you is skipped, not failed."""
    service, bot = _make_bot_service()
    action = _make_bot_action(
        payload={
            "kind": "guard_parent_feedback_thank_you",
            "chat_id": "972500000001",
            "message": "תודה על המשוב! 💜",
            "expires_at": "2020-01-01T00:00:00+00:00",
        }
    )
    await service._action_repo.save(action)
    result = await service.execute(action)
    assert result == "bot_skipped"
    assert bot.sent == []
    fetched = await service._action_repo.get("bot-act-1")
    assert fetched is not None
    assert fetched.status is ScheduledActionStatus.SUCCEEDED
    assert fetched.result == {
        "skipped": True,
        "reason": "guard_feedback_window_expired",
    }


async def test_thank_you_action_inside_window_is_sent():
    service, bot = _make_bot_service()
    action = _make_bot_action(
        payload={
            "kind": "guard_parent_feedback_thank_you",
            "chat_id": "972500000001",
            "message": "תודה על המשוב! 💜",
            "expires_at": "2099-01-01T00:00:00+00:00",
        }
    )
    await service._action_repo.save(action)
    result = await service.execute(action)
    assert result == "bot_sent"
    assert bot.sent == [("972500000001", "תודה על המשוב! 💜")]
