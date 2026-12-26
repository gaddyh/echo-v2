"""Persistence port for stable-mode WAHA ingestion failure records.

Durable, sanitized records of stable-pseudonymized batches that could NOT
be pseudonymized (``review_required`` / ``unresolved`` detector outcomes
or invalid sender identities). The record is keyed by the exact
transported triple ``(session, message_id, sha256)`` so an agent
redelivery of the same payload is recognized WITHOUT any model call —
bounded retries with backoff, never an infinite loop of provider calls.

Privacy: the rows carry ONLY sanitized failure codes, attempt counters
and retry scheduling — never raw envelopes, message text, names, JIDs,
LIDs or phone numbers.

Recovery: deleting a row (or resetting its attempts) is the documented
operator procedure that re-enables delivery attempts for that payload —
the record is the recovery point, not a dead letter.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from echo_v2.domain.waha import WahaIngestionFailure

__all__ = ["WahaIngestionFailureRepository"]


@runtime_checkable
class WahaIngestionFailureRepository(Protocol):
    async def get_many(
        self, keys: Sequence[tuple[str, str, str]]
    ) -> dict[tuple[str, str, str], WahaIngestionFailure]:
        """The failure records for the given ``(session, message_id, sha256)``.

        Only keys with an existing record are returned. Read-only.
        """
        ...

    async def record_failure(
        self,
        *,
        session: str,
        message_id: str,
        sha256: str,
        failure_code: str,
        batch_id: str,
        max_attempts: int,
        backoff_base_seconds: int,
    ) -> WahaIngestionFailure:
        """Record (or bump) one held message's failure; returns the record.

        Idempotent upsert on the transported triple: a new failure
        inserts ``attempts=1``; a redelivery of the same payload bumps
        ``attempts`` and marks ``terminal`` once it reaches
        ``max_attempts``. ``next_retry_at`` is computed atomically with
        the counter bump (``backoff_base_seconds * 2 ** (attempts - 1)``
        after the bump) so the retry schedule can never disagree with
        the recorded attempt count.
        """
        ...

    async def counts(self) -> tuple[int, int]:
        """``(active, terminal)`` held-message record counts.

        The ops-facing "pending and failed ingestion counts": active
        records are within their retry budget (a redelivery past
        ``next_retry_at`` re-attempts), terminal records fast-fail every
        redelivery until an operator clears them.
        """
        ...

    async def clear_failure(
        self, *, session: str, message_id: str, sha256: str
    ) -> bool:
        """Delete one held message's failure record; ``True`` if it existed.

        The documented recovery point: clearing a record re-enables
        delivery attempts for that exact triple on the next redelivery.
        The stable-ingestion gate uses it to self-heal terminal records
        whose structural rejection condition no longer holds (a
        canonicalizer/parser fix deployed after the record was
        written); the operator procedure is the same call.
        """
        ...
