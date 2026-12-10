"""Shared prompt-caching utility for OpenAI explicit breakpoint content blocks.

Given a fully serialized production JSON string, splits it at stable
message-array boundaries into OpenAI text content blocks with explicit
cache breakpoints. Concatenating all block text reproduces the original
JSON byte-for-byte.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

__all__ = [
    "CacheableContent",
    "build_cacheable_content",
    "message_boundary_offsets",
]


@dataclass(frozen=True)
class CacheableContent:
    """Result of splitting a serialized JSON string into cacheable blocks.

    Attributes:
        content: OpenAI-compatible text content blocks with explicit
            cache breakpoints, or the original string if safe block
            construction is impossible.
        request_options: Additional OpenAI request parameters required
            for explicit caching (``prompt_cache_options``), or an empty
            dict when falling back to the original string.
    """

    content: str | list[dict[str, Any]]
    request_options: dict[str, Any]


def _explicit_cache_options() -> dict[str, Any]:
    return {"prompt_cache_options": {"mode": "explicit"}}


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _resolve_path(payload: dict[str, Any], path: tuple[str, ...]) -> list[Any] | None:
    """Walk ``path`` and return the list at the destination, or None."""
    node: Any = payload
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node if isinstance(node, list) else None


def _empty_array_json(payload: dict[str, Any], path: tuple[str, ...]) -> str:
    """Re-serialize ``payload`` with the list at ``path`` emptied.

    Preserves key order at every level and never mutates ``payload``:
    the containers along ``path`` are copied before the replacement is
    spliced in (sibling keys are shared — serialization only reads
    them). Assumes ``path`` resolves to a list (callers validate via
    ``_resolve_path``).
    """
    copied: dict[str, Any] = dict(payload)
    node = copied
    for key in path[:-1]:
        node[key] = dict(node[key])
        node = node[key]
    node[path[-1]] = []
    return _compact_json(copied)


def _common_prefix_length(a: str, b: str) -> int:
    length = min(len(a), len(b))
    for index in range(length):
        if a[index] != b[index]:
            return index
    return length


def _find_boundary_offsets(
    serialized: str,
    payload: dict[str, Any],
    path: tuple[str, ...],
    items: list[Any],
) -> dict[int, int] | None:
    """Byte offset in ``serialized`` right after each item's closing delimiter.

    Returns a mapping from item index (1-based, meaning "after N items")
    to the byte position immediately after the Nth item's closing ``}``
    or ``]``; index ``total`` maps to the position right after the LAST
    item (before the array's closing ``]``), and index 0 maps to the
    position right after the array's opening ``[``. Returns None if the
    serialized layout does not match the parsed payload's compact
    serialization.
    """
    total = len(items)
    array_open = _common_prefix_length(_empty_array_json(payload, path), serialized)
    if array_open <= 0:
        return None

    offsets: dict[int, int] = {0: array_open}
    cursor = array_open
    for index, item in enumerate(items, start=1):
        if index > 1:
            cursor += 1  # the "," separator before this item
        cursor += len(_compact_json(item))
        offsets[index] = cursor

    # The arithmetic assumes the compact serialization layout (items
    # joined by "," inside "[...]"); verify the delimiters so that any
    # other layout (whitespace, unicode escapes, non-canonical numbers)
    # falls back instead of placing breakpoints at arbitrary positions.
    if offsets[total] >= len(serialized):
        return None
    if serialized[array_open - 1] != "[" or serialized[offsets[total]] != "]":
        return None
    if any(serialized[offsets[index]] != "," for index in range(1, total)):
        return None
    return offsets


def message_boundary_offsets(
    serialized_json: str,
    *,
    message_array_path: tuple[str, ...] = ("messages",),
    batch_size: int = 10,
) -> list[int] | None:
    """Byte offsets of cacheable message boundaries within ``serialized_json``.

    Returns sorted offsets: right after the message array's opening ``[``
    (the stable metadata prefix), after every completed batch of
    ``batch_size`` messages (including a final exact batch at the total),
    and after the last message (the array content end, before any suffix
    fields like ``window`` or analyzer output). Returns None when the
    payload is not cacheable (empty input, ``batch_size`` < 1, invalid
    JSON, non-dict root, or a missing/empty message array).
    """
    if not serialized_json or batch_size < 1:
        return None
    try:
        payload = json.loads(serialized_json)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None

    items = _resolve_path(payload, message_array_path)
    if items is None or not items:
        return None

    total = len(items)
    offsets = _find_boundary_offsets(
        serialized_json, payload, message_array_path, items
    )
    if offsets is None:
        return None

    boundaries = {offsets[0], offsets[total]}
    boundaries.update(
        offsets[index] for index in range(batch_size, total + 1, batch_size)
    )
    return sorted(boundaries)


def build_cacheable_content(
    serialized_json: str,
    *,
    message_array_path: tuple[str, ...] = ("messages",),
    batch_size: int = 10,
) -> CacheableContent:
    """Split a serialized JSON string into cacheable text content blocks.

    The function produces OpenAI text content blocks with explicit
    ``prompt_cache_breakpoint`` annotations at stable message boundaries:
    after the stable metadata prefix, after every completed
    ``batch_size``-message batch (including a final exact batch), and
    after the last message before the changing suffix fields.
    Concatenating the ``text`` field of all blocks reproduces
    ``serialized_json`` byte-for-byte.

    Args:
        serialized_json: The original, fully serialized production JSON.
        message_array_path: Dotted path to the accumulating message array
            within the JSON. Defaults to ``("messages",)``.
        batch_size: Number of messages per completed batch. Defaults to 10.

    Returns:
        A ``CacheableContent`` with either a list of text blocks plus
        explicit caching options, or the original string with empty
        options when safe splitting is impossible.
    """
    boundaries = message_boundary_offsets(
        serialized_json,
        message_array_path=message_array_path,
        batch_size=batch_size,
    )
    if boundaries is None:
        return CacheableContent(content=serialized_json, request_options={})

    cut_points = [0, *boundaries, len(serialized_json)]
    blocks = [
        {
            "type": "text",
            "text": serialized_json[start:end],
            "prompt_cache_breakpoint": {"mode": "explicit"},
        }
        for start, end in pairwise(cut_points)
    ]
    return CacheableContent(content=blocks, request_options=_explicit_cache_options())
