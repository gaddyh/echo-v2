"""Incident Matcher evaluation — real LLM, fully isolated.

Every example carries the candidate state production replay would have
accumulated before that assessment, so examples can run independently
while preserving the sequential semantics. Never invokes analyzers or
judges. With ``GUARD_EVAL_SOURCE=langsmith`` the examples (including
reference outputs) come from the remote dataset.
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
    assert_full_contract,
    dataset_version_for_metadata,
    dump_results_json,
    full_contract_rate,
    load_matcher_examples,
    make_matcher_target,
    options_from_env,
    upload_results_for,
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
    upload_results = upload_results_for(options)
    examples = load_matcher_examples(options, client=client)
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
            dataset_version=dataset_version_for_metadata(options),
            dataset_split=options.split,
            prompt_version="incident-matcher-v1",
            repetitions=options.repetitions,
            dataset_source=options.source,
        ),
        experiment_prefix="guard-incident-matcher",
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
    await dump_results_json(results, component="incident_matcher")
    rate = await full_contract_rate(results)
    print(f"full_contract pass rate: {rate}")
    await openai_client.close()
    assert_full_contract(rate, options, "incident-matcher")
