"""AiUsageRecorder — builds and persists billable AI usage events.

The recorder is the single entry point for cost capture. Each AI call
site (analyzer, media summarizer, transcriber) calls the recorder with a
:class:`UsageContext` and the raw provider usage payload; the recorder
generates the ``invocation_id`` (or accepts one from the call site for
per-attempt granularity), asks :class:`PricingService` for the
``(cost, cost_source)``, builds the :class:`AiUsageEvent`, and persists
it via the :class:`AiUsageEventRepository`.

Recording is **best-effort**: a persistence failure is logged and
swallowed (same pattern as ``MediaEnrichmentService._record_event``),
never breaking the analysis path. The failure is visible operationally
via the ``error_count`` counter and structured log — not silently
treated as zero cost.

``recorder=None`` means disabled (tests / opt-out). There is no
log-only fallback recorder — silent log substitution produces
misleading totals.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from echo_v2.domain.ai_usage_event import (
    AiCostSource,
    AiUsageEvent,
    AiUsageType,
)
from echo_v2.persistence.ai_usage_events import AiUsageEventRepository
from echo_v2.services.reporting.pricing_service import PricingService

__all__ = [
    "AiUsageRecorder",
    "UsageContext",
    "UsagePayload",
    "extract_cache_usage",
    "extract_cached_tokens",
]

_logger = logging.getLogger("echo_v2.services.reporting.ai_usage_recorder")


@dataclass(frozen=True)
class UsageContext:
    """Lightweight context passed to the recorder for each AI operation.

    Attributes:
        operation: ``guard_security`` | ``guard_exposure`` | ``media_image``
            | ``media_document`` | ``media_video`` | ``media_link`` |
            ``media_audio`` | ``guard_incident_match`` | ``wfm_analyzer`` |
            ``summary_rewriter`` | ``time_parser`` | ``analysis_judge`` |
            ``guard_universal`` | ``guard_cognitive`` (batch marker) |
            ``guard_cognitive_stage`` (one row per actual cognitive model
            call) | ``other``.
        provider: ``openai`` | ``google`` | ``modal``.
        model: Actual model id invoked.
        child_user_id: The monitored child, or ``None`` for shared /
            unattributed operations.
        logical_ref: Optional grouping key for debugging (e.g.
            ``guard_security:{child_id}:{chat_id}:{target_version}``).
        cache_group: Optional chat-scoped grouping key used only by the
            Operations Center prompt-cache elapsed-time metrics. Call sites
            whose ``logical_ref`` is not chat-scoped (e.g. judges keyed by
            assessment id) set this instead; ``logical_ref`` is unchanged.
        pipeline_event_id: Optional link to ``pipeline_events.id``.
    """

    operation: str
    provider: str
    model: str
    child_user_id: str | None = None
    logical_ref: str | None = None
    cache_group: str | None = None
    pipeline_event_id: str | None = None


@dataclass
class UsagePayload:
    """Raw provider usage + call outcome, normalized by the call site.

    Attributes:
        usage_type: ``tokens`` | ``gpu_seconds`` | ``audio_seconds`` |
            ``image_units``.
        status: ``success`` | ``error``.
        prompt_tokens: Provider-reported prompt tokens.
        completion_tokens: Provider-reported completion tokens.
        cached_tokens: Provider-reported cached input tokens.
        total_tokens: Provider-reported total tokens.
        usage_details: Provider-specific measurements (e.g.
            ``audio_duration_seconds``, ``processing_seconds``, ``gpu_type``,
            ``image_count``).
        provider_request_id: Provider's request id.
        error_type: Exception type name when ``status`` is ``error``.
        invocation_id: Fresh UUID per actual provider call. When ``None``,
            the recorder generates one.
        duration_ms: Wall-clock provider-call latency when measured in-run.
        billable: ``False`` marks a non-billable ledger marker — a row that
            represents a batch/summary dimension record whose usage is fully
            carried by other priced rows (the cognitive batch marker). Such
            rows persist with ``estimated_cost_usd`` NULL and
            ``cost_source='unknown'`` without fallback pricing, and carry
            ``usage_details['ledger_role']='batch_marker'`` set by the call
            site so they stay distinguishable from provider calls whose cost
            is genuinely unknown.
    """

    usage_type: str
    status: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    total_tokens: int | None = None
    usage_details: dict[str, Any] = field(default_factory=dict)
    provider_request_id: str | None = None
    error_type: str | None = None
    invocation_id: UUID | None = None
    duration_ms: float | None = None
    billable: bool = True


def _usage_attr(obj: Any, name: str) -> Any:
    """Read ``name`` from a provider usage object (attribute or mapping)."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _usage_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def extract_cached_tokens(usage: Any) -> int | None:
    """Best-effort cached input-token count across providers.

    OpenAI Chat Completions reports ``usage.prompt_tokens_details.cached_tokens``
    and the Responses API ``usage.input_tokens_details.cached_tokens``;
    Gemini reports ``usage_metadata.cached_content_token_count``; Anthropic-style
    payloads report ``cache_read_input_tokens``. A normalized carrier may also
    expose a top-level ``cached_tokens`` or ``cached_input_tokens`` attribute.
    Returns ``None`` when the
    provider did not report cache telemetry — distinct from a reported ``0``.
    """
    if usage is None:
        return None
    details = _usage_attr(usage, "prompt_tokens_details")
    responses_details = _usage_attr(usage, "input_tokens_details")
    for value in (
        _usage_attr(details, "cached_tokens"),
        _usage_attr(responses_details, "cached_tokens"),
        _usage_attr(usage, "cached_content_token_count"),
        _usage_attr(usage, "cache_read_input_tokens"),
        _usage_attr(usage, "cached_tokens"),
        _usage_attr(usage, "cached_input_tokens"),
    ):
        parsed = _usage_int(value)
        if parsed is not None:
            return parsed
    return None


def extract_cache_write_tokens(usage: Any) -> int | None:
    """Cache-write (cache creation) input tokens where the provider reports them.

    OpenAI exposes ``usage.prompt_tokens_details.cache_write_tokens`` on models
    with explicit prompt caching; Anthropic-style payloads report
    ``cache_creation_input_tokens``. Gemini context caching has no separate
    write-token field. Returns ``None`` when unsupported or unreported.
    """
    if usage is None:
        return None
    details = _usage_attr(usage, "prompt_tokens_details")
    responses_details = _usage_attr(usage, "input_tokens_details")
    for value in (
        _usage_attr(details, "cache_write_tokens"),
        _usage_attr(responses_details, "cache_write_tokens"),
        _usage_attr(usage, "cache_creation_input_tokens"),
        _usage_attr(usage, "cache_write_tokens"),
    ):
        parsed = _usage_int(value)
        if parsed is not None:
            return parsed
    return None


def extract_cache_usage(usage: Any) -> tuple[int | None, dict[str, Any]]:
    """Return ``(cached_tokens, usage_details)`` for a provider usage object.

    ``usage_details`` carries ``cache_write_tokens`` only when the provider
    reports it, so the recorder's pricing path can apply the cache-write rate
    without a schema change.
    """
    cached = extract_cached_tokens(usage)
    writes = extract_cache_write_tokens(usage)
    details = {"cache_write_tokens": writes} if writes is not None else {}
    return cached, details


class AiUsageRecorder:
    """Builds and persists :class:`AiUsageEvent` rows.

    Args:
        repo: The :class:`AiUsageEventRepository` for persistence.
        pricing: The :class:`PricingService` for cost estimation.
    """

    def __init__(
        self,
        repo: AiUsageEventRepository,
        pricing: PricingService,
    ) -> None:
        self._repo = repo
        self._pricing = pricing
        self.error_count = 0
        self.recorded_count = 0

    async def record(
        self,
        context: UsageContext,
        payload: UsagePayload,
    ) -> None:
        """Build and persist one usage event. Best-effort.

        A persistence failure is logged, increments ``error_count``, and
        is swallowed — the calling analysis path is never broken. The
        failure is visible operationally via ``error_count`` and the
        structured log, not silently treated as zero cost.
        """
        invocation_id = payload.invocation_id or uuid4()
        if payload.billable:
            cost, cost_source = self._estimate(context, payload)
        else:
            cost, cost_source = None, AiCostSource.UNKNOWN
        event = AiUsageEvent(
            invocation_id=invocation_id,
            provider=context.provider,
            operation=context.operation,
            model=context.model,
            usage_type=payload.usage_type,
            cost_source=cost_source,
            status=payload.status,
            logical_ref=context.logical_ref,
            cache_group=context.cache_group,
            child_user_id=context.child_user_id,
            prompt_tokens=payload.prompt_tokens,
            completion_tokens=payload.completion_tokens,
            cached_tokens=payload.cached_tokens,
            total_tokens=payload.total_tokens,
            usage_details=payload.usage_details,
            estimated_cost_usd=cost,
            price_version=self._pricing.version(),
            provider_request_id=payload.provider_request_id,
            pipeline_event_id=context.pipeline_event_id,
            error_type=payload.error_type,
            duration_ms=payload.duration_ms,
            created_at=datetime.now(timezone.utc),
        )
        try:
            await self._repo.record(event)
            self.recorded_count += 1
        except Exception:
            self.error_count += 1
            _logger.exception(
                "ai usage persistence failed invocation_id=%s operation=%s "
                "provider=%s model=%s",
                invocation_id,
                context.operation,
                context.provider,
                context.model,
            )

    def _estimate(
        self,
        context: UsageContext,
        payload: UsagePayload,
    ) -> tuple[Decimal | None, str]:
        """Calculate ``(cost, cost_source)`` for the payload."""
        if payload.usage_type == AiUsageType.TOKENS:
            cache_write = payload.usage_details.get("cache_write_tokens")
            return self._pricing.estimate_token_cost(
                provider=context.provider,
                model=context.model,
                prompt_tokens=payload.prompt_tokens,
                completion_tokens=payload.completion_tokens,
                cached_tokens=payload.cached_tokens,
                cache_write_tokens=(
                    int(cache_write) if cache_write is not None else None
                ),
            )
        if payload.usage_type == AiUsageType.AUDIO_SECONDS:
            return self._pricing.estimate_audio_cost(
                audio_duration_seconds=payload.usage_details.get(
                    "audio_duration_seconds"
                ),
                processing_seconds=payload.usage_details.get("processing_seconds"),
            )
        if payload.usage_type == AiUsageType.IMAGE_UNITS:
            return self._pricing.estimate_image_cost(
                image_count=payload.usage_details.get("image_count"),
            )
        # gpu_seconds or unknown usage types — not priced yet.
        return None, AiCostSource.UNKNOWN
