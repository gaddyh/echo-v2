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

import pytest
from langsmith import Client, aevaluate

from echo_v2.evals.evaluators import judge_evaluator
from echo_v2.evals.experiment_metadata import collect_experiment_metadata
from echo_v2.services.guard_judge import (
    EXPOSURE_JUDGE_PROMPT_VERSION,
    SECURITY_JUDGE_PROMPT_VERSION,
)
from tests.evaluation.guard.eval_support import (
    assert_full_contract,
    build_judge,
    dataset_version_for_metadata,
    full_contract_rate,
    judge_case_from_example,
    judge_settings,
    load_judge_examples,
    make_judge_target,
    options_from_env,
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
        else EXPOSURE_JUDGE_PROMPT_VERSION
    )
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

    results = await aevaluate(
        make_judge_target(judge, policy_version=policy_version),
        data=examples,
        evaluators=[judge_evaluator],
        summary_evaluators=[_summary],
        metadata=collect_experiment_metadata(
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
        experiment_prefix=f"guard-{guard_type}-judge",
        num_repetitions=options.repetitions,
        max_concurrency=options.concurrency,
        client=client,
        upload_results=upload_results,
        error_handling="log",
    )
    if upload_results:
        print(f"experiment: {results.url or results.experiment_name}")
    else:
        print(f"local evaluation: {results.experiment_name}")
    rate = await full_contract_rate(results)
    print(f"full_contract pass rate: {rate}")
    assert_full_contract(rate, options, f"{guard_type}-judge")
