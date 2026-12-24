"""Unit tests for the link evidence producer (the Media Enricher engine).

All network access is mocked (a fake fetcher + fake image summarizer).
Covers the review findings: multi-link messages, cache completeness
(incomplete records are never completed inspections; only missing work
is retried), budget deferral that consumes no failed attempt, resolved-
destination privacy screening, and routing through the existing media
summarizers.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from echo_v2.domain.chat import Message
from echo_v2.domain.newsletter_v2 import NewsletterSharedLinkRecord
from echo_v2.persistence.newsletter_v2 import InMemoryNewsletterSharedLinkCache
from echo_v2.services.link_evidence import (
    ImageBudget,
    LinkBudgetDeferred,
    LinkEvidenceProducer,
    message_urls,
    preclassify_url,
    shared_cache_eligibility,
    url_fingerprint,
)
from echo_v2.services.media_summarizer import MediaSummary, MediaSummaryError
from echo_v2.services.safe_fetch import (
    SafeFetchError,
    SafeFetchResponse,
    TooManyRedirectsError,
    UnsafeDestinationError,
)

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)


def _message(text: str, *, message_id: str = "m1", user_id: str = "child") -> Message:
    return Message(
        id=message_id,
        user_id=user_id,
        connection_id="connection",
        chat_id="123@newsletter",
        provider_message_id=f"provider-{message_id}",
        direction=MessageDirection.INBOUND,
        sender_id="123@newsletter",
        timestamp=NOW,
        text=text,
    )


from echo_v2.ports.whatsapp import MessageDirection


class _FakeFetcher:
    def __init__(
        self,
        responses: dict[str, SafeFetchResponse] | None = None,
        errors: dict[str, Exception] | None = None,
    ) -> None:
        self.responses = responses or {}
        self.errors = errors or {}
        self.calls: list[str] = []

    async def fetch(self, url: str, *, max_bytes: int, **kwargs: Any):
        self.calls.append(url)
        if url in self.errors:
            raise self.errors[url]
        if url in self.responses:
            return self.responses[url]
        raise SafeFetchError("fetch failed (unexpected url)")


def _html(body: str, final_url: str = "https://example.com/page"):
    return SafeFetchResponse(
        status_code=200,
        headers={"content-type": "text/html; charset=utf-8"},
        content=body.encode(),
        final_url=final_url,
        redirect_count=0,
    )


def _png(url: str):
    return SafeFetchResponse(
        status_code=200,
        headers={"content-type": "image/png"},
        content=b"png",
        final_url=url,
        redirect_count=0,
    )


def _producer(
    fetcher: _FakeFetcher,
    cache: InMemoryNewsletterSharedLinkCache | None = None,
    **kwargs: Any,
) -> tuple[LinkEvidenceProducer, list[tuple[bytes, str, str | None]]]:
    image_calls: list[tuple[bytes, str, str | None]] = []

    async def _image(image_bytes, mime_type, child_user_id):
        image_calls.append((image_bytes, mime_type, child_user_id))
        return MediaSummary(text="a photo", kind="image", model="gpt-4o")

    defaults: dict[str, Any] = {
        "shared_cache": cache or InMemoryNewsletterSharedLinkCache(),
        "image_bytes_summarizer": _image,
        "fetcher": fetcher,
    }
    defaults.update(kwargs)
    return LinkEvidenceProducer(**defaults), image_calls


def _budget(images: int = 4) -> ImageBudget:
    return ImageBudget(images)


async def test_multiple_links_in_one_message() -> None:
    fetcher = _FakeFetcher(
        {
            "https://example.com/a": _html("<p>first</p>", "https://example.com/a"),
            "https://example.com/b": _html("<p>second</p>", "https://example.com/b"),
        }
    )
    producer, _ = _producer(fetcher)
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/a and https://example.com/b"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    assert [link["index"] for link in payload["links"]] == [1, 2]
    assert all(link["status"] == "fetched" for link in payload["links"])
    assert payload["links"][0]["text"].startswith("first")
    assert set(fetcher.calls) == {"https://example.com/a", "https://example.com/b"}


async def test_budget_deferral_is_not_a_failure_and_preserves_evidence() -> None:
    """Image budget exhaustion defers (LinkBudgetDeferred), and the
    partial payload is preserved for the per-message evidence path.
    Under the simplified sharing policy, incomplete records are NEVER
    written to the shared cache (only completed verified inspections
    are shared); the per-message enrichment row is the source of truth
    for partial evidence."""
    fetcher = _FakeFetcher(
        {
            "https://example.com/page": _html(
                '<img src="/a.png"><img src="/b.png"><p>text</p>'
            ),
            "https://example.com/a.png": _png("https://example.com/a.png"),
            "https://example.com/b.png": _png("https://example.com/b.png"),
        }
    )
    cache = InMemoryNewsletterSharedLinkCache()
    producer, _ = _producer(fetcher, cache=cache)
    # First produce: budget=1 allows only 1 of 2 images — deferral.
    deferred_payload = None
    try:
        await producer.produce(
            _message("see https://example.com/page"),
            image_budget=_budget(images=1),
            now=NOW,
        )
        raise AssertionError("should have deferred")
    except LinkBudgetDeferred as exc:
        # The partial payload is carried in the exception (preserved
        # for the enrichment row via defer(text=payload)).
        deferred_payload = exc.payload
        payload = json.loads(deferred_payload)
        assert len(payload["links"]) == 1
        assert payload["links"][0]["status"] == "deferred_budget"
    # Incomplete records are NOT in the shared cache (simplified policy:
    # only completed verified inspections are shared).
    cached = await cache.get(
        url_fingerprint=url_fingerprint("https://example.com/page"),
        inspection_version="2026-12-24.link-evidence.1",
        now=NOW,
    )
    assert cached is None  # never shared while incomplete
    # The per-message evidence path handles the retry: with a fresh
    # budget and previous_evidence (from the enrichment row), the
    # producer completes the inspection.
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/page"),
            image_budget=_budget(images=4),
            previous_evidence=deferred_payload,  # from the enrichment row
            now=NOW + timedelta(minutes=10),
        )
    )
    [link] = payload["links"]
    assert link["status"] == "fetched"
    assert len(link["images"]) == 2  # both images inspected


async def test_incomplete_cache_record_is_never_a_completed_inspection() -> None:
    cache = InMemoryNewsletterSharedLinkCache()
    fingerprint = url_fingerprint("https://example.com/page")
    await cache.put(
        NewsletterSharedLinkRecord(
            url_fingerprint=fingerprint,
            inspection_version="2026-12-24.link-evidence.1",
            success=True,
            content_kind="webpage",
            resolved_url="https://example.com/page",
            extracted={"title": "T", "description": "", "text": "body"},
            media_evidence=[],
            planned_images=("https://example.com/i.png",),
            complete=False,
            fetched_at=NOW,
        )
    )
    fetcher = _FakeFetcher(
        {"https://example.com/i.png": _png("https://example.com/i.png")}
    )
    producer, _ = _producer(fetcher, cache=cache)
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/page"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["status"] == "fetched"
    assert link["text"] == "body"
    assert len(link["images"]) == 1  # the missing image was inspected
    assert fetcher.calls == ["https://example.com/i.png"]  # only the missing work


async def test_resolved_destination_privacy_screen() -> None:
    """A page whose RESOLVED destination fails the eligibility screen is
    never shared across children (the original URL screen alone is not
    enough)."""
    fetcher = _FakeFetcher(
        {
            "https://example.com/redirect": _html(
                "<p>content</p>", final_url="https://chat.whatsapp.com/InviteCode"
            )
        }
    )
    cache = InMemoryNewsletterSharedLinkCache()
    producer, _ = _producer(fetcher, cache=cache)
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/redirect"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    assert payload["links"][0]["status"] == "fetched"
    cached = await cache.get(
        url_fingerprint=url_fingerprint("https://example.com/redirect"),
        inspection_version="2026-12-24.link-evidence.1",
        now=NOW,
    )
    assert cached is None  # resolved destination failed the screen


async def test_retryable_failure_raises_and_terminal_is_recorded() -> None:
    fetcher = _FakeFetcher(
        errors={"https://example.com/x": SafeFetchError("fetch failed (ConnectError)")}
    )
    producer, _ = _producer(fetcher)
    with pytest.raises(MediaSummaryError):
        await producer.produce(
            _message("see https://example.com/x"), image_budget=_budget(), now=NOW
        )
    terminal = _FakeFetcher(
        errors={
            "https://example.com/y": TooManyRedirectsError("too many redirects (>5)")
        }
    )
    producer2, _ = _producer(terminal)
    payload = json.loads(
        await producer2.produce(
            _message("see https://example.com/y"), image_budget=_budget(), now=NOW
        )
    )
    [link] = payload["links"]
    assert link["status"] == "inaccessible"
    assert link["error_code"] == "too_many_redirects"


async def test_unsafe_destination_is_terminal_never_shared() -> None:
    fetcher = _FakeFetcher(
        errors={
            "https://example.com/z": UnsafeDestinationError(
                "SSRF guard rejected example.com: resolves to 10.0.0.1"
            )
        }
    )
    cache = InMemoryNewsletterSharedLinkCache()
    producer, _ = _producer(fetcher, cache=cache)
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/z"), image_budget=_budget(), now=NOW
        )
    )
    [link] = payload["links"]
    assert link["status"] == "inaccessible"
    assert link["error_code"] == "unsafe_destination"


async def test_video_and_document_links_reuse_existing_summarizers() -> None:
    class _MediaSummarizer:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def summarize_media(self, **kwargs: Any):
            self.calls.append(kwargs)
            return MediaSummary(text="a video", kind="video")

        async def summarize_youtube(self, url: str):
            self.calls.append({"youtube": url})
            return MediaSummary(text="yt video", kind="video")

    summarizer = _MediaSummarizer()
    producer, _ = _producer(
        _FakeFetcher(), media_summarizer=summarizer, links_per_message=2
    )
    payload = json.loads(
        await producer.produce(
            _message("watch https://cdn.example.com/clip.mp4 now"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["content_kind"] == "video"
    assert link["images"][0]["kind"] == "video_description"
    assert summarizer.calls[0]["message_type"] == "video"


async def test_image_vision_failure_is_retryable_not_terminal() -> None:
    async def _failing(image_bytes, mime_type, child_user_id):
        raise RuntimeError("vision down")

    producer = LinkEvidenceProducer(
        shared_cache=InMemoryNewsletterSharedLinkCache(),
        image_bytes_summarizer=_failing,
        fetcher=_FakeFetcher(
            {"https://example.com/pic.jpg": _png("https://example.com/pic.jpg")}
        ),
    )
    with pytest.raises(MediaSummaryError):
        await producer.produce(
            _message("see https://example.com/pic.jpg"),
            image_budget=_budget(),
            now=NOW,
        )


async def test_cross_child_cache_hit_avoids_refetch() -> None:
    cache = InMemoryNewsletterSharedLinkCache()
    fetcher = _FakeFetcher()
    producer, _ = _producer(fetcher, cache=cache)
    producer_first, _ = _producer(
        _FakeFetcher({"https://example.com/page": _html("<p>x</p>")}), cache=cache
    )
    await producer_first.produce(
        _message("see https://example.com/page"), image_budget=_budget(), now=NOW
    )
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/page"), image_budget=_budget(), now=NOW
        )
    )
    assert payload["links"][0]["status"] == "fetched"
    assert payload["links"][0]["cache_hit"] is True
    assert fetcher.calls == []


async def test_shared_records_carry_no_child_data() -> None:
    cache = InMemoryNewsletterSharedLinkCache()
    producer, _ = _producer(
        _FakeFetcher({"https://example.com/page": _html("<p>x</p>")}), cache=cache
    )
    await producer.produce(
        _message("see https://example.com/page", user_id="child-9"),
        image_budget=_budget(),
        now=NOW,
    )
    record = await cache.get(
        url_fingerprint=url_fingerprint("https://example.com/page"),
        inspection_version="2026-12-24.link-evidence.1",
        now=NOW,
    )
    assert record is not None
    assert "child-9" not in repr(record)


def test_message_urls_extracts_https_in_order() -> None:
    assert message_urls("a https://x.com/1 b http://y.com/2 https://x.com/1") == [
        "https://x.com/1"
    ]


def test_preclassify_and_eligibility() -> None:
    assert preclassify_url("https://cdn.example.com/v.mp4") == "video"
    assert preclassify_url("https://example.com/p.jpg") == "image"
    assert preclassify_url("https://example.com/d.pdf") == "document"
    assert shared_cache_eligibility("https://wa.me/972501234567") == (
        False,
        "personal_deep_link",
    )
    assert shared_cache_eligibility("https://example.com/x?token=abc") == (
        False,
        "sensitive_query_parameter",
    )
    assert shared_cache_eligibility("https://t.me/s/channel") == (True, None)


async def test_direct_media_links_not_cached_cross_child() -> None:
    """Direct video/document downloads redirect inside the summarizer
    (the resolved destination is not returned to the producer) — they
    are NEVER cached cross-child (resolved=None fails the screen);
    the per-child inspection still works."""

    class _MediaSummarizer:
        async def summarize_media(self, **kwargs):
            return MediaSummary(text="a video", kind="video")

        async def summarize_youtube(self, url):
            return MediaSummary(text="yt video", kind="video")

    producer = LinkEvidenceProducer(
        shared_cache=InMemoryNewsletterSharedLinkCache(),
        image_bytes_summarizer=lambda *a: (_ for _ in ()).throw(AssertionError()),
        media_summarizer=_MediaSummarizer(),
        fetcher=_FakeFetcher(),
    )
    payload = json.loads(
        await producer.produce(
            _message("watch https://cdn.example.com/clip.mp4"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["status"] == "fetched"
    assert link["resolved_url"] is None  # unknown destination → not shared
    assert "resolved_url" not in link or link["resolved_url"] is None

    # YouTube (no local redirect): resolved IS the original — shareable.
    payload_yt = json.loads(
        await producer.produce(
            _message("watch https://youtu.be/abc123"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [yt_link] = payload_yt["links"]
    assert yt_link["resolved_url"] == "https://youtu.be/abc123"


async def test_produce_no_urls_returns_empty_payload() -> None:
    producer, _ = _producer(_FakeFetcher())
    payload = json.loads(
        await producer.produce(_message("no links"), image_budget=_budget(), now=NOW)
    )
    assert payload == {"version": "2026-12-24.link-evidence.1", "links": []}


async def test_produce_caps_links_per_message() -> None:
    """The contract caps links at 10 per post; beyond that they are
    simply not included (the analyzer still sees the original text)."""
    urls = " ".join(f"https://example.com/{i}" for i in range(15))
    fetcher = _FakeFetcher(
        {f"https://example.com/{i}": _html("<p>x</p>") for i in range(5)}
    )
    producer, _ = _producer(fetcher, links_per_message=5)
    payload = json.loads(
        await producer.produce(_message(urls), image_budget=_budget(), now=NOW)
    )
    assert len(payload["links"]) == 5  # capped at links_per_message


async def test_producer_rejects_invalid_config() -> None:
    from echo_v2.persistence.newsletter_v2 import InMemoryNewsletterSharedLinkCache

    with pytest.raises(ValueError, match="links_per_message"):
        LinkEvidenceProducer(
            shared_cache=InMemoryNewsletterSharedLinkCache(),
            image_bytes_summarizer=lambda *a: None,
            links_per_message=0,
        )
    with pytest.raises(ValueError, match="images_per_link"):
        LinkEvidenceProducer(
            shared_cache=InMemoryNewsletterSharedLinkCache(),
            image_bytes_summarizer=lambda *a: None,
            images_per_link=-1,
        )


async def test_document_urls_via_document_text() -> None:
    """URLs inside document content are extracted when the document
    enrichment text is passed to the producer."""
    fetcher = _FakeFetcher(
        {
            "https://example.com/from-caption": _html(
                "<p>caption</p>", "https://example.com/from-caption"
            ),
            "https://example.com/from-doc": _html(
                "<p>doc</p>", "https://example.com/from-doc"
            ),
        }
    )
    producer, _ = _producer(fetcher)
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/from-caption"),
            image_budget=_budget(),
            document_text="document content with https://example.com/from-doc",
            now=NOW,
        )
    )
    urls = [link["url"] for link in payload["links"]]
    assert "https://example.com/from-caption" in urls
    assert "https://example.com/from-doc" in urls


async def test_document_urls_only_in_doc_text() -> None:
    """URLs only in document text (no caption) are still extracted."""
    fetcher = _FakeFetcher(
        {
            "https://example.com/doc-only": _html(
                "<p>doc</p>", "https://example.com/doc-only"
            )
        }
    )
    producer, _ = _producer(fetcher)
    payload = json.loads(
        await producer.produce(
            _message("no links in text"),
            image_budget=_budget(),
            document_text="doc with https://example.com/doc-only",
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["url"] == "https://example.com/doc-only"
    assert link["status"] == "fetched"


async def test_cached_failure_terminal() -> None:
    """A cached failure with a terminal error code maps to inaccessible."""
    cache = InMemoryNewsletterSharedLinkCache()
    fingerprint = url_fingerprint("https://example.com/x")
    await cache.put(
        NewsletterSharedLinkRecord(
            url_fingerprint=fingerprint,
            inspection_version="2026-12-24.link-evidence.1",
            success=False,
            error_code="unsafe_destination",
            fetched_at=NOW,
        )
    )
    fetcher = _FakeFetcher()
    producer, _ = _producer(fetcher, cache=cache)
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/x"), image_budget=_budget(), now=NOW
        )
    )
    [link] = payload["links"]
    assert link["status"] == "inaccessible"
    assert link["error_code"] == "unsafe_destination"
    assert fetcher.calls == []  # no re-fetch


async def test_cached_incomplete_with_enough_budget_completes() -> None:
    """An incomplete cached record with enough budget inspects the
    missing images and finalizes the record as complete."""
    cache = InMemoryNewsletterSharedLinkCache()
    fingerprint = url_fingerprint("https://example.com/page")
    await cache.put(
        NewsletterSharedLinkRecord(
            url_fingerprint=fingerprint,
            inspection_version="2026-12-24.link-evidence.1",
            success=True,
            content_kind="webpage",
            resolved_url="https://example.com/page",
            extracted={"title": "T", "description": "", "text": "body"},
            media_evidence=[],
            planned_images=("https://example.com/a.png",),
            complete=False,
            fetched_at=NOW,
        )
    )
    fetcher = _FakeFetcher(
        {"https://example.com/a.png": _png("https://example.com/a.png")}
    )
    producer, _ = _producer(fetcher, cache=cache)
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/page"), image_budget=_budget(), now=NOW
        )
    )
    [link] = payload["links"]
    assert link["status"] == "fetched"
    assert len(link["images"]) == 1
    record = await cache.get(
        url_fingerprint=url_fingerprint("https://example.com/page"),
        inspection_version="2026-12-24.link-evidence.1",
        now=NOW,
    )
    assert record is not None and record.complete is True


async def test_webpage_with_non_https_images_skips_them() -> None:
    """Non-HTTPS image URLs in a webpage are not fetched (the SafeFetcher
    requires HTTPS) — they are simply not included in the evidence."""
    fetcher = _FakeFetcher(
        {
            "https://example.com/page": _html(
                '<img src="http://insecure.com/img.png"><p>text</p>'
            )
        }
    )
    producer, image_calls = _producer(fetcher)
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/page"), image_budget=_budget(), now=NOW
        )
    )
    [link] = payload["links"]
    assert link["status"] == "fetched"
    assert link["images"] == []  # http:// image not fetched
    assert image_calls == []


async def test_webpage_with_no_images_completes_without_image_budget() -> None:
    """A webpage with no images uses zero image budget."""
    fetcher = _FakeFetcher({"https://example.com/text-only": _html("<p>just text</p>")})
    producer, image_calls = _producer(fetcher)
    budget = _budget(images=0)  # zero image budget
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/text-only"),
            image_budget=budget,
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["status"] == "fetched"
    assert image_calls == []


async def test_cache_hit_for_completed_record_no_image_cost() -> None:
    """A completed cached record (no missing images) uses zero budget."""
    cache = InMemoryNewsletterSharedLinkCache()
    fingerprint = url_fingerprint("https://example.com/done")
    await cache.put(
        NewsletterSharedLinkRecord(
            url_fingerprint=fingerprint,
            inspection_version="2026-12-24.link-evidence.1",
            success=True,
            content_kind="webpage",
            resolved_url="https://example.com/done",
            extracted={"title": "T", "description": "", "text": "done"},
            media_evidence=[],
            complete=True,
            fetched_at=NOW,
        )
    )
    fetcher = _FakeFetcher()
    producer, image_calls = _producer(fetcher, cache=cache)
    budget = _budget(images=0)  # zero budget
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/done"), image_budget=budget, now=NOW
        )
    )
    [link] = payload["links"]
    assert link["status"] == "fetched"
    assert link["cache_hit"] is True
    assert fetcher.calls == []
    assert image_calls == []


async def test_document_link_without_summarizer_returns_empty() -> None:
    producer = LinkEvidenceProducer(
        shared_cache=InMemoryNewsletterSharedLinkCache(),
        image_bytes_summarizer=lambda *a: (_ for _ in ()).throw(AssertionError()),
        fetcher=_FakeFetcher(),
    )
    payload = json.loads(
        await producer.produce(
            _message("read https://example.com/doc.pdf"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["content_kind"] == "document"
    assert link["text"] == ""


async def test_video_link_without_summarizer_returns_empty() -> None:
    producer = LinkEvidenceProducer(
        shared_cache=InMemoryNewsletterSharedLinkCache(),
        image_bytes_summarizer=lambda *a: (_ for _ in ()).throw(AssertionError()),
        fetcher=_FakeFetcher(),
    )
    payload = json.loads(
        await producer.produce(
            _message("watch https://cdn.example.com/clip.mp4"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["content_kind"] == "video"
    assert link["images"] == []


async def test_youtube_link_routes_to_summarize_youtube() -> None:
    class _YtSummarizer:
        def __init__(self) -> None:
            self.youtube_calls = 0

        async def summarize_media(self, **kwargs):
            raise AssertionError("should not be called for YouTube")

        async def summarize_youtube(self, url):
            self.youtube_calls += 1
            return MediaSummary(text="yt video", kind="video")

    summarizer = _YtSummarizer()
    producer, _ = _producer(_FakeFetcher(), media_summarizer=summarizer)
    payload = json.loads(
        await producer.produce(
            _message("watch https://youtu.be/abc123"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["resolved_url"] == "https://youtu.be/abc123"
    assert link["images"][0]["text"] == "yt video"
    assert summarizer.youtube_calls == 1


async def test_text_plain_content_is_document_kind() -> None:
    fetcher = _FakeFetcher(
        {
            "https://example.com/data": SafeFetchResponse(
                status_code=200,
                headers={"content-type": "text/plain"},
                content=b"just some text",
                final_url="https://example.com/data",
                redirect_count=0,
            )
        }
    )
    producer, _ = _producer(fetcher)
    payload = json.loads(
        await producer.produce(
            _message("read https://example.com/data"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["content_kind"] == "document"
    assert link["text"] == "just some text"


async def test_unknown_content_kind() -> None:
    fetcher = _FakeFetcher(
        {
            "https://example.com/binary": SafeFetchResponse(
                status_code=200,
                headers={"content-type": "application/octet-stream"},
                content=b"\x00\x01",
                final_url="https://example.com/binary",
                redirect_count=0,
            )
        }
    )
    producer, _ = _producer(fetcher)
    payload = json.loads(
        await producer.produce(
            _message("get https://example.com/binary"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["content_kind"] == "unknown"


async def test_audio_content_kind() -> None:
    fetcher = _FakeFetcher(
        {
            "https://example.com/audio.mp3": SafeFetchResponse(
                status_code=200,
                headers={"content-type": "audio/mpeg"},
                content=b"audio",
                final_url="https://example.com/audio.mp3",
                redirect_count=0,
            )
        }
    )
    producer, _ = _producer(fetcher)
    payload = json.loads(
        await producer.produce(
            _message("listen https://example.com/audio.mp3"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["content_kind"] == "audio"


async def test_image_redirect_to_ineligible_destination_not_shared() -> None:
    """A direct image link that redirects to an ineligible destination
    (personal deep link) is inspected per-child but NEVER cached
    cross-child — the image's resolved URL fails the screen."""
    fetcher = _FakeFetcher(
        {
            "https://example.com/redirect-img": SafeFetchResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                content=b"png",
                final_url="https://wa.me/972501234567",  # ineligible
                redirect_count=1,
            )
        }
    )
    cache = InMemoryNewsletterSharedLinkCache()
    producer, _ = _producer(fetcher, cache=cache)
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/redirect-img"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["status"] == "fetched"  # per-child inspection works
    assert link["resolved_url"] is None  # ineligible → not shared
    cached = await cache.get(
        url_fingerprint=url_fingerprint("https://example.com/redirect-img"),
        inspection_version="2026-12-24.link-evidence.1",
        now=NOW,
    )
    assert cached is None  # never cached cross-child


async def test_embedded_image_redirect_to_ineligible_not_shared() -> None:
    """An embedded webpage image that redirects to an ineligible
    destination prevents the ENTIRE link from being cached cross-child
    (conservative: any ineligible destination → child-scoped)."""
    fetcher = _FakeFetcher(
        {
            "https://example.com/page": _html(
                '<img src="/redirect.png"><p>content</p>'
            ),
            "https://example.com/redirect.png": SafeFetchResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                content=b"png",
                final_url="https://chat.whatsapp.com/InviteCode",  # ineligible
                redirect_count=1,
            ),
        }
    )
    cache = InMemoryNewsletterSharedLinkCache()
    producer, _ = _producer(fetcher, cache=cache)
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/page"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["status"] == "fetched"
    # The image's resolved URL is tracked and screened.
    image_resolved = link["images"][0].get("resolved_url")
    assert image_resolved is None  # ineligible → not shared
    # The ENTIRE link is not cached cross-child (any image failing
    # the screen blocks sharing).
    cached = await cache.get(
        url_fingerprint=url_fingerprint("https://example.com/page"),
        inspection_version="2026-12-24.link-evidence.1",
        now=NOW,
    )
    assert cached is None  # never cached


async def test_all_eligible_image_destinations_are_shared() -> None:
    """When all destinations (link + images) pass the screen, the
    inspection IS cached cross-child."""
    fetcher = _FakeFetcher(
        {
            "https://example.com/page": _html('<img src="/ok.png"><p>content</p>'),
            "https://example.com/ok.png": _png("https://example.com/ok.png"),
        }
    )
    cache = InMemoryNewsletterSharedLinkCache()
    producer, _ = _producer(fetcher, cache=cache)
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/page"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["status"] == "fetched"
    cached = await cache.get(
        url_fingerprint=url_fingerprint("https://example.com/page"),
        inspection_version="2026-12-24.link-evidence.1",
        now=NOW,
    )
    assert cached is not None  # shared (all destinations eligible)


async def test_produce_no_urls_with_document_text() -> None:
    """A message with no URLs in text but document_text with no URLs
    returns an empty payload."""
    producer, _ = _producer(_FakeFetcher())
    payload = json.loads(
        await producer.produce(
            _message("no links"),
            image_budget=_budget(),
            document_text="no urls here either",
            now=NOW,
        )
    )
    assert payload == {"version": "2026-12-24.link-evidence.1", "links": []}


async def test_producer_youtube_via_media_summarizer() -> None:
    class _Summarizer:
        async def summarize_media(self, **kwargs):
            return MediaSummary(text="video", kind="video")

        async def summarize_youtube(self, url):
            return MediaSummary(text="yt", kind="video")

    producer, _ = _producer(_FakeFetcher(), media_summarizer=_Summarizer())
    payload = json.loads(
        await producer.produce(
            _message("watch https://youtu.be/xyz"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["content_kind"] == "video"
    assert link["images"][0]["text"] == "yt"


async def test_producer_document_via_media_summarizer() -> None:
    class _Summarizer:
        async def summarize_media(self, **kwargs):
            assert kwargs["message_type"] == "document"
            return MediaSummary(text="a doc", kind="document")

        async def summarize_youtube(self, url):
            raise AssertionError("not youtube")

    producer, _ = _producer(_FakeFetcher(), media_summarizer=_Summarizer())
    payload = json.loads(
        await producer.produce(
            _message("read https://example.com/file.pdf"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["content_kind"] == "document"
    assert link["text"] == "a doc"


async def test_producer_video_without_summarizer() -> None:
    producer, _ = _producer(_FakeFetcher())
    payload = json.loads(
        await producer.produce(
            _message("watch https://cdn.example.com/v.mp4"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["content_kind"] == "video"
    assert link["images"] == []


async def test_producer_document_without_summarizer() -> None:
    producer, _ = _producer(_FakeFetcher())
    payload = json.loads(
        await producer.produce(
            _message("read https://example.com/d.pdf"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["content_kind"] == "document"
    assert link["text"] == ""


async def test_producer_audio_content_type() -> None:
    fetcher = _FakeFetcher(
        {
            "https://example.com/sound": SafeFetchResponse(
                status_code=200,
                headers={"content-type": "audio/mpeg"},
                content=b"audio",
                final_url="https://example.com/sound",
                redirect_count=0,
            )
        }
    )
    producer, _ = _producer(fetcher)
    payload = json.loads(
        await producer.produce(
            _message("listen https://example.com/sound"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["content_kind"] == "audio"


async def test_producer_unknown_content_type() -> None:
    fetcher = _FakeFetcher(
        {
            "https://example.com/bin": SafeFetchResponse(
                status_code=200,
                headers={"content-type": "application/octet-stream"},
                content=b"\x00",
                final_url="https://example.com/bin",
                redirect_count=0,
            )
        }
    )
    producer, _ = _producer(fetcher)
    payload = json.loads(
        await producer.produce(
            _message("get https://example.com/bin"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["content_kind"] == "unknown"


async def test_producer_retryable_link_failure() -> None:
    """A retryable fetch failure surfaces as LinkEvidenceIncomplete
    with the failed link in the payload."""
    from echo_v2.services.link_evidence import LinkEvidenceIncomplete

    fetcher = _FakeFetcher(
        errors={
            "https://example.com/fail": SafeFetchError("fetch failed (ConnectError)")
        }
    )
    producer, _ = _producer(fetcher)
    try:
        await producer.produce(
            _message("see https://example.com/fail"),
            image_budget=_budget(),
            now=NOW,
        )
        raise AssertionError("should have raised")
    except LinkEvidenceIncomplete as exc:
        payload = json.loads(exc.payload)
        [link] = payload["links"]
        assert link["status"] == "awaiting_retry"
        assert link["error_code"] == "fetch_failed"


async def test_producer_terminal_link_failure() -> None:
    """A terminal fetch failure (too many redirects) is recorded as
    inaccessible in the payload (no exception)."""
    fetcher = _FakeFetcher(
        errors={
            "https://example.com/loops": TooManyRedirectsError(
                "too many redirects (>5)"
            )
        }
    )
    producer, _ = _producer(fetcher)
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/loops"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["status"] == "inaccessible"
    assert link["error_code"] == "too_many_redirects"


async def test_producer_prior_evidence_reuse() -> None:
    """previous_evidence is consumed: successful inspections are
    reused without re-fetching."""
    fetcher = _FakeFetcher({"https://example.com/ok": _html("<p>ok</p>")})
    producer, _ = _producer(fetcher)
    prior = json.dumps(
        {
            "version": "2026-12-24.link-evidence.1",
            "links": [
                {
                    "index": 1,
                    "url": "https://example.com/ok",
                    "status": "fetched",
                    "content_kind": "webpage",
                    "text": "already inspected",
                }
            ],
        }
    )
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/ok"),
            image_budget=_budget(),
            previous_evidence=prior,
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["status"] == "fetched"
    assert link["text"] == "already inspected"  # reused from prior
    assert fetcher.calls == []  # never re-fetched


async def test_redirected_content_excluded_from_shared_cache() -> None:
    """Redirected content is excluded from cross-child caching entirely:
    if the inspection passed through ANY redirect (redirect_destinations
    is non-empty), the record stays child-scoped — simpler and safer
    than screening every intermediate destination."""
    # A page that redirects through one hop before landing.
    fetcher = _FakeFetcher(
        {
            "https://example.com/redirecting": SafeFetchResponse(
                status_code=200,
                headers={"content-type": "text/html"},
                content=b"<p>content</p>",
                final_url="https://example.com/final",
                redirect_count=1,
                redirect_destinations=("https://example.com/hop1",),
            )
        }
    )
    cache = InMemoryNewsletterSharedLinkCache()
    producer, _ = _producer(fetcher, cache=cache)
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/redirecting"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    # Per-child inspection works fine.
    assert link["status"] == "fetched"
    assert link["resolved_url"] == "https://example.com/final"
    # But the record is NOT shared cross-child (redirected).
    cached = await cache.get(
        url_fingerprint=url_fingerprint("https://example.com/redirecting"),
        inspection_version="2026-12-24.link-evidence.1",
        now=NOW,
    )
    assert cached is None  # redirected → never shared


@pytest.mark.parametrize(
    "content_type",
    ["image/png", "text/plain", "application/octet-stream"],
)
async def test_redirected_content_type_detected_link_not_shared(
    content_type: str,
) -> None:
    """An extensionless URL must retain redirects through MIME dispatch."""
    url = "https://example.com/resource"
    fetcher = _FakeFetcher(
        {
            url: SafeFetchResponse(
                status_code=200,
                headers={"content-type": content_type},
                content=b"content",
                final_url="https://example.com/final",
                redirect_count=2,
                redirect_destinations=(
                    "https://example.com/intermediate?token=private",
                    "https://example.com/final",
                ),
            )
        }
    )
    cache = InMemoryNewsletterSharedLinkCache()
    producer, _ = _producer(fetcher, cache=cache)
    payload = json.loads(
        await producer.produce(
            _message(f"see {url}"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["status"] == "fetched"
    cached = await cache.get(
        url_fingerprint=url_fingerprint(url),
        inspection_version="2026-12-24.link-evidence.1",
        now=NOW,
    )
    assert cached is None


async def test_non_redirected_content_is_shared() -> None:
    """Non-redirected content (no redirect_destinations) IS shared
    cross-child when all destinations pass the screen."""
    fetcher = _FakeFetcher({"https://example.com/direct": _html("<p>content</p>")})
    cache = InMemoryNewsletterSharedLinkCache()
    producer, _ = _producer(fetcher, cache=cache)
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/direct"),
            image_budget=_budget(),
            now=NOW,
        )
    )
    [link] = payload["links"]
    assert link["status"] == "fetched"
    # No redirects → eligible for sharing.
    cached = await cache.get(
        url_fingerprint=url_fingerprint("https://example.com/direct"),
        inspection_version="2026-12-24.link-evidence.1",
        now=NOW,
    )
    assert cached is not None  # shared (no redirects, all eligible)


# --- eligibility screen: full branch coverage -----------------------------


def test_eligibility_all_rejection_branches():
    """Every rejection branch in the eligibility screen."""
    # unparseable
    assert shared_cache_eligibility("not a url")[1] is not None
    # non-HTTPS
    assert shared_cache_eligibility("http://example.com/x") == (False, "non_https")
    # no host
    assert shared_cache_eligibility("https:///path") == (False, "no_host")
    # credentials
    assert shared_cache_eligibility("https://user:pass@example.com/x") == (
        False,
        "credentials",
    )
    # personal deep links (all prefixes)
    for host in (
        "wa.me",
        "api.whatsapp.com",
        "chat.whatsapp.com",
        "invite.whatsapp.com",
        "sub.wa.me",
    ):
        assert shared_cache_eligibility(f"https://{host}/x")[1] == "personal_deep_link"
    # Telegram invite tokens
    for url in (
        "https://t.me/+AbCdEfGh",
        "https://t.me/joinchat/AbCdEf",
        "https://telegram.me/+xyz",
    ):
        result = shared_cache_eligibility(url)
        assert result == (False, "invite_token"), f"{url} -> {result}"
    # sensitive query parameters
    for param in ("token", "access_token", "apikey", "key", "sig", "session", "auth"):
        result = shared_cache_eligibility(f"https://example.com/x?{param}=v")
        assert result[1] == "sensitive_query_parameter", f"{param} -> {result}"
    # high-entropy query parameter
    assert shared_cache_eligibility(
        "https://example.com/x?ref=aB3dE5fG7hI9jK1lM3nO5pQ7rS9t"
    ) == (False, "high_entropy_parameter")
    # high-entropy path segment
    assert shared_cache_eligibility(
        "https://example.com/aB3dE5fG7hI9jK1lM3nO5pQ7rS9t"
    ) == (False, "high_entropy_path")
    # eligible
    assert shared_cache_eligibility("https://example.com/page?id=1") == (True, None)


def test_high_entropy_heuristics():
    """The high-entropy value detector: base64url and hex strings."""
    from echo_v2.services.link_evidence import _looks_high_entropy

    # Too short
    assert not _looks_high_entropy("short")
    # Base64url-like, enough distinct chars
    assert _looks_high_entropy("aB3dE5fG7hI9jK1lM3nO5pQ7rS")
    # Hex-like, enough distinct chars (case-insensitive)
    assert _looks_high_entropy("a1b2c3d4e5f6a7b8c9d0e1f2a3b4")
    # Base64url but too few distinct chars
    assert not _looks_high_entropy("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    # Hex but too few distinct chars
    assert not _looks_high_entropy("111111111111111111111111111111")
    # Mixed (not pure base64url or hex)
    assert not _looks_high_entropy("not-base64-nor-hex-!@#$%^&*()")


def test_url_fingerprint_normalization():
    """URL fingerprint edge cases."""
    # Default port stripped
    assert url_fingerprint("https://example.com:443/x") == url_fingerprint(
        "https://example.com/x"
    )
    # Non-default port kept
    assert url_fingerprint("https://example.com:8443/x") != url_fingerprint(
        "https://example.com/x"
    )
    # IPv6 with brackets
    fp = url_fingerprint("https://[::1]:8443/x")
    assert isinstance(fp, str) and len(fp) == 64
    # Query order matters
    assert url_fingerprint("https://example.com/x?a=1&b=2") != url_fingerprint(
        "https://example.com/x?b=2&a=1"
    )


async def test_html_metadata_and_script_content_are_separated() -> None:
    from echo_v2.services.link_evidence import extract_html_evidence

    title, description, text, images = extract_html_evidence(
        '<meta property="og:title" content="News &amp; events">'
        '<meta name="description" content="A &lt;b&gt; preview">'
        '<meta property="og:image" content="/cover.png">'
        "<script>ignore this script</script><style>ignore this style</style>"
        '<p>Public body</p><img src="/other.png">'
    )
    assert title == "News & events"
    assert description == "A <b> preview"
    assert text == "News & events. Public body"
    assert images == ["/cover.png", "/other.png"]


async def test_corrupt_prior_payload_is_reinspected() -> None:
    url = "https://example.com/article"
    fetcher = _FakeFetcher({url: _html("<p>fresh content</p>", url)})
    producer, _ = _producer(fetcher)
    payload = json.loads(
        await producer.produce(
            _message(url),
            previous_evidence="{invalid json",
            document_text=url,
            image_budget=_budget(),
            now=NOW,
        )
    )
    assert len(payload["links"]) == 1
    assert payload["links"][0]["text"] == "fresh content"
    assert fetcher.calls == [url]


async def test_old_incomplete_cache_with_no_remaining_image_budget_defers() -> None:
    url = "https://example.com/article"
    image_url = "https://example.com/cover.png"
    cache = InMemoryNewsletterSharedLinkCache()
    await cache.put(
        NewsletterSharedLinkRecord(
            url_fingerprint=url_fingerprint(url),
            inspection_version="2026-12-24.link-evidence.1",
            success=True,
            content_kind="webpage",
            resolved_url=url,
            extracted={"text": "article"},
            planned_images=(image_url,),
            complete=False,
            fetched_at=NOW,
        )
    )
    fetcher = _FakeFetcher()
    producer, _ = _producer(fetcher, cache=cache)
    with pytest.raises(LinkBudgetDeferred) as caught:
        await producer.produce(_message(url), image_budget=_budget(0), now=NOW)
    [link] = json.loads(caught.value.payload)["links"]
    assert link["status"] == "deferred_budget"
    assert fetcher.calls == []


async def test_inspection_telemetry_is_sanitized_and_best_effort() -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    good = "https://example.com/article"
    blocked = "https://example.com/blocked"
    retry = "https://example.com/retry"
    fetcher = _FakeFetcher(
        {good: _html("<p>private fixture body</p>", good)},
        errors={
            blocked: UnsafeDestinationError("blocked"),
            retry: SafeFetchError("timeout"),
        },
    )
    recorder = AsyncMock()
    producer, _ = _producer(fetcher, pipeline_events=SimpleNamespace(record=recorder))
    with pytest.raises(MediaSummaryError):
        await producer.produce(
            _message(f"{good} {blocked} {retry}"), image_budget=_budget(), now=NOW
        )
    events = [call.args[0] for call in recorder.await_args_list]
    assert {event.status for event in events} == {"completed", "terminal", "retryable"}
    for event in events:
        assert event.event_name == "newsletter.link.inspection"
        assert event.message_id == "m1"
        assert set(event.metadata) == {
            "link_status",
            "content_kind",
            "cache_hit",
            "error_code",
        }
        assert "private fixture body" not in repr(event.metadata)
        assert "example.com" not in repr(event.metadata)

    recorder.side_effect = RuntimeError("telemetry unavailable")
    result = await producer.produce(_message(good), image_budget=_budget(), now=NOW)
    assert json.loads(result)["links"][0]["status"] == "fetched"


async def test_embedded_image_terminal_failure_keeps_visible_page_evidence() -> None:
    from echo_v2.services.safe_fetch import FetchTooLargeError

    url = "https://example.com/page"
    image = "https://example.com/cover.png"
    fetcher = _FakeFetcher(
        {url: _html('<p>page content</p><img src="/cover.png">', url)},
        errors={
            image: FetchTooLargeError(
                "image exceeds size limit", max_bytes=1000, at_least=10
            )
        },
    )
    producer, image_calls = _producer(fetcher)
    payload = json.loads(
        await producer.produce(_message(url), image_budget=_budget(), now=NOW)
    )
    [link] = payload["links"]
    assert link["status"] == "fetched"
    assert link["text"] == "page content"
    assert link["images"][0]["status"] == "unavailable"
    assert image_calls == []
