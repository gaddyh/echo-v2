from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

os.environ["LANGSMITH_TRACING"] = "false"
os.environ["LANGSMITH_HIDE_INPUTS"] = "true"
os.environ["LANGSMITH_HIDE_OUTPUTS"] = "true"

from openai import AsyncOpenAI, OpenAIError
from pydantic import ValidationError

from echo_v2.domain.guard_simple import SimpleConversation
from echo_v2.evals.canonical import load_canonical_gold
from echo_v2.evals.evaluators import DecisionObservation, summarize_metrics
from echo_v2.evals.examples import build_examples
from echo_v2.services.guard_conversation_payload import serialize_production_input
from echo_v2.services.guard_exposure_analyzer import (
    ExposureAnalysisError,
)
from echo_v2.services.guard_simple_analyzer import (
    _SYSTEM_PROMPT as SECURITY_POLICY,
)
from echo_v2.services.guard_simple_analyzer import (
    SimpleAnalysisError,
    SimpleSafetyLLMOutput,
)
from echo_v2.services.guard_simple_analyzer import (
    _assessment_from_output as security_assessment_from_output,
)
from echo_v2.services.guard_simple_worker import _assessment_output
from echo_v2.services.reporting.pricing_service import PricingService
from scripts.benchmark_guard_cache_structures import (
    MODEL,
    _costs,
    _json,
    _load_env_file,
    _usage,
)
from tests.evaluation.guard.eval_support import conversation_from_payload

VARIANTS = ("A", "D10", "D10P")
GUARD = "security"
CASE_ID = "landing_boy_video_humiliation"
CHECKPOINTS = ("m3", "m4")
HISTORY_SIZES = (10, 20, 30, 50, 75, 100)


def _truncated_json(payload: dict[str, Any], count: int) -> str:
    """Serialize `payload` with only the first `count` messages, preserving key order."""
    result: dict[str, Any] = {}
    for key, value in payload.items():
        if key == "messages":
            result[key] = value[:count]
        else:
            result[key] = value
    return _json(result)


def _message_boundary_offsets(serialized: str) -> dict[int, int]:
    """Byte offset in `serialized` right after each message's closing brace.

    For message index k (0-based), the offset is the position in the full
    serialized string immediately after messages[k]'s ``}``. Computed as
    the common prefix between the k+1-message serialization and the full
    serialization — this excludes the array-closing ``]``, the window
    metadata, and the root-closing ``}``, all of which change when the
    message count or window changes. As a result, a block ending at
    message k has identical bytes regardless of how many messages follow.
    """
    payload = json.loads(serialized)
    messages = payload["messages"]
    offsets: dict[int, int] = {}
    for index in range(len(messages) + 1):
        if index == len(messages):
            offsets[index] = len(serialized)
            continue
        prefix_json = _truncated_json(payload, index)
        common = 0
        for a, b in zip(prefix_json, serialized):
            if a != b:
                break
            common += 1
        offsets[index] = common
    return offsets


def _messages_close_position(serialized: str, payload: dict[str, Any]) -> int:
    """Byte offset of the `]` that closes the messages array."""
    suffix = '],"window":' + _json(payload["window"]) + "}"
    return len(serialized) - len(suffix)


def _preserved_request(
    conversation: SimpleConversation,
    *,
    previous_count: int,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    serialized = serialize_production_input(
        conversation, guard_type=cast(Literal["security"], GUARD)
    )
    payload = json.loads(serialized)
    total = len(payload["messages"])
    offsets = _message_boundary_offsets(serialized)
    messages_close = _messages_close_position(serialized, payload)
    boundaries = sorted(
        {offsets[index] for index in range(10, total + 1, 10) if index < total}
        | {messages_close, len(serialized)}
    )
    cut_points = sorted({0, *boundaries})
    blocks: list[dict[str, Any]] = []
    for start, end in pairwise(cut_points):
        blocks.append({"type": "text", "text": serialized[start:end]})
    for block in blocks:
        block["prompt_cache_breakpoint"] = {"mode": "explicit"}
    request = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SECURITY_POLICY},
            {"role": "user", "content": blocks},
        ],
        "response_format": SimpleSafetyLLMOutput,
        "max_completion_tokens": 4096,
    }
    return request, {"prompt_cache_options": {"mode": "explicit"}}, serialized


def _assert_preserved(conversation: SimpleConversation, previous_count: int) -> str:
    request, _options, serialized = _preserved_request(
        conversation, previous_count=previous_count
    )
    content = request["messages"][1]["content"]
    joined = "".join(part["text"] for part in content)
    assert joined == serialized, (
        "D10-Preserve concatenation differs from production JSON"
    )
    assert len(request["messages"]) == 2
    assert request["messages"][0]["role"] == "system"
    assert request["messages"][1]["role"] == "user"
    return serialized


async def _run_call(
    client: AsyncOpenAI,
    variant: str,
    conversation: SimpleConversation,
    *,
    previous_count: int,
    pricing: PricingService,
) -> tuple[dict[str, Any], dict[str, Any]]:
    started = time.perf_counter()
    response = None
    error: Exception | None = None
    output: dict[str, Any] = {}
    schema = SimpleSafetyLLMOutput
    options: dict[str, Any] = {}
    messages: list[dict[str, Any]] = []
    try:
        if variant == "A":
            serialized = serialize_production_input(
                conversation, guard_type=cast(Literal["security"], GUARD)
            )
            messages = [
                {"role": "system", "content": SECURITY_POLICY},
                {"role": "user", "content": serialized},
            ]
        elif variant == "D10P":
            request, options, _serialized = _preserved_request(
                conversation, previous_count=previous_count
            )
            messages = request["messages"]
        else:
            from scripts.benchmark_guard_cache_structures import (
                _cache_messages,
                _chunk_ranges,
            )

            ranges = _chunk_ranges(len(conversation.messages), 10)
            messages, options = _cache_messages(
                conversation, GUARD, "D10", ranges=ranges
            )
        response = await client.chat.completions.parse(
            model=MODEL,
            messages=cast(Any, messages),
            response_format=schema,
            max_completion_tokens=4096,
            **options,
        )
        parsed = response.choices[0].message.parsed
        if not isinstance(parsed, schema):
            raise TypeError("structured analyzer output missing")
        assessment = security_assessment_from_output(
            parsed,
            conversation=conversation,
            model=MODEL,
            prompt_version="baseline-b-v5-tri-state-ambiguity",
            analyzer_version="2026-11-28.1",
        )
        output = _assessment_output(assessment, cast(Literal["security"], GUARD))
    except (
        OpenAIError,
        SimpleAnalysisError,
        ExposureAnalysisError,
        ValidationError,
        ValueError,
        TypeError,
    ) as exc:
        error = exc
    usage = _usage(getattr(response, "usage", None) if response is not None else None)
    usage.update(_costs(usage, pricing))
    finish_reason = response.choices[0].finish_reason if response is not None else None
    row = {
        "variant": variant,
        "status": "error" if error else "success",
        "error_type": type(error).__name__ if error else None,
        "finish_reason": finish_reason,
        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        "request_structure_version": (
            "production_single_user_v1"
            if variant == "A"
            else "explicit_ten_message_batch_v1"
            if variant == "D10"
            else "explicit_preserve_single_user_v1"
        ),
        "cache_write_ttl": "30m_default",
        "cache_write_tokens_30m": usage.get("cache_write_tokens"),
        "cache_write_tokens_12h": 0,
        **usage,
        **{key: value for key, value in _costs(usage, pricing).items()},
    }
    return row, output


async def _targeted_run(
    client: AsyncOpenAI,
    pricing: PricingService,
    args: argparse.Namespace,
) -> dict[str, Any]:
    gold = load_canonical_gold(Path("tests/evaluation/guard/gold/canonical_v1.json"))
    examples = [
        example
        for example in build_examples(
            gold, analyzer=cast(Literal["security"], GUARD), include_restricted=False
        )
        if (example.metadata or {}).get("case_id") == CASE_ID
        and (example.metadata or {}).get("checkpoint_id") in CHECKPOINTS
    ]
    examples.sort(
        key=lambda item: CHECKPOINTS.index(str((item.metadata or {})["checkpoint_id"]))
    )
    assert len(examples) == len(CHECKPOINTS)
    output_path = Path(args.output)
    results_path = output_path.with_suffix(".rows.jsonl")
    if output_path.exists() or results_path.exists():
        raise FileExistsError(f"output exists: {output_path} / {results_path}")
    experiment_id = uuid4().hex[:12]
    semaphore = asyncio.Semaphore(args.concurrency)
    rows: list[dict[str, Any]] = []
    for repetition in range(1, args.repetitions + 1):
        pair_id = f"{experiment_id}-rep{repetition}"
        order = VARIANTS if repetition % 2 else tuple(reversed(VARIANTS))
        for checkpoint_example in examples:
            checkpoint_id = str((checkpoint_example.metadata or {})["checkpoint_id"])
            checkpoint_inputs = cast(dict[str, Any], checkpoint_example.inputs)
            base = conversation_from_payload(checkpoint_inputs["conversation"])
            conversation = replace(
                base,
                child_user_id=f"preserve-child-{pair_id}-{checkpoint_id}",
                chat_id=f"preserve-chat-{pair_id}-{checkpoint_id}@g.us",
                connection_id=f"preserve-connection-{pair_id}-{checkpoint_id}",
            )
            if variant_needs_assert("D10P"):
                _assert_preserved(conversation, 0)

            async def call(
                variant: str,
                _conversation: SimpleConversation = conversation,
                _checkpoint_example: Any = checkpoint_example,
                _repetition: int = repetition,
                _checkpoint_id: str = checkpoint_id,
            ) -> dict[str, Any]:
                async with semaphore:
                    row, output = await _run_call(
                        client,
                        variant,
                        _conversation,
                        previous_count=0,
                        pricing=pricing,
                    )
                gold_outputs = _checkpoint_example.outputs or {}
                observation = DecisionObservation(
                    expected=tuple(gold_outputs["expected_parent_should_know"]),
                    predicted=output.get("parent_should_know"),
                    role_expected=(
                        None
                        if gold_outputs.get("expected_child_roles") is None
                        else tuple(gold_outputs["expected_child_roles"])
                    ),
                    role_predicted=output.get("child_role"),
                    error=row["error_type"] is not None,
                    evidence_within_prefix=set(output.get("evidence_message_ids", []))
                    <= {message.id for message in _conversation.messages},
                    required_evidence_covered=set(
                        gold_outputs.get("required_evidence_message_ids") or []
                    )
                    <= set(output.get("evidence_message_ids", [])),
                    positive_without_evidence=output.get("parent_should_know") is True
                    and not output.get("evidence_message_ids"),
                )
                metrics = summarize_metrics([observation]).as_dict()
                record = {
                    "repetition": _repetition,
                    "checkpoint_id": _checkpoint_id,
                    "variant": variant,
                    "row": row,
                    "output": output,
                    "metrics": metrics,
                }
                rows.append(record)
                with results_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                    handle.flush()
                return record

            await asyncio.gather(*(call(variant) for variant in order))
    summary = _summarize(rows)
    output_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def variant_needs_assert(variant: str) -> bool:
    return variant == "D10P"


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "mode": "d10_preserve_targeted",
        "model": MODEL,
        "case_id": CASE_ID,
        "checkpoints": list(CHECKPOINTS),
        "variants": list(VARIANTS),
        "rows_count": len(rows),
        "per_variant": {},
    }
    for variant in VARIANTS:
        variant_rows = [row for row in rows if row["variant"] == variant]
        decisions: dict[Any, int] = {}
        roles: dict[Any, int] = {}
        for row in variant_rows:
            decisions[row["output"].get("parent_should_know")] = (
                decisions.get(row["output"].get("parent_should_know"), 0) + 1
            )
            roles[row["output"].get("child_role")] = (
                roles.get(row["output"].get("child_role"), 0) + 1
            )
        summary["per_variant"][variant] = {
            "calls": len(variant_rows),
            "decision_counts": {str(key): value for key, value in decisions.items()},
            "role_counts": {str(key): value for key, value in roles.items()},
            "operational_failures": sum(
                row["row"]["error_type"] is not None for row in variant_rows
            ),
            "median_latency_ms": sorted(
                row["row"]["latency_ms"] for row in variant_rows
            )[len(variant_rows) // 2]
            if variant_rows
            else None,
            "cached_read_tokens": sum(
                row["row"].get("cached_tokens") or 0 for row in variant_rows
            ),
            "cache_write_tokens": sum(
                row["row"].get("cache_write_tokens") or 0 for row in variant_rows
            ),
        }
    return summary


async def _growth_run(
    client: AsyncOpenAI,
    pricing: PricingService,
    args: argparse.Namespace,
) -> dict[str, Any]:
    from scripts.benchmark_guard_cache_structures import (
        _build_synthetic_run,
        _conversation_at,
    )

    rows: list[dict[str, Any]] = []
    output_path = Path(args.output)
    results_path = output_path.with_suffix(".rows.jsonl")
    if output_path.exists() or results_path.exists():
        raise FileExistsError(f"output exists: {output_path} / {results_path}")
    repetition_id = uuid4().hex[:10]
    builder, _repo, child, chat, connection, start = await _build_synthetic_run(
        repetition_id
    )
    previous_count = 0
    for size in HISTORY_SIZES:
        conversation = await _conversation_at(
            builder,
            child=child,
            chat=chat,
            connection=connection,
            start=start,
            count=size,
        )
        _assert_preserved(conversation, previous_count)
        row, _output = await _run_call(
            client,
            "D10P",
            conversation,
            previous_count=previous_count,
            pricing=pricing,
        )
        row["history_messages"] = size
        row["previous_message_count"] = previous_count
        rows.append(row)
        with results_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            handle.flush()
        previous_count = size
    return {
        "mode": "d10_preserve_growth",
        "model": MODEL,
        "history_sizes": list(HISTORY_SIZES),
        "rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("targeted", "growth"), required=True)
    parser.add_argument("--repetitions", type=int, default=30)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    async def run() -> None:
        env = _load_env_file()
        key = os.environ.get("OPENAI_API_KEY") or env.get("OPENAI_API_KEY")
        if not key:
            raise RuntimeError("OPENAI_API_KEY is required; no provider calls made")
        client = AsyncOpenAI(api_key=key, max_retries=0, timeout=90)
        pricing = PricingService()
        try:
            if args.mode == "targeted":
                result = await _targeted_run(client, pricing, args)
            else:
                result = await _growth_run(client, pricing, args)
        finally:
            await client.close()
        Path(args.output).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(json.dumps({"mode": result["mode"], "output": args.output}), flush=True)

    asyncio.run(run())


if __name__ == "__main__":
    main()
