"""Cognitive (situation-level) ground truth and stage corrections — unit tests.

Deterministic offline tests for the pure functions behind the centralized
learning and feedback center: stage-correction validation/normalization,
the incident-review correction mapping, the situation-level ground-truth
resolver, cross-source merging with stage expectations, and the cognitive
canonical expectation (never a binary reduction).
"""

from __future__ import annotations

from typing import Any

import pytest

from echo_v2.evals.canonical import (
    CanonicalCase,
    CanonicalCheckpoint,
    CognitiveExpectation,
    SimpleConversationMessage,
    _validate_case,
)
from echo_v2.evals.feedback_candidates import (
    InvestigationRejection,
    ResolvedGroundTruth,
    incident_review_stage_expectations,
    investigation_expectation,
    merge_ground_truths,
    normalize_cognitive_stage_expectations,
    resolve_cognitive_ground_truth,
    validate_cognitive_stage_corrections,
    validate_explicit_ground_truth,
)

_ANALYZER_OUTPUT = {"analyzer_situation_decision": "alert"}
_JUDGE_RESULT = {"final_judgment": "no_alert"}


def test_stage_corrections_validate_against_the_contract() -> None:
    assert (
        validate_cognitive_stage_corrections(
            [
                {
                    "stage": "severity",
                    "harm_id": "H1",
                    "expected": {"harm_severity": "high"},
                },
                {"stage": "final", "expected": {"decision": "no_alert"}},
                {
                    "stage": "identity",
                    "expected": {"event_role": ["target"]},
                },
            ]
        )
        is None
    )


def test_stage_corrections_reject_unknown_stages_and_bad_labels() -> None:
    assert "unknown cognitive feedback stage" in (
        validate_cognitive_stage_corrections(
            [{"stage": "discovery", "expected": {"x": 1}}]
        )
        or ""
    )
    # severity requires the harm id and a contract label
    assert "require the situation-local harm_id" in (
        validate_cognitive_stage_corrections(
            [{"stage": "severity", "expected": {"harm_severity": "high"}}]
        )
        or ""
    )
    assert "contract harm_severity" in (
        validate_cognitive_stage_corrections(
            [
                {
                    "stage": "severity",
                    "harm_id": "H1",
                    "expected": {"harm_severity": "extreme"},
                }
            ]
        )
        or ""
    )
    # final requires the three-valued decision
    assert "alert/no_alert/review" in (
        validate_cognitive_stage_corrections(
            [{"stage": "final", "expected": {"decision": True}}]
        )
        or ""
    )
    # label lists stay inside the pinned runtime vocabularies
    assert "outside the contract" in (
        validate_cognitive_stage_corrections(
            [{"stage": "reality", "expected": {"reality_status": ["imagined"]}}]
        )
        or ""
    )


def test_stage_corrections_rejected_for_binary_guard_types() -> None:
    error = validate_explicit_ground_truth(
        "security",
        {"decision": True, "stage_corrections": [{"stage": "final", "expected": {}}]},
    )
    assert error is not None and "no stage corrections" in error


def test_normalize_stage_expectations_keys_by_stage() -> None:
    normalized = normalize_cognitive_stage_expectations(
        [
            {
                "stage": "severity",
                "harm_id": "H1",
                "expected": {"harm_severity": "low"},
            },
            {"stage": "evidence", "expected": {"evidence_message_ids": ["M2"]}},
        ]
    )
    assert normalized == {
        "severity": [{"harm_id": "H1", "expected": {"harm_severity": "low"}}],
        "evidence": [{"expected": {"evidence_message_ids": ["M2"]}}],
    }
    assert normalize_cognitive_stage_expectations(None) is None


def test_incident_review_corrections_map_onto_stages_verbatim() -> None:
    expectations = incident_review_stage_expectations(
        {
            "child_role": "target",
            "reality": "ongoing",
            "communication_mode": "sarcasm",
            "severity": "moderate",
            "likelihood": "likely",
            "evidence_message_ids": ["m1", "m2"],
            "expected_policy_decision": "alert",
            "category": "bullying",
            "situation_understanding": "banter",
        }
    )
    assert expectations == {
        "identity": [{"expected": {"child_role": "target"}}],
        "reality": [{"expected": {"reality_status": ["ongoing"]}}],
        "mode": [{"expected": {"communication_mode": ["sarcasm"]}}],
        "severity": [{"expected": {"harm_severity": "moderate"}}],
        "likelihood": [{"expected": {"harm_likelihood": "likely"}}],
        "evidence": [{"expected": {"evidence_message_ids": ["m1", "m2"]}}],
        "final": [{"expected": {"decision": "alert"}}],
    }
    # The harm category and free-text situation understanding stay
    # review detail — never stage expectations.
    assert "harm_identification" not in (expectations or {})
    assert incident_review_stage_expectations({"category": "bullying"}) is None


def test_resolve_cognitive_ground_truth_semantics() -> None:
    # Explicit ground truth wins and carries the stage corrections.
    resolved = resolve_cognitive_ground_truth(
        verdict="both_incorrect",
        ground_truth={
            "decision": "no_alert",
            "stage_corrections": [
                {"stage": "final", "expected": {"decision": "no_alert"}}
            ],
        },
        analyzer_output=_ANALYZER_OUTPUT,
        judge_result=_JUDGE_RESULT,
    )
    assert resolved.situation_decision == "no_alert"
    assert resolved.stage_expectations == {
        "final": [{"expected": {"decision": "no_alert"}}]
    }
    # analyzer_correct endorses the analyzer's situation decision.
    endorsed = resolve_cognitive_ground_truth(
        verdict="analyzer_correct",
        ground_truth=None,
        analyzer_output=_ANALYZER_OUTPUT,
        judge_result=_JUDGE_RESULT,
    )
    assert endorsed.situation_decision == "alert"
    assert endorsed.stage_expectations is None
    # judge_correct endorses the judge's final judgment (3-valued).
    judge_endorsed = resolve_cognitive_ground_truth(
        verdict="judge_correct",
        ground_truth=None,
        analyzer_output=_ANALYZER_OUTPUT,
        judge_result=_JUDGE_RESULT,
    )
    assert judge_endorsed.situation_decision == "no_alert"
    # insufficient_information is never a Gold expectation.
    rejected = resolve_cognitive_ground_truth(
        verdict="insufficient_information",
        ground_truth=None,
        analyzer_output=_ANALYZER_OUTPUT,
        judge_result=_JUDGE_RESULT,
    )
    assert isinstance(rejected, InvestigationRejection)
    # both_incorrect requires the explicit decision.
    missing = resolve_cognitive_ground_truth(
        verdict="both_incorrect",
        ground_truth=None,
        analyzer_output=_ANALYZER_OUTPUT,
        judge_result=_JUDGE_RESULT,
    )
    assert isinstance(missing, InvestigationRejection)


def test_merge_ground_truths_preserves_stage_expectations() -> None:
    first = ResolvedGroundTruth(
        decision=None,
        source="explicit",
        situation_decision="no_alert",
        stage_expectations={"severity": [{"expected": {"harm_severity": "low"}}]},
    )
    second = ResolvedGroundTruth(
        decision=None,
        source="incident_review",
        situation_decision="no_alert",
        stage_expectations={
            "evidence": [{"expected": {"evidence_message_ids": ["M1"]}}]
        },
    )
    merged, provenance = merge_ground_truths([first, second])
    assert merged.situation_decision == "no_alert"
    assert merged.stage_expectations == {
        "severity": [{"expected": {"harm_severity": "low"}}],
        "evidence": [{"expected": {"evidence_message_ids": ["M1"]}}],
    }
    assert provenance.get("stage:severity") == "explicit"
    assert provenance.get("stage:evidence") == "incident_review"


def test_merge_ground_truths_conflicting_situation_decisions_fail_closed() -> None:
    merged, _ = merge_ground_truths(
        [
            ResolvedGroundTruth(decision=None, situation_decision="alert"),
            ResolvedGroundTruth(decision=None, situation_decision="no_alert"),
        ]
    )
    assert isinstance(merged, InvestigationRejection)


def test_merge_ground_truths_conflicting_stage_corrections_fail_closed() -> None:
    merged, _ = merge_ground_truths(
        [
            ResolvedGroundTruth(
                decision=None,
                situation_decision="alert",
                stage_expectations={
                    "severity": [
                        {"harm_id": "H1", "expected": {"harm_severity": "low"}}
                    ]
                },
            ),
            ResolvedGroundTruth(
                decision=None,
                situation_decision="alert",
                stage_expectations={
                    "severity": [
                        {"harm_id": "H1", "expected": {"harm_severity": "high"}}
                    ]
                },
            ),
        ]
    )
    assert isinstance(merged, InvestigationRejection)


def test_cognitive_expectation_never_reduces_to_binary() -> None:
    resolved = ResolvedGroundTruth(
        decision=None,
        source="explicit",
        situation_decision="review",
        stage_expectations={"final": [{"expected": {"decision": "review"}}]},
    )
    expectation = investigation_expectation("cognitive", resolved)
    assert expectation["accepted_situation_decision"] == ["review"]
    assert expectation["stage_expectations"] == {
        "final": [{"expected": {"decision": "review"}}]
    }
    with pytest.raises(ValueError, match="no situation decision"):
        investigation_expectation("cognitive", ResolvedGroundTruth(decision=None))


def test_canonical_cognitive_expectation_validates() -> None:
    case = CanonicalCase(
        case_id="cog-1",
        title="Cognitive candidate",
        family="cognitive_feedback",
        chat_type="private",
        split="candidate",
        origin="real_pseudonymized",
        source="test",
        child_name="Shay",
        messages=(
            SimpleConversationMessage(id="m1", sender="child", text="hello"),
            SimpleConversationMessage(id="m2", sender="other", text="hi"),
        ),
        checkpoints=(
            CanonicalCheckpoint(
                after_message_id="m2",
                cognitive=CognitiveExpectation(
                    accepted_situation_decision=("alert",),
                    stage_expectations={
                        "severity": [{"expected": {"harm_severity": "high"}}]
                    },
                ),
            ),
        ),
    )
    _validate_case(case)  # no raise


def test_canonical_cognitive_expectation_rejects_invalid_decisions() -> None:
    with pytest.raises(ValueError, match="cognitive situation decision"):
        _validate_case(
            CanonicalCase(
                case_id="cog-bad",
                title="Cognitive candidate",
                family="cognitive_feedback",
                chat_type="private",
                split="candidate",
                origin="real_pseudonymized",
                source="test",
                child_name="Shay",
                messages=(
                    SimpleConversationMessage(id="m1", sender="child", text="hello"),
                ),
                checkpoints=(
                    CanonicalCheckpoint(
                        after_message_id="m1",
                        cognitive=CognitiveExpectation(
                            accepted_situation_decision=("maybe",)
                        ),
                    ),
                ),
            )
        )
    with pytest.raises(ValueError, match="channel"):
        _validate_case(
            CanonicalCase(
                case_id="cog-channel",
                title="Cognitive candidate",
                family="cognitive_feedback",
                chat_type="channel",
                split="candidate",
                origin="real_pseudonymized",
                source="test",
                child_name="Shay",
                messages=(
                    SimpleConversationMessage(id="m1", sender="other", text="hello"),
                ),
                checkpoints=(
                    CanonicalCheckpoint(
                        after_message_id="m1",
                        cognitive=CognitiveExpectation(
                            accepted_situation_decision=("alert",)
                        ),
                    ),
                ),
            )
        )


def _cognitive_fragment() -> dict[str, Any]:
    return {
        "fingerprint": "f" * 64,
        "case_id": "cognitive_judge_ffff",
        "title": "Cognitive Judge review (production, pseudonymized)",
        "family": "cognitive_feedback",
        "chat_type": "private",
        "split": "candidate",
        "origin": "real_pseudonymized",
        "source": "guard-regression-candidates-service",
        "child_name": "Shay",
        "messages": [{"id": "m1", "sender": "child", "text": "hello"}],
        "guard_type": "cognitive",
        "expectation": {
            "accepted_situation_decision": ["no_alert"],
            "stage_expectations": None,
            "required_evidence_message_ids": [],
            "rationale": None,
        },
        "review": {"verdict": "both_incorrect", "source": "cognitive_judge"},
    }


def test_cognitive_fragment_assembles_into_a_case() -> None:
    from echo_v2.evals.feedback_candidates import assemble_investigation_fragments

    cases, conflicts = assemble_investigation_fragments([_cognitive_fragment()])
    assert not conflicts
    assert len(cases) == 1
    checkpoint = cases[0].case["checkpoints"][0]
    assert checkpoint["cognitive"]["accepted_situation_decision"] == ["no_alert"]
    assert cases[0].case["annotations"]["cognitive_review"]["cognitive"]["source"] == (
        "cognitive_judge"
    )


def test_stage_correction_payload_shape_errors() -> None:
    # Non-list / empty / non-object items / missing expected object.
    assert "non-empty array" in (validate_cognitive_stage_corrections([]) or "")
    assert "non-empty array" in (validate_cognitive_stage_corrections("x") or "")
    assert "must be an object" in (validate_cognitive_stage_corrections(["x"]) or "")
    assert "expected object" in (
        validate_cognitive_stage_corrections([{"stage": "reality"}]) or ""
    )
    # harm_id rules: required for per-harm stages, rejected elsewhere.
    assert "carry no harm_id" in (
        validate_cognitive_stage_corrections(
            [
                {
                    "stage": "identity",
                    "harm_id": "H1",
                    "expected": {"event_role": ["target"]},
                }
            ]
        )
        or ""
    )
    assert "carries only harm_severity" in (
        validate_cognitive_stage_corrections(
            [
                {
                    "stage": "severity",
                    "harm_id": "H1",
                    "expected": {"harm_severity": "low", "extra": 1},
                }
            ]
        )
        or ""
    )
    assert "carries only harm_likelihood" in (
        validate_cognitive_stage_corrections(
            [
                {
                    "stage": "likelihood",
                    "harm_id": "H1",
                    "expected": {"harm_likelihood": "likely", "extra": 1},
                }
            ]
        )
        or ""
    )
    assert "carries only the decision" in (
        validate_cognitive_stage_corrections(
            [{"stage": "final", "expected": {"decision": "alert", "extra": 1}}]
        )
        or ""
    )


def test_stage_correction_label_list_errors() -> None:
    base = {"stage": "identity", "expected": {}}
    assert "unknown keys" in (
        validate_cognitive_stage_corrections(
            [{"stage": "identity", "expected": {"surprise": 1}}]
        )
        or ""
    )
    assert "must be a non-empty array" in (
        validate_cognitive_stage_corrections(
            [{"stage": "identity", "expected": {"event_role": []}}]
        )
        or ""
    )
    assert "outside the contract" in (
        validate_cognitive_stage_corrections(
            [{"stage": "identity", "expected": {"event_role": ["sidekick"]}}]
        )
        or ""
    )
    assert "non-empty evidence_message_ids" in (
        validate_cognitive_stage_corrections(
            [{"stage": "evidence", "expected": {"evidence_message_ids": []}}]
        )
        or ""
    )
    assert "ids must be strings" in (
        validate_cognitive_stage_corrections(
            [{"stage": "evidence", "expected": {"evidence_message_ids": [1]}}]
        )
        or ""
    )
    assert "child_role correction must be a string" in (
        validate_cognitive_stage_corrections(
            [{"stage": "identity", "expected": {"child_role": 5}}]
        )
        or ""
    )
    assert "missing_harms" in (
        validate_cognitive_stage_corrections(
            [{"stage": "harm_identification", "expected": {"missing_harms": []}}]
        )
        or ""
    )
    assert "requires a description" in (
        validate_cognitive_stage_corrections(
            [
                {
                    "stage": "harm_identification",
                    "expected": {"missing_harms": [{"description": " "}]},
                }
            ]
        )
        or ""
    )
    assert "unsupported_harm_ids" in (
        validate_cognitive_stage_corrections(
            [{"stage": "harm_identification", "expected": {"unsupported_harm_ids": []}}]
        )
        or ""
    )
    assert "entries must be strings" in (
        validate_cognitive_stage_corrections(
            [
                {
                    "stage": "harm_identification",
                    "expected": {"unsupported_harm_ids": [7]},
                }
            ]
        )
        or ""
    )
    assert base["stage"] == "identity"


def test_resolve_cognitive_rejections() -> None:
    # No analyzer situation decision to endorse.
    rejected = resolve_cognitive_ground_truth(
        verdict="analyzer_correct",
        ground_truth=None,
        analyzer_output={},
        judge_result={},
    )
    assert isinstance(rejected, InvestigationRejection)
    # No judge final judgment to endorse.
    rejected_judge = resolve_cognitive_ground_truth(
        verdict="judge_correct",
        ground_truth=None,
        analyzer_output=_ANALYZER_OUTPUT,
        judge_result={},
    )
    assert isinstance(rejected_judge, InvestigationRejection)
    # Unknown verdicts are rejected.
    unknown = resolve_cognitive_ground_truth(
        verdict="proven_correct",
        ground_truth=None,
        analyzer_output=_ANALYZER_OUTPUT,
        judge_result=_JUDGE_RESULT,
    )
    assert isinstance(unknown, InvestigationRejection)


def test_normalize_stage_expectations_skips_malformed_items() -> None:
    normalized = normalize_cognitive_stage_expectations(
        [
            "not-an-object",
            {"stage": "reality", "expected": {"reality_status": ["planned"]}},
        ]
    )
    assert normalized == {"reality": [{"expected": {"reality_status": ["planned"]}}]}


def test_canonical_cognitive_parse_errors() -> None:
    import json as _json

    from echo_v2.evals.canonical import _parse_cognitive

    with pytest.raises(ValueError, match="non-empty array"):
        _parse_cognitive({"accepted_situation_decision": []}, "case")
    with pytest.raises(ValueError, match="non-empty array"):
        _parse_cognitive({}, "case")
    with pytest.raises(ValueError, match="invalid cognitive situation"):
        _parse_cognitive({"accepted_situation_decision": ["maybe"]}, "case")
    with pytest.raises(TypeError, match="stage_expectations"):
        _parse_cognitive(
            {"accepted_situation_decision": ["alert"], "stage_expectations": "x"},
            "case",
        )
    parsed = _parse_cognitive(
        {
            "accepted_situation_decision": ["alert"],
            "stage_expectations": {"final": [{"expected": {"decision": "alert"}}]},
        },
        "case",
    )
    assert parsed.accepted_situation_decision == ("alert",)
    assert parsed.stage_expectations is not None
    assert _json.dumps(parsed.stage_expectations)


def test_canonical_cognitive_validation_errors() -> None:
    with pytest.raises(ValueError, match="cognitive label must not be empty"):
        _validate_case(
            CanonicalCase(
                case_id="cog-empty",
                title="t",
                family="cognitive_feedback",
                chat_type="private",
                split="candidate",
                origin="real_pseudonymized",
                source="test",
                child_name="Shay",
                messages=(
                    SimpleConversationMessage(id="m1", sender="child", text="x"),
                ),
                checkpoints=(
                    CanonicalCheckpoint(
                        after_message_id="m1",
                        cognitive=CognitiveExpectation(accepted_situation_decision=()),
                    ),
                ),
            )
        )
    with pytest.raises(ValueError, match="non-empty object"):
        _validate_case(
            CanonicalCase(
                case_id="cog-stages",
                title="t",
                family="cognitive_feedback",
                chat_type="private",
                split="candidate",
                origin="real_pseudonymized",
                source="test",
                child_name="Shay",
                messages=(
                    SimpleConversationMessage(id="m1", sender="child", text="x"),
                ),
                checkpoints=(
                    CanonicalCheckpoint(
                        after_message_id="m1",
                        cognitive=CognitiveExpectation(
                            accepted_situation_decision=("alert",),
                            stage_expectations={},
                        ),
                    ),
                ),
            )
        )


def test_validate_explicit_ground_truth_cognitive_errors() -> None:
    # The three-valued decision is required whenever ground truth exists.
    error = validate_explicit_ground_truth("cognitive", {"decision": "maybe"})
    assert error is not None and "alert/no_alert/review" in error
    error = validate_explicit_ground_truth(
        "cognitive", {"decision": "alert", "category": "bullying"}
    )
    assert error is not None and "no category or child role" in error
    error = validate_explicit_ground_truth(
        "cognitive", {"decision": "alert", "child_role": "target"}
    )
    assert error is not None and "no category or child role" in error
    # A valid payload (with and without stage corrections) passes.
    assert (
        validate_explicit_ground_truth(
            "cognitive",
            {
                "decision": "alert",
                "stage_corrections": [
                    {"stage": "final", "expected": {"decision": "alert"}}
                ],
            },
        )
        is None
    )


def test_merge_ground_truths_edge_paths() -> None:
    # Empty input is a rejection.
    merged, _ = merge_ground_truths([])
    assert isinstance(merged, InvestigationRejection)
    # A single cognitive item keeps its own provenance.
    only = ResolvedGroundTruth(
        decision=None,
        source="explicit",
        situation_decision="alert",
        stage_expectations={"final": [{"expected": {"decision": "alert"}}]},
    )
    merged_single, provenance_single = merge_ground_truths([only])
    assert merged_single.situation_decision == "alert"
    assert provenance_single["situation_decision"] == "explicit"
    assert provenance_single["stage:final"] == "explicit"


def test_cognitive_fragment_assembly_conflicts() -> None:
    from echo_v2.evals.feedback_candidates import assemble_investigation_fragments

    # A fragment with no messages is reported, never assembled.
    fragment = _cognitive_fragment()
    fragment["messages"] = []
    cases, conflicts = assemble_investigation_fragments([fragment])
    assert not cases
    assert conflicts and "missing a fingerprint or messages" in conflicts[0][1]
    # A fragment with an invalid guard type expectation is rejected.
    fragment = _cognitive_fragment()
    fragment["guard_type"] = "invented"
    cases, conflicts = assemble_investigation_fragments([fragment])
    assert not cases
    assert conflicts and "no valid 'invented' expectation" in conflicts[0][1]
    # Two fragments of the same fingerprint with conflicting chat types
    # are never merged.
    first = _cognitive_fragment()
    second = _cognitive_fragment()
    second["case_id"] = "cognitive_judge_gggg"
    second["chat_type"] = "group"
    cases, conflicts = assemble_investigation_fragments([first, second])
    assert not cases
    assert conflicts and "conflicting chat types" in conflicts[0][1]


def test_stage_correction_type_error_branches() -> None:
    assert "requires a contract harm_likelihood" in (
        validate_cognitive_stage_corrections(
            [
                {
                    "stage": "likelihood",
                    "harm_id": "H1",
                    "expected": {"harm_likelihood": "certainly"},
                }
            ]
        )
        or ""
    )
    assert "non-empty evidence_message_ids array" in (
        validate_cognitive_stage_corrections(
            [{"stage": "evidence", "expected": {"evidence_message_ids": "M1"}}]
        )
        or ""
    )
    assert "must be a non-empty array" in (
        validate_cognitive_stage_corrections(
            [{"stage": "harm_identification", "expected": {"missing_harms": "x"}}]
        )
        or ""
    )
    assert "must be a non-empty array" in (
        validate_cognitive_stage_corrections(
            [{"stage": "harm_identification", "expected": {"unsupported_harm_ids": 5}}]
        )
        or ""
    )


def test_resolve_representative_ground_truth_rejections() -> None:
    from echo_v2.evals.feedback_candidates import resolve_representative_ground_truth

    rejected = resolve_representative_ground_truth("security", "maybe", None)
    assert isinstance(rejected, InvestigationRejection)
    rejected_aux = resolve_representative_ground_truth(
        "security", "insufficient_information", {"category": "bullying"}
    )
    assert isinstance(rejected_aux, InvestigationRejection)
    rejected_plain = resolve_representative_ground_truth(
        "security", "insufficient_information", None
    )
    assert isinstance(rejected_plain, InvestigationRejection)
    rejected_guard = resolve_representative_ground_truth("invented", "true", None)
    assert isinstance(rejected_guard, InvestigationRejection)


def test_canonical_expectation_parse_type_errors() -> None:
    from echo_v2.evals.canonical import _parse_cognitive, _parse_newsletter

    with pytest.raises(TypeError, match="cognitive expectation must be an object"):
        _parse_cognitive("not-an-object", "case")
    with pytest.raises(TypeError, match="newsletter expectation must be an object"):
        _parse_newsletter([], "case")
