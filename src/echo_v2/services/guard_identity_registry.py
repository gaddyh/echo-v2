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
persistence layer ever sees, alongside a domain-separated key
verification fingerprint that detects accidental secret changes
across restarts and workers (allocations under a changed secret are
refused — never a silently forked namespace).

Identity inputs are STRICTLY validated against the WAHA/GOWS
identifier shapes (supported namespaces, ASCII-digit user parts, one
valid ``:<digits>`` device suffix); malformed JIDs, invalid device
suffixes, unsupported namespaces and display-name-shaped values are
rejected explicitly — identifiers are never inferred from display
names. Group (``@g.us``), newsletter (``@newsletter``) and
broadcast-list (``@broadcast``) identifiers are CHAT namespaces only:
they are accepted for chat scope identities and refused for
third-party participant identities (a group/channel/list is never a
person). The bot namespace (``@bot``) is
accepted for BOTH chats and participants — an AI-assistant JID is a
legitimate 1:1 counterpart (whatsmeow ``types.ServerBot``; the Meta
AI conversation verified live on waha-01, 2026-12-26) — and is never
merged with the phone namespaces: the namespace distinction is real
(WhatsApp's derived REST layer rewrites ``@bot`` to ``@c.us``, but
the envelope truth is ``@bot``, so collapsing them would fuse two
address spaces). The known LID-vs-phone-namespace limitation (no
authoritative third-party roster) is documented in the architecture
documentation.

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
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "GUARD_IDENTITY_HMAC_SECRET_ENV",
    "CanonicalParticipantIdentity",
    "GuardIdentityExhaustionError",
    "GuardIdentityResolutionError",
    "GuardIdentitySecretError",
    "GuardIdentitySecretMismatchError",
    "GuardIdentityVerificationMissingError",
    "GuardParticipantIdentityRegistry",
    "GuardUnifiedIdentityStaging",
    "GuardUnifiedIdentityState",
    "GuardUnifiedSenderResolution",
    "canonicalize_chat_identity",
    "canonicalize_participant_identity",
    "key_verification_fingerprint",
    "parse_guard_identity_hmac_secret",
    "participant_fingerprint",
    "runtime_alias_hash",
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

# JID server namespaces with authoritative normalization rules (see
# canonicalize_participant_identity). WhatsApp addresses PEOPLE over
# three namespaces: phone-number JIDs, LIDs and bots (``@bot`` — the
# AI-assistant namespace; whatsmeow ``types.ServerBot``, verified
# live against the waha-01 Meta AI conversation, 2026-12-26: a
# digits-only user part, e.g. whatsmeow's published ``NewMetaAIJID``).
# Group (``@g.us``), newsletter (``@newsletter``) and broadcast-list
# (``@broadcast``) identifiers are CHAT identities — a value in those
# namespaces is never a third-party participant, so participant
# allocation refuses it loudly (never a silent label for the
# group/channel/list itself). The broadcast namespace accepts the
# INCOMING broadcast-list shape only: a digits-only user part — the
# opaque per-list id (whatsmeow ``IsIncomingBroadcast``: the message
# shows up in the direct chat with the sender; verified live on
# waha-01, 2026-12-27 — the parked gaddy-test broadcast-list
# message). ``status@broadcast`` (the account's own status posts)
# carries a non-digit user part and stays rejected pending the
# tracked G9 product decision. STRICT validation in
# both directions: any other namespace is rejected; extending a set
# requires live verification of the real identifier shape.
_PHONE_SERVERS = frozenset({"s.whatsapp.net", "c.us"})
_PARTICIPANT_SERVERS = _PHONE_SERVERS | {"lid", "bot"}
_CHAT_SERVERS = _PHONE_SERVERS | {"lid", "bot", "g.us", "newsletter", "broadcast"}

#: WhatsApp's legacy group-JID user part: groups created before the
#: ~November 2021 id-format change carry the CREATOR'S PHONE NUMBER, a
#: hyphen and the creation timestamp (``972508765432-1580000000@g.us``);
#: newer groups use one long numeric id (``120363012345678901@g.us``).
#: Both shapes address the SAME kind of chat (whatsmeow's ``ParseJID``
#: never restricts the group user part — the id is opaque; verified
#: live against ``gows_groups``/``gows_messages`` on the deployed
#: workers, where ordinary named groups carry both shapes, 2026-12-26).
#: Valid only in the GROUP chat namespace — a participant identity in
#: this shape is refused exactly like every other ``@g.us`` value.
_LEGACY_GROUP_USER = re.compile(r"[0-9]+-[0-9]+")

# Domain-separation tags — the first element of every canonical
# fingerprint serialization, so a scope fingerprint can never collide
# with a participant fingerprint (or with any other HMAC use of the
# same secret) regardless of component values.
_DOMAIN_SCOPE = "guard-participant-scope-v1"
_DOMAIN_PARTICIPANT = "guard-participant-v1"
# The key-verification tag: fingerprints a FIXED message, so the digest
# identifies the secret itself (used to detect accidental secret
# changes across restarts and workers — never the secret, and never
# reversible to it).
_DOMAIN_KEY_CHECK = "guard-participant-key-check-v1"


class GuardIdentitySecretError(ValueError):
    """The HMAC secret is missing or invalid.

    Raised instead of silently creating a new identity namespace: an
    unkeyed (or weakly keyed) registry would leak reversible
    identifiers. The message never embeds the supplied value.
    """


class GuardIdentityResolutionError(ValueError):
    """A sender identity could not be resolved to a canonical form.

    Raised for missing, malformed or unsupported identities — never for
    a display name treated as an identity. The message never embeds the
    raw value (no leakage through logs, exceptions or telemetry).
    """


class GuardIdentitySecretMismatchError(RuntimeError):
    """The persisted key-verification fingerprint does not match the
    currently-configured HMAC secret.

    The registry pins its first-ever allocation with a
    domain-separated verification fingerprint of the secret; a later
    allocation under a different secret — across restarts or workers —
    refuses rather than silently forking the identity namespace (a
    changed secret computes different scope/participant fingerprints,
    so every label would start over). The message names neither the
    secret nor any fingerprint. A deliberate rotation is a documented
    operator procedure, never automatic.
    """


class GuardIdentityVerificationMissingError(RuntimeError):
    """The HMAC key-verification record is missing while identity
    mappings already exist.

    The single-row ``guard_identity_key_checks`` pin is established by
    the first-ever allocation; a missing record alongside existing
    participant or external-entity mappings means the provenance of
    every existing fingerprint is unknown (the record was dropped, or
    the mappings predate the verification mechanism). Initializing a
    fresh record under the currently-configured secret could silently
    fork the identity namespace, so initialization is REFUSED — the
    operator restores the verification record or follows the
    documented rotation procedure. The message names neither the
    secret, any fingerprint nor any mapping value.
    """


class GuardIdentityExhaustionError(RuntimeError):
    """The scope's P-label space (up to ``P9999``) is exhausted.

    The participant identifier contract caps labels at four digits, so
    a scope with 9 999 allocated participants can allocate no further
    labels. Allocation fails loudly — labels are never recycled, never
    widened past the contract and never silently reused.
    """


class GuardIdentityConcurrentAllocationError(RuntimeError):
    """A staged identity commit conflicts with a concurrent allocation.

    Another worker committed new identity keys for the same scope after
    this run loaded its state, and the staged labels would collide with
    keys outside the staged map (two different people would share one
    P). Nothing was written. The caller reloads the unified state and
    re-runs — the advisory-locked single sequence guarantees the retry
    allocates fresh, non-colliding labels.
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
    identity string; ``status='missing'`` means no identity was
    available at all (blank or absent); ``status='invalid'`` means a
    value was present but is not a supported WAHA/GOWS identifier
    (malformed JID, invalid device suffix, unsupported namespace, or
    a display name). Both non-resolved statuses refuse allocation —
    the caller must treat them explicitly (never fall back to display
    names, never guess).
    """

    status: Literal["resolved", "missing", "invalid"]
    value: str | None


def _strip_device(user_part: str) -> str | None:
    """Strip one valid per-device suffix; ``None`` when malformed.

    whatsmeow JIDs may carry a single ``:<digits>`` device suffix
    (``user:0@lid``, ``972...:70@s.whatsapp.net``). The device is not
    part of the account identity, but a non-numeric device segment, an
    empty one, or a second colon is not a JID shape WhatsApp emits —
    strict validation rejects it instead of silently truncating.
    """
    if ":" not in user_part:
        return user_part
    user, _, device = user_part.partition(":")
    if not _DIGITS_ONLY.fullmatch(device):
        return None
    return user


def _canonicalize(raw: str, servers: frozenset[str]) -> CanonicalParticipantIdentity:
    value = raw.strip().lower()
    if not value:
        return CanonicalParticipantIdentity("missing", None)
    if "@" not in value:
        # A bare ASCII-digit token is a phone number (some providers
        # emit senders without a server part) and maps to the phone
        # JID namespace; any other bare token (a display name shape)
        # is not an identity — display names are never identities.
        if _DIGITS_ONLY.fullmatch(value):
            return CanonicalParticipantIdentity("resolved", f"{value}@s.whatsapp.net")
        return CanonicalParticipantIdentity("invalid", None)
    user_part, _, server = value.rpartition("@")
    if server not in servers:
        # Unsupported namespace for this identity kind — never
        # allocated; extending the set requires live verification of
        # the real identifier shape.
        return CanonicalParticipantIdentity("invalid", None)
    user = _strip_device(user_part)
    if user is None:
        # Malformed device suffix (empty user, non-numeric device or a
        # second colon) — not a JID shape WhatsApp emits.
        return CanonicalParticipantIdentity("invalid", None)
    # The legacy group id (creator phone + "-" + creation timestamp)
    # is valid ONLY in the group chat namespace; participant callers
    # never pass ``g.us`` through the server check above, so this
    # stays chat-only by construction.
    legacy_group = server == "g.us" and _LEGACY_GROUP_USER.fullmatch(user)
    if not _DIGITS_ONLY.fullmatch(user) and not legacy_group:
        # Malformed user part (non-digit, or a hyphen outside the
        # legacy group shape).
        return CanonicalParticipantIdentity("invalid", None)
    if server in _PHONE_SERVERS:
        # Authoritative equivalence: the @c.us rendering and the
        # @s.whatsapp.net server form denote the SAME phone-number
        # account (verified against the WAHA session "me" object,
        # which reports one account as both) — canonicalize both to
        # the server form.
        return CanonicalParticipantIdentity("resolved", f"{user}@s.whatsapp.net")
    return CanonicalParticipantIdentity("resolved", f"{user}@{server}")


def canonicalize_participant_identity(raw: str | None) -> CanonicalParticipantIdentity:
    """Canonicalize one sender identity (JID / LID / phone form).

    Authoritative equivalences applied (same participant → same
    canonical identity → same label):

    - whitespace and case folding;
    - one valid per-device suffix stripped (``972...:70@s.whatsapp.net``
      → ``972...@s.whatsapp.net``; ``123:0@lid`` → ``123@lid``);
    - the ``@c.us`` phone rendering equals the ``@s.whatsapp.net``
      server form (one account, two renderings);
    - a bare ASCII-digit token (providers that emit senders without
      a server part) equals its ``@s.whatsapp.net`` phone JID.

    The bot namespace (``…@bot``) is a FIRST-CLASS participant
    namespace, preserved verbatim and never converted to the phone
    namespaces: an AI-assistant counterpart (whatsmeow
    ``types.ServerBot`` — e.g. Meta AI) is a legitimate 1:1 sender,
    and the namespace distinction from phone JIDs is real (verified
    live on waha-01, 2026-12-26).

    STRICT validation — anything else resolves to ``invalid`` and
    allocation is refused (never allocated, never silently coerced):

    - display-name-shaped values (identifiers are never inferred
      from names);
    - malformed JIDs: non-digit user parts (``+``-prefixed numbers,
      letters), invalid device suffixes (``user:abc@…``,
      ``user:0:1@…``), empty user parts;
    - unsupported namespaces (unknown servers) —
      extending the supported set requires live verification of the
      real identifier shape first;
    - group, newsletter and broadcast-list identifiers
      (``…@g.us``, ``…@newsletter``, ``…@broadcast``) — those
      namespaces address CHATS, never third-party people, so a
      participant identity in any of them is refused before any
      allocation (a label would silently stand for the group,
      channel or broadcast list itself, not a person).

    Blank/absent identities resolve to ``missing``.

    Known limitation (explicit, never silently merged): WhatsApp
    addresses the same person over TWO namespaces — phone-number JIDs
    and LIDs (``...@lid``). Echo holds no authoritative roster mapping
    LIDs to phone JIDs for third-party participants (verified: the
    GOWS envelope carries a single ``Sender`` JID with no companion
    identity field; the session ``me`` object reports both namespaces
    only for the MONITORED account; the chat-metadata sync excludes
    participants), so the same human observed once per namespace
    receives two distinct canonical identities (and two labels).
    Merging them would require identity-equivalence evidence Echo
    does not have; display names and matching digits are never used
    to infer it. See the architecture documentation for the Phase 2C
    requirements.
    """
    if not isinstance(raw, str):
        return CanonicalParticipantIdentity("missing", None)
    return _canonicalize(raw, _PARTICIPANT_SERVERS)


def canonicalize_chat_identity(raw: str | None) -> CanonicalParticipantIdentity:
    """Canonicalize one chat identity.

    Chat JIDs live in the same person namespaces as senders
    (``@lid`` private chats, phone-JID private chats, ``@bot``
    AI-assistant chats — preserved verbatim, never converted to
    ``@c.us``) PLUS the chat-only namespaces ``@g.us`` (groups),
    ``@newsletter`` (channels) and ``@broadcast`` (incoming
    broadcast-list messages), so the authoritative equivalences of
    :func:`canonicalize_participant_identity` apply unchanged and the
    chat-only namespaces are additionally accepted here (they are
    rejected for participants — a group/channel/list identifier is
    never a person). In the group namespace the LEGACY id shape is equally
    valid: ``<creator-phone>-<creation-timestamp>@g.us`` (groups
    created before WhatsApp's ~Nov-2021 format change; verified live
    against deployed ``gows_groups``/``gows_messages``) canonicalizes
    verbatim with its full composite user part — the id is opaque, so
    no equivalence is inferred between the creator phone and the
    group. In the broadcast namespace only the digits-only user part
    (the opaque per-list id of an incoming broadcast-list message —
    whatsmeow ``IsIncomingBroadcast``: it shows up in the direct chat
    with the sender; verified live on waha-01, 2026-12-27) resolves,
    preserved verbatim — the list id is never mapped to the sender
    and never merged with the phone namespaces. ``status@broadcast``
    (the account's own status posts — non-digit user part) stays
    rejected: that is the separate, still-open G9 product decision.
    The same canonicalization must be used for a chat by
    every caller, or one physical chat could split into two registry
    scopes.
    """
    if not isinstance(raw, str):
        return CanonicalParticipantIdentity("missing", None)
    return _canonicalize(raw, _CHAT_SERVERS)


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


def key_verification_fingerprint(secret: bytes) -> str:
    """The domain-separated key-verification fingerprint of the secret.

    An HMAC over a FIXED message (``guard-participant-key-check-v1``),
    so the digest deterministically identifies the secret without
    being reversible to it and without depending on any child, chat or
    participant value. The registry persists this fingerprint once
    (its first-ever allocation) and refuses later allocations under a
    different secret — detecting accidental ``GUARD_IDENTITY_HMAC_SECRET``
    changes across restarts and workers before they can silently fork
    the identity namespace. Never the secret itself, never logged.
    """
    key = _validate_secret(secret)
    return _hmac_sha256_hex(key, _canonical_json([_DOMAIN_KEY_CHECK]))


# ---------------------------------------------------------------------------
# Unified identity namespace (Phase 2C revision)
# ---------------------------------------------------------------------------

_UNIFIED_NAME_MAX = 128
_NAME_KEY_DIGIT_RUN = re.compile(r"[0-9]{4,}")


def runtime_alias_hash(secret: bytes, scope: str, name: str) -> str:
    """The pinned runtime's entity-alias hash of one name (no allocation).

    The durable key of a ``name``-kind row — domain-separated from every
    sender/scope fingerprint (the runtime's own ``[scope, "entity",
    normalized-name]`` serialization), so the runtime reuses exactly the
    labels Echo persisted: a person mentioned in a previous batch keeps
    their P even when not sending in the current one. Never a plaintext
    name, never reversible without the secret.
    """
    key = _validate_secret(secret)
    if not isinstance(scope, str) or not scope.strip():
        raise GuardIdentityResolutionError("a scope is required for a name key")
    if not isinstance(name, str) or not name.strip():
        raise GuardIdentityResolutionError("a name is required for a name key")
    from guardmyteen_ai.identity_pseudonymizer import ChatIdentityRegistry

    digest = ChatIdentityRegistry(key=key, scope=scope).alias_hash(name)
    return str(digest)


def _linkable_push_name(push_name: str | None) -> bool:
    """A push name usable as identity-LINKAGE evidence.

    Name-shaped only — identifier-shaped values (phone numbers, JID/LID
    shapes) are never linkage evidence. A matching push name is
    supporting evidence for reusing a P, never proof that two distinct
    WhatsApp sender identifiers are the same person (the linkage is
    exclusive per label).
    """
    if not isinstance(push_name, str) or not push_name.strip():
        return False
    if len(push_name) > _UNIFIED_NAME_MAX or "@" in push_name:
        return False
    return not _NAME_KEY_DIGIT_RUN.search(push_name)


def _require_resolved_chat(chat_id: str) -> str:
    chat = canonicalize_chat_identity(chat_id)
    if chat.status != "resolved" or chat.value is None:
        raise GuardIdentityResolutionError(
            "chat identity is missing, malformed or unsupported — "
            "no participant label can be allocated"
        )
    return chat.value


@dataclass(frozen=True)
class GuardUnifiedIdentityState:
    """The loaded durable unified state of one (child, chat) scope.

    ``sender_keys`` maps sender-identifier fingerprints to P labels;
    ``name_keys`` maps the pinned runtime's entity-alias hashes to P
    labels. ONE allocation sequence produced every label (no separate
    counters); the same P may appear in both maps when a sender key is
    linked to a person already known by name. The state never carries a
    secret, a plaintext name or a raw identifier.
    """

    scope: str
    sender_keys: Mapping[str, str] = field(default_factory=dict)
    name_keys: Mapping[str, str] = field(default_factory=dict)
    collision_keys: Mapping[str, Sequence[str]] = field(default_factory=dict)
    next_label: int = 1
    runtime_version: str = ""
    key_fingerprint: str = ""

    @property
    def alias_candidates(self) -> dict[str, list[str]]:
        """Every persisted name/alias association (hash → labels).

        The full historical candidate index for deterministic
        alternative-identity resolution: unique-label names as
        single-label entries plus the collision entries. Seeding the
        runtime registry uses only ``name_keys`` (a dict cannot carry
        several labels per hash); the AMENDMENT layer uses this
        complete view.
        """
        candidates = {h: [label] for h, label in self.name_keys.items()}
        for h, labels in self.collision_keys.items():
            candidates.setdefault(h, []).extend(labels)
        return candidates

    @property
    def labels(self) -> set[str]:
        return (
            set(self.sender_keys.values())
            | set(self.name_keys.values())
            | {label for labels in self.collision_keys.values() for label in labels}
        )


@dataclass(frozen=True)
class GuardUnifiedIdentityStaging:
    """The staged name-key map of one pseudonymization run.

    The FULL staged entity map (existing keys unchanged plus new keys);
    the repository computes the append-only diff under the scope's
    advisory lock and refuses a label that would collide with a key
    committed by a concurrent batch after this run loaded its state
    (:class:`GuardIdentityConcurrentAllocationError` — nothing written;
    the caller reloads and re-runs). ``key_fingerprint`` binds the
    staging to the verified HMAC key the state was loaded under.
    """

    scope: str
    name_keys: Mapping[str, str]
    runtime_version: str
    key_fingerprint: str = ""


@dataclass(frozen=True)
class GuardUnifiedSenderResolution:
    """The outcome of resolving a batch's senders (canonical → label)."""

    labels: Mapping[str, str]
    linked: tuple[str, ...] = ()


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
        key_fingerprint: str,
        session: AsyncSession | None = None,
    ) -> str:
        """Return the stable label for one participant fingerprint.

        ``key_fingerprint`` is the domain-separated verification
        fingerprint of the HMAC secret (see
        :func:`key_verification_fingerprint`); implementations refuse
        allocation when it does not match the persisted one.
        """
        ...

    async def resolve_or_allocate_batch(
        self,
        *,
        monitored_child_id: str,
        scope_hash: str,
        participant_hashes: Sequence[str],
        key_fingerprint: str,
        session: AsyncSession | None = None,
    ) -> dict[str, str]:
        """Return participant fingerprint → label for a batch.

        Idempotent: already-mapped fingerprints return their existing
        labels; unmapped ones receive the next permanent labels in
        input order, allocated atomically for the whole batch.
        """
        ...

    async def load_unified(
        self,
        *,
        monitored_child_id: str,
        scope_hash: str,
        key_fingerprint: str,
    ) -> tuple[dict[str, str], dict[str, str], dict[str, list[str]]]:
        """``(sender_rows, name_rows, collision_rows)``.

        ``sender_rows``/``name_rows`` are ``{key hash: P label}``;
        ``collision_rows`` maps name hashes associated with SEVERAL
        labels to their sorted label lists. Read-only; verifies the
        HMAC key first (a changed secret refuses loudly — the
        fingerprints were computed under it).
        """
        ...

    async def resolve_or_allocate_senders(
        self,
        *,
        monitored_child_id: str,
        scope_hash: str,
        participant_hashes: Sequence[tuple[str, str | None]],
        key_fingerprint: str,
        session: AsyncSession | None = None,
    ) -> dict[str, tuple[str, bool]]:
        """Resolve sender fingerprints to labels, with exclusive name
        linkage (Phase 2C revision).

        ``participant_hashes`` carries ``(sender fingerprint, name-key
        hash or None)`` per distinct sender in input order. A sender
        without a mapping whose name key exists links to that P —
        exclusively: a label already bound to a different sender key is
        never re-linked (distinct WhatsApp senders are never merged
        because their names match). Returns ``{sender fingerprint:
        (label, linked)}``.
        """
        ...

    async def commit_staged_name_keys(
        self,
        *,
        monitored_child_id: str,
        scope_hash: str,
        name_keys: Mapping[str, str],
        key_fingerprint: str,
        session: AsyncSession | None = None,
    ) -> int:
        """Append new name-key rows; returns the number inserted.

        Append-only and idempotent: an already-present identical key is
        a no-op; a key mapped to a different label is refused. Labels
        must satisfy the P contract (the shared sequence never
        recycles).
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
        # The verification fingerprint of the secret — passed to every
        # allocation so the persistence layer can refuse a changed
        # secret before it silently forks the identity namespace.
        self._key_fingerprint = key_verification_fingerprint(self._secret)

    @property
    def hmac_secret(self) -> bytes:
        """The dedicated HMAC key (never logged, never persisted)."""
        return self._secret

    @property
    def key_fingerprint(self) -> str:
        """The secret's verification fingerprint (an HMAC, never the secret)."""
        return self._key_fingerprint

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
                "sender identity is missing, malformed or unsupported — "
                "no participant label can be allocated (identifiers are "
                "never inferred from display names)"
            )
        chat = canonicalize_chat_identity(chat_id)
        if chat.status != "resolved" or chat.value is None:
            raise GuardIdentityResolutionError(
                "chat identity is missing, malformed or unsupported — "
                "no participant label can be allocated"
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
            key_fingerprint=self._key_fingerprint,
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
                    "a sender identity in the batch is missing, malformed "
                    "or unsupported — no participant label can be "
                    "allocated (identifiers are never inferred from "
                    "display names)"
                )
            if identity.value not in seen:
                seen.add(identity.value)
                identities.append(identity.value)
        chat = canonicalize_chat_identity(chat_id)
        if chat.status != "resolved" or chat.value is None:
            raise GuardIdentityResolutionError(
                "chat identity is missing, malformed or unsupported — "
                "no participant label can be allocated"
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
            key_fingerprint=self._key_fingerprint,
            session=session,
        )
        _logger.info("participant identity batch resolved participants=%d", len(labels))
        return {
            identity: labels[participant_hash]
            for identity, participant_hash in zip(identities, hashes, strict=True)
        }

    # -- unified namespace (Phase 2C revision) ------------------------------

    async def load_unified_state(
        self,
        monitored_child_id: str,
        chat_id: str,
    ) -> GuardUnifiedIdentityState:
        """The durable unified state of one scope (read-only)."""
        canonical_chat = _require_resolved_chat(chat_id)
        return await self.load_unified_state_by_scope(
            monitored_child_id,
            scope_fingerprint(
                self._secret,
                monitored_child_id=monitored_child_id,
                canonical_chat_id=canonical_chat,
            ),
        )

    async def load_unified_state_by_scope(
        self,
        monitored_child_id: str,
        scope_hash: str,
    ) -> GuardUnifiedIdentityState:
        """The durable unified state of one scope, by its fingerprint.

        The scope fingerprint is the only representation persisted by
        the stable pipeline (the pseudonymized chat id carries it), so
        post-ingestion consumers load state WITHOUT the raw chat
        identifier.
        """
        if not isinstance(scope_hash, str) or not scope_hash.strip():
            raise GuardIdentityResolutionError("a scope fingerprint is required")
        from guardmyteen_ai.identity_pseudonymizer import (
            VERSION as RUNTIME_VERSION,
        )

        sender_rows, name_rows, collision_rows = await self._repository.load_unified(
            monitored_child_id=monitored_child_id,
            scope_hash=scope_hash,
            key_fingerprint=self._key_fingerprint,
        )
        labels = [
            int(label[1:])
            for label in (
                *sender_rows.values(),
                *name_rows.values(),
                *(l for ls in collision_rows.values() for l in ls),
            )
        ]
        return GuardUnifiedIdentityState(
            scope=scope_hash,
            sender_keys=sender_rows,
            name_keys=name_rows,
            collision_keys=collision_rows,
            next_label=(max(labels) + 1) if labels else 1,
            runtime_version=str(RUNTIME_VERSION),
            key_fingerprint=self._key_fingerprint,
        )

    async def resolve_or_allocate_senders(
        self,
        monitored_child_id: str,
        chat_id: str,
        senders: Iterable[tuple[str | None, str | None]],
        *,
        session: AsyncSession | None = None,
    ) -> GuardUnifiedSenderResolution:
        """Resolve a batch's inbound senders to P labels, with linkage.

        ``senders`` carries ``(raw sender identifier, push name)`` pairs.
        A sender identifier is canonicalized strictly (never inferred
        from a display name); an unmapped sender whose name-shaped push
        name matches a persisted name key links to that P — exclusively
        (a label already bound to a different sender key never
        re-links). Returns canonical identity → label.
        """
        resolved: list[tuple[str, str | None]] = []
        seen: set[str] = set()
        for raw, push_name in senders:
            identity = canonicalize_participant_identity(raw)
            if identity.status != "resolved" or identity.value is None:
                raise GuardIdentityResolutionError(
                    "a sender identity is missing, malformed or unsupported — "
                    "no participant label can be allocated (identifiers are "
                    "never inferred from display names)"
                )
            if identity.value not in seen:
                seen.add(identity.value)
                resolved.append((identity.value, push_name))
        if not resolved:
            return GuardUnifiedSenderResolution(labels={})
        canonical_chat = _require_resolved_chat(chat_id)
        scope_hash = scope_fingerprint(
            self._secret,
            monitored_child_id=monitored_child_id,
            canonical_chat_id=canonical_chat,
        )
        fingerprints = {
            canonical: participant_fingerprint(
                self._secret,
                scope_hash=scope_hash,
                canonical_participant_id=canonical,
            )
            for canonical, _ in resolved
        }
        name_hashes: dict[str, str | None] = {
            canonical: (
                runtime_alias_hash(self._secret, scope_hash, push_name or "")
                if _linkable_push_name(push_name)
                else None
            )
            for canonical, push_name in resolved
        }
        labels = await self._repository.resolve_or_allocate_senders(
            monitored_child_id=monitored_child_id,
            scope_hash=scope_hash,
            participant_hashes=[
                (fingerprints[canonical], name_hashes[canonical])
                for canonical, _ in resolved
            ],
            key_fingerprint=self._key_fingerprint,
            session=session,
        )
        _logger.info(
            "unified sender resolution participants=%d linked=%d",
            len(labels),
            sum(1 for _, linked in labels.values() if linked),
        )
        return GuardUnifiedSenderResolution(
            labels={
                canonical: labels[fingerprints[canonical]][0]
                for canonical, _ in resolved
            },
            linked=tuple(
                canonical
                for canonical, _ in resolved
                if labels[fingerprints[canonical]][1]
            ),
        )

    def staged_identity_state(
        self,
        state: GuardUnifiedIdentityState,
        staged_entities: Mapping[str, str],
    ) -> GuardUnifiedIdentityStaging:
        """The staged name-key map of one pseudonymization run.

        Append-only: every previously persisted name key must survive
        unchanged; a key may never move to a different label; labels
        must satisfy the P contract (the shared sequence never
        recycles). The staging inherits the state's runtime-version and
        verified-key binding.
        """
        if not isinstance(staged_entities, Mapping):
            raise GuardIdentityResolutionError("invalid staged identity entities")
        from guardmyteen_ai.identity_pseudonymizer import (
            VERSION as RUNTIME_VERSION,
        )

        if state.runtime_version and state.runtime_version != str(RUNTIME_VERSION):
            raise GuardIdentityResolutionError(
                "the unified identity state was staged under a different "
                "identity-pseudonymization runtime version — refusing to "
                "stage it (a changed hash formula would silently fork the "
                "identity namespace)"
            )
        for key_hash, label in state.name_keys.items():
            if staged_entities.get(key_hash) != label:
                raise GuardIdentityResolutionError(
                    "the staged identity state omits or reassigns an existing "
                    "name key — staging is strictly append-only and labels "
                    "are never rotated"
                )
        for label in staged_entities.values():
            if not re.fullmatch(r"P[1-9][0-9]{0,3}", label):
                raise GuardIdentityResolutionError(
                    "a staged name label violates the participant identifier "
                    "contract — labels are never widened or recycled"
                )
        return GuardUnifiedIdentityStaging(
            scope=state.scope,
            name_keys=dict(staged_entities),
            runtime_version=str(RUNTIME_VERSION),
            key_fingerprint=state.key_fingerprint,
        )

    async def commit_staged(
        self,
        monitored_child_id: str,
        chat_id: str,
        staging: GuardUnifiedIdentityStaging,
        *,
        session: AsyncSession | None = None,
    ) -> int:
        """Persist staged name keys (idempotent, append-only)."""
        canonical_chat = _require_resolved_chat(chat_id)
        return await self.commit_staged_by_scope(
            monitored_child_id,
            scope_fingerprint(
                self._secret,
                monitored_child_id=monitored_child_id,
                canonical_chat_id=canonical_chat,
            ),
            staging,
            session=session,
        )

    async def commit_staged_by_scope(
        self,
        monitored_child_id: str,
        scope_hash: str,
        staging: GuardUnifiedIdentityStaging,
        *,
        session: AsyncSession | None = None,
    ) -> int:
        """Persist staged name keys by scope fingerprint (idempotent)."""
        if staging.key_fingerprint and staging.key_fingerprint != self._key_fingerprint:
            raise GuardIdentitySecretMismatchError(
                "the staged identity state is bound to a different "
                "GUARD_IDENTITY_HMAC_SECRET than this registry — refusing "
                "to persist it"
            )
        if staging.scope != scope_hash:
            raise GuardIdentityResolutionError("staged scope mismatch")
        return await self._repository.commit_staged_name_keys(
            monitored_child_id=monitored_child_id,
            scope_hash=scope_hash,
            name_keys=staging.name_keys,
            key_fingerprint=self._key_fingerprint,
            session=session,
        )
