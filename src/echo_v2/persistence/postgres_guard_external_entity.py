"""PostgreSQL persistence for the Guard external-entity (E) registry.

Versioned, concurrency-safe durable E-identifier state per (monitored
child, chat) scope for the standalone pseudonymization service
(Phase 2B). Mirrors the Phase 2A participant-registry persistence
discipline:

- **Versioned state / compare-and-swap**: every committing batch loads
  a scope state row carrying a monotonic ``version``; the staged
  commit runs under a per-scope transaction-scoped advisory lock and
  refuses with ``GuardExternalEntityStaleStateError`` when the durable
  version moved past the staging's base version (a concurrent batch
  committed first — nothing was written; the caller re-loads and
  re-runs). The load path is strictly read-only: a scope with no state
  yet returns the empty state without writing anything.
- **Conflict prevention**: an alias fingerprint that already maps to a
  different label is refused (never overwritten); a staged label that
  collides with an existing label of a different alias is refused; the
  scope is owned by exactly one monitored child (a mismatching child
  is refused). Idempotent for an already-present identical mapping.
- **Caller-managed transactions**: ``commit_staged`` accepts an
  optional ``session`` — when supplied, the inserts, the state-row
  update and the advisory lock (transaction-scoped, released at the
  caller's commit/rollback) join the caller's transaction, so Phase 2C
  can commit entity mappings and transformed messages atomically.
  Without a session, the repository commits its own transaction.
- **Key verification**: the shared ``verify_or_establish_identity_key``
  pins/verifies the HMAC secret's domain-separated fingerprint; a
  missing verification record while participant OR entity mappings
  already exist refuses initialization
  (``GuardIdentityVerificationMissingError``) and a changed secret
  refuses outright (``GuardIdentitySecretMismatchError``) — an
  accidental ``GUARD_IDENTITY_HMAC_SECRET`` change can never silently
  fork the entity namespace (the alias fingerprints would silently
  stop matching).
- **Privacy**: this layer sees ONLY fingerprints, labels, counters and
  the monitored-child UUID — never names, aliases, phone numbers, JIDs
  or LIDs — and its errors never embed them.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.persistence.postgres_guard_identity import (
    verify_or_establish_identity_key,
)
from echo_v2.services.guard_external_entity_registry import (
    GuardExternalEntityConflictError,
    GuardExternalEntityStaging,
    GuardExternalEntityStaleStateError,
    GuardExternalEntityState,
    GuardExternalEntityStateError,
    external_entity_scope_fingerprint,
)
from echo_v2.services.guard_identity_registry import (
    GuardIdentitySecretMismatchError,
    GuardIdentityVerificationMissingError,
    key_verification_fingerprint,
)

__all__ = ["PostgresGuardExternalEntityRepository"]

_logger = logging.getLogger("echo_v2.persistence.postgres_guard_external_entity")


def _scope_lock_key(scope_hash: str) -> int:
    """Stable 64-bit advisory lock key from the scope fingerprint.

    A distinct lock namespace from the participant registry (the two
    registries hold independent compare-and-swap tokens).
    """
    return int(
        hashlib.sha256(f"guard-external-entity:{scope_hash}".encode()).hexdigest()[:15],
        16,
    )


class PostgresGuardExternalEntityRepository:
    """Durable E-identifier state per (monitored child, chat) scope."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        hmac_secret: bytes,
    ) -> None:
        # Validates the secret (>= 32 bytes) and pins the verification
        # fingerprint passed to every key verification — the same
        # dedicated GUARD_IDENTITY_HMAC_SECRET as the participant
        # registry, never logged, never persisted outside its HMAC.
        self._session_factory = session_factory
        self._secret = hmac_secret
        self._key_fingerprint = key_verification_fingerprint(hmac_secret)

    def _scope_hash(self, scope: str) -> str:
        return external_entity_scope_fingerprint(self._secret, scope)

    async def load_state(
        self,
        *,
        monitored_child_id: str,
        scope: str,
    ) -> GuardExternalEntityState:
        """The durable E-registry state for one (child, scope).

        Read-only: a scope with no state yet returns the empty state
        (version 0, no runtime provenance) without writing anything.
        The state row AND its mappings load from ONE database snapshot
        (a single statement), so a concurrent commit can never produce
        a torn read (a version from one snapshot with mappings from
        another). Refuses loudly — never a silently rebuilt namespace
        — when the persisted verification record is missing while
        mappings exist, the secret changed, the state is inconsistent
        (mappings without a state row), or the scope is owned by a
        different monitored child.
        """
        scope_hash = self._scope_hash(scope)
        async with self._session_factory() as session:
            await self._verify_key_readonly(session)
            snapshot = await self._load_snapshot(session, scope_hash)
        if snapshot["version"] is None:
            if snapshot["aliases"]:
                raise GuardExternalEntityStateError(
                    "external-entity mappings exist without a state row — "
                    "the durable state is inconsistent; refusing to load it"
                )
            return GuardExternalEntityState(
                scope=scope,
                version=0,
                runtime_version="",
                alias_hashes={},
                next_entity_number=1,
                # Bound to THIS repository's verified key: the service
                # rejects the state before the model if its own
                # configured secret disagrees.
                key_fingerprint=self._key_fingerprint,
            )
        if str(snapshot["monitored_child_id"]) != monitored_child_id:
            raise GuardExternalEntityConflictError(
                "the external-entity registry scope is owned by a different "
                "monitored child — refusing to load or commit across children"
            )
        aliases = snapshot["aliases"]
        assert isinstance(aliases, dict)
        return GuardExternalEntityState(
            scope=scope,
            version=int(snapshot["version"]),
            runtime_version=str(snapshot["runtime_version"]),
            alias_hashes={
                str(alias_hash): str(label) for alias_hash, label in aliases.items()
            },
            next_entity_number=int(snapshot["next_entity_number"]),
            # Bound to THIS repository's verified key.
            key_fingerprint=self._key_fingerprint,
        )

    async def commit_staged(
        self,
        *,
        monitored_child_id: str,
        staging: GuardExternalEntityStaging,
        session: AsyncSession | None = None,
    ) -> int:
        """Commit a staged E-registry state; returns the new version.

        Under the per-scope advisory lock: verifies (or first-ever
        establishes) the key-verification pin, applies the version
        compare-and-swap against the staging's base version, refuses
        conflicting alias assignments, inserts the new mappings and
        bumps the durable version. A no-op staging (nothing new, state
        unchanged) commits nothing and returns the current version.
        """
        if not isinstance(staging, GuardExternalEntityStaging):
            raise GuardExternalEntityStateError("invalid staged entity state")
        if staging.key_fingerprint != self._key_fingerprint:
            # The staging is bound to a different HMAC key than this
            # repository's verified secret — the service and the
            # repository disagree on key material. Refused BEFORE any
            # lock or write (never silently persisted under a foreign
            # key's fingerprint space).
            raise GuardIdentitySecretMismatchError(
                "the staged external-entity state is bound to a different "
                "GUARD_IDENTITY_HMAC_SECRET than this repository — refusing "
                "to persist it (the pseudonymization service and the "
                "repository must share one secret)"
            )
        scope_hash = self._scope_hash(staging.scope)
        if session is not None:
            return await self._commit_locked(
                session,
                monitored_child_id=monitored_child_id,
                staging=staging,
                scope_hash=scope_hash,
            )
        async with self._session_factory() as own:
            version = await self._commit_locked(
                own,
                monitored_child_id=monitored_child_id,
                staging=staging,
                scope_hash=scope_hash,
            )
            await own.commit()
            return version

    async def _verify_key_readonly(self, active: AsyncSession) -> None:
        """Read-only key verification for the load path.

        Never writes (establishing a pin belongs to the commit path):
        a changed secret refuses, and a missing pin refuses when any
        participant or entity mappings exist (unverifiable provenance
        would silently fork the entity namespace). The verification
        read and the existence check run as ONE statement (one READ
        COMMITTED snapshot), so a concurrent first-ever commit landing
        between two separate reads can never masquerade as the
        missing-record condition.
        """
        row = (
            (
                await active.execute(
                    text(
                        """
                        SELECT
                            (SELECT key_fingerprint
                               FROM guard_identity_key_checks WHERE id = 1)
                                AS key_fingerprint,
                            EXISTS (
                                SELECT 1 FROM guard_participant_identities
                                LIMIT 1
                            ) AS participants,
                            EXISTS (
                                SELECT 1 FROM guard_external_entities LIMIT 1
                            ) AS entities
                        """
                    )
                )
            )
            .mappings()
            .first()
        )
        assert row is not None
        if row["key_fingerprint"] is None:
            if bool(row["participants"]) or bool(row["entities"]):
                raise GuardIdentityVerificationMissingError(
                    "the identity key-verification record is missing while "
                    "identity mappings already exist — refusing to load "
                    "external-entity state (the provenance of every existing "
                    "fingerprint would be unknown); restore the "
                    "guard_identity_key_checks record or follow the "
                    "documented rotation procedure"
                )
            return
        if str(row["key_fingerprint"]) != self._key_fingerprint:
            raise GuardIdentitySecretMismatchError(
                "the external-entity registry was initialized with a "
                "different GUARD_IDENTITY_HMAC_SECRET; loading refused — "
                "restore the original secret or follow the documented "
                "rotation procedure before continuing"
            )

    async def _load_snapshot(
        self, active: AsyncSession, scope_hash: str
    ) -> dict[str, Any]:
        """The state row AND its mappings from ONE statement.

        All five scalar subqueries execute in a single READ COMMITTED
        snapshot, so the registry version and the mappings can never
        be torn apart by a concurrent commit. ``version IS NULL``
        means the scope has no state row yet (the ``aliases`` object
        then distinguishes an empty scope from corrupted mappings
        without a state row).
        """
        row = (
            (
                await active.execute(
                    text(
                        """
                        SELECT
                            (SELECT version FROM guard_external_entity_states
                             WHERE scope_hash = :scope) AS version,
                            (SELECT next_entity_number
                               FROM guard_external_entity_states
                             WHERE scope_hash = :scope) AS next_entity_number,
                            (SELECT runtime_version
                               FROM guard_external_entity_states
                             WHERE scope_hash = :scope) AS runtime_version,
                            (SELECT monitored_child_id
                               FROM guard_external_entity_states
                             WHERE scope_hash = :scope) AS monitored_child_id,
                            (SELECT COALESCE(
                                jsonb_object_agg(alias_hash, entity_label),
                                '{}'::jsonb)
                               FROM guard_external_entities
                              WHERE scope_hash = :scope) AS aliases
                        """
                    ),
                    {"scope": scope_hash},
                )
            )
            .mappings()
            .one()
        )
        return dict(row)

    async def _commit_locked(
        self,
        active: AsyncSession,
        *,
        monitored_child_id: str,
        staging: GuardExternalEntityStaging,
        scope_hash: str,
    ) -> int:
        # Transaction-scoped advisory lock: released at the owning
        # transaction's commit/rollback — including the caller-managed
        # variant. Re-entrant within the same transaction.
        await active.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": _scope_lock_key(scope_hash)},
        )
        # Secret consistency FIRST: a changed secret must refuse before
        # anything is read or written; a missing pin establishes here
        # (refusing when mappings already exist).
        await verify_or_establish_identity_key(active, self._key_fingerprint)
        # First-ever commit creates the state row race-safely (insert
        # with ON CONFLICT DO NOTHING under the scope lock, re-read).
        await active.execute(
            text(
                """
                INSERT INTO guard_external_entity_states
                    (scope_hash, monitored_child_id, version,
                     next_entity_number, runtime_version)
                VALUES (:scope, :child, 0, 1, :runtime)
                ON CONFLICT (scope_hash) DO NOTHING
                """
            ),
            {
                "scope": scope_hash,
                "child": monitored_child_id,
                "runtime": staging.runtime_version,
            },
        )
        snapshot = await self._load_snapshot(active, scope_hash)
        assert snapshot["version"] is not None
        if str(snapshot["monitored_child_id"]) != monitored_child_id:
            raise GuardExternalEntityConflictError(
                "the external-entity registry scope is owned by a different "
                "monitored child — refusing to load or commit across children"
            )
        if str(snapshot["runtime_version"]) != staging.runtime_version:
            raise GuardExternalEntityStateError(
                "the durable external-entity state was staged under a "
                "different identity-pseudonymization runtime version — "
                "refusing to commit (a changed fingerprint formula would "
                "silently fork the entity namespace)"
            )
        current_version = int(snapshot["version"])
        current_next = int(snapshot["next_entity_number"])
        if current_version != staging.base_version:
            raise GuardExternalEntityStaleStateError(
                "the external-entity registry version moved past the staged "
                "state's base version (a concurrent batch committed first); "
                "nothing was written — re-load the state and re-run"
            )
        current_aliases = snapshot["aliases"]
        assert isinstance(current_aliases, dict)
        current = {
            str(alias_hash): str(label) for alias_hash, label in current_aliases.items()
        }
        # Conflict prevention before any write: an existing alias must
        # keep its label (never overwritten, never silently merged)…
        for alias_hash, label in staging.alias_hashes.items():
            existing_label = current.get(alias_hash)
            if existing_label is not None and existing_label != label:
                raise GuardExternalEntityConflictError(
                    "the staged external-entity state would reassign an "
                    "existing alias fingerprint to a different label — "
                    "conflicting alias assignments are refused, never "
                    "overwritten"
                )
        new_mappings = {
            alias_hash: label
            for alias_hash, label in staging.alias_hashes.items()
            if alias_hash not in current
        }
        if not new_mappings and current_next == staging.next_entity_number:
            # Idempotent no-op: nothing new, counter unchanged — no
            # version bump (a no-op commit must not invalidate other
            # in-flight stagings).
            return current_version
        # The counter may never move backwards — a lower counter would
        # recycle already-allocated E identifiers.
        if staging.next_entity_number < current_next:
            raise GuardExternalEntityStateError(
                "the staged external-entity counter would move backwards — "
                "E identifiers are never recycled"
            )
        # …and the staged counter must stay consistent with the labels
        # it claims (defensive backstop against a corrupted staging).
        max_label = max(
            (int(label[1:]) for label in staging.alias_hashes.values()), default=0
        )
        if staging.next_entity_number <= max_label:
            raise GuardExternalEntityStateError(
                "the staged external-entity counter does not exceed its "
                "labels — refusing to commit an inconsistent state"
            )
        # Append-only: the staged state must carry EVERY currently
        # durable mapping (an incomplete staging that dropped one is
        # refused, never a silent shrink).
        for alias_hash, label in current.items():
            if staging.alias_hashes.get(alias_hash) != label:
                raise GuardExternalEntityStateError(
                    "the staged external-entity state omits an existing "
                    "mapping — commits are strictly append-only"
                )
        if new_mappings:
            await active.execute(
                text(
                    """
                    INSERT INTO guard_external_entities
                        (monitored_child_id, scope_hash, alias_hash,
                         entity_label)
                    SELECT :child, :scope, alias_hash, entity_label
                      FROM jsonb_to_recordset(:rows)
                        AS staged(alias_hash text, entity_label text)
                    """
                ),
                {
                    "child": monitored_child_id,
                    "scope": scope_hash,
                    "rows": _rows_json(new_mappings),
                },
            )
            _logger.info(
                "external-entity mappings committed scope=hashed count=%d",
                len(new_mappings),
            )
        new_version = current_version + 1
        await active.execute(
            text(
                """
                UPDATE guard_external_entity_states
                   SET version = :version,
                       next_entity_number = :next_entity_number,
                       updated_at = now()
                 WHERE scope_hash = :scope
                """
            ),
            {
                "version": new_version,
                "next_entity_number": staging.next_entity_number,
                "scope": scope_hash,
            },
        )
        return new_version


def _rows_json(new_mappings: dict[str, str]) -> str:
    # Compact JSON for a set-based insert: the mappings carry only
    # fingerprints and labels (no names, no raw identifiers).
    return json.dumps(
        [
            {"alias_hash": alias_hash, "entity_label": label}
            for alias_hash, label in new_mappings.items()
        ]
    )
