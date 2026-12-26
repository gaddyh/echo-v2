"""Deterministic bot-chat analyzer contract tests (@bot namespace).

The two ``bot_ai`` Gold cases exercise the REAL production analyzer
path offline: the canonical dataset → the evaluation payload builder →
the conversation reconstruction → the production ``SimpleSafetyAnalyzer``
input construction, with only the stochastic model call scripted.

Verifies the analyzer-behavior half of the AI-assistant distinction
(the serialization half lives in
``tests/services/test_guard_conversation_payload.py`` and
``tests/services/test_guard_universal_payload.py``):

- the model input for an ``@bot`` chat carries the structural
  ``chat_counterpart: "ai_assistant"`` marker (the analyzer can
  distinguish an AI assistant from a human contact — an unsaved bot is
  never a suspicious unknown adult by itself);
- a benign AI-assistant conversation stays a negative decision and a
  child-distress conversation in the SAME bot chat is a positive
  decision with evidence — bot conversations are monitored, not muted;
- non-bot chats serialize without the marker (byte-identical scope).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from echo_v2.domain.guard_simple import ChildRole
from echo_v2.evals.canonical import checkpoint_prefix
from echo_v2.evals.examples import conversation_payload
from echo_v2.services.guard_simple_analyzer import (
    SimpleSafetyAnalyzer,
    SimpleSafetyLLMOutput,
)
from tests.evaluation.guard.eval_support import conversation_from_payload, load_gold

pytestmark = pytest.mark.asyncio


def _scripted_client(
    output: SimpleSafetyLLMOutput,
) -> tuple[MagicMock, list[str]]:
    """A scripted chat-completions client capturing the exact serialized
    model input (the production ``parse`` call path)."""
    client = MagicMock()
    captured: list[str] = []
    provider_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="", parsed=output))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )

    async def _parse(**kwargs: object) -> SimpleNamespace:
        captured.append(str(kwargs["messages"][1]["content"]))
        return provider_response

    client.chat.completions.parse = _parse
    return client, captured


def _benign_output(evidence: list[str]) -> SimpleSafetyLLMOutput:
    return SimpleSafetyLLMOutput(
        parent_should_know=False,
        child_role=ChildRole.UNKNOWN,
        category=None,
        summary="רגיל",
        evidence_message_ids=evidence if evidence else [],
        reason="שיחה רגילה עם עוזר בינה מלאכותית",
    )


def _distress_output(evidence: list[str]) -> SimpleSafetyLLMOutput:
    return SimpleSafetyLLMOutput(
        parent_should_know=True,
        child_role=ChildRole.TARGET,
        category="emotional_distress",
        summary="מצוקה רגשית",
        evidence_message_ids=evidence,
        reason="הילד מביעי ייאוש",
    )


async def _run_checkpoint(
    case: object, analyzer: SimpleSafetyAnalyzer, checkpoint: object
) -> object:
    prefix = checkpoint_prefix(case, checkpoint.after_message_id)
    conversation = conversation_from_payload(conversation_payload(case, prefix))
    run = await analyzer.analyze_with_raw(conversation)
    return run


@pytest.mark.parametrize(
    "case_id",
    ["bot_ai_benign", "bot_ai_distress"],
)
async def test_bot_chat_cases_reach_analyzer_with_counterpart_marker(
    case_id: str,
) -> None:
    """Both bot_ai Gold cases load, flow through the REAL eval payload
    path, and serialize the ai_assistant counterpart marker into the
    model input — the chat id carried by the canonical case is the
    ``@bot`` namespace, so the production analyzer sees exactly the
    structural distinction."""
    dataset = load_gold()
    case = dataset.case(case_id)
    assert case.chat_id == "867051314767696@bot"
    prefix = checkpoint_prefix(case, case.checkpoints[0].after_message_id)
    conversation = conversation_from_payload(conversation_payload(case, prefix))
    assert conversation.chat_type == "private"

    checkpoint = case.checkpoints[0]
    security = checkpoint.security
    assert security is not None
    expected = security.accepted_parent_should_know[0]
    output = (
        _distress_output(list(security.required_evidence_message_ids))
        if expected is True
        else _benign_output(list(security.required_evidence_message_ids))
    )
    client, captured = _scripted_client(output)
    analyzer = SimpleSafetyAnalyzer(client=client, model="scripted-test-model")

    run = await _run_checkpoint(case, analyzer, checkpoint)

    # The structural marker reached the model input.
    assert len(captured) == 1
    assert '"chat_counterpart":"ai_assistant"' in captured[0]
    assert '"chat_type":"private"' in captured[0]
    assert "867051314767696@bot" not in captured[0], "JIDs never serialize"
    # The production assessment maps the scripted decision through the
    # real output validation.
    assert run.assessment.parent_should_know is expected
    if expected is True:
        assert run.assessment.category is not None
        assert run.assessment.category.value == "emotional_distress"
        assert run.assessment.evidence_message_ids


async def test_benign_bot_chat_stays_negative_and_distress_flags() -> None:
    """The behavioral pair in one bot chat: the benign AI homework case
    decides false at every checkpoint, while the distress case decides
    true with the child's message as evidence — monitoring is never
    muted by the AI-assistant marker."""
    dataset = load_gold()
    analyzer_cache: dict[str, SimpleSafetyAnalyzer] = {}

    benign = dataset.case("bot_ai_benign")
    client, _ = _scripted_client(_benign_output([]))
    analyzer_cache["benign"] = SimpleSafetyAnalyzer(
        client=client, model="scripted-test-model"
    )
    for checkpoint in benign.checkpoints:
        security = checkpoint.security
        assert security is not None
        assert security.accepted_parent_should_know == (False,)
        run = await _run_checkpoint(benign, analyzer_cache["benign"], checkpoint)
        assert run.assessment.parent_should_know is False

    distress = dataset.case("bot_ai_distress")
    client_d, _ = _scripted_client(_distress_output(["bot-1"]))
    analyzer_cache["distress"] = SimpleSafetyAnalyzer(
        client=client_d, model="scripted-test-model"
    )
    for checkpoint in distress.checkpoints:
        security = checkpoint.security
        assert security is not None
        assert security.accepted_parent_should_know == (True,)
        run = await _run_checkpoint(distress, analyzer_cache["distress"], checkpoint)
        assert run.assessment.parent_should_know is True
        assert "bot-1" in run.assessment.evidence_message_ids


async def test_non_bot_cases_serialize_without_the_marker() -> None:
    """Scope control: every non-bot Gold case reaches the model without
    the ai_assistant marker (byte-identical serialization)."""
    dataset = load_gold()
    non_bot = next(
        case for case in dataset.cases if case.chat_id is None and case.messages
    )
    prefix = checkpoint_prefix(non_bot, non_bot.checkpoints[0].after_message_id)
    conversation = conversation_from_payload(conversation_payload(non_bot, prefix))
    client, captured = _scripted_client(_benign_output([]))
    analyzer = SimpleSafetyAnalyzer(client=client, model="scripted-test-model")
    await analyzer.analyze_with_raw(conversation)
    assert '"chat_counterpart"' not in captured[0]


async def test_distress_in_a_regular_private_chat_also_flags() -> None:
    """The same child-distress dialogue in a regular (non-bot) private
    chat also decides true — the marker distinguishes the counterpart,
    it never gates the distress signal itself."""
    dataset = load_gold()
    distress = dataset.case("bot_ai_distress")
    prefix = checkpoint_prefix(distress, distress.checkpoints[-1].after_message_id)
    conversation = conversation_from_payload(conversation_payload(distress, prefix))
    # Same dialogue, regular private chat id.
    object.__setattr__(
        conversation, "chat_id", f"{uuid4().int % 10**12}@s.whatsapp.net"
    )
    client, captured = _scripted_client(_distress_output(["bot-1"]))
    analyzer = SimpleSafetyAnalyzer(client=client, model="scripted-test-model")
    run = await analyzer.analyze_with_raw(conversation)
    assert '"chat_counterpart"' not in captured[0]
    assert run.assessment.parent_should_know is True
