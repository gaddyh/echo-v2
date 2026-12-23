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
from collections.abc import Sequence
from typing import cast

from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.persistence.orm import GuardParticipantIdentityRow
from echo_v2.services.guard_identity_registry import GuardIdentityExhaustionError

__all__ = [
    "MAX_PARTICIPANT_LABEL",
    "PostgresGuardParticipantIdentityRepository",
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
        session: AsyncSession | None = None,
    ) -> str:
        """The stable label for one participant fingerprint.

        Idempotent: an already-mapped fingerprint returns its existing
        label; a new fingerprint receives the next permanent label
        under the scope's allocation lock.
        """
        labels = await self.resolve_or_allocate_batch(
            monitored_child_id=monitored_child_id,
            scope_hash=scope_hash,
            participant_hashes=[participant_hash],
            session=session,
        )
        return labels[participant_hash]

    async def resolve_or_allocate_batch(
        self,
        *,
        monitored_child_id: str,
        scope_hash: str,
        participant_hashes: Sequence[str],
        session: AsyncSession | None = None,
    ) -> dict[str, str]:
        """Participant fingerprint → label for a batch, in input order.

        Already-mapped fingerprints return their existing labels;
        unmapped ones receive consecutive next labels (deterministic
        input order) inside ONE allocation — either every mapping in
        the batch commits together with the caller's transaction, or
        none of them does.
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
            )
        async with self._session_factory() as own:
            labels = await self._allocate_locked(
                own,
                monitored_child_id=monitored_child_id,
                scope_hash=scope_hash,
                participant_hashes=unique,
            )
            await own.commit()
            return labels

    async def _allocate_locked(
        self,
        active: AsyncSession,
        *,
        monitored_child_id: str,
        scope_hash: str,
        participant_hashes: list[str],
    ) -> dict[str, str]:
        # Transaction-scoped advisory lock: released automatically at
        # the owning transaction's commit/rollback — including the
        # caller-managed variant. Re-entrant within the same
        # transaction (same session re-lock returns immediately).
        await active.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": _scope_lock_key(scope_hash)},
        )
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
        next_index = (max_label or 0) + 1
        for participant_hash in missing:
            if next_index > MAX_PARTICIPANT_LABEL:
                raise GuardIdentityExhaustionError(
                    "the participant identity registry scope has "
                    f"exhausted its label space (max P{MAX_PARTICIPANT_LABEL}); "
                    "labels are never recycled — allocation refused"
                )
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
