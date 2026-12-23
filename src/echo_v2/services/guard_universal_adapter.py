"""Compatibility adapter — Universal decision → Echo assessment contracts.

Maps one validated Universal Analyzer decision to the two existing Echo
assessment types (Security-mapped :class:`SafetyAssessment` and
Exposure-mapped :class:`ExposureAssessment`), both persisted for every
Universal batch regardless of channel. No values are fabricated:
``category`` is null and ``child_role`` is ``unknown`` everywhere (the
existing database contracts permit both), ``summary`` is the Universal
parent message exactly when positive, and evidence ids are resolved to the
persistent message UUIDs through the request-local short-id map.

Mapping (one decision → exactly one positive arm, never both):

| Universal result                | Security | Exposure |
|---------------------------------|----------|---------|
| positive, type ``security``     | True     | False    |
| positive, type ``exposure``     | False    | True     |
| negative                        | False    | False    |
| operational failure (upstream)  | — nothing persisted; the processor raises |

Operational nulls (media deferral, identity gate) are applied by the
processor around the adapter, mirroring the legacy backend gates.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from echo_v2.domain.guard_exposure import ExposureAssessment
from echo_v2.domain.guard_simple import (
    ChildRole,
    SafetyAssessment,
    SimpleConversation,
)
from echo_v2.services.guard_universal_analyzer import UniversalGuardOutput
from echo_v2.services.guard_universal_payload import UniversalInput

__all__ = ["UniversalAdaptedAssessments", "adapt_universal_decision"]

_logger = logging.getLogger("echo_v2.services.guard_universal_adapter")


def universal_input_hash(universal_input: UniversalInput) -> str:
    """Content hash over the exact serialized Universal model input.

    Deliberately distinct from the legacy window hash: it fingerprints what
    the analyzer actually received, so the media-retry dedup and the
    feedback-review snapshot verification both operate on the real input.
    """
    return hashlib.sha256(universal_input.serialized.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class UniversalAdaptedAssessments:
    security: SafetyAssessment
    exposure: ExposureAssessment
    decision_id: str


def _base_diagnostics(
    *,
    output: UniversalGuardOutput,
    universal_input: UniversalInput,
    conversation: SimpleConversation,
    schema_sha256: str,
    prompt_sha256: str,
    decision_id: str,
    analysis_mode: str,
    identity_mode: str,
) -> dict[str, Any]:
    return {
        "analysis_mode": analysis_mode,
        "identity_mode": identity_mode,
        "notification_type": output.notification_type,
        "universal_decision_id": decision_id,
        "schema_sha256": schema_sha256,
        "prompt_sha256": prompt_sha256,
        "previous_message_ids": list(universal_input.previous_message_ids),
        "latest_message_ids": list(universal_input.latest_message_ids),
        "previous_context_truncated": universal_input.previous_context_truncated,
        "text_truncated": universal_input.text_truncated,
        "truncated": conversation.truncated,
        "omitted_message_count": conversation.omitted_message_count,
        "identity_verified": conversation.identity_verified,
    }


def adapt_universal_decision(
    *,
    output: UniversalGuardOutput,
    conversation: SimpleConversation,
    universal_input: UniversalInput,
    model: str,
    prompt_version: str,
    analyzer_version: str,
    schema_sha256: str,
    prompt_sha256: str,
    target_version: int | None = None,
    analysis_mode: str = "universal",
    identity_mode: str = "legacy",
) -> UniversalAdaptedAssessments:
    """Map a validated Universal decision to the two Echo assessments.

    The output must already have passed ``validate_universal_output`` — the
    adapter maps, it never re-decides. ``analysis_mode`` records which
    analyzer arm produced the decision (``universal`` default keeps the
    existing rows byte-identical; the cognitive arm passes ``cognitive``).
    ``identity_mode`` records the participant-identity contract the input
    was built under, so the feedback-review reconstruction can reproduce
    the exact serialized bytes.
    """
    decision_id = str(uuid4())
    evidence_uuids = tuple(
        universal_input.short_to_id[short_id]
        for short_id in output.evidence_message_ids
    )
    positive = output.parent_should_know is True
    security_positive = positive and output.notification_type == "security"
    exposure_positive = positive and output.notification_type == "exposure"
    observed_at = datetime.now(timezone.utc)
    evidence_by_id = {message.id: message for message in conversation.messages}
    evidence_timestamps = tuple(
        message.timestamp
        for message in (evidence_by_id.get(message_id) for message_id in evidence_uuids)
        if message is not None and message.timestamp is not None
    )
    diagnostics = _base_diagnostics(
        output=output,
        universal_input=universal_input,
        conversation=conversation,
        schema_sha256=schema_sha256,
        prompt_sha256=prompt_sha256,
        decision_id=decision_id,
        analysis_mode=analysis_mode,
        identity_mode=identity_mode,
    )
    input_content_hash = universal_input_hash(universal_input)
    security = SafetyAssessment(
        parent_should_know=security_positive,
        child_role=ChildRole.UNKNOWN,
        category=None,
        summary=(output.parent_message or "") if security_positive else "",
        evidence_message_ids=evidence_uuids,
        reason=output.reason,
        input_message_ids=universal_input.input_message_ids,
        input_content_hash=input_content_hash,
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
        created_at=observed_at,
        first_detected_at=observed_at if security_positive else None,
        last_evidence_at=max(evidence_timestamps, default=None)
        if security_positive
        else None,
        diagnostics=dict(diagnostics),
    )
    exposure = ExposureAssessment(
        significant_exposure=exposure_positive,
        category=None,
        summary=(output.parent_message or "") if exposure_positive else "",
        evidence_message_ids=evidence_uuids if exposure_positive else (),
        reason=output.reason,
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
        input_content_hash=input_content_hash,
        truncated=conversation.truncated,
        omitted_message_count=conversation.omitted_message_count,
        model=model,
        prompt_version=prompt_version,
        analyzer_version=analyzer_version,
        created_at=observed_at,
        diagnostics=dict(diagnostics),
    )
    _logger.info(
        "universal decision adapted child_user_id=%s chat_id=%s positive=%s "
        "notification_type=%s evidence_count=%d",
        conversation.child_user_id,
        conversation.chat_id,
        positive,
        output.notification_type,
        len(evidence_uuids),
    )
    return UniversalAdaptedAssessments(
        security=security, exposure=exposure, decision_id=decision_id
    )
