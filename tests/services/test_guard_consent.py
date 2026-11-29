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
        any(b["id"] == "onboarding:show_qr" for b in buttons)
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
