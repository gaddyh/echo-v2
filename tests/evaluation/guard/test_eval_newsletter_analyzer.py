"""Newsletter Analyzer evaluation — real LLM, fully isolated.

Never invokes the Security or Exposure analyzers, judges, or the Incident
Matcher. Excluded from ordinary pytest/CI runs via the ``eval_newsletter``
and ``eval_guard`` markers.
"""

from __future__ import annotations

import os

import pytest
from langsmith import Client, aevaluate

from echo_v2.evals.evaluators import (
    newsletter_evaluator,
    newsletter_summary_evaluator,
)
from echo_v2.evals.experiment_metadata import (
    collect_experiment_metadata,
    prompt_hash,
)
from echo_v2.services.guard_newsletter_analyzer import (
    _SYSTEM_PROMPT as NEWSLETTER_POLICY,
)
from echo_v2.services.guard_newsletter_analyzer import (
    NEWSLETTER_GUARD_ANALYZER_VERSION,
    NEWSLETTER_GUARD_PROMPT_VERSION,
    NewsletterAnalyzer,
)
from tests.evaluation.guard.eval_support import (
    assert_full_contract,
    build_openai_eval_client,
    dataset_version_for_metadata,
    dump_results_json,
    full_contract_rate,
    load_examples,
    make_newsletter_target,
    options_from_env,
    override_payload_order,
    summary_metrics_for,
    upload_results_for,
)

pytestmark = [
    pytest.mark.eval_guard,
    pytest.mark.eval_newsletter,
    pytest.mark.skipif(
        not os.environ.get("OPENAI_API_KEY"),
        reason="OPENAI_API_KEY not set — eval requires real API access",
    ),
]


def _model() -> str:
    # gpt-6-luna is the pinned initial-release model (integration plan
    # amendment 6).
    return os.environ.get(
        "GUARD_NEWSLETTER_LLM_MODEL",
        os.environ.get(
            "GUARD_SIMPLE_LLM_MODEL",
            os.environ.get("GUARD_LLM_MODEL_NAME", "gpt-6-luna"),
        ),
    )


async def test_newsletter_analyzer_gold(monkeypatch: pytest.MonkeyPatch) -> None:
    options = options_from_env()
    payload_order = override_payload_order(monkeypatch, "newsletter")
    client = Client() if options.source == "langsmith" else None
    upload_results = upload_results_for(options)
    examples = load_examples("newsletter", options, client=client)
    model = _model()
    openai_client = build_openai_eval_client()
    analyzer = NewsletterAnalyzer(client=openai_client, model=model)
    results = await aevaluate(
        make_newsletter_target(analyzer),
        data=examples,
        evaluators=[newsletter_evaluator],
        summary_evaluators=[newsletter_summary_evaluator],
        metadata={
            **collect_experiment_metadata(
                component="newsletter-analyzer",
                model=model,
                dataset_name="echo-guard-newsletter",
                dataset_version=dataset_version_for_metadata(options),
                dataset_split=options.split,
                analyzer_version=NEWSLETTER_GUARD_ANALYZER_VERSION,
                prompt_version=NEWSLETTER_GUARD_PROMPT_VERSION,
                prompt_hash_value=prompt_hash(NEWSLETTER_POLICY),
                repetitions=options.repetitions,
                dataset_source=options.source,
            ),
            "payload_order": payload_order,
        },
        experiment_prefix="guard-newsletter-analyzer",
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
    await dump_results_json(results, component="newsletter")
    rate = await full_contract_rate(results)
    print(f"full_contract pass rate: {rate}")
    print(f"decision metrics: {summary_metrics_for(results)}")
    await openai_client.close()
    assert_full_contract(rate, options, "newsletter")
