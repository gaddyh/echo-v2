"""Link evidence producer — the multi-link inspection engine for the Media Enricher.

One enrichment mechanism, one secure fetching mechanism, multiple
consumers: this module is the *producer* for the ``LINK_EVIDENCE``
enrichment kind. It owns no persistence, no retry ladder and no
scheduling — :class:`echo_v2.services.media_enrichment.MediaEnrichmentService`
orchestrates it exactly like the transcriber and media summarizer
(claim/lease, bounded retries with backoff, terminal classification),
storing the structured result as the enrichment row's text.

For one message it extracts every HTTPS URL from the post text (media
captions included; the text IS the caption for media messages),
inspects each destination through the ONE shared SSRF-safe fetcher
(:mod:`echo_v2.services.safe_fetch`) and returns a structured JSON
payload with per-link evidence:

- bounded destination content (title, description, text) for webpages;
- relevant preview images inspected through the existing vision path
  (up to ``images_per_link`` per link and
  ``image_inspections_per_message`` per message — budget exhaustion is
  RETRYABLE work: the producer raises instead of silently discarding
  evidence, and the enricher's retry ladder re-runs the message;
  eligibility-screened public links come back from the shared cache
  nearly free);
- direct images (vision), videos (the existing Gemini video path,
  YouTube included) and documents (the existing document summarizer);
- WhatsApp/Telegram public previews are plain webpages — never joins,
  never authenticates, never executes scripts.

Completion contract: ``produce`` returns the JSON payload only when
every link is fetched or terminally inaccessible and every planned
image is inspected or terminally unavailable; any retryable gap raises
:class:`echo_v2.services.media_summarizer.MediaSummaryError` (the
enricher marks the row retryable). Deterministic per-link failures
(unsafe destination, too many redirects, size overflow) are recorded as
``inaccessible`` links inside the payload — never a negative decision.

Shared caching: eligibility-screened PUBLIC link inspections are shared
across children (7-day success / 24-hour failure TTLs, version-based
invalidation, no child data); ineligible URLs (credential-bearing,
personalized, high-entropy tokens, personal deep links, invite links)
are still inspected per child and never shared.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin, urlparse

from echo_v2.domain.chat import Message
from echo_v2.domain.newsletter_v2 import NewsletterSharedLinkRecord
from echo_v2.domain.pipeline_event import PipelineEvent
from echo_v2.persistence.newsletter_v2 import (
    DEFAULT_SHARED_LINK_FAILURE_TTL,
    DEFAULT_SHARED_LINK_SUCCESS_TTL,
    NewsletterSharedLinkCache,
)
from echo_v2.services.media_summarizer import (
    MediaSummary,
    MediaSummaryError,
    classify_video_url,
    extract_urls,
)
from echo_v2.services.safe_fetch import (
    FetchTooLargeError,
    SafeFetcher,
    SafeFetchError,
    TooManyRedirectsError,
    UnsafeDestinationError,
)

__all__ = [
    "DEFAULT_IMAGES_PER_LINK",
    "DEFAULT_IMAGE_INSPECTIONS_PER_MESSAGE",
    "DEFAULT_LINKS_PER_MESSAGE",
    "DEFAULT_LINK_EVIDENCE_VERSION",
    "DEFAULT_LINK_PAGE_MAX_BYTES",
    "LinkEvidenceProducer",
    "normalize_url_for_fingerprint",
    "shared_cache_eligibility",
    "url_fingerprint",
]

_logger = logging.getLogger("echo_v2.services.link_evidence")

#: Enrichment version namespace for the LINK_EVIDENCE kind (a distinct
#: row per message — the media-summary row uses the media version).
DEFAULT_LINK_EVIDENCE_VERSION = "2026-12-24.link-evidence.1"

# Per-message caps (the GuardMyTeen post contract caps links at 10).
DEFAULT_LINKS_PER_MESSAGE = 10
DEFAULT_IMAGES_PER_LINK = 2
DEFAULT_IMAGE_INSPECTIONS_PER_MESSAGE = 4

DEFAULT_LINK_PAGE_MAX_BYTES = 500_000
DEFAULT_LINK_IMAGE_MAX_BYTES = 20 * 1024 * 1024

# Extracted-content bounds.
_MAX_TITLE_CHARS = 300
_MAX_DESCRIPTION_CHARS = 1_000
_MAX_TEXT_CHARS = 8_000

#: One billable image inspection over already-fetched bytes:
#: ``(image_bytes, mime_type, child_user_id) -> MediaSummary``.
ImageBytesSummarizer = Callable[[bytes, str, str | None], Awaitable[MediaSummary]]

# --- Shared-cache eligibility screen ---------------------------------------

#: Query parameters never shared across children (credentials, sessions,
#: one-time codes, signed requests).
_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "apikey",
        "api_key",
        "key",
        "sig",
        "signature",
        "session",
        "sessionid",
        "sid",
        "auth",
        "password",
        "passwd",
        "pwd",
        "secret",
        "client_secret",
        "code",
        "state",
        "ticket",
        "hash",
        "credential",
        "license",
        "licence",
    }
)

#: Host prefixes that identify personal deep links or invite/access
#: tokens — never eligible for the shared cache.
_PERSONAL_HOST_PREFIXES = (
    "wa.me",
    "api.whatsapp.com",
    "chat.whatsapp.com",
    "invite.whatsapp.com",
)

#: Telegram join-invite path prefixes (public ``t.me/s/`` channel
#: previews remain eligible).
_TELEGRAM_INVITE_PREFIXES = ("/+", "/joinchat")

_B64URL_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_="
)
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _looks_high_entropy(value: str) -> bool:
    """A conservative high-entropy heuristic for access tokens.

    True for values that are long (>= 24 chars), confined to a
    token-friendly alphabet (base64url or hex) and use many distinct
    characters — invite codes, signed request tokens and the like.
    """
    if len(value) < 24:
        return False
    if _B64URL_CHARS.issuperset(value) and len({c for c in value}) >= 12:
        return True
    return bool(_HEX_CHARS.issuperset(value) and len({c.lower() for c in value}) >= 8)


def shared_cache_eligibility(url: str) -> tuple[bool, str | None]:
    """Eligibility screen for cross-child shared-cache reads/writes.

    Returns ``(eligible, reason)``. Ineligible URLs (credential-bearing,
    personalized, high-entropy tokens, personal deep links, invite
    tokens, non-HTTPS) are still inspected per child — they are simply
    never shared.
    """
    try:
        parsed = urlparse(url)
    except (ValueError, TypeError):
        return False, "unparseable"
    if parsed.scheme != "https":
        return False, "non_https"
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return False, "no_host"
    if parsed.username or parsed.password:
        return False, "credentials"
    if any(
        hostname == host or hostname.endswith("." + host)
        for host in _PERSONAL_HOST_PREFIXES
    ):
        return False, "personal_deep_link"
    if (
        hostname in {"t.me", "telegram.me"}
        or hostname.endswith((".t.me", ".telegram.me"))
    ) and parsed.path.startswith(_TELEGRAM_INVITE_PREFIXES):
        return False, "invite_token"
    for key, *values in _parse_query_pairs(parsed.query):
        if key.lower() in _SENSITIVE_QUERY_KEYS:
            return False, "sensitive_query_parameter"
        for value in values:
            if value and _looks_high_entropy(value):
                return False, "high_entropy_parameter"
    for segment in parsed.path.split("/"):
        if segment and _looks_high_entropy(segment):
            return False, "high_entropy_path"
    return True, None


def _parse_query_pairs(query: str) -> list[tuple[str, ...]]:
    """Minimal ``a=1&b`` parsing without urllib's blank-value dropping."""
    if not query:
        return []
    pairs: list[tuple[str, ...]] = []
    for chunk in query.split("&"):
        key, _, value = chunk.partition("=")
        pairs.append((key, value))
    return pairs


def normalize_url_for_fingerprint(url: str) -> str:
    """A stable normalization for URL fingerprinting (never shared raw).

    Lowercases scheme and host, strips the default port and the
    fragment; the path and query stay byte-exact (their order is part
    of the destination's meaning).
    """
    try:
        parsed = urlparse(url)
    except (ValueError, TypeError):
        return url
    hostname = (parsed.hostname or "").lower()
    port = parsed.port
    netloc = hostname
    if port is not None and not (parsed.scheme == "https" and port == 443):
        netloc = f"[{hostname}]:{port}" if ":" in hostname else f"{hostname}:{port}"
    from urllib.parse import urlunparse

    return urlunparse(
        (parsed.scheme.lower(), netloc, parsed.path or "/", "", parsed.query, "")
    )


def url_fingerprint(url: str) -> str:
    import hashlib

    return hashlib.sha256(normalize_url_for_fingerprint(url).encode()).hexdigest()


# --- URL classification ------------------------------------------------------

_IMAGE_FILE_EXTS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".avif",
    ".heic",
}
_DOCUMENT_FILE_EXTS = {
    ".pdf",
    ".txt",
    ".md",
    ".csv",
    ".json",
    ".xml",
    ".yaml",
    ".yml",
    ".tsv",
    ".rtf",
    ".html",
    ".htm",
    ".doc",
    ".docx",
}


def message_urls(text: str | None) -> list[str]:
    """De-duplicated HTTPS URLs from one message's text, in order of
    first appearance, capped at ``links_per_message``."""
    seen: set[str] = set()
    urls: list[str] = []
    for url in extract_urls(text or ""):
        if url.startswith("https://") and url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def preclassify_url(url: str) -> str | None:
    """Classify a URL as direct media by extension/shape, or ``None``
    (fetch and classify by response content type)."""
    if classify_video_url(url) is not None:
        return "video"
    path = urlparse(url).path.lower()
    ext = "." + path.rsplit(".", 1)[-1] if "." in path else ""
    if ext in _IMAGE_FILE_EXTS:
        return "image"
    if ext in _DOCUMENT_FILE_EXTS:
        return "document"
    return None


# --- HTML extraction ---------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_META_DESCRIPTION_RE = re.compile(
    r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']',
    re.IGNORECASE | re.DOTALL,
)
_OG_TITLE_RE = re.compile(
    r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\'](.*?)["\']',
    re.IGNORECASE | re.DOTALL,
)
_OG_DESCRIPTION_RE = re.compile(
    r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\'](.*?)["\']',
    re.IGNORECASE | re.DOTALL,
)
_OG_IMAGE_RE = re.compile(
    r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\'](.*?)["\']',
    re.IGNORECASE | re.DOTALL,
)
_IMG_SRC_RE = re.compile(r'<img[^>]+src=["\'](.*?)["\']', re.IGNORECASE)


def _decode_html_entities(text: str) -> str:
    import html

    return html.unescape(text)


def extract_html_evidence(html_text: str) -> tuple[str, str, str, list[str]]:
    """Bounded (title, description, text, image_urls) from an HTML page.

    Crude on purpose (no parser dependency): scripts/styles removed,
    tags stripped, whitespace collapsed. Titles and descriptions come
    from ``<title>``/Open Graph/meta description; image URLs from
    ``og:image`` then ``<img src>``. Never executes anything.
    """
    title = ""
    for pattern in (_OG_TITLE_RE, _TITLE_RE):
        match = pattern.search(html_text)
        if match:
            title = _decode_html_entities(match.group(1)).strip()
            break
    description = ""
    for pattern in (_OG_DESCRIPTION_RE, _META_DESCRIPTION_RE):
        match = pattern.search(html_text)
        if match:
            description = _decode_html_entities(match.group(1)).strip()
            break
    body = _SCRIPT_STYLE_RE.sub(" ", html_text)
    body = _TAG_RE.sub(" ", body)
    text = _decode_html_entities(re.sub(r"\s+", " ", body).strip())
    if title and title not in text[: len(title) + 50]:
        text = f"{title}. {text}" if text else title
    image_urls: list[str] = []
    for match in _OG_IMAGE_RE.finditer(html_text):
        image_urls.append(_decode_html_entities(match.group(1)).strip())
    for match in _IMG_SRC_RE.finditer(html_text):
        image_urls.append(_decode_html_entities(match.group(1)).strip())
    return (
        title[:_MAX_TITLE_CHARS],
        description[:_MAX_DESCRIPTION_CHARS],
        text[:_MAX_TEXT_CHARS],
        image_urls,
    )


# --- Terminal vs retryable failure classification --------------------------

#: Deterministic failures — retrying cannot help (recorded as
#: ``inaccessible`` links inside the payload, never raised).
_TERMINAL_ERROR_CODES = frozenset(
    {
        "unsafe_destination",
        "non_https",
        "too_many_redirects",
        "size_overflow",
        "unsupported_scheme",
    }
)


def _error_code(exc: BaseException) -> str:
    if isinstance(exc, UnsafeDestinationError):
        return "unsafe_destination"
    if isinstance(exc, TooManyRedirectsError):
        return "too_many_redirects"
    if isinstance(exc, FetchTooLargeError):
        return "size_overflow"
    if isinstance(exc, MediaSummaryError):
        return "media_summary_error"
    return "fetch_failed"


# --- The producer ------------------------------------------------------------


class LinkEvidenceIncomplete(MediaSummaryError):
    """Retryable link gaps WITH the partial evidence preserved.

    Carries the structured payload (successful inspections included,
    ineligible-for-sharing URLs included) so the enricher can persist it
    on the message's own row — the per-message row is the source of
    truth for partial evidence, never the shared cache.
    """

    def __init__(self, message: str, payload: str) -> None:
        super().__init__(message)
        self.payload = payload


class LinkBudgetDeferred(MediaSummaryError):
    """Budget deferral — NOT a failure.

    The producer raises this when image inspections did not fit the
    window budget. Carries the partial payload (successful inspections
    collected before the budget ran out) so the enricher can preserve
    it on the message's own row — the per-message row is the source of
    truth for partial evidence, never the shared cache alone. The
    Media Enricher reacts by DEFERRING the enrichment row (no failed
    attempt consumed, status back to pending with a retry time, the
    partial payload preserved).
    """

    def __init__(self, message: str, payload: str | None = None) -> None:
        super().__init__(message)
        self.payload = payload


class ImageBudget:
    """The per-window image-inspection budget (shared across the
    messages of one enrich batch)."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.remaining = limit

    @property
    def exhausted(self) -> bool:
        return self.remaining <= 0

    def take(self, count: int = 1) -> bool:
        if self.remaining < count:
            return False
        self.remaining -= count
        return True


class LinkEvidenceProducer:
    """Produce the structured LINK_EVIDENCE payload for one message.

    The Media Enricher owns claiming, retries and persistence; this
    producer only inspects. Retryable gaps (fetch failures) raise
    :class:`MediaSummaryError` so the enricher marks the row retryable
    — eligibility-screened public links return from the shared cache
    on the next attempt, so retries are cheap. Budget gaps raise
    :class:`LinkBudgetDeferred` (a deferral, not a failure: no attempt
    is consumed and the collected evidence is preserved).
    """

    def __init__(
        self,
        *,
        shared_cache: NewsletterSharedLinkCache,
        image_bytes_summarizer: ImageBytesSummarizer,
        media_summarizer: Any | None = None,
        fetcher: SafeFetcher | None = None,
        inspection_version: str = DEFAULT_LINK_EVIDENCE_VERSION,
        links_per_message: int = DEFAULT_LINKS_PER_MESSAGE,
        images_per_link: int = DEFAULT_IMAGES_PER_LINK,
        concurrency: int = DEFAULT_LINKS_PER_MESSAGE,
        page_max_bytes: int = DEFAULT_LINK_PAGE_MAX_BYTES,
        image_max_bytes: int = DEFAULT_LINK_IMAGE_MAX_BYTES,
        success_ttl: timedelta = DEFAULT_SHARED_LINK_SUCCESS_TTL,
        failure_ttl: timedelta = DEFAULT_SHARED_LINK_FAILURE_TTL,
        pipeline_events: Any | None = None,
    ) -> None:
        if links_per_message < 1:
            raise ValueError("links_per_message must be positive")
        if images_per_link < 0:
            raise ValueError("images_per_link must be non-negative")
        if concurrency < 1:
            raise ValueError("concurrency must be positive")
        self._cache = shared_cache
        self._image_bytes_summarizer = image_bytes_summarizer
        self._media_summarizer = media_summarizer
        self._fetcher = fetcher or SafeFetcher()
        self._version = inspection_version
        self._links_per_message = links_per_message
        self._images_per_link = images_per_link
        self._concurrency = concurrency
        self._page_max_bytes = page_max_bytes
        self._image_max_bytes = image_max_bytes
        self._success_ttl = success_ttl
        self._failure_ttl = failure_ttl
        self._pipeline_events = pipeline_events

    async def produce(
        self,
        message: Message,
        *,
        image_budget: ImageBudget,
        document_text: str | None = None,
        previous_evidence: str | None = None,
        now: datetime | None = None,
    ) -> str:
        """Inspect every link in ``message``; return the JSON payload.

        ``document_text``: the completed document-summary enrichment
        text (the primary target runs first in the multi-target order),
        so URLs inside document content are also inspected.

        Raises :class:`MediaSummaryError` for retryable failures and
        :class:`LinkBudgetDeferred` when image inspections did not fit
        the window budget (the enricher defers instead of failing).
        Deterministic per-link failures are recorded inside the payload
        as ``inaccessible`` links.
        """
        observed_at = now or datetime.now(timezone.utc)
        urls = message_urls(message.text)[: self._links_per_message]
        if document_text:
            # Add document-content URLs not already in the text set.
            for url in message_urls(document_text):
                if url not in urls and len(urls) < self._links_per_message:
                    urls.append(url)
        if not urls:
            return json.dumps({"version": self._version, "links": []})
        # Parse the previously persisted evidence: successful inspections
        # are reused (the message's own row is the source of truth —
        # including non-cacheable links; the shared cache is only an
        # optimization). Only missing or failed evidence is retried.
        prior_by_url: dict[str, dict[str, Any]] = {}
        if previous_evidence:
            try:
                prior_payload = json.loads(previous_evidence)
                prior_by_url = {
                    str(link.get("url")): link
                    for link in prior_payload.get("links", [])
                    if isinstance(link, dict) and link.get("url")
                }
            except (ValueError, TypeError):
                prior_by_url = {}
        semaphore = asyncio.Semaphore(self._concurrency)
        results = await asyncio.gather(
            *(
                self._inspect_link(
                    url,
                    index,
                    image_budget,
                    message,
                    semaphore,
                    observed_at,
                    prior=prior_by_url.get(url),
                )
                for index, url in enumerate(urls, start=1)
            )
        )
        deferred = [record for record in results if record.get("deferred")]
        if deferred:
            # Preserve all collected evidence in the deferred payload —
            # budget deferral never discards partial evidence.
            raise LinkBudgetDeferred(
                f"link evidence deferred by budget: {len(deferred)} of "
                f"{len(results)} links awaiting image inspections",
                payload=json.dumps(
                    {"version": self._version, "links": results},
                    ensure_ascii=False,
                ),
            )
        retryable = [record for record in results if record.get("retryable")]
        payload = json.dumps(
            {"version": self._version, "links": results},
            ensure_ascii=False,
        )
        if retryable:
            raise LinkEvidenceIncomplete(
                f"link evidence incomplete: {len(retryable)} of "
                f"{len(results)} links awaiting retry",
                payload=payload,
            )
        return payload

    # --- per-link inspection -------------------------------------------------

    async def _inspect_link(
        self,
        url: str,
        index: int,
        image_budget: ImageBudget,
        message: Message,
        semaphore: asyncio.Semaphore,
        now: datetime,
        *,
        prior: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        started = time.monotonic()
        record: dict[str, Any] = {
            "index": index,
            "url": url,
            "status": "inaccessible",
            "content_kind": "unknown",
        }
        if prior is not None and prior.get("status") == "fetched":
            # Reuse the previously persisted successful inspection —
            # the message's own row is the source of truth (never
            # re-fetch, never consume the budget for already-collected
            # evidence, including non-cacheable links).
            record.update(prior)
            record["index"] = index  # ensure the current position
            return record
        record = {
            "index": index,
            "url": url,
            "status": "inaccessible",
            "content_kind": "unknown",
        }
        eligible = self._cache_eligible(url)
        fingerprint = url_fingerprint(url)
        if eligible:
            cached = await self._cache.get(
                url_fingerprint=fingerprint,
                inspection_version=self._version,
                now=now,
            )
            if cached is not None and self._cache_eligible(cached.resolved_url or url):
                completed = await self._use_cached(
                    record, cached, image_budget, message, now
                )
                if completed is not None:
                    await self._record_event(message, record, started)
                    return completed
                # An incomplete record with an exhausted image budget
                # falls through to a budget deferral below.
                if cached.success and not cached.complete:
                    record.update({"status": "deferred_budget", "deferred": True})
                    await self._record_event(message, record, started)
                    return record
        async with semaphore:
            try:
                outcome = await self._inspect_url(url, image_budget, message, now)
            except LinkBudgetDeferred:
                record.update({"status": "deferred_budget", "deferred": True})
                await self._record_event(message, record, started)
                return record
            except (SafeFetchError, MediaSummaryError, ValueError) as exc:
                code = _error_code(exc)
                if code in _TERMINAL_ERROR_CODES:
                    record.update({"status": "inaccessible", "error_code": code})
                    await self._safe_cache_put(
                        original_url=url,
                        record=NewsletterSharedLinkRecord(
                            url_fingerprint=fingerprint,
                            inspection_version=self._version,
                            success=False,
                            error_code=code,
                            fetched_at=now,
                        ),
                    )
                    _logger.warning(
                        "link evidence terminal host=%s code=%s",
                        urlparse(url).hostname,
                        code,
                    )
                    await self._record_event(message, record, started)
                    return record
                # Retryable: surfaced by produce() as an incomplete pass.
                record.update(
                    {"status": "awaiting_retry", "error_code": code, "retryable": True}
                )
                await self._record_event(message, record, started)
                return record
        record.update(
            {
                "status": "fetched",
                "content_kind": outcome["content_kind"],
                "destination_domain": outcome["destination_domain"],
                "resolved_url": outcome["resolved_url"],
                "title": outcome["title"],
                "description": outcome["description"],
                "text": outcome["text"],
                "images": outcome["images"],
                "planned_images": outcome["planned_images"],
                "redirect_destinations": outcome.get("redirect_destinations", []),
                "error_code": None,
            }
        )
        if outcome.get("deferred") or outcome.get("retryable"):
            # Preserve the collected evidence as an INCOMPLETE shared
            # record — never a completed inspection — and surface the
            # gap (budget deferral or retryable failure) so only the
            # missing work is retried later.
            await self._safe_cache_put(
                original_url=url,
                record=self._shared_record(
                    fingerprint, record, complete=False, now=now
                ),
            )
            if outcome.get("deferred"):
                record.update({"status": "deferred_budget", "deferred": True})
            else:
                record.update({"status": "awaiting_retry", "retryable": True})
            await self._record_event(message, record, started)
            return record
        # ONE common eligibility check before every shared-cache write
        # (see _safe_cache_put): if ANY destination is ineligible or
        # uncertain, the result stays child-scoped.
        await self._safe_cache_put(
            original_url=url,
            record=self._shared_record(fingerprint, record, complete=True, now=now),
        )
        await self._record_event(message, record, started)
        return record

    async def _safe_cache_put(
        self,
        *,
        original_url: str,
        record: NewsletterSharedLinkRecord,
    ) -> None:
        """ONE common eligibility check before EVERY shared-cache write.

        Simplified policy: share ONLY completed inspections whose
        destinations are verified. If eligibility is uncertain for ANY
        destination — the original URL, the link's resolved destination,
        any image's resolved destination, or any intermediate redirect —
        the result stays child-scoped (never written to the shared
        cache). Incomplete records (budget-deferred, retryable) are
        NEVER shared: the per-message enrichment row preserves partial
        evidence; the shared cache contains only verified complete
        inspections. Terminal failure records carry no content and
        only need the original URL check.
        """
        # 1. The original URL must pass the screen.
        if not self._cache_eligible(original_url):
            return
        # 2. Terminal failure records carry no content destinations.
        if not record.success:
            await self._cache.put(record)
            return
        # 3. ONLY completed inspections are shared: incomplete records
        #    (awaiting image inspections, retryable failures) stay
        #    child-scoped — the per-message row is the source of truth.
        if not record.complete:
            return
        # 4. The link's resolved destination must pass.
        if not self._cache_eligible(record.resolved_url):
            return
        # 5. Redirected content is EXCLUDED from cross-child caching
        #    entirely: if the inspection (page OR any image) passed
        #    through ANY redirect, it stays child-scoped (simpler and
        #    safer than screening every intermediate destination).
        if record.redirect_destinations:
            return
        for media in record.media_evidence:
            if isinstance(media, dict) and media.get("redirect_destinations"):
                return  # an image redirect blocks sharing
        # 5. Every image's resolved destination must pass: an image
        #    screened as ineligible (resolved_url=None in its
        #    media_evidence entry) blocks the entire record.
        for media in record.media_evidence:
            if isinstance(media, dict) and media.get("resolved_url") is None:
                return
        # All destinations verified: write to the shared cache.
        await self._cache.put(record)

    def _cache_eligible(self, url: str | None) -> bool:
        """Privacy screen: BOTH the original URL and (later) the
        resolved destination must pass before any cross-child sharing;
        an unsafe screen never blocks the per-child inspection itself."""
        if not url:
            return False
        return shared_cache_eligibility(url)[0]

    async def _use_cached(
        self,
        record: dict[str, Any],
        cached: NewsletterSharedLinkRecord,
        image_budget: ImageBudget,
        message: Message,
        now: datetime,
    ) -> dict[str, Any] | None:
        """Reuse a shared record. Returns the completed record dict, or
        ``None`` when the record is incomplete and its missing image
        inspections do not fit the remaining budget (deferral)."""
        if not cached.success:
            code = cached.error_code or ""
            if code in _TERMINAL_ERROR_CODES:
                record.update(
                    {"status": "inaccessible", "error_code": code, "cache_hit": True}
                )
            else:
                record.update(
                    {
                        "status": "awaiting_retry",
                        "error_code": code,
                        "cache_hit": True,
                        "retryable": True,
                    }
                )
            return record
        payload = cached.extracted if isinstance(cached.extracted, dict) else {}
        collected: list[dict[str, Any]] = [
            {
                "kind": str(item.get("kind") or "image_description"),
                "status": str(item.get("status") or "unavailable"),
                "text": str(item.get("text") or ""),
                "resolved_url": item.get("resolved_url"),
                "redirect_destinations": item.get("redirect_destinations", []),
            }
            for item in (
                cached.media_evidence if isinstance(cached.media_evidence, list) else []
            )
            if isinstance(item, dict)
        ]
        record.update(
            {
                "status": "fetched",
                "cache_hit": True,
                "content_kind": cached.content_kind,
                "destination_domain": cached.destination_domain,
                "resolved_url": cached.resolved_url,
                "title": str(payload.get("title") or ""),
                "description": str(payload.get("description") or ""),
                "text": str(payload.get("text") or ""),
                "images": collected,
                "error_code": None,
            }
        )
        if cached.complete:
            return record
        # Incomplete record: the webpage content is preserved, the
        # missing image inspections are the only remaining work. Never
        # treat an incomplete record as a completed inspection.
        planned = [url for url in (cached.planned_images or ()) if isinstance(url, str)]
        missing = planned[len(collected) :]
        if not missing:
            # Nothing planned or already complete: finalize.
            await self._safe_cache_put(
                original_url=record["url"],
                record=self._shared_record_for_cache(cached, complete=True),
            )
            return record
        if len(missing) > image_budget.remaining:
            return None  # deferral: only the missing work is retried later
        images: list[dict[str, Any]] = []
        for image_url in missing:
            image = await self._inspect_image_bytes(
                None, "", image_budget, message, image_url, None
            )
            images.extend(image["images"])
        record["images"] = collected + images
        await self._safe_cache_put(
            original_url=record["url"],
            record=self._shared_record_for_cache(cached, complete=True)
            if not record["images"]
            else self._merged_shared_record(cached, record, now),
        )
        return record

    def _shared_record(
        self, fingerprint: str, record: dict[str, Any], *, complete: bool, now: datetime
    ) -> NewsletterSharedLinkRecord:
        return NewsletterSharedLinkRecord(
            url_fingerprint=fingerprint,
            inspection_version=self._version,
            success=True,
            content_kind=record.get("content_kind", "unknown"),
            destination_domain=record.get("destination_domain"),
            resolved_url=record.get("resolved_url"),
            extracted={
                "title": record.get("title") or "",
                "description": record.get("description") or "",
                "text": record.get("text") or "",
            },
            media_evidence=[
                {
                    "kind": i["kind"],
                    "status": i["status"],
                    "text": i["text"],
                    "resolved_url": i.get("resolved_url"),
                    "redirect_destinations": i.get("redirect_destinations", []),
                }
                for i in record.get("images", [])
            ],
            planned_images=tuple(record.get("planned_images", ())),
            redirect_destinations=tuple(record.get("redirect_destinations", ())),
            complete=complete,
            fetched_at=now,
        )

    def _shared_record_for_cache(
        self, cached: NewsletterSharedLinkRecord, *, complete: bool
    ) -> NewsletterSharedLinkRecord:
        from dataclasses import replace as _replace

        return _replace(cached, complete=complete)

    def _merged_shared_record(
        self,
        cached: NewsletterSharedLinkRecord,
        record: dict[str, Any],
        now: datetime,
    ) -> NewsletterSharedLinkRecord:
        fingerprint = cached.url_fingerprint
        return self._shared_record(fingerprint, record, complete=True, now=now)

    async def _inspect_url(
        self,
        url: str,
        image_budget: ImageBudget,
        message: Message,
        now: datetime,
    ) -> dict[str, Any]:
        domain = urlparse(url).hostname
        pre = preclassify_url(url)
        if pre == "video":
            return await self._inspect_video_link(url, domain)
        if pre == "image":
            return await self._inspect_image_link(url, domain, image_budget, message)
        if pre == "document":
            return await self._inspect_document_link(url, domain)
        response = await self._fetcher.fetch(url, max_bytes=self._page_max_bytes)
        content_type = response.content_type
        if content_type.startswith("image/"):
            # Pass the RESOLVED destination (after redirects) so the
            # privacy screen can verify it (the original URL may have
            # redirected to an ineligible destination).
            return await self._inspect_image_bytes(
                response.content,
                content_type,
                image_budget,
                message,
                response.final_url,
                domain,
                redirect_destinations=response.redirect_destinations,
            )
        if content_type.startswith("video/"):
            return await self._inspect_video_link(url, domain)
        if content_type.startswith("audio/"):
            return self._outcome(
                "audio",
                domain,
                response.final_url,
                "",
                "",
                "",
                (),
                redirect_destinations=list(response.redirect_destinations),
            )
        if "html" in content_type:
            body = response.content.decode("utf-8", errors="replace")
            title, description, text, image_urls = extract_html_evidence(body)
            planned = [
                urljoin(response.final_url, image_url)
                for image_url in image_urls[: self._images_per_link]
            ]
            planned = [
                absolute for absolute in planned if absolute.startswith("https://")
            ]
            images: list[dict[str, Any]] = []
            for absolute in planned:
                try:
                    image = await self._inspect_image_bytes(
                        None, "", image_budget, message, absolute, domain
                    )
                except LinkBudgetDeferred:
                    # Preserve the collected evidence: the page content
                    # and inspected images are cached as an INCOMPLETE
                    # record; only the missing images are retried later.
                    return self._outcome(
                        "webpage",
                        domain,
                        response.final_url,
                        title,
                        description,
                        text,
                        tuple(images),
                        planned_images=planned,
                        deferred=True,
                    )
                except MediaSummaryError:
                    return self._outcome(
                        "webpage",
                        domain,
                        response.final_url,
                        title,
                        description,
                        text,
                        tuple(images),
                        planned_images=planned,
                        retryable=True,
                    )
                images.extend(image["images"])
            return self._outcome(
                "webpage",
                domain,
                response.final_url,
                title,
                description,
                text,
                tuple(images),
                planned_images=planned,
                redirect_destinations=list(response.redirect_destinations),
            )
        body = response.content.decode("utf-8", errors="replace")
        kind = (
            "document"
            if content_type.startswith("text/")
            or content_type in {"application/json", "application/xml"}
            else "unknown"
        )
        return self._outcome(
            kind,
            domain,
            response.final_url,
            "",
            "",
            body,
            (),
            redirect_destinations=list(response.redirect_destinations),
        )

    async def _inspect_video_link(self, url: str, domain: str | None) -> dict[str, Any]:
        """Video links reuse the existing video enrichment (Gemini):
        YouTube URLs pass the URL directly (no local download); direct
        video files download bounded through the shared safe fetcher."""
        if self._media_summarizer is None:
            return self._outcome("video", domain, url, "", "", "", ())
        if classify_video_url(url) == "youtube":
            # YouTube URLs go directly to Gemini (no local download, no
            # redirects) — the original URL IS the resolved destination
            # and passes the eligibility screen normally.
            summary = await self._media_summarizer.summarize_youtube(url)
            resolved = url
        else:
            summary = await self._media_summarizer.summarize_media(
                download_url=url,
                mime_type=None,
                file_name=None,
                message_type="video",
            )
            # Direct downloads redirect inside the summarizer (through
            # SafeFetcher's SSRF-guarded hops); the resolved destination
            # is not returned to the producer, so the cache eligibility
            # screen cannot verify it — resolved=None means NEVER
            # cached cross-child (conservative; per-child still works).
            resolved = None
        return self._outcome(
            "video",
            domain,
            resolved,
            "",
            "",
            "",
            (
                {
                    "kind": "video_description",
                    "status": "available",
                    "text": summary.text,
                },
            ),
        )

    async def _inspect_image_link(
        self,
        url: str,
        domain: str | None,
        image_budget: ImageBudget,
        message: Message,
    ) -> dict[str, Any]:
        return await self._inspect_image_bytes(
            None, "", image_budget, message, url, domain
        )

    async def _inspect_document_link(
        self, url: str, domain: str | None
    ) -> dict[str, Any]:
        """Supported documents reuse the existing document summarizer."""
        if self._media_summarizer is None:
            return self._outcome("document", domain, url, "", "", "", ())
        summary = await self._media_summarizer.summarize_media(
            download_url=url,
            mime_type=None,
            file_name=None,
            message_type="document",
        )
        # Direct downloads redirect inside the summarizer; the resolved
        # destination is not returned — resolved=None means NEVER
        # cached cross-child (conservative; per-child still works).
        return self._outcome(
            "document", domain, None, "", "", summary.text[:_MAX_TEXT_CHARS], ()
        )

    async def _inspect_image_bytes(
        self,
        image_bytes: bytes | None,
        mime_type: str,
        image_budget: ImageBudget,
        message: Message,
        image_url: str,
        domain: str | None,
        *,
        redirect_destinations: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        if not image_budget.take(1):
            # Budget deferral — not a failure: the surrounding link
            # preserves its collected evidence and only this missing
            # inspection is retried later.
            raise LinkBudgetDeferred("link image inspection budget exhausted")
        resolved_url: str | None = image_url
        image_redirects = list(redirect_destinations)
        try:
            if image_bytes is None and image_url is not None:
                response = await self._fetcher.fetch(
                    image_url, max_bytes=self._image_max_bytes
                )
                image_bytes = response.content
                mime_type = mime_type or response.content_type or "image/jpeg"
                # Track the resolved destination (after redirects) for
                # the privacy screen: if it differs from the original
                # and is not cache-eligible, the inspection stays
                # child-scoped.
                resolved_url = response.final_url
                # Track the image's redirect chain: if the image passed
                # through ANY redirect, it stays child-scoped (same
                # policy as the page — redirected content is excluded
                # from cross-child sharing).
                image_redirects = list(response.redirect_destinations)
            summary = await self._image_bytes_summarizer(
                image_bytes or b"", mime_type or "image/jpeg", message.user_id
            )
        except SafeFetchError as exc:
            code = _error_code(exc)
            if code in _TERMINAL_ERROR_CODES:
                # Deterministically unavailable image: recorded as such
                # (complete — retrying cannot help).
                return self._outcome(
                    "image",
                    domain,
                    resolved_url,
                    "",
                    "",
                    "",
                    (
                        {
                            "kind": "image_description",
                            "status": "unavailable",
                            "text": "",
                            "resolved_url": resolved_url,
                            "redirect_destinations": image_redirects,
                        },
                    ),
                )
            raise
        except Exception as exc:
            _logger.warning(
                "link image inspection failed host=%s code=%s",
                urlparse(image_url).hostname,
                type(exc).__name__,
            )
            raise MediaSummaryError("link image inspection failed") from exc
        # Screen the resolved destination for cache eligibility: if it
        # is not eligible (whether the original URL or a redirect
        # destination), the inspection stays child-scoped.
        if not self._cache_eligible(resolved_url):
            resolved_url = None  # ineligible destination → never shared
        return self._outcome(
            "image",
            domain,
            resolved_url,
            "",
            "",
            "",
            (
                {
                    "kind": "image_description",
                    "status": "available",
                    "text": summary.text,
                    "resolved_url": resolved_url,
                    "redirect_destinations": image_redirects,
                },
            ),
        )

    @staticmethod
    def _outcome(
        content_kind: str,
        domain: str | None,
        resolved_url: str | None,
        title: str,
        description: str,
        text: str,
        images: tuple[dict[str, Any], ...],
        planned_images: list[str] | None = None,
        deferred: bool = False,
        retryable: bool = False,
        redirect_destinations: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "content_kind": content_kind,
            "destination_domain": domain,
            "resolved_url": resolved_url,
            "title": title,
            "description": description,
            "text": text,
            "images": list(images),
            "planned_images": planned_images or [],
            "redirect_destinations": redirect_destinations or [],
            "deferred": deferred,
            "retryable": retryable,
        }

    async def _record_event(
        self,
        message: Message,
        record: dict[str, Any],
        started: float,
    ) -> None:
        if self._pipeline_events is None:
            return
        try:
            await self._pipeline_events.record(
                PipelineEvent(
                    event_name="newsletter.link.inspection",
                    pipeline="media_enrichment",
                    status=(
                        "completed"
                        if record.get("status") == "fetched"
                        else "retryable"
                        if record.get("status") in ("awaiting_retry", "deferred_budget")
                        else "terminal"
                    ),
                    message_id=message.id,
                    duration_ms=(time.monotonic() - started) * 1000,
                    metadata={
                        "link_status": record.get("status"),
                        "content_kind": record.get("content_kind", "unknown"),
                        "cache_hit": bool(record.get("cache_hit")),
                        "error_code": record.get("error_code"),
                    },
                )
            )
        except Exception:
            _logger.exception(
                "link evidence telemetry failed message_id=%s", message.id
            )
