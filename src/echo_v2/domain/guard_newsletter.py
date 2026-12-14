"""Domain contracts for channel (WhatsApp newsletter) content screening."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class NewsletterCategory(str, Enum):
    """Supplementary harm-category telemetry for positive Newsletter decisions.

    The binary ``parent_should_know`` decision is independent of this
    classification; the category only labels the primary reason for an
    already-positive decision.
    """

    SEXUAL_CONTENT = "sexual_content"
    SELF_HARM = "self_harm"
    DANGEROUS_CHALLENGE = "dangerous_challenge"
    EXTREME_VIOLENCE = "extreme_violence"
    DRUG_SOLICITATION = "drug_solicitation"
    GAMBLING = "gambling"
    SCAM = "scam"
    OTHER = "other"


@dataclass(frozen=True)
class NewsletterAssessment:
    """A one-way channel content assessment.

    Content incident semantics: every message in a channel is authored by
    the channel, the child cannot reply, and the child's identity,
    participation, and role are not part of the assessment. There is no
    child-role attribution and no interpersonal-dynamics vocabulary on
    this contract by design — it carries only what the channel published
    and whether that content warrants parental attention.
    """

    parent_should_know: bool | None
    summary: str
    evidence_message_ids: tuple[str, ...]
    reason: str
    category: NewsletterCategory | None = None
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
    model: str = ""
    prompt_version: str = ""
    analyzer_version: str = ""
    created_at: datetime | None = None
    first_detected_at: datetime | None = None
    last_evidence_at: datetime | None = None
    id: str | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)


__all__ = ["NewsletterAssessment", "NewsletterCategory"]
