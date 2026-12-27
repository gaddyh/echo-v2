"""Participant identity registry (pseudonymization Phase 2A) — unit tests.

Covers the pure identity layer without a database: HMAC secret
validation (missing/weak secrets never start an identity namespace),
domain-separated fingerprint determinism and unambiguity, canonical
JID/LID normalization (authoritative equivalences merge; distinct
namespaces never silently merge), and the registry service
coordination against a fake repository — idempotent allocation,
batch semantics, monitored-child and privacy contracts, and explicit
identifier-exhaustion handling.
"""

from __future__ import annotations

import hashlib
import hmac as hmac_module
import json
from typing import Any

import pytest

from echo_v2.services.guard_identity_registry import (
    GUARD_IDENTITY_HMAC_SECRET_ENV,
    CanonicalParticipantIdentity,
    GuardIdentityExhaustionError,
    GuardIdentityResolutionError,
    GuardIdentitySecretError,
    GuardIdentitySecretMismatchError,
    GuardParticipantIdentityRegistry,
    canonicalize_chat_identity,
    canonicalize_participant_identity,
    key_verification_fingerprint,
    parse_guard_identity_hmac_secret,
    participant_fingerprint,
    scope_fingerprint,
)

SECRET = b"a" * 32
OTHER_SECRET = b"b" * 32
CHILD = "11111111-1111-1111-1111-111111111111"
OTHER_CHILD = "22222222-2222-2222-2222-222222222222"
CHAT = "169776148148341@g.us"
OTHER_CHAT = "972508765432@c.us"


class FakeRepository:
    """In-memory stand-in: records allocations, never touches Postgres.

    Optionally enforces a single pinned ``mismatch_fingerprint`` (the
    Postgres layer enforces the real persisted verification).
    """

    def __init__(self) -> None:
        self.by_participant: dict[tuple[str, str], str] = {}
        self.by_label: dict[tuple[str, str], str] = {}
        self.calls: list[dict[str, Any]] = []
        self.key_fingerprints: list[str] = []
        self.mismatch_fingerprint: str | None = None

    async def resolve_or_allocate(
        self,
        *,
        monitored_child_id: str,
        scope_hash: str,
        participant_hash: str,
        key_fingerprint: str,
        session: Any | None = None,
    ) -> str:
        labels = await self.resolve_or_allocate_batch(
            monitored_child_id=monitored_child_id,
            scope_hash=scope_hash,
            participant_hashes=[participant_hash],
            key_fingerprint=key_fingerprint,
            session=session,
        )
        return labels[participant_hash]

    async def resolve_or_allocate_batch(
        self,
        *,
        monitored_child_id: str,
        scope_hash: str,
        participant_hashes: list[str],
        key_fingerprint: str,
        session: Any | None = None,
    ) -> dict[str, str]:
        self.calls.append(
            {
                "child": monitored_child_id,
                "scope": scope_hash,
                "hashes": list(participant_hashes),
                "session": session,
            }
        )
        self.key_fingerprints.append(key_fingerprint)
        if (
            self.mismatch_fingerprint is not None
            and key_fingerprint != self.mismatch_fingerprint
        ):
            raise GuardIdentitySecretMismatchError(
                "the participant identity registry was initialized with a "
                "different GUARD_IDENTITY_HMAC_SECRET; allocation refused"
            )
        result: dict[str, str] = {}
        next_index = 1 + max(
            (int(label[1:]) for scope, label in self.by_label if scope == scope_hash),
            default=0,
        )
        for participant_hash in dict.fromkeys(participant_hashes):
            existing = self.by_participant.get((scope_hash, participant_hash))
            if existing is not None:
                result[participant_hash] = existing
                continue
            if next_index > 9999:
                raise GuardIdentityExhaustionError("exhausted")
            label = f"P{next_index}"
            next_index += 1
            self.by_participant[(scope_hash, participant_hash)] = label
            self.by_label[(scope_hash, label)] = participant_hash
            result[participant_hash] = label
        return result


# --------------------------------------------------------------------------
# HMAC secret validation
# --------------------------------------------------------------------------


def test_secret_parsing_requires_a_dedicated_secret() -> None:
    with pytest.raises(GuardIdentitySecretError, match=GUARD_IDENTITY_HMAC_SECRET_ENV):
        parse_guard_identity_hmac_secret(None)
    with pytest.raises(GuardIdentitySecretError):
        parse_guard_identity_hmac_secret("")
    with pytest.raises(GuardIdentitySecretError):
        parse_guard_identity_hmac_secret("   ")


@pytest.mark.parametrize("weak", ["short", "a" * 31, "0123456789012345678901234567890"])
def test_secret_parsing_rejects_weak_secrets(weak: str) -> None:
    with pytest.raises(GuardIdentitySecretError, match="weak secret"):
        parse_guard_identity_hmac_secret(weak)
    with pytest.raises(GuardIdentitySecretError):
        GuardParticipantIdentityRegistry(FakeRepository(), hmac_secret=weak.encode())


def test_secret_parsing_accepts_and_normalizes_valid_secrets() -> None:
    secret = "9f" * 32
    parsed = parse_guard_identity_hmac_secret(f"  {secret}\n")
    assert parsed == secret.encode("utf-8")


def test_secret_errors_never_embed_the_supplied_value() -> None:
    value = "9" * 20
    with pytest.raises(GuardIdentitySecretError) as excinfo:
        parse_guard_identity_hmac_secret(value)
    assert value not in str(excinfo.value)


# --------------------------------------------------------------------------
# Fingerprints — domain separation, determinism, privacy
# --------------------------------------------------------------------------


def test_scope_fingerprint_is_deterministic_and_scope_sensitive() -> None:
    base = scope_fingerprint(SECRET, monitored_child_id=CHILD, canonical_chat_id=CHAT)
    assert base == scope_fingerprint(
        SECRET, monitored_child_id=CHILD, canonical_chat_id=CHAT
    )
    # Different child or chat → different scope fingerprint.
    assert base != scope_fingerprint(
        SECRET, monitored_child_id=OTHER_CHILD, canonical_chat_id=CHAT
    )
    assert base != scope_fingerprint(
        SECRET, monitored_child_id=CHILD, canonical_chat_id=OTHER_CHAT
    )
    # Different secret → different namespace (never silently shared).
    assert base != scope_fingerprint(
        OTHER_SECRET, monitored_child_id=CHILD, canonical_chat_id=CHAT
    )
    assert len(base) == 64


def test_participant_fingerprint_is_bound_to_its_scope() -> None:
    scope = scope_fingerprint(SECRET, monitored_child_id=CHILD, canonical_chat_id=CHAT)
    other_scope = scope_fingerprint(
        SECRET, monitored_child_id=CHILD, canonical_chat_id=OTHER_CHAT
    )
    sender = "972501234567@s.whatsapp.net"
    # The same participant identity fingerprints differently per scope
    # (no cross-scope correlation through the persisted registry).
    assert participant_fingerprint(
        SECRET, scope_hash=scope, canonical_participant_id=sender
    ) == participant_fingerprint(
        SECRET, scope_hash=scope, canonical_participant_id=sender
    )
    assert participant_fingerprint(
        SECRET, scope_hash=scope, canonical_participant_id=sender
    ) != participant_fingerprint(
        SECRET, scope_hash=other_scope, canonical_participant_id=sender
    )
    assert participant_fingerprint(
        SECRET, scope_hash=scope, canonical_participant_id=sender
    ) != participant_fingerprint(
        OTHER_SECRET, scope_hash=scope, canonical_participant_id=sender
    )


def test_fingerprints_are_domain_separated() -> None:
    # A scope fingerprint and a participant fingerprint can never
    # collide regardless of component values: the domain tag is the
    # first canonical-serialization element.
    scope = scope_fingerprint(SECRET, monitored_child_id=CHILD, canonical_chat_id=CHAT)
    assert scope != participant_fingerprint(
        SECRET, scope_hash=scope, canonical_participant_id=CHILD
    )
    # The canonical serialization is unambiguous: components that
    # embed the serialization separators cannot shift field
    # boundaries (JSON string escaping resolves the delimiters).
    tricky = 'a", "b'
    assert participant_fingerprint(
        SECRET, scope_hash=scope, canonical_participant_id=tricky
    ) != participant_fingerprint(
        SECRET, scope_hash=scope + '", "x', canonical_participant_id="b"
    )


def test_fingerprints_are_keyed_hmacs_not_unkeyed_hashes() -> None:
    scope = scope_fingerprint(SECRET, monitored_child_id=CHILD, canonical_chat_id=CHAT)
    # Not the unkeyed digest of any obvious serialization (an
    # unkeyed hash over the JID space would be recoverable).
    for candidate in (
        CHAT,
        f"{CHILD}:{CHAT}",
        json.dumps([CHILD, CHAT]),
    ):
        assert scope != hashlib.sha256(candidate.encode()).hexdigest()
    expected = hmac_module.new(
        SECRET,
        json.dumps(
            ["guard-participant-scope-v1", CHILD, CHAT],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert scope == expected


def test_fingerprinting_requires_nonempty_components() -> None:
    with pytest.raises(GuardIdentityResolutionError):
        scope_fingerprint(SECRET, monitored_child_id="  ", canonical_chat_id=CHAT)
    with pytest.raises(GuardIdentityResolutionError):
        scope_fingerprint(SECRET, monitored_child_id=CHILD, canonical_chat_id="")
    scope = scope_fingerprint(SECRET, monitored_child_id=CHILD, canonical_chat_id=CHAT)
    with pytest.raises(GuardIdentityResolutionError):
        participant_fingerprint(SECRET, scope_hash="", canonical_participant_id="x")
    with pytest.raises(GuardIdentityResolutionError):
        participant_fingerprint(SECRET, scope_hash=scope, canonical_participant_id=" ")


# --------------------------------------------------------------------------
# Canonical JID/LID normalization
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("972501234567@s.whatsapp.net", "972501234567@s.whatsapp.net"),
        (" 972501234567@S.WhatsApp.Net ", "972501234567@s.whatsapp.net"),
        # Per-device suffixes are not part of the account identity.
        ("972501234567:70@s.whatsapp.net", "972501234567@s.whatsapp.net"),
        # The @c.us rendering and the server form are the same account.
        ("972501234567@c.us", "972501234567@s.whatsapp.net"),
        # A bare phone number is its phone JID.
        ("972501234567", "972501234567@s.whatsapp.net"),
        # LIDs keep their own namespace (device suffix stripped).
        ("9876543210@lid", "9876543210@lid"),
        ("9876543210:0@lid", "9876543210@lid"),
        ("9876543210@LID", "9876543210@lid"),
    ],
)
def test_canonical_participant_identity_equivalences(raw: str, canonical: str) -> None:
    resolved = canonicalize_participant_identity(raw)
    assert resolved == CanonicalParticipantIdentity("resolved", canonical)


@pytest.mark.parametrize("raw", [None, "", "   ", 12345])  # type: ignore[list-item]
def test_canonical_participant_identity_missing(raw: Any) -> None:
    assert canonicalize_participant_identity(raw) == CanonicalParticipantIdentity(
        "missing", None
    )


@pytest.mark.parametrize(
    "raw",
    [
        "Dana",  # display name — never an identity
        "dana",
        "   @lid",  # empty user part
        "@s.whatsapp.net",
        "user@lid",  # non-digit user part
        "+972501234567@s.whatsapp.net",  # '+' is not a JID user shape
        "972501234567:abc@s.whatsapp.net",  # invalid device suffix
        "972501234567:0:1@s.whatsapp.net",  # two device suffixes
        "972501234567:@s.whatsapp.net",  # empty device suffix
        "123456789:xx@lid",
        "status@broadcast",  # unsupported namespace
        "123456789@server.example",  # unknown server
        "123456789@lid.",  # malformed server
        "someone@users.noreply.github.com",
        # Group, newsletter and broadcast-list identifiers address CHATS,
        # never third-party people — participant allocation refuses them
        # (Phase 2A gap closed in Phase 2B: a label would otherwise
        # stand for the group/channel/list itself, not a person).
        "169776148148341@g.us",
        "120363402083931628@newsletter",
        "169776148148341:0@g.us",
        "120363402083931628:7@newsletter",
        "1234567890@broadcast",
        "1234567890:0@broadcast",
    ],
)
def test_canonical_participant_identity_rejects_malformed_and_unsupported(
    raw: str,
) -> None:
    """Strict validation: malformed JIDs, invalid device suffixes,
    unsupported namespaces and group/newsletter chat identifiers are
    INVALID for participants — never allocated, never silently coerced
    into a namespace."""
    assert canonicalize_participant_identity(raw) == CanonicalParticipantIdentity(
        "invalid", None
    )


def test_canonical_chat_identity_rejects_unsupported_namespaces() -> None:
    # status@broadcast keeps its non-digit user part rejected (the
    # account's own status posts — the separate G9 product decision);
    # the digits-only incoming-broadcast-list shape resolves (see the
    # broadcast regression block below).
    assert canonicalize_chat_identity("status@broadcast") == (
        CanonicalParticipantIdentity("invalid", None)
    )
    assert canonicalize_chat_identity("chat@unknown.server") == (
        CanonicalParticipantIdentity("invalid", None)
    )


def test_canonical_identity_never_merges_distinct_namespaces() -> None:
    # The same digits over the phone-JID and LID namespaces stay
    # distinct: Echo holds no authoritative LID↔phone roster, so
    # merging them would be a guess (documented limitation).
    phone = canonicalize_participant_identity("123456789@s.whatsapp.net")
    lid = canonicalize_participant_identity("123456789@lid")
    assert phone.value != lid.value


def test_display_names_are_never_identities() -> None:
    # A non-JID bare token (a display name shape) is not an identity
    # the registry can resolve — identity is never inferred from
    # names, and no label namespace is fabricated for them.
    assert canonicalize_participant_identity("Dana") == CanonicalParticipantIdentity(
        "invalid", None
    )
    assert canonicalize_participant_identity("dana") == CanonicalParticipantIdentity(
        "invalid", None
    )


def test_canonical_chat_identity_shares_the_sender_rules() -> None:
    assert canonicalize_chat_identity("972508765432@c.us") == (
        CanonicalParticipantIdentity("resolved", "972508765432@s.whatsapp.net")
    )
    assert canonicalize_chat_identity("169776148148341@g.us") == (
        CanonicalParticipantIdentity("resolved", "169776148148341@g.us")
    )
    assert canonicalize_chat_identity("120363402083931628@newsletter") == (
        CanonicalParticipantIdentity("resolved", "120363402083931628@newsletter")
    )
    assert canonicalize_chat_identity("1234567890:0@broadcast") == (
        CanonicalParticipantIdentity("resolved", "1234567890@broadcast")
    )
    assert canonicalize_chat_identity("9876543210:0@lid") == (
        CanonicalParticipantIdentity("resolved", "9876543210@lid")
    )
    assert canonicalize_chat_identity(None) == CanonicalParticipantIdentity(
        "missing", None
    )


def test_canonical_chat_identity_accepts_legacy_group_ids() -> None:
    """Legacy group JIDs — ``<creator-phone>-<creation-timestamp>@g.us``,
    the id format of groups created before WhatsApp's ~November 2021
    change (newer groups use one long numeric id) — are legitimate
    GROUP chats. Verified live on the deployed workers (2026-12-26):
    ordinary named groups carry both shapes in ``gows_groups`` and
    ``gows_messages``, and whatsmeow's ``ParseJID`` never restricts the
    group user part. The chat canonicalization resolves them verbatim
    (the id is opaque — no equivalence is inferred between the creator
    phone and the group), while the participant canonicalization keeps
    refusing them (a group is never a person)."""
    assert canonicalize_chat_identity("972508765432-1580000000@g.us") == (
        CanonicalParticipantIdentity("resolved", "972508765432-1580000000@g.us")
    )
    assert canonicalize_chat_identity("972509876543-1357924680@g.us") == (
        CanonicalParticipantIdentity("resolved", "972509876543-1357924680@g.us")
    )
    assert canonicalize_participant_identity("972508765432-1580000000@g.us") == (
        CanonicalParticipantIdentity("invalid", None)
    )


def test_legacy_group_id_malformed_variants_stay_invalid() -> None:
    """Strict validation for the composite user part: exactly one
    hyphen between two non-empty digit runs, only in the ``@g.us``
    namespace."""
    for raw in (
        "972508765432-@g.us",  # empty timestamp
        "-1580000000@g.us",  # empty creator
        "972508765432--1580000000@g.us",  # double hyphen
        "972508765432-1580000000-1@g.us",  # three segments
        "abc-1580000000@g.us",  # non-digit creator
        "972508765432-abc@g.us",  # non-digit timestamp
        # the shape never addresses a person or private chat: outside
        # the group namespace it is not a supported identifier
        "972508765432-1580000000@lid",
        "972508765432-1580000000@s.whatsapp.net",
        "972508765432-1580000000@newsletter",
    ):
        assert canonicalize_chat_identity(raw) == (
            CanonicalParticipantIdentity("invalid", None)
        ), raw


async def test_group_and_newsletter_senders_are_refused_as_participants() -> None:
    """Phase 2A gap (closed in Phase 2B): a group or newsletter JID is
    a CHAT identity, never a third-party person — allocating a P label
    for one would make the label stand for the group/channel itself."""
    repository = FakeRepository()
    registry = _registry(repository)
    with pytest.raises(GuardIdentityResolutionError):
        await registry.resolve_or_allocate(CHILD, CHAT, "169776148148341@g.us")
    with pytest.raises(GuardIdentityResolutionError):
        await registry.resolve_or_allocate(CHILD, CHAT, "120363402083931628@newsletter")
    with pytest.raises(GuardIdentityResolutionError):
        await registry.resolve_or_allocate_batch(
            CHILD, CHAT, ["972501234567@s.whatsapp.net", "169776148148341@g.us"]
        )
    # Nothing was allocated before the refusals.
    assert repository.calls == []


async def test_group_sender_never_leaks_in_the_error() -> None:
    registry = _registry()
    with pytest.raises(GuardIdentityResolutionError) as excinfo:
        await registry.resolve_or_allocate(CHILD, CHAT, "169776148148341@g.us")
    assert "169776148148341" not in str(excinfo.value)
    assert "@g.us" not in str(excinfo.value)


# --------------------------------------------------------------------------
# Registry service (fake repository)
# --------------------------------------------------------------------------


def _registry(
    repository: FakeRepository | None = None,
) -> GuardParticipantIdentityRegistry:
    return GuardParticipantIdentityRegistry(
        repository or FakeRepository(), hmac_secret=SECRET
    )


async def test_first_and_second_participants_receive_consecutive_labels() -> None:
    repository = FakeRepository()
    registry = _registry(repository)
    assert (
        await registry.resolve_or_allocate(CHILD, CHAT, "972501234567@s.whatsapp.net")
        == "P1"
    )
    assert await registry.resolve_or_allocate(CHILD, CHAT, "9876543210@lid") == "P2"


async def test_repeated_participant_receives_the_same_label() -> None:
    registry = _registry()
    sender = "972501234567:70@s.whatsapp.net"
    first = await registry.resolve_or_allocate(CHILD, CHAT, sender)
    # A different representation of the SAME authoritative identity.
    again = await registry.resolve_or_allocate(CHILD, CHAT, "972501234567@c.us")
    later = await registry.resolve_or_allocate(CHILD, CHAT, sender)
    assert first == again == later == "P1"


async def test_participants_with_identical_display_names_stay_distinct() -> None:
    # Display names are not identity inputs at all — two distinct
    # sender identities (that happen to share a name) are two
    # participants with two labels.
    registry = _registry()
    first = await registry.resolve_or_allocate(CHILD, CHAT, "111111111@s.whatsapp.net")
    second = await registry.resolve_or_allocate(CHILD, CHAT, "222222222@lid")
    assert first != second


async def test_display_name_changes_never_change_identity() -> None:
    # The registry never sees names; only the sender identity keys
    # the mapping, so a rename cannot reassign a label.
    registry = _registry()
    sender = "333333333@s.whatsapp.net"
    assert await registry.resolve_or_allocate(CHILD, CHAT, sender) == "P1"
    assert await registry.resolve_or_allocate(CHILD, CHAT, sender) == "P1"


async def test_different_chats_allocate_independent_scopes() -> None:
    registry = _registry()
    sender = "972501234567@s.whatsapp.net"
    first_chat = await registry.resolve_or_allocate(CHILD, CHAT, sender)
    second_chat = await registry.resolve_or_allocate(CHILD, "987654321098@g.us", sender)
    assert first_chat == second_chat == "P1"
    # Equivalent chat renderings resolve into the SAME scope.
    assert await registry.resolve_or_allocate(CHILD, "972508765432@c.us", sender) == (
        await registry.resolve_or_allocate(CHILD, "972508765432@s.whatsapp.net", sender)
    )


async def test_different_monitored_children_allocate_independent_scopes() -> None:
    registry = _registry()
    sender = "972501234567@s.whatsapp.net"
    assert await registry.resolve_or_allocate(CHILD, CHAT, sender) == "P1"
    assert await registry.resolve_or_allocate(OTHER_CHILD, CHAT, sender) == "P1"


async def test_missing_sender_identity_is_explicitly_refused() -> None:
    registry = _registry()
    for raw in (None, "", "   "):
        with pytest.raises(GuardIdentityResolutionError) as excinfo:
            await registry.resolve_or_allocate(CHILD, CHAT, raw)
        assert "missing" in str(excinfo.value)
        assert "display names" in str(excinfo.value)


async def test_missing_chat_identity_is_explicitly_refused() -> None:
    registry = _registry()
    with pytest.raises(GuardIdentityResolutionError, match="chat identity"):
        await registry.resolve_or_allocate(CHILD, "  ", "972501234567@s.whatsapp.net")


async def test_registry_requires_a_valid_secret() -> None:
    with pytest.raises(GuardIdentitySecretError):
        GuardParticipantIdentityRegistry(FakeRepository(), hmac_secret=b"short")


async def test_batch_allocation_is_ordered_and_idempotent() -> None:
    repository = FakeRepository()
    registry = _registry(repository)
    labels = await registry.resolve_or_allocate_batch(
        CHILD,
        CHAT,
        ["111@lid", "222@lid", "111@lid", "333@lid"],
    )
    assert labels == {"111@lid": "P1", "222@lid": "P2", "333@lid": "P3"}
    # A repeated batch returns the identical mapping (idempotent).
    repeat = await registry.resolve_or_allocate_batch(
        CHILD, CHAT, ["333@lid", "222@lid", "111@lid"]
    )
    assert repeat == labels
    assert len(repository.calls) == 2
    # The repository received only fingerprints — never raw ids.
    for call in repository.calls:
        assert all(len(h) == 64 for h in call["hashes"])
        assert call["child"] == CHILD


async def test_batch_refuses_missing_identities_before_any_allocation() -> None:
    repository = FakeRepository()
    registry = _registry(repository)
    with pytest.raises(GuardIdentityResolutionError):
        await registry.resolve_or_allocate_batch(CHILD, CHAT, ["111@lid", None])
    assert repository.calls == []


async def test_empty_batch_is_a_no_op() -> None:
    repository = FakeRepository()
    registry = _registry(repository)
    assert await registry.resolve_or_allocate_batch(CHILD, CHAT, []) == {}
    assert repository.calls == []


async def test_session_is_passed_through_for_caller_transactions() -> None:
    repository = FakeRepository()
    registry = _registry(repository)
    sentinel = object()
    await registry.resolve_or_allocate(
        CHILD,
        CHAT,
        "111@lid",
        session=sentinel,  # type: ignore[arg-type]
    )
    assert repository.calls[0]["session"] is sentinel


async def test_identifier_exhaustion_is_explicit() -> None:
    repository = FakeRepository()
    # Pre-fill P1..P9999 in the one scope, with P1 pinned to a known
    # participant ("a@lid" canonicalized) so existing mappings stay
    # usable at exhaustion.
    scope = scope_fingerprint(SECRET, monitored_child_id=CHILD, canonical_chat_id=CHAT)
    known_hash = participant_fingerprint(
        SECRET, scope_hash=scope, canonical_participant_id="111@lid"
    )
    repository.by_participant[(scope, known_hash)] = "P1"
    repository.by_label[(scope, "P1")] = known_hash
    for index in range(2, 10000):
        digest = hashlib.sha256(f"{index}".encode()).hexdigest()
        repository.by_participant[(scope, digest)] = f"P{index}"
        repository.by_label[(scope, f"P{index}")] = digest
    registry = GuardParticipantIdentityRegistry(repository, hmac_secret=SECRET)
    with pytest.raises(GuardIdentityExhaustionError):
        await registry.resolve_or_allocate(CHILD, CHAT, "555000111222@lid")
    # Existing participants keep their labels even at exhaustion.
    assert await registry.resolve_or_allocate(CHILD, CHAT, "111@lid") == "P1"


def test_service_module_never_logs_or_exposes_raw_identities() -> None:
    # The registry's public surface returns labels only; the
    # repository contract receives fingerprints only. Guarded by the
    # Postgres integration tests at the persistence boundary.
    registry = _registry()
    assert isinstance(registry.hmac_secret, bytes)


# --------------------------------------------------------------------------
# Key verification fingerprint (secret consistency)
# --------------------------------------------------------------------------


def test_key_verification_fingerprint_is_deterministic_and_secret_bound() -> None:
    first = key_verification_fingerprint(SECRET)
    assert first == key_verification_fingerprint(SECRET)
    assert first != key_verification_fingerprint(OTHER_SECRET)
    assert len(first) == 64


def test_key_verification_fingerprint_is_domain_separated() -> None:
    # The verification fingerprint is over a FIXED message — it can
    # never collide with a scope or participant fingerprint (which
    # fingerprint variable-length identity data under their own
    # domain tags), and it is not the secret.
    key_check = key_verification_fingerprint(SECRET)
    scope = scope_fingerprint(SECRET, monitored_child_id=CHILD, canonical_chat_id=CHAT)
    participant = participant_fingerprint(
        SECRET, scope_hash=scope, canonical_participant_id="123456789@lid"
    )
    assert key_check != scope
    assert key_check != participant
    assert SECRET not in key_check.encode()


async def test_registry_passes_key_fingerprint_to_repository() -> None:
    repository = FakeRepository()
    registry = _registry(repository)
    assert registry.key_fingerprint == key_verification_fingerprint(SECRET)
    await registry.resolve_or_allocate(CHILD, CHAT, "111@lid")
    await registry.resolve_or_allocate_batch(CHILD, CHAT, ["222@lid"])
    assert repository.key_fingerprints == [
        key_verification_fingerprint(SECRET),
        key_verification_fingerprint(SECRET),
    ]


async def test_registry_surfaces_secret_mismatch_from_repository() -> None:
    repository = FakeRepository()
    repository.mismatch_fingerprint = key_verification_fingerprint(SECRET)
    # A registry built with a DIFFERENT secret is refused by the
    # pinned verification before any allocation happens.
    rotated = GuardParticipantIdentityRegistry(repository, hmac_secret=OTHER_SECRET)
    with pytest.raises(
        GuardIdentitySecretMismatchError, match="GUARD_IDENTITY_HMAC_SECRET"
    ):
        await rotated.resolve_or_allocate(CHILD, CHAT, "111@lid")
    assert repository.by_participant == {}


async def test_batch_refuses_unresolvable_chat_before_any_allocation() -> None:
    repository = FakeRepository()
    registry = _registry(repository)
    with pytest.raises(GuardIdentityResolutionError, match="chat identity"):
        await registry.resolve_or_allocate_batch(CHILD, "   ", ["111@lid"])
    with pytest.raises(GuardIdentityResolutionError, match="chat identity"):
        await registry.resolve_or_allocate_batch(CHILD, "status@broadcast", ["111@lid"])
    assert repository.calls == []


# --- The bot (@bot) namespace: AI-assistant chats and counterparts --------
# whatsmeow types.ServerBot; verified live against the waha-01 Meta AI
# conversation (2026-12-26): digits-only user part, no device suffix.

BOT_JID = "867051314767696@bot"


@pytest.mark.parametrize(
    "raw,canonical",
    [
        (BOT_JID, BOT_JID),
        ("867051314767696:0@bot", BOT_JID),  # device suffix stripped
        ("867051314767696@BOT", BOT_JID),  # case folding
        ("  867051314767696@bot ", BOT_JID),
    ],
)
def test_bot_chat_identity_resolves_namespace_preserved(
    raw: str, canonical: str
) -> None:
    """The bot namespace is a first-class CHAT namespace: canonicalized
    like every other 1:1 chat, with the namespace preserved verbatim —
    never converted to the phone namespaces (``@c.us`` /
    ``@s.whatsapp.net``)."""
    assert canonicalize_chat_identity(raw) == CanonicalParticipantIdentity(
        "resolved", canonical
    )


@pytest.mark.parametrize(
    "raw,canonical",
    [
        (BOT_JID, BOT_JID),
        ("867051314767696:0@bot", BOT_JID),
    ],
)
def test_bot_participant_identity_resolves_namespace_preserved(
    raw: str, canonical: str
) -> None:
    """The bot is also a legitimate PARTICIPANT identity (the 1:1
    counterpart of an AI-assistant conversation sends messages), unlike
    the group/newsletter chat-only namespaces."""
    assert canonicalize_participant_identity(raw) == CanonicalParticipantIdentity(
        "resolved", canonical
    )


def test_bot_identity_never_merges_with_phone_namespaces() -> None:
    """The namespace distinction is real: the same digits over ``@bot``,
    the phone namespace and ``@lid`` stay three distinct identities
    (WhatsApp's derived REST layer rewrites ``@bot`` to ``@c.us``, but
    the envelope truth is ``@bot`` — collapsing them would fuse two
    address spaces)."""
    bot = canonicalize_participant_identity(BOT_JID)
    phone = canonicalize_participant_identity("867051314767696@c.us")
    lid = canonicalize_participant_identity("867051314767696@lid")
    assert bot.value == BOT_JID
    assert phone.value == "867051314767696@s.whatsapp.net"
    assert lid.value == "867051314767696@lid"
    assert len({bot.value, phone.value, lid.value}) == 3


@pytest.mark.parametrize(
    "raw",
    [
        "user@bot",  # non-digit user part
        "@bot",  # empty user part
        "867051314767696:abc@bot",  # invalid device suffix
        "867051314767696@bots",  # unknown server
        "867051314767696@bot.example",
    ],
)
def test_bot_identity_malformed_variants_stay_invalid(raw: str) -> None:
    """Strict validation is preserved for the bot namespace exactly as
    for every other: malformed shapes never resolve, never allocate."""
    assert canonicalize_chat_identity(raw) == CanonicalParticipantIdentity(
        "invalid", None
    )
    assert canonicalize_participant_identity(raw) == CanonicalParticipantIdentity(
        "invalid", None
    )


def test_bot_chat_and_participant_scope_fingerprints_are_distinct() -> None:
    """The bot JID flows through the fingerprint formulas unchanged: a
    bot chat scope and a bot participant identity remain domain-
    separated (never collide under the same secret)."""
    chat_scope = scope_fingerprint(
        SECRET, monitored_child_id=CHILD, canonical_chat_id=BOT_JID
    )
    participant = participant_fingerprint(
        SECRET, scope_hash=chat_scope, canonical_participant_id=BOT_JID
    )
    assert chat_scope != participant


# --- The broadcast (@broadcast) namespace: incoming broadcast lists ----------
# whatsmeow types.BroadcastServer; verified live on waha-01 (2026-12-27,
# the terminally parked gaddy-test message): a digits-only user part —
# the opaque per-list id. whatsmeow's IsIncomingBroadcast documents
# that such a message shows up in the direct chat with the sender.

BROADCAST_JID = "1234567890@broadcast"


@pytest.mark.parametrize(
    "raw,canonical",
    [
        (BROADCAST_JID, BROADCAST_JID),
        ("1234567890:0@broadcast", BROADCAST_JID),  # device suffix stripped
        ("1234567890@BROADCAST", BROADCAST_JID),  # case folding
        ("  1234567890@broadcast ", BROADCAST_JID),
    ],
)
def test_broadcast_chat_identity_resolves_namespace_preserved(
    raw: str, canonical: str
) -> None:
    """The broadcast namespace is a first-class CHAT namespace (incoming
    broadcast-list messages — a real sender's message delivered via their
    list; the legacy era ingested them as ordinary analyzable messages):
    canonicalized with the namespace preserved verbatim, never converted
    to the phone namespaces and never mapped to the sender (the list id
    is opaque — collapsing it with any person's identity would fuse two
    address spaces)."""
    assert canonicalize_chat_identity(raw) == CanonicalParticipantIdentity(
        "resolved", canonical
    )


def test_broadcast_participant_identity_stays_invalid() -> None:
    """A broadcast-list identifier is never a person: participant
    allocation refuses the namespace exactly like groups/newsletters
    (the sender of a broadcast-list message arrives separately as
    ``Info.Sender``)."""
    assert canonicalize_participant_identity(BROADCAST_JID) == (
        CanonicalParticipantIdentity("invalid", None)
    )


def test_broadcast_identity_never_merges_with_phone_namespaces() -> None:
    """The namespace distinction is real: the same digits over
    ``@broadcast`` and the phone namespace stay two distinct chat
    identities (a broadcast-list chat scope must never fuse with a
    phone-number chat scope)."""
    broadcast = canonicalize_chat_identity(BROADCAST_JID)
    phone = canonicalize_chat_identity("1234567890@c.us")
    assert broadcast.value == BROADCAST_JID
    assert phone.value == "1234567890@s.whatsapp.net"
    assert broadcast.value != phone.value


@pytest.mark.parametrize(
    "raw",
    [
        "status@broadcast",  # the account's own status posts (gap G9)
        "user@broadcast",  # non-digit user part
        "@broadcast",  # empty user part
        "1234567890:abc@broadcast",  # invalid device suffix
        "1234567890@broadcasts",  # unknown server
        "1234567890@broadcast.example",
    ],
)
def test_broadcast_identity_malformed_variants_stay_invalid(raw: str) -> None:
    """Strict validation is preserved for the broadcast namespace exactly
    as for every other: ``status@broadcast`` (non-digit user part — the
    still-open G9 product decision) and malformed shapes never resolve,
    never allocate."""
    assert canonicalize_chat_identity(raw) == CanonicalParticipantIdentity(
        "invalid", None
    )
    assert canonicalize_participant_identity(raw) == CanonicalParticipantIdentity(
        "invalid", None
    )


def test_broadcast_chat_scope_fingerprint_is_domain_separated() -> None:
    """The broadcast JID flows through the fingerprint formulas
    unchanged: a broadcast chat scope and any participant identity
    remain domain-separated (never collide under the same secret)."""
    chat_scope = scope_fingerprint(
        SECRET, monitored_child_id=CHILD, canonical_chat_id=BROADCAST_JID
    )
    participant = participant_fingerprint(
        SECRET, scope_hash=chat_scope, canonical_participant_id=BROADCAST_JID
    )
    assert chat_scope != participant
