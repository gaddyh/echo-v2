"""Stable participant identity registry (pseudonymization Phase 2A).

A persistent, deterministic, privacy-preserving participant identity
registry for third-party chat participants, scoped to one monitored
child + one chat. Within a scope, every authoritative sender identity
receives a permanent participant label (``P1``, ``P2``, ``P3`` … — the
P identifier contract the Cognitive Analyzer participant-identifier
shape enforces, ``P[1-9][0-9]{0,3}``) that never depends on message
order, analysis windows, batch boundaries, wall-clock time, display
names, WAHA worker assignment, session identity or application
restarts. Labels are never rotated and never recycled; the mapping is
append-only for the lifetime of the scope.

Privacy boundary (what the registry never stores): original phone
numbers, JIDs, LIDs or participant names, and no reversible mapping.
Scope and participant identities are keyed by domain-separated
HMAC-SHA256 fingerprints computed with a dedicated secret
(``GUARD_IDENTITY_HMAC_SECRET``). Unkeyed hashes are never used — a
bare digest of a phone-number JID space would be trivially
recoverable. The fingerprints are the only identity-bearing columns the
persistence layer ever sees.

Monitored-child contract: the registry allocates third-party
identities ONLY. The monitored child is identified explicitly and
authoritatively by message direction (outbound on the monitored
connection) — never through this registry, never by display-name
comparison, and never assigned a P label. Callers must not submit the
monitored child's own identity for allocation.

Standalone by design (Phase 2A): nothing in the production ingestion
or analysis pipeline constructs this service yet — Phase 2C wires it
into ingestion so identity mappings and messages commit atomically.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "GUARD_IDENTITY_HMAC_SECRET_ENV",
    "CanonicalParticipantIdentity",
    "GuardIdentityExhaustionError",
    "GuardIdentityResolutionError",
    "GuardIdentitySecretError",
    "GuardParticipantIdentityRegistry",
    "canonicalize_chat_identity",
    "canonicalize_participant_identity",
    "parse_guard_identity_hmac_secret",
    "participant_fingerprint",
    "scope_fingerprint",
]

_logger = logging.getLogger("echo_v2.services.guard_identity_registry")

#: Environment variable carrying the dedicated HMAC secret. Required
#: only when the registry is actually constructed (Phase 2C wiring) —
#: legacy deployments run without it.
GUARD_IDENTITY_HMAC_SECRET_ENV = "GUARD_IDENTITY_HMAC_SECRET"

#: Minimum accepted secret length in bytes. The secret is the ONLY
#: thing standing between the registry and fingerprint recovery, so
#: weak secrets are rejected, never warned about.
_MIN_SECRET_BYTES = 32

#: Bare ASCII-digit tokens are phone numbers (some providers emit
#: senders without a server part); anything else without a server
#: part is not an identity we can canonically resolve.
_DIGITS_ONLY = re.compile(r"[0-9]+")

# Domain-separation tags — the first element of every canonical
# fingerprint serialization, so a scope fingerprint can never collide
# with a participant fingerprint (or with any other HMAC use of the
# same secret) regardless of component values.
_DOMAIN_SCOPE = "guard-participant-scope-v1"
_DOMAIN_PARTICIPANT = "guard-participant-v1"

# JID server namespaces with authoritative normalization rules (see
# canonicalize_participant_identity). WhatsApp addresses people over
# two namespaces: phone-number JIDs and LIDs.
_PHONE_SERVERS = frozenset({"s.whatsapp.net", "c.us"})
_KNOWN_SERVERS = _PHONE_SERVERS | {"lid", "g.us", "newsletter", "broadcast"}


class GuardIdentitySecretError(ValueError):
    """The HMAC secret is missing or invalid.

    Raised instead of silently creating a new identity namespace: an
    unkeyed (or weakly keyed) registry would leak reversible
    identifiers. The message never embeds the supplied value.
    """


class GuardIdentityResolutionError(ValueError):
    """A sender identity could not be resolved to a canonical form.

    The message never embeds the raw value (no leakage through logs,
    exceptions or telemetry).
    """


class GuardIdentityExhaustionError(RuntimeError):
    """The scope's P-label space (up to ``P9999``) is exhausted.

    The participant identifier contract caps labels at four digits, so
    a scope with 9 999 allocated participants can allocate no further
    labels. Allocation fails loudly — labels are never recycled, never
    widened past the contract and never silently reused.
    """


def parse_guard_identity_hmac_secret(value: str | None) -> bytes:
    """Validate ``GUARD_IDENTITY_HMAC_SECRET`` and return the key bytes.

    The secret is the raw string bytes (UTF-8) after stripping
    surrounding whitespace; generate it with e.g.
    ``openssl rand -hex 32``. A missing, blank or under-length secret
    raises :class:`GuardIdentitySecretError` — a registry without a
    valid secret must never start a new identity namespace. The error
    message names the environment variable and the requirement, never
    the supplied value.
    """
    if value is None or not value.strip():
        raise GuardIdentitySecretError(
            f"{GUARD_IDENTITY_HMAC_SECRET_ENV} is required for the "
            "participant identity registry (generate one with "
            "'openssl rand -hex 32'); refusing to create an identity "
            "namespace without a dedicated secret"
        )
    raw = value.strip()
    if len(raw.encode("utf-8")) < _MIN_SECRET_BYTES:
        raise GuardIdentitySecretError(
            f"{GUARD_IDENTITY_HMAC_SECRET_ENV} must be at least "
            f"{_MIN_SECRET_BYTES} bytes (generate one with "
            "'openssl rand -hex 32'); refusing to create an identity "
            "namespace with a weak secret"
        )
    return raw.encode("utf-8")


def _validate_secret(secret: bytes) -> bytes:
    if not isinstance(secret, (bytes, bytearray)) or len(secret) < _MIN_SECRET_BYTES:
        raise GuardIdentitySecretError(
            "the participant identity registry requires a dedicated "
            f"HMAC secret of at least {_MIN_SECRET_BYTES} bytes; "
            "refusing to create an identity namespace without one"
        )
    return bytes(secret)


@dataclass(frozen=True)
class CanonicalParticipantIdentity:
    """The canonical form of one participant (or chat) identity.

    ``status='resolved'`` carries a canonical, stable, authoritative
    identity string; ``status='missing'`` means no authoritative
    identity was available (blank or absent) — the caller must treat
    that explicitly (never fall back to display names, never guess).
    """

    status: Literal["resolved", "missing"]
    value: str | None


def _strip_device(user_part: str) -> str:
    # whatsmeow JIDs may carry a per-device suffix ("user:0@lid",
    # "972...:70@s.whatsapp.net"); the device is not part of the
    # account identity.
    return user_part.split(":", 1)[0] or user_part


def _canonicalize(raw: str) -> CanonicalParticipantIdentity:
    value = raw.strip().lower()
    if not value:
        return CanonicalParticipantIdentity("missing", None)
    if "@" not in value:
        # A bare ASCII-digit token is a phone number (some providers
        # emit senders without a server part) and maps to the phone
        # JID namespace; any other bare token is not an identity we
        # can canonically resolve (display names are never identities).
        if _DIGITS_ONLY.fullmatch(value):
            return CanonicalParticipantIdentity(
                "resolved", f"{_strip_device(value)}@s.whatsapp.net"
            )
        return CanonicalParticipantIdentity("missing", None)
    user_part, _, server = value.rpartition("@")
    user_part = _strip_device(user_part)
    if not user_part:
        return CanonicalParticipantIdentity("missing", None)
    if server in _PHONE_SERVERS:
        # Authoritative equivalence: the @c.us rendering and the
        # @s.whatsapp.net server form denote the SAME phone-number
        # account (verified against the WAHA session "me" object,
        # which reports one account as both) — canonicalize both to
        # the server form.
        return CanonicalParticipantIdentity("resolved", f"{user_part}@s.whatsapp.net")
    if server in _KNOWN_SERVERS:
        return CanonicalParticipantIdentity("resolved", f"{user_part}@{server}")
    # Unknown namespace: a stable passthrough is the honest choice —
    # distinct namespaces stay distinct, nothing is silently merged.
    return CanonicalParticipantIdentity("resolved", f"{user_part}@{server}")


def canonicalize_participant_identity(raw: str | None) -> CanonicalParticipantIdentity:
    """Canonicalize one sender identity (JID / LID / phone form).

    Authoritative equivalences applied (same participant → same
    canonical identity → same label):

    - whitespace and case folding;
    - per-device suffixes stripped (``972...:70@s.whatsapp.net`` →
      ``972...@s.whatsapp.net``; ``123:0@lid`` → ``123@lid``);
    - the ``@c.us`` phone rendering equals the ``@s.whatsapp.net``
      server form (one account, two renderings);
    - a bare ASCII-digit token (providers that emit senders without
      a server part) equals its ``@s.whatsapp.net`` phone JID; any
      other bare token is NOT an identity (display names are never
      identities) and resolves to ``missing``.

    Known limitation (explicit, never silently merged): WhatsApp
    addresses the same person over TWO namespaces — phone-number JIDs
    and LIDs (``...@lid``). Echo holds no authoritative roster mapping
    LIDs to phone JIDs for third-party participants, so the same human
    observed once per namespace receives two distinct canonical
    identities (and two labels). Merging them would require identity
    equivalence evidence Echo does not have; display names are never
    used to infer it. Blank/absent identities resolve to ``missing``.
    """
    if not isinstance(raw, str):
        return CanonicalParticipantIdentity("missing", None)
    return _canonicalize(raw)


def canonicalize_chat_identity(raw: str | None) -> CanonicalParticipantIdentity:
    """Canonicalize one chat identity with the sender rules.

    Chat JIDs live in the same namespaces as senders (``@g.us``,
    ``@newsletter``, ``@lid`` private chats, phone-JID private chats),
    so the authoritative equivalences of
    :func:`canonicalize_participant_identity` apply unchanged. The
    same canonicalization must be used for a chat by every caller, or
    one physical chat could split into two registry scopes.
    """
    return canonicalize_participant_identity(raw)


def _canonical_json(parts: Sequence[str]) -> str:
    # Unambiguous canonical serialization: a JSON array of strings with
    # compact separators. JSON string escaping removes any delimiter
    # ambiguity between components (a value containing the JSON array
    # separator can never shift the field boundaries).
    return json.dumps(list(parts), ensure_ascii=False, separators=(",", ":"))


def _hmac_sha256_hex(secret: bytes, message: str) -> str:
    return hmac.new(secret, message.encode("utf-8"), hashlib.sha256).hexdigest()


def _required(value: str, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GuardIdentityResolutionError(
            f"missing {what} for identity fingerprinting"
        )
    return value.strip()


def scope_fingerprint(
    secret: bytes, *, monitored_child_id: str, canonical_chat_id: str
) -> str:
    """The domain-separated HMAC fingerprint of one registry scope.

    A scope is (monitored child, canonical chat). The fingerprint is
    the ONLY representation of the scope persisted by the registry —
    the raw chat JID never reaches storage. Domain-separated
    (``guard-participant-scope-v1`` tag first) so it can never collide
    with a participant fingerprint under the same secret.
    """
    key = _validate_secret(secret)
    child = _required(monitored_child_id, "monitored child id")
    chat = _required(canonical_chat_id, "chat identity")
    return _hmac_sha256_hex(key, _canonical_json([_DOMAIN_SCOPE, child, chat]))


def participant_fingerprint(
    secret: bytes, *, scope_hash: str, canonical_participant_id: str
) -> str:
    """The domain-separated HMAC fingerprint of one participant.

    Bound to the scope hash (the same participant identity in two
    scopes fingerprints differently), so the persisted registry never
    exposes cross-scope correlation of a participant and the
    participant mapping is unforgeable outside its scope.
    Domain-separated (``guard-participant-v1`` tag first).
    """
    key = _validate_secret(secret)
    scope = _required(scope_hash, "scope fingerprint")
    participant = _required(canonical_participant_id, "participant identity")
    return _hmac_sha256_hex(
        key, _canonical_json([_DOMAIN_PARTICIPANT, scope, participant])
    )


class GuardParticipantIdentityRepository(Protocol):
    """Persistence contract for the participant identity registry.

    Implementations allocate labels atomically under a per-scope
    transaction lock and must support caller-managed transactions (the
    ``session`` parameter) so identity mappings can commit atomically
    with the messages they belong to (Phase 2C).
    """

    async def resolve_or_allocate(
        self,
        *,
        monitored_child_id: str,
        scope_hash: str,
        participant_hash: str,
        session: AsyncSession | None = None,
    ) -> str:
        """Return the stable label for one participant fingerprint."""
        ...

    async def resolve_or_allocate_batch(
        self,
        *,
        monitored_child_id: str,
        scope_hash: str,
        participant_hashes: Sequence[str],
        session: AsyncSession | None = None,
    ) -> dict[str, str]:
        """Return participant fingerprint → label for a batch.

        Idempotent: already-mapped fingerprints return their existing
        labels; unmapped ones receive the next permanent labels in
        input order, allocated atomically for the whole batch.
        """
        ...


class GuardParticipantIdentityRegistry:
    """The standalone participant identity registry service.

    ``resolve_or_allocate`` maps one authoritative third-party sender
    identity to its permanent participant label within the
    (monitored child, chat) scope — allocating on first sight,
    returning the existing label on every later request (idempotent,
    stable across restarts, workers, sessions and time). The
    monitored child is NEVER allocated a label: callers identify the
    child explicitly by message direction (the existing authoritative
    contract) and must not submit the child's own identity here.

    The service is pure coordination: canonicalization, fingerprinting
    and the repository call. No AI calls, no ingestion coupling.
    """

    def __init__(
        self,
        repository: GuardParticipantIdentityRepository,
        *,
        hmac_secret: bytes,
    ) -> None:
        self._secret = _validate_secret(hmac_secret)
        self._repository = repository

    @property
    def hmac_secret(self) -> bytes:
        """The dedicated HMAC key (never logged, never persisted)."""
        return self._secret

    async def resolve_or_allocate(
        self,
        monitored_child_id: str,
        chat_id: str,
        sender_id: str | None,
        *,
        session: AsyncSession | None = None,
    ) -> str:
        """Resolve one third-party sender to its permanent P label.

        Raises :class:`GuardIdentityResolutionError` when the sender
        identity is missing or unresolvable — never falls back to a
        display name, never guesses. The error never embeds the raw
        value. Pass ``session`` to run the allocation inside a
        caller-managed transaction (the caller commits or rolls back).
        """
        identity = canonicalize_participant_identity(sender_id)
        if identity.status != "resolved" or identity.value is None:
            raise GuardIdentityResolutionError(
                "sender identity is missing or cannot be canonically "
                "resolved — no participant label can be allocated "
                "(never inferred from display names)"
            )
        chat = canonicalize_chat_identity(chat_id)
        if chat.status != "resolved" or chat.value is None:
            raise GuardIdentityResolutionError(
                "chat identity is missing or cannot be canonically "
                "resolved — no participant label can be allocated"
            )
        scope_hash = scope_fingerprint(
            self._secret,
            monitored_child_id=monitored_child_id,
            canonical_chat_id=chat.value,
        )
        participant_hash = participant_fingerprint(
            self._secret,
            scope_hash=scope_hash,
            canonical_participant_id=identity.value,
        )
        label = await self._repository.resolve_or_allocate(
            monitored_child_id=monitored_child_id,
            scope_hash=scope_hash,
            participant_hash=participant_hash,
            session=session,
        )
        _logger.info("participant identity resolved label=%s", label)
        return label

    async def resolve_or_allocate_batch(
        self,
        monitored_child_id: str,
        chat_id: str,
        sender_ids: Iterable[str | None],
        *,
        session: AsyncSession | None = None,
    ) -> dict[str, str]:
        """Resolve a batch of third-party senders to permanent labels.

        Returns canonical sender identity → label for every distinct
        resolvable sender (input order preserved for new
        allocations). A missing/unresolvable identity raises
        :class:`GuardIdentityResolutionError` BEFORE any allocation —
        the batch is all-or-nothing at the resolution layer, so a
        partial batch can never silently allocate. Pass ``session``
        for caller-managed transaction semantics.
        """
        identities: list[str] = []
        seen: set[str] = set()
        for raw in sender_ids:
            identity = canonicalize_participant_identity(raw)
            if identity.status != "resolved" or identity.value is None:
                raise GuardIdentityResolutionError(
                    "a sender identity in the batch is missing or cannot "
                    "be canonically resolved — no participant label can "
                    "be allocated (never inferred from display names)"
                )
            if identity.value not in seen:
                seen.add(identity.value)
                identities.append(identity.value)
        chat = canonicalize_chat_identity(chat_id)
        if chat.status != "resolved" or chat.value is None:
            raise GuardIdentityResolutionError(
                "chat identity is missing or cannot be canonically "
                "resolved — no participant label can be allocated"
            )
        if not identities:
            return {}
        scope_hash = scope_fingerprint(
            self._secret,
            monitored_child_id=monitored_child_id,
            canonical_chat_id=chat.value,
        )
        hashes = [
            participant_fingerprint(
                self._secret,
                scope_hash=scope_hash,
                canonical_participant_id=identity,
            )
            for identity in identities
        ]
        labels = await self._repository.resolve_or_allocate_batch(
            monitored_child_id=monitored_child_id,
            scope_hash=scope_hash,
            participant_hashes=hashes,
            session=session,
        )
        _logger.info("participant identity batch resolved participants=%d", len(labels))
        return {
            identity: labels[participant_hash]
            for identity, participant_hash in zip(identities, hashes, strict=True)
        }
