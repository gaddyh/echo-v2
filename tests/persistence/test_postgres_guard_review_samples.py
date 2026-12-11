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
from sqlalchemy import create_engine, text

from echo_v2.services.guard_judges_service import (
    GuardJudgeRuntimeConfig,
    GuardJudgesService,
)
from echo_v2.services.guard_review_sampling import (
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
                "sampling_policy_version, analyzer_decision, judge_decision "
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
    assert rows[tt]["sampling_policy_version"] == "stratified-v1:ff=1.0"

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
    assert rows[ff]["sampling_policy_version"] == "stratified-v1:ff=0.0"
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
    assert {"reason": "judgment_pending", "count": 1} in security["excluded"]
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
