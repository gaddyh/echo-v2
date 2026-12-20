"""Universal Guard Analyzer — frozen candidate port and validation tests."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from echo_v2.services.guard_universal_analyzer import (
    UNIVERSAL_GUARD_ANALYZER_VERSION,
    UNIVERSAL_GUARD_GROUP_PROMPT,
    UNIVERSAL_GUARD_GROUP_PROMPT_SHA256,
    UNIVERSAL_GUARD_GROUP_PROMPT_VERSION,
    UNIVERSAL_GUARD_PROMPT,
    UNIVERSAL_GUARD_PROMPT_SHA256,
    UNIVERSAL_GUARD_PROMPT_VERSION,
    UniversalAnalysisError,
    UniversalAnalyzer,
    UniversalGuardOutput,
    validate_universal_output,
)
from echo_v2.services.guard_universal_payload import UniversalInput

FROZEN_PROMPT_SHA = "5cfd6a6150c27c9e08270970dec4d2b6626d7bc1835729baaabb75336a48f3df"
PREVIOUS_FROZEN_PROMPT_SHA = (
    "6f6e1e445e6e1e073d01d198d7d75363c9411b1f939ee12d5e9d925130888689"
)
FROZEN_GROUP_PROMPT_SHA = (
    "2fba529885abf2e62c7c34875b52f7f4e8193823a7ce29ba2bd30943039bad4f"
)
FROZEN_SCHEMA_SHA = "11eb22462a71a844678ace383fde7ea9eb92e4c8992cb192f50d4bbf7117df2b"
ATTRIBUTION_SENTENCE = (
    "Do not attribute another participant's statements or experiences to "
    "the monitored child.\n"
)
GROUP_EXPOSURE_THRESHOLD_SENTENCE = (
    "Exposure to inappropriate content does not necessarily warrant notifying "
    "the parent.\n"
)


def make_input(
    *,
    previous: int = 1,
    latest: int = 2,
    chat_type: str = "private",
) -> UniversalInput:
    short_to_id = {}
    id_to_short = {}
    for i in range(1, previous + latest + 1):
        mid = f"uuid-{i}"
        short = f"M{i}"
        short_to_id[short] = mid
        id_to_short[mid] = short
    previous_ids = tuple(f"uuid-{i}" for i in range(1, previous + 1))
    latest_ids = tuple(f"uuid-{i}" for i in range(previous + 1, previous + latest + 1))
    return UniversalInput(
        serialized='{"context": {}, "previous_messages": [], "latest_messages": []}',
        child_user_id="child",
        chat_id="chat@c.us",
        chat_type=chat_type,
        previous_message_ids=previous_ids,
        latest_message_ids=latest_ids,
        short_to_id=short_to_id,
        id_to_short=id_to_short,
        local_datetime="2026-12-20T12:00:00",
    )


@dataclass
class FakePart:
    type: str = "output_text"
    text: str = ""


@dataclass
class FakeMessageItem:
    type: str = "message"
    content: list[FakePart] = field(default_factory=list)


@dataclass
class FakeUsage:
    input_tokens: int | None = 100
    output_tokens: int | None = 50
    total_tokens: int | None = 150
    input_tokens_details: Any = None


@dataclass
class FakeUsageDetails:
    cached_tokens: int | None = 40


@dataclass
class FakeResponse:
    status: str = "completed"
    model: str = "gpt-6-luna"
    usage: FakeUsage | None = None
    output: list[FakeMessageItem] = field(default_factory=list)


def output_response(
    decision: dict[str, Any], *, model: str = "gpt-6-luna"
) -> FakeResponse:
    return FakeResponse(
        usage=FakeUsage(input_tokens_details=FakeUsageDetails(cached_tokens=40)),
        output=[FakeMessageItem(content=[FakePart(text=json.dumps(decision))])],
        model=model,
    )


POSITIVE_SECURITY = {
    "parent_should_know": True,
    "reason": "A credible threat targets the monitored child.",
    "evidence_message_ids": ["M2"],
    "parent_message": "נועה מאוימת בשיחה וכדאי לדבר איתה.",
    "notification_type": "security",
}
POSITIVE_EXPOSURE = {
    "parent_should_know": True,
    "reason": "The group discusses violence the child is exposed to.",
    "evidence_message_ids": ["M2"],
    "parent_message": "נועה נחשפת לאלימות בקבוצה.",
    "notification_type": "exposure",
}
NEGATIVE = {
    "parent_should_know": False,
    "reason": "Ordinary teenage conversation.",
    "evidence_message_ids": [],
    "parent_message": None,
    "notification_type": None,
}


class FakeResponsesClient:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    @property
    def responses(self) -> FakeResponsesClient:
        return self

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if not self._responses:
            raise RuntimeError("no canned response")
        result = self._responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class RecordingRecorder:
    def __init__(self) -> None:
        self.records: list[tuple[Any, Any]] = []

    async def record(self, context: Any, payload: Any) -> None:
        self.records.append((context, payload))


def test_frozen_prompt_digest() -> None:
    assert UNIVERSAL_GUARD_PROMPT_SHA256 == FROZEN_PROMPT_SHA
    assert UNIVERSAL_GUARD_PROMPT.endswith(ATTRIBUTION_SENTENCE)


def test_prompt_is_previous_frozen_prompt_plus_attribution_sentence() -> None:
    import hashlib

    previous = UNIVERSAL_GUARD_PROMPT[: -len(ATTRIBUTION_SENTENCE)]
    assert hashlib.sha256(previous.encode()).hexdigest() == PREVIOUS_FROZEN_PROMPT_SHA
    assert previous + ATTRIBUTION_SENTENCE == UNIVERSAL_GUARD_PROMPT


def test_group_prompt_is_frozen_prompt_plus_exposure_sentence() -> None:
    import hashlib

    # The group arm is the frozen private prompt plus exactly one appended
    # sentence — no other byte differs.
    assert UNIVERSAL_GUARD_GROUP_PROMPT.startswith(UNIVERSAL_GUARD_PROMPT)
    assert UNIVERSAL_GUARD_GROUP_PROMPT == (
        UNIVERSAL_GUARD_PROMPT + GROUP_EXPOSURE_THRESHOLD_SENTENCE
    )
    assert UNIVERSAL_GUARD_GROUP_PROMPT_SHA256 == FROZEN_GROUP_PROMPT_SHA
    assert hashlib.sha256(UNIVERSAL_GUARD_GROUP_PROMPT.encode()).hexdigest() == (
        FROZEN_GROUP_PROMPT_SHA
    )


def test_analyzer_versions_bumped() -> None:
    assert UNIVERSAL_GUARD_PROMPT_VERSION == "universal-intent-general-he-v2"
    assert UNIVERSAL_GUARD_GROUP_PROMPT_VERSION == (
        "universal-intent-general-he-v2-exposure-threshold"
    )
    assert UNIVERSAL_GUARD_ANALYZER_VERSION == "2026-12-20.3"
    analyzer = UniversalAnalyzer(FakeResponsesClient([]))
    assert analyzer.prompt_version == UNIVERSAL_GUARD_PROMPT_VERSION
    assert analyzer.analyzer_version == UNIVERSAL_GUARD_ANALYZER_VERSION


def test_new_versions_remain_distinguishable_by_judge_filters() -> None:
    from echo_v2.services.guard_judges_service import (
        _BINARY_ANALYZER_VERSION,
        _analyzer_mode_predicate,
    )

    # Agreement matrices and PPI estimation segment universal populations
    # by the `universal-` prompt-version namespace and bound binary analyzer
    # contracts by analyzer version — the new versions stay in both scopes
    # while remaining distinct from the v1 rows already persisted.
    assert UNIVERSAL_GUARD_PROMPT_VERSION.startswith("universal-")
    assert UNIVERSAL_GUARD_PROMPT_VERSION != "universal-intent-general-he-v1"
    assert UNIVERSAL_GUARD_GROUP_PROMPT_VERSION.startswith("universal-")
    assert UNIVERSAL_GUARD_GROUP_PROMPT_VERSION != UNIVERSAL_GUARD_PROMPT_VERSION
    assert UNIVERSAL_GUARD_ANALYZER_VERSION != "2026-12-20.2"
    assert UNIVERSAL_GUARD_ANALYZER_VERSION >= _BINARY_ANALYZER_VERSION
    assert "LIKE 'universal-%'" in _analyzer_mode_predicate("universal")


def test_frozen_schema_digest() -> None:
    import hashlib

    actual = hashlib.sha256(
        json.dumps(
            UniversalGuardOutput.model_json_schema(),
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    assert actual == FROZEN_SCHEMA_SHA


@pytest.mark.asyncio
async def test_security_positive_parses_and_records_usage() -> None:
    client = FakeResponsesClient([output_response(POSITIVE_SECURITY)])
    recorder = RecordingRecorder()
    analyzer = UniversalAnalyzer(client, recorder=recorder)
    run = await analyzer.analyze_with_raw(make_input())
    assert run.output.parent_should_know is True
    assert run.output.notification_type == "security"
    assert run.model == "gpt-6-luna"
    assert run.prompt_tokens == 100
    assert run.completion_tokens == 50
    assert run.total_tokens == 150
    assert run.cached_tokens == 40
    assert recorder.records[0][0].operation == "guard_universal"
    assert recorder.records[0][0].logical_ref == "guard_universal:child:chat@c.us"
    assert recorder.records[0][1].prompt_tokens == 100
    assert recorder.records[0][1].cached_tokens == 40


@pytest.mark.asyncio
async def test_request_parameters_match_frozen_experiment() -> None:
    client = FakeResponsesClient([output_response(POSITIVE_SECURITY)])
    analyzer = UniversalAnalyzer(client)
    await analyzer.analyze_with_raw(make_input())
    call = client.calls[0]
    assert call["model"] == "gpt-6-luna"
    assert call["store"] is False
    assert call["instructions"] == UNIVERSAL_GUARD_PROMPT
    assert isinstance(call["input"], str)
    assert call["text"]["format"]["type"] == "json_schema"
    assert call["text"]["format"]["name"] == "analysis_decision"
    assert call["text"]["format"]["strict"] is True
    assert call["text"]["format"]["schema"] == UniversalGuardOutput.model_json_schema()
    assert "temperature" not in call
    assert "max_output_tokens" not in call


@pytest.mark.asyncio
async def test_private_chat_keeps_frozen_prompt_exactly() -> None:
    client = FakeResponsesClient([output_response(POSITIVE_SECURITY)])
    analyzer = UniversalAnalyzer(client)
    universal_input = make_input(chat_type="private")
    run = await analyzer.analyze_with_raw(universal_input)
    call = client.calls[0]
    assert call["instructions"] == UNIVERSAL_GUARD_PROMPT
    assert run.prompt == UNIVERSAL_GUARD_PROMPT
    assert run.prompt_version == UNIVERSAL_GUARD_PROMPT_VERSION
    # Context construction is unchanged: the serialized input passes through
    # exactly as built, with no prompt-dependent alteration.
    assert call["input"] == universal_input.serialized


@pytest.mark.asyncio
async def test_group_chat_uses_frozen_prompt_plus_exposure_sentence() -> None:
    client = FakeResponsesClient([output_response(POSITIVE_SECURITY)])
    analyzer = UniversalAnalyzer(client)
    universal_input = make_input(chat_type="group")
    run = await analyzer.analyze_with_raw(universal_input)
    call = client.calls[0]
    assert call["instructions"] == UNIVERSAL_GUARD_GROUP_PROMPT
    assert call["instructions"] == (
        UNIVERSAL_GUARD_PROMPT + GROUP_EXPOSURE_THRESHOLD_SENTENCE
    )
    assert run.prompt == UNIVERSAL_GUARD_GROUP_PROMPT
    assert run.prompt_version == UNIVERSAL_GUARD_GROUP_PROMPT_VERSION
    # Context construction is unchanged for groups too.
    assert call["input"] == universal_input.serialized


@pytest.mark.asyncio
async def test_group_selection_makes_exactly_one_call_with_retry() -> None:
    invalid = {**POSITIVE_SECURITY, "notification_type": None}
    client = FakeResponsesClient(
        [output_response(invalid), output_response(POSITIVE_SECURITY)]
    )
    analyzer = UniversalAnalyzer(client, max_retries=1)
    run = await analyzer.analyze_with_raw(make_input(chat_type="group"))
    # One call per attempt with the same group prompt — never a fallback to
    # the private prompt, never a second per-batch call.
    assert len(client.calls) == 2
    assert all(
        call["instructions"] == UNIVERSAL_GUARD_GROUP_PROMPT for call in client.calls
    )
    assert run.prompt_version == UNIVERSAL_GUARD_GROUP_PROMPT_VERSION


@pytest.mark.asyncio
async def test_exposure_positive_and_negative_parse() -> None:
    client = FakeResponsesClient(
        [output_response(POSITIVE_EXPOSURE), output_response(NEGATIVE)]
    )
    analyzer = UniversalAnalyzer(client)
    first = await analyzer.analyze_with_raw(make_input())
    assert first.output.notification_type == "exposure"
    second = await analyzer.analyze_with_raw(make_input())
    assert second.output.parent_should_know is False
    assert second.output.parent_message is None


@pytest.mark.asyncio
async def test_invalid_json_is_operational_failure() -> None:
    client = FakeResponsesClient(
        [FakeResponse(output=[FakeMessageItem(content=[FakePart(text="not json")])])]
    )
    analyzer = UniversalAnalyzer(client)
    with pytest.raises(UniversalAnalysisError):
        await analyzer.analyze_with_raw(make_input())


@pytest.mark.asyncio
async def test_missing_required_fields_rejected() -> None:
    decision = dict(POSITIVE_SECURITY)
    del decision["notification_type"]
    client = FakeResponsesClient([output_response(decision)])
    analyzer = UniversalAnalyzer(client)
    with pytest.raises(UniversalAnalysisError):
        await analyzer.analyze_with_raw(make_input())


@pytest.mark.asyncio
async def test_inconsistent_notification_type_positive_without_route() -> None:
    decision = {**POSITIVE_SECURITY, "notification_type": None}
    with pytest.raises(UniversalAnalysisError, match="route"):
        validate_universal_output(
            UniversalGuardOutput.model_validate(decision), make_input()
        )


@pytest.mark.asyncio
async def test_inconsistent_notification_type_negative_with_route() -> None:
    decision = {**NEGATIVE, "notification_type": "security"}
    with pytest.raises(UniversalAnalysisError, match="route"):
        validate_universal_output(
            UniversalGuardOutput.model_validate(decision), make_input()
        )


@pytest.mark.asyncio
async def test_invalid_notification_type_value_rejected_by_schema() -> None:
    decision = {**POSITIVE_SECURITY, "notification_type": "urgent"}
    client = FakeResponsesClient([output_response(decision)])
    analyzer = UniversalAnalyzer(client)
    with pytest.raises(UniversalAnalysisError):
        await analyzer.analyze_with_raw(make_input())


@pytest.mark.asyncio
async def test_empty_parent_message_on_positive_rejected() -> None:
    decision = {**POSITIVE_SECURITY, "parent_message": "   "}
    with pytest.raises(UniversalAnalysisError, match="parent message"):
        validate_universal_output(
            UniversalGuardOutput.model_validate(decision), make_input()
        )


@pytest.mark.asyncio
async def test_unexpected_parent_message_on_negative_rejected() -> None:
    decision = {**NEGATIVE, "parent_message": "הודעה"}
    with pytest.raises(UniversalAnalysisError, match="parent message"):
        validate_universal_output(
            UniversalGuardOutput.model_validate(decision), make_input()
        )


@pytest.mark.asyncio
async def test_non_hebrew_parent_message_rejected() -> None:
    decision = {**POSITIVE_SECURITY, "parent_message": "Noa is being threatened."}
    with pytest.raises(UniversalAnalysisError, match="Hebrew"):
        validate_universal_output(
            UniversalGuardOutput.model_validate(decision), make_input()
        )


@pytest.mark.asyncio
async def test_duplicate_evidence_rejected() -> None:
    decision = {**POSITIVE_SECURITY, "evidence_message_ids": ["M2", "M2"]}
    with pytest.raises(UniversalAnalysisError, match="duplicate"):
        validate_universal_output(
            UniversalGuardOutput.model_validate(decision), make_input()
        )


@pytest.mark.asyncio
async def test_unknown_evidence_rejected() -> None:
    decision = {**POSITIVE_SECURITY, "evidence_message_ids": ["M9"]}
    with pytest.raises(UniversalAnalysisError, match="unknown evidence"):
        validate_universal_output(
            UniversalGuardOutput.model_validate(decision), make_input()
        )


@pytest.mark.asyncio
async def test_empty_evidence_on_positive_rejected() -> None:
    decision = {**POSITIVE_SECURITY, "evidence_message_ids": []}
    with pytest.raises(UniversalAnalysisError, match="cite evidence"):
        validate_universal_output(
            UniversalGuardOutput.model_validate(decision), make_input()
        )


@pytest.mark.asyncio
async def test_previous_only_evidence_on_positive_rejected() -> None:
    # M1 is a previous message — a positive supported exclusively by
    # previous context violates the engine evidence contract.
    decision = {**POSITIVE_SECURITY, "evidence_message_ids": ["M1"]}
    with pytest.raises(UniversalAnalysisError, match="latest"):
        validate_universal_output(
            UniversalGuardOutput.model_validate(decision), make_input()
        )


@pytest.mark.asyncio
async def test_previous_plus_latest_evidence_accepted() -> None:
    decision = {**POSITIVE_SECURITY, "evidence_message_ids": ["M1", "M2"]}
    validate_universal_output(
        UniversalGuardOutput.model_validate(decision), make_input()
    )


@pytest.mark.asyncio
async def test_blank_reason_rejected() -> None:
    decision = {**POSITIVE_SECURITY, "reason": "  "}
    with pytest.raises(UniversalAnalysisError, match="reason"):
        validate_universal_output(
            UniversalGuardOutput.model_validate(decision), make_input()
        )


@pytest.mark.asyncio
async def test_provider_timeout_is_operational_failure() -> None:
    client = FakeResponsesClient([RuntimeError("simulated transport failure")])
    analyzer = UniversalAnalyzer(client, max_retries=0)
    with pytest.raises(UniversalAnalysisError, match="request failed"):
        await analyzer.analyze_with_raw(make_input())


@pytest.mark.asyncio
async def test_incomplete_status_rejected() -> None:
    client = FakeResponsesClient([FakeResponse(status="in_progress")])
    analyzer = UniversalAnalyzer(client, max_retries=0)
    with pytest.raises(UniversalAnalysisError, match="not completed"):
        await analyzer.analyze_with_raw(make_input())


@pytest.mark.asyncio
async def test_refusal_rejected() -> None:
    client = FakeResponsesClient(
        [
            FakeResponse(
                output=[FakeMessageItem(content=[FakePart(type="refusal", text="")])]
            )
        ]
    )
    analyzer = UniversalAnalyzer(client, max_retries=0)
    with pytest.raises(UniversalAnalysisError, match="refused"):
        await analyzer.analyze_with_raw(make_input())


@pytest.mark.asyncio
async def test_unexpected_effective_model_rejected() -> None:
    client = FakeResponsesClient([output_response(POSITIVE_SECURITY, model="gpt-4.1")])
    analyzer = UniversalAnalyzer(client, max_retries=0)
    with pytest.raises(UniversalAnalysisError, match="effective model"):
        await analyzer.analyze_with_raw(make_input())


@pytest.mark.asyncio
async def test_pinned_model_revision_accepted() -> None:
    client = FakeResponsesClient(
        [output_response(POSITIVE_SECURITY, model="gpt-6-luna-2026-12-01")]
    )
    analyzer = UniversalAnalyzer(client)
    run = await analyzer.analyze_with_raw(make_input())
    assert run.model == "gpt-6-luna-2026-12-01"


@pytest.mark.asyncio
async def test_validation_failure_retried_once_then_raises() -> None:
    invalid = {**POSITIVE_SECURITY, "notification_type": None}
    client = FakeResponsesClient(
        [output_response(invalid), output_response(POSITIVE_SECURITY)]
    )
    analyzer = UniversalAnalyzer(client, max_retries=1)
    run = await analyzer.analyze_with_raw(make_input())
    assert run.output.notification_type == "security"
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_validation_failure_raises_after_retries_exhausted() -> None:
    invalid = {**POSITIVE_SECURITY, "notification_type": None}
    client = FakeResponsesClient([output_response(invalid), output_response(invalid)])
    analyzer = UniversalAnalyzer(client, max_retries=1)
    with pytest.raises(UniversalAnalysisError, match="route"):
        await analyzer.analyze_with_raw(make_input())
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_error_usage_recorded_with_error_type() -> None:
    client = FakeResponsesClient([RuntimeError("boom")])
    recorder = RecordingRecorder()
    analyzer = UniversalAnalyzer(client, max_retries=0, recorder=recorder)
    with pytest.raises(UniversalAnalysisError):
        await analyzer.analyze_with_raw(make_input())
    assert recorder.records[0][1].status == "error"
    assert recorder.records[0][1].error_type == "RuntimeError"
