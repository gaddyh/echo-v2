"""Guard quality estimation — Postgres integration tests.

Covers the estimation service end-to-end: sweep → blind labels →
stratified estimates with exact recovery under complete review, the
coverage funnel, prior-exposure (blinding) exclusion as non-response,
version filters, and the bounded-window architecture restriction of the
default estimation population.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import text

from echo_v2.services.guard_quality_estimation import (
    GUARD_QUALITY_DEFAULT_PERIOD,
    GuardQualityEstimationService,
)
from echo_v2.services.guard_review_sampling import (
    GUARD_BOUNDED_WINDOW_CUTOVER,
    GuardReviewSamplingPolicy,
    GuardReviewSamplingService,
)

pytestmark = pytest.mark.asyncio


async def _seed_user_and_connection(session_factory) -> tuple[str, str]:
    child_id, connection_id = str(uuid.uuid4()), str(uuid.uuid4())
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, :phone)"),
            {"id": child_id, "phone": f"+951{uuid.uuid4().hex[:9]}"},
        )
        await session.execute(
            text(
                """
                INSERT INTO whatsapp_connections (
                    id, user_id, provider, provider_connection_id, credentials,
                    webhook_token_hash, connection_status
                ) VALUES (:id, :user, 'waha', 'quality-estimation-test', 'x', 'y',
                          'connected')
                """
            ),
            {"id": connection_id, "user": child_id},
        )
        await session.commit()
    return child_id, connection_id


async def _seed_reviewer(session_factory) -> str:
    reviewer_id = str(uuid.uuid4())
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, :phone)"),
            {"id": reviewer_id, "phone": f"+952{uuid.uuid4().hex[:9]}"},
        )
        await session.commit()
    return reviewer_id


def _judge_result(
    verdict: str, *, correction_decision: bool | None = None
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "verdict": verdict,
        "score": {"correct": 1.0, "incorrect": 0.0, "uncertain": 0.5}[verdict],
        "failure_categories": [],
        "explanation": "Quality estimation test.",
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
    analyzer_decision: bool,
    judge_result: dict[str, Any],
    created_at: datetime,
    analyzer_prompt_version: str = "baseline-b-v7-binary",
) -> tuple[str, str]:
    """Insert one security assessment + judge evaluation pair."""
    evaluation_id, assessment_id = str(uuid.uuid4()), str(uuid.uuid4())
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
                    'reason', '[]', '[]', 'analyzer',
                    :analyzer_prompt_version, '2026-12-14.1', true, '{}',
                    :created
                )
                """
            ),
            {
                "assessment": assessment_id,
                "child": child_id,
                "connection": connection_id,
                "decision": analyzer_decision,
                "created": created_at,
                "analyzer_prompt_version": analyzer_prompt_version,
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
                    :serialized_input, CAST(:analyzer_output AS jsonb),
                    'analyzer', :analyzer_prompt_version, '2026-12-14.1',
                    'policy', 'hash', 'guard-security-judge-v5', 'judge',
                    'openai', 'completed', CAST(:judge_result AS jsonb),
                    'judge', 'openai', :created, :created
                )
                """
            ),
            {
                "id": evaluation_id,
                "child": child_id,
                "assessment": assessment_id,
                "serialized_input": json.dumps(
                    {
                        "monitored_child": {"name": "Ari"},
                        "chat": {"type": "private"},
                        "window": {"start": created_at.isoformat()},
                        "messages": [
                            {
                                "id": f"m{index}",
                                "sender": "other",
                                "text": f"Quality estimation message {index}",
                            }
                            for index in range(3)
                        ]
                        + [{"id": "unique", "sender": "other", "text": assessment_id}],
                    }
                ),
                "analyzer_output": json.dumps(
                    {"parent_should_know": analyzer_decision}
                ),
                "analyzer_prompt_version": analyzer_prompt_version,
                "status": "completed",
                "judge_result": json.dumps(judge_result),
                "created": created_at,
            },
        )
        await session.commit()
    return evaluation_id, assessment_id


def _sampling_service(session_factory) -> GuardReviewSamplingService:
    return GuardReviewSamplingService(
        session_factory=session_factory,
        policy=GuardReviewSamplingPolicy(ff_rate=1.0),
        security_retention_days=30,
        exposure_retention_days=30,
    )


def _estimation_service(
    session_factory,
) -> GuardQualityEstimationService:
    return GuardQualityEstimationService(
        session_factory=session_factory,
        sampling=_sampling_service(session_factory),
    )


async def _frame_rows(session_factory) -> list[dict[str, Any]]:
    async with session_factory() as session:
        result = await session.execute(
            text(
                "SELECT id::text AS sample_id, evaluation_id::text, status "
                "FROM guard_review_samples ORDER BY evaluation_created_at"
            )
        )
        return [dict(row) for row in result.mappings().all()]


async def _label_all(
    session_factory, service: GuardReviewSamplingService, reviewer_id: str
) -> None:
    for row in await _frame_rows(session_factory):
        await service.record_label(
            sample_id=row["sample_id"], reviewer_user_id=reviewer_id, label="true"
        )


async def _populate_cells(
    session_factory,
    *,
    child_id: str,
    connection_id: str,
    tt: int,
    tf: int,
    ft: int,
    ff: int,
) -> None:
    """Seed the four analyzer–judge strata with distinct assessments.

    Creation times are staggered so the frame order (and therefore the
    label order in tests) is deterministic: TT units first, then TF, FT
    and FF.
    """
    now = datetime.now(timezone.utc)
    index = 0
    for count, analyzer, verdict, correction in (
        (tt, True, "correct", None),
        (tf, True, "incorrect", False),
        (ft, False, "incorrect", True),
        (ff, False, "incorrect", False),
    ):
        for _ in range(count):
            await _insert_paired_evaluation(
                session_factory,
                child_id=child_id,
                connection_id=connection_id,
                analyzer_decision=analyzer,
                judge_result=_judge_result(verdict, correction_decision=correction),
                created_at=now - timedelta(minutes=60, seconds=30 - index),
            )
            index += 1


async def _security_guard(result: dict[str, Any]) -> dict[str, Any]:
    return next(g for g in result["guards"] if g["guard_type"] == "security")


async def test_complete_review_recovers_exact_metrics(session_factory, clean_db):
    """Full review of every selected unit: exact census metrics,
    zero-width intervals, complete state, and the coverage funnel."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    reviewer_id = await _seed_reviewer(session_factory)
    await _populate_cells(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        tt=2,
        tf=1,
        ft=1,
        ff=5,
    )
    sampling = _sampling_service(session_factory)
    assert await sampling.sweep() == 9
    # Label with a known distribution: TT(true,false) TF(true)
    # FT(false) FF(2 true, 3 false).
    rows = await _frame_rows(session_factory)
    frame = await _ordered_frame(session_factory)
    labels = [
        "true",
        "false",
        "true",
        "false",
        "true",
        "true",
        "false",
        "false",
        "false",
    ]
    for row, label in zip(frame, labels):
        await sampling.record_label(
            sample_id=row["sample_id"], reviewer_user_id=reviewer_id, label=label
        )
    assert len(rows) == 9

    result = await _estimation_service(session_factory).estimates(period="all")
    guard = await _security_guard(result)
    coverage = guard["coverage"]
    assert coverage["assessments"] == 9
    assert coverage["judged_assessments"] == 9
    assert coverage["eligible_pairs"] == 9
    assert coverage["selected"] == 9
    assert coverage["reviewed"] == 9
    assert coverage["pending"] == 0
    assert coverage["state"] == "complete"
    assert coverage["pre_cutover_selected"] == 0
    strata = {
        (cell["analyzer_decision"], cell["judge_decision"]): cell
        for cell in coverage["strata"]
    }
    assert strata[("true", "true")]["census"] == 2
    assert strata[("true", "true")]["reviewed"] == 2
    assert strata[("false", "false")]["census"] == 5

    analyzer = guard["estimate"]["analyzer"]
    # Analyzer confusion vs human truth: TP=2 FP=1 FN=2 TN=4.
    assert analyzer["confusion_matrix"]["true_positive"]["value"] == 2.0
    assert analyzer["confusion_matrix"]["false_positive"]["value"] == 1.0
    assert analyzer["confusion_matrix"]["false_negative"]["value"] == 2.0
    assert analyzer["confusion_matrix"]["true_negative"]["value"] == 4.0
    assert analyzer["precision"]["value"] == pytest.approx(2 / 3)
    assert analyzer["recall"]["value"] == pytest.approx(0.5)
    assert analyzer["specificity"]["value"] == pytest.approx(4 / 5)
    assert analyzer["accuracy"]["value"] == pytest.approx(6 / 9)
    assert analyzer["false_positive_rate"]["value"] == pytest.approx(1 / 5)
    assert analyzer["false_negative_rate"]["value"] == pytest.approx(0.5)
    assert analyzer["f1"]["value"] == pytest.approx(2 * 2 / (2 * 2 + 1 + 2))
    # Complete review of census cells: intervals collapse (exact).
    assert analyzer["precision"]["ci_low"] == pytest.approx(2 / 3)
    assert analyzer["precision"]["ci_high"] == pytest.approx(2 / 3)
    # Judge confusion: TP=1 FP=2 FN=3 TN=3.
    judge = guard["estimate"]["judge"]
    assert judge["confusion_matrix"]["true_positive"]["value"] == 1.0
    assert judge["precision"]["value"] == pytest.approx(1 / 3)
    assert judge["recall"]["value"] == pytest.approx(0.25)
    # Direct observed layer over the same blind labels.
    assert analyzer["direct_observed"]["agreement"] == 6
    assert analyzer["direct_observed"]["disagreement"] == 3


async def _ordered_frame(session_factory) -> list[dict[str, Any]]:
    async with session_factory() as session:
        result = await session.execute(
            text(
                "SELECT id::text AS sample_id, status "
                "FROM guard_review_samples ORDER BY evaluation_created_at, id"
            )
        )
        return [dict(row) for row in result.mappings().all()]


async def test_zero_labels_state_unavailable(session_factory, clean_db):
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    await _populate_cells(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        tt=1,
        tf=0,
        ft=0,
        ff=3,
    )
    sampling = _sampling_service(session_factory)
    assert await sampling.sweep() == 4
    result = await _estimation_service(session_factory).estimates(period="all")
    guard = await _security_guard(result)
    assert guard["coverage"]["state"] == "unavailable"
    assert guard["coverage"]["selected"] == 4
    assert guard["coverage"]["reviewed"] == 0
    assert guard["estimate"]["state"] == "unavailable"
    analyzer = guard["estimate"]["analyzer"]
    assert analyzer["precision"]["value"] is None
    assert analyzer["confusion_matrix"]["true_positive"]["value"] is None


async def test_prior_exposure_excluded_as_non_response(
    session_factory,
    clean_db,
):
    """A label recorded after the reviewer saw model outputs for the same
    conversation (investigation-surface events on the same assessment,
    before the label) is excluded from the blind estimation population —
    reported in coverage, never changing the sampling population."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    reviewer_id = await _seed_reviewer(session_factory)
    now = datetime.now(timezone.utc)
    evaluation_id, _assessment_id = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=now - timedelta(hours=2),
    )
    sampling = _sampling_service(session_factory)
    assert await sampling.sweep() == 1
    sample_id = (await _frame_rows(session_factory))[0]["sample_id"]
    # Investigation-surface exposure BEFORE the label: an evaluation-keyed
    # snapshot_viewed event on the same assessment.
    async with session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO guard_judge_review_events (
                    evaluation_id, reviewer_user_id, event_type, created_at
                ) VALUES (
                    CAST(:evaluation_id AS uuid), CAST(:reviewer_id AS uuid),
                    'snapshot_viewed', :created_at
                )
                """
            ),
            {
                "evaluation_id": evaluation_id,
                "reviewer_id": reviewer_id,
                "created_at": now - timedelta(hours=1),
            },
        )
        await session.commit()
    revealed = await sampling.record_label(
        sample_id=sample_id, reviewer_user_id=reviewer_id, label="true"
    )
    assert revealed is not None and revealed["status"] == "reviewed"

    result = await _estimation_service(session_factory).estimates(period="all")
    guard = await _security_guard(result)
    coverage = guard["coverage"]
    assert coverage["reviewed"] == 1
    assert coverage["prior_exposure_excluded"] == 1
    # The exposed label is non-response: nothing enters the estimator.
    assert guard["estimate"]["blind_labels"] == 0
    assert guard["estimate"]["state"] == "unavailable"
    assert guard["estimate"]["analyzer"]["precision"]["value"] is None
    # A representative-surface view (sample-keyed) is NOT exposure: a
    # later blind label on a second unit stays in the population.
    second_id, _ = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        analyzer_decision=False,
        judge_result=_judge_result("incorrect", correction_decision=False),
        created_at=now - timedelta(minutes=30),
    )
    assert await sampling.sweep() == 1
    second_sample = next(
        row["sample_id"]
        for row in await _frame_rows(session_factory)
        if row["evaluation_id"] == second_id
    )
    await sampling.sample_detail(sample_id=second_sample, reviewer_user_id=reviewer_id)
    await sampling.record_label(
        sample_id=second_sample, reviewer_user_id=reviewer_id, label="false"
    )
    result = await _estimation_service(session_factory).estimates(period="all")
    guard = await _security_guard(result)
    assert guard["coverage"]["prior_exposure_excluded"] == 1
    assert guard["estimate"]["blind_labels"] == 1
    analyzer = guard["estimate"]["analyzer"]
    assert analyzer["confusion_matrix"]["true_negative"]["value"] == 1.0
    # The exposed unit's cell (analyzer=true) has no blind labels — every
    # metric that touches it stays unavailable (no fabrication).
    assert analyzer["specificity"]["value"] is None
    assert analyzer["precision"]["value"] is None


async def test_bounded_window_cutover_restricts_estimation_population(
    session_factory,
    clean_db,
):
    """Pre-cutover selections stay in the frame but never enter the default
    estimation population or its coverage; the restriction is reported."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    reviewer_id = await _seed_reviewer(session_factory)
    now = datetime.now(timezone.utc)
    pre_id, _ = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=GUARD_BOUNDED_WINDOW_CUTOVER - timedelta(days=2),
    )
    post_id, _ = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        analyzer_decision=False,
        judge_result=_judge_result("incorrect", correction_decision=False),
        created_at=now - timedelta(minutes=30),
    )
    sampling = _sampling_service(session_factory)
    assert await sampling.sweep() == 2
    frame = {
        row["evaluation_id"]: row["sample_id"]
        for row in await _frame_rows(session_factory)
    }
    # Both labels recorded (preserved); only the post-cutover unit enters
    # the estimation population.
    await sampling.record_label(
        sample_id=frame[pre_id], reviewer_user_id=reviewer_id, label="true"
    )
    await sampling.record_label(
        sample_id=frame[post_id], reviewer_user_id=reviewer_id, label="false"
    )
    result = await _estimation_service(session_factory).estimates(period="all")
    guard = await _security_guard(result)
    coverage = guard["coverage"]
    assert coverage["eligible_pairs"] == 1
    assert coverage["selected"] == 1
    assert coverage["reviewed"] == 1
    assert coverage["pre_cutover_selected"] == 1
    assert result["population_since"] == GUARD_BOUNDED_WINDOW_CUTOVER.isoformat()
    analyzer = guard["estimate"]["analyzer"]
    # The single post-cutover unit: analyzer false, human false → TN=1.
    assert analyzer["confusion_matrix"]["true_negative"]["value"] == 1.0
    assert analyzer["precision"]["value"] is None
    assert analyzer["specificity"]["value"] == 1.0


async def test_default_period_includes_label_for_three_day_old_evaluation(
    session_factory,
    clean_db,
):
    """Regression (2026-12-15 production report): persisted representative
    annotations were invisible in the default quality view because their
    evaluations were created three days earlier and the default estimation
    period behaved like a rolling 24h window. The default period is the
    representative review queue's population — the whole post-cutover era —
    so a label submitted today for an evaluation created three days ago must
    appear immediately (computed on read, no cache) in the default PPI view."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    reviewer_id = await _seed_reviewer(session_factory)
    now = datetime.now(timezone.utc)
    # Three days ago, clamped to just after the bounded-window cutover so
    # the evaluation is post-cutover (inside the default population) for
    # every possible run date — always far older than a 24h window.
    evaluation_created = max(
        now - timedelta(days=3), GUARD_BOUNDED_WINDOW_CUTOVER + timedelta(hours=1)
    )
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=evaluation_created,
    )
    sampling = _sampling_service(session_factory)
    assert await sampling.sweep() == 1
    sample_id = (await _frame_rows(session_factory))[0]["sample_id"]
    revealed = await sampling.record_label(
        sample_id=sample_id, reviewer_user_id=reviewer_id, label="true"
    )
    assert revealed is not None and revealed["status"] == "reviewed"

    # Default period (no explicit period): the estimation population must
    # match the representative review queue — the post-cutover era.
    result = await _estimation_service(session_factory).estimates()
    assert result["period"] == GUARD_QUALITY_DEFAULT_PERIOD
    assert result["population_since"] == GUARD_BOUNDED_WINDOW_CUTOVER.isoformat()
    guard = await _security_guard(result)
    coverage = guard["coverage"]
    assert coverage["eligible_pairs"] == 1
    assert coverage["selected"] == 1
    assert coverage["reviewed"] == 1
    assert coverage["pending"] == 0
    analyzer = guard["estimate"]["analyzer"]
    # The label submitted today feeds the estimator immediately: the only
    # unit is analyzer=true / judge=true / human=true → TP=1.
    assert analyzer["confusion_matrix"]["true_positive"]["value"] == 1.0
    assert analyzer["precision"]["value"] == pytest.approx(1.0)


async def test_version_filter_narrows_population(session_factory, clean_db):
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    now = datetime.now(timezone.utc)
    for prompt_version in ("baseline-b-v7-binary", "baseline-b-v6-legacy"):
        await _insert_paired_evaluation(
            session_factory,
            child_id=child_id,
            connection_id=connection_id,
            analyzer_decision=True,
            judge_result=_judge_result("correct"),
            created_at=now - timedelta(minutes=20),
            analyzer_prompt_version=prompt_version,
        )
    sampling = _sampling_service(session_factory)
    assert await sampling.sweep() == 2
    service = _estimation_service(session_factory)
    result = await service.estimates(period="all")
    guard = await _security_guard(result)
    assert guard["coverage"]["eligible_pairs"] == 2
    assert len(guard["coverage"]["version_mix"]) == 2
    filtered = await service.estimates(
        period="all", analyzer_prompt_version="baseline-b-v6-legacy"
    )
    filtered_guard = await _security_guard(filtered)
    assert filtered_guard["coverage"]["eligible_pairs"] == 1
    assert (
        filtered_guard["coverage"]["version_mix"][0]["analyzer_prompt_version"]
        == "baseline-b-v6-legacy"
    )


async def test_invalid_guard_type_rejected(session_factory, clean_db):
    service = _estimation_service(session_factory)
    with pytest.raises(ValueError, match="invalid guard type"):
        await service.estimates(guard_type="bogus")


async def test_auxiliary_labels_never_touch_the_binary_estimator(
    session_factory, clean_db
):
    """PPI stays strictly binary: a representative label WITH auxiliary
    labels counts exactly like a binary label, and the estimation payload
    never carries the auxiliary values."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    reviewer_id = await _seed_reviewer(session_factory)
    now = datetime.now(timezone.utc)
    _evaluation_id, _ = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=now - timedelta(hours=2),
    )
    sampling = _sampling_service(session_factory)
    assert await sampling.sweep() == 1
    sample_id = (await _frame_rows(session_factory))[0]["sample_id"]
    revealed = await sampling.record_label(
        sample_id=sample_id,
        reviewer_user_id=reviewer_id,
        label="true",
        category="bullying",
        child_role="target",
    )
    assert revealed is not None
    assert revealed["auxiliary_labels"] == {
        "category": "bullying",
        "child_role": "target",
    }

    result = await _estimation_service(session_factory).estimates(period="all")
    guard = await _security_guard(result)
    assert guard["estimate"]["blind_labels"] == 1
    assert guard["estimate"]["blind_binary_labels"] == 1
    analyzer = guard["estimate"]["analyzer"]
    assert analyzer["confusion_matrix"]["true_positive"]["value"] == 1.0
    # The estimation payload is metadata only — no auxiliary labels, no
    # conversation content.
    assert "category" not in guard["estimate"]
    assert "child_role" not in guard["estimate"]


async def test_post_reveal_correction_preserves_initial_blind_label(
    session_factory,
    clean_db,
):
    """A correction submitted after the reveal is non-blind: the estimator
    preserves the INITIAL blind annotation (never silently replacing it),
    reports the correction in coverage, and regression candidates may use
    the corrected label."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    reviewer_id = await _seed_reviewer(session_factory)
    now = datetime.now(timezone.utc)
    _evaluation_id, _ = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=now - timedelta(hours=2),
    )
    sampling = _sampling_service(session_factory)
    assert await sampling.sweep() == 1
    sample_id = (await _frame_rows(session_factory))[0]["sample_id"]
    # Initial blind label: true.
    first = await sampling.record_label(
        sample_id=sample_id, reviewer_user_id=reviewer_id, label="true"
    )
    assert first is not None and first["status"] == "reviewed"
    # The reveal happened (decisions + explanations are now visible to the
    # reviewer); the correction is submitted AFTER it.
    corrected = await sampling.record_label(
        sample_id=sample_id, reviewer_user_id=reviewer_id, label="false"
    )
    assert corrected is not None and corrected["human_label"] == "false"

    result = await _estimation_service(session_factory).estimates(period="all")
    guard = await _security_guard(result)
    coverage = guard["coverage"]
    assert coverage["corrected_labels"] == 1
    # The estimator keeps the INITIAL blind annotation: analyzer=true,
    # human=true → true_positive=1 (a silent replacement would have made
    # it a false_positive).
    analyzer = guard["estimate"]["analyzer"]
    assert analyzer["confusion_matrix"]["true_positive"]["value"] == 1.0
    assert analyzer["confusion_matrix"]["false_positive"]["value"] == 0.0
    # Regression candidates use the corrected latest label.
    from echo_v2.services.guard_regression_candidates import (
        GuardRegressionCandidatesService,
    )

    candidates = GuardRegressionCandidatesService(session_factory=session_factory)
    listing = await candidates.list_candidates()
    assert listing["items"][0]["human_ground_truth"]["decision"] is False


async def test_exposure_measured_against_initial_label(
    session_factory,
    clean_db,
):
    """Prior exposure is evaluated against the INITIAL (blind) label event:
    an investigation-surface view AFTER the initial label does not
    invalidate it; a view BEFORE it still excludes the unit."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    reviewer_id = await _seed_reviewer(session_factory)
    now = datetime.now(timezone.utc)
    evaluation_id, _ = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        analyzer_decision=False,
        judge_result=_judge_result("incorrect", correction_decision=False),
        created_at=now - timedelta(hours=2),
    )
    sampling = _sampling_service(session_factory)
    assert await sampling.sweep() == 1
    sample_id = (await _frame_rows(session_factory))[0]["sample_id"]
    # Blind initial label first.
    await sampling.record_label(
        sample_id=sample_id, reviewer_user_id=reviewer_id, label="false"
    )
    # An investigation-surface view AFTER the initial label (the reviewer
    # compared notes with the investigation panel): must NOT exclude the
    # blind annotation.
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_judge_review_events ("
                "evaluation_id, reviewer_user_id, event_type, created_at) "
                "VALUES (CAST(:evaluation_id AS uuid), "
                "CAST(:reviewer_id AS uuid), 'snapshot_viewed', :created_at)"
            ),
            {
                "evaluation_id": evaluation_id,
                "reviewer_id": reviewer_id,
                "created_at": now + timedelta(minutes=30),
            },
        )
        await session.commit()
    result = await _estimation_service(session_factory).estimates(period="all")
    guard = await _security_guard(result)
    assert guard["coverage"]["prior_exposure_excluded"] == 0
    assert guard["estimate"]["blind_labels"] == 1

    # A view BEFORE the initial label excludes it (non-response).
    second_id, _ = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        analyzer_decision=False,
        judge_result=_judge_result("incorrect", correction_decision=False),
        created_at=now - timedelta(minutes=30),
    )
    assert await sampling.sweep() == 1
    second_sample = next(
        row["sample_id"]
        for row in await _frame_rows(session_factory)
        if row["evaluation_id"] == second_id
    )
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO guard_judge_review_events ("
                "evaluation_id, reviewer_user_id, event_type, created_at) "
                "VALUES (CAST(:evaluation_id AS uuid), "
                "CAST(:reviewer_id AS uuid), 'snapshot_viewed', :created_at)"
            ),
            {
                "evaluation_id": second_id,
                "reviewer_id": reviewer_id,
                "created_at": now - timedelta(minutes=20),
            },
        )
        await session.commit()
    await sampling.record_label(
        sample_id=second_sample, reviewer_user_id=reviewer_id, label="false"
    )
    result = await _estimation_service(session_factory).estimates(period="all")
    guard = await _security_guard(result)
    assert guard["coverage"]["prior_exposure_excluded"] == 1
    assert guard["estimate"]["blind_labels"] == 1


async def test_frame_reconciliation_reports_missing_units(
    session_factory,
    clean_db,
):
    """Eligible judge evaluations missing from the sampling frame are
    reconciled and reported — an incomplete frame is never presented as a
    complete population, and frame_missing keeps the state preliminary."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    now = datetime.now(timezone.utc)
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        analyzer_decision=True,
        judge_result=_judge_result("correct"),
        created_at=now - timedelta(hours=2),
    )
    sampling = _sampling_service(session_factory)
    assert await sampling.sweep() == 1
    # A second eligible evaluation the sweep has NOT yet recorded
    # (inserted after the sweep ran — sweep lag).
    await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        analyzer_decision=False,
        judge_result=_judge_result("incorrect", correction_decision=False),
        created_at=now - timedelta(hours=1),
    )
    service = _estimation_service(session_factory)
    result = await service.estimates(period="all")
    guard = await _security_guard(result)
    coverage = guard["coverage"]
    assert coverage["eligible_population"] == 2
    assert coverage["frame_missing"] == 1
    assert coverage["eligible_pairs"] == 1
    # An incomplete frame is never a complete population: no blind labels
    # yet → unavailable; with labels it would stay preliminary.
    assert coverage["state"] == "unavailable"
    assert guard["estimate"]["state"] == "unavailable"
    # After the sweep catches up, the frame is complete again.
    assert await sampling.sweep() == 1
    result = await service.estimates(period="all")
    guard = await _security_guard(result)
    assert guard["coverage"]["frame_missing"] == 0
    assert guard["coverage"]["eligible_population"] == 2


async def test_mixed_sampling_policies_mark_estimate_unsupported(
    session_factory,
    clean_db,
):
    """Mixed inclusion probabilities within one stratum violate the
    constant-within-stratum assumption — the estimates are explicitly
    unsupported, never silently presented."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    reviewer_id = await _seed_reviewer(session_factory)
    now = datetime.now(timezone.utc)
    for index in range(2):
        await _insert_paired_evaluation(
            session_factory,
            child_id=child_id,
            connection_id=connection_id,
            analyzer_decision=False,
            judge_result=_judge_result("incorrect", correction_decision=False),
            created_at=now - timedelta(hours=2, minutes=index),
        )
    sampling = _sampling_service(session_factory)
    assert await sampling.sweep() == 2
    # Rewrite one frame row to a different sampling policy (simulating a
    # historical policy change inside the same stratum).
    rows = await _frame_rows(session_factory)
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE guard_review_samples "
                "SET sampling_policy_version = 'stratified-v1:ff=0.10:seed=old' "
                "WHERE id = CAST(:sample_id AS uuid)"
            ),
            {"sample_id": rows[0]["sample_id"]},
        )
        await session.commit()
    for row in rows:
        await sampling.record_label(
            sample_id=row["sample_id"], reviewer_user_id=reviewer_id, label="false"
        )
    result = await _estimation_service(session_factory).estimates(period="all")
    guard = await _security_guard(result)
    assert guard["coverage"]["state"] == "unsupported"
    assert guard["estimate"]["state"] == "unsupported"
    assert guard["estimate"]["mixed_policy_strata"] == ["false/false"]
    assert "constant-within-stratum" in guard["estimate"]["assumption"]
    analyzer = guard["estimate"]["analyzer"]
    assert analyzer["precision"]["value"] is None
    assert analyzer["confusion_matrix"]["true_negative"]["value"] is None
    # The frame policy mix is reported for diagnosis.
    assert len(guard["coverage"]["sampling_policy_versions"]) == 2


async def test_drained_queue_with_nonresponse_is_not_statistically_complete(
    session_factory,
    clean_db,
):
    """A drained review queue is not statistical completeness: expired and
    prior-exposure-excluded units remain non-response, keeping the state
    preliminary; only zero non-response completes."""
    child_id, connection_id = await _seed_user_and_connection(session_factory)
    reviewer_id = await _seed_reviewer(session_factory)
    now = datetime.now(timezone.utc)
    keep_id, _ = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        analyzer_decision=False,
        judge_result=_judge_result("incorrect", correction_decision=False),
        created_at=now - timedelta(hours=3),
    )
    expire_id, _ = await _insert_paired_evaluation(
        session_factory,
        child_id=child_id,
        connection_id=connection_id,
        analyzer_decision=False,
        judge_result=_judge_result("incorrect", correction_decision=False),
        created_at=now - timedelta(hours=2),
    )
    sampling = _sampling_service(session_factory)
    assert await sampling.sweep() == 2
    rows = {
        row["evaluation_id"]: row["sample_id"]
        for row in await _frame_rows(session_factory)
    }
    # Review one unit; delete the other unit's evaluation so the retention
    # sweep expires it (permanent non-response).
    await sampling.record_label(
        sample_id=rows[keep_id], reviewer_user_id=reviewer_id, label="false"
    )
    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM guard_judge_evaluations WHERE id = CAST(:id AS uuid)"),
            {"id": expire_id},
        )
        await session.commit()
    result = await _estimation_service(session_factory).estimates(period="all")
    guard = await _security_guard(result)
    coverage = guard["coverage"]
    # No pending samples remain — the queue is drained...
    assert coverage["pending"] == 0
    assert coverage["expired"] == 1
    # ...but expired units are permanent non-response: NOT complete.
    assert coverage["state"] == "preliminary"
    assert "non-response" in guard["estimate"]["assumption"]
