"""Postgres repositories for the Newsletter V2 (per-post) pipeline.

- :class:`PostgresNewsletterLinkRepository` — per-child, per-post link
  records with bounded retry scheduling.
- :class:`PostgresNewsletterPostRepository` — per-post decisions and
  operational states.
- :class:`PostgresNewsletterSharedLinkCache` — the privacy-safe
  cross-child cache of eligibility-screened public link inspections
  (success TTL 7 days, failure TTL 24 hours, version-based
  invalidation; no child data ever stored).

ORM objects never escape the persistence layer — repositories
translate between the domain dataclasses and rows.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.domain.newsletter_v2 import (
    NewsletterExtractedContent,
    NewsletterLinkRecord,
    NewsletterLinkStatus,
    NewsletterMediaEvidence,
    NewsletterPostAssessment,
    NewsletterPostState,
    NewsletterSharedLinkRecord,
)
from echo_v2.persistence.newsletter_v2 import (
    DEFAULT_SHARED_LINK_FAILURE_TTL,
    DEFAULT_SHARED_LINK_SUCCESS_TTL,
)
from echo_v2.persistence.orm import (
    NewsletterPostAssessmentRow,
    NewsletterPostLinkRow,
    NewsletterSharedLinkCacheRow,
)

__all__ = [
    "PostgresNewsletterLinkRepository",
    "PostgresNewsletterPostRepository",
    "PostgresNewsletterSharedLinkCache",
]


def _extracted_to_json(extracted: NewsletterExtractedContent) -> dict[str, Any]:
    return {
        "title": extracted.title,
        "description": extracted.description,
        "text": extracted.text,
    }


def _json_to_extracted(value: Any) -> NewsletterExtractedContent:
    if not isinstance(value, dict):
        return NewsletterExtractedContent()
    return NewsletterExtractedContent(
        title=str(value.get("title") or ""),
        description=str(value.get("description") or ""),
        text=str(value.get("text") or ""),
    )


def _media_to_json(media: NewsletterMediaEvidence) -> dict[str, Any]:
    return {"kind": media.kind, "status": media.status, "text": media.text}


def _json_to_media(value: Any) -> NewsletterMediaEvidence:
    if not isinstance(value, dict):
        return NewsletterMediaEvidence(kind="image_description", status="unavailable")
    return NewsletterMediaEvidence(
        kind=str(value.get("kind") or "image_description"),
        status=str(value.get("status") or "unavailable"),
        text=str(value.get("text") or ""),
    )


def _link_values(record: NewsletterLinkRecord) -> dict[str, Any]:
    values: dict[str, Any] = {
        "child_user_id": record.child_user_id,
        "chat_id": record.chat_id,
        "message_id": record.message_id,
        "link_index": record.link_index,
        "url": record.url,
        "status": record.status.value,
        "content_kind": record.content_kind,
        "destination_domain": record.destination_domain,
        "resolved_url": record.resolved_url,
        "extracted": _extracted_to_json(record.extracted),
        "media_evidence": [_media_to_json(m) for m in record.media_evidence],
        "error_code": record.error_code,
        "attempts": record.attempts,
        "next_retry_at": record.next_retry_at,
        "cache_hit": record.cache_hit,
        "fetched_at": record.fetched_at,
        "updated_at": datetime.now(timezone.utc),
    }
    return values


def _link_to_domain(row: NewsletterPostLinkRow) -> NewsletterLinkRecord:
    return NewsletterLinkRecord(
        child_user_id=str(row.child_user_id),
        chat_id=row.chat_id,
        message_id=row.message_id,
        link_index=row.link_index,
        url=row.url,
        status=NewsletterLinkStatus(row.status),
        content_kind=row.content_kind,
        destination_domain=row.destination_domain,
        resolved_url=row.resolved_url,
        extracted=_json_to_extracted(row.extracted),
        media_evidence=tuple(_json_to_media(m) for m in row.media_evidence or []),
        error_code=row.error_code,
        attempts=row.attempts,
        next_retry_at=row.next_retry_at,
        cache_hit=row.cache_hit,
        fetched_at=row.fetched_at,
        updated_at=row.updated_at,
    )


class PostgresNewsletterLinkRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def list_for_messages(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        message_ids: list[str],
    ) -> list[NewsletterLinkRecord]:
        if not message_ids:
            return []
        async with self._sessions() as session:
            rows = (
                (
                    await session.execute(
                        select(NewsletterPostLinkRow)
                        .where(
                            NewsletterPostLinkRow.child_user_id
                            == uuid.UUID(child_user_id),
                            NewsletterPostLinkRow.chat_id == chat_id,
                            NewsletterPostLinkRow.message_id.in_(message_ids),
                        )
                        .order_by(
                            NewsletterPostLinkRow.message_id,
                            NewsletterPostLinkRow.link_index,
                        )
                    )
                )
                .scalars()
                .all()
            )
            return [_link_to_domain(row) for row in rows]

    async def upsert_links(self, records: list[NewsletterLinkRecord]) -> None:
        if not records:
            return
        async with self._sessions() as session:
            for record in records:
                values = _link_values(record)
                await session.execute(
                    pg_insert(NewsletterPostLinkRow)
                    .values(**values)
                    .on_conflict_do_update(
                        constraint="uq_newsletter_links_child_chat_message_index",
                        set_={
                            column: values[column]
                            for column in values
                            if column
                            not in (
                                "child_user_id",
                                "chat_id",
                                "message_id",
                                "link_index",
                                "created_at",
                            )
                        },
                    )
                )
            await session.commit()


def _post_values(assessment: NewsletterPostAssessment) -> dict[str, Any]:
    return {
        "child_user_id": assessment.child_user_id,
        "chat_id": assessment.chat_id,
        "connection_id": assessment.connection_id,
        "message_id": assessment.message_id,
        "post_state": assessment.post_state.value,
        "parent_should_know": assessment.parent_should_know,
        "harm_categories": list(assessment.harm_categories),
        "severity": assessment.severity,
        "reasoning": assessment.reasoning,
        "evidence_refs": list(assessment.evidence_refs),
        "evidence_message_ids": list(assessment.evidence_message_ids),
        "evidence_status": assessment.evidence_status,
        "missing_evidence_refs": list(assessment.missing_evidence_refs),
        "retry_recommended": assessment.retry_recommended,
        "attempts": assessment.attempts,
        "next_retry_at": assessment.next_retry_at,
        "input_content_hash": assessment.input_content_hash,
        "analyzer_version": assessment.analyzer_version,
        "prompt_version": assessment.prompt_version,
        "model": assessment.model,
        "published_at": assessment.published_at,
        "completed_at": assessment.completed_at,
        "error_code": assessment.error_code,
        "diagnostics": _json_safe(assessment.diagnostics),
        "updated_at": datetime.now(timezone.utc),
    }


def _post_to_domain(row: NewsletterPostAssessmentRow) -> NewsletterPostAssessment:
    return NewsletterPostAssessment(
        child_user_id=str(row.child_user_id),
        chat_id=row.chat_id,
        connection_id=str(row.connection_id),
        message_id=row.message_id,
        post_state=NewsletterPostState(row.post_state),
        parent_should_know=row.parent_should_know,
        harm_categories=tuple(row.harm_categories or ()),
        severity=row.severity,
        reasoning=row.reasoning,
        evidence_refs=tuple(row.evidence_refs or ()),
        evidence_message_ids=tuple(row.evidence_message_ids or ()),
        evidence_status=row.evidence_status,
        missing_evidence_refs=tuple(row.missing_evidence_refs or ()),
        retry_recommended=row.retry_recommended,
        attempts=row.attempts,
        next_retry_at=row.next_retry_at,
        input_content_hash=row.input_content_hash,
        analyzer_version=row.analyzer_version,
        prompt_version=row.prompt_version,
        model=row.model,
        published_at=row.published_at,
        completed_at=row.completed_at,
        updated_at=row.updated_at,
        error_code=row.error_code,
        diagnostics=row.diagnostics or {},
    )


def _json_safe(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


class PostgresNewsletterPostRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def list_for_messages(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        message_ids: list[str],
    ) -> list[NewsletterPostAssessment]:
        if not message_ids:
            return []
        async with self._sessions() as session:
            rows = (
                (
                    await session.execute(
                        select(NewsletterPostAssessmentRow).where(
                            NewsletterPostAssessmentRow.child_user_id
                            == uuid.UUID(child_user_id),
                            NewsletterPostAssessmentRow.chat_id == chat_id,
                            NewsletterPostAssessmentRow.message_id.in_(message_ids),
                        )
                    )
                )
                .scalars()
                .all()
            )
            return [_post_to_domain(row) for row in rows]

    async def upsert_posts(self, assessments: list[NewsletterPostAssessment]) -> None:
        if not assessments:
            return
        async with self._sessions() as session:
            for assessment in assessments:
                values = _post_values(assessment)
                await session.execute(
                    pg_insert(NewsletterPostAssessmentRow)
                    .values(**values)
                    .on_conflict_do_update(
                        constraint="uq_newsletter_posts_child_chat_message",
                        set_={
                            column: values[column]
                            for column in values
                            if column
                            not in (
                                "child_user_id",
                                "chat_id",
                                "message_id",
                                "created_at",
                            )
                        },
                    )
                )
            await session.commit()


class PostgresNewsletterSharedLinkCache:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        success_ttl: timedelta = DEFAULT_SHARED_LINK_SUCCESS_TTL,
        failure_ttl: timedelta = DEFAULT_SHARED_LINK_FAILURE_TTL,
    ) -> None:
        self._sessions = session_factory
        self._success_ttl = success_ttl
        self._failure_ttl = failure_ttl

    async def get(
        self,
        *,
        url_fingerprint: str,
        inspection_version: str,
        now: datetime,
    ) -> NewsletterSharedLinkRecord | None:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(NewsletterSharedLinkCacheRow).where(
                        NewsletterSharedLinkCacheRow.url_fingerprint == url_fingerprint,
                        NewsletterSharedLinkCacheRow.inspection_version
                        == inspection_version,
                    )
                )
            ).scalar_one_or_none()
            if row is None or (row.expires_at is not None and row.expires_at <= now):
                return None  # miss or expired — refresh on next write
            return NewsletterSharedLinkRecord(
                url_fingerprint=row.url_fingerprint,
                inspection_version=row.inspection_version,
                success=row.success,
                content_kind=row.content_kind,
                destination_domain=row.destination_domain,
                resolved_url=row.resolved_url,
                extracted=_json_to_extracted(row.extracted),
                media_evidence=tuple(
                    _json_to_media(m) for m in row.media_evidence or []
                ),
                error_code=row.error_code,
                fetched_at=row.fetched_at,
                expires_at=row.expires_at,
            )

    async def put(self, record: NewsletterSharedLinkRecord) -> None:
        fetched_at = record.fetched_at or datetime.now(timezone.utc)
        expires_at = record.expires_at or (
            fetched_at + (self._success_ttl if record.success else self._failure_ttl)
        )
        values = {
            "url_fingerprint": record.url_fingerprint,
            "inspection_version": record.inspection_version,
            "success": record.success,
            "content_kind": record.content_kind,
            "destination_domain": record.destination_domain,
            "resolved_url": record.resolved_url,
            "extracted": _extracted_to_json(record.extracted),
            "media_evidence": [_media_to_media_json(m) for m in record.media_evidence],
            "error_code": record.error_code,
            "fetched_at": fetched_at,
            "expires_at": expires_at,
            "updated_at": datetime.now(timezone.utc),
        }
        async with self._sessions() as session:
            await session.execute(
                pg_insert(NewsletterSharedLinkCacheRow)
                .values(**values)
                .on_conflict_do_update(
                    constraint="uq_newsletter_link_cache_fingerprint_version",
                    set_={
                        column: values[column]
                        for column in values
                        if column
                        not in ("url_fingerprint", "inspection_version", "created_at")
                    },
                )
            )
            await session.commit()

    async def purge_expired(self, *, now: datetime | None = None) -> int:
        """Delete expired records (operational housekeeping)."""
        from typing import cast

        from sqlalchemy import CursorResult

        async with self._sessions() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(
                    delete(NewsletterSharedLinkCacheRow).where(
                        NewsletterSharedLinkCacheRow.expires_at
                        <= (now or datetime.now(timezone.utc))
                    )
                ),
            )
            await session.commit()
            return int(result.rowcount or 0)


def _media_to_media_json(media: NewsletterMediaEvidence) -> dict[str, Any]:
    return _media_to_json(media)
