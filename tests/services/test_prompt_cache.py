"""Unit tests for the shared prompt-caching utility API contract."""

from __future__ import annotations

import json

from echo_v2.services.prompt_cache import CacheableContent, build_cacheable_content


def _make_payload(
    messages: list[dict], *, window_end: str = "2026-11-29T12:00:00+00:00"
) -> str:
    return json.dumps(
        {
            "monitored_child": {"user_id": "child-1", "name": "Test", "role": "child"},
            "chat": {"type": "group", "id": "chat-1"},
            "timezone": "Asia/Jerusalem",
            "messages": messages,
            "window": {
                "start": "2026-11-29T00:00:00+00:00",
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
        result_20 = build_cacheable_content(serialized_20)
        blocks_20 = _get_text_blocks(result_20)

        serialized_30 = _make_payload(base_messages + _make_messages(10)[20:])
        result_30 = build_cacheable_content(serialized_30)
        blocks_30 = _get_text_blocks(result_30)

        # The first block (metadata + first batch) must be identical
        assert blocks_20[0] == blocks_30[0], "first batch block differs"

    def test_first_batch_identical_across_10_20_30_50(self):
        serialized_10 = _make_payload(_make_messages(10))
        serialized_20 = _make_payload(_make_messages(20))
        serialized_30 = _make_payload(_make_messages(30))
        serialized_50 = _make_payload(_make_messages(50))

        block_10 = _get_text_blocks(build_cacheable_content(serialized_10))[0]
        block_20 = _get_text_blocks(build_cacheable_content(serialized_20))[0]
        block_30 = _get_text_blocks(build_cacheable_content(serialized_30))[0]
        block_50 = _get_text_blocks(build_cacheable_content(serialized_50))[0]

        assert block_10 == block_20 == block_30 == block_50


class TestBoundaryPlacement:
    def test_breakpoint_before_closing_array_delimiter(self):
        serialized = _make_payload(_make_messages(10))
        result = build_cacheable_content(serialized)
        blocks = _get_text_blocks(result)

        # With 10 messages and batch_size=10, there should be a block
        # ending at message 10's closing brace, before the array `]`
        # and before any window metadata.
        # The array close is at the position of `]` in the serialized string.
        array_close = serialized.rfind('],"window"')
        assert array_close > 0

        # At least one block must end before the array close
        block_ends = []
        offset = 0
        for text in blocks:
            offset += len(text)
            block_ends.append(offset)
        assert any(end <= array_close for end in block_ends), (
            f"no block ends before array close at {array_close}; "
            f"block ends: {block_ends}"
        )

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
        # With batch_size=5, boundaries at 5,10,15,20,25,30 plus array_end
        # Should produce more blocks than batch_size=10
        result_10 = build_cacheable_content(serialized, batch_size=10)
        blocks_10 = _get_text_blocks(result_10)
        assert len(blocks) >= len(blocks_10)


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
