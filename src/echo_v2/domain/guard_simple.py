"""Domain contracts for the independent Baseline B Guard analyzer."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class ChildRole(str, Enum):
    TARGET = "target"
    PARTICIPANT = "participant"
    BYSTANDER = "bystander"
    UNKNOWN = "unknown"


class SecurityCategory(str, Enum):
    """Supplementary harm-category telemetry for positive Security decisions.

    The binary ``parent_should_know`` decision is independent of this
    classification; the category only labels the primary reason for an
    already-positive decision.
    """

    BULLYING = "bullying"
    VIOLENCE = "violence"
    COERCION = "coercion"
    SEXUAL_HARM = "sexual_harm"
    UNSAFE_CONTACT = "unsafe_contact"
    EMOTIONAL_DISTRESS = "emotional_distress"
    BOUNDARY_VIOLATION = "boundary_violation"
    OTHER = "other"


@dataclass(frozen=True)
class SimpleConversationMessage:
    id: str
    sender: str
    text: str
    # Backend-derived monitored-child attribution (direction-based), never
    # inferred from display names. Serialized into LLM payloads only when
    # true; identical display names across participants stay possible.
    is_monitored_child: bool = False
    timestamp: datetime | None = None
    enrichment_version: str | None = None
    enrichment_status: str | None = None
    enrichment_error: str | None = None
    next_retry_at: datetime | None = None
    # The WhatsApp edit timestamp of the last applied edit as READ with
    # this message (None = never edited). The analysis checkpoint fences
    # on it: a message edited after the analysis read it is never
    # checkpointed as analyzed — the outcome is rejected and retried.
    # Never serialized into LLM payloads.
    edited_at: datetime | None = None


@dataclass(frozen=True)
class SimpleConversation:
    child_user_id: str
    child_name: str
    chat_id: str
    chat_type: str
    connection_id: str
    timezone: str
    window_start: datetime
    window_end: datetime
    monitored_child_role: str
    chat_name: str = ""
    messages: tuple[SimpleConversationMessage, ...] = ()
    truncated: bool = False
    omitted_message_count: int = 0
    identity_verified: bool = True
    identity_reason: str | None = None
    pending_message_ids: tuple[str, ...] = ()

    @property
    def input_message_ids(self) -> tuple[str, ...]:
        return tuple(message.id for message in self.messages)

    @property
    def incomplete_media_evidence(self) -> bool:
        # Terminal enrichments (media fundamentally unavailable — no mediaKey,
        # too large, etc.) are not "incomplete": retrying won't help and the
        # analyzer should proceed with whatever text evidence is available
        # (captions, other messages). Only pending/processing/failed enrichments
        # are incomplete — the media might still arrive.
        return any(
            message.enrichment_status in ("pending", "processing", "failed")
            for message in self.messages
            if message.enrichment_status is not None
        )

    @property
    def usable_evidence(self) -> bool:
        return any(message.text.strip() for message in self.messages)


@dataclass(frozen=True)
class SafetyAssessment:
    """Immutable semantic assessment plus provenance for assessment history."""

    parent_should_know: bool | None
    child_role: ChildRole
    summary: str
    evidence_message_ids: tuple[str, ...]
    reason: str
    category: SecurityCategory | None = None
    input_message_ids: tuple[str, ...] = ()
    input_content_hash: str | None = None
    child_user_id: str = ""
    child_name: str = ""
    connection_id: str = ""
    chat_id: str = ""
    chat_type: str = ""
    chat_name: str = ""
    timezone: str = ""
    window_start: datetime | None = None
    window_end: datetime | None = None
    truncated: bool = False
    omitted_message_count: int = 0
    identity_verified: bool = True
    identity_reason: str | None = None
    model: str = ""
    prompt_version: str = ""
    analyzer_version: str = ""
    created_at: datetime | None = None
    first_detected_at: datetime | None = None
    last_evidence_at: datetime | None = None
    id: str | None = None
    resolved_at: datetime | None = None
    resolved_by: str | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)


__all__ = [
    "ChildRole",
    "SafetyAssessment",
    "SecurityCategory",
    "SimpleConversation",
    "SimpleConversationMessage",
]
