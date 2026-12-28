"""PostgreSQL integration tests for stratified representative review sampling.

Covers migration 0078 (up/down on a scratch database), the sampling frame
sweep (idempotency, frozen selection decisions, supersession by excluded
newer judgments), label recording with the shared review-events audit
trail (representative events survive evaluation retention while ad hoc
events keep cascading), expiry, FIFO queue ordering, matrix coverage
(``sample_missing``), and the events-table CHECK separation.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from echo_v2.services.guard_judges_service import (
    GuardJudgeRuntimeConfig,
    GuardJudgesService,
)
from sqlalchemy import create_engine, text

from echo_v2.services.guard_review_sampling import (
    GUARD_BOUNDED_WINDOW_CUTOVER,
    GuardReviewSamplingPolicy,
    GuardReviewSamplingService,
)

pytestmark = pytest.mark.asyncio

_REV_0077 = "0077_ai_usage_cache_group"
_REV_0078 = "0078_guard_review_samples"


def _config() -> GuardJudgeRuntimeConfig:
    return GuardJudgeRuntimeConfig(
        enabled=True,
        sampling_rate=1.0,
        provider="openai",
        model="gpt-5.4",
        reasoning_effort="medium",
        timeout_seconds=60,
        max_retries=1,
        snapshot_retention_days=30,
    )


def _judges_service(session_factory) -> GuardJudgesService:
    return GuardJudgesService(
        session_factory=session_factory,
        security=_config(),
        exposure=_config(),
        daily_cost_limit_usd=10.0,
    )


def _sampling_service(
    session_factory, *, ff_rate: float = 1.0
) -> GuardReviewSamplingService:
    return GuardReviewSamplingService(
        session_factory=session_factory,
        policy=GuardReviewSamplingPolicy(ff_rate=ff_rate),
        security_retention_days=30,
        exposure_retention_days=30,
    )


async def _seed_user_and_connection(session_factory) -> tuple[str, str]:
    child_id, connection_id = str(uuid.uuid4()), str(uuid.uuid4())
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, :phone)"),
            {"id": child_id, "phone": f"+950{uuid.uuid4().hex[:9]}"},
        )
        await session.execute(
            text(
                """
                INSERT INTO whatsapp_connections (
                    id, user_id, provider, provider_connection_id, credentials,
                    webhook_token_hash, connection_status
                ) VALUES (:id, :user, 'waha', 'review-sampling-test', 'x', 'y',
                          'connected')
                """
            ),
            {"id": connection_id, "user": child_id},
        )
        await session.commit()
    return child_id, connection_id


def _judge_result(
    verdict: str, *, correction_decision: bool | None = None
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "verdict": verdict,
        "score": {"correct": 1.0, "incorrect": 0.0, "uncertain": 0.5}[verdict],
        "failure_categories": [],
        "explanation": "Representative sampling test.",
        "evidence_message_ids": [],
    }
    if verdict != "correct" and correction_decision is not None:
        result["expected_correction"] = {
            "decision": correction_decision,
            "category": None,
            "child_role": None,
            "evidence_message_ids": [],
        }
    return result


async def _insert_paired_evaluation(
    session_factory,
    *,
    child_id: str,
    connection_id: str,
    assessment_id: str,
    analyzer_decision: bool,
    judge_result: dict[str, Any] | None,
    created_at: datetime,
    status: str = "completed",
    judge_prompt_version: str = "judge-v1",
) -> str:
    """Insert one security assessment + judge evaluation pair."""
    evaluation_id = str(uuid.uuid4())
    async with session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO guard_simple_assessments (
                    id, child_user_id, connection_id, chat_id, chat_type,
                    timezone, window_start, window_end, parent_should_know,
                    child_role, summary, reason, evidence_message_ids,
                    input_message_ids, model, prompt_version,
                    analyzer_version, identity_verified, diagnostics,
                    created_at
                ) VALUES (
                    :assessment, :child, :connection, 'chat', 'private', 'UTC',
                    :created, :created, :decision, 'target', 'summary',
                    'reason', '[]', '[]', 'analyzer', 'baseline-b-v7-binary',
                    '2026-12-10.1', true, '{}', :created
                ) ON CONFLICT (id) DO NOTHING
                """
            ),
            {
                "assessment": assessment_id,
                "child": child_id,
                "connection": connection_id,
                "decision": analyzer_decision,
                "created": created_at,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO guard_judge_evaluations (
                    id, child_user_id, guard_type, assessment_id,
                    serialized_input, analyzer_output, analyzer_model,
                    analyzer_prompt_version, analyzer_version, analyzer_policy,
                    context_hash, judge_prompt_version, configured_judge_model,
                    configured_judge_provider, status, judge_result,
                    judge_model, judge_provider, created_at, updated_at
                ) VALUES (
                    :id, :child, 'security', :assessment,
                    '{"messages":[{"id":"m1","sender":"Parent","text":"hi"}]}',
                    CAST(:analyzer_output AS jsonb), 'analyzer',
                    'baseline-b-v7-binary', '2026-12-10.1', 'policy', 'hash',
                    :judge_prompt_version, 'judge', 'openai', :status,
                    CAST(:judge_result AS jsonb), 'judge', 'openai',
                    :created, :created
                )
                """
            ),
            {
                "id": evaluation_id,
                "child": child_id,
                "assessment": assessment_id,
                "analyzer_output": json.dumps(
                    {"parent_should_know": analyzer_decision}
                ),
                "status": status,
                "judge_prompt_version": judge_prompt_version,
                "judge_result": json.dumps(judge_result) if judge_result else None,
                "created": created_at,
            },
        )
        await session.commit()
    return evaluation_id


async def _frame_rows(session_factory) -> list[dict[str, Any]]:
    async with session_factory() as session:
        result = await session.execute(
            text(
                "SELECT id::text AS sample_id, evaluation_id::text, status, "
                "exclusion_reason, inclusion_probability, "
                "sampling_policy_version, analyzer_decision, judge_decision, "
                "selection_decided_at, evaluation_created_at, created_at "
                "FROM guard_review_samples ORDER BY evaluation_created_at"
            )
        )
        return [dict(row) for row in result.mappings().all()]


async def _update_evaluation(
    session_factory, evaluation_id: str, *, judge_result: dict[str, Any]
) -> None:
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE guard_judge_evaluations SET status = 'completed', "
                "judge_result = CAST(:judge_result AS jsonb) "
                "WHERE id = CAST(:id AS uuid)"
            ),
            {
                "id": evaluation_id,
                "judge_result": json.dumps(judge_result),
            },
        )
        await session.commit()


async def test_migration_0078_up_and_down(postgres_url) -> None:
    """The samples table and events-table extension migrate both ways."""
    from echo_v2.persistence.db import _sync_url

    scratch = f"echo_migration_{uuid.uuid4().hex[:12]}"
    server_url = postgres_url.rsplit("/", 1)[0] + "/test"
    admin = create_engine(server_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}"')
            conn.exec_driver_sql(f'CREATE DATABASE "{scratch}"')
    finally:
        admin.dispose()
    sync_url = _sync_url(postgres_url.rsplit("/", 1)[0] + "/" + scratch)

    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    ini = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "echo_v2"
        / "persistence"
        / "alembic"
        / "alembic.ini"
    )

    def _run(fn, revision: str) -> None:
        import os

        cfg = Config(str(ini))
        cfg.set_main_option("sqlalchemy.url", sync_url)
        saved = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = ""
        try:
            fn(cfg, revision)
        finally:
            if saved is not None:
                os.environ["DATABASE_URL"] = saved
            else:
                os.environ.pop("DATABASE_URL", None)

    try:
        _run(command.upgrade, _REV_0077)
        engine = create_engine(sync_url)
        with engine.begin() as conn:
            nullable = conn.exec_driver_sql(
                "SELECT is_nullable FROM information_schema.columns "
                "WHERE table_name = 'guard_judge_review_events' "
                "AND column_name = 'evaluation_id'"
            ).scalar()
            assert nullable == "NO"
        _run(command.upgrade, _REV_0078)
        with engine.begin() as conn:
            nullable = conn.exec_driver_sql(
                "SELECT is_nullable FROM information_schema.columns "
                "WHERE table_name = 'guard_judge_review_events' "
                "AND column_name = 'evaluation_id'"
            ).scalar()
            assert nullable == "YES"
            sample_id = conn.execute(
                text("SELECT id FROM guard_review_samples LIMIT 1")
            ).scalar()
            assert sample_id is None
        _run(command.downgrade, _REV_0077)
        with engine.begin() as conn:
            exists = conn.exec_driver_sql(
                "SELECT to_regclass('guard_review_samples')"
            ).scalar()
            assert exists is None
        engine.dispose()
    finally:
        admin2 = create_engine(server_url, isolation_level="AUTOCOMMIT")
        with admin2.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{scratch}"')
        admin2.dispose()


async def test_sweep_records_frame_with_frozen_selection(
    session_factory, clean_db
) -> None:
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    now = datetime.now(timezone.utc)
    tt = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=str(uuid.uuid4()),
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=now - timedelta(hours=1),
    )
    ff = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=str(uuid.uuid4()),
        analyzer_decision=False,
        judge_result=_judge_result("incorrect", correction_decision=False),
        created_at=now - timedelta(minutes=30),
    )

    judges = _judges_service(session_factory)
    before = await judges.agreement_matrix(period="24h")
    cell_before = before["matrices"]["security"]["cells"][0]
    assert cell_before["sample_selected"] == 0
    assert before["matrices"]["security"]["sample_missing"] == 2

    service = _sampling_service(session_factory, ff_rate=1.0)
    recorded = await service.sweep()
    assert recorded == 2

    after = await judges.agreement_matrix(period="24h")
    cells = {
        (cell["analyzer_decision"], cell["judge_decision"]): cell
        for cell in after["matrices"]["security"]["cells"]
    }
    assert cells[("true", "true")]["sample_selected"] == 1
    assert cells[("false", "false")]["sample_selected"] == 1
    assert after["matrices"]["security"]["sample_missing"] == 0

    rows = {row["evaluation_id"]: row for row in await _frame_rows(session_factory)}
    assert rows[tt]["status"] == "selected"
    assert float(rows[tt]["inclusion_probability"]) == 1.0
    assert rows[ff]["status"] == "selected"
    assert float(rows[ff]["inclusion_probability"]) == 1.0
    assert rows[tt]["sampling_policy_version"] == (
        "stratified-v1:ff=1.0:seed=echo-guard-review-sampling-v1"
    )
    assert rows[tt]["selection_decided_at"] is not None

    # Re-sweep is a no-op: selection decisions are frozen, never
    # duplicated or re-decided.
    assert await service.sweep() == 0
    assert len(await _frame_rows(session_factory)) == 2


async def test_sweep_applies_ff_rate_and_records_not_selected(
    session_factory, clean_db
) -> None:
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    now = datetime.now(timezone.utc)
    ff = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=str(uuid.uuid4()),
        analyzer_decision=False,
        judge_result=_judge_result("incorrect", correction_decision=False),
        created_at=now - timedelta(hours=1),
    )
    tf = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=str(uuid.uuid4()),
        analyzer_decision=True,
        judge_result=_judge_result("incorrect", correction_decision=False),
        created_at=now - timedelta(minutes=30),
    )

    service = _sampling_service(session_factory, ff_rate=0.0)
    assert await service.sweep() == 2
    rows = {row["evaluation_id"]: row for row in await _frame_rows(session_factory)}
    # FF at rate 0 is never selected but stays in the frame as an
    # auditable denominator; any-true strata are always selected.
    assert rows[ff]["status"] == "not_selected"
    assert float(rows[ff]["inclusion_probability"]) == 0.0
    assert rows[ff]["sampling_policy_version"] == (
        "stratified-v1:ff=0.0:seed=echo-guard-review-sampling-v1"
    )
    assert rows[tf]["status"] == "selected"


async def test_supersession_by_excluded_newer_judgment(
    session_factory, clean_db
) -> None:
    """Targeted matrix-semantics test: the matrix selects the LATEST
    judgment per assessment BEFORE eligibility, so a newer operationally
    excluded judgment removes the assessment from the matrix population
    even though an older eligible judgment exists. The frame must record
    both rows so the population is exactly reconstructable, and the older
    row's frozen selection is never rewritten."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    now = datetime.now(timezone.utc)
    assessment = str(uuid.uuid4())
    older_eligible = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=assessment,
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=now - timedelta(hours=2),
    )
    newer_pending = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=assessment,
        analyzer_decision=True,
        judge_result=None,
        created_at=now - timedelta(hours=1),
        status="pending",
        judge_prompt_version="judge-v2",
    )

    judges = _judges_service(session_factory)
    service = _sampling_service(session_factory, ff_rate=1.0)
    assert await service.sweep() == 2

    rows = {row["evaluation_id"]: row for row in await _frame_rows(session_factory)}
    assert rows[older_eligible]["status"] == "selected"
    assert float(rows[older_eligible]["inclusion_probability"]) == 1.0
    assert rows[newer_pending]["status"] == "excluded"
    assert rows[newer_pending]["exclusion_reason"] == "judgment_pending"
    assert rows[newer_pending]["inclusion_probability"] is None

    # The matrix excludes the assessment entirely (latest judgment is
    # pending) — the older eligible judgment does NOT land in a cell and
    # no selected sample is counted for it.
    matrix = await judges.agreement_matrix(period="24h")
    security = matrix["matrices"]["security"]
    assert security["total"] == 0
    assert {
        "reason": "judgment_pending",
        "count": 1,
        "analyzer_decisions": {"true": 1},
    } in security["excluded"]
    for cell in security["cells"]:
        assert cell["sample_selected"] == 0

    # The pending judgment completes: the frame row flips to eligible
    # with its own one-time selection; the older row is untouched.
    await _update_evaluation(
        session_factory, newer_pending, judge_result=_judge_result("correct")
    )
    assert await service.sweep() == 1
    rows = {row["evaluation_id"]: row for row in await _frame_rows(session_factory)}
    assert rows[newer_pending]["status"] == "selected"
    assert rows[newer_pending]["exclusion_reason"] is None
    assert rows[older_eligible]["status"] == "selected"
    assert rows[older_eligible]["analyzer_decision"] == "true"
    # The matrix now counts the assessment once — through the newer
    # judgment only (no double counting of the rejudged assessment).
    matrix = await judges.agreement_matrix(period="24h")
    security = matrix["matrices"]["security"]
    assert security["total"] == 1
    cells = {
        (cell["analyzer_decision"], cell["judge_decision"]): cell
        for cell in security["cells"]
    }
    assert cells[("true", "true")]["count"] == 1
    assert cells[("true", "true")]["sample_selected"] == 1


async def test_label_recording_appends_audit_events_and_latest_projection(
    session_factory, clean_db
) -> None:
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    evaluation = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=str(uuid.uuid4()),
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    service = _sampling_service(session_factory, ff_rate=1.0)
    assert await service.sweep() == 1
    queue = await service.queue(status="selected")
    assert len(queue["items"]) == 1
    item = queue["items"][0]
    # Blind: the queue listing hides decisions, models, and labels for
    # pending samples.
    assert "analyzer_decision" not in item
    assert "judge_decision" not in item
    assert item["status"] == "selected"
    sample_id = item["sample_id"]
    reviewer = await _seed_reviewer(session_factory)

    first = await service.record_label(
        sample_id=sample_id,
        reviewer_user_id=reviewer,
        label="true",
    )
    assert first["human_label"] == "true"
    assert first["status"] == "reviewed"
    assert first["analyzer_decision"] == "true"
    assert len(first["label_history"]) == 1

    corrected = await service.record_label(
        sample_id=sample_id,
        reviewer_user_id=reviewer,
        label="false",
    )
    assert corrected["human_label"] == "false"
    # The previous label, reviewer, and timestamp stay in the audit
    # trail; the latest valid label is used for estimation.
    assert len(corrected["label_history"]) == 2
    assert corrected["label_history"][0]["human_label"] == "false"
    assert corrected["label_history"][1]["human_label"] == "true"

    rows = await _frame_rows(session_factory)
    assert rows[0]["status"] == "reviewed"

    # Ad hoc review of the same evaluation never becomes a
    # representative observation (event-type separation).
    judges_events = await _count_events(session_factory, event_type="human_review")
    assert judges_events == 0
    _ = evaluation


async def _seed_reviewer(session_factory) -> str:
    reviewer = str(uuid.uuid4())
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, :phone)"),
            {"id": reviewer, "phone": f"+953{uuid.uuid4().hex[:9]}"},
        )
        await session.commit()
    return reviewer


async def _count_events(session_factory, *, event_type: str) -> int:
    async with session_factory() as session:
        result = await session.execute(
            text(
                "SELECT count(*) FROM guard_judge_review_events "
                "WHERE event_type = :event_type"
            ),
            {"event_type": event_type},
        )
        return int(result.scalar_one())


async def test_blind_detail_hides_decisions_until_labeled(
    session_factory, clean_db
) -> None:
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=str(uuid.uuid4()),
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    service = _sampling_service(session_factory, ff_rate=1.0)
    assert await service.sweep() == 1
    sample_id = (await _frame_rows(session_factory))[0]["sample_id"]
    reviewer = await _seed_reviewer(session_factory)

    blind = await service.sample_detail(sample_id=sample_id, reviewer_user_id=reviewer)
    assert blind is not None
    assert blind["status"] == "selected"
    assert blind["serialized_input"]
    for forbidden in (
        "analyzer_decision",
        "judge_decision",
        "analyzer_model",
        "judge_model",
        "inclusion_probability",
        "label_history",
    ):
        assert forbidden not in blind

    await service.record_label(
        sample_id=sample_id, reviewer_user_id=reviewer, label="true"
    )
    revealed = await service.sample_detail(
        sample_id=sample_id, reviewer_user_id=reviewer
    )
    assert revealed is not None
    assert revealed["status"] == "reviewed"
    assert revealed["analyzer_decision"] == "true"
    assert revealed["judge_decision"] == "true"


async def test_expiry_preserves_selection_and_survives_deletion(
    session_factory, clean_db
) -> None:
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    evaluation = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=str(uuid.uuid4()),
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    labeled_evaluation = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=str(uuid.uuid4()),
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=datetime.now(timezone.utc) - timedelta(minutes=30),
    )
    reviewer = str(uuid.uuid4())
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, :phone)"),
            {"id": reviewer, "phone": f"+951{uuid.uuid4().hex[:9]}"},
        )
        await session.commit()

    service = _sampling_service(session_factory, ff_rate=1.0)
    assert await service.sweep() == 2
    samples = {
        row["evaluation_id"]: row["sample_id"]
        for row in await _frame_rows(session_factory)
    }
    selected_sample = samples[evaluation]
    labeled_sample = samples[labeled_evaluation]
    await service.record_label(
        sample_id=labeled_sample, reviewer_user_id=reviewer, label="true"
    )

    # An ad hoc review event on the same evaluation (sample_id NULL).
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_judge_review_events (evaluation_id, "
                "reviewer_user_id, event_type, human_verdict) VALUES ("
                "CAST(:evaluation AS uuid), CAST(:reviewer AS uuid), "
                "'human_review', 'analyzer_correct')"
            ),
            {"evaluation": evaluation, "reviewer": reviewer},
        )
        await session.commit()

    # Retention deletes the evaluation rows (existing cascade behavior).
    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM guard_judge_evaluations WHERE guard_type = 'security'")
        )
        await session.commit()

    queue = await service.queue()
    stats = queue["stats"]
    # Expiration is a review outcome, not a reversal of selection: the
    # expired sample stays in the selected totals.
    assert stats["expired"] == 1
    assert stats["selected_total"] == 2
    assert stats["reviewed"] == 1

    # Representative label events survive evaluation deletion
    # (sample-keyed); ad hoc events cascade away with the evaluation.
    assert await _count_events(session_factory, event_type="representative_review") == 1
    assert await _count_events(session_factory, event_type="human_review") == 0

    detail = await service.sample_detail(
        sample_id=selected_sample, reviewer_user_id=reviewer
    )
    assert detail is not None
    assert detail["status"] == "expired"


async def test_queue_orders_fifo_by_evaluation_creation_time(
    session_factory, clean_db
) -> None:
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    now = datetime.now(timezone.utc)
    order = []
    for hours in (3, 1, 2):
        order.append(
            await _insert_paired_evaluation(
                session_factory,
                child_id=child_id,
                connection_id=connection_id,
                assessment_id=str(uuid.uuid4()),
                analyzer_decision=True,
                judge_result=_judge_result("correct"),
                created_at=now - timedelta(hours=hours),
            )
        )
    service = _sampling_service(session_factory, ff_rate=1.0)
    assert await service.sweep() == 3
    queue = await service.queue(status="selected", limit=2)
    items = queue["items"]
    assert len(items) == 2
    assert items[0]["evaluation_created_at"] < items[1]["evaluation_created_at"]
    assert queue["next_cursor"] is not None
    rest = await service.queue(
        status="selected",
        limit=2,
        before_created_at=datetime.fromisoformat(queue["next_cursor"]["created_at"]),
        before_id=queue["next_cursor"]["id"],
    )
    assert len(rest["items"]) == 1


async def test_events_check_constraints_enforce_source_separation(
    session_factory, clean_db
) -> None:
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    evaluation = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=str(uuid.uuid4()),
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=datetime.now(timezone.utc),
    )
    service = _sampling_service(session_factory, ff_rate=1.0)
    assert await service.sweep() == 1
    sample = (await _frame_rows(session_factory))[0]
    reviewer = str(uuid.uuid4())
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, :phone)"),
            {"id": reviewer, "phone": f"+952{uuid.uuid4().hex[:9]}"},
        )
        await session.commit()

    from sqlalchemy.exc import IntegrityError

    # human_review must not carry a sample linkage: the CHECK fires at
    # INSERT time, and the constraint rejects the row outright.
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                text(
                    "INSERT INTO guard_judge_review_events (evaluation_id, sample_id, "
                    "reviewer_user_id, event_type, human_verdict) VALUES ("
                    "CAST(:evaluation AS uuid), CAST(:sample AS uuid), "
                    "CAST(:reviewer AS uuid), 'human_review', 'analyzer_correct')"
                ),
                {
                    "evaluation": evaluation,
                    "sample": sample["sample_id"],
                    "reviewer": reviewer,
                },
            )
        await session.rollback()

    # representative_review requires a valid absolute verdict.
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                text(
                    "INSERT INTO guard_judge_review_events (sample_id, "
                    "reviewer_user_id, event_type, human_verdict) VALUES ("
                    "CAST(:sample AS uuid), CAST(:reviewer AS uuid), "
                    "'representative_review', 'maybe')"
                ),
                {"sample": sample["sample_id"], "reviewer": reviewer},
            )
        await session.rollback()


async def test_population_projection_matches_matrix_and_supersession(
    session_factory, clean_db
) -> None:
    """Targeted population-contract test (PR3 estimation semantics).

    The matrix population is the LATEST judgment per assessment, THEN
    eligibility. The frame records every judgment; the projection must
    reproduce the matrix population exactly, with each unit carrying its
    own frozen inclusion probability — and a superseded judgment's label
    must NOT transfer to the current unit (no substitution bias).
    """
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    now = datetime.now(timezone.utc)
    # Assessment A: eligible selected+labeled E1 superseded by eligible
    # selected (unlabeled) E2 — E2 is the population unit.
    assessment_a = str(uuid.uuid4())
    e1 = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=assessment_a,
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=now - timedelta(hours=3),
    )
    e2 = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=assessment_a,
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=now - timedelta(hours=2),
        judge_prompt_version="judge-v2",
    )
    # Assessment B: eligible older judgment superseded by a PENDING
    # newer one — the latest judgment is excluded, so B is NOT in the
    # population even though its older judgment is eligible.
    assessment_b = str(uuid.uuid4())
    b_e1 = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=assessment_b,
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=now - timedelta(hours=4),
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=assessment_b,
        analyzer_decision=True,
        judge_result=None,
        created_at=now - timedelta(hours=1),
        status="pending",
        judge_prompt_version="judge-v2",
    )
    # Assessment C: single false/false judgment — not selected at rate 0,
    # but still a population unit (the estimator's denominator includes
    # non-sampled eligible units).
    assessment_c = str(uuid.uuid4())
    c_eval = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=assessment_c,
        analyzer_decision=False,
        judge_result=_judge_result("incorrect", correction_decision=False),
        created_at=now - timedelta(minutes=30),
    )

    reviewer = await _seed_reviewer(session_factory)
    service = _sampling_service(session_factory, ff_rate=0.0)
    assert await service.sweep() == 5
    samples = {
        row["evaluation_id"]: row["sample_id"]
        for row in await _frame_rows(session_factory)
    }
    # Label the SUPERSEDED judgment E1 — it stays in the frame for audit
    # but must not become the current unit's label.
    await service.record_label(
        sample_id=samples[e1], reviewer_user_id=reviewer, label="true"
    )

    judges = _judges_service(session_factory)
    matrix = (await judges.agreement_matrix(period="24h"))["matrices"]["security"]
    cells = {
        (cell["analyzer_decision"], cell["judge_decision"]): cell
        for cell in matrix["cells"]
    }
    # The matrix counts A once (via E2) and C once; B is excluded via its
    # pending latest judgment; A's superseded E1 lands in no cell.
    assert matrix["total"] == 2
    assert cells[("true", "true")]["count"] == 1
    assert cells[("false", "false")]["count"] == 1
    assert {
        "reason": "judgment_pending",
        "count": 1,
        "analyzer_decisions": {"true": 1},
    } in matrix["excluded"]

    projection = await service.population_projection(
        guard_type="security", since=now - timedelta(hours=24)
    )
    by_assessment = {row["assessment_id"]: row for row in projection}
    assert set(by_assessment) == {assessment_a, assessment_c}

    unit_a = by_assessment[assessment_a]
    assert unit_a["evaluation_id"] == e2
    assert float(unit_a["inclusion_probability"]) == 1.0
    assert unit_a["sampling_policy_version"] == (
        "stratified-v1:ff=0.0:seed=echo-guard-review-sampling-v1"
    )
    assert unit_a["selection_decided_at"] is not None
    # The superseded judgment's label is NOT transferred to the current
    # unit — the unit remains unlabeled (non-response), no substitution.
    assert unit_a["human_label"] is None

    unit_c = by_assessment[assessment_c]
    assert unit_c["evaluation_id"] == c_eval
    assert unit_c["status"] == "not_selected"
    assert float(unit_c["inclusion_probability"]) == 0.0

    # The projection's strata reproduce the matrix cell counts exactly.
    strata = sorted(
        (row["analyzer_decision"], row["judge_decision"]) for row in projection
    )
    assert strata == [("false", "false"), ("true", "true")]

    # The labeled superseded row stays in the frame (audit) but never in
    # the projection, and a re-sweep leaves every decided row untouched.
    frame = {row["evaluation_id"]: row for row in await _frame_rows(session_factory)}
    assert frame[e1]["status"] == "reviewed"
    decided_before = {key: row["selection_decided_at"] for key, row in frame.items()}
    await service.sweep()
    frame_after = {
        row["evaluation_id"]: row for row in await _frame_rows(session_factory)
    }
    assert frame_after[e1]["status"] == "reviewed"
    for key, decided_at in decided_before.items():
        if decided_at is not None:
            assert frame_after[key]["selection_decided_at"] == decided_at
    assert e1 not in {row["evaluation_id"] for row in projection}
    _ = b_e1


async def test_selection_timestamps_distinct_from_evaluation_creation(
    session_factory, clean_db
) -> None:
    """evaluation_created_at (population window, FIFO) is distinct from
    selection_decided_at (when the sampling decision was persisted)."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    evaluation_created = datetime.now(timezone.utc) - timedelta(hours=5)
    evaluation = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=str(uuid.uuid4()),
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=evaluation_created,
    )
    service = _sampling_service(session_factory, ff_rate=1.0)
    assert await service.sweep() == 1
    row = (await _frame_rows(session_factory))[0]

    # The frame records the evaluation's creation time verbatim —
    # that is what windows and FIFO order on.
    assert row["evaluation_created_at"] == evaluation_created
    # The decision was persisted ~5 hours later and is recorded
    # separately; the two timestamps are never conflated.
    assert row["selection_decided_at"] is not None
    assert row["selection_decided_at"] > evaluation_created + timedelta(hours=4)
    assert row["created_at"] >= row["selection_decided_at"] - timedelta(seconds=5)

    # Population windows filter on evaluation_created_at — NOT on the
    # decision or persistence timestamps: an old evaluation swept
    # recently still belongs to the historical window.
    recent = await service.population_projection(
        guard_type="security", since=datetime.now(timezone.utc) - timedelta(hours=1)
    )
    assert recent == []
    historical = await service.population_projection(
        guard_type="security", since=datetime.now(timezone.utc) - timedelta(hours=6)
    )
    assert [row["evaluation_id"] for row in historical] == [evaluation]


async def test_blind_review_workflow_end_to_end(session_factory, clean_db) -> None:
    """Full flow: blind queue → blind detail (audited) → initial label →
    reveal → re-open (audited) → correction → PostgreSQL persistence →
    re-sweep immutability."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=str(uuid.uuid4()),
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    reviewer = await _seed_reviewer(session_factory)
    service = _sampling_service(session_factory, ff_rate=1.0)
    assert await service.sweep() == 1
    sample_id = (await _frame_rows(session_factory))[0]["sample_id"]

    # Blind queue listing: pending items expose no decisions or labels.
    queue = await service.queue(status="selected")
    item = queue["items"][0]
    assert item["sample_id"] == sample_id
    assert "analyzer_decision" not in item
    assert "judge_decision" not in item

    # Blind detail: conversation only — the ENTIRE payload contains no
    # decision, model, probability, or history field, and the access is
    # audited as a sensitive-snapshot view.
    blind = await service.sample_detail(sample_id=sample_id, reviewer_user_id=reviewer)
    assert blind is not None
    assert blind["status"] == "selected"
    assert blind["serialized_input"]
    blind_json = json.dumps(blind)
    for forbidden in (
        "analyzer_decision",
        "judge_decision",
        "analyzer_model",
        "judge_model",
        "inclusion_probability",
        "sampling_policy_version",
        "label_history",
    ):
        assert forbidden not in blind_json
    assert await _count_events(session_factory, event_type="snapshot_viewed") == 1

    # Initial label → the same response reveals the decisions, stratum,
    # models, and the frozen selection metadata.
    reveal = await service.record_label(
        sample_id=sample_id, reviewer_user_id=reviewer, label="true"
    )
    assert reveal is not None
    assert reveal["status"] == "reviewed"
    assert reveal["analyzer_decision"] == "true"
    assert reveal["judge_decision"] == "true"
    assert reveal["selection_decided_at"] is not None
    assert len(reveal["label_history"]) == 1
    assert reveal["label_history"][0]["human_label"] == "true"

    # Re-opening a reviewed sample reveals directly and is audited too.
    reopened = await service.sample_detail(
        sample_id=sample_id, reviewer_user_id=reviewer
    )
    assert reopened is not None
    assert reopened["status"] == "reviewed"
    assert reopened["human_label"] == "true"
    assert reopened["serialized_input"]
    assert await _count_events(session_factory, event_type="snapshot_viewed") == 2

    # Correction: appends an event (prior label preserved in the audit
    # trail), the latest valid label becomes the projection.
    corrected = await service.record_label(
        sample_id=sample_id, reviewer_user_id=reviewer, label="false"
    )
    assert corrected is not None
    assert corrected["human_label"] == "false"
    assert [event["human_label"] for event in corrected["label_history"]] == [
        "false",
        "true",
    ]

    # PostgreSQL persistence: two append-only events + the latest-label
    # projection on the sample row.
    assert await _count_events(session_factory, event_type="representative_review") == 2
    row = (await _frame_rows(session_factory))[0]
    assert row["status"] == "reviewed"
    decided_before = row["selection_decided_at"]
    label_before = row["analyzer_decision"], row["judge_decision"]

    # A later sweep never rewrites a decided, labeled row.
    await service.sweep()
    row_after = (await _frame_rows(session_factory))[0]
    assert row_after["status"] == "reviewed"
    assert row_after["selection_decided_at"] == decided_before
    assert (row_after["analyzer_decision"], row_after["judge_decision"]) == label_before


async def _bulk_insert_evaluations(
    session_factory,
    *,
    child_id: str,
    connection_id: str,
    count: int,
    created_at: datetime,
    status: str,
    judge_result: dict[str, Any] | None,
) -> list[str]:
    """Bulk-insert assessments + evaluations in one transaction."""
    evaluation_ids: list[str] = []
    async with session_factory() as session:
        for index in range(count):
            assessment_id = str(uuid.uuid4())
            evaluation_id = str(uuid.uuid4())
            evaluation_ids.append(evaluation_id)
            created = created_at + timedelta(seconds=index)
            await session.execute(
                text(
                    """
                    INSERT INTO guard_simple_assessments (
                        id, child_user_id, connection_id, chat_id, chat_type,
                        timezone, window_start, window_end, parent_should_know,
                        child_role, summary, reason, evidence_message_ids,
                        input_message_ids, model, prompt_version,
                        analyzer_version, identity_verified, diagnostics,
                        created_at
                    ) VALUES (
                        :assessment, :child, :connection, 'chat', 'private',
                        'UTC', :created, :created, true, 'target', 'summary',
                        'reason', '[]', '[]', 'analyzer',
                        'baseline-b-v7-binary', '2026-12-10.1', true, '{}',
                        :created
                    )
                    """
                ),
                {
                    "assessment": assessment_id,
                    "child": child_id,
                    "connection": connection_id,
                    "created": created,
                },
            )
            await session.execute(
                text(
                    """
                    INSERT INTO guard_judge_evaluations (
                        id, child_user_id, guard_type, assessment_id,
                        serialized_input, analyzer_output, analyzer_model,
                        analyzer_prompt_version, analyzer_version,
                        analyzer_policy, context_hash, judge_prompt_version,
                        configured_judge_model, configured_judge_provider,
                        status, judge_result, judge_model, judge_provider,
                        created_at, updated_at
                    ) VALUES (
                        :id, :child, 'security', :assessment,
                        '{"messages":[{"id":"m1","sender":"Parent","text":"hi"}]}',
                        CAST(:analyzer_output AS jsonb), 'analyzer',
                        'baseline-b-v7-binary', '2026-12-10.1', 'policy',
                        'hash', 'judge-v1', 'judge', 'openai', :status,
                        CAST(:judge_result AS jsonb), 'judge', 'openai',
                        :created, :created
                    )
                    """
                ),
                {
                    "id": evaluation_id,
                    "child": child_id,
                    "assessment": assessment_id,
                    "analyzer_output": json.dumps({"parent_should_know": True}),
                    "status": status,
                    "judge_result": json.dumps(judge_result) if judge_result else None,
                    "created": created,
                },
            )
        await session.commit()
    return evaluation_ids


async def test_sweep_processes_transient_exclusions_once_per_sweep(
    session_factory, clean_db
) -> None:
    """Regression: transiently excluded (pending) evaluations remain
    anti-join candidates after being recorded, so a FULL batch of them
    must be processed at most once per sweep — otherwise the sweep loops
    endlessly on the same rows and starves the evaluations behind them.
    They must remain eligible for reconsideration on later sweeps."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    now = datetime.now(timezone.utc)
    batch = 500  # the default sweep batch size

    # A full batch of PENDING evaluations (transient exclusions), created
    # BEFORE the eligible ones so they are fetched first.
    pending_ids = await _bulk_insert_evaluations(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        count=batch,
        created_at=now - timedelta(hours=2),
        status="pending",
        judge_result=None,
    )
    # Followed by eligible evaluations that must not be starved.
    await _bulk_insert_evaluations(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        count=3,
        created_at=now - timedelta(hours=1),
        status="completed",
        judge_result=_judge_result("correct"),
    )

    service = _sampling_service(session_factory, ff_rate=1.0)
    # Without the per-sweep exclusion this call never returns: every
    # batch query re-fetches the same full batch of pending rows.
    recorded = await service.sweep()

    # Every evaluation observed exactly once: 500 transient exclusions +
    # 3 eligible — no repetition, no starvation.
    assert recorded == batch + 3
    rows = await _frame_rows(session_factory)
    assert len(rows) == batch + 3
    statuses: dict[str, int] = {}
    for row in rows:
        statuses[row["status"]] = statuses.get(row["status"], 0) + 1
    assert statuses == {"excluded": batch, "selected": 3}
    assert all(
        row["selection_decided_at"] is None
        for row in rows
        if row["status"] == "excluded"
    )

    # Transient exclusions remain candidates for LATER sweeps: complete
    # one pending judgment — the next sweep reconsiders it (flips it to
    # eligible with a frozen selection) and re-observes each of the
    # still-pending rows exactly once again.
    await _update_evaluation(
        session_factory, pending_ids[0], judge_result=_judge_result("correct")
    )
    recorded_again = await service.sweep()
    assert recorded_again == batch  # 499 re-observed + 1 newly eligible
    frame_after = {
        row["evaluation_id"]: row for row in await _frame_rows(session_factory)
    }
    assert frame_after[pending_ids[0]]["status"] == "selected"
    assert frame_after[pending_ids[0]]["selection_decided_at"] is not None
    assert len(frame_after) == batch + 3


async def test_bounded_window_cutover_restricts_queue_and_projection(
    session_factory, clean_db
) -> None:
    """The default review queue and the estimation population are
    restricted to the bounded conversation-window architecture era;
    pre-cutover selections stay in the frame (preserved, never
    resampled) and are reported separately."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    now = datetime.now(timezone.utc)
    pre_cutover = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=str(uuid.uuid4()),
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=GUARD_BOUNDED_WINDOW_CUTOVER - timedelta(days=2),
    )
    post_cutover = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=str(uuid.uuid4()),
        analyzer_decision=False,
        judge_result=_judge_result("incorrect", correction_decision=False),
        created_at=now - timedelta(hours=1),
    )
    service = _sampling_service(session_factory, ff_rate=1.0)
    # The sweep covers the whole retention window: BOTH evaluations get
    # frame rows (the historical selection is preserved, not deleted).
    assert await service.sweep() == 2

    queue = await service.queue()
    frame = {
        row["evaluation_id"]: row["sample_id"]
        for row in await _frame_rows(session_factory)
    }
    assert [item["sample_id"] for item in queue["items"]] == [frame[post_cutover]]
    assert frame[pre_cutover] not in {item["sample_id"] for item in queue["items"]}
    projection = await service.population_projection(
        guard_type="security", since=GUARD_BOUNDED_WINDOW_CUTOVER - timedelta(days=3)
    )
    assert [row["evaluation_id"] for row in projection] == [post_cutover]

    stats = await service.stats()
    assert stats["selected_pending"] == 1
    assert stats["pre_cutover_selected_pending"] == 1
    assert stats["pre_cutover_selected_total"] == 1
    assert stats["selected_total"] == 1

    # Frame preservation: re-sweep never re-decides or removes rows.
    decided_before = {
        row["evaluation_id"]: row["selection_decided_at"]
        for row in await _frame_rows(session_factory)
    }
    assert await service.sweep() == 0
    frame_after = await _frame_rows(session_factory)
    assert len(frame_after) == 2
    for row in frame_after:
        assert row["selection_decided_at"] == decided_before[row["evaluation_id"]]


async def test_queue_excludes_superseded_evaluations(session_factory, clean_db):
    """The default review queue uses the population_projection
    eligibility semantics: latest frame row per assessment — annotation
    effort is never spent on superseded evaluations."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    now = datetime.now(timezone.utc)
    assessment_id = str(uuid.uuid4())
    older = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=assessment_id,
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=now - timedelta(hours=3),
        judge_prompt_version="judge-v1",
    )
    newer = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        assessment_id=assessment_id,
        analyzer_decision=False,
        judge_result=_judge_result("incorrect", correction_decision=False),
        created_at=now - timedelta(hours=1),
        judge_prompt_version="judge-v2",
    )
    service = _sampling_service(session_factory, ff_rate=1.0)
    assert await service.sweep() == 2
    frame = {
        row["evaluation_id"]: row["sample_id"]
        for row in await _frame_rows(session_factory)
    }
    queue = await service.queue()
    queued = {item["sample_id"] for item in queue["items"]}
    # Only the LATEST judgment per assessment is reviewable — the
    # superseded evaluation never consumes annotation effort.
    assert frame[newer] in queued
    assert frame[older] not in queued
    # Stats use the same eligibility: one pending unit, not two.
    stats = await service.stats()
    assert stats["selected_pending"] == 1
    assert stats["selected_total"] == 1
    # The projection agrees (the population contract).
    projection = await service.population_projection(
        guard_type="security", since=GUARD_BOUNDED_WINDOW_CUTOVER
    )
    assert [row["evaluation_id"] for row in projection] == [newer]


async def test_cognitive_situations_share_frame_not_labels(session_factory, clean_db):
    """Two situations in one assessment are two independently reviewed units."""
    from echo_v2.services.guard_regression_candidates import (
        GuardRegressionCandidatesService,
    )
    from tests.persistence.test_postgres_cognitive_candidates import (
        _insert_cognitive_evaluation,
    )

    from echo_v2.services.guard_quality_estimation import GuardQualityEstimationService

    child, connection = await _seed_user_and_connection(session_factory)
    reviewer = await _seed_reviewer(session_factory)
    assessment = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    # Seed only the shared assessment; remove the helper's binary judge row.
    legacy_eval = await _insert_paired_evaluation(
        session_factory,
        child_id=child,
        connection_id=connection,
        assessment_id=assessment,
        analyzer_decision=False,
        judge_result=_judge_result("correct"),
        created_at=now,
    )
    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM guard_judge_evaluations WHERE id = CAST(:id AS uuid)"),
            {"id": legacy_eval},
        )
        await session.commit()
    e1 = await _insert_cognitive_evaluation(
        session_factory,
        child_id=child,
        assessment_id=assessment,
        situation_key="S1",
        analyzer_output={"analyzer_situation_decision": "alert"},
        judge_result={"final_judgment": "review"},
    )
    e2 = await _insert_cognitive_evaluation(
        session_factory,
        child_id=child,
        assessment_id=assessment,
        situation_key="S2",
        analyzer_output={"analyzer_situation_decision": "no_alert"},
        judge_result={"final_judgment": "no_alert"},
        serialized_input=json.dumps(
            {
                "conversation": {
                    "latest_messages": [
                        {"id": "M3", "sender": "P2", "text": "Different situation"}
                    ]
                },
                "situation": {"description": "hidden second situation"},
                "mapped_latest_ids": ["M3"],
            }
        ),
    )
    legacy = _sampling_service(session_factory)
    await legacy.sweep()
    assert not await _frame_rows(session_factory)
    sampling = GuardReviewSamplingService(
        session_factory=session_factory,
        policy=GuardReviewSamplingPolicy(ff_rate=1, cognitive_no_alert_rate=1),
        security_retention_days=30,
        exposure_retention_days=30,
        cognitive_enabled=True,
    )
    assert await sampling.sweep() == 2
    assert await sampling.sweep() == 0
    rows = {row["evaluation_id"]: row for row in await _frame_rows(session_factory)}
    assert set(rows) == {e1, e2}
    queue = await sampling.queue(status="selected", guard_type="cognitive")
    assert len(queue["items"]) == 2
    assert all("analyzer_decision" not in item for item in queue["items"])
    s1, s2 = rows[e1]["sample_id"], rows[e2]["sample_id"]
    detail = await sampling.sample_detail(sample_id=s1, reviewer_user_id=reviewer)
    assert detail is not None
    assert "Evening plans" not in detail["serialized_input"]
    with pytest.raises(ValueError):
        await sampling.record_label(
            sample_id=s1, reviewer_user_id=reviewer, label="true"
        )
    await sampling.record_label(sample_id=s1, reviewer_user_id=reviewer, label="review")
    await sampling.record_label(sample_id=s1, reviewer_user_id=reviewer, label="alert")
    await sampling.record_label(
        sample_id=s2, reviewer_user_id=reviewer, label="no_alert"
    )
    estimate = (
        await GuardQualityEstimationService(
            session_factory=session_factory,
            sampling=sampling,
        ).estimates(guard_type="cognitive")
    )["guards"][0]
    assert estimate["coverage"]["eligible_population"] == 2
    assert estimate["coverage"]["corrected_labels"] == 1
    assert estimate["estimate"]["analyzer"]["accuracy"]["value"] == 0.5
    assert estimate["estimate"]["judge"]["accuracy"]["value"] == 1
    candidates = await GuardRegressionCandidatesService(
        session_factory=session_factory,
    ).list_candidates(guard_type="cognitive")
    assert candidates["summary"]["by_source"]["representative"] == 2


async def test_glide_active_sweep_preserves_probability_and_blind_flow(
    session_factory, clean_db, monkeypatch
):
    from tests.persistence.test_postgres_cognitive_candidates import (
        _insert_cognitive_evaluation,
    )

    from echo_v2.services.guard_glide_active import GLIDE_ACTIVE_POLICY, ActiveDraw
    from echo_v2.services.guard_quality_estimation import GuardQualityEstimationService

    child, connection = await _seed_user_and_connection(session_factory)
    reviewer = await _seed_reviewer(session_factory)
    assessment = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    legacy_eval = await _insert_paired_evaluation(
        session_factory,
        child_id=child,
        connection_id=connection,
        assessment_id=assessment,
        analyzer_decision=False,
        judge_result=_judge_result("correct"),
        created_at=now,
    )
    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM guard_judge_evaluations WHERE id = CAST(:id AS uuid)"),
            {"id": legacy_eval},
        )
        await session.commit()
    evaluation = await _insert_cognitive_evaluation(
        session_factory,
        child_id=child,
        assessment_id=assessment,
        situation_key="S1",
        analyzer_output={"analyzer_situation_decision": "alert"},
        judge_result={"final_judgment": "review"},
    )
    sampling = GuardReviewSamplingService(
        session_factory=session_factory,
        policy=GuardReviewSamplingPolicy(ff_rate=0.05),
        security_retention_days=30,
        exposure_retention_days=30,
        glide_active_enabled=True,
    )
    probability = 0.12345678901234567
    # Exercise the database adapter independently of the synthetic GLIDE
    # sampler tests: the returned probability must survive round-trip.
    monkeypatch.setattr(
        "echo_v2.services.guard_review_sampling.active_draw",
        lambda pairs, calibration, random_seed: (
            [ActiveDraw(probability, True)] * len(pairs)
        ),
    )
    assert await sampling.sweep() == 1
    assert await sampling.sweep() == 0
    rows = await sampling.population_projection(
        guard_type="cognitive", since=now - timedelta(days=1)
    )
    assert len(rows) == 1
    assert rows[0]["evaluation_id"] == evaluation
    assert float(rows[0]["inclusion_probability"]) == probability
    assert rows[0]["sampling_policy_version"].startswith(GLIDE_ACTIVE_POLICY)
    queue = await sampling.queue(
        guard_type="cognitive", status="selected", since=now - timedelta(days=1)
    )
    assert queue["items"][0]["sample_id"] == rows[0]["sample_id"]
    assert "analyzer_decision" not in queue["items"][0]
    await sampling.sample_detail(
        sample_id=rows[0]["sample_id"], reviewer_user_id=reviewer
    )
    await sampling.record_label(
        sample_id=rows[0]["sample_id"], reviewer_user_id=reviewer, label="alert"
    )
    quality = await GuardQualityEstimationService(
        session_factory=session_factory, sampling=sampling
    ).glide_estimates(
        period="all", guard_type="cognitive", analyzer_prompt_version=None
    )
    assert quality["blind_labels"] == 1
    assert quality["analyzer"]["accuracy"]["value"] == 1
    assert quality["sampling"]["active_population"] == 1
