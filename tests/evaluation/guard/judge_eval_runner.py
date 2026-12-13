"""Shared judge evaluation runner used by the judge eval test files.

``run_judge_evaluation("security")`` constructs and invokes only the
Security judge; ``run_judge_evaluation("exposure")`` only the Exposure
judge. Neither ever invokes an analyzer or the Incident Matcher.

With ``GUARD_EVAL_SOURCE=langsmith`` the examples (including the
reference outputs) come from the corresponding remote dataset, so an
expectation edited in LangSmith changes the next evaluation without a
repository change.
"""

from __future__ import annotations

import json
import os

import pytest
from langsmith import Client, aevaluate

from echo_v2.evals.evaluators import judge_evaluator
from echo_v2.evals.experiment_metadata import collect_experiment_metadata
from echo_v2.services.guard_judge import (
    EXPOSURE_JUDGE_PROMPT_VERSION,
    NEWSLETTER_JUDGE_PROMPT_VERSION,
    SECURITY_JUDGE_PROMPT_VERSION,
)
from tests.evaluation.guard.eval_support import (
    assert_full_contract,
    build_judge,
    dataset_version_for_metadata,
    dump_results_json,
    full_contract_rate,
    judge_case_from_example,
    judge_settings,
    load_judge_examples,
    make_judge_target,
    options_from_env,
    override_judge_payload_order,
    summary_metrics_for,
    upload_results_for,
)
from tests.evaluation.guard.guard_judge_eval_harness import (
    JudgeEvalObservation,
    summarize,
)

__all__ = ["run_judge_evaluation"]


async def run_judge_evaluation(guard_type: str) -> None:
    """Run one judge against its gold cases via LangSmith."""
    options = options_from_env()
    settings = judge_settings(guard_type)
    if settings.missing_credential:
        pytest.skip(f"{settings.missing_credential} is required for judge evaluation")
    client = Client() if options.source == "langsmith" else None
    upload_results = upload_results_for(options)
    examples = load_judge_examples(guard_type, options, client=client)
    if not examples:
        pytest.fail(f"no {guard_type} judge cases matched the filter")
    judge = build_judge(settings)
    policy_version = (
        SECURITY_JUDGE_PROMPT_VERSION
        if guard_type == "security"
        else (
            NEWSLETTER_JUDGE_PROMPT_VERSION
            if guard_type == "newsletter"
            else EXPOSURE_JUDGE_PROMPT_VERSION
        )
    )
    payload_order = os.environ.get("GUARD_EVAL_INPUT_ORDER", "optimized")
    serializer_patch = override_judge_payload_order(payload_order)
    # Summary cases are reconstructed from the (possibly remote) example
    # reference outputs, never from locally regenerated expectations.
    cases = [judge_case_from_example(example) for example in examples]
    cases_by_key = {case.case_key: case for case in cases}
    generated_count = len(cases)

    def _summary(runs: list, run_examples: list) -> dict:
        from langsmith.evaluation.evaluator import EvaluationResult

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
                    actual_correction_present=bool(
                        outputs.get("expected_correction_present")
                    ),
                    actual_correction_decision=outputs.get(
                        "expected_correction_decision"
                    ),
                    actual_operational_deferral=outputs.get(
                        "expected_correction_operational_deferral"
                    ),
                )
            )
        report = summarize(
            tuple(cases),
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

    with serializer_patch:
        results = await aevaluate(
            make_judge_target(judge, policy_version=policy_version),
            data=examples,
            evaluators=[judge_evaluator],
            summary_evaluators=[_summary],
            metadata={
                **collect_experiment_metadata(
                    component=f"{guard_type}-judge",
                    model=settings.model,
                    dataset_name=f"echo-guard-{guard_type}-judge",
                    dataset_version=dataset_version_for_metadata(options),
                    dataset_split=options.split,
                    provider=settings.provider,
                    reasoning_effort=settings.reasoning_effort,
                    prompt_version=policy_version,
                    repetitions=options.repetitions,
                    dataset_source=options.source,
                ),
                "payload_order": payload_order,
            },
            experiment_prefix=f"guard-{guard_type}-judge",
            num_repetitions=options.repetitions,
            max_concurrency=options.concurrency,
            client=client,
            upload_results=upload_results,
            disable_evaluator_tracing=True,
            error_handling="log",
        )
    if upload_results:
        print(f"experiment: {results.url or results.experiment_name}")
    else:
        print(f"local evaluation: {results.experiment_name}")
    await dump_results_json(results, component=f"{guard_type}_judge")
    rate = await full_contract_rate(results)
    print(f"full_contract pass rate: {rate}")
    metrics = summary_metrics_for(results, key="judge_metrics")
    if metrics is not None:
        failed_cases = metrics.get("failed_cases", [])
        display_metrics = {
            key: value
            for key, value in metrics.items()
            if key not in {"failed_cases", "langsmith_feedback_errors"}
        }
        display_metrics["failed_case_count"] = len(failed_cases)
        display_metrics["failed_case_keys"] = [
            {
                key: case.get(key)
                for key in (
                    "case_id",
                    "checkpoint_id",
                    "variant",
                    "expected_verdict",
                    "actual_verdict",
                    "expected_failure_categories",
                    "actual_failure_categories",
                    "error",
                )
            }
            for case in failed_cases
        ]
        print(f"judge metrics: {json.dumps(display_metrics, sort_keys=True)}")
    assert_full_contract(rate, options, f"{guard_type}-judge")
