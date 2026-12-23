"""PostgreSQL persistence for the Guard participant identity registry.

Concurrency-safe label allocation for (scope, participant)
fingerprints across multiple processes and application instances:
allocation runs inside a per-scope transaction-scoped advisory lock
(``pg_advisory_xact_lock``) held until the allocating transaction
commits or rolls back, so the next-label computation is a PROTECTED
read (never an unprotected ``MAX+1``), concurrent requests for the
same participant serialize and return the same label, and concurrent
requests for different participants in the same scope can never
allocate duplicate labels. The database-level unique constraints
(``scope_hash + participant_hash`` and ``scope_hash +
participant_label``) remain the backstop behind the lock.

HMAC secret consistency: every allocation verifies the secret's
domain-separated key fingerprint against the single-row
``guard_identity_key_checks`` pin (established by the registry's
first-ever allocation) and refuses with
``GuardIdentitySecretMismatchError`` on a mismatch — an accidental
``GUARD_IDENTITY_HMAC_SECRET`` change can never silently fork the
identity namespace. Neither the secret nor fingerprint values are
persisted outside that HMAC digest, logged, or embedded in errors.
The shared :func:`verify_or_establish_identity_key` additionally
refuses first-ever initialization when the verification record is
missing while participant OR external-entity mappings already exist
(``GuardIdentityVerificationMissingError`` — unverifiable provenance
is never silently re-initialized under a possibly different secret).

Batch atomicity: the identifier capacity of the whole batch is
checked BEFORE any mapping is inserted, so exhaustion can never
leave a partial allocation behind — even when a caller catches the
exception and commits the transaction.

Caller-managed transactions: every allocation method accepts an
optional ``session`` — when supplied, the inserts (and the advisory
lock, which is transaction-scoped and therefore released at the
caller's commit/rollback) join the caller's transaction, so Phase 2C
can commit identity mappings and messages atomically. Without a
session, the repository commits its own transaction.

Privacy: this layer sees ONLY fingerprints and labels — never phone
numbers, JIDs, LIDs or names — and its errors never embed them.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Mapping, Sequence
from typing import cast

from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.persistence.orm import GuardParticipantIdentityRow
from echo_v2.services.guard_identity_registry import (
    GuardIdentityExhaustionError,
    GuardIdentityResolutionError,
    GuardIdentitySecretMismatchError,
    GuardIdentityVerificationMissingError,
)

__all__ = [
    "MAX_PARTICIPANT_LABEL",
    "PostgresGuardParticipantIdentityRepository",
    "verify_or_establish_identity_key",
]

_logger = logging.getLogger("echo_v2.persistence.postgres_guard_identity")

#: The largest label the P identifier contract admits (``P9999``).
#: Allocation beyond it fails loudly — labels are never recycled,
#: never widened and never silently reused.
MAX_PARTICIPANT_LABEL = 9999


def _scope_lock_key(scope_hash: str) -> int:
    """Stable 64-bit advisory lock key from the scope fingerprint."""
    return int(
        hashlib.sha256(f"guard-identity:{scope_hash}".encode()).hexdigest()[:15], 16
    )


async def verify_or_establish_identity_key(
    active: AsyncSession, key_fingerprint: str
) -> None:
    """Verify (or first-ever establish) the HMAC key-verification pin.

    Shared by every identity-registry persistence path (participant
    allocations and external-entity commits). The first-ever write pins
    the secret's domain-separated verification fingerprint in the
    single-row ``guard_identity_key_checks`` table; every later call —
    from any process, worker or restarted instance — verifies against
    it and refuses with :class:`GuardIdentitySecretMismatchError` on a
    mismatch. Concurrent first-initializations race safely (insert with
    ``ON CONFLICT DO NOTHING`` under the caller's scope lock, then
    re-read and compare). Neither the secret nor any fingerprint value
    appears in an error.

    Guard against unverifiable provenance (Phase 2A gap, closed in
    Phase 2B): when the verification record is MISSING but participant
    or external-entity mappings already exist, initializing a fresh
    record under the currently-configured secret could silently fork
    the identity namespace — every existing fingerprint's provenance
    would be unknown. Initialization is refused with
    :class:`GuardIdentityVerificationMissingError` instead; the
    operator restores the record or follows the documented rotation
    procedure.
    """
    row = (
        (
            await active.execute(
                text(
                    """
                    SELECT
                        (SELECT key_fingerprint FROM guard_identity_key_checks
                         WHERE id = 1) AS key_fingerprint,
                        EXISTS (
                            SELECT 1 FROM guard_participant_identities LIMIT 1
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
        # ONE READ COMMITTED snapshot for the verification read and
        # the mappings existence check: a concurrent first-ever commit
        # landing between two separate reads can never masquerade as
        # this condition — a committed mapping without a committed
        # verification row can only exist through record deletion.
        if bool(row["participants"]) or bool(row["entities"]):
            raise GuardIdentityVerificationMissingError(
                "the identity key-verification record is missing while "
                "identity mappings already exist — refusing to initialize a "
                "fresh record (the provenance of every existing fingerprint "
                "would be unknown); restore the guard_identity_key_checks "
                "record or follow the documented rotation procedure"
            )
        await active.execute(
            text(
                """
                INSERT INTO guard_identity_key_checks (id, key_fingerprint)
                VALUES (1, :fingerprint)
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {"fingerprint": key_fingerprint},
        )
        row = (
            (
                await active.execute(
                    text(
                        "SELECT key_fingerprint FROM guard_identity_key_checks "
                        "WHERE id = 1"
                    )
                )
            )
            .mappings()
            .first()
        )
        assert row is not None
    if str(row["key_fingerprint"]) != key_fingerprint:
        raise GuardIdentitySecretMismatchError(
            "the participant identity registry was initialized with a "
            "different GUARD_IDENTITY_HMAC_SECRET; allocation refused — "
            "restore the original secret or follow the documented "
            "rotation procedure before allocating"
        )


class PostgresGuardParticipantIdentityRepository:
    """Allocates permanent participant labels per registry scope."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def resolve_or_allocate(
        self,
        *,
        monitored_child_id: str,
        scope_hash: str,
        participant_hash: str,
        key_fingerprint: str,
        session: AsyncSession | None = None,
    ) -> str:
        """The stable label for one participant fingerprint.

        Idempotent: an already-mapped fingerprint returns its existing
        label; a new fingerprint receives the next permanent label
        under the scope's allocation lock. Refuses with
        :class:`GuardIdentitySecretMismatchError` when
        ``key_fingerprint`` does not match the persisted key
        verification.
        """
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
        participant_hashes: Sequence[str],
        key_fingerprint: str,
        session: AsyncSession | None = None,
    ) -> dict[str, str]:
        """Participant fingerprint → label for a batch, in input order.

        Already-mapped fingerprints return their existing labels;
        unmapped ones receive consecutive next labels (deterministic
        input order) inside ONE allocation — either every mapping in
        the batch commits together with the caller's transaction, or
        none of them does. The batch's identifier capacity is checked
        BEFORE any mapping is inserted, so exhaustion can never leave
        a partial allocation behind (even when a caller catches the
        exception and commits the transaction). Refuses with
        :class:`GuardIdentitySecretMismatchError` when
        ``key_fingerprint`` does not match the persisted verification
        fingerprint of the HMAC secret.
        """
        unique: list[str] = list(dict.fromkeys(participant_hashes))
        if not unique:
            return {}
        if session is not None:
            return await self._allocate_locked(
                session,
                monitored_child_id=monitored_child_id,
                scope_hash=scope_hash,
                participant_hashes=unique,
                key_fingerprint=key_fingerprint,
            )
        async with self._session_factory() as own:
            labels = await self._allocate_locked(
                own,
                monitored_child_id=monitored_child_id,
                scope_hash=scope_hash,
                participant_hashes=unique,
                key_fingerprint=key_fingerprint,
            )
            await own.commit()
            return labels

    async def _verify_or_establish_key(
        self, active: AsyncSession, key_fingerprint: str
    ) -> None:
        """Refuse allocation under a changed HMAC secret."""
        await verify_or_establish_identity_key(active, key_fingerprint)

    async def _allocate_locked(
        self,
        active: AsyncSession,
        *,
        monitored_child_id: str,
        scope_hash: str,
        participant_hashes: list[str],
        key_fingerprint: str,
    ) -> dict[str, str]:
        # Transaction-scoped advisory lock: released automatically at
        # the owning transaction's commit/rollback — including the
        # caller-managed variant. Re-entrant within the same
        # transaction (same session re-lock returns immediately).
        await active.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": _scope_lock_key(scope_hash)},
        )
        # Secret consistency FIRST: a changed secret must refuse before
        # anything is read or written, from any process or restarted
        # instance (concurrent first-initializations race safely inside
        # _verify_or_establish_key).
        await self._verify_or_establish_key(active, key_fingerprint)
        rows = (
            (
                await active.execute(
                    text(
                        """
                        SELECT participant_hash, participant_label
                          FROM guard_participant_identities
                         WHERE scope_hash = :scope
                           AND participant_hash = ANY(:hashes)
                        """
                    ),
                    {"scope": scope_hash, "hashes": participant_hashes},
                )
            )
            .mappings()
            .all()
        )
        labels: dict[str, str] = {
            str(row["participant_hash"]): str(row["participant_label"]) for row in rows
        }
        missing = [
            participant_hash
            for participant_hash in participant_hashes
            if participant_hash not in labels
        ]
        if not missing:
            return labels
        # Protected next-label computation: every allocator for this
        # scope serializes on the advisory lock above, so the MAX read
        # is taken while no concurrent allocation can interleave.
        max_label = cast(
            "int | None",
            (
                await active.execute(
                    text(
                        """
                        SELECT max(
                            CAST(substring(participant_label FROM 2) AS integer)
                        ) AS max_label
                          FROM guard_participant_identities
                         WHERE scope_hash = :scope
                        """
                    ),
                    {"scope": scope_hash},
                )
            ).scalar_one_or_none(),
        )
        # Capacity BEFORE any insert: the whole batch must fit in the
        # remaining label space, so exhaustion can never leave a
        # partial allocation behind — even when a caller catches the
        # exception and commits the transaction (no mapping rows were
        # written; only the idempotent key-verification row may exist).
        remaining = MAX_PARTICIPANT_LABEL - (max_label or 0)
        if len(missing) > remaining:
            raise GuardIdentityExhaustionError(
                "the participant identity registry scope cannot allocate "
                f"{len(missing)} participant labels (remaining capacity "
                f"{remaining}, max P{MAX_PARTICIPANT_LABEL}); labels are "
                "never recycled — allocation refused before any mapping "
                "was written"
            )
        next_index = (max_label or 0) + 1
        for participant_hash in missing:
            label = f"P{next_index}"
            next_index += 1
            await active.execute(
                insert(GuardParticipantIdentityRow).values(
                    monitored_child_id=monitored_child_id,
                    scope_hash=scope_hash,
                    participant_hash=participant_hash,
                    participant_label=label,
                )
            )
            labels[participant_hash] = label
            _logger.info("participant identity allocated label=%s scope=hashed", label)
        return labels

    # -- unified identity namespace (Phase 2C revision) ----------------------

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
        labels to their sorted label lists (historical same-name
        participants — resolved as explicit alternative identities,
        never merged). Read-only: verifies the HMAC key first
        (establishing a pin belongs to the write paths). This layer
        sees ONLY fingerprints, labels and key kinds — never names,
        phone numbers, JIDs or LIDs.
        """
        async with self._session_factory() as session:
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT key_fingerprint FROM guard_identity_key_checks"
                            " WHERE id = 1"
                        )
                    )
                )
                .scalars()
                .one_or_none()
            )
            if row is not None and str(row) != key_fingerprint:
                raise GuardIdentitySecretMismatchError(
                    "the participant identity registry was initialized with a "
                    "different GUARD_IDENTITY_HMAC_SECRET; loading refused — "
                    "restore the original secret or follow the documented "
                    "rotation procedure before continuing"
                )
            rows = (
                (
                    await session.execute(
                        text(
                            "SELECT participant_hash, participant_label, key_kind"
                            " FROM guard_participant_identities"
                            " WHERE scope_hash = :scope"
                        ),
                        {"scope": scope_hash},
                    )
                )
                .mappings()
                .all()
            )
            senders = {
                str(r["participant_hash"]): str(r["participant_label"])
                for r in rows
                if r["key_kind"] == "sender"
            }
            # Name AND alias rows form the historical name index. A hash
            # with exactly one label seeds the runtime registry (the
            # mention reuses that P); a hash with several labels is a
            # collision — excluded from seeding and surfaced separately
            # for deterministic alternative-identity resolution (never
            # merged, never a guess).
            grouped: dict[str, set[str]] = {}
            for r in rows:
                if r["key_kind"] in ("name", "alias"):
                    grouped.setdefault(str(r["participant_hash"]), set()).add(
                        str(r["participant_label"])
                    )
            names = {
                h: next(iter(labels))
                for h, labels in grouped.items()
                if len(labels) == 1
            }
            collisions = {
                h: sorted(labels) for h, labels in grouped.items() if len(labels) > 1
            }
            return senders, names, collisions

    async def resolve_or_allocate_senders(
        self,
        *,
        monitored_child_id: str,
        scope_hash: str,
        participant_hashes: Sequence[tuple[str, str | None]],
        key_fingerprint: str,
        session: AsyncSession | None = None,
    ) -> dict[str, tuple[str, bool]]:
        """Resolve sender fingerprints to labels with exclusive name linkage.

        Under the per-scope advisory lock: an unmapped sender whose
        name-key hash exists links to that P — unless the label is
        already bound to a different sender key (distinct WhatsApp
        senders are never merged because their names match). The rest
        allocate fresh labels from the shared sequence (capacity
        checked before any insert). Returns ``{hash: (label, linked)}``.
        """
        if session is not None:
            return await self._resolve_senders_locked(
                session,
                monitored_child_id=monitored_child_id,
                scope_hash=scope_hash,
                participant_hashes=list(participant_hashes),
                key_fingerprint=key_fingerprint,
            )
        async with self._session_factory() as own:
            result = await self._resolve_senders_locked(
                own,
                monitored_child_id=monitored_child_id,
                scope_hash=scope_hash,
                participant_hashes=list(participant_hashes),
                key_fingerprint=key_fingerprint,
            )
            await own.commit()
            return result

    async def _resolve_senders_locked(
        self,
        active: AsyncSession,
        *,
        monitored_child_id: str,
        scope_hash: str,
        participant_hashes: list[tuple[str, str | None]],
        key_fingerprint: str,
    ) -> dict[str, tuple[str, bool]]:
        await active.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": _scope_lock_key(scope_hash)},
        )
        await self._verify_or_establish_key(active, key_fingerprint)
        sender_hashes = [participant_hash for participant_hash, _ in participant_hashes]
        rows = (
            (
                await active.execute(
                    text(
                        "SELECT participant_hash, participant_label"
                        " FROM guard_participant_identities"
                        " WHERE scope_hash = :scope AND participant_hash = ANY(:hashes)"
                        " AND key_kind = 'sender'"
                    ),
                    {"scope": scope_hash, "hashes": sender_hashes},
                )
            )
            .mappings()
            .all()
        )
        labels: dict[str, str] = {
            str(row["participant_hash"]): str(row["participant_label"]) for row in rows
        }
        linked: set[str] = set()
        missing_with_name = [
            (participant_hash, name_hash)
            for participant_hash, name_hash in participant_hashes
            if participant_hash not in labels and name_hash is not None
        ]
        if missing_with_name:
            name_rows = (
                (
                    await active.execute(
                        text(
                            "SELECT participant_hash, participant_label"
                            " FROM guard_participant_identities"
                            " WHERE scope_hash = :scope"
                            " AND participant_hash = ANY(:hashes)"
                            " AND key_kind = 'name'"
                        ),
                        {
                            "scope": scope_hash,
                            "hashes": [n for _, n in missing_with_name],
                        },
                    )
                )
                .mappings()
                .all()
            )
            by_name = {
                str(row["participant_hash"]): str(row["participant_label"])
                for row in name_rows
            }
            candidate_labels = sorted(set(by_name.values()))
            bound_rows = (
                (
                    await active.execute(
                        text(
                            "SELECT participant_label"
                            " FROM guard_participant_identities"
                            " WHERE scope_hash = :scope"
                            " AND participant_label = ANY(:labels)"
                            " AND key_kind = 'sender'"
                        ),
                        {"scope": scope_hash, "labels": candidate_labels},
                    )
                )
                .scalars()
                .all()
            )
            bound = {str(label) for label in bound_rows}
            for participant_hash, name_hash in missing_with_name:
                linked_label = by_name.get(name_hash)
                # Exclusive linkage: a label already bound to a sender
                # key is never re-linked to another sender key.
                if linked_label is not None and linked_label not in bound:
                    await active.execute(
                        insert(GuardParticipantIdentityRow).values(
                            monitored_child_id=monitored_child_id,
                            scope_hash=scope_hash,
                            participant_hash=participant_hash,
                            participant_label=linked_label,
                            key_kind="sender",
                        )
                    )
                    labels[participant_hash] = linked_label
                    bound.add(linked_label)
                    linked.add(participant_hash)
                    _logger.info(
                        "participant identity linked by name key label=%s",
                        linked_label,
                    )
        remaining = [
            participant_hash
            for participant_hash in sender_hashes
            if participant_hash not in labels
        ]
        if remaining:
            fresh = await self._allocate_locked(
                active,
                monitored_child_id=monitored_child_id,
                scope_hash=scope_hash,
                participant_hashes=remaining,
                key_fingerprint=key_fingerprint,
            )
            labels.update(fresh)
        # Persist sender-name aliases: whenever a sender receives or
        # reuses a P identifier, the HMAC of their normalized push name
        # is stored as an alias OF THAT identifier — a historical name
        # mapping future mentions resolve through. Append-only: an
        # existing (name, label) association is never overwritten; a
        # different label for the same name becomes a SECOND
        # association (an explicit alternative-identity ambiguity),
        # never a merge and never a reassignment.
        for alias_sender_hash, alias_name_hash in participant_hashes:
            if alias_name_hash is None:
                continue
            sender_label = labels[alias_sender_hash]
            exists = (
                await active.execute(
                    text(
                        "SELECT 1 FROM guard_participant_identities"
                        " WHERE scope_hash = :scope AND participant_hash = :hash"
                        " AND participant_label = :label"
                        " AND key_kind IN ('name', 'alias')"
                    ),
                    {
                        "scope": scope_hash,
                        "hash": alias_name_hash,
                        "label": sender_label,
                    },
                )
            ).scalar_one_or_none()
            if exists is None:
                await active.execute(
                    insert(GuardParticipantIdentityRow).values(
                        monitored_child_id=monitored_child_id,
                        scope_hash=scope_hash,
                        participant_hash=alias_name_hash,
                        participant_label=sender_label,
                        key_kind="alias",
                    )
                )
                _logger.info(
                    "participant identity alias registered label=%s", sender_label
                )
        return {
            participant_hash: (labels[participant_hash], participant_hash in linked)
            for participant_hash in sender_hashes
        }

    async def commit_staged_name_keys(
        self,
        *,
        monitored_child_id: str,
        scope_hash: str,
        name_keys: Mapping[str, str],
        key_fingerprint: str,
        session: AsyncSession | None = None,
    ) -> int:
        """Append new name-key rows (idempotent, append-only, capacity-safe)."""
        if not name_keys:
            return 0
        if session is not None:
            return await self._commit_names_locked(
                session,
                monitored_child_id=monitored_child_id,
                scope_hash=scope_hash,
                name_keys=dict(name_keys),
                key_fingerprint=key_fingerprint,
            )
        async with self._session_factory() as own:
            inserted = await self._commit_names_locked(
                own,
                monitored_child_id=monitored_child_id,
                scope_hash=scope_hash,
                name_keys=dict(name_keys),
                key_fingerprint=key_fingerprint,
            )
            await own.commit()
            return inserted

    async def _commit_names_locked(
        self,
        active: AsyncSession,
        *,
        monitored_child_id: str,
        scope_hash: str,
        name_keys: dict[str, str],
        key_fingerprint: str,
    ) -> int:
        await active.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": _scope_lock_key(scope_hash)},
        )
        await self._verify_or_establish_key(active, key_fingerprint)
        for label in name_keys.values():
            if not re.fullmatch(r"P[1-9][0-9]{0,3}", label):
                raise GuardIdentityResolutionError(
                    "a staged name label violates the participant identifier "
                    "contract — labels are never widened or recycled"
                )
        rows = (
            (
                await active.execute(
                    text(
                        "SELECT participant_hash, participant_label"
                        " FROM guard_participant_identities"
                        " WHERE scope_hash = :scope AND participant_hash = ANY(:hashes)"
                        " AND key_kind IN ('name', 'alias')"
                    ),
                    {"scope": scope_hash, "hashes": list(name_keys)},
                )
            )
            .mappings()
            .all()
        )
        existing_pairs = {
            (str(row["participant_hash"]), str(row["participant_label"]))
            for row in rows
        }
        # Append-only by (name, label) pair: an existing association is a
        # no-op; a name hash with several labels (a historical same-name
        # ambiguity) legitimately gains another association — never a
        # merge, never a reassignment (the service-level staging check
        # refuses any rotation of the labels it seeded).
        new_keys = {
            participant_hash: label
            for participant_hash, label in name_keys.items()
            if (participant_hash, label) not in existing_pairs
        }
        if new_keys:
            # Concurrency fence (the optimistic compare-and-swap of the
            # unified namespace): a NEW key may adopt a label only when
            # every row already bound to that label is part of this
            # staged map. A row outside the map means a concurrent batch
            # committed after this run loaded its state — two different
            # people would share one P, so nothing is written and the
            # caller reloads and re-runs.
            from echo_v2.services.guard_identity_registry import (
                GuardIdentityConcurrentAllocationError,
            )

            for label in sorted(set(new_keys.values())):
                bound = (
                    (
                        await active.execute(
                            text(
                                "SELECT participant_hash FROM guard_participant_identities"
                                " WHERE scope_hash = :scope AND participant_label = :label"
                            ),
                            {"scope": scope_hash, "label": label},
                        )
                    )
                    .scalars()
                    .all()
                )
                if any(str(h) not in name_keys for h in bound):
                    raise GuardIdentityConcurrentAllocationError(
                        "a concurrent identity allocation committed new keys "
                        "for this scope after the staged state was loaded — "
                        "nothing was written; reload the state and re-run"
                    )
        for participant_hash, label in new_keys.items():
            await active.execute(
                insert(GuardParticipantIdentityRow).values(
                    monitored_child_id=monitored_child_id,
                    scope_hash=scope_hash,
                    participant_hash=participant_hash,
                    participant_label=label,
                    key_kind="name",
                )
            )
            _logger.info("participant identity name key committed label=%s", label)
        return len(new_keys)
