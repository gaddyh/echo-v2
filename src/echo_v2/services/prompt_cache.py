"""Shared prompt-caching utility for OpenAI explicit breakpoint content blocks.

Given a fully serialized production JSON string, splits it at stable
message-array boundaries into OpenAI text content blocks with explicit
cache breakpoints. Concatenating all block text reproduces the original
JSON byte-for-byte.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

__all__ = [
    "CacheableContent",
    "build_cacheable_content",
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


def _truncated_json(payload: dict[str, Any], path: tuple[str, ...], count: int) -> str:
    """Re-serialize ``payload`` with only the first ``count`` items at ``path``.

    Preserves key order at every level. When the path target is not a list
    or is missing, returns the full serialization.
    """
    root: Any = payload
    for key in path[:-1]:
        root = root.get(key, {}) if isinstance(root, dict) else {}

    if not isinstance(root, dict) or path[-1] not in root:
        return _compact_json(payload)

    target = root[path[-1]]
    if not isinstance(target, list) or count >= len(target):
        return _compact_json(payload)

    root[path[-1]] = target[:count]
    return _compact_json(payload)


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
    total: int,
) -> dict[int, int] | None:
    """Byte offset in ``serialized`` right after each item's closing delimiter.

    Returns a mapping from item index (1-based, meaning "after N items")
    to the byte position immediately after the Nth item's closing
    ``}`` or ``]``. Returns None if the path is invalid.
    """
    items = _resolve_path(payload, path)
    if items is None:
        return None

    offsets: dict[int, int] = {
        0: _common_prefix_length(_truncated_json(payload, path, 0), serialized)
    }
    for index in range(1, total + 1):
        if index == total:
            offsets[index] = len(serialized)
            continue
        prefix = _truncated_json(payload, path, index)
        offsets[index] = _common_prefix_length(prefix, serialized)
    return offsets


def build_cacheable_content(
    serialized_json: str,
    *,
    message_array_path: tuple[str, ...] = ("messages",),
    batch_size: int = 10,
) -> CacheableContent:
    """Split a serialized JSON string into cacheable text content blocks.

    The function produces OpenAI text content blocks with explicit
    ``prompt_cache_breakpoint`` annotations at stable message boundaries.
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
    if not serialized_json or batch_size < 1:
        return CacheableContent(content=serialized_json, request_options={})

    try:
        payload = json.loads(serialized_json)
    except (json.JSONDecodeError, TypeError):
        return CacheableContent(content=serialized_json, request_options={})

    if not isinstance(payload, dict):
        return CacheableContent(content=serialized_json, request_options={})

    items = _resolve_path(payload, message_array_path)
    if items is None or not items:
        return CacheableContent(content=serialized_json, request_options={})

    total = len(items)
    offsets = _find_boundary_offsets(
        serialized_json, payload, message_array_path, total
    )
    if offsets is None:
        return CacheableContent(content=serialized_json, request_options={})

    # Boundaries: every completed batch, the end of the array, and the
    # end of the string. The end of the array (before any suffix fields
    # like window or analyzer output) is a stable cut regardless of how
    # many messages follow.
    boundary_indices = {
        index for index in range(batch_size, total + 1, batch_size) if index < total
    }

    # Find the end of the message array by comparing the full
    # serialization with one where the array is emptied.
    empty_array_json = _truncated_json(payload, message_array_path, 0)
    array_end = _common_prefix_length(empty_array_json, serialized_json)

    boundary_offsets = {offsets[index] for index in boundary_indices}
    boundary_offsets.discard(len(serialized_json))
    if array_end < len(serialized_json) and array_end > 0:
        boundary_offsets.add(array_end)

    cut_points = sorted({0, *boundary_offsets, len(serialized_json)})

    # Validate: all cut points must be distinct and within the string
    if len(cut_points) < 2:
        return CacheableContent(content=serialized_json, request_options={})

    blocks: list[dict[str, Any]] = []
    for i in range(len(cut_points) - 1):
        start = cut_points[i]
        end = cut_points[i + 1]
        text = serialized_json[start:end]
        if not text:
            return CacheableContent(content=serialized_json, request_options={})
        blocks.append(
            {
                "type": "text",
                "text": text,
                "prompt_cache_breakpoint": {"mode": "explicit"},
            }
        )

    # Final byte-for-byte validation
    joined = "".join(block["text"] for block in blocks)
    if joined != serialized_json:
        return CacheableContent(content=serialized_json, request_options={})

    return CacheableContent(content=blocks, request_options=_explicit_cache_options())
