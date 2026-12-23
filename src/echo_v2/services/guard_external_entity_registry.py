"""Durable external-entity (E identifier) registry — pseudonymization
Phase 2B.

The persistent counterpart of the pinned identity-pseudonymization
runtime's in-memory ``ChatIdentityRegistry`` entity state: durable,
per-(monitored child, chat)-scope ``E1, E2, E3 …`` labels for named
people who are NOT chat participants — people mentioned in message
text without a roster entry (a friend-of-a-friend, a teacher, a
sibling in another chat). The participant identity registry (Phase 2A,
``guard_identity_registry.py``) remains the SOLE authority for P
identifiers: this registry never allocates, renumbers or overrides a
P label, and a staged snapshot that carries a participant mapping is
refused.

Durability contract:

- State is per (monitored child, opaque chat scope) and persists
  across batches, restarts, workers and days — no daily or weekly
  rotation, ever. An E label allocated for a person in a scope is
  permanent for the scope's lifetime.
- The persisted rows carry ONLY domain-separated HMAC-SHA256
  fingerprints (the alias fingerprint of a normalized name, bound to
  the scope) and the E label — never an original name, alias, phone
  number, JID or LID, and no reversible mapping.
- State is versioned: every committing batch loads a version, stages
  against it and commits under the per-scope advisory lock with a
  version compare-and-swap. A commit against a version that moved
  (a concurrent batch committed first) is refused as stale — the
  caller re-loads and re-runs, never silently merged.
- Conflicting alias assignments are refused: an alias fingerprint
  that already maps to a different label, or a staged label that
  collides with an existing different alias, never overwrites.
- Two people are NEVER assumed identical because they share a name:
  the deterministic transform refuses plans that would give distinct
  same-named entities durable identities, and name-based fingerprints
  never merge distinct labels.

E-to-P promotion limitation (deliberate, documented): when a person
previously labeled E later joins the roster (a P label is allocated
by the Phase 2A registry), the E mapping does NOT become the P label —
historical messages keep their E labels, new messages use the P label,
and no automatic historical relabeling ever happens (rewriting
persisted messages is forbidden). Likewise the same human can hold an
E label in one scope and a P label in another. Identity equivalence
between the E-labeled mention and the P-labeled participant is NOT
established by name similarity.

Caller contract (Phase 2C wires it): load state OUTSIDE any
long-running transaction, run the model-backed pseudonymization with
no transaction open, and commit the staged state inside the same
transaction that persists the transformed messages (caller-managed
``session``), gated on ``status == 'ready'``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "GUARD_EXTERNAL_ENTITY_LABEL_PATTERN",
    "GuardExternalEntityConflictError",
    "GuardExternalEntityRepository",
    "GuardExternalEntityStaging",
    "GuardExternalEntityStaleStateError",
    "GuardExternalEntityState",
    "GuardExternalEntityStateError",
    "empty_external_entity_state",
    "external_entity_scope_fingerprint",
    "package_external_entity_state",
    "staged_external_entity_state",
]

#: The E identifier label contract — exactly the pinned runtime's
#: entity-label shape (unbounded positive integer; E labels live in
#: message text, not in the analyzer participant-identifier contract,
#: so no four-digit cap applies).
GUARD_EXTERNAL_ENTITY_LABEL_PATTERN = re.compile(r"E[1-9][0-9]*")

#: Hex-encoded SHA-256/HMAC fingerprints (64 lowercase hex digits).
_FINGERPRINT_PATTERN = re.compile(r"[0-9a-f]{64}")

#: Domain-separation tag for the scope fingerprint — first element of
#: the canonical serialization, so an external-entity scope fingerprint
#: can never collide with a participant/scope fingerprint (or any other
#: HMAC use of the same secret) regardless of component values.
_DOMAIN_EXTERNAL_ENTITY_SCOPE = "guard-external-entity-scope-v1"


class GuardExternalEntityStateError(ValueError):
    """External-entity state is missing, malformed or inconsistent.

    Raised for invalid shapes, scope binding violations and runtime
    version mismatches — never silently coerced. The message never
    embeds a name, alias, fingerprint or label value.
    """


class GuardExternalEntityStaleStateError(RuntimeError):
    """The staged state was built against an older registry version.

    A concurrent batch committed to the same scope first; the version
    compare-and-swap refused this commit. Nothing was written. The
    caller re-loads the state and re-runs pseudonymization — merged or
    silently adapted state never happens.
    """


class GuardExternalEntityConflictError(RuntimeError):
    """A conflicting alias assignment or scope ownership violation.

    An alias fingerprint already maps to a different label, a staged
    label collides with an existing different alias, or the scope is
    owned by a different monitored child. Conflicting assignments are
    refused loudly — never overwritten, never silently merged.
    """


def _canonical_json(parts: tuple[str, ...]) -> str:
    # Same unambiguous canonical serialization as the participant
    # registry: a JSON array of strings with compact separators.
    return json.dumps(list(parts), ensure_ascii=False, separators=(",", ":"))


def external_entity_scope_fingerprint(secret: bytes, scope: str) -> str:
    """The domain-separated HMAC fingerprint of one E-registry scope.

    The scope is the caller's OPAQUE chat scope token (Phase 2C passes
    the Phase 2A scope fingerprint — see the architecture
    documentation). The fingerprint is the only scope representation
    persisted by the E registry; the raw scope never reaches storage.
    """
    if not isinstance(scope, str) or not scope.strip():
        raise GuardExternalEntityStateError("an external-entity scope is required")
    if not isinstance(secret, bytes) or len(secret) < 32:
        raise GuardExternalEntityStateError(
            "a dedicated HMAC secret of at least 32 bytes is required"
        )
    message = _canonical_json((_DOMAIN_EXTERNAL_ENTITY_SCOPE, scope.strip()))
    return hmac.new(secret, message.encode("utf-8"), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class GuardExternalEntityState:
    """The loaded durable E-registry state for one scope.

    ``alias_hashes`` maps the pinned runtime's domain-separated alias
    fingerprints (HMACs of normalized names, bound to the scope — the
    only representation that ever leaves this process, already
    fingerprinted) to their permanent E labels. ``version`` is the
    durable monotonic version (compare-and-swap token).
    ``runtime_version`` pins the identity-pseudonymization runtime
    version the fingerprints were computed under — a changed runtime
    refuses loudly instead of silently forking the entity namespace.
    ``key_fingerprint`` binds the state to the VERIFIED HMAC key
    fingerprint it was loaded (and its fingerprints computed) under:
    a repository stamps it on load, the service rejects a mismatch
    BEFORE invoking the model, and the repository rejects a staged
    mismatch BEFORE persisting. Blank means unattributed provenance —
    allowed only while the state carries no mappings (a fresh scope).
    """

    scope: str
    version: int
    runtime_version: str
    alias_hashes: Mapping[str, str] = field(default_factory=dict)
    next_entity_number: int = 1
    key_fingerprint: str = ""


def empty_external_entity_state(
    scope: str, *, key_fingerprint: str = ""
) -> GuardExternalEntityState:
    """The state of a scope with no entities yet (version 0).

    ``key_fingerprint`` optionally attributes the state to a verified
    HMAC key (repositories stamp it on load; manual evaluation
    constructions may leave it blank — blank is only valid without
    mappings)."""
    return GuardExternalEntityState(
        scope=scope,
        version=0,
        runtime_version="",
        alias_hashes={},
        next_entity_number=1,
        key_fingerprint=key_fingerprint,
    )


def _validate_labels(alias_hashes: Mapping[str, str], next_entity_number: int) -> None:
    if not isinstance(alias_hashes, Mapping):
        raise GuardExternalEntityStateError("invalid entity alias mappings")
    for alias_hash, label in alias_hashes.items():
        if not isinstance(alias_hash, str) or not _FINGERPRINT_PATTERN.fullmatch(
            alias_hash
        ):
            raise GuardExternalEntityStateError("invalid entity alias fingerprint")
        if not isinstance(
            label, str
        ) or not GUARD_EXTERNAL_ENTITY_LABEL_PATTERN.fullmatch(label):
            raise GuardExternalEntityStateError("invalid entity label")
    if type(next_entity_number) is not int or next_entity_number < 1:
        raise GuardExternalEntityStateError("invalid entity counter")
    if next_entity_number <= max(
        (int(label[1:]) for label in alias_hashes.values()), default=0
    ):
        raise GuardExternalEntityStateError("entity counter must exceed its labels")


def package_external_entity_state(
    secret: bytes, state: GuardExternalEntityState
) -> dict[str, Any]:
    """Build the pinned runtime's registry snapshot for a loaded state.

    The participant mapping is ALWAYS empty: P allocation is the Phase
    2A registry's sole authority — the identity-pseudonymization
    runtime stages entities through this state and must never see a
    participant mapping here. Raises
    :class:`GuardExternalEntityStateError` for shape or scope-binding
    violations (never a silent rebuild).
    """
    if not isinstance(state, GuardExternalEntityState):
        raise GuardExternalEntityStateError("invalid external-entity state")
    if not isinstance(state.scope, str) or not state.scope.strip():
        raise GuardExternalEntityStateError("an external-entity scope is required")
    if state.version < 0:
        raise GuardExternalEntityStateError("invalid external-entity state version")
    if state.key_fingerprint and not _FINGERPRINT_PATTERN.fullmatch(
        state.key_fingerprint
    ):
        raise GuardExternalEntityStateError("invalid key fingerprint binding")
    if state.alias_hashes and not state.key_fingerprint:
        # Mappings require verified key provenance — an unattributed
        # state cannot carry durable fingerprints.
        raise GuardExternalEntityStateError(
            "external-entity mappings require a verified key fingerprint"
        )
    _validate_labels(state.alias_hashes, state.next_entity_number)
    # A loaded durable state must carry the pinned runtime's version;
    # the empty state (no runtime provenance yet) is the only state
    # allowed to carry a blank runtime version.
    from guardmyteen_ai.identity_pseudonymizer import VERSION as _RUNTIME_VERSION

    if state.runtime_version and state.runtime_version != _RUNTIME_VERSION:
        raise GuardExternalEntityStateError(
            "the external-entity state was staged under a different "
            "identity-pseudonymization runtime version — refusing to "
            "load it (a changed fingerprint formula would silently fork "
            "the entity namespace)"
        )
    # The package scope hash is computed by the pinned runtime itself
    # (public constructor; nothing is allocated on a fresh instance).
    from guardmyteen_ai.identity_pseudonymizer import ChatIdentityRegistry

    fresh = ChatIdentityRegistry(key=secret, scope=state.scope)
    scope_hash = str(fresh.snapshot()["scope_hash"])
    return {
        "version": _RUNTIME_VERSION,
        "scope_hash": scope_hash,
        "participants": {},
        "entities": dict(state.alias_hashes),
        "next_p": 1,
        "next_e": state.next_entity_number,
    }


@dataclass(frozen=True)
class GuardExternalEntityStaging:
    """The staged next E-registry state for one scope (post-transform).

    Produced by the pseudonymization service when (and only when) the
    run is ``ready``: the caller commits it through the repository's
    version compare-and-swap inside the transaction that persists the
    transformed messages. Committing a staging built against a version
    that has since moved is refused as stale. ``key_fingerprint``
    carries the state's verified key binding: the repository refuses a
    staged mismatch BEFORE persisting (the service and the repository
    can never disagree on the HMAC secret).
    """

    scope: str
    base_version: int
    runtime_version: str
    alias_hashes: Mapping[str, str]
    next_entity_number: int
    key_fingerprint: str = ""


def staged_external_entity_state(
    state: GuardExternalEntityState,
    staged_snapshot: Mapping[str, Any],
) -> GuardExternalEntityStaging:
    """Convert the pinned runtime's staged registry snapshot.

    Validates that the snapshot is the staged continuation of the
    loaded state for the SAME scope and runtime version, and that the
    snapshot never carried a participant mapping (a second participant
    allocation registry is forbidden — the Phase 2A registry is the
    only P authority).
    """
    if not isinstance(staged_snapshot, Mapping):
        raise GuardExternalEntityStateError("invalid staged registry snapshot")
    if staged_snapshot.get("participants") != {}:
        raise GuardExternalEntityStateError(
            "the staged registry snapshot carries a participant mapping — "
            "P allocation belongs to the participant identity registry "
            "alone; refusing to stage it"
        )
    from guardmyteen_ai.identity_pseudonymizer import VERSION as _RUNTIME_VERSION

    if staged_snapshot.get("version") != _RUNTIME_VERSION:
        raise GuardExternalEntityStateError("staged registry runtime version mismatch")
    entities = staged_snapshot.get("entities")
    next_entity_number = staged_snapshot.get("next_e")
    if not isinstance(entities, dict) or type(next_entity_number) is not int:
        raise GuardExternalEntityStateError("invalid staged registry snapshot")
    _validate_labels(entities, next_entity_number)
    # Strictly append-only staging: EVERY previously durable mapping
    # must survive unchanged in the staged snapshot — an incomplete
    # snapshot that omits an existing mapping, or one that reassigns
    # an alias to a different label, is refused (never a silent
    # shrink, relabel or drop).
    for alias_hash, label in state.alias_hashes.items():
        if entities.get(alias_hash) != label:
            raise GuardExternalEntityStateError(
                "the staged registry snapshot omits or reassigns an "
                "existing entity mapping — staging is strictly "
                "append-only and entity labels are never rotated"
            )
    # The counter may never move backwards: a lower counter would
    # recycle already-allocated E identifiers.
    if next_entity_number < state.next_entity_number:
        raise GuardExternalEntityStateError(
            "the staged registry snapshot lowers the entity counter — "
            "E identifiers are never recycled"
        )
    return GuardExternalEntityStaging(
        scope=state.scope,
        base_version=state.version,
        runtime_version=str(_RUNTIME_VERSION),
        alias_hashes=dict(entities),
        next_entity_number=next_entity_number,
        key_fingerprint=state.key_fingerprint,
    )


class GuardExternalEntityRepository(Protocol):
    """Persistence contract for the durable external-entity registry.

    Implementations load state read-only (creating nothing) and commit
    staged state under a per-scope advisory lock with a version
    compare-and-swap, supporting caller-managed transactions (the
    ``session`` parameter) so entity mappings commit atomically with
    the transformed messages they belong to (Phase 2C).
    """

    async def load_state(
        self,
        *,
        monitored_child_id: str,
        scope: str,
    ) -> GuardExternalEntityState:
        """The durable E-registry state for one (child, scope).

        A scope with no state yet returns the empty state (version 0)
        without writing anything. Refuses loudly when the persisted
        state is inconsistent, the HMAC secret changed, or mappings
        exist without a key-verification record.
        """
        ...

    async def commit_staged(
        self,
        *,
        monitored_child_id: str,
        staging: GuardExternalEntityStaging,
        session: AsyncSession | None = None,
    ) -> int:
        """Commit a staged state; returns the new durable version.

        Refuses with :class:`GuardExternalEntityStaleStateError` when
        the registry version moved past the staging's base version
        (a concurrent batch committed first — nothing was written),
        and with :class:`GuardExternalEntityConflictError` on
        conflicting alias assignments or scope ownership. Idempotent
        for an already-present identical mapping.
        """
        ...
