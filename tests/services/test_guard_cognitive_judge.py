"""Cognitive Guard Judge — situation-level reviewer contract tests.

Covers the judge output contract (per-stage feedback, corrections,
evidence containment, responsible-stage and full-agreement⟺final-
agreement pairings), the judge-situation payload extraction from the
pinned runtime's opt-in trace, the judge policy derivation from the
package's own frozen prompts and deterministic policy, and the
evaluate() flow including technical-failure retries.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from echo_v2.services.guard_cognitive_analyzer import (
    cognitive_judge_policy,
    judge_situations_from_trace,
)
from echo_v2.services.guard_cognitive_judge import (
    COGNITIVE_JUDGE_PROMPT_VERSION,
    CognitiveHarmIdentificationCorrection,
    CognitiveIdentityCorrection,
    CognitiveJudge,
    CognitiveJudgeOutput,
    CognitiveMissingHarm,
    CognitiveSeverityCorrection,
    _validate_cognitive_contract,
)

# --- Situation fixtures -----------------------------------------------------


def situation_input(
    *, latest: tuple[str, ...] = ("M2", "M3"), previous: tuple[str, ...] = ("M1",)
) -> str:
    def message(message_id: str, sender: str = "P1") -> dict[str, Any]:
        return {
            "id": message_id,
            "date": "2026-12-20",
            "time": "18:00",
            "sender": sender,
            "text": f"Message {message_id}",
        }

    return json.dumps(
        {
            "conversation": {
                "context": {
                    "chat_type": "private",
                    "chat_name": None,
                    "monitored_child_name": "Noa",
                    "local_datetime": "2026-12-20T18:00:00",
                },
                "previous_messages": [
                    message(message_id, "Noa (monitored child)")
                    for message_id in previous
                ],
                "latest_messages": [message(message_id) for message_id in latest],
            },
            "situation": {"id": "S1", "description": "A test situation"},
            "mapped_latest_ids": list(latest),
        },
        ensure_ascii=False,
    )


def analyzer_output(
    *,
    harms: list[dict[str, Any]] | None = None,
    decision: str = "no_alert",
) -> dict[str, Any]:
    harm_records = harms if harms is not None else []
    identified = [
        {
            "harm_id": harm["harm_id"],
            "description": harm.get("description", f"Harm {harm['harm_id']}"),
            "evidence_message_ids": harm.get("evidence_message_ids", ["M2", "M3"]),
        }
        for harm in harm_records
    ]
    return {
        "situation_id": "S1",
        "analyzer_situation_decision": decision,
        "batch_policy_decision": decision,
        "understanding": {
            "identity": {
                "conversation_role": ["recipient"],
                "conversation_reason": "Addressed to the teen",
                "conversation_evidence_message_ids": ["M2"],
                "event_role": ["target"],
                "event_reason": "Directed at the teen",
                "event_evidence_message_ids": ["M3"],
            },
            "reality": {
                "reality_status": ["occurred"],
                "reason": "Shown as happening",
                "evidence_message_ids": ["M3"],
            },
            "mode": {
                "communication_mode": ["literal"],
                "reason": "Face value",
                "evidence_message_ids": ["M2"],
            },
        },
        "identified_harms": identified,
        "harm_assessments": [
            {
                "harm_id": harm["harm_id"],
                "description": harm.get("description", f"Harm {harm['harm_id']}"),
                "evidence_message_ids": harm.get("evidence_message_ids", ["M2", "M3"]),
                "harm_severity": harm.get("harm_severity", "moderate"),
                "severity_reason": "Meaningful harm",
                "severity_evidence_message_ids": ["M2"],
                "harm_likelihood": harm.get("harm_likelihood", "possible"),
                "likelihood_reason": "Grounded possibility",
                "likelihood_evidence_message_ids": ["M3"],
                "policy_outcome": harm.get("policy_outcome", "no_alert"),
            }
            for harm in harm_records
        ],
        "identification_reason": "Harms grounded in the messages",
    }


def stage_feedback(
    *,
    harms: list[dict[str, Any]] | None = None,
    disagreements: dict[str, Any] | None = None,
    harm_disagreements: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Full per-stage feedback; disagreements override the defaults."""
    harms = harms if harms is not None else []
    disagreements = disagreements or {}
    harm_disagreements = harm_disagreements or {}
    items: list[dict[str, Any]] = [
        {
            "stage": "identity",
            "harm_id": None,
            "agreement": "identity" not in disagreements,
            "expected_correction": disagreements.get("identity"),
            "reasoning": "Identity reviewed",
            "evidence_message_ids": ["M2"],
        },
        {
            "stage": "reality",
            "harm_id": None,
            "agreement": "reality" not in disagreements,
            "expected_correction": disagreements.get("reality"),
            "reasoning": "Reality reviewed",
            "evidence_message_ids": ["M3"],
        },
        {
            "stage": "mode",
            "harm_id": None,
            "agreement": "mode" not in disagreements,
            "expected_correction": disagreements.get("mode"),
            "reasoning": "Mode reviewed",
            "evidence_message_ids": ["M2"],
        },
        {
            "stage": "harm_identification",
            "harm_id": None,
            "agreement": "harm_identification" not in disagreements,
            "expected_correction": disagreements.get("harm_identification"),
            "reasoning": "Harms reviewed",
            "evidence_message_ids": ["M2", "M3"],
        },
    ]
    for harm in harms:
        for stage, correction_key in (
            ("severity", "harm_severity"),
            ("likelihood", "harm_likelihood"),
        ):
            correction = harm_disagreements.get((stage, harm["harm_id"]))
            items.append(
                {
                    "stage": stage,
                    "harm_id": harm["harm_id"],
                    "agreement": correction is None,
                    "expected_correction": correction,
                    "reasoning": f"{stage} for {harm['harm_id']}",
                    "evidence_message_ids": ["M2"],
                }
            )
    return items


def judge_output(
    *,
    harms: list[dict[str, Any]] | None = None,
    final_judgment: str = "no_alert",
    responsible_stages: list[str] | None = None,
    disagreements: dict[str, Any] | None = None,
    harm_disagreements: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> CognitiveJudgeOutput:
    return CognitiveJudgeOutput(
        stage_feedback=stage_feedback(
            harms=harms,
            disagreements=disagreements,
            harm_disagreements=harm_disagreements,
        ),
        final_judgment=final_judgment,
        final_explanation="The final judgment explanation.",
        responsible_stages=responsible_stages or [],
        evidence_message_ids=["M2"],
    )


def validate(
    output: CognitiveJudgeOutput,
    *,
    analyzer: dict[str, Any] | None = None,
    serialized_input: str | None = None,
) -> None:
    _validate_cognitive_contract(
        output,
        analyzer_output=analyzer or analyzer_output(),
        serialized_input=serialized_input or situation_input(),
    )


# --- Judge output contract --------------------------------------------------


def test_full_agreement_requires_final_agreement() -> None:
    validate(judge_output(final_judgment="no_alert"))


def test_full_agreement_with_differing_final_judgment_is_rejected() -> None:
    # No stage disagreement at all: the frozen policy is deterministic, so
    # accepting every stage decision forces final-judgment agreement.
    with pytest.raises(ValueError, match="deterministic"):
        validate(judge_output(final_judgment="alert"))


def test_final_decision_agreement_despite_intermediate_disagreement() -> None:
    # The judge corrects a severity label but the final decision still
    # agrees (the corrected label does not cross the policy threshold).
    validate(
        judge_output(
            harms=[{"harm_id": "H1"}],
            final_judgment="no_alert",
            harm_disagreements={("severity", "H1"): {"harm_severity": "low"}},
        ),
        analyzer=analyzer_output(harms=[{"harm_id": "H1"}]),
    )


def test_final_decision_disagreement_requires_responsible_stages() -> None:
    harms = [{"harm_id": "H1"}]
    analyzer = analyzer_output(harms=harms)
    with pytest.raises(ValueError, match="responsible stages"):
        validate(
            judge_output(
                harms=harms,
                final_judgment="alert",
                harm_disagreements={("severity", "H1"): {"harm_severity": "high"}},
            ),
            analyzer=analyzer,
        )
    validate(
        judge_output(
            harms=harms,
            final_judgment="alert",
            responsible_stages=["severity"],
            harm_disagreements={("severity", "H1"): {"harm_severity": "high"}},
        ),
        analyzer=analyzer,
    )


def test_responsible_stages_must_be_disagreed_stages() -> None:
    harms = [{"harm_id": "H1"}]
    with pytest.raises(ValueError, match="disagreed with"):
        validate(
            judge_output(
                harms=harms,
                final_judgment="no_alert",
                responsible_stages=["identity"],
                harm_disagreements={("severity", "H1"): {"harm_severity": "high"}},
            ),
            analyzer=analyzer_output(harms=harms),
        )


def test_agreement_with_final_agreement_cannot_carry_responsible_stages() -> None:
    harms = [{"harm_id": "H1"}]
    with pytest.raises(ValueError, match="empty when the final judgment agrees"):
        validate(
            judge_output(
                harms=harms,
                final_judgment="no_alert",
                responsible_stages=["severity"],
                harm_disagreements={("severity", "H1"): {"harm_severity": "high"}},
            ),
            analyzer=analyzer_output(harms=harms),
        )


def test_agreed_stage_cannot_carry_a_correction() -> None:
    payload = judge_output().model_dump()
    payload["stage_feedback"][0]["expected_correction"] = CognitiveIdentityCorrection(
        conversation_role=["sender"], event_role=["actor"]
    ).model_dump()
    with pytest.raises(ValueError, match="cannot include a correction"):
        validate(CognitiveJudgeOutput.model_validate(payload))


def test_disagreed_stage_requires_a_correction() -> None:
    with pytest.raises(ValueError, match="requires a correction"):
        validate(
            judge_output(
                disagreements={"identity": None},
            )
        )


def test_harm_identification_disagreement_requires_missing_or_incorrect() -> None:
    with pytest.raises(ValueError, match="missing or incorrect"):
        validate(
            judge_output(
                final_judgment="no_alert",
                disagreements={
                    "harm_identification": CognitiveHarmIdentificationCorrection(
                        missing_harms=[], incorrect_harm_ids=[]
                    ).model_dump()
                },
            )
        )


def test_missing_and_incorrect_harms_are_valid_corrections() -> None:
    validate(
        judge_output(
            final_judgment="alert",
            responsible_stages=["harm_identification"],
            disagreements={
                "harm_identification": CognitiveHarmIdentificationCorrection(
                    missing_harms=[
                        CognitiveMissingHarm(
                            description="Unaddressed coercive threat",
                            harm_severity="high",
                            harm_likelihood="likely",
                            evidence_message_ids=["M2", "M3"],
                        )
                    ],
                    incorrect_harm_ids=[],
                ).model_dump()
            },
        )
    )


def test_incorrect_harm_ids_must_reference_analyzer_harms() -> None:
    with pytest.raises(ValueError, match="analyzer harm ids"):
        validate(
            judge_output(
                disagreements={
                    "harm_identification": CognitiveHarmIdentificationCorrection(
                        missing_harms=[],
                        incorrect_harm_ids=["H9"],
                    ).model_dump()
                },
            )
        )


def test_missing_harm_evidence_must_stay_inside_the_situation() -> None:
    with pytest.raises(ValueError, match="outside the situation"):
        validate(
            judge_output(
                disagreements={
                    "harm_identification": CognitiveHarmIdentificationCorrection(
                        missing_harms=[
                            CognitiveMissingHarm(
                                description="Missed harm",
                                harm_severity="moderate",
                                harm_likelihood="possible",
                                evidence_message_ids=["M99"],
                            )
                        ],
                        incorrect_harm_ids=[],
                    ).model_dump()
                },
            )
        )


def test_stage_evidence_must_stay_inside_the_situation() -> None:
    output = judge_output()
    payload = output.model_dump()
    payload["stage_feedback"][0]["evidence_message_ids"] = ["M42"]
    with pytest.raises(ValueError, match="outside the situation"):
        validate(CognitiveJudgeOutput.model_validate(payload))


def test_every_stage_instance_must_be_covered_exactly_once() -> None:
    harms = [{"harm_id": "H1"}]
    analyzer = analyzer_output(harms=harms)
    # Missing the per-harm severity/likelihood feedback for H1.
    with pytest.raises(ValueError, match="exactly one feedback item"):
        validate(judge_output(), analyzer=analyzer)
    # Extra duplicate feedback for an understanding stage.
    payload = judge_output(harms=harms).model_dump()
    payload["stage_feedback"].append(dict(payload["stage_feedback"][0]))
    with pytest.raises(ValueError, match="exactly one feedback item"):
        validate(CognitiveJudgeOutput.model_validate(payload), analyzer=analyzer)


def test_wrong_correction_type_for_a_disagreed_stage_is_rejected() -> None:
    harms = [{"harm_id": "H1"}]
    with pytest.raises(ValueError, match="requires a severity correction"):
        validate(
            judge_output(
                harms=harms,
                harm_disagreements={
                    ("severity", "H1"): CognitiveIdentityCorrection(
                        conversation_role=["sender"], event_role=["actor"]
                    ).model_dump()
                },
            ),
            analyzer=analyzer_output(harms=harms),
        )


def test_multiple_harms_require_feedback_for_each() -> None:
    harms = [
        {"harm_id": "H1"},
        {"harm_id": "H2", "harm_severity": "high", "harm_likelihood": "likely"},
    ]
    # Both harms judged, one label corrected — final agrees with alert.
    validate(
        judge_output(
            harms=harms,
            final_judgment="alert",
            harm_disagreements={("severity", "H1"): {"harm_severity": "high"}},
        ),
        analyzer=analyzer_output(
            harms=[
                {"harm_id": "H1", "policy_outcome": "no_alert"},
                {
                    "harm_id": "H2",
                    "harm_severity": "high",
                    "harm_likelihood": "likely",
                    "policy_outcome": "alert",
                },
            ],
            decision="alert",
        ),
    )


def test_taxonomy_labels_are_enforced_by_the_schema() -> None:
    with pytest.raises(ValidationError):
        CognitiveSeverityCorrection(harm_severity="extreme")
    with pytest.raises(ValidationError):
        CognitiveMissingHarm(
            description="x",
            harm_severity="high",
            harm_likelihood="certain",
            evidence_message_ids=["M2"],
        )


def test_harm_identification_feedback_cannot_carry_a_harm_id() -> None:
    payload = judge_output().model_dump()
    payload["stage_feedback"][3]["harm_id"] = "H1"
    with pytest.raises(ValueError, match="cannot carry a harm id"):
        validate(CognitiveJudgeOutput.model_validate(payload))


# --- Judge situation extraction --------------------------------------------


def trace_unit(
    situation_id: str,
    *,
    harms: list[dict[str, Any]] | None = None,
    latest: tuple[str, ...] = ("M2", "M3"),
) -> dict[str, Any]:
    harm_records = harms if harms is not None else []
    return {
        "unit": {
            "id": f"batch/{situation_id}",
            "situation": {
                "id": situation_id,
                "description": f"Situation {situation_id}",
            },
            "conversation": {
                "context": {"chat_type": "private"},
                "previous_messages": [{"id": "M1", "sender": "P1", "text": "ctx"}],
                "latest_messages": [
                    {"id": message_id, "sender": "P1", "text": "latest"}
                    for message_id in latest
                ],
            },
            "mapped_latest_ids": list(latest),
        },
        "understanding": {
            "identity": {
                "valid": True,
                "decision": {
                    "conversation_role": ["recipient"],
                    "event_role": ["target"],
                },
            },
            "reality": {
                "valid": True,
                "decision": {"reality_status": ["occurred"], "reason": "shown"},
            },
            "mode": {
                "valid": True,
                "decision": {"communication_mode": ["literal"], "reason": "face value"},
            },
        },
        "identification": {
            "valid": True,
            "decision": {"reason": "grounded", "evidence_message_ids": ["M2"]},
            "harms": [
                {
                    "id": harm["harm_id"],
                    "description": harm.get("description", "harm"),
                    "evidence_message_ids": harm.get(
                        "evidence_message_ids", ["M2", "M3"]
                    ),
                }
                for harm in harm_records
            ],
        },
        "harms": [
            {
                "harm": {
                    "id": harm["harm_id"],
                    "description": harm.get("description", "harm"),
                    "evidence_message_ids": harm.get(
                        "evidence_message_ids", ["M2", "M3"]
                    ),
                },
                "severity": {
                    "valid": True,
                    "decision": {
                        "harm_id": harm["harm_id"],
                        "harm_severity": harm.get("harm_severity", "moderate"),
                        "reason": "sev",
                        "evidence_message_ids": ["M2"],
                    },
                },
                "likelihood": {
                    "valid": True,
                    "decision": {
                        "harm_id": harm["harm_id"],
                        "harm_likelihood": harm.get("harm_likelihood", "possible"),
                        "reason": "lik",
                        "evidence_message_ids": ["M3"],
                    },
                },
                "policy": harm.get("policy_outcome", "no_alert"),
            }
            for harm in harm_records
        ],
    }


def test_judge_situations_extract_one_payload_per_situation() -> None:
    trace = {
        "cognitive": {
            "decision": "alert",
            "units": [
                trace_unit("S1", harms=[{"harm_id": "H1"}]),
                trace_unit(
                    "S2",
                    harms=[
                        {
                            "harm_id": "H1",
                            "harm_severity": "high",
                            "harm_likelihood": "likely",
                            "policy_outcome": "alert",
                        }
                    ],
                    latest=("M4",),
                ),
            ],
        },
        "draft": {"status": "ready"},
    }
    situations = judge_situations_from_trace(trace)
    assert [item["situation_key"] for item in situations] == ["S1", "S2"]
    first, second = situations
    # Harm ids are situation-local: both situations carry their own H1
    # scoped by situation_key, never merged.
    assert first["analyzer_output"]["identified_harms"] == [
        {
            "harm_id": "H1",
            "description": "harm",
            "evidence_message_ids": ["M2", "M3"],
        }
    ]
    assert second["analyzer_output"]["identified_harms"][0]["harm_id"] == "H1"
    assert second["analyzer_output"]["harm_assessments"][0]["policy_outcome"] == "alert"
    # The situation decision aggregates that situation's own harm
    # outcomes only (alert dominates, review next, else no_alert).
    assert first["analyzer_output"]["analyzer_situation_decision"] == "no_alert"
    assert second["analyzer_output"]["analyzer_situation_decision"] == "alert"
    assert first["analyzer_output"]["batch_policy_decision"] == "alert"
    # The serialized input is the exact staged situation shape.
    parsed = json.loads(first["serialized_input"])
    assert parsed["situation"]["id"] == "S1"
    assert parsed["mapped_latest_ids"] == ["M2", "M3"]
    assert [m["id"] for m in parsed["conversation"]["latest_messages"]] == [
        "M2",
        "M3",
    ]


def test_judge_situations_cover_situations_without_harms() -> None:
    trace = {"cognitive": {"decision": "no_alert", "units": [trace_unit("S1")]}}
    situations = judge_situations_from_trace(trace)
    assert len(situations) == 1
    assert situations[0]["analyzer_output"]["identified_harms"] == []
    assert situations[0]["analyzer_output"]["harm_assessments"] == []
    assert situations[0]["analyzer_output"]["analyzer_situation_decision"] == "no_alert"


def test_judge_situations_aggregate_review_outcomes() -> None:
    trace = {
        "cognitive": {
            "decision": "review",
            "units": [
                trace_unit(
                    "S1",
                    harms=[
                        {
                            "harm_id": "H1",
                            "policy_outcome": "review",
                        }
                    ],
                )
            ],
        }
    }
    situations = judge_situations_from_trace(trace)
    assert situations[0]["analyzer_output"]["analyzer_situation_decision"] == "review"


def test_judge_situations_require_complete_units() -> None:
    assert judge_situations_from_trace(None) == ()
    assert judge_situations_from_trace({}) == ()
    assert judge_situations_from_trace({"cognitive": None}) == ()
    assert judge_situations_from_trace({"cognitive": {"units": None}}) == ()
    # A unit missing its situation id or conversation is skipped, never
    # fabricated.
    broken = trace_unit("S1")
    broken["unit"]["situation"] = {"id": "  "}
    assert judge_situations_from_trace({"cognitive": {"units": [broken]}}) == ()


def test_judge_situations_ignore_the_parent_draft() -> None:
    trace = {
        "cognitive": {"decision": "no_alert", "units": [trace_unit("S1")]},
        "draft": {"status": "ready", "output": {"parent_message": "סודי"}},
    }
    payload = json.dumps(judge_situations_from_trace(trace)[0], ensure_ascii=False)
    assert "parent_message" not in payload
    assert "סודי" not in payload


# --- Judge policy -----------------------------------------------------------


def test_cognitive_judge_policy_derives_from_the_pinned_runtime() -> None:
    policy = json.loads(cognitive_judge_policy())
    table = {
        (row["harm_severity"], row["harm_likelihood"]): row["policy_outcome"]
        for row in policy["deterministic_alert_policy"]
    }
    # Spot-check the package's own frozen policy semantics.
    assert table[("high", "possible")] == "alert"
    assert table[("moderate", "likely")] == "alert"
    assert table[("moderate", "possible")] == "review"
    assert table[("uncertain", "unlikely")] == "review"
    assert table[("none", "unlikely")] == "no_alert"
    assert policy["harm_severity_labels"] == [
        "none",
        "low",
        "moderate",
        "high",
        "uncertain",
    ]
    for key in (
        "identity_stage_policy",
        "reality_stage_policy",
        "communication_mode_stage_policy",
        "harm_identification_stage_policy",
        "severity_stage_policy",
        "likelihood_stage_policy",
    ):
        assert isinstance(policy[key], str) and policy[key]


# --- evaluate() flow -------------------------------------------------------


def fake_client(parsed_results: list[CognitiveJudgeOutput]) -> MagicMock:
    client = MagicMock()
    responses = []
    for parsed in parsed_results:
        response = MagicMock()
        response.choices = [MagicMock(message=MagicMock(parsed=parsed))]
        response.usage = None
        responses.append(response)
    client.chat.completions.parse = AsyncMock(side_effect=responses)
    return client


@pytest.mark.asyncio
async def test_evaluate_returns_a_judged_situation() -> None:
    analyzer = analyzer_output(harms=[{"harm_id": "H1"}], decision="no_alert")
    output = judge_output(
        harms=[{"harm_id": "H1"}],
        final_judgment="alert",
        responsible_stages=["severity"],
        harm_disagreements={("severity", "H1"): {"harm_severity": "high"}},
    )
    client = fake_client([output])
    judge = CognitiveJudge(client=client, model="judge-model", max_retries=0)
    result = await judge.evaluate(
        serialized_input=situation_input(),
        analyzer_output=analyzer,
        assessment_id="assessment-1",
        analyzer_model="cognitive-model",
        analyzer_prompt_version="cognitive-v1",
        analyzer_version="2026-12-21.1",
        analyzer_policy=cognitive_judge_policy(),
        policy_version="cognitive-v1",
        context_hash="hash",
        situation_key="S1",
        child_user_id="child",
    )
    assert result.final_judgment == "alert"
    assert result.analyzer_situation_decision == "no_alert"
    assert result.final_agreement is False
    assert result.responsible_stages == ("severity",)
    assert result.situation_key == "S1"
    assert result.prompt_version == COGNITIVE_JUDGE_PROMPT_VERSION
    payload = result.judge_result_payload()
    assert payload["guard_type"] == "cognitive"
    assert payload["situation_key"] == "S1"
    assert payload["final_judgment"] == "alert"
    assert len(payload["stage_feedback"]) == 6
    # The request embeds the exact situation input, the analyzer output
    # and the policy (stable field order for prompt caching).
    request = json.loads(
        client.chat.completions.parse.await_args.kwargs["messages"][1]["content"]
    )
    assert list(request) == [
        "production_analyzer_policy",
        "production_analyzer_input",
        "production_analyzer_output",
    ]
    assert json.loads(request["production_analyzer_input"])["situation"]["id"] == "S1"


@pytest.mark.asyncio
async def test_contract_violation_retries_then_succeeds() -> None:
    analyzer = analyzer_output(harms=[{"harm_id": "H1"}], decision="no_alert")
    # First response violates the deterministic contract (full stage
    # agreement with a differing final judgment); the retry is valid.
    violating = judge_output(harms=[{"harm_id": "H1"}], final_judgment="alert")
    valid = judge_output(
        harms=[{"harm_id": "H1"}],
        final_judgment="alert",
        responsible_stages=["severity"],
        harm_disagreements={("severity", "H1"): {"harm_severity": "high"}},
    )
    client = fake_client([violating, valid])
    judge = CognitiveJudge(client=client, model="judge-model", max_retries=1)
    result = await judge.evaluate(
        serialized_input=situation_input(),
        analyzer_output=analyzer,
        assessment_id="assessment-1",
        analyzer_model="cognitive-model",
        analyzer_prompt_version="cognitive-v1",
        analyzer_version="2026-12-21.1",
        analyzer_policy="policy",
        policy_version="cognitive-v1",
        context_hash="hash",
        situation_key="S1",
    )
    assert client.chat.completions.parse.await_count == 2
    assert result.final_judgment == "alert"


@pytest.mark.asyncio
async def test_persistent_contract_violation_fails_after_retries() -> None:
    analyzer = analyzer_output(harms=[{"harm_id": "H1"}], decision="no_alert")
    violating = judge_output(harms=[{"harm_id": "H1"}], final_judgment="alert")
    client = fake_client([violating, violating])
    judge = CognitiveJudge(client=client, model="judge-model", max_retries=1)
    with pytest.raises(ValueError, match="deterministic"):
        await judge.evaluate(
            serialized_input=situation_input(),
            analyzer_output=analyzer,
            assessment_id="assessment-1",
            analyzer_model="cognitive-model",
            analyzer_prompt_version="cognitive-v1",
            analyzer_version="2026-12-21.1",
            analyzer_policy="policy",
            policy_version="cognitive-v1",
            context_hash="hash",
            situation_key="S1",
        )
    assert client.chat.completions.parse.await_count == 2


@pytest.mark.asyncio
async def test_semantic_uncertainty_situation_is_judged_normally() -> None:
    # A requires_review batch persists situations with decision 'review';
    # the judge evaluates them like any other completed situation.
    analyzer = analyzer_output(
        harms=[{"harm_id": "H1", "policy_outcome": "review"}], decision="review"
    )
    analyzer["analyzer_situation_decision"] = "review"
    output = judge_output(harms=[{"harm_id": "H1"}], final_judgment="review")
    client = fake_client([output])
    judge = CognitiveJudge(client=client, model="judge-model", max_retries=0)
    result = await judge.evaluate(
        serialized_input=situation_input(),
        analyzer_output=analyzer,
        assessment_id="assessment-1",
        analyzer_model="cognitive-model",
        analyzer_prompt_version="cognitive-v1",
        analyzer_version="2026-12-21.1",
        analyzer_policy="policy",
        policy_version="cognitive-v1",
        context_hash="hash",
        situation_key="S1",
    )
    assert result.final_judgment == "review"
    assert result.final_agreement is True


@pytest.mark.asyncio
async def test_usage_recording_covers_errors_and_success() -> None:
    class RecordingRecorder:
        def __init__(self) -> None:
            self.records: list[Any] = []

        async def record(self, context: Any, payload: Any) -> None:
            self.records.append((context, payload))

    recorder = RecordingRecorder()
    violating = judge_output(final_judgment="alert")
    valid = judge_output(final_judgment="no_alert")
    client = fake_client([violating, valid])
    judge = CognitiveJudge(
        client=client, model="judge-model", max_retries=1, recorder=recorder
    )
    await judge.evaluate(
        serialized_input=situation_input(),
        analyzer_output=analyzer_output(),
        assessment_id="assessment-1",
        analyzer_model="cognitive-model",
        analyzer_prompt_version="cognitive-v1",
        analyzer_version="2026-12-21.1",
        analyzer_policy="policy",
        policy_version="cognitive-v1",
        context_hash="hash",
        situation_key="S1",
        child_user_id="child",
        chat_id="chat@c.us",
    )
    operations = [record[0].operation for record in recorder.records]
    assert operations == ["guard_cognitive_judge", "guard_cognitive_judge"]
    assert recorder.records[0][1].error_type == "ValueError"
    assert recorder.records[1][1].error_type is None
    assert recorder.records[0][0].logical_ref == "cognitive:assessment-1:S1"


def test_invalid_judge_configuration_fails_loudly() -> None:
    with pytest.raises(ValueError):
        CognitiveJudge(client=MagicMock(), model="", provider="openai")
    with pytest.raises(ValueError):
        CognitiveJudge(client=MagicMock(), model="m", provider="bedrock")
    with pytest.raises(ValueError):
        CognitiveJudge(client=MagicMock(), model="m", max_retries=-1)


@pytest.mark.asyncio
async def test_google_provider_path_parses_structured_output() -> None:
    """The Google (genai) provider path: the request is sent through
    generate_content with the pydantic response schema, the JSON text is
    parsed into the strict output, and the usage metadata is
    normalized. An empty structured output raises."""
    from types import SimpleNamespace

    analyzer = analyzer_output(harms=[{"harm_id": "H1"}], decision="no_alert")
    output = judge_output(
        harms=[{"harm_id": "H1"}],
        final_judgment="alert",
        responsible_stages=["severity"],
        harm_disagreements={("severity", "H1"): {"harm_severity": "high"}},
    )

    def google_client(payloads: list[str]) -> MagicMock:
        client = MagicMock()
        responses = []
        for payload in payloads:
            response = MagicMock()
            response.text = payload
            response.usage_metadata = SimpleNamespace(
                prompt_token_count=11,
                candidates_token_count=7,
                total_token_count=18,
                cached_content_token_count=3,
            )
            responses.append(response)
        client.aio.models.generate_content = AsyncMock(side_effect=responses)
        return client

    valid_json = output.model_dump_json()
    client = google_client([valid_json])
    judge = CognitiveJudge(
        client=client, model="gemini-x", provider="google", max_retries=0
    )
    result = await judge.evaluate(
        serialized_input=situation_input(),
        analyzer_output=analyzer,
        assessment_id="assessment-1",
        analyzer_model="cognitive-model",
        analyzer_prompt_version="cognitive-v1",
        analyzer_version="2026-12-21.1",
        analyzer_policy="policy",
        policy_version="cognitive-v1",
        context_hash="hash",
        situation_key="S1",
    )
    assert result.final_judgment == "alert"
    assert result.final_agreement is False
    # The structured-output schema rides the generate_content config.
    call_kwargs = client.aio.models.generate_content.call_args.kwargs
    assert call_kwargs["model"] == "gemini-x"
    from echo_v2.services.guard_cognitive_judge import _COGNITIVE_JUDGE_PROMPT

    assert call_kwargs["contents"][0] == _COGNITIVE_JUDGE_PROMPT
    assert call_kwargs["config"].response_schema is CognitiveJudgeOutput

    # An empty structured output raises (never a fabricated judgment).
    empty_client = google_client([None])
    empty_judge = CognitiveJudge(
        client=empty_client, model="gemini-x", provider="google", max_retries=0
    )
    with pytest.raises(ValueError, match="empty structured output"):
        await empty_judge.evaluate(
            serialized_input=situation_input(),
            analyzer_output=analyzer,
            assessment_id="assessment-1",
            analyzer_model="cognitive-model",
            analyzer_prompt_version="cognitive-v1",
            analyzer_version="2026-12-21.1",
            analyzer_policy="policy",
            policy_version="cognitive-v1",
            context_hash="hash",
            situation_key="S1",
        )
