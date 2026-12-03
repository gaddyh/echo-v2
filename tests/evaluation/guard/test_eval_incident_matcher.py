"""Incident Matcher evaluation — real LLM, fully isolated.

Replays the gold assessment sequences. Every example carries the
candidate state production replay would have accumulated before that
assessment, so examples can run independently while preserving the
sequential semantics. Never invokes analyzers or judges. Excluded from
ordinary pytest/CI runs via the ``eval_incident_matcher`` and
``eval_guard`` markers.
"""

from __future__ import annotations

import os

import pytest
from langsmith import Client, aevaluate
from openai import AsyncOpenAI

from echo_v2.evals.evaluators import incident_matcher_evaluator
from echo_v2.evals.experiment_metadata import collect_experiment_metadata
from echo_v2.services.incident_matcher import IncidentMatcher
from tests.evaluation.guard.eval_support import (
    make_matcher_target,
    matcher_examples,
    options_from_env,
)

pytestmark = [
    pytest.mark.eval_guard,
    pytest.mark.eval_incident_matcher,
    pytest.mark.skipif(
        not os.environ.get("OPENAI_API_KEY"),
        reason="OPENAI_API_KEY not set — eval requires real API access",
    ),
]


async def test_incident_matcher_gold() -> None:
    options = options_from_env()
    client = Client() if options.source == "langsmith" else None
    examples = matcher_examples()
    if options.case_ids:
        examples = [
            example
            for example in examples
            if (example.metadata or {}).get("case_id") in options.case_ids
        ]
    if options.limit:
        examples = examples[: options.limit]
    if not examples:
        pytest.fail("no incident matcher examples matched the filter")
    model = os.environ.get(
        "INCIDENT_MATCHER_LLM_MODEL",
        os.environ.get("GUARD_LLM_MODEL_NAME", "gpt-4.1"),
    )
    openai_client = AsyncOpenAI()
    matcher = IncidentMatcher(client=openai_client, model=model)
    results = await aevaluate(
        make_matcher_target(matcher),
        data=examples,
        evaluators=[incident_matcher_evaluator],
        metadata=collect_experiment_metadata(
            component="incident-matcher",
            model=model,
            dataset_name="echo-guard-incident-matcher",
            dataset_version=options.dataset_version,
            dataset_split=options.split,
            prompt_version="incident-matcher-v1",
            repetitions=options.repetitions,
            dataset_source=options.source,
        ),
        experiment_prefix="guard-incident-matcher",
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
    await openai_client.close()
    threshold = float(os.environ.get("GUARD_EVAL_MIN_PASS_RATE", "1.0"))
    if not options.report_only and rate is not None and rate < threshold:
        pytest.fail(
            f"incident-matcher full-contract pass rate {rate:.3f} < "
            f"{threshold} (set GUARD_EVAL_REPORT_ONLY=1 to explore without failing)"
        )
