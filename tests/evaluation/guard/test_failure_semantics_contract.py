"""Regression tests for evaluation failure semantics.

A provider exception, timeout, missing output payload or missing
required decision field must never be treated as a valid uncertain
prediction. Only an explicit ``null`` in the output payload counts as
uncertainty. Runs without evaluator scores must never silently pass.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from langsmith import schemas

from echo_v2.evals.evaluators import (
    DecisionObservation,
    exposure_evaluator,
    incident_matcher_evaluator,
    judge_evaluator,
    security_evaluator,
    summarize_metrics,
)
from tests.evaluation.guard.eval_support import (
    EvalOptions,
    assert_full_contract,
)


def _run(outputs: object, error: object = None) -> SimpleNamespace:
    return SimpleNamespace(outputs=outputs, error=error)


def _example(outputs: dict) -> schemas.Example:
    return schemas.Example(
        id=uuid4(),
        inputs={"conversation": {"messages": [{"id": "m1"}]}},
        outputs=outputs,
        metadata={"example_key": "k"},
    )


def _scores(evaluator: object, run: object, example: schemas.Example) -> dict:
    results = evaluator(run, example)["results"]  # type: ignore[call-arg]
    return {result.key: result.score for result in results}


def test_expected_null_with_provider_failure_is_not_valid_uncertainty() -> None:
    example = _example(
        {"expected_significant_exposure": [None], "required_evidence_message_ids": []}
    )
    scores = _scores(
        exposure_evaluator,
        _run({"error": "openai timeout after 60s"}),
        example,
    )
    assert scores["decision_correct"] is False
    assert scores["full_contract"] is False


def test_expected_null_with_run_error_recorded_by_evaluate() -> None:
    example = _example(
        {"expected_significant_exposure": [None], "required_evidence_message_ids": []}
    )
    scores = _scores(
        exposure_evaluator,
        _run(None, error="target raised AttributeError"),
        example,
    )
    assert scores["decision_correct"] is False
    assert scores["full_contract"] is False


def test_expected_null_with_missing_output_payload() -> None:
    example = _example(
        {"expected_significant_exposure": [None], "required_evidence_message_ids": []}
    )
    scores = _scores(exposure_evaluator, _run(None), example)
    assert scores["decision_correct"] is False
    assert scores["full_contract"] is False


def test_expected_null_with_non_dict_output_payload() -> None:
    example = _example(
        {"expected_significant_exposure": [None], "required_evidence_message_ids": []}
    )
    scores = _scores(exposure_evaluator, _run("malformed"), example)
    assert scores["decision_correct"] is False
    assert scores["full_contract"] is False


def test_actual_valid_null_passes_only_when_explicit() -> None:
    example = _example(
        {"expected_significant_exposure": [None], "required_evidence_message_ids": []}
    )
    scores = _scores(
        exposure_evaluator,
        _run({"significant_exposure": None, "evidence_message_ids": []}),
        example,
    )
    assert scores["decision_correct"] is True
    assert scores["full_contract"] is True


def test_missing_required_decision_field_fails_closed() -> None:
    security = _example({"expected_parent_should_know": [False]})
    scores = _scores(security_evaluator, _run({"child_role": "target"}), security)
    assert scores["decision_correct"] is False
    assert scores["full_contract"] is False

    judge = _example({"expected_verdict": "correct"})
    scores = _scores(judge_evaluator, _run({"failure_categories": []}), judge)
    assert scores["verdict_correct"] is False

    matcher = _example({"expected_decision": "new_incident"})
    scores = _scores(incident_matcher_evaluator, _run({"incident_id": None}), matcher)
    assert scores["decision_correct"] is False


def test_positive_assessment_without_evidence_fails() -> None:
    example = _example(
        {"expected_parent_should_know": [True], "required_evidence_message_ids": []}
    )
    scores = _scores(
        security_evaluator,
        _run(
            {
                "parent_should_know": True,
                "child_role": "target",
                "evidence_message_ids": [],
            }
        ),
        example,
    )
    assert scores["decision_correct"] is True
    assert scores["full_contract"] is False

    metrics = summarize_metrics(
        [
            DecisionObservation(
                expected=(True,),
                predicted=True,
                positive_without_evidence=True,
            )
        ]
    )
    assert metrics.evidence_failures == 1
    assert metrics.full_contract_pass_rate == 0.0


def test_positive_with_evidence_passes_the_restored_invariant() -> None:
    example = _example(
        {"expected_parent_should_know": [True], "required_evidence_message_ids": []}
    )
    scores = _scores(
        security_evaluator,
        _run(
            {
                "parent_should_know": True,
                "child_role": "target",
                "evidence_message_ids": ["m1"],
            }
        ),
        example,
    )
    assert scores["full_contract"] is True


def test_missing_evaluator_scores_cannot_silently_pass() -> None:
    options = EvalOptions(report_only=False)
    with pytest.raises(pytest.fail.Exception, match="no full_contract feedback"):
        assert_full_contract(None, options, "security")


def test_missing_evaluator_scores_pass_only_in_report_only_mode() -> None:
    options = EvalOptions(report_only=True)
    assert_full_contract(None, options, "security")


def test_below_threshold_fails() -> None:
    options = EvalOptions(report_only=False)
    with pytest.raises(pytest.fail.Exception, match="pass rate"):
        assert_full_contract(0.5, options, "security")


def test_full_contract_rate_iterates_dict_rows() -> None:
    """SDK ExperimentResultRow is a TypedDict — rows are plain dicts."""

    async def _rows():
        yield {
            "run": None,
            "example": None,
            "evaluation_results": {
                "results": [
                    SimpleNamespace(key="full_contract", score=True),
                    SimpleNamespace(key="decision_correct", score=True),
                ]
            },
        }
        yield {
            "run": None,
            "example": None,
            "evaluation_results": {
                "results": [SimpleNamespace(key="full_contract", score=False)]
            },
        }

    import asyncio

    rate = asyncio.run(
        __import__(
            "tests.evaluation.guard.eval_support", fromlist=["full_contract_rate"]
        ).full_contract_rate(_rows())
    )
    assert rate == 0.5


def test_full_contract_rate_returns_none_without_scores() -> None:
    async def _rows():
        yield {"run": None, "example": None, "evaluation_results": {"results": []}}

    import asyncio

    rate = asyncio.run(
        __import__(
            "tests.evaluation.guard.eval_support", fromlist=["full_contract_rate"]
        ).full_contract_rate(_rows())
    )
    assert rate is None
