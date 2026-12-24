"""Persistence contracts for the Newsletter Guard V2 (per-post) pipeline.

Three stores:

- :class:`NewsletterLinkRepository` — per-child, per-post link records
  (original URLs, inspection state, bounded extracted content, retry
  scheduling). Child-scoped by design; never shared across children.
- :class:`NewsletterPostRepository` — per-post decisions and operational
  states (independent retry eligibility per post).
- :class:`NewsletterSharedLinkCache` — the privacy-safe cross-child
  cache of public-link inspection results. Records are keyed by
  ``(url_fingerprint, inspection_version)``, carry no child-specific
  information, and expire (success TTL 7 days, failure TTL 24 hours).

The atomic window commit (window assessment + per-post results +
processing checkpoint + judge outbox) extends the existing
``GuardSimpleAssessmentCommitRepository`` with
``commit_newsletter_v2_outcome`` so it shares the newsletter arm's
transaction and checkpoint machinery.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Protocol, runtime_checkable

from echo_v2.domain.newsletter_v2 import (
    NewsletterLinkRecord,
    NewsletterPostAssessment,
    NewsletterSharedLinkRecord,
)

__all__ = [
    "DEFAULT_SHARED_LINK_FAILURE_TTL",
    "DEFAULT_SHARED_LINK_SUCCESS_TTL",
    "InMemoryNewsletterLinkRepository",
    "InMemoryNewsletterPostRepository",
    "InMemoryNewsletterSharedLinkCache",
    "NewsletterLinkRepository",
    "NewsletterPostRepository",
    "NewsletterSharedLinkCache",
]

#: Shared-cache TTLs (spec): 7 days for successful inspections, 24
#: hours for failures (a failing destination recovers quickly or the
#: record refreshes on the next inspection).
DEFAULT_SHARED_LINK_SUCCESS_TTL = timedelta(days=7)
DEFAULT_SHARED_LINK_FAILURE_TTL = timedelta(hours=24)


@runtime_checkable
class NewsletterLinkRepository(Protocol):
    async def list_for_messages(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        message_ids: list[str],
    ) -> list[NewsletterLinkRecord]:
        """All link records for the given posts, ordered by
        (message, link_index)."""
        ...

    async def upsert_links(self, records: list[NewsletterLinkRecord]) -> None:
        """Persist link records (create or update by child/chat/message/
        link_index). A URL change at a stable index replaces the record's
        inspection state (a post is immutable, so this only happens on a
        data correction)."""
        ...


@runtime_checkable
class NewsletterPostRepository(Protocol):
    async def list_for_messages(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        message_ids: list[str],
    ) -> list[NewsletterPostAssessment]:
        """Persisted per-post assessments for the given posts."""
        ...

    async def upsert_posts(self, assessments: list[NewsletterPostAssessment]) -> None:
        """Persist per-post results (create or update by child/chat/
        message). One post's result never affects another post's row."""
        ...


@runtime_checkable
class NewsletterSharedLinkCache(Protocol):
    async def get(
        self,
        *,
        url_fingerprint: str,
        inspection_version: str,
        now: datetime,
    ) -> NewsletterSharedLinkRecord | None:
        """The non-expired cached record, or ``None`` on miss/expiry.

        Version-based invalidation: only records written under the same
        ``inspection_version`` are visible.
        """
        ...

    async def put(self, record: NewsletterSharedLinkRecord) -> None:
        """Insert or replace the record for (fingerprint, version)."""
        ...


class InMemoryNewsletterLinkRepository:
    """In-memory link records for tests and the local harness."""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str, str, int], NewsletterLinkRecord] = {}

    async def list_for_messages(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        message_ids: list[str],
    ) -> list[NewsletterLinkRecord]:
        wanted = {(child_user_id, chat_id, message_id) for message_id in message_ids}
        return sorted(
            (
                record
                for (child, chat, message, _index), record in self._records.items()
                if (child, chat, message) in wanted
            ),
            key=lambda record: (record.message_id, record.link_index),
        )

    async def upsert_links(self, records: list[NewsletterLinkRecord]) -> None:
        for record in records:
            self._records[
                (
                    record.child_user_id,
                    record.chat_id,
                    record.message_id,
                    record.link_index,
                )
            ] = record


class InMemoryNewsletterPostRepository:
    """In-memory per-post assessments for tests and the local harness."""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str, str], NewsletterPostAssessment] = {}

    async def list_for_messages(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        message_ids: list[str],
    ) -> list[NewsletterPostAssessment]:
        return [
            self._records[(child_user_id, chat_id, message_id)]
            for message_id in message_ids
            if (child_user_id, chat_id, message_id) in self._records
        ]

    async def upsert_posts(self, assessments: list[NewsletterPostAssessment]) -> None:
        for assessment in assessments:
            self._records[
                (assessment.child_user_id, assessment.chat_id, assessment.message_id)
            ] = assessment


class InMemoryNewsletterSharedLinkCache:
    """In-memory shared link cache for tests and the local harness."""

    def __init__(
        self,
        *,
        success_ttl: timedelta = DEFAULT_SHARED_LINK_SUCCESS_TTL,
        failure_ttl: timedelta = DEFAULT_SHARED_LINK_FAILURE_TTL,
    ) -> None:
        self._records: dict[tuple[str, str], NewsletterSharedLinkRecord] = {}
        self._success_ttl = success_ttl
        self._failure_ttl = failure_ttl

    async def get(
        self,
        *,
        url_fingerprint: str,
        inspection_version: str,
        now: datetime,
    ) -> NewsletterSharedLinkRecord | None:
        record = self._records.get((url_fingerprint, inspection_version))
        if record is None:
            return None
        if record.expires_at is not None and record.expires_at <= now:
            return None  # expired — refresh on next write
        return record

    async def put(self, record: NewsletterSharedLinkRecord) -> None:
        expires_at = record.expires_at
        if expires_at is None:
            base = record.fetched_at or datetime.now(timezone.utc)
            expires_at = base + (
                self._success_ttl if record.success else self._failure_ttl
            )
            record = NewsletterSharedLinkRecord(
                url_fingerprint=record.url_fingerprint,
                inspection_version=record.inspection_version,
                success=record.success,
                content_kind=record.content_kind,
                destination_domain=record.destination_domain,
                resolved_url=record.resolved_url,
                extracted=record.extracted,
                media_evidence=record.media_evidence,
                error_code=record.error_code,
                fetched_at=record.fetched_at,
                expires_at=expires_at,
            )
        self._records[(record.url_fingerprint, record.inspection_version)] = record
