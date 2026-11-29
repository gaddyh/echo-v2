"""Tests for the OnboardingService.

Tests the click-driven onboarding flow using fakes for all external
dependencies (bot, provisioner, green client, repos).

Flow (click-driven — name collected before pairing; QR only on click):
1. start_onboarding → create user (pending) + ask name
2. handle_name_response → store name. Pool hit: send QR immediately.
   Pool miss: send [חבר אותי] button.
3. handle_onboarding_connect → start_pairing (pool hit = QR immediately,
   pool miss = background create → [הצג QR] button)
4. handle_onboarding_show_qr → fetch + send QR + poll
5. _poll_until_authorized → send QR/OTP, then complete to active
6. handle_connection_established → status=active + welcome
"""

from __future__ import annotations

import asyncio
import base64
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

import echo_v2.services.onboarding as onboarding_module
from echo_v2.integrations.green.provisioner import GreenProvisioner
from echo_v2.persistence.guard_repositories import (
    InMemoryGuardianChildLinkRepository,
    InMemoryGuardianConsentRepository,
)
from echo_v2.persistence.whatsapp_connections import (
    InMemoryWhatsAppConnectionRepository,
    StoredConnection,
)
from echo_v2.ports.bot import BotContact, BotEvent, BotEventType
from echo_v2.ports.whatsapp import (
    ConnectionRef,
    ConnectionStatus,
    ConnectionStatusSnapshot,
    CreatedConnection,
    PairingOutcome,
    PairingQr,
    PairingResult,
    ProviderCredentials,
)
from echo_v2.services.onboarding import OnboardingContext, OnboardingService

__all__ = []


# --- Fakes -----------------------------------------------------------------


@dataclass
class FakeBot:
    """Records sent messages for assertion."""

    sent: list[tuple[str, str]] = field(default_factory=list)
    sent_images: list[tuple[str, bytes, str | None]] = field(default_factory=list)
    sent_buttons: list[tuple[str, str, list[dict]]] = field(default_factory=list)
    events: list[tuple[str, str]] = field(default_factory=list)
    send_image_should_fail: bool = False

    async def send_text(self, user_phone: str, text: str) -> None:
        self.sent.append((user_phone, text))
        self.events.append(("text", text))

    async def send_image(
        self,
        user_phone: str,
        *,
        image_bytes: bytes,
        mime_type: str,
        caption: str | None = None,
    ) -> str:
        if self.send_image_should_fail:
            raise RuntimeError("image boom")
        self.sent_images.append((user_phone, image_bytes, caption))
        self.events.append(("image", caption or ""))
        return "fake-image-msg-id"

    async def send_template(
        self,
        user_phone: str,
        template_name: str,
        language: str,
        body_params: list[str],
    ) -> str:
        self.sent.append((user_phone, f"[template:{template_name}]"))
        return "fake-msg-id"

    async def send_buttons(
        self,
        user_phone: str,
        *,
        body_text: str,
        buttons: list[dict],
    ) -> str:
        self.sent_buttons.append((user_phone, body_text, buttons))
        self.events.append(("buttons", body_text))
        return "fake-buttons-msg-id"


class FakeUserRepo:
    """In-memory user repository for onboarding tests."""

    def __init__(self) -> None:
        self._users: dict[str, dict] = {}  # phone -> {id, onboarding, name}
        self._by_id: dict[str, str] = {}  # id -> phone

    async def create_user(
        self,
        phone: str,
        *,
        timezone: str = "Asia/Jerusalem",
        first_name: str | None = None,
        onboarding_status: str = "pending",
    ) -> str:
        if phone in self._users:
            raise ValueError(f"User with phone {phone} already exists")
        user_id = secrets.token_hex(16)
        self._users[phone] = {
            "id": user_id,
            "onboarding": onboarding_status,
            "name": first_name,
            "timezone": timezone,
        }
        self._by_id[user_id] = phone
        return user_id

    async def get_by_phone(
        self, phone: str
    ) -> tuple[str, str | None, str | None] | None:
        user = self._users.get(phone)
        if user is None:
            return None
        return (user["id"], user["onboarding"], user["name"])

    async def update_onboarding_status(self, user_id: str, status: str) -> None:
        phone = self._by_id.get(user_id)
        if phone is None:
            return
        self._users[phone]["onboarding"] = status

    async def update_first_name(self, user_id: str, first_name: str) -> None:
        """Update first_name only — does NOT change onboarding_status."""
        phone = self._by_id.get(user_id)
        if phone is None:
            return
        self._users[phone]["name"] = first_name

    async def get_phone_by_id(self, user_id: str) -> str | None:
        return self._by_id.get(user_id)

    async def resolve(self, phone: str) -> tuple[str, str] | None:
        user = self._users.get(phone)
        if user is None:
            return None
        return (user["id"], user["timezone"])


class FakeGreenClient:
    """Fake GreenClient that returns a fixed OTP code."""

    def __init__(self, otp_code: str = "12345678") -> None:
        self._otp_code = otp_code
        self.otp_calls: list[tuple[str, str, int]] = []
        self._state_sequence: list[str | None] = []
        self._default_state: str = "notAuthorized"
        self.qr_response: dict = {
            "type": "qrCode",
            "message": base64.b64encode(b"fake-qr-png").decode("utf-8"),
        }
        self.qr_should_fail: bool = False
        self.account_phone: str | None = None

    async def get_account_phone(self, id_instance: str, api_token: str) -> str | None:
        return self.account_phone

    def set_state_sequence(self, states: list[str | None]) -> None:
        """Set the sequence of states returned by get_state_instance."""
        self._state_sequence = states

    def set_default_state(self, state: str) -> None:
        """Set the default state returned when the sequence is exhausted."""
        self._default_state = state

    async def get_authorization_code(
        self,
        id_instance: str,
        api_token: str,
        phone_number: int,
    ) -> str:
        self.otp_calls.append((id_instance, api_token, phone_number))
        return self._otp_code

    async def create_instance(self, payload: dict) -> dict:
        return {
            "idInstance": "fake-instance-123",
            "apiTokenInstance": "fake-api-token-456",
        }

    async def set_settings(
        self,
        id_instance: str,
        api_token: str,
        settings: dict,
    ) -> None:
        pass

    async def get_state_instance(self, id_instance: str, api_token: str) -> str | None:
        if self._state_sequence:
            return self._state_sequence.pop(0)
        return self._default_state

    async def get_qr_ws(self, id_instance: str, api_token: str, **kwargs) -> dict:
        if self.qr_should_fail:
            raise RuntimeError("QR fetch boom")
        return self.qr_response

    async def logout(self, id_instance: str, api_token: str) -> None:
        pass

    async def delete_instance(self, instance_id: str) -> None:
        pass


# --- Fixtures --------------------------------------------------------------


@pytest.fixture
def fakes():
    bot = FakeBot()
    user_repo = FakeUserRepo()
    connection_repo = InMemoryWhatsAppConnectionRepository()
    green_client = FakeGreenClient(otp_code="87654321")
    provisioner = GreenProvisioner(
        client=green_client,
        credential_resolver=connection_repo,
    )
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=provisioner,
        green_client=green_client,
        webhook_base_url="https://echo.example.com",
        poll_interval=0.01,
        poll_max_attempts=3,
    )
    return service, bot, user_repo, connection_repo, green_client


def _authorize_token_from_buttons(bot) -> str:
    """Extract the newest onboarding:authorize challenge token from the bot."""
    tokens = [
        str(button["id"]).removeprefix("onboarding:authorize:")
        for _phone, _body, buttons in bot.sent_buttons
        for button in buttons
        if str(button["id"]).startswith("onboarding:authorize:")
    ]
    assert tokens, "no challenge-bound onboarding:authorize button sent"
    return tokens[-1]


_AUTHORIZE_CLICK_SEQ = iter(range(1, 10_000))


async def _click_authorize(
    service: OnboardingService,
    bot,
    phone: str,
    event_id: str | None = None,
) -> None:
    """Simulate a guardian clicking the newest challenge-bound button."""
    if event_id is None:
        event_id = f"evt-authorize-{next(_AUTHORIZE_CLICK_SEQ)}"
    await service.handle_onboarding_authorize(
        phone, event_id, _authorize_token_from_buttons(bot)
    )


# --- Tests -----------------------------------------------------------------


async def test_guard_click_to_chat_persists_name_then_adds_child(fakes):
    service, bot, user_repo, connection_repo, green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=service._provisioner,
        green_client=green_client,
        webhook_base_url="https://echo.example.com",
        poll_interval=0.01,
        poll_max_attempts=3,
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    parent_phone = "+972546610653"
    child_phone = "+972546610654"

    await service.handle_unknown_event(
        BotEvent(
            event_id="join",
            user_phone=parent_phone,
            type=BotEventType.TEXT,
            text="היי, אני רוצה להצטרף לאקו גארד",
        )
    )
    parent = await user_repo.get_by_phone(parent_phone)
    assert parent is not None
    assert parent[1] == "awaiting_guardian_name"
    assert any("איך קוראים לך" in text for _phone, text in bot.sent)

    assert (
        await service.handle_name_response(
            parent_phone, "היי, אני רוצה להצטרף לאקו גארד"
        )
        is True
    )
    repeated = await user_repo.get_by_phone(parent_phone)
    assert (
        repeated is not None
        and repeated[1] == "awaiting_guardian_name"
        and repeated[2] is None
    )

    restarted = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=service._provisioner,
        green_client=green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    assert await restarted.handle_name_response(parent_phone, "דנה") is True
    assert await service.handle_name_response(parent_phone, "דנה") is False
    parent = await user_repo.get_by_phone(parent_phone)
    assert parent is not None and parent[1] == "active" and parent[2] == "דנה"
    assert any("איש קשר" in text for _phone, text in bot.sent)

    await service.handle_parent_event(
        BotEvent(
            event_id="child-contact",
            user_phone=parent_phone,
            type=BotEventType.CONTACT,
            contact=BotContact(phone=child_phone, name="אוריה"),
        )
    )
    await _click_authorize(service, bot, parent_phone)
    instruction_index = next(
        index
        for index, (_phone, text) in enumerate(bot.sent)
        if "מכשירים מקושרים" in text
    )
    assert instruction_index < len(bot.sent)
    assert any(
        "הצג QR" in title
        for _phone, _body, buttons in bot.sent_buttons
        for title in [buttons[0]["title"]]
    )
    assert not bot.sent_images


async def test_guardian_name_edge_cases_and_existing_guardian_join(fakes):
    service, bot, user_repo, _connection_repo, _green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=_connection_repo,
        provisioner=service._provisioner,
        green_client=_green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    phone = "+972546610653"
    await user_repo.create_user(phone, onboarding_status="awaiting_guardian_name")
    assert await service.handle_name_response(phone, "   ") is True
    assert any("איך קוראים לך" in text for _phone, text in bot.sent)

    parent_id = await user_repo.create_user(
        "+972546610654", first_name="דנה", onboarding_status="active"
    )
    assert parent_id
    assert (
        await service.handle_name_response(
            "+972546610654", "היי, אני רוצה להצטרף לאקו גארד"
        )
        is True
    )
    assert any("איש הקשר" in text for _phone, text in bot.sent)


async def test_guardian_join_resumes_pending_authorization_and_authorized_qr(fakes):
    service, bot, user_repo, _connection_repo, _green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=_connection_repo,
        provisioner=service._provisioner,
        green_client=_green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    parent_phone = "+972546610653"
    child_phone = "+972546610654"
    parent_id = await user_repo.create_user(
        parent_phone, first_name="דנה", onboarding_status="active"
    )
    child_id = await user_repo.create_user(
        child_phone, first_name="אוריה", onboarding_status="active"
    )
    await links.upsert_pending(
        guardian_user_id=parent_id,
        child_user_id=child_id,
        now=datetime.now(timezone.utc),
    )

    await service._start_guardian_onboarding(parent_phone)
    _phone, body, buttons = bot.sent_buttons[-1]
    assert str(buttons[0]["id"]).startswith("onboarding:authorize:")
    assert buttons[0]["title"] == "אישור"
    # Immutable, version-specific privacy policy URL in the message.
    assert "/guard/privacy/versions/" in body

    await links.authorize_guardian(
        guardian_user_id=parent_id,
        child_user_id=child_id,
        now=datetime.now(timezone.utc),
    )
    await service._start_guardian_onboarding(parent_phone)
    qr_buttons = bot.sent_buttons[-1][2]
    assert len(qr_buttons) == 1
    assert str(qr_buttons[0]["id"]).startswith(f"onboarding:show_qr:{child_id}")
    assert qr_buttons[0]["title"] == "הצג QR"
    assert any("אוריה" in text for _phone, text in bot.sent)


async def test_guardian_join_handles_legacy_persistent_statuses(fakes):
    service, bot, user_repo, _connection_repo, _green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=_connection_repo,
        provisioner=service._provisioner,
        green_client=_green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    pending_phone = "+972546610653"
    await user_repo.create_user(pending_phone, onboarding_status="pending")
    await service._start_guardian_onboarding(pending_phone)
    assert any("איך אפנה אליך" in text for _phone, text in bot.sent)

    active_phone = "+972546610654"
    await user_repo.create_user(
        active_phone, first_name="דנה", onboarding_status="failed"
    )
    await service._start_guardian_onboarding(active_phone)
    assert any("איש הקשר" in text for _phone, text in bot.sent)


async def test_parent_contact_validation_and_existing_link_reuse(fakes):
    service, bot, user_repo, _connection_repo, _green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=_connection_repo,
        provisioner=service._provisioner,
        green_client=_green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    parent_phone = "+972546610653"
    parent_id = await user_repo.create_user(
        parent_phone, first_name="דנה", onboarding_status="active"
    )
    ctx = await service.resolve_context(parent_phone)
    assert ctx is not None

    await service._create_child_from_contact(
        ctx, BotContact(phone="invalid", name="אוריה")
    )
    assert any("לא הצלחתי לזהות" in text for _phone, text in bot.sent)

    child_phone = "+972546610654"
    child_id = await user_repo.create_user(
        child_phone, first_name="אוריה", onboarding_status="active"
    )
    await links.upsert_active(
        guardian_user_id=parent_id,
        child_user_id=child_id,
        now=datetime.now(timezone.utc),
    )
    await _connection_repo.save(
        StoredConnection(
            user_id=child_id,
            ref=ConnectionRef(provider="green", provider_connection_id="child-inst"),
            credentials=ProviderCredentials(data=b"child-token"),
            webhook_token_hash=b"hash",
            status=ConnectionStatus.CONNECTED,
        )
    )
    await service._create_child_from_contact(
        ctx, BotContact(phone=child_phone, name="אוריה")
    )
    assert any("כבר מחובר" in text for _phone, text in bot.sent)


async def test_existing_guardian_click_to_chat_does_not_restart_or_rename(fakes):
    service, bot, user_repo, _connection_repo, _green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=_connection_repo,
        provisioner=service._provisioner,
        green_client=_green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    parent_phone = "+972546610653"
    parent_id = await user_repo.create_user(
        parent_phone, first_name="דנה", onboarding_status="active"
    )

    await service.handle_parent_event(
        BotEvent(
            event_id="join-again",
            user_phone=parent_phone,
            type=BotEventType.TEXT,
            text="היי, אני רוצה להצטרף לאקו גארד",
        )
    )
    parent = await user_repo.get_by_phone(parent_phone)
    assert parent is not None and parent[0] == parent_id and parent[2] == "דנה"
    assert any("איש הקשר" in text for _phone, text in bot.sent)


async def test_parent_registers_child_authorizes_and_activates(fakes):
    service, bot, user_repo, connection_repo, green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=service._provisioner,
        green_client=green_client,
        webhook_base_url="https://echo.example.com",
        poll_interval=0.01,
        poll_max_attempts=3,
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    parent_phone = "+972546610653"
    child_phone = "+972546610654"

    await service.handle_unknown_event(
        BotEvent(
            event_id="parent-identity",
            user_phone=parent_phone,
            type=BotEventType.TEXT,
            text="אני דנה אמא של אוריה",
        )
    )
    parent = await user_repo.get_by_phone(parent_phone)
    assert parent is not None and parent[1] == "active" and parent[2] == "דנה"

    await service.handle_parent_event(
        BotEvent(
            event_id="child-contact",
            user_phone=parent_phone,
            type=BotEventType.CONTACT,
            contact=BotContact(phone=child_phone, name="אוריה"),
        )
    )
    parent_id = parent[0]
    pending = await links.get_pending_for_guardian(parent_id)
    assert len(pending) == 1
    assert len(bot.sent_buttons) >= 1

    await _click_authorize(service, bot, parent_phone)
    pending = await links.get_pending_for_guardian(parent_id)
    assert pending[0].guardian_authorized_at is not None
    await _click_authorize(service, bot, parent_phone)

    await service.handle_parent_event(
        BotEvent(
            event_id="join-after-auth",
            user_phone=parent_phone,
            type=BotEventType.TEXT,
            text="היי, אני רוצה להצטרף לאקו גארד",
        )
    )
    child = await user_repo.get_by_phone(child_phone)
    assert child is not None
    qr_buttons = bot.sent_buttons[-1][2]
    assert len(qr_buttons) == 1
    assert str(qr_buttons[0]["id"]) == f"onboarding:show_qr:{child[0]}"
    assert qr_buttons[0]["title"] == "הצג QR"

    green_client.set_state_sequence(["notAuthorized", "authorized"])
    green_client.account_phone = child_phone
    await service.handle_onboarding_show_qr(parent_phone)
    await asyncio.sleep(0.1)
    await service.handle_onboarding_show_qr(parent_phone)
    await asyncio.sleep(0.2)

    child = await user_repo.get_by_phone(child_phone)
    assert child is not None
    active = await links.get_active_for_pair(
        guardian_user_id=parent_id, child_user_id=child[0]
    )
    assert active is not None
    assert bot.sent_images
    instruction_event = next(
        index
        for index, (_kind, text) in enumerate(bot.events)
        if "מכשירים מקושרים" in text
    )
    qr_event = next(
        index for index, (kind, _text) in enumerate(bot.events) if kind == "image"
    )
    assert instruction_event < qr_event
    assert any("Guard פעיל" in text for _phone, text in bot.sent)


async def test_parent_contact_name_fallback_and_reauthorization(fakes):
    service, bot, user_repo, _connection_repo, _green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=_connection_repo,
        provisioner=service._provisioner,
        green_client=_green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    parent_phone = "+972546610653"
    child_phone = "+972546610655"
    await service.handle_unknown_event(
        BotEvent(
            event_id="parent",
            user_phone=parent_phone,
            type=BotEventType.TEXT,
            text="אני דנה אמא של אוריה",
        )
    )
    await service.handle_unknown_event(
        BotEvent(
            event_id="parent-again",
            user_phone=parent_phone,
            type=BotEventType.TEXT,
            text="אני דנה אמא של אוריה",
        )
    )
    parent = await user_repo.get_by_phone(parent_phone)
    assert parent is not None
    await service.handle_parent_event(
        BotEvent(
            event_id="nameless-child",
            user_phone=parent_phone,
            type=BotEventType.CONTACT,
            contact=BotContact(phone=child_phone, name=""),
        )
    )
    await service.handle_parent_event(
        BotEvent(
            event_id="child-name",
            user_phone=parent_phone,
            type=BotEventType.TEXT,
            text="אוריה",
        )
    )
    pending = await links.get_pending_for_guardian(parent[0])
    assert pending and pending[0].guardian_authorized_at is None
    await service.handle_onboarding_connect(parent_phone)
    await _click_authorize(service, bot, parent_phone)
    assert any("מכשירים מקושרים" in body for _phone, body in bot.sent)


async def test_parent_rejects_invalid_or_self_contact(fakes):
    service, bot, _user_repo, _connection_repo, _green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=_user_repo,
        connection_repo=_connection_repo,
        provisioner=service._provisioner,
        green_client=_green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    parent_phone = "+972546610653"
    await service.handle_unknown_event(
        BotEvent(
            event_id="parent",
            user_phone=parent_phone,
            type=BotEventType.TEXT,
            text="אני דנה אמא של אוריה",
        )
    )
    for event_id, child_phone in (("bad", "not-a-phone"), ("self", parent_phone)):
        await service.handle_parent_event(
            BotEvent(
                event_id=event_id,
                user_phone=parent_phone,
                type=BotEventType.CONTACT,
                contact=BotContact(phone=child_phone, name="אוריה"),
            )
        )
    assert sum("לא הצלחתי לזהות" in text for _phone, text in bot.sent) == 2


async def test_parent_asks_for_name_then_rejects_blank_name(fakes):
    service, bot, _user_repo, _connection_repo, _green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=_user_repo,
        connection_repo=_connection_repo,
        provisioner=service._provisioner,
        green_client=_green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    parent_phone = "+972546610653"
    await service.handle_unknown_event(
        BotEvent(
            event_id="parent",
            user_phone=parent_phone,
            type=BotEventType.TEXT,
            text="אני דנה אמא של אוריה",
        )
    )
    await service.handle_parent_event(
        BotEvent(
            event_id="contact",
            user_phone=parent_phone,
            type=BotEventType.CONTACT,
            contact=BotContact(phone="+972546610654", name=""),
        )
    )
    await service.handle_parent_event(
        BotEvent(
            event_id="blank-name",
            user_phone=parent_phone,
            type=BotEventType.TEXT,
            text="   ",
        )
    )
    assert any("איך קוראים" in text for _phone, text in bot.sent)
    assert any("צריך שם" in text for _phone, text in bot.sent)


async def test_existing_child_without_name_is_updated(fakes):
    service, bot, user_repo, connection_repo, green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=service._provisioner,
        green_client=green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    parent_phone = "+972546610653"
    child_phone = "+972546610654"
    await service.handle_unknown_event(
        BotEvent(
            event_id="parent",
            user_phone=parent_phone,
            type=BotEventType.TEXT,
            text="אני דנה אמא של אוריה",
        )
    )
    await user_repo.create_user(
        child_phone, first_name=None, onboarding_status="pending"
    )
    await service.handle_parent_event(
        BotEvent(
            event_id="contact",
            user_phone=parent_phone,
            type=BotEventType.CONTACT,
            contact=BotContact(phone=child_phone, name="אוריה"),
        )
    )
    child = await user_repo.get_by_phone(child_phone)
    assert child is not None and child[2] == "אוריה"
    assert bot.sent_buttons


async def test_authorize_without_pending_link_requests_contact(fakes):
    service, bot, _user_repo, _connection_repo, _green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=_user_repo,
        connection_repo=_connection_repo,
        provisioner=service._provisioner,
        green_client=_green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    phone = "+972546610653"
    await service.handle_unknown_event(
        BotEvent(
            event_id="parent",
            user_phone=phone,
            type=BotEventType.TEXT,
            text="אני דנה אמא של אוריה",
        )
    )
    # No consent presentation happened (no pending link) — a legacy button
    # click fails closed and requests the child contact instead.
    await service.handle_onboarding_authorize(phone, "evt-authorize")
    await service.handle_onboarding_connect(phone)
    assert sum("איש הקשר" in text for _phone, text in bot.sent) >= 2


async def test_child_activation_rejects_phone_mismatch(fakes):
    service, bot, user_repo, connection_repo, green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=service._provisioner,
        green_client=green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    parent_phone = "+972546610653"
    child_phone = "+972546610654"
    await service.handle_unknown_event(
        BotEvent(
            event_id="parent",
            user_phone=parent_phone,
            type=BotEventType.TEXT,
            text="אני דנה אמא של אוריה",
        )
    )
    await service.handle_parent_event(
        BotEvent(
            event_id="contact",
            user_phone=parent_phone,
            type=BotEventType.CONTACT,
            contact=BotContact(phone=child_phone, name="אוריה"),
        )
    )
    parent = await user_repo.get_by_phone(parent_phone)
    child = await user_repo.get_by_phone(child_phone)
    assert parent is not None and child is not None
    await _click_authorize(service, bot, parent_phone)
    await service._save_connection(
        child[0],
        ConnectionRef(provider="green", provider_connection_id="child-inst"),
        ProviderCredentials(data=b"child-token"),
        b"hash",
        ConnectionStatus.CONNECTED,
    )
    green_client.account_phone = "+972501111111"
    handled = await service._activate_child_connection(child[0])
    assert handled is True
    assert any("לא תואם" in text for _phone, text in bot.sent)
    assert (
        await links.get_active_for_pair(
            guardian_user_id=parent[0], child_user_id=child[0]
        )
        is None
    )


async def test_baileys_activation_uses_provider_phone(fakes):
    service, bot, user_repo, connection_repo, _green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    provisioner = AsyncMock()
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=provisioner,
        green_client=None,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    guardian = await user_repo.create_user(
        "+972546610653", first_name="Dana", onboarding_status="active"
    )
    child = await user_repo.create_user(
        "+972546610654", first_name="ללוש", onboarding_status="pending"
    )
    await links.upsert_pending(
        guardian_user_id=guardian, child_user_id=child, now=datetime.now(timezone.utc)
    )
    await links.authorize_guardian(
        guardian_user_id=guardian, child_user_id=child, now=datetime.now(timezone.utc)
    )
    await service._save_connection(
        child,
        ConnectionRef("baileys", "child-connection"),
        ProviderCredentials(data=b""),
        b"hash",
        ConnectionStatus.CONNECTED,
    )
    provisioner.get_status.return_value = ConnectionStatusSnapshot(
        status=ConnectionStatus.CONNECTED,
        phone_number="972546610654:0@s.whatsapp.net",
    )
    assert await service._activate_child_connection(child) is True
    assert any("Guard פעיל" in text for _phone, text in bot.sent)


async def test_prepare_baileys_connection_sends_provider_qr(fakes):
    service, bot, user_repo, connection_repo, _green_client = fakes
    provisioner = AsyncMock()
    provisioner.create_connection.return_value = CreatedConnection(
        ref=ConnectionRef("baileys", "prepared"),
        credentials=ProviderCredentials(data=b""),
    )
    provisioner.get_pairing_qr.return_value = PairingResult(
        outcome=PairingOutcome.QR_READY,
        qr=PairingQr(image_base64=base64.b64encode(b"qr").decode()),
    )
    provisioner.get_status.return_value = ConnectionStatusSnapshot(
        status=ConnectionStatus.PAIRING_REQUIRED,
        provider_raw_status="notAuthorized",
    )
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=provisioner,
        green_client=None,
        webhook_base_url="https://echo.example.com",
        poll_max_attempts=1,
    )
    service._wait_until_ready = AsyncMock(return_value=True)
    user_id = await user_repo.create_user(
        "+972546610653", first_name="Dana", onboarding_status="pending"
    )

    await service._prepare_instance(user_id, "+972546610653")
    await asyncio.sleep(0.01)

    assert bot.sent_images
    assert provisioner.get_pairing_qr.await_count == 1


async def test_baileys_qr_is_sent_only_after_explicit_show_action(fakes):
    service, bot, user_repo, connection_repo, _green_client = fakes
    provisioner = AsyncMock()
    provisioner.get_pairing_qr.return_value = PairingResult(
        outcome=PairingOutcome.QR_READY,
        qr=PairingQr(image_base64=base64.b64encode(b"qr").decode()),
    )
    provisioner.get_status.return_value = ConnectionStatusSnapshot(
        status=ConnectionStatus.PAIRING_REQUIRED,
        provider_raw_status="notAuthorized",
    )
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=provisioner,
        green_client=None,
        webhook_base_url="https://echo.example.com",
        poll_max_attempts=1,
    )
    user_id = await user_repo.create_user(
        "+972546610653", first_name="Dana", onboarding_status="pending"
    )
    await service._save_connection(
        user_id,
        ConnectionRef("baileys", "connection"),
        ProviderCredentials(data=b""),
        b"hash",
        ConnectionStatus.PAIRING_REQUIRED,
    )
    await service.show_pairing_qr(user_id, "+972546610653")
    await asyncio.sleep(0.01)
    assert len(bot.sent_images) == 1
    assert provisioner.get_pairing_qr.await_count == 1


def test_onboarding_phone_logging_and_correlation_fallback(monkeypatch):
    monkeypatch.setenv("ECHO_DEBUG_PHONE_LOGGING", "true")
    assert onboarding_module._phone_log_value("+972501234567") == "+972501234567"
    monkeypatch.setenv("ECHO_DEBUG_PHONE_LOGGING", "false")
    monkeypatch.setattr(
        onboarding_module,
        "correlation_id",
        lambda _value: (_ for _ in ()).throw(RuntimeError("not configured")),
    )
    assert onboarding_module._phone_log_value("+972501234567") == "hash:unavailable"


async def test_trace_funnel_adds_hashed_metadata(monkeypatch, fakes):
    service, _bot, _user_repo, _connection_repo, _green_client = fakes

    class _RunTree:
        def __init__(self) -> None:
            self.metadata: dict[str, str] = {}

        def add_metadata(self, metadata: dict[str, str]) -> None:
            self.metadata.update(metadata)

    run_tree = _RunTree()
    monkeypatch.setattr(onboarding_module, "get_current_run_tree", lambda: run_tree)
    service._trace_funnel_event("test", "user-id")
    await asyncio.sleep(0.01)
    assert "user_id_hash" in run_tree.metadata


async def test_guard_resume_and_parent_event_noop_edges(fakes):
    service, bot, user_repo, _connection_repo, _green_client = fakes
    assert (
        await service.handle_parent_event(
            BotEvent(
                event_id="no-links",
                user_phone="+972546610653",
                type=BotEventType.TEXT,
                text="hello",
            )
        )
        is False
    )
    links = InMemoryGuardianChildLinkRepository()
    linked = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=_connection_repo,
        provisioner=service._provisioner,
        green_client=_green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    await linked.handle_unknown_event(
        BotEvent(
            event_id="join",
            user_phone="+972546610653",
            type=BotEventType.TEXT,
            text="היי, אני רוצה להצטרף לאקו גארד",
        )
    )
    await linked._start_guardian_onboarding("+972546610653")
    assert any("איך קוראים לך" in text for _phone, text in bot.sent)

    parent = await user_repo.get_by_phone("+972546610653")
    assert parent is not None
    # No enrollment presented yet — a legacy authorize click fails closed
    # and requests the child contact.
    await linked.handle_onboarding_authorize("+972546610653", "evt-authorize")
    assert any("איש הקשר" in text for _phone, text in bot.sent)


async def test_onboarding_defensive_edges(fakes):
    service, bot, user_repo, _connection_repo, _green_client = fakes
    assert await service.resolve_context("not-a-phone") is None
    await service._start_guardian_onboarding("not-a-phone")
    with pytest.raises(RuntimeError, match="Green client is required"):
        OnboardingService(
            bot=bot,
            user_repo=user_repo,
            connection_repo=_connection_repo,
            provisioner=service._provisioner,
            green_client=None,
            webhook_base_url="https://echo.example.com",
        )._require_green_client()

    links = InMemoryGuardianChildLinkRepository()
    parent_id = await user_repo.create_user(
        "+972546610654", first_name="דנה", onboarding_status="active"
    )
    link = await links.upsert_pending(
        guardian_user_id=parent_id,
        child_user_id="missing-child",
        now=datetime.now(timezone.utc),
    )
    linked_service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=_connection_repo,
        provisioner=service._provisioner,
        green_client=_green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    await linked_service._send_guard_scan_instructions(link, "+972546610654")
    assert any("הילד/ה" in text for _phone, text in bot.sent)


async def test_parent_flow_ignores_events_without_guardian_state(fakes):
    service, _bot, _user_repo, _connection_repo, _green_client = fakes
    assert (
        await service.handle_parent_event(
            BotEvent(
                event_id="unknown",
                user_phone="+972546610653",
                type=BotEventType.TEXT,
                text="hello",
            )
        )
        is False
    )
    await service.handle_onboarding_authorize("not-a-phone")
    linked_service = OnboardingService(
        bot=_bot,
        user_repo=_user_repo,
        connection_repo=_connection_repo,
        provisioner=service._provisioner,
        green_client=_green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=InMemoryGuardianChildLinkRepository(),
    )
    await linked_service.handle_onboarding_authorize("not-a-phone")
    await service._register_guardian("+972546610653", "Dana")
    assert (
        await service.handle_parent_event(
            BotEvent(
                event_id="no-pending",
                user_phone="+972546610653",
                type=BotEventType.TEXT,
                text="hello",
            )
        )
        is False
    )
    assert await service._pending_for_guardian("missing") is None
    await service._register_guardian("invalid", "Dana")
    ctx = OnboardingContext("guardian", "+972546610653", "active", "Dana", None)
    await service._create_child_from_contact(
        ctx, BotContact(phone="not-a-phone", name="Child")
    )
    await service._create_child_from_contact(
        ctx, BotContact(phone="+972546610654", name="Child")
    )


async def test_child_activation_without_connection_is_not_ready(fakes):
    service, _bot, user_repo, _connection_repo, _green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=_bot,
        user_repo=user_repo,
        connection_repo=_connection_repo,
        provisioner=service._provisioner,
        green_client=_green_client,
        webhook_base_url="https://echo.example.com",
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    guardian = await user_repo.create_user(
        "+972546610653", first_name="Dana", onboarding_status="active"
    )
    child = await user_repo.create_user(
        "+972546610654", first_name="אוריה", onboarding_status="pending"
    )
    await links.upsert_pending(
        guardian_user_id=guardian, child_user_id=child, now=datetime.now(timezone.utc)
    )
    await links.authorize_guardian(
        guardian_user_id=guardian, child_user_id=child, now=datetime.now(timezone.utc)
    )
    assert await service._activate_child_connection(child) is False


async def test_require_green_client_raises_when_missing(fakes):
    _service, bot, user_repo, connection_repo, _green_client = fakes
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=_service._provisioner,
        green_client=None,
        webhook_base_url="https://echo.example.com",
    )
    with pytest.raises(RuntimeError, match="Green client is required"):
        service._require_green_client()


async def test_unknown_user_starts_onboarding(fakes):
    """Unknown user consents → user created (pending), name prompt sent."""
    service, bot, user_repo, _conn_repo, green_client = fakes

    await service.start_onboarding("+972546610653")

    # User created with pending status, no name yet.
    user = await user_repo.get_by_phone("+972546610653")
    assert user is not None
    _user_id, onboarding, name = user
    assert onboarding == "pending"
    assert name is None

    # No OTP requested yet (provisioning starts after name).
    assert len(green_client.otp_calls) == 0

    # Bot sent the name prompt.
    assert len(bot.sent) == 1
    _phone, prompt = bot.sent[0]
    assert "איך אפנה" in prompt


async def test_name_response_sends_connect_button(fakes):
    """After sending name, [חבר אותי] button is sent (no auto-provisioning)."""
    service, bot, user_repo, _conn_repo, green_client = fakes

    await service.start_onboarding("+972546610653")
    handled = await service.handle_name_response("+972546610653", "Dana")
    assert handled is True

    # Name stored, status pending (NOT active — no auto-provisioning).
    user = await user_repo.get_by_phone("+972546610653")
    assert user is not None
    _user_id, onboarding, name = user
    assert onboarding == "pending"
    assert name == "Dana"

    # No OTP requested, no QR sent (no provisioning started).
    assert len(green_client.otp_calls) == 0
    assert len(bot.sent_images) == 0

    # Bot sent: 1) name prompt. Then a buttons message with [חבר אותי].
    assert len(bot.sent) == 1
    assert len(bot.sent_buttons) == 1
    _phone, body, buttons = bot.sent_buttons[0]
    assert "Dana" in body
    assert any(b["id"] == "onboarding:connect" for b in buttons)


async def test_connect_click_pool_miss_creates_instance(fakes):
    """Pool miss: [חבר אותי] → "preparing" → background creates → [הצג QR]."""
    service, bot, user_repo, _conn_repo, green_client = fakes

    # Pool is None (default fixture) → always pool miss.
    green_client.set_state_sequence(["notAuthorized", "authorized"])

    await service.start_onboarding("+972546610653")
    await service.handle_name_response("+972546610653", "Dana")

    # User clicks [חבר אותי].
    await service.handle_onboarding_connect("+972546610653")
    # Background task runs createInstance + ready poll.
    await asyncio.sleep(0.2)

    # Connection saved as PROVISIONING then PAIRING_REQUIRED.
    user = await user_repo.get_by_phone("+972546610653")
    assert user is not None
    _uid, onboarding, _name = user
    assert onboarding == "pending"  # not active until authorized

    # Bot sent "preparing" text + "ready" button (no QR yet).
    preparing_msgs = [m for _p, m in bot.sent if "מכין" in m]
    assert len(preparing_msgs) == 1
    ready_buttons = [
        (p, b, btns)
        for p, b, btns in bot.sent_buttons
        if any(x["id"] == "onboarding:show_qr" for x in btns)
    ]
    assert len(ready_buttons) == 1
    assert len(bot.sent_images) == 0  # no QR sent yet

    # User clicks [הצג QR].
    await service.handle_onboarding_show_qr("+972546610653")
    await asyncio.sleep(0.2)

    # QR image sent.
    assert len(bot.sent_images) == 1
    # User becomes active (authorized).
    user = await user_repo.get_by_phone("+972546610653")
    assert user[1] == "active"


async def test_name_response_pool_hit_sends_qr_immediately(fakes):
    """Pool hit on name response: QR sent immediately (no connect button)."""
    from echo_v2.persistence.green_instance_pool import (
        InMemoryGreenInstancePoolRepository,
    )
    from echo_v2.services.green_instance_pool import GreenInstancePool

    service, bot, user_repo, connection_repo, green_client = fakes

    # Build a pool with one available instance.
    pool_repo = InMemoryGreenInstancePoolRepository()
    pool = GreenInstancePool(
        provisioner=service._provisioner,
        green_client=green_client,
        repo=pool_repo,
        connection_repo=connection_repo,
        webhook_base_url="https://echo.example.com",
        target_size=1,
        ready_poll_interval=0.01,
        ready_max_attempts=3,
    )
    # Manually create an available pool row.
    row_id = await pool_repo.reserve_creation_slot(1)
    assert row_id is not None
    await pool_repo.mark_created(
        row_id,
        ConnectionRef(provider="green", provider_connection_id="pool-inst-1"),
        ProviderCredentials(data=b"pool-token-1"),
        b"fake-hash",
    )
    await pool_repo.mark_available(row_id)

    # Reconstruct service with pool.
    service_with_pool = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=service._provisioner,
        green_client=green_client,
        webhook_base_url="https://echo.example.com",
        poll_interval=0.01,
        poll_max_attempts=3,
        pool=pool,
    )

    green_client.set_default_state("authorized")
    green_client.set_state_sequence([])

    await service_with_pool.start_onboarding("+972546610653")
    await service_with_pool.handle_name_response("+972546610653", "Dana")
    await asyncio.sleep(0.3)

    # QR sent immediately on name response (pool hit) — no connect button.
    assert len(bot.sent_images) == 1
    # No connect button sent (pool hit skips it).
    connect_buttons = [
        (p, b, btns)
        for p, b, btns in bot.sent_buttons
        if any(x["id"] == "onboarding:connect" for x in btns)
    ]
    assert len(connect_buttons) == 0
    # No "preparing" message.
    preparing_msgs = [m for _p, m in bot.sent if "מכין" in m]
    assert len(preparing_msgs) == 0
    # User becomes active (authorized).
    user = await user_repo.get_by_phone("+972546610653")
    assert user[1] == "active"
    # Pool row finalized (deleted).
    available = await pool_repo.get_by_state("available")
    assert len(available) == 0
    # Clean up the refill task.
    await pool.aclose()


async def test_double_click_connect_pool_miss_creates_once(fakes):
    """Double-click [חבר אותי] + pool miss → createInstance called once."""
    service, bot, _user_repo, _conn_repo, green_client = fakes

    green_client.set_state_sequence(["notAuthorized"] * 10)

    await service.start_onboarding("+972546610653")
    await service.handle_name_response("+972546610653", "Dana")

    # First click starts preparation.
    await service.handle_onboarding_connect("+972546610653")
    # Second click immediately after — should see "still preparing".
    await service.handle_onboarding_connect("+972546610653")
    await asyncio.sleep(0.2)

    # Only one "preparing" message (second click sends "still preparing").
    preparing_msgs = [m for _p, m in bot.sent if "מכין חיבור" in m]
    assert len(preparing_msgs) == 1
    still_msgs = [m for _p, m in bot.sent if "עדיין מכין" in m]
    assert len(still_msgs) == 1


async def test_connect_click_no_name_reasks_name(fakes):
    """[חבר אותי] from a user with no name → re-asks for name."""
    service, bot, _user_repo, _conn_repo, _green_client = fakes

    # Create user with no name.
    await service.start_onboarding("+972546610653")
    # Don't send name — click connect directly (stale/forged callback).
    await service.handle_onboarding_connect("+972546610653")

    # Name prompt re-sent.
    assert len(bot.sent) >= 2
    _phone, prompt = bot.sent[-1]
    assert "איך אפנה" in prompt


async def test_start_onboarding_pending_with_name_no_connection_sends_button(fakes):
    """Re-entry: pending + name + no connection → [חבר אותי] button (no QR)."""
    service, bot, _user_repo, _conn_repo, _green_client = fakes

    await service.start_onboarding("+972546610653")
    await service.handle_name_response("+972546610653", "Dana")

    bot.sent_buttons.clear()
    bot.sent.clear()

    # Re-enter onboarding.
    await service.start_onboarding("+972546610653")

    # Button sent, no QR.
    assert len(bot.sent_images) == 0
    assert len(bot.sent_buttons) == 1
    _phone, _body, buttons = bot.sent_buttons[0]
    assert any(b["id"] == "onboarding:connect" for b in buttons)


async def test_pending_user_resends_name_prompt(fakes):
    """Already-pending user with no name → re-ask for name."""
    service, bot, _user_repo, _conn_repo, green_client = fakes

    # First consent → creates user, asks name.
    await service.start_onboarding("+972546610653")
    assert len(bot.sent) == 1

    # Second start_onboarding (e.g. user taps button again) → re-ask name.
    await service.start_onboarding("+972546610653")
    assert len(bot.sent) == 2
    _phone, prompt = bot.sent[1]
    assert "איך אפנה" in prompt

    # No OTP requested (no name yet, no provisioning).
    assert len(green_client.otp_calls) == 0


async def test_active_user_skipped(fakes):
    """Already-active user sends a message → onboarding does not start."""
    service, bot, user_repo, _conn_repo, green_client = fakes

    # Create a user that's already active.
    user_id = await user_repo.create_user(
        "+972546610653",
        onboarding_status="active",
        first_name="Dana",
    )
    await user_repo.update_onboarding_status(user_id, "active")

    await service.start_onboarding("+972546610653")

    # No OTP requested, no message sent.
    assert len(green_client.otp_calls) == 0
    assert len(bot.sent) == 0


async def test_connection_established_sends_welcome(fakes):
    """Connection established → welcome message sent, status=active."""
    service, bot, user_repo, _conn_repo, _green_client = fakes

    # Set up: user pending with name.
    user_id = await user_repo.create_user("+972546610653", first_name="Dana")
    await user_repo.update_first_name(user_id, "Dana")

    await service.handle_connection_established(user_id, "+972546610653")

    # Status updated to active.
    user = await user_repo.get_by_phone("+972546610653")
    assert user[1] == "active"

    # Welcome sent.
    assert len(bot.sent) == 1
    _phone, welcome = bot.sent[0]
    assert "היי" in welcome
    assert "Dana" in welcome
    assert "Echo" in welcome


async def test_connection_established_uses_default_name(fakes):
    """If no name stored, welcome uses the default name."""
    service, bot, user_repo, _conn_repo, _green_client = fakes

    user_id = await user_repo.create_user("+972546610653")

    await service.handle_connection_established(user_id, "+972546610653")

    user = await user_repo.get_by_phone("+972546610653")
    assert user[1] == "active"
    assert len(bot.sent) == 1
    _phone, welcome = bot.sent[0]
    assert "חבר" in welcome  # default name


async def test_name_response_ignored_if_already_has_name(fakes):
    """Name response is ignored if user already has a name (provisioning)."""
    service, _bot, user_repo, _conn_repo, _green_client = fakes

    await service.start_onboarding("+972546610653")
    handled = await service.handle_name_response("+972546610653", "Dana")
    assert handled is True

    # Second name response — already has a name.
    handled = await service.handle_name_response("+972546610653", "Roni")
    assert handled is False

    # Name unchanged.
    user = await user_repo.get_by_phone("+972546610653")
    assert user[2] == "Dana"


async def test_name_response_ignored_if_not_pending(fakes):
    """Name response is ignored if onboarding is active."""
    service, _bot, user_repo, _conn_repo, _green_client = fakes

    user_id = await user_repo.create_user(
        "+972546610653", onboarding_status="active", first_name="Dana"
    )
    await user_repo.update_onboarding_status(user_id, "active")

    handled = await service.handle_name_response("+972546610653", "Roni")
    assert handled is False


async def test_is_onboarding_true_for_pending(fakes):
    """is_onboarding returns True for pending users."""
    service, _bot, _user_repo, _conn_repo, _green_client = fakes

    await service.start_onboarding("+972546610653")
    assert await service.is_onboarding("+972546610653") is True


async def test_is_onboarding_false_for_active(fakes):
    """is_onboarding returns False for active users."""
    service, _bot, user_repo, _conn_repo, _green_client = fakes

    user_id = await user_repo.create_user("+972546610653", onboarding_status="active")
    await user_repo.update_onboarding_status(user_id, "active")

    assert await service.is_onboarding("+972546610653") is False


async def test_is_onboarding_false_for_unknown(fakes):
    """is_onboarding returns False for unknown users."""
    service, _bot, _user_repo, _conn_repo, _green_client = fakes

    assert await service.is_onboarding("+972546610653") is False


async def test_resend_request_sends_new_otp(fakes):
    """User sends 'קוד' while pending with a connection → re-sends OTP (fallback)."""
    service, bot, _user_repo, _conn_repo, green_client = fakes

    # Full flow: consent → name → connect click → show_qr click → QR sent.
    green_client.set_state_sequence(["notAuthorized", "authorized"])
    await service.start_onboarding("+972546610653")
    await service.handle_name_response("+972546610653", "Dana")
    await service.handle_onboarding_connect("+972546610653")
    await asyncio.sleep(0.2)
    # Pool miss: instance ready, [הצג QR] button sent (no QR yet).
    assert len(bot.sent_images) == 0
    # Click [הצג QR] to get QR.
    await service.handle_onboarding_show_qr("+972546610653")
    await asyncio.sleep(0.2)
    # Default path sends QR, not OTP.
    assert len(green_client.otp_calls) == 0
    assert len(bot.sent_images) == 1

    # Resend OTP via 'קוד' command.
    await service.handle_resend_request("+972546610653")
    await asyncio.sleep(0.1)
    assert len(green_client.otp_calls) == 1

    # Last text message is the re-sent OTP.
    _phone, message = bot.sent[-1]
    assert "87654321" in message


async def test_handle_onboarding_qr_resends_qr(fakes):
    """User sends 'qr' while pending with a connection → re-sends QR image."""
    service, bot, _user_repo, _conn_repo, green_client = fakes

    # Full flow: consent → name → connect → show_qr → QR sent.
    green_client.set_state_sequence(["notAuthorized", "authorized"])
    await service.start_onboarding("+972546610653")
    await service.handle_name_response("+972546610653", "Dana")
    await service.handle_onboarding_connect("+972546610653")
    await asyncio.sleep(0.2)
    await service.handle_onboarding_show_qr("+972546610653")
    await asyncio.sleep(0.2)
    assert len(bot.sent_images) == 1

    # Re-send QR via 'qr' command.
    handled = await service.handle_onboarding_qr("+972546610653")
    assert handled is True
    await asyncio.sleep(0.1)

    # Second QR image sent.
    assert len(bot.sent_images) == 2
    # No OTP requested (QR path).
    assert len(green_client.otp_calls) == 0


async def test_connection_established_by_id(fakes):
    """handle_connection_established_by_id resolves phone and sends welcome."""
    service, bot, user_repo, _conn_repo, _green_client = fakes

    user_id = await user_repo.create_user("+972546610653", first_name="Dana")
    await user_repo.update_first_name(user_id, "Dana")

    await service.handle_connection_established_by_id(user_id)

    user = await user_repo.get_by_phone("+972546610653")
    assert user[1] == "active"
    assert len(bot.sent) == 1


async def test_invalid_phone_ignored(fakes):
    """Invalid phone number is ignored gracefully."""
    service, bot, _user_repo, _conn_repo, green_client = fakes

    await service.start_onboarding("not-a-phone")

    assert len(green_client.otp_calls) == 0
    assert len(bot.sent) == 0


async def test_instance_not_ready_sends_failure(fakes):
    """If instance never becomes ready (stuck in 'starting'), user gets failure."""
    service, bot, user_repo, _conn_repo, green_client = fakes

    # Simulate instance stuck in "starting" — never reaches notAuthorized/authorized.
    green_client.set_state_sequence(["starting"] * 30)

    await service.start_onboarding("+972546610653")
    await service.handle_name_response("+972546610653", "Dana")
    await service.handle_onboarding_connect("+972546610653")
    # poll_interval=0.01, poll_max_attempts=3 → ~0.03s before timeout
    await asyncio.sleep(0.5)

    user = await user_repo.get_by_phone("+972546610653")
    assert user is not None
    assert user[1] == "failed"

    # Bot sent: 1) name prompt 2) "preparing" 3) failure message.
    assert len(bot.sent) == 3
    _phone, failure_msg = bot.sent[2]
    assert "מצטער" in failure_msg
    assert len(green_client.otp_calls) == 0


async def test_instance_starting_then_not_authorized(fakes):
    """Instance goes through 'starting' before 'notAuthorized' — QR sent on click."""
    service, bot, _user_repo, _conn_repo, green_client = fakes

    # Simulate: starting → notAuthorized (ready for QR), then times out.
    green_client.set_state_sequence(["starting", "notAuthorized"])

    await service.start_onboarding("+972546610653")
    await service.handle_name_response("+972546610653", "Dana")
    await service.handle_onboarding_connect("+972546610653")
    await asyncio.sleep(0.3)

    # No OTP requested, no QR yet (pool miss: [הצג QR] button sent).
    assert len(green_client.otp_calls) == 0
    assert len(bot.sent_images) == 0
    ready_buttons = [
        (p, b, btns)
        for p, b, btns in bot.sent_buttons
        if any(x["id"] == "onboarding:show_qr" for x in btns)
    ]
    assert len(ready_buttons) == 1

    # User clicks [הצג QR] → QR sent + poll.
    await service.handle_onboarding_show_qr("+972546610653")
    await asyncio.sleep(0.3)

    # QR image sent after click.
    assert len(bot.sent_images) == 1
    # Bot sent text: 1) name prompt 2) "preparing" 3) timeout.
    assert len(bot.sent) == 3
    _phone, timeout = bot.sent[2]
    assert "לא התחברת בזמן" in timeout


async def test_poll_until_authorized_completes_onboarding(fakes):
    """Poll finds 'authorized' → user becomes active, welcome sent."""
    service, bot, user_repo, _conn_repo, green_client = fakes

    user_id = await user_repo.create_user("+972546610653", first_name="Dana")
    await user_repo.update_first_name(user_id, "Dana")

    green_client.set_state_sequence(["authorized"])

    await service._poll_until_authorized(user_id, "+972546610653", "inst-1", "token-1")

    user = await user_repo.get_by_phone("+972546610653")
    assert user[1] == "active"
    assert len(bot.sent) == 1
    _phone, welcome = bot.sent[0]
    assert "היי" in welcome


async def test_poll_until_authorized_times_out(fakes):
    """Poll sees notAuthorized but never 'authorized' → times out, user stays pending.

    If the instance became ready (QR sent) but the user never authorized,
    the user remains ``pending`` so they can retry via 'qr' or 'קוד'.
    """
    service, bot, user_repo, _conn_repo, green_client = fakes

    user_id = await user_repo.create_user("+972546610653", first_name="Dana")

    # Always returns notAuthorized (instance ready, QR sent, but never authorized).
    green_client.set_state_sequence(["notAuthorized"] * 30)

    await service._poll_until_authorized(user_id, "+972546610653", "inst-1", "token-1")

    # User remains pending (can retry via 'qr' or 'קוד').
    user = await user_repo.get_by_phone("+972546610653")
    assert user[1] == "pending"
    # QR image sent + timeout text message.
    assert len(bot.sent_images) == 1
    assert len(bot.sent) == 1
    _phone, msg = bot.sent[0]
    assert "לא התחברת בזמן" in msg
    assert "קוד" in msg


async def test_resolve_context_returns_none_for_unknown(fakes):
    """resolve_context returns None for unknown phone."""
    service, _bot, _user_repo, _conn_repo, _green_client = fakes

    ctx = await service.resolve_context("+972546610653")
    assert ctx is None


async def test_resolve_context_returns_typed_context(fakes):
    """resolve_context returns a typed OnboardingContext for known users."""
    service, _bot, user_repo, _conn_repo, _green_client = fakes

    user_id = await user_repo.create_user("+972546610653", first_name="Dana")

    ctx = await service.resolve_context("+972546610653")
    assert ctx is not None
    assert ctx.user_id == user_id
    assert ctx.phone == "+972546610653"
    assert ctx.onboarding_status == "pending"
    assert ctx.first_name == "Dana"
    assert ctx.connection is None


async def test_qr_fetch_failure_falls_back_to_otp(fakes):
    """If QR fetch fails, onboarding falls back to OTP."""
    service, bot, _user_repo, _conn_repo, green_client = fakes

    # QR fetch will fail.
    green_client.qr_should_fail = True
    # Instance becomes ready then authorized.
    green_client.set_state_sequence(["notAuthorized", "authorized"])

    await service.start_onboarding("+972546610653")
    await service.handle_name_response("+972546610653", "Dana")
    await service.handle_onboarding_connect("+972546610653")
    await asyncio.sleep(0.2)
    # Pool miss: instance ready, [הצג QR] button sent.
    await service.handle_onboarding_show_qr("+972546610653")
    await asyncio.sleep(0.2)

    # No QR image sent (fetch failed).
    assert len(bot.sent_images) == 0
    # OTP fallback was used.
    assert len(green_client.otp_calls) == 1
    # OTP instructions + fallback notice sent.
    # bot.sent: 1) name prompt 2) "preparing" 3) fallback notice 4) OTP msg
    _phone, fallback_notice = bot.sent[2]
    assert "קוד טלפון" in fallback_notice or "QR" in fallback_notice
    _phone, otp_msg = bot.sent[3]
    assert "87654321" in otp_msg
    assert "הקוד שלך" in otp_msg


async def test_qr_send_image_failure_falls_back_to_otp(fakes):
    """If bot.send_image fails, onboarding falls back to OTP."""
    service, bot, _user_repo, _conn_repo, green_client = fakes

    # send_image will fail.
    bot.send_image_should_fail = True
    # Instance becomes ready then authorized.
    green_client.set_state_sequence(["notAuthorized", "authorized"])

    await service.start_onboarding("+972546610653")
    await service.handle_name_response("+972546610653", "Dana")
    await service.handle_onboarding_connect("+972546610653")
    await asyncio.sleep(0.2)
    await service.handle_onboarding_show_qr("+972546610653")
    await asyncio.sleep(0.2)

    # No QR image sent (send failed).
    assert len(bot.sent_images) == 0
    # OTP fallback was used.
    assert len(green_client.otp_calls) == 1
    # OTP instructions sent (before the welcome).
    otp_msgs = [msg for _p, msg in bot.sent if "87654321" in msg]
    assert len(otp_msgs) == 1
    assert "הקוד שלך" in otp_msgs[0]


async def test_qr_already_authorized_completes_onboarding(fakes):
    """If QR returns ALREADY_AUTHORIZED, onboarding completes immediately."""
    service, bot, user_repo, _conn_repo, green_client = fakes

    # QR returns alreadyLogged → ALREADY_AUTHORIZED.
    green_client.qr_response = {"type": "alreadyLogged"}
    # Instance is notAuthorized (triggers QR fetch) then authorized.
    green_client.set_state_sequence(["notAuthorized", "authorized"])

    user_id = await user_repo.create_user("+972546610653", first_name="Dana")
    await user_repo.update_first_name(user_id, "Dana")

    await service._poll_until_authorized(user_id, "+972546610653", "inst-1", "token-1")

    # No QR image sent, no OTP requested.
    assert len(bot.sent_images) == 0
    assert len(green_client.otp_calls) == 0
    # Welcome sent (onboarding completed via ALREADY_AUTHORIZED).
    assert len(bot.sent) >= 1
    _phone, welcome = bot.sent[0]
    assert "היי" in welcome


# --- Multi-guardian onboarding shortcut tests ------------------------------


async def _setup_two_guardians(fakes):
    """Set up two guardians and one child with a pending link for guardian-a."""
    service, bot, user_repo, connection_repo, green_client = fakes
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=service._provisioner,
        green_client=green_client,
        webhook_base_url="https://echo.example.com",
        poll_interval=0.01,
        poll_max_attempts=3,
        guardian_child_links=links,
        guardian_consents=InMemoryGuardianConsentRepository(links=links),
    )
    guardian_a_phone = "+972546610653"
    guardian_b_phone = "+972546610660"
    child_phone = "+972546610654"
    guardian_a_id = await user_repo.create_user(
        guardian_a_phone, first_name="Dana", onboarding_status="active"
    )
    guardian_b_id = await user_repo.create_user(
        guardian_b_phone, first_name="Moshe", onboarding_status="active"
    )
    child_id = await user_repo.create_user(
        child_phone, first_name="Uri", onboarding_status="active"
    )
    return (
        service,
        bot,
        user_repo,
        connection_repo,
        green_client,
        links,
        {
            "guardian_a_phone": guardian_a_phone,
            "guardian_b_phone": guardian_b_phone,
            "child_phone": child_phone,
            "guardian_a_id": guardian_a_id,
            "guardian_b_id": guardian_b_id,
            "child_id": child_id,
        },
    )


async def test_second_guardian_authorizes_skips_qr_when_child_connected(fakes):
    """Scenario: child already connected, second guardian authorizes → activated immediately, no QR."""
    (
        service,
        bot,
        _user_repo,
        connection_repo,
        green_client,
        links,
        ids,
    ) = await _setup_two_guardians(fakes)

    # Guardian-a already has an active link (child was connected through them).
    await links.upsert_active(
        guardian_user_id=ids["guardian_a_id"],
        child_user_id=ids["child_id"],
        now=datetime.now(timezone.utc),
    )
    # Child's WhatsApp is already connected.
    await connection_repo.save(
        StoredConnection(
            user_id=ids["child_id"],
            ref=ConnectionRef(provider="green", provider_connection_id="child-inst"),
            credentials=ProviderCredentials(data=b"child-token"),
            webhook_token_hash=b"hash",
            status=ConnectionStatus.CONNECTED,
        )
    )
    green_client.account_phone = ids["child_phone"]

    # Guardian-b sends child contact → pending link created.
    await service.handle_parent_event(
        BotEvent(
            event_id="contact",
            user_phone=ids["guardian_b_phone"],
            type=BotEventType.CONTACT,
            contact=BotContact(phone=ids["child_phone"], name="Uri"),
        )
    )
    pending_b = await links.get_pending_for_guardian(ids["guardian_b_id"])
    assert len(pending_b) == 1

    # Guardian-b authorizes → should skip QR and activate immediately.
    await _click_authorize(service, bot, ids["guardian_b_phone"])

    # Guardian-b's link is now active.
    active_b = await links.get_active_for_pair(
        guardian_user_id=ids["guardian_b_id"], child_user_id=ids["child_id"]
    )
    assert active_b is not None
    # Guardian-b received success message.
    assert any(
        "Guard פעיל" in text
        for phone, text in bot.sent
        if phone == ids["guardian_b_phone"]
    )
    # No QR scan instructions sent to guardian-b.
    assert not any(
        "מכשירים מקושרים" in text
        for phone, text in bot.sent
        if phone == ids["guardian_b_phone"]
    )
    # No QR button sent to guardian-b.
    assert not any(
        phone == ids["guardian_b_phone"]
        and any(str(b["id"]).startswith("onboarding:show_qr:") for b in buttons)
        for phone, _body, buttons in bot.sent_buttons
    )


async def test_second_guardian_authorizes_shows_preparing_when_child_provisioning(
    fakes,
):
    """Scenario: child connection is PROVISIONING, second guardian gets 'still preparing'."""
    (
        service,
        bot,
        _user_repo,
        connection_repo,
        _green_client,
        links,
        ids,
    ) = await _setup_two_guardians(fakes)

    # Guardian-b sends child contact → pending link.
    await service.handle_parent_event(
        BotEvent(
            event_id="contact",
            user_phone=ids["guardian_b_phone"],
            type=BotEventType.CONTACT,
            contact=BotContact(phone=ids["child_phone"], name="Uri"),
        )
    )

    # Child's connection is PROVISIONING (guardian-a started but not finished).
    await connection_repo.save(
        StoredConnection(
            user_id=ids["child_id"],
            ref=ConnectionRef(provider="green", provider_connection_id="child-inst"),
            credentials=ProviderCredentials(data=b"child-token"),
            webhook_token_hash=b"hash",
            status=ConnectionStatus.PROVISIONING,
        )
    )

    # Guardian-b authorizes → should get "still preparing", not QR.
    await _click_authorize(service, bot, ids["guardian_b_phone"])

    # Guardian-b's link is still pending (not activated).
    active_b = await links.get_active_for_pair(
        guardian_user_id=ids["guardian_b_id"], child_user_id=ids["child_id"]
    )
    assert active_b is None
    # Guardian-b received "still preparing" message.
    assert any(
        "בהכנה" in text and phone == ids["guardian_b_phone"] for phone, text in bot.sent
    )
    # No QR scan instructions.
    assert not any(
        "מכשירים מקושרים" in text
        for phone, text in bot.sent
        if phone == ids["guardian_b_phone"]
    )


async def test_second_guardian_authorizes_shows_qr_when_no_child_connection(fakes):
    """Scenario: no child connection exists, second guardian gets QR flow (existing behavior)."""
    (
        service,
        bot,
        _user_repo,
        _connection_repo,
        _green_client,
        links,
        ids,
    ) = await _setup_two_guardians(fakes)

    # Guardian-b sends child contact → pending link.
    await service.handle_parent_event(
        BotEvent(
            event_id="contact",
            user_phone=ids["guardian_b_phone"],
            type=BotEventType.CONTACT,
            contact=BotContact(phone=ids["child_phone"], name="Uri"),
        )
    )

    # No connection exists for the child.
    await _click_authorize(service, bot, ids["guardian_b_phone"])

    # Guardian-b's link is still pending.
    active_b = await links.get_active_for_pair(
        guardian_user_id=ids["guardian_b_id"], child_user_id=ids["child_id"]
    )
    assert active_b is None
    # Guardian-b received QR scan instructions.
    assert any(
        "מכשירים מקושרים" in text and phone == ids["guardian_b_phone"]
        for phone, text in bot.sent
    )
    # Guardian-b received QR button (bound to the enrolled child).
    assert any(
        phone == ids["guardian_b_phone"]
        and any(
            str(b["id"]) == f"onboarding:show_qr:{ids['child_id']}" for b in buttons
        )
        for phone, _body, buttons in bot.sent_buttons
    )


async def test_second_guardian_authorizes_gets_phone_mismatch_when_connected_wrong_phone(
    fakes,
):
    """Scenario: child connected but phone doesn't match → second guardian gets mismatch."""
    (
        service,
        bot,
        _user_repo,
        connection_repo,
        green_client,
        links,
        ids,
    ) = await _setup_two_guardians(fakes)

    # Guardian-b sends child contact → pending link.
    await service.handle_parent_event(
        BotEvent(
            event_id="contact",
            user_phone=ids["guardian_b_phone"],
            type=BotEventType.CONTACT,
            contact=BotContact(phone=ids["child_phone"], name="Uri"),
        )
    )

    # Child's connection is CONNECTED but with a different phone.
    await connection_repo.save(
        StoredConnection(
            user_id=ids["child_id"],
            ref=ConnectionRef(provider="green", provider_connection_id="child-inst"),
            credentials=ProviderCredentials(data=b"child-token"),
            webhook_token_hash=b"hash",
            status=ConnectionStatus.CONNECTED,
        )
    )
    green_client.account_phone = "+972501111111"  # Different from child_phone

    # Guardian-b authorizes → _activate_child_connection detects mismatch.
    await _click_authorize(service, bot, ids["guardian_b_phone"])

    # Guardian-b's link is NOT activated.
    active_b = await links.get_active_for_pair(
        guardian_user_id=ids["guardian_b_id"], child_user_id=ids["child_id"]
    )
    assert active_b is None
    # Guardian-b received phone mismatch message.
    assert any(
        "לא תואם" in text and phone == ids["guardian_b_phone"]
        for phone, text in bot.sent
    )


async def test_both_guardians_pending_activate_when_child_connects(fakes):
    """Scenario: both guardians authorized and pending, child connects → both activated."""
    (
        service,
        bot,
        _user_repo,
        connection_repo,
        green_client,
        links,
        ids,
    ) = await _setup_two_guardians(fakes)

    # Both guardians send child contact and authorize.
    for g_phone, g_id in [
        (ids["guardian_a_phone"], ids["guardian_a_id"]),
        (ids["guardian_b_phone"], ids["guardian_b_id"]),
    ]:
        await service.handle_parent_event(
            BotEvent(
                event_id=f"contact-{g_id}",
                user_phone=g_phone,
                type=BotEventType.CONTACT,
                contact=BotContact(phone=ids["child_phone"], name="Uri"),
            )
        )
        await _click_authorize(service, bot, g_phone)

    # Both should have pending, authorized links.
    for g_id in [ids["guardian_a_id"], ids["guardian_b_id"]]:
        pending = await links.get_pending_for_guardian(g_id)
        assert pending and pending[0].guardian_authorized_at is not None

    # Child's connection becomes CONNECTED (no existing connection → QR flow was shown).
    # Simulate the connection being established.
    await connection_repo.save(
        StoredConnection(
            user_id=ids["child_id"],
            ref=ConnectionRef(provider="green", provider_connection_id="child-inst"),
            credentials=ProviderCredentials(data=b"child-token"),
            webhook_token_hash=b"hash",
            status=ConnectionStatus.CONNECTED,
        )
    )
    green_client.account_phone = ids["child_phone"]

    # _activate_child_connection activates ALL pending links.
    result = await service._activate_child_connection(ids["child_id"])
    assert result is True

    # Both guardians have active links.
    for g_id in [ids["guardian_a_id"], ids["guardian_b_id"]]:
        active = await links.get_active_for_pair(
            guardian_user_id=g_id, child_user_id=ids["child_id"]
        )
        assert active is not None

    # Both guardians received success messages.
    for g_phone in [ids["guardian_a_phone"], ids["guardian_b_phone"]]:
        assert any(
            "Guard פעיל" in text and phone == g_phone for phone, text in bot.sent
        )


async def test_second_guardian_sends_already_connected_child_contact(fakes):
    """Scenario: guardian-b sends contact of child they already have an active link for."""
    (
        service,
        bot,
        _user_repo,
        connection_repo,
        _green_client,
        links,
        ids,
    ) = await _setup_two_guardians(fakes)

    # Guardian-b already has an active link to the child.
    await links.upsert_active(
        guardian_user_id=ids["guardian_b_id"],
        child_user_id=ids["child_id"],
        now=datetime.now(timezone.utc),
    )

    # The child's WhatsApp is actually connected.
    await connection_repo.save(
        StoredConnection(
            user_id=ids["child_id"],
            ref=ConnectionRef(provider="green", provider_connection_id="child-inst"),
            credentials=ProviderCredentials(data=b"child-token"),
            webhook_token_hash=b"hash",
            status=ConnectionStatus.CONNECTED,
        )
    )

    # Guardian-b sends the same child's contact again.
    await service.handle_parent_event(
        BotEvent(
            event_id="contact-again",
            user_phone=ids["guardian_b_phone"],
            type=BotEventType.CONTACT,
            contact=BotContact(phone=ids["child_phone"], name="Uri"),
        )
    )

    # Guardian-b sees "already connected" message.
    assert any(
        "כבר מחובר" in text and phone == ids["guardian_b_phone"]
        for phone, text in bot.sent
    )


async def test_reauthorized_guardian_with_connected_child_skips_qr(fakes):
    """Scenario: guardian re-authorizes (e.g. after restart) when child is already connected."""
    (
        service,
        bot,
        _user_repo,
        connection_repo,
        green_client,
        links,
        ids,
    ) = await _setup_two_guardians(fakes)

    # Guardian-a sends child contact.
    await service.handle_parent_event(
        BotEvent(
            event_id="contact",
            user_phone=ids["guardian_a_phone"],
            type=BotEventType.CONTACT,
            contact=BotContact(phone=ids["child_phone"], name="Uri"),
        )
    )

    # Child's connection is already CONNECTED (e.g. from a previous session).
    await connection_repo.save(
        StoredConnection(
            user_id=ids["child_id"],
            ref=ConnectionRef(provider="green", provider_connection_id="child-inst"),
            credentials=ProviderCredentials(data=b"child-token"),
            webhook_token_hash=b"hash",
            status=ConnectionStatus.CONNECTED,
        )
    )
    green_client.account_phone = ids["child_phone"]

    # Guardian-a authorizes → should skip QR and activate.
    await _click_authorize(service, bot, ids["guardian_a_phone"])

    # Guardian-a's link is active.
    active_a = await links.get_active_for_pair(
        guardian_user_id=ids["guardian_a_id"], child_user_id=ids["child_id"]
    )
    assert active_a is not None
    # Guardian-a received success message.
    assert any(
        "Guard פעיל" in text and phone == ids["guardian_a_phone"]
        for phone, text in bot.sent
    )
    # No QR instructions.
    assert not any(
        "מכשירים מקושרים" in text
        for phone, text in bot.sent
        if phone == ids["guardian_a_phone"]
    )
