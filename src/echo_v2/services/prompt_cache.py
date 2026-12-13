"""Shared static-prefix prompt-caching helpers for OpenAI explicit mode.

Strategy (2026-12-13, EDD
``tests/evaluation/guard/STATIC_PREFIX_CACHE_EDD_2026-12-13.md``): cache
only the cross-request stable prefix of each Guard component — the
Security analyzer's system prompt and the judges' serialized analyzer
policy — with a single explicit breakpoint. Conversation content stays
after the last breakpoint, so it is processed at the uncached input rate
without a cache-write charge. The Exposure analyzer's static prefix is
below the provider's 1,024-token minimum cacheable length (provider-probe
verified), so it runs in explicit mode with zero breakpoints: no cache
writes and no reads.
"""

from __future__ import annotations

from typing import Any

__all__ = ["EXPLICIT_CACHE_OPTIONS", "breakpoint_text_block"]

EXPLICIT_CACHE_OPTIONS: dict[str, Any] = {"prompt_cache_options": {"mode": "explicit"}}


def breakpoint_text_block(text: str) -> dict[str, Any]:
    """One text content block ending in an explicit cache breakpoint.

    The breakpoint marks the end of the reusable prompt prefix; whatever
    follows in later blocks or messages is never cache-written.
    """
    return {
        "type": "text",
        "text": text,
        "prompt_cache_breakpoint": {"mode": "explicit"},
    }
