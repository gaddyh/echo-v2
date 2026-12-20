"""Cognitive Guard Analyzer — the pinned ``guardmyteen_ai`` runtime adapter.

Wraps the external GuardMyTeen ``CognitiveAnalyzer`` (the multi-stage
situation/identity/harm/severity/likelihood pipeline with the frozen
deterministic alert policy and the privacy-preserving Hebrew parent-message
drafter) behind the Universal processor's analyzer contract. The provider,
HTTP client and analyzer instances are constructed once per process and
reused across batches — the package shares one concurrency semaphore per
analyzer instance, so a process-wide instance bounds concurrent provider
calls across all batches.

Status contract — non-ready results are NEVER silently converted into
negative assessments:

- ``ready`` — the run's ``EchoDecision`` maps onto Echo's
  ``UniversalGuardOutput`` contract (positives always route ``security``;
  the cognitive policy addresses harm to the monitored teenager and does
  not detect independent environmental exposure) and passes the existing
  deterministic output validation and evidence mapping.
- ``requires_review`` — a VALID but unresolved policy outcome (semantic
  uncertainty; the pipeline completed successfully): raised as
  :class:`AnalyzerReviewRequired` so the processor persists the outcome
  as operational-null assessments for later authorized human review and
  marks the batch processed — no automatic notification, no automatic
  retry of the same batch, never a negative decision, and never counted
  as a negative in quality metrics. Genuinely new messages trigger a new
  analysis normally.
- ``partial_alert`` / ``invalid_draft`` / ``unresolved`` — technical
  failures raised as :class:`CognitiveAnalysisError`: nothing is
  persisted, no message is marked processed, the worker backs off and
  retries, and no notification is sent. ``partial_alert`` (an established
  alert decision with invalid stage outputs) and ``invalid_draft``
  (message generation failed on a positive decision) keep the batch
  pending so the established alert is preserved until it delivers or
  fails loudly — never silently discarded. There is no per-decision
  fallback to the Universal analyzer.

Shadow evaluation (``GUARD_ANALYSIS_MODE=cognitive_shadow``) runs the same
analyzer through :meth:`GuardCognitiveAnalyzer.shadow_analyze`, which never
raises and records only dimension-level telemetry — the authoritative
Universal decision, notifications, judges and checkpoint semantics are
unchanged.

Observability (recorded per analysis, dimensions only — never conversation
content or stage traces): analyzer version, pinned package revision, the
frozen per-stage prompt hashes, effective models, the final policy decision
and runtime status, latency, input/output token usage, calls per stage and
failure codes — persisted in ``ai_usage_events`` (operation
``guard_cognitive``), the mapped assessments' diagnostics and the
``guard.analysis.completed`` pipeline event.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from guardmyteen_ai.cognitive import (
    COGNITIVE_VERSION,
)
from guardmyteen_ai.cognitive import (
    CognitiveAnalyzer as GuardMyTeenCognitiveAnalyzer,
)
from guardmyteen_ai.cognitive import (
    prompt_hashes as cognitive_prompt_hashes,
)
from langsmith import traceable

from echo_v2.domain.ai_usage_event import AiUsageStatus, AiUsageType
from echo_v2.observability.tracing import tracing_client
from echo_v2.services.guard_universal_analyzer import (
    AnalyzerReviewRequired,
    UniversalAnalysisError,
    UniversalAnalysisRun,
    UniversalAnalyzer,
    UniversalGuardOutput,
    validate_universal_output,
)
from echo_v2.services.guard_universal_payload import UniversalInput

if TYPE_CHECKING:
    from echo_v2.services.reporting.ai_usage_recorder import AiUsageRecorder

__all__ = [
    "COGNITIVE_GUARD_ANALYZER_VERSION",
    "COGNITIVE_GUARD_PROMPT_VERSION",
    "COGNITIVE_PACKAGE_REVISION",
    "DEFAULT_COGNITIVE_MAX_CALLS",
    "DEFAULT_COGNITIVE_MAX_CONCURRENCY",
    "DEFAULT_COGNITIVE_TIMEOUT_SECONDS",
    "CognitiveAnalysisError",
    "GuardCognitiveAnalyzer",
    "ShadowCognitiveAnalyzer",
]

_logger = logging.getLogger("echo_v2.services.guard_cognitive_analyzer")

#: The pinned ``guardmyteen_ai`` dependency revision (the pyproject.toml
#: direct reference). Asserted against pyproject.toml in tests so the
#: recorded revision can never drift from the installed pin.
COGNITIVE_PACKAGE_REVISION = "979a50c764a60157f89c4f4d10863891d5c0f8cf"

#: The Echo adapter version — bumped when the adapter mapping changes.
COGNITIVE_GUARD_ANALYZER_VERSION = "2026-12-21.1"

#: Prompt-version namespace for the frozen cognitive stage prompts; equals
#: the package's analyzer version so persisted assessments and telemetry
#: stay filterable by analyzer population and never collide with the
#: ``universal-`` namespace.
COGNITIVE_GUARD_PROMPT_VERSION = str(COGNITIVE_VERSION)

# Package runtime resource bounds (per batch / per analyzer instance).
DEFAULT_COGNITIVE_TIMEOUT_SECONDS = 300.0
DEFAULT_COGNITIVE_MAX_CALLS = 250
DEFAULT_COGNITIVE_MAX_CONCURRENCY = 8


class CognitiveAnalysisError(RuntimeError):
    """The cognitive analysis could not produce a ready decision."""


class CognitiveProvider(Protocol):
    """The provider surface the cognitive runtime calls (OpenAIProvider)."""

    async def complete_structured(self, **kwargs: Any) -> Any: ...


def _safe_cognitive_inputs(inputs: dict[str, Any]) -> dict[str, Any]:
    """Traceable input sanitizer — dimensions only, never content."""
    payload = inputs.get("universal_input")
    if payload is None:
        return {}
    return {
        "chat_type": payload.chat_type,
        "previous_message_count": len(payload.previous_message_ids),
        "latest_message_count": len(payload.latest_message_ids),
    }


def _safe_cognitive_output(output: Any) -> dict[str, Any]:
    """Traceable output sanitizer — decision dimensions only."""
    run = getattr(output, "output", None)
    if run is None:
        return {}
    return {
        "parent_should_know": getattr(run, "parent_should_know", None),
        "notification_type": getattr(run, "notification_type", None),
        "evidence_count": len(getattr(run, "evidence_message_ids", ()) or ()),
    }


class GuardCognitiveAnalyzer:
    """The pinned cognitive runtime behind the Universal analyzer contract."""

    def __init__(
        self,
        provider: CognitiveProvider,
        *,
        model: str,
        timeout_seconds: float = DEFAULT_COGNITIVE_TIMEOUT_SECONDS,
        max_calls: int = DEFAULT_COGNITIVE_MAX_CALLS,
        max_concurrency: int = DEFAULT_COGNITIVE_MAX_CONCURRENCY,
        recorder: AiUsageRecorder | None = None,
    ) -> None:
        self._analyzer = GuardMyTeenCognitiveAnalyzer(
            provider,
            model=model,
            timeout_seconds=timeout_seconds,
            max_calls=max_calls,
            max_concurrency=max_concurrency,
        )
        self._model = model
        self._recorder = recorder
        # Frozen per-stage prompt hashes, computed once — the manifest is
        # the run's "prompt" so the existing adapter records its sha256 and
        # assessments carry the exact frozen policy fingerprints.
        self._prompt_hashes = dict(cognitive_prompt_hashes())
        self._prompt_manifest = json.dumps(
            self._prompt_hashes, sort_keys=True, ensure_ascii=False
        )
        self._prompt_manifest_sha256 = hashlib.sha256(
            self._prompt_manifest.encode()
        ).hexdigest()

    @property
    def model(self) -> str:
        return self._model

    @property
    def analyzer_version(self) -> str:
        return COGNITIVE_GUARD_ANALYZER_VERSION

    @property
    def prompt_version(self) -> str:
        return COGNITIVE_GUARD_PROMPT_VERSION

    @traceable(
        name="guard.analyzer.cognitive",
        client=tracing_client,
        process_inputs=_safe_cognitive_inputs,
        process_outputs=_safe_cognitive_output,
    )
    async def analyze_with_raw(
        self, universal_input: UniversalInput
    ) -> UniversalAnalysisRun:
        """Authoritative analysis.

        ``ready`` returns the adapted run. ``requires_review`` — a VALID
        but unresolved policy outcome (semantic uncertainty, not a
        technical failure) — raises :class:`AnalyzerReviewRequired` so the
        processor persists the outcome for human review and marks the
        batch processed without an automatic retry. Technical failures
        (``partial_alert`` — an established alert decision with invalid
        stage outputs, ``invalid_draft`` — message generation failed on a
        positive decision, ``unresolved`` — provider/deadline/budget/
        validation failures) raise :class:`CognitiveAnalysisError`: the
        batch stays pending, the worker backs off and retries, and any
        established alert decision is preserved in the pending batch
        until it delivers or fails loudly — never silently discarded.
        """
        run = await self._run(universal_input)
        if run.status == "requires_review":
            raise AnalyzerReviewRequired(self._review_diagnostics(run))
        if run.status != "ready" or run.output is None:
            raise CognitiveAnalysisError(
                "Cognitive analyzer did not produce a ready decision: "
                f"status={run.status} policy_decision={run.policy_decision} "
                f"failure_code={run.failure_code}"
            )
        return self._ready_run(universal_input, run)

    async def shadow_analyze(self, universal_input: UniversalInput) -> dict[str, Any]:
        """Evaluate the cognitive analyzer with no authoritative effect.

        Never raises: shadow telemetry records the outcome (dimensions
        only) while the Universal analyzer stays authoritative for the
        decision, notifications and judges.
        """
        try:
            run = await self._run(universal_input)
        except CognitiveAnalysisError as exc:
            _logger.warning(
                "cognitive shadow evaluation failed child_user_id=%s chat_id=%s",
                universal_input.child_user_id,
                universal_input.chat_id,
            )
            return self._shadow_failure_summary(exc)
        summary = self._shadow_summary(run)
        _logger.info(
            "cognitive shadow complete child_user_id=%s chat_id=%s status=%s "
            "policy_decision=%s parent_should_know=%s calls=%d",
            universal_input.child_user_id,
            universal_input.chat_id,
            run.status,
            run.policy_decision,
            summary["parent_should_know"],
            summary["call_count"],
        )
        return summary

    async def _run(self, universal_input: UniversalInput) -> Any:
        invocation_id = uuid4()
        started = time.perf_counter()
        try:
            run = await self._analyzer.analyze(universal_input.serialized)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._record_usage(
                universal_input,
                invocation_id=invocation_id,
                duration_ms=(time.perf_counter() - started) * 1000,
                status=AiUsageStatus.ERROR,
                error_type=type(exc).__name__,
                details=self._usage_details(
                    status="unresolved",
                    policy_decision="unresolved",
                    failure_code=type(exc).__name__,
                    calls_by_stage={},
                    effective_models=[],
                    analyzer_version=COGNITIVE_VERSION,
                ),
            )
            raise CognitiveAnalysisError(
                f"Cognitive analyzer request failed: {type(exc).__name__}: {exc}"
            ) from exc
        await self._record_usage(
            universal_input,
            invocation_id=invocation_id,
            duration_ms=(time.perf_counter() - started) * 1000,
            # requires_review is a COMPLETED analysis with an unresolved
            # policy outcome — a successful billable run, never an error
            # (and never counted as a negative in quality metrics).
            status=(
                AiUsageStatus.SUCCESS
                if run.status in ("ready", "requires_review")
                else AiUsageStatus.ERROR
            ),
            error_type=run.failure_code
            if run.status not in ("ready", "requires_review")
            else None,
            details=self._usage_details(
                status=run.status,
                policy_decision=run.policy_decision,
                failure_code=run.failure_code,
                calls_by_stage=dict(run.calls_by_stage),
                effective_models=list(run.effective_models),
                analyzer_version=run.analyzer_version,
            ),
            prompt_tokens=run.input_tokens,
            completion_tokens=run.output_tokens,
        )
        return run

    def _ready_run(
        self, universal_input: UniversalInput, run: Any
    ) -> UniversalAnalysisRun:
        """Adapt a ready cognitive decision to the Universal run contract.

        The output must pass the existing deterministic validation — any
        violation is an operational failure, never a negative decision.
        """
        output = UniversalGuardOutput.model_validate(run.output.model_dump())
        try:
            validate_universal_output(output, universal_input)
        except UniversalAnalysisError as exc:
            raise CognitiveAnalysisError(
                f"Cognitive output failed Echo validation: {exc}"
            ) from exc
        tokens = (
            run.input_tokens + run.output_tokens
            if run.input_tokens is not None and run.output_tokens is not None
            else None
        )
        diagnostics: dict[str, Any] = {
            "cognitive_status": run.status,
            "cognitive_policy_decision": run.policy_decision,
            "cognitive_failure_code": run.failure_code,
            "cognitive_analyzer_version": run.analyzer_version,
            "cognitive_package_revision": COGNITIVE_PACKAGE_REVISION,
            "cognitive_prompt_hashes": dict(self._prompt_hashes),
            "cognitive_prompt_sha256": self._prompt_manifest_sha256,
            "cognitive_effective_models": list(run.effective_models),
            "cognitive_calls_by_stage": dict(run.calls_by_stage),
            "cognitive_call_count": sum(run.calls_by_stage.values()),
            "cognitive_latency_ms": run.latency_ms,
            "cognitive_input_tokens": run.input_tokens,
            "cognitive_output_tokens": run.output_tokens,
        }
        _logger.info(
            "cognitive analyzer complete child_user_id=%s chat_id=%s status=%s "
            "policy_decision=%s parent_should_know=%s notification_type=%s "
            "evidence_count=%d calls=%d",
            universal_input.child_user_id,
            universal_input.chat_id,
            run.status,
            run.policy_decision,
            output.parent_should_know,
            output.notification_type,
            len(output.evidence_message_ids),
            diagnostics["cognitive_call_count"],
        )
        return UniversalAnalysisRun(
            output=output,
            model=run.model or self._model,
            raw_response=json.dumps(run.output.model_dump(), ensure_ascii=False),
            prompt=self._prompt_manifest,
            prompt_version=COGNITIVE_GUARD_PROMPT_VERSION,
            latency_ms=run.latency_ms,
            prompt_tokens=run.input_tokens,
            completion_tokens=run.output_tokens,
            total_tokens=tokens,
            batch_diagnostics=diagnostics,
        )

    def _review_diagnostics(self, run: Any) -> dict[str, Any]:
        """Dimension-level observability for a valid unresolved outcome.

        Carries everything the persisted review rows and later authorized
        human review need — never conversation content or stage traces.
        """
        return {
            "cognitive_status": run.status,
            "cognitive_policy_decision": run.policy_decision,
            "cognitive_failure_code": run.failure_code,
            "cognitive_analyzer_version": run.analyzer_version,
            "cognitive_package_revision": COGNITIVE_PACKAGE_REVISION,
            "cognitive_prompt_hashes": dict(self._prompt_hashes),
            "cognitive_prompt_sha256": self._prompt_manifest_sha256,
            "cognitive_effective_models": list(run.effective_models),
            "cognitive_calls_by_stage": dict(run.calls_by_stage),
            "cognitive_call_count": sum(run.calls_by_stage.values()),
            "cognitive_latency_ms": run.latency_ms,
            "cognitive_input_tokens": run.input_tokens,
            "cognitive_output_tokens": run.output_tokens,
            "model": run.model or self._model,
            "prompt_version": COGNITIVE_GUARD_PROMPT_VERSION,
            "analyzer_version": COGNITIVE_GUARD_ANALYZER_VERSION,
        }

    def _shadow_summary(self, run: Any) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "status": run.status,
            "policy_decision": run.policy_decision,
            "failure_code": run.failure_code,
            "analyzer_version": run.analyzer_version,
            "package_revision": COGNITIVE_PACKAGE_REVISION,
            "model": run.model or self._model,
            "effective_models": list(run.effective_models),
            "calls_by_stage": dict(run.calls_by_stage),
            "call_count": sum(run.calls_by_stage.values()),
            "prompt_sha256": self._prompt_manifest_sha256,
            "latency_ms": run.latency_ms,
            "input_tokens": run.input_tokens,
            "output_tokens": run.output_tokens,
            "parent_should_know": None,
            "notification_type": None,
        }
        if run.status == "ready" and run.output is not None:
            # Decision dimensions only — the shadow parent message is
            # never persisted or delivered.
            summary["parent_should_know"] = run.output.parent_should_know
            summary["notification_type"] = run.output.notification_type
        return summary

    def _shadow_failure_summary(self, exc: CognitiveAnalysisError) -> dict[str, Any]:
        return {
            "status": "unresolved",
            "policy_decision": "unresolved",
            "failure_code": "shadow_evaluation_failed",
            "analyzer_version": COGNITIVE_VERSION,
            "package_revision": COGNITIVE_PACKAGE_REVISION,
            "model": self._model,
            "effective_models": [],
            "calls_by_stage": {},
            "call_count": 0,
            "prompt_sha256": self._prompt_manifest_sha256,
            "latency_ms": None,
            "input_tokens": None,
            "output_tokens": None,
            "parent_should_know": None,
            "notification_type": None,
        }

    def _usage_details(
        self,
        *,
        status: str,
        policy_decision: str,
        failure_code: str | None,
        calls_by_stage: dict[str, int],
        effective_models: list[str],
        analyzer_version: str,
    ) -> dict[str, Any]:
        return {
            "cognitive_status": status,
            "cognitive_policy_decision": policy_decision,
            "cognitive_failure_code": failure_code,
            "cognitive_calls_by_stage": calls_by_stage,
            "cognitive_call_count": sum(calls_by_stage.values()),
            "cognitive_effective_models": effective_models,
            "cognitive_analyzer_version": analyzer_version,
            "cognitive_package_revision": COGNITIVE_PACKAGE_REVISION,
        }

    async def _record_usage(
        self,
        universal_input: UniversalInput,
        *,
        invocation_id: Any,
        duration_ms: float,
        status: str,
        error_type: str | None = None,
        details: dict[str, Any] | None = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
    ) -> None:
        """Record one billable cognitive analysis. Best-effort, never breaks analysis."""
        if self._recorder is None:
            return
        from echo_v2.services.reporting.ai_usage_recorder import (
            UsageContext,
            UsagePayload,
        )

        context = UsageContext(
            operation="guard_cognitive",
            provider="openai",
            model=self._model,
            child_user_id=universal_input.child_user_id or None,
            logical_ref=(
                f"guard_cognitive:{universal_input.child_user_id}:"
                f"{universal_input.chat_id}"
            ),
        )
        payload = UsagePayload(
            usage_type=AiUsageType.TOKENS,
            status=status,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=(
                prompt_tokens + completion_tokens
                if prompt_tokens is not None and completion_tokens is not None
                else None
            ),
            usage_details={
                **(details or {}),
                "input_message_count": len(universal_input.input_message_ids),
                "previous_message_count": len(universal_input.previous_message_ids),
                "latest_message_count": len(universal_input.latest_message_ids),
            },
            invocation_id=invocation_id,
            error_type=error_type if status == AiUsageStatus.ERROR else None,
            duration_ms=duration_ms,
        )
        await self._recorder.record(context, payload)


class ShadowCognitiveAnalyzer:
    """``cognitive_shadow`` arm — the Universal analyzer stays authoritative.

    Runs the frozen Universal analyzer for the authoritative decision and
    the cognitive analyzer alongside it for evaluation only. The shadow
    outcome is recorded as dimension-level diagnostics on the authoritative
    assessments — no additional notifications, incidents, judge jobs or
    assessment rows are produced by the cognitive run.
    """

    def __init__(
        self, *, primary: UniversalAnalyzer, cognitive: GuardCognitiveAnalyzer
    ) -> None:
        self._primary = primary
        self._cognitive = cognitive

    @property
    def analyzer_version(self) -> str:
        return self._primary.analyzer_version

    async def analyze_with_raw(
        self, universal_input: UniversalInput
    ) -> UniversalAnalysisRun:
        run = await self._primary.analyze_with_raw(universal_input)
        shadow = await self._cognitive.shadow_analyze(universal_input)
        return replace(
            run,
            batch_diagnostics={
                **(run.batch_diagnostics or {}),
                "cognitive_shadow": shadow,
            },
        )
