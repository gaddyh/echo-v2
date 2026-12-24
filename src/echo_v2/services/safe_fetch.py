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

import ipaddress
import logging
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx

__all__ = [
    "DEFAULT_SAFE_FETCH_MAX_REDIRECTS",
    "DEFAULT_SAFE_FETCH_TIMEOUT_SECONDS",
    "FetchTooLargeError",
    "SafeFetchError",
    "SafeFetchResponse",
    "SafeFetcher",
    "TooManyRedirectsError",
    "UnsafeDestinationError",
    "ValidatedDestination",
    "validate_public_https_url",
]

_logger = logging.getLogger("echo_v2.services.safe_fetch")

DEFAULT_SAFE_FETCH_TIMEOUT_SECONDS = 30.0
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
    try:
        infos = socket.getaddrinfo(hostname, port)
    except socket.gaierror as exc:
        raise UnsafeDestinationError(
            f"DNS resolution failed for {hostname}: {exc}"
        ) from exc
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


class SafeFetcher:
    """Fetch external content over validated, IP-pinned HTTPS connections."""

    def __init__(
        self,
        *,
        timeout_seconds: float = DEFAULT_SAFE_FETCH_TIMEOUT_SECONDS,
        max_redirects: int = DEFAULT_SAFE_FETCH_MAX_REDIRECTS,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_redirects < 0:
            raise ValueError("max_redirects must be non-negative")
        self._timeout = timeout_seconds
        self._max_redirects = max_redirects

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
        try:
            current_url = url
            redirects = 0
            for _hop in range(self._max_redirects + 1):
                destination = validate_public_https_url(current_url)
                _logger.debug(
                    "safe fetch host=%s port=%d redirects=%d",
                    destination.hostname,
                    destination.port,
                    redirects,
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
                        # Drain the redirect body before the next hop.
                        await response.aread()
                        current_url = urljoin(current_url, location)
                        redirects += 1
                        continue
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
                    return SafeFetchResponse(
                        status_code=response.status_code,
                        headers=response.headers,
                        content=bytes(buf),
                        final_url=current_url,
                        redirect_count=redirects,
                    )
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
