from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from echo_v2.persistence.evaluation_publications import (
    PostgresEvaluationPublicationRepository,
)
from echo_v2.persistence.orm import EvaluationPublicationRow

pytestmark = pytest.mark.asyncio


def _payload(signal_id: str = "judge-1") -> dict:
    return {
        "inputs": {"analyzer_type": "wfm", "analyzer_input": {"text": "synthetic"}},
        "outputs": {
            "analyzer_output": {"decision": "waiting_for_me"},
            "judge_output": {"score": 0.0},
            "feedback_signals": [{"kind": "judge_disagreement", "score": 0.0}],
        },
        "metadata": {
            "case_type": "wfm",
            "original_execution_at": datetime.now(timezone.utc).isoformat(),
        },
        "signals": [{"signal_id": signal_id, "kind": "judge_disagreement"}],
        "selection_reasons": ["judge_disagreement"],
    }


async def test_publication_outbox_merges_signals_and_uses_leases(
    session_factory, clean_db
) -> None:
    repository = PostgresEvaluationPublicationRepository(session_factory)
    expires_at = datetime.now(timezone.utc) + timedelta(days=7)
    case = _payload()
    first = await repository.enqueue_case(
        case_key="wfm:synthetic-result",
        case_type="wfm",
        payload=case,
        queue_ids=("judge-queue",),
        expires_at=expires_at,
    )
    duplicate = await repository.enqueue_case(
        case_key="wfm:synthetic-result",
        case_type="wfm",
        payload=case,
        queue_ids=("judge-queue",),
        expires_at=expires_at,
    )
    assert first.id == duplicate.id
    assert duplicate.revision == first.revision

    feedback_case = {
        **case,
        "outputs": {
            "analyzer_output": {"decision": "waiting_for_me"},
            "user_feedback": "false_positive",
            "feedback_signals": [
                {"kind": "user_false_positive", "value": "false_positive"}
            ],
        },
        "metadata": {
            "case_type": "wfm",
            "original_execution_at": case["metadata"]["original_execution_at"],
        },
        "signals": [{"signal_id": "user-1", "kind": "user_false_positive"}],
        "selection_reasons": ["user_false_positive"],
    }
    merged = await repository.enqueue_case(
        case_key="wfm:synthetic-result",
        case_type="wfm",
        payload=feedback_case,
        queue_ids=("user-queue",),
        expires_at=expires_at - timedelta(days=1),
    )
    assert merged.id == first.id
    assert merged.revision == first.revision + 1
    assert set(merged.queue_ids) == {"judge-queue", "user-queue"}
    assert {signal["signal_id"] for signal in merged.payload["signals"]} == {
        "judge-1",
        "user-1",
    }
    assert merged.expires_at == expires_at - timedelta(days=1)

    claim = (await repository.claim_due(limit=1, lease_seconds=30))[0]
    assert claim.status == "running"
    assert await repository.mark_run_created(
        claim,
        run_id="retrospective-run",
        run_start_time=datetime.now(timezone.utc).isoformat(),
    )
    assert await repository.mark_queue_added(claim, queue_id="judge-queue")
    assert await repository.mark_queue_added(claim, queue_id="user-queue")
    assert await repository.mark_completed(claim)
    assert await repository.claim_due(limit=1, lease_seconds=30) == []


async def test_publication_retry_limit_and_stale_lease_recovery(
    session_factory, clean_db
) -> None:
    repository = PostgresEvaluationPublicationRepository(session_factory)
    expires_at = datetime.now(timezone.utc) + timedelta(days=7)
    row = await repository.enqueue_case(
        case_key="wfm:retry",
        case_type="wfm",
        payload=_payload(),
        queue_ids=(),
        expires_at=expires_at,
    )
    claim = (await repository.claim_due(limit=1, lease_seconds=30))[0]
    assert not await repository.mark_completed(replace(claim, lease_token="wrong"))
    assert await repository.retry_or_fail(
        claim, error="transient", max_attempts=2, backoff_seconds=0
    )
    retry_claim = (await repository.claim_due(limit=1, lease_seconds=1))[0]
    async with session_factory() as session:
        await session.execute(
            update(EvaluationPublicationRow)
            .where(EvaluationPublicationRow.id == row.id)
            .values(lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )
        await session.commit()
    recovered = (await repository.claim_due(limit=1, lease_seconds=30))[0]
    assert recovered.attempt_count == retry_claim.attempt_count + 1
    assert await repository.retry_or_fail(
        recovered, error="terminal", max_attempts=2, backoff_seconds=0
    )
    assert await repository.claim_due(limit=1, lease_seconds=30) == []

    reopened = await repository.enqueue_case(
        case_key="wfm:retry",
        case_type="wfm",
        payload=_payload("judge-2"),
        queue_ids=(),
        expires_at=expires_at,
    )
    assert reopened.status == "pending"
    assert reopened.id == row.id


async def test_expired_publication_payload_is_cleared_and_never_claimed(
    session_factory, clean_db
) -> None:
    repository = PostgresEvaluationPublicationRepository(session_factory)
    expires_at = datetime.now(timezone.utc) + timedelta(days=1)
    await repository.enqueue_case(
        case_key="wfm:expired",
        case_type="wfm",
        payload={"inputs": {"text": "synthetic"}, "signals": []},
        queue_ids=(),
        expires_at=expires_at,
    )
    async with session_factory() as session:
        await session.execute(
            update(EvaluationPublicationRow)
            .where(EvaluationPublicationRow.case_key == "wfm:expired")
            .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )
        await session.commit()
    assert await repository.expire_due(now=datetime.now(timezone.utc)) == 1
    assert await repository.claim_due(limit=1, lease_seconds=30) == []
    async with session_factory() as session:
        row = (
            await session.execute(
                select(EvaluationPublicationRow).where(
                    EvaluationPublicationRow.case_key == "wfm:expired"
                )
            )
        ).scalar_one()
        assert row.status == "expired"
        assert row.payload == {}
    terminal = await repository.enqueue_case(
        case_key="wfm:expired",
        case_type="wfm",
        payload={"inputs": {"text": "replacement"}, "signals": []},
        queue_ids=(),
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    assert terminal.status == "expired"
    assert terminal.payload == {}


async def test_terminal_publication_metadata_is_cleaned_up(
    session_factory, clean_db
) -> None:
    repository = PostgresEvaluationPublicationRepository(session_factory)
    await repository.enqueue_case(
        case_key="wfm:terminal",
        case_type="wfm",
        payload={"inputs": {"text": "synthetic"}, "signals": []},
        queue_ids=(),
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    async with session_factory() as session:
        await session.execute(
            update(EvaluationPublicationRow)
            .where(EvaluationPublicationRow.case_key == "wfm:terminal")
            .values(
                status="completed",
                updated_at=datetime.now(timezone.utc) - timedelta(days=31),
            )
        )
        await session.commit()
    assert (
        await repository.cleanup_terminal_before(
            cutoff=datetime.now(timezone.utc) - timedelta(days=30), limit=10
        )
        == 1
    )
    assert (
        await repository.cleanup_terminal_before(
            cutoff=datetime.now(timezone.utc), limit=0
        )
        == 0
    )
    async with session_factory() as session:
        remaining = (
            await session.execute(
                select(EvaluationPublicationRow).where(
                    EvaluationPublicationRow.case_key == "wfm:terminal"
                )
            )
        ).scalar_one_or_none()
    assert remaining is None


async def test_enqueue_does_not_report_success_for_expired_pending_row(
    session_factory, clean_db
) -> None:
    repository = PostgresEvaluationPublicationRepository(session_factory)
    expires_at = datetime.now(timezone.utc) + timedelta(days=1)
    await repository.enqueue_case(
        case_key="wfm:pending-expired",
        case_type="wfm",
        payload={"inputs": {"text": "synthetic"}, "signals": []},
        queue_ids=(),
        expires_at=expires_at,
    )
    async with session_factory() as session:
        await session.execute(
            update(EvaluationPublicationRow)
            .where(EvaluationPublicationRow.case_key == "wfm:pending-expired")
            .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )
        await session.commit()
    expired = await repository.enqueue_case(
        case_key="wfm:pending-expired",
        case_type="wfm",
        payload={"inputs": {"text": "late"}, "signals": []},
        queue_ids=(),
        expires_at=expires_at,
    )
    assert expired.status == "expired"
    assert expired.payload == {}
