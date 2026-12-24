"""Tests for the OpenAI-based media summarizer."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from echo_v2.domain.ai_usage_event import AiUsageStatus
from echo_v2.services import media_summarizer
from echo_v2.services.media_summarizer import (
    MediaSummary,
    MediaSummaryError,
    OpenAIMediaSummarizer,
    _is_text_document,
    _strip_html,
    _url_host,
    classify_video_url,
    download_media,
    extract_urls,
    is_link_message,
    is_video_link_message,
    summarize_document_bytes,
    summarize_image_bytes,
    summarize_link,
)

# --- _is_text_document ------------------------------------------------------


def test_extract_urls_finds_http_urls():
    text = "check out https://example.com and http://foo.bar/baz"
    urls = extract_urls(text)
    assert urls == ["https://example.com", "http://foo.bar/baz"]


def test_extract_urls_strips_trailing_punctuation():
    text = "see (https://example.com/page). and https://other.com,"
    urls = extract_urls(text)
    assert urls == ["https://example.com/page", "https://other.com"]


def test_extract_urls_deduplicates():
    text = "https://example.com https://example.com"
    urls = extract_urls(text)
    assert urls == ["https://example.com"]


def test_extract_urls_no_urls_returns_empty():
    assert extract_urls("just some text") == []


def test_is_link_message_pure_url():
    assert is_link_message("https://example.com/article") is True


def test_is_link_message_short_prefix_with_url():
    assert is_link_message("check this: https://example.com") is True


def test_is_link_message_long_text_with_url_is_false():
    """Long conversational text with a URL should not be summarized."""
    long_text = (
        "hey i was thinking about the project and whether we should "
        "look at https://example.com for reference but let me know"
    )
    assert is_link_message(long_text) is False


def test_is_link_message_no_url_is_false():
    assert is_link_message("just a regular text message") is False


def test_is_link_message_none_is_false():
    assert is_link_message(None) is False


def test_is_link_message_empty_is_false():
    assert is_link_message("") is False


# --- classify_video_url ----------------------------------------------------


def test_classify_video_url_direct_mp4():
    assert classify_video_url("https://cdn.example.com/video.mp4") == "direct_video"


def test_classify_video_url_direct_mov():
    assert classify_video_url("https://cdn.example.com/clip.mov") == "direct_video"


def test_classify_video_url_direct_webm():
    assert classify_video_url("https://cdn.example.com/clip.webm") == "direct_video"


def test_classify_video_url_direct_mkv():
    assert classify_video_url("https://cdn.example.com/clip.mkv") == "direct_video"


def test_classify_video_url_direct_with_query():
    assert (
        classify_video_url("https://cdn.example.com/video.mp4?token=abc")
        == "direct_video"
    )


def test_classify_video_url_youtube_watch():
    assert classify_video_url("https://www.youtube.com/watch?v=abc123") == "youtube"


def test_classify_video_url_youtube_m_dot():
    assert classify_video_url("https://m.youtube.com/watch?v=abc123") == "youtube"


def test_classify_video_url_youtu_be():
    assert classify_video_url("https://youtu.be/abc123") == "youtube"


def test_classify_video_url_youtube_shorts():
    assert classify_video_url("https://youtube.com/shorts/abc123") == "youtube"


def test_classify_video_url_youtube_embed():
    assert classify_video_url("https://www.youtube.com/embed/abc123") == "youtube"


def test_classify_video_url_non_video_html_page():
    assert classify_video_url("https://example.com/article") is None


def test_classify_video_url_youtube_homepage_is_none():
    assert classify_video_url("https://www.youtube.com") is None


def test_classify_video_url_youtube_channel_is_none():
    assert classify_video_url("https://youtube.com/@channel") is None


def test_classify_video_url_tiktok_is_none():
    assert classify_video_url("https://tiktok.com/@user/video/123") is None


def test_classify_video_url_instagram_is_none():
    assert classify_video_url("https://instagram.com/reel/abc") is None


def test_classify_video_url_image_is_none():
    assert classify_video_url("https://example.com/image.jpg") is None


def test_classify_video_url_uppercase_ext():
    assert classify_video_url("https://cdn.example.com/VIDEO.MP4") == "direct_video"


# --- is_video_link_message -------------------------------------------------


def test_is_video_link_message_pure_mp4_url():
    assert is_video_link_message("https://cdn.example.com/video.mp4") is True


def test_is_video_link_message_pure_youtube_url():
    assert is_video_link_message("https://www.youtube.com/watch?v=abc123") is True


def test_is_video_link_message_short_prefix_with_url():
    assert (
        is_video_link_message("check this: https://cdn.example.com/video.mp4") is True
    )


def test_is_video_link_message_long_text_with_url_is_false():
    long_text = (
        "hey i was thinking about the project and whether we should "
        "look at https://cdn.example.com/video.mp4 for reference but let me know"
    )
    assert is_video_link_message(long_text) is False


def test_is_video_link_message_non_video_url_is_false():
    assert is_video_link_message("https://example.com/article") is False


def test_is_video_link_message_none_is_false():
    assert is_video_link_message(None) is False


def test_is_video_link_message_empty_is_false():
    assert is_video_link_message("") is False


# --- _is_text_document ------------------------------------------------------


def test_is_text_document_text_mime_prefix():
    assert _is_text_document("text/plain", ".bin") is True


def test_is_text_document_json_mime():
    assert _is_text_document("application/json", ".bin") is True


def test_is_text_document_text_extension():
    assert _is_text_document("", ".md") is True
    assert _is_text_document("", ".csv") is True


def test_is_text_document_binary_mime():
    assert _is_text_document("application/pdf", ".pdf") is False
    assert _is_text_document("application/octet-stream", ".bin") is False


# --- _strip_html ------------------------------------------------------------


def test_strip_html_extracts_title_and_text():
    html = "<html><head><title>My Page</title></head><body><p>Hello world</p></body></html>"
    text = _strip_html(html)
    assert "My Page" in text
    assert "Hello world" in text


def test_strip_html_removes_script_and_style():
    html = (
        "<html><head><title>T</title><style>.x{}</style></head>"
        "<body><script>var x=1;</script><p>visible</p></body></html>"
    )
    text = _strip_html(html)
    assert "var x" not in text
    assert ".x{}" not in text
    assert "visible" in text


def test_strip_html_collapses_whitespace():
    html = "<p>a\n\n  b\t\tc</p>"
    text = _strip_html(html)
    assert "a b c" in text


def _media_fetch_mock(content: bytes = b"image-bytes") -> MagicMock:
    """A patched ``_MEDIA_FETCHER`` returning one canned result."""
    from echo_v2.services.safe_fetch import SafeFetchResponse

    fetcher = MagicMock()
    fetcher.fetch = AsyncMock(
        return_value=SafeFetchResponse(
            status_code=200,
            headers={"content-type": "image/jpeg"},
            content=content,
            final_url="https://example.com/img.jpeg",
            redirect_count=0,
        )
    )
    return fetcher


# --- download_media ---------------------------------------------------------


async def test_download_media_returns_bytes():
    fetcher = _media_fetch_mock(b"image-bytes")
    with patch("echo_v2.services.media_summarizer._MEDIA_FETCHER", fetcher):
        result = await download_media("https://example.com/img.jpeg")
    assert result == b"image-bytes"
    # Secure retrieval contract: bounded size, validated destination.
    from echo_v2.services.media_summarizer import _MAX_DOWNLOAD_BYTES

    assert fetcher.fetch.await_args.kwargs["max_bytes"] == _MAX_DOWNLOAD_BYTES


async def test_download_media_rejects_oversized():
    from echo_v2.services.safe_fetch import FetchTooLargeError

    fetcher = MagicMock()
    fetcher.fetch = AsyncMock(
        side_effect=FetchTooLargeError(
            "download exceeded size cap 1 bytes (at least 21 bytes)",
            max_bytes=1,
            at_least=21,
        )
    )
    from echo_v2.services.media_summarizer import MediaSummaryError

    with (
        patch("echo_v2.services.media_summarizer._MEDIA_FETCHER", fetcher),
        pytest.raises(MediaSummaryError, match="exceeded"),
    ):
        await download_media("https://example.com/big.jpeg")


async def test_download_media_rejects_non_http_url():
    from echo_v2.services.media_summarizer import MediaSummaryError

    with pytest.raises(MediaSummaryError, match="absolute HTTP"):
        await download_media("{{SWE002}}")


# --- summarize_image_bytes --------------------------------------------------


async def test_summarize_image_bytes_returns_summary():
    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content="a red cat sitting"))]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)

    result = await summarize_image_bytes(
        client=client,
        model="gpt-4o",
        image_bytes=b"fake-image",
        mime_type="image/jpeg",
        caption=None,
    )
    assert isinstance(result, MediaSummary)
    assert result.text == "a red cat sitting"
    assert result.kind == "image"
    assert result.model == "gpt-4o"


async def test_summarize_image_bytes_with_caption():
    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content="a red cat"))]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)

    result = await summarize_image_bytes(
        client=client,
        model="gpt-4o",
        image_bytes=b"fake-image",
        mime_type="image/jpeg",
        caption="my cat",
    )
    assert result.text == "a red cat"


async def test_summarize_image_bytes_api_failure_returns_placeholder():
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=RuntimeError("api down"))

    result = await summarize_image_bytes(
        client=client,
        model="gpt-4o",
        image_bytes=b"fake-image",
        mime_type="image/jpeg",
        caption=None,
    )
    assert result.text == "[image]"
    assert result.kind == "image_vision_error"


async def test_summarize_image_bytes_empty_response_returns_placeholder():
    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content=""))]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)

    result = await summarize_image_bytes(
        client=client,
        model="gpt-4o",
        image_bytes=b"fake-image",
        mime_type="image/jpeg",
        caption=None,
    )
    assert result.text == "[image]"
    assert result.kind == "image_empty"


# --- summarize_document_bytes -----------------------------------------------


async def test_summarize_document_bytes_text_document():
    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content="a quarterly report"))]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)

    result = await summarize_document_bytes(
        client=client,
        vision_model="gpt-4o",
        text_model="gpt-4.1",
        document_bytes=b"Q1 revenue was $10M",
        mime_type="text/plain",
        file_name="report.txt",
        caption=None,
    )
    assert result.text == "a quarterly report"
    assert result.kind == "document"


async def test_summarize_document_bytes_unsupported_binary_returns_placeholder():
    client = MagicMock()
    result = await summarize_document_bytes(
        client=client,
        vision_model="gpt-4o",
        text_model="gpt-4.1",
        document_bytes=b"\x00\x01\x02",
        mime_type="application/octet-stream",
        file_name="archive.zip",
        caption=None,
    )
    assert "archive.zip" in result.text
    assert result.kind == "document_unsupported"
    # The text model was never called for an unsupported binary type.
    client.chat.completions.create.assert_not_called()


async def test_summarize_document_bytes_text_summary_failure_returns_placeholder():
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=RuntimeError("api down"))

    result = await summarize_document_bytes(
        client=client,
        vision_model="gpt-4o",
        text_model="gpt-4.1",
        document_bytes=b"some text",
        mime_type="text/plain",
        file_name="report.txt",
        caption=None,
    )
    assert "report.txt" in result.text
    assert result.kind == "document_summary_error"


def _link_fetch_mock(
    content: bytes,
    *,
    content_type: str = "text/html; charset=utf-8",
    final_url: str = "https://example.com/page",
) -> MagicMock:
    """A patched ``_LINK_FETCHER`` returning one canned safe-fetch result."""
    from echo_v2.services.safe_fetch import SafeFetchResponse

    fetcher = MagicMock()
    fetcher.fetch = AsyncMock(
        return_value=SafeFetchResponse(
            status_code=200,
            headers={"content-type": content_type},
            content=content,
            final_url=final_url,
            redirect_count=0,
        )
    )
    return fetcher


# --- summarize_link ---------------------------------------------------------


async def test_summarize_link_returns_summary():
    fetcher = _link_fetch_mock(
        b"<html><head><title>News</title></head><body><p>Big event today</p></body></html>"
    )
    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content="big event happened"))]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)

    with patch("echo_v2.services.media_summarizer._LINK_FETCHER", fetcher):
        result = await summarize_link(
            client=client, model="gpt-4.1", url="https://example.com/news"
        )
    assert result.text == "big event happened"
    assert result.kind == "link"


async def test_summarize_link_fetch_failure_raises():
    from echo_v2.services.safe_fetch import SafeFetchError

    fetcher = MagicMock()
    fetcher.fetch = AsyncMock(side_effect=SafeFetchError("fetch failed (ConnectError)"))

    client = MagicMock()
    with (
        patch("echo_v2.services.media_summarizer._LINK_FETCHER", fetcher),
        pytest.raises(MediaSummaryError, match="link fetch failed"),
    ):
        await summarize_link(
            client=client, model="gpt-4.1", url="https://example.com/x"
        )


# --- OpenAIMediaSummarizer end-to-end ---------------------------------------


async def test_openai_media_summarizer_image_path():
    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content="a dog"))]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)

    summarizer = OpenAIMediaSummarizer(client=client)
    with patch(
        "echo_v2.services.media_summarizer.download_media",
        new_callable=AsyncMock,
        return_value=b"fake-image-bytes",
    ):
        result = await summarizer.summarize_media(
            download_url="https://example.com/dog.jpeg",
            mime_type="image/jpeg",
            file_name="dog.jpeg",
            message_type="image",
            caption=None,
        )
    assert result.text == "a dog"
    assert result.kind == "image"


async def test_openai_media_summarizer_video_returns_placeholder():
    client = MagicMock()
    summarizer = OpenAIMediaSummarizer(client=client)
    result = await summarizer.summarize_media(
        download_url="https://example.com/clip.mp4",
        mime_type="video/mp4",
        file_name="clip.mp4",
        message_type="video",
        caption="funny clip",
    )
    assert "clip.mp4" in result.text
    assert "funny clip" in result.text
    assert result.kind == "video_placeholder"
    # No download or LLM call for video (placeholder path).
    client.chat.completions.create.assert_not_called()


async def test_openai_media_summarizer_unsupported_type():
    client = MagicMock()
    summarizer = OpenAIMediaSummarizer(client=client)
    result = await summarizer.summarize_media(
        download_url="https://example.com/x",
        mime_type=None,
        file_name=None,
        message_type="sticker",
        caption=None,
    )
    assert "unsupported" in result.text
    assert result.kind == "unsupported"


async def test_openai_media_summarizer_link_failure_returns_placeholder():
    client = MagicMock()
    summarizer = OpenAIMediaSummarizer(client=client)
    with patch(
        "echo_v2.services.media_summarizer.summarize_link",
        new_callable=AsyncMock,
        side_effect=RuntimeError("fetch failed"),
    ):
        result = await summarizer.summarize_link("https://example.com/news")
    assert "https://example.com/news" in result.text
    assert result.kind == "link_error"


# --- PDF summarization -----------------------------------------------------


async def test_summarize_pdf_returns_summary():
    from echo_v2.services.media_summarizer import _summarize_pdf

    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content="a quarterly report"))]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)

    result = await _summarize_pdf(
        client=client,
        model="gpt-4o",
        pdf_bytes=b"%PDF-1.4 fake",
        caption=None,
        file_name="report.pdf",
    )
    assert result.text == "a quarterly report"
    assert result.kind == "document"
    assert result.model == "gpt-4o"


async def test_summarize_pdf_with_caption():
    from echo_v2.services.media_summarizer import _summarize_pdf

    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content="a report"))]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)

    result = await _summarize_pdf(
        client=client,
        model="gpt-4o",
        pdf_bytes=b"%PDF-1.4 fake",
        caption="the Q1 report",
        file_name="report.pdf",
    )
    assert result.text == "a report"


async def test_summarize_pdf_api_failure_returns_placeholder():
    from echo_v2.services.media_summarizer import _summarize_pdf

    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=RuntimeError("api down"))

    result = await _summarize_pdf(
        client=client,
        model="gpt-4o",
        pdf_bytes=b"%PDF-1.4 fake",
        caption=None,
        file_name="report.pdf",
    )
    assert "report.pdf" in result.text
    assert result.kind == "pdf_error"


async def test_summarize_pdf_empty_response_returns_placeholder():
    from echo_v2.services.media_summarizer import _summarize_pdf

    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content=""))]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)

    result = await _summarize_pdf(
        client=client,
        model="gpt-4o",
        pdf_bytes=b"%PDF-1.4 fake",
        caption=None,
        file_name="report.pdf",
    )
    assert "report.pdf" in result.text
    assert result.kind == "pdf_empty"


async def test_summarize_document_bytes_pdf_uses_vision_model():
    """PDFs are sent to the vision model, not the text model."""
    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content="a pdf summary"))]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)

    result = await summarize_document_bytes(
        client=client,
        vision_model="gpt-4o",
        text_model="gpt-4.1",
        document_bytes=b"%PDF-1.4 fake",
        mime_type="application/pdf",
        file_name="report.pdf",
        caption=None,
    )
    assert result.text == "a pdf summary"
    assert result.kind == "document"
    # Verify the vision model was used, not the text model.
    call_kwargs = client.chat.completions.create.call_args.kwargs
    assert call_kwargs["model"] == "gpt-4o"


# --- OpenAIMediaSummarizer download error paths -----------------------------


async def test_openai_media_summarizer_image_download_failure_returns_placeholder():
    client = MagicMock()
    summarizer = OpenAIMediaSummarizer(client=client)
    with patch(
        "echo_v2.services.media_summarizer.download_media",
        new_callable=AsyncMock,
        side_effect=RuntimeError("network down"),
    ):
        result = await summarizer.summarize_media(
            download_url="https://example.com/img.jpeg",
            mime_type="image/jpeg",
            file_name="img.jpeg",
            message_type="image",
            caption=None,
        )
    assert result.text == "[image]"
    assert result.kind == "image_download_error"


async def test_openai_media_summarizer_document_download_failure_returns_placeholder():
    client = MagicMock()
    summarizer = OpenAIMediaSummarizer(client=client)
    with patch(
        "echo_v2.services.media_summarizer.download_media",
        new_callable=AsyncMock,
        side_effect=RuntimeError("network down"),
    ):
        result = await summarizer.summarize_media(
            download_url="https://example.com/report.pdf",
            mime_type="application/pdf",
            file_name="report.pdf",
            message_type="document",
            caption="the report",
        )
    assert "report.pdf" in result.text
    assert "the report" in result.text
    assert result.kind == "document_download_error"


async def test_openai_media_summarizer_document_text_path():
    """Text-like documents are downloaded and summarized via the text model."""
    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content="a text doc summary"))]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)

    summarizer = OpenAIMediaSummarizer(client=client)
    with patch(
        "echo_v2.services.media_summarizer.download_media",
        new_callable=AsyncMock,
        return_value=b"some plain text content",
    ):
        result = await summarizer.summarize_media(
            download_url="https://example.com/notes.txt",
            mime_type="text/plain",
            file_name="notes.txt",
            message_type="document",
            caption=None,
        )
    assert result.text == "a text doc summary"
    assert result.kind == "document"


# --- Link summarization edge cases -----------------------------------------


async def test_summarize_link_empty_body_returns_placeholder():
    fetcher = _link_fetch_mock(
        b"   ", content_type="text/plain", final_url="https://example.com/empty"
    )
    client = MagicMock()
    with patch("echo_v2.services.media_summarizer._LINK_FETCHER", fetcher):
        result = await summarize_link(
            client=client, model="gpt-4.1", url="https://example.com/empty"
        )
    assert "https://example.com/empty" in result.text
    assert result.kind == "link_empty"


async def test_summarize_link_non_html_content():
    fetcher = _link_fetch_mock(b"just plain text content", content_type="text/plain")
    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content="plain text summary"))]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)

    with patch("echo_v2.services.media_summarizer._LINK_FETCHER", fetcher):
        result = await summarize_link(
            client=client, model="gpt-4.1", url="https://example.com/text"
        )
    assert result.text == "plain text summary"
    assert result.kind == "link"


# --- _extract_url_fallback ------------------------------------------------


def test_extract_url_fallback_google_search():
    from echo_v2.services.media_summarizer import _extract_url_fallback

    url = "https://www.google.com/search?q=piano+sabrina+carpenter&ibp=video"
    result = _extract_url_fallback(url)
    assert result is not None
    assert "piano sabrina carpenter" in result
    assert "video" in result


def test_extract_url_fallback_google_search_no_video():
    from echo_v2.services.media_summarizer import _extract_url_fallback

    url = "https://www.google.com/search?q=best+pizza+recipe"
    result = _extract_url_fallback(url)
    assert result is not None
    assert "best pizza recipe" in result
    assert "video" not in result


def test_extract_url_fallback_youtube_watch():
    from echo_v2.services.media_summarizer import _extract_url_fallback

    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    result = _extract_url_fallback(url)
    assert result is not None
    assert "dQw4w9WgXcQ" in result


def test_extract_url_fallback_youtu_be():
    from echo_v2.services.media_summarizer import _extract_url_fallback

    url = "https://youtu.be/dQw4w9WgXcQ"
    result = _extract_url_fallback(url)
    assert result is not None
    assert "dQw4w9WgXcQ" in result


def test_extract_url_fallback_non_matching_url_returns_none():
    from echo_v2.services.media_summarizer import _extract_url_fallback

    assert _extract_url_fallback("https://example.com/page") is None
    assert _extract_url_fallback("https://example.com/search?q=test") is None


def test_extract_url_fallback_google_search_no_q_returns_none():
    from echo_v2.services.media_summarizer import _extract_url_fallback

    url = "https://www.google.com/search?rlz=1"
    assert _extract_url_fallback(url) is None


# --- summarize_link with URL fallback (JS-rendered pages) ------------------


async def test_summarize_link_empty_html_uses_url_fallback():
    """share.google links redirect to Google Search (JS-rendered, empty
    body). The URL fallback should extract the search query and return it
    directly instead of returning a useless placeholder."""
    fetcher = _link_fetch_mock(
        b"<!doctype html><head><title></title></head><body></body></html>",
        final_url="https://www.google.com/search?q=piano+sabrina+carpenter&ibp=video",
    )
    client = MagicMock()
    with patch("echo_v2.services.media_summarizer._LINK_FETCHER", fetcher):
        result = await summarize_link(
            client=client, model="gpt-4.1", url="https://share.google/AP16czJMNnx2IlZfD"
        )
    assert "piano sabrina carpenter" in result.text
    assert "video" in result.text
    assert result.kind == "link_url_fallback"
    # The fallback is returned directly — no LLM call needed.
    client.chat.completions.create.assert_not_called()


async def test_summarize_link_empty_html_no_url_fallback_returns_placeholder():
    """When neither the body nor the URL fallback yields text, return the
    placeholder."""
    fetcher = _link_fetch_mock(
        b"<!doctype html><head><title></title></head><body></body></html>",
        final_url="https://example.com/empty",
    )
    client = MagicMock()
    with patch("echo_v2.services.media_summarizer._LINK_FETCHER", fetcher):
        result = await summarize_link(
            client=client, model="gpt-4.1", url="https://example.com/empty"
        )
    assert "https://example.com/empty" in result.text
    assert result.kind == "link_empty"
    # LLM should not be called when there's no text to summarize.
    client.chat.completions.create.assert_not_called()


# --- close() ----------------------------------------------------------------


async def test_openai_media_summarizer_close_no_http_client():
    """close() is a no-op when no http_client was injected."""
    summarizer = OpenAIMediaSummarizer(client=MagicMock())
    await summarizer.close()  # should not raise


async def test_openai_media_summarizer_close_closes_http_client():
    http_client = MagicMock()
    http_client.aclose = AsyncMock()
    summarizer = OpenAIMediaSummarizer(client=MagicMock(), http_client=http_client)
    await summarizer.close()
    http_client.aclose.assert_called_once()


# --- _summarize_text edge cases ---------------------------------------------


async def test_summarize_text_empty_response_returns_placeholder():
    from echo_v2.services.media_summarizer import _summarize_text

    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content=""))]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)

    result = await _summarize_text(
        client=client,
        model="gpt-4.1",
        text="some content",
        label="document",
        caption=None,
        file_name="notes.txt",
    )
    assert "notes.txt" in result.text
    assert result.kind == "document_empty"


async def test_summarize_text_api_failure_returns_placeholder():
    from echo_v2.services.media_summarizer import _summarize_text

    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=RuntimeError("api down"))

    result = await _summarize_text(
        client=client,
        model="gpt-4.1",
        text="some content",
        label="link",
        caption=None,
        file_name="https://example.com",
    )
    assert "https://example.com" in result.text
    assert result.kind == "link_summary_error"


# --- Placeholder helpers ----------------------------------------------------


def test_image_placeholder_with_caption():
    from echo_v2.services.media_summarizer import _image_placeholder

    assert _image_placeholder("my cat") == "[image: my cat]"


def test_image_placeholder_without_caption():
    from echo_v2.services.media_summarizer import _image_placeholder

    assert _image_placeholder(None) == "[image]"


def test_document_placeholder_with_file_and_caption():
    from echo_v2.services.media_summarizer import _document_placeholder

    assert (
        _document_placeholder("the report", "report.pdf")
        == "[document: report.pdf, the report]"
    )


def test_document_placeholder_with_no_parts():
    from echo_v2.services.media_summarizer import _document_placeholder

    assert _document_placeholder(None, None) == "[document]"


def test_video_placeholder_with_file_and_caption():
    from echo_v2.services.media_summarizer import _video_placeholder

    assert _video_placeholder("funny", "clip.mp4") == "[video: clip.mp4, funny]"


def test_video_placeholder_with_no_parts():
    from echo_v2.services.media_summarizer import _video_placeholder

    assert _video_placeholder(None, None) == "[video]"


# --- _strip_html title-not-in-text branch -----------------------------------


def test_strip_html_title_not_in_body_prepends_title():
    """When the title is not at the start of the body text, it is prepended."""
    html = "<html><head><title>Unique Title</title></head><body><p>completely different body</p></body></html>"
    text = _strip_html(html)
    assert text.startswith("Unique Title")
    assert "completely different body" in text


def test_strip_html_title_at_start_does_not_duplicate():
    """When the title is already at the start of the body, it is not prepended again.

    Note: the <title> tag content is included in the stripped text (it's
    inside the HTML), so the title appears once from the tag stripping.
    The function should not prepend it a second time.
    """
    html = "<html><head><title>My Page</title></head><body><p>My Page content here</p></body></html>"
    text = _strip_html(html)
    # The title appears once from the <title> tag and once from the body,
    # but the function should not add a third occurrence.
    assert text.count("My Page") == 2


def test_strip_html_title_after_long_body_prepends_title():
    """When the title tag appears after a long body (malformed HTML or
    head-after-body), the title is not in the first ``len(title)+50`` chars
    of the stripped text, so it is prepended."""
    body_text = "x" * 80  # longer than len(title) + 50
    html = (
        f"<html><body><p>{body_text}</p></body>"
        "<head><title>Late Title</title></head></html>"
    )
    text = _strip_html(html)
    assert text.startswith("Late Title.")
    assert body_text in text


# --- _extract_url_fallback edge cases ---------------------------------------


def test_extract_url_fallback_youtube_no_video_id_returns_none():
    from echo_v2.services.media_summarizer import _extract_url_fallback

    # YouTube watch URL with no v parameter.
    assert _extract_url_fallback("https://www.youtube.com/watch?list=PL123") is None
    # youtu.be with empty path.
    assert _extract_url_fallback("https://youtu.be/") is None


def test_extract_url_fallback_unparseable_url_returns_none():
    from echo_v2.services.media_summarizer import _extract_url_fallback

    # Passing an object whose str() raises — simulates a broken URL.
    class BadURL:
        def __str__(self):
            raise ValueError("broken")

    assert _extract_url_fallback(BadURL()) is None


# --- summarize_link with injected http_client (owns_client=False) -----------


async def test_summarize_link_with_injected_http_client_does_not_close_it():
    """When an http_client is injected, summarize_link should NOT close it
    (the caller owns the lifecycle) and must hand it to the shared
    fetcher so validation and pinning still apply."""
    fetcher = _link_fetch_mock(
        b"<html><head><title>News</title></head><body><p>Big event</p></body></html>"
    )
    injected_client = MagicMock()
    injected_client.aclose = AsyncMock()

    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content="big event"))]

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)

    with patch("echo_v2.services.media_summarizer._LINK_FETCHER", fetcher):
        await summarize_link(
            client=client,
            model="gpt-4.1",
            url="https://example.com/news",
            http_client=injected_client,
        )
    # The injected client must NOT be closed by summarize_link.
    injected_client.aclose.assert_not_called()
    # It was handed to the shared fetcher, which owns pinning/validation.
    assert fetcher.fetch.await_count == 1
    assert fetcher.fetch.await_args.kwargs["http_client"] is injected_client


# --- classify_video_url malformed / degenerate URLs --------------------------


def test_classify_video_url_unparseable_url_is_none():
    """A URL urlparse rejects (e.g. broken IPv6 bracket) is safely None."""
    assert classify_video_url("https://[invalid") is None


def test_classify_video_url_youtu_be_without_video_id_is_none():
    assert classify_video_url("https://youtu.be") is None
    assert classify_video_url("https://youtu.be/") is None


def test_url_host_invalid_url_returns_invalid_marker():
    assert _url_host("https://[invalid") == "<invalid>"
    assert _url_host("https://example.com/path") == "example.com"
    assert _url_host("not a url") == "<none>"


# --- is_video_link_message defensive guard -------------------------------------


def test_is_video_link_message_without_extracted_url_is_false(
    monkeypatch: pytest.MonkeyPatch,
):
    """Defensive guard: if the link gate passes but no URL can be extracted
    from the text, the message is never classified as a video link."""
    monkeypatch.setattr(media_summarizer, "is_link_message", lambda text: True)

    assert media_summarizer.is_video_link_message("no url in this text") is False


# --- video delegation to the configured video summarizer ------------------------


async def test_openai_media_summarizer_video_delegates_to_video_summarizer():
    """When a video summarizer (e.g. Gemini) is configured, video messages are
    delegated to it instead of falling back to the placeholder."""
    client = MagicMock()
    video_summarizer = MagicMock()
    video_summarizer.summarize_media = AsyncMock(
        return_value=MediaSummary(text="gemini video description", kind="video")
    )
    summarizer = OpenAIMediaSummarizer(client=client, video_summarizer=video_summarizer)

    result = await summarizer.summarize_media(
        download_url="https://example.com/clip.mp4",
        mime_type="video/mp4",
        file_name="clip.mp4",
        message_type="video",
        caption="funny clip",
    )

    assert result.text == "gemini video description"
    assert result.kind == "video"
    video_summarizer.summarize_media.assert_awaited_once_with(
        download_url="https://example.com/clip.mp4",
        mime_type="video/mp4",
        file_name="clip.mp4",
        message_type="video",
        caption="funny clip",
    )
    # The OpenAI client is not used on the delegated video path.
    client.chat.completions.create.assert_not_called()


async def test_summarize_youtube_without_video_summarizer_raises():
    summarizer = OpenAIMediaSummarizer(client=MagicMock())

    with pytest.raises(RuntimeError, match="video summarizer is not configured"):
        await summarizer.summarize_youtube("https://youtu.be/abc123")


async def test_summarize_youtube_delegates_to_video_summarizer():
    client = MagicMock()
    video_summarizer = MagicMock()
    video_summarizer.summarize_youtube = AsyncMock(
        return_value=MediaSummary(text="a piano tutorial", kind="video_link")
    )
    summarizer = OpenAIMediaSummarizer(client=client, video_summarizer=video_summarizer)

    result = await summarizer.summarize_youtube("https://youtu.be/abc123")

    assert result.text == "a piano tutorial"
    assert result.kind == "video_link"
    video_summarizer.summarize_youtube.assert_awaited_once_with(
        "https://youtu.be/abc123"
    )


# --- download_media: file:// local media handoff ---------------------------------


async def test_download_media_file_url_reads_local_media(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("WAHA_MEDIA_CACHE_DIR", str(tmp_path))
    media_file = tmp_path / "image.jpg"
    media_file.write_bytes(b"local-media-bytes")

    assert await download_media(media_file.as_uri()) == b"local-media-bytes"


async def test_download_media_file_url_outside_root_raises(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("WAHA_MEDIA_CACHE_DIR", str(tmp_path))

    with pytest.raises(MediaSummaryError, match="escapes the resolver cache"):
        await download_media((tmp_path.parent / "outside.jpg").as_uri())


async def test_download_media_file_url_missing_file_raises(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("WAHA_MEDIA_CACHE_DIR", str(tmp_path))

    with pytest.raises(MediaSummaryError, match="local media file not found"):
        await download_media((tmp_path / "missing.jpg").as_uri())


async def test_download_media_file_url_rejects_oversized(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("WAHA_MEDIA_CACHE_DIR", str(tmp_path))
    media_file = tmp_path / "big.jpg"
    media_file.write_bytes(b"x" * (20 * 1024 * 1024 + 1))

    with pytest.raises(MediaSummaryError, match="exceeded"):
        await download_media(media_file.as_uri())


# --- download_media: HTTP error classification ------------------------------------


async def test_download_media_http_status_error_reports_status_only():
    """The safe fetcher reports the HTTP status only — the (signed)
    request URL never reaches the persisted error."""
    from echo_v2.services.safe_fetch import SafeFetchError

    fetcher = MagicMock()
    fetcher.fetch = AsyncMock(side_effect=SafeFetchError("fetch failed (HTTP 404)"))
    with (
        patch("echo_v2.services.media_summarizer._MEDIA_FETCHER", fetcher),
        pytest.raises(MediaSummaryError, match="failed") as excinfo,
    ):
        await download_media("https://signed.example.com/media?sig=secret")
    assert "sig=secret" not in str(excinfo.value)
    assert "404" in str(excinfo.value)


async def test_download_media_transport_error_names_exception_type():
    from echo_v2.services.safe_fetch import SafeFetchError

    fetcher = MagicMock()
    fetcher.fetch = AsyncMock(side_effect=SafeFetchError("fetch failed (ConnectError)"))
    with (
        patch("echo_v2.services.media_summarizer._MEDIA_FETCHER", fetcher),
        pytest.raises(MediaSummaryError, match=r"media download failed"),
    ):
        await download_media("https://example.com/img.jpeg")


async def test_download_media_rejects_unsafe_destination():
    """SSRF guard: a private destination is rejected before connecting."""
    from echo_v2.services.safe_fetch import UnsafeDestinationError

    fetcher = MagicMock()
    fetcher.fetch = AsyncMock(
        side_effect=UnsafeDestinationError(
            "SSRF guard rejected internal.example.com: resolves to 10.0.0.1"
        )
    )
    with (
        patch("echo_v2.services.media_summarizer._MEDIA_FETCHER", fetcher),
        pytest.raises(MediaSummaryError, match="SSRF guard rejected"),
    ):
        await download_media("https://internal.example.com/img.jpeg")


# --- summarize_link: HTTP status errors ----------------------------------------------


async def test_summarize_link_http_status_error_raises_sanitized():
    """The link fetch failure must carry the HTTP status, never the URL."""
    from echo_v2.services.safe_fetch import SafeFetchError

    fetcher = MagicMock()
    fetcher.fetch = AsyncMock(side_effect=SafeFetchError("fetch failed (HTTP 503)"))

    client = MagicMock()
    with (
        patch("echo_v2.services.media_summarizer._LINK_FETCHER", fetcher),
        pytest.raises(
            MediaSummaryError, match=r"link fetch failed: fetch failed \(HTTP 503\)"
        ) as excinfo,
    ):
        await summarize_link(
            client=client, model="gpt-4.1", url="https://signed.example.com/page"
        )
    assert "sig=secret" not in str(excinfo.value)


# --- AI usage recording ---------------------------------------------------------------


async def test_summarize_image_bytes_records_usage_with_recorder():
    fake_response = MagicMock()
    fake_response.choices = [MagicMock(message=MagicMock(content="a red cat"))]
    fake_response.usage = SimpleNamespace(
        prompt_tokens=12, completion_tokens=6, total_tokens=18
    )

    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=fake_response)
    recorder = MagicMock()
    recorder.record = AsyncMock()

    result = await summarize_image_bytes(
        client=client,
        model="gpt-4o",
        image_bytes=b"fake-image",
        mime_type="image/jpeg",
        caption=None,
        recorder=recorder,
        child_user_id="child-1",
    )

    assert result.kind == "image"
    recorder.record.assert_awaited_once()
    context, payload = recorder.record.await_args.args
    assert context.operation == "media_image"
    assert context.provider == "openai"
    assert context.child_user_id == "child-1"
    assert payload.status == AiUsageStatus.SUCCESS
    assert payload.prompt_tokens == 12
    assert payload.completion_tokens == 6
    assert payload.total_tokens == 18
    assert payload.error_type is None


async def test_summarize_image_bytes_records_error_usage_without_tokens():
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=RuntimeError("api down"))
    recorder = MagicMock()
    recorder.record = AsyncMock()

    result = await summarize_image_bytes(
        client=client,
        model="gpt-4o",
        image_bytes=b"fake-image",
        mime_type="image/jpeg",
        caption=None,
        recorder=recorder,
        child_user_id="child-1",
    )

    assert result.kind == "image_vision_error"
    recorder.record.assert_awaited_once()
    _context, payload = recorder.record.await_args.args
    assert payload.status == AiUsageStatus.ERROR
    assert payload.error_type == "RuntimeError"
    assert payload.prompt_tokens is None
    assert payload.completion_tokens is None
    assert payload.total_tokens is None


# --- WAHA media compatibility (SafeFetcher routing, V2 disabled) -------------


async def test_download_media_whatsapp_cdn_signed_url():
    """Actual WAHA media URLs are signed HTTPS CDN links with query
    auth: `https://media.whatsapp.net/v?t=...&u=...&f=...`. They must
    continue working through the SafeFetcher (SSRF-validated redirects,
    bounded streaming) with V2 disabled."""
    fetcher = _media_fetch_mock(b"whatsapp-media-bytes")
    with patch("echo_v2.services.media_summarizer._MEDIA_FETCHER", fetcher):
        result = await download_media(
            "https://media.whatsapp.net/v?t=abc123&u=child1&f=image.jpg"
        )
    assert result == b"whatsapp-media-bytes"
    # The signed query parameters must NOT trigger the credential guard
    # (they are WhatsApp CDN auth, not the fetcher's concern).
    assert "media.whatsapp.net" in str(fetcher.fetch.await_args.args[0])


async def test_download_media_file_url_untouched():
    """file:// URLs (the WAHA decrypting resolver's handoff) never go
    through the remote fetcher — they read from the local cache."""
    import tempfile
    from pathlib import Path
    from urllib.parse import quote

    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp) / "cache"
        cache.mkdir()
        monkeypatch_dir = cache
        import os

        old = os.environ.get("WAHA_MEDIA_CACHE_DIR")
        os.environ["WAHA_MEDIA_CACHE_DIR"] = str(cache)
        try:
            path = cache / "media.jpg"
            path.write_bytes(b"local-bytes")
            url = f"file://{quote(str(path))}"
            result = await download_media(url)
            assert result == b"local-bytes"
        finally:
            if old is None:
                os.environ.pop("WAHA_MEDIA_CACHE_DIR", None)
            else:
                os.environ["WAHA_MEDIA_CACHE_DIR"] = old


async def test_download_media_rejects_plain_http():
    """Plain HTTP media URLs are rejected by the SafeFetcher (public
    HTTPS destinations only — the security hardening applies
    flag-independently, by design)."""
    from echo_v2.services.safe_fetch import UnsafeDestinationError

    fetcher = MagicMock()
    fetcher.fetch = AsyncMock(
        side_effect=UnsafeDestinationError("non-https URL rejected (SSRF guard): http")
    )
    with (
        patch("echo_v2.services.media_summarizer._MEDIA_FETCHER", fetcher),
        pytest.raises(MediaSummaryError, match="non-https"),
    ):
        await download_media("http://media.whatsapp.net/v?t=abc")


async def test_download_media_rejects_private_ip():
    """SSRF guard: a CDN URL resolving to a private IP is rejected
    before connecting (the DNS-rebinding IP pinning path)."""
    from echo_v2.services.safe_fetch import UnsafeDestinationError

    fetcher = MagicMock()
    fetcher.fetch = AsyncMock(
        side_effect=UnsafeDestinationError(
            "SSRF guard rejected internal.example.com: resolves to 10.0.0.1"
        )
    )
    with (
        patch("echo_v2.services.media_summarizer._MEDIA_FETCHER", fetcher),
        pytest.raises(MediaSummaryError, match="SSRF guard rejected"),
    ):
        await download_media("https://internal.example.com/media.jpg")
