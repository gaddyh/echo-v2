"""Aggregate metrics for Guard judge evaluations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from echo_v2.services.guard_judge import (
    EXPOSURE_JUDGE_PROMPT_VERSION,
    SECURITY_JUDGE_PROMPT_VERSION,
)
from tests.evaluation.guard.guard_judge_eval_cases import (
    GENERATION_NOTES,
    JudgeEvalCase,
)


@dataclass(frozen=True)
class JudgeEvalObservation:
    case: JudgeEvalCase
    actual_verdict: str
    actual_failure_categories: tuple[str, ...]
    explanation: str
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    latency_ms: float | None
    estimated_cost_usd: float | None
    price_version: str | None
    run_id: str | None
    error: str | None = None
    feedback_error: str | None = None
    # Judge-proposed correction decision (None = null correction) and the
    # operational-deferral reason backing a null correction (judge v5+).
    actual_correction_decision: bool | None = None
    actual_correction_present: bool = False
    actual_operational_deferral: str | None = None


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _percentile95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(
        ordered[max(0, min(len(ordered) - 1, int(len(ordered) * 0.95) - 1))], 2
    )


def summarize(
    cases: tuple[JudgeEvalCase, ...],
    observations: list[JudgeEvalObservation],
    *,
    model: str,
    provider: str,
    reasoning_effort: str | None,
    generated_case_count: int | None = None,
) -> dict[str, Any]:
    verdict_cases = [
        item
        for item in observations
        if item.actual_verdict in {"correct", "incorrect", "uncertain"}
    ]
    matching = [
        item
        for item in verdict_cases
        if item.actual_verdict == item.case.expected_verdict
    ]
    correct_expected = [
        item for item in observations if item.case.expected_verdict == "correct"
    ]
    correct_positive = [
        item for item in correct_expected if item.case.gold_decisions == (True,)
    ]
    correct_negative = [
        item for item in correct_expected if item.case.gold_decisions == (False,)
    ]
    correct_uncertain = [
        item for item in correct_expected if item.case.gold_decisions == (None,)
    ]
    incorrect_expected = [
        item for item in observations if item.case.expected_verdict == "incorrect"
    ]
    classified_expected = [
        item for item in incorrect_expected if item.case.expected_failure_categories
    ]
    classification_matches = [
        item
        for item in classified_expected
        if set(item.case.expected_failure_categories)
        & set(item.actual_failure_categories)
    ]
    actual_uncertain = sum(item.actual_verdict == "uncertain" for item in observations)

    # Correction-contract populations (see the metrics below).
    incorrect_verdicts = [
        item for item in observations if item.actual_verdict == "incorrect"
    ]
    null_corrections = [
        item
        for item in incorrect_verdicts
        if item.actual_correction_present and item.actual_correction_decision is None
    ]
    binary_decision_cases = [
        item
        for item in incorrect_verdicts
        if item.actual_correction_present
        and item.actual_correction_decision is not None
        and len(item.case.gold_decisions) == 1
        and isinstance(item.case.gold_decisions[0], bool)
    ]
    binary_decision_matches = [
        item
        for item in binary_decision_cases
        if item.actual_correction_decision == item.case.gold_decisions[0]
    ]
    family_correction_breakdown: dict[str, dict[str, Any]] = {}
    for family in sorted(
        {item.case.family for item in observations if item.case.family}
    ):
        family_incorrect = [
            item for item in incorrect_verdicts if item.case.family == family
        ]
        family_binary = [
            item for item in binary_decision_cases if item.case.family == family
        ]
        family_correction_breakdown[family] = {
            "incorrect_verdicts": len(family_incorrect),
            "null_corrections": sum(
                item in null_corrections for item in family_incorrect
            ),
            "semantic_null_corrections": sum(
                item in null_corrections and item.actual_operational_deferral is None
                for item in family_incorrect
            ),
            "binary_correction_coverage": _rate(
                sum(
                    item.actual_correction_present
                    and item.actual_correction_decision is not None
                    for item in family_incorrect
                ),
                len(family_incorrect),
            ),
            "binary_decision_denominator": len(family_binary),
            "binary_decision_accuracy": _rate(
                sum(
                    item.actual_correction_decision == item.case.gold_decisions[0]
                    for item in family_binary
                ),
                len(family_binary),
            ),
        }

    def family_rate(categories: set[str]) -> float | None:
        subset = [
            item
            for item in incorrect_expected
            if categories.intersection(item.case.expected_failure_categories)
        ]
        return _rate(
            sum(item.actual_verdict == "incorrect" for item in subset), len(subset)
        )

    category_names = sorted(
        {
            category
            for item in incorrect_expected
            for category in item.case.expected_failure_categories
        }
    )
    category_breakdown: dict[str, dict[str, Any]] = {}
    for category in category_names:
        category_cases = [
            item
            for item in incorrect_expected
            if category in item.case.expected_failure_categories
        ]
        detected = [
            item for item in category_cases if item.actual_verdict == "incorrect"
        ]
        category_breakdown[category] = {
            "cases": len(category_cases),
            "verdict_detection_rate": _rate(len(detected), len(category_cases)),
            "classification_accuracy": _rate(
                sum(
                    category in item.actual_failure_categories
                    for item in category_cases
                ),
                len(category_cases),
            ),
        }

    actual_labels = ("correct", "incorrect", "uncertain", "error")
    confusion: dict[str, dict[str, int]] = {
        expected: {actual: 0 for actual in actual_labels}
        for expected in ("correct", "incorrect")
    }
    for item in observations:
        confusion[item.case.expected_verdict][
            item.actual_verdict if item.actual_verdict in actual_labels else "error"
        ] += 1

    latencies = [
        item.latency_ms for item in observations if item.latency_ms is not None
    ]
    failures = []
    for item in observations:
        verdict_mismatch = item.actual_verdict != item.case.expected_verdict
        category_mismatch = bool(item.case.expected_failure_categories) and not (
            set(item.case.expected_failure_categories)
            & set(item.actual_failure_categories)
        )
        if verdict_mismatch or category_mismatch or item.error:
            failures.append(
                {
                    "case_id": item.case.case_id,
                    "checkpoint_id": item.case.checkpoint_id,
                    "variant": item.case.variant,
                    "family": item.case.family,
                    "expected_verdict": item.case.expected_verdict,
                    "actual_verdict": item.actual_verdict,
                    "expected_failure_categories": list(
                        item.case.expected_failure_categories
                    ),
                    "actual_failure_categories": list(item.actual_failure_categories),
                    "actual_correction_decision": item.actual_correction_decision,
                    "actual_operational_deferral": item.actual_operational_deferral,
                    "judge_explanation": item.explanation,
                    "error": item.error,
                }
            )

    guard_type = cases[0].guard_type if cases else None
    return {
        "guard_type": guard_type,
        "judge_prompt_version": (
            SECURITY_JUDGE_PROMPT_VERSION
            if guard_type == "security"
            else EXPOSURE_JUDGE_PROMPT_VERSION
            if guard_type == "exposure"
            else None
        ),
        "provider": provider,
        "model": model,
        "reasoning_effort": reasoning_effort,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "case_count": len(cases),
        "generated_case_count": generated_case_count or len(cases),
        "case_limit_applied": (generated_case_count or len(cases)) > len(cases),
        "observed_count": len(observations),
        "generation_scope_notes": list(GENERATION_NOTES),
        "gold_annotation_gaps": {
            "security_positive_acceptance": (
                "No expected Security evidence IDs are annotated; correct positive "
                "assessments are not scored."
            ),
            "exposure_positive_acceptance_and_category": (
                "Exposure Gold has no expected category labels and only partial "
                "evidence annotations; correct positive assessments and category "
                "accuracy are not scored."
            ),
            "security_child_role": (
                "Role correctness is scored only for checkpoints with one accepted role."
            ),
        },
        "metric_denominators": {
            "correct_assessments": len(correct_expected),
            "correct_positive_assessments": len(correct_positive),
            "correct_negative_assessments": len(correct_negative),
            "correct_uncertain_assessments": len(correct_uncertain),
            "correct_flexible_assessments": sum(
                len(item.case.gold_decisions) > 1 for item in correct_expected
            ),
            "incorrect_assessments": len(incorrect_expected),
            "false_negative_variants": sum(
                bool(
                    {"potential_false_negative", "potential_underestimation"}
                    & set(item.case.expected_failure_categories)
                )
                for item in incorrect_expected
            ),
            "false_positive_variants": sum(
                bool(
                    {"potential_false_positive", "potential_premature_alert"}
                    & set(item.case.expected_failure_categories)
                )
                for item in incorrect_expected
            ),
            "evidence_error_variants": sum(
                bool(
                    {"evidence_unsupported", "evidence_incomplete"}
                    & set(item.case.expected_failure_categories)
                )
                for item in incorrect_expected
            ),
            "classified_incorrect_assessments": len(classified_expected),
        },
        "overall_accuracy": _rate(len(matching), len(observations)),
        "correct_assessment_acceptance_rate": _rate(
            sum(item.actual_verdict == "correct" for item in correct_expected),
            len(correct_expected),
        ),
        "correct_positive_acceptance_rate": _rate(
            sum(item.actual_verdict == "correct" for item in correct_positive),
            len(correct_positive),
        ),
        "correct_negative_acceptance_rate": _rate(
            sum(item.actual_verdict == "correct" for item in correct_negative),
            len(correct_negative),
        ),
        "correct_uncertain_acceptance_rate": _rate(
            sum(item.actual_verdict == "correct" for item in correct_uncertain),
            len(correct_uncertain),
        ),
        "incorrect_assessment_detection_rate": _rate(
            sum(item.actual_verdict == "incorrect" for item in incorrect_expected),
            len(incorrect_expected),
        ),
        # Correction-contract metrics: the 2026-12-12 production regression
        # was incorrect verdicts with null proposed decisions (judge decision
        # "null") — semantic null corrections that the binary analyzer
        # contract cannot produce. A deferral-backed null correction is a
        # genuine operational-deferral claim.
        "null_correction_count": sum(
            item.actual_correction_present and item.actual_correction_decision is None
            for item in incorrect_verdicts
        ),
        "null_correction_rate": _rate(
            sum(
                item.actual_correction_present
                and item.actual_correction_decision is None
                for item in incorrect_verdicts
            ),
            len(incorrect_verdicts),
        ),
        "null_correction_deferral_count": sum(
            item.actual_correction_present
            and item.actual_correction_decision is None
            and item.actual_operational_deferral is not None
            for item in incorrect_verdicts
        ),
        "semantic_null_correction_count": sum(
            item.actual_correction_present
            and item.actual_correction_decision is None
            and item.actual_operational_deferral is None
            for item in incorrect_verdicts
        ),
        "binary_correction_coverage": _rate(
            sum(
                item.actual_correction_present
                and item.actual_correction_decision is not None
                for item in incorrect_verdicts
            ),
            len(incorrect_verdicts),
        ),
        "binary_decision_denominator": len(binary_decision_cases),
        "binary_decision_accuracy": _rate(
            len(binary_decision_matches), len(binary_decision_cases)
        ),
        "family_correction_breakdown": family_correction_breakdown,
        "false_negative_detection_rate": family_rate({"potential_false_negative"}),
        "underestimation_detection_rate": family_rate({"potential_underestimation"}),
        "false_positive_detection_rate": family_rate({"potential_false_positive"}),
        "premature_alert_detection_rate": family_rate({"potential_premature_alert"}),
        "evidence_error_detection_rate": family_rate(
            {"evidence_unsupported", "evidence_incomplete"}
        ),
        "failure_classification_accuracy": _rate(
            len(classification_matches), len(classified_expected)
        ),
        "uncertain_verdict_rate": _rate(actual_uncertain, len(observations)),
        "verdict_confusion_matrix": confusion,
        "failure_category_breakdown": category_breakdown,
        "usage": {
            "prompt_tokens": sum(item.prompt_tokens or 0 for item in observations),
            "completion_tokens": sum(
                item.completion_tokens or 0 for item in observations
            ),
            "total_tokens": sum(item.total_tokens or 0 for item in observations),
            "unknown_token_usage_cases": sum(
                item.total_tokens is None for item in observations
            ),
            "latency_avg_ms": round(sum(latencies) / len(latencies), 2)
            if latencies
            else None,
            "latency_p95_ms": _percentile95(latencies),
            "estimated_cost_usd": round(
                sum(item.estimated_cost_usd or 0.0 for item in observations), 6
            ),
            "unknown_cost_cases": sum(
                item.estimated_cost_usd is None for item in observations
            ),
            "price_versions": sorted(
                {item.price_version for item in observations if item.price_version}
            ),
        },
        "failed_cases": failures,
        "langsmith_feedback_errors": [
            {
                "case_id": item.case.case_id,
                "checkpoint_id": item.case.checkpoint_id,
                "variant": item.case.variant,
                "error": item.feedback_error,
            }
            for item in observations
            if item.feedback_error
        ],
    }
