"""Recover the original assessment context for a parent-feedback review.

The reviewer must see the conversation snapshot the analyzer actually
received at assessment time — never current conversation state, and never
messages that arrived after the original assessment.

Recovery priority (no LLM calls, no analyzer re-runs):

1. **Judge snapshot** — ``guard_judge_evaluations.serialized_input`` is
   the byte-exact analyzer input captured at assessment-commit time.
   Judge jobs are sampled and retention-bound, so this source is
   best-effort; when present the snapshot is ``exact``.
2. **Verified reconstruction** — rebuild the conversation from the
   immutable ``messages``/``message_enrichments`` tables using the
   assessment's stored window boundary and message IDs, re-apply the
   deterministic sender-label resolution shared with the production
   conversation builder, and verify the result against the assessment's
   stored ``input_content_hash``. A matching hash proves the
   reconstruction equals what the analyzer received (``verified``); a
   mismatch marks the snapshot ``incomplete`` — the reviewer sees it with
   an explicit warning and it can never become scored Gold.

No blanket retention of analyzer inputs is introduced: snapshots are
recovered only for the (small) set of negative feedback events, at
delivery time, from data that already exists.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.domain.guard_exposure import ExposureAssessment
from echo_v2.domain.guard_newsletter import NewsletterAssessment
from echo_v2.domain.guard_parent_feedback import GuardParentFeedback
from echo_v2.domain.guard_parent_feedback_review import REVIEW_SCHEMA_VERSION
from echo_v2.domain.guard_simple import (
    SafetyAssessment,
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.observability.privacy import correlation_id
from echo_v2.persistence.chat_repositories import MessageRepository
from echo_v2.persistence.guard_exposure_repositories import (
    GuardExposureAssessmentRepository,
)
from echo_v2.persistence.guard_judge_evaluations import (
    GuardJudgeEvaluationRepository,
)
from echo_v2.persistence.guard_simple_repositories import (
    GuardSimpleAssessmentRepository,
)
from echo_v2.persistence.orm import MessageEnrichmentRow
from echo_v2.services.guard_conversation import (
    GUARD_IDENTITY_MODES,
    IDENTITY_MODE_LEGACY,
    IDENTITY_MODE_STABLE_PSEUDONYMIZED,
    resolve_sender_labels,
    validate_identity_mode,
)
from echo_v2.services.guard_conversation_payload import serialize_production_input

GuardType = Literal["security", "exposure", "newsletter"]

__all__ = [
    "GuardFeedbackReviewContextResolver",
    "LatestEnrichmentReader",
    "PostgresLatestEnrichmentReader",
    "RecoveredReviewContext",
    "build_review_run_payload",
    "sanitize_conversation_snapshot",
    "snapshot_chat_type",
]

_logger = logging.getLogger("echo_v2.services.guard_parent_feedback_review")

# Snapshot completeness values, surfaced on the run and checked by the
# candidate export — only "exact"/"verified" cases may become Gold.
SNAPSHOT_EXACT = "exact"
SNAPSHOT_VERIFIED = "verified"
SNAPSHOT_INCOMPLETE = "incomplete"


class LatestEnrichmentReader(Protocol):
    """Read-only latest enrichment state per message (no processing)."""

    async def latest_for_messages(
        self, message_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]: ...


class PostgresLatestEnrichmentReader:
    """Latest ``message_enrichments`` row per message (read-only select)."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def latest_for_messages(
        self, message_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        # Message IDs come from stored assessment input lists; anything
        # that is not a UUID is ignored (fail-safe against malformed
        # historical data) rather than crashing the whole query.
        from uuid import UUID

        valid: list[str] = []
        for message_id in message_ids:
            try:
                UUID(str(message_id))
            except (ValueError, AttributeError, TypeError):
                continue
            valid.append(str(message_id))
        if not valid:
            return {}
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        select(MessageEnrichmentRow).where(
                            MessageEnrichmentRow.message_id.in_(valid)
                        )
                    )
                )
                .scalars()
                .all()
            )
        latest: dict[str, dict[str, Any]] = {}
        for row in rows:
            key = str(row.message_id)
            current = latest.get(key)
            # Latest row wins; ties on created_at (same-transaction inserts)
            # break on the enrichment version — versions are ordered
            # strings, so a version bump always wins.
            row_rank = (row.created_at, row.enrichment_version)
            if current is None or row_rank >= (
                current["_created_at"],
                current["enrichment_version"],
            ):
                latest[key] = {
                    "message_id": key,
                    "enrichment_version": row.enrichment_version,
                    "status": row.status,
                    "kind": row.kind,
                    "text": row.text,
                    "error": row.error,
                    "_created_at": row.created_at,
                }
        for value in latest.values():
            del value["_created_at"]
        return latest


@dataclass(frozen=True)
class RecoveredReviewContext:
    """The original assessment context recovered for one review job."""

    serialized_input: dict[str, Any]
    completeness: str
    provenance: str
    analyzer_output: dict[str, Any]
    analyzer_model: str
    analyzer_prompt_version: str
    analyzer_version: str
    evidence_message_ids: tuple[str, ...]
    assessment_created_at: datetime | None
    assessment_id: str
    media_enrichments: tuple[dict[str, Any], ...] = ()
    # The participant-identity contract the assessment was analyzed
    # under (from diagnostics; legacy for historical rows) — the review
    # payload sanitization preserves stable identities when set.
    identity_mode: str = IDENTITY_MODE_LEGACY


class NewsletterAssessmentReader(Protocol):
    """Read-only newsletter assessment lookup (guard-simple repository)."""

    async def get_newsletter(
        self, assessment_id: str
    ) -> NewsletterAssessment | None: ...


class GuardFeedbackReviewContextResolver:
    """Resolve the original context for one negative-feedback review job."""

    def __init__(
        self,
        *,
        security_assessments: GuardSimpleAssessmentRepository,
        exposure_assessments: GuardExposureAssessmentRepository,
        judge_evaluations: GuardJudgeEvaluationRepository,
        messages: MessageRepository,
        enrichment_reader: LatestEnrichmentReader,
        newsletter_assessments: NewsletterAssessmentReader | None = None,
    ) -> None:
        self._security = security_assessments
        self._exposure = exposure_assessments
        self._judges = judge_evaluations
        self._messages = messages
        self._enrichments = enrichment_reader
        self._newsletter = newsletter_assessments

    async def resolve(
        self,
        *,
        guard_type: GuardType,
        assessment_id: str | None,
        child_user_id: str,
    ) -> RecoveredReviewContext | None:
        """Recover the context, or ``None`` when it is unavailable.

        ``None`` means the assessment itself is gone — nothing remains to
        review, so the job is skipped as context-unavailable. A recovered
        context is always returned (with ``completeness`` marking any
        degradation).
        """
        assessment: SafetyAssessment | ExposureAssessment | NewsletterAssessment | None
        if guard_type == "security":
            assessment = (
                await self._security.get(assessment_id) if assessment_id else None
            )
        elif guard_type == "newsletter":
            if self._newsletter is None or not assessment_id:
                assessment = None
            else:
                assessment = await self._newsletter.get_newsletter(assessment_id)
        else:
            assessment = (
                await self._exposure.get(assessment_id) if assessment_id else None
            )
        if assessment is None:
            return None
        identity_mode = _assessment_identity_mode(assessment)

        from echo_v2.services.guard_simple_processor import (
            _conversation_input_hash,
        )

        judge_snapshot = (
            await self._judges.latest_snapshot_for_assessment(
                guard_type=guard_type, assessment_id=assessment_id or ""
            )
            if assessment_id
            else None
        )
        media_enrichments = await self._enrichments.latest_for_messages(
            list(assessment.input_message_ids)
        )
        enrichment_views = tuple(
            {
                "message_id": view["message_id"],
                "status": view["status"],
                "kind": view["kind"],
            }
            for view in media_enrichments.values()
        )

        if judge_snapshot is not None and judge_snapshot.serialized_input:
            try:
                serialized_input = json.loads(judge_snapshot.serialized_input)
            except json.JSONDecodeError:
                _logger.exception("guard feedback review: judge snapshot not parseable")
                serialized_input = None
            if isinstance(serialized_input, dict):
                return RecoveredReviewContext(
                    serialized_input=serialized_input,
                    completeness=SNAPSHOT_EXACT,
                    provenance="judge_snapshot",
                    analyzer_output=_analyzer_output(assessment, guard_type),
                    analyzer_model=assessment.model,
                    analyzer_prompt_version=assessment.prompt_version,
                    analyzer_version=assessment.analyzer_version,
                    evidence_message_ids=tuple(assessment.evidence_message_ids),
                    assessment_created_at=assessment.created_at,
                    assessment_id=assessment_id or "",
                    media_enrichments=enrichment_views,
                    identity_mode=identity_mode,
                )

        conversation = await self._reconstruct_conversation(
            assessment=assessment,
            guard_type=guard_type,
            child_user_id=child_user_id,
            enrichment_latest=media_enrichments,
        )
        if conversation is None:
            # No messages recoverable at all: review what remains (the
            # analyzer output and notification) with an explicit
            # incomplete marker.
            return RecoveredReviewContext(
                serialized_input={
                    "context": {"chat_type": assessment.chat_type},
                    "messages": [],
                    "window": {},
                },
                completeness=SNAPSHOT_INCOMPLETE,
                provenance="reconstructed_unverified",
                analyzer_output=_analyzer_output(assessment, guard_type),
                analyzer_model=assessment.model,
                analyzer_prompt_version=assessment.prompt_version,
                analyzer_version=assessment.analyzer_version,
                evidence_message_ids=tuple(assessment.evidence_message_ids),
                assessment_created_at=assessment.created_at,
                assessment_id=assessment_id or "",
                media_enrichments=enrichment_views,
                identity_mode=identity_mode,
            )

        diagnostics = assessment.diagnostics or {}
        if diagnostics.get("analysis_mode") == "universal" and isinstance(
            assessment, SafetyAssessment | ExposureAssessment
        ):
            # Universal assessments: rebuild the exact Builder V2 model
            # input from the reconstructed conversation and the section
            # split persisted in diagnostics (the pending set is consumed
            # by the commit, so the split cannot be re-derived from the
            # window alone) and verify against the stored input hash.
            universal = _reconstruct_universal_input(conversation, assessment)
            if universal is not None:
                from echo_v2.services.guard_universal_adapter import (
                    universal_input_hash,
                )

                verified = (
                    assessment.input_content_hash is not None
                    and universal_input_hash(universal) == assessment.input_content_hash
                )
                return RecoveredReviewContext(
                    serialized_input=json.loads(universal.serialized),
                    completeness=(
                        SNAPSHOT_VERIFIED if verified else SNAPSHOT_INCOMPLETE
                    ),
                    provenance=(
                        "reconstructed_verified"
                        if verified
                        else "reconstructed_unverified"
                    ),
                    analyzer_output=_analyzer_output(assessment, guard_type),
                    analyzer_model=assessment.model,
                    analyzer_prompt_version=assessment.prompt_version,
                    analyzer_version=assessment.analyzer_version,
                    evidence_message_ids=tuple(assessment.evidence_message_ids),
                    assessment_created_at=assessment.created_at,
                    assessment_id=assessment_id or "",
                    media_enrichments=enrichment_views,
                    identity_mode=identity_mode,
                )

        serialized = serialize_production_input(conversation, guard_type=guard_type)
        # Legacy security assessments created before the previous-day-context
        # removal saw an ``unresolved_prior_concern`` block that can no longer
        # be reproduced from current code. Their reconstructions must never be
        # presented as exact historical inputs (the stored prior_concern_id
        # diagnostic is the detection signal), so they stay ``incomplete``.
        prior_context_lost = (
            guard_type == "security"
            and (assessment.diagnostics or {}).get("prior_concern_id") is not None
        )
        verified = (
            not prior_context_lost
            and assessment.input_content_hash is not None
            and _conversation_input_hash(conversation) == assessment.input_content_hash
        )
        return RecoveredReviewContext(
            serialized_input=json.loads(serialized),
            completeness=(SNAPSHOT_VERIFIED if verified else SNAPSHOT_INCOMPLETE),
            provenance=(
                "reconstructed_prior_context_dropped"
                if prior_context_lost
                else (
                    "reconstructed_verified" if verified else "reconstructed_unverified"
                )
            ),
            analyzer_output=_analyzer_output(assessment, guard_type),
            analyzer_model=assessment.model,
            analyzer_prompt_version=assessment.prompt_version,
            analyzer_version=assessment.analyzer_version,
            evidence_message_ids=tuple(assessment.evidence_message_ids),
            assessment_created_at=assessment.created_at,
            assessment_id=assessment_id or "",
            media_enrichments=enrichment_views,
            identity_mode=identity_mode,
        )

    async def _reconstruct_conversation(
        self,
        *,
        assessment: SafetyAssessment | ExposureAssessment | NewsletterAssessment,
        guard_type: GuardType,
        child_user_id: str,
        enrichment_latest: dict[str, dict[str, Any]],
    ) -> SimpleConversation | None:
        """Rebuild the assessment-time conversation (read-only).

        Uses the assessment's stored window boundary so messages that
        arrived after the assessment are never included. Message IDs are
        additionally restricted to the assessment's ``input_message_ids``
        — the exact set the analyzer saw.
        """
        if (
            assessment.window_start is None
            or assessment.window_end is None
            or not assessment.input_message_ids
        ):
            return None
        window = await self._messages.list_for_chat_window(
            user_id=child_user_id,
            chat_id=assessment.chat_id,
            since=assessment.window_start,
            until=assessment.window_end + timedelta(microseconds=1),
            limit=max(len(assessment.input_message_ids), 1),
        )
        wanted = set(assessment.input_message_ids)
        messages = [message for message in window.messages if message.id in wanted]
        if not messages:
            return None
        # Sender labels resolve exactly like the production builder
        # (SimpleGuardConversationBuilder) — shared implementation, under
        # the same participant-identity mode the assessment was analyzed
        # with (recorded in diagnostics; legacy for historical rows).
        # The newsletter exemption: @newsletter chats are published
        # channel content that never entered the pseudonymization
        # pipeline — their labels always use the LEGACY derivation.
        sender_labels = resolve_sender_labels(
            messages,
            assessment.child_name,
            identity_mode=(
                IDENTITY_MODE_LEGACY
                if assessment.chat_id.endswith("@newsletter")
                else _assessment_identity_mode(assessment)
            ),
        )
        simple_messages: list[SimpleConversationMessage] = []
        for message, (sender, is_monitored_child) in zip(
            messages, sender_labels, strict=True
        ):
            enrichment = enrichment_latest.get(message.id)
            if enrichment is not None and enrichment.get("status") == "completed":
                effective_text = enrichment.get("text") or message.text or ""
            else:
                effective_text = message.text or ""
            simple_messages.append(
                SimpleConversationMessage(
                    id=message.id,
                    sender=sender,
                    is_monitored_child=is_monitored_child,
                    text=effective_text,
                    timestamp=message.timestamp,
                    enrichment_version=(
                        enrichment.get("enrichment_version")
                        if enrichment is not None
                        else None
                    ),
                    enrichment_status=(
                        enrichment.get("status") if enrichment is not None else None
                    ),
                    enrichment_error=(
                        enrichment.get("error") if enrichment is not None else None
                    ),
                )
            )
        return SimpleConversation(
            child_user_id=child_user_id,
            child_name=assessment.child_name,
            chat_id=assessment.chat_id,
            chat_type=assessment.chat_type,
            connection_id=assessment.connection_id,
            timezone=assessment.timezone,
            window_start=assessment.window_start,
            window_end=assessment.window_end,
            monitored_child_role="child",
            chat_name=assessment.chat_name,
            messages=tuple(simple_messages),
            truncated=assessment.truncated,
            omitted_message_count=assessment.omitted_message_count,
        )


def _assessment_identity_mode(
    assessment: SafetyAssessment | ExposureAssessment | NewsletterAssessment,
) -> str:
    """The participant-identity mode the assessment was analyzed under.

    Recorded in diagnostics at analysis time (``identity_mode``); rows
    without it — every legacy-mode assessment and historical rows —
    reconstruct under ``legacy``. The reconstruction must use the
    analysis-time mode to reproduce the exact serialized bytes: the
    label derivations differ between modes.
    """
    mode = str((assessment.diagnostics or {}).get("identity_mode") or "").strip()
    return mode if mode in GUARD_IDENTITY_MODES else IDENTITY_MODE_LEGACY


def _reconstruct_universal_input(
    conversation: SimpleConversation,
    assessment: SafetyAssessment | ExposureAssessment,
) -> Any | None:
    """Rebuild the Universal model input for a Universal-mode assessment.

    The section split comes from the diagnostics persisted at analysis
    time (``previous_message_ids`` / ``latest_message_ids``); the message
    content, senders and enrichment state come from the reconstructed
    conversation restricted to the assessment's input ids. The
    participant-identity mode is likewise taken from the diagnostics so
    the rebuilt payload reproduces the analysis-time sender identities
    (stable-mode inputs pass upstream pseudonyms through verbatim).
    Returns ``None`` when the diagnostics split is missing — the
    reconstruction then stays ``incomplete`` (never fabricated).
    """
    from echo_v2.services.guard_universal_payload import build_universal_input

    diagnostics = assessment.diagnostics or {}
    previous_ids = tuple(diagnostics.get("previous_message_ids") or ())
    latest_ids = tuple(diagnostics.get("latest_message_ids") or ())
    if not latest_ids:
        return None
    section_ids = set(previous_ids) | set(latest_ids)
    messages = [
        message for message in conversation.messages if message.id in section_ids
    ]
    if {message.id for message in messages} != section_ids:
        return None
    return build_universal_input(
        replace(
            conversation,
            messages=tuple(messages),
            pending_message_ids=latest_ids,
        ),
        identity_mode=_assessment_identity_mode(assessment),
    )


def _analyzer_output(
    assessment: SafetyAssessment | ExposureAssessment | NewsletterAssessment,
    guard_type: GuardType,
) -> dict[str, Any]:
    from echo_v2.services.guard_simple_worker import _assessment_output

    return _assessment_output(assessment, guard_type)


def _correlation(value: str | None) -> str | None:
    if value is None or not value:
        return None
    try:
        return correlation_id(value)
    except RuntimeError:
        return "unavailable"


# Generic child label — the monitored child's real name is identifying
# and must never reach the review payload.
_CHILD_LABEL = "monitored-child"


def sanitize_conversation_snapshot(
    serialized_input: dict[str, Any],
    *,
    identity_mode: str = IDENTITY_MODE_LEGACY,
) -> dict[str, Any]:
    """Remove identifying fields from a deserialized analyzer input.

    Kept: message IDs (opaque, required by the evidence rubric), message
    text, chat type, window metadata, and pseudonymous sender labels.
    Removed/replaced: the child's user ID and name (opaque hash / fixed
    label), the raw chat ID (phone/JID → opaque hash), and — for
    natural-names inputs — participant display names in message senders
    (→ the pseudonymous ``child``/``other``/``other_N`` vocabulary by first
    appearance). Message text is the sensitive core the reviewer is
    authorized to see — that authorization is enforced before this
    function is reached.

    ``identity_mode='stable_pseudonymized'`` preserves the privacy
    controls above but does NOT renumber the non-child senders: the
    analysis-time identities were validated upstream pseudonyms (the P
    identifier contract), so they pass through verbatim — sender
    identifiers and their references inside message text stay consistent
    (``P7: I spoke with P19`` keeps both). The monitored-child sender
    still maps to ``child`` (the flag-derived privacy control).
    """
    validate_identity_mode(identity_mode)
    sanitized = cast(
        "dict[str, Any]", json.loads(json.dumps(serialized_input, ensure_ascii=False))
    )
    child = sanitized.get("monitored_child")
    if isinstance(child, dict):
        child["user_id"] = _correlation(str(child.get("user_id") or "")) or None
        child["name"] = _CHILD_LABEL
    chat = sanitized.get("chat")
    if isinstance(chat, dict) and chat.get("id"):
        chat["id"] = _correlation(str(chat["id"]))
    context = sanitized.get("context")
    if isinstance(context, dict) and context.get("monitored_child"):
        # Natural-names format: the configured name is a plain string.
        context["monitored_child"] = _CHILD_LABEL
    if isinstance(context, dict) and context.get("monitored_child_name"):
        # Universal (Previous/Latest) format: the configured name is a
        # plain string under its own key.
        context["monitored_child_name"] = _CHILD_LABEL
    # Universal inputs carry no ``messages`` array — pseudonymize the
    # monitored-child sender (rendered with the real configured name at
    # analysis time) in both sections; the other senders are already the
    # pseudonymous P1..Pn contract ids.
    for section_key in ("previous_messages", "latest_messages"):
        section = sanitized.get(section_key)
        if not isinstance(section, list):
            continue
        for message in section:
            if (
                isinstance(message, dict)
                and isinstance(message.get("sender"), str)
                and message["sender"].endswith("(monitored child)")
            ):
                message["sender"] = "child"
    if not isinstance(child, dict):
        # Natural-names inputs (or unknown shapes) carry participant
        # display names as senders — they must never survive
        # sanitization. Legacy role-label snapshots keep their senders.
        messages = sanitized.get("messages")
        if isinstance(messages, list):
            if identity_mode == IDENTITY_MODE_STABLE_PSEUDONYMIZED:
                # Stable mode: the non-child senders are validated
                # upstream pseudonyms and pass through verbatim; only the
                # monitored child's configured name is replaced.
                _mark_child_senders(messages)
            else:
                _pseudonymize_senders(messages)
    return sanitized


def _mark_child_senders(messages: list[Any]) -> None:
    """Map monitored-child senders to ``child``; preserve all others.

    Stable mode: every non-child sender is a validated upstream pseudonym
    (the P identifier contract) and passes through verbatim — sender
    identifiers stay consistent with their references inside message
    text. The monitored child is still identified by the
    backend-derived flag, never by name, and its configured name never
    survives sanitization.
    """
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("is_monitored_child") is True:
            message["sender"] = "child"


def _pseudonymize_senders(messages: list[Any]) -> None:
    """Replace display-name senders with the pseudonymous role vocabulary.

    Distinct non-child speakers map to ``other``/``other_N`` in order of
    first appearance (preserving distinctness); monitored-child messages
    (identified by the backend-derived flag, never the name) map to
    ``child``.
    """
    labels: dict[str, str] = {}
    next_index = 1
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("is_monitored_child") is True:
            message["sender"] = "child"
            continue
        key = str(message.get("sender") or "")
        if key not in labels:
            labels[key] = "other" if next_index == 1 else f"other_{next_index}"
            next_index += 1
        message["sender"] = labels[key]


@dataclass(frozen=True)
class ReviewNotificationView:
    """Sanitized parent-facing notification content actually sent."""

    template_name: str
    language: str
    selected_template: str | None
    body_params: tuple[str, ...]
    sent_at: datetime | None

    def sanitized(self) -> dict[str, Any]:
        params = list(self.body_params)
        if params:
            # The first template body parameter is the child's name —
            # replace it with the generic label; the remaining params are
            # analyzer-derived summary text the reviewer needs.
            params[0] = _CHILD_LABEL
        return {
            "template_name": self.template_name,
            "language": self.language,
            "selected_template": self.selected_template,
            "body_params": params,
            "sent_at": self.sent_at.isoformat() if self.sent_at else None,
        }


def build_review_run_payload(
    *,
    context: RecoveredReviewContext,
    guard_type: str,
    notification: ReviewNotificationView,
    feedback: GuardParentFeedback,
    triggering_rating: str,
    job_created_at: datetime | None,
) -> dict[str, dict[str, Any]]:
    """Build the sanitized LangSmith review run payload.

    ``inputs`` — the original conversation snapshot and boundary;
    ``outputs`` — the original analyzer decision and the parent-facing
    notification; ``metadata`` — opaque correlation IDs, versions,
    completeness and provenance.
    """
    snapshot = sanitize_conversation_snapshot(
        context.serialized_input, identity_mode=context.identity_mode
    )
    raw_window = snapshot.get("window")
    window: dict[str, Any] = raw_window if isinstance(raw_window, dict) else {}
    raw_messages = snapshot.get("messages")
    messages: list[Any] = raw_messages if isinstance(raw_messages, list) else []
    decision: dict[str, Any] = {}
    if guard_type == "security":
        decision["parent_should_know"] = context.analyzer_output.get(
            "parent_should_know"
        )
        decision["child_role"] = context.analyzer_output.get("child_role")
    elif guard_type == "newsletter":
        # Content-incident contract: the binary decision only — no
        # child-role and no exposure category exists on this analyzer.
        decision["parent_should_know"] = context.analyzer_output.get(
            "parent_should_know"
        )
    else:
        decision["significant_exposure"] = context.analyzer_output.get(
            "significant_exposure"
        )
        decision["exposure_category"] = context.analyzer_output.get("category")
    feedback_changed = feedback.rating.value != triggering_rating
    raw_child = snapshot.get("monitored_child")
    monitored_child: dict[str, Any] = raw_child if isinstance(raw_child, dict) else {}
    raw_chat = snapshot.get("chat")
    chat: dict[str, Any] = raw_chat if isinstance(raw_chat, dict) else {}
    raw_context = snapshot.get("context")
    conversation_context: dict[str, Any] = (
        raw_context if isinstance(raw_context, dict) else {}
    )
    inputs = {
        "conversation_snapshot": snapshot,
        "monitored_child": {
            # Already sanitized to an opaque hash by
            # sanitize_conversation_snapshot; natural-names snapshots carry
            # the fixed label in context.monitored_child instead.
            "id": monitored_child.get("user_id"),
            "name": conversation_context.get("monitored_child"),
            "role": "child",
        },
        "chat_type": chat.get("type") or conversation_context.get("chat_type"),
        "assessment_boundary": {
            "window_start": window.get("start"),
            "window_end": window.get("end"),
            "message_count": len(messages),
            "truncated": window.get("truncated"),
            "omitted_message_count": window.get("omitted_message_count"),
        },
        "media_enrichments": [
            {
                "message_id": view["message_id"],
                "status": view["status"],
                "kind": view["kind"],
            }
            for view in context.media_enrichments
        ],
    }
    outputs = {
        "analyzer_decision": decision,
        "evidence_message_ids": list(context.evidence_message_ids),
        "summary": context.analyzer_output.get("summary"),
        "reason": context.analyzer_output.get("reason"),
        "notification": notification.sanitized(),
        "parent_feedback": {
            "triggering_rating": triggering_rating,
            "effective_rating": feedback.rating.value,
            "feedback_changed": feedback_changed,
            "provider_timestamp": (
                feedback.provider_timestamp.isoformat()
                if feedback.provider_timestamp
                else None
            ),
        },
    }
    metadata = {
        "guard_type": guard_type,
        "analyzer_model": context.analyzer_model,
        "analyzer_prompt_version": context.analyzer_prompt_version,
        "analyzer_version": context.analyzer_version,
        "snapshot_completeness": context.completeness,
        "provenance": context.provenance,
        "review_schema_version": REVIEW_SCHEMA_VERSION,
        "child_hash": _correlation(feedback.child_user_id),
        "guardian_hash": _correlation(feedback.guardian_user_id),
        "assessment_ref": _correlation(context.assessment_id),
        "feedback_timestamp": (
            feedback.provider_timestamp.isoformat()
            if feedback.provider_timestamp
            else None
        ),
        "assessment_timestamp": (
            context.assessment_created_at.isoformat()
            if context.assessment_created_at
            else None
        ),
        "notification_timestamp": (
            notification.sent_at.isoformat() if notification.sent_at else None
        ),
        "job_created_at": (job_created_at.isoformat() if job_created_at else None),
    }
    return {"inputs": inputs, "outputs": outputs, "metadata": metadata}


def snapshot_content_fingerprint(serialized_input: dict[str, Any]) -> str:
    """Stable fingerprint of a conversation snapshot's message content.

    Used by the candidate export to detect duplicate conversations across
    review runs (independent of message ID differences between separate
    assessments of the same chat).
    """
    messages = serialized_input.get("messages")
    parts: list[str] = []
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict):
                parts.append(f"{message.get('sender', '')}|{message.get('text', '')}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def snapshot_chat_type(serialized_input: dict[str, Any]) -> str | None:
    """Read a conversation snapshot's chat type across format generations.

    Legacy role-label snapshots carry ``chat.type``; current natural-names
    production snapshots carry ``context.chat_type`` (see
    ``build_review_run_payload`` and the shared investigation panel, which
    read both the same way). Returns ``None`` when neither is present.
    """
    chat = serialized_input.get("chat")
    if isinstance(chat, dict) and chat.get("type"):
        return str(chat["type"])
    context = serialized_input.get("context")
    if isinstance(context, dict) and context.get("chat_type"):
        return str(context["chat_type"])
    return None
