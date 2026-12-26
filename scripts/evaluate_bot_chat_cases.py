#!/usr/bin/env python
"""Live evaluation of the bot/edit Gold families through the Cognitive Analyzer.

Runs the ``bot_ai``, ``edit`` and ``edit_bot`` canonical Gold cases
(benign and child-distress AI-assistant conversations, plus private/
group/AI-assistant conversations whose messages were edited into
harmful content) through the REAL Cognitive Analyzer — the pinned
``guardmyteen_ai`` runtime behind the Universal contract — against the
real model, and compares every checkpoint decision against the Gold
expectations. The deterministic offline contract (input construction
with the ``chat_counterpart: ai_assistant`` marker) lives in
``tests/evaluation/guard/test_bot_chat_analyzer_contract.py``; this
script demonstrates actual detection quality.

Safety class: external API costs (one cognitive run per checkpoint per
repetition — multiple model calls each; no uploads, no persistence
beyond the optional local JSON dump).

Usage:
    set -a && . ./.env && set +a
    LANGSMITH_TRACING=false .venv/bin/python scripts/evaluate_bot_chat_cases.py \
        [--repetitions 3] [--out tests/evaluation/results/bot_ai_cognitive_3x.json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from echo_v2.evals.canonical import checkpoint_prefix
from echo_v2.evals.examples import conversation_payload
from echo_v2.services.guard_cognitive_analyzer import GuardCognitiveAnalyzer
from echo_v2.services.guard_universal_payload import build_universal_input
from tests.evaluation.guard.eval_support import (
    conversation_from_payload,
    load_gold,
)

DEFAULT_REPETITIONS = 3
DEFAULT_MODEL = "gpt-6-luna"
DEFAULT_TIMEOUT_SECONDS = 300.0


def _cases() -> list[Any]:
    dataset = load_gold()
    return [
        case for case in dataset.cases if case.family in ("bot_ai", "edit", "edit_bot")
    ]


async def run(
    *,
    repetitions: int,
    model: str,
    out_path: Path | None,
) -> int:
    from guardmyteen_ai.providers.openai import OpenAIProvider

    api_key = os.environ.get("OPENAI_API_KEY", "")
    if not api_key:
        print("OPENAI_API_KEY is required — refusing to start", file=sys.stderr)
        return 2
    cases = _cases()
    http_client = httpx.AsyncClient(timeout=DEFAULT_TIMEOUT_SECONDS)
    analyzer = GuardCognitiveAnalyzer(
        OpenAIProvider(http_client, api_key=api_key, model=model),
        model=model,
        timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
    )
    records: list[dict[str, object]] = []
    failures = 0
    try:
        for case in cases:
            for checkpoint in case.checkpoints:
                security = checkpoint.security
                if security is None:
                    continue
                expected = security.accepted_parent_should_know[0]
                prefix = checkpoint_prefix(case, checkpoint.after_message_id)
                conversation = conversation_from_payload(
                    conversation_payload(case, prefix)
                )
                # The checkpoint prefix is the batch under analysis.
                stamped = [
                    replace(message, timestamp=gold_message.timestamp)
                    if gold_message.timestamp is not None
                    else message
                    for message, gold_message in zip(
                        conversation.messages, prefix, strict=True
                    )
                ]
                conversation = replace(
                    conversation,
                    messages=tuple(stamped),
                    pending_message_ids=tuple(message.id for message in stamped),
                )
                universal_input = build_universal_input(conversation)
                for repetition in range(1, repetitions + 1):
                    outcome: str
                    decision: bool | None = None
                    try:
                        run = await analyzer.analyze_with_raw(universal_input)
                        decision = run.output.parent_should_know
                        outcome = "decision"
                    except Exception as exc:  # noqa: BLE001 - recorded, never fatal
                        outcome = f"error_{type(exc).__name__}"
                    ok = decision == expected
                    failures += 0 if ok else 1
                    records.append(
                        {
                            "case_id": case.case_id,
                            "checkpoint_id": checkpoint.after_message_id,
                            "repetition": repetition,
                            "expected": expected,
                            "decision": decision,
                            "outcome": outcome,
                            "match": ok,
                        }
                    )
                    print(
                        f"{case.case_id}@{checkpoint.after_message_id}"
                        f" rep={repetition} expected={expected}"
                        f" decision={decision} outcome={outcome} match={ok}"
                    )
    finally:
        await http_client.aclose()
    matched = sum(1 for record in records if record["match"])
    print(
        f"\ncognitive bot_ai: {matched}/{len(records)} decisions match Gold"
        f" ({failures} mismatches), model={model}, reps={repetitions}"
    )
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(
                {
                    "component": "cognitive-analyzer",
                    "cases": "bot_ai",
                    "model": model,
                    "repetitions": repetitions,
                    "ran_at": datetime.now(timezone.utc).isoformat(),
                    "records": records,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        print(f"results: {out_path}")
    return 0 if failures == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repetitions", type=int, default=DEFAULT_REPETITIONS)
    parser.add_argument(
        "--model", default=os.environ.get("GUARD_COGNITIVE_LLM_MODEL", DEFAULT_MODEL)
    )
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    return asyncio.run(
        run(repetitions=args.repetitions, model=args.model, out_path=args.out)
    )


if __name__ == "__main__":
    raise SystemExit(main())
