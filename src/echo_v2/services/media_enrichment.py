"""Shared lazy enrichment of persisted media and link messages."""

from __future__ import annotations

import dataclasses
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from echo_v2.domain.chat import Message
from echo_v2.domain.media_enrichment import (
    EnrichmentKind,
    EnrichmentStatus,
    MessageEnrichment,
)
from echo_v2.domain.pipeline_event import PipelineEvent
from echo_v2.persistence.chat_repositories import MessageRepository
from echo_v2.persistence.media_enrichment import MessageEnrichmentRepository
from echo_v2.persistence.pipeline_events import PipelineEventRepository
from echo_v2.services.gemini_video_summarizer import VideoTooLargeError
from echo_v2.services.media_summarizer import (
    MediaSummarizer,
    classify_video_url,
    extract_urls,
    is_link_message,
    is_video_link_message,
)
from echo_v2.services.transcription import (
    MediaUnavailableError,
    Transcriber,
    handle_direct_audio_download_url,
)
from echo_v2.services.waha_media import (
    WahaMediaDecryptError,
    WahaMediaUnavailableError,
)
from echo_v2.services.waha_stable_policy import (
    WAHA_STABLE_FALLBACK_ELIGIBLE_CODES,
    GuardDerivedTextPseudonymizationError,
)

_logger = logging.getLogger("echo_v2.services.media_enrichment")

MEDIA_TYPES = frozenset({"image", "video", "document"})
DEFAULT_ENRICHMENT_VERSION = "2026-10-17.1"


class DerivedTextTransform(Protocol):
    """The stable-mode privacy boundary for media-derived text.

    Pseudonymizes one derived text (transcript/summary) before it is
    durably persisted; raises with a sanitized failure code on any
    non-ready outcome — the enrichment pipeline's retry/terminal
    machinery drives bounded retries. After those retries exhaust with
    a model-unusable code, the pipeline persists the derived text
    through ``fallback_text`` (the deterministic-identifier-only value
    — Phase 2E policy point 5; never a raw-text fallback for any other
    failure class). Implemented by
    :class:`echo_v2.services.waha_stable_ingestion.DerivedTextPseudonymizer`
    (structural typing avoids a services→services import cycle).
    """

    async def __call__(self, message: Message, text: str) -> str: ...

    def fallback_text(self, text: str) -> str: ...


@dataclass(frozen=True)
class EnrichedMessage:
    message: Message
    enrichment: MessageEnrichment | None = None
    effective_text: str = ""
    #: The LINK_EVIDENCE row for the same message (multi-target
    #: enrichment): structured per-link evidence under its own
    #: enrichment version, produced by the LinkEvidenceProducer when
    #: configured. ``None`` keeps the historical single-target shape.
    link_evidence: MessageEnrichment | None = None

    @property
    def usable_evidence(self) -> bool:
        return bool(self.effective_text.strip())

    @property
    def incomplete(self) -> bool:
        return self.enrichment is not None and self.enrichment.is_incomplete


def _revision_matches(current: MessageEnrichment, message: Message) -> bool:
    """A completed enrichment is only usable when it was produced from
    the message's CURRENT revision (``edited_at``): a caption edit or a
    URL replacement never serves its stale enrichment — a mismatched row
    falls through to the claim path, which re-produces it fresh (and an
    in-flight producer that read pre-edit content completes with the
    pre-edit revision, never satisfying the post-edit comparison)."""
    return current.source_edited_at == message.edited_at


class _LinkBudget:
    """Per-batch (analysis window) link-evidence production budget."""

    def __init__(self, limit: int | None) -> None:
        self._limit = limit
        self._remaining: int = limit if limit is not None else 10**9

    def take(self) -> bool:
        if self._remaining <= 0:
            return False
        self._remaining -= 1
        return True


class _OptionalImageBudget:
    """Per-batch image-inspection budget (unlimited when None)."""

    def __init__(self, limit: int | None) -> None:
        from echo_v2.services.link_evidence import ImageBudget

        self._budget = ImageBudget(limit) if limit is not None else None

    @property
    def remaining(self) -> int:
        if self._budget is None:
            return 10**9
        return self._budget.remaining

    @property
    def exhausted(self) -> bool:
        return self._budget is not None and self._budget.exhausted

    def take(self, count: int = 1) -> bool:
        if self._budget is None:
            return True
        return self._budget.take(count)


class MediaEnrichmentService:
    def __init__(
        self,
        *,
        message_repo: MessageRepository,
        enrichment_repo: MessageEnrichmentRepository,
        transcriber: Transcriber | None = None,
        media_summarizer: MediaSummarizer | None = None,
        media_url_resolver: object | None = None,
        enrichment_version: str = DEFAULT_ENRICHMENT_VERSION,
        lease_seconds: int = 300,
        max_attempts: int = 3,
        retry_base_seconds: int = 60,
        pipeline_events: PipelineEventRepository | None = None,
        video_enrichment_version: str | None = None,
        video_link_enabled: bool = False,
        video_link_enrichment_version: str | None = None,
        derived_text_transform: DerivedTextTransform | None = None,
        link_evidence_producer: Any | None = None,
        link_evidence_version: str | None = None,
        link_budget_per_batch: int | None = None,
        image_budget_per_batch: int | None = None,
    ) -> None:
        self._messages = message_repo
        self._enrichments = enrichment_repo
        self._transcriber = transcriber
        self._summarizer = media_summarizer
        self._resolver = media_url_resolver
        self._version = enrichment_version
        self._video_version = video_enrichment_version
        self._video_link_version = video_link_enrichment_version
        self._video_link_enabled = video_link_enabled
        self._lease_seconds = lease_seconds
        self._max_attempts = max_attempts
        self._retry_base = retry_base_seconds
        self._pipeline_events = pipeline_events
        # Stable-pseudonymized mode only (None in legacy — zero change):
        # the privacy boundary for media-DERIVED text (transcripts,
        # image/video/link/document summaries) — applied before the text
        # is durably persisted, raising on failure so this pipeline's
        # own retry/backoff machinery drives bounded retries (the raw
        # derived text is never persisted).
        self._derived_text_transform = derived_text_transform
        # Newsletter V2 (None keeps the historical behavior
        # byte-identical): the multi-link evidence producer. When set,
        # text messages with URLs target LINK_EVIDENCE (structured,
        # every link) instead of the first-URL LINK_SUMMARY, and media
        # messages with caption URLs gain a LINK_EVIDENCE row alongside
        # their media-summary row (own enrichment version = own row).
        # Claiming, retries, backoff and terminal classification for
        # both targets run through THIS service's machinery — one
        # enrichment mechanism, multiple consumers.
        self._link_producer = link_evidence_producer
        self._link_version = link_evidence_version
        # Per-batch (analysis window) budgets for the LINK_EVIDENCE
        # target: None = unlimited (the historical behavior for every
        # service without the producer). Checked BEFORE claiming, so a
        # budget-deferred message consumes no attempt and stays
        # eligible automatically at the next batch (across days).
        self._link_budget_per_batch = link_budget_per_batch
        self._image_budget_per_batch = image_budget_per_batch

    async def _record_event(self, event: PipelineEvent) -> None:
        if self._pipeline_events is None:
            return
        try:
            await self._pipeline_events.record(event)
        except Exception:
            _logger.exception(
                "pipeline event persistence failed event_name=%s", event.event_name
            )

    def _version_for(
        self, message: Message, target: EnrichmentKind | None = None
    ) -> str:
        """Return the enrichment version for this message.

        Video messages use a separate ``video_enrichment_version`` (when
        configured) so only videos are re-analyzed on a version bump,
        leaving existing image/document/audio/link enrichments untouched.

        Video-link messages (text messages with a video URL) use a
        separate ``video_link_enrichment_version`` so previously
        ``LINK_SUMMARY`` enrichments are not consulted when the feature
        is enabled — the URL is reanalyzed as ``VIDEO_LINK_SUMMARY``.
        """
        if (
            target is EnrichmentKind.VIDEO_LINK_SUMMARY
            and self._video_link_version is not None
        ):
            return self._video_link_version
        if message.message_type == "video" and self._video_version is not None:
            return self._video_version
        return self._version

    async def enrich(self, messages: list[Message]) -> list[EnrichedMessage]:
        _logger.info(
            "media enrichment batch start count=%d version=%s message_ids=%s",
            len(messages),
            self._version,
            [message.id for message in messages],
        )
        link_budget = _LinkBudget(self._link_budget_per_batch)
        image_budget = _OptionalImageBudget(self._image_budget_per_batch)
        results = [
            await self._enrich_message(message, link_budget, image_budget)
            for message in messages
        ]
        _logger.info(
            "media enrichment batch complete count=%d statuses=%s",
            len(results),
            [
                result.enrichment.status.value
                if result.enrichment is not None
                else "not_required"
                for result in results
            ],
        )
        return results

    async def _enrich_message(
        self,
        message: Message,
        link_budget: _LinkBudget,
        image_budget: _OptionalImageBudget,
    ) -> EnrichedMessage:
        """Enrich one message: the primary media target, then the
        multi-link evidence target (when the producer is configured).

        Document-content URLs: the primary target (document summary)
        runs first in the multi-target order, so its completed text is
        available for URL extraction by the link producer. Documents
        whose extraction completes AFTER their initial link inspection
        trigger a re-enrichment on the next batch (the link row stays
        retryable; the producer sees the newly available document text).
        """
        enriched = await self._enrich_primary_target(message)
        document_text = None
        if (
            message.message_type == "document"
            and enriched.enrichment is not None
            and enriched.enrichment.status is EnrichmentStatus.COMPLETED
            and enriched.enrichment.text
        ):
            document_text = enriched.enrichment.text
        link_row = await self._enrich_link_evidence(
            message, link_budget, image_budget, document_text=document_text
        )
        if link_row is not None:
            return dataclasses.replace(enriched, link_evidence=link_row)
        return enriched

    async def _enrich_primary_target(self, message: Message) -> EnrichedMessage:
        started = time.monotonic()
        target = self._target(message)
        version = self._version_for(message, target)
        # Classify the URL upfront so url_kind is available on both
        # success and failure pipeline events (the failure path raises
        # before _produce returns, so it cannot obtain metadata from
        # the return value).
        link_meta: dict[str, Any] = {}
        if target is EnrichmentKind.VIDEO_LINK_SUMMARY:
            urls = extract_urls(message.text or "")
            if urls:
                url_kind = classify_video_url(urls[0])
                if url_kind is not None:
                    link_meta = {"url_kind": url_kind}
        _logger.info(
            "media enrichment start message_id=%s type=%s target=%s has_text=%s has_url=%s has_reference=%s",
            message.id,
            message.message_type,
            target.value if target else "none",
            bool(message.text),
            bool(message.media_download_url),
            bool(message.media_reference),
        )
        if target is None:
            _logger.info(
                "media enrichment skip message_id=%s reason=not_required", message.id
            )
            return EnrichedMessage(message=message, effective_text=message.text or "")

        # Media-kind targets (transcription, media_summary) require a
        # download URL. If neither media_reference (for lazy resolution) nor
        # media_download_url (already resolved) is present, the media is
        # fundamentally unavailable — the connector did not provide a
        # mediaKey or download URL. Mark terminal immediately instead of
        # burning 3 retry attempts in ~75ms.
        media_unavailable = (
            target
            not in (EnrichmentKind.LINK_SUMMARY, EnrichmentKind.VIDEO_LINK_SUMMARY)
            and not message.media_reference
            and not message.media_download_url
        )
        if media_unavailable:
            _logger.warning(
                "media enrichment terminal message_id=%s reason=no_media_reference_or_url type=%s target=%s",
                message.id,
                message.message_type,
                target.value,
            )

        current = await self._enrichments.get(
            message_id=message.id, enrichment_version=version
        )
        if current is not None:
            _logger.info(
                "media enrichment existing message_id=%s status=%s attempts=%d next_retry_at=%s",
                message.id,
                current.status.value,
                current.attempts,
                current.next_retry_at,
            )
        # Revision FIRST — the fence governs the whole lifecycle, not
        # only the completed cache hit: a row (any status) that belongs
        # to an older message revision is not state at all, so a stale
        # TERMINAL row or a stale retry backoff can never block the
        # edited content's enrichment (e.g. an unreachable URL replaced
        # by a working one).
        stale = current is not None and not _revision_matches(current, message)
        if stale:
            _logger.info(
                "media enrichment stale revision message_id=%s"
                " row_source_edited_at=%s message_edited_at=%s — re-producing",
                message.id,
                current.source_edited_at if current else None,
                message.edited_at,
            )
        if (
            current is not None
            and current.status is EnrichmentStatus.COMPLETED
            and not stale
        ):
            _logger.info("media enrichment cache hit message_id=%s", message.id)
            return EnrichedMessage(message, current, current.text or message.text or "")
        if (
            current is not None
            and current.status is EnrichmentStatus.TERMINAL
            and not stale
        ):
            _logger.warning(
                "media enrichment terminal message_id=%s error=%s",
                message.id,
                current.error,
            )
            return EnrichedMessage(message, current, message.text or "")
        now = datetime.now(timezone.utc)
        if (
            current is not None
            and not stale
            and current.next_retry_at is not None
            and current.next_retry_at > now
        ):
            _logger.info(
                "media enrichment defer message_id=%s until=%s",
                message.id,
                current.next_retry_at,
            )
            return EnrichedMessage(message, current, message.text or "")

        owner = str(uuid.uuid4())
        _logger.info(
            "media enrichment claiming message_id=%s owner=%s", message.id, owner
        )
        claimed = await self._enrichments.claim(
            message_id=message.id,
            enrichment_version=version,
            owner=owner,
            lease_seconds=self._lease_seconds,
            now=now,
            current_edited_at=message.edited_at,
        )
        if claimed is None or claimed.lease_owner != owner:
            _logger.info(
                "media enrichment claim lost message_id=%s owner=%s claimed_owner=%s",
                message.id,
                owner,
                claimed.lease_owner if claimed else None,
            )
            current = await self._enrichments.get(
                message_id=message.id, enrichment_version=version
            )
            return EnrichedMessage(message, current, message.text or "")

        try:
            _logger.info(
                "media enrichment claimed message_id=%s attempt=%d lease_expires_at=%s",
                message.id,
                claimed.attempts,
                claimed.lease_expires_at,
            )
            working = message
            if working.media_reference and target not in (
                EnrichmentKind.LINK_SUMMARY,
                EnrichmentKind.VIDEO_LINK_SUMMARY,
            ):
                _logger.info("media enrichment resolving url message_id=%s", message.id)
                if self._resolver is None:
                    raise RuntimeError("media URL resolver is not configured")
                url = await self._resolver.resolve(working)  # type: ignore[attr-defined]
                if url:
                    working = dataclasses.replace(working, media_download_url=url)
                    _logger.info(
                        "media enrichment url resolved message_id=%s", message.id
                    )
            if (
                target
                not in (EnrichmentKind.LINK_SUMMARY, EnrichmentKind.VIDEO_LINK_SUMMARY)
                and not working.media_download_url
            ):
                raise RuntimeError("media download URL is unavailable")
            _logger.info(
                "media enrichment provider start message_id=%s kind=%s",
                message.id,
                target.value,
            )
            kind, text, model = await self._produce(working, target)
            derived_text_fallback = False
            _logger.info(
                "media enrichment provider complete message_id=%s kind=%s model=%s output_chars=%d",
                message.id,
                kind.value,
                model,
                len(text),
            )
            if not text.strip():
                raise RuntimeError("enrichment provider returned empty text")
            if self._derived_text_transform is not None:
                # Stable-mode privacy boundary: the derived text passes
                # through the pseudonymization service before it is
                # durably stored. A refusal raises (sanitized code only)
                # and takes this pipeline's retry path. Phase 2E partial
                # policy point 5: when the bounded attempts exhaust with
                # a MODEL-UNUSABLE code, the derived text persists
                # through the deterministic-identifier-only fallback
                # (the same contract as ingestion — mandatory technical
                # redaction, names verbatim) instead of being dropped;
                # every other code (technical privacy, registry
                # integrity, environment) stays fail-closed.
                try:
                    text = await self._derived_text_transform(message, text)
                except GuardDerivedTextPseudonymizationError as exc:
                    if (
                        claimed.attempts < self._max_attempts
                        or str(exc) not in WAHA_STABLE_FALLBACK_ELIGIBLE_CODES
                    ):
                        raise
                    text = self._derived_text_transform.fallback_text(text)
                    derived_text_fallback = True
                    _logger.warning(
                        "media enrichment derived-text fallback"
                        " message_id=%s kind=%s code=%s",
                        message.id,
                        kind.value,
                        str(exc),
                    )
                else:
                    _logger.info(
                        "media enrichment derived text pseudonymized"
                        " message_id=%s kind=%s",
                        message.id,
                        kind.value,
                    )
            completed = await self._enrichments.complete(
                message_id=message.id,
                enrichment_version=version,
                owner=owner,
                kind=kind,
                text=text,
                model=model,
                now=datetime.now(timezone.utc),
                source_edited_at=message.edited_at,
            )
            _logger.info(
                "media enrichment persisted message_id=%s kind=%s",
                message.id,
                kind.value,
            )
            if not completed:
                _logger.warning(
                    "media enrichment completion lost message_id=%s", message.id
                )
                current = await self._enrichments.get(
                    message_id=message.id, enrichment_version=version
                )
                return EnrichedMessage(message, current, message.text or "")
            result = await self._enrichments.get(
                message_id=message.id, enrichment_version=version
            )
            duration_ms = (time.monotonic() - started) * 1000
            _logger.info(
                "media enrichment success message_id=%s status=%s duration_ms=%.1f",
                message.id,
                result.status.value if result else None,
                duration_ms,
            )
            await self._record_event(
                PipelineEvent(
                    event_name="media.enrichment.completed",
                    pipeline="media_enrichment",
                    status="completed",
                    message_id=message.id,
                    attempt=claimed.attempts,
                    duration_ms=duration_ms,
                    metadata={
                        "kind": kind.value,
                        "model": model,
                        "derived_text_fallback": derived_text_fallback,
                        **link_meta,
                    },
                )
            )
            return EnrichedMessage(message, result, text)
        except Exception as exc:  # noqa: BLE001 - one bad media item must not abort a window
            attempts = claimed.attempts
            # Deterministic size-limit failures, permanently unavailable
            # media (bad reference, CDN object evicted — 4xx) and
            # hash/decryption mismatches are terminal immediately —
            # retrying won't help and wastes attempts. Transport and 5xx
            # failures stay retryable.
            terminal = (
                isinstance(
                    exc,
                    (
                        VideoTooLargeError,
                        MediaUnavailableError,
                        WahaMediaUnavailableError,
                        WahaMediaDecryptError,
                    ),
                )
                or media_unavailable
                or attempts >= self._max_attempts
            )
            retry_at = (
                None
                if terminal
                else datetime.now(timezone.utc)
                + timedelta(seconds=self._retry_base * (2 ** max(0, attempts - 1)))
            )
            await self._enrichments.fail(
                message_id=message.id,
                enrichment_version=version,
                owner=owner,
                error=str(exc),
                next_retry_at=retry_at,
                terminal=terminal,
                now=datetime.now(timezone.utc),
            )
            _logger.warning(
                "media enrichment %s message_id=%s attempts=%d retry_at=%s duration_ms=%.1f error=%s",
                "terminally_failed" if terminal else "failed",
                message.id,
                attempts,
                retry_at,
                (time.monotonic() - started) * 1000,
                exc,
            )
            result = await self._enrichments.get(
                message_id=message.id, enrichment_version=version
            )
            await self._record_event(
                PipelineEvent(
                    event_name="media.enrichment.failed",
                    pipeline="media_enrichment",
                    status="terminal" if terminal else "retryable",
                    message_id=message.id,
                    attempt=attempts,
                    duration_ms=(time.monotonic() - started) * 1000,
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                    metadata={
                        "retry_at": retry_at.isoformat() if retry_at else None,
                        **link_meta,
                    },
                )
            )
            return EnrichedMessage(message, result, message.text or "")

    async def _enrich_link_evidence(
        self,
        message: Message,
        link_budget: _LinkBudget,
        image_budget: _OptionalImageBudget,
        *,
        document_text: str | None = None,
    ) -> MessageEnrichment | None:
        """Run the LINK_EVIDENCE target for one message.

        The same claim/lease/retry/terminal machinery as the primary
        target, under the link evidence's own enrichment version (a
        separate row — a media message can carry both its media summary
        and its link evidence). Returns ``None`` when the producer is
        not configured or the message text carries no HTTPS URLs.
        """
        from echo_v2.services.link_evidence import message_urls

        if self._link_producer is None or self._link_version is None:
            return None
        # URLs may live in the message text (captions) OR inside the
        # document content (the enrichment text).
        if not message_urls(message.text) and not message_urls(document_text or ""):
            return None
        version = self._link_version
        current = await self._enrichments.get(
            message_id=message.id, enrichment_version=version
        )
        # Completed and terminal rows are returned WITHOUT consuming the
        # window budget: they are already-done work (cached), and
        # consuming budget for them would starve pending records that
        # still need processing.
        # Revision FIRST (the primary target's fence): a stale row of
        # ANY status is not state — a stale TERMINAL or backed-off row
        # never blocks the edited content's link evidence.
        stale = current is not None and not _revision_matches(current, message)
        if (
            current is not None
            and current.status is EnrichmentStatus.COMPLETED
            and not stale
        ):
            return current
        if (
            current is not None
            and current.status is EnrichmentStatus.TERMINAL
            and not stale
        ):
            return current
        # Window budget gate BEFORE claiming: a deferred message
        # consumes no attempt and stays pending (automatically
        # eligible at the next batch, across day boundaries). Only
        # messages that actually NEED processing consume budget.
        if not link_budget.take():
            return None
        now = datetime.now(timezone.utc)
        if (
            current is not None
            and not stale
            and current.next_retry_at is not None
            and current.next_retry_at > now
        ):
            return current
        owner = str(uuid.uuid4())
        claimed = await self._enrichments.claim(
            message_id=message.id,
            enrichment_version=version,
            owner=owner,
            lease_seconds=self._lease_seconds,
            now=now,
            current_edited_at=message.edited_at,
        )
        if claimed is None or claimed.lease_owner != owner:
            current = await self._enrichments.get(
                message_id=message.id, enrichment_version=version
            )
            return current
        started = time.monotonic()
        try:
            # Pass the previously persisted evidence (the message's own
            # row is the source of truth for partial evidence — the
            # producer reuses successful inspections and retries only
            # the missing/failed links).
            previous_evidence = current.text if current is not None else None
            text = await self._link_producer.produce(
                message,
                image_budget=image_budget,
                document_text=document_text,
                previous_evidence=previous_evidence,
            )
            if not text.strip():
                raise RuntimeError("link evidence producer returned empty text")
            if self._derived_text_transform is not None:
                text = await self._derived_text_transform(message, text)
            completed = await self._enrichments.complete(
                message_id=message.id,
                enrichment_version=version,
                owner=owner,
                kind=EnrichmentKind.LINK_EVIDENCE,
                text=text,
                model=None,
                now=datetime.now(timezone.utc),
                source_edited_at=message.edited_at,
            )
            if not completed:
                _logger.warning(
                    "link evidence completion lost message_id=%s", message.id
                )
            result = await self._enrichments.get(
                message_id=message.id, enrichment_version=version
            )
            await self._record_event(
                PipelineEvent(
                    event_name="media.enrichment.completed",
                    pipeline="media_enrichment",
                    status="completed",
                    message_id=message.id,
                    attempt=claimed.attempts,
                    duration_ms=(time.monotonic() - started) * 1000,
                    metadata={"kind": EnrichmentKind.LINK_EVIDENCE.value},
                )
            )
            return result
        except Exception as exc:  # noqa: BLE001 - the retry ladder owns failures
            from echo_v2.services.link_evidence import (
                LinkBudgetDeferred,
                LinkEvidenceIncomplete,
            )

            if isinstance(exc, LinkEvidenceIncomplete) and not isinstance(
                exc, LinkBudgetDeferred
            ):
                # Partial evidence: persist the successful inspections on
                # the message's own row (the source of truth — including
                # links ineligible for cross-child sharing) while the
                # retryable gaps keep the failure ladder running.
                attempts = claimed.attempts
                terminal = attempts >= self._max_attempts
                retry_at = (
                    None
                    if terminal
                    else datetime.now(timezone.utc)
                    + timedelta(seconds=self._retry_base * (2 ** max(0, attempts - 1)))
                )
                await self._enrichments.fail(
                    message_id=message.id,
                    enrichment_version=version,
                    owner=owner,
                    error=str(exc),
                    next_retry_at=retry_at,
                    terminal=terminal,
                    now=datetime.now(timezone.utc),
                    text=exc.payload,
                )
                _logger.warning(
                    "link evidence partial message_id=%s attempts=%d retry_at=%s",
                    message.id,
                    attempts,
                    retry_at,
                )
                result = await self._enrichments.get(
                    message_id=message.id, enrichment_version=version
                )
                await self._record_event(
                    PipelineEvent(
                        event_name="media.enrichment.failed",
                        pipeline="media_enrichment",
                        status="terminal" if terminal else "retryable",
                        message_id=message.id,
                        attempt=attempts,
                        duration_ms=(time.monotonic() - started) * 1000,
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                        metadata={"kind": EnrichmentKind.LINK_EVIDENCE.value},
                    )
                )
                return result
            if isinstance(exc, LinkBudgetDeferred):
                # Budget deferral is NOT a failed attempt: restore the
                # row to pending with the deferral cadence, PRESERVING
                # the partial payload on the message's own row (the
                # source of truth — the shared cache is only an
                # optimization). Only the missing work is retried.
                await self._enrichments.defer(
                    message_id=message.id,
                    enrichment_version=version,
                    owner=owner,
                    next_retry_at=datetime.now(timezone.utc)
                    + timedelta(seconds=self._retry_base),
                    now=datetime.now(timezone.utc),
                    text=getattr(exc, "payload", None),
                )
                _logger.info(
                    "link evidence deferred by budget message_id=%s", message.id
                )
                return await self._enrichments.get(
                    message_id=message.id, enrichment_version=version
                )
            attempts = claimed.attempts
            terminal = attempts >= self._max_attempts
            retry_at = (
                None
                if terminal
                else datetime.now(timezone.utc)
                + timedelta(seconds=self._retry_base * (2 ** max(0, attempts - 1)))
            )
            await self._enrichments.fail(
                message_id=message.id,
                enrichment_version=version,
                owner=owner,
                error=str(exc),
                next_retry_at=retry_at,
                terminal=terminal,
                now=datetime.now(timezone.utc),
            )
            _logger.warning(
                "link evidence %s message_id=%s attempts=%d retry_at=%s error=%s",
                "terminally_failed" if terminal else "failed",
                message.id,
                attempts,
                retry_at,
                exc,
            )
            result = await self._enrichments.get(
                message_id=message.id, enrichment_version=version
            )
            await self._record_event(
                PipelineEvent(
                    event_name="media.enrichment.failed",
                    pipeline="media_enrichment",
                    status="terminal" if terminal else "retryable",
                    message_id=message.id,
                    attempt=attempts,
                    duration_ms=(time.monotonic() - started) * 1000,
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                    metadata={"kind": EnrichmentKind.LINK_EVIDENCE.value},
                )
            )
            return result

    def _target(self, message: Message) -> EnrichmentKind | None:
        if message.message_type == "audio" and not message.text:
            return EnrichmentKind.TRANSCRIPTION
        if message.message_type == "video":
            return EnrichmentKind.MEDIA_SUMMARY
        if message.message_type in MEDIA_TYPES and not message.text:
            return EnrichmentKind.MEDIA_SUMMARY
        if self._link_producer is not None:
            # The multi-link evidence producer owns link inspection for
            # this service: text messages with URLs carry a LINK_EVIDENCE
            # row (see _enrich_link_evidence) instead of the first-URL
            # best-effort summary.
            return None
        if (
            self._video_link_enabled
            and message.message_type == "text"
            and is_video_link_message(message.text)
        ):
            return EnrichmentKind.VIDEO_LINK_SUMMARY
        if message.message_type == "text" and is_link_message(message.text):
            return EnrichmentKind.LINK_SUMMARY
        return None

    async def _produce(
        self, message: Message, kind: EnrichmentKind
    ) -> tuple[EnrichmentKind, str, str | None]:
        if kind is EnrichmentKind.TRANSCRIPTION:
            if self._transcriber is None:
                raise RuntimeError("transcriber is not configured")
            text = await handle_direct_audio_download_url(
                transcriber=self._transcriber,
                download_url=message.media_download_url or "",
                file_name=message.media_file_name or "voice-message",
                mime_type=message.media_mime_type or "",
                child_user_id=message.user_id,
            )
            return kind, text, getattr(self._transcriber, "model", None)
        if self._summarizer is None:
            raise RuntimeError("media summarizer is not configured")
        if kind is EnrichmentKind.VIDEO_LINK_SUMMARY:
            urls = extract_urls(message.text or "")
            if not urls:
                raise RuntimeError("video link message contains no URL")
            url = urls[0]
            url_kind = classify_video_url(url)
            if url_kind == "direct_video":
                # Reuse the existing video download + Gemini path. The
                # SSRF guard inside _download_bounded protects against
                # user-supplied internal URLs.
                summary = await self._summarizer.summarize_media(
                    download_url=url,
                    mime_type=None,
                    file_name=None,
                    message_type="video",
                    caption=None,
                    child_user_id=message.user_id,
                )
            elif url_kind == "youtube":
                summary = await self._summarizer.summarize_youtube(url)
            else:
                raise RuntimeError("not a video link")
            text = f"{url} — {summary.text}" if summary.text else url
            return kind, text, summary.model
        if kind is EnrichmentKind.MEDIA_SUMMARY:
            summary = await self._summarizer.summarize_media(
                download_url=message.media_download_url or "",
                mime_type=message.media_mime_type,
                file_name=message.media_file_name,
                message_type=message.message_type,
                caption=message.text,
                child_user_id=message.user_id,
            )
            # Preserve the original caption alongside the Gemini description
            # for videos — never replace one with the other.
            if message.message_type == "video" and message.text and summary.text:
                return kind, f"{message.text} | {summary.text}", summary.model
            return kind, summary.text, summary.model
        urls = extract_urls(message.text or "")
        if not urls:
            raise RuntimeError("link message contains no URL")
        summary = await self._summarizer.summarize_link(
            urls[0], child_user_id=message.user_id
        )
        text = f"{urls[0]} — {summary.text}" if summary.text else urls[0]
        return kind, text, summary.model


__all__ = [
    "DEFAULT_ENRICHMENT_VERSION",
    "DerivedTextTransform",
    "EnrichedMessage",
    "MediaEnrichmentService",
]
