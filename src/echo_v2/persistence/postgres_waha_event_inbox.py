"""PostgreSQL repository for the WAHA event inbox.

``ingest_batch`` persists an entire batch with one statement inside one
transaction (all-or-nothing) using PostgreSQL's ``INSERT ... ON CONFLICT DO
UPDATE ... RETURNING``:

* ``ON CONFLICT (session, message_id) DO UPDATE ... WHERE sha256 <> EXCLUDED.sha256``
  — a conflicting row is only rewritten when the payload hash changed; an
  identical retry (same hash) matches no row and leaves all state intact.
* ``RETURNING (xmax = 0)`` distinguishes inserted rows from updated ones.
* Rows are sorted by ``(session, message_id)`` so concurrent batches touch
  rows in a consistent order — no deadlocks between overlapping batches.
* ``SET LOCAL synchronous_commit = on`` makes the durable-commit assumption
  explicit: ``commit()`` returns only after the WAL flush, which is exactly
  when the caller may ACK.

The transaction commits before ``ingest_batch`` returns; if it raises, the
batch is rolled back and nothing was persisted.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from sqlalchemy import CursorResult, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.domain.waha import (
    ClaimedWahaMessage,
    WahaBatchIngestResult,
    WahaInboxMessage,
)
from echo_v2.persistence.orm import WahaEventInboxRow

__all__ = ["PostgresWahaEventInboxRepository"]


def _to_domain(row: WahaEventInboxRow) -> WahaInboxMessage:
    return WahaInboxMessage(
        session=row.session,
        message_id=row.message_id,
        chat_jid=row.chat_jid,
        whatsapp_timestamp=row.whatsapp_timestamp,
        from_me=row.from_me,
        is_real=row.is_real,
        data=row.data,
        sha256=row.sha256,
        seq=row.seq,
        agent_first_seen_at=row.agent_first_seen_at,
        batch_id=row.batch_id,
        content_sha256=row.content_sha256,
    )


class PostgresWahaEventInboxRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def ingest_batch(
        self,
        batch_id: str,
        messages: Sequence[WahaInboxMessage],
        *,
        session: AsyncSession | None = None,
    ) -> WahaBatchIngestResult:
        """Atomically persist a batch (all-or-nothing) and classify rows.

        Without ``session`` the statement runs in the repository's own
        transaction, which commits before returning (the legacy batch
        contract). With a caller-managed ``session`` the inserts join
        the CALLER's transaction — the Phase 2C atomic-commit contract:
        the sanitized inbox rows commit together with the staged
        external-entity state, or not at all.
        """
        if not messages:
            return WahaBatchIngestResult(inserted=0, updated=0, duplicated=0)

        # Consistent row-lock order across concurrent batches.
        rows = sorted(messages, key=lambda m: (m.session, m.message_id))
        now = datetime.now(timezone.utc)

        values_sql: list[str] = []
        params: dict[str, Any] = {"now": now}
        for i, m in enumerate(rows):
            values_sql.append(
                f"(:session_{i}, :message_id_{i}, :chat_jid_{i}, "
                f":whatsapp_timestamp_{i}, :from_me_{i}, :is_real_{i}, "
                f":data_{i}, :sha256_{i}, :seq_{i}, :agent_first_seen_at_{i}, "
                f":batch_id, :now, :now, 'pending', 1, :content_sha256_{i})"
            )
            params.update(
                {
                    f"session_{i}": m.session,
                    f"message_id_{i}": m.message_id,
                    f"chat_jid_{i}": m.chat_jid,
                    f"whatsapp_timestamp_{i}": m.whatsapp_timestamp,
                    f"from_me_{i}": m.from_me,
                    f"is_real_{i}": m.is_real,
                    f"data_{i}": m.data,
                    f"sha256_{i}": m.sha256,
                    f"seq_{i}": m.seq,
                    f"agent_first_seen_at_{i}": m.agent_first_seen_at,
                    f"content_sha256_{i}": m.content_sha256,
                }
            )
        params["batch_id"] = batch_id

        sql = (
            "INSERT INTO waha_event_inbox ("
            " session, message_id, chat_jid, whatsapp_timestamp, from_me, is_real,"
            " data, sha256, seq, agent_first_seen_at, batch_id,"
            " first_received_at, last_updated_at, status, revision,"
            " content_sha256)"
            f" VALUES {', '.join(values_sql)}"
            " ON CONFLICT (session, message_id) DO UPDATE SET"
            "  chat_jid = EXCLUDED.chat_jid,"
            "  whatsapp_timestamp = EXCLUDED.whatsapp_timestamp,"
            "  from_me = EXCLUDED.from_me,"
            "  is_real = EXCLUDED.is_real,"
            "  data = EXCLUDED.data,"
            "  sha256 = EXCLUDED.sha256,"
            "  seq = EXCLUDED.seq,"
            "  agent_first_seen_at = EXCLUDED.agent_first_seen_at,"
            "  batch_id = EXCLUDED.batch_id,"
            "  content_sha256 = EXCLUDED.content_sha256,"
            "  last_updated_at = :now,"
            "  status = 'pending',"
            "  claimed_at = NULL,"
            "  processed_at = NULL,"
            "  attempt_count = 0,"
            "  last_error = NULL,"
            "  lease_owner = NULL,"
            "  lease_expires_at = NULL,"
            "  revision = waha_event_inbox.revision + 1"
            " WHERE waha_event_inbox.sha256 <> EXCLUDED.sha256"
            " RETURNING session, message_id, sha256, (xmax = 0) AS inserted"
        )

        # One transaction for the whole batch: `session.begin()` commits on
        # clean exit and rolls back on any error. Nothing is acknowledged
        # until the commit has returned. A caller-managed session joins the
        # caller's transaction instead (the caller owns commit/rollback).
        if session is not None:
            result = await session.execute(text(sql), params)
            returned = result.mappings().all()
        else:
            async with self._session_factory() as own, own.begin():
                await own.execute(text("SET LOCAL synchronous_commit = on"))
                result = await own.execute(text(sql), params)
                returned = result.mappings().all()

        inserted = sum(1 for row in returned if row["inserted"])
        updated = len(returned) - inserted
        duplicated = len(rows) - len(returned)
        return WahaBatchIngestResult(
            inserted=inserted, updated=updated, duplicated=duplicated
        )

    async def existing_hashes(
        self, keys: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], str]:
        """The stored ``sha256`` for each existing ``(session, message_id)``.

        The stable-mode pre-check: duplicates (same transport digest) are
        acknowledged without any model call, while a differing digest
        marks a new revision to reprocess. One statement over the
        transport keys — never message content.
        """
        if not keys:
            return {}
        pairs = list(dict.fromkeys(keys))
        values_sql = ", ".join(f"(:s_{i}, :m_{i})" for i in range(len(pairs)))
        params: dict[str, Any] = {}
        for i, (session_key, message_key) in enumerate(pairs):
            params[f"s_{i}"] = session_key
            params[f"m_{i}"] = message_key
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT session, message_id, sha256 FROM waha_event_inbox"
                        f" WHERE (session, message_id) IN (VALUES {values_sql})"
                    ),
                    params,
                )
            ).mappings()
            return {
                (str(row["session"]), str(row["message_id"])): str(row["sha256"])
                for row in rows
            }

    async def stored_data(
        self,
        keys: Sequence[tuple[str, str]],
        *,
        session: AsyncSession | None = None,
        for_update: bool = False,
    ) -> dict[tuple[str, str], str]:
        """The stored sanitized ``data`` JSON for existing transport keys.

        Read-only lookup for ingestion-level decisions that must compare
        against the CURRENT stored revision (the edit no-downgrade guard:
        a ciphertext redelivery of an edit event whose stored form is
        already the decrypted one). Missing keys are absent from the
        result; never raises on unknown keys.

        With a caller-managed ``session`` the read joins the caller's
        transaction; ``for_update`` takes ROW LOCKS on the matching
        rows (the atomic no-downgrade re-check at commit time: the
        lock serializes any concurrent upsert of the same keys until
        the caller's transaction commits, closing the parse-time
        read-then-drop race).
        """
        if not keys:
            return {}
        pairs = list(dict.fromkeys(keys))
        values_sql = ", ".join(f"(:s_{i}, :m_{i})" for i in range(len(pairs)))
        params: dict[str, Any] = {}
        for i, (session_key, message_key) in enumerate(pairs):
            params[f"s_{i}"] = session_key
            params[f"m_{i}"] = message_key
        lock = " FOR UPDATE" if for_update else ""
        if session is not None:
            rows = (
                await session.execute(
                    text(
                        "SELECT session, message_id, data FROM waha_event_inbox"
                        f" WHERE (session, message_id) IN (VALUES {values_sql})"
                        f"{lock}"
                    ),
                    params,
                )
            ).mappings()
            return {
                (str(row["session"]), str(row["message_id"])): str(row["data"])
                for row in rows
            }
        async with self._session_factory() as own_session:
            rows = (
                await own_session.execute(
                    text(
                        "SELECT session, message_id, data FROM waha_event_inbox"
                        f" WHERE (session, message_id) IN (VALUES {values_sql})"
                        f"{lock}"
                    ),
                    params,
                )
            ).mappings()
            return {
                (str(row["session"]), str(row["message_id"])): str(row["data"])
                for row in rows
            }

    async def get(self, session: str, message_id: str) -> WahaInboxMessage | None:
        async with self._session_factory() as db_session:
            row = (
                (
                    await db_session.execute(
                        select(WahaEventInboxRow).where(
                            WahaEventInboxRow.session == session,
                            WahaEventInboxRow.message_id == message_id,
                        )
                    )
                )
                .scalars()
                .one_or_none()
            )
            return _to_domain(row) if row is not None else None

    async def claim_pending(
        self,
        worker_id: str,
        *,
        batch_size: int,
        lease_seconds: int,
        max_attempts: int = 10,
    ) -> list[ClaimedWahaMessage]:
        """Claim retryable rows: pending, failed, or expired processing leases.

        Oldest first — media CDN URLs expire, so backlog age matters.
        ``FOR UPDATE SKIP LOCKED`` lets concurrent workers claim disjoint
        batches without blocking each other.
        """
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session, session.begin():
            rows = (
                (
                    await session.execute(
                        text(
                            """
                        UPDATE waha_event_inbox
                           SET status = 'processing',
                               lease_owner = :worker_id,
                               lease_expires_at = :lease_expires_at,
                               attempt_count = waha_event_inbox.attempt_count + 1,
                               last_error = NULL,
                               claimed_at = :now
                         WHERE id IN (
                             SELECT id FROM waha_event_inbox
                              WHERE (status = 'pending' OR status = 'failed'
                                     OR (status = 'processing'
                                         AND lease_expires_at < :now))
                                AND attempt_count < :max_attempts
                              ORDER BY first_received_at, id
                              LIMIT :batch_size
                              FOR UPDATE SKIP LOCKED
                         )
                        RETURNING session, message_id, chat_jid,
                                  whatsapp_timestamp, from_me, is_real, data,
                                  sha256, seq, agent_first_seen_at, batch_id,
                                  revision, attempt_count, first_received_at,
                                  content_sha256
                        """
                        ),
                        {
                            "worker_id": worker_id,
                            "lease_expires_at": now + timedelta(seconds=lease_seconds),
                            "now": now,
                            "max_attempts": max_attempts,
                            "batch_size": batch_size,
                        },
                    )
                )
                .mappings()
                .all()
            )
            # UPDATE ... RETURNING does not preserve the subselect's ORDER BY
            # (it only governs which rows the LIMIT picks); re-establish the
            # oldest-first order for the caller.
            rows = sorted(
                rows, key=lambda row: (row["first_received_at"], row["message_id"])
            )
            return [
                ClaimedWahaMessage(
                    message=WahaInboxMessage(
                        session=row["session"],
                        message_id=row["message_id"],
                        chat_jid=row["chat_jid"],
                        whatsapp_timestamp=row["whatsapp_timestamp"],
                        from_me=row["from_me"],
                        is_real=row["is_real"],
                        data=row["data"],
                        sha256=row["sha256"],
                        seq=row["seq"],
                        agent_first_seen_at=row["agent_first_seen_at"],
                        batch_id=row["batch_id"],
                        content_sha256=row["content_sha256"],
                    ),
                    revision=int(row["revision"]),
                    worker_id=worker_id,
                    attempt_count=int(row["attempt_count"]),
                )
                for row in rows
            ]

    async def complete_claimed(self, claimed: ClaimedWahaMessage) -> bool:
        """Mark a claimed row processed, fenced by revision and lease owner."""
        async with self._session_factory() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(
                    text(
                        """
                        UPDATE waha_event_inbox
                           SET status = 'processed',
                               lease_owner = NULL,
                               lease_expires_at = NULL,
                               last_error = NULL,
                               last_updated_at = now(),
                               processed_at = now()
                         WHERE session = :session AND message_id = :message_id
                           AND revision = :revision
                           AND status = 'processing'
                           AND lease_owner = :worker_id
                        """
                    ),
                    {
                        "session": claimed.message.session,
                        "message_id": claimed.message.message_id,
                        "revision": claimed.revision,
                        "worker_id": claimed.worker_id,
                    },
                ),
            )
            await session.commit()
            return result.rowcount == 1

    async def complete_claimed_many(self, claimed: Sequence[ClaimedWahaMessage]) -> int:
        """Mark several claimed rows processed with per-row fencing."""
        if not claimed:
            return 0
        async with self._session_factory() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(
                    text(
                        """
                        UPDATE waha_event_inbox w
                           SET status = 'processed',
                               lease_owner = NULL,
                               lease_expires_at = NULL,
                               last_error = NULL,
                               last_updated_at = now(),
                               processed_at = now()
                          FROM (
                              SELECT * FROM unnest(
                                  CAST(:sessions AS text[]),
                                  CAST(:message_ids AS text[]),
                                  CAST(:revisions AS integer[])
                              )
                          ) v(session, message_id, revision)
                         WHERE w.session = v.session
                           AND w.message_id = v.message_id
                           AND w.revision = v.revision
                           AND w.status = 'processing'
                           AND w.lease_owner = :worker_id
                        """
                    ),
                    {
                        "sessions": [c.message.session for c in claimed],
                        "message_ids": [c.message.message_id for c in claimed],
                        "revisions": [c.revision for c in claimed],
                        "worker_id": claimed[0].worker_id,
                    },
                ),
            )
            await session.commit()
            return result.rowcount

    async def mark_failed(self, claimed: ClaimedWahaMessage, error: str) -> None:
        async with self._session_factory() as session:
            await session.execute(
                text(
                    """
                    UPDATE waha_event_inbox
                       SET status = 'failed',
                           lease_owner = NULL,
                           lease_expires_at = NULL,
                           last_error = :error,
                           last_updated_at = now()
                     WHERE session = :session AND message_id = :message_id
                       AND lease_owner = :worker_id
                       AND status = 'processing'
                    """
                ),
                {
                    "session": claimed.message.session,
                    "message_id": claimed.message.message_id,
                    "worker_id": claimed.worker_id,
                    "error": error[:2000],
                },
            )
            await session.commit()

    async def backlog_stats(self) -> tuple[int, int, float | None]:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    text(
                        """
                        SELECT count(*) FILTER (WHERE status = 'pending') AS pending,
                               count(*) FILTER (WHERE status = 'failed') AS failed,
                               EXTRACT(EPOCH FROM (now() - min(first_received_at)))
                                   AS oldest_age_seconds
                          FROM waha_event_inbox
                         WHERE status IN ('pending', 'failed')
                        """
                    )
                )
            ).one()
            return (
                int(row[0]),
                int(row[1]),
                (float(row[2]) if row[2] is not None else None),
            )

    async def mark_processed(
        self, session: str, message_id: str, *, revision: int
    ) -> bool:
        async with self._session_factory() as db_session:
            result = cast(
                CursorResult[Any],
                await db_session.execute(
                    text(
                        """
                        UPDATE waha_event_inbox
                           SET status = 'processed', last_updated_at = now(),
                               processed_at = now()
                         WHERE session = :session AND message_id = :message_id
                           AND revision = :revision
                           AND status IN ('pending', 'processing')
                        """
                    ),
                    {
                        "session": session,
                        "message_id": message_id,
                        "revision": revision,
                    },
                ),
            )
            await db_session.commit()
            return result.rowcount == 1
