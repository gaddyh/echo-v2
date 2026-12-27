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

Observability (dimensions only — never conversation content, prompts,
stage inputs or generated drafts): a passive instrumentation layer wraps
the provider handed to the pinned runtime and records one billable
``ai_usage_events`` row per actual model call (operation
``guard_cognitive_stage`` — stage, actual model, tokens when reported,
duration, outcome, calculated cost, parent batch invocation, execution
mode, channel) as each call completes, so calls made before a batch fails
or times out stay in the ledger; severity and likelihood are correlated
by situation and harm identity (harm ids are situation-local); in-flight
calls cancelled by the batch deadline are recorded as attempts with
unknown usage and no fabricated cost, via persistence isolated from the
deadline. One additional non-billable ``guard_cognitive`` row per
batch (``ledger_role='batch_marker'``) carries the batch dimensions —
policy decision, runtime status, calls by stage, effective models and the
end-to-end latency — with no cost and no token columns (the batch totals
live in ``usage_details``), so aggregate and per-call usage never double
count. Historical pre-change batch rows keep their recorded costs. The
same dimensions flow into the mapped assessments' diagnostics and the
``guard.analysis.completed`` pipeline event.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections import Counter
from contextvars import ContextVar
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID, uuid4

import guardmyteen_ai.cognitive as _cognitive_runtime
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
from echo_v2.services.guard_cognitive_taxonomy import (
    COGNITIVE_BATCH_MARKER_LEDGER_ROLE,
    COGNITIVE_BATCH_OPERATION,
    COGNITIVE_COMMUNICATION_MODE_LABELS,
    COGNITIVE_CONVERSATION_ROLE_LABELS,
    COGNITIVE_EVENT_ROLE_LABELS,
    COGNITIVE_LIKELIHOOD_LABELS,
    COGNITIVE_PROVIDER_CALL_LEDGER_ROLE,
    COGNITIVE_REALITY_LABELS,
    COGNITIVE_SEVERITY_LABELS,
    COGNITIVE_STAGE_OPERATION,
    COGNITIVE_STAGE_SCHEMA_NAMES,
)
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
    "cognitive_judge_policy",
    "judge_situations_from_trace",
    "situation_count_from_trace",
]

_logger = logging.getLogger("echo_v2.services.guard_cognitive_analyzer")

#: The pinned ``guardmyteen_ai`` dependency revision (the pyproject.toml
#: direct reference). Asserted against pyproject.toml in tests so the
#: recorded revision can never drift from the installed pin. The
#: identity-pseudonymization pin bumps (4b36e35, ab6586a, b797978,
#: fbc28a0 and the Phase 2D strict-schema fix a7e7c48) left the
#: cognitive modules byte-identical to the original 979a50c pin;
#: d27bb05 changes the cognitive harm-identification validation
#: (context-only harms are filtered instead of invalidating the whole
#: identification output — the Phase 2E precondition fix); 89e8a67
#: makes the identity-pseudonymizer model deadline exclude the
#: semaphore queue wait (multi-chat batch fan-outs starved the queue
#: tail with spurious deadline_exceeded holds — the Phase 2E
#: production-shape replay finding). Prompts are unchanged and the
#: legacy identity prompt stays byte-identical.
#: f81f94b merges the partial-pseudonymization policy (a36d577 —
#: name-class failures are local refusals, never blocks; the
#: model-unavailable fallback taxonomy) and the deadline-semantics fix
#: (89e8a67) with the owner's Newsletter V2 integration line
#: (integration/echo-newsletter-v2-partial-pin): one runtime pin for
#: both workstreams. Prompts are unchanged; the legacy identity prompt
#: stays byte-identical. d386fa7 merges 0d345fa (immutable-context
#: anchors: previous messages are read-only for plan mentions — a
#: mention anchored to an immutable context message is refused locally
#: under the partial policy instead of holding the whole batch).
#: Prompts are unchanged; the legacy identity prompt stays
#: byte-identical. Cost note: the live production-shape WAHA replay
#: rose from 38 to 51 model calls (the fix repairs context-anchored
#: mentions with up to 2 bounded calls per affected conversation where
#: the pinned runtime held batches entirely) — the ~2000-call live
#: paired-cognitive comparison was not re-run (validated
#: deterministically; inputs frozen, v2 stage and cognitive policy
#: untouched), so production cost/quality impact is confirmed by
#: post-deploy monitoring, not by declaration.
#: f7b1019 upgrades the Newsletter V2 prompt only; the cognitive and
#: identity runtime is byte-identical to d386fa7.
#: 81be936 (lab PR #4, merged) adds STRUCTURED COGNITIVE FAILURE
#: DIAGNOSTICS only: ``CognitiveRun.failure_codes`` (every failed
#: validation rule, e.g. ``latest_mapping_invalid``,
#: ``understanding_invalid:<stage>``) and ``failure_details`` (mapping
#: diagnostics — expected/missing/duplicated message counts, invalid
#: refs, window sizes), dimensions only, never content;
#: ``failure_code`` carries the first failed rule for generic
#: unresolved outcomes while established statuses (partial_alert,
#: invalid_draft, deadline_exceeded, invalid_input,
#: invalid_echo_output, pipeline_failure) keep their values. Remapping
#: and automatic no_alert conversion were removed before the merge;
#: prompts, schemas and the deterministic policy are unchanged, and
#: the Echo adapter's marker keys (cognitive_failure_codes /
#: cognitive_failure_details) are now live.
COGNITIVE_PACKAGE_REVISION = "d63c8a76329b3c6ca9c169573b19c22615102421"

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


# Frozen taxonomy label sets (schema Literals of the pinned runtime — the
# contract tests pin these to the package's own schema constants).
_SEVERITY_VALUES = frozenset(COGNITIVE_SEVERITY_LABELS)
_LIKELIHOOD_VALUES = frozenset(COGNITIVE_LIKELIHOOD_LABELS)
_EVENT_ROLE_VALUES = frozenset(COGNITIVE_EVENT_ROLE_LABELS)
_CONVERSATION_ROLE_VALUES = frozenset(COGNITIVE_CONVERSATION_ROLE_LABELS)
_REALITY_VALUES = frozenset(COGNITIVE_REALITY_LABELS)
_COMMUNICATION_MODE_VALUES = frozenset(COGNITIVE_COMMUNICATION_MODE_LABELS)

#: The per-batch telemetry collector, active only around ``analyze()``.
#: Each batch runs in its own asyncio task context (package-internal
#: ``gather`` children inherit it), so concurrent batches never mix.
_collector_var: ContextVar[_CognitiveTelemetryCollector | None] = ContextVar(
    "echo_v2_guard_cognitive_collector", default=None
)


def _stage_decision(stage_result: Any) -> dict[str, Any] | None:
    """One understanding/risk stage's decision, when it ran validly."""
    if not isinstance(stage_result, dict) or not stage_result.get("valid"):
        return None
    decision = stage_result.get("decision")
    return dict(decision) if isinstance(decision, dict) else None


def _situation_policy_decision(harm_policies: list[str]) -> str:
    """Aggregate the recorded per-harm policy outcomes for ONE situation.

    Pure aggregation of the runtime's own recorded outcomes (the frozen
    policy itself is never recomputed): alert dominates, then review,
    then no_alert — mirroring the runtime's ``aggregate`` ordering for a
    single unit with no issues (the only units persisted by committed
    batches).
    """
    if "alert" in harm_policies:
        return "alert"
    if "review" in harm_policies:
        return "review"
    return "no_alert"


def judge_situations_from_trace(
    trace: Any,
) -> tuple[dict[str, Any], ...]:
    """Build the per-situation Cognitive Judge payloads from a run trace.

    The pinned runtime's opt-in ``trace`` (``{"cognitive": row,
    "draft": ...}``) carries the original focal conversations and stage
    outputs — sensitive content, so this runs ONLY when the Cognitive
    Judge is enabled, and the built payloads flow exclusively into judge
    job snapshots (the same retention-bound, operator-governed surface
    the Security/Exposure/Newsletter judges already use). They never
    enter diagnostics, telemetry or events. The parent-message draft is
    deliberately ignored.

    One payload per completed situation: the situation's analyzer input
    (isolated conversation + situation + mapped ids — the byte-exact
    staged input shape) and its complete analyzer output (every
    intermediate decision with reasons and evidence, the identified
    harms, per-harm severity/likelihood and recorded policy outcome, and
    the aggregated situation decision). Harm ids are situation-local
    and stay scoped by ``situation_key``.
    """
    if not isinstance(trace, dict):
        return ()
    row = trace.get("cognitive")
    if not isinstance(row, dict):
        return ()
    situations: list[dict[str, Any]] = []
    for report in row.get("units") or []:
        if not isinstance(report, dict):
            continue
        unit = report.get("unit")
        if not isinstance(unit, dict):
            continue
        situation = unit.get("situation")
        if not isinstance(situation, dict):
            continue
        situation_id = str(situation.get("id") or "").strip()
        conversation = unit.get("conversation")
        mapped_latest = unit.get("mapped_latest_ids")
        if not situation_id or not isinstance(conversation, dict):
            continue
        understanding = report.get("understanding")
        understanding = understanding if isinstance(understanding, dict) else {}
        identification = report.get("identification")
        identification = identification if isinstance(identification, dict) else {}
        identified_harms: list[dict[str, Any]] = []
        for harm in identification.get("harms") or []:
            if isinstance(harm, dict) and harm.get("id"):
                identified_harms.append(
                    {
                        "harm_id": str(harm["id"]),
                        "description": harm.get("description"),
                        "evidence_message_ids": list(
                            harm.get("evidence_message_ids") or []
                        ),
                    }
                )
        harm_assessments: list[dict[str, Any]] = []
        harm_policies: list[str] = []
        for record in report.get("harms") or []:
            if not isinstance(record, dict):
                continue
            harm = record.get("harm")
            if not isinstance(harm, dict) or not harm.get("id"):
                continue
            severity = _stage_decision(record.get("severity")) or {}
            likelihood = _stage_decision(record.get("likelihood")) or {}
            policy_outcome = record.get("policy")
            harm_policies.append(str(policy_outcome))
            harm_assessments.append(
                {
                    "harm_id": str(harm["id"]),
                    "description": harm.get("description"),
                    "evidence_message_ids": list(
                        harm.get("evidence_message_ids") or []
                    ),
                    "harm_severity": severity.get("harm_severity"),
                    "severity_reason": severity.get("reason"),
                    "severity_evidence_message_ids": list(
                        severity.get("evidence_message_ids") or []
                    ),
                    "harm_likelihood": likelihood.get("harm_likelihood"),
                    "likelihood_reason": likelihood.get("reason"),
                    "likelihood_evidence_message_ids": list(
                        likelihood.get("evidence_message_ids") or []
                    ),
                    "policy_outcome": policy_outcome,
                }
            )
        identification_decision = identification.get("decision")
        identification_decision = (
            identification_decision if isinstance(identification_decision, dict) else {}
        )
        analyzer_output = {
            "situation_id": situation_id,
            "analyzer_situation_decision": _situation_policy_decision(harm_policies),
            "batch_policy_decision": row.get("decision"),
            "understanding": {
                "identity": _stage_decision(understanding.get("identity")),
                "reality": _stage_decision(understanding.get("reality")),
                "mode": _stage_decision(understanding.get("mode")),
            },
            "identified_harms": identified_harms,
            "harm_assessments": harm_assessments,
            "identification_reason": identification_decision.get("reason"),
        }
        serialized_input = json.dumps(
            {
                "conversation": conversation,
                "situation": {
                    "id": situation_id,
                    "description": situation.get("description"),
                },
                "mapped_latest_ids": list(mapped_latest or []),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        situations.append(
            {
                "situation_key": situation_id,
                "serialized_input": serialized_input,
                "analyzer_output": analyzer_output,
            }
        )
    return tuple(situations)


def situation_count_from_trace(trace: Any) -> int:
    """Count the situations a run COMPLETED, from the trace's own units.

    Deliberately independent of :func:`judge_situations_from_trace`:
    the coverage denominator counts every unit the pinned runtime
    completed for a situation (a valid situation id), while judge
    payload extraction additionally requires the isolated staged
    conversation — a unit the payload builder skips (or a payload
    extraction failure) still counts here, so judge coverage reports
    it as never-enrolled instead of silently shrinking the population.
    Fully defensive: any malformed shape counts as zero situations,
    never raises.
    """
    if not isinstance(trace, dict):
        return 0
    row = trace.get("cognitive")
    if not isinstance(row, dict):
        return 0
    count = 0
    for report in row.get("units") or []:
        if not isinstance(report, dict):
            continue
        unit = report.get("unit")
        if not isinstance(unit, dict):
            continue
        situation = unit.get("situation")
        if isinstance(situation, dict) and str(situation.get("id") or "").strip():
            count += 1
    return count


_JUDGE_POLICY_CACHE: str | None = None


def cognitive_judge_policy() -> str:
    """The Cognitive Judge's analyzer policy — the pinned runtime's own
    frozen stage prompts and deterministic alert policy, serialized once.

    Derived from the installed ``guardmyteen_ai`` pin (never re-written
    here, so no alternative taxonomy or policy can drift in): the
    identity/reality/mode/harm-identification/severity/likelihood stage
    prompts and the full severity×likelihood policy table computed via
    the package's own ``policy`` function. A missing attribute fails
    loudly at first use — the judge never runs on a fabricated policy.
    """
    global _JUDGE_POLICY_CACHE
    if _JUDGE_POLICY_CACHE is not None:
        return _JUDGE_POLICY_CACHE
    # Direct attribute access on the pinned runtime: a renamed or removed
    # stage prompt fails loudly (AttributeError) instead of silently
    # producing a partial policy.
    prompts = {
        "identity_stage_policy": _cognitive_runtime.focal_PROMPT,
        "reality_stage_policy": _cognitive_runtime.understanding_REALITY_PROMPT,
        "communication_mode_stage_policy": _cognitive_runtime.understanding_MODE_PROMPT,
        "harm_identification_stage_policy": _cognitive_runtime.identification_PROMPT,
        "severity_stage_policy": _cognitive_runtime.severity_PROMPT,
        "likelihood_stage_policy": _cognitive_runtime.risk_PROMPTS["likelihood"],
    }
    severity_labels = list(COGNITIVE_SEVERITY_LABELS)
    likelihood_labels = list(COGNITIVE_LIKELIHOOD_LABELS)
    policy_function = _cognitive_runtime.policy
    table: list[dict[str, str]] = []
    for severity in severity_labels:
        for likelihood in likelihood_labels:
            table.append(
                {
                    "harm_severity": severity,
                    "harm_likelihood": likelihood,
                    "policy_outcome": str(policy_function(severity, likelihood)),
                }
            )
    _JUDGE_POLICY_CACHE = json.dumps(
        {
            "analyzer_version": COGNITIVE_VERSION,
            "harm_severity_labels": severity_labels,
            "harm_likelihood_labels": likelihood_labels,
            "deterministic_alert_policy": table,
            **prompts,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return _JUDGE_POLICY_CACHE


def _situation_key(decision_type: Any) -> tuple[str, ...] | None:
    """A stable per-situation key derived from the pinned stage schema.

    The runtime builds each risk-assessment schema per (situation, harm):
    the ``evidence_message_ids`` Literal enumerates exactly that
    situation's isolated message ids, so the enum identifies the
    situation without ever reading the request content. Correlating
    severity and likelihood by (situation, harm) keeps repeated harm ids
    (they are situation-local, e.g. two ``H1`` in different situations)
    from cross-pairing — including when one side of an assessment fails.
    Returns ``None`` when the schema cannot be read: no pairing is
    attempted (the counterpart stays NULL — never fabricated).

    A one-id Literal serializes as ``items.const`` (pydantic collapses
    single-element enums), so both shapes are read — a single-message
    situation is as identifiable as any other.
    """
    try:
        schema = decision_type.model_json_schema()
        prop = (schema.get("properties") or {}).get("evidence_message_ids") or {}
        items = prop.get("items") or {}
        enum = items.get("enum")
        if isinstance(enum, list) and enum:
            return tuple(str(value) for value in enum)
        const = items.get("const")
        if isinstance(const, str) and const:
            return (const,)
    except Exception:  # noqa: BLE001 — defensive: never break telemetry
        return None
    return None


class _CognitiveTelemetryCollector:
    """Per-batch telemetry collector — dimensions only, never content.

    Set as a ContextVar around each ``analyze()`` call. The instrumented
    provider reports every actual model call here; the collector persists
    one billable ``guard_cognitive_stage`` ledger row per call as it
    completes (so calls made before a batch fails or times out stay in the
    ledger) and aggregates the taxonomy dimensions the adapter merges into
    the batch diagnostics. Severity and likelihood are correlated by
    (situation, harm) identity: harm ids are situation-local, and the
    situation is derived from the pinned stage schema's evidence-window
    enum, so repeated harm ids across situations never cross-pair —
    including when one assessment side fails (the counterpart stays
    NULL, never fabricated).

    Every method is exception-guarded: telemetry can never affect the
    analyzer decision path.
    """

    def __init__(
        self,
        *,
        parent_invocation_id: UUID,
        child_user_id: str | None,
        chat_id: str,
        channel: str,
        execution_mode: str,
        model: str,
        recorder: AiUsageRecorder | None,
    ) -> None:
        self._parent_invocation_id = parent_invocation_id
        self._child_user_id = child_user_id or None
        self._chat_id = chat_id
        self._channel = channel
        self._execution_mode = execution_mode
        self._model = model
        self._recorder = recorder
        self._call_index = 0
        self._finalized = False
        self._background_tasks: set[asyncio.Task[None]] = set()
        self.invalid_label_count = 0
        self.harm_assessments: list[dict[str, Any]] = []
        # Pending severity/likelihood halves keyed by (situation key,
        # harm id) — harm ids are situation-local, so the situation
        # identity (derived from the stage schema) keeps repeated ids in
        # different situations from cross-pairing.
        self._pending_harms: dict[tuple[Any, ...], dict[str, Any]] = {}
        self.stage_call_counts: Counter[str] = Counter()
        self.models: set[str] = set()
        self.event_role_counts: Counter[str] = Counter()
        self.conversation_role_counts: Counter[str] = Counter()
        self.reality_counts: Counter[str] = Counter()
        self.communication_mode_counts: Counter[str] = Counter()

    # -- provider-call recording (billable, one row per actual call) ------

    async def record_call(
        self,
        *,
        schema_name: str,
        started: float,
        result: Any = None,
        error: BaseException | None = None,
        decision_type: Any = None,
    ) -> None:
        """Record one provider call. Best-effort — never raises."""
        try:
            stage = COGNITIVE_STAGE_SCHEMA_NAMES.get(schema_name, schema_name)
            self.stage_call_counts[stage] += 1
            if result is not None and getattr(result, "model", None):
                self.models.add(result.model)
            await self._persist_call(stage, schema_name, started, result, error)
        except Exception:
            _logger.exception(
                "cognitive stage telemetry failed schema_name=%s", schema_name
            )
        if result is not None:
            try:
                self._observe(stage, result, decision_type)
            except Exception:
                _logger.exception(
                    "cognitive stage observation failed schema_name=%s", schema_name
                )

    async def _persist_call(
        self,
        stage: str,
        schema_name: str,
        started: float,
        result: Any,
        error: BaseException | None,
    ) -> None:
        if self._recorder is None:
            return
        from echo_v2.services.reporting.ai_usage_recorder import (
            UsageContext,
            UsagePayload,
            extract_cache_usage,
        )

        duration_ms = (time.perf_counter() - started) * 1000
        cached_tokens, cache_details = extract_cache_usage(result)
        prompt_tokens = result.input_tokens if result is not None else None
        completion_tokens = result.output_tokens if result is not None else None
        self._call_index += 1
        context = UsageContext(
            operation=COGNITIVE_STAGE_OPERATION,
            provider="openai",
            model=(result.model if result is not None else None) or self._model,
            child_user_id=self._child_user_id,
            logical_ref=(
                f"guard_cognitive_stage:{self._child_user_id}:{self._chat_id}"
            ),
            cache_group=(
                f"guard_cognitive:{self._child_user_id}:{self._chat_id}:{stage}"
            ),
        )
        payload = UsagePayload(
            usage_type=AiUsageType.TOKENS,
            status=AiUsageStatus.SUCCESS if error is None else AiUsageStatus.ERROR,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=(
                prompt_tokens + completion_tokens
                if prompt_tokens is not None and completion_tokens is not None
                else None
            ),
            cached_tokens=cached_tokens,
            usage_details={
                **cache_details,
                "stage": stage,
                "schema_name": schema_name,
                "parent_invocation_id": str(self._parent_invocation_id),
                "execution_mode": self._execution_mode,
                "channel": self._channel,
                "analyzer_version": COGNITIVE_VERSION,
                "prompt_version": COGNITIVE_GUARD_PROMPT_VERSION,
                "package_revision": COGNITIVE_PACKAGE_REVISION,
                "call_index": self._call_index,
                "ledger_role": COGNITIVE_PROVIDER_CALL_LEDGER_ROLE,
                "token_telemetry": (
                    "reported"
                    if prompt_tokens is not None or completion_tokens is not None
                    else "missing"
                ),
            },
            invocation_id=uuid4(),
            error_type=type(error).__name__ if error is not None else None,
            duration_ms=duration_ms,
        )
        await self._recorder.record(context, payload)

    def record_cancelled(self, *, schema_name: str, started: float) -> None:
        """Record an in-flight provider attempt cancelled by the batch
        deadline — an attempt with unknown usage, never a fabricated cost.

        The attempt is counted synchronously (the runtime's meter already
        counted it); its persistence is scheduled as an isolated background
        task so telemetry can never block or extend the analyzer's
        deadline path. Best-effort — never raises.
        """
        try:
            stage = COGNITIVE_STAGE_SCHEMA_NAMES.get(schema_name, schema_name)
            self.stage_call_counts[stage] += 1
            self._call_index += 1
            call_index = self._call_index
            task: asyncio.Task[None] = asyncio.get_running_loop().create_task(
                self._persist_cancelled(stage, schema_name, started, call_index)
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        except Exception:
            _logger.exception(
                "cognitive cancelled-attempt telemetry failed schema_name=%s",
                schema_name,
            )

    async def _persist_cancelled(
        self,
        stage: str,
        schema_name: str,
        started: float,
        call_index: int,
    ) -> None:
        if self._recorder is None:
            return
        from echo_v2.services.reporting.ai_usage_recorder import (
            UsageContext,
            UsagePayload,
        )

        context = UsageContext(
            operation=COGNITIVE_STAGE_OPERATION,
            provider="openai",
            # The configured model — the actual serving model for a
            # cancelled request is unknown.
            model=self._model,
            child_user_id=self._child_user_id,
            logical_ref=(
                f"guard_cognitive_stage:{self._child_user_id}:{self._chat_id}"
            ),
            cache_group=(
                f"guard_cognitive:{self._child_user_id}:{self._chat_id}:{stage}"
            ),
        )
        payload = UsagePayload(
            usage_type=AiUsageType.TOKENS,
            status=AiUsageStatus.ERROR,
            # Usage unknown — cost is NOT estimated (no fallback token
            # assumptions for a cancelled request).
            prompt_tokens=None,
            completion_tokens=None,
            total_tokens=None,
            cached_tokens=None,
            billable=False,
            usage_details={
                "stage": stage,
                "schema_name": schema_name,
                "parent_invocation_id": str(self._parent_invocation_id),
                "execution_mode": self._execution_mode,
                "channel": self._channel,
                "analyzer_version": COGNITIVE_VERSION,
                "prompt_version": COGNITIVE_GUARD_PROMPT_VERSION,
                "package_revision": COGNITIVE_PACKAGE_REVISION,
                "call_index": call_index,
                "ledger_role": COGNITIVE_PROVIDER_CALL_LEDGER_ROLE,
                "token_telemetry": "missing",
                "cancelled": True,
            },
            invocation_id=uuid4(),
            error_type="CancelledError",
            duration_ms=(time.perf_counter() - started) * 1000,
        )
        await self._recorder.record(context, payload)

    # -- taxonomy observation (labels/ids only, never content) ------------

    def _observe(self, stage: str, result: Any, decision_type: Any) -> None:
        decision = getattr(result, "decision", None)
        if decision is None:
            return
        if stage == "severity":
            harm_id = self._single_label(decision, "harm_id")
            value = self._single_label(decision, "harm_severity", _SEVERITY_VALUES)
            if harm_id is not None and value is not None:
                self._observe_harm(
                    _situation_key(decision_type), harm_id, "severity", value
                )
        elif stage == "likelihood":
            harm_id = self._single_label(decision, "harm_id")
            value = self._single_label(decision, "harm_likelihood", _LIKELIHOOD_VALUES)
            if harm_id is not None and value is not None:
                self._observe_harm(
                    _situation_key(decision_type), harm_id, "likelihood", value
                )
        elif stage == "identity":
            self._count_labels(
                decision, "event_role", _EVENT_ROLE_VALUES, self.event_role_counts
            )
            self._count_labels(
                decision,
                "conversation_role",
                _CONVERSATION_ROLE_VALUES,
                self.conversation_role_counts,
            )
        elif stage == "reality":
            self._count_labels(
                decision, "reality_status", _REALITY_VALUES, self.reality_counts
            )
        elif stage == "mode":
            self._count_labels(
                decision,
                "communication_mode",
                _COMMUNICATION_MODE_VALUES,
                self.communication_mode_counts,
            )
        # The parent-draft call records usage only — its generated content
        # is never observed or stored.

    def _observe_harm(
        self,
        situation_key: tuple[str, ...] | None,
        harm_id: str,
        field: str,
        value: str,
    ) -> None:
        if situation_key is None:
            # No schema-derived situation identity — never guess a
            # pairing; record the observed side with a NULL counterpart.
            record: dict[str, Any] = {
                "harm_id": harm_id,
                "severity": None,
                "likelihood": None,
            }
            record[field] = value
            self.harm_assessments.append(record)
            return
        key = (situation_key, harm_id)
        pending = self._pending_harms.get(key)
        if pending is not None:
            if pending.get(field) is None:
                pending[field] = value
                if (
                    pending.get("severity") is not None
                    and pending.get("likelihood") is not None
                ):
                    self.harm_assessments.append(pending)
                    self._pending_harms.pop(key, None)
                return
            # A duplicate side for an open record cannot occur under the
            # pinned sequential dispatch — close the open record as-is (the
            # missing counterpart stays None, never fabricated) and open a
            # fresh record for the new occurrence.
            self.harm_assessments.append(pending)
        fresh: dict[str, Any] = {
            "harm_id": harm_id,
            "severity": None,
            "likelihood": None,
        }
        fresh[field] = value
        self._pending_harms[key] = fresh

    def _single_label(
        self,
        decision: Any,
        field: str,
        allowed: frozenset[str] | None = None,
    ) -> str | None:
        value = getattr(decision, field, None)
        if not isinstance(value, str) or not value:
            if value is not None:
                self.invalid_label_count += 1
            return None
        if allowed is not None and value not in allowed:
            self.invalid_label_count += 1
            return None
        return value

    def _count_labels(
        self,
        decision: Any,
        field: str,
        allowed: frozenset[str],
        counts: Counter[str],
    ) -> None:
        values = getattr(decision, field, None)
        if not isinstance(values, list):
            if values is not None:
                self.invalid_label_count += 1
            return
        for value in values:
            if isinstance(value, str) and value in allowed:
                counts[value] += 1
            else:
                self.invalid_label_count += 1

    def dimensions(self) -> dict[str, Any]:
        """Batch-level taxonomy dimensions (labels/ids only, never content).

        Idempotent — the first call finalizes the severity/likelihood
        pairing (an unpaired side stays ``None``, never fabricated).
        """
        if not self._finalized:
            self._finalized = True
            self.harm_assessments.extend(self._pending_harms.values())
            self._pending_harms.clear()
        return {
            "cognitive_harm_assessments": [
                dict(record) for record in self.harm_assessments
            ],
            "cognitive_event_role_counts": dict(self.event_role_counts),
            "cognitive_conversation_role_counts": dict(self.conversation_role_counts),
            "cognitive_reality_counts": dict(self.reality_counts),
            "cognitive_communication_mode_counts": dict(self.communication_mode_counts),
            "cognitive_invalid_label_count": self.invalid_label_count,
        }


class _InstrumentedCognitiveProvider:
    """Pass-through provider instrumentation — observes, never interferes.

    Wraps the provider handed to the pinned runtime (the package's meter
    sits above it, so every actual model call flows through here). Each
    call is reported to the active per-batch collector for immediate
    per-call ledger persistence and taxonomy observation. Telemetry is
    best-effort and exception-guarded; provider errors and cancellation
    propagate unchanged, and a telemetry failure can never change the
    analyzer outcome. In-flight calls cancelled by the batch deadline are
    recorded as attempts with unknown usage (no fabricated cost) via an
    isolated background task that can never block the deadline path.
    """

    def __init__(self, provider: CognitiveProvider) -> None:
        self._provider = provider

    async def complete_structured(self, **kwargs: Any) -> Any:
        collector = _collector_var.get()
        if collector is None:
            # No active batch context (not expected) — pure pass-through.
            _logger.debug("cognitive provider call outside a batch context")
            return await self._provider.complete_structured(**kwargs)
        schema_name = str(kwargs.get("schema_name") or "")
        started = time.perf_counter()
        try:
            result = await self._provider.complete_structured(**kwargs)
        except asyncio.CancelledError:
            collector.record_cancelled(schema_name=schema_name, started=started)
            raise
        except BaseException as exc:  # recorded, then re-raised unchanged
            await collector.record_call(
                schema_name=schema_name,
                started=started,
                error=exc,
                decision_type=kwargs.get("decision_type"),
            )
            raise
        await collector.record_call(
            schema_name=schema_name,
            started=started,
            result=result,
            decision_type=kwargs.get("decision_type"),
        )
        return result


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
        execution_mode: str = "production",
        collect_judge_trace: bool = False,
        alternative_identities: bool = False,
    ) -> None:
        if execution_mode not in ("production", "shadow"):
            raise ValueError(f"Invalid cognitive execution mode: {execution_mode!r}")
        # Opt-in judge trace: requests the pinned runtime's ``trace``
        # (sensitive original conversations and stage outputs) ONLY when
        # the Cognitive Judge is enabled, and exclusively to build judge
        # job payloads — never diagnostics or telemetry. Shadow runs
        # never collect it.
        self._collect_judge_trace = collect_judge_trace
        # The provider is wrapped by the passive instrumentation layer so
        # every actual model call is recorded per stage (the package's
        # meter sits above the wrapper — no package change).
        self._analyzer = GuardMyTeenCognitiveAnalyzer(
            _InstrumentedCognitiveProvider(provider),
            model=model,
            timeout_seconds=timeout_seconds,
            max_calls=max_calls,
            max_concurrency=max_concurrency,
            # Stable-pseudonymized opt-in: explains slash-separated
            # alternative identity tokens in the identity stage prompt.
            # Off (legacy default) keeps the exact historical prompt.
            alternative_identities=alternative_identities,
        )
        self._model = model
        self._recorder = recorder
        self._execution_mode = execution_mode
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

    @property
    def prompt_hashes(self) -> dict[str, str]:
        """The frozen per-stage prompt hashes (dimension telemetry only)."""
        return dict(self._prompt_hashes)

    @property
    def prompt_manifest_sha256(self) -> str:
        return self._prompt_manifest_sha256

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
        run, collector = await self._run(universal_input)
        if run.status == "requires_review":
            judge_situations, situation_count = self._judge_trace_outcome(run)
            raise AnalyzerReviewRequired(
                self._review_diagnostics(run, collector, situation_count),
                judge_situations,
            )
        if run.status != "ready" or run.output is None:
            raise CognitiveAnalysisError(
                "Cognitive analyzer did not produce a ready decision: "
                f"status={run.status} policy_decision={run.policy_decision} "
                f"failure_code={run.failure_code}"
            )
        return self._ready_run(universal_input, run, collector)

    async def shadow_analyze(self, universal_input: UniversalInput) -> dict[str, Any]:
        """Evaluate the cognitive analyzer with no authoritative effect.

        Never raises: shadow telemetry records the outcome (dimensions
        only) while the Universal analyzer stays authoritative for the
        decision, notifications and judges.
        """
        try:
            run, collector = await self._run(universal_input)
        except CognitiveAnalysisError as exc:
            _logger.warning(
                "cognitive shadow evaluation failed child_user_id=%s chat_id=%s",
                universal_input.child_user_id,
                universal_input.chat_id,
            )
            return self._shadow_failure_summary(exc)
        summary = self._shadow_summary(run, collector)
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

    async def _run(
        self, universal_input: UniversalInput
    ) -> tuple[Any, _CognitiveTelemetryCollector]:
        invocation_id = uuid4()
        started = time.perf_counter()
        collector = _CognitiveTelemetryCollector(
            parent_invocation_id=invocation_id,
            child_user_id=universal_input.child_user_id,
            chat_id=universal_input.chat_id,
            channel=universal_input.chat_type,
            execution_mode=self._execution_mode,
            model=self._model,
            recorder=self._recorder,
        )
        token = _collector_var.set(collector)
        try:
            try:
                run = await self._analyzer.analyze(
                    universal_input.serialized,
                    include_trace=self._collect_judge_trace,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # The collector carries the calls that completed before the
                # failure (each already persisted as its own ledger row).
                dimensions = collector.dimensions()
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
                        calls_by_stage=dict(collector.stage_call_counts),
                        effective_models=sorted(collector.models),
                        analyzer_version=COGNITIVE_VERSION,
                        extra=dimensions,
                    ),
                )
                raise CognitiveAnalysisError(
                    f"Cognitive analyzer request failed: {type(exc).__name__}: {exc}"
                ) from exc
        finally:
            _collector_var.reset(token)
        dimensions = collector.dimensions()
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
                failure_codes=getattr(run, "failure_codes", None) or None,
                failure_details=getattr(run, "failure_details", None) or None,
                unmapped_situation_ids=getattr(run, "unmapped_situation_ids", None)
                or None,
                extra={
                    **dimensions,
                    "cognitive_input_tokens": run.input_tokens,
                    "cognitive_output_tokens": run.output_tokens,
                },
            ),
        )
        return run, collector

    def _judge_trace_outcome(self, run: Any) -> tuple[tuple[dict[str, Any], ...], int]:
        """(judge payloads, completed situation count) from a run trace.

        Both extractions are best-effort and fully isolated from the
        production path: a payload-extraction failure (or a unit the
        payload builder cannot stage) logs and yields no payloads for
        it, while the situation count keeps counting every completed
        situation independently — so judge coverage reports the gap
        instead of the analysis failing. Never raises; never called
        when the judge is disabled (no trace is requested then).
        """
        if not self._collect_judge_trace:
            return (), 0
        try:
            payloads = judge_situations_from_trace(run.trace)
        except Exception:
            _logger.exception(
                "cognitive judge trace extraction failed; the situations "
                "stay unjudged and the analysis is unaffected"
            )
            payloads = ()
        try:
            count = situation_count_from_trace(run.trace)
        except Exception:
            _logger.exception(
                "cognitive situation count extraction failed; falling back "
                "to the extracted judge payload count"
            )
            count = len(payloads)
        return payloads, count

    def _ready_run(
        self,
        universal_input: UniversalInput,
        run: Any,
        collector: _CognitiveTelemetryCollector,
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
        judge_situations, situation_count = self._judge_trace_outcome(run)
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
            # Situation count (a dimension, never content): the coverage
            # denominator for the Cognitive Judge — every completed
            # situation the batch discovered (counted independently of
            # judge payload extraction), including situations whose
            # payload extraction or judge enrollment fails.
            "cognitive_situation_count": situation_count,
            **collector.dimensions(),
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
            judge_situations=judge_situations,
        )

    def _review_diagnostics(
        self,
        run: Any,
        collector: _CognitiveTelemetryCollector,
        situation_count: int = 0,
    ) -> dict[str, Any]:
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
            # Coverage denominator (same dimension as the ready path):
            # every completed situation, counted independently of judge
            # payload extraction and enrolled or not.
            "cognitive_situation_count": situation_count,
            "model": run.model or self._model,
            "prompt_version": COGNITIVE_GUARD_PROMPT_VERSION,
            "analyzer_version": COGNITIVE_GUARD_ANALYZER_VERSION,
            **collector.dimensions(),
        }

    def _shadow_summary(
        self, run: Any, collector: _CognitiveTelemetryCollector
    ) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "status": run.status,
            "policy_decision": run.policy_decision,
            "failure_code": run.failure_code,
            "failure_codes": list(getattr(run, "failure_codes", ()) or ()),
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
            **collector.dimensions(),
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
        failure_codes: tuple[str, ...] | list[str] | None = None,
        failure_details: dict[str, Any] | None = None,
        unmapped_situation_ids: tuple[str, ...] | list[str] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        details: dict[str, Any] = {
            "cognitive_status": status,
            "cognitive_policy_decision": policy_decision,
            "cognitive_failure_code": failure_code,
            "cognitive_calls_by_stage": calls_by_stage,
            "cognitive_call_count": sum(calls_by_stage.values()),
            "cognitive_effective_models": effective_models,
            "cognitive_analyzer_version": analyzer_version,
            "cognitive_package_revision": COGNITIVE_PACKAGE_REVISION,
        }
        # Structured failure taxonomy — prepared for the revised AI
        # package (every failed validation rule plus mapping diagnostics,
        # dimensions only, never content). Inert with the current pin:
        # the runtime reports none of these fields, so no key is
        # fabricated and the generic failure_code stays the surface.
        if failure_codes:
            details["cognitive_failure_codes"] = list(failure_codes)
        if failure_details:
            details["cognitive_failure_details"] = dict(failure_details)
        if unmapped_situation_ids:
            details["cognitive_unmapped_situation_count"] = len(unmapped_situation_ids)
        return {**details, **(extra or {})}

    async def _record_usage(
        self,
        universal_input: UniversalInput,
        *,
        invocation_id: Any,
        duration_ms: float,
        status: str,
        error_type: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Record the non-billable cognitive batch marker.

        The marker carries the batch dimensions — window processing, the
        policy decision, runtime status, calls by stage and the end-to-end
        latency. Its usage and cost are fully represented by the per-call
        ``guard_cognitive_stage`` rows the instrumented provider persists
        as each call completes: the marker records with ``billable=False``
        (cost NULL, token columns NULL — the batch token totals live in
        ``usage_details``), so no batch is ever counted twice. Historical
        pre-change marker rows keep their recorded costs and tokens
        untouched. Best-effort, never breaks analysis.
        """
        if self._recorder is None:
            return
        from echo_v2.services.reporting.ai_usage_recorder import (
            UsageContext,
            UsagePayload,
        )

        context = UsageContext(
            operation=COGNITIVE_BATCH_OPERATION,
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
            usage_details={
                **(details or {}),
                "input_message_count": len(universal_input.input_message_ids),
                "previous_message_count": len(universal_input.previous_message_ids),
                "latest_message_count": len(universal_input.latest_message_ids),
                "ledger_role": COGNITIVE_BATCH_MARKER_LEDGER_ROLE,
            },
            invocation_id=invocation_id,
            error_type=error_type if status == AiUsageStatus.ERROR else None,
            duration_ms=duration_ms,
            billable=False,
        )
        try:
            await self._recorder.record(context, payload)
        except Exception:
            # Telemetry can never break the analysis path.
            _logger.exception(
                "cognitive batch marker persistence failed invocation_id=%s",
                invocation_id,
            )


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
