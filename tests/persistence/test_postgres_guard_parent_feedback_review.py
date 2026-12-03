"""Postgres integration tests for the parent-feedback review job outbox.

Covers the durable-delivery guarantees: enqueue idempotency on the
inbound message ID, claim/lease fencing (SKIP LOCKED + lease tokens),
run-ID persistence for partial-success recovery, bounded retries,
retention expiry/cleanup, stats, atomic enqueue within the unit of work
(feedback + review intent commit together), and account-deletion
cascades.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from echo_v2.domain.guard_parent_feedback import GuardFeedbackRating
from echo_v2.persistence.postgres_guard_parent_feedback import (
    PostgresGuardParentFeedbackRepository,
)
from echo_v2.persistence.postgres_guard_parent_feedback_review import (
    PostgresGuardParentFeedbackReviewJobRepository,
)

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


def _ids(seed: str) -> tuple[str, str, str]:
    return (
        str(uuid.uuid5(uuid.NAMESPACE_DNS, f"action-{seed}")),
        str(uuid.uuid5(uuid.NAMESPACE_DNS, f"guardian-{seed}")),
        str(uuid.uuid5(uuid.NAMESPACE_DNS, f"child-{seed}")),
    )


async def _seed_pair(session_factory, seed: str) -> tuple[str, str, str]:
    action_id, guardian, child = _ids(seed)
    async with session_factory() as session:
        for user_id in (guardian, child):
            await session.execute(
                text(
                    "INSERT INTO users (id, phone_number) "
                    "VALUES (CAST(:id AS uuid), :phone) ON CONFLICT DO NOTHING"
                ).bindparams(
                    id=user_id,
                    phone=f"+9725{abs(hash((seed, user_id))) % 1000000000:09d}",
                )
            )
        await session.commit()
    return action_id, guardian, child


async def test_enqueue_is_idempotent_on_inbound_message_id(
    session_factory, clean_db
) -> None:
    repo = PostgresGuardParentFeedbackReviewJobRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "idem")
    for _ in range(3):
        await repo.enqueue_negative_review(
            inbound_message_id="wamid.SAME",
            notification_action_id=action_id,
            guardian_user_id=guardian,
            child_user_id=child,
            guard_type="security",
            assessment_id=None,
        )
    stats = await repo.stats()
    assert stats["status_pending"] == 1


async def test_distinct_clicks_each_get_a_job(session_factory, clean_db) -> None:
    repo = PostgresGuardParentFeedbackReviewJobRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "distinct")
    for index in range(3):
        await repo.enqueue_negative_review(
            inbound_message_id=f"wamid.{index}",
            notification_action_id=action_id,
            guardian_user_id=guardian,
            child_user_id=child,
            guard_type="security",
            assessment_id=None,
        )
    stats = await repo.stats()
    assert stats["status_pending"] == 3


async def test_claim_marks_running_with_lease(session_factory, clean_db) -> None:
    repo = PostgresGuardParentFeedbackReviewJobRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "claim")
    await repo.enqueue_negative_review(
        inbound_message_id="wamid.1",
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="security",
        assessment_id=None,
    )
    jobs = await repo.claim_due(limit=5, lease_seconds=60)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.status == "running"
    assert job.attempt_count == 1
    assert job.lease_token is not None
    assert job.lease_expires_at is not None
    # The lease blocks a concurrent claim.
    assert await repo.claim_due(limit=5, lease_seconds=60) == []


async def test_expired_lease_is_reclaimed(session_factory, clean_db) -> None:
    repo = PostgresGuardParentFeedbackReviewJobRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "reclaim")
    await repo.enqueue_negative_review(
        inbound_message_id="wamid.1",
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="security",
        assessment_id=None,
    )
    jobs = await repo.claim_due(limit=5, lease_seconds=60)
    assert len(jobs) == 1
    # Simulate a crashed worker: expire the lease directly.
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE guard_parent_feedback_review_jobs "
                "SET lease_expires_at = now() - interval '1 minute'"
            )
        )
        await session.commit()
    reclaimed = await repo.claim_due(limit=5, lease_seconds=60)
    assert len(reclaimed) == 1
    assert reclaimed[0].attempt_count == 2


async def test_mark_run_created_and_completed_with_fencing(
    session_factory, clean_db
) -> None:
    repo = PostgresGuardParentFeedbackReviewJobRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "fence")
    await repo.enqueue_negative_review(
        inbound_message_id="wamid.1",
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="security",
        assessment_id=None,
    )
    job = (await repo.claim_due(limit=1))[0]
    # A stale/foreign lease token is fenced out.
    assert not await repo.mark_run_created(
        job.id,
        lease_token="00000000-0000-0000-0000-000000000000",
        langsmith_run_id="run-1",
        queue_id="queue-1",
    )
    assert await repo.mark_run_created(
        job.id,
        lease_token=job.lease_token or "",
        langsmith_run_id="run-1",
        queue_id="queue-1",
    )
    # The lease is kept so the SAME worker iteration finishes the queue
    # insertion; mark_completed still fences on the original lease.
    assert await repo.mark_completed(job.id, lease_token=job.lease_token or "")
    stats = await repo.stats()
    assert stats["status_completed"] == 1


async def test_queue_stage_retry_after_partial_success(
    session_factory, clean_db
) -> None:
    """Run persisted + queue insert failed → retry only the queue stage."""
    repo = PostgresGuardParentFeedbackReviewJobRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "queue-retry")
    await repo.enqueue_negative_review(
        inbound_message_id="wamid.1",
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="security",
        assessment_id=None,
    )
    job = (await repo.claim_due(limit=1))[0]
    assert await repo.mark_run_created(
        job.id,
        lease_token=job.lease_token or "",
        langsmith_run_id="run-1",
        queue_id="queue-1",
    )
    # The queue insertion fails: retry_or_fail at the queue stage clears
    # the lease and keeps the persisted run ID.
    assert await repo.retry_or_fail(
        job,
        error="ConnectionError",
        max_attempts=3,
        backoff_seconds=0,
        queue_stage=True,
    )
    reclaimed = await repo.claim_due(limit=1)
    assert len(reclaimed) == 1
    assert reclaimed[0].langsmith_run_id == "run-1"
    assert reclaimed[0].queue_attempt_count == 1
    assert reclaimed[0].attempt_count == 1  # run stage not re-counted
    assert await repo.mark_completed(
        reclaimed[0].id, lease_token=reclaimed[0].lease_token or ""
    )
    assert (await repo.stats())["status_completed"] == 1


async def test_retry_or_fail_bounds_attempts(session_factory, clean_db) -> None:
    repo = PostgresGuardParentFeedbackReviewJobRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "retry")
    await repo.enqueue_negative_review(
        inbound_message_id="wamid.1",
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="security",
        assessment_id=None,
    )
    job = (await repo.claim_due(limit=1))[0]
    assert await repo.retry_or_fail(
        job, error="ConnectionError", max_attempts=2, backoff_seconds=0
    )
    job = (await repo.claim_due(limit=1))[0]
    assert job.status == "running"
    assert await repo.retry_or_fail(
        job, error="ConnectionError", max_attempts=2, backoff_seconds=0
    )
    stats = await repo.stats()
    assert stats["status_failed"] == 1


async def test_skip_records_reason(session_factory, clean_db) -> None:
    repo = PostgresGuardParentFeedbackReviewJobRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "skip")
    await repo.enqueue_negative_review(
        inbound_message_id="wamid.1",
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="security",
        assessment_id=None,
    )
    job = (await repo.claim_due(limit=1))[0]
    assert await repo.skip(
        job.id, lease_token=job.lease_token or "", reason="feedback_purged"
    )
    stats = await repo.stats()
    assert stats["status_skipped"] == 1
    assert stats["skipped_feedback_purged"] == 1


async def test_expire_and_cleanup_retention(session_factory, clean_db) -> None:
    repo = PostgresGuardParentFeedbackReviewJobRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "retention")
    await repo.enqueue_negative_review(
        inbound_message_id="wamid.1",
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="security",
        assessment_id=None,
    )
    # Age the row beyond the feedback retention window.
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE guard_parent_feedback_review_jobs "
                "SET created_at = now() - interval '200 days'"
            )
        )
        await session.commit()
    assert (
        await repo.expire_before(cutoff=datetime.now(timezone.utc) - timedelta(days=90))
        == 1
    )
    stats = await repo.stats()
    assert stats["status_expired"] == 1
    # Terminal rows older than the review retention are deleted.
    assert (
        await repo.cleanup_terminal_before(
            cutoff=datetime.now(timezone.utc) - timedelta(days=90)
        )
        == 1
    )
    assert await repo.stats() == {}


async def test_uow_enqueues_atomically_with_feedback(session_factory, clean_db) -> None:
    """Feedback and review intent commit in ONE transaction."""
    from echo_v2.persistence.unit_of_work import PostgresUnitOfWork

    feedback_repo = PostgresGuardParentFeedbackRepository(session_factory)
    review_repo = PostgresGuardParentFeedbackReviewJobRepository(session_factory)
    uow_factory = lambda: PostgresUnitOfWork(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "atomic")
    async with uow_factory() as uow:
        await uow.guard_parent_feedback.record_response(
            notification_action_id=action_id,
            guardian_user_id=guardian,
            child_user_id=child,
            guard_type="security",
            assessment_id=None,
            rating=GuardFeedbackRating.NOT_HELPFUL,
            inbound_message_id="wamid.ATOMIC",
            provider_timestamp=NOW,
        )
        await uow.guard_parent_feedback_reviews.enqueue_negative_review(
            inbound_message_id="wamid.ATOMIC",
            notification_action_id=action_id,
            guardian_user_id=guardian,
            child_user_id=child,
            guard_type="security",
            assessment_id=None,
        )
    effective = await feedback_repo.get(
        notification_action_id=action_id, guardian_user_id=guardian
    )
    assert effective is not None
    assert effective.rating is GuardFeedbackRating.NOT_HELPFUL
    assert (await review_repo.stats())["status_pending"] == 1


async def test_uow_rollback_removes_review_intent_with_feedback(
    session_factory, clean_db
) -> None:
    """A failed transaction leaves NEITHER feedback NOR review intent."""
    from echo_v2.persistence.unit_of_work import PostgresUnitOfWork

    feedback_repo = PostgresGuardParentFeedbackRepository(session_factory)
    review_repo = PostgresGuardParentFeedbackReviewJobRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "rollback")
    with pytest.raises(RuntimeError, match="boom"):
        async with PostgresUnitOfWork(session_factory) as uow:
            await uow.guard_parent_feedback.record_response(
                notification_action_id=action_id,
                guardian_user_id=guardian,
                child_user_id=child,
                guard_type="security",
                assessment_id=None,
                rating=GuardFeedbackRating.NOT_HELPFUL,
                inbound_message_id="wamid.ROLLBACK",
                provider_timestamp=NOW,
            )
            await uow.guard_parent_feedback_reviews.enqueue_negative_review(
                inbound_message_id="wamid.ROLLBACK",
                notification_action_id=action_id,
                guardian_user_id=guardian,
                child_user_id=child,
                guard_type="security",
                assessment_id=None,
            )
            raise RuntimeError("boom")
    assert (
        await feedback_repo.get(
            notification_action_id=action_id, guardian_user_id=guardian
        )
        is None
    )
    assert await review_repo.stats() == {}


async def test_concurrent_enqueue_creates_single_row(session_factory, clean_db) -> None:
    repo = PostgresGuardParentFeedbackReviewJobRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "concurrent")

    async def enqueue() -> None:
        await repo.enqueue_negative_review(
            inbound_message_id="wamid.RACE",
            notification_action_id=action_id,
            guardian_user_id=guardian,
            child_user_id=child,
            guard_type="security",
            assessment_id=None,
        )

    await asyncio.gather(*[enqueue() for _ in range(8)])
    assert (await repo.stats())["status_pending"] == 1


async def test_account_deletion_cascades(session_factory, clean_db) -> None:
    repo = PostgresGuardParentFeedbackReviewJobRepository(session_factory)
    action_id, guardian, child = await _seed_pair(session_factory, "cascade")
    await repo.enqueue_negative_review(
        inbound_message_id="wamid.1",
        notification_action_id=action_id,
        guardian_user_id=guardian,
        child_user_id=child,
        guard_type="security",
        assessment_id=None,
    )
    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM users WHERE id = CAST(:id AS uuid)").bindparams(
                id=guardian
            )
        )
        await session.commit()
    assert await repo.stats() == {}


async def test_postgres_latest_enrichment_reader(session_factory, clean_db) -> None:
    """The read-only enrichment reader returns the latest row per message."""
    from echo_v2.persistence.credential_cipher import IdentityCredentialCipher
    from echo_v2.services.guard_parent_feedback_review_payload import (
        PostgresLatestEnrichmentReader,
    )

    _, _guardian, child = await _seed_pair(session_factory, "enrich")
    cipher = IdentityCredentialCipher()
    async with session_factory() as session:
        result = await session.execute(
            text(
                "INSERT INTO whatsapp_connections "
                "(user_id, provider, provider_connection_id, credentials, "
                "webhook_token_hash, connection_status) "
                "VALUES (CAST(:uid AS uuid), 'baileys', :pid, :creds, "
                ":token, 'connected') RETURNING id"
            ).bindparams(
                uid=child,
                pid=f"conn-{child[:8]}",
                creds=cipher.encrypt(b"{}"),
                token=cipher.encrypt(b"token"),
            )
        )
        connection_id = str(result.scalar_one())
        result = await session.execute(
            text(
                "INSERT INTO messages (user_id, connection_id, chat_id, "
                "provider_message_id, direction, timestamp, message_type, text) "
                "VALUES (CAST(:uid AS uuid), CAST(:cid AS uuid), :chat, :pid, "
                "'inbound', now(), 'image', 'caption') RETURNING id"
            ).bindparams(uid=child, cid=connection_id, chat="chat-1", pid="wamid.E1"),
        )
        message_id = str(result.scalar_one())
        for version, status, text_value in (
            ("v1", "failed", None),
            ("v2", "completed", "a photo of a dog"),
        ):
            await session.execute(
                text(
                    "INSERT INTO message_enrichments "
                    "(id, message_id, enrichment_version, status, kind, text) "
                    "VALUES (gen_random_uuid(), CAST(:mid AS uuid), :ver, "
                    ":status, 'IMAGE_SUMMARY', :txt)"
                ).bindparams(
                    mid=message_id, ver=version, status=status, txt=text_value
                ),
            )
        await session.commit()

    reader = PostgresLatestEnrichmentReader(session_factory)
    rows = await reader.latest_for_messages([message_id, "missing-id"])
    assert set(rows) == {message_id}
    row = rows[message_id]
    assert row["enrichment_version"] == "v2"
    assert row["status"] == "completed"
    assert row["text"] == "a photo of a dog"
