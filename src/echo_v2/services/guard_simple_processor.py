"""Calendar-day processor for the independent Baseline B Guard pipeline."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Protocol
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
    GuardSimpleAssessmentRepository,
)
from echo_v2.services.guard_conversation import (
    IDENTITY_MODE_LEGACY,
    SimpleGuardConversationBuilder,
    validate_identity_mode,
)
from echo_v2.services.guard_exposure_analyzer import ExposureAnalyzer
from echo_v2.services.guard_simple_analyzer import SimpleSafetyAnalyzer
from echo_v2.services.media_enrichment import MediaEnrichmentService

_logger = logging.getLogger("echo_v2.services.guard_simple_processor")

DEFAULT_SIMPLE_GUARD_TIMEZONE = "Asia/Jerusalem"
DEFAULT_SIMPLE_GUARD_MESSAGE_CAP = 50
DEFAULT_SIMPLE_GUARD_MAX_NEW_MESSAGES = 40


class ChildTimezoneResolver(Protocol):
    async def get_timezone(self, child_user_id: str) -> str | None: ...


@dataclass(frozen=True)
class GuardSimplePreparedAnalysis:
    security_assessment: SafetyAssessment
    exposure_assessment: ExposureAssessment | None
    security_conversation: SimpleConversation
    exposure_conversation: SimpleConversation | None


class GuardSimpleProcessor:
    def __init__(
        self,
        *,
        message_repo: MessageRepository,
        analyzer: SimpleSafetyAnalyzer,
        assessment_repo: GuardSimpleAssessmentRepository,
        exposure_analyzer: ExposureAnalyzer | None = None,
        timezone_resolver: ChildTimezoneResolver | None = None,
        conversation_builder: SimpleGuardConversationBuilder | None = None,
        enrichment_service: MediaEnrichmentService | None = None,
        max_messages: int = DEFAULT_SIMPLE_GUARD_MESSAGE_CAP,
        max_new_messages: int = DEFAULT_SIMPLE_GUARD_MAX_NEW_MESSAGES,
        identity_mode: str = IDENTITY_MODE_LEGACY,
    ) -> None:
        if max_messages < 1:
            raise ValueError("max_messages must be positive")
        if max_new_messages < 1:
            raise ValueError("max_new_messages must be positive")
        if max_new_messages > max_messages:
            raise ValueError("max_new_messages must not exceed max_messages")
        self._analyzer = analyzer
        self._exposure_analyzer = exposure_analyzer
        self._assessments = assessment_repo
        self._timezone_resolver = timezone_resolver
        self._identity_mode = validate_identity_mode(identity_mode)
        self._builder = conversation_builder or SimpleGuardConversationBuilder(
            message_repo,
            max_messages=max_messages,
            max_new_messages=max_new_messages,
            enrichment_service=enrichment_service,
            identity_mode=self._identity_mode,
        )

    async def process(
        self,
        *,
        child_user_id: str,
        connection_id: str,
        chat_id: str,
        child_name: str,
        as_of: datetime | None = None,
    ) -> SafetyAssessment | None:
        child_assessment, _, _ = await self._process_internal(
            child_user_id=child_user_id,
            connection_id=connection_id,
            chat_id=chat_id,
            child_name=child_name,
            as_of=as_of,
            include_exposure=False,
        )
        return child_assessment

    async def process_with_exposure(
        self,
        *,
        child_user_id: str,
        connection_id: str,
        chat_id: str,
        child_name: str,
        as_of: datetime | None = None,
        target_version: int | None = None,
    ) -> tuple[SafetyAssessment | None, ExposureAssessment | None]:
        assessment, exposure, _ = await self._process_internal(
            child_user_id=child_user_id,
            connection_id=connection_id,
            chat_id=chat_id,
            child_name=child_name,
            as_of=as_of,
            include_exposure=True,
            target_version=target_version,
        )
        return assessment, exposure

    async def process_with_context(
        self,
        *,
        child_user_id: str,
        connection_id: str,
        chat_id: str,
        child_name: str,
        include_exposure: bool,
        as_of: datetime | None = None,
        target_version: int | None = None,
        chat_name: str | None = None,
    ) -> GuardSimplePreparedAnalysis | None:
        assessment, exposure, conversation = await self._process_internal(
            child_user_id=child_user_id,
            connection_id=connection_id,
            chat_id=chat_id,
            child_name=child_name,
            as_of=as_of,
            include_exposure=include_exposure,
            target_version=target_version,
            chat_name=chat_name,
        )
        if assessment is None or conversation is None:
            return None
        return GuardSimplePreparedAnalysis(
            security_assessment=assessment,
            exposure_assessment=exposure,
            security_conversation=conversation,
            exposure_conversation=conversation if exposure is not None else None,
        )

    async def _process_internal(
        self,
        *,
        child_user_id: str,
        connection_id: str,
        chat_id: str,
        child_name: str,
        as_of: datetime | None,
        include_exposure: bool,
        target_version: int | None = None,
        chat_name: str | None = None,
    ) -> tuple[
        SafetyAssessment | None, ExposureAssessment | None, SimpleConversation | None
    ]:
        observed_at = _aware_utc(as_of or datetime.now(timezone.utc))
        _logger.info(
            "guard simple processor start child_user_id=%s chat_id=%s as_of=%s",
            child_user_id,
            chat_id,
            observed_at,
        )
        timezone_name = await self._timezone(child_user_id)
        _logger.info(
            "guard simple build conversation child_user_id=%s chat_id=%s timezone=%s",
            child_user_id,
            chat_id,
            timezone_name,
        )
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
                "guard simple no pending messages child_user_id=%s chat_id=%s",
                child_user_id,
                chat_id,
            )
            return None, None, None
        # Invariant: every selected pending message must be part of the
        # immutable analyzer input. A concurrent out-of-order ingestion
        # between selection and window loading (or an unfavorable window
        # geometry) must never mark a message processed without analysis —
        # abort the whole batch; the retry re-selects and re-loads.
        missing = set(conversation.pending_message_ids) - {
            message.id for message in conversation.messages
        }
        if missing:
            raise GuardProcessingIntegrityError(
                "selected pending messages missing from the analyzer input "
                f"for {child_user_id}/{chat_id}: {sorted(missing)}"
            )
        _logger.info(
            "guard simple conversation built child_user_id=%s chat_id=%s messages=%d usable=%s incomplete_media=%s identity_verified=%s",
            child_user_id,
            chat_id,
            len(conversation.messages),
            conversation.usable_evidence,
            conversation.incomplete_media_evidence,
            conversation.identity_verified,
        )
        if conversation.incomplete_media_evidence and not conversation.usable_evidence:
            current = SafetyAssessment(
                parent_should_know=None,
                child_role=ChildRole.UNKNOWN,
                summary="Media evidence is not available yet.",
                evidence_message_ids=(),
                reason="incomplete_media_evidence",
                model="none",
                prompt_version="none",
                analyzer_version="none",
                diagnostics={"llm_skipped": True},
            )
        else:
            _logger.info(
                "guard simple analyzer start child_user_id=%s chat_id=%s",
                child_user_id,
                chat_id,
            )
            current = await self._analyzer.analyze(conversation)
            _logger.info(
                "guard simple analyzer complete child_user_id=%s chat_id=%s parent_should_know=%s evidence_count=%d",
                child_user_id,
                chat_id,
                current.parent_should_know,
                len(current.evidence_message_ids),
            )
        parent_should_know = current.parent_should_know
        child_role = current.child_role
        summary = current.summary
        reason = current.reason
        evidence_ids = current.evidence_message_ids
        if conversation.incomplete_media_evidence and parent_should_know is not True:
            parent_should_know = None
            reason = "incomplete_media_evidence"
            summary = "Media evidence is incomplete; the conversation will be retried."
        if not conversation.messages:
            parent_should_know = None
            child_role = ChildRole.UNKNOWN
            summary = "There are no messages in the observed window."
            reason = "The current-day context is empty, so a reliable determination is not possible."
            evidence_ids = ()
        identity_verified = conversation.identity_verified and bool(child_name.strip())
        identity_reason = conversation.identity_reason
        if not identity_verified:
            parent_should_know = None
            child_role = ChildRole.UNKNOWN
            summary = (
                "The monitored child's identity could not be verified in this context."
            )
            reason = identity_reason or "The child's configured name is unavailable."
            evidence_ids = ()
        evidence_by_id = {message.id: message for message in conversation.messages}
        evidence_timestamps = tuple(
            message.timestamp
            for message_id in evidence_ids
            if message_id in evidence_by_id
            for message in (evidence_by_id[message_id],)
            if message.timestamp is not None
        )
        current_evidence_at = max(evidence_timestamps, default=None)
        first_detected_at = observed_at if parent_should_know is True else None
        last_evidence_at = current_evidence_at if parent_should_know is True else None
        assessment = replace(
            current,
            parent_should_know=parent_should_know,
            first_detected_at=first_detected_at,
            last_evidence_at=last_evidence_at,
            child_role=child_role,
            summary=summary,
            reason=reason,
            evidence_message_ids=evidence_ids,
            input_message_ids=conversation.input_message_ids,
            input_content_hash=_conversation_input_hash(conversation),
            child_user_id=child_user_id,
            child_name=child_name,
            connection_id=connection_id,
            chat_id=chat_id,
            chat_type=conversation.chat_type,
            chat_name=conversation.chat_name,
            timezone=conversation.timezone,
            window_start=conversation.window_start,
            window_end=conversation.window_end,
            truncated=conversation.truncated,
            omitted_message_count=conversation.omitted_message_count,
            identity_verified=identity_verified,
            identity_reason=identity_reason,
            created_at=datetime.now(timezone.utc),
            diagnostics={
                **current.diagnostics,
                # The participant-identity contract this assessment was
                # analyzed under — the feedback-review reconstruction and
                # the candidate sanitization read it to stay consistent.
                "identity_mode": self._identity_mode,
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
            },
        )
        exposure = (
            await self._exposure_assessment(
                conversation=conversation,
                child_user_id=child_user_id,
                child_name=child_name,
                connection_id=connection_id,
                target_version=target_version,
            )
            if include_exposure
            else None
        )
        return assessment, exposure, conversation

    async def _exposure_assessment(
        self,
        *,
        conversation: SimpleConversation,
        child_user_id: str,
        child_name: str,
        connection_id: str,
        target_version: int | None,
    ) -> ExposureAssessment | None:
        if self._exposure_analyzer is None or conversation.chat_type != "group":
            return None
        try:
            current = await self._exposure_analyzer.analyze(conversation)
        except Exception as exc:
            _logger.exception(
                "Exposure analyzer failed for %s/%s",
                child_user_id,
                conversation.chat_id,
            )
            current = ExposureAssessment(
                significant_exposure=None,
                category=None,
                summary="Exposure analysis could not produce a reliable determination.",
                evidence_message_ids=(),
                reason="exposure_analyzer_failed",
                model="none",
                prompt_version="none",
                analyzer_version="none",
                diagnostics={"error": str(exc)},
            )
        return replace(
            current,
            child_user_id=child_user_id,
            child_name=child_name,
            connection_id=connection_id,
            chat_id=conversation.chat_id,
            chat_type=conversation.chat_type,
            chat_name=conversation.chat_name,
            timezone=conversation.timezone,
            window_start=conversation.window_start,
            window_end=conversation.window_end,
            target_version=target_version,
            input_message_ids=conversation.input_message_ids,
            input_content_hash=_conversation_input_hash(conversation),
            truncated=conversation.truncated,
            omitted_message_count=conversation.omitted_message_count,
            created_at=datetime.now(timezone.utc),
        )

    async def _timezone(self, child_user_id: str) -> str:
        if self._timezone_resolver is None:
            return DEFAULT_SIMPLE_GUARD_TIMEZONE
        configured = await self._timezone_resolver.get_timezone(child_user_id)
        if not configured:
            return DEFAULT_SIMPLE_GUARD_TIMEZONE
        try:
            ZoneInfo(configured)
        except (ZoneInfoNotFoundError, ValueError):
            return DEFAULT_SIMPLE_GUARD_TIMEZONE
        return configured


def _conversation_input_hash(conversation: SimpleConversation) -> str:
    messages = conversation.messages
    payload = [
        {
            "id": message.id,
            "text": message.text,
            "timestamp": message.timestamp.isoformat() if message.timestamp else None,
            "enrichment_version": message.enrichment_version,
            "enrichment_status": message.enrichment_status,
            "enrichment_error": message.enrichment_error,
        }
        for message in messages
    ]
    encoded = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _aware_utc(value: datetime) -> datetime:
    return (
        value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    ).astimezone(timezone.utc)


__all__ = [
    "DEFAULT_SIMPLE_GUARD_MAX_NEW_MESSAGES",
    "DEFAULT_SIMPLE_GUARD_MESSAGE_CAP",
    "DEFAULT_SIMPLE_GUARD_TIMEZONE",
    "ChildTimezoneResolver",
    "GuardSimpleProcessor",
]
