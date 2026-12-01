"""Privacy helpers for observability — HMAC-hashing of IDs for trace metadata.

When LangSmith tracing is enabled, raw user IDs and chat IDs must never
appear in trace metadata. Phone numbers are enumerable, so plain SHA-256
is not sufficient — an attacker could enumerate numbers and compare
hashes. A keyed HMAC prevents this.

The key is read from ``OBSERVABILITY_HASH_KEY``. It is required only for
explicit non-production tracing; ``LANGSMITH_TRACING=true`` alone does not
enable tracing in the production application.
"""

from __future__ import annotations

import hashlib
import hmac
import os

__all__ = ["correlation_id", "ensure_hash_key_or_fail"]

_HASH_KEY: bytes | None = None


def _get_key() -> bytes:
    global _HASH_KEY
    if _HASH_KEY is None:
        key = os.environ.get("OBSERVABILITY_HASH_KEY")
        if not key:
            raise RuntimeError(
                "OBSERVABILITY_HASH_KEY is required when tracing is enabled"
            )
        _HASH_KEY = key.encode()
    return _HASH_KEY


def correlation_id(value: str) -> str:
    """HMAC-SHA256 of an ID for trace metadata. Not reversible.

    Returns a 24-character hex digest. The key is read from
    ``OBSERVABILITY_HASH_KEY``. Raises ``RuntimeError`` if the key is
    missing — this should be caught at startup, not at trace time.
    """
    digest = hmac.new(_get_key(), value.encode(), hashlib.sha256).hexdigest()
    return digest[:24]


def ensure_hash_key_or_fail() -> None:
    """Validate the HMAC key only for explicit non-production tracing."""
    from echo_v2.observability.tracing import dev_tracing_enabled

    if dev_tracing_enabled() and not os.environ.get("OBSERVABILITY_HASH_KEY"):
        raise RuntimeError(
            "OBSERVABILITY_HASH_KEY is required when development tracing is enabled"
        )


def _reset_key_cache() -> None:
    """Reset the cached key — for tests only."""
    global _HASH_KEY
    _HASH_KEY = None
