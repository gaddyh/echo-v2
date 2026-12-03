"""Shared judge evaluation runner used by the judge eval test files.

``run_judge_evaluation("security")`` constructs and invokes only the
Security judge; ``run_judge_evaluation("exposure")`` only the Exposure
judge. Neither ever invokes an analyzer or the Incident Matcher.
"""

from __future__ import annotations

import os
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import pytest
from langsmith import Client, aevaluate, schemas
from langsmith.evaluation.evaluator import EvaluationResult

from echo_v2.evals.evaluators import judge_evaluator
from echo_v2.evals.experiment_metadata import collect_experiment_metadata
from echo_v2.services.guard_judge import (
    EXPOSURE_JUDGE_PROMPT_VERSION,
    SECURITY_JUDGE_PROMPT_VERSION,
)
from tests.evaluation.guard.eval_support import (
    build_judge,
    judge_settings,
    make_judge_target,
    options_from_env,
)
from tests.evaluation.guard.guard_judge_eval_cases import (
    generate_judge_cases,
    select_judge_cases,
)
from tests.evaluation.guard.guard_judge_eval_harness import (
    JudgeEvalObservation,
    summarize,
)

__all__ = ["run_judge_evaluation"]


def _analyzer_model(guard_type: str) -> str:
    shared = (
        os.environ.get("GUARD_SIMPLE_LLM_MODEL")
        or os.environ.get("GUARD_LLM_MODEL_NAME")
        or os.environ.get("LLM_MODEL_NAME")
        or "gpt-4.1"
    )
    specific = (
        "GUARD_SIMPLE_LLM_MODEL"
        if guard_type == "security"
        else "GUARD_EXPOSURE_LLM_MODEL"
    )
    return os.environ.get(specific) or shared


def _judge_examples(
    guard_type: str,
    *,
    case_ids: tuple[str, ...],
    limit: int | None,
    include_restricted: bool,
) -> tuple[list[schemas.Example], tuple[Any, ...]]:
    dataset_name = f"echo-guard-{guard_type}-judge"
    cases = generate_judge_cases(guard_type, include_restricted=include_restricted)  # type: ignore[arg-type]
    if limit:
        cases = select_judge_cases(cases, limit)
    if case_ids:
        cases = tuple(case for case in cases if case.case_id in case_ids)
    examples: list[schemas.Example] = []
    for case in cases:
        example_key = f"judge:{case.case_key}"
        examples.append(
            schemas.Example(
                id=uuid5(NAMESPACE_URL, f"echo-guard:{dataset_name}:{example_key}"),
                inputs={
                    "serialized_input": case.serialized_input,
                    "analyzer_output": case.analyzer_output,
                    "analyzer_model": _analyzer_model(guard_type),
                    "analyzer_prompt_version": case.analyzer_prompt_version,
                    "analyzer_version": case.analyzer_version,
                    "analyzer_policy": case.analyzer_policy,
                    "context_hash": case.context_hash,
                },
                outputs={
                    "expected_verdict": case.expected_verdict,
                    "expected_failure_categories": list(
                        case.expected_failure_categories
                    ),
                },
                metadata={
                    "schema_version": "guard-canonical-v1",
                    "example_key": example_key,
                    "guard_type": guard_type,
                    "case_id": case.case_id,
                    "checkpoint_id": case.checkpoint_id,
                    "variant": case.variant,
                    "variant_group": case.variant_group,
                    "family": "judge",
                    "split": "dev",
                    "source": f"generated from canonical {guard_type} gold",
                    "origin": "synthetic",
                    "content_hash": case.context_hash,
                },
            )
        )
    return examples, cases


async def run_judge_evaluation(guard_type: str) -> None:
    """Run one judge against its generated gold cases via LangSmith."""
    options = options_from_env()
    settings = judge_settings(guard_type)
    if settings.missing_credential:
        pytest.skip(f"{settings.missing_credential} is required for judge evaluation")
    client = Client() if options.source == "langsmith" else None
    examples, cases = _judge_examples(
        guard_type,
        case_ids=options.case_ids,
        limit=options.limit,
        include_restricted=options.include_real,
    )
    if not examples:
        pytest.fail(f"no {guard_type} judge cases matched the filter")
    judge = build_judge(settings)
    policy_version = (
        SECURITY_JUDGE_PROMPT_VERSION
        if guard_type == "security"
        else EXPOSURE_JUDGE_PROMPT_VERSION
    )
    cases_by_key = {case.case_key: case for case in cases}
    generated_count = len(cases)

    def _summary(runs: list, run_examples: list) -> dict:
        observations = []
        for run, example in zip(runs, run_examples, strict=False):
            key = str((example.metadata or {}).get("example_key", ""))[len("judge:") :]
            outputs = run.outputs or {}
            observations.append(
                JudgeEvalObservation(
                    case=cases_by_key[key],
                    actual_verdict=outputs.get("verdict") or "error",
                    actual_failure_categories=tuple(
                        outputs.get("failure_categories") or []
                    ),
                    explanation=outputs.get("explanation") or "",
                    prompt_tokens=outputs.get("prompt_tokens"),
                    completion_tokens=outputs.get("completion_tokens"),
                    total_tokens=outputs.get("total_tokens"),
                    latency_ms=outputs.get("latency_ms"),
                    estimated_cost_usd=outputs.get("estimated_cost_usd"),
                    price_version=outputs.get("price_version"),
                    run_id=outputs.get("run_id"),
                    error=outputs.get("error"),
                )
            )
        report = summarize(
            cases,
            observations,
            model=settings.model,
            provider=settings.provider,
            reasoning_effort=settings.reasoning_effort,
            generated_case_count=generated_count,
        )
        return {
            "results": [
                EvaluationResult(
                    key="judge_metrics",
                    score=report.get("overall_accuracy"),
                    value=report,
                )
            ]
        }

    results = await aevaluate(
        make_judge_target(judge, policy_version=policy_version),
        data=examples,
        evaluators=[judge_evaluator],
        summary_evaluators=[_summary],
        metadata=collect_experiment_metadata(
            component=f"{guard_type}-judge",
            model=settings.model,
            dataset_name=f"echo-guard-{guard_type}-judge",
            dataset_version=options.dataset_version,
            dataset_split=options.split,
            provider=settings.provider,
            reasoning_effort=settings.reasoning_effort,
            prompt_version=policy_version,
            repetitions=options.repetitions,
            dataset_source=options.source,
        ),
        experiment_prefix=f"guard-{guard_type}-judge",
        num_repetitions=options.repetitions,
        max_concurrency=options.concurrency,
        client=client,
        error_handling="log",
    )
    print(f"experiment: {results.url or results.experiment_name}")
    total = passed = 0
    async for row in results:
        for result in row.evaluation_results.get("results", []):
            if result.key == "full_contract":
                total += 1
                if result.score is True or result.score == 1:
                    passed += 1
    rate = passed / total if total else None
    print(f"full_contract pass rate: {rate}")
    threshold = float(os.environ.get("GUARD_EVAL_MIN_PASS_RATE", "1.0"))
    if not options.report_only and rate is not None and rate < threshold:
        pytest.fail(
            f"{guard_type}-judge full-contract pass rate {rate:.3f} < "
            f"{threshold} (set GUARD_EVAL_REPORT_ONLY=1 to explore without failing)"
        )
