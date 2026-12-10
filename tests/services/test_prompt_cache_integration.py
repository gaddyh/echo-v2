"""Integration tests for prompt caching across all four Guard components."""

from __future__ import annotations

import json
from typing import Any

import pytest

from echo_v2.domain.guard_simple import (
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.services.guard_exposure_analyzer import (
    ExposureAnalysisError,
    ExposureAnalyzer,
)
from echo_v2.services.guard_judge import (
    GuardJudge,
    _judge_cacheable_content,
    _serialize_judge_request,
)
from echo_v2.services.guard_simple_analyzer import (
    SimpleAnalysisError,
    SimpleSafetyAnalyzer,
)
from echo_v2.services.prompt_cache import (
    build_cacheable_content,
    message_boundary_offsets,
)


def _conversation(
    messages: int = 15, *, child_id: str = "test-child"
) -> SimpleConversation:
    from datetime import datetime, timezone

    return SimpleConversation(
        child_user_id=child_id,
        child_name="Test Child",
        chat_id="test-chat",
        chat_type="group",
        connection_id="test-conn",
        timezone="Asia/Jerusalem",
        window_start=datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc),
        window_end=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
        monitored_child_role="child",
        messages=tuple(
            SimpleConversationMessage(
                id=f"m{i}",
                sender="child" if i % 3 == 0 else "other",
                text=f"Message {i}",
            )
            for i in range(1, messages + 1)
        ),
    )


class _MockCompletions:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def parse(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        raise RuntimeError("mock — only inspecting request structure")


class _MockClient:
    def __init__(self) -> None:
        self.chat = type("Chat", (), {"completions": _MockCompletions()})()


class TestSecurityAnalyzerIntegration:
    def test_caching_disabled_sends_plain_string(self):
        client = _MockClient()
        analyzer = SimpleSafetyAnalyzer(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=False
        )
        conv = _conversation(15)
        with pytest.raises(SimpleAnalysisError):
            import asyncio

            asyncio.run(analyzer.analyze_with_raw(conv))
        call = client.chat.completions.calls[0]
        user_msg = call["messages"][1]
        assert user_msg["role"] == "user"
        assert isinstance(user_msg["content"], str)
        assert "prompt_cache_options" not in call

    def test_caching_enabled_sends_content_blocks(self):
        client = _MockClient()
        analyzer = SimpleSafetyAnalyzer(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=True
        )
        conv = _conversation(15)
        with pytest.raises(SimpleAnalysisError):
            import asyncio

            asyncio.run(analyzer.analyze_with_raw(conv))
        call = client.chat.completions.calls[0]
        user_msg = call["messages"][1]
        assert user_msg["role"] == "user"
        assert isinstance(user_msg["content"], list)
        assert all(
            block.get("prompt_cache_breakpoint") == {"mode": "explicit"}
            for block in user_msg["content"]
        )
        assert call.get("prompt_cache_options") == {"mode": "explicit"}

    def test_cached_blocks_concatenate_to_original(self):
        client = _MockClient()
        analyzer = SimpleSafetyAnalyzer(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=True
        )
        conv = _conversation(15)
        with pytest.raises(SimpleAnalysisError):
            import asyncio

            asyncio.run(analyzer.analyze_with_raw(conv))
        call = client.chat.completions.calls[0]
        blocks = call["messages"][1]["content"]
        joined = "".join(block["text"] for block in blocks)

        # Reconstruct what the uncached request would have been
        uncached_client = _MockClient()
        uncached_analyzer = SimpleSafetyAnalyzer(
            uncached_client, model="gpt-6-luna", max_retries=0, prompt_caching=False
        )
        with pytest.raises(SimpleAnalysisError):
            asyncio.run(uncached_analyzer.analyze_with_raw(conv))
        original = uncached_client.chat.completions.calls[0]["messages"][1]["content"]
        assert joined == original


class TestExposureAnalyzerIntegration:
    def test_caching_disabled_sends_plain_string(self):
        client = _MockClient()
        analyzer = ExposureAnalyzer(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=False
        )
        conv = _conversation(15)
        with pytest.raises(ExposureAnalysisError):
            import asyncio

            asyncio.run(analyzer.analyze_with_raw(conv))
        call = client.chat.completions.calls[0]
        assert isinstance(call["messages"][1]["content"], str)
        assert "prompt_cache_options" not in call

    def test_caching_enabled_sends_content_blocks(self):
        client = _MockClient()
        analyzer = ExposureAnalyzer(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=True
        )
        conv = _conversation(15)
        with pytest.raises(ExposureAnalysisError):
            import asyncio

            asyncio.run(analyzer.analyze_with_raw(conv))
        call = client.chat.completions.calls[0]
        assert isinstance(call["messages"][1]["content"], list)
        assert call.get("prompt_cache_options") == {"mode": "explicit"}


class TestGuardJudgeIntegration:
    def test_caching_disabled_sends_plain_string(self):
        client = _MockClient()
        judge = GuardJudge(
            guard_type="security",
            client=client,
            provider="openai",
            model="gpt-6-luna",
            max_retries=0,
            prompt_caching=False,
        )
        with pytest.raises((RuntimeError, ValueError)):
            import asyncio

            asyncio.run(
                judge.evaluate(
                    serialized_input=json.dumps({"messages": [{"id": "m1"}]}),
                    analyzer_output={"parent_should_know": True},
                    assessment_id="a1",
                    analyzer_model="gpt-6-luna",
                    analyzer_prompt_version="v1",
                    analyzer_version="v1",
                    analyzer_policy="policy",
                    policy_version="v1",
                    context_hash="hash",
                )
            )
        call = client.chat.completions.calls[0]
        assert isinstance(call["messages"][1]["content"], str)
        assert "prompt_cache_options" not in call

    def test_caching_enabled_sends_content_blocks(self):
        client = _MockClient()
        judge = GuardJudge(
            guard_type="security",
            client=client,
            provider="openai",
            model="gpt-6-luna",
            max_retries=0,
            prompt_caching=True,
        )
        with pytest.raises((RuntimeError, ValueError)):
            import asyncio

            asyncio.run(
                judge.evaluate(
                    serialized_input=json.dumps({"messages": [{"id": "m1"}]}),
                    analyzer_output={"parent_should_know": True},
                    assessment_id="a1",
                    analyzer_model="gpt-6-luna",
                    analyzer_prompt_version="v1",
                    analyzer_version="v1",
                    analyzer_policy="policy",
                    policy_version="v1",
                    context_hash="hash",
                )
            )
        call = client.chat.completions.calls[0]
        assert isinstance(call["messages"][1]["content"], list)
        assert call.get("prompt_cache_options") == {"mode": "explicit"}

    def test_exposure_judge_also_works_with_caching(self):
        client = _MockClient()
        judge = GuardJudge(
            guard_type="exposure",
            client=client,
            provider="openai",
            model="gpt-6-luna",
            max_retries=0,
            prompt_caching=True,
        )
        with pytest.raises((RuntimeError, ValueError)):
            import asyncio

            asyncio.run(
                judge.evaluate(
                    serialized_input=json.dumps({"messages": [{"id": "m1"}]}),
                    analyzer_output={"significant_exposure": True},
                    assessment_id="a1",
                    analyzer_model="gpt-6-luna",
                    analyzer_prompt_version="v1",
                    analyzer_version="v1",
                    analyzer_policy="policy",
                    policy_version="v1",
                    context_hash="hash",
                )
            )
        call = client.chat.completions.calls[0]
        assert isinstance(call["messages"][1]["content"], list)


class TestSharedUtilityAcrossComponents:
    def test_security_and_exposure_use_same_utility(self):
        """Both analyzers must produce blocks via the same shared function."""
        from echo_v2.services.guard_conversation_payload import (
            serialize_production_input,
        )

        conv = _conversation(15)

        security_serialized = serialize_production_input(conv, guard_type="security")
        exposure_serialized = serialize_production_input(conv, guard_type="exposure")

        security_result = build_cacheable_content(security_serialized)
        exposure_result = build_cacheable_content(exposure_serialized)

        assert isinstance(security_result.content, list)
        assert isinstance(exposure_result.content, list)

        # Both must produce valid block structures
        for result in (security_result, exposure_result):
            blocks = result.content
            assert all(block["type"] == "text" for block in blocks)
            assert all("prompt_cache_breakpoint" in block for block in blocks)
            assert result.request_options == {
                "prompt_cache_options": {"mode": "explicit"}
            }

    def test_default_flag_is_disabled(self):
        """New analyzers must default to prompt_caching=False."""
        client = _MockClient()
        analyzer = SimpleSafetyAnalyzer(client, model="gpt-6-luna")
        assert analyzer._prompt_caching is False

        exposure = ExposureAnalyzer(client, model="gpt-6-luna")
        assert exposure._prompt_caching is False


def _analyzer_payload(
    count: int,
    *,
    window_end: str = "2026-11-29T12:00:00+00:00",
    text_suffix: str = "",
) -> str:
    return json.dumps(
        {
            "monitored_child": {"user_id": "child-1", "name": "Test", "role": "child"},
            "chat": {"type": "group", "id": "chat-1"},
            "timezone": "Asia/Jerusalem",
            "messages": [
                {
                    "id": f"m{i}",
                    "sender": "child" if i % 3 == 0 else "other",
                    "text": f"Message {i}{text_suffix}",
                }
                for i in range(1, count + 1)
            ],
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


_JUDGE_POLICY = "Production analyzer policy text. " * 12


def _judge_request(
    count: int,
    *,
    window_end: str = "2026-11-29T12:00:00+00:00",
    text_suffix: str = "",
) -> tuple[str, str]:
    embedded = _analyzer_payload(count, window_end=window_end, text_suffix=text_suffix)
    request = _serialize_judge_request(
        serialized_input=embedded,
        analyzer_output={
            "parent_should_know": False,
            "evidence_message_ids": [f"m{count}"],
        },
        analyzer_policy=_JUDGE_POLICY,
    )
    return request, embedded


def _judge_block_ends(result: Any) -> list[int]:
    assert isinstance(result.content, list), "expected block list"
    ends: list[int] = []
    offset = 0
    for block in result.content:
        offset += len(block["text"])
        ends.append(offset)
    return ends


def _escape(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)[1:-1]


def _embedded_boundary_offsets(embedded: str, batch_size: int = 10) -> set[int]:
    """Independent oracle: embedded-string offsets of message boundaries."""
    array_open = embedded.index('"messages":[') + len('"messages":[')
    messages = json.loads(embedded)["messages"]
    total = len(messages)
    sizes = [
        len(json.dumps(m, ensure_ascii=False, separators=(",", ":"))) for m in messages
    ]

    def after(k: int) -> int:
        return array_open + sum(sizes[:k]) + (k - 1)

    ends = {array_open}
    ends.update(after(k) for k in range(batch_size, total + 1, batch_size))
    ends.add(after(total))
    return ends


def _map_embedded_offsets(request: str, embedded: str, offsets: set[int]) -> set[int]:
    marker = '"production_analyzer_input":"'
    start = request.index(marker) + len(marker)
    return {start + len(_escape(embedded[:offset])) for offset in offsets}


class TestJudgeIncrementalBreakpoints:
    """Defect 2: judges need breakpoints inside the embedded analyzer input.

    The judge request embeds the analyzer input as an escaped JSON string;
    breakpoints must map to message-array boundaries inside that string so
    growing conversations reuse cached prefixes, instead of the single
    breakpoint after the whole (always-changing) analyzer input.
    """

    def test_judge_request_has_incremental_breakpoints(self):
        request, embedded = _judge_request(25)
        result = _judge_cacheable_content(request)
        ends = _judge_block_ends(result)

        expected = _map_embedded_offsets(
            request, embedded, _embedded_boundary_offsets(embedded)
        )
        expected.add(request.index(',"production_analyzer_output":'))
        expected.add(len(request))

        assert len(ends) >= 5, f"only {len(ends)} blocks for 25-message judge"
        assert sorted(ends) == sorted(expected)

    def test_judge_blocks_concatenate_byte_for_byte(self):
        request, _ = _judge_request(25)
        result = _judge_cacheable_content(request)
        assert isinstance(result.content, list)
        joined = "".join(block["text"] for block in result.content)
        assert joined == request

    def test_judge_completed_blocks_stable_as_conversation_grows(self):
        request_20, _ = _judge_request(20)
        request_30, _ = _judge_request(30, window_end="2026-11-29T14:00:00+00:00")

        blocks_20 = _judge_cacheable_content(request_20).content
        blocks_30 = _judge_cacheable_content(request_30).content
        assert isinstance(blocks_20, list) and isinstance(blocks_30, list)

        texts_20 = [block["text"] for block in blocks_20]
        texts_30 = [block["text"] for block in blocks_30]

        # Policy + metadata block, the m1-10 batch and the m11-20 batch
        # must be byte-identical; only the trailing blocks may change.
        assert texts_30[:3] == texts_20[:3]
        assert texts_20[3] != texts_30[3]

    def test_judge_breakpoints_survive_json_escaping(self):
        request, embedded = _judge_request(
            25, text_suffix=' quote " backslash \\ newline \n שלום 🎉'
        )
        result = _judge_cacheable_content(request)
        ends = _judge_block_ends(result)

        expected = _map_embedded_offsets(
            request, embedded, _embedded_boundary_offsets(embedded)
        )
        expected.add(request.index(',"production_analyzer_output":'))
        expected.add(len(request))

        assert sorted(ends) == sorted(expected)
        joined = "".join(block["text"] for block in result.content)
        assert joined == request

    def test_judge_window_change_reuses_message_batches(self):
        request_a, _ = _judge_request(25)
        request_b, _ = _judge_request(25, window_end="2026-11-29T16:45:00+00:00")

        ends_a = _judge_block_ends(_judge_cacheable_content(request_a))
        ends_b = _judge_block_ends(_judge_cacheable_content(request_b))
        assert ends_a == ends_b

        blocks_a = _judge_cacheable_content(request_a).content
        blocks_b = _judge_cacheable_content(request_b).content
        texts_a = [block["text"] for block in blocks_a]
        texts_b = [block["text"] for block in blocks_b]
        # All blocks through the last message stay identical; the
        # embedded window tail and analyzer output blocks change.
        assert texts_a[:-2] == texts_b[:-2]
        assert texts_a[-2:] != texts_b[-2:]

    def test_judge_fallback_on_missing_embedded_input(self):
        request = json.dumps(
            {"production_analyzer_policy": "p", "production_analyzer_output": {}},
            separators=(",", ":"),
        )
        result = _judge_cacheable_content(request)
        assert result.content == request
        assert result.request_options == {}


class TestAnalyzerIncrementalBlocks:
    """The wired analyzers must emit incremental batch blocks."""

    @pytest.mark.parametrize(
        ("analyzer_cls", "error_cls"),
        [
            (SimpleSafetyAnalyzer, SimpleAnalysisError),
            (ExposureAnalyzer, ExposureAnalysisError),
        ],
    )
    def test_40_message_conversation_produces_batch_blocks(
        self, analyzer_cls: type, error_cls: type[Exception]
    ):
        import asyncio

        client = _MockClient()
        analyzer = analyzer_cls(
            client, model="gpt-6-luna", max_retries=0, prompt_caching=True
        )
        conv = _conversation(40)
        with pytest.raises(error_cls):
            asyncio.run(analyzer.analyze_with_raw(conv))
        call = client.chat.completions.calls[0]
        blocks = call["messages"][1]["content"]
        assert isinstance(blocks, list)
        assert len(blocks) == 6, (
            f"expected metadata + 4 batches + suffix, got {len(blocks)}"
        )
        joined = "".join(block["text"] for block in blocks)
        uncached_client = _MockClient()
        uncached = analyzer_cls(
            uncached_client, model="gpt-6-luna", max_retries=0, prompt_caching=False
        )
        with pytest.raises(error_cls):
            asyncio.run(uncached.analyze_with_raw(conv))
        original = uncached_client.chat.completions.calls[0]["messages"][1]["content"]
        assert joined == original


class TestProductionPathUnity:
    """All four components must derive breakpoints from the shared utility.

    Permanent regression requirement (docs/operations/ai-costs.md): cache
    benchmarks and experiments exercise the exact production
    request-building path. These tests fail if any component stops
    routing through ``build_cacheable_content`` / the shared
    ``message_boundary_offsets`` computation, so a drift between the
    benchmarked and the served request can never reappear silently.
    """

    @pytest.mark.parametrize("guard_type", ["security", "exposure"])
    def test_analyzer_blocks_equal_shared_utility_output(self, guard_type: str):
        import asyncio

        from echo_v2.services.guard_conversation_payload import (
            serialize_production_input,
        )

        conv = _conversation(35)
        client = _MockClient()
        if guard_type == "security":
            analyzer = SimpleSafetyAnalyzer(
                client, model="gpt-6-luna", max_retries=0, prompt_caching=True
            )
            error_cls = SimpleAnalysisError
        else:
            analyzer = ExposureAnalyzer(
                client, model="gpt-6-luna", max_retries=0, prompt_caching=True
            )
            error_cls = ExposureAnalysisError
        with pytest.raises(error_cls):
            asyncio.run(analyzer.analyze_with_raw(conv))

        sent = client.chat.completions.calls[0]["messages"][1]["content"]
        expected = build_cacheable_content(
            serialize_production_input(conv, guard_type=guard_type)
        ).content
        assert sent == expected

    def test_judge_blocks_equal_shared_utility_boundaries(self):
        request, embedded = _judge_request(25)
        result = _judge_cacheable_content(request)
        ends = _judge_block_ends(result)

        mapped = _map_embedded_offsets(
            request, embedded, set(message_boundary_offsets(embedded))
        )
        mapped.add(request.index(',"production_analyzer_output":'))
        mapped.add(len(request))
        assert ends == sorted(mapped)
