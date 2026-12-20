"""Tests for the request-local short message identifier translation."""

from __future__ import annotations

import json

import pytest

from echo_v2.services.guard_judge import (
    GuardJudge,
    SecurityJudgeOutput,
    _judge_static_prefix_blocks,
    _serialize_judge_request,
    _validate_evidence,
)
from echo_v2.services.llm_identifiers import (
    restore_ids,
    short_id_view,
    translate_analyzer_output,
)

UUID_A = "322325de-fac0-54ce-b236-c6f23a078843"
UUID_B = "5f5db8e8-ce42-573c-9d3b-abdfab43db89"
UUID_C = "af59d1ef-666d-54d4-a7c2-a5ddaab16461"
INJECTED = "11111111-2222-3333-4444-555555555555"


def serialized(*ids: str) -> str:
    return json.dumps(
        {
            "monitored_child": {"user_id": "child-1", "role": "child"},
            "chat": {"type": "group", "id": "chat-1"},
            "timezone": "Asia/Jerusalem",
            "messages": [
                {"id": message_id, "sender": "other", "text": f"text {index}"}
                for index, message_id in enumerate(ids)
            ],
            "window": {"start": "2026-12-10", "end": "2026-12-10"},
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def test_translation_maps_uuids_to_positional_short_ids() -> None:
    original = serialized(UUID_A, UUID_B, UUID_C)
    view = short_id_view(original)

    assert view.forward == {UUID_A: "M1", UUID_B: "M2", UUID_C: "M3"}
    assert view.reverse == {"M1": UUID_A, "M2": UUID_B, "M3": UUID_C}
    payload = json.loads(view.translated_input)
    assert [message["id"] for message in payload["messages"]] == ["M1", "M2", "M3"]
    # Everything except the message IDs is byte-preserved.
    assert json.loads(view.translated_input)["timezone"] == "Asia/Jerusalem"


def test_translation_round_trip_preserves_the_original_bytes() -> None:
    original = serialized(UUID_A, UUID_B)
    view = short_id_view(original)

    restored = view.translated_input
    for short, original_id in view.reverse.items():
        restored = restored.replace(f'"id":"{short}"', f'"id":"{original_id}"')
    assert restored == original


def test_translation_is_append_stable() -> None:
    before = short_id_view(serialized(UUID_A, UUID_B))
    after = short_id_view(serialized(UUID_A, UUID_B, UUID_C))

    assert after.forward[UUID_A] == before.forward[UUID_A] == "M1"
    assert after.forward[UUID_B] == before.forward[UUID_B] == "M2"
    assert after.forward[UUID_C] == "M3"
    # Prompt-cache prefix property: appending a message leaves every
    # prior byte unchanged — the serialized payloads diverge exactly at
    # the message-array `]` -> `,` transition, after the full last
    # message of the shorter payload (same property the production
    # payload-order audit recorded in BASELINE.md).
    common = 0
    for old, new in zip(before.translated_input, after.translated_input):
        if old != new:
            break
        common += 1
    assert before.translated_input[common] == "]"
    assert after.translated_input[common] == ","
    assert before.translated_input[:common].endswith('"text":"text 1"}')


def test_translation_is_idempotent_for_short_ids() -> None:
    already_short = serialized("M1", "M2")
    view = short_id_view(already_short)

    assert view.translated_input == already_short
    assert view.forward == {"M1": "M1", "M2": "M2"}


def test_translation_is_deterministic_and_request_local() -> None:
    original = serialized(UUID_A, UUID_B)
    first = short_id_view(original)
    second = short_id_view(original)

    assert first.translated_input == second.translated_input
    assert first.forward == second.forward


def test_reordered_messages_get_a_consistent_per_request_mapping() -> None:
    # Production inputs are chronological (the repository returns messages
    # in order), so the positional mapping is stable across requests. A
    # differently ordered array is a different request; the translation
    # stays internally consistent within it.
    view = short_id_view(serialized(UUID_B, UUID_A))

    assert view.forward == {UUID_B: "M1", UUID_A: "M2"}
    payload = json.loads(view.translated_input)
    assert [message["id"] for message in payload["messages"]] == ["M1", "M2"]
    assert restore_ids(["M1"], view) == [UUID_B]


def test_unknown_output_ids_translate_to_distinct_absent_short_ids() -> None:
    view = short_id_view(serialized(UUID_A, UUID_B, UUID_C))
    translated = translate_analyzer_output(
        {"evidence_message_ids": [UUID_A, INJECTED, UUID_B, INJECTED]},
        view,
    )

    assert translated["evidence_message_ids"] == ["M1", "M4", "M2", "M4"]
    assert "M4" not in view.reverse
    # Known IDs keep their position; the unknown ID maps to one
    # deterministic absent short ID (beyond the input's range).
    other = translate_analyzer_output(
        {"evidence_message_ids": [INJECTED, "another-unknown"]}, view
    )
    assert other["evidence_message_ids"] == ["M4", "M5"]
    assert set(other["evidence_message_ids"]).isdisjoint(view.reverse)


def test_intentionally_invalid_evidence_remains_invalid_after_translation() -> None:
    view = short_id_view(serialized(UUID_A))
    translated = translate_analyzer_output({"evidence_message_ids": [INJECTED]}, view)
    output = SecurityJudgeOutput(
        verdict="incorrect",
        score=0.0,
        failure_categories=["evidence_unsupported"],
        explanation="The analyzer cited an absent message.",
        expected_correction={
            "decision": True,
            "category": None,
            "child_role": None,
            "evidence_message_ids": [],
        },
        evidence_message_ids=list(translated["evidence_message_ids"]),
    )

    with pytest.raises(ValueError, match="cited IDs outside"):
        _validate_evidence(output, view.translated_input)


def test_restore_preserves_semantic_evidence_references() -> None:
    original = serialized(UUID_A, UUID_B, UUID_C)
    view = short_id_view(original)

    # A model citation of M2 refers to the second message; the restore
    # maps it back to exactly that message's original ID.
    assert restore_ids(["M2"], view) == [UUID_B]
    assert restore_ids(["M1", "M3"], view) == [UUID_A, UUID_C]
    # Unknown IDs pass through unchanged (validation rejects them first).
    assert restore_ids(["M9", "nonsense"], view) == ["M9", "nonsense"]


def test_malformed_input_passes_through_unchanged() -> None:
    for bad in (
        "not json",
        "{}",
        '{"messages": "nope"}',
        "",
        '{"messages":[{"id":123,"sender":"other","text":"x"}]}',
        '{"messages":[{"sender":"other","text":"x"}]}',
        '{"messages":[{"id":"","sender":"other","text":"x"}]}',
    ):
        view = short_id_view(bad)
        assert view.translated_input == bad
        assert view.forward == {} and view.reverse == {}


def test_duplicate_message_ids_fail_closed_to_pass_through() -> None:
    # Duplicate IDs would give one short ID to multiple message
    # positions; the translator refuses to silently translate ambiguous
    # input and passes it through so the judge sees the raw payload and
    # the strict evidence validation remains the sole authority.
    original = serialized(UUID_A, UUID_B, UUID_A)
    view = short_id_view(original)

    assert view.translated_input == original
    assert view.forward == {} and view.reverse == {}


def test_late_arriving_message_inserted_before_existing_messages() -> None:
    """A message inserted before existing ones remaps every position.

    The mapping stays request-correct — the model always sees a
    consistent M1..Mn view of the exact payload it was given, and
    citations restore to that request's own IDs — but the serialized
    prefix changes (the inserted message shifts every later short ID),
    so provider prompt caches keyed on the previous prefix miss.
    Production windows append chronologically (the repository returns
    messages in order), so insertion-before is not the steady-state
    path; this documents the behavior if it ever occurs.
    """
    before = short_id_view(serialized(UUID_A, UUID_B))
    after = short_id_view(serialized(UUID_C, UUID_A, UUID_B))

    # Positions remap: the inserted first message takes M1 and shifts
    # the earlier messages to M2/M3.
    assert after.forward == {UUID_C: "M1", UUID_A: "M2", UUID_B: "M3"}
    assert restore_ids(["M1"], after) == [UUID_C]
    assert restore_ids(["M2", "M3"], after) == [UUID_A, UUID_B]
    # Request correctness: every citation restores to an ID present in
    # THIS request's original input.
    assert set(restore_ids(["M1", "M2", "M3"], after)) == {
        UUID_C,
        UUID_A,
        UUID_B,
    }
    # The serialized prefix differs — the cache-prefix property holds
    # only for appends, not insertions before existing messages.
    common = 0
    for old, new in zip(before.translated_input, after.translated_input):
        if old != new:
            break
        common += 1
    assert common < len(before.translated_input)
    assert before.translated_input[common] != after.translated_input[common]


def test_translated_request_keeps_prompt_cache_split_markers() -> None:
    view = short_id_view(serialized(UUID_A, UUID_B))
    translated_output = translate_analyzer_output(
        {"parent_should_know": True, "evidence_message_ids": [UUID_A]}, view
    )
    request = _serialize_judge_request(
        serialized_input=view.translated_input,
        analyzer_output=translated_output,
        analyzer_policy="policy",
    )
    blocks = _judge_static_prefix_blocks(request)

    assert blocks is not None
    texts = [block["text"] for block in blocks]
    # The static-prefix split: the breakpoint block ends exactly where the
    # conversation-specific embedded input begins.
    assert len(texts) == 2
    assert texts[0].endswith(',"production_analyzer_input":"')
    # The embedded input is JSON-escaped inside the judge request; the
    # short IDs are present and the original UUIDs are absent.
    joined = "".join(texts)
    assert '\\"id\\":\\"M1\\"' in joined
    assert UUID_A not in joined
    assert joined == request


@pytest.mark.asyncio
async def test_judge_restores_original_ids_in_persisted_evaluations() -> None:
    from unittest.mock import AsyncMock, MagicMock

    parsed = SecurityJudgeOutput(
        verdict="incorrect",
        score=0.0,
        failure_categories=["potential_false_negative"],
        explanation="The negative assessment misses the pattern.",
        expected_correction={
            "decision": True,
            "category": None,
            "child_role": "target",
            "evidence_message_ids": ["M2"],
        },
        evidence_message_ids=["M1", "M2"],
    )
    client = MagicMock()
    client.chat.completions.parse = AsyncMock(return_value=_response(parsed))
    judge = GuardJudge(
        guard_type="security", client=client, model="gpt-test", max_retries=0
    )
    original_input = serialized(UUID_A, UUID_B)
    analyzer_output = {
        "parent_should_know": False,
        "evidence_message_ids": [UUID_A],
    }

    result = await judge.evaluate(
        serialized_input=original_input,
        analyzer_output=analyzer_output,
        assessment_id="assessment-1",
        analyzer_model="model",
        analyzer_prompt_version="p",
        analyzer_version="a",
        analyzer_policy="policy",
        policy_version="pv",
        context_hash="hash",
    )

    # The persisted evaluation carries ORIGINAL IDs, both top-level and
    # in the correction — never the short LLM-facing form.
    assert result.evidence_message_ids == (UUID_A, UUID_B)
    assert result.expected_correction is not None
    assert result.expected_correction.evidence_message_ids == (UUID_B,)


def _response(parsed: SecurityJudgeOutput) -> object:
    from types import SimpleNamespace

    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="", parsed=parsed))],
        usage=None,
    )


# --- Universal (Previous/Latest) input format ------------------------------

UNIVERSAL_INPUT = json.dumps(
    {
        "context": {
            "chat_type": "group",
            "chat_name": "Chat",
            "monitored_child_name": "Noa",
            "local_datetime": "2026-12-20T12:00:00",
        },
        "previous_messages": [
            {
                "id": UUID_A,
                "date": "2026-12-20",
                "time": "11:00:00",
                "sender": "P1",
                "text": "a",
            }
        ],
        "latest_messages": [
            {
                "id": UUID_B,
                "date": "2026-12-20",
                "time": "12:00:00",
                "sender": "Noa (monitored child)",
                "text": "b",
            },
            {
                "id": UUID_C,
                "date": "2026-12-20",
                "time": "12:01:00",
                "sender": "P1",
                "text": "c",
            },
        ],
    },
    ensure_ascii=False,
)


def test_universal_format_uuids_translate_across_both_sections() -> None:
    view = short_id_view(UNIVERSAL_INPUT)
    assert view.forward == {UUID_A: "M1", UUID_B: "M2", UUID_C: "M3"}
    payload = json.loads(view.translated_input)
    assert [m["id"] for m in payload["previous_messages"]] == ["M1"]
    assert [m["id"] for m in payload["latest_messages"]] == ["M2", "M3"]


def test_universal_format_already_short_ids_translate_idempotently() -> None:
    short_input = json.dumps(
        {
            "context": {"chat_type": "private"},
            "previous_messages": [{"id": "M1", "sender": "P1", "text": "a"}],
            "latest_messages": [{"id": "M2", "sender": "child", "text": "b"}],
        }
    )
    view = short_id_view(short_input)
    assert view.forward == {"M1": "M1", "M2": "M2"}
    assert json.loads(view.translated_input)["latest_messages"][0]["id"] == "M2"


@pytest.mark.asyncio
async def test_validate_evidence_accepts_universal_format_ids() -> None:
    from types import SimpleNamespace

    correction = SimpleNamespace(evidence_message_ids=[UUID_C])
    output = SimpleNamespace(
        evidence_message_ids=[UUID_A, UUID_B],
        expected_correction=correction,
    )
    _validate_evidence(output, UNIVERSAL_INPUT)  # must not raise


@pytest.mark.asyncio
async def test_validate_evidence_rejects_unknown_universal_ids() -> None:
    from types import SimpleNamespace

    correction = SimpleNamespace(evidence_message_ids=[])
    output = SimpleNamespace(
        evidence_message_ids=[INJECTED],
        expected_correction=correction,
    )
    with pytest.raises(ValueError, match="outside the analyzer input"):
        _validate_evidence(output, UNIVERSAL_INPUT)


def test_security_deferral_empty_context_reads_universal_sections() -> None:
    from echo_v2.services.guard_judge import _security_deferral_supported

    populated = UNIVERSAL_INPUT
    assert not _security_deferral_supported(
        "empty_context", {"diagnostics": {}}, populated
    )
    empty = json.dumps(
        {
            "context": {"chat_type": "private"},
            "previous_messages": [],
            "latest_messages": [],
        }
    )
    assert _security_deferral_supported("empty_context", {"diagnostics": {}}, empty)
