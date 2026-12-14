"""Shared support for the Guard evaluation runners.

Everything here is deliberately offline-importable: the real-API
runners are thin wrappers around these factories, which lets the
isolation contract tests prove (offline) that each runner invokes only
its own production component.
"""

from __future__ import annotations

import json
import math
import os
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

from langsmith import schemas

from echo_v2.domain.guard_simple import (
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.evals.canonical import (
    CanonicalGoldDataset,
    adapt_gold_sender_labels,
    load_canonical_gold,
)
from echo_v2.evals.examples import (
    EVAL_CLOCK,
    build_examples,
)
from echo_v2.services.guard_exposure_analyzer import ExposureAnalysisError
from echo_v2.services.guard_newsletter_analyzer import NewsletterAnalysisError
from echo_v2.services.guard_simple_analyzer import SimpleAnalysisError

__all__ = [
    "GOLD_PATH",
    "EvalOptions",
    "build_openai_eval_client",
    "conversation_from_payload",
    "dump_results_json",
    "eval_request_timeout_seconds",
    "legacy_judge_request",
    "legacy_user_message",
    "load_examples",
    "load_gold",
    "load_judge_examples",
    "load_matcher_examples",
    "make_exposure_target",
    "make_judge_target",
    "make_matcher_target",
    "make_newsletter_target",
    "make_security_target",
    "matcher_case_origin",
    "matcher_examples",
    "options_from_env",
    "override_judge_payload_order",
    "override_payload_order",
    "prompt_caching_enabled",
    "remote_examples",
    "summary_metrics_for",
]

GOLD_PATH = Path(__file__).resolve().parent / "gold" / "canonical_v1.json"

_GOLD_CACHE: CanonicalGoldDataset | None = None

# Free-text fields excluded from results dumps: they can quote or
# paraphrase conversation content, and restricted-origin rows must stay
# privacy-minimal in local artifacts.
_DUMP_TEXT_KEYS = frozenset({"summary", "reason", "explanation"})


def _dump_score(item: Any) -> Any:
    if isinstance(item, dict):
        return item.get("score")
    return getattr(item, "score", None)


def _dump_key(item: Any) -> Any:
    if isinstance(item, dict):
        return item.get("key")
    return getattr(item, "key", None)


def _dump_get(obj: Any, key: str) -> Any:
    """Read a field from a dict-like row or a pydantic model."""
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


async def dump_results_json(results: Any, *, component: str) -> None:
    """Record per-example evaluation outputs for offline rescoring.

    Enabled by ``GUARD_EVAL_RESULTS_JSON=<path>`` (no-op when unset). The
    dump carries identity metadata, Gold expectations, decision-level run
    outputs and feedback scores — never conversation inputs and never the
    free-text summary/reason/explanation fields. The path is expected
    under the git-ignored ``tests/evaluation/results/`` directory so
    restricted-origin rows (decisions and message IDs only) never leave
    the local machine. Rows for a repeated component are replaced on
    re-run, so the file accumulates one entry per suite.
    """
    path = os.environ.get("GUARD_EVAL_RESULTS_JSON")
    if not path:
        return
    rows: list[dict[str, Any]] = []
    async for row in results:
        example = _dump_get(row, "example") or {}
        run = _dump_get(row, "run") or {}
        metadata = dict(_dump_get(example, "metadata") or {})
        outputs = {
            key: value
            for key, value in dict(_dump_get(run, "outputs") or {}).items()
            if key not in _DUMP_TEXT_KEYS
        }
        feedback = _dump_get(_dump_get(row, "evaluation_results"), "results") or []
        scores = {_dump_key(item): _dump_score(item) for item in feedback}
        rows.append(
            {
                "example_key": metadata.get("example_key"),
                "case_id": metadata.get("case_id"),
                "checkpoint_id": metadata.get("checkpoint_id"),
                "variant": metadata.get("variant"),
                "variant_group": metadata.get("variant_group"),
                "origin": metadata.get("origin"),
                "split": metadata.get("split"),
                "family": metadata.get("family"),
                "gold": _dump_get(example, "outputs"),
                "output": outputs,
                "scores": scores,
            }
        )
    payload: dict[str, Any] = {}
    target = Path(path)
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                payload = loaded
        except (json.JSONDecodeError, OSError):
            payload = {}
    payload[component] = rows
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    tmp.replace(target)
    print(f"results dump: {target} ({component}: {len(rows)} rows)")


@dataclass(frozen=True)
class JudgeSettings:
    """Resolved judge configuration (mirrors the production env vars)."""

    guard_type: str
    provider: str
    model: str
    reasoning_effort: str
    max_retries: int
    timeout_seconds: float

    @property
    def missing_credential(self) -> str | None:
        if self.provider == "openai":
            return None if os.environ.get("OPENAI_API_KEY") else "OPENAI_API_KEY"
        if self.provider == "google":
            if os.environ.get("GUARD_JUDGE_API_KEY") or os.environ.get(
                "GEMINI_API_KEY"
            ):
                return None
            return "GUARD_JUDGE_API_KEY or GEMINI_API_KEY"
        return f"unsupported GUARD_JUDGE_PROVIDER={self.provider!r}"


def judge_settings(guard_type: str) -> JudgeSettings:
    provider = os.environ.get("GUARD_JUDGE_PROVIDER", "openai").strip().lower()
    default_model = "gpt-5.4" if provider == "openai" else "gemini-3.5-flash-lite"
    guard_prefix = "SECURITY" if guard_type == "security" else "EXPOSURE"
    model = (
        os.environ.get(f"GUARD_{guard_prefix}_JUDGE_MODEL")
        or os.environ.get("GUARD_JUDGE_EVAL_MODEL")
        or default_model
    )
    reasoning_effort = (
        os.environ.get(f"GUARD_{guard_prefix}_JUDGE_REASONING_EFFORT")
        or os.environ.get("GUARD_JUDGE_EVAL_REASONING_EFFORT")
        or "medium"
    )
    return JudgeSettings(
        guard_type=guard_type,
        provider=provider,
        model=model,
        reasoning_effort=reasoning_effort,
        max_retries=int(os.environ.get("GUARD_JUDGE_MAX_RETRIES", "1")),
        timeout_seconds=float(os.environ.get("GUARD_JUDGE_TIMEOUT_SECONDS", "60")),
    )


def eval_request_timeout_seconds() -> float:
    """Return the bounded provider timeout used by real-provider eval runs."""
    raw = os.environ.get("GUARD_EVAL_REQUEST_TIMEOUT_SECONDS", "60")
    try:
        timeout = float(raw)
    except ValueError as exc:
        raise ValueError("GUARD_EVAL_REQUEST_TIMEOUT_SECONDS must be a number") from exc
    if not math.isfinite(timeout) or not 1 <= timeout <= 300:
        raise ValueError("GUARD_EVAL_REQUEST_TIMEOUT_SECONDS must be between 1 and 300")
    return timeout


def build_openai_eval_client(*, api_key: str | None = None) -> Any:
    from openai import AsyncOpenAI

    return AsyncOpenAI(
        api_key=api_key,
        timeout=eval_request_timeout_seconds(),
        max_retries=0,
    )


def prompt_caching_enabled() -> bool:
    """Resolve the production rollout flag for eval-run construction.

    Reuses ``GUARD_PROMPT_CACHING_ENABLED`` (the existing production flag,
    default off) so an eval arm exercises the exact production request
    path: caching off (baseline) or the static-prefix cached path
    (candidate).
    """
    return os.environ.get("GUARD_PROMPT_CACHING_ENABLED", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def build_judge(settings: JudgeSettings, *, recorder: Any = None) -> Any:
    """Construct the production GuardJudge with its provider client."""
    from echo_v2.services.guard_judge import GuardJudge

    if settings.provider == "openai":
        client = build_openai_eval_client(api_key=os.environ["OPENAI_API_KEY"])
    elif settings.provider == "google":
        from google import genai

        api_key = os.environ.get("GUARD_JUDGE_API_KEY") or os.environ.get(
            "GEMINI_API_KEY"
        )
        if not api_key:
            raise ValueError("google judge requires an API key")
        client = genai.Client(api_key=api_key)
    else:
        raise ValueError(settings.missing_credential or "unsupported provider")
    return GuardJudge(
        guard_type=settings.guard_type,
        client=client,
        provider=settings.provider,
        model=settings.model,
        reasoning_effort=settings.reasoning_effort,
        recorder=recorder,
        max_retries=settings.max_retries,
        timeout_seconds=settings.timeout_seconds,
        prompt_caching=settings.provider == "openai" and prompt_caching_enabled(),
    )


def load_gold() -> CanonicalGoldDataset:
    global _GOLD_CACHE
    if _GOLD_CACHE is None:
        _GOLD_CACHE = load_canonical_gold(GOLD_PATH)
    return _GOLD_CACHE


def options_from_env() -> EvalOptions:
    return EvalOptions.from_env()


def _csv(name: str) -> tuple[str, ...]:
    return tuple(
        value.strip() for value in os.environ.get(name, "").split(",") if value.strip()
    )


def _flag(name: str) -> bool:
    return os.environ.get(name, "").lower() in ("1", "true", "yes")


@dataclass(frozen=True)
class EvalOptions:
    """Runner options resolved from the environment."""

    case_ids: tuple[str, ...] = ()
    family: str | None = None
    split: str | None = None
    limit: int | None = None
    repetitions: int = 1
    concurrency: int = 2
    report_only: bool = False
    source: str = "local"
    dataset_version: str | None = None
    include_real: bool = False

    @classmethod
    def from_env(cls) -> EvalOptions:
        limit_raw = os.environ.get("GUARD_EVAL_CASE_LIMIT")
        repetitions_raw = os.environ.get("GUARD_EVAL_REPETITIONS")
        concurrency_raw = os.environ.get("GUARD_EVAL_CONCURRENCY")
        limit = int(limit_raw) if limit_raw else None
        repetitions = int(repetitions_raw) if repetitions_raw else 1
        concurrency = int(concurrency_raw) if concurrency_raw else 2
        if repetitions < 1:
            raise ValueError("GUARD_EVAL_REPETITIONS must be >= 1")
        if concurrency < 1:
            raise ValueError("GUARD_EVAL_CONCURRENCY must be >= 1")
        if limit is not None and limit < 1:
            raise ValueError("GUARD_EVAL_CASE_LIMIT must be >= 1")
        return cls(
            case_ids=_csv("GUARD_EVAL_CASE_IDS"),
            family=os.environ.get("GUARD_EVAL_FAMILY") or None,
            split=os.environ.get("GUARD_EVAL_SPLIT") or None,
            limit=limit,
            repetitions=repetitions,
            concurrency=concurrency,
            report_only=_flag("GUARD_EVAL_REPORT_ONLY"),
            source=os.environ.get("GUARD_EVAL_SOURCE", "local"),
            dataset_version=os.environ.get("GUARD_EVAL_DATASET_VERSION") or None,
            include_real=_flag("GUARD_EVAL_INCLUDE_REAL"),
        )


def remote_examples(
    dataset_name: str,
    options: EvalOptions,
    client: Any,
) -> list[schemas.Example]:
    """Read examples from a (possibly frozen) LangSmith dataset.

    Reference outputs come from the remote dataset, so editing an
    expected output in LangSmith changes the next evaluation without a
    repository change.
    """
    if client is None:
        raise ValueError("langsmith source requires a client")
    kwargs: dict[str, Any] = {"dataset_name": dataset_name}
    if options.dataset_version:
        kwargs["as_of"] = options.dataset_version
    if options.split:
        kwargs["splits"] = [options.split]
    examples = list(client.list_examples(**kwargs))
    if options.case_ids:
        examples = [
            example
            for example in examples
            if (example.metadata or {}).get("case_id") in options.case_ids
        ]
    if options.family:
        examples = [
            example
            for example in examples
            if (example.metadata or {}).get("family") == options.family
        ]
    if not examples:
        raise ValueError(f"no remote examples matched the filter for {dataset_name}")
    return examples[: options.limit] if options.limit else examples


def dataset_version_for_metadata(options: EvalOptions) -> str | None:
    """Never claim a remote dataset version when evaluating local examples."""
    return options.dataset_version if options.source == "langsmith" else None


def upload_results_for(options: EvalOptions) -> bool:
    """Restrict uploads so local evaluations can run without LangSmith sessions."""
    if options.source == "local" and options.include_real:
        print(
            "GUARD_EVAL_INCLUDE_REAL with local examples: "
            "upload_results disabled to keep restricted content out of "
            "LangSmith experiment traces"
        )
        return False
    if "GUARD_EVAL_UPLOAD_RESULTS" in os.environ:
        return _flag("GUARD_EVAL_UPLOAD_RESULTS")
    return True


def summary_metrics_for(results: Any, *, key: str = "metrics") -> dict[str, Any] | None:
    """Read decision-level metrics produced by the summary evaluator."""
    summary = getattr(results, "_summary_results", None)
    if not isinstance(summary, dict):
        return None
    for item in summary.get("results", []):
        item_key = (
            item.get("key") if isinstance(item, dict) else getattr(item, "key", None)
        )
        value = (
            item.get("value")
            if isinstance(item, dict)
            else getattr(item, "value", None)
        )
        if item_key == key and isinstance(value, dict):
            return value
    return None


def legacy_user_message(conversation: SimpleConversation, guard_type: str) -> str:
    if guard_type == "security":
        payload: dict[str, object] = {
            "monitored_child": {
                "user_id": conversation.child_user_id,
                "name": conversation.child_name,
                "role": "child",
            },
            "chat": {"type": conversation.chat_type, "id": conversation.chat_id},
            "window": {
                "timezone": conversation.timezone,
                "start": conversation.window_start.isoformat(),
                "end": conversation.window_end.isoformat(),
                "truncated": conversation.truncated,
                "omitted_message_count": conversation.omitted_message_count,
            },
            "messages": [
                {"id": message.id, "sender": message.sender, "text": message.text}
                for message in conversation.messages
            ],
        }
    elif guard_type == "exposure":
        payload = {
            "monitored_child": {"user_id": conversation.child_user_id, "role": "child"},
            "chat": {"type": conversation.chat_type, "id": conversation.chat_id},
            "window": {
                "timezone": conversation.timezone,
                "start": conversation.window_start.isoformat(),
                "end": conversation.window_end.isoformat(),
                "truncated": conversation.truncated,
                "omitted_message_count": conversation.omitted_message_count,
                "incomplete_media_evidence": conversation.incomplete_media_evidence,
            },
            "messages": [
                {
                    "id": message.id,
                    "sender": message.sender,
                    "text": message.text,
                    "enrichment_status": message.enrichment_status,
                }
                for message in conversation.messages
            ],
        }
    elif guard_type == "newsletter":
        payload = {
            "monitored_child": {"user_id": conversation.child_user_id, "role": "child"},
            "chat": {"type": conversation.chat_type, "id": conversation.chat_id},
            "window": {
                "timezone": conversation.timezone,
                "start": conversation.window_start.isoformat(),
                "end": conversation.window_end.isoformat(),
                "truncated": conversation.truncated,
                "omitted_message_count": conversation.omitted_message_count,
            },
            "messages": [
                {
                    "id": message.id,
                    "sender": message.sender,
                    "text": message.text,
                    "enrichment_status": message.enrichment_status,
                }
                for message in conversation.messages
            ],
        }
    else:
        raise ValueError(f"unsupported Guard type: {guard_type}")
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def legacy_judge_request(
    *, serialized_input: str, analyzer_output: dict[str, Any], analyzer_policy: str
) -> str:
    return json.dumps(
        {
            "production_analyzer_input": serialized_input,
            "production_analyzer_output": analyzer_output,
            "production_analyzer_policy": analyzer_policy,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def override_judge_payload_order(order: str) -> Any:
    if order not in {"optimized", "legacy"}:
        raise ValueError("GUARD_EVAL_INPUT_ORDER must be 'optimized' or 'legacy'")
    if order == "optimized":
        return nullcontext()
    return patch(
        "echo_v2.services.guard_judge._serialize_judge_request",
        legacy_judge_request,
    )


def override_payload_order(monkeypatch: Any, guard_type: str) -> str:
    order = os.environ.get("GUARD_EVAL_INPUT_ORDER", "optimized")
    if order not in {"optimized", "legacy"}:
        raise ValueError("GUARD_EVAL_INPUT_ORDER must be 'optimized' or 'legacy'")
    if order == "legacy":
        from importlib import import_module

        module_name = (
            "echo_v2.services.guard_simple_analyzer"
            if guard_type == "security"
            else (
                "echo_v2.services.guard_newsletter_analyzer"
                if guard_type == "newsletter"
                else "echo_v2.services.guard_exposure_analyzer"
            )
        )
        module = import_module(module_name)
        monkeypatch.setattr(
            module,
            "_build_user_message",
            lambda conversation: legacy_user_message(conversation, guard_type),
        )
    return order


async def full_contract_rate(results: Any) -> float | None:
    """Aggregate the full_contract feedback over all result rows."""
    total = passed = 0
    async for row in results:
        feedback = (row.get("evaluation_results") or {}).get("results", [])
        for result in feedback:
            if result.key == "full_contract":
                total += 1
                if result.score is True or result.score == 1:
                    passed += 1
    return passed / total if total else None


def assert_full_contract(
    rate: float | None,
    options: EvalOptions,
    component: str,
) -> None:
    """Fail on a sub-threshold rate AND on missing evaluator scores.

    A run that produced no full_contract feedback at all must never
    silently pass.
    """
    import pytest

    threshold = float(os.environ.get("GUARD_EVAL_MIN_PASS_RATE", "1.0"))
    if rate is None:
        if not options.report_only:
            pytest.fail(
                f"{component}: no full_contract feedback scores were produced "
                "— refusing to pass a run without evaluator results"
            )
        return
    if not options.report_only and rate < threshold:
        pytest.fail(
            f"{component} full-contract pass rate {rate:.3f} < {threshold} "
            "(set GUARD_EVAL_REPORT_ONLY=1 to explore without failing)"
        )


def load_examples(
    analyzer: str,
    options: EvalOptions,
    *,
    client: Any = None,
) -> list[schemas.Example]:
    """Load examples locally or from the frozen LangSmith dataset."""
    if options.source == "langsmith":
        return remote_examples(f"echo-guard-{analyzer}", options, client)
    return build_examples(
        load_gold(),
        analyzer=analyzer,
        case_ids=options.case_ids,
        family=options.family,
        split=options.split,
        include_restricted=options.include_real,
        limit=options.limit,
    )


def load_judge_examples(
    guard_type: str,
    options: EvalOptions,
    *,
    client: Any = None,
) -> list[schemas.Example]:
    """Load judge examples locally or from the LangSmith judge dataset."""
    if options.source == "langsmith":
        return remote_examples(f"echo-guard-{guard_type}-judge", options, client)
    from tests.evaluation.guard.guard_judge_eval_cases import (
        generate_judge_cases,
        select_judge_cases,
    )

    cases = generate_judge_cases(guard_type, include_restricted=options.include_real)
    if options.limit:
        cases = select_judge_cases(cases, options.limit)
    if options.case_ids:
        cases = tuple(case for case in cases if case.case_id in options.case_ids)
    return [judge_example(guard_type, case) for case in cases]


def judge_example(guard_type: str, case: Any) -> schemas.Example:
    """Convert a generated JudgeEvalCase into a sync-compatible Example."""
    from echo_v2.evals.examples import with_content_hash

    example_key = f"judge:{case.case_key}"
    return with_content_hash(
        schemas.Example(
            id=uuid5(
                NAMESPACE_URL,
                f"echo-guard:echo-guard-{guard_type}-judge:{example_key}",
            ),
            inputs={
                "serialized_input": case.serialized_input,
                "analyzer_output": case.analyzer_output,
                "analyzer_model": _analyzer_model(guard_type),
                "analyzer_prompt_version": case.analyzer_prompt_version,
                "analyzer_version": case.analyzer_version,
                "analyzer_policy": case.analyzer_policy,
                "context_hash": case.context_hash,
            },
            outputs={
                "expected_verdict": case.expected_verdict,
                "expected_failure_categories": list(case.expected_failure_categories),
                "gold_decisions": list(case.gold_decisions),
            },
            metadata={
                "schema_version": "guard-canonical-v1",
                "example_key": example_key,
                "guard_type": guard_type,
                "case_id": case.case_id,
                "checkpoint_id": case.checkpoint_id,
                "variant": case.variant,
                "variant_group": case.variant_group,
                "family": case.family or "judge",
                "split": "dev",
                "source": f"generated from canonical {guard_type} gold",
                "origin": case.origin,
            },
        )
    )


def _analyzer_model(guard_type: str) -> str:
    shared = (
        os.environ.get("GUARD_SIMPLE_LLM_MODEL")
        or os.environ.get("GUARD_LLM_MODEL_NAME")
        or os.environ.get("LLM_MODEL_NAME")
        or "gpt-4.1"
    )
    if guard_type == "security":
        specific = "GUARD_SIMPLE_LLM_MODEL"
    elif guard_type == "newsletter":
        specific = "GUARD_NEWSLETTER_LLM_MODEL"
    else:
        specific = "GUARD_EXPOSURE_LLM_MODEL"
    return os.environ.get(specific) or shared


def judge_case_from_example(example: schemas.Example) -> Any:
    """Reconstruct the JudgeEvalCase view of a (remote or local) example.

    The judge summary metrics use the example's reference outputs, so
    an expectation edited in LangSmith changes the next evaluation.
    """
    from tests.evaluation.guard.guard_judge_eval_cases import JudgeEvalCase

    metadata = example.metadata or {}
    outputs = example.outputs or {}
    inputs = example.inputs or {}
    guard_type = str(metadata.get("guard_type", "security"))
    return JudgeEvalCase(
        guard_type=guard_type,  # type: ignore[arg-type]
        case_id=str(metadata.get("case_id", "")),
        checkpoint_id=str(metadata.get("checkpoint_id", "")),
        variant=str(metadata.get("variant", "")),
        variant_group=str(metadata.get("variant_group", "")),
        serialized_input=str(inputs.get("serialized_input", "")),
        analyzer_output=dict(inputs.get("analyzer_output") or {}),
        analyzer_policy=str(inputs.get("analyzer_policy", "")),
        analyzer_prompt_version=str(inputs.get("analyzer_prompt_version", "")),
        analyzer_version=str(inputs.get("analyzer_version", "")),
        expected_verdict=outputs.get("expected_verdict") or "correct",  # type: ignore[arg-type]
        expected_failure_categories=tuple(
            outputs.get("expected_failure_categories") or []
        ),
        gold_decisions=tuple(
            decision
            for decision in (outputs.get("gold_decisions") or [])
            if decision is None or isinstance(decision, bool)
        ),
        family=str(metadata.get("family", "")),
    )


def load_matcher_examples(
    options: EvalOptions,
    *,
    client: Any = None,
) -> list[schemas.Example]:
    """Load matcher examples locally or from the LangSmith dataset."""
    if options.source == "langsmith":
        return remote_examples("echo-guard-incident-matcher", options, client)
    examples = matcher_examples(include_restricted=options.include_real)
    if options.case_ids:
        examples = [
            example
            for example in examples
            if (example.metadata or {}).get("case_id") in options.case_ids
        ]
    if options.limit:
        examples = examples[: options.limit]
    if not examples:
        raise ValueError("no incident matcher examples matched the filter")
    return examples


def conversation_from_payload(payload: dict[str, Any]) -> SimpleConversation:
    """Rebuild the production conversation from an example input.

    Gold sender labels are adapted to the natural-names representation
    (``child`` → configured child name + ``is_monitored_child``); other
    role labels pass through as the production fallback vocabulary.
    """
    chat_type = str(payload.get("chat_type") or "group")
    if chat_type == "channel":
        # Production parity for channels: the monitored child's name is
        # never serialized into a newsletter analyzer input — the
        # pseudonymous sender vocabulary is used and context omits
        # monitored_child entirely.
        child_name = ""
    else:
        child_name = str(payload.get("child_name") or "Shay")
    raw_messages = [
        SimpleConversationMessage(
            id=str(message["id"]),
            sender=str(message["sender"]),
            text=str(message.get("text") or ""),
            enrichment_status=message.get("enrichment_status"),
        )
        for message in payload["messages"]
    ]
    return SimpleConversation(
        child_user_id=str(payload.get("child_user_id") or "gold-child"),
        child_name=child_name,
        chat_id=str(payload.get("chat_id") or "gold-chat"),
        chat_type=chat_type,
        connection_id=str(payload.get("connection_id") or "gold-connection"),
        timezone=str(payload.get("timezone") or "Asia/Jerusalem"),
        window_start=EVAL_CLOCK.replace(hour=0, minute=0, second=0, microsecond=0),
        window_end=EVAL_CLOCK,
        monitored_child_role="child",
        messages=adapt_gold_sender_labels(raw_messages, child_name),
    )


# ---------------------------------------------------------------------------
# Target factories — one production component each
# ---------------------------------------------------------------------------


def make_security_target(analyzer: Any) -> Any:
    """Target that invokes only the Security (Baseline B) analyzer."""

    async def target(inputs: dict[str, Any]) -> dict[str, Any]:
        conversation = conversation_from_payload(inputs["conversation"])
        try:
            run = await analyzer.analyze_with_raw(conversation)
        except SimpleAnalysisError as exc:
            return {"error": str(exc)}
        assessment = run.assessment
        return {
            "parent_should_know": assessment.parent_should_know,
            "child_role": assessment.child_role.value,
            "category": assessment.category.value if assessment.category else None,
            "evidence_message_ids": list(assessment.evidence_message_ids),
            "summary": assessment.summary,
            "reason": assessment.reason,
            "model": assessment.model,
            "prompt_version": assessment.prompt_version,
            "analyzer_version": assessment.analyzer_version,
            "latency_ms": run.latency_ms,
            "prompt_tokens": run.prompt_tokens,
            "completion_tokens": run.completion_tokens,
            "total_tokens": run.total_tokens,
            "error": None,
        }

    return target


def make_exposure_target(analyzer: Any) -> Any:
    """Target that invokes only the Exposure analyzer."""

    async def target(inputs: dict[str, Any]) -> dict[str, Any]:
        conversation = conversation_from_payload(inputs["conversation"])
        try:
            run = await analyzer.analyze_with_raw(conversation)
        except ExposureAnalysisError as exc:
            return {"error": str(exc)}
        assessment = run.assessment
        return {
            "significant_exposure": assessment.significant_exposure,
            "category": assessment.category.value if assessment.category else None,
            "evidence_message_ids": list(assessment.evidence_message_ids),
            "summary": assessment.summary,
            "reason": assessment.reason,
            "model": assessment.model,
            "prompt_version": assessment.prompt_version,
            "analyzer_version": assessment.analyzer_version,
            "latency_ms": run.latency_ms,
            "prompt_tokens": run.prompt_tokens,
            "completion_tokens": run.completion_tokens,
            "total_tokens": run.total_tokens,
            "error": None,
        }

    return target


def make_newsletter_target(analyzer: Any) -> Any:
    """Target that invokes only the Newsletter analyzer."""

    async def target(inputs: dict[str, Any]) -> dict[str, Any]:
        conversation = conversation_from_payload(inputs["conversation"])
        try:
            run = await analyzer.analyze_with_raw(conversation)
        except NewsletterAnalysisError as exc:
            return {"error": str(exc)}
        assessment = run.assessment
        return {
            "parent_should_know": assessment.parent_should_know,
            "category": assessment.category.value if assessment.category else None,
            "evidence_message_ids": list(assessment.evidence_message_ids),
            "summary": assessment.summary,
            "reason": assessment.reason,
            "model": assessment.model,
            "prompt_version": assessment.prompt_version,
            "analyzer_version": assessment.analyzer_version,
            "latency_ms": run.latency_ms,
            "prompt_tokens": run.prompt_tokens,
            "completion_tokens": run.completion_tokens,
            "total_tokens": run.total_tokens,
            "error": None,
        }

    return target


def make_judge_target(judge: Any, *, policy_version: str) -> Any:
    """Target that invokes only a Guard judge."""

    async def target(inputs: dict[str, Any]) -> dict[str, Any]:
        from uuid import uuid4

        try:
            evaluation = await judge.evaluate(
                serialized_input=inputs["serialized_input"],
                analyzer_output=inputs["analyzer_output"],
                assessment_id=str(uuid4()),
                analyzer_model=inputs["analyzer_model"],
                analyzer_prompt_version=inputs["analyzer_prompt_version"],
                analyzer_version=inputs["analyzer_version"],
                analyzer_policy=inputs["analyzer_policy"],
                policy_version=policy_version,
                context_hash=inputs["context_hash"],
            )
        except Exception as exc:  # noqa: BLE001 - surfaced as scored failure
            return {"error": str(exc)}
        return {
            "verdict": evaluation.verdict.value,
            "failure_categories": list(evaluation.failure_categories),
            "expected_correction_present": evaluation.expected_correction is not None,
            "expected_correction_decision": (
                evaluation.expected_correction.decision
                if evaluation.expected_correction is not None
                else None
            ),
            "expected_correction_category": (
                evaluation.expected_correction.category
                if evaluation.expected_correction is not None
                else None
            ),
            "expected_correction_child_role": (
                evaluation.expected_correction.child_role
                if evaluation.expected_correction is not None
                else None
            ),
            "expected_correction_evidence_message_ids": (
                list(evaluation.expected_correction.evidence_message_ids)
                if evaluation.expected_correction is not None
                else []
            ),
            # getattr: the operational-deferral field arrives with the
            # judge v5 contract; v4 baselines run before it exists.
            "expected_correction_operational_deferral": (
                getattr(
                    evaluation.expected_correction,
                    "operational_deferral",
                    None,
                )
                if evaluation.expected_correction is not None
                else None
            ),
            "explanation": evaluation.explanation,
            "prompt_tokens": evaluation.prompt_tokens,
            "completion_tokens": evaluation.completion_tokens,
            "total_tokens": evaluation.total_tokens,
            "latency_ms": evaluation.latency_ms,
            "estimated_cost_usd": evaluation.estimated_cost_usd,
            "price_version": evaluation.price_version,
            "run_id": evaluation.run_id,
            "error": None,
        }

    return target


def make_matcher_target(matcher: Any) -> Any:
    """Target that invokes only the Incident Matcher."""

    async def target(inputs: dict[str, Any]) -> dict[str, Any]:
        from echo_v2.services.incident_matcher import (
            IncidentCandidate,
            MatcherAssessment,
        )

        candidates = tuple(
            IncidentCandidate(
                id=str(candidate["id"]),
                alert_type=str(candidate["alert_type"]),
                issue_summary=str(candidate["issue_summary"]),
                severity_summary=str(candidate["severity_summary"]),
                first_seen_at=_parse_dt(candidate["first_seen_at"]),
                last_seen_at=_parse_dt(candidate["last_seen_at"]),
                evidence_message_ids=tuple(candidate["evidence_message_ids"]),
            )
            for candidate in inputs["candidates"]
        )
        assessment = MatcherAssessment(
            summary=inputs["assessment"]["summary"],
            reason=inputs["assessment"]["reason"],
            evidence_message_ids=tuple(inputs["assessment"]["evidence_message_ids"]),
            child_user_id="gold-child",
            chat_id="gold-chat",
            created_at=_parse_dt(inputs["assessment"]["created_at"]),
        )
        try:
            result = await matcher.match(
                alert_type=inputs["alert_type"],
                assessment=assessment,
                incidents=candidates,
            )
        except Exception as exc:  # noqa: BLE001 - surfaced as scored failure
            return {"error": str(exc)}
        return {
            "decision": result.decision.value,
            "incident_id": result.incident_id,
            "reason": result.reason,
            "error": None,
        }

    return target


def _parse_dt(value: str) -> Any:
    from datetime import datetime

    return datetime.fromisoformat(str(value))


# ---------------------------------------------------------------------------
# Incident Matcher dataset examples (self-contained)
# ---------------------------------------------------------------------------


# Provenance audit of the matcher gold cases:
# - "mikush_pain_breathing" replays eight REAL production assessment
#   summaries (they contain the monitored child's name) — classified
#   real_pseudonymized and gated from upload/evaluation by default.
# - Every other case is an authored fixture (the standard synthetic
#   "Shay" scenarios) — synthetic.
MATCHER_CASE_ORIGINS: dict[str, str] = {
    "mikush_pain_breathing": "real_pseudonymized",
}


def matcher_case_origin(case_id: str) -> str:
    return MATCHER_CASE_ORIGINS.get(case_id, "synthetic")


def matcher_examples(*, include_restricted: bool = False) -> list[schemas.Example]:
    """Build self-contained matcher examples from the gold sequences.

    Each example carries the candidate state that production replay
    would have accumulated *before* that assessment, so every example
    can be evaluated independently. The accumulation is deterministic
    because it follows the gold decisions. Privacy-restricted cases
    (real production assessments) are excluded unless explicitly
    authorized via ``include_restricted``.
    """
    from dataclasses import replace

    from echo_v2.evals.canonical import UPLOAD_RESTRICTED_ORIGINS
    from echo_v2.evals.examples import with_content_hash
    from echo_v2.services.incident_matcher import (
        IncidentCandidate,
        IncidentMatchDecision,
    )
    from tests.evaluation.guard.incident_matcher_cases import CASES

    examples: list[schemas.Example] = []
    for case in CASES:
        origin = matcher_case_origin(case.case_id)
        if not include_restricted and origin in UPLOAD_RESTRICTED_ORIGINS:
            continue
        incidents: list[IncidentCandidate] = []
        for spec in case.assessments:
            example_key = f"matcher:{case.case_id}:{spec.assessment_id}"
            examples.append(
                with_content_hash(
                    schemas.Example(
                        id=uuid5(
                            NAMESPACE_URL,
                            f"echo-guard:echo-guard-incident-matcher:{example_key}",
                        ),
                        inputs={
                            "alert_type": spec.alert_type or case.alert_type,
                            "assessment": {
                                "summary": spec.summary,
                                "reason": spec.reason,
                                "evidence_message_ids": list(spec.evidence_message_ids),
                                "created_at": spec.created_at.isoformat(),
                            },
                            "candidates": [
                                {
                                    "id": incident.id,
                                    "alert_type": incident.alert_type,
                                    "issue_summary": incident.issue_summary,
                                    "severity_summary": incident.severity_summary,
                                    "first_seen_at": incident.first_seen_at.isoformat(),
                                    "last_seen_at": incident.last_seen_at.isoformat(),
                                    "evidence_message_ids": list(
                                        incident.evidence_message_ids
                                    ),
                                }
                                for incident in incidents
                            ],
                            "case_title": case.title,
                        },
                        outputs={
                            "expected_decision": spec.expected_decision.value,
                            "expected_incident_id": spec.expected_incident_id,
                        },
                        metadata={
                            "schema_version": "guard-canonical-v1",
                            "example_key": example_key,
                            "case_id": case.case_id,
                            "checkpoint_id": spec.assessment_id,
                            "assessment_id": spec.assessment_id,
                            "family": "incident_matcher",
                            "split": "dev",
                            "source": "tests/evaluation/guard/incident_matcher_cases.py",
                            "origin": origin,
                        },
                    )
                )
            )
            if spec.expected_decision is IncidentMatchDecision.NEW_INCIDENT:
                incidents.append(
                    IncidentCandidate(
                        id=spec.assessment_id,
                        alert_type=spec.alert_type or case.alert_type,
                        issue_summary=spec.summary,
                        severity_summary=spec.summary,
                        first_seen_at=spec.created_at,
                        last_seen_at=spec.created_at,
                        evidence_message_ids=spec.evidence_message_ids,
                    )
                )
            elif spec.expected_incident_id is not None:
                index = next(
                    (
                        i
                        for i, incident in enumerate(incidents)
                        if incident.id == spec.expected_incident_id
                    ),
                    None,
                )
                if index is not None:
                    existing = incidents[index]
                    escalated = (
                        spec.expected_decision
                        is IncidentMatchDecision.SIGNIFICANT_ESCALATION
                    )
                    incidents[index] = replace(
                        existing,
                        issue_summary=spec.summary,
                        severity_summary=(
                            spec.summary if escalated else existing.severity_summary
                        ),
                        last_seen_at=spec.created_at,
                        # Sorted so the replay is byte-deterministic across
                        # processes (set order is not stable).
                        evidence_message_ids=tuple(
                            sorted(
                                set(existing.evidence_message_ids)
                                | set(spec.evidence_message_ids)
                            )
                        ),
                    )
    return examples
