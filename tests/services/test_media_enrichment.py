"""Tests for shared, versioned lazy media enrichment."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from echo_v2.domain.chat import Message
from echo_v2.domain.media_enrichment import EnrichmentKind, EnrichmentStatus
from echo_v2.domain.pipeline_event import PipelineEvent
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.persistence.media_enrichment import InMemoryMessageEnrichmentRepository
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.media_enrichment import MediaEnrichmentService
from echo_v2.services.media_summarizer import MediaSummary

pytestmark = pytest.mark.asyncio


class Resolver:
    async def resolve(self, message: Message) -> str:
        return "https://media.test/file"


class FailingResolver:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def resolve(self, message: Message) -> str:
        raise self._exc


class Summarizer:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0

    async def summarize_media(self, **kwargs: object) -> MediaSummary:
        self.calls += 1
        if self.fail:
            raise RuntimeError("provider unavailable")
        return MediaSummary(
            text="a threatening image", kind="image", model="test-model"
        )

    async def summarize_link(self, url: str, **kwargs: object) -> MediaSummary:
        self.calls += 1
        return MediaSummary(text="a useful page", kind="link", model="test-model")

    async def close(self) -> None:
        pass


def image(message_id: str = "message-1") -> Message:
    return Message(
        id=message_id,
        user_id="user",
        connection_id="connection",
        chat_id="chat@c.us",
        provider_message_id=message_id,
        direction=MessageDirection.INBOUND,
        sender_id="sender",
        timestamp=datetime.now(timezone.utc),
        message_type="image",
        media_reference="baileys:c1:image-1",
        media_mime_type="image/jpeg",
        media_file_name="image.jpg",
    )


def service(
    repo: InMemoryMessageEnrichmentRepository,
    summarizer: Summarizer | None = None,
    **kwargs: object,
) -> MediaEnrichmentService:
    return MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=repo,
        media_summarizer=summarizer,
        media_url_resolver=Resolver(),
        **kwargs,
    )


async def test_enrichment_is_persisted_and_reused() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = Summarizer()
    first = (await service(repo, summarizer).enrich([image()]))[0]
    second = (await service(repo, summarizer).enrich([image()]))[0]
    assert first.effective_text == second.effective_text == "a threatening image"
    assert (
        second.enrichment is not None
        and second.enrichment.status is EnrichmentStatus.COMPLETED
    )
    assert summarizer.calls == 1


async def test_failed_enrichment_is_retryable_then_terminal() -> None:
    result = (
        await service(
            InMemoryMessageEnrichmentRepository(),
            Summarizer(fail=True),
            max_attempts=1,
            retry_base_seconds=0,
        ).enrich([image()])
    )[0]
    assert (
        result.enrichment is not None
        and result.enrichment.status is EnrichmentStatus.TERMINAL
    )
    assert result.enrichment.error == "provider unavailable"


async def test_permanently_unavailable_media_is_terminal_at_first_attempt() -> None:
    """CDN-gone media (resolver 4xx / bad reference) ends terminal, not retryable."""
    from echo_v2.services.waha_media import WahaMediaUnavailableError

    repo = InMemoryMessageEnrichmentRepository()
    worker = MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=repo,
        media_summarizer=Summarizer(),
        media_url_resolver=FailingResolver(
            WahaMediaUnavailableError(
                "media no longer available on WhatsApp CDN (HTTP 403)"
            )
        ),
        max_attempts=3,
        retry_base_seconds=0,
    )
    result = (await worker.enrich([image()]))[0]
    assert result.enrichment is not None
    assert result.enrichment.status is EnrichmentStatus.TERMINAL
    assert result.enrichment.attempts == 1
    assert "no longer available" in (result.enrichment.error or "")


async def test_decrypt_failure_is_terminal() -> None:
    from echo_v2.services.waha_media import WahaMediaDecryptError

    repo = InMemoryMessageEnrichmentRepository()
    worker = MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=repo,
        media_summarizer=Summarizer(),
        media_url_resolver=FailingResolver(WahaMediaDecryptError("SHA-256 mismatch")),
        max_attempts=3,
        retry_base_seconds=0,
    )
    result = (await worker.enrich([image()]))[0]
    assert (
        result.enrichment is not None
        and result.enrichment.status is EnrichmentStatus.TERMINAL
    )


async def test_cdn_transport_error_stays_retryable() -> None:
    from echo_v2.services.waha_media import WahaMediaDownloadError

    repo = InMemoryMessageEnrichmentRepository()
    worker = MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=repo,
        media_summarizer=Summarizer(),
        media_url_resolver=FailingResolver(
            WahaMediaDownloadError("CDN returned HTTP 503")
        ),
        max_attempts=3,
        retry_base_seconds=0,
    )
    result = (await worker.enrich([image()]))[0]
    assert (
        result.enrichment is not None
        and result.enrichment.status is EnrichmentStatus.FAILED
    )


async def test_remote_media_gone_4xx_is_terminal() -> None:
    """MediaUnavailableError (the generic download path) is terminal too."""
    from echo_v2.services.transcription import MediaUnavailableError

    repo = InMemoryMessageEnrichmentRepository()
    summarizer = Summarizer()
    summarizer.summarize_media = AsyncMock(
        side_effect=MediaUnavailableError("media no longer available (HTTP 404)")
    )
    worker = service(repo, summarizer, max_attempts=3, retry_base_seconds=0)
    result = (await worker.enrich([image()]))[0]
    assert (
        result.enrichment is not None
        and result.enrichment.status is EnrichmentStatus.TERMINAL
    )


async def test_retryable_failure_can_be_reclaimed_and_completed() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = Summarizer(fail=True)
    worker = service(repo, summarizer, max_attempts=3, retry_base_seconds=0)
    first = (await worker.enrich([image("retry")]))[0]
    assert (
        first.enrichment is not None
        and first.enrichment.status is EnrichmentStatus.FAILED
    )
    summarizer.fail = False
    second = (await worker.enrich([image("retry")]))[0]
    assert second.effective_text == "a threatening image" and summarizer.calls == 2


async def test_audio_enrichment_does_not_mutate_raw_message() -> None:
    message = Message(
        **{
            **image("audio").__dict__,
            "message_type": "audio",
            "media_reference": None,
            "media_download_url": "https://media.test/a.ogg",
        }
    )
    worker = MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=InMemoryMessageEnrichmentRepository(),
        transcriber=object(),
    )
    with patch(
        "echo_v2.services.media_enrichment.handle_direct_audio_download_url",
        new=AsyncMock(return_value="spoken threat"),
    ):
        result = (await worker.enrich([message]))[0]
    assert result.effective_text == "spoken threat" and message.text is None


async def test_link_and_existing_text_paths() -> None:
    link = Message(
        id="link",
        user_id="u",
        connection_id="c",
        chat_id="chat@c.us",
        provider_message_id="link",
        direction=MessageDirection.INBOUND,
        sender_id="s",
        timestamp=datetime.now(timezone.utc),
        message_type="text",
        text="https://example.com",
    )
    result = (
        await service(InMemoryMessageEnrichmentRepository(), Summarizer()).enrich(
            [link]
        )
    )[0]
    assert result.effective_text == "https://example.com — a useful page"
    caption = Message(**{**image("caption").__dict__, "text": "existing caption"})
    plain = (
        await service(InMemoryMessageEnrichmentRepository(), Summarizer()).enrich(
            [caption]
        )
    )[0]
    assert plain.effective_text == "existing caption" and plain.enrichment is None


async def test_in_memory_claim_lease_and_terminal_behaviors() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    now = datetime.now(timezone.utc)
    first = await repo.claim(
        message_id="m", enrichment_version="v", owner="a", lease_seconds=60, now=now
    )
    assert first is not None
    assert (
        await repo.claim(
            message_id="m", enrichment_version="v", owner="b", lease_seconds=60, now=now
        )
        is None
    )
    assert not await repo.complete(
        message_id="m",
        enrichment_version="v",
        owner="b",
        kind=EnrichmentKind.MEDIA_SUMMARY,
        text="x",
        model=None,
        now=now,
    )
    assert await repo.fail(
        message_id="m",
        enrichment_version="v",
        owner="a",
        error="fatal",
        next_retry_at=None,
        terminal=True,
        now=now,
    )
    assert (
        await repo.claim(
            message_id="m", enrichment_version="v", owner="c", lease_seconds=60, now=now
        )
        is None
    )


async def test_expired_lease_and_future_retry() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    now = datetime.now(timezone.utc)
    await repo.claim(
        message_id="expired",
        enrichment_version="v",
        owner="a",
        lease_seconds=0,
        now=now,
    )
    reclaimed = await repo.claim(
        message_id="expired",
        enrichment_version="v",
        owner="b",
        lease_seconds=60,
        now=now,
    )
    assert reclaimed is not None and reclaimed.lease_owner == "b"


async def test_missing_url_provider_and_empty_result_failures() -> None:
    missing = Message(
        **{
            **image("audio-missing").__dict__,
            "message_type": "audio",
            "media_reference": None,
            "media_download_url": "url",
        }
    )
    result = (
        await MediaEnrichmentService(
            message_repo=InMemoryMessageRepository(),
            enrichment_repo=InMemoryMessageEnrichmentRepository(),
        ).enrich([missing])
    )[0]
    assert result.enrichment is not None and "transcriber" in (
        result.enrichment.error or ""
    )
    empty = Summarizer()
    empty.summarize_media = AsyncMock(
        return_value=MediaSummary(text="", kind="image", model="m")
    )
    result = (
        await service(
            InMemoryMessageEnrichmentRepository(), empty, retry_base_seconds=0
        ).enrich([image("empty")])
    )[0]
    assert result.enrichment is not None and "empty text" in (
        result.enrichment.error or ""
    )


async def test_properties_and_owner_completion() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    now = datetime.now(timezone.utc)
    claimed = await repo.claim(
        message_id="owner", enrichment_version="v", owner="a", lease_seconds=60, now=now
    )
    assert claimed is not None
    assert not await repo.fail(
        message_id="owner",
        enrichment_version="v",
        owner="b",
        error="x",
        next_retry_at=None,
        terminal=True,
        now=now,
    )
    assert await repo.complete(
        message_id="owner",
        enrichment_version="v",
        owner="a",
        kind=EnrichmentKind.MEDIA_SUMMARY,
        text="done",
        model=None,
        now=now,
    )
    result = (
        await service(InMemoryMessageEnrichmentRepository(), Summarizer()).enrich(
            [image("properties")]
        )
    )[0]
    assert result.usable_evidence and not result.incomplete


async def test_terminal_and_future_records_are_not_reprocessed() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    now = datetime.now(timezone.utc)
    await repo.claim(
        message_id="terminal",
        enrichment_version="v",
        owner="a",
        lease_seconds=60,
        now=now,
    )
    await repo.fail(
        message_id="terminal",
        enrichment_version="v",
        owner="a",
        error="fatal",
        next_retry_at=None,
        terminal=True,
        now=now,
    )
    terminal = (
        await service(repo, Summarizer(), enrichment_version="v").enrich(
            [image("terminal")]
        )
    )[0]
    assert (
        terminal.enrichment is not None
        and terminal.enrichment.status is EnrichmentStatus.TERMINAL
    )
    await repo.claim(
        message_id="future",
        enrichment_version="v",
        owner="a",
        lease_seconds=60,
        now=now,
    )
    retry_at = now + timedelta(hours=1)
    await repo.fail(
        message_id="future",
        enrichment_version="v",
        owner="a",
        error="wait",
        next_retry_at=retry_at,
        terminal=False,
        now=now,
    )
    future = (
        await service(repo, Summarizer(), enrichment_version="v").enrich(
            [image("future")]
        )
    )[0]
    assert future.enrichment is not None and future.enrichment.next_retry_at == retry_at


async def test_resolver_without_url_is_recorded_as_failure() -> None:
    class EmptyResolver:
        async def resolve(self, message: Message) -> str | None:
            return None

    result = (
        await MediaEnrichmentService(
            message_repo=InMemoryMessageRepository(),
            enrichment_repo=InMemoryMessageEnrichmentRepository(),
            media_summarizer=Summarizer(),
            media_url_resolver=EmptyResolver(),
            retry_base_seconds=0,
        ).enrich([image("empty-url")])
    )[0]
    assert result.enrichment is not None and "download URL" in (
        result.enrichment.error or ""
    )


async def test_service_returns_existing_claim_without_duplicate_provider_call() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    now = datetime.now(timezone.utc)
    await repo.claim(
        message_id="claimed",
        enrichment_version="v",
        owner="other",
        lease_seconds=60,
        now=now,
    )
    result = (
        await service(repo, Summarizer(), enrichment_version="v").enrich(
            [image("claimed")]
        )
    )[0]
    assert result.effective_text == ""
    assert result.enrichment is not None
    assert result.enrichment.lease_owner == "other"


async def test_resolver_returning_no_url_fails_cleanly() -> None:
    class EmptyResolver:
        async def resolve(self, message: Message) -> str | None:
            return None

    result = (
        await MediaEnrichmentService(
            message_repo=InMemoryMessageRepository(),
            enrichment_repo=InMemoryMessageEnrichmentRepository(),
            media_summarizer=Summarizer(),
            media_url_resolver=EmptyResolver(),
            retry_base_seconds=0,
        ).enrich([image("no-url")])
    )[0]
    assert result.enrichment is not None
    assert "download URL" in (result.enrichment.error or "")


async def test_lost_enrichment_lease_does_not_use_uncommitted_text() -> None:
    class LostCommitRepository(InMemoryMessageEnrichmentRepository):
        async def complete(self, **kwargs: object) -> bool:
            return False

    repo = LostCommitRepository()
    result = (await service(repo, Summarizer()).enrich([image("lost")]))[0]
    assert result.effective_text == ""
    assert result.enrichment is not None


async def test_media_reference_without_resolver_is_recorded() -> None:
    result = (
        await MediaEnrichmentService(
            message_repo=InMemoryMessageRepository(),
            enrichment_repo=InMemoryMessageEnrichmentRepository(),
            media_summarizer=Summarizer(),
            retry_base_seconds=0,
        ).enrich([image("no-resolver")])
    )[0]
    assert result.enrichment is not None
    assert "resolver" in (result.enrichment.error or "")


async def test_producer_validation() -> None:
    worker = MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=InMemoryMessageEnrichmentRepository(),
    )
    with pytest.raises(RuntimeError, match="transcriber"):
        await worker._produce(image(), EnrichmentKind.TRANSCRIPTION)
    with pytest.raises(RuntimeError, match="summarizer"):
        await worker._produce(image(), EnrichmentKind.MEDIA_SUMMARY)
    worker = service(InMemoryMessageEnrichmentRepository(), Summarizer())
    with pytest.raises(RuntimeError, match="no URL"):
        await worker._produce(image(), EnrichmentKind.LINK_SUMMARY)


# --- Video enrichment tests --------------------------------------------------


def video(message_id: str = "video-1", caption: str | None = None) -> Message:
    msg = Message(
        id=message_id,
        user_id="user",
        connection_id="connection",
        chat_id="chat@c.us",
        provider_message_id=message_id,
        direction=MessageDirection.INBOUND,
        sender_id="sender",
        timestamp=datetime.now(timezone.utc),
        message_type="video",
        media_reference="baileys:c1:video-1",
        media_mime_type="video/mp4",
        media_file_name="video.mp4",
    )
    if caption is not None:
        msg = Message(**{**msg.__dict__, "text": caption})
    return msg


class VideoSummarizer:
    """Summarizer that returns a video description, optionally with caption."""

    def __init__(self, *, fail_with: type[Exception] | None = None) -> None:
        self.fail_with = fail_with
        self.calls = 0

    async def summarize_media(self, **kwargs: object) -> MediaSummary:
        self.calls += 1
        if self.fail_with is not None:
            raise self.fail_with("video too large")
        caption = kwargs.get("caption")
        text = "ילד משחק בפארק עם כלב"
        if caption:
            text = f"{caption} | {text}"
        return MediaSummary(text=text, kind="video", model="gemini-3.5-flash-lite")

    async def summarize_link(self, url: str, **kwargs: object) -> MediaSummary:
        self.calls += 1
        return MediaSummary(text="a page", kind="link", model="test-model")

    async def close(self) -> None:
        pass


async def test_video_without_caption_is_enriched() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = VideoSummarizer()
    result = (await service(repo, summarizer).enrich([video()]))[0]
    assert result.enrichment is not None
    assert result.enrichment.status is EnrichmentStatus.COMPLETED
    assert result.enrichment.kind is EnrichmentKind.MEDIA_SUMMARY
    assert "ילד" in result.effective_text


async def test_video_with_caption_is_enriched() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = VideoSummarizer()
    result = (
        await service(repo, summarizer).enrich([video("vid-cap", caption="תראה")])
    )[0]
    assert result.enrichment is not None
    assert result.enrichment.status is EnrichmentStatus.COMPLETED
    # Caption should be preserved alongside the Gemini description.
    assert "תראה" in result.effective_text
    assert "ילד" in result.effective_text
    assert "|" in result.effective_text


async def test_video_too_large_is_terminal_immediately() -> None:
    from echo_v2.services.gemini_video_summarizer import VideoTooLargeError

    repo = InMemoryMessageEnrichmentRepository()
    summarizer = VideoSummarizer(fail_with=VideoTooLargeError)
    # max_attempts=3, but VideoTooLargeError should be terminal on the first attempt.
    result = (
        await service(
            repo,
            summarizer,
            max_attempts=3,
            retry_base_seconds=0,
        ).enrich([video("too-large")])
    )[0]
    assert result.enrichment is not None
    assert result.enrichment.status is EnrichmentStatus.TERMINAL
    assert "too large" in (result.enrichment.error or "")
    assert summarizer.calls == 1


async def test_video_transient_error_is_retryable() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = VideoSummarizer(fail_with=RuntimeError)
    result = (
        await service(
            repo,
            summarizer,
            max_attempts=3,
            retry_base_seconds=0,
        ).enrich([video("transient")])
    )[0]
    assert result.enrichment is not None
    assert result.enrichment.status is EnrichmentStatus.FAILED
    assert summarizer.calls == 1


async def test_video_without_media_reference_or_url_is_terminal_immediately() -> None:
    """A video with no media_reference and no media_download_url is fundamentally
    unavailable — the connector did not provide a mediaKey. It should be marked
    terminal on the first attempt instead of burning 3 retries in ~75ms."""
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = VideoSummarizer()
    # Video with no media_reference and no media_download_url, but with a caption.
    msg = Message(
        id="no-ref",
        user_id="user",
        connection_id="connection",
        chat_id="chat@c.us",
        provider_message_id="no-ref",
        direction=MessageDirection.INBOUND,
        sender_id="sender",
        timestamp=datetime.now(timezone.utc),
        message_type="video",
        text="a caption",
        media_mime_type="video/mp4",
    )
    result = (
        await service(
            repo,
            summarizer,
            max_attempts=3,
            retry_base_seconds=0,
        ).enrich([msg])
    )[0]
    assert result.enrichment is not None
    assert result.enrichment.status is EnrichmentStatus.TERMINAL
    assert "unavailable" in (result.enrichment.error or "")
    # The summarizer should never be called — we fail before reaching _produce.
    assert summarizer.calls == 0
    # The caption text should still be available as effective_text.
    assert result.effective_text == "a caption"


async def test_video_uses_separate_enrichment_version() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = VideoSummarizer()
    svc = MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=repo,
        media_summarizer=summarizer,
        media_url_resolver=Resolver(),
        enrichment_version="2026-10-17.1",
        video_enrichment_version="2026-10-23.video.1",
        retry_base_seconds=0,
    )
    result = (await svc.enrich([video("versioned")]))[0]
    assert result.enrichment is not None
    assert result.enrichment.enrichment_version == "2026-10-23.video.1"


async def test_image_uses_shared_version_when_video_version_set() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = Summarizer()
    svc = MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=repo,
        media_summarizer=summarizer,
        media_url_resolver=Resolver(),
        enrichment_version="2026-10-17.1",
        video_enrichment_version="2026-10-23.video.1",
        retry_base_seconds=0,
    )
    result = (await svc.enrich([image("img-versioned")]))[0]
    assert result.enrichment is not None
    assert result.enrichment.enrichment_version == "2026-10-17.1"


# --- Signed URL refresh tests -----------------------------------------------


class CountingResolver:
    """Resolver that records every call and returns a fresh URL each time."""

    def __init__(self) -> None:
        self.calls: list[Message] = []

    async def resolve(self, message: Message) -> str:
        self.calls.append(message)
        return f"https://media.test/fresh/{len(self.calls)}"


def image_with_stale_url(message_id: str = "stale-1") -> Message:
    """An image message that already has a (potentially expired) download URL."""
    return Message(
        id=message_id,
        user_id="user",
        connection_id="connection",
        chat_id="chat@c.us",
        provider_message_id=message_id,
        direction=MessageDirection.INBOUND,
        sender_id="sender",
        timestamp=datetime.now(timezone.utc),
        message_type="image",
        media_reference="baileys:c1:image-1",
        media_mime_type="image/jpeg",
        media_file_name="image.jpg",
        media_download_url="https://media.test/expired",
    )


async def test_expired_media_url_is_refreshed_on_retry() -> None:
    """Even when a message has a pre-existing (expired) download URL, the
    resolver is called on every enrichment attempt so a fresh signed URL is
    used — expired URLs no longer prematurely exhaust enrichment retries."""
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = Summarizer(fail=True)
    resolver = CountingResolver()
    svc = MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=repo,
        media_summarizer=summarizer,
        media_url_resolver=resolver,
        max_attempts=3,
        retry_base_seconds=0,
    )
    first = (await svc.enrich([image_with_stale_url("stale-1")]))[0]
    assert (
        first.enrichment is not None
        and first.enrichment.status is EnrichmentStatus.FAILED
    )
    assert len(resolver.calls) == 1

    # Second attempt should also call the resolver (not reuse the stale URL).
    summarizer.fail = False
    second = (await svc.enrich([image_with_stale_url("stale-1")]))[0]
    assert second.effective_text == "a threatening image"
    assert len(resolver.calls) == 2


async def test_resolver_always_called_when_media_reference_present() -> None:
    """Regression guard: even when media_download_url is pre-set, the resolver
    is invoked — the guard was changed from 'no url' to 'media_reference present'."""
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = Summarizer()
    resolver = CountingResolver()
    svc = MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=repo,
        media_summarizer=summarizer,
        media_url_resolver=resolver,
        retry_base_seconds=0,
    )
    result = (await svc.enrich([image_with_stale_url("pre-set")]))[0]
    assert (
        result.enrichment is not None
        and result.enrichment.status is EnrichmentStatus.COMPLETED
    )
    assert len(resolver.calls) == 1


# --- Video link enrichment tests --------------------------------------------


class RecordingPipelineEventRepository:
    """PipelineEventRepository that records all events in memory."""

    def __init__(self) -> None:
        self.events: list[PipelineEvent] = []

    async def record(self, event: PipelineEvent) -> None:
        self.events.append(event)


class VideoLinkSummarizer:
    """Summarizer that supports summarize_media (direct video) and summarize_youtube."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.media_calls = 0
        self.youtube_calls = 0

    async def summarize_media(self, **kwargs: object) -> MediaSummary:
        self.media_calls += 1
        if self.fail:
            raise RuntimeError("provider unavailable")
        return MediaSummary(
            text="ילד משחק בפארק", kind="video", model="gemini-3.5-flash-lite"
        )

    async def summarize_youtube(self, url: str) -> MediaSummary:
        self.youtube_calls += 1
        if self.fail:
            raise RuntimeError("provider unavailable")
        return MediaSummary(
            text="סרטון יוטיוב", kind="video", model="gemini-3.5-flash-lite"
        )

    async def summarize_link(self, url: str, **kwargs: object) -> MediaSummary:
        return MediaSummary(text="a page", kind="link", model="test-model")

    async def close(self) -> None:
        pass


def mp4_link(message_id: str = "mp4-1") -> Message:
    return Message(
        id=message_id,
        user_id="user",
        connection_id="connection",
        chat_id="chat@c.us",
        provider_message_id=message_id,
        direction=MessageDirection.INBOUND,
        sender_id="sender",
        timestamp=datetime.now(timezone.utc),
        message_type="text",
        text="https://cdn.example.com/video.mp4",
    )


def youtube_link(message_id: str = "yt-1") -> Message:
    return Message(
        id=message_id,
        user_id="user",
        connection_id="connection",
        chat_id="chat@c.us",
        provider_message_id=message_id,
        direction=MessageDirection.INBOUND,
        sender_id="sender",
        timestamp=datetime.now(timezone.utc),
        message_type="text",
        text="https://www.youtube.com/watch?v=abc123",
    )


def vlink_service(
    repo: InMemoryMessageEnrichmentRepository,
    summarizer: VideoLinkSummarizer,
    *,
    pipeline_events: RecordingPipelineEventRepository | None = None,
    **kwargs: object,
) -> MediaEnrichmentService:
    return MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=repo,
        media_summarizer=summarizer,
        video_link_enabled=True,
        pipeline_events=pipeline_events,
        retry_base_seconds=0,
        **kwargs,
    )


async def test_mp4_link_routes_to_video_link_summary() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = VideoLinkSummarizer()
    result = (await vlink_service(repo, summarizer).enrich([mp4_link()]))[0]
    assert result.enrichment is not None
    assert result.enrichment.status is EnrichmentStatus.COMPLETED
    assert result.enrichment.kind is EnrichmentKind.VIDEO_LINK_SUMMARY
    assert summarizer.media_calls == 1
    assert summarizer.youtube_calls == 0
    assert "video.mp4" in result.effective_text
    assert "ילד" in result.effective_text


async def test_youtube_link_routes_to_video_link_summary() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = VideoLinkSummarizer()
    result = (await vlink_service(repo, summarizer).enrich([youtube_link()]))[0]
    assert result.enrichment is not None
    assert result.enrichment.status is EnrichmentStatus.COMPLETED
    assert result.enrichment.kind is EnrichmentKind.VIDEO_LINK_SUMMARY
    assert summarizer.media_calls == 0
    assert summarizer.youtube_calls == 1
    assert "youtube.com" in result.effective_text
    assert "יוטיוב" in result.effective_text


async def test_video_link_disabled_falls_through_to_link_summary() -> None:
    """When video_link_enabled=False, a video URL uses LINK_SUMMARY (existing behavior)."""
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = VideoLinkSummarizer()
    svc = MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=repo,
        media_summarizer=summarizer,
        video_link_enabled=False,
        retry_base_seconds=0,
    )
    result = (await svc.enrich([mp4_link()]))[0]
    assert result.enrichment is not None
    assert result.enrichment.kind is EnrichmentKind.LINK_SUMMARY
    # summarize_link is called, not summarize_media
    assert summarizer.media_calls == 0


async def test_video_link_uses_separate_enrichment_version() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = VideoLinkSummarizer()
    svc = MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=repo,
        media_summarizer=summarizer,
        video_link_enabled=True,
        enrichment_version="2026-10-17.1",
        video_link_enrichment_version="2026-10-24.video_link.1",
        retry_base_seconds=0,
    )
    result = (await svc.enrich([youtube_link()]))[0]
    assert result.enrichment is not None
    assert result.enrichment.enrichment_version == "2026-10-24.video_link.1"


async def test_video_link_success_event_has_url_kind() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = VideoLinkSummarizer()
    events = RecordingPipelineEventRepository()
    svc = vlink_service(repo, summarizer, pipeline_events=events)
    await svc.enrich([youtube_link()])
    completed = [
        e for e in events.events if e.event_name == "media.enrichment.completed"
    ]
    assert len(completed) == 1
    assert completed[0].metadata.get("url_kind") == "youtube"


async def test_video_link_failure_event_has_url_kind() -> None:
    """url_kind is classified before _produce, so failure events carry it too."""
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = VideoLinkSummarizer(fail=True)
    events = RecordingPipelineEventRepository()
    svc = vlink_service(repo, summarizer, pipeline_events=events, max_attempts=1)
    await svc.enrich([youtube_link()])
    failed = [e for e in events.events if e.event_name == "media.enrichment.failed"]
    assert len(failed) == 1
    assert failed[0].metadata.get("url_kind") == "youtube"


async def test_video_link_mp4_failure_event_has_url_kind() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = VideoLinkSummarizer(fail=True)
    events = RecordingPipelineEventRepository()
    svc = vlink_service(repo, summarizer, pipeline_events=events, max_attempts=1)
    await svc.enrich([mp4_link()])
    failed = [e for e in events.events if e.event_name == "media.enrichment.failed"]
    assert len(failed) == 1
    assert failed[0].metadata.get("url_kind") == "direct_video"


async def test_video_link_transient_failure_is_retryable() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = VideoLinkSummarizer(fail=True)
    result = (
        await vlink_service(repo, summarizer, max_attempts=3).enrich([youtube_link()])
    )[0]
    assert result.enrichment is not None
    assert result.enrichment.status is EnrichmentStatus.FAILED
    assert summarizer.youtube_calls == 1


async def test_video_link_previously_link_summary_reanalyzed_under_new_version() -> (
    None
):
    """A YouTube URL previously enriched as LINK_SUMMARY (shared version) is
    reanalyzed as VIDEO_LINK_SUMMARY under the new version — the old row is
    not consulted."""
    repo = InMemoryMessageEnrichmentRepository()
    # First, enrich as LINK_SUMMARY with video_link disabled (shared version).
    summarizer = VideoLinkSummarizer()
    svc_old = MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=repo,
        media_summarizer=summarizer,
        video_link_enabled=False,
        enrichment_version="2026-10-17.1",
        retry_base_seconds=0,
    )
    result_old = (await svc_old.enrich([youtube_link("yt-existing")]))[0]
    assert result_old.enrichment is not None
    assert result_old.enrichment.kind is EnrichmentKind.LINK_SUMMARY
    # Now enable video link with a distinct version — should reanalyze.
    svc_new = MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=repo,
        media_summarizer=summarizer,
        video_link_enabled=True,
        enrichment_version="2026-10-17.1",
        video_link_enrichment_version="2026-10-24.video_link.1",
        retry_base_seconds=0,
    )
    result_new = (await svc_new.enrich([youtube_link("yt-existing")]))[0]
    assert result_new.enrichment is not None
    assert result_new.enrichment.kind is EnrichmentKind.VIDEO_LINK_SUMMARY
    assert result_new.enrichment.enrichment_version == "2026-10-24.video_link.1"
    assert "יוטיוב" in result_new.effective_text


# --- derived-text pseudonymization boundary (Phase 2C) -----------------------


class PseudonymizingTransform:
    """A stand-in DerivedTextTransform: appends a marker."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, message: Message, text: str) -> str:
        self.calls.append(text)
        return f"[P]{text}"


class RefusingTransform:
    async def __call__(self, message: Message, text: str) -> str:
        from echo_v2.services.waha_stable_ingestion import (
            GuardDerivedTextPseudonymizationError,
        )

        raise GuardDerivedTextPseudonymizationError("review_required")


async def test_derived_text_transform_applied_before_persistence() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = Summarizer()
    transform = PseudonymizingTransform()
    result = (
        await service(
            repo,
            summarizer,
            derived_text_transform=transform,
        ).enrich([image()])
    )[0]
    # The transform saw the raw derived text and the DURABLE enrichment
    # carries the transformed text only.
    assert transform.calls == ["a threatening image"]
    assert result.effective_text == "[P]a threatening image"
    assert repo.records[("message-1", "2026-10-17.1")].text == "[P]a threatening image"


async def test_derived_text_refusal_never_persists_raw_text() -> None:
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = Summarizer()
    result = (
        await service(
            repo,
            summarizer,
            derived_text_transform=RefusingTransform(),
        ).enrich([image()])
    )[0]
    # The refusal takes the enrichment failure path (retryable, sanitized
    # error): nothing is persisted — never the raw derived text.
    record = repo.records[("message-1", "2026-10-17.1")]
    assert record.text is None
    assert record.status is EnrichmentStatus.FAILED
    assert result.effective_text == ""
    assert "review_required" in (record.error or "")


class ExhaustedModelUnusableTransform:
    """Fails every attempt with a model-unusable code and exposes the
    deterministic fallback (the real DerivedTextPseudonymizer's
    ``fallback_text`` contract)."""

    def __init__(self, code: str = "provider_error") -> None:
        self.code = code
        self.calls = 0

    def fallback_text(self, text: str) -> str:
        return f"[FB]{text}"

    async def __call__(self, message: Message, text: str) -> str:
        self.calls += 1
        from echo_v2.services.waha_stable_ingestion import (
            GuardDerivedTextPseudonymizationError,
        )

        raise GuardDerivedTextPseudonymizationError(self.code)


async def test_derived_text_model_unusable_falls_back_after_bounded_retries() -> None:
    """Phase 2E partial policy point 5, applied to media-derived text:
    after the enrichment pipeline's bounded retries exhaust with a
    MODEL-UNUSABLE code, the derived text persists through the
    deterministic-identifier-only fallback — the alert keeps the
    transcript/summary content instead of losing it."""
    repo = InMemoryMessageEnrichmentRepository()
    transform = ExhaustedModelUnusableTransform()
    worker = service(
        repo,
        Summarizer(),
        derived_text_transform=transform,
        max_attempts=2,
        retry_base_seconds=0,
    )
    first = (await worker.enrich([image()]))[0]
    # Attempt 1 of 2: retryable failure — nothing persisted, never the
    # raw derived text.
    record = repo.records[("message-1", "2026-10-17.1")]
    assert record.status is EnrichmentStatus.FAILED
    assert record.text is None
    assert first.effective_text == ""
    # Attempt 2 (the budget's last): the deterministic fallback
    # persists the technically-redacted text.
    second = (await worker.enrich([image()]))[0]
    record = repo.records[("message-1", "2026-10-17.1")]
    assert record.status is EnrichmentStatus.COMPLETED
    assert record.text == "[FB]a threatening image"
    assert second.effective_text == "[FB]a threatening image"
    assert transform.calls == 2


async def test_derived_text_output_contract_codes_fall_back_after_bounded_retries() -> (
    None
):
    """The same Phase 2E policy applies to media-derived text: the
    service's post-run output-contract refusals
    (``immutable_context_violation`` / ``output_contract_violation``)
    are model-unusable — after the enrichment budget exhausts, the
    derived text persists through the deterministic-identifier-only
    fallback instead of being dropped, while a registry-integrity
    code stays fail-closed (never persisted without the boundary)."""
    for code in ("immutable_context_violation", "output_contract_violation"):
        repo = InMemoryMessageEnrichmentRepository()
        transform = ExhaustedModelUnusableTransform(code=code)
        worker = service(
            repo,
            Summarizer(),
            derived_text_transform=transform,
            max_attempts=2,
            retry_base_seconds=0,
        )
        first = (await worker.enrich([image()]))[0]
        record = repo.records[("message-1", "2026-10-17.1")]
        assert record.status is EnrichmentStatus.FAILED
        assert record.text is None
        assert first.effective_text == ""
        second = (await worker.enrich([image()]))[0]
        record = repo.records[("message-1", "2026-10-17.1")]
        assert record.status is EnrichmentStatus.COMPLETED
        assert record.text == "[FB]a threatening image"
        assert second.effective_text == "[FB]a threatening image"
        assert transform.calls == 2

    # Non-eligible (registry integrity): fail-closed even at budget
    # exhaustion — the derived text is dropped, never persisted.
    repo = InMemoryMessageEnrichmentRepository()
    transform = ExhaustedModelUnusableTransform(code="registry_conflict")
    worker = service(
        repo,
        Summarizer(),
        derived_text_transform=transform,
        max_attempts=1,
        retry_base_seconds=0,
    )
    result = (await worker.enrich([image()]))[0]
    record = repo.records[("message-1", "2026-10-17.1")]
    assert record.status is EnrichmentStatus.TERMINAL
    assert record.text is None
    assert result.effective_text == ""
    assert "registry_conflict" in (record.error or "")


async def test_derived_text_technical_code_stays_fail_closed() -> None:
    """Non-eligible codes (technical privacy, environment) NEVER fall
    back: even at retry exhaustion the derived text is dropped rather
    than persisted without the boundary."""
    repo = InMemoryMessageEnrichmentRepository()
    transform = ExhaustedModelUnusableTransform(code="child_name_missing")
    worker = service(
        repo,
        Summarizer(),
        derived_text_transform=transform,
        max_attempts=1,
        retry_base_seconds=0,
    )
    result = (await worker.enrich([image()]))[0]
    record = repo.records[("message-1", "2026-10-17.1")]
    assert record.status is EnrichmentStatus.TERMINAL
    assert record.text is None
    assert result.effective_text == ""
    assert "child_name_missing" in (record.error or "")


# --- LINK_EVIDENCE target (multi-link, budget deferral) ----------------------


class _StubProducer:
    def __init__(self, *, fail: Exception | None = None) -> None:
        self.calls: list = []
        self.fail = fail

    async def produce(
        self,
        message,
        *,
        image_budget=None,
        document_text=None,
        previous_evidence=None,
        now=None,
    ):

        self.calls.append(message.id)
        if self.fail is not None:
            raise self.fail
        return '{"version": "v", "links": []}'


def _msg(message_id: str, *, text: str | None = None) -> Message:
    return Message(
        id=message_id,
        user_id="user",
        connection_id="connection",
        chat_id="chat@c.us",
        provider_message_id=message_id,
        direction=MessageDirection.INBOUND,
        sender_id="sender",
        timestamp=datetime.now(timezone.utc),
        message_type="text",
        text=text if text is not None else message_id,
    )


def _link_service(producer, **kwargs):
    return MediaEnrichmentService(
        message_repo=None,  # type: ignore[arg-type]
        enrichment_repo=InMemoryMessageEnrichmentRepository(),
        link_evidence_producer=producer,
        link_evidence_version="link-v1",
        **kwargs,
    )


async def test_link_evidence_row_completes_and_is_cached():
    producer = _StubProducer()
    service = _link_service(producer)
    message = _msg("m1", text="see https://example.com/a")
    [result] = await service.enrich([message])
    assert result.link_evidence is not None
    assert result.link_evidence.status is EnrichmentStatus.COMPLETED
    assert result.link_evidence.kind is EnrichmentKind.LINK_EVIDENCE
    assert json.loads(result.link_evidence.text) == {"version": "v", "links": []}
    # Second enrichment: cache hit, no new producer call.
    [again] = await service.enrich([message])
    assert again.link_evidence.status is EnrichmentStatus.COMPLETED
    assert producer.calls == ["m1"]


async def test_budget_deferral_consumes_no_failed_attempt():
    from echo_v2.services.link_evidence import LinkBudgetDeferred

    producer = _StubProducer(fail=LinkBudgetDeferred("budget"))
    service = _link_service(producer, retry_base_seconds=600)
    message = _msg("m1", text="see https://example.com/a")
    [result] = await service.enrich([message])
    assert result.link_evidence is not None
    assert result.link_evidence.status is EnrichmentStatus.PENDING
    assert result.link_evidence.error == "budget_deferred"
    # No attempt consumed: repeated deferrals never exhaust the ladder.
    for _ in range(5):
        [result] = await service.enrich([message])
        assert result.link_evidence.attempts == 0


async def test_link_budget_gate_skips_before_claiming():
    producer = _StubProducer()
    service = _link_service(producer, link_budget_per_batch=1)
    first = _msg("m1", text="see https://example.com/a")
    second = _msg("m2", text="see https://example.com/b")
    results = await service.enrich([first, second])
    # Only the first message's link work ran; the second stayed
    # untouched (no row, no attempt — eligible again next batch).
    assert producer.calls == ["m1"]
    assert results[0].link_evidence is not None
    assert results[1].link_evidence is None


async def test_retryable_link_failure_uses_the_failure_ladder():
    from echo_v2.services.media_summarizer import MediaSummaryError

    producer = _StubProducer(fail=MediaSummaryError("link fetch failed"))
    service = _link_service(producer, max_attempts=2, retry_base_seconds=60)
    message = _msg("m1", text="see https://example.com/a")
    [result] = await service.enrich([message])
    assert result.link_evidence.status is EnrichmentStatus.FAILED
    assert result.link_evidence.attempts == 1
    assert result.link_evidence.next_retry_at is not None
    # Before the backoff elapses the row defers (no new attempt).
    [result] = await service.enrich([message])
    assert result.link_evidence.status is EnrichmentStatus.FAILED
    assert result.link_evidence.attempts == 1
    assert producer.calls == ["m1"]  # not re-submitted before due


async def test_no_urls_no_link_row_and_link_summary_skipped():
    producer = _StubProducer()
    service = _link_service(producer)
    plain = _msg("m1", text="no links here")
    linky = _msg("m2", text="check https://example.com/x")
    results = await service.enrich([plain, linky])
    assert results[0].link_evidence is None  # no URLs -> no link target
    assert results[1].link_evidence is not None
    # With the producer configured, text-with-URL messages never target
    # the first-URL LINK_SUMMARY (the structured row replaces it).
    assert results[1].enrichment is None


async def test_partial_link_evidence_is_persisted_per_message():
    """One failed link must not make successfully inspected links
    unavailable: the partial payload (successful inspections, including
    URLs ineligible for cross-child sharing) persists on the message's
    own row while the retryable gap keeps the failure ladder running."""
    from echo_v2.services.link_evidence import LinkEvidenceIncomplete

    class _PartialProducer:
        def __init__(self) -> None:
            self.calls = 0

        async def produce(
            self,
            message,
            *,
            image_budget=None,
            document_text=None,
            previous_evidence=None,
            now=None,
        ):
            self.calls += 1
            raise LinkEvidenceIncomplete(
                "link evidence incomplete: 1 of 2 links awaiting retry",
                payload=json.dumps(
                    {
                        "version": "v",
                        "links": [
                            {
                                "index": 1,
                                "url": "https://example.com/ok",
                                "status": "fetched",
                                "content_kind": "webpage",
                                "text": "successful inspection",
                            },
                            {
                                "index": 2,
                                "url": "https://chat.whatsapp.com/Invite",
                                "status": "awaiting_retry",
                                "error_code": "fetch_failed",
                            },
                        ],
                    }
                ),
            )

    producer = _PartialProducer()
    service = _link_service(producer, retry_base_seconds=600)
    message = _msg(
        "m1", text="a https://example.com/ok b https://chat.whatsapp.com/Invite"
    )
    [result] = await service.enrich([message])
    assert result.link_evidence is not None
    assert result.link_evidence.status is EnrichmentStatus.FAILED
    # The partial payload survives on the row (source of truth).
    payload = json.loads(result.link_evidence.text or "{}")
    assert payload["links"][0]["status"] == "fetched"
    assert payload["links"][1]["status"] == "awaiting_retry"

    # The processor derives per-link state from the preserved payload:
    from echo_v2.services.guard_newsletter_v2 import link_records_from_enrichment

    records = link_records_from_enrichment(message, result.link_evidence)
    assert [r.status.value for r in records] == ["fetched", "awaiting_retry"]
    assert records[0].extracted.text == "successful inspection"
    # The retry ladder still runs (bounded), with the payload preserved.
    [again] = await service.enrich([message])
    assert again.link_evidence is not None
    assert again.link_evidence.text is not None
    assert producer.calls == 1  # backoff not due yet


async def test_exhausted_retries_preserve_successful_inspections():
    """When retry attempts are exhausted (TERMINAL), the successful
    inspections from the partial payload are never discarded — the
    analyzer still sees them; only the failed links are terminally
    inaccessible."""
    from echo_v2.services.link_evidence import LinkEvidenceIncomplete

    class _AlwaysIncompleteProducer:
        def __init__(self) -> None:
            self.calls = 0

        async def produce(
            self,
            message,
            *,
            image_budget=None,
            document_text=None,
            previous_evidence=None,
            now=None,
        ):
            self.calls += 1
            raise LinkEvidenceIncomplete(
                "link evidence incomplete: 1 of 2 links awaiting retry",
                payload=json.dumps(
                    {
                        "version": "v",
                        "links": [
                            {
                                "index": 1,
                                "url": "https://example.com/success",
                                "status": "fetched",
                                "content_kind": "webpage",
                                "text": "successful content preserved",
                            },
                            {
                                "index": 2,
                                "url": "https://example.com/fail",
                                "status": "awaiting_retry",
                                "error_code": "fetch_failed",
                            },
                        ],
                    }
                ),
            )

    producer = _AlwaysIncompleteProducer()
    service = _link_service(producer, max_attempts=1, retry_base_seconds=60)
    message = _msg(
        "m1", text="a https://example.com/success b https://example.com/fail"
    )
    [result] = await service.enrich([message])
    assert result.link_evidence is not None
    assert result.link_evidence.status is EnrichmentStatus.TERMINAL  # exhausted
    # The partial payload is STILL there (never discarded).
    assert result.link_evidence.text is not None
    payload = json.loads(result.link_evidence.text)
    assert payload["links"][0]["status"] == "fetched"  # success preserved
    assert payload["links"][1]["status"] == "awaiting_retry"  # gap recorded

    # The processor reads the preserved partial evidence:
    from echo_v2.services.guard_newsletter_v2 import link_records_from_enrichment

    records = link_records_from_enrichment(message, result.link_evidence)
    # The exhausted gap is terminally inaccessible (correct — never a
    # negative), while the successful inspection is preserved.
    assert [r.status.value for r in records] == ["fetched", "inaccessible"]
    assert records[0].extracted.text == "successful content preserved"


async def test_document_content_urls_are_inspected():
    """URLs inside document content are also inspected: the document
    summary text is passed to the link producer for URL extraction."""

    class _DocAwareProducer:
        def __init__(self) -> None:
            self.document_texts: list[str | None] = []

        async def produce(
            self,
            message,
            *,
            image_budget=None,
            document_text=None,
            previous_evidence=None,
            now=None,
        ):
            self.document_texts.append(document_text)
            return json.dumps({"version": "v", "links": []})

    from echo_v2.domain.media_enrichment import EnrichmentStatus

    producer = _DocAwareProducer()
    service = MediaEnrichmentService(
        message_repo=None,  # type: ignore[arg-type]
        enrichment_repo=InMemoryMessageEnrichmentRepository(),
        enrichment_version="doc-v1",
        link_evidence_producer=producer,
        link_evidence_version="link-v1",
    )
    # A document message (no caption — the document content carries
    # the URL).
    message = Message(
        id="m1",
        user_id="user",
        connection_id="connection",
        chat_id="chat@c.us",
        provider_message_id="m1",
        direction=MessageDirection.INBOUND,
        sender_id="sender",
        timestamp=datetime.now(timezone.utc),
        message_type="document",
        text=None,
        media_reference=None,
        media_download_url=None,
        media_mime_type="application/pdf",
        media_file_name="doc.pdf",
    )
    # The document's completed enrichment text (the primary target
    # result) — passed to the link target for URL extraction.
    document_text = "doc content with https://example.com/from-doc"
    from echo_v2.services.media_enrichment import _LinkBudget, _OptionalImageBudget

    link_row = await service._enrich_link_evidence(
        message,
        _LinkBudget(None),
        _OptionalImageBudget(None),
        document_text=document_text,
    )
    assert link_row is not None
    assert link_row.status is EnrichmentStatus.COMPLETED
    # The producer received the document text for URL extraction.
    assert producer.document_texts == [document_text], f"got {producer.document_texts}"


async def test_document_url_integration_full_path():
    """End-to-end: the Media Enricher passes the document's completed
    enrichment text to the link producer, and the Newsletter V2
    processor derives link records from both the caption AND the
    document content URLs (stable indices, consistent extraction)."""
    import json as _json

    from echo_v2.domain.media_enrichment import (
        EnrichmentKind,
        EnrichmentStatus,
        MessageEnrichment,
    )
    from echo_v2.services.guard_newsletter_v2 import link_records_from_enrichment

    captured_document_texts: list[str | None] = []

    class _IntegrationProducer:
        async def produce(
            self,
            message,
            *,
            image_budget=None,
            document_text=None,
            previous_evidence=None,
            now=None,
        ):
            captured_document_texts.append(document_text)
            return _json.dumps(
                {
                    "version": "v",
                    "links": [
                        {
                            "index": 1,
                            "url": "https://example.com/from-caption",
                            "status": "fetched",
                            "text": "caption link content",
                        },
                        {
                            "index": 2,
                            "url": "https://example.com/from-doc",
                            "status": "fetched",
                            "text": "doc link content",
                        },
                    ],
                }
            )

    # A document message with a caption URL + a URL in the document text.
    message = Message(
        id="m1",
        user_id="user",
        connection_id="connection",
        chat_id="chat@c.us",
        provider_message_id="m1",
        direction=MessageDirection.INBOUND,
        sender_id="sender",
        timestamp=datetime.now(timezone.utc),
        message_type="document",
        text="see https://example.com/from-caption",
        media_reference=None,
        media_download_url=None,
        media_mime_type="application/pdf",
        media_file_name="doc.pdf",
    )
    # The document's completed enrichment (primary target result).
    doc_enrichment = MessageEnrichment(
        message_id="m1",
        enrichment_version="doc-v1",
        status=EnrichmentStatus.COMPLETED,
        kind=EnrichmentKind.MEDIA_SUMMARY,
        text="the full document content includes https://example.com/from-doc",
    )
    # The link evidence row (LINK_EVIDENCE target result).
    link_row = MessageEnrichment(
        message_id="m1",
        enrichment_version="link-v1",
        status=EnrichmentStatus.COMPLETED,
        kind=EnrichmentKind.LINK_EVIDENCE,
        text=_json.dumps(
            {
                "version": "v",
                "links": [
                    {
                        "index": 1,
                        "url": "https://example.com/from-caption",
                        "status": "fetched",
                        "text": "caption link content",
                    },
                    {
                        "index": 2,
                        "url": "https://example.com/from-doc",
                        "status": "fetched",
                        "text": "doc link content",
                    },
                ],
            }
        ),
    )
    # The processor derives link records from BOTH sources.
    records = link_records_from_enrichment(
        message, link_row, document_text=doc_enrichment.text
    )
    assert len(records) == 2
    assert records[0].url == "https://example.com/from-caption"
    assert records[1].url == "https://example.com/from-doc"
    assert all(r.status.value == "fetched" for r in records)

    # Document-only URLs (no caption) also work:
    doc_only_message = Message(
        id="m2",
        user_id="user",
        connection_id="connection",
        chat_id="chat@c.us",
        provider_message_id="m2",
        direction=MessageDirection.INBOUND,
        sender_id="sender",
        timestamp=datetime.now(timezone.utc),
        message_type="document",
        text=None,  # no caption
        media_reference=None,
        media_download_url=None,
        media_mime_type="application/pdf",
        media_file_name="doc.pdf",
    )
    doc_only_link_row = MessageEnrichment(
        message_id="m2",
        enrichment_version="link-v1",
        status=EnrichmentStatus.COMPLETED,
        kind=EnrichmentKind.LINK_EVIDENCE,
        text=_json.dumps(
            {
                "version": "v",
                "links": [
                    {
                        "index": 1,
                        "url": "https://example.com/from-doc",
                        "status": "fetched",
                        "text": "doc link content",
                    },
                ],
            }
        ),
    )
    doc_only_records = link_records_from_enrichment(
        doc_only_message, doc_only_link_row, document_text=doc_enrichment.text
    )
    # The doc URL is still extracted even without a caption.
    assert len(doc_only_records) == 1
    assert doc_only_records[0].url == "https://example.com/from-doc"
    assert doc_only_records[0].status.value == "fetched"


async def test_partial_evidence_reused_on_retry():
    """The producer consumes the previously persisted per-message
    evidence: successful inspections (including non-cacheable links)
    are reused — only missing or failed evidence is retried."""
    from echo_v2.services.link_evidence import LinkEvidenceIncomplete

    call_count = 0

    class _RetryProducer:
        async def produce(
            self,
            message,
            *,
            image_budget=None,
            document_text=None,
            previous_evidence=None,
            now=None,
        ):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # First attempt: one success, one failure.
                raise LinkEvidenceIncomplete(
                    "1 of 2 links awaiting retry",
                    payload=json.dumps(
                        {
                            "version": "v",
                            "links": [
                                {
                                    "index": 1,
                                    "url": "https://example.com/success",
                                    "status": "fetched",
                                    "text": "first success",
                                },
                                {
                                    "index": 2,
                                    "url": "https://example.com/fail",
                                    "status": "awaiting_retry",
                                },
                            ],
                        }
                    ),
                )
            # Retry: verify the previous evidence was passed.
            assert previous_evidence is not None
            prior = json.loads(previous_evidence)
            assert prior["links"][0]["status"] == "fetched"
            # The retry only processes the missing link.
            return json.dumps(
                {
                    "version": "v",
                    "links": [
                        prior["links"][0],  # reused from previous
                        {
                            "index": 2,
                            "url": "https://example.com/fail",
                            "status": "fetched",
                            "text": "retry success",
                        },
                    ],
                }
            )

    producer = _RetryProducer()
    service = _link_service(producer, retry_base_seconds=0)  # no backoff
    message = _msg(
        "m1", text="a https://example.com/success b https://example.com/fail"
    )
    [first] = await service.enrich([message])
    assert first.link_evidence is not None
    assert first.link_evidence.status is EnrichmentStatus.FAILED  # partial

    # Second call (backoff=0, immediately eligible): the producer
    # receives the previous evidence and reuses the successful link.
    [second] = await service.enrich([message])
    assert second.link_evidence is not None
    assert second.link_evidence.status is EnrichmentStatus.COMPLETED
    payload = json.loads(second.link_evidence.text)
    assert payload["links"][0]["text"] == "first success"  # reused
    assert payload["links"][1]["text"] == "retry success"  # retried
    assert call_count == 2


async def test_budget_deferral_preserves_partial_evidence():
    """Budget deferral NEVER discards partial evidence: the partial
    payload (successful inspections collected before the budget ran
    out) is preserved on the message's own row via defer(text=payload)."""
    from echo_v2.services.link_evidence import LinkBudgetDeferred

    class _DeferredProducer:
        async def produce(
            self,
            message,
            *,
            image_budget=None,
            document_text=None,
            previous_evidence=None,
            now=None,
        ):
            raise LinkBudgetDeferred(
                "link evidence deferred by budget: 1 of 2 links",
                payload=json.dumps(
                    {
                        "version": "v",
                        "links": [
                            {
                                "index": 1,
                                "url": "https://example.com/success",
                                "status": "fetched",
                                "text": "partial evidence preserved",
                            },
                            {
                                "index": 2,
                                "url": "https://example.com/deferred",
                                "status": "deferred_budget",
                            },
                        ],
                    }
                ),
            )

    producer = _DeferredProducer()
    service = _link_service(producer, retry_base_seconds=600)
    message = _msg(
        "m1", text="a https://example.com/success b https://example.com/deferred"
    )
    [result] = await service.enrich([message])
    assert result.link_evidence is not None
    assert result.link_evidence.status is EnrichmentStatus.PENDING
    # The partial payload is PRESERVED (not discarded).
    assert result.link_evidence.text is not None
    payload = json.loads(result.link_evidence.text)
    assert payload["links"][0]["status"] == "fetched"
    assert payload["links"][0]["text"] == "partial evidence preserved"
    assert payload["links"][1]["status"] == "deferred_budget"
    # No attempt consumed (deferral ≠ failure).
    assert result.link_evidence.attempts == 0


async def test_completed_rows_do_not_consume_budget():
    """Completed enrichment records do not consume the window link
    budget: they are cached and returned without processing, so
    pending records are never starved."""
    producer = _StubProducer()
    service = _link_service(producer, link_budget_per_batch=1)

    # Both messages in ONE batch (the budget is per-enrich-call):
    # m1 takes the single budget slot; m2 is deferred (no row).
    first = _msg("m1", text="see https://example.com/a")
    second = _msg("m2", text="see https://example.com/b")
    [result1, result2] = await service.enrich([first, second])
    assert result1.link_evidence is not None
    assert result1.link_evidence.status is EnrichmentStatus.COMPLETED
    assert result2.link_evidence is None  # budget exhausted for m2
    assert producer.calls == ["m1"]  # m2 not processed

    # Next batch: the COMPLETED first message does NOT consume budget
    # (cached row returned before the budget gate) — m2 can now process.
    [result1_again, result2_again] = await service.enrich([first, second])
    assert result1_again.link_evidence is not None
    assert result1_again.link_evidence.status is EnrichmentStatus.COMPLETED
    # m1 was NOT re-processed (cached, no budget consumed).
    assert producer.calls == ["m1", "m2"]  # m2 processed this time
    assert result2_again.link_evidence is not None
    assert result2_again.link_evidence.status is EnrichmentStatus.COMPLETED


async def test_pending_enrichment_gets_boundary_after_mode_flip() -> None:
    """Race-safe legacy→stable cutover: an enrichment job that fails
    retryably under the LEGACY process (no derived-text transform) and
    is re-claimed by the STABLE process after the flip completes with
    the pseudonymization boundary applied at completion time — a
    pending job never bypasses the new boundary, and the boundary is
    applied by whichever process executes the job."""
    from echo_v2.services.waha_media import WahaMediaDownloadError

    repo = InMemoryMessageEnrichmentRepository()
    legacy = MediaEnrichmentService(
        message_repo=InMemoryMessageRepository(),
        enrichment_repo=repo,
        media_summarizer=Summarizer(),
        media_url_resolver=FailingResolver(WahaMediaDownloadError("CDN 503")),
        max_attempts=3,
        retry_base_seconds=0,
    )
    (await legacy.enrich([image()]))[0]
    record = repo.records[("message-1", "2026-10-17.1")]
    assert record.status is EnrichmentStatus.FAILED  # retryable, pending
    # The mode flips: the SAME durable job is re-claimed by a process
    # constructed with the stable-mode derived-text transform.
    stable = service(
        repo,
        Summarizer(),
        derived_text_transform=PseudonymizingTransform(),
        max_attempts=3,
        retry_base_seconds=0,
    )
    result = (await stable.enrich([image()]))[0]
    record = repo.records[("message-1", "2026-10-17.1")]
    assert record.status is EnrichmentStatus.COMPLETED
    assert record.text == "[P]a threatening image"
    assert result.effective_text == "[P]a threatening image"


# --- Revision-aware enrichment (edited captions / replaced URLs) ------------


def edited_message(
    *,
    message_type: str = "video",
    text: str | None = None,
    edited_at: datetime | None = None,
) -> Message:
    """A video message (ALWAYS media_summary — captions are part of the
    summary input, the reviewer's stale-enrichment scenario) or a text
    message with a URL (link summary), optionally edited."""
    from dataclasses import replace as _replace

    message = image()
    message = _replace(message, message_type=message_type, text=text)
    if edited_at is not None:
        message = _replace(message, edited_at=edited_at)
    return message


async def test_edited_caption_never_serves_the_stale_enrichment() -> None:
    """The critical review finding: editing a media caption must not
    leave the analyzer reading the ORIGINAL content through the cached
    enrichment. The completed row records the revision it was produced
    from; after an edit the row is stale — never a cache hit — and the
    enrichment is re-produced from the edited caption."""
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = Summarizer()
    worker = service(repo, summarizer)

    # 1. The original video caption is enriched and cached (the video
    #    summary embeds the caption — the stale-captions scenario).
    first = (await worker.enrich([edited_message(text="original caption")]))[0]
    assert first.effective_text == "original caption | a threatening image"
    assert summarizer.calls == 1

    # 2. The caption is edited (the message now carries edited_at).
    edit_time = datetime.now(timezone.utc)
    edited = edited_message(text="edited harmful caption", edited_at=edit_time)

    # 3. The stale completed row is NOT a cache hit: the producer runs
    #    again and the completed row records the NEW revision (the
    #    edited caption is inside the new summary).
    second = (await worker.enrich([edited]))[0]
    assert summarizer.calls == 2, "the stale enrichment was re-produced"
    assert second.effective_text == "edited harmful caption | a threatening image"
    assert (
        second.enrichment is not None
        and second.enrichment.status is EnrichmentStatus.COMPLETED
        and second.enrichment.source_edited_at == edit_time
    )

    # 4. A further analysis of the same edited message IS a cache hit
    #    (the row now matches the current revision).
    third = (await worker.enrich([edited]))[0]
    assert summarizer.calls == 2
    assert third.effective_text == second.effective_text


async def test_inflight_producer_completing_with_the_preedit_revision_is_stale():
    """The in-flight race: a producer that read PRE-edit content
    completes with the pre-edit revision — its row can never satisfy
    the post-edit comparison (the next analysis re-produces)."""
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = Summarizer()
    worker = service(repo, summarizer)

    # A row completed for the never-edited revision...
    await worker.enrich([edited_message(text="original caption")])
    # ...but the message was edited before that row was ever checked
    # against it (simulating the in-flight completion ordering).
    edit_time = datetime.now(timezone.utc)
    edited = edited_message(text="edited caption", edited_at=edit_time)

    second = (await worker.enrich([edited]))[0]
    assert summarizer.calls == 2, "the pre-edit row was not reused"
    assert (
        second.enrichment is not None
        and second.enrichment.source_edited_at == edit_time
    )


async def test_stale_row_is_reclaimed_fresh_not_through_the_retry_ladder():
    """A stale completed row is re-claimed FRESH: the old content's
    attempt counter and text are cleared (they describe different
    content), so an edited message gets a full fresh attempt budget."""
    repo = InMemoryMessageEnrichmentRepository()
    failing = Summarizer(fail=True)

    # Produce a completed row for the never-edited message.
    ok_worker = service(repo, Summarizer())
    await ok_worker.enrich([edited_message(text="original caption")])

    # The message is edited; the new producer fails once (attempt 1 of
    # the FRESH budget, not a continuation of the old row's ladder).
    edit_time = datetime.now(timezone.utc)
    edited = edited_message(text="edited caption", edited_at=edit_time)
    failing_worker = service(repo, failing, retry_base_seconds=0)
    result = (await failing_worker.enrich([edited]))[0]
    assert (
        result.enrichment is not None
        and result.enrichment.status is EnrichmentStatus.FAILED
        and result.enrichment.attempts == 1
    ), "a stale row is reclaimed with a fresh attempt budget"


async def test_unedited_messages_keep_the_cache_hit_untouched() -> None:
    """Control: a never-edited message's completed enrichment is still
    a cache hit — the revision fence never regresses the cache."""
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = Summarizer()
    worker = service(repo, summarizer)
    first = (await worker.enrich([edited_message(text="same caption")]))[0]
    second = (await worker.enrich([edited_message(text="same caption")]))[0]
    assert summarizer.calls == 1
    assert first.effective_text == second.effective_text
    assert second.enrichment is not None and second.enrichment.source_edited_at is None


async def test_replaced_url_never_serves_the_stale_link_summary() -> None:
    """The URL-replacement scenario: a text message's link summary is
    produced from the original URL; after the message is edited to a
    DIFFERENT URL the stale summary is re-produced from the new URL."""
    repo = InMemoryMessageEnrichmentRepository()
    summarizer = Summarizer()
    worker = service(repo, summarizer)

    first = (
        await worker.enrich(
            [edited_message(message_type="text", text="see https://old.example.com")]
        )
    )[0]
    assert first.effective_text == "https://old.example.com — a useful page"
    assert summarizer.calls == 1

    edit_time = datetime.now(timezone.utc)
    edited = edited_message(
        message_type="text",
        text="see https://new.example.com",
        edited_at=edit_time,
    )
    second = (await worker.enrich([edited]))[0]
    assert summarizer.calls == 2, "the stale link summary was re-produced"
    assert (
        second.enrichment is not None
        and second.enrichment.source_edited_at == edit_time
    )


# --- Revision-aware lifecycle: bounded retries, terminal recovery, leases --


async def test_repeated_failures_after_an_edit_are_bounded() -> None:
    """Bug 1 regression: after an edit, a repeatedly failing producer
    must advance the SAME attempt ladder (not reset to 1 on every
    claim) and terminate — the claim records the revision it is working,
    so a failure for the current revision is not stale on the next
    claim."""
    repo = InMemoryMessageEnrichmentRepository()
    edit_time = datetime.now(timezone.utc)
    edited = edited_message(text="edited caption", edited_at=edit_time)
    failing_worker = service(
        repo, Summarizer(fail=True), max_attempts=2, retry_base_seconds=0
    )

    first = (await failing_worker.enrich([edited]))[0]
    assert first.enrichment is not None
    assert first.enrichment.status is EnrichmentStatus.FAILED
    assert first.enrichment.attempts == 1

    second = (await failing_worker.enrich([edited]))[0]
    assert second.enrichment is not None
    assert second.enrichment.attempts == 2, "the ladder advances for the same revision"
    assert second.enrichment.status is EnrichmentStatus.TERMINAL, (
        "the bounded ladder terminates — retries are never infinite"
    )

    # Terminal for the CURRENT revision: no further claims, and the
    # analyzer receives the message's current text.
    third = (await failing_worker.enrich([edited]))[0]
    assert third.enrichment is not None
    assert third.enrichment.attempts == 2
    assert third.effective_text == "edited caption"


async def test_stale_terminal_row_recovers_after_an_edit() -> None:
    """Bug 2 regression: a TERMINAL row belonging to an OLDER revision
    (e.g. an unreachable URL) never blocks the edited content — the
    service checks the revision BEFORE the terminal status, so a
    replaced working URL is enriched."""
    repo = InMemoryMessageEnrichmentRepository()
    # Enrich the ORIGINAL message to a terminal failure (unreachable).
    failing_worker = service(
        repo, Summarizer(fail=True), max_attempts=1, retry_base_seconds=0
    )
    original = edited_message(text="see https://old.example.com")
    result = (await failing_worker.enrich([original]))[0]
    assert (
        result.enrichment is not None
        and result.enrichment.status is EnrichmentStatus.TERMINAL
    )

    # The URL is replaced by a working one.
    edit_time = datetime.now(timezone.utc)
    edited = edited_message(
        message_type="text",
        text="see https://new.example.com",
        edited_at=edit_time,
    )
    working_worker = service(repo, Summarizer())
    recovered = (await working_worker.enrich([edited]))[0]
    assert (
        recovered.enrichment is not None
        and recovered.enrichment.status is EnrichmentStatus.COMPLETED
    ), "the stale terminal row did not block the edited content"
    assert recovered.effective_text == "https://new.example.com — a useful page"


async def test_stale_backoff_does_not_block_the_edited_content() -> None:
    """Bug 2 regression: a backed-off FAILED row belonging to an older
    revision never defers the edited content — the revision is checked
    before the backoff."""
    repo = InMemoryMessageEnrichmentRepository()
    edit_time = datetime.now(timezone.utc)
    edited = edited_message(text="edited caption", edited_at=edit_time)
    failing_worker = service(
        repo, Summarizer(fail=True), max_attempts=3, retry_base_seconds=3600
    )
    first = (await failing_worker.enrich([edited]))[0]
    assert first.enrichment is not None
    assert first.enrichment.status is EnrichmentStatus.FAILED
    assert first.enrichment.next_retry_at is not None, "backed off for an hour"

    # The message is edited AGAIN: the old revision's backoff must not
    # defer the new revision's enrichment.
    edit_time_2 = edit_time + timedelta(minutes=1)
    edited_again = edited_message(text="edited again caption", edited_at=edit_time_2)
    working_worker = service(repo, Summarizer())
    recovered = (await working_worker.enrich([edited_again]))[0]
    assert (
        recovered.enrichment is not None
        and recovered.enrichment.status is EnrichmentStatus.COMPLETED
    ), "the stale backoff did not block the edited content"
    assert recovered.effective_text == "edited again caption | a threatening image"


async def test_concurrent_claim_same_revision_respects_the_active_lease() -> None:
    """Bug 1 regression: a concurrent claim for the SAME revision must
    not steal an active lease — the claimed row records the revision it
    is producing for, so it is never stale to a same-revision claim."""
    repo = InMemoryMessageEnrichmentRepository()
    message = edited_message(text="original caption")
    now = datetime.now(timezone.utc)

    first = await repo.claim(
        message_id=message.id,
        enrichment_version="media-summary-test",
        owner="worker-a",
        lease_seconds=300,
        now=now,
        current_edited_at=None,
    )
    assert first is not None and first.lease_owner == "worker-a"
    assert first.source_edited_at is None, "the claim records the revision"

    stolen = await repo.claim(
        message_id=message.id,
        enrichment_version="media-summary-test",
        owner="worker-b",
        lease_seconds=300,
        now=now,
        current_edited_at=None,
    )
    row = await repo.get(message_id=message.id, enrichment_version="media-summary-test")
    assert row is not None
    assert row.lease_owner == "worker-a", "the active lease is not stolen"
    assert row.status is EnrichmentStatus.PROCESSING
    assert stolen is None or stolen.lease_owner == "worker-a"

    # A claim for a NEWER revision legitimately supersedes the old
    # production (its completion cannot satisfy the new revision).
    edit_time = now + timedelta(minutes=1)
    superseded = await repo.claim(
        message_id=message.id,
        enrichment_version="media-summary-test",
        owner="worker-c",
        lease_seconds=300,
        now=edit_time,
        current_edited_at=edit_time,
    )
    assert superseded is not None
    assert superseded.lease_owner == "worker-c"
    assert superseded.source_edited_at == edit_time
    # The superseded worker's completion is refused (it no longer owns
    # the lease).
    assert not await repo.complete(
        message_id=message.id,
        enrichment_version="media-summary-test",
        owner="worker-a",
        kind=EnrichmentKind.MEDIA_SUMMARY,
        text="obsolete production",
        model="test",
        now=edit_time,
        source_edited_at=None,
    )


async def test_failed_row_keeps_the_revision_it_failed_for() -> None:
    """The failure path preserves the claimed revision: a FAILED row for
    revision X is not stale to a claim for X (the ladder advances) but
    IS stale after a further edit (a fresh budget)."""
    repo = InMemoryMessageEnrichmentRepository()
    message = edited_message(text="caption")
    now = datetime.now(timezone.utc)

    claimed = await repo.claim(
        message_id=message.id,
        enrichment_version="media-summary-test",
        owner="worker-a",
        lease_seconds=300,
        now=now,
        current_edited_at=None,
    )
    assert claimed is not None
    assert await repo.fail(
        message_id=message.id,
        enrichment_version="media-summary-test",
        owner="worker-a",
        error="provider unavailable",
        next_retry_at=None,
        terminal=False,
        now=now,
    )
    failed = await repo.get(
        message_id=message.id, enrichment_version="media-summary-test"
    )
    assert failed is not None
    assert failed.source_edited_at is None, "the failure keeps the revision"

    # Same revision: the ladder advances.
    again = await repo.claim(
        message_id=message.id,
        enrichment_version="media-summary-test",
        owner="worker-b",
        lease_seconds=300,
        now=now,
        current_edited_at=None,
    )
    assert again is not None
    assert again.attempts == 2

    # A further edit: a fresh budget.
    edit_time = now + timedelta(minutes=1)
    fresh = await repo.claim(
        message_id=message.id,
        enrichment_version="media-summary-test",
        owner="worker-c",
        lease_seconds=300,
        now=edit_time,
        current_edited_at=edit_time,
    )
    assert fresh is not None
    assert fresh.attempts == 1
    assert fresh.source_edited_at == edit_time


async def test_older_revision_claim_never_supersedes_a_newer_claim() -> None:
    """Directional fence regression (review finding): a worker holding
    a STALE message snapshot must never reclaim a lease belonging to a
    NEWER revision — the newer worker's retry counter, lease and
    enrichment survive; the older claim is refused."""
    repo = InMemoryMessageEnrichmentRepository()
    message = edited_message(text="edited caption")
    now = datetime.now(timezone.utc)
    edit_time = now + timedelta(minutes=1)

    # The NEWER worker (post-edit snapshot) claims first.
    newer = await repo.claim(
        message_id=message.id,
        enrichment_version="media-summary-test",
        owner="worker-new",
        lease_seconds=300,
        now=edit_time,
        current_edited_at=edit_time,
    )
    assert newer is not None and newer.lease_owner == "worker-new"

    # The OLDER worker (pre-edit snapshot, never-edited revision)
    # attempts to claim: refused — no clobbering.
    older = await repo.claim(
        message_id=message.id,
        enrichment_version="media-summary-test",
        owner="worker-old",
        lease_seconds=300,
        now=edit_time,
        current_edited_at=None,
    )
    row = await repo.get(message_id=message.id, enrichment_version="media-summary-test")
    assert row is not None
    assert row.lease_owner == "worker-new", "the newer claim is not superseded"
    assert row.source_edited_at == edit_time
    assert row.attempts == 1, "the newer worker's retry counter is not reset"
    assert older is None or older.lease_owner == "worker-new"

    # The newer worker completes normally — its enrichment survives.
    assert await repo.complete(
        message_id=message.id,
        enrichment_version="media-summary-test",
        owner="worker-new",
        kind=EnrichmentKind.MEDIA_SUMMARY,
        text="edited caption | summary",
        model="test",
        now=edit_time,
        source_edited_at=edit_time,
    )
    completed = await repo.get(
        message_id=message.id, enrichment_version="media-summary-test"
    )
    assert completed is not None
    assert completed.status is EnrichmentStatus.COMPLETED
    assert completed.text == "edited caption | summary"

    # An INTERMEDIATE revision (older than the row's, newer than none)
    # is equally refused against the newer row.
    mid_time = now + timedelta(seconds=30)
    mid = await repo.claim(
        message_id=message.id,
        enrichment_version="media-summary-test",
        owner="worker-mid",
        lease_seconds=300,
        now=edit_time,
        current_edited_at=mid_time,
    )
    row = await repo.get(message_id=message.id, enrichment_version="media-summary-test")
    assert row is not None
    assert row.status is EnrichmentStatus.COMPLETED
    assert row.text == "edited caption | summary", (
        "the older claim cannot overwrite the newer revision's enrichment"
    )
    assert mid is None or mid.status is EnrichmentStatus.COMPLETED


_STATUSES = [
    "processing_active_lease",
    "processing_expired_lease",
    "failed_backoff_elapsed",
    "failed_backoff_active",
    "pending",
    "completed",
    "terminal",
]


async def _seed_row_in_status(
    repo: InMemoryMessageEnrichmentRepository,
    status: str,
    *,
    edit_time: datetime,
    now: datetime,
) -> None:
    """Seed an enrichment row belonging to revision ``edit_time`` in the
    given lifecycle status."""
    claim_now = (
        now - timedelta(seconds=400) if status == "processing_expired_lease" else now
    )
    claimed = await repo.claim(
        message_id="message-1",
        enrichment_version="media-summary-test",
        owner="worker-new",
        lease_seconds=300,
        now=claim_now,
        current_edited_at=edit_time,
    )
    assert claimed is not None and claimed.lease_owner == "worker-new"
    if status in ("failed_backoff_elapsed", "failed_backoff_active"):
        assert await repo.fail(
            message_id="message-1",
            enrichment_version="media-summary-test",
            owner="worker-new",
            error="provider unavailable",
            next_retry_at=(
                now - timedelta(seconds=10)
                if status == "failed_backoff_elapsed"
                else now + timedelta(hours=1)
            ),
            terminal=False,
            now=now,
        )
    elif status == "pending":
        assert await repo.defer(
            message_id="message-1",
            enrichment_version="media-summary-test",
            owner="worker-new",
            next_retry_at=now - timedelta(seconds=10),
            now=now,
        )
    elif status == "completed":
        assert await repo.complete(
            message_id="message-1",
            enrichment_version="media-summary-test",
            owner="worker-new",
            kind=EnrichmentKind.MEDIA_SUMMARY,
            text="newer revision summary",
            model="test",
            now=now,
            source_edited_at=edit_time,
        )
    elif status == "terminal":
        assert await repo.fail(
            message_id="message-1",
            enrichment_version="media-summary-test",
            owner="worker-new",
            error="link unreachable",
            next_retry_at=None,
            terminal=True,
            now=now,
        )


@pytest.mark.parametrize("status", _STATUSES)
@pytest.mark.parametrize("claimer_revision", ["never_edited", "older_edit"])
async def test_older_revision_claim_rejected_across_all_statuses(
    status: str, claimer_revision: str
) -> None:
    """Directional fence, complete: an OLDER revision never reclaims a
    newer revision's row, whatever its lifecycle status — active or
    expired lease, failed with elapsed or active backoff, pending,
    completed or terminal. The newer revision's row survives
    untouched."""
    now = datetime.now(timezone.utc)
    edit_time = now + timedelta(minutes=5)
    mid_time = now + timedelta(seconds=30)
    claimer_edited_at = None if claimer_revision == "never_edited" else mid_time

    repo = InMemoryMessageEnrichmentRepository()
    await _seed_row_in_status(repo, status, edit_time=edit_time, now=now)
    before = await repo.get(
        message_id="message-1", enrichment_version="media-summary-test"
    )
    assert before is not None

    result = await repo.claim(
        message_id="message-1",
        enrichment_version="media-summary-test",
        owner="worker-old",
        lease_seconds=300,
        now=now,
        current_edited_at=claimer_edited_at,
    )
    after = await repo.get(
        message_id="message-1", enrichment_version="media-summary-test"
    )
    assert after is not None
    assert after == before, (
        f"status={status} claimer={claimer_revision}: the newer"
        " revision's row is never reclaimed by an older revision"
    )
    assert result is None or result == before
