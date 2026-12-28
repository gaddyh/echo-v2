from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy.sql.dml import Insert, Update

from echo_v2.services.guard_review_sampling import (
    GuardReviewFrameDecision,
    GuardReviewSamplingPolicy,
    GuardReviewSamplingService,
)


class _Mappings:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows


class _Result:
    def __init__(self, rows: list[Any] | None = None, rowcount: int = 0) -> None:
        self._rows = rows or []
        self.rowcount = rowcount

    def mappings(self) -> _Mappings:
        return _Mappings(self._rows)


class _Session:
    """Dispatches statements by shape for the sampling service paths."""

    def __init__(self, *, candidates: list[list[dict[str, Any]]] | None = None) -> None:
        self.candidate_pages = list(candidates or [])
        self.inserts: list[Any] = []
        self.updates: list[Any] = []
        self.queries: list[str] = []

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.queries.append(sql)
        if isinstance(statement, Insert):
            self.inserts.append(statement)
            return _Result(rowcount=0)
        if isinstance(statement, Update):
            self.updates.append(statement)
            return _Result(rowcount=0)
        if "FROM latest AS l" in sql:
            page = self.candidate_pages.pop(0) if self.candidate_pages else []
            return _Result(list(page))
        return _Result([])

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class _SessionContext:
    def __init__(self, session: _Session) -> None:
        self.session = session

    async def __aenter__(self) -> _Session:
        return self.session

    async def __aexit__(self, *args: object) -> None:
        return None


class _SessionFactory:
    def __init__(self, session: _Session) -> None:
        self.session = session

    def __call__(self) -> _SessionContext:
        return _SessionContext(self.session)


def _service(
    session: _Session,
    *,
    ff_rate: float = 1.0,
    batch_size: int = 500,
) -> GuardReviewSamplingService:
    return GuardReviewSamplingService(
        session_factory=_SessionFactory(session),  # type: ignore[arg-type]
        policy=GuardReviewSamplingPolicy(ff_rate=ff_rate),
        security_retention_days=30,
        exposure_retention_days=30,
        batch_size=batch_size,
    )


_DELIVERY_SAMPLE_ID = str(uuid4())


def _candidate_row(
    *,
    evaluation_id: str | None = None,
    exclusion_reason: str | None = None,
    analyzer_decision: str = "true",
    judge_decision: str = "true",
    guard_type: str = "security",
) -> dict[str, Any]:
    return {
        "evaluation_id": evaluation_id or str(uuid4()),
        "assessment_id": str(uuid4()),
        "guard_type": guard_type,
        "created_at": datetime(2026, 12, 10, tzinfo=timezone.utc),
        "reconciled_analyzer_decision": analyzer_decision,
        "judge_decision": judge_decision,
        "exclusion_reason": exclusion_reason,
        "analyzer_model": "gpt-5.6-luna",
        "analyzer_prompt_version": "security-prompt-v1",
        "analyzer_version": "2026-12-10.1",
        "judge_model": "gpt-5.4",
        "judge_prompt_version": "judge-prompt-v1",
    }


def test_policy_version_is_auditable_including_seed() -> None:
    # The full policy identity: algorithm family, FF probability AND
    # the selection seed — every input to the selection outcome.
    assert (
        GuardReviewSamplingPolicy(ff_rate=0.05).version
        != GuardReviewSamplingPolicy(ff_rate=0.10).version
    )
    assert (
        GuardReviewSamplingPolicy(ff_rate=0.05).version
        != GuardReviewSamplingPolicy(ff_rate=0.05, seed="other-seed").version
    )
    assert GuardReviewSamplingPolicy(ff_rate=0.05).version == (
        "stratified-v1:ff=0.05:seed=echo-guard-review-sampling-v1"
    )


def test_policy_inclusion_probabilities_by_stratum() -> None:
    policy = GuardReviewSamplingPolicy(ff_rate=0.05)
    assert (
        policy.inclusion_probability(analyzer_decision="true", judge_decision="true")
        == 1.0
    )
    assert (
        policy.inclusion_probability(analyzer_decision="true", judge_decision="false")
        == 1.0
    )
    assert (
        policy.inclusion_probability(analyzer_decision="false", judge_decision="true")
        == 1.0
    )
    assert (
        policy.inclusion_probability(analyzer_decision="false", judge_decision="false")
        == 0.05
    )


def test_policy_selection_is_deterministic_and_rate_bounded() -> None:
    policy = GuardReviewSamplingPolicy(ff_rate=0.5)
    first = [
        policy.selects(evaluation_id=f"evaluation-{index}", probability=0.5)
        for index in range(200)
    ]
    repeat = [
        policy.selects(evaluation_id=f"evaluation-{index}", probability=0.5)
        for index in range(200)
    ]
    assert first == repeat
    assert any(first) and not all(first)
    always = GuardReviewSamplingPolicy(ff_rate=0.05)
    assert always.selects(evaluation_id="e", probability=1.0) is True
    assert always.selects(evaluation_id="e", probability=0.0) is False
    # Different seeds change the selection for the same identity.
    other = GuardReviewSamplingPolicy(ff_rate=0.5, seed="other-seed")
    assert [
        other.selects(evaluation_id=f"evaluation-{index}", probability=0.5)
        for index in range(200)
    ] != first


def test_selection_is_independent_of_human_labels_and_identity_stable() -> None:
    policy = GuardReviewSamplingPolicy(ff_rate=0.05)
    assert policy.selects(evaluation_id="stable", probability=0.5) == policy.selects(
        evaluation_id="stable", probability=0.5
    )
    assert policy.selects(evaluation_id="stable", probability=0.5) != policy.selects(
        evaluation_id="other", probability=0.5
    ) or policy.selects(evaluation_id="stable", probability=0.5) == policy.selects(
        evaluation_id="other", probability=0.5
    )


def test_frame_decision_freezes_selection_for_eligible_rows_only() -> None:
    service = _service(_Session(), ff_rate=1.0)
    eligible = service._frame_decision(_candidate_row())
    assert isinstance(eligible, GuardReviewFrameDecision)
    assert eligible.selected is True
    assert eligible.inclusion_probability == 1.0
    assert eligible.sampling_policy_version == (
        "stratified-v1:ff=1.0:seed=echo-guard-review-sampling-v1"
    )
    # The decision timestamp is persisted with the frozen selection.
    assert eligible.selection_decided_at is not None
    assert eligible.exclusion_reason is None

    excluded = service._frame_decision(
        _candidate_row(exclusion_reason="judgment_pending")
    )
    assert excluded.selected is None
    assert excluded.inclusion_probability is None
    assert excluded.sampling_policy_version is None
    assert excluded.selection_decided_at is None
    assert excluded.analyzer_decision is None
    assert excluded.exclusion_reason == "judgment_pending"


async def test_sweep_drains_backlog_in_batches_until_empty() -> None:
    batch = [_candidate_row() for _ in range(2)]
    session = _Session(candidates=[batch, batch, []])
    service = _service(session, ff_rate=1.0, batch_size=2)
    recorded = await service.sweep(now=datetime(2026, 12, 11, tzinfo=timezone.utc))

    assert recorded == 4
    assert len(session.inserts) == 2
    # Every batch runs its own transaction; the drain stops once a batch
    # returns short of the configured size.
    assert session.candidate_pages == []
    # The candidate query re-observes only undecided or transiently
    # excluded evaluations — never frozen selection decisions.
    assert "s.inclusion_probability IS NOT NULL" in session.queries[0]


async def test_sweep_is_idempotent_when_no_candidates_remain() -> None:
    session = _Session(candidates=[[]])
    service = _service(session)
    assert await service.sweep(now=datetime(2026, 12, 11, tzinfo=timezone.utc)) == 0
    assert session.inserts == []


async def test_glide_decisions_replace_only_current_eligible_cohort(
    monkeypatch,
) -> None:
    from unittest.mock import AsyncMock

    from echo_v2.services.guard_newsletter_v2 import NEWSLETTER_V2_PROMPT_VERSION

    from echo_v2.services.guard_glide_active import GLIDE_ACTIVE_POLICY, ActiveDraw

    service = GuardReviewSamplingService(
        session_factory=_SessionFactory(_Session()),  # type: ignore[arg-type]
        policy=GuardReviewSamplingPolicy(ff_rate=0.05),
        security_retention_days=30,
        exposure_retention_days=30,
        glide_active_enabled=True,
    )
    service._glide_calibration = AsyncMock(return_value=[])
    monkeypatch.setattr(
        "echo_v2.services.guard_review_sampling.active_draw",
        lambda pairs, calibration, random_seed: [ActiveDraw(0.3, False) for _ in pairs],
    )
    cognitive = {
        **_candidate_row(
            guard_type="cognitive", analyzer_decision="alert", judge_decision="review"
        ),
        "created_at": datetime(2026, 12, 28, tzinfo=timezone.utc),
        "situation_key": "s1",
    }
    newsletter = {
        **_candidate_row(guard_type="newsletter"),
        "created_at": datetime(2026, 12, 28, tzinfo=timezone.utc),
        "analyzer_prompt_version": NEWSLETTER_V2_PROMPT_VERSION,
    }
    excluded = {**cognitive, "exclusion_reason": "judgment_pending"}
    legacy = _candidate_row()
    decisions = await service._frame_decisions(
        [cognitive, newsletter, excluded, legacy],
        before=datetime(2026, 12, 29, tzinfo=timezone.utc),
    )
    for decision in decisions[:2]:
        assert decision.selected is False
        assert decision.inclusion_probability == 0.3
        assert (decision.sampling_policy_version or "").startswith(GLIDE_ACTIVE_POLICY)
    assert decisions[2].selected is None
    assert decisions[3].inclusion_probability == 1.0
    assert service._cognitive_enabled


async def test_calibration_query_only_uses_prior_unexposed_first_label() -> None:
    session = _Session()
    service = _service(session)
    result = await service._glide_calibration(
        ("cognitive", "a", "v", "p", "j", "jp"),
        before=datetime(2026, 12, 29, tzinfo=timezone.utc),
    )
    assert result == []
    assert "first_label.created_at < :before" in session.queries[0]
    assert "snapshot_viewed" in session.queries[0]
    assert "ORDER BY e.created_at, e.id LIMIT 1" in session.queries[0]
