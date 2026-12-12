"""Tests for the Guard parental consent flow, challenges and audit trail.

Covers:
- Authorization message content, versioned privacy URL, provider limits.
- Privacy policy version pinning (drift gate between privacy.html and
  the registered version/sha constants).
- Durable, enrollment-specific consent challenges: the authorization
  click binds to the exact presentation (guardian, child, enrollment,
  policy + message versions), survives restarts and policy deployments,
  and never authorizes "the latest pending enrollment".
- Snapshot-at-presentation: the consent record stores the versions the
  guardian saw, not the versions deployed at click time.
- Transactional authorization: challenge consumption + consent insertion
  + link authorization commit atomically; failures roll everything back;
  duplicate provider events are only valid against the same challenge and
  enrollment; concurrent clicks serialize.
- Fail-closed paths: missing/superseded/consumed/mismatched challenges,
  revoked enrollments, legacy buttons without a challenge token.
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

import pytest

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
SECOND_CHILD_PHONE = "+972546610655"

# WhatsApp Cloud API (360dialog) interactive message limits.
INTERACTIVE_BODY_MAX_CHARS = 1024
BUTTON_TITLE_MAX_CHARS = 20
BUTTON_ID_MAX_CHARS = 256
TEXT_MESSAGE_MAX_CHARS = 4096


# --- Fakes -----------------------------------------------------------------


@dataclass
class FakeBot:
    sent: list[tuple[str, str]] = field(default_factory=list)
    sent_images: list[tuple[str, bytes, str | None]] = field(default_factory=list)
    sent_buttons: list[tuple[str, str, list[dict]]] = field(default_factory=list)
    # Failure injection for post-commit recovery tests: the NEXT call of the
    # given kind raises once (simulating a WhatsApp send failure after the
    # consent transaction committed).
    fail_next_send_text: bool = False
    fail_next_send_buttons: bool = False

    async def send_text(self, user_phone: str, text: str) -> None:
        if self.fail_next_send_text:
            self.fail_next_send_text = False
            raise RuntimeError("send_text boom")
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
        if self.fail_next_send_buttons:
            self.fail_next_send_buttons = False
            raise RuntimeError("send_buttons boom")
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
    """Minimal Green client: instances start notAuthorized.

    Each ``create_instance`` call returns a DISTINCT instance id —
    provisioning two children must yield two separate connections
    (the connection repo keys rows by provider instance id).
    """

    def __init__(self) -> None:
        self.account_phone: str | None = None
        self._default_state = "notAuthorized"
        self._instance_seq = 0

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
        self._instance_seq += 1
        return {
            "idInstance": f"fake-instance-{self._instance_seq}",
            "apiTokenInstance": f"fake-api-token-{self._instance_seq}",
        }

    async def set_settings(
        self, id_instance: str, api_token: str, settings: dict
    ) -> None:
        pass

    async def logout(self, id_instance: str, api_token: str) -> None:
        pass


class FailingLinksRepository(InMemoryGuardianChildLinkRepository):
    """Links repository whose authorization always fails (rollback path)."""

    fail_authorize: bool = False

    async def authorize_guardian(
        self, *, guardian_user_id: str, child_user_id: str, now: datetime
    ):
        if self.fail_authorize:
            raise RuntimeError("authorize_guardian boom")
        return await super().authorize_guardian(
            guardian_user_id=guardian_user_id, child_user_id=child_user_id, now=now
        )


def _make_linked_service(
    *,
    consents: InMemoryGuardianConsentRepository | None = None,
    links: InMemoryGuardianChildLinkRepository | None = None,
):
    """Build a guard-linked OnboardingService with shared consent repos.

    Returns (service, bot, user_repo, connection_repo, links, consents).
    The consent repository wraps the SAME links repository the service
    uses, so authorize_with_consent is transactional over shared state.
    """
    bot = FakeBot()
    user_repo = FakeUserRepo()
    connection_repo = InMemoryWhatsAppConnectionRepository()
    green_client = FakeGreenClient()
    provisioner = GreenProvisioner(
        client=green_client,
        credential_resolver=connection_repo,
    )
    link_repo = links or InMemoryGuardianChildLinkRepository()
    consent_repo = consents or InMemoryGuardianConsentRepository(links=link_repo)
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
        guardian_consents=consent_repo,
    )
    return service, bot, user_repo, connection_repo, link_repo, consent_repo


def _authorize_token(bot: FakeBot, *, occurrence: int = -1) -> str:
    """Extract a challenge token from an onboarding:authorize button.

    ``occurrence`` indexes the authorize buttons in send order (default:
    the most recent one). Use ``occurrence=0`` for the FIRST (oldest)
    button — e.g. clicking an old message in the scrollback.
    """
    tokens = [
        str(button["id"]).removeprefix("onboarding:authorize:")
        for _phone, _body, buttons in bot.sent_buttons
        for button in buttons
        if str(button["id"]).startswith("onboarding:authorize:")
    ]
    assert tokens, "no challenge-bound onboarding:authorize button sent"
    return tokens[occurrence]


async def _present_second_enrollment(
    service: OnboardingService,
    user_repo: FakeUserRepo,
    links: InMemoryGuardianChildLinkRepository,
    parent_id: str,
    *,
    child_phone: str = SECOND_CHILD_PHONE,
    child_name: str = "נועה",
) -> str:
    """Present a second enrollment via the realistic contact-sharing path."""
    child_id = await user_repo.create_user(
        child_phone, first_name=child_name, onboarding_status="active"
    )
    await links.upsert_pending(
        guardian_user_id=parent_id,
        child_user_id=child_id,
        now=datetime.now(timezone.utc),
    )
    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None
    await service._send_guard_authorization(PARENT_PHONE, link)
    return child_id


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
    # Present the authorization message (persists the consent challenge).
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
    # Immutable, version-specific privacy policy URL.
    assert f"{BASE_URL}/guard/privacy/versions/{PRIVACY_POLICY_VERSION}" in body


def test_authorization_message_fits_whatsapp_interactive_limits():
    # Long realistic base URL still must fit the interactive body limit.
    long_base = "https://echo-guard-onboarding.example-subdomain.co.il"
    body = guard_authorization_body(long_base)
    assert len(body) <= INTERACTIVE_BODY_MAX_CHARS
    plain = guard_authorization_body(BASE_URL)
    assert len(plain) <= TEXT_MESSAGE_MAX_CHARS


def test_authorization_button_within_provider_limits():
    from echo_v2.services.onboarding import (
        _GUARD_AUTH_BUTTON_PREFIX,
        _GUARD_AUTH_BUTTON_TITLE,
    )

    assert _GUARD_AUTH_BUTTON_PREFIX == "onboarding:authorize"
    assert len(_GUARD_AUTH_BUTTON_TITLE) <= BUTTON_TITLE_MAX_CHARS
    assert _GUARD_AUTH_BUTTON_TITLE == "אישור"
    # Challenge-bound button ids fit the callback-id limit.
    token = secrets.token_urlsafe(12)
    assert len(f"{_GUARD_AUTH_BUTTON_PREFIX}:{token}") <= BUTTON_ID_MAX_CHARS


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


# --- Consent acceptance + audit trail ----------------------------------------


async def test_authorize_persists_full_consent_record_from_challenge():
    (
        service,
        bot,
        user_repo,
        _conn_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)
    token = _authorize_token(bot)

    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-1", token)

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
    assert record.challenge_token == token
    # The snapshot equals the body that was actually presented.
    presented_bodies = [body for _p, body, _b in bot.sent_buttons]
    assert record.consent_message_snapshot in presented_bodies
    # The challenge is consumed exactly once.
    challenge = await consents.get_challenge(token)
    assert challenge is not None
    assert challenge.status == "consumed"
    assert challenge.consumed_provider_event_id == "wa-event-1"


async def test_policy_deployment_between_presentation_and_acceptance():
    """REGRESSION: consent records the versions PRESENTED, not deployed at click.

    The challenge snapshot is taken at presentation; a policy deployed
    between presentation and acceptance must not leak into the accepted
    record (nor block the acceptance).
    """
    import echo_v2.services.onboarding as onboarding_module

    (
        service,
        bot,
        user_repo,
        _conn_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)
    token = _authorize_token(bot)

    # Simulate a policy deployment after the message was presented.
    onboarding_module.PRIVACY_POLICY_VERSION = "2030-01-01.9"
    onboarding_module.PRIVACY_POLICY_SHA256 = "0" * 64
    try:
        await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-2", token)
    finally:
        onboarding_module.PRIVACY_POLICY_VERSION = PRIVACY_POLICY_VERSION
        onboarding_module.PRIVACY_POLICY_SHA256 = PRIVACY_POLICY_SHA256

    records = await consents.get_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert len(records) == 1
    # The exact versions presented to the guardian.
    assert records[0].privacy_policy_version == PRIVACY_POLICY_VERSION
    assert records[0].privacy_policy_sha256 == PRIVACY_POLICY_SHA256
    assert records[0].consent_message_snapshot == guard_authorization_body(BASE_URL)


async def test_restart_between_presentation_and_acceptance():
    """REGRESSION: challenges are durable — a service restart between
    presentation and acceptance must not break (or bypass) acceptance."""
    (
        service,
        bot,
        user_repo,
        connection_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)
    token = _authorize_token(bot)

    # New service instance, SAME durable repos (simulates a restart).
    green_client = FakeGreenClient()
    restarted = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=GreenProvisioner(
            client=green_client, credential_resolver=connection_repo
        ),
        green_client=green_client,
        webhook_base_url=BASE_URL,
        poll_interval=0.01,
        poll_max_attempts=2,
        guardian_child_links=links,
        guardian_consents=consents,
    )
    await restarted.handle_onboarding_authorize(PARENT_PHONE, "wa-event-r", token)

    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is not None
    assert (
        len(
            await consents.get_for_pair(
                guardian_user_id=parent_id, child_user_id=child_id
            )
        )
        == 1
    )


async def test_old_button_for_child_a_after_presenting_child_b():
    """REGRESSION: a click on child A's old button authorizes A — never B.

    The old in-memory 'latest pending' behavior authorized B (the newest
    enrollment); the durable challenge binds the click to the enrollment
    the message was presented for.
    """
    (
        service,
        bot,
        user_repo,
        _conn_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, first_child = await _prepare_pending_enrollment(
        service, user_repo, links
    )
    token_a = _authorize_token(bot, occurrence=0)

    # A second enrollment is presented (child B) — must NOT supersede A.
    second_child = await user_repo.create_user(
        SECOND_CHILD_PHONE, first_name="נועה", onboarding_status="active"
    )
    await links.upsert_pending(
        guardian_user_id=parent_id,
        child_user_id=second_child,
        now=datetime.now(timezone.utc),
    )
    await service._start_guardian_onboarding(PARENT_PHONE)
    token_b = _authorize_token(bot)
    assert token_a != token_b

    # The guardian scrolls up and clicks A's OLD button.
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-old", token_a)

    link_a = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=first_child
    )
    assert link_a is not None and link_a.guardian_authorized_at is not None
    # B was NOT authorized by A's click.
    link_b = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=second_child
    )
    assert link_b is not None and link_b.guardian_authorized_at is None
    assert (
        await consents.get_for_pair(
            guardian_user_id=parent_id, child_user_id=second_child
        )
        == []
    )
    records_a = await consents.get_for_pair(
        guardian_user_id=parent_id, child_user_id=first_child
    )
    assert [r.challenge_token for r in records_a] == [token_a]


async def test_duplicate_provider_event_against_different_enrollment():
    """REGRESSION: a provider event replayed against another enrollment is
    rejected — never re-recorded, never authorizes the second enrollment."""
    (
        service,
        bot,
        user_repo,
        _conn_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, _first_child = await _prepare_pending_enrollment(
        service, user_repo, links
    )
    token_a = _authorize_token(bot)
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-dup", token_a)

    # Second enrollment with its own challenge (realistic contact path —
    # a new child contact triggers a fresh consent presentation).
    second_child = await _present_second_enrollment(
        service, user_repo, links, parent_id
    )
    token_b = _authorize_token(bot, occurrence=1)
    assert token_b != token_a

    # The SAME provider event id, replayed against challenge B.
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-dup", token_b)

    link_b = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=second_child
    )
    assert link_b is not None and link_b.guardian_authorized_at is None
    assert (
        await consents.get_for_pair(
            guardian_user_id=parent_id, child_user_id=second_child
        )
        == []
    )
    # A fresh consent request was presented for the current enrollment.
    assert any(
        any(str(b["id"]).startswith("onboarding:authorize:") for b in buttons)
        for _p, body, buttons in bot.sent_buttons
        if "Echo Guard" in body
    )


async def test_concurrent_consent_clicks():
    """REGRESSION: two concurrent clicks on the same challenge — exactly one
    authorization, one consent record, one consumption."""
    (
        service,
        bot,
        user_repo,
        _conn_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)
    token = _authorize_token(bot)

    async def click(event_id: str):
        return await consents.authorize_with_consent(
            challenge_token=token,
            guardian_user_id=parent_id,
            provider_event_id=event_id,
            now=datetime.now(timezone.utc),
        )

    first, second = await asyncio.gather(click("wa-c-1"), click("wa-c-2"))
    outcomes = sorted([first.outcome, second.outcome])
    assert outcomes == ["already_authorized", "authorized"]
    records = await consents.get_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert len(records) == 1
    challenge = await consents.get_challenge(token)
    assert challenge is not None and challenge.status == "consumed"


async def test_transaction_failure_rolls_back():
    """REGRESSION: an authorization failure mid-transaction leaves the
    challenge open, no consent record, and the link unauthorized."""
    links = FailingLinksRepository()
    consents = InMemoryGuardianConsentRepository(links=links)
    (
        service,
        bot,
        user_repo,
        _conn_repo,
        _links,
        _consents,
    ) = _make_linked_service(consents=consents, links=links)
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)
    token = _authorize_token(bot)

    links.fail_authorize = True
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-rb", token)
    links.fail_authorize = False

    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is None
    assert (
        await consents.get_for_pair(guardian_user_id=parent_id, child_user_id=child_id)
        == []
    )
    challenge = await consents.get_challenge(token)
    assert challenge is not None and challenge.status == "open"
    # The guardian can retry: the same challenge now authorizes cleanly.
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-rb2", token)
    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is not None


async def test_superseded_challenge_rejected():
    """REGRESSION: presenting again for the same enrollment supersedes the
    old challenge — its button fails closed and triggers a fresh request."""
    (
        service,
        bot,
        user_repo,
        _conn_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)
    old_token = _authorize_token(bot, occurrence=0)
    buttons_before = len(bot.sent_buttons)

    # A new presentation for the SAME enrollment supersedes the old one.
    await service._start_guardian_onboarding(PARENT_PHONE)
    new_token = _authorize_token(bot)
    assert new_token != old_token
    assert len(bot.sent_buttons) == buttons_before + 1

    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-s", old_token)

    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is None
    assert (
        await consents.get_for_pair(guardian_user_id=parent_id, child_user_id=child_id)
        == []
    )
    challenge = await consents.get_challenge(old_token)
    assert challenge is not None and challenge.status == "superseded"
    # A fresh consent request was presented for the current enrollment.
    assert any(
        any(str(b["id"]).startswith("onboarding:authorize:") for b in buttons)
        for _p, body, buttons in bot.sent_buttons
        if "Echo Guard" in body
    )


async def test_revoked_enrollment_rejected():
    """REGRESSION: a click for a revoked enrollment fails closed."""
    (
        service,
        bot,
        user_repo,
        _conn_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)
    token = _authorize_token(bot)

    # Revoke the enrollment (no public API — direct state change).
    from dataclasses import replace as _replace

    revoked = next(
        link for link in links._links.values() if link.child_user_id == child_id
    )
    links._links[(parent_id, child_id)] = _replace(revoked, status="revoked")

    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-rev", token)

    assert (
        await consents.get_for_pair(guardian_user_id=parent_id, child_user_id=child_id)
        == []
    )
    challenge = await consents.get_challenge(token)
    assert challenge is not None and challenge.status == "open"
    # No pending enrollment remains → contact prompt, no authorization.
    assert any("איש הקשר" in text for _p, text in bot.sent)


async def test_missing_challenge_rejected():
    """REGRESSION: an unknown challenge token fails closed."""
    (
        service,
        _bot,
        user_repo,
        _conn_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)

    await service.handle_onboarding_authorize(
        PARENT_PHONE, "wa-event-missing", "no-such-token"
    )

    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is None
    assert (
        await consents.get_for_pair(guardian_user_id=parent_id, child_user_id=child_id)
        == []
    )


async def test_mismatched_guardian_rejected():
    """A challenge token presented by a different guardian fails closed."""
    (
        service,
        bot,
        user_repo,
        _conn_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)
    token = _authorize_token(bot)
    other_guardian_phone = "+972546610656"
    other_guardian = await user_repo.create_user(
        other_guardian_phone, first_name="רות", onboarding_status="active"
    )
    await links.upsert_pending(
        guardian_user_id=other_guardian,
        child_user_id=child_id,
        now=datetime.now(timezone.utc),
    )

    await service.handle_onboarding_authorize(
        other_guardian_phone, "wa-event-mm", token
    )

    for guardian_id in (parent_id, other_guardian):
        link = await links.get_pending_for_pair(
            guardian_user_id=guardian_id, child_user_id=child_id
        )
        assert link is not None and link.guardian_authorized_at is None
    assert (
        await consents.get_for_pair(guardian_user_id=parent_id, child_user_id=child_id)
        == []
    )
    challenge = await consents.get_challenge(token)
    assert challenge is not None and challenge.status == "open"


async def test_legacy_button_without_challenge_token():
    """REGRESSION: a legacy ``onboarding:authorize`` button (no token) never
    authorizes — a fresh challenge-bound request is presented instead."""
    (
        service,
        bot,
        user_repo,
        _conn_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)
    token = _authorize_token(bot)
    buttons_before = len(bot.sent_buttons)

    # Legacy click: no challenge token at all.
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-legacy")

    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is None
    assert (
        await consents.get_for_pair(guardian_user_id=parent_id, child_user_id=child_id)
        == []
    )
    # The untouched challenge stays open; a NEW challenge was presented.
    challenge = await consents.get_challenge(token)
    assert challenge is not None and challenge.status == "superseded"
    assert len(bot.sent_buttons) == buttons_before + 1
    # And the guardian can complete the flow with the fresh token.
    fresh_token = _authorize_token(bot)
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-2", fresh_token)
    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is not None


async def test_repeat_click_after_authorization_is_noop():
    """After the enrollment is authorized, repeat clicks change nothing."""
    (
        service,
        bot,
        user_repo,
        _conn_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)
    token = _authorize_token(bot)

    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-a", token)
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-b", token)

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


async def test_consent_is_enrollment_specific():
    (
        service,
        bot,
        user_repo,
        _conn_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, first_child = await _prepare_pending_enrollment(
        service, user_repo, links
    )
    token_a = _authorize_token(bot, occurrence=0)
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-first", token_a)
    assert await consents.get_for_pair(
        guardian_user_id=parent_id, child_user_id=first_child
    )

    # A second child enrollment requires its own consent challenge.
    second_child = await _present_second_enrollment(
        service, user_repo, links, parent_id
    )
    token_b = _authorize_token(bot, occurrence=1)
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-second", token_b)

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


# --- Fail-closed configuration ----------------------------------------------


async def test_authorize_fails_closed_without_consent_repository():
    """No consent repository → presentation and authorization both fail closed."""
    bot = FakeBot()
    user_repo = FakeUserRepo()
    connection_repo = InMemoryWhatsAppConnectionRepository()
    green_client = FakeGreenClient()
    links = InMemoryGuardianChildLinkRepository()
    service = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=GreenProvisioner(
            client=green_client, credential_resolver=connection_repo
        ),
        green_client=green_client,
        webhook_base_url=BASE_URL,
        guardian_child_links=links,
        guardian_consents=None,
    )
    parent_id = await user_repo.create_user(
        PARENT_PHONE, first_name="דנה", onboarding_status="active"
    )
    child_id = await user_repo.create_user(
        CHILD_PHONE, first_name="אוריה", onboarding_status="active"
    )
    await links.upsert_pending(
        guardian_user_id=parent_id,
        child_user_id=child_id,
        now=datetime.now(timezone.utc),
    )

    # Presentation cannot create a consumable challenge.
    await service._start_guardian_onboarding(PARENT_PHONE)
    assert not any(
        any(str(b["id"]).startswith("onboarding:authorize:") for b in buttons)
        for _p, _body, buttons in bot.sent_buttons
    )
    assert any("לא הצלחנו לשמור את האישור" in text for _p, text in bot.sent)

    # Authorization fails closed with a clear retry message.
    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-x", "any-token")
    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is None


# --- Provisioning gate -------------------------------------------------------


async def test_qr_provisioning_blocked_without_consent():
    (
        service,
        bot,
        user_repo,
        connection_repo,
        links,
        _consents,
    ) = _make_linked_service()
    _parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)

    # Direct QR provisioning attempts for the un-authorized child are blocked.
    await service.show_pairing_qr(child_id, PARENT_PHONE)
    await service.start_pairing(child_id, PARENT_PHONE)
    await asyncio.sleep(0.05)

    assert not bot.sent_images
    assert not any(
        any(str(b["id"]).startswith("onboarding:show_qr") for b in buttons)
        for _p, _body, buttons in bot.sent_buttons
    )
    assert await connection_repo.get_by_user(child_id) is None
    # Authorization message was re-presented instead (challenge-bound).
    assert any(
        any(str(b["id"]).startswith("onboarding:authorize:") for b in buttons)
        for _p, body, buttons in bot.sent_buttons
        if "Echo Guard" in body
    )


async def test_qr_provisioning_proceeds_after_consent():
    (
        service,
        bot,
        user_repo,
        connection_repo,
        links,
        _consents,
    ) = _make_linked_service()
    _parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)
    token = _authorize_token(bot)

    await service.handle_onboarding_authorize(PARENT_PHONE, "wa-event-qr", token)
    # After consent, the standard flow offers the QR action — bound to
    # the enrolled child.
    assert any(
        any(str(b["id"]) == f"onboarding:show_qr:{child_id}" for b in buttons)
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
    (
        service,
        bot,
        user_repo,
        connection_repo,
        links,
        consents,
    ) = _make_linked_service()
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
        any(str(b["id"]).startswith("onboarding:authorize:") for b in buttons)
        for _p, body, buttons in bot.sent_buttons
        if "Echo Guard" in body
    )
    conn = await connection_repo.get_by_user(child_id)
    assert conn is not None


# --- Enrollment-bound QR actions (two concurrent enrollments) ----------------


async def test_show_qr_provisions_the_intended_child_with_two_enrollments():
    """REGRESSION (QR binding): with two concurrent enrollments, each QR
    button must provision and display the QR for ITS child.

    Production invariant: a guardian's QR action provisions the exact child
    whose consent they accepted — never whichever pending enrollment
    happens to resolve first.
    """
    (
        service,
        bot,
        user_repo,
        connection_repo,
        links,
        _consents,
    ) = _make_linked_service()
    parent_id, child_a = await _prepare_pending_enrollment(service, user_repo, links)
    token_a = _authorize_token(bot)
    await service.handle_onboarding_authorize(PARENT_PHONE, "evt-a", token_a)

    # Second enrollment for the same guardian (contact path).
    child_b = await _present_second_enrollment(service, user_repo, links, parent_id)
    token_b = _authorize_token(bot, occurrence=1)
    await service.handle_onboarding_authorize(PARENT_PHONE, "evt-b", token_b)

    # Both enrollments are authorized; each got a child-bound QR button.
    qr_buttons = [
        (phone, [str(b["id"]) for b in buttons])
        for phone, _body, buttons in bot.sent_buttons
        if any(str(b["id"]).startswith("onboarding:show_qr:") for b in buttons)
    ]
    assert [ids for _p, ids in qr_buttons if f":{child_a}" in ids[0]]
    assert [ids for _p, ids in qr_buttons if f":{child_b}" in ids[0]]

    # Clicking child A's QR button provisions A — and only A.
    await service.handle_onboarding_show_qr(PARENT_PHONE, child_a)
    await asyncio.sleep(0.3)
    conn_a = await connection_repo.get_by_user(child_a)
    assert conn_a is not None
    assert await connection_repo.get_by_user(child_b) is None

    # Clicking child B's QR button provisions B.
    await service.handle_onboarding_show_qr(PARENT_PHONE, child_b)
    await asyncio.sleep(0.3)
    conn_b = await connection_repo.get_by_user(child_b)
    assert conn_b is not None
    # No duplicate session for child A on its second click path.
    assert (await connection_repo.get_by_user(child_a)).id == conn_a.id


async def test_show_qr_legacy_button_resolves_authorized_enrollment():
    """Legacy (token-less) show_qr buttons keep the pre-binding behavior:
    they resolve the guardian's authorized pending enrollment — existing
    users' in-flight buttons and reconnect flows keep working."""
    (
        service,
        bot,
        user_repo,
        connection_repo,
        links,
        _consents,
    ) = _make_linked_service()
    _parent_id, child_a = await _prepare_pending_enrollment(service, user_repo, links)
    token_a = _authorize_token(bot)
    await service.handle_onboarding_authorize(PARENT_PHONE, "evt-a", token_a)

    # A legacy button click (no child id) still provisions an authorized child.
    await service.handle_onboarding_show_qr(PARENT_PHONE)
    await asyncio.sleep(0.3)
    assert await connection_repo.get_by_user(child_a) is not None


async def test_show_qr_foreign_child_id_fails_closed():
    """A show_qr callback for a child the requester does not guard fails
    closed — no provisioning, no information leak."""
    (
        service,
        bot,
        user_repo,
        connection_repo,
        links,
        _consents,
    ) = _make_linked_service()
    _parent_id, child_a = await _prepare_pending_enrollment(service, user_repo, links)
    token_a = _authorize_token(bot)
    await service.handle_onboarding_authorize(PARENT_PHONE, "evt-a", token_a)

    other_child = await user_repo.create_user(
        "+972546610659", first_name="זר", onboarding_status="active"
    )
    await service.handle_onboarding_show_qr(PARENT_PHONE, other_child)
    await asyncio.sleep(0.05)
    assert await connection_repo.get_by_user(other_child) is None
    assert await connection_repo.get_by_user(child_a) is None
    assert any("איש הקשר" in text for _p, text in bot.sent)


async def test_show_qr_unauthorized_enrollment_re_presents_consent():
    """A QR button for an enrollment whose consent was never completed
    re-presents the consent request instead of a QR."""
    (
        service,
        bot,
        user_repo,
        connection_repo,
        links,
        _consents,
    ) = _make_linked_service()
    _parent_id, child_a = await _prepare_pending_enrollment(service, user_repo, links)

    await service.handle_onboarding_show_qr(PARENT_PHONE, child_a)
    await asyncio.sleep(0.05)
    assert await connection_repo.get_by_user(child_a) is None
    assert any(
        any(str(b["id"]).startswith("onboarding:authorize:") for b in buttons)
        for _p, body, buttons in bot.sent_buttons
        if "Echo Guard" in body
    )


# --- Post-commit failure recovery ---------------------------------------------


async def test_consent_commits_message_fails_restart_then_retry_resumes():
    """REGRESSION (post-commit recovery): the consent transaction commits,
    the next WhatsApp message fails, the app restarts — the guardian's
    retry must resume WITHOUT a duplicate consent record or re-consent.

    Production invariant: acceptance is exactly-once; message delivery is
    at-least-once (the provider retries the failed webhook / the guardian
    re-clicks) and always converges on the authorized state.
    """
    (
        service,
        bot,
        user_repo,
        connection_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)
    token = _authorize_token(bot)

    # The consent transaction commits; the post-commit scan-instructions
    # message fails (webhook returns an error; provider will redeliver).
    bot.fail_next_send_text = True
    with pytest.raises(RuntimeError, match="send_text boom"):
        await service.handle_onboarding_authorize(PARENT_PHONE, "evt-recover", token)

    # Commit is durable: link authorized, exactly ONE consent record.
    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is not None
    assert (
        len(
            await consents.get_for_pair(
                guardian_user_id=parent_id, child_user_id=child_id
            )
        )
        == 1
    )

    # Application restarts (new service instance over the same durable
    # state). The guardian re-clicks the SAME challenge with a NEW event.
    green_client = FakeGreenClient()
    restarted = OnboardingService(
        bot=bot,
        user_repo=user_repo,
        connection_repo=connection_repo,
        provisioner=GreenProvisioner(
            client=green_client, credential_resolver=connection_repo
        ),
        green_client=green_client,
        webhook_base_url=BASE_URL,
        poll_interval=0.01,
        poll_max_attempts=2,
        guardian_child_links=links,
        guardian_consents=consents,
    )
    await restarted.handle_onboarding_authorize(PARENT_PHONE, "evt-retry", token)
    await restarted.handle_onboarding_authorize(PARENT_PHONE, "evt-recover", token)

    # No duplicate consent, no re-consent prompt, QR flow resumed.
    records = await consents.get_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert len(records) == 1
    assert not any(
        any(str(b["id"]).startswith("onboarding:authorize:") for b in buttons)
        for _p, body, buttons in bot.sent_buttons
        if "Echo Guard" in body and bot.sent_buttons.index((_p, body, buttons)) > 0
    )
    assert any(
        any(str(b["id"]) == f"onboarding:show_qr:{child_id}" for b in buttons)
        for _p, _body, buttons in bot.sent_buttons
    )

    # QR provisioning resumes exactly once for the child.
    await restarted.handle_onboarding_show_qr(PARENT_PHONE, child_id)
    await restarted.handle_onboarding_show_qr(PARENT_PHONE, child_id)
    await asyncio.sleep(0.3)
    conn = await connection_repo.get_by_user(child_id)
    assert conn is not None


async def test_consent_disclosure_send_failure_after_challenge_persisted():
    """REGRESSION: the challenge persists, then the disclosure message
    fails to send. Re-entry presents a fresh challenge; the stale open
    challenge from the failed send is superseded and cannot be consumed
    out of band; nothing is authorized."""
    (
        service,
        bot,
        user_repo,
        _connection_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id = await user_repo.create_user(
        PARENT_PHONE, first_name="דנה", onboarding_status="active"
    )
    child_id = await user_repo.create_user(
        CHILD_PHONE, first_name="אוריה", onboarding_status="active"
    )
    await links.upsert_pending(
        guardian_user_id=parent_id,
        child_user_id=child_id,
        now=datetime.now(timezone.utc),
    )

    # Challenge persists, then the interactive message fails to send.
    bot.fail_next_send_buttons = True
    with pytest.raises(RuntimeError, match="send_buttons boom"):
        await service._start_guardian_onboarding(PARENT_PHONE)

    # Guardian re-enters the flow; a fresh challenge is presented.
    await service._start_guardian_onboarding(PARENT_PHONE)
    tokens = [
        str(button["id"]).removeprefix("onboarding:authorize:")
        for _p, _body, buttons in bot.sent_buttons
        for button in buttons
        if str(button["id"]).startswith("onboarding:authorize:")
    ]
    assert len(tokens) == 1  # only the successful presentation was delivered
    [t for t in tokens]
    # The failed-send challenge exists in the store and is superseded.
    all_challenges = [c for c in consents._challenges.values()]
    assert len(all_challenges) == 2
    assert all_challenges[0].status == "superseded"

    # Only the delivered challenge can be consumed; nothing authorized yet.
    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is None


# --- Revocation and re-enrollment ----------------------------------------------


async def test_revoked_then_re_enrolled_pair_requires_fresh_consent():
    """REGRESSION: re-enrolling a revoked pair is a FRESH enrollment.

    Production invariant: old authorization state (link authorization,
    consumed challenges, provider events) can never authorize the new
    enrollment — a new consent presentation is required.
    """
    (
        service,
        bot,
        user_repo,
        _connection_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id, child_id = await _prepare_pending_enrollment(service, user_repo, links)
    token = _authorize_token(bot)
    await service.handle_onboarding_authorize(PARENT_PHONE, "evt-first", token)
    assert (
        len(
            await consents.get_for_pair(
                guardian_user_id=parent_id, child_user_id=child_id
            )
        )
        == 1
    )

    # Revoke the enrollment (direct state change — no public revoke API).
    from dataclasses import replace as _replace

    current = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert current is not None
    links._links[(parent_id, child_id)] = _replace(current, status="revoked")

    # Re-enroll the same pair: authorization state is RESET.
    re_enrolled = await links.upsert_pending(
        guardian_user_id=parent_id,
        child_user_id=child_id,
        now=datetime.now(timezone.utc),
    )
    assert re_enrolled.status.value == "pending"
    assert re_enrolled.guardian_authorized_at is None

    # Replaying the consumed challenge and the old provider event both
    # fail closed — no authorization, no new consent records.
    await service.handle_onboarding_authorize(PARENT_PHONE, "evt-replay", token)
    await service.handle_onboarding_authorize(PARENT_PHONE, "evt-first", token)
    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is None
    assert (
        len(
            await consents.get_for_pair(
                guardian_user_id=parent_id, child_user_id=child_id
            )
        )
        == 1
    )  # only the original acceptance

    # A fresh presentation + acceptance authorizes the new enrollment.
    # (The rejected replays above each triggered a fresh consent request,
    # superseding those tokens — click the LATEST delivered button.)
    await service._start_guardian_onboarding(PARENT_PHONE)
    fresh_token = _authorize_token(bot)
    await service.handle_onboarding_authorize(PARENT_PHONE, "evt-second", fresh_token)
    link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert link is not None and link.guardian_authorized_at is not None
    records = await consents.get_for_pair(
        guardian_user_id=parent_id, child_user_id=child_id
    )
    assert [r.provider_event_id for r in records] == ["evt-first", "evt-second"]


# --- Existing customers (pre-migration-0069) ---------------------------------


async def test_pre_migration_customer_stays_active_and_notified():
    """REGRESSION (existing customers): a guardian-child link authorized and
    activated BEFORE the consent tables existed keeps working end-to-end.

    Production invariant: migrations 0069-0071 change nothing for existing
    enrollments — no re-consent prompt, no fabricated consent records,
    notifications keep flowing.
    """
    (
        service,
        bot,
        user_repo,
        connection_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id = await user_repo.create_user(
        PARENT_PHONE, first_name="דנה", onboarding_status="active"
    )
    child_id = await user_repo.create_user(
        CHILD_PHONE, first_name="אוריה", onboarding_status="active"
    )
    # Pre-0069 state: authorized + activated link, connected child, NO
    # consent records and NO challenges.
    await links.authorize_guardian(
        guardian_user_id=parent_id,
        child_user_id=child_id,
        now=datetime.now(timezone.utc),
    )
    await links.activate(
        guardian_user_id=parent_id,
        child_user_id=child_id,
        now=datetime.now(timezone.utc),
    )
    from echo_v2.persistence.whatsapp_connections import StoredConnection
    from echo_v2.ports.whatsapp import ConnectionRef, ProviderCredentials

    await connection_repo.save(
        StoredConnection(
            user_id=child_id,
            ref=ConnectionRef("waha", "echo-0042"),
            credentials=ProviderCredentials(data=b""),
            webhook_token_hash=b"",
            status=ConnectionStatus.CONNECTED,
        )
    )
    assert (
        await consents.get_for_pair(guardian_user_id=parent_id, child_user_id=child_id)
        == []
    )

    # The active link still delivers guard notifications (assessment →
    # parent notification through the real delivery service).
    from echo_v2.persistence.guard_repositories import InMemoryGuardChatStateRepository
    from echo_v2.persistence.guard_simple_repositories import (
        InMemoryGuardSimpleAssessmentCommitRepository,
        InMemoryGuardSimpleAssessmentRepository,
    )
    from echo_v2.persistence.parent_attention_delivery import (
        InMemoryParentAttentionDeliveryOutcomeRepository,
        InMemoryParentAttentionDeliveryRepository,
    )
    from echo_v2.persistence.scheduled_actions import InMemoryScheduledActionRepository
    from echo_v2.services.guard_simple_worker import GuardSimpleAnalysisWorker

    states = InMemoryGuardChatStateRepository()
    await states.upsert_on_message(
        child_user_id=child_id,
        chat_id="friend@c.us",
        observed_at=datetime.now(timezone.utc),
        next_analysis_at=datetime.now(timezone.utc),
        pending_since=datetime.now(timezone.utc),
        connection_id="echo-0042",
    )

    class _Users:
        async def get_user_info_by_id(self, user_id: str):
            return ("Asia/Jerusalem", "אוריה")

        async def get_phone_by_id(self, user_id: str):
            return await user_repo.get_phone_by_id(user_id)

    assessments = InMemoryGuardSimpleAssessmentRepository()
    outcomes = InMemoryParentAttentionDeliveryOutcomeRepository()
    actions = InMemoryScheduledActionRepository()
    scheduled: list[dict] = []

    class _Scheduling:
        async def create_once(self, **kwargs):
            scheduled.append(kwargs)
            from echo_v2.domain.scheduling import (
                ScheduledAction,
                ScheduledActionStatus,
            )

            action = ScheduledAction(
                id=f"action-{len(scheduled)}",
                user_id=kwargs["user_id"],
                type=kwargs["type"],
                execute_at_utc=kwargs["execute_at_utc"],
                timezone=kwargs["timezone_name"],
                status=ScheduledActionStatus.PENDING,
                payload=kwargs["payload"],
            )
            return action, True

    from echo_v2.services.parent_attention_delivery_service import (
        ParentAttentionDeliveryService,
    )

    delivery = ParentAttentionDeliveryService(
        links=links,
        users=_Users(),  # type: ignore[arg-type]
        delivery=InMemoryParentAttentionDeliveryRepository(),
        outcomes=outcomes,
        assessments=assessments,
        actions=actions,
        scheduling=_Scheduling(),  # type: ignore[arg-type]
        enabled=True,
    )

    class _Processor:
        async def process_with_context(self, **kwargs):
            from echo_v2.domain.guard_simple import (
                ChildRole,
                SafetyAssessment,
                SimpleConversation,
            )

            assessment = SafetyAssessment(
                parent_should_know=True,
                child_role=ChildRole.TARGET,
                summary="סיכום",
                reason="סיבה",
                evidence_message_ids=("m1",),
                child_user_id=kwargs["child_user_id"],
                child_name=kwargs["child_name"],
                connection_id=kwargs["connection_id"],
                chat_id=kwargs["chat_id"],
                chat_type="private",
                chat_name=None,
                created_at=datetime.now(timezone.utc),
            )
            conversation = SimpleConversation(
                child_user_id=kwargs["child_user_id"],
                child_name=kwargs["child_name"],
                chat_id=kwargs["chat_id"],
                chat_type="private",
                connection_id=kwargs["connection_id"],
                timezone="Asia/Jerusalem",
                window_start=datetime.now(timezone.utc),
                window_end=datetime.now(timezone.utc),
                monitored_child_role="child",
                pending_message_ids=("m1",),
            )
            from echo_v2.services.guard_simple_processor import (
                GuardSimplePreparedAnalysis,
            )

            return GuardSimplePreparedAnalysis(
                security_assessment=assessment,
                exposure_assessment=None,
                security_conversation=conversation,
                exposure_conversation=None,
            )

    worker = GuardSimpleAnalysisWorker(
        state_repo=states,
        processor=_Processor(),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            states, assessments, outcomes
        ),
        users=_Users(),  # type: ignore[arg-type]
        delivery=delivery,  # type: ignore[arg-type]
    )
    assert await worker.run_once() is True
    assert len(scheduled) == 1
    assert scheduled[0]["user_id"] == parent_id
    # Still no fabricated consent records.
    assert (
        await consents.get_for_pair(guardian_user_id=parent_id, child_user_id=child_id)
        == []
    )

    # Reconnect after auth loss: re-sharing the child contact offers the QR
    # again — WITHOUT a re-consent prompt (grandfathered authorization).
    await connection_repo.update_status(
        ConnectionRef("waha", "echo-0042"), ConnectionStatus.PAIRING_REQUIRED, None
    )
    from echo_v2.ports.bot import BotContact, BotEvent, BotEventType

    await service.handle_parent_event(
        BotEvent(
            event_id="contact-again",
            user_phone=PARENT_PHONE,
            type=BotEventType.CONTACT,
            contact=BotContact(phone=CHILD_PHONE, name="אוריה"),
        )
    )
    assert any("מכשירים מקושרים" in t for _p, t in bot.sent)
    assert not any(
        any(str(b["id"]).startswith("onboarding:authorize:") for b in buttons)
        for _p, body, buttons in bot.sent_buttons
        if "Echo Guard" in body
    )
    assert (
        await consents.get_for_pair(guardian_user_id=parent_id, child_user_id=child_id)
        == []
    )


async def test_pre_migration_customer_enrolls_additional_child_via_consent():
    """REGRESSION: an existing (pre-0069) guardian enrolling an ADDITIONAL
    child goes through the NEW consent process for that child only."""
    (
        service,
        bot,
        user_repo,
        _connection_repo,
        links,
        consents,
    ) = _make_linked_service()
    parent_id = await user_repo.create_user(
        PARENT_PHONE, first_name="דנה", onboarding_status="active"
    )
    first_child = await user_repo.create_user(
        CHILD_PHONE, first_name="אוריה", onboarding_status="active"
    )
    await links.authorize_guardian(
        guardian_user_id=parent_id,
        child_user_id=first_child,
        now=datetime.now(timezone.utc),
    )

    # New child enrollment → consent presentation + tokenized acceptance.
    second_child = await _present_second_enrollment(
        service, user_repo, links, parent_id
    )
    token = _authorize_token(bot)
    await service.handle_onboarding_authorize(PARENT_PHONE, "evt-new-child", token)

    second_link = await links.get_pending_for_pair(
        guardian_user_id=parent_id, child_user_id=second_child
    )
    assert second_link is not None and second_link.guardian_authorized_at is not None
    records = await consents.get_for_pair(
        guardian_user_id=parent_id, child_user_id=second_child
    )
    assert len(records) == 1 and records[0].child_user_id == second_child
    # The grandfathered first child still has NO consent record.
    assert (
        await consents.get_for_pair(
            guardian_user_id=parent_id, child_user_id=first_child
        )
        == []
    )
