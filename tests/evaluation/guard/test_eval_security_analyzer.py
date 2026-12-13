"""Security Analyzer (Baseline B) evaluation — real LLM, fully isolated.

Never invokes the Exposure analyzer, judges, or the Incident Matcher.
Excluded from ordinary pytest/CI runs via the ``eval_security`` and
``eval_guard`` markers.

Usage:
    .venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_analyzer.py -m eval_security -v -s
    GUARD_EVAL_CASE_IDS=simple_repeated_group_targeting \
        .venv/bin/python -m pytest tests/evaluation/guard/test_eval_security_analyzer.py -m eval_security -v -s
"""

from __future__ import annotations

import os

import pytest
from langsmith import Client, aevaluate

from echo_v2.evals.evaluators import (
    security_evaluator,
    security_summary_evaluator,
)
from echo_v2.evals.experiment_metadata import (
    collect_experiment_metadata,
    prompt_hash,
)
from echo_v2.services.guard_simple_analyzer import (
    _SYSTEM_PROMPT as SECURITY_POLICY,
)
from echo_v2.services.guard_simple_analyzer import (
    SIMPLE_GUARD_ANALYZER_VERSION,
    SIMPLE_GUARD_PROMPT_VERSION,
    SimpleSafetyAnalyzer,
)
from tests.evaluation.guard.eval_support import (
    assert_full_contract,
    build_openai_eval_client,
    dataset_version_for_metadata,
    dump_results_json,
    full_contract_rate,
    load_examples,
    make_security_target,
    options_from_env,
    override_payload_order,
    prompt_caching_enabled,
    summary_metrics_for,
    upload_results_for,
)

pytestmark = [
    pytest.mark.eval_guard,
    pytest.mark.eval_security,
    pytest.mark.skipif(
        not os.environ.get("OPENAI_API_KEY"),
        reason="OPENAI_API_KEY not set — eval requires real API access",
    ),
]


def _model() -> str:
    return os.environ.get(
        "GUARD_SIMPLE_LLM_MODEL",
        os.environ.get(
            "GUARD_LLM_MODEL_NAME", os.environ.get("LLM_MODEL_NAME", "gpt-4.1")
        ),
    )


async def test_security_analyzer_gold(monkeypatch: pytest.MonkeyPatch) -> None:
    options = options_from_env()
    payload_order = override_payload_order(monkeypatch, "security")
    client = Client() if options.source == "langsmith" else None
    upload_results = upload_results_for(options)
    examples = load_examples("security", options, client=client)
    model = _model()
    openai_client = build_openai_eval_client()
    analyzer = SimpleSafetyAnalyzer(
        client=openai_client, model=model, prompt_caching=prompt_caching_enabled()
    )
    results = await aevaluate(
        make_security_target(analyzer),
        data=examples,
        evaluators=[security_evaluator],
        summary_evaluators=[security_summary_evaluator],
        metadata={
            **collect_experiment_metadata(
                component="security-analyzer",
                model=model,
                dataset_name="echo-guard-security",
                dataset_version=dataset_version_for_metadata(options),
                dataset_split=options.split,
                analyzer_version=SIMPLE_GUARD_ANALYZER_VERSION,
                prompt_version=SIMPLE_GUARD_PROMPT_VERSION,
                prompt_hash_value=prompt_hash(SECURITY_POLICY),
                repetitions=options.repetitions,
                dataset_source=options.source,
            ),
            "payload_order": payload_order,
        },
        experiment_prefix="guard-security-analyzer",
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
    await dump_results_json(results, component="security")
    rate = await full_contract_rate(results)
    print(f"full_contract pass rate: {rate}")
    print(f"decision metrics: {summary_metrics_for(results)}")
    await openai_client.close()
    assert_full_contract(rate, options, "security")
