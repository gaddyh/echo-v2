"""Tests for the Guard parental consent flow and audit trail.

Covers:
- Authorization message content, privacy URL, provider size limits.
- Privacy policy version pinning (drift gate between privacy.html and
  the registered version/sha constants).
- Consent record persistence on authorize (which guardian, which child,
  UTC timestamp, policy version + sha, message version + snapshot,
  provider event id).
- Fail-closed behavior when persistence fails or is not configured.
- Idempotency on duplicate provider events.
- Stale authorization events rejected (different enrollment).
- Enrollment-specific consent (a consent for one child does not authorize
  another).
- QR provisioning blocked without consent; grandfathered authorizations
  (pre-audit-trail) keep working.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from echo_v2.domain.guard_consent import GuardianConsentRecord
from echo_v2.integrations.green.provisioner import GreenProvisioner
from echo_v2.persistence.guard_repositories import (
    InMemoryGuardianChildLinkRepository,
    InMemoryGuardianConsentRepository,
)
from echo_v2.persistence.whatsapp_connections import (
    InMemoryWhatsAppConnectionRepository,
)
from echo_v2.ports.whatsapp import ConnectionStatus
from echo_v2.services.guard_consent import (
    CONSENT_MESSAGE_VERSION,
    PRIVACY_POLICY_FILE,
    PRIVACY_POLICY_SHA256,
    PRIVACY_POLICY_VERSION,
    guard_authorization_body,
    privacy_policy_sha256,
)
from echo_v2.services.onboarding import OnboardingService

__all__ = []

BASE_URL = "https://echo.example.com"
PARENT_PHONE = "+972546610653"
CHILD_PHONE = "+972546610654"

# WhatsApp Cloud API (360dialog) interactive message limits.
INTERACTIVE_BODY_MAX_CHARS = 1024
BUTTON_TITLE_MAX_CHARS = 20
TEXT_MESSAGE_MAX_CHARS = 4096


# --- Fakes -----------------------------------------------------------------


@dataclass
class FakeBot:
    sent: list[tuple[str, str]] = field(default_factory=list)
    sent_images: list[tuple[str, bytes, str | None]] = field(default_factory=list)
    sent_buttons: list[tuple[str, str, list[dict]]] = field(default_factory=list)

    async def send_text(self, user_phone: str, text: str) -> None:
        self.sent.append((user_phone, text))

    async def send_image(
        self,
        user_phone: str,
        *,
        image_bytes: bytes,
        mime_type: str,
        caption: str | None = None,
    ) -> str:
        self.sent_images.append((user_phone, image_bytes, caption))
        return "fake-image-msg-id"

    async def send_buttons(
        self,
        user_phone: str,
        *,
        body_text: str,
        buttons: list[dict],
    ) -> str:
        self.sent_buttons.append((user_phone, body_text, buttons))
        return "fake-buttons-msg-id"


class FakeUserRepo:
    def __init__(self) -> None:
        self._users: dict[str, dict] = {}
        self._by_id: dict[str, str] = {}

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
        if phone is not None:
            self._users[phone]["onboarding"] = status

    async def update_first_name(self, user_id: str, first_name: str) -> None:
        phone = self._by_id.get(user_id)
        if phone is not None:
            self._users[phone]["name"] = first_name

    async def get_phone_by_id(self, user_id: str) -> str | None:
        return self._by_id.get(user_id)


class FakeGreenClient:
    """Minimal Green client: instances start notAuthorized."""

    def __init__(self) -> None:
        self.account_phone: str | None = None
        self._default_state = "notAuthorized"

    async def get_account_phone(self, id_instance: str, api_token: str) -> str | None:
        return self.account_phone

    async def get_state_instance(self, id_instance: str, api_token: str) -> str | None:
        return self._default_state

    async def get_qr_ws(self, id_instance: str, api_token: str, **kwargs: Any) -> dict:
        return {
            "type": "qrCode",
            "message": base64.b64encode(b"fake-qr-png").decode("utf-8"),
        }

    async def create_instance(self, payload: dict) -> dict:
        return {
            "idInstance": "fake-instance-123",
            "apiTokenInstance": "fake-api-token-456",
        }

    async def set_settings(
        self, id_instance: str, api_token: str, settings: dict
    ) -> None:
        pass

    async def logout(self, id_instance: str, api_token: str) -> None:
        pass


class FailingConsentRepository(InMemoryGuardianConsentRepository):
    """Consent repository whose writes always fail (fail-closed path)."""

    async def record_consent(self, record: GuardianConsentRecord) -> None:
        raise RuntimeError("consent persistence boom")


def _make_linked_service(
    *,
    consents: InMemoryGuardianConsentRepository | None = None,
    links: InMemoryGuardianChildLinkRepository | None = None,
) -> tuple[
    OnboardingService,
    FakeBot,
    FakeUserRepo,
    InMemoryWhatsAppConnectionRepository,
    InMemoryGuardianChildLinkRepository,
    InMemoryGuardianConsentRepository | None,
]:
    bot = FakeBot()
    user_repo = FakeUserRepo()
    connection_repo = InMemoryWhatsAppConnectionRepository()
    green_client = FakeGreenClient()
    provisioner = GreenProvisioner(
        client=green_client,
        credential_resolver=connection_repo,
    )
    link_repo = links or InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=provisioner,
        green_client=green_client,
        webhook_base_url=BASE_URL,
        poll_interval=0.01,
        poll_max_attempts=2,
        guardian_child_links=link_repo,
        guardian_consents=consents,
    )
    return service, bot, user_repo, connection_repo, link_repo, consents


async def _prepare_pending_enrollment(
    service: OnboardingService,
    user_repo: FakeUserRepo,
    links: InMemoryGuardianChildLinkRepository,
    *,
    parent_phone: str = PARENT_PHONE,
    child_phone: str = CHILD_PHONE,
    child_name: str = "אוריה",
) -> tuple[str, str]:
    """Create guardian + child users and a pending link; auth message sent."""
    parent_id = await user_repo.create_user(
        parent_phone, first_name="דנה", onboarding_status="active"
    )
    child_id = await user_repo.create_user(
        child_phone, first_name=child_name, onboarding_status="active"
    )
    await links.upsert_pending(
        guardian_user_id=parent_id,
        child_user_id=child_id,
        now=datetime.now(timezone.utc),
    )
    # Present the authorization message (records the enrollment challenge).
    await service._start_guardian_onboarding(parent_phone)
    return parent_id, child_id


# --- Authorization message --------------------------------------------------


def test_authorization_message_contains_required_disclosures():
    body = guard_authorization_body(BASE_URL)
    required = [
        "רגע לפני שמחברים את Echo Guard",
        "מנתח את שיחות הוואטסאפ של הילד",
        "בינה מלאכותית בענן",
        "התראות ממוקדות",
        "טכנולוגיה לא רשמית",
        "אחריות הורית",
        "להסביר לילד",
        "לנתק את החיבור בכל עת",
        "מדיניות הפרטיות המלאה",
        "ההורה או האפוטרופוס המוסמך",
        "מאשר/ת את תנאיה",
    ]
    for phrase in required:
        assert phrase in body, f"missing disclosure: {phrase}"
    assert f"{BASE_URL}/guard/privacy" in body


def test_authorization_message_fits_whatsapp_interactive_limits():
    # Long realistic base URL still must fit the interactive body limit.
    long_base = "https://echo-guard-onboarding.example-subdomain.co.il"
    body = guard_authorization_body(long_base)
    assert len(body) <= INTERACTIVE_BODY_MAX_CHARS
    plain = guard_authorization_body(BASE_URL)
    assert len(plain) <= TEXT_MESSAGE_MAX_CHARS


def test_authorization_button_within_provider_limits():
    from echo_v2.services.onboarding import _GUARD_AUTH_BUTTON

    assert _GUARD_AUTH_BUTTON["id"] == "onboarding:authorize"
    assert len(_GUARD_AUTH_BUTTON["title"]) <= BUTTON_TITLE_MAX_CHARS
    assert _GUARD_AUTH_BUTTON["title"] == "אישור"


# --- Privacy policy versioning ----------------------------------------------


def test_privacy_policy_sha_matches_registered_constant():
    """Drift gate: privacy.html changed without bumping the pinned sha."""
    actual = hashlib.sha256(PRIVACY_POLICY_FILE.read_bytes()).hexdigest()
    assert actual == PRIVACY_POLICY_SHA256, (
        "privacy.html no longer matches PRIVACY_POLICY_SHA256 — bump "
        "PRIVACY_POLICY_VERSION and the sha in services/guard_consent.py, "
        "and archive the previous policy version."
    )


def test_privacy_policy_versions_are_pinned():
    assert privacy_policy_sha256() == PRIVACY_POLICY_SHA256
    assert PRIVACY_POLICY_VERSION  # explicit, non-empty version
    assert CONSENT_MESSAGE_VERSION


# --- Consent persistence -----------------------------------------------------


async def test_authorize_persists_full_consent_record():
    consents = InMemoryGuardianConsentRepository()
    service, bot, user_repo, _conn_repo, links, _ = _make_linked_service(
        consents=consents
    )
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)

    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-1")

    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is not None

    records = await consents.get_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert len(records) == 1
    record = records[0]
    assert record.guardian_user_id == parent_id
    assert record.child_user_id == child_id
    assert record.consented_at.tzinfo is not None  # UTC-aware
    assert record.consented_at.utcoffset().total_seconds() == 0
    assert record.privacy_policy_version == PRIVACY_POLICY_VERSION
    assert record.privacy_policy_sha256 == PRIVACY_POLICY_SHA256
    assert record.consent_message_version == CONSENT_MESSAGE_VERSION
    assert record.consent_message_snapshot == guard_authorization_body(BASE_URL)
    assert record.provider_event_id == "wa-event-1"
    # No second record for a distinct interaction; snapshot equals the body
    # that was actually presented.
    presented_bodies = [body for _p, body, _b in bot.sent_buttons]
    assert record.consent_message_snapshot in presented_bodies


async def test_authorize_fails_closed_when_consent_persistence_fails():
    service, bot, _user_repo, _conn_repo, links, _ = _make_linked_service(
        consents=FailingConsentRepository()
    )
    parent_id, child_id = await _prepare_pending_enrollment(service, _user_repo, links)

    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-2")

    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is None
    # Guardian was told consent was not saved and can retry; no QR offered.
    assert any("לא הצלחנו לשמור את האישור" in text for _p, text in bot.sent)
    assert not any(
        any(b["id"] == "onboarding:show_qr" for b in buttons)
        for _p, _body, buttons in bot.sent_buttons
    )


async def test_authorize_fails_closed_without_consent_repository():
    service, bot, _user_repo, _conn_repo, links, _ = _make_linked_service(consents=None)
    parent_id, child_id = await _prepare_pending_enrollment(service, _user_repo, links)

    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-3")

    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is None
    assert any("לא הצלחנו לשמור את האישור" in text for _p, text in bot.sent)


async def test_duplicate_consent_event_is_idempotent():
    consents = InMemoryGuardianConsentRepository()
    service, _bot, user_repo, _conn_repo, links, _ = _make_linked_service(
        consents=consents
    )
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)

    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-dup")
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-dup")

    records = await consents.get_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert len(records) == 1
    assert records[0].provider_event_id == "wa-event-dup"
    # Link remains authorized; the flow did not error out.
    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is not None


async def test_repeat_click_after_authorization_is_noop():
    """After the enrollment is authorized, repeat clicks change nothing."""
    consents = InMemoryGuardianConsentRepository()
    service, _bot, user_repo, _conn_repo, links, _ = _make_linked_service(
        consents=consents
    )
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)

    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-a")
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-b")

    records = await consents.get_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    # The acceptance that mattered (the unauthorized→authorized transition)
    # is the one recorded; later clicks are no-ops.
    assert [r.provider_event_id for r in records] == ["wa-event-a"]
    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is not None


async def test_stale_authorize_event_for_different_enrollment_rejected():
    """A late click on an old message must not authorize the new enrollment.

    Realistic flow: the message was presented for child A, A's enrollment
    was authorized and activated, then a new enrollment (child B) became
    the current pending step. Clicking the stale button for A is rejected —
    B is not authorized, no consent is fabricated for it, and the current
    enrollment's authorization message is re-presented.
    """
    consents = InMemoryGuardianConsentRepository()
    service, bot, user_repo, _conn_repo, links, _ = _make_linked_service(
        consents=consents
    )
    parent_id, first_child = await _prepare_pending_enrollment(
        service, user_repo, links
    )
    # Authorize + activate the first enrollment (message was for A).
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-first")
    await links.activate(
        guardian_user_id=parent_id,
        child_user_id=first_child,
        now=datetime.now(timezone.utc),
    )
    # A new enrollment for a second child becomes the pending step.
    second_child_phone = "+972546610655"
    second_child = await user_repo.create_user(
        second_child_phone, first_name="נועה", onboarding_status="active"
    )
    await links.upsert_pending(
        guardian_user_id=parent_id,
        child_user_id=second_child,
        now=datetime.now(timezone.utc),
    )

    # Late click on the OLD authorization message (challenge still = A).
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-stale")

    second_link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=second_child
    )
    assert second_link is not None and second_link.guardian_authorized_at is None
    assert (
        await consents.get_for_pair(
            guardian_user_id=parent_id, child_user_id=second_child
        )
        == []
    )
    # The authorization message was re-presented for the current enrollment.
    assert any(
        any(b["id"] == "onboarding:authorize" for b in buttons)
        for _p, body, buttons in bot.sent_buttons
        if "Echo Guard" in body
    )


async def test_consent_is_enrollment_specific():
    consents = InMemoryGuardianConsentRepository()
    service, _bot, user_repo, _conn_repo, links, _ = _make_linked_service(
        consents=consents
    )
    parent_id, first_child = await _prepare_pending_enrollment(
        service, user_repo, links
    )
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-first")
    assert await consents.get_for_pair(
        guardian_user_id=parent_id, child_user_id=first_child
    )

    # A second child enrollment for the same guardian requires its own consent.
    second_child_phone = "+972546610655"
    second_child = await user_repo.create_user(
        second_child_phone, first_name="נועה", onboarding_status="active"
    )
    await links.upsert_pending(
        guardian_user_id=parent_id,
        child_user_id=second_child,
        now=datetime.now(timezone.utc),
    )
    await service._send_guard_authorization(
        PARENT_PHONE, await _link_for(links, parent_id, second_child)
    )
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-second")

    second_link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=second_child
    )
    assert second_link is not None and second_link.guardian_authorized_at is not None
    second_records = await consents.get_for_pair(
        guardian_user_id=parent_id, child_user_id=second_child
    )
    assert len(second_records) == 1
    assert second_records[0].child_user_id == second_child
    # First child's record untouched (append-only per enrollment).
    first_records = await consents.get_for_pair(
        guardian_user_id=parent_id, child_user_id=first_child
    )
    assert len(first_records) == 1
    assert first_records[0].provider_event_id == "wa-event-first"


async def _link_for(
    links: InMemoryGuardianChildLinkRepository, guardian_id: str, child_id: str
):
    link = await links.get_pending_for_pair(
        guardian_user_id=guardian_id, child_user_id=child_id
    )
    assert link is not None
    return link


# --- Provisioning gate -------------------------------------------------------


async def test_qr_provisioning_blocked_without_consent():
    consents = InMemoryGuardianConsentRepository()
    service, bot, user_repo, connection_repo, links, _ = _make_linked_service(
        consents=consents
    )
    _parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)

    # Direct QR provisioning attempts for the un-authorized child are blocked.
    await service.show_pairing_qr(child_id, PARENT_PHONE)
    await service.start_pairing(child_id, PARENT_PHONE)
    await asyncio.sleep(0.05)

    assert not bot.sent_images
    assert not any(
        any(b["id"] == "onboarding:show_qr" for b in buttons)
        for _p, _body, buttons in bot.sent_buttons
    )
    assert connection_repo.get_by_user  # repo untouched; no connection created
    assert await connection_repo.get_by_user(child_id) is None
    # Authorization message was re-presented instead.
    assert any(
        any(b["id"] == "onboarding:authorize" for b in buttons)
        for _p, body, buttons in bot.sent_buttons
        if "Echo Guard" in body
    )


async def test_qr_provisioning_proceeds_after_consent():
    consents = InMemoryGuardianConsentRepository()
    service, bot, user_repo, connection_repo, links, _ = _make_linked_service(
        consents=consents
    )
    _parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)

    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-qr")
    # After consent, the standard flow offers the QR action...
    assert any(
        any(b["id"] == "onboarding:show_qr" for b in buttons)
        for _p, _body, buttons in bot.sent_buttons
    )
    # ...and provisioning is no longer blocked (instance gets created).
    await service.show_pairing_qr(child_id, PARENT_PHONE)
    await asyncio.sleep(0.3)
    conn = await connection_repo.get_by_user(child_id)
    assert conn is not None
    assert conn.status in (
        ConnectionStatus.PROVISIONING,
        ConnectionStatus.PAIRING_REQUIRED,
    )


async def test_grandfathered_authorized_link_still_provisions():
    """Links authorized before the consent audit trail keep working."""
    consents = InMemoryGuardianConsentRepository()
    service, bot, user_repo, connection_repo, links, _ = _make_linked_service(
        consents=consents
    )
    parent_id = await user_repo.create_user(
        PARENT_PHONE, first_name="דנה", onboarding_status="active"
    )
    child_id = await user_repo.create_user(
        CHILD_PHONE, first_name="אוריה", onboarding_status="active"
    )
    # Pre-audit authorization: guardian_authorized_at set, NO consent record.
    await links.authorize_guardian(
        guardian_user_id=parent_id,
        child_user_id=child_id,
        now=datetime.now(timezone.utc),
    )
    assert (
        await consents.get_for_pair(guardian_user_id=parent_id, child_user_id=child_id)
        == []
    )

    await service.show_pairing_qr(child_id, PARENT_PHONE)
    await asyncio.sleep(0.3)

    # No re-consent demanded; provisioning proceeds.
    assert not any(
        any(b["id"] == "onboarding:authorize" for b in buttons)
        for _p, body, buttons in bot.sent_buttons
        if "Echo Guard" in body
    )
    conn = await connection_repo.get_by_user(child_id)
    assert conn is not None
