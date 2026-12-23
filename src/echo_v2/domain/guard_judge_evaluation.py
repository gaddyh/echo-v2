"""Structured verdict contract for run-level Guard LLM-as-a-judge evaluations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any


class GuardJudgeVerdict(str, Enum):
    CORRECT = "correct"
    INCORRECT = "incorrect"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class GuardJudgeJobPayload:
    guard_type: str
    serialized_input: str
    analyzer_output: dict[str, Any]
    analyzer_model: str
    analyzer_prompt_version: str
    analyzer_version: str
    analyzer_policy: str
    context_hash: str
    judge_prompt_version: str
    judge_model: str
    judge_provider: str
    # Situation discriminator for per-situation judge jobs (Cognitive
    # Judge); None for assessment-level jobs.
    situation_key: str | None = None


@dataclass(frozen=True)
class GuardJudgeExpectedCorrection:
    decision: bool | None
    category: str | None
    child_role: str | None
    evidence_message_ids: tuple[str, ...]
    # Security judge v5+: set exactly when decision is None — the
    # operational condition the judge claims required a deferral
    # (incomplete_media_evidence / unverified_identity / empty_context).
    operational_deferral: str | None = None


@dataclass(frozen=True)
class GuardJudgeOutboxJob:
    id: str
    child_user_id: str
    guard_type: str
    assessment_id: str
    situation_key: str | None
    serialized_input: str
    analyzer_output: dict[str, Any]
    analyzer_model: str
    analyzer_prompt_version: str
    analyzer_version: str
    analyzer_policy: str
    context_hash: str
    judge_prompt_version: str
    configured_judge_model: str
    configured_judge_provider: str
    status: str
    attempt_count: int
    queue_attempt_count: int
    next_attempt_at: datetime | None = None
    lease_expires_at: datetime | None = None
    lease_token: str | None = None
    created_at: datetime | None = None
    reserved_cost_usd: float | None = None
    budget_date: date | None = None
    last_error: str | None = None
    judge_result: dict[str, Any] | None = None
    judge_model: str | None = None
    judge_provider: str | None = None
    judge_run_id: str | None = None
    judge_run_start_time: str | None = None
    queue_id: str | None = None


@dataclass(frozen=True)
class GuardJudgeEvaluation:
    guard_type: str
    verdict: GuardJudgeVerdict
    score: float
    failure_categories: tuple[str, ...]
    explanation: str
    expected_correction: GuardJudgeExpectedCorrection | None
    evidence_message_ids: tuple[str, ...]
    model: str
    provider: str
    prompt_version: str
    assessment_id: str
    run_id: str | None = None
    run_start_time: str | None = None
    latency_ms: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    estimated_cost_usd: float | None = None
    price_version: str | None = None
    metadata: dict[str, Any] | None = None


__all__ = [
    "GuardJudgeEvaluation",
    "GuardJudgeExpectedCorrection",
    "GuardJudgeJobPayload",
    "GuardJudgeOutboxJob",
    "GuardJudgeVerdict",
]
