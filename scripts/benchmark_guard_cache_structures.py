from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

os.environ["LANGSMITH_TRACING"] = "false"
os.environ["LANGSMITH_HIDE_INPUTS"] = "true"
os.environ["LANGSMITH_HIDE_OUTPUTS"] = "true"

from openai import AsyncOpenAI, OpenAIError
from pydantic import ValidationError

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_exposure import ExposureAssessment
from echo_v2.domain.guard_simple import (
    ChildRole,
    PriorConcern,
    SafetyAssessment,
    SimpleConversation,
)
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_conversation import SimpleGuardConversationBuilder
from echo_v2.services.guard_conversation_payload import serialize_production_input
from echo_v2.services.guard_exposure_analyzer import (
    _SYSTEM_PROMPT as EXPOSURE_POLICY,
)
from echo_v2.services.guard_exposure_analyzer import (
    EXPOSURE_GUARD_ANALYZER_VERSION,
    EXPOSURE_GUARD_PROMPT_VERSION,
    ExposureAnalysisError,
    ExposureAnalyzer,
    ExposureLLMOutput,
)
from echo_v2.services.guard_exposure_analyzer import (
    _assessment_from_output as exposure_assessment_from_output,
)
from echo_v2.services.guard_judge import (
    _EXPOSURE_PROMPT as EXPOSURE_JUDGE_PROMPT,
)
from echo_v2.services.guard_judge import (
    _SECURITY_PROMPT as SECURITY_JUDGE_PROMPT,
)
from echo_v2.services.guard_judge import (
    GuardJudge,
    _serialize_judge_request,
    _validate_evidence,
)
from echo_v2.services.guard_simple_analyzer import (
    _SYSTEM_PROMPT as SECURITY_POLICY,
)
from echo_v2.services.guard_simple_analyzer import (
    SIMPLE_GUARD_ANALYZER_VERSION,
    SIMPLE_GUARD_PROMPT_VERSION,
    SimpleAnalysisError,
    SimpleSafetyAnalyzer,
    SimpleSafetyLLMOutput,
)
from echo_v2.services.guard_simple_analyzer import (
    _assessment_from_output as security_assessment_from_output,
)
from echo_v2.services.guard_simple_worker import _assessment_output
from echo_v2.services.reporting.pricing_service import PricingService

MODEL = "gpt-6-luna"
VARIANTS = ("A", "B", "C5", "C10", "D", "D10")
HISTORY_SIZES = (10, 20, 30, 50, 75, 100)
_DEFAULT_OUTPUT = "/tmp/echo_guard_cache_structures.json"


def _load_env_file() -> dict[str, str]:
    values: dict[str, str] = {}
    path = Path(".env")
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _field(value: Any, name: str) -> int | None:
    field_value = getattr(value, name, None) if value is not None else None
    return (
        field_value
        if isinstance(field_value, int) and not isinstance(field_value, bool)
        else None
    )


def _usage(usage: Any) -> dict[str, int | None]:
    prompt = (
        getattr(usage, "prompt_tokens_details", None) if usage is not None else None
    )
    completion = (
        getattr(usage, "completion_tokens_details", None) if usage is not None else None
    )
    return {
        "prompt_tokens": _field(usage, "prompt_tokens"),
        "cached_tokens": _field(prompt, "cached_tokens"),
        "cache_write_tokens": _field(prompt, "cache_write_tokens"),
        "completion_tokens": _field(usage, "completion_tokens"),
        "reasoning_tokens": _field(completion, "reasoning_tokens"),
        "total_tokens": _field(usage, "total_tokens"),
    }


def _costs(usage: dict[str, int | None], pricing: PricingService) -> dict[str, Any]:
    prompt, completion = usage["prompt_tokens"], usage["completion_tokens"]
    cached, writes = usage["cached_tokens"], usage["cache_write_tokens"]
    if None in (prompt, completion, cached, writes):
        return {
            "uncached_tokens": None,
            "actual_input_cost_usd": None,
            "uncached_input_cost_usd": None,
            "actual_total_cost_usd": None,
            "uncached_total_cost_usd": None,
            "net_cache_savings_usd": None,
        }
    actual, _ = pricing.estimate_token_cost(
        provider="openai",
        model=MODEL,
        prompt_tokens=prompt,
        completion_tokens=completion,
        cached_tokens=cached,
        cache_write_tokens=writes,
    )
    uncached, _ = pricing.estimate_token_cost(
        provider="openai",
        model=MODEL,
        prompt_tokens=prompt,
        completion_tokens=completion,
        cached_tokens=0,
        cache_write_tokens=0,
    )
    actual_input, _ = pricing.estimate_token_cost(
        provider="openai",
        model=MODEL,
        prompt_tokens=prompt,
        completion_tokens=0,
        cached_tokens=cached,
        cache_write_tokens=writes,
    )
    uncached_input, _ = pricing.estimate_token_cost(
        provider="openai",
        model=MODEL,
        prompt_tokens=prompt,
        completion_tokens=0,
        cached_tokens=0,
        cache_write_tokens=0,
    )
    return {
        "uncached_tokens": max(0, prompt - cached - writes),
        "actual_input_cost_usd": float(actual_input or 0),
        "uncached_input_cost_usd": float(uncached_input or 0),
        "actual_total_cost_usd": float(actual or 0),
        "uncached_total_cost_usd": float(uncached or 0),
        "net_cache_savings_usd": float((uncached or 0) - (actual or 0)),
    }


class _UsageCapture:
    def __init__(self) -> None:
        self.payloads: list[Any] = []

    async def record(self, _context: Any, payload: Any) -> None:
        self.payloads.append(payload)


def _message(
    *,
    child: str,
    chat: str,
    connection: str,
    index: int,
    timestamp: datetime,
    sender: str,
    text: str,
    outbound: bool = False,
    message_type: str = "text",
) -> Message:
    return Message(
        id=f"m-{index:03d}",
        user_id=child,
        connection_id=connection,
        chat_id=chat,
        provider_message_id=f"p-{index:03d}",
        direction=MessageDirection.OUTBOUND if outbound else MessageDirection.INBOUND,
        sender_id=None if outbound else sender,
        timestamp=timestamp,
        text=text,
        message_type=message_type,
    )


async def _build_synthetic_run(
    run_id: str,
    *,
    max_messages: int = 100,
    participant_ids: tuple[str, ...] = ("sender-a", "sender-b", "sender-c"),
    count: int = 100,
) -> tuple[
    SimpleGuardConversationBuilder, InMemoryMessageRepository, str, str, str, datetime
]:
    zone = ZoneInfo("Asia/Jerusalem")
    start = datetime.combine(
        datetime.now(zone).date(), datetime.min.time(), tzinfo=zone
    ).astimezone(timezone.utc)
    child, chat, connection = (
        f"synthetic-child-{run_id}",
        f"synthetic-{run_id}@g.us",
        f"synthetic-connection-{run_id}",
    )
    repo = InMemoryMessageRepository()
    body = (
        "Synthetic ordinary conversation about a school project, music practice, lunch, "
        "homework, and weekend plans. This is fabricated test content, not a real child's conversation."
    )
    for i in range(count):
        outbound = i % 4 == 3
        sender = participant_ids[i % len(participant_ids)]
        timestamp = start + timedelta(minutes=7 * (i + 1))
        await repo.save(
            _message(
                child=child,
                chat=chat,
                connection=connection,
                index=i,
                timestamp=timestamp,
                sender=sender,
                text=f"Synthetic message {i + 1}: {body}",
                outbound=outbound,
            )
        )
    return (
        SimpleGuardConversationBuilder(repo, max_messages=max_messages),
        repo,
        child,
        chat,
        connection,
        start,
    )


async def _conversation_at(
    builder: SimpleGuardConversationBuilder,
    *,
    child: str,
    chat: str,
    connection: str,
    start: datetime,
    count: int,
) -> SimpleConversation:
    as_of = start + timedelta(minutes=7 * count + 1)
    return await builder.build(
        child_user_id=child,
        child_name="Synthetic Child",
        connection_id=connection,
        chat_id=chat,
        timezone_name="Asia/Jerusalem",
        as_of=as_of,
    )


async def _synthetic_stages(
    run_id: str, sizes: tuple[int, ...] = HISTORY_SIZES
) -> list[SimpleConversation]:
    builder, _, child, chat, connection, start = await _build_synthetic_run(run_id)
    return [
        await _conversation_at(
            builder,
            child=child,
            chat=chat,
            connection=connection,
            start=start,
            count=size,
        )
        for size in sizes
    ]


def _chunk_ranges(length: int, batch_size: int) -> list[tuple[int, int]]:
    return [
        (start, min(length, start + batch_size))
        for start in range(0, length, batch_size)
    ]


def _batch_size(variant: str) -> int:
    return 5 if variant == "C5" else 10 if variant in {"C10", "D10"} else 1


def _synthetic_judge_output(
    guard_type: str, conversation: SimpleConversation
) -> dict[str, Any]:
    if guard_type == "security":
        assessment: SafetyAssessment | ExposureAssessment = SafetyAssessment(
            parent_should_know=False,
            child_role=ChildRole.PARTICIPANT,
            summary=f"Synthetic ordinary conversation ({len(conversation.messages)} messages).",
            evidence_message_ids=(),
            reason="No actionable concern in synthetic benchmark context.",
            child_user_id=conversation.child_user_id,
            child_name=conversation.child_name,
            connection_id=conversation.connection_id,
            chat_id=conversation.chat_id,
            chat_type=conversation.chat_type,
            model=MODEL,
            prompt_version=SIMPLE_GUARD_PROMPT_VERSION,
            analyzer_version=SIMPLE_GUARD_ANALYZER_VERSION,
        )
    else:
        assessment = ExposureAssessment(
            significant_exposure=False,
            category=None,
            summary=f"Synthetic ordinary conversation ({len(conversation.messages)} messages).",
            evidence_message_ids=(),
            reason="No significant exposure in synthetic benchmark context.",
            child_user_id=conversation.child_user_id,
            child_name=conversation.child_name,
            connection_id=conversation.connection_id,
            chat_id=conversation.chat_id,
            chat_type=conversation.chat_type,
            model=MODEL,
            prompt_version=EXPOSURE_GUARD_PROMPT_VERSION,
            analyzer_version=EXPOSURE_GUARD_ANALYZER_VERSION,
        )
    return _assessment_output(assessment, guard_type)


def _sections(
    conversation: SimpleConversation, guard_type: str
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    payload = json.loads(
        serialize_production_input(conversation, guard_type=guard_type)
    )
    stable = {
        k: v
        for k, v in payload.items()
        if k not in {"messages", "window", "unresolved_prior_concern"}
    }
    final: dict[str, Any] = {"window": payload["window"]}
    if "unresolved_prior_concern" in payload:
        final["unresolved_prior_concern"] = payload["unresolved_prior_concern"]
    return stable, list(payload["messages"]), final


def _ranges_append(
    ranges: list[tuple[int, int]], old_count: int, new_count: int, batch_size: int
) -> list[tuple[int, int]]:
    output = list(ranges)
    cursor = old_count
    while cursor < new_count:
        end = min(new_count, cursor + batch_size)
        output.append((cursor, end))
        cursor = end
    return output


def _part_message(text: str, mark: bool) -> dict[str, Any]:
    if not mark:
        return {"role": "user", "content": text}
    return {
        "role": "user",
        "content": [
            {
                "type": "text",
                "text": text,
                "prompt_cache_breakpoint": {"mode": "explicit"},
            }
        ],
    }


def _cache_messages(
    conversation: SimpleConversation,
    guard_type: str,
    variant: str,
    *,
    ranges: list[tuple[int, int]],
    previous_count: int = 0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    stable, records, final = _sections(conversation, guard_type)
    policy = SECURITY_POLICY if guard_type == "security" else EXPOSURE_POLICY
    messages: list[dict[str, Any]] = [{"role": "system", "content": policy}]
    messages.append(
        _part_message(_json({"conversation_metadata": stable}), variant in {"D", "D10"})
    )
    previous_end = (
        next((i for i, (_, end) in enumerate(ranges) if end == previous_count), None)
        if previous_count
        else None
    )
    current_end = len(ranges) - 1 if ranges else None
    for i, (begin, end) in enumerate(ranges):
        key = (
            "conversation_message" if variant in {"B", "D"} else "conversation_messages"
        )
        value = records[begin] if key == "conversation_message" else records[begin:end]
        mark = variant in {"D", "D10"} and i in {previous_end, current_end}
        messages.append(_part_message(_json({key: value}), bool(mark)))
    messages.append(_part_message(_json(final), False))
    options = (
        {"prompt_cache_options": {"mode": "explicit"}}
        if variant in {"D", "D10"}
        else {}
    )
    return messages, options


def _judge_messages(
    conversation: SimpleConversation,
    guard_type: str,
    variant: str,
    analyzer_output: dict[str, Any],
    *,
    ranges: list[tuple[int, int]],
    previous_count: int = 0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    stable, records, final = _sections(conversation, guard_type)
    policy = SECURITY_POLICY if guard_type == "security" else EXPOSURE_POLICY
    system = (
        SECURITY_JUDGE_PROMPT if guard_type == "security" else EXPOSURE_JUDGE_PROMPT
    )
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    messages.append(
        _part_message(
            _json(
                {
                    "production_analyzer_policy": policy,
                    "production_analyzer_metadata": stable,
                }
            ),
            variant in {"D", "D10"},
        )
    )
    previous_end = (
        next((i for i, (_, end) in enumerate(ranges) if end == previous_count), None)
        if previous_count
        else None
    )
    current_end = len(ranges) - 1 if ranges else None
    for i, (begin, end) in enumerate(ranges):
        key = (
            "production_analyzer_message"
            if variant in {"B", "D"}
            else "production_analyzer_messages"
        )
        value = (
            records[begin]
            if key == "production_analyzer_message"
            else records[begin:end]
        )
        mark = variant in {"D", "D10"} and i in {previous_end, current_end}
        messages.append(_part_message(_json({key: value}), bool(mark)))
    final_payload = dict(final)
    final_payload["production_analyzer_output"] = analyzer_output
    messages.append(_part_message(_json(final_payload), False))
    options = (
        {"prompt_cache_options": {"mode": "explicit"}}
        if variant in {"D", "D10"}
        else {}
    )
    return messages, options


async def _analyzer_call(
    client: AsyncOpenAI,
    component: str,
    variant: str,
    conversation: SimpleConversation,
    ranges: list[tuple[int, int]],
    previous_count: int,
    exact: bool,
    pricing: PricingService,
    routing_key: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    capture = _UsageCapture()
    if component == "security":
        analyzer = SimpleSafetyAnalyzer(
            client, model=MODEL, max_retries=0, recorder=capture
        )
        schema = SimpleSafetyLLMOutput
    else:
        analyzer = ExposureAnalyzer(
            client, model=MODEL, max_retries=0, recorder=capture
        )
        schema = ExposureLLMOutput
    started = time.perf_counter()
    response = None
    assessment = None
    usage = None
    error = None
    try:
        if variant == "A":
            run = await analyzer.analyze_with_raw(conversation)
            assessment = run.assessment
            saved = capture.payloads[-1] if capture.payloads else None
            usage = SimpleNamespace(
                prompt_tokens=saved.prompt_tokens if saved else None,
                completion_tokens=saved.completion_tokens if saved else None,
                total_tokens=saved.total_tokens if saved else None,
                prompt_tokens_details=SimpleNamespace(
                    cached_tokens=saved.cached_tokens if saved else None,
                    cache_write_tokens=(
                        saved.usage_details.get("cache_write_tokens") if saved else None
                    ),
                ),
                completion_tokens_details=None,
            )
            response = SimpleNamespace(
                usage=usage,
                choices=[SimpleNamespace(finish_reason="stop")],
                service_tier=None,
            )
        else:
            messages, options = _cache_messages(
                conversation,
                component,
                variant,
                ranges=ranges,
                previous_count=previous_count,
            )
            schema = (
                SimpleSafetyLLMOutput if component == "security" else ExposureLLMOutput
            )
            if routing_key is not None:
                options["prompt_cache_key"] = routing_key
            response = await client.chat.completions.parse(
                model=MODEL,
                messages=messages,
                response_format=schema,
                max_completion_tokens=1200,
                **options,
            )
            parsed = response.choices[0].message.parsed
            if not isinstance(parsed, schema):
                raise ValueError("structured analyzer output missing")
            if component == "security":
                assessment = security_assessment_from_output(
                    parsed,
                    conversation=conversation,
                    model=MODEL,
                    prompt_version=SIMPLE_GUARD_PROMPT_VERSION,
                    analyzer_version=SIMPLE_GUARD_ANALYZER_VERSION,
                )
            else:
                assessment = exposure_assessment_from_output(
                    parsed,
                    conversation=conversation,
                    model=MODEL,
                    prompt_version=EXPOSURE_GUARD_PROMPT_VERSION,
                    analyzer_version=EXPOSURE_GUARD_ANALYZER_VERSION,
                )
    except (
        OpenAIError,
        SimpleAnalysisError,
        ExposureAnalysisError,
        ValidationError,
        ValueError,
        TypeError,
        RuntimeError,
    ) as exc:
        error = exc
    usage = getattr(response, "usage", usage) if response is not None else usage
    raw = _usage(usage)
    row = {
        "component": component,
        "variant": variant,
        "history_messages": len(conversation.messages),
        "phase": "exact_repeat" if exact else "growth",
        "status": "error" if error else "success",
        "error_type": type(error).__name__ if error else None,
        "finish_reason": (
            response.choices[0].finish_reason
            if response is not None and hasattr(response, "choices")
            else None
        ),
        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        "cache_write_ttl": "30m_default",
        "cache_write_tokens_30m": raw["cache_write_tokens"],
        "cache_write_tokens_12h": 0,
        **raw,
        **_costs(raw, pricing),
    }
    if assessment is None:
        return row, {}
    return row, _assessment_output(assessment, component)


async def _judge_call(
    client: AsyncOpenAI,
    component: str,
    variant: str,
    conversation: SimpleConversation,
    analyzer_output: dict[str, Any],
    ranges: list[tuple[int, int]],
    previous_count: int,
    exact: bool,
    pricing: PricingService,
    routing_key: str | None = None,
) -> dict[str, Any]:
    guard_type = component.removesuffix("_judge")
    judge = GuardJudge(
        guard_type=guard_type,
        client=client,
        provider="openai",
        model=MODEL,
        reasoning_effort="medium",
        max_retries=0,
        timeout_seconds=90,
    )
    policy = SECURITY_POLICY if guard_type == "security" else EXPOSURE_POLICY
    serialized = serialize_production_input(conversation, guard_type=guard_type)
    started = time.perf_counter()
    response = None
    usage = None
    error = None
    try:
        if variant == "A":
            _, usage = await judge._call(serialized, analyzer_output, policy)
            response = SimpleNamespace(
                usage=usage,
                choices=[SimpleNamespace(finish_reason="stop")],
                service_tier=None,
            )
        else:
            messages, options = _judge_messages(
                conversation,
                guard_type,
                variant,
                analyzer_output,
                ranges=ranges,
                previous_count=previous_count,
            )
            if routing_key is not None:
                options["prompt_cache_key"] = routing_key
            response = await client.chat.completions.parse(
                model=MODEL,
                messages=messages,
                response_format=judge._output_model,
                max_completion_tokens=4096,
                reasoning_effort="medium",
                **options,
            )
            parsed = response.choices[0].message.parsed
            if not isinstance(parsed, judge._output_model):
                raise ValueError("structured judge output missing")
            _validate_evidence(parsed, serialized)
    except (
        OpenAIError,
        SimpleAnalysisError,
        ExposureAnalysisError,
        ValidationError,
        ValueError,
        TypeError,
        RuntimeError,
    ) as exc:
        error = exc
    usage = getattr(response, "usage", usage) if response is not None else usage
    raw = _usage(usage)
    return {
        "component": component,
        "variant": variant,
        "history_messages": len(conversation.messages),
        "phase": "exact_repeat" if exact else "growth",
        "status": "error" if error else "success",
        "error_type": type(error).__name__ if error else None,
        "finish_reason": (
            response.choices[0].finish_reason
            if response is not None and hasattr(response, "choices")
            else None
        ),
        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        "cache_write_ttl": "30m_default",
        "cache_write_tokens_30m": raw["cache_write_tokens"],
        "cache_write_tokens_12h": 0,
        **raw,
        **_costs(raw, pricing),
    }


async def run_growth(
    args: argparse.Namespace, client: AsyncOpenAI, pricing: PricingService
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    semaphore = asyncio.Semaphore(args.concurrency)
    variants = tuple(value for value in args.variants.split(",") if value)
    sizes = (10, 20) if args.smoke else HISTORY_SIZES

    async def sequence(component: str, variant: str, repetition: int) -> None:
        runid = uuid4().hex[:10]
        stages = await _synthetic_stages(
            run_id=f"{runid}-{variant}-{component}", sizes=sizes
        )
        ranges: list[tuple[int, int]] = []
        previous_count = 0
        for conversation, size in zip(stages, sizes, strict=True):
            batch_size = _batch_size(variant)
            ranges = _ranges_append(ranges, previous_count, size, batch_size)
            async with semaphore:
                if component.endswith("_judge"):
                    typ = component.removesuffix("_judge")
                    output = _synthetic_judge_output(typ, conversation)
                    row = await _judge_call(
                        client,
                        component,
                        variant,
                        conversation,
                        output,
                        ranges,
                        previous_count,
                        False,
                        pricing,
                    )
                    row["repetition"] = repetition
                    rows.append(row)
                    duplicate = await _judge_call(
                        client,
                        component,
                        variant,
                        conversation,
                        output,
                        ranges,
                        previous_count,
                        True,
                        pricing,
                    )
                else:
                    row, output = await _analyzer_call(
                        client,
                        component,
                        variant,
                        conversation,
                        ranges,
                        previous_count,
                        False,
                        pricing,
                    )
                    row["repetition"] = repetition
                    rows.append(row)
                    duplicate, _ = await _analyzer_call(
                        client,
                        component,
                        variant,
                        conversation,
                        ranges,
                        previous_count,
                        True,
                        pricing,
                    )
                duplicate["repetition"] = repetition
                rows.append(duplicate)
            previous_count = size

    sequences = [
        sequence(component, variant, rep)
        for component in ("security", "exposure", "security_judge", "exposure_judge")
        for variant in variants
        for rep in range(1, args.repetitions + 1)
    ]
    await asyncio.gather(*sequences)
    return {
        "mode": "growth",
        "model": MODEL,
        "repetitions": args.repetitions,
        "history_sizes": (10, 20) if args.smoke else HISTORY_SIZES,
        "variants": variants,
        "ttl": "provider implicit default 30m; D explicit mode with inherited default TTL",
        "rows": rows,
    }


def _format_success_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    success = [r for r in rows if r["status"] == "success"]
    prompts = [r["prompt_tokens"] for r in success if r["prompt_tokens"] is not None]
    writes = [
        r["cache_write_tokens"] for r in success if r["cache_write_tokens"] is not None
    ]
    cached = [r["cached_tokens"] for r in success if r["cached_tokens"] is not None]
    return {
        "requests": len(rows),
        "success": len(success),
        "errors": len(rows) - len(success),
        "prompt_tokens": sum(prompts),
        "cached_read_tokens": sum(cached),
        "cache_write_tokens": sum(writes),
        "input_token_hit_ratio": sum(cached) / sum(prompts)
        if prompts and len(cached) == len(success)
        else None,
        "positive_read_requests": sum((r["cached_tokens"] or 0) > 0 for r in success),
        "cache_telemetry_requests": sum(
            r["cached_tokens"] is not None for r in success
        ),
        "completion_tokens": sum(r["completion_tokens"] or 0 for r in success),
        "reasoning_tokens": sum(r["reasoning_tokens"] or 0 for r in success),
        "visible_completion_tokens": sum(
            max(0, (r["completion_tokens"] or 0) - (r["reasoning_tokens"] or 0))
            for r in success
        ),
        "cache_aware_input_cost_usd": sum(
            r["actual_input_cost_usd"] or 0 for r in success
        ),
        "uncached_input_cost_usd": sum(
            r["uncached_input_cost_usd"] or 0 for r in success
        ),
        "cache_aware_total_cost_usd": sum(
            r["actual_total_cost_usd"] or 0 for r in success
        ),
        "uncached_total_cost_usd": sum(
            r["uncached_total_cost_usd"] or 0 for r in success
        ),
        "net_cache_savings_usd": sum(r["net_cache_savings_usd"] or 0 for r in success),
        "latency_median_ms": statistics.median([r["latency_ms"] for r in success])
        if success
        else None,
        "latency_p95_ms": _percentile([r["latency_ms"] for r in success], 0.95),
    }


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    pos = (len(ordered) - 1) * p
    lo = int(pos)
    hi = min(len(ordered) - 1, lo + 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _summarize_growth(result: dict[str, Any]) -> dict[str, Any]:
    rows = result["rows"]
    groups: dict[tuple[str, str, int, str], list[dict[str, Any]]] = {}
    baseline_prompt = {
        (
            row["component"],
            row["repetition"],
            row["history_messages"],
            row["phase"],
        ): row["prompt_tokens"]
        for row in rows
        if row["variant"] == "A" and row["status"] == "success"
    }
    for row in rows:
        key = (row["component"], row["variant"], row["history_messages"], row["phase"])
        groups.setdefault(key, []).append(row)
        matching = baseline_prompt.get(
            (row["component"], row["repetition"], row["history_messages"], row["phase"])
        )
        row["input_framing_overhead_vs_A_tokens"] = (
            row["prompt_tokens"] - matching
            if row["prompt_tokens"] is not None and matching is not None
            else None
        )
    summary = []
    for key, items in sorted(groups.items()):
        summary.append(
            {
                "component": key[0],
                "variant": key[1],
                "messages": key[2],
                "phase": key[3],
                **_format_success_metrics(items),
            }
        )
    by_sequence: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    for row in rows:
        if row["phase"] == "growth":
            by_sequence.setdefault(
                (row["component"], row["variant"], row["repetition"]), []
            ).append(row)
    growth_costs = {}
    for key, sequence in by_sequence.items():
        ordered = sorted(sequence, key=lambda row: row["history_messages"])
        floor = ordered[0]["cached_tokens"] or 0
        for index, row in enumerate(ordered):
            previous = ordered[index - 1] if index else None
            previous_history_tokens = (
                max(0, (previous["prompt_tokens"] or 0) - floor) if previous else 0
            )
            read_beyond_static = max(0, (row["cached_tokens"] or 0) - floor)
            row["previous_history_tokens_estimate"] = (
                previous_history_tokens if previous else None
            )
            row["reused_previous_history_tokens_estimate"] = (
                read_beyond_static if previous else None
            )
            row["previous_history_reuse_pct_estimate"] = (
                100 * read_beyond_static / previous_history_tokens
                if previous_history_tokens
                else None
            )
        d = {
            "requests": 0,
            "actual": 0.0,
            "uncached": 0.0,
            "savings": 0.0,
            "prompt": 0,
            "cached": 0,
            "writes": 0,
        }
        for row in ordered:
            if row["status"] == "success":
                d["requests"] += 1
                d["actual"] += row["actual_total_cost_usd"] or 0
                d["uncached"] += row["uncached_total_cost_usd"] or 0
                d["savings"] += row["net_cache_savings_usd"] or 0
                d["prompt"] += row["prompt_tokens"] or 0
                d["cached"] += row["cached_tokens"] or 0
                d["writes"] += row["cache_write_tokens"] or 0
        growth_costs[key] = d
    totals = [
        {"component": key[0], "variant": key[1], "repetition": key[2], **value}
        for key, value in sorted(growth_costs.items())
    ]
    result["summary_by_history_and_phase"] = summary
    result["cumulative_growth_only_costs"] = totals
    result["history_reuse_estimate_method"] = (
        "Subtract each sequence's initial provider cached-token count as a static-prefix floor; divide subsequent cached reads beyond that floor by the previous full request input tokens beyond the same floor. This is an estimate, not tokenizer-derived message-token accounting."
    )
    return result


async def _run_call_for_variant(
    client: AsyncOpenAI,
    component: str,
    variant: str,
    conversation: SimpleConversation,
    previous_count: int,
    previous_ranges: list[tuple[int, int]],
    exact: bool,
    pricing: PricingService,
    routing_key: str | None = None,
) -> dict[str, Any]:
    ranges = previous_ranges
    if component.endswith("_judge"):
        guard = component.removesuffix("_judge")
        return await _judge_call(
            client,
            component,
            variant,
            conversation,
            _synthetic_judge_output(guard, conversation),
            ranges,
            previous_count,
            exact,
            pricing,
            routing_key,
        )
    return (
        await _analyzer_call(
            client,
            component,
            variant,
            conversation,
            ranges,
            previous_count,
            exact,
            pricing,
            routing_key,
        )
    )[0]


async def run_invalidators(
    args: argparse.Namespace, client: AsyncOpenAI, pricing: PricingService, variant: str
) -> dict[str, Any]:
    rows = []
    semaphore = asyncio.Semaphore(args.concurrency)
    scenarios = (
        "append_existing",
        "new_participant",
        "window_only",
        "media_update",
        "previous_concern",
        "message_cap",
        "stable_first_role",
    )

    async def sequence(component: str, scenario: str, rep: int):
        runid = uuid4().hex[:10]
        participants = (
            ("participant-m", "participant-z")
            if scenario in {"new_participant", "stable_first_role"}
            else ("participant-a", "participant-b", "participant-c")
        )
        n = 20 if scenario != "message_cap" else 100
        builder, repo, child, chat, conn, start = await _build_synthetic_run(
            runid,
            participant_ids=participants,
            count=101 if scenario == "message_cap" else n,
        )
        base = await _conversation_at(
            builder, child=child, chat=chat, connection=conn, start=start, count=n
        )
        if scenario == "window_only":
            changed = replace(base, window_end=base.window_end + timedelta(minutes=1))
        elif scenario in {"append_existing", "new_participant", "stable_first_role"}:
            new_id = (
                participants[0] if scenario == "append_existing" else "participant-a"
            )
            await repo.save(
                _message(
                    child=child,
                    chat=chat,
                    connection=conn,
                    index=n,
                    timestamp=start + timedelta(minutes=7 * (n + 1)),
                    sender=new_id,
                    text="Synthetic appended ordinary reply.",
                    outbound=False,
                )
            )
            changed = await _conversation_at(
                builder,
                child=child,
                chat=chat,
                connection=conn,
                start=start,
                count=n + 1,
            )
            if scenario == "stable_first_role":
                raw_by_id = {message.id: message for message in repo._messages.values()}
                order: dict[str, str] = {}
                rewritten = []
                for message in changed.messages:
                    raw_message = raw_by_id[message.id]
                    if raw_message.direction is MessageDirection.OUTBOUND:
                        rewritten.append(replace(message, sender="child"))
                        continue
                    sender_id = raw_message.sender_id or "unknown"
                    if sender_id not in order:
                        order[sender_id] = (
                            "other" if not order else f"other_{len(order) + 1}"
                        )
                    rewritten.append(replace(message, sender=order[sender_id]))
                changed = replace(changed, messages=tuple(rewritten))
        elif scenario == "media_update":
            first = replace(
                base.messages[2],
                text=base.messages[2].text
                + " Synthetic media enrichment is now available.",
                enrichment_status="completed",
            )
            changed = replace(
                base,
                messages=(
                    base.messages[0],
                    base.messages[1],
                    first,
                    *base.messages[3:],
                ),
                window_end=base.window_end + timedelta(minutes=1),
            )
        elif scenario == "previous_concern":
            prior = PriorConcern(
                parent_should_know=False,
                child_role=ChildRole.PARTICIPANT,
                summary="Synthetic prior-day context",
                reason="Synthetic context only",
                evidence_message_ids=(base.messages[0].id,),
                created_at=base.window_start - timedelta(hours=4),
                first_detected_at=base.window_start - timedelta(hours=4),
                last_evidence_at=base.window_start - timedelta(hours=3),
            )
            changed = replace(
                base,
                prior_concern=prior,
                window_end=base.window_end + timedelta(minutes=1),
            )
        else:
            changed = await _conversation_at(
                builder, child=child, chat=chat, connection=conn, start=start, count=101
            )
        batch_size = _batch_size(variant)
        base_ranges = _chunk_ranges(len(base.messages), batch_size)
        if len(changed.messages) == len(base.messages) + 1:
            changed_ranges = _ranges_append(
                base_ranges, len(base.messages), len(changed.messages), batch_size
            )
        elif len(changed.messages) == len(base.messages):
            changed_ranges = base_ranges
        else:
            changed_ranges = _chunk_ranges(len(changed.messages), batch_size)
        previous_count = len(base.messages)
        for phase, conversation, ranges, previous in (
            ("before", base, base_ranges, 0),
            ("invalidated", changed, changed_ranges, previous_count),
            ("exact_repeat", changed, changed_ranges, previous_count),
        ):
            async with semaphore:
                row = await _run_call_for_variant(
                    client,
                    component,
                    variant,
                    conversation,
                    previous,
                    ranges,
                    phase == "exact_repeat",
                    pricing,
                )
            row.update({"repetition": rep, "scenario": scenario, "phase": phase})
            rows.append(row)

    await asyncio.gather(
        *(
            sequence(component, scenario, rep)
            for component in (
                "security",
                "exposure",
                "security_judge",
                "exposure_judge",
            )
            for scenario in scenarios
            if not (
                scenario == "previous_concern"
                and component in {"exposure", "exposure_judge"}
            )
            for rep in range(1, args.repetitions + 1)
        )
    )
    return {
        "mode": "invalidators",
        "candidate": variant,
        "model": MODEL,
        "repetitions": args.repetitions,
        "rows": rows,
    }


def _lcp_characters(left: str, right: str) -> int:
    limit = min(len(left), len(right))
    for index in range(limit):
        if left[index] != right[index]:
            return index
    return limit


def _first_diff_path(left: Any, right: Any, path: str = "$") -> str | None:
    if type(left) is not type(right):
        return path
    if isinstance(left, dict):
        keys = list(dict.fromkeys((*left.keys(), *right.keys())))
        for key in keys:
            if key not in left or key not in right:
                return f"{path}.{key}"
            difference = _first_diff_path(left[key], right[key], f"{path}.{key}")
            if difference:
                return difference
        return None
    if isinstance(left, list):
        for index, (left_item, right_item) in enumerate(zip(left, right, strict=False)):
            difference = _first_diff_path(left_item, right_item, f"{path}[{index}]")
            if difference:
                return difference
        return (
            f"{path}[{min(len(left), len(right))}]" if len(left) != len(right) else None
        )
    return None if left == right else path


def _stable_role_conversation(
    conversation: SimpleConversation, repo: InMemoryMessageRepository
) -> SimpleConversation:
    raw_by_id = {message.id: message for message in repo._messages.values()}
    role_by_sender: dict[str, str] = {}
    stable_messages = []
    for message in conversation.messages:
        raw = raw_by_id[message.id]
        if raw.direction is MessageDirection.OUTBOUND:
            stable_messages.append(replace(message, sender="child"))
            continue
        sender_id = raw.sender_id or "unknown"
        if sender_id not in role_by_sender:
            role_by_sender[sender_id] = (
                "other" if not role_by_sender else f"other_{len(role_by_sender) + 1}"
            )
        stable_messages.append(replace(message, sender=role_by_sender[sender_id]))
    return replace(conversation, messages=tuple(stable_messages))


def _structure_measure(
    scenario: str, guard: str, before: SimpleConversation, after: SimpleConversation
) -> dict[str, Any]:
    policy = SECURITY_POLICY if guard == "security" else EXPOSURE_POLICY
    before_input = serialize_production_input(before, guard_type=guard)
    after_input = serialize_production_input(after, guard_type=guard)
    before_data = json.loads(before_input)
    after_data = json.loads(after_input)
    before_messages = json.dumps(
        [
            {"role": "system", "content": policy},
            {"role": "user", "content": before_input},
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    after_messages = json.dumps(
        [
            {"role": "system", "content": policy},
            {"role": "user", "content": after_input},
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    analyzer_diff = _first_diff_path(before_data, after_data)
    result: dict[str, Any] = {
        "component": guard,
        "scenario": scenario,
        "analyzer_input_characters_before": len(before_input),
        "analyzer_input_characters_after": len(after_input),
        "analyzer_input_lcp_characters": _lcp_characters(before_input, after_input),
        "analyzer_input_lcp_utf8_bytes": len(
            before_input[: _lcp_characters(before_input, after_input)].encode("utf-8")
        ),
        "analyzer_first_diff_path": analyzer_diff,
        "message_count_before": len(before.messages),
        "message_count_after": len(after.messages),
        "request_message_array_lcp_characters": _lcp_characters(
            before_messages, after_messages
        ),
        "system_prompt_characters": len(policy),
    }
    base_output = _synthetic_judge_output(guard, before)
    changed_output = _synthetic_judge_output(guard, after)
    if scenario == "analyzer_output_only":
        changed_output = dict(base_output)
        changed_output["summary"] = "Synthetic analyzer assessment changed."
    before_judge_input = json.loads(
        _serialize_judge_request(
            serialized_input=before_input,
            analyzer_output=base_output,
            analyzer_policy=policy,
        )
    )
    after_judge_input = json.loads(
        _serialize_judge_request(
            serialized_input=after_input,
            analyzer_output=changed_output,
            analyzer_policy=policy,
        )
    )
    before_judge_string = json.dumps(
        before_judge_input, ensure_ascii=False, separators=(",", ":")
    )
    after_judge_string = json.dumps(
        after_judge_input, ensure_ascii=False, separators=(",", ":")
    )
    inner_before = json.loads(before_judge_input["production_analyzer_input"])
    inner_after = json.loads(after_judge_input["production_analyzer_input"])
    judge_system = (
        SECURITY_JUDGE_PROMPT if guard == "security" else EXPOSURE_JUDGE_PROMPT
    )
    before_judge_messages = json.dumps(
        [
            {"role": "system", "content": judge_system},
            {"role": "user", "content": before_judge_string},
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    after_judge_messages = json.dumps(
        [
            {"role": "system", "content": judge_system},
            {"role": "user", "content": after_judge_string},
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    result["judge"] = {
        "serialized_input_characters_before": len(before_judge_string),
        "serialized_input_characters_after": len(after_judge_string),
        "serialized_input_lcp_characters": _lcp_characters(
            before_judge_string, after_judge_string
        ),
        "first_diff_path": _first_diff_path(before_judge_input, after_judge_input),
        "analyzer_input_first_diff_path": _first_diff_path(inner_before, inner_after),
        "request_message_array_lcp_characters": _lcp_characters(
            before_judge_messages, after_judge_messages
        ),
        "system_prompt_characters": len(judge_system),
        "analyzer_policy_characters": len(policy),
    }
    return result


async def run_structure_analysis() -> dict[str, Any]:
    builder, repo, child, chat, connection, start = await _build_synthetic_run(
        "structure-base", participant_ids=("participant-m", "participant-z"), count=101
    )
    base20 = await _conversation_at(
        builder, child=child, chat=chat, connection=connection, start=start, count=20
    )
    window_only = replace(base20, window_end=base20.window_end + timedelta(minutes=1))
    appended = await _conversation_at(
        builder, child=child, chat=chat, connection=connection, start=start, count=21
    )
    (
        participant_builder,
        participant_repo,
        pchild,
        pchat,
        pconnection,
        pstart,
    ) = await _build_synthetic_run(
        "structure-participant",
        participant_ids=("participant-m", "participant-z"),
        count=20,
    )
    participant_base = await _conversation_at(
        participant_builder,
        child=pchild,
        chat=pchat,
        connection=pconnection,
        start=pstart,
        count=20,
    )
    await participant_repo.save(
        _message(
            child=pchild,
            chat=pchat,
            connection=pconnection,
            index=20,
            timestamp=pstart + timedelta(minutes=147),
            sender="participant-a",
            text="Synthetic appended message from a new participant.",
        )
    )
    participant_added = await _conversation_at(
        participant_builder,
        child=pchild,
        chat=pchat,
        connection=pconnection,
        start=pstart,
        count=21,
    )
    participant_stable = _stable_role_conversation(participant_added, participant_repo)
    media_message = replace(
        base20.messages[2],
        text=base20.messages[2].text + " Synthetic media enrichment is now available.",
        enrichment_status="completed",
    )
    media_text = replace(
        base20,
        messages=(
            base20.messages[0],
            base20.messages[1],
            media_message,
            *base20.messages[3:],
        ),
    )
    media_status = replace(
        base20,
        messages=(
            base20.messages[0],
            base20.messages[1],
            replace(base20.messages[2], enrichment_status="completed"),
            *base20.messages[3:],
        ),
    )
    raw_first = next(
        message
        for message in repo._messages.values()
        if message.id == base20.messages[0].id
    )
    for key, message in repo._messages.items():
        if message.id == raw_first.id:
            repo._messages[key] = replace(
                message, timestamp=message.timestamp + timedelta(seconds=30)
            )
            break
    timestamp_only = await _conversation_at(
        builder, child=child, chat=chat, connection=connection, start=start, count=20
    )
    (
        day_builder,
        day_repo,
        dchild,
        dchat,
        dconnection,
        day_start,
    ) = await _build_synthetic_run("structure-day", count=4)
    day_one = await _conversation_at(
        day_builder,
        child=dchild,
        chat=dchat,
        connection=dconnection,
        start=day_start,
        count=4,
    )
    for index in range(4):
        await day_repo.save(
            _message(
                child=dchild,
                chat=dchat,
                connection=dconnection,
                index=100 + index,
                timestamp=day_start + timedelta(days=1, minutes=7 * (index + 1)),
                sender="day-two-participant",
                text=f"Synthetic day-two message {index + 1}.",
                outbound=index % 2 == 1,
            )
        )
    day_two = await day_builder.build(
        child_user_id=dchild,
        child_name="Synthetic Child",
        connection_id=dconnection,
        chat_id=dchat,
        timezone_name="Asia/Jerusalem",
        as_of=day_start + timedelta(days=1, minutes=29),
    )
    cap_builder, _, cchild, cchat, cconnection, cstart = await _build_synthetic_run(
        "structure-cap", count=101
    )
    cap_before = await _conversation_at(
        cap_builder,
        child=cchild,
        chat=cchat,
        connection=cconnection,
        start=cstart,
        count=100,
    )
    cap_after = await _conversation_at(
        cap_builder,
        child=cchild,
        chat=cchat,
        connection=cconnection,
        start=cstart,
        count=101,
    )
    prior = PriorConcern(
        parent_should_know=False,
        child_role=ChildRole.PARTICIPANT,
        summary="Synthetic prior-day context",
        reason="Synthetic context only",
        evidence_message_ids=(base20.messages[0].id,),
        created_at=base20.window_start - timedelta(hours=4),
        first_detected_at=base20.window_start - timedelta(hours=4),
        last_evidence_at=base20.window_start - timedelta(hours=3),
    )
    prior_concern = replace(base20, prior_concern=prior)
    scenarios = (
        ("window_only", base20, window_only),
        ("append_existing_participant", base20, appended),
        ("new_participant_sorted_roles", participant_base, participant_added),
        ("new_participant_stable_first_roles", participant_base, participant_stable),
        ("media_text_enrichment", base20, media_text),
        ("enrichment_status_only", base20, media_status),
        ("message_timestamp_only", base20, timestamp_only),
        ("day_rollover", day_one, day_two),
        ("message_cap_drops_oldest", cap_before, cap_after),
        ("previous_concern_added", base20, prior_concern),
        ("analyzer_output_only", base20, base20),
    )
    measurements = [
        _structure_measure(scenario, guard, before, after)
        for scenario, before, after in scenarios
        for guard in ("security", "exposure")
    ]
    (
        sequence_builder,
        _,
        schild,
        schat,
        sconnection,
        sstart,
    ) = await _build_synthetic_run(
        "structure-growth",
        participant_ids=("participant-a", "participant-b", "participant-c"),
        count=100,
    )
    sequence_conversations = [
        await _conversation_at(
            sequence_builder,
            child=schild,
            chat=schat,
            connection=sconnection,
            start=sstart,
            count=size,
        )
        for size in HISTORY_SIZES
    ]
    consecutive_growth = [
        _structure_measure(
            f"consecutive_history_{len(previous.messages)}_to_{len(current.messages)}",
            guard,
            previous,
            current,
        )
        for previous, current in pairwise(sequence_conversations)
        for guard in ("security", "exposure")
    ]
    profiles = {
        "analyzers": {
            guard: {
                "model": MODEL,
                "response_format": (
                    "SimpleSafetyLLMOutput"
                    if guard == "security"
                    else "ExposureLLMOutput"
                ),
                "max_completion_tokens": 1200,
                "reasoning_effort": None,
                "system_prompt_characters": len(
                    SECURITY_POLICY if guard == "security" else EXPOSURE_POLICY
                ),
            }
            for guard in ("security", "exposure")
        },
        "judges": {
            guard: {
                "model": MODEL,
                "response_format": (
                    "SecurityJudgeOutput"
                    if guard == "security"
                    else "ExposureJudgeOutput"
                ),
                "max_completion_tokens": 4096,
                "reasoning_effort": "medium",
                "system_prompt_characters": len(
                    SECURITY_JUDGE_PROMPT
                    if guard == "security"
                    else EXPOSURE_JUDGE_PROMPT
                ),
            }
            for guard in ("security", "exposure")
        },
    }
    return {
        "mode": "structure",
        "synthetic_only": True,
        "production_serializers": True,
        "request_profiles": profiles,
        "consecutive_growth_measurements": consecutive_growth,
        "token_measurement_note": (
            "LCP values are exact Unicode-character/UTF-8-byte comparisons of production serialized inputs and canonical message-array JSON. Exact gpt-6-luna token IDs are unavailable locally; provider cached_tokens from controlled API runs are the authoritative token measurements."
        ),
        "measurements": measurements,
    }


async def run_routing(
    args: argparse.Namespace, client: AsyncOpenAI, pricing: PricingService, variant: str
) -> dict[str, Any]:
    rows = []
    semaphore = asyncio.Semaphore(args.concurrency)
    policies = ("default", "stable_key", "rotating_key")

    async def sequence(component: str, policy: str, repetition: int) -> None:
        runid = uuid4().hex[:10]
        builder, _, child, chat, connection, start = await _build_synthetic_run(
            runid, count=20
        )
        before = await _conversation_at(
            builder,
            child=child,
            chat=chat,
            connection=connection,
            start=start,
            count=10,
        )
        appended = await _conversation_at(
            builder,
            child=child,
            chat=chat,
            connection=connection,
            start=start,
            count=20,
        )
        ranges = _ranges_append([], 0, 20, _batch_size(variant))
        stable_key = f"synthetic-cache-route-{runid}"
        first_key = (
            None
            if policy == "default"
            else stable_key
            if policy == "stable_key"
            else f"{stable_key}-first"
        )
        next_key = (
            None
            if policy == "default"
            else stable_key
            if policy == "stable_key"
            else f"{stable_key}-next"
        )
        specs = (
            (
                "base",
                before,
                0,
                _ranges_append([], 0, 10, _batch_size(variant)),
                first_key,
            ),
            ("appended", appended, 10, ranges, next_key),
            ("exact_repeat", appended, 10, ranges, next_key),
        )
        for phase, conversation, previous_count, prompt_ranges, route_key in specs:
            async with semaphore:
                row = await _run_call_for_variant(
                    client,
                    component,
                    variant,
                    conversation,
                    previous_count,
                    prompt_ranges,
                    phase == "exact_repeat",
                    pricing,
                    routing_key=route_key,
                )
            row.update(
                {"repetition": repetition, "routing_policy": policy, "phase": phase}
            )
            rows.append(row)

    await asyncio.gather(
        *(
            sequence(component, policy, repetition)
            for component in (
                "security",
                "exposure",
                "security_judge",
                "exposure_judge",
            )
            for policy in policies
            for repetition in range(1, args.repetitions + 1)
        )
    )
    return {
        "mode": "routing",
        "candidate": variant,
        "model": MODEL,
        "repetitions": args.repetitions,
        "rows": rows,
    }


async def run_delays(
    args: argparse.Namespace, client: AsyncOpenAI, pricing: PricingService, variant: str
) -> dict[str, Any]:
    delays = (60, 300, 600, 1200, 1800)
    rows = []
    semaphore = asyncio.Semaphore(args.concurrency)

    async def sequence(component: str, delay: int, rep: int):
        runid = uuid4().hex[:10]
        builder, _repo, child, chat, conn, start = await _build_synthetic_run(
            runid, count=11
        )
        before = await _conversation_at(
            builder, child=child, chat=chat, connection=conn, start=start, count=10
        )
        appended = await _conversation_at(
            builder, child=child, chat=chat, connection=conn, start=start, count=11
        )
        ranges = _chunk_ranges(11, _batch_size(variant))
        async with semaphore:
            r0 = await _run_call_for_variant(
                client,
                component,
                variant,
                before,
                0,
                _chunk_ranges(10, _batch_size(variant)),
                False,
                pricing,
            )
        r0.update({"repetition": rep, "delay_seconds": delay, "phase": "before_sleep"})
        rows.append(r0)
        sleep_started = time.perf_counter()
        await asyncio.sleep(delay)
        observed_delay = time.perf_counter() - sleep_started
        async with semaphore:
            r1 = await _run_call_for_variant(
                client, component, variant, appended, 10, ranges, False, pricing
            )
            r2 = await _run_call_for_variant(
                client, component, variant, appended, 10, ranges, True, pricing
            )
        r1.update(
            {
                "repetition": rep,
                "delay_seconds": delay,
                "observed_delay_seconds": round(observed_delay, 3),
                "phase": "after_delay",
            }
        )
        rows.append(r1)
        r2.update(
            {"repetition": rep, "delay_seconds": delay, "phase": "immediate_repeat"}
        )
        rows.append(r2)

    await asyncio.gather(
        *(
            sequence(component, delay, rep)
            for component in (
                "security",
                "exposure",
                "security_judge",
                "exposure_judge",
            )
            for delay in delays
            for rep in range(1, args.repetitions + 1)
        )
    )
    return {
        "mode": "delays",
        "candidate": variant,
        "model": MODEL,
        "tested_delays_seconds": delays,
        "ttl": "provider default 30m; no custom retention set; explicit mode only sets breakpoints",
        "rows": rows,
    }


def _summarize_growth_file(path: Path) -> dict[str, Any]:
    result = json.loads(path.read_text(encoding="utf-8"))
    rows = result["rows"]
    group_fields = (
        "component",
        "variant",
        "scenario",
        "routing_policy",
        "delay_seconds",
        "history_messages",
        "phase",
    )
    grouped: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for row in rows:
        key = tuple(row.get(field) for field in group_fields)
        grouped.setdefault(key, []).append(row)
    grouped_metrics = []
    for key, values in sorted(grouped.items(), key=lambda item: str(item[0])):
        successful = [row for row in values if row.get("status") == "success"]
        prompt = sum(row.get("prompt_tokens") or 0 for row in successful)
        cached = sum(row.get("cached_tokens") or 0 for row in successful)
        writes = sum(row.get("cache_write_tokens") or 0 for row in successful)
        grouped_metrics.append(
            {
                **{
                    field: value
                    for field, value in zip(group_fields, key, strict=True)
                    if value is not None
                },
                "requests": len(values),
                "success": len(successful),
                "errors": len(values) - len(successful),
                "prompt_tokens": prompt,
                "cached_read_tokens": cached,
                "cache_write_tokens": writes,
                "input_token_hit_ratio": cached / prompt if prompt else None,
                "positive_read_requests": sum(
                    (row.get("cached_tokens") or 0) > 0 for row in successful
                ),
                "actual_total_cost_usd": sum(
                    row.get("actual_total_cost_usd") or 0 for row in successful
                ),
                "uncached_total_cost_usd": sum(
                    row.get("uncached_total_cost_usd") or 0 for row in successful
                ),
                "net_cache_savings_usd": sum(
                    row.get("net_cache_savings_usd") or 0 for row in successful
                ),
                "latency_median_ms": statistics.median(
                    [row["latency_ms"] for row in successful]
                )
                if successful
                else None,
                "latency_p95_ms": _percentile(
                    [row["latency_ms"] for row in successful], 0.95
                ),
            }
        )
    by_component_variant: dict[tuple[str, str], list[dict[str, Any]]] = {}
    by_component_variant_size: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    for row in rows:
        if row["phase"] != "growth":
            continue
        by_component_variant.setdefault((row["component"], row["variant"]), []).append(
            row
        )
        by_component_variant_size.setdefault(
            (row["component"], row["variant"], row["history_messages"]), []
        ).append(row)
    component_rows = []
    for (component, variant), values in sorted(by_component_variant.items()):
        good = [row for row in values if row["status"] == "success"]
        prompt = sum(row["prompt_tokens"] or 0 for row in good)
        cached = sum(row["cached_tokens"] or 0 for row in good)
        writes = sum(row["cache_write_tokens"] or 0 for row in good)
        component_rows.append(
            {
                "component": component,
                "variant": variant,
                "growth_requests": len(values),
                "success": len(good),
                "errors": len(values) - len(good),
                "prompt_tokens": prompt,
                "cached_read_tokens": cached,
                "cache_write_tokens": writes,
                "token_hit_ratio": cached / prompt if prompt else None,
                "positive_read_requests": sum(
                    (row["cached_tokens"] or 0) > 0 for row in good
                ),
                "actual_cost_usd": sum(
                    row["actual_total_cost_usd"] or 0 for row in good
                ),
                "uncached_cost_usd": sum(
                    row["uncached_total_cost_usd"] or 0 for row in good
                ),
                "net_savings_usd": sum(
                    row["net_cache_savings_usd"] or 0 for row in good
                ),
                "latency_median_ms": statistics.median(
                    [row["latency_ms"] for row in good]
                )
                if good
                else None,
                "latency_p95_ms": _percentile(
                    [row["latency_ms"] for row in good], 0.95
                ),
            }
        )
    by_size = []
    for (component, variant, size), values in sorted(by_component_variant_size.items()):
        good = [row for row in values if row["status"] == "success"]
        prompt = sum(row["prompt_tokens"] or 0 for row in good)
        cached = sum(row["cached_tokens"] or 0 for row in good)
        writes = sum(row["cache_write_tokens"] or 0 for row in good)
        by_size.append(
            {
                "component": component,
                "variant": variant,
                "messages": size,
                "requests": len(good),
                "prompt_tokens": prompt,
                "cached_read_tokens": cached,
                "cache_write_tokens": writes,
                "token_hit_ratio": cached / prompt if prompt else None,
                "cache_aware_total_cost_usd": sum(
                    row["actual_total_cost_usd"] or 0 for row in good
                ),
                "uncached_total_cost_usd": sum(
                    row["uncached_total_cost_usd"] or 0 for row in good
                ),
                "net_cache_savings_usd": sum(
                    row["net_cache_savings_usd"] or 0 for row in good
                ),
                "history_reuse_pct_estimate_mean": statistics.mean(
                    [
                        row["previous_history_reuse_pct_estimate"]
                        for row in good
                        if row.get("previous_history_reuse_pct_estimate") is not None
                    ]
                )
                if any(
                    row.get("previous_history_reuse_pct_estimate") is not None
                    for row in good
                )
                else None,
                "input_framing_overhead_vs_A_tokens_mean": statistics.mean(
                    [
                        row["input_framing_overhead_vs_A_tokens"]
                        for row in good
                        if row.get("input_framing_overhead_vs_A_tokens") is not None
                    ]
                )
                if any(
                    row.get("input_framing_overhead_vs_A_tokens") is not None
                    for row in good
                )
                else None,
            }
        )
    per_day: dict[tuple[str, int], dict[str, Any]] = {}
    for row in result.get("cumulative_growth_only_costs", []):
        key = (row["variant"], row["repetition"])
        agg = per_day.setdefault(
            key,
            {
                "requests": 0,
                "actual": 0.0,
                "uncached": 0.0,
                "savings": 0.0,
                "prompt": 0,
                "cached": 0,
                "writes": 0,
            },
        )
        for dest, source in (
            ("requests", "requests"),
            ("actual", "actual"),
            ("uncached", "uncached"),
            ("savings", "savings"),
            ("prompt", "prompt"),
            ("cached", "cached"),
            ("writes", "writes"),
        ):
            agg[dest] += row[source]
    totals = []
    for variant in sorted({key[0] for key in per_day}):
        runs = [value for (name, _), value in per_day.items() if name == variant]
        totals.append(
            {
                "variant": variant,
                "repetitions": len(runs),
                "requests_per_day": statistics.mean(run["requests"] for run in runs),
                "prompt_tokens_per_day": statistics.mean(run["prompt"] for run in runs),
                "cached_read_tokens_per_day": statistics.mean(
                    run["cached"] for run in runs
                ),
                "cache_write_tokens_per_day": statistics.mean(
                    run["writes"] for run in runs
                ),
                "actual_cost_per_day_usd": statistics.mean(
                    run["actual"] for run in runs
                ),
                "uncached_cost_per_day_usd": statistics.mean(
                    run["uncached"] for run in runs
                ),
                "net_savings_per_day_usd": statistics.mean(
                    run["savings"] for run in runs
                ),
            }
        )
    return {
        "model": result.get("model"),
        "repetitions": result.get("repetitions"),
        "component_totals": component_rows,
        "by_history_size": by_size,
        "cumulative_simulated_day": totals,
        "grouped_metrics": grouped_metrics,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--mode",
        choices=("growth", "invalidators", "delays", "routing", "structure", "summary"),
        required=True,
    )
    parser.add_argument("--input", default=None)
    parser.add_argument(
        "--candidate", choices=("A", "B", "C5", "C10", "D", "D10"), default="D"
    )
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--variants", default=",".join(VARIANTS))
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--output", default=_DEFAULT_OUTPUT)
    args = parser.parse_args()
    if args.mode == "summary":
        if not args.input:
            raise SystemExit("--input is required in summary mode")
        summary = _summarize_growth_file(Path(args.input))
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return
    if args.mode == "structure":
        result = asyncio.run(run_structure_analysis())
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(
            json.dumps(
                {
                    "mode": "structure",
                    "output": str(output),
                    "measurements": len(result["measurements"]),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        return

    async def run():
        env = _load_env_file()
        key = os.environ.get("OPENAI_API_KEY") or env.get("OPENAI_API_KEY")
        if not key:
            raise RuntimeError("OPENAI_API_KEY is required; no provider calls made")
        client = AsyncOpenAI(api_key=key, max_retries=0, timeout=90)
        pricing = PricingService()
        try:
            if args.mode == "growth":
                result = _summarize_growth(await run_growth(args, client, pricing))
            elif args.mode == "invalidators":
                result = await run_invalidators(args, client, pricing, args.candidate)
            elif args.mode == "routing":
                result = await run_routing(args, client, pricing, args.candidate)
            else:
                result = await run_delays(args, client, pricing, args.candidate)
        finally:
            await client.close()
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(
            json.dumps(
                {
                    "mode": result["mode"],
                    "output": str(out),
                    "requests": len(result["rows"]),
                    "model": MODEL,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

    asyncio.run(run())


if __name__ == "__main__":
    main()
