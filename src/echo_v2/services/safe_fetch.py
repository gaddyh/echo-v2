"""Shared SSRF-safe fetcher — the single external-content transport.

One fetcher for every external link/media retrieval in Echo (webpage link
summarization, video-link download, Newsletter V2 link inspection). Do not
add another fetcher; route new callers through :class:`SafeFetcher`.

Security invariants (preserve in any change — see
``docs/architecture/media-enrichment.md``):

- **Public HTTPS destinations only.** Non-HTTPS schemes, URLs with
  embedded credentials (userinfo) and URLs without a hostname are
  rejected before any connection.
- **Every destination is validated before connecting.** The hostname is
  resolved and the fetch is rejected when ANY resolved address is
  private, loopback, link-local, reserved, unspecified, unique-local or
  the cloud-metadata address. This includes every redirect hop —
  redirects are followed manually (auto-redirects disabled) and each
  hop is re-validated.
- **DNS-rebinding protection through IP pinning.** The connection is
  made to the pre-validated resolved IP with SNI/``Host`` set to the
  original hostname, so a DNS answer cannot change between validation
  and connection. TLS certificate verification runs against the original
  hostname.
- **Bounded downloads, timeouts and redirect limits.** Streaming reads
  abort as soon as the running total exceeds ``max_bytes``; redirects
  are capped; the client has a total request timeout.
- **No authentication, cookies or user sessions.** A plain unauthenticated
  GET is issued; no credential headers are ever attached and the fetcher
  never follows authenticated flows.
- **Sanitized errors and logging.** Error messages carry the hostname,
  status codes and exception class names only — never full URLs (which
  may be signed or credential-bearing), never response bodies.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

__all__ = [
    "DEFAULT_SAFE_FETCH_MAX_REDIRECTS",
    "DEFAULT_SAFE_FETCH_TIMEOUT_SECONDS",
    "DEFAULT_SAFE_FETCH_TOTAL_DEADLINE_SECONDS",
    "FetchTooLargeError",
    "SafeFetchError",
    "SafeFetchResponse",
    "SafeFetcher",
    "TooManyRedirectsError",
    "UnsafeDestinationError",
    "ValidatedDestination",
    "validate_public_https_url",
    "validate_public_https_url_async",
]

_logger = logging.getLogger("echo_v2.services.safe_fetch")

DEFAULT_SAFE_FETCH_TIMEOUT_SECONDS = 30.0
DEFAULT_SAFE_FETCH_TOTAL_DEADLINE_SECONDS = 60.0
DEFAULT_SAFE_FETCH_MAX_REDIRECTS = 5

_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
_METADATA_ADDRESS = "169.254.169.254"


class SafeFetchError(RuntimeError):
    """A safe fetch failed; the message is sanitized (no URLs or bodies)."""


class UnsafeDestinationError(SafeFetchError):
    """The destination failed SSRF validation before any connection."""


class FetchTooLargeError(SafeFetchError):
    """The download exceeded its byte cap; aborted mid-stream."""

    def __init__(self, message: str, *, max_bytes: int, at_least: int) -> None:
        super().__init__(message)
        self.max_bytes = max_bytes
        self.at_least = at_least


class TooManyRedirectsError(SafeFetchError):
    """The redirect chain exceeded the configured hop limit."""


@dataclass(frozen=True)
class ValidatedDestination:
    """One pre-validated destination, ready for a pinned connection."""

    url: str
    hostname: str
    port: int
    netloc: str
    pinned_url: str


@dataclass(frozen=True)
class SafeFetchResponse:
    """A bounded fetch result (never a redirect — those are followed)."""

    status_code: int
    headers: Mapping[str, str]
    content: bytes
    final_url: str
    redirect_count: int

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "").split(";")[0].strip().lower()


def _reject_unsafe_ip(hostname: str, ip_text: str) -> None:
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError as exc:
        raise UnsafeDestinationError(
            f"SSRF guard rejected {hostname}: unparseable address"
        ) from exc
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_unspecified
        or str(ip) == _METADATA_ADDRESS
    ):
        raise UnsafeDestinationError(
            f"SSRF guard rejected {hostname}: resolves to {ip}"
        )


def _resolve_sync(hostname: str, port: int) -> list[tuple[Any, ...]]:
    """Synchronous DNS resolution with SSRF validation.

    Called from a thread executor in :func:`_resolve_async` so the
    total fetch deadline can interrupt it (``socket.getaddrinfo`` is
    blocking and cannot be cancelled directly).
    """
    try:
        return socket.getaddrinfo(hostname, port)
    except socket.gaierror as exc:
        raise UnsafeDestinationError(
            f"DNS resolution failed for {hostname}: {exc}"
        ) from exc


async def _resolve_async(hostname: str, port: int) -> list[tuple[Any, ...]]:
    """DNS resolution in a thread so asyncio.timeout can bound it."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _resolve_sync, hostname, port)


async def validate_public_https_url_async(url: str) -> ValidatedDestination:
    """Async variant of :func:`validate_public_https_url` — the DNS
    resolution runs in a thread executor so the caller's asyncio
    timeout can interrupt it (the synchronous variant would block the
    event loop and cannot be cancelled)."""
    try:
        parsed = urlparse(url)
    except (ValueError, TypeError) as exc:
        raise UnsafeDestinationError(f"invalid URL: {exc}") from exc
    if parsed.scheme != "https":
        raise UnsafeDestinationError(
            f"non-https URL rejected (SSRF guard): {parsed.scheme}"
        )
    hostname = parsed.hostname
    if not hostname:
        raise UnsafeDestinationError("URL has no hostname")
    if parsed.username or parsed.password:
        raise UnsafeDestinationError(
            f"credential-bearing URL rejected (SSRF guard): {hostname}"
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeDestinationError(f"invalid port: {exc}") from exc
    if port is None:
        port = 443
    infos = await _resolve_async(hostname, port)
    pinned_ip: str | None = None
    for info in infos:
        address = info[4][0]
        if not isinstance(address, str):
            continue
        _reject_unsafe_ip(hostname, address)
        if pinned_ip is None:
            pinned_ip = address
    assert pinned_ip is not None
    host_part = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    path_query = parsed.path or "/"
    if parsed.query:
        path_query = f"{path_query}?{parsed.query}"
    netloc = parsed.netloc
    return ValidatedDestination(
        url=url,
        hostname=hostname,
        port=port,
        netloc=netloc,
        pinned_url=f"https://{host_part}:{port}{path_query}",
    )


def validate_public_https_url(url: str) -> ValidatedDestination:
    """Validate one destination URL before any connection is made.

    Requires HTTPS, a hostname and no embedded credentials; resolves the
    hostname and rejects when any resolved address is unsafe. Raises
    :class:`UnsafeDestinationError` with a sanitized message.
    """
    try:
        parsed = urlparse(url)
    except (ValueError, TypeError) as exc:
        raise UnsafeDestinationError(f"invalid URL: {exc}") from exc
    if parsed.scheme != "https":
        raise UnsafeDestinationError(
            f"non-https URL rejected (SSRF guard): {parsed.scheme}"
        )
    hostname = parsed.hostname
    if not hostname:
        raise UnsafeDestinationError("URL has no hostname")
    if parsed.username or parsed.password:
        raise UnsafeDestinationError(
            f"credential-bearing URL rejected (SSRF guard): {hostname}"
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeDestinationError(f"invalid port: {exc}") from exc
    if port is None:
        port = 443
    infos = _resolve_sync(hostname, port)
    pinned_ip: str | None = None
    for info in infos:
        address = info[4][0]
        if not isinstance(address, str):
            continue  # non-INET sockaddr (never produced for hostnames)
        _reject_unsafe_ip(hostname, address)
        if pinned_ip is None:
            pinned_ip = address
    assert pinned_ip is not None  # getaddrinfo returns at least one entry
    host_part = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    path_query = parsed.path or "/"
    if parsed.query:
        path_query = f"{path_query}?{parsed.query}"
    netloc = parsed.netloc
    return ValidatedDestination(
        url=url,
        hostname=hostname,
        port=port,
        netloc=netloc,
        pinned_url=f"https://{host_part}:{port}{path_query}",
    )


def _assert_unauthenticated_client(client: httpx.AsyncClient) -> None:
    """No cookies, authentication or credential forwarding (contract).

    A shared/injected client must not carry a cookie jar or
    authorization headers: the fetcher issues unauthenticated GETs
    only. Tolerant of non-httpx stand-ins used in tests (anything
    without introspectable cookies/headers passes).
    """
    cookies = getattr(client, "cookies", None)
    if cookies is not None:
        try:
            if len(cookies) > 0:
                raise SafeFetchError(
                    "injected client carries cookies (unauthenticated fetch contract)"
                )
        except TypeError:
            pass  # non-introspectable stand-in
    headers = getattr(client, "headers", None)
    if headers is not None:
        try:
            for key in ("authorization", "cookie", "proxy-authorization"):
                if key in headers:
                    raise SafeFetchError(
                        "injected client carries credential headers "
                        "(unauthenticated fetch contract)"
                    )
        except TypeError:
            pass


class SafeFetcher:
    """Fetch external content over validated, IP-pinned HTTPS connections."""

    def __init__(
        self,
        *,
        timeout_seconds: float = DEFAULT_SAFE_FETCH_TIMEOUT_SECONDS,
        max_redirects: int = DEFAULT_SAFE_FETCH_MAX_REDIRECTS,
        total_deadline_seconds: float = DEFAULT_SAFE_FETCH_TOTAL_DEADLINE_SECONDS,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_redirects < 0:
            raise ValueError("max_redirects must be non-negative")
        if total_deadline_seconds <= 0:
            raise ValueError("total_deadline_seconds must be positive")
        self._timeout = timeout_seconds
        self._max_redirects = max_redirects
        # Total execution deadline across the WHOLE redirect chain —
        # bounded work even against a chain of slow-but-alive hops.
        self._total_deadline = total_deadline_seconds

    async def fetch(
        self,
        url: str,
        *,
        max_bytes: int,
        http_client: httpx.AsyncClient | None = None,
    ) -> SafeFetchResponse:
        """Fetch ``url`` with validation, IP pinning and bounded streaming.

        ``http_client``, when supplied, must be an unauthenticated client
        with redirects disabled at the call site (the fetcher follows
        redirects manually with per-hop validation). The caller keeps
        ownership of an injected client; a default client is created and
        closed per call otherwise.
        """
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        owns_client = http_client is None
        client = http_client or httpx.AsyncClient(timeout=self._timeout)
        _assert_unauthenticated_client(client)
        deadline = time.monotonic() + self._total_deadline
        try:
            current_url = url
            redirects = 0
            for _hop in range(self._max_redirects + 1):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SafeFetchError(
                        f"fetch deadline exceeded ({self._total_deadline}s)"
                    )
                # The remaining deadline covers EVERYTHING in this hop —
                # DNS resolution (validation), connection establishment
                # and streaming — a slow-drip body cannot outlive it.
                try:
                    async with asyncio.timeout(remaining):
                        redirect_url, response = await self._fetch_hop(
                            client, current_url, max_bytes
                        )
                except TimeoutError:
                    raise SafeFetchError(
                        f"fetch deadline exceeded ({self._total_deadline}s)"
                    ) from None
                if redirect_url is not None:
                    current_url = redirect_url
                    redirects += 1
                    continue
                assert response is not None
                if response.redirect_count != redirects:
                    from dataclasses import replace as _replace

                    response = _replace(response, redirect_count=redirects)
                return response
            raise TooManyRedirectsError(f"too many redirects (>{self._max_redirects})")
        except httpx.HTTPStatusError as exc:
            raise SafeFetchError(
                f"fetch failed (HTTP {exc.response.status_code})"
            ) from exc
        except SafeFetchError:
            raise
        except httpx.HTTPError as exc:
            raise SafeFetchError(f"fetch failed ({type(exc).__name__})") from exc
        finally:
            if owns_client:
                await client.aclose()

    async def _fetch_hop(
        self,
        client: httpx.AsyncClient,
        url: str,
        max_bytes: int,
    ) -> tuple[str | None, SafeFetchResponse | None]:
        """One validated, IP-pinned hop.

        Returns ``(redirect_url, None)`` for a redirect hop (the body is
        closed without reading or buffering it) or ``(None, response)``
        for the final bounded streaming download.
        """
        # DNS resolution runs in a thread so asyncio.timeout can
        # interrupt it (socket.getaddrinfo is blocking). The SYNC
        # validator is used so existing patches/tests keep working.
        loop = asyncio.get_running_loop()
        destination = await loop.run_in_executor(None, validate_public_https_url, url)
        _logger.debug(
            "safe fetch host=%s port=%d",
            destination.hostname,
            destination.port,
        )
        async with client.stream(
            "GET",
            destination.pinned_url,
            headers={"Host": destination.netloc},
            extensions={"sni_hostname": destination.hostname},
            follow_redirects=False,
        ) as response:
            if response.status_code in _REDIRECT_STATUSES:
                location = response.headers.get("location")
                if not location:
                    raise SafeFetchError("redirect with no Location header")
                return urljoin(url, location), None
            response.raise_for_status()
            buf = bytearray()
            async for chunk in response.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise FetchTooLargeError(
                        f"download exceeded size cap {max_bytes} bytes "
                        f"(at least {len(buf)} bytes)",
                        max_bytes=max_bytes,
                        at_least=len(buf),
                    )
            return None, SafeFetchResponse(
                status_code=response.status_code,
                headers=response.headers,
                content=bytes(buf),
                final_url=url,
                redirect_count=0,
            )
