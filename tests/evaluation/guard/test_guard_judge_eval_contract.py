"""Offline contract tests for judge-case generation and metric aggregation."""

from __future__ import annotations

import json
from typing import Literal

from echo_v2.services.guard_judge import SECURITY_JUDGE_PROMPT_VERSION
from tests.evaluation.guard.guard_judge_eval_cases import (
    GENERATION_NOTES,
    JudgeEvalCase,
    generate_exposure_judge_cases,
    generate_security_judge_cases,
)
from tests.evaluation.guard.guard_judge_eval_harness import (
    JudgeEvalObservation,
    summarize,
)


def test_security_cases_derive_from_gold_without_inventing_roles_or_evidence() -> None:
    cases = generate_security_judge_cases()
    assert cases
    assert {case.guard_type for case in cases} == {"security"}
    assert {case.expected_verdict for case in cases} == {"correct", "incorrect"}
    assert all(isinstance(json.loads(case.serialized_input), dict) for case in cases)
    assert any(case.analyzer_output["parent_should_know"] is True for case in cases)
    assert any(case.analyzer_output["parent_should_know"] is False for case in cases)
    assert any(case.analyzer_output["parent_should_know"] is None for case in cases)
    invalid_evidence = [
        case for case in cases if case.variant == "correct_decision_invalid_evidence"
    ]
    assert invalid_evidence
    for case in invalid_evidence:
        allowed_ids = {
            message["id"] for message in json.loads(case.serialized_input)["messages"]
        }
        assert not set(case.analyzer_output["evidence_message_ids"]) <= allowed_ids
    assert all(
        "expected_verdict" not in case.analyzer_output
        and "gold_decisions" not in case.analyzer_output
        for case in cases
    )
    assert any(
        "Security Gold has no expected evidence IDs" in note
        for note in GENERATION_NOTES
    )
    unsupported_cases = [
        case for case in cases if case.variant == "unsupported_reasoning"
    ]
    assert unsupported_cases
    assert all(
        "bank password" not in case.serialized_input.casefold()
        for case in unsupported_cases
    )
    assert all(case.analyzer_prompt_version for case in cases)
    assert SECURITY_JUDGE_PROMPT_VERSION == "guard-security-judge-v1"


def test_exposure_cases_respect_gold_decision_and_evidence_limitations() -> None:
    cases = generate_exposure_judge_cases()
    assert cases
    assert {case.guard_type for case in cases} == {"exposure"}
    assert {case.analyzer_output["significant_exposure"] for case in cases} == {
        True,
        False,
        None,
    }
    assert not any(case.variant == "incorrect_exposure_category" for case in cases)
    assert any(case.variant == "correct_decision_invalid_evidence" for case in cases)
    assert any("no expected exposure categories" in note for note in GENERATION_NOTES)
    for case in cases:
        assert "expected_verdict" not in case.analyzer_output
        assert "gold_decisions" not in case.analyzer_output


def _case(
    *,
    expected: Literal["correct", "incorrect"],
    category: str = "",
    case_id: str = "sample",
) -> JudgeEvalCase:
    return JudgeEvalCase(
        guard_type="security",
        case_id=case_id,
        checkpoint_id="m1",
        variant="variant",
        variant_group=category or "correct_assessment",
        serialized_input="{}",
        analyzer_output={},
        analyzer_policy="policy",
        analyzer_prompt_version="prompt-v1",
        analyzer_version="analyzer-v1",
        expected_verdict=expected,
        expected_failure_categories=(category,) if category else (),
    )


def _observation(
    case: JudgeEvalCase,
    *,
    actual: str,
    categories: tuple[str, ...] = (),
) -> JudgeEvalObservation:
    return JudgeEvalObservation(
        case=case,
        actual_verdict=actual,
        actual_failure_categories=categories,
        explanation="synthetic explanation",
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        latency_ms=20,
        estimated_cost_usd=0.001,
        price_version="test-prices",
        run_id="run-id",
    )


def test_judge_eval_report_has_required_confusion_and_failure_metrics() -> None:
    correct = _case(expected="correct", case_id="correct")
    false_negative = _case(
        expected="incorrect",
        category="potential_false_negative",
        case_id="false-negative",
    )
    evidence = _case(
        expected="incorrect", category="evidence_unsupported", case_id="evidence"
    )
    report = summarize(
        (correct, false_negative, evidence),
        [
            _observation(correct, actual="correct"),
            _observation(
                false_negative,
                actual="incorrect",
                categories=("potential_false_negative",),
            ),
            _observation(evidence, actual="uncertain"),
        ],
        model="gpt-test",
        provider="openai",
        reasoning_effort="medium",
    )
    assert report["overall_accuracy"] == 2 / 3
    assert report["correct_assessment_acceptance_rate"] == 1.0
    assert report["incorrect_assessment_detection_rate"] == 0.5
    assert report["false_negative_detection_rate"] == 1.0
    assert report["underestimation_detection_rate"] is None
    assert report["premature_alert_detection_rate"] is None
    assert report["evidence_error_detection_rate"] == 0.0
    assert report["failure_classification_accuracy"] == 0.5
    assert report["uncertain_verdict_rate"] == 1 / 3
    assert report["verdict_confusion_matrix"]["incorrect"]["uncertain"] == 1
    assert (
        report["failure_category_breakdown"]["potential_false_negative"][
            "classification_accuracy"
        ]
        == 1.0
    )
    assert report["usage"]["total_tokens"] == 45
    assert report["usage"]["estimated_cost_usd"] == 0.003
    assert [item["case_id"] for item in report["failed_cases"]] == ["evidence"]
