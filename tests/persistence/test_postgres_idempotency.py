"""Postgres-backed idempotency store tests (requires Docker).

Covers the lease + fencing-token concurrency model from the plan:
* reserve() ACQUIRED / IN_PROGRESS / COMPLETED
* concurrent reservation (only one ACQUIRED)
* expired lease reclaim inside reserve()
* token-guarded terminal writes (fencing against stale owner)
* release + renew_lease
* wait_for_completion polling
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlalchemy import text

from echo_v2.persistence import postgres_idempotency
from echo_v2.persistence.postgres_idempotency import PostgresIdempotencyStore
from echo_v2.runtime.errors import RetryableError
from echo_v2.runtime.idempotency import (
    IndeterminateOutcome,
    LostOwnershipError,
    PermanentFailureOutcome,
    ReserveStatus,
    SuccessOutcome,
)

pytestmark = pytest.mark.asyncio


async def test_reserve_acquired_then_in_progress(idempotency_repo):
    r1 = await idempotency_repo.reserve("k1")
    assert r1.status == ReserveStatus.ACQUIRED
    assert r1.owner_token is not None

    r2 = await idempotency_repo.reserve("k1")
    assert r2.status == ReserveStatus.IN_PROGRESS
    assert r2.owner_token is None


async def test_reserve_completed_after_success(idempotency_repo):
    r = await idempotency_repo.reserve("k2")
    await idempotency_repo.put_success(
        "k2", r.owner_token, SuccessOutcome(value=42, attempts=1, duration_ms=1.0)
    )
    r2 = await idempotency_repo.reserve("k2")
    assert r2.status == ReserveStatus.COMPLETED


async def test_get_returns_none_for_unknown(idempotency_repo):
    assert await idempotency_repo.get("missing") is None


async def test_get_returns_none_for_in_progress(idempotency_repo):
    await idempotency_repo.reserve("k3")
    assert await idempotency_repo.get("k3") is None


async def test_put_success_round_trip(idempotency_repo):
    r = await idempotency_repo.reserve("k4")
    await idempotency_repo.put_success(
        "k4", r.owner_token, SuccessOutcome(value="hello", attempts=2, duration_ms=5.5)
    )
    outcome = await idempotency_repo.get("k4")
    assert isinstance(outcome, SuccessOutcome)
    assert outcome.value == "hello"
    assert outcome.attempts == 2
    assert outcome.duration_ms == 5.5


async def test_put_failure_round_trip(idempotency_repo):
    r = await idempotency_repo.reserve("k5")
    await idempotency_repo.put_failure(
        "k5",
        r.owner_token,
        PermanentFailureOutcome(error_type="ValueError", error_message="bad"),
    )
    outcome = await idempotency_repo.get("k5")
    assert isinstance(outcome, PermanentFailureOutcome)
    assert outcome.error_type == "ValueError"
    assert outcome.error_message == "bad"


async def test_put_indeterminate_round_trip(idempotency_repo):
    r = await idempotency_repo.reserve("k6")
    await idempotency_repo.put_indeterminate(
        "k6",
        r.owner_token,
        IndeterminateOutcome(error_type="TimeoutError", error_message="timed out"),
    )
    outcome = await idempotency_repo.get("k6")
    assert isinstance(outcome, IndeterminateOutcome)
    assert outcome.error_type == "TimeoutError"


async def test_wrong_token_terminal_write_raises_lost_ownership(idempotency_repo):
    """Fencing: a stale owner cannot overwrite after a new owner reclaimed."""
    r1 = await idempotency_repo.reserve("k7")
    # Simulate lease expiry by backdating the row.
    from sqlalchemy import text as sql_text

    async with idempotency_repo._session_factory() as session:  # type: ignore[attr-defined]
        await session.execute(
            sql_text(
                "UPDATE idempotency_operations SET lease_expires_at = now() - interval '1 hour' "
                "WHERE key = 'k7'"
            )
        )
        await session.commit()

    # A new caller reclaims.
    r2 = await idempotency_repo.reserve("k7")
    assert r2.status == ReserveStatus.ACQUIRED
    assert r2.owner_token != r1.owner_token

    # The stale owner (r1) tries to write — must fail.
    with pytest.raises(LostOwnershipError):
        await idempotency_repo.put_success(
            "k7", r1.owner_token, SuccessOutcome(value=1, attempts=1, duration_ms=1.0)
        )

    # The new owner (r2) writes successfully.
    await idempotency_repo.put_success(
        "k7", r2.owner_token, SuccessOutcome(value=2, attempts=1, duration_ms=1.0)
    )
    outcome = await idempotency_repo.get("k7")
    assert isinstance(outcome, SuccessOutcome)
    assert outcome.value == 2  # new owner's value, not stale


async def test_expired_lease_reclaimed_in_reserve(idempotency_repo, session_factory):
    """reserve() atomically reclaims an expired lease — crash recovery."""
    r1 = await idempotency_repo.reserve("k8")
    # Backdate the lease.
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE idempotency_operations SET lease_expires_at = now() - interval '1 hour' "
                "WHERE key = 'k8'"
            )
        )
        await session.commit()

    r2 = await idempotency_repo.reserve("k8")
    assert r2.status == ReserveStatus.ACQUIRED
    assert r2.owner_token is not None
    assert r2.owner_token != r1.owner_token


async def test_release_deletes_in_progress_row(idempotency_repo):
    r = await idempotency_repo.reserve("k9")
    await idempotency_repo.release("k9", r.owner_token)
    # After release, reserve can re-acquire.
    r2 = await idempotency_repo.reserve("k9")
    assert r2.status == ReserveStatus.ACQUIRED


async def test_release_wrong_token_raises_lost_ownership(idempotency_repo):
    await idempotency_repo.reserve("k10")
    wrong = uuid.uuid4()
    with pytest.raises(LostOwnershipError):
        await idempotency_repo.release("k10", wrong)


async def test_renew_lease_extends_expiry(idempotency_repo):
    r = await idempotency_repo.reserve("k11")
    assert await idempotency_repo.renew_lease("k11", r.owner_token) is True


async def test_renew_lease_wrong_token_returns_false(idempotency_repo):
    await idempotency_repo.reserve("k12")
    wrong = uuid.uuid4()
    assert await idempotency_repo.renew_lease("k12", wrong) is False


async def test_renew_lease_after_terminal_returns_false(idempotency_repo):
    r = await idempotency_repo.reserve("k13")
    await idempotency_repo.put_success(
        "k13", r.owner_token, SuccessOutcome(value=1, attempts=1, duration_ms=1.0)
    )
    assert await idempotency_repo.renew_lease("k13", r.owner_token) is False


async def test_concurrent_reserve_only_one_acquired(session_factory, clean_db):
    """Two independent sessions racing on the same key — only one ACQUIRED."""
    store_a = PostgresIdempotencyStore(session_factory, lease_seconds=10)
    store_b = PostgresIdempotencyStore(session_factory, lease_seconds=10)

    r_a, r_b = await asyncio.gather(
        store_a.reserve("k14"),
        store_b.reserve("k14"),
    )
    acquired = [r for r in (r_a, r_b) if r.status == ReserveStatus.ACQUIRED]
    in_progress = [r for r in (r_a, r_b) if r.status == ReserveStatus.IN_PROGRESS]
    assert len(acquired) == 1
    assert len(in_progress) == 1


async def test_wait_for_completion_returns_outcome(idempotency_repo):
    r = await idempotency_repo.reserve("k15")
    await idempotency_repo.put_success(
        "k15", r.owner_token, SuccessOutcome(value=99, attempts=1, duration_ms=1.0)
    )
    outcome = await idempotency_repo.wait_for_completion("k15")
    assert isinstance(outcome, SuccessOutcome)
    assert outcome.value == 99


async def test_wait_for_completion_polls_until_done(idempotency_repo):
    """A waiter polls and eventually sees the owner's terminal outcome."""
    r = await idempotency_repo.reserve("k16")

    async def owner():
        await asyncio.sleep(0.1)
        await idempotency_repo.put_success(
            "k16", r.owner_token, SuccessOutcome(value=7, attempts=1, duration_ms=1.0)
        )

    async def waiter():
        return await idempotency_repo.wait_for_completion("k16")

    owner_task = asyncio.create_task(owner())
    outcome = await asyncio.wait_for(waiter(), timeout=5.0)
    assert isinstance(outcome, SuccessOutcome)
    assert outcome.value == 7
    await owner_task


async def test_wait_for_completion_released_raises_retryable(idempotency_repo):
    r = await idempotency_repo.reserve("k17")
    await idempotency_repo.release("k17", r.owner_token)
    with pytest.raises(RetryableError):
        await idempotency_repo.wait_for_completion("k17")


# --- shared-session (UnitOfWork) mode ----------------------------------------


async def test_shared_session_mode_uses_caller_transaction(session_factory, clean_db):
    """A store built on a shared session defers the commit to the caller."""
    async with session_factory() as shared:
        store = PostgresIdempotencyStore(
            session_factory, session=shared, lease_seconds=10
        )
        result = await store.reserve("k-shared")
        assert result.status == ReserveStatus.ACQUIRED
        # The store must NOT commit — the caller owns the transaction.
        await shared.commit()

    standalone = PostgresIdempotencyStore(session_factory, lease_seconds=10)
    again = await standalone.reserve("k-shared")
    assert again.status == ReserveStatus.IN_PROGRESS


# --- reserve(): losing the reclaim race --------------------------------------


async def _backdate_lease(session_factory, key: str) -> None:
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE idempotency_operations "
                "SET lease_expires_at = now() - interval '1 hour' "
                "WHERE key = :key"
            ),
            {"key": key},
        )
        await session.commit()


async def test_reserve_reclaim_lost_to_in_progress_owner(
    session_factory, clean_db, monkeypatch
):
    """Losing the atomic reclaim to another in-progress owner → IN_PROGRESS."""
    store = PostgresIdempotencyStore(session_factory, lease_seconds=10)
    first = await store.reserve("k-race-lost")
    assert first.status == ReserveStatus.ACQUIRED
    await _backdate_lease(session_factory, "k-race-lost")

    async def reclaim_always_loses(session, key, new_token, lease_seconds):
        return False  # a concurrent worker beat us to the reclaim

    monkeypatch.setattr(postgres_idempotency, "_try_reclaim", reclaim_always_loses)

    second = await store.reserve("k-race-lost")
    assert second.status == ReserveStatus.IN_PROGRESS
    assert second.owner_token is None


async def test_reserve_reclaim_lost_to_completed_worker(
    session_factory, clean_db, monkeypatch
):
    """Losing the atomic reclaim to a worker that completed → COMPLETED."""
    store = PostgresIdempotencyStore(session_factory, lease_seconds=10)
    await store.reserve("k-race-done")
    await _backdate_lease(session_factory, "k-race-done")

    async def concurrent_worker_completes(session, key, new_token, lease_seconds):
        # The reclaim lost the race: another worker already wrote a
        # terminal outcome for the key while we were retrying.
        await session.execute(
            text(
                "UPDATE idempotency_operations "
                "SET state = 'SUCCESS', outcome = CAST(:outcome AS jsonb), "
                "owner_token = NULL, lease_expires_at = NULL "
                "WHERE key = :key"
            ),
            {
                "outcome": json.dumps(
                    {
                        "tag": "success",
                        "value": 5,
                        "attempts": 1,
                        "duration_ms": 1.0,
                    }
                ),
                "key": key,
            },
        )
        # Drop the identity-map objects loaded before the concurrent commit
        # so the re-read below observes the new row state.
        session.expire_all()
        return False

    monkeypatch.setattr(
        postgres_idempotency, "_try_reclaim", concurrent_worker_completes
    )

    result = await store.reserve("k-race-done")
    assert result.status == ReserveStatus.COMPLETED
    assert result.owner_token is None

    # The completed outcome is readable through the store.
    outcome = await store.get("k-race-done")
    assert isinstance(outcome, SuccessOutcome)
    assert outcome.value == 5


# --- wait_for_completion() edge paths ----------------------------------------


async def test_wait_for_completion_terminal_row_without_outcome_raises(
    session_factory, clean_db
):
    """A terminal row whose outcome payload is missing fails as retryable."""
    store = PostgresIdempotencyStore(session_factory, lease_seconds=10)
    r = await store.reserve("k-no-outcome")
    await store.put_success(
        "k-no-outcome",
        r.owner_token,
        SuccessOutcome(value=1, attempts=1, duration_ms=1.0),
    )
    # Simulate a corrupted/half-written terminal row: state without payload.
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE idempotency_operations SET outcome = NULL WHERE key = 'k-no-outcome'"
            )
        )
        await session.commit()

    with pytest.raises(RetryableError, match="did not complete"):
        await store.wait_for_completion("k-no-outcome")


async def test_wait_for_completion_after_concurrent_completion(
    session_factory, clean_db
):
    """A waiter that raced the owner's commit returns the stored outcome.

    Simulates the owner committing between the waiter's first read and its
    reserve(): the first ``get`` sees no terminal outcome, the post-reserve
    read does.
    """
    store = PostgresIdempotencyStore(session_factory, lease_seconds=10)
    r = await store.reserve("k-late-done")
    await store.put_success(
        "k-late-done",
        r.owner_token,
        SuccessOutcome(value=3, attempts=1, duration_ms=1.0),
    )

    real_get = store.get
    calls = 0

    async def get_none_on_first_call(key):
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        return await real_get(key)

    store.get = get_none_on_first_call

    outcome = await store.wait_for_completion("k-late-done")
    assert isinstance(outcome, SuccessOutcome)
    assert outcome.value == 3


async def test_wait_for_completion_deadline_expired_raises(
    session_factory, clean_db, monkeypatch
):
    """An expired poll deadline raises RetryableError without polling."""
    monkeypatch.setattr(postgres_idempotency, "_POLL_TIMEOUT_SECONDS", 0)
    store = PostgresIdempotencyStore(session_factory, lease_seconds=10)

    with pytest.raises(RetryableError, match="Timed out"):
        await store.wait_for_completion("k-never-completes")
