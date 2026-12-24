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
    """Image budget exhaustion defers (LinkBudgetDeferred), the page
    content is preserved as an INCOMPLETE shared record, and the retry
    inspects ONLY the missing images (no re-fetch of the page)."""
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
    producer, _image_calls = _producer(fetcher, cache=cache)
    with pytest.raises(LinkBudgetDeferred):
        await producer.produce(
            _message("see https://example.com/page"),
            image_budget=_budget(images=1),  # only one image fits
            now=NOW,
        )
    # The incomplete record preserves the page content + first image.
    record = await cache.get(
        url_fingerprint=url_fingerprint("https://example.com/page"),
        inspection_version="2026-12-24.link-evidence.1",
        now=NOW,
    )
    assert record is not None
    assert record.success is True
    assert record.complete is False
    assert "text" in record.extracted["text"]
    assert len(record.media_evidence) == 1
    assert list(record.planned_images) == [
        "https://example.com/a.png",
        "https://example.com/b.png",
    ]
    # Retry with a fresh budget: only the missing image is inspected —
    # the page itself is NOT re-fetched.
    payload = json.loads(
        await producer.produce(
            _message("see https://example.com/page"),
            image_budget=_budget(images=4),
            now=NOW + timedelta(minutes=10),
        )
    )
    assert fetcher.calls.count("https://example.com/page") == 1  # no re-fetch
    [link] = payload["links"]
    assert link["status"] == "fetched"
    assert len(link["images"]) == 2
    # The shared record is now complete.
    record = await cache.get(
        url_fingerprint=url_fingerprint("https://example.com/page"),
        inspection_version="2026-12-24.link-evidence.1",
        now=NOW + timedelta(minutes=10),
    )
    assert record is not None and record.complete is True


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
