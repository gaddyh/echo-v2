"""Metrics, reporting, and LangSmith feedback for real Guard judge evaluations."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from langsmith.utils import LangSmithError

from echo_v2.domain.guard_judge_evaluation import GuardJudgeEvaluation
from echo_v2.observability.tracing import tracing_client
from echo_v2.services.guard_judge import (
    EXPOSURE_JUDGE_PROMPT_VERSION,
    SECURITY_JUDGE_PROMPT_VERSION,
    GuardJudge,
)
from tests.evaluation.guard.guard_judge_eval_cases import (
    GENERATION_NOTES,
    JudgeEvalCase,
)

_logger = logging.getLogger("echo_v2.tests.guard_judge_eval")
_RESULTS_DIR = Path(__file__).resolve().parent.parent / "results"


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
                    "expected_verdict": item.case.expected_verdict,
                    "actual_verdict": item.actual_verdict,
                    "expected_failure_categories": list(
                        item.case.expected_failure_categories
                    ),
                    "actual_failure_categories": list(item.actual_failure_categories),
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


async def run_real_judge_evaluation(
    cases: tuple[JudgeEvalCase, ...],
    judge: GuardJudge,
    *,
    provider: str,
    model: str,
    reasoning_effort: str | None,
    session_id: str | None = None,
    generated_case_count: int | None = None,
) -> dict[str, Any]:
    concurrency = int(os.environ.get("GUARD_JUDGE_EVAL_CONCURRENCY", "4"))
    if not 1 <= concurrency <= 16:
        raise ValueError("GUARD_JUDGE_EVAL_CONCURRENCY must be between 1 and 16")
    semaphore = asyncio.Semaphore(concurrency)
    completed = 0

    async def evaluate_one(case: JudgeEvalCase) -> JudgeEvalObservation:
        nonlocal completed
        async with semaphore:
            result: GuardJudgeEvaluation | None = None
            error: str | None = None
            try:
                result = await judge.evaluate(
                    serialized_input=case.serialized_input,
                    analyzer_output=case.analyzer_output,
                    assessment_id=str(uuid4()),
                    analyzer_model=str(case.analyzer_output["model"]),
                    analyzer_prompt_version=case.analyzer_prompt_version,
                    analyzer_version=case.analyzer_version,
                    analyzer_policy=case.analyzer_policy,
                    policy_version=case.analyzer_prompt_version,
                    context_hash=case.context_hash,
                    session_id=session_id,
                )
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                _logger.exception(
                    "real Guard judge eval call failed case=%s", case.case_key
                )

            feedback_error: str | None = None
            if result is not None and result.run_id:
                try:
                    verdict_score = float(result.verdict.value == case.expected_verdict)
                    await asyncio.to_thread(
                        tracing_client.create_feedback,
                        run_id=result.run_id,
                        key=f"guard_{case.guard_type}_judge_eval_accuracy",
                        score=verdict_score,
                        comment=(
                            f"case={case.case_id}; variant={case.variant}; "
                            f"expected={case.expected_verdict}; actual={result.verdict.value}"
                        ),
                        session_id=session_id,
                        trace_id=result.run_id,
                        feedback_id=uuid4(),
                        extend_trace_retention=False,
                    )
                except LangSmithError as exc:
                    feedback_error = f"{type(exc).__name__}: {exc}"
                    _logger.warning(
                        "LangSmith evaluation feedback failed: %s", type(exc).__name__
                    )

            completed += 1
            if completed % 10 == 0 or completed == len(cases):
                print(
                    f"Guard judge eval progress: {completed}/{len(cases)}", flush=True
                )
            return JudgeEvalObservation(
                case=case,
                actual_verdict=result.verdict.value if result else "error",
                actual_failure_categories=(result.failure_categories if result else ()),
                explanation=result.explanation if result else "",
                prompt_tokens=result.prompt_tokens if result else None,
                completion_tokens=result.completion_tokens if result else None,
                total_tokens=result.total_tokens if result else None,
                latency_ms=result.latency_ms if result else None,
                estimated_cost_usd=result.estimated_cost_usd if result else None,
                price_version=result.price_version if result else None,
                run_id=result.run_id if result else None,
                error=error,
                feedback_error=feedback_error,
            )

    observations = list(await asyncio.gather(*(evaluate_one(case) for case in cases)))

    report = summarize(
        cases,
        observations,
        model=model,
        provider=provider,
        reasoning_effort=reasoning_effort,
        generated_case_count=generated_case_count,
    )
    _write_report(report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return report


def _write_report(report: dict[str, Any]) -> Path:
    _RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    guard = str(report.get("guard_type", "guard"))
    model = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(report.get("model", "model")))
    path = _RESULTS_DIR / f"guard_judge_{guard}_{model}_{stamp}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


__all__ = [
    "JudgeEvalObservation",
    "run_real_judge_evaluation",
    "summarize",
]
