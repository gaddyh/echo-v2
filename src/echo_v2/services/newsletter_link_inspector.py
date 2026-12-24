"""Newsletter V2 link inspection — bounded, safe, evidence-preserving.

Extracts every URL from newsletter post text, captions and supported
document text; inspects destinations through the ONE shared
:class:`echo_v2.services.safe_fetch.SafeFetcher` (public HTTPS only,
per-hop redirect re-validation, DNS-rebinding protection through IP
pinning, bounded streaming) and produces bounded destination evidence
(titles, descriptions, text and relevant image evidence) without ever
replacing the original post with a lossy summary.

Security/privacy invariants:

- Never join channels, authenticate or execute scripts: only plain
  unauthenticated GETs of the published URL (plus public preview
  pages); no cookies, no sessions, no credential headers.
- Prompt-injection containment: extracted destination content is
  bounded and flows to the analyzer as *data* (the pinned GuardMyTeen
  runtime treats it as data, never instructions).
- The shared cache is written/read only for eligibility-screened
  public URLs and carries no child-specific information; every other
  inspection stays child-scoped.

Budgets (per analysis window — spec section 4): up to
``max_new_links`` new link inspections, fetch concurrency
``concurrency``, up to ``images_per_link`` relevant images per link
and up to ``max_image_inspections`` new image inspections. Budget
exhaustion creates *retryable* work (``deferred_budget``), never
silently discarded evidence.

Failures follow bounded retry with exponential backoff; attempts at
or above ``max_attempts`` (or deterministic failures such as unsafe
destinations) become terminally ``inaccessible`` — never a negative
decision, never an alert.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

from echo_v2.domain.media_enrichment import EnrichmentStatus, MessageEnrichment
from echo_v2.domain.newsletter_v2 import (
    NewsletterExtractedContent,
    NewsletterLinkRecord,
    NewsletterLinkStatus,
    NewsletterMediaEvidence,
    NewsletterSharedLinkRecord,
)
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
    "DEFAULT_LINK_FETCH_CONCURRENCY",
    "DEFAULT_LINK_INSPECTION_VERSION",
    "DEFAULT_LINK_MAX_ATTEMPTS",
    "DEFAULT_LINK_PAGE_MAX_BYTES",
    "DEFAULT_LINK_RETRY_BASE_SECONDS",
    "DEFAULT_MAX_IMAGE_INSPECTIONS_PER_WINDOW",
    "DEFAULT_MAX_NEW_LINKS_PER_WINDOW",
    "NewsletterLinkInspector",
    "normalize_url_for_fingerprint",
    "shared_cache_eligibility",
    "url_fingerprint",
]

_logger = logging.getLogger("echo_v2.services.newsletter_link_inspector")

DEFAULT_LINK_INSPECTION_VERSION = "2026-12-24.1"

# Window budgets (spec section 4).
DEFAULT_MAX_NEW_LINKS_PER_WINDOW = 10
DEFAULT_LINK_FETCH_CONCURRENCY = 4
DEFAULT_IMAGES_PER_LINK = 2
DEFAULT_MAX_IMAGE_INSPECTIONS_PER_WINDOW = 4

# Bounded retries.
DEFAULT_LINK_MAX_ATTEMPTS = 5
DEFAULT_LINK_RETRY_BASE_SECONDS = 600  # 10 minutes, doubling per attempt.

# Download bounds.
DEFAULT_LINK_PAGE_MAX_BYTES = 500_000
DEFAULT_LINK_IMAGE_MAX_BYTES = 20 * 1024 * 1024

# Extracted-content bounds.
_MAX_TITLE_CHARS = 300
_MAX_DESCRIPTION_CHARS = 1_000
_MAX_TEXT_CHARS = 8_000

#: One billable image inspection over already-fetched bytes:
#: ``(image_bytes, mime_type, child_user_id) -> MediaSummary``.
ImageBytesSummarizer = Callable[[bytes, str, str | None], Awaitable[MediaSummary]]

# --- URL extraction ---------------------------------------------------------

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


def extract_post_urls(texts: list[str | None]) -> list[str]:
    """De-duplicated HTTPS URLs, in order of first appearance.

    Input texts are the post's original text, caption and supported
    document-derived text (enrichment summaries included).
    """
    seen: set[str] = set()
    urls: list[str] = []
    for text in texts:
        if not text:
            continue
        for url in extract_urls(text):
            if url.startswith("https://") and url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


def preclassify_url(url: str) -> str | None:
    """Classify a URL as direct media by extension/shape, or ``None``
    (fetch and classify by response content type)."""
    video_kind = classify_video_url(url)
    if video_kind is not None:
        return "video"
    path = urlparse(url).path.lower()
    ext = "." + path.rsplit(".", 1)[-1] if "." in path else ""
    if ext in _IMAGE_FILE_EXTS:
        return "image"
    if ext in _DOCUMENT_FILE_EXTS:
        return "document"
    return None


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

#: Host/path prefixes that identify personal deep links or invite/access
#: tokens — never eligible for the shared cache.
_PERSONAL_HOST_PREFIXES = (
    "wa.me",
    "api.whatsapp.com",
    "chat.whatsapp.com",
    "invite.whatsapp.com",
    "wa.me.",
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
    return urlunparse(
        (parsed.scheme.lower(), netloc, parsed.path or "/", "", parsed.query, "")
    )


def url_fingerprint(url: str) -> str:
    return hashlib.sha256(normalize_url_for_fingerprint(url).encode()).hexdigest()


# --- Terminal vs retryable failure classification --------------------------

#: Deterministic failures — retrying cannot help.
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


# --- HTML extraction --------------------------------------------------------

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


# --- The inspector ----------------------------------------------------------


class _WindowBudgets:
    def __init__(self, *, max_links: int, max_images: int) -> None:
        self.remaining_links = max_links
        self.remaining_images = max_images

    def take_link(self) -> bool:
        if self.remaining_links <= 0:
            return False
        self.remaining_links -= 1
        return True

    def take_image(self) -> bool:
        if self.remaining_images <= 0:
            return False
        self.remaining_images -= 1
        return True


class NewsletterLinkInspector:
    """Inspect newsletter post links with bounded budgets and retries."""

    def __init__(
        self,
        *,
        shared_cache: NewsletterSharedLinkCache,
        image_bytes_summarizer: ImageBytesSummarizer,
        media_summarizer: Any | None = None,
        fetcher: SafeFetcher | None = None,
        inspection_version: str = DEFAULT_LINK_INSPECTION_VERSION,
        max_new_links_per_window: int = DEFAULT_MAX_NEW_LINKS_PER_WINDOW,
        concurrency: int = DEFAULT_LINK_FETCH_CONCURRENCY,
        images_per_link: int = DEFAULT_IMAGES_PER_LINK,
        max_image_inspections_per_window: int = (
            DEFAULT_MAX_IMAGE_INSPECTIONS_PER_WINDOW
        ),
        max_attempts: int = DEFAULT_LINK_MAX_ATTEMPTS,
        retry_base_seconds: int = DEFAULT_LINK_RETRY_BASE_SECONDS,
        page_max_bytes: int = DEFAULT_LINK_PAGE_MAX_BYTES,
        image_max_bytes: int = DEFAULT_LINK_IMAGE_MAX_BYTES,
        success_ttl: timedelta = DEFAULT_SHARED_LINK_SUCCESS_TTL,
        failure_ttl: timedelta = DEFAULT_SHARED_LINK_FAILURE_TTL,
        pipeline_events: Any | None = None,
    ) -> None:
        if max_new_links_per_window < 0:
            raise ValueError("max_new_links_per_window must be non-negative")
        if concurrency < 1:
            raise ValueError("concurrency must be positive")
        if images_per_link < 0 or max_image_inspections_per_window < 0:
            raise ValueError("image budgets must be non-negative")
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        self._cache = shared_cache
        self._image_bytes_summarizer = image_bytes_summarizer
        self._media_summarizer = media_summarizer
        self._fetcher = fetcher or SafeFetcher()
        self._version = inspection_version
        self._max_new_links = max_new_links_per_window
        self._concurrency = concurrency
        self._images_per_link = images_per_link
        self._max_image_inspections = max_image_inspections_per_window
        self._max_attempts = max_attempts
        self._retry_base = retry_base_seconds
        self._page_max_bytes = page_max_bytes
        self._image_max_bytes = image_max_bytes
        self._success_ttl = success_ttl
        self._failure_ttl = failure_ttl
        self._pipeline_events = pipeline_events

    async def inspect(
        self,
        records: list[NewsletterLinkRecord],
        *,
        child_user_id: str | None = None,
        now: datetime | None = None,
    ) -> list[NewsletterLinkRecord]:
        """Inspect the due links among ``records`` within window budgets.

        Selection: links in a retryable state whose backoff has elapsed
        (or that were never attempted). Links beyond the window budget
        become ``deferred_budget`` — retryable work, never discarded.
        Terminal (``fetched``/``inaccessible``) records pass through
        unchanged. Returns the updated records in input order.
        """
        observed_at = now or datetime.now(timezone.utc)
        budgets = _WindowBudgets(
            max_links=self._max_new_links, max_images=self._max_image_inspections
        )
        semaphore = asyncio.Semaphore(self._concurrency)
        updated: list[NewsletterLinkRecord] = []
        for record in records:
            if not self._is_due(record, observed_at):
                updated.append(record)
                continue
            if not budgets.take_link():
                updated.append(self._defer_for_budget(record, observed_at))
                continue
            async with semaphore:
                updated.append(
                    await self._inspect_one(record, budgets, child_user_id, observed_at)
                )
        return updated

    def _is_due(self, record: NewsletterLinkRecord, now: datetime) -> bool:
        if record.status not in (
            NewsletterLinkStatus.PENDING,
            NewsletterLinkStatus.AWAITING_RETRY,
        ):
            return False
        return record.next_retry_at is None or record.next_retry_at <= now

    def _defer_for_budget(
        self, record: NewsletterLinkRecord, now: datetime
    ) -> NewsletterLinkRecord:
        """Budget exhaustion creates retryable work — never discards evidence."""
        return replace(
            record,
            status=NewsletterLinkStatus.DEFERRED_BUDGET,
            next_retry_at=now,
        )

    async def _inspect_one(
        self,
        record: NewsletterLinkRecord,
        budgets: _WindowBudgets,
        child_user_id: str | None,
        now: datetime,
    ) -> NewsletterLinkRecord:
        started = time.monotonic()
        eligible, _reason = shared_cache_eligibility(record.url)
        fingerprint = url_fingerprint(record.url)
        if eligible:
            cached = await self._cache.get(
                url_fingerprint=fingerprint,
                inspection_version=self._version,
                now=now,
            )
            if cached is not None:
                result = self._record_from_cache(record, cached, now)
                await self._record_event(record, result, started, child_user_id)
                return result
        try:
            outcome = await self._inspect_url(record.url, budgets, child_user_id, now)
        except (SafeFetchError, MediaSummaryError, ValueError) as exc:
            code = _error_code(exc)
            attempts = record.attempts + 1
            terminal = code in _TERMINAL_ERROR_CODES or attempts >= self._max_attempts
            retry_at = (
                None
                if terminal
                else now
                + timedelta(seconds=self._retry_base * 2 ** max(0, attempts - 1))
            )
            result = replace(
                record,
                status=(
                    NewsletterLinkStatus.INACCESSIBLE
                    if terminal
                    else NewsletterLinkStatus.AWAITING_RETRY
                ),
                attempts=attempts,
                next_retry_at=retry_at,
                error_code=code,
                fetched_at=now,
            )
            if eligible:
                await self._cache.put(
                    NewsletterSharedLinkRecord(
                        url_fingerprint=fingerprint,
                        inspection_version=self._version,
                        success=False,
                        error_code=code,
                        fetched_at=now,
                    )
                )
            _logger.warning(
                "newsletter link inspection %s host=%s attempts=%d retry_at=%s code=%s",
                "terminal" if terminal else "retryable",
                urlparse(record.url).hostname,
                attempts,
                retry_at,
                code,
            )
            await self._record_event(record, result, started, child_user_id)
            return result
        result = replace(
            record,
            status=NewsletterLinkStatus.FETCHED,
            content_kind=outcome["content_kind"],
            destination_domain=outcome["destination_domain"],
            resolved_url=outcome["resolved_url"],
            extracted=outcome["extracted"],
            media_evidence=outcome["media_evidence"],
            error_code=None,
            attempts=record.attempts + 1,
            next_retry_at=None,
            cache_hit=False,
            fetched_at=now,
        )
        if eligible:
            await self._cache.put(
                NewsletterSharedLinkRecord(
                    url_fingerprint=fingerprint,
                    inspection_version=self._version,
                    success=True,
                    content_kind=result.content_kind,
                    destination_domain=result.destination_domain,
                    resolved_url=result.resolved_url,
                    extracted=result.extracted,
                    media_evidence=result.media_evidence,
                    fetched_at=now,
                )
            )
        await self._record_event(record, result, started, child_user_id)
        return result

    def _record_from_cache(
        self,
        record: NewsletterLinkRecord,
        cached: NewsletterSharedLinkRecord,
        now: datetime,
    ) -> NewsletterLinkRecord:
        # Defensive coercion: cached payloads are plain data by the time
        # they reach here (records may flow through JSON round-trips).
        extracted = cached.extracted
        if not isinstance(extracted, NewsletterExtractedContent):
            payload = extracted if isinstance(extracted, dict) else {}
            extracted = NewsletterExtractedContent(
                title=str(payload.get("title") or ""),
                description=str(payload.get("description") or ""),
                text=str(payload.get("text") or ""),
            )
        media_evidence = tuple(
            item
            if isinstance(item, NewsletterMediaEvidence)
            else NewsletterMediaEvidence(
                kind=str(item.get("kind") or "image_description"),
                status=str(item.get("status") or "unavailable"),
                text=str(item.get("text") or ""),
            )
            for item in cached.media_evidence
            if isinstance(item, (NewsletterMediaEvidence, dict))
        )
        if cached.success:
            return replace(
                record,
                status=NewsletterLinkStatus.FETCHED,
                content_kind=cached.content_kind,
                destination_domain=cached.destination_domain,
                resolved_url=cached.resolved_url,
                extracted=extracted,
                media_evidence=media_evidence,
                error_code=None,
                next_retry_at=None,
                cache_hit=True,
                fetched_at=cached.fetched_at or now,
            )
        # A cached failure within its 24h TTL avoids hammering the
        # destination; deterministic failures are terminal.
        terminal = (cached.error_code or "") in _TERMINAL_ERROR_CODES
        return replace(
            record,
            status=(
                NewsletterLinkStatus.INACCESSIBLE
                if terminal
                else NewsletterLinkStatus.AWAITING_RETRY
            ),
            error_code=cached.error_code,
            next_retry_at=None if terminal else cached.expires_at,
            cache_hit=True,
            fetched_at=cached.fetched_at or now,
        )

    async def _inspect_url(
        self,
        url: str,
        budgets: _WindowBudgets,
        child_user_id: str | None,
        now: datetime,
    ) -> dict[str, Any]:
        domain = urlparse(url).hostname
        pre = preclassify_url(url)
        if pre == "video":
            return await self._inspect_video_link(url, domain)
        if pre == "image":
            return await self._inspect_image_link(url, domain, budgets, child_user_id)
        if pre == "document":
            return await self._inspect_document_link(url, domain)
        response = await self._fetcher.fetch(url, max_bytes=self._page_max_bytes)
        content_type = response.content_type
        if content_type.startswith("image/"):
            evidence = await self._summarize_image_bytes(
                response.content, content_type, budgets, child_user_id
            )
            return self._outcome(
                "image",
                domain,
                response.final_url,
                NewsletterExtractedContent(),
                (evidence,) if evidence is not None else (),
            )
        if content_type.startswith("video/"):
            return await self._inspect_video_link(url, domain)
        if content_type.startswith("audio/"):
            return self._outcome(
                "audio", domain, response.final_url, NewsletterExtractedContent(), ()
            )
        if "html" in content_type:
            body = response.content.decode("utf-8", errors="replace")
            title, description, text, image_urls = extract_html_evidence(body)
            media: list[NewsletterMediaEvidence] = []
            for image_url in image_urls[: self._images_per_link]:
                if budgets.remaining_images <= 0:
                    break
                absolute = urljoin(response.final_url, image_url)
                if not absolute.startswith("https://"):
                    continue
                evidence = await self._summarize_image_bytes(
                    None, "", budgets, child_user_id, image_url=absolute
                )
                if evidence is not None:
                    media.append(evidence)
            return self._outcome(
                "webpage",
                domain,
                response.final_url,
                NewsletterExtractedContent(
                    title=title, description=description, text=text
                ),
                tuple(media),
            )
        # Text-like or unknown content: bounded raw text, no LLM call.
        body = response.content.decode("utf-8", errors="replace")
        kind = (
            "document"
            if (
                content_type.startswith("text/")
                or content_type
                in {
                    "application/json",
                    "application/xml",
                }
            )
            else "unknown"
        )
        return self._outcome(
            kind,
            domain,
            response.final_url,
            NewsletterExtractedContent(text=body[:_MAX_TEXT_CHARS]),
            (),
        )

    async def _inspect_video_link(self, url: str, domain: str | None) -> dict[str, Any]:
        """Video links reuse the existing video enrichment (Gemini).

        YouTube URLs pass the URL directly (no local download); direct
        video files download bounded through the shared safe fetcher.
        """
        if self._media_summarizer is None:
            return self._outcome("video", domain, url, NewsletterExtractedContent(), ())
        from echo_v2.services.media_summarizer import classify_video_url

        if classify_video_url(url) == "youtube":
            summary = await self._media_summarizer.summarize_youtube(url)
        else:
            summary = await self._media_summarizer.summarize_media(
                download_url=url,
                mime_type=None,
                file_name=None,
                message_type="video",
            )
        return self._outcome(
            "video",
            domain,
            url,
            NewsletterExtractedContent(),
            (
                NewsletterMediaEvidence(
                    kind="video_description", status="available", text=summary.text
                ),
            ),
        )

    async def _inspect_image_link(
        self,
        url: str,
        domain: str | None,
        budgets: _WindowBudgets,
        child_user_id: str | None,
    ) -> dict[str, Any]:
        evidence = await self._summarize_image_bytes(
            None, "", budgets, child_user_id, image_url=url, domain=domain
        )
        if evidence is not None:
            return self._outcome(
                "image", domain, url, NewsletterExtractedContent(), (evidence,)
            )
        return self._outcome("image", domain, url, NewsletterExtractedContent(), ())

    async def _inspect_document_link(
        self, url: str, domain: str | None
    ) -> dict[str, Any]:
        """Supported documents reuse the existing document summarizer."""
        if self._media_summarizer is None:
            return self._outcome(
                "document", domain, url, NewsletterExtractedContent(), ()
            )
        summary = await self._media_summarizer.summarize_media(
            download_url=url,
            mime_type=None,
            file_name=None,
            message_type="document",
        )
        return self._outcome(
            "document",
            domain,
            url,
            NewsletterExtractedContent(text=summary.text[:_MAX_TEXT_CHARS]),
            (),
        )

    async def _summarize_image_bytes(
        self,
        image_bytes: bytes | None,
        mime_type: str,
        budgets: _WindowBudgets,
        child_user_id: str | None,
        *,
        image_url: str | None = None,
        domain: str | None = None,
    ) -> NewsletterMediaEvidence | None:
        """One bounded image inspection (window budget enforced).

        A budget-exhausted image is skipped — the surrounding link still
        records its other evidence and the link stays retryable through
        the normal retry machinery (never silently discarded evidence:
        the image simply was not inspected this window).
        """
        if not budgets.take_image():
            return None
        try:
            if image_bytes is None and image_url is not None:
                response = await self._fetcher.fetch(
                    image_url, max_bytes=self._image_max_bytes
                )
                image_bytes = response.content
                mime_type = mime_type or response.content_type or "image/jpeg"
            summary = await self._image_bytes_summarizer(
                image_bytes or b"", mime_type or "image/jpeg", child_user_id
            )
        except Exception as exc:  # noqa: BLE001 - one bad image never fails the link
            _logger.warning(
                "newsletter image inspection failed host=%s code=%s",
                urlparse(image_url or "").hostname,
                _error_code(exc)
                if isinstance(exc, (SafeFetchError, MediaSummaryError))
                else "provider_error",
            )
            # The image was not inspected this window: record it as
            # pending (retryable) evidence — never silently discarded.
            return NewsletterMediaEvidence(
                kind="image_description", status="pending", text=""
            )
        return NewsletterMediaEvidence(
            kind="image_description", status="available", text=summary.text
        )

    @staticmethod
    def _outcome(
        content_kind: str,
        domain: str | None,
        resolved_url: str,
        extracted: NewsletterExtractedContent,
        media_evidence: tuple[NewsletterMediaEvidence, ...],
    ) -> dict[str, Any]:
        return {
            "content_kind": content_kind,
            "destination_domain": domain,
            "resolved_url": resolved_url,
            "extracted": extracted,
            "media_evidence": media_evidence,
        }

    async def _record_event(
        self,
        record: NewsletterLinkRecord,
        result: NewsletterLinkRecord,
        started: float,
        child_user_id: str | None,
    ) -> None:
        if self._pipeline_events is None:
            return
        try:
            await self._pipeline_events.record(
                PipelineEvent(
                    event_name="newsletter.link.inspection",
                    pipeline="newsletter_v2",
                    status=(
                        "completed"
                        if result.status is NewsletterLinkStatus.FETCHED
                        else "retryable"
                        if result.status
                        in (
                            NewsletterLinkStatus.AWAITING_RETRY,
                            NewsletterLinkStatus.DEFERRED_BUDGET,
                        )
                        else "terminal"
                    ),
                    message_id=record.message_id,
                    duration_ms=(time.monotonic() - started) * 1000,
                    metadata={
                        "link_status": result.status.value,
                        "content_kind": result.content_kind,
                        "cache_hit": result.cache_hit,
                        "attempt": result.attempts,
                        "error_code": result.error_code,
                    },
                )
            )
        except Exception:
            _logger.exception(
                "newsletter link telemetry failed message_id=%s", record.message_id
            )


def enrichment_media_evidence(
    enrichment: MessageEnrichment | None,
    *,
    message_type: str | None = None,
) -> NewsletterMediaEvidence | None:
    """Map one message enrichment onto post media evidence (or ``None``).

    Completed enrichments supply available evidence text; retryable
    enrichments (pending/processing/failed) stay pending; terminal
    enrichments are unavailable. No enrichment row means the post never
    targeted this media kind (e.g. an image with a caption) — no media
    evidence entry. ``message_type`` disambiguates image vs video
    descriptions for ``media_summary`` enrichments.
    """
    if enrichment is None or enrichment.kind is None:
        return None
    if enrichment.kind.value == "transcription":
        media_kind = "audio_transcription"
    elif enrichment.kind.value == "media_summary":
        media_kind = (
            "video_description" if message_type == "video" else "image_description"
        )
    else:
        return None
    status = _enrichment_status(enrichment.status)
    if status is None:
        return None
    return NewsletterMediaEvidence(
        kind=media_kind,
        status=status,
        text=(enrichment.text or "") if status == "available" else "",
    )


def _enrichment_status(status: EnrichmentStatus) -> str | None:
    if status is EnrichmentStatus.COMPLETED:
        return "available"
    if status in (
        EnrichmentStatus.PENDING,
        EnrichmentStatus.PROCESSING,
        EnrichmentStatus.FAILED,
    ):
        return "pending"
    if status is EnrichmentStatus.TERMINAL:
        return "unavailable"
    return None
