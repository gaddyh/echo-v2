"""Unit tests for the shared prompt-caching utility API contract."""

from __future__ import annotations

import json

from echo_v2.services.prompt_cache import CacheableContent, build_cacheable_content


def _make_payload(
    messages: list[dict],
    *,
    window_end: str = "2026-11-29T12:00:00+00:00",
    window_start: str = "2026-11-29T00:00:00+00:00",
) -> str:
    return json.dumps(
        {
            "monitored_child": {"user_id": "child-1", "name": "Test", "role": "child"},
            "chat": {"type": "group", "id": "chat-1"},
            "timezone": "Asia/Jerusalem",
            "messages": messages,
            "window": {
                "start": window_start,
                "end": window_end,
                "truncated": False,
                "omitted_message_count": 0,
            },
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _make_messages(count: int) -> list[dict]:
    return [
        {
            "id": f"m{i}",
            "sender": "child" if i % 3 == 0 else "other",
            "text": f"Message {i}",
        }
        for i in range(1, count + 1)
    ]


def _get_text_blocks(result: CacheableContent) -> list[str]:
    assert isinstance(result.content, list), "expected block list"
    return [block["text"] for block in result.content]


def _block_ends(blocks: list[str]) -> list[int]:
    ends: list[int] = []
    offset = 0
    for text in blocks:
        offset += len(text)
        ends.append(offset)
    return ends


def _expected_block_ends(
    serialized: str, messages: list[dict], *, batch_size: int = 10
) -> list[int]:
    """Independent oracle for block-end offsets.

    Recomputes where breakpoints must land by re-serializing each message
    on its own and walking the array layout, without reusing any utility
    logic under test.
    """
    array_open = serialized.index('"messages":[') + len('"messages":[')
    sizes = [
        len(json.dumps(m, ensure_ascii=False, separators=(",", ":"))) for m in messages
    ]

    def after(k: int) -> int:
        return array_open + sum(sizes[:k]) + (k - 1)

    total = len(messages)
    ends = {array_open}
    ends.update(after(k) for k in range(batch_size, total + 1, batch_size))
    ends.add(after(total))
    ends.add(len(serialized))
    return sorted(ends)


class TestByteForByteEquality:
    def test_reproduces_original_at_various_message_counts(self):
        for count in (1, 5, 10, 11, 20, 25, 30, 50, 100):
            serialized = _make_payload(_make_messages(count))
            result = build_cacheable_content(serialized)
            joined = "".join(_get_text_blocks(result))
            assert joined == serialized, f"failed at {count} messages"

    def test_zero_messages_falls_back_to_original(self):
        serialized = _make_payload([])
        result = build_cacheable_content(serialized)
        assert result.content == serialized
        assert result.request_options == {}

    def test_reproduces_original_with_nested_path(self):
        payload = {
            "wrapper": {"inner": {"messages": _make_messages(15)}},
            "suffix": "tail",
        }
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        result = build_cacheable_content(
            serialized, message_array_path=("wrapper", "inner", "messages")
        )
        joined = "".join(_get_text_blocks(result))
        assert joined == serialized

    def test_empty_string_falls_back(self):
        result = build_cacheable_content("")
        assert result.content == ""
        assert result.request_options == {}

    def test_invalid_json_falls_back(self):
        result = build_cacheable_content("not json at all {")
        assert result.content == "not json at all {"
        assert result.request_options == {}


class TestAppendStability:
    def test_completed_blocks_identical_when_messages_appended(self):
        base_messages = _make_messages(20)
        serialized_20 = _make_payload(base_messages)
        blocks_20 = _get_text_blocks(build_cacheable_content(serialized_20))

        appended = base_messages + _make_messages(30)[20:]
        assert len(appended) == 30
        serialized_30 = _make_payload(appended, window_end="2026-11-29T13:00:00+00:00")
        blocks_30 = _get_text_blocks(build_cacheable_content(serialized_30))

        # Every completed block (stable metadata + full message batches)
        # must stay byte-identical as the conversation grows; only the
        # trailing suffix block (window fields) may change.
        assert len(blocks_20) == 4  # metadata, two batches, window suffix
        completed_20 = blocks_20[:-1]
        assert blocks_30[: len(completed_20)] == completed_20

    def test_first_batch_identical_across_10_20_30_50(self):
        serialized_10 = _make_payload(_make_messages(10))
        serialized_20 = _make_payload(_make_messages(20))
        serialized_30 = _make_payload(_make_messages(30))
        serialized_50 = _make_payload(_make_messages(50))

        first_batches = [
            _get_text_blocks(build_cacheable_content(serialized))[1]
            for serialized in (
                serialized_10,
                serialized_20,
                serialized_30,
                serialized_50,
            )
        ]
        assert len(set(first_batches)) == 1


class TestBoundaryPlacement:
    def test_breakpoint_before_closing_array_delimiter(self):
        serialized = _make_payload(_make_messages(10))
        result = build_cacheable_content(serialized)
        blocks = _get_text_blocks(result)

        # With 10 messages and batch_size=10, a block must end exactly at
        # message 10's closing brace — the position of the array's `]` —
        # so the completed batch is cached separately from the window
        # suffix that follows.
        array_close = serialized.rfind('],"window"')
        assert array_close > 0
        assert array_close in _block_ends(blocks)

    def test_breakpoint_not_inside_message_text(self):
        serialized = _make_payload(_make_messages(25))
        result = build_cacheable_content(serialized)
        blocks = _get_text_blocks(result)

        # Verify each block, when parsed together, produces valid JSON
        joined = "".join(blocks)
        parsed = json.loads(joined)
        assert len(parsed["messages"]) == 25

    def test_batch_size_respected(self):
        serialized = _make_payload(_make_messages(35))
        result = build_cacheable_content(serialized, batch_size=5)
        blocks = _get_text_blocks(result)
        # batch_size=5: metadata block, batches at 5..30, the partial
        # 31-35 batch, and the window suffix.
        result_10 = build_cacheable_content(serialized, batch_size=10)
        blocks_10 = _get_text_blocks(result_10)
        assert len(blocks) == 9
        assert len(blocks_10) == 6


class TestNoModification:
    def test_field_names_unchanged(self):
        serialized = _make_payload(_make_messages(15))
        result = build_cacheable_content(serialized)
        joined = "".join(_get_text_blocks(result))
        assert json.loads(joined) == json.loads(serialized)

    def test_unicode_content_preserved(self):
        messages = [
            {"id": f"m{i}", "sender": "child", "text": f"שלום {i} 🎉 мир"}
            for i in range(1, 16)
        ]
        serialized = _make_payload(messages)
        result = build_cacheable_content(serialized)
        joined = "".join(_get_text_blocks(result))
        assert joined == serialized


class TestIncrementalBoundaries:
    """Defect 1: batch breakpoints must land after each message batch.

    A 40-message conversation with the default batch size must produce
    breakpoints after messages 10, 20, 30 and 40 — not a single block
    containing the whole message array.
    """

    def test_40_messages_produce_incremental_batch_blocks(self):
        messages = _make_messages(40)
        serialized = _make_payload(messages)
        result = build_cacheable_content(serialized)
        blocks = _get_text_blocks(result)

        assert len(blocks) >= 5, f"only {len(blocks)} blocks for 40 messages"
        assert _block_ends(blocks) == _expected_block_ends(serialized, messages)

    def test_exact_batch_multiple_includes_final_batch_boundary(self):
        messages = _make_messages(10)
        serialized = _make_payload(messages)
        result = build_cacheable_content(serialized)
        blocks = _get_text_blocks(result)

        assert _block_ends(blocks) == _expected_block_ends(serialized, messages)

    def test_non_multiple_total_cuts_at_array_content_end(self):
        messages = _make_messages(45)
        serialized = _make_payload(messages)
        result = build_cacheable_content(serialized)
        blocks = _get_text_blocks(result)

        assert _block_ends(blocks) == _expected_block_ends(serialized, messages)

    def test_short_history_still_cuts_after_last_message(self):
        messages = _make_messages(5)
        serialized = _make_payload(messages)
        result = build_cacheable_content(serialized)
        blocks = _get_text_blocks(result)

        assert _block_ends(blocks) == _expected_block_ends(serialized, messages)


class TestGrowthStability:
    """Breakpoint blocks must survive the real conversation change modes."""

    def test_window_end_change_preserves_all_message_blocks(self):
        messages = _make_messages(25)
        serialized_a = _make_payload(messages)
        serialized_b = _make_payload(messages, window_end="2026-11-29T15:30:00+00:00")

        blocks_a = _get_text_blocks(build_cacheable_content(serialized_a))
        blocks_b = _get_text_blocks(build_cacheable_content(serialized_b))

        # Everything up to and including the last message must be
        # byte-identical; only the window suffix block may differ.
        assert blocks_a[:-1] == blocks_b[:-1]
        assert blocks_a[-1] != blocks_b[-1]

    def test_message_edit_keeps_untouched_batch_blocks_identical(self):
        messages = _make_messages(20)
        edited = [dict(m) for m in messages]
        edited[4]["text"] = "edited message text with שלום 🎉"

        serialized = _make_payload(messages)
        serialized_edited = _make_payload(edited)

        blocks = _get_text_blocks(build_cacheable_content(serialized))
        blocks_edited = _get_text_blocks(build_cacheable_content(serialized_edited))

        # Stable metadata prefix and the untouched m11-20 batch stay
        # byte-identical; only the batch containing the edit changes.
        assert blocks[0] == blocks_edited[0]
        assert blocks[1] != blocks_edited[1]
        assert blocks[2] == blocks_edited[2]

    def test_day_rollover_keeps_only_metadata_prefix(self):
        day_one = _make_payload(_make_messages(20))
        day_two = _make_payload(
            [
                {"id": f"d2-{i}", "sender": "other", "text": f"Day two {i}"}
                for i in range(1, 21)
            ],
            window_start="2026-11-30T00:00:00+00:00",
            window_end="2026-11-30T12:00:00+00:00",
        )

        blocks_one = _get_text_blocks(build_cacheable_content(day_one))
        blocks_two = _get_text_blocks(build_cacheable_content(day_two))

        assert blocks_one[0] == blocks_two[0]
        assert blocks_one[1] != blocks_two[1]


class TestDeterminism:
    def test_same_input_produces_same_output(self):
        serialized = _make_payload(_make_messages(20))
        result_1 = build_cacheable_content(serialized)
        result_2 = build_cacheable_content(serialized)
        assert result_1.content == result_2.content
        assert result_1.request_options == result_2.request_options

    def test_stateless(self):
        serialized = _make_payload(_make_messages(20))
        # Call multiple times interleaved with different inputs
        result_a1 = build_cacheable_content(serialized)
        other = _make_payload(_make_messages(5), window_end="2026-12-01T00:00:00+00:00")
        build_cacheable_content(other)
        result_a2 = build_cacheable_content(serialized)
        assert result_a1.content == result_a2.content


class TestFallback:
    def test_missing_messages_key_falls_back(self):
        serialized = json.dumps({"foo": "bar"}, separators=(",", ":"))
        result = build_cacheable_content(serialized)
        assert result.content == serialized
        assert result.request_options == {}

    def test_non_list_messages_falls_back(self):
        serialized = json.dumps({"messages": "not a list"}, separators=(",", ":"))
        result = build_cacheable_content(serialized)
        assert result.content == serialized
        assert result.request_options == {}

    def test_empty_messages_falls_back(self):
        serialized = json.dumps({"messages": []}, separators=(",", ":"))
        result = build_cacheable_content(serialized)
        assert result.content == serialized
        assert result.request_options == {}

    def test_non_dict_root_falls_back(self):
        serialized = json.dumps([1, 2, 3], separators=(",", ":"))
        result = build_cacheable_content(serialized)
        assert result.content == serialized
        assert result.request_options == {}

    def test_nested_path_missing_falls_back(self):
        serialized = _make_payload(_make_messages(10))
        result = build_cacheable_content(
            serialized, message_array_path=("nonexistent", "path")
        )
        assert result.content == serialized
        assert result.request_options == {}


class TestRequestOptions:
    def test_explicit_mode_enabled(self):
        serialized = _make_payload(_make_messages(10))
        result = build_cacheable_content(serialized)
        assert result.request_options == {"prompt_cache_options": {"mode": "explicit"}}

    def test_fallback_has_no_options(self):
        result = build_cacheable_content("")
        assert result.request_options == {}

    def test_options_dict_is_independent(self):
        serialized = _make_payload(_make_messages(10))
        result_1 = build_cacheable_content(serialized)
        result_2 = build_cacheable_content(serialized)
        result_1.request_options["prompt_cache_options"]["mode"] = "modified"
        assert result_2.request_options["prompt_cache_options"]["mode"] == "explicit"


class TestJudgePayload:
    def test_judge_style_payload(self):
        """Judge payload embeds serialized analyzer input as a string."""
        inner = _make_payload(_make_messages(12))
        judge_payload = json.dumps(
            {
                "production_analyzer_policy": "policy text",
                "production_analyzer_input": inner,
                "production_analyzer_output": {"result": "ok"},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        result = build_cacheable_content(judge_payload)
        # The judge payload's "messages" is inside the embedded string,
        # not at the top level, so this falls back or uses top-level
        # (which is empty). Either way, byte-for-byte must hold.
        if isinstance(result.content, list):
            joined = "".join(_get_text_blocks(result))
            assert joined == judge_payload
        else:
            assert result.content == judge_payload

    def test_judge_payload_with_direct_messages(self):
        """Judge with direct message array (alternative structure)."""
        payload = {
            "policy": "text",
            "messages": _make_messages(15),
            "output": {"decision": True},
        }
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        result = build_cacheable_content(serialized)
        joined = "".join(_get_text_blocks(result))
        assert joined == serialized

    def test_unicode_escaped_serialization_falls_back(self):
        """ensure_ascii=True JSON re-serializes differently than compact.

        The item-size arithmetic assumes the compact layout; an escaped
        serialization must fall back rather than place breakpoints at
        arbitrary offsets.
        """
        payload = {
            "messages": [
                {"id": f"m{i}", "sender": "child", "text": f"שלום {i} 🎉"}
                for i in range(1, 26)
            ],
            "window": {"end": "2026-12-11T12:00:00+00:00"},
        }
        serialized = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
        result = build_cacheable_content(serialized)
        assert result.content == serialized
        assert result.request_options == {}

    def test_whitespace_layout_falls_back(self):
        serialized = ' {"messages": [{"id": "m1"}, {"id": "m2"}]}'
        result = build_cacheable_content(serialized)
        assert result.content == serialized
        assert result.request_options == {}

    def test_space_before_separator_falls_back(self):
        serialized = '{"messages":[{"id":"m1"} , {"id":"m2"}]}'
        result = build_cacheable_content(serialized)
        assert result.content == serialized
        assert result.request_options == {}

    def test_item_size_drift_cancelling_at_array_end_falls_back(self):
        # Escaped unicode re-serializes shorter and non-canonical numbers
        # longer; here the drift cancels exactly at the array end, so the
        # closing-bracket check passes but an intermediate boundary lands
        # mid-item — the per-item separator check must reject it.
        serialized = '{"messages":[{"t":"a\\u00e9"},{"n":1e2},{"n":1e3}]}'
        result = build_cacheable_content(serialized)
        assert result.content == serialized
        assert result.request_options == {}

    def test_non_canonical_number_falls_back(self):
        # 1e2 parses to 100.0 and re-serializes longer, shifting the
        # computed offsets past the end of the original string.
        serialized = '{"messages":[{"n":1e2}]}'
        result = build_cacheable_content(serialized)
        assert result.content == serialized
        assert result.request_options == {}


class TestCommonPrefixLength:
    def test_prefix_relationship_returns_min_length(self):
        from echo_v2.services.prompt_cache import _common_prefix_length

        assert _common_prefix_length("abc", "abcdef") == 3
        assert _common_prefix_length("abcdef", "abc") == 3
        assert _common_prefix_length("abc", "abc") == 3
        assert _common_prefix_length("abcd", "abce") == 3
        assert _common_prefix_length("", "abc") == 0
