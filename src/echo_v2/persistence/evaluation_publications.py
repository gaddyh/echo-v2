"""Durable, lease-bounded outbox for selected LangSmith evaluation cases."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from uuid import UUID, uuid4

from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.persistence.orm import EvaluationPublicationRow


@dataclass(frozen=True)
class EvaluationPublication:
    id: str
    case_key: str
    case_type: str
    payload: dict[str, Any]
    queue_ids: tuple[str, ...]
    queued_queue_ids: tuple[str, ...]
    status: str
    revision: int
    attempt_count: int
    next_attempt_at: datetime
    lease_expires_at: datetime | None
    lease_token: str | None
    run_id: str | None
    run_start_time: str | None
    created_at: datetime
    expires_at: datetime


class EvaluationPublicationRepository(Protocol):
    async def enqueue_case(
        self,
        *,
        case_key: str,
        case_type: str,
        payload: dict[str, Any],
        queue_ids: tuple[str, ...],
        expires_at: datetime,
    ) -> EvaluationPublication: ...

    async def claim_due(
        self, *, limit: int = 10, lease_seconds: int = 120
    ) -> list[EvaluationPublication]: ...

    async def mark_run_created(
        self,
        job: EvaluationPublication,
        *,
        run_id: str,
        run_start_time: str,
    ) -> bool: ...

    async def mark_queue_added(
        self, job: EvaluationPublication, *, queue_id: str
    ) -> bool: ...

    async def mark_completed(self, job: EvaluationPublication) -> bool: ...

    async def retry_or_fail(
        self,
        job: EvaluationPublication,
        *,
        error: str,
        max_attempts: int = 5,
        backoff_seconds: int = 60,
    ) -> bool: ...

    async def expire_due(self, *, now: datetime) -> int: ...

    async def cleanup_terminal_before(
        self, *, cutoff: datetime, limit: int = 500
    ) -> int: ...


class PostgresEvaluationPublicationRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def enqueue_case(
        self,
        *,
        case_key: str,
        case_type: str,
        payload: dict[str, Any],
        queue_ids: tuple[str, ...],
        expires_at: datetime,
    ) -> EvaluationPublication:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            await session.execute(
                pg_insert(EvaluationPublicationRow)
                .values(
                    case_key=case_key,
                    case_type=case_type,
                    payload=payload,
                    queue_ids=list(dict.fromkeys(queue_ids)),
                    queued_queue_ids=[],
                    status="pending",
                    revision=1,
                    next_attempt_at=now,
                    expires_at=expires_at,
                )
                .on_conflict_do_nothing(index_elements=["case_key"])
            )
            row = (
                await session.execute(
                    select(EvaluationPublicationRow)
                    .where(EvaluationPublicationRow.case_key == case_key)
                    .with_for_update()
                )
            ).scalar_one()
            if row.status == "expired":
                await session.commit()
                return _to_publication(row)
            if row.expires_at <= now:
                row.payload = {}
                row.queue_ids = []
                row.queued_queue_ids = []
                row.status = "expired"
                row.lease_token = None
                row.lease_expires_at = None
                row.updated_at = now
                await session.commit()
                return _to_publication(row)

            merged_payload, payload_changed = _merge_payload(row.payload, payload)
            merged_queues = list(dict.fromkeys([*row.queue_ids, *queue_ids]))
            if payload_changed or merged_queues != row.queue_ids:
                row.payload = merged_payload
                row.queue_ids = merged_queues
                row.revision += 1
                if row.status in {"completed", "failed"}:
                    row.status = "pending"
                    row.next_attempt_at = now
                    row.last_error = None
                row.expires_at = min(row.expires_at, expires_at)
                row.updated_at = now
            await session.commit()
            return _to_publication(row)

    async def claim_due(
        self, *, limit: int = 10, lease_seconds: int = 120
    ) -> list[EvaluationPublication]:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            rows = list(
                (
                    await session.execute(
                        select(EvaluationPublicationRow)
                        .where(
                            EvaluationPublicationRow.status.in_(("pending", "running")),
                            EvaluationPublicationRow.next_attempt_at <= now,
                            EvaluationPublicationRow.expires_at > now,
                            or_(
                                EvaluationPublicationRow.lease_expires_at.is_(None),
                                EvaluationPublicationRow.lease_expires_at <= now,
                            ),
                        )
                        .order_by(
                            EvaluationPublicationRow.next_attempt_at,
                            EvaluationPublicationRow.created_at,
                        )
                        .limit(limit)
                        .with_for_update(skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            jobs: list[EvaluationPublication] = []
            for row in rows:
                row.status = "running"
                row.lease_token = str(uuid4())
                row.lease_expires_at = now + timedelta(seconds=lease_seconds)
                row.attempt_count += 1
                row.updated_at = now
                jobs.append(_to_publication(row))
            await session.commit()
            return jobs

    async def mark_run_created(
        self,
        job: EvaluationPublication,
        *,
        run_id: str,
        run_start_time: str,
    ) -> bool:
        async with self._session_factory() as session:
            row = await _locked_row(session, job)
            if row is None:
                await session.rollback()
                return False
            row.run_id = run_id
            row.run_start_time = run_start_time
            row.updated_at = datetime.now(timezone.utc)
            await session.commit()
            return True

    async def mark_queue_added(
        self, job: EvaluationPublication, *, queue_id: str
    ) -> bool:
        async with self._session_factory() as session:
            row = await _locked_row(session, job)
            if row is None:
                await session.rollback()
                return False
            if queue_id not in row.queued_queue_ids:
                row.queued_queue_ids = [*row.queued_queue_ids, queue_id]
            row.updated_at = datetime.now(timezone.utc)
            await session.commit()
            return True

    async def mark_completed(self, job: EvaluationPublication) -> bool:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            row = await _locked_row(session, job)
            if row is None:
                await session.rollback()
                return False
            queues_done = set(row.queue_ids).issubset(set(row.queued_queue_ids))
            if row.revision == job.revision and queues_done:
                row.status = "completed"
                row.last_error = None
            else:
                row.status = "pending"
                row.next_attempt_at = now
            row.lease_token = None
            row.lease_expires_at = None
            row.updated_at = now
            await session.commit()
            return True

    async def retry_or_fail(
        self,
        job: EvaluationPublication,
        *,
        error: str,
        max_attempts: int = 5,
        backoff_seconds: int = 60,
    ) -> bool:
        now = datetime.now(timezone.utc)
        async with self._session_factory() as session:
            row = await _locked_row(session, job)
            if row is None:
                await session.rollback()
                return False
            row.status = "failed" if job.attempt_count >= max_attempts else "pending"
            row.last_error = error[:500]
            row.next_attempt_at = now + timedelta(
                seconds=min(
                    backoff_seconds * (2 ** max(job.attempt_count - 1, 0)), 3600
                )
            )
            row.lease_token = None
            row.lease_expires_at = None
            row.updated_at = now
            await session.commit()
            return True

    async def expire_due(self, *, now: datetime) -> int:
        async with self._session_factory() as session:
            rows = list(
                (
                    await session.execute(
                        select(EvaluationPublicationRow)
                        .where(
                            EvaluationPublicationRow.expires_at <= now,
                            EvaluationPublicationRow.status != "expired",
                        )
                        .limit(500)
                        .with_for_update(skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                row.payload = {}
                row.queue_ids = []
                row.queued_queue_ids = []
                row.status = "expired"
                row.lease_token = None
                row.lease_expires_at = None
                row.updated_at = now
            await session.commit()
            return len(rows)

    async def cleanup_terminal_before(
        self, *, cutoff: datetime, limit: int = 500
    ) -> int:
        if limit <= 0:
            return 0
        async with self._session_factory() as session:
            ids = list(
                (
                    await session.execute(
                        select(EvaluationPublicationRow.id)
                        .where(
                            EvaluationPublicationRow.status.in_(
                                ("completed", "failed", "expired")
                            ),
                            EvaluationPublicationRow.updated_at < cutoff,
                        )
                        .order_by(EvaluationPublicationRow.updated_at)
                        .limit(limit)
                        .with_for_update(skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            if ids:
                await session.execute(
                    delete(EvaluationPublicationRow).where(
                        EvaluationPublicationRow.id.in_(ids)
                    )
                )
            await session.commit()
            return len(ids)


async def _locked_row(
    session: AsyncSession, job: EvaluationPublication
) -> EvaluationPublicationRow | None:
    row = (
        await session.execute(
            select(EvaluationPublicationRow)
            .where(EvaluationPublicationRow.id == UUID(job.id))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if (
        row is None
        or row.status != "running"
        or str(row.lease_token) != job.lease_token
        or row.lease_expires_at is None
        or row.lease_expires_at <= datetime.now(timezone.utc)
    ):
        return None
    return row


def _earliest_timestamp(current: Any, added: Any) -> Any:
    if not isinstance(current, str):
        return added
    if not isinstance(added, str):
        return current
    try:
        current_time = datetime.fromisoformat(current)
        added_time = datetime.fromisoformat(added)
    except ValueError:
        return current
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    if added_time.tzinfo is None:
        added_time = added_time.replace(tzinfo=timezone.utc)
    return current if current_time <= added_time else added


def _signal_key(signal: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(sorted((key, str(value)) for key, value in signal.items()))


def _merge_payload(
    existing: dict[str, Any], incoming: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    merged = dict(existing)
    changed = False
    for key in ("inputs", "outputs", "metadata"):
        current = merged.get(key)
        added = incoming.get(key)
        combined: Any
        if isinstance(current, dict) and isinstance(added, dict):
            combined = {
                **current,
                **{name: value for name, value in added.items() if value is not None},
            }
            if key == "metadata":
                combined["original_execution_at"] = _earliest_timestamp(
                    current.get("original_execution_at"),
                    added.get("original_execution_at"),
                )
            old_signals = current.get("feedback_signals")
            new_signals = added.get("feedback_signals")
            if isinstance(old_signals, list) and isinstance(new_signals, list):
                seen_signals = {
                    _signal_key(item) for item in old_signals if isinstance(item, dict)
                }
                combined["feedback_signals"] = [
                    *old_signals,
                    *[
                        item
                        for item in new_signals
                        if isinstance(item, dict)
                        and _signal_key(item) not in seen_signals
                    ],
                ]
            old_reasons = current.get("selection_reasons")
            new_reasons = added.get("selection_reasons")
            if isinstance(old_reasons, list) and isinstance(new_reasons, list):
                combined["selection_reasons"] = list(
                    dict.fromkeys([*old_reasons, *new_reasons])
                )
        else:
            combined = added if added is not None else current
        if combined != current:
            merged[key] = combined
            changed = True
    old_signals = merged.get("signals", [])
    new_signals = incoming.get("signals", [])
    if isinstance(old_signals, list) and isinstance(new_signals, list):
        seen = {
            signal.get("signal_id")
            for signal in old_signals
            if isinstance(signal, dict)
        }
        additions = [
            signal
            for signal in new_signals
            if isinstance(signal, dict) and signal.get("signal_id") not in seen
        ]
        if additions:
            merged["signals"] = [*old_signals, *additions]
            changed = True
    reasons = list(merged.get("selection_reasons", []))
    for reason in incoming.get("selection_reasons", []):
        if reason not in reasons:
            reasons.append(reason)
            changed = True
    merged["selection_reasons"] = reasons
    return merged, changed


def _to_publication(row: EvaluationPublicationRow) -> EvaluationPublication:
    return EvaluationPublication(
        id=str(row.id),
        case_key=row.case_key,
        case_type=row.case_type,
        payload=row.payload,
        queue_ids=tuple(row.queue_ids or ()),
        queued_queue_ids=tuple(row.queued_queue_ids or ()),
        status=row.status,
        revision=row.revision,
        attempt_count=row.attempt_count,
        next_attempt_at=row.next_attempt_at,
        lease_expires_at=row.lease_expires_at,
        lease_token=str(row.lease_token) if row.lease_token else None,
        run_id=row.run_id,
        run_start_time=row.run_start_time,
        created_at=row.created_at,
        expires_at=row.expires_at,
    )
