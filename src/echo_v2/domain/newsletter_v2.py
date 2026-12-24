"""Domain contracts for the Newsletter Guard V2 (per-post) pipeline.

Newsletter V2 treats every channel post as an independent broadcast item:
each post carries its own links, media evidence and decision, with the
notification decision separated from evidence-processing completion (a
no-alert post with pending evidence stays eligible for reevaluation —
the runtime derives evidence availability deterministically from the
supplied retrieval states).

The Echo-side states below map onto the finalized GuardMyTeen Newsletter
V2 contracts (``guardmyteen_ai.newsletter_v2.contracts``):

- link inspection status: ``fetched_content`` / ``awaiting_retry`` /
  ``inaccessible_terminal`` / ``deferred_budget``
- media evidence status: ``available`` / ``pending`` / ``unavailable``

Persisted per-post operational states (``NewsletterPostState``) separate
the current notification decision from evidence processing:

- ``fully_assessed`` — decision recorded, all supplied evidence retrieved.
- ``partially_assessed`` — decision recorded; some evidence is
  terminally unavailable, but the available evidence suffices.
- ``awaiting_evidence`` — retryable evidence missing (links or media);
  the post is NOT fully processed and stays eligible for reevaluation.
- ``terminally_unavailable`` — no analyzable evidence at all; never a
  negative decision and never an alert.
- ``semantically_unresolved`` — the analyzer could not produce a valid
  decision for the post after bounded retries; persisted for human
  review, never a negative and never an alert, no automatic retry.

Privacy: newsletter content is exempt from pseudonymization — the V2
contracts carry original post text, captions and Echo enrichment
as-is. Shared link-cache records carry no child-specific information.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class NewsletterLinkStatus(str, Enum):
    """Echo-side per-link inspection state (persists across retries)."""

    PENDING = "pending"
    FETCHED = "fetched"
    AWAITING_RETRY = "awaiting_retry"
    DEFERRED_BUDGET = "deferred_budget"
    INACCESSIBLE = "inaccessible"


class NewsletterPostState(str, Enum):
    """Persisted per-post operational state."""

    FULLY_ASSESSED = "fully_assessed"
    PARTIALLY_ASSESSED = "partially_assessed"
    AWAITING_EVIDENCE = "awaiting_evidence"
    TERMINALLY_UNAVAILABLE = "terminally_unavailable"
    SEMANTICALLY_UNRESOLVED = "semantically_unresolved"


#: Post states that complete processing (the message is marked
#: Guard-processed and is never re-analyzed automatically).
NEWSLETTER_POST_COMPLETED_STATES = frozenset(
    {
        NewsletterPostState.FULLY_ASSESSED,
        NewsletterPostState.PARTIALLY_ASSESSED,
        NewsletterPostState.TERMINALLY_UNAVAILABLE,
        NewsletterPostState.SEMANTICALLY_UNRESOLVED,
    }
)


@dataclass(frozen=True)
class NewsletterExtractedContent:
    """Bounded destination content extracted from one inspected link."""

    title: str = ""
    description: str = ""
    text: str = ""


@dataclass(frozen=True)
class NewsletterMediaEvidence:
    """One media analysis result attached to a post or link inspection."""

    kind: str  # image_description | video_description | audio_transcription
    status: str  # available | pending | unavailable
    text: str = ""


@dataclass(frozen=True)
class NewsletterLinkRecord:
    """One per-post link and its inspection state (per-child, per-post).

    ``link_index`` is the 1-based order of first appearance of the URL
    in the post's original content — stable across retries because
    posts are immutable. The GuardMyTeen evidence ref for this link is
    ``M{post-position}:L{link_index}`` within an analysis request.
    """

    child_user_id: str
    chat_id: str
    message_id: str
    link_index: int
    url: str
    status: NewsletterLinkStatus = NewsletterLinkStatus.PENDING
    content_kind: str = "unknown"
    destination_domain: str | None = None
    resolved_url: str | None = None
    extracted: NewsletterExtractedContent = field(
        default_factory=NewsletterExtractedContent
    )
    media_evidence: tuple[NewsletterMediaEvidence, ...] = ()
    error_code: str | None = None
    attempts: int = 0
    next_retry_at: datetime | None = None
    cache_hit: bool = False
    fetched_at: datetime | None = None
    updated_at: datetime | None = None

    @property
    def retryable(self) -> bool:
        return self.status in (
            NewsletterLinkStatus.AWAITING_RETRY,
            NewsletterLinkStatus.DEFERRED_BUDGET,
            NewsletterLinkStatus.PENDING,
        )


@dataclass(frozen=True)
class NewsletterPostAssessment:
    """Per-post decision plus derived evidence availability."""

    child_user_id: str
    chat_id: str
    connection_id: str
    message_id: str
    post_state: NewsletterPostState
    parent_should_know: bool | None = None
    harm_categories: tuple[str, ...] = ()
    severity: str | None = None
    reasoning: str | None = None
    evidence_refs: tuple[str, ...] = ()
    evidence_message_ids: tuple[str, ...] = ()
    evidence_status: str | None = None
    missing_evidence_refs: tuple[str, ...] = ()
    retry_recommended: bool = False
    attempts: int = 0
    next_retry_at: datetime | None = None
    input_content_hash: str | None = None
    analyzer_version: str = ""
    prompt_version: str = ""
    model: str = ""
    published_at: datetime | None = None
    completed_at: datetime | None = None
    updated_at: datetime | None = None
    error_code: str | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class NewsletterSharedLinkRecord:
    """A cross-child shared link-inspection result (no child data).

    Eligibility-screened public-link inspections only (both the
    original URL and the resolved destination pass the screen): the
    record carries the URL fingerprint and inspection version, the
    bounded extracted content, and TTLs (success 7 days, failure 24
    hours). ``complete=False`` marks an inspection whose webpage
    content was fetched but whose required image inspections were
    budget-deferred: the successfully collected evidence is preserved
    (``planned_images`` lists the intended image URLs) and only the
    missing work is retried — an incomplete record is never treated as
    a completed inspection.
    """

    url_fingerprint: str
    inspection_version: str
    success: bool
    content_kind: str = "unknown"
    destination_domain: str | None = None
    resolved_url: str | None = None
    # Payload-shaped (dicts cross the JSON boundary; the persistence
    # layer serializes both the dataclass and dict forms).
    extracted: Any = field(default_factory=NewsletterExtractedContent)
    media_evidence: Any = ()
    planned_images: tuple[str, ...] = ()
    redirect_destinations: tuple[str, ...] = ()
    complete: bool = True
    error_code: str | None = None
    fetched_at: datetime | None = None
    expires_at: datetime | None = None


__all__ = [
    "NEWSLETTER_POST_COMPLETED_STATES",
    "NewsletterExtractedContent",
    "NewsletterLinkRecord",
    "NewsletterLinkStatus",
    "NewsletterMediaEvidence",
    "NewsletterPostAssessment",
    "NewsletterPostState",
    "NewsletterSharedLinkRecord",
]
