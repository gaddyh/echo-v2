"""Calendar-day processor for the Newsletter Guard analyzer.

Content-incident counterpart of :class:`GuardSimpleProcessor`: reuses the
shared bounded, day-scoped window builder, the pending-message integrity
check, the empty-context and media-deferral operational nulls, and the
immutable-assessment construction — but deliberately omits the Security
arm's child-attribution semantics. There is no identity gate and no
``child_role``: a channel is one-way, every message is channel-authored,
and the child's configured name is never serialized into the analyzer
input (an empty child name omits ``context.monitored_child``).

Operational deferrals stay at this backend boundary: empty-context and
media-deferral batches produce ``parent_should_know=None`` operational
nulls (with the same idempotent retry semantics as the Security arm),
and the worker never enqueues newsletter judge jobs for them — the
newsletter judge only ever evaluates valid binary assessments.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Protocol

from echo_v2.domain.guard_newsletter import NewsletterAssessment
from echo_v2.domain.guard_simple import SimpleConversation
from echo_v2.persistence.chat_repositories import MessageRepository
from echo_v2.persistence.guard_simple_repositories import (
    GuardProcessingIntegrityError,
)
from echo_v2.services.guard_conversation import (
    IDENTITY_MODE_LEGACY,
    SimpleGuardConversationBuilder,
    validate_identity_mode,
)
from echo_v2.services.guard_newsletter_analyzer import NewsletterAnalyzer
from echo_v2.services.media_enrichment import MediaEnrichmentService

_logger = logging.getLogger("echo_v2.services.guard_newsletter_processor")

DEFAULT_NEWSLETTER_GUARD_TIMEZONE = "Asia/Jerusalem"
DEFAULT_NEWSLETTER_GUARD_MESSAGE_CAP = 50
DEFAULT_NEWSLETTER_GUARD_MAX_NEW_MESSAGES = 40


class ChildTimezoneResolver(Protocol):
    async def get_timezone(self, child_user_id: str) -> str | None: ...


@dataclass(frozen=True)
class GuardNewsletterPreparedAnalysis:
    newsletter_assessment: NewsletterAssessment
    newsletter_conversation: SimpleConversation


class GuardNewsletterProcessor:
    def __init__(
        self,
        *,
        message_repo: MessageRepository,
        analyzer: NewsletterAnalyzer,
        timezone_resolver: ChildTimezoneResolver | None = None,
        conversation_builder: SimpleGuardConversationBuilder | None = None,
        enrichment_service: MediaEnrichmentService | None = None,
        max_messages: int = DEFAULT_NEWSLETTER_GUARD_MESSAGE_CAP,
        max_new_messages: int = DEFAULT_NEWSLETTER_GUARD_MAX_NEW_MESSAGES,
        identity_mode: str = IDENTITY_MODE_LEGACY,
    ) -> None:
        if max_messages < 1:
            raise ValueError("max_messages must be positive")
        if max_new_messages < 1:
            raise ValueError("max_new_messages must be positive")
        if max_new_messages > max_messages:
            raise ValueError("max_new_messages must not exceed max_messages")
        self._analyzer = analyzer
        self._timezone_resolver = timezone_resolver
        self._identity_mode = validate_identity_mode(identity_mode)
        self._builder = conversation_builder or SimpleGuardConversationBuilder(
            message_repo,
            max_messages=max_messages,
            max_new_messages=max_new_messages,
            enrichment_service=enrichment_service,
            newsletter_channel_chat_type=True,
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
    ) -> GuardNewsletterPreparedAnalysis | None:
        observed_at = _aware_utc(as_of or datetime.now(timezone.utc))
        _logger.info(
            "newsletter processor start child_user_id=%s chat_id=%s as_of=%s",
            child_user_id,
            chat_id,
            observed_at,
        )
        timezone_name = await self._timezone(child_user_id)
        conversation = await self._builder.build(
            # Privacy: the monitored child's name is never serialized into
            # a newsletter analyzer input — the builder receives an empty
            # name so context.monitored_child is omitted and senders stay
            # pseudonymous (channel messages carry no push names).
            child_user_id=child_user_id,
            child_name="",
            connection_id=connection_id,
            chat_id=chat_id,
            timezone_name=timezone_name,
            as_of=observed_at,
            chat_name=chat_name,
        )
        if not conversation.pending_message_ids:
            _logger.info(
                "newsletter no pending messages child_user_id=%s chat_id=%s",
                child_user_id,
                chat_id,
            )
            return None
        # Invariant (shared with the Security arm): every selected pending
        # message must be part of the immutable analyzer input before any
        # analyzer runs — otherwise abort the batch; the retry re-selects.
        missing = set(conversation.pending_message_ids) - {
            message.id for message in conversation.messages
        }
        if missing:
            raise GuardProcessingIntegrityError(
                "selected pending messages missing from the analyzer input "
                f"for {child_user_id}/{chat_id}: {sorted(missing)}"
            )
        _logger.info(
            "newsletter conversation built child_user_id=%s chat_id=%s messages=%d usable=%s incomplete_media=%s",
            child_user_id,
            chat_id,
            len(conversation.messages),
            conversation.usable_evidence,
            conversation.incomplete_media_evidence,
        )
        if conversation.incomplete_media_evidence and not conversation.usable_evidence:
            current = NewsletterAssessment(
                parent_should_know=None,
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
                "newsletter analyzer start child_user_id=%s chat_id=%s",
                child_user_id,
                chat_id,
            )
            current = await self._analyzer.analyze(conversation)
            _logger.info(
                "newsletter analyzer complete child_user_id=%s chat_id=%s parent_should_know=%s evidence_count=%d",
                child_user_id,
                chat_id,
                current.parent_should_know,
                len(current.evidence_message_ids),
            )
        parent_should_know = current.parent_should_know
        summary = current.summary
        reason = current.reason
        evidence_ids = current.evidence_message_ids
        if conversation.incomplete_media_evidence and parent_should_know is not True:
            parent_should_know = None
            reason = "incomplete_media_evidence"
            summary = "Media evidence is incomplete; the conversation will be retried."
        if not conversation.messages:
            parent_should_know = None
            summary = "There are no messages in the observed window."
            reason = "The current-day context is empty, so a reliable determination is not possible."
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
            summary=summary,
            reason=reason,
            evidence_message_ids=evidence_ids,
            input_message_ids=conversation.input_message_ids,
            input_content_hash=_conversation_input_hash(conversation),
            child_user_id=child_user_id,
            # The configured child name is persisted for the parent
            # notification template, but never serialized into the LLM
            # input (see the builder call above).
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
        return GuardNewsletterPreparedAnalysis(
            newsletter_assessment=assessment,
            newsletter_conversation=conversation,
        )

    async def _timezone(self, child_user_id: str) -> str:
        if self._timezone_resolver is None:
            return DEFAULT_NEWSLETTER_GUARD_TIMEZONE
        configured = await self._timezone_resolver.get_timezone(child_user_id)
        if not configured:
            return DEFAULT_NEWSLETTER_GUARD_TIMEZONE
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(configured)
        except (ZoneInfoNotFoundError, ValueError):
            return DEFAULT_NEWSLETTER_GUARD_TIMEZONE
        return configured


def _conversation_input_hash(conversation: SimpleConversation) -> str:
    import hashlib
    import json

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
    from datetime import timezone as _timezone

    return (
        value if value.tzinfo is not None else value.replace(tzinfo=_timezone.utc)
    ).astimezone(_timezone.utc)


__all__ = [
    "DEFAULT_NEWSLETTER_GUARD_MAX_NEW_MESSAGES",
    "DEFAULT_NEWSLETTER_GUARD_MESSAGE_CAP",
    "DEFAULT_NEWSLETTER_GUARD_TIMEZONE",
    "GuardNewsletterPreparedAnalysis",
    "GuardNewsletterProcessor",
]
