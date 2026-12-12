from __future__ import annotations

import asyncio
import json
import math
import os
import statistics
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from datetime import time as day_time
from typing import Any
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

if os.environ.get("LANGSMITH_TRACING", "").lower() not in {"false", "0", "no"}:
    raise RuntimeError("Set LANGSMITH_TRACING=false before running this benchmark")

from echo_v2.domain.guard_simple import SimpleConversation, SimpleConversationMessage
from echo_v2.services.guard_exposure_analyzer import (
    _SYSTEM_PROMPT as EXPOSURE_POLICY,
)
from echo_v2.services.guard_exposure_analyzer import (
    ExposureAnalyzer,
)
from echo_v2.services.guard_judge import (
    EXPOSURE_JUDGE_PROMPT_VERSION,
    SECURITY_JUDGE_PROMPT_VERSION,
    _serialize_judge_request,
)
from echo_v2.services.guard_simple_analyzer import _SYSTEM_PROMPT as SECURITY_POLICY
from echo_v2.services.guard_simple_worker import _assessment_output
from echo_v2.services.reporting.ai_usage_recorder import UsagePayload
from echo_v2.services.reporting.pricing_service import PricingService
from tests.evaluation.guard.eval_support import (
    build_judge,
    build_openai_eval_client,
    judge_settings,
    legacy_judge_request,
    legacy_user_message,
)

_LENGTH_STAGES = (("short", 3), ("medium", 18), ("long", 44))
_MESSAGE_TEXT = (
    "We talked about classwork, weekend plans, music practice, and lunch. "
    "Everyone shared ordinary updates and replied politely. "
    "The group made simple plans and checked that everyone understood."
)


class _UsageCapture:
    def __init__(self) -> None:
        self.payloads: list[UsagePayload] = []

    async def record(self, _context: Any, payload: UsagePayload) -> None:
        self.payloads.append(payload)


def _legacy_analyzer_builder(guard_type: str):
    module = (
        __import__(
            "echo_v2.services.guard_simple_analyzer", fromlist=["_build_user_message"]
        )
        if guard_type == "security"
        else __import__(
            "echo_v2.services.guard_exposure_analyzer", fromlist=["_build_user_message"]
        )
    )
    return module


def _conversation_stages(run_id: str) -> list[SimpleConversation]:
    zone = ZoneInfo("Asia/Jerusalem")
    local_today = datetime.now(zone).date()
    start = datetime.combine(local_today, day_time.min, tzinfo=zone).astimezone(
        timezone.utc
    )
    base_end = start + timedelta(hours=12)
    messages = tuple(
        SimpleConversationMessage(
            id=f"cache-{run_id}-{index + 1:03d}",
            sender="Benchmark Child" if index % 2 == 0 else "other",
            is_monitored_child=index % 2 == 0,
            text=f"Message {index + 1}: {_MESSAGE_TEXT}",
            timestamp=start + timedelta(minutes=index + 1),
        )
        for index in range(_LENGTH_STAGES[-1][1])
    )
    child_id = f"cache-benchmark-child-{run_id}"
    chat_id = f"cache-benchmark-{run_id}@g.us"
    stages = []
    for stage_index, (_, count) in enumerate(_LENGTH_STAGES):
        stages.append(
            SimpleConversation(
                child_user_id=child_id,
                child_name="Benchmark Child",
                chat_id=chat_id,
                chat_type="group",
                connection_id=f"cache-benchmark-connection-{run_id}",
                timezone=zone.key,
                window_start=start,
                window_end=base_end + timedelta(minutes=stage_index),
                monitored_child_role="child",
                messages=messages[:count],
            )
        )
    return stages


def _payload_order_context(guard_type: str, order: str):
    if order == "optimized":
        return nullcontext()
    if order != "legacy":
        raise ValueError(f"unsupported payload order: {order}")
    module = _legacy_analyzer_builder(guard_type)
    return patch.object(
        module,
        "_build_user_message",
        lambda conversation: legacy_user_message(conversation, guard_type),
    )


def _usage_capture(recorder: _UsageCapture) -> dict[str, Any]:
    payload = next(
        (item for item in reversed(recorder.payloads) if item.status == "success"),
        recorder.payloads[-1] if recorder.payloads else None,
    )
    if payload is None:
        return {
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "cached_tokens": None,
            "cache_write_tokens": None,
            "status": "missing_usage",
        }
    write_tokens = payload.usage_details.get("cache_write_tokens")
    return {
        "prompt_tokens": payload.prompt_tokens,
        "completion_tokens": payload.completion_tokens,
        "total_tokens": payload.total_tokens,
        "cached_tokens": payload.cached_tokens,
        "cache_write_tokens": write_tokens if isinstance(write_tokens, int) else None,
        "status": payload.status,
    }


def _estimate_costs(
    usage: dict[str, Any], *, provider: str, model: str, pricing: PricingService
) -> tuple[float | None, float | None, float | None, str]:
    prompt = usage["prompt_tokens"]
    completion = usage["completion_tokens"]
    cached = usage["cached_tokens"]
    writes = usage["cache_write_tokens"]
    if not all(isinstance(value, int) for value in (prompt, completion)):
        return None, None, None, "unknown"
    uncached_cost, _ = pricing.estimate_token_cost(
        provider=provider,
        model=model,
        prompt_tokens=prompt,
        completion_tokens=completion,
        cached_tokens=0,
        cache_write_tokens=0,
    )
    if cached is None or writes is None:
        return (
            None,
            float(uncached_cost) if uncached_cost is not None else None,
            None,
            "cache_telemetry_missing",
        )
    actual_cost, source = pricing.estimate_token_cost(
        provider=provider,
        model=model,
        prompt_tokens=prompt,
        completion_tokens=completion,
        cached_tokens=cached,
        cache_write_tokens=writes,
    )
    uncached = float(uncached_cost) if uncached_cost is not None else None
    actual = float(actual_cost) if actual_cost is not None else None
    savings = uncached - actual if uncached is not None and actual is not None else None
    return actual, uncached, savings, source


def _measurement(
    *,
    component: str,
    order: str,
    length: str,
    phase: str,
    latency_ms: float,
    usage: dict[str, Any],
    model: str,
    provider: str,
    pricing: PricingService,
) -> dict[str, Any]:
    actual, uncached, savings, cost_source = _estimate_costs(
        usage, provider=provider, model=model, pricing=pricing
    )
    prompt_tokens = usage["prompt_tokens"]
    return {
        "component": component,
        "payload_order": order,
        "length": length,
        "phase": phase,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": usage["completion_tokens"],
        "total_tokens": usage["total_tokens"],
        "cache_eligible": isinstance(prompt_tokens, int) and prompt_tokens >= 1024,
        "cached_tokens": usage["cached_tokens"],
        "cache_write_tokens": usage["cache_write_tokens"],
        "latency_ms": round(latency_ms, 2),
        "estimated_cost_usd": actual,
        "uncached_estimated_cost_usd": uncached,
        "net_estimated_savings_usd": savings,
        "cost_source": cost_source,
        "status": usage["status"],
    }


def _percentile95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return round(ordered[index], 2)


def _aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    eligible = [
        row
        for row in rows
        if row["cache_eligible"] and isinstance(row["cached_tokens"], int)
    ]
    hits = [row for row in eligible if row["cached_tokens"] > 0]
    prompt_sum = sum(row["prompt_tokens"] for row in eligible)
    cached_sum = sum(row["cached_tokens"] for row in eligible)
    write_rows = [row for row in rows if isinstance(row["cache_write_tokens"], int)]
    savings_rows = [
        row for row in rows if isinstance(row["net_estimated_savings_usd"], float)
    ]
    latencies = [row["latency_ms"] for row in rows]
    return {
        "calls": len(rows),
        "prompt_tokens": sum(
            row["prompt_tokens"]
            for row in rows
            if isinstance(row["prompt_tokens"], int)
        ),
        "completion_tokens": sum(
            row["completion_tokens"]
            for row in rows
            if isinstance(row["completion_tokens"], int)
        ),
        "eligible_calls": len(eligible),
        "cache_telemetry_calls": sum(row["cached_tokens"] is not None for row in rows),
        "request_cache_hit_rate": len(hits) / len(eligible) if eligible else None,
        "token_cache_hit_rate": cached_sum / prompt_sum if prompt_sum else None,
        "cache_read_tokens": sum(
            row["cached_tokens"]
            for row in rows
            if isinstance(row["cached_tokens"], int)
        ),
        "max_provider_cached_prefix_tokens": max(
            (
                row["cached_tokens"]
                for row in rows
                if isinstance(row["cached_tokens"], int)
            ),
            default=0,
        ),
        "serialized_prefix_chars_min": min(
            (
                row["shared_payload_prefix_chars_from_previous"]
                for row in rows
                if isinstance(row.get("shared_payload_prefix_chars_from_previous"), int)
            ),
            default=None,
        ),
        "serialized_prefix_chars_max": max(
            (
                row["shared_payload_prefix_chars_from_previous"]
                for row in rows
                if isinstance(row.get("shared_payload_prefix_chars_from_previous"), int)
            ),
            default=None,
        ),
        "cache_write_tokens": sum(row["cache_write_tokens"] for row in write_rows),
        "cache_write_telemetry_calls": len(write_rows),
        "estimated_cost_usd": sum(
            row["estimated_cost_usd"]
            for row in rows
            if isinstance(row["estimated_cost_usd"], float)
        ),
        "uncached_estimated_cost_usd": sum(
            row["uncached_estimated_cost_usd"]
            for row in rows
            if isinstance(row["uncached_estimated_cost_usd"], float)
        ),
        "net_estimated_savings_usd": (
            sum(row["net_estimated_savings_usd"] for row in savings_rows)
            if len(savings_rows) == len(rows)
            else None
        ),
        "latency_median_ms": round(statistics.median(latencies), 2)
        if latencies
        else None,
        "latency_p95_ms": _percentile95(latencies),
    }


async def _run_analyzer_variant(
    guard_type: str,
    order: str,
    conversations: list[SimpleConversation],
    *,
    client: Any,
    model: str,
    pricing: PricingService,
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    from echo_v2.services.guard_simple_analyzer import SimpleSafetyAnalyzer

    recorder = _UsageCapture()
    if guard_type == "security":
        analyzer = SimpleSafetyAnalyzer(client=client, model=model, recorder=recorder)
    else:
        analyzer = ExposureAnalyzer(client=client, model=model, recorder=recorder)
    module = _legacy_analyzer_builder(guard_type)
    samples = []
    payloads = []
    analyzer_outputs = []
    eligible_request_seen = False
    with _payload_order_context(guard_type, order):
        for index, conversation in enumerate(conversations):
            recorder.payloads.clear()
            serialized = module._build_user_message(conversation)
            started = time.perf_counter()
            run = await analyzer.analyze_with_raw(conversation)
            latency_ms = (time.perf_counter() - started) * 1000
            usage = _usage_capture(recorder)
            eligible = (
                isinstance(usage["prompt_tokens"], int)
                and usage["prompt_tokens"] >= 1024
            )
            phase = (
                "ineligible"
                if not eligible
                else "warm_followup"
                if eligible_request_seen
                else "cold_probe"
            )
            eligible_request_seen |= eligible
            sample = _measurement(
                component=f"guard_{guard_type}",
                order=order,
                length=_LENGTH_STAGES[index][0],
                phase=phase,
                latency_ms=latency_ms,
                usage=usage,
                model=model,
                provider="openai",
                pricing=pricing,
            )
            sample["shared_payload_prefix_chars_from_previous"] = (
                _common_prefix_length(payloads[-1], serialized) if payloads else None
            )
            samples.append(sample)
            payloads.append(serialized)
            analyzer_outputs.append(_assessment_output(run.assessment, guard_type))
    return samples, payloads, analyzer_outputs


async def _run_judge_variant(
    guard_type: str,
    order: str,
    serialized_inputs: list[str],
    analyzer_outputs: list[dict[str, Any]],
    conversations: list[SimpleConversation],
    *,
    pricing: PricingService,
) -> list[dict[str, Any]]:
    settings = judge_settings(guard_type)
    if settings.provider != "openai":
        raise RuntimeError(
            "The cache benchmark currently requires the configured OpenAI judge provider"
        )
    recorder = _UsageCapture()
    judge = build_judge(settings, recorder=recorder)
    policy = SECURITY_POLICY if guard_type == "security" else EXPOSURE_POLICY
    prompt_version = (
        SECURITY_JUDGE_PROMPT_VERSION
        if guard_type == "security"
        else EXPOSURE_JUDGE_PROMPT_VERSION
    )
    samples = []
    request_payloads: list[str] = []
    eligible_request_seen = False
    judge_module = __import__(
        "echo_v2.services.guard_judge", fromlist=["_serialize_judge_request"]
    )
    serializer_patch = (
        patch.object(judge_module, "_serialize_judge_request", legacy_judge_request)
        if order == "legacy"
        else nullcontext()
    )
    with serializer_patch:
        for index, (serialized_input, analyzer_output, conversation) in enumerate(
            zip(serialized_inputs, analyzer_outputs, conversations, strict=True)
        ):
            request_payload = judge_module._serialize_judge_request(
                serialized_input=serialized_input,
                analyzer_output=analyzer_output,
                analyzer_policy=policy,
            )
            recorder.payloads.clear()
            started = time.perf_counter()
            await judge.evaluate(
                serialized_input=serialized_input,
                analyzer_output=analyzer_output,
                assessment_id=f"cache-benchmark-{guard_type}-{index}",
                analyzer_model=analyzer_output.get("model", "benchmark-analyzer"),
                analyzer_prompt_version=analyzer_output.get(
                    "prompt_version", "benchmark"
                ),
                analyzer_version=analyzer_output.get("analyzer_version", "benchmark"),
                analyzer_policy=policy,
                policy_version=prompt_version,
                context_hash="cache-benchmark",
            )
            latency_ms = (time.perf_counter() - started) * 1000
            usage = _usage_capture(recorder)
            eligible = (
                isinstance(usage["prompt_tokens"], int)
                and usage["prompt_tokens"] >= 1024
            )
            phase = (
                "ineligible"
                if not eligible
                else "warm_followup"
                if eligible_request_seen
                else "cold_probe"
            )
            eligible_request_seen |= eligible
            sample = _measurement(
                component=f"guard_{guard_type}_judge",
                order=order,
                length=_LENGTH_STAGES[index][0],
                phase=phase,
                latency_ms=latency_ms,
                usage=usage,
                model=settings.model,
                provider=settings.provider,
                pricing=pricing,
            )
            sample["shared_payload_prefix_chars_from_previous"] = (
                _common_prefix_length(request_payloads[-1], request_payload)
                if request_payloads
                else None
            )
            samples.append(sample)
            request_payloads.append(request_payload)
    await judge._client.close()
    return samples


def _group_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for row in rows:
        key = (row["component"], row["payload_order"], row["length"], row["phase"])
        groups.setdefault(key, []).append(row)
    return [
        {
            "component": key[0],
            "payload_order": key[1],
            "length": key[2],
            "phase": key[3],
            **_aggregate(values),
        }
        for key, values in sorted(groups.items())
    ]


def _group_overall(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault((row["component"], row["payload_order"]), []).append(row)
    return [
        {
            "component": key[0],
            "payload_order": key[1],
            **_aggregate(values),
        }
        for key, values in sorted(groups.items())
    ]


async def run_benchmark() -> dict[str, Any]:
    benchmark_id = uuid4().hex[:12]
    conversations = _conversation_stages(benchmark_id)
    pricing = PricingService()
    rows: list[dict[str, Any]] = []
    models: dict[str, str] = {}
    isolation: dict[str, Any] = {}
    async with build_openai_eval_client() as client:
        for guard_type in ("security", "exposure"):
            model = (
                os.environ.get(
                    "GUARD_SIMPLE_LLM_MODEL",
                    os.environ.get(
                        "GUARD_LLM_MODEL_NAME",
                        os.environ.get("LLM_MODEL_NAME", "gpt-4.1"),
                    ),
                )
                if guard_type == "security"
                else os.environ.get(
                    "GUARD_EXPOSURE_LLM_MODEL",
                    os.environ.get(
                        "GUARD_SIMPLE_LLM_MODEL",
                        os.environ.get("LLM_MODEL_NAME", "gpt-4.1"),
                    ),
                )
            )
            models[f"guard_{guard_type}"] = model
            legacy_rows, legacy_inputs, _ = await _run_analyzer_variant(
                guard_type,
                "legacy",
                conversations,
                client=client,
                model=model,
                pricing=pricing,
            )
            (
                optimized_rows,
                optimized_inputs,
                optimized_outputs,
            ) = await _run_analyzer_variant(
                guard_type,
                "optimized",
                conversations,
                client=client,
                model=model,
                pricing=pricing,
            )
            rows.extend(legacy_rows)
            rows.extend(optimized_rows)
            first_legacy_eligible = next(
                (row for row in legacy_rows if row["cache_eligible"]), None
            )
            first_optimized_eligible = next(
                (row for row in optimized_rows if row["cache_eligible"]), None
            )
            first_legacy = (
                first_legacy_eligible.get("cached_tokens")
                if first_legacy_eligible
                else None
            )
            first_optimized = (
                first_optimized_eligible.get("cached_tokens")
                if first_optimized_eligible
                else None
            )
            common_chars = _common_prefix_length(legacy_inputs[0], optimized_inputs[0])
            divergence_before_messages = common_chars < legacy_inputs[0].find(
                '"messages"'
            ) and common_chars < optimized_inputs[0].find('"messages"')
            legacy_message_series = [
                json.loads(value)["messages"] for value in legacy_inputs
            ]
            optimized_message_series = [
                json.loads(value)["messages"] for value in optimized_inputs
            ]
            legacy_payload_data = [json.loads(value) for value in legacy_inputs]
            optimized_payload_data = [json.loads(value) for value in optimized_inputs]
            isolation[f"guard_{guard_type}"] = {
                "analyzer_payload_content_identical": (
                    legacy_payload_data == optimized_payload_data
                ),
                "first_legacy_cache_eligible_read_tokens": first_legacy,
                "first_optimized_cache_eligible_read_tokens": first_optimized,
                "first_legacy_probe_is_provider_cold": first_legacy in (None, 0),
                "first_optimized_probe_is_provider_cold": first_optimized in (None, 0),
                "user_payload_common_prefix_characters": common_chars,
                "payloads_diverge_before_any_message": divergence_before_messages,
                "identical_message_series_across_variants": (
                    legacy_message_series == optimized_message_series
                ),
            }
            judge_settings_for_guard = judge_settings(guard_type)
            models[f"guard_{guard_type}_judge"] = judge_settings_for_guard.model
            legacy_judge_rows = await _run_judge_variant(
                guard_type,
                "legacy",
                optimized_inputs,
                optimized_outputs,
                conversations,
                pricing=pricing,
            )
            optimized_judge_rows = await _run_judge_variant(
                guard_type,
                "optimized",
                optimized_inputs,
                optimized_outputs,
                conversations,
                pricing=pricing,
            )
            rows.extend(legacy_judge_rows)
            rows.extend(optimized_judge_rows)
            legacy_judge_request_text = legacy_judge_request(
                serialized_input=optimized_inputs[0],
                analyzer_output=optimized_outputs[0],
                analyzer_policy=SECURITY_POLICY
                if guard_type == "security"
                else EXPOSURE_POLICY,
            )
            optimized_judge_request_text = _serialize_judge_request(
                serialized_input=optimized_inputs[0],
                analyzer_output=optimized_outputs[0],
                analyzer_policy=SECURITY_POLICY
                if guard_type == "security"
                else EXPOSURE_POLICY,
            )
            common_judge_chars = _common_prefix_length(
                legacy_judge_request_text, optimized_judge_request_text
            )
            judge_payload_content_identical = json.loads(
                legacy_judge_request_text
            ) == json.loads(optimized_judge_request_text)
            serialized_input_value = json.dumps(optimized_inputs[0], ensure_ascii=False)
            legacy_input_offset = legacy_judge_request_text.find(serialized_input_value)
            optimized_input_offset = optimized_judge_request_text.find(
                serialized_input_value
            )
            legacy_judge_cold = next(
                (row for row in legacy_judge_rows if row["cache_eligible"]), None
            )
            optimized_judge_cold = next(
                (row for row in optimized_judge_rows if row["cache_eligible"]), None
            )
            legacy_judge_cached = (
                legacy_judge_cold.get("cached_tokens") if legacy_judge_cold else None
            )
            optimized_judge_cached = (
                optimized_judge_cold.get("cached_tokens")
                if optimized_judge_cold
                else None
            )
            isolation[f"guard_{guard_type}_judge"] = {
                "analyzer_input_and_output_identical_across_orders": judge_payload_content_identical,
                "first_legacy_cache_eligible_read_tokens": legacy_judge_cached,
                "first_optimized_cache_eligible_read_tokens": optimized_judge_cached,
                "first_legacy_probe_is_provider_cold": legacy_judge_cached in (None, 0),
                "first_optimized_probe_is_provider_cold": optimized_judge_cached
                in (None, 0),
                "request_payload_common_prefix_characters": common_judge_chars,
                "payloads_diverge_before_analyzer_input": (
                    legacy_input_offset >= 0
                    and optimized_input_offset >= 0
                    and common_judge_chars < legacy_input_offset
                    and common_judge_chars < optimized_input_offset
                ),
            }
    aggregate = _group_rows(rows)
    long_exposure = {
        row["payload_order"]: row["prompt_tokens"]
        for row in rows
        if row["component"] == "guard_exposure" and row["length"] == "long"
    }
    return {
        "benchmark_id": benchmark_id,
        "models": models,
        "pricing_version": pricing.version(),
        "cache_policy": "provider default; no cache settings or keys modified",
        "cache_namespace": (
            "shared organization cache; unique synthetic conversation IDs; "
            "history reuse is isolated by variant prefixes diverging before messages"
        ),
        "message_counts_by_band": {label: count for label, count in _LENGTH_STAGES},
        "exposure_long_prompt_tokens_by_order": long_exposure,
        "exposure_long_requests_exceed_1024_tokens": all(
            isinstance(value, int) and value > 1024 for value in long_exposure.values()
        ),
        "isolation_checks": isolation,
        "overall": _group_overall(rows),
        "by_length_and_phase": aggregate,
    }


def _common_prefix_length(left: str, right: str) -> int:
    for index, (a, b) in enumerate(zip(left, right, strict=False)):
        if a != b:
            return index
    return min(len(left), len(right))


def main() -> None:
    if os.environ.get("LANGSMITH_TRACING", "").lower() not in {"false", "0", "no"}:
        raise SystemExit(
            "Set LANGSMITH_TRACING=false; this benchmark must not emit LangSmith traces"
        )
    result = asyncio.run(run_benchmark())
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
