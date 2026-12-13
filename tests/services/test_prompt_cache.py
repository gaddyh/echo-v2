"""Unit tests for the shared static-prefix prompt-caching helpers."""

from __future__ import annotations

from echo_v2.services.prompt_cache import (
    EXPLICIT_CACHE_OPTIONS,
    breakpoint_text_block,
)


def test_breakpoint_block_structure() -> None:
    block = breakpoint_text_block("static prefix")
    assert block == {
        "type": "text",
        "text": "static prefix",
        "prompt_cache_breakpoint": {"mode": "explicit"},
    }


def test_explicit_cache_options_value() -> None:
    assert EXPLICIT_CACHE_OPTIONS == {"prompt_cache_options": {"mode": "explicit"}}
