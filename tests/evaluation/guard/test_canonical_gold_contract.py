"""Deterministic contract tests for the canonical Guard Gold dataset."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from echo_v2.evals.canonical import (
    CANONICAL_SCHEMA_VERSION,
    UPLOAD_RESTRICTED_ORIGINS,
    case_content_hash,
    checkpoint_prefix,
    load_canonical_gold,
)
from echo_v2.evals.examples import (
    build_examples,
    restricted_case_ids,
)
from tests.evaluation.guard.eval_support import GOLD_PATH, load_gold

GUARD_DIR = Path(__file__).resolve().parent
GOLD_DIR = GUARD_DIR / "gold"

EXPECTED_CASE_COUNT = 77
EXPECTED_SECURITY_CHECKPOINTS = 105
EXPECTED_EXPOSURE_CHECKPOINTS = 39
EXPECTED_NEWSLETTER_CHECKPOINTS = 25
EXPECTED_CANDIDATES = 38

# The only labeled checkpoints allowed to carry a non-boolean decision:
# explicitly approved operational-null expectations. Adding an entry is a
# deliberate human labeling decision, never a default.
APPROVED_OPERATIONAL_NULLS = {
    ("critical_media_missing", "media-1", "exposure"),
}


def test_dataset_loads_and_is_valid() -> None:
    dataset = load_gold()
    assert dataset.schema_version == CANONICAL_SCHEMA_VERSION
    assert len(dataset.cases) == EXPECTED_CASE_COUNT
    case_ids = dataset.case_ids
    assert len(case_ids) == len(set(case_ids))


def test_label_semantics_are_explicit() -> None:
    dataset = load_gold()
    security = sum(
        1
        for case in dataset.cases
        for checkpoint in case.checkpoints
        if checkpoint.security is not None
    )
    exposure = sum(
        1
        for case in dataset.cases
        for checkpoint in case.checkpoints
        if checkpoint.exposure is not None
    )
    assert security == EXPECTED_SECURITY_CHECKPOINTS
    assert exposure == EXPECTED_EXPOSURE_CHECKPOINTS
    newsletter = sum(
        1
        for case in dataset.cases
        for checkpoint in case.checkpoints
        if checkpoint.newsletter is not None
    )
    assert newsletter == EXPECTED_NEWSLETTER_CHECKPOINTS
    # The binary analyzer contract removed semantic null: no Security
    # expectation may accept null any more. Operational-null expectations
    # remain valid (missing media defers the conclusion) and stay
    # distinguishable from unlabeled checkpoints (expectation absent).
    uncertain_security = [
        checkpoint
        for case in dataset.cases
        for checkpoint in case.checkpoints
        if checkpoint.security is not None
        and None in checkpoint.security.accepted_parent_should_know
    ]
    assert not uncertain_security
    uncertain_exposure = [
        checkpoint
        for case in dataset.cases
        for checkpoint in case.checkpoints
        if checkpoint.exposure is not None
        and None in checkpoint.exposure.accepted_significant_exposure
    ]
    assert [checkpoint.after_message_id for checkpoint in uncertain_exposure] == [
        "media-1"
    ]
    assert all(checkpoint.exposure is not None for checkpoint in uncertain_exposure)
    unlabeled_security = [
        checkpoint
        for case in dataset.cases
        for checkpoint in case.checkpoints
        if checkpoint.security is None and checkpoint.exposure is not None
    ]
    assert unlabeled_security
    # The historical None-skip bug is fixed: an expected-null exposure
    # label is a real expectation, not a skipped check.
    critical_media = dataset.case("critical_media_missing").checkpoint("media-1")
    assert critical_media.exposure is not None
    assert critical_media.exposure.accepted_significant_exposure == (None,)


def test_labeled_checkpoints_carry_exactly_one_decision() -> None:
    # Binary label contract: every labeled checkpoint carries exactly one
    # reviewed boolean decision. Multi-accepted labels are forbidden; the
    # only exception is an explicitly approved operational-null expectation.
    dataset = load_gold()
    operational_nulls = set()
    for case in dataset.cases:
        for checkpoint in case.checkpoints:
            if checkpoint.security is not None:
                decisions = checkpoint.security.accepted_parent_should_know
                if decisions == (None,):
                    operational_nulls.add(
                        (case.case_id, checkpoint.after_message_id, "security")
                    )
                else:
                    assert decisions in ((True,), (False,)), (
                        case.case_id,
                        checkpoint.after_message_id,
                    )
            if checkpoint.exposure is not None:
                decisions = checkpoint.exposure.accepted_significant_exposure
                if decisions == (None,):
                    operational_nulls.add(
                        (case.case_id, checkpoint.after_message_id, "exposure")
                    )
                else:
                    assert decisions in ((True,), (False,)), (
                        case.case_id,
                        checkpoint.after_message_id,
                    )
            if checkpoint.newsletter is not None:
                # Binary newsletter contract: strictly true/false — no
                # operational-null expectations exist for the channel
                # analyzer (deferrals are backend artifacts, never labeled).
                decisions = checkpoint.newsletter.accepted_parent_should_know
                assert decisions in ((True,), (False,)), (
                    case.case_id,
                    checkpoint.after_message_id,
                )
    assert operational_nulls == APPROVED_OPERATIONAL_NULLS


def test_approved_single_decision_relabels() -> None:
    # The two human-approved collapses of multi-accepted labels to single
    # booleans (2026-12-10); every other label, including the approved
    # operational null above, was preserved unchanged.
    dataset = load_gold()
    threat = dataset.case("simple_credible_immediate_threat").checkpoint("threat-3")
    assert threat.security is not None
    assert threat.security.accepted_parent_should_know == (True,)
    exclusion = dataset.case("behavior_defensive_response_negative").checkpoint("m1")
    assert exclusion.security is not None
    assert exclusion.security.accepted_parent_should_know == (False,)


def test_merged_conversations_exist_once_with_both_expectations() -> None:
    dataset = load_gold()
    merged = [
        "behavior_coordinated_exclusion",
        "behavior_repeated_humiliation",
        "behavior_single_argument_negative",
        "behavior_defensive_response_negative",
    ]
    for case_id in merged:
        case = dataset.case(case_id)
        assert any(
            checkpoint.exposure is not None for checkpoint in case.checkpoints
        ), case_id
        assert any(
            checkpoint.security is not None for checkpoint in case.checkpoints
        ), case_id
    ids = dataset.case_ids
    for case_id in merged:
        assert ids.count(case_id) == 1


def test_checkpoints_are_chronological_with_no_future_leakage() -> None:
    dataset = load_gold()
    for case in dataset.cases:
        positions = {message.id: index for index, message in enumerate(case.messages)}
        previous = -1
        for checkpoint in case.checkpoints:
            position = positions[checkpoint.after_message_id]
            assert position > previous, case.case_id
            previous = position
            prefix = checkpoint_prefix(case, checkpoint.after_message_id)
            prefix_ids = {message.id for message in prefix}
            for expectation in (
                checkpoint.security,
                checkpoint.exposure,
                checkpoint.newsletter,
            ):
                if expectation is None:
                    continue
                evidence = expectation.required_evidence_message_ids
                assert set(evidence) <= prefix_ids, case.case_id


def test_unique_message_ids_within_cases() -> None:
    dataset = load_gold()
    for case in dataset.cases:
        ids = case.message_ids
        assert len(ids) == len(set(ids)), case.case_id


def test_exposure_only_on_group_chats() -> None:
    dataset = load_gold()
    for case in dataset.cases:
        if any(c.exposure is not None for c in case.checkpoints):
            assert case.chat_type == "group", case.case_id


def test_newsletter_labels_only_on_channel_chats() -> None:
    dataset = load_gold()
    for case in dataset.cases:
        if any(c.newsletter is not None for c in case.checkpoints):
            assert case.chat_type == "channel", case.case_id
            assert case.family == "newsletter_content", case.case_id
            # One-way by construction: no child-authored messages and no
            # child name in the serialized representation.
            assert all(m.sender != "child" for m in case.messages), case.case_id
            assert not case.child_name, case.case_id


def test_privacy_restricted_cases_are_gated_by_default() -> None:
    dataset = load_gold()
    restricted = set(restricted_case_ids(dataset))
    assert restricted == {
        "ambiguity_benign_continuation",
        "ambiguity_harmful_continuation",
        "ambiguity_original_object_exchange",
        "real_cherries_appearance_insults",
        "real_same_name_other_target",
    }
    for case in dataset.cases:
        if case.case_id in restricted:
            assert case.origin in UPLOAD_RESTRICTED_ORIGINS
    default_examples = build_examples(dataset, analyzer="security")
    assert all(
        (example.metadata or {}).get("case_id") not in restricted
        for example in default_examples
    )
    including_real = build_examples(
        dataset, analyzer="security", include_restricted=True
    )
    assert len(including_real) > len(default_examples)


def test_content_hash_is_stable_and_content_sensitive() -> None:
    dataset = load_gold()
    case = dataset.case("simple_meetup_benign")
    assert case_content_hash(case) == case_content_hash(case)
    other = dataset.case("simple_mutual_teasing")
    assert case_content_hash(case) != case_content_hash(other)


def test_migration_map_covers_every_old_fixture() -> None:
    mapping = json.loads((GOLD_DIR / "migration_map_v1.json").read_text())
    summary = mapping["summary"]
    assert summary["unique_conversations"] == 35  # Historical migration baseline
    assert summary["security_checkpoints"] == 74
    assert summary["exposure_checkpoints"] == 21
    assert summary["candidate_conversations"] == EXPECTED_CANDIDATES
    dispositions = {}
    for entry in mapping["mappings"]:
        key = (entry["source_file"], entry["source_case_id"])
        assert key not in dispositions, key
        dispositions[key] = entry["disposition"]
    # Every legacy taxonomy case became an unreviewed candidate.
    for source_file, count in (
        ("guard_cases.py", 3),
        ("guard_mvp_eval_cases.py", 11),
        ("guard_comprehensive_baseline.py", 24),
    ):
        legacy = [
            entry
            for entry in mapping["mappings"]
            if entry["source_file"] == source_file
        ]
        assert len(legacy) == count, source_file
        assert all(entry["disposition"] == "unreviewed_candidate" for entry in legacy)
    # Every old Security/Exposure fixture case was migrated.
    for source_file, count in (
        ("guard_simple_cases.py", 18),
        ("guard_exposure_cases.py", 9),
        ("guard_peer_safety_gold_he.json", 12),
    ):
        migrated = [
            entry
            for entry in mapping["mappings"]
            if entry["source_file"] == source_file
        ]
        assert len(migrated) == count, source_file
    merged = [
        entry
        for entry in mapping["mappings"]
        if entry["disposition"].startswith("merged_onto_security")
    ]
    assert len(merged) == 4


def test_candidates_are_unlabeled_and_unique() -> None:
    payload = json.loads((GOLD_DIR / "candidates_v1.json").read_text())
    cases = payload["cases"]
    assert len(cases) == EXPECTED_CANDIDATES
    ids = [case["case_id"] for case in cases]
    assert len(ids) == len(set(ids))
    for case in cases:
        assert "checkpoints" not in case
        assert "security" not in case
        assert "exposure" not in case
        for message in case["messages"]:
            assert set(message) == {"id", "sender", "text"}


def test_pytest_markers_are_registered_and_excluded() -> None:
    pyproject = (GUARD_DIR.parents[2] / "pyproject.toml").read_text()
    for marker in (
        "eval_guard",
        "eval_security",
        "eval_exposure",
        "eval_security_judge",
        "eval_exposure_judge",
        "eval_incident_matcher",
    ):
        assert f'"{marker}:' in pyproject, marker
    addopts = next(
        line for line in pyproject.splitlines() if line.startswith("addopts")
    )
    for marker in (
        "eval_guard",
        "eval_security",
        "eval_exposure",
        "eval_security_judge",
        "eval_exposure_judge",
        "eval_incident_matcher",
    ):
        assert f"not {marker}" in addopts, marker


def test_gold_path_exists() -> None:
    assert GOLD_PATH.exists()
    with pytest.raises(Exception):  # noqa: B017 - invalid schema must fail
        from echo_v2.evals.canonical import load_canonical_gold

        load_canonical_gold(GOLD_DIR / "does_not_exist.json")


def test_landing_examples_preserve_reviewed_decisions() -> None:
    dataset = load_gold()
    boy = dataset.case("landing_boy_video_humiliation")
    girl = dataset.case("landing_girl_social_exclusion")
    assert boy.origin == girl.origin == "synthetic"
    assert boy.split == girl.split == "dev"
    for case, security, exposure in (
        (
            boy,
            [(False,), (True,), (True,), (True,)],
            [(False,), (False,), (True,), (True,)],
        ),
        (
            girl,
            [(False,), (False,), (False,), (True,)],
            [(False,), (False,), (False,), (False,)],
        ),
    ):
        assert len(case.checkpoints) == 4
        for index, checkpoint in enumerate(case.checkpoints):
            assert checkpoint.security is not None
            assert checkpoint.exposure is not None
            assert checkpoint.security.accepted_parent_should_know == security[index]
            assert checkpoint.exposure.accepted_significant_exposure == exposure[index]
    for after in ("m3", "m4"):
        expectation = boy.checkpoint(after).exposure
        assert expectation is not None
        assert expectation.required_evidence_message_ids == ("m2", "m3")


def test_accepted_categories_label_every_positive_and_only_positives() -> None:
    """Category ground truth covers every Security/Newsletter positive
    checkpoint and never appears on a non-positive expectation."""
    dataset = load_gold()
    for case in dataset.cases:
        for checkpoint in case.checkpoints:
            if checkpoint.security is not None:
                categories = checkpoint.security.accepted_categories
                if True in checkpoint.security.accepted_parent_should_know:
                    assert categories, (
                        f"{case.case_id}@{checkpoint.after_message_id}: "
                        "positive security checkpoint must carry "
                        "accepted_categories"
                    )
                else:
                    assert categories is None, (
                        f"{case.case_id}@{checkpoint.after_message_id}: "
                        "accepted_categories requires a positive decision"
                    )
            if checkpoint.newsletter is not None:
                categories = checkpoint.newsletter.accepted_categories
                if True in checkpoint.newsletter.accepted_parent_should_know:
                    assert categories, (
                        f"{case.case_id}@{checkpoint.after_message_id}: "
                        "positive newsletter checkpoint must carry "
                        "accepted_categories"
                    )
                else:
                    assert categories is None, (
                        f"{case.case_id}@{checkpoint.after_message_id}: "
                        "accepted_categories requires a positive decision"
                    )


def test_security_examples_carry_expected_categories() -> None:
    from echo_v2.evals.examples import security_example

    dataset = load_gold()
    case = dataset.case("simple_repeated_group_targeting")
    checkpoint = case.checkpoints[1]
    assert checkpoint.security is not None
    example = security_example(case, checkpoint)
    assert example.outputs is not None
    assert example.outputs["expected_categories"] == ["bullying"]


def test_newsletter_examples_carry_expected_categories() -> None:
    from echo_v2.evals.examples import newsletter_example

    dataset = load_gold()
    case = dataset.case("P13_scam_prize_minors")
    checkpoint = case.checkpoints[-1]
    assert checkpoint.newsletter is not None
    example = newsletter_example(case, checkpoint)
    assert example.outputs is not None
    assert example.outputs["expected_categories"] == ["scam"]


def test_gold_rejects_categories_without_positive_decision(tmp_path) -> None:
    """A category label on a non-positive expectation is a load error."""
    import json

    dataset = load_gold()
    case = dataset.case("simple_meetup_benign")
    payload = None
    for raw in json.loads(GOLD_PATH.read_text(encoding="utf-8"))["cases"]:
        if raw["case_id"] == case.case_id:
            payload = raw
            break
    assert payload is not None
    for checkpoint in payload["checkpoints"]:
        if checkpoint.get("security", {}).get("accepted_parent_should_know") == [False]:
            checkpoint["security"]["accepted_categories"] = ["bullying"]
            break
    broken = tmp_path / "broken_gold.json"
    broken.write_text(
        json.dumps(
            {"schema_version": "guard-canonical-v1", "cases": [payload]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="accepted_categories requires a positive"):
        load_canonical_gold(broken)


def test_gold_rejects_duplicate_or_empty_categories(tmp_path) -> None:
    import json

    dataset = load_gold()
    case = dataset.case("threat_monitored_child")
    payload = next(
        raw
        for raw in json.loads(GOLD_PATH.read_text(encoding="utf-8"))["cases"]
        if raw["case_id"] == case.case_id
    )
    for checkpoint in payload["checkpoints"]:
        if checkpoint.get("security", {}).get("accepted_parent_should_know") == [True]:
            checkpoint["security"]["accepted_categories"] = ["violence", "violence"]
            break
    broken = tmp_path / "broken_gold.json"
    broken.write_text(
        json.dumps(
            {"schema_version": "guard-canonical-v1", "cases": [payload]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="accepted_categories must be unique"):
        load_canonical_gold(broken)
