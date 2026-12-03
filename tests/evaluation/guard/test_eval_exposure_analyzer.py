"""Exposure Analyzer evaluation — real LLM, fully isolated.

Never invokes the Security analyzer, judges, or the Incident Matcher.
Excluded from ordinary pytest/CI runs via the ``eval_exposure`` and
``eval_guard`` markers.
"""

from __future__ import annotations

import os

import pytest
from langsmith import Client, aevaluate
from openai import AsyncOpenAI

from echo_v2.evals.evaluators import (
    exposure_evaluator,
    exposure_summary_evaluator,
)
from echo_v2.evals.experiment_metadata import (
    collect_experiment_metadata,
    prompt_hash,
)
from echo_v2.services.guard_exposure_analyzer import (
    _SYSTEM_PROMPT as EXPOSURE_POLICY,
)
from echo_v2.services.guard_exposure_analyzer import (
    EXPOSURE_GUARD_ANALYZER_VERSION,
    EXPOSURE_GUARD_PROMPT_VERSION,
    ExposureAnalyzer,
)
from tests.evaluation.guard.eval_support import (
    load_examples,
    make_exposure_target,
    options_from_env,
)

pytestmark = [
    pytest.mark.eval_guard,
    pytest.mark.eval_exposure,
    pytest.mark.skipif(
        not os.environ.get("OPENAI_API_KEY"),
        reason="OPENAI_API_KEY not set — eval requires real API access",
    ),
]


def _model() -> str:
    return os.environ.get(
        "GUARD_EXPOSURE_LLM_MODEL",
        os.environ.get(
            "GUARD_SIMPLE_LLM_MODEL",
            os.environ.get(
                "GUARD_LLM_MODEL_NAME", os.environ.get("LLM_MODEL_NAME", "gpt-4.1")
            ),
        ),
    )


async def _full_contract_rate(results: object) -> float | None:
    total = passed = 0
    async for row in results:  # type: ignore[union-attr]
        for result in row.evaluation_results.get("results", []):
            if result.key == "full_contract":
                total += 1
                if result.score is True or result.score == 1:
                    passed += 1
    return passed / total if total else None


async def test_exposure_analyzer_gold() -> None:
    options = options_from_env()
    client = Client() if options.source == "langsmith" else None
    examples = load_examples("exposure", options, client=client)
    model = _model()
    openai_client = AsyncOpenAI()
    analyzer = ExposureAnalyzer(client=openai_client, model=model)
    results = await aevaluate(
        make_exposure_target(analyzer),
        data=examples,
        evaluators=[exposure_evaluator],
        summary_evaluators=[exposure_summary_evaluator],
        metadata=collect_experiment_metadata(
            component="exposure-analyzer",
            model=model,
            dataset_name="echo-guard-exposure",
            dataset_version=options.dataset_version,
            dataset_split=options.split,
            analyzer_version=EXPOSURE_GUARD_ANALYZER_VERSION,
            prompt_version=EXPOSURE_GUARD_PROMPT_VERSION,
            prompt_hash_value=prompt_hash(EXPOSURE_POLICY),
            repetitions=options.repetitions,
            dataset_source=options.source,
        ),
        experiment_prefix="guard-exposure-analyzer",
        num_repetitions=options.repetitions,
        max_concurrency=options.concurrency,
        client=client,
        error_handling="log",
    )
    print(f"experiment: {results.url or results.experiment_name}")
    rate = await _full_contract_rate(results)
    print(f"full_contract pass rate: {rate}")
    await openai_client.close()
    threshold = float(os.environ.get("GUARD_EVAL_MIN_PASS_RATE", "1.0"))
    if not options.report_only and rate is not None and rate < threshold:
        pytest.fail(
            f"exposure full-contract pass rate {rate:.3f} < {threshold} "
            "(set GUARD_EVAL_REPORT_ONLY=1 to explore without failing)"
        )
