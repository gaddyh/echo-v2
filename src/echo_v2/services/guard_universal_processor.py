"""Calendar-day processor for the Universal Guard Analyzer (Baseline B arm).

Mirrors :class:`GuardSimpleProcessor` — the same durable pending-message
selection, day-scoped windows, straggler re-anchoring, enrichment and
identity semantics via the shared :class:`SimpleGuardConversationBuilder` —
but performs exactly one Universal-arm analyzer invocation per eligible
batch (the frozen Universal Analyzer's single LLM call, or the pinned
cognitive analyzer's multi-stage pipeline) and maps the decision to the
Security and Exposure assessment contracts through the compatibility
adapter. The analyzer implementation is selected by the mode wiring in
``app/main.py``; ``analysis_mode`` records which arm produced each decision.

Backend gates (mode-independent, preserved from the legacy processor):

- **Identity gate** (applied before the LLM call — the frozen contract
  requires the monitored child's name, and the legacy identity verification
  nulls the decision, so the call is skipped entirely): a connection
  mismatch, missing sender attribution or a blank configured name produces
  an operational null pair without any analyzer call.
- **Media deferral**: incomplete media evidence with no usable text
  produces an operational null pair without any analyzer call; a negative
  decision with incomplete media is also nulled and retried when the
  enrichment completes (identical to the legacy security semantics).
- **Content eligibility** (the 2026-12-25/26 production incident fix:
  54 of 56 cognitive failures were repeated attempts to analyze
  contentless ``other`` events, one chat 46 times on the 300 s backoff):
  a pending message with no analyzable content — empty or
  whitespace-only text, an unsupported event with no text, or media
  whose enrichment completed without usable text — is handled without
  analysis. When the entire pending selection is contentless the batch
  is committed as the distinct ``skipped_no_analyzable_content``
  operational outcome (no analyzer call, no assessment rows, never a
  no_alert decision) through the same validated checkpoint; a mixed
  batch analyzes the eligible messages only, with the contentless
  pendings marked processed in the same atomic commit (no eligible
  message or evidence is lost, and every original message stays in the
  database). Media whose enrichment may still arrive is NEVER skipped —
  it keeps the existing enrichment and retry workflow, and whenever
  incomplete media evidence exists anywhere in the window the gate is
  disabled entirely, preserving that workflow untouched.
- **Integrity**: every selected pending message must appear in the
  ``latest_messages`` section of the actual analyzer input
  (:class:`GuardProcessingIntegrityError` otherwise — a message is never
  marked processed without analysis or an explicit contentless skip).

Operational failures (analyzer exceptions) propagate to the worker —
nothing is persisted and the batch is retried with backoff.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from echo_v2.domain.guard_exposure import ExposureAssessment
from echo_v2.domain.guard_simple import (
    ChildRole,
    SafetyAssessment,
    SimpleConversation,
)
from echo_v2.persistence.chat_repositories import MessageRepository
from echo_v2.persistence.guard_simple_repositories import (
    GuardProcessingIntegrityError,
)
from echo_v2.services.guard_conversation import (
    IDENTITY_MODE_LEGACY,
    SimpleGuardConversationBuilder,
    validate_identity_mode,
)
from echo_v2.services.guard_universal_adapter import (
    adapt_universal_decision,
    universal_input_hash,
)
from echo_v2.services.guard_universal_analyzer import (
    UNIVERSAL_GUARD_SCHEMA_SHA256,
    AnalyzerReviewRequired,
    UniversalAnalysisRun,
    UniversalAnalyzerProtocol,
)
from echo_v2.services.guard_universal_payload import (
    UniversalInput,
    build_universal_input,
)
from echo_v2.services.media_enrichment import MediaEnrichmentService

__all__ = [
    "DEFAULT_UNIVERSAL_GUARD_MAX_NEW_MESSAGES",
    "DEFAULT_UNIVERSAL_GUARD_MESSAGE_CAP",
    "SKIPPED_NO_ANALYZABLE_CONTENT",
    "GuardUniversalPreparedAnalysis",
    "GuardUniversalProcessor",
    "GuardUniversalSkippedAnalysis",
]

_logger = logging.getLogger("echo_v2.services.guard_universal_processor")

DEFAULT_UNIVERSAL_GUARD_TIMEZONE = "Asia/Jerusalem"
DEFAULT_UNIVERSAL_GUARD_MESSAGE_CAP = 50
DEFAULT_UNIVERSAL_GUARD_MAX_NEW_MESSAGES = 40

#: The distinct operational outcome recorded for a batch whose entire
#: pending selection has no analyzable content (Echo production incident
#: 2026-12-25/26: 54 of 56 cognitive failures were repeated attempts to
#: analyze contentless ``other`` events — one chat retried 46 times on
#: the fixed 300 s backoff). A skipped batch is NEVER recorded as a
#: successful AI assessment or as a no_alert decision: no assessment
#: rows are persisted, no analyzer call is made, and the contentless
#: messages are marked Guard-processed through the same validated
#: checkpoint as an analysis (nothing is lost or silently discarded).
SKIPPED_NO_ANALYZABLE_CONTENT = "skipped_no_analyzable_content"

#: Enrichment states whose media evidence may still arrive — messages in
#: these states stay in the analyzer input and keep the existing
#: enrichment and retry workflow (never a contentless skip).
_AWAITING_ENRICHMENT_STATES = ("pending", "processing", "failed")


class ChildTimezoneResolver(Protocol):
    async def get_timezone(self, child_user_id: str) -> str | None: ...


@dataclass(frozen=True)
class GuardUniversalPreparedAnalysis:
    security_assessment: SafetyAssessment
    exposure_assessment: ExposureAssessment
    conversation: SimpleConversation
    universal_input: UniversalInput
    analyzer_run: UniversalAnalysisRun | None = None
    # Per-situation Cognitive Judge payloads (content — never telemetry):
    # carried alongside the assessments so the worker's commit enqueues
    # judge jobs atomically with them. Empty for non-cognitive modes and
    # when the Cognitive Judge is disabled.
    judge_situations: tuple[dict[str, Any], ...] = ()
    # Pending messages deterministically excluded from the analyzer input
    # because they carry no analyzable content (empty/whitespace text,
    # unsupported events with no text) while the remaining pendings were
    # analyzed normally — a mixed batch. The commit marks them processed
    # together with the analyzed selection in the same atomic checkpoint.
    skipped_contentless_message_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class GuardUniversalSkippedAnalysis:
    """A batch with no analyzable content — handled without any analyzer.

    Every pending message in the batch is contentless (empty or
    whitespace-only text with no enrichable media pending). The worker
    commits the messages as handled through the normal validated
    checkpoint and records the distinct ``skipped_no_analyzable_content``
    operational outcome — never an assessment row, never a no_alert
    decision, and zero analyzer/model calls.
    """

    conversation: SimpleConversation
    skipped_message_ids: tuple[str, ...]
    reason: str = SKIPPED_NO_ANALYZABLE_CONTENT


def _partition_pending_by_content(
    conversation: SimpleConversation,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split the pending selection into (analyzable, contentless) ids.

    A pending message is analyzable when its effective text (after the
    builder's enrichment pass) contains at least one non-whitespace
    character, OR its media enrichment may still produce text
    (pending/processing/failed — the existing enrichment and retry
    workflow owns it; it stays in the analyzer input). A message with
    no analyzable content and no enrichable media pending — an empty or
    whitespace-only text message, an unsupported ``other`` event with no
    text, or media whose enrichment completed without usable text — is
    contentless: handled without analysis, never discarded (the row
    stays in the database and is marked Guard-processed).
    """
    by_id = {message.id: message for message in conversation.messages}
    analyzable: list[str] = []
    contentless: list[str] = []
    for message_id in conversation.pending_message_ids:
        message = by_id[message_id]
        if message.text.strip() or message.enrichment_status in (
            _AWAITING_ENRICHMENT_STATES
        ):
            analyzable.append(message_id)
        else:
            contentless.append(message_id)
    return tuple(analyzable), tuple(contentless)


def _media_diagnostics(conversation: SimpleConversation) -> dict[str, object]:
    """The legacy media-retry diagnostics (commit-path deferral contract)."""
    return {
        "incomplete_media_evidence": conversation.incomplete_media_evidence,
        "retryable_media_evidence": any(
            message.enrichment_status in {"pending", "processing", "failed"}
            for message in conversation.messages
            if message.enrichment_status is not None
        ),
        "next_media_retry_at": min(
            (
                message.next_retry_at
                for message in conversation.messages
                if message.next_retry_at is not None
            ),
            default=None,
        ),
    }


class GuardUniversalProcessor:
    def __init__(
        self,
        *,
        message_repo: MessageRepository,
        analyzer: UniversalAnalyzerProtocol,
        timezone_resolver: ChildTimezoneResolver | None = None,
        conversation_builder: SimpleGuardConversationBuilder | None = None,
        enrichment_service: MediaEnrichmentService | None = None,
        max_messages: int = DEFAULT_UNIVERSAL_GUARD_MESSAGE_CAP,
        max_new_messages: int = DEFAULT_UNIVERSAL_GUARD_MAX_NEW_MESSAGES,
        analysis_mode: str = "universal",
        identity_mode: str = IDENTITY_MODE_LEGACY,
    ) -> None:
        if max_messages < 1:
            raise ValueError("max_messages must be positive")
        if max_new_messages < 1:
            raise ValueError("max_new_messages must be positive")
        if max_new_messages > max_messages:
            raise ValueError("max_new_messages must not exceed max_messages")
        if analysis_mode not in ("universal", "cognitive"):
            raise ValueError(
                f"Unsupported universal-arm analysis mode: {analysis_mode!r}"
            )
        self._analyzer = analyzer
        self._analysis_mode = analysis_mode
        self._identity_mode = validate_identity_mode(identity_mode)
        self._timezone_resolver = timezone_resolver
        self._builder = conversation_builder or SimpleGuardConversationBuilder(
            message_repo,
            max_messages=max_messages,
            max_new_messages=max_new_messages,
            enrichment_service=enrichment_service,
            identity_mode=self._identity_mode,
        )

    async def process_with_context(
        self,
        *,
        child_user_id: str,
        connection_id: str,
        chat_id: str,
        child_name: str,
        as_of: datetime | None = None,
        target_version: int | None = None,
        chat_name: str | None = None,
    ) -> GuardUniversalPreparedAnalysis | GuardUniversalSkippedAnalysis | None:
        observed_at = _aware_utc(as_of or datetime.now(timezone.utc))
        _logger.info(
            "universal processor start child_user_id=%s chat_id=%s as_of=%s",
            child_user_id,
            chat_id,
            observed_at,
        )
        timezone_name = await self._timezone(child_user_id)
        conversation = await self._builder.build(
            child_user_id=child_user_id,
            child_name=child_name,
            connection_id=connection_id,
            chat_id=chat_id,
            timezone_name=timezone_name,
            as_of=observed_at,
            chat_name=chat_name,
        )
        if not conversation.pending_message_ids:
            _logger.info(
                "universal processor no pending messages child_user_id=%s chat_id=%s",
                child_user_id,
                chat_id,
            )
            return None
        missing = set(conversation.pending_message_ids) - {
            message.id for message in conversation.messages
        }
        if missing:
            raise GuardProcessingIntegrityError(
                "selected pending messages missing from the analyzer input "
                f"for {child_user_id}/{chat_id}: {sorted(missing)}"
            )
        identity_verified = conversation.identity_verified and bool(child_name.strip())
        if not identity_verified:
            # The frozen contract requires the monitored child's configured
            # name; the legacy identity gate nulls the decision, so the LLM
            # call is skipped entirely (same persisted outcome, no cost).
            return self._operational_null(
                conversation=conversation,
                target_version=target_version,
                reason=conversation.identity_reason
                or "The child's configured name is unavailable.",
                summary=(
                    "The monitored child's identity could not be verified in "
                    "this context."
                ),
                identity_reason=conversation.identity_reason,
            )
        if conversation.incomplete_media_evidence and not conversation.usable_evidence:
            return self._operational_null(
                conversation=conversation,
                target_version=target_version,
                reason="incomplete_media_evidence",
                summary="Media evidence is not available yet.",
            )
        eligible_ids, contentless_ids = _partition_pending_by_content(conversation)
        if contentless_ids and not conversation.incomplete_media_evidence:
            # Deterministic content-eligibility gate (Echo production
            # incident 2026-12-25/26: 54 of 56 cognitive failures were
            # repeated attempts to analyze contentless ``other`` events,
            # one chat 46 times). A pending message with no analyzable
            # content — empty/whitespace text, an unsupported event with
            # no text, or media whose enrichment completed with no usable
            # text — is handled without analysis. Media whose enrichment
            # may still arrive is NEVER skipped here: it keeps the
            # existing enrichment and retry workflow (and whenever any
            # incomplete media evidence exists in the window the gate is
            # disabled entirely, preserving that workflow untouched).
            if not eligible_ids:
                return GuardUniversalSkippedAnalysis(
                    conversation=conversation,
                    skipped_message_ids=contentless_ids,
                )
            # Mixed batch: analyze the eligible selection only — the
            # analyzer input carries exactly the eligible pendings (the
            # builder re-validates them), no eligible message or
            # evidence is lost, and the contentless pendings are marked
            # processed in the same atomic commit as the analysis.
            analyzed_conversation = replace(
                conversation, pending_message_ids=eligible_ids
            )
        else:
            analyzed_conversation = conversation
            contentless_ids = ()
        universal_input = build_universal_input(
            analyzed_conversation, identity_mode=self._identity_mode
        )
        try:
            run = await self._analyzer.analyze_with_raw(universal_input)
        except AnalyzerReviewRequired as review:
            # A valid but unresolved policy outcome (the cognitive
            # ``requires_review`` status): the pipeline completed and the
            # frozen policy could not reach a sufficiently confident
            # decision. Persist the outcome for later authorized human
            # review and mark the batch processed — never a negative
            # decision, never an automatic notification, and no automatic
            # retry of the same batch (genuinely new messages trigger a
            # new analysis normally).
            _logger.info(
                "universal processor review outcome child_user_id=%s chat_id=%s "
                "policy_decision=%s",
                child_user_id,
                chat_id,
                review.diagnostics.get("cognitive_policy_decision"),
            )
            return self._review_outcome_null(
                conversation=conversation,
                universal_input=universal_input,
                target_version=target_version,
                diagnostics=review.diagnostics,
                judge_situations=tuple(
                    dict(situation) for situation in review.judge_situations
                ),
            )
        _logger.info(
            "universal analyzer complete child_user_id=%s chat_id=%s "
            "parent_should_know=%s notification_type=%s evidence_count=%d",
            child_user_id,
            chat_id,
            run.output.parent_should_know,
            run.output.notification_type,
            len(run.output.evidence_message_ids),
        )
        if (
            conversation.incomplete_media_evidence
            and run.output.parent_should_know is not True
        ):
            # Identical to the legacy media deferral: a negative decision on
            # incomplete media is not authoritative — retry when enriched.
            return self._operational_null(
                conversation=conversation,
                target_version=target_version,
                reason="incomplete_media_evidence",
                summary="Media evidence is incomplete; the conversation will be retried.",
            )
        adapted = adapt_universal_decision(
            output=run.output,
            conversation=conversation,
            universal_input=universal_input,
            model=run.model,
            prompt_version=run.prompt_version,
            analyzer_version=self._analyzer.analyzer_version,
            schema_sha256=UNIVERSAL_GUARD_SCHEMA_SHA256,
            prompt_sha256=hashlib.sha256(run.prompt.encode()).hexdigest(),
            target_version=target_version,
            analysis_mode=self._analysis_mode,
            identity_mode=self._identity_mode,
        )
        media = _media_diagnostics(conversation)
        # Analyzer-provided per-batch observability (the cognitive adapter
        # records stage/call/token telemetry; the Universal analyzer sets
        # none) — merged ahead of the media-retry contract keys.
        batch = dict(run.batch_diagnostics or {})
        if contentless_ids:
            # Mixed batch: record the deterministic contentless skip as an
            # operational dimension on the persisted assessments (never a
            # decision input) — a count, never content.
            batch["skipped_no_analyzable_content_messages"] = len(contentless_ids)
        security = replace(
            adapted.security,
            diagnostics={**adapted.security.diagnostics, **batch, **media},
        )
        exposure = replace(
            adapted.exposure,
            diagnostics={**adapted.exposure.diagnostics, **batch, **media},
        )
        return GuardUniversalPreparedAnalysis(
            security_assessment=security,
            exposure_assessment=exposure,
            conversation=conversation,
            universal_input=universal_input,
            analyzer_run=run,
            judge_situations=tuple(
                dict(situation) for situation in run.judge_situations or ()
            ),
            skipped_contentless_message_ids=contentless_ids,
        )

    def _operational_null(
        self,
        *,
        conversation: SimpleConversation,
        target_version: int | None,
        reason: str,
        summary: str,
        identity_reason: str | None = None,
    ) -> GuardUniversalPreparedAnalysis:
        """The backend-gate operational null pair (no analyzer call made).

        Mirrors the legacy processor's operational-null shapes for both
        mapped rows: ``parent_should_know``/``significant_exposure`` null,
        ``llm_skipped`` diagnostics, and the media-retry metadata the commit
        path uses to defer with dedup.
        """
        media = _media_diagnostics(conversation)
        diagnostics = {
            "analysis_mode": self._analysis_mode,
            "identity_mode": self._identity_mode,
            "llm_skipped": True,
            **media,
        }
        created_at = datetime.now(timezone.utc)
        security = SafetyAssessment(
            parent_should_know=None,
            child_role=ChildRole.UNKNOWN,
            summary=summary,
            evidence_message_ids=(),
            reason=reason,
            input_message_ids=conversation.input_message_ids,
            child_user_id=conversation.child_user_id,
            child_name=conversation.child_name,
            connection_id=conversation.connection_id,
            chat_id=conversation.chat_id,
            chat_type=conversation.chat_type,
            chat_name=conversation.chat_name,
            timezone=conversation.timezone,
            window_start=conversation.window_start,
            window_end=conversation.window_end,
            truncated=conversation.truncated,
            omitted_message_count=conversation.omitted_message_count,
            identity_verified=False
            if identity_reason is not None
            else conversation.identity_verified,
            identity_reason=identity_reason or conversation.identity_reason,
            model="none",
            prompt_version="none",
            analyzer_version="none",
            created_at=created_at,
            diagnostics=dict(diagnostics),
        )
        exposure = ExposureAssessment(
            significant_exposure=None,
            category=None,
            summary=summary,
            evidence_message_ids=(),
            reason=reason,
            input_message_ids=conversation.input_message_ids,
            child_user_id=conversation.child_user_id,
            child_name=conversation.child_name,
            connection_id=conversation.connection_id,
            chat_id=conversation.chat_id,
            chat_type=conversation.chat_type,
            chat_name=conversation.chat_name,
            timezone=conversation.timezone,
            window_start=conversation.window_start,
            window_end=conversation.window_end,
            target_version=target_version,
            truncated=conversation.truncated,
            omitted_message_count=conversation.omitted_message_count,
            model="none",
            prompt_version="none",
            analyzer_version="none",
            created_at=created_at,
            diagnostics=dict(diagnostics),
        )
        _logger.info(
            "universal processor operational null child_user_id=%s chat_id=%s reason=%s",
            conversation.child_user_id,
            conversation.chat_id,
            reason,
        )
        return GuardUniversalPreparedAnalysis(
            security_assessment=security,
            exposure_assessment=exposure,
            conversation=conversation,
            universal_input=UniversalInput(
                serialized="",
                child_user_id=conversation.child_user_id,
                chat_id=conversation.chat_id,
                chat_type=conversation.chat_type,
                previous_message_ids=(),
                latest_message_ids=conversation.pending_message_ids,
                short_to_id={},
                id_to_short={},
                local_datetime="",
            ),
            analyzer_run=None,
        )

    def _review_outcome_null(
        self,
        *,
        conversation: SimpleConversation,
        universal_input: UniversalInput,
        target_version: int | None,
        diagnostics: dict[str, Any],
        judge_situations: tuple[dict[str, Any], ...] = (),
    ) -> GuardUniversalPreparedAnalysis:
        """Persist a valid but unresolved policy outcome (requires_review).

        The analyzer pipeline COMPLETED — this is semantic uncertainty,
        not a technical failure. The pair persists as operational nulls
        (never negative decisions) with the ``semantic_uncertainty``
        marker the Ops Center, telemetry and judge null-kind
        classifications already use, committed atomically with the
        checkpoint through the unchanged ``commit_batch_outcome``: the
        batch is marked processed and is NOT automatically retried, while
        genuinely new messages trigger a new analysis normally. No
        notification is sent (the Incident Tracker skips null decisions)
        and the rows never enter binary quality-metric denominators.

        The rows deliberately carry NO media-retry diagnostics — the
        media-deferral commit path would otherwise defer the batch
        instead of marking it processed. The diagnostics preserve the
        input message ids, the section split and the content hash so the
        existing feedback-review resolver can reconstruct and verify the
        exact analyzer input for later authorized human review, subject
        to the existing privacy and retention policies.
        """
        reason = "requires_review"
        review_diagnostics: dict[str, Any] = {
            "analysis_mode": self._analysis_mode,
            "identity_mode": self._identity_mode,
            "semantic_uncertainty": True,
            "cognitive_requires_review": True,
            "llm_skipped": False,
            "previous_message_ids": list(universal_input.previous_message_ids),
            "latest_message_ids": list(universal_input.latest_message_ids),
            "previous_context_truncated": universal_input.previous_context_truncated,
            "text_truncated": universal_input.text_truncated,
            "truncated": conversation.truncated,
            "omitted_message_count": conversation.omitted_message_count,
            "identity_verified": conversation.identity_verified,
            **diagnostics,
        }
        summary = (
            "The analysis reached an unresolved outcome and requires "
            "human review; no automatic decision was made."
        )
        created_at = datetime.now(timezone.utc)
        model = str(diagnostics.get("model") or "none")
        prompt_version = str(diagnostics.get("prompt_version") or "none")
        analyzer_version = str(diagnostics.get("analyzer_version") or "none")
        security = SafetyAssessment(
            parent_should_know=None,
            child_role=ChildRole.UNKNOWN,
            summary=summary,
            evidence_message_ids=(),
            reason=reason,
            input_message_ids=universal_input.input_message_ids,
            input_content_hash=universal_input_hash(universal_input),
            child_user_id=conversation.child_user_id,
            child_name=conversation.child_name,
            connection_id=conversation.connection_id,
            chat_id=conversation.chat_id,
            chat_type=conversation.chat_type,
            chat_name=conversation.chat_name,
            timezone=conversation.timezone,
            window_start=conversation.window_start,
            window_end=conversation.window_end,
            truncated=conversation.truncated,
            omitted_message_count=conversation.omitted_message_count,
            identity_verified=conversation.identity_verified,
            identity_reason=conversation.identity_reason,
            model=model,
            prompt_version=prompt_version,
            analyzer_version=analyzer_version,
            created_at=created_at,
            diagnostics=dict(review_diagnostics),
        )
        exposure = ExposureAssessment(
            significant_exposure=None,
            category=None,
            summary=summary,
            evidence_message_ids=(),
            reason=reason,
            child_user_id=conversation.child_user_id,
            child_name=conversation.child_name,
            connection_id=conversation.connection_id,
            chat_id=conversation.chat_id,
            chat_type=conversation.chat_type,
            chat_name=conversation.chat_name,
            timezone=conversation.timezone,
            window_start=conversation.window_start,
            window_end=conversation.window_end,
            target_version=target_version,
            input_message_ids=universal_input.input_message_ids,
            input_content_hash=universal_input_hash(universal_input),
            truncated=conversation.truncated,
            omitted_message_count=conversation.omitted_message_count,
            model=model,
            prompt_version=prompt_version,
            analyzer_version=analyzer_version,
            created_at=created_at,
            diagnostics=dict(review_diagnostics),
        )
        _logger.info(
            "universal processor review null child_user_id=%s chat_id=%s",
            conversation.child_user_id,
            conversation.chat_id,
        )
        return GuardUniversalPreparedAnalysis(
            security_assessment=security,
            exposure_assessment=exposure,
            conversation=conversation,
            universal_input=universal_input,
            analyzer_run=None,
            judge_situations=judge_situations,
        )

    async def _timezone(self, child_user_id: str) -> str:
        if self._timezone_resolver is None:
            return DEFAULT_UNIVERSAL_GUARD_TIMEZONE
        configured = await self._timezone_resolver.get_timezone(child_user_id)
        if not configured:
            return DEFAULT_UNIVERSAL_GUARD_TIMEZONE
        try:
            ZoneInfo(configured)
        except (ZoneInfoNotFoundError, ValueError):
            return DEFAULT_UNIVERSAL_GUARD_TIMEZONE
        return configured


def _aware_utc(value: datetime) -> datetime:
    return (
        value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    ).astimezone(timezone.utc)
