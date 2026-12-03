"""Shared support for the Guard evaluation runners.

Everything here is deliberately offline-importable: the real-API
runners are thin wrappers around these factories, which lets the
isolation contract tests prove (offline) that each runner invokes only
its own production component.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from langsmith import schemas

from echo_v2.domain.guard_simple import (
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.evals.canonical import (
    CanonicalGoldDataset,
    load_canonical_gold,
)
from echo_v2.evals.examples import (
    EVAL_CLOCK,
    build_examples,
)
from echo_v2.services.guard_exposure_analyzer import ExposureAnalysisError
from echo_v2.services.guard_simple_analyzer import SimpleAnalysisError

__all__ = [
    "GOLD_PATH",
    "EvalOptions",
    "conversation_from_payload",
    "load_examples",
    "load_gold",
    "make_exposure_target",
    "make_judge_target",
    "make_matcher_target",
    "make_security_target",
    "matcher_examples",
    "options_from_env",
]

GOLD_PATH = Path(__file__).resolve().parent / "gold" / "canonical_v1.json"

_GOLD_CACHE: CanonicalGoldDataset | None = None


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


def build_judge(settings: JudgeSettings) -> Any:
    """Construct the production GuardJudge with its provider client."""
    from echo_v2.services.guard_judge import GuardJudge

    if settings.provider == "openai":
        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=os.environ["OPENAI_API_KEY"])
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
        max_retries=settings.max_retries,
        timeout_seconds=settings.timeout_seconds,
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


def load_examples(
    analyzer: str,
    options: EvalOptions,
    *,
    client: Any = None,
) -> list[schemas.Example]:
    """Load examples locally or from the frozen LangSmith dataset."""
    if options.source == "langsmith":
        if client is None:
            raise ValueError("langsmith source requires a client")
        kwargs: dict[str, Any] = {"dataset_name": f"echo-guard-{analyzer}"}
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
            raise ValueError("no remote examples matched the filter")
        return examples[: options.limit] if options.limit else examples
    return build_examples(
        load_gold(),
        analyzer=analyzer,
        case_ids=options.case_ids,
        family=options.family,
        split=options.split,
        include_restricted=options.include_real,
        limit=options.limit,
    )


def conversation_from_payload(payload: dict[str, Any]) -> SimpleConversation:
    """Rebuild the production conversation from an example input."""
    messages = tuple(
        SimpleConversationMessage(
            id=str(message["id"]),
            sender=str(message["sender"]),
            text=str(message.get("text") or ""),
            enrichment_status=message.get("enrichment_status"),
        )
        for message in payload["messages"]
    )
    return SimpleConversation(
        child_user_id=str(payload.get("child_user_id") or "gold-child"),
        child_name=str(payload.get("child_name") or "Shay"),
        chat_id=str(payload.get("chat_id") or "gold-chat"),
        chat_type=str(payload.get("chat_type") or "group"),
        connection_id=str(payload.get("connection_id") or "gold-connection"),
        timezone=str(payload.get("timezone") or "Asia/Jerusalem"),
        window_start=EVAL_CLOCK.replace(hour=0, minute=0, second=0, microsecond=0),
        window_end=EVAL_CLOCK,
        monitored_child_role="child",
        messages=messages,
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


def matcher_examples() -> list[schemas.Example]:
    """Build self-contained matcher examples from the gold sequences.

    Each example carries the candidate state that production replay
    would have accumulated *before* that assessment, so every example
    can be evaluated independently. The accumulation is deterministic
    because it follows the gold decisions.
    """
    from dataclasses import replace

    from echo_v2.services.incident_matcher import (
        IncidentCandidate,
        IncidentMatchDecision,
    )
    from tests.evaluation.guard.incident_matcher_cases import CASES

    examples: list[schemas.Example] = []
    for case in CASES:
        incidents: list[IncidentCandidate] = []
        for spec in case.assessments:
            example_key = f"matcher:{case.case_id}:{spec.assessment_id}"
            examples.append(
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
                        "assessment_id": spec.assessment_id,
                        "family": "incident_matcher",
                        "split": "dev",
                        "source": "tests/evaluation/guard/incident_matcher_cases.py",
                        "origin": "synthetic",
                        "content_hash": _matcher_content_hash(
                            case.case_id, spec.assessment_id
                        ),
                    },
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
                        evidence_message_ids=tuple(
                            set(existing.evidence_message_ids)
                            | set(spec.evidence_message_ids)
                        ),
                    )
    return examples


def _matcher_content_hash(case_id: str, assessment_id: str) -> str:
    import hashlib

    return hashlib.sha256(f"matcher:{case_id}:{assessment_id}".encode()).hexdigest()
