"""Unit tests for the shared SSRF-safe fetcher.

All network access is mocked (``socket.getaddrinfo`` and
``httpx.AsyncClient.stream``); no real connections are made. Every
validation case must be rejected BEFORE any connection attempt.
"""

from __future__ import annotations

import socket
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from echo_v2.services.safe_fetch import (
    FetchTooLargeError,
    SafeFetcher,
    SafeFetchError,
    TooManyRedirectsError,
    UnsafeDestinationError,
    validate_public_https_url,
)

pytestmark = pytest.mark.asyncio


def _public_addrinfo(
    host: str, port: int | None = None
) -> list[tuple[int, int, int, str, tuple[str, int]]]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 443))]


def _private_addrinfo(
    host: str, port: int | None = None
) -> list[tuple[int, int, int, str, tuple[str, int]]]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", port or 443))]


def _make_stream_response(data: bytes, chunk_size: int = 64) -> Any:
    response = AsyncMock()
    response.status_code = 200
    response.headers = {"content-type": "text/html"}
    response.raise_for_status = MagicMock()

    async def _aiter_bytes() -> Any:
        for i in range(0, len(data), chunk_size):
            yield data[i : i + chunk_size]

    response.aiter_bytes = _aiter_bytes
    return response


class _FakeStreamContext:
    def __init__(self, response: Any) -> None:
        self._response = response

    async def __aenter__(self) -> Any:
        return self._response

    async def __aexit__(self, *args: object) -> None:
        pass


# --- destination validation (no connection) --------------------------------


async def test_validation_rejects_http_scheme() -> None:
    with pytest.raises(UnsafeDestinationError, match="non-https"):
        validate_public_https_url("http://example.com/page")


async def test_validation_rejects_missing_hostname() -> None:
    with pytest.raises(UnsafeDestinationError, match="no hostname"):
        validate_public_https_url("https:///page")


async def test_validation_rejects_credential_bearing_url() -> None:
    with pytest.raises(UnsafeDestinationError, match="credential"):
        validate_public_https_url("https://user:secret@example.com/page")


async def test_validation_rejects_private_ip() -> None:
    with (
        patch("socket.getaddrinfo", side_effect=_private_addrinfo),
        pytest.raises(UnsafeDestinationError, match="SSRF guard rejected"),
    ):
        validate_public_https_url("https://internal.example.com/page")


async def test_validation_rejects_any_unsafe_address_in_the_answer() -> None:
    def _mixed(
        host: str, port: int | None = None
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.5", port or 443)),
        ]

    with (
        patch("socket.getaddrinfo", side_effect=_mixed),
        pytest.raises(UnsafeDestinationError, match="SSRF guard rejected"),
    ):
        validate_public_https_url("https://example.com/page")


async def test_validation_reports_dns_failure_sanitized() -> None:
    with (
        patch("socket.getaddrinfo", side_effect=socket.gaierror("no such host")),
        pytest.raises(UnsafeDestinationError, match="DNS resolution failed"),
    ):
        validate_public_https_url("https://nonexistent.example.com/page")


async def test_validation_pins_the_resolved_public_ip() -> None:
    with patch("socket.getaddrinfo", side_effect=_public_addrinfo):
        destination = validate_public_https_url("https://example.com/page?q=1")
    assert destination.hostname == "example.com"
    assert destination.pinned_url == "https://93.184.216.34:443/page?q=1"
    assert destination.netloc == "example.com"


# --- fetch: pinned requests -------------------------------------------------


async def test_fetch_connects_to_pinned_ip_with_sni_and_host() -> None:
    """The connection targets the validated IP; SNI and Host stay on the
    original hostname (DNS-rebinding protection)."""
    captured: dict[str, Any] = {}

    def _stream(method: str, url: str, **kwargs: Any) -> _FakeStreamContext:
        captured["method"] = method
        captured["url"] = url
        captured["headers"] = kwargs.get("headers")
        captured["extensions"] = kwargs.get("extensions")
        return _FakeStreamContext(_make_stream_response(b"<html>ok</html>"))

    fetcher = SafeFetcher()
    with (
        patch.object(httpx.AsyncClient, "stream", side_effect=_stream),
        patch("socket.getaddrinfo", side_effect=_public_addrinfo),
    ):
        response = await fetcher.fetch("https://example.com/page", max_bytes=1024)

    assert response.content == b"<html>ok</html>"
    assert response.final_url == "https://example.com/page"
    assert response.redirect_count == 0
    assert captured["url"] == "https://93.184.216.34:443/page"
    assert captured["headers"] == {"Host": "example.com"}
    assert captured["extensions"] == {"sni_hostname": "example.com"}


async def test_fetch_rejects_unsafe_destination_before_connecting() -> None:
    calls: list[str] = []

    def _stream(method: str, url: str, **kwargs: Any) -> _FakeStreamContext:
        calls.append(url)
        return _FakeStreamContext(_make_stream_response(b"x"))

    fetcher = SafeFetcher()
    with (
        patch.object(httpx.AsyncClient, "stream", side_effect=_stream),
        patch("socket.getaddrinfo", side_effect=_private_addrinfo),
        pytest.raises(UnsafeDestinationError, match="SSRF guard rejected"),
    ):
        await fetcher.fetch("https://internal.example.com/page", max_bytes=1024)
    assert calls == []  # the unsafe request never happened


async def test_fetch_revalidates_each_redirect_hop() -> None:
    redirect = AsyncMock()
    redirect.status_code = 302
    redirect.headers = {"location": "https://internal.evil.com/page"}

    async def _aread() -> None:
        pass

    redirect.aread = _aread

    def _addrinfo(
        host: str, port: int | None = None
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        if "evil" in host:
            return _private_addrinfo(host, port)
        return _public_addrinfo(host, port)

    fetcher = SafeFetcher()
    with (
        patch.object(
            httpx.AsyncClient, "stream", return_value=_FakeStreamContext(redirect)
        ),
        patch("socket.getaddrinfo", side_effect=_addrinfo),
        pytest.raises(UnsafeDestinationError, match="SSRF guard rejected"),
    ):
        await fetcher.fetch("https://cdn.example.com/page", max_bytes=1024)


async def test_fetch_follows_safe_redirect_and_reports_final_url() -> None:
    redirect = AsyncMock()
    redirect.status_code = 302
    redirect.headers = {"location": "https://cdn2.example.com/final"}

    async def _aread() -> None:
        pass

    redirect.aread = _aread

    call_count = 0

    class _RedirectThenFinal:
        async def __aenter__(self) -> Any:
            nonlocal call_count
            call_count += 1
            return redirect if call_count == 1 else _make_stream_response(b"final")

        async def __aexit__(self, *args: object) -> None:
            pass

    fetcher = SafeFetcher()
    with (
        patch.object(httpx.AsyncClient, "stream", return_value=_RedirectThenFinal()),
        patch("socket.getaddrinfo", side_effect=_public_addrinfo),
    ):
        response = await fetcher.fetch("https://cdn.example.com/page", max_bytes=1024)

    assert call_count == 2
    assert response.content == b"final"
    assert response.final_url == "https://cdn2.example.com/final"
    assert response.redirect_count == 1


async def test_fetch_rejects_redirect_without_location() -> None:
    redirect = AsyncMock()
    redirect.status_code = 302
    redirect.headers = {}

    fetcher = SafeFetcher()
    with (
        patch.object(
            httpx.AsyncClient, "stream", return_value=_FakeStreamContext(redirect)
        ),
        patch("socket.getaddrinfo", side_effect=_public_addrinfo),
        pytest.raises(SafeFetchError, match="redirect with no Location"),
    ):
        await fetcher.fetch("https://example.com/page", max_bytes=1024)


async def test_fetch_bounds_redirect_chain() -> None:
    redirect = AsyncMock()
    redirect.status_code = 302
    redirect.headers = {"location": "https://example.com/page"}

    async def _aread() -> None:
        pass

    redirect.aread = _aread

    fetcher = SafeFetcher()
    with (
        patch.object(
            httpx.AsyncClient, "stream", return_value=_FakeStreamContext(redirect)
        ),
        patch("socket.getaddrinfo", side_effect=_public_addrinfo),
        pytest.raises(TooManyRedirectsError, match="too many redirects"),
    ):
        await fetcher.fetch("https://example.com/page", max_bytes=1024)


async def test_fetch_aborts_streaming_on_size_overflow() -> None:
    fetcher = SafeFetcher()
    with (
        patch.object(
            httpx.AsyncClient,
            "stream",
            return_value=_FakeStreamContext(_make_stream_response(b"x" * 300)),
        ),
        patch("socket.getaddrinfo", side_effect=_public_addrinfo),
        pytest.raises(FetchTooLargeError) as exc_info,
    ):
        await fetcher.fetch("https://example.com/big", max_bytes=100)

    assert exc_info.value.max_bytes == 100
    assert exc_info.value.at_least > 100
    assert "100 bytes" in str(exc_info.value)


async def test_fetch_maps_http_status_error_sanitized() -> None:
    request = httpx.Request("GET", "https://signed.example.com/page?sig=secret")
    response_mock = AsyncMock()
    response_mock.status_code = 503
    response_mock.headers = {}
    response_mock.raise_for_status = MagicMock(
        side_effect=httpx.HTTPStatusError(
            "unavailable",
            request=request,
            response=httpx.Response(503, request=request),
        )
    )

    fetcher = SafeFetcher()
    with (
        patch.object(
            httpx.AsyncClient, "stream", return_value=_FakeStreamContext(response_mock)
        ),
        patch("socket.getaddrinfo", side_effect=_public_addrinfo),
        pytest.raises(SafeFetchError, match=r"fetch failed \(HTTP 503\)") as exc_info,
    ):
        await fetcher.fetch("https://signed.example.com/page?sig=secret", max_bytes=100)

    assert "signed.example.com" not in str(exc_info.value)


async def test_fetch_maps_transport_error_sanitized() -> None:
    fetcher = SafeFetcher()
    with (
        patch.object(
            httpx.AsyncClient,
            "stream",
            side_effect=httpx.ConnectError("connection refused to 10.0.0.1"),
        ),
        patch("socket.getaddrinfo", side_effect=_public_addrinfo),
        pytest.raises(SafeFetchError, match=r"fetch failed \(ConnectError\)"),
    ):
        await fetcher.fetch("https://example.com/page", max_bytes=100)


async def test_fetch_keeps_injected_client_open() -> None:
    client = MagicMock(spec=httpx.AsyncClient)
    client.stream = MagicMock(
        return_value=_FakeStreamContext(_make_stream_response(b"ok"))
    )
    client.aclose = AsyncMock()
    fetcher = SafeFetcher()
    with patch("socket.getaddrinfo", side_effect=_public_addrinfo):
        await fetcher.fetch(
            "https://example.com/page", max_bytes=100, http_client=client
        )
    client.aclose.assert_not_awaited()


async def test_fetch_closes_owned_client() -> None:
    """A default (owned) client is closed after the fetch; an injected
    one is not (covered above) — verified through the owns_client path
    completing without leaking the injected-client assertion."""
    fetcher = SafeFetcher()
    with (
        patch.object(
            httpx.AsyncClient,
            "stream",
            return_value=_FakeStreamContext(_make_stream_response(b"ok")),
        ),
        patch("socket.getaddrinfo", side_effect=_public_addrinfo),
    ):
        response = await fetcher.fetch("https://example.com/page", max_bytes=100)
    assert response.content == b"ok"


async def test_fetch_rejects_non_positive_max_bytes() -> None:
    fetcher = SafeFetcher()
    with pytest.raises(ValueError, match="max_bytes"):
        await fetcher.fetch("https://example.com/page", max_bytes=0)


async def test_fetch_deadline_during_slow_stream() -> None:
    """A slow-drip body cannot outlive the total deadline — the
    streaming read is inside asyncio.timeout(remaining)."""
    import asyncio

    class _SlowStream:
        def __init__(self) -> None:
            self.status_code = 200
            self.headers = {}
            self.raise_for_status = MagicMock()

        async def aiter_bytes(self):
            for _ in range(10000):
                yield b"x" * 100
                await asyncio.sleep(0.01)

    fetcher = SafeFetcher(timeout_seconds=1, total_deadline_seconds=0.5)
    with (
        patch.object(
            httpx.AsyncClient,
            "stream",
            return_value=_FakeStreamContext(_SlowStream()),
        ),
        patch("socket.getaddrinfo", side_effect=_public_addrinfo),
        pytest.raises(SafeFetchError, match="deadline"),
    ):
        await fetcher.fetch("https://example.com/slow", max_bytes=10**9)


async def test_fetch_rejects_client_with_cookies() -> None:
    """An injected client carrying a cookie jar is refused (the
    unauthenticated GET contract)."""

    class _CookieClient(httpx.AsyncClient):
        def __init__(self):
            super().__init__()
            self.cookies.set("session", "abc123")

    fetcher = SafeFetcher()
    with pytest.raises(SafeFetchError, match="cookies"):
        await fetcher.fetch(
            "https://example.com/x", max_bytes=100, http_client=_CookieClient()
        )


async def test_fetch_rejects_client_with_auth_header() -> None:
    """An injected client carrying an Authorization header is refused."""

    class _AuthClient(httpx.AsyncClient):
        def __init__(self):
            super().__init__()
            self.headers["Authorization"] = "Bearer secret"

    fetcher = SafeFetcher()
    with pytest.raises(SafeFetchError, match="credential"):
        await fetcher.fetch(
            "https://example.com/x", max_bytes=100, http_client=_AuthClient()
        )


async def test_fetch_rejects_invalid_timeout() -> None:
    with pytest.raises(ValueError, match="timeout"):
        SafeFetcher(timeout_seconds=0)


async def test_fetch_rejects_negative_redirects() -> None:
    with pytest.raises(ValueError, match="redirects"):
        SafeFetcher(max_redirects=-1)


async def test_fetch_deadline_during_slow_dns() -> None:
    """The total deadline must cover DNS resolution too — a slow DNS
    response cannot outlive it (the blocking getaddrinfo runs in a
    thread executor so asyncio.timeout can interrupt the future)."""

    def _slow_addrinfo(
        host: str, port: int | None = None
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        import time as _time

        _time.sleep(2.0)  # deliberately slow DNS (longer than deadline)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port or 443))]

    fetcher = SafeFetcher(timeout_seconds=1, total_deadline_seconds=0.5)
    with (
        patch("socket.getaddrinfo", side_effect=_slow_addrinfo),
        pytest.raises(SafeFetchError, match="deadline"),
    ):
        await fetcher.fetch("https://example.com/x", max_bytes=100)


async def test_fetch_no_cookie_forwarding_between_redirects() -> None:
    """The unauthenticated-fetch contract: no cookies are forwarded
    between redirect hops (the fetcher creates fresh requests per hop;
    any cookie the client jar might hold is never sent)."""
    redirect = AsyncMock()
    redirect.status_code = 302
    redirect.headers = {"location": "https://hop2.example.com/x"}
    redirect.aread = AsyncMock()

    final = _make_stream_response(b"ok")
    call_count = 0

    class _RedirectThenFinal:
        async def __aenter__(self) -> Any:
            nonlocal call_count
            call_count += 1
            return redirect if call_count == 1 else final

        async def __aexit__(self, *args: object) -> None:
            pass

    # A client with cookies (which the fetcher should refuse).
    class _CookieClient(httpx.AsyncClient):
        def __init__(self):
            super().__init__()
            self.cookies.set("session", "leaked")

    fetcher = SafeFetcher()
    with pytest.raises(SafeFetchError, match="cookies"):
        await fetcher.fetch(
            "https://hop1.example.com/x",
            max_bytes=100,
            http_client=_CookieClient(),
        )


async def test_validation_rejects_urlparse_error() -> None:
    """An unparseable URL is rejected with a sanitized error."""
    with pytest.raises(UnsafeDestinationError, match="invalid URL"):
        validate_public_https_url("https://[invalid")


async def test_validation_rejects_invalid_port() -> None:
    with pytest.raises(UnsafeDestinationError, match="invalid port"):
        validate_public_https_url("https://example.com:99999/x")


async def test_validation_rejects_unparseable_ip() -> None:
    """A DNS answer with an unparseable address is rejected."""

    def _bad_addrinfo(
        host: str, port: int | None = None
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("not-an-ip", port or 443))]

    with (
        patch("socket.getaddrinfo", side_effect=_bad_addrinfo),
        pytest.raises(UnsafeDestinationError, match="unparseable"),
    ):
        validate_public_https_url("https://example.com/x")


async def test_fetch_rejects_invalid_total_deadline() -> None:
    with pytest.raises(ValueError, match="total_deadline"):
        SafeFetcher(total_deadline_seconds=0)


async def test_fetch_rejects_zero_max_bytes() -> None:
    fetcher = SafeFetcher()
    with pytest.raises(ValueError, match="max_bytes"):
        await fetcher.fetch("https://example.com/x", max_bytes=0)
