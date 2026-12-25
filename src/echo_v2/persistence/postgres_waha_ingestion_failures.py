"""PostgreSQL persistence for stable-mode WAHA ingestion failure records.

Single-statement upserts keyed by the exact transported triple
``(session, message_id, sha256)``: a redelivery of the same held payload
bumps ``attempts`` and flips ``terminal`` exactly when the budget is
reached — concurrent workers recording the same failure converge on the
same row (the unique constraint is the arbiter; the last write wins the
attempt counter, which is a conservative over-count at worst, never an
under-count that would loop forever).

Privacy: this layer sees ONLY transport keys, sanitized failure codes,
counters and scheduling timestamps — never raw envelopes, message text,
names, JIDs, LIDs or phone numbers — and its errors never embed them.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.domain.waha import WahaIngestionFailure

__all__ = ["PostgresWahaIngestionFailureRepository"]

_COLUMNS = (
    "session, message_id, sha256, failure_code, attempts, terminal,"
    " batch_id, next_retry_at"
)


def _to_domain(row: Any) -> WahaIngestionFailure:
    return WahaIngestionFailure(
        session=str(row["session"]),
        message_id=str(row["message_id"]),
        sha256=str(row["sha256"]),
        failure_code=str(row["failure_code"]),
        attempts=int(row["attempts"]),
        terminal=bool(row["terminal"]),
        batch_id=str(row["batch_id"]),
        next_retry_at=cast(datetime, row["next_retry_at"]),
    )


class PostgresWahaIngestionFailureRepository:
    """Durable sanitized failure records for held stable-mode messages."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def get_many(
        self, keys: Sequence[tuple[str, str, str]]
    ) -> dict[tuple[str, str, str], WahaIngestionFailure]:
        if not keys:
            return {}
        triples = list(dict.fromkeys(keys))
        values_sql = ", ".join(f"(:s_{i}, :m_{i}, :h_{i})" for i in range(len(triples)))
        params: dict[str, Any] = {}
        for i, (session_key, message_key, sha) in enumerate(triples):
            params[f"s_{i}"] = session_key
            params[f"m_{i}"] = message_key
            params[f"h_{i}"] = sha
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    text(
                        f"SELECT {_COLUMNS} FROM waha_ingestion_failures"
                        f" WHERE (session, message_id, sha256)"
                        f" IN (VALUES {values_sql})"
                    ),
                    params,
                )
            ).mappings()
            return {
                (str(row["session"]), str(row["message_id"]), str(row["sha256"])): (
                    _to_domain(row)
                )
                for row in rows
            }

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
        # The retry schedule is computed from the POST-BUMP attempt
        # counter inside the same statement (``next_retry_at`` uses the
        # bumped value), so the schedule can never disagree with the
        # recorded count.
        async with self._session_factory() as db_session:
            row = (
                (
                    await db_session.execute(
                        text(
                            """
                            INSERT INTO waha_ingestion_failures
                                (session, message_id, sha256, failure_code,
                                 attempts, terminal, batch_id, next_retry_at)
                            VALUES (:session, :message_id, :sha256, :code, 1,
                                    (1 >= :max_attempts), :batch_id,
                                    now() + make_interval(secs => :backoff))
                            ON CONFLICT (session, message_id, sha256) DO UPDATE SET
                                failure_code = EXCLUDED.failure_code,
                                attempts = waha_ingestion_failures.attempts + 1,
                                terminal = (waha_ingestion_failures.attempts + 1)
                                    >= :max_attempts,
                                batch_id = EXCLUDED.batch_id,
                                next_retry_at = now() + make_interval(
                                    secs => :backoff
                                        * (2 ^ (waha_ingestion_failures.attempts))),
                                last_failed_at = now()
                            RETURNING session, message_id, sha256, failure_code,
                                      attempts, terminal, batch_id, next_retry_at
                            """
                        ),
                        {
                            "session": session,
                            "message_id": message_id,
                            "sha256": sha256,
                            "code": failure_code[:200],
                            "batch_id": batch_id,
                            "max_attempts": max_attempts,
                            "backoff": backoff_base_seconds,
                        },
                    )
                )
                .mappings()
                .one()
            )
            await db_session.commit()
            return _to_domain(row)

    async def clear_failure(
        self, *, session: str, message_id: str, sha256: str
    ) -> bool:
        """Delete one failure record; ``True`` when a row was removed.

        The recovery point of the bounded-retry contract: the next
        redelivery of the exact triple starts a fresh attempt budget.
        """
        async with self._session_factory() as db_session:
            result = await db_session.execute(
                text(
                    "DELETE FROM waha_ingestion_failures"
                    " WHERE session = :session AND message_id = :message_id"
                    " AND sha256 = :sha256 RETURNING sha256"
                ),
                {
                    "session": session,
                    "message_id": message_id,
                    "sha256": sha256,
                },
            )
            existed = result.first() is not None
            await db_session.commit()
            return existed

    async def counts(self) -> tuple[int, int]:
        async with self._session_factory() as session:
            row = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT count(*) FILTER (WHERE NOT terminal) AS active,
                                   count(*) FILTER (WHERE terminal) AS terminal
                              FROM waha_ingestion_failures
                            """
                        )
                    )
                )
                .mappings()
                .one()
            )
            return int(row["active"]), int(row["terminal"])
