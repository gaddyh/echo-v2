"""Pseudonymization evaluation command and dataset contract tests.

CI-safe (no provider calls): validates the ported identity-fixtures
dataset, the request construction for every case, the scoring
contract on a fully-scripted ready case, and the CLI's dry-run /
guard behavior. The live evaluation itself is the separate operator
command (see ``docs/cli-reference.md``).
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from guardmyteen_ai.identity_pseudonymizer import IdentityMention, IdentityPlan

from echo_v2.services.guard_pseudonymization import (
    GuardPseudonymizationService,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from evaluate_guard_pseudonymization import (
    DEFAULT_DATASET,
    _request_for,
    load_dataset,
    score,
)

MODEL = "eval-test-model"
SECRET = b"0123456789abcdef0123456789abcdef"  # 32 bytes — never a real secret


@dataclass(frozen=True)
class _FakeCompletion:
    decision: Any
    model: str
    input_tokens: int
    output_tokens: int


class ScriptedProvider:
    def __init__(self, plans: list[IdentityPlan]) -> None:
        self.plans = list(plans)
        self.calls = 0

    async def complete_structured(
        self, *, prompt: str, data: str, decision_type: Any, schema_name: str
    ) -> _FakeCompletion:
        self.calls += 1
        return _FakeCompletion(
            decision=self.plans.pop(0), model=MODEL, input_tokens=10, output_tokens=5
        )


def _service(provider: ScriptedProvider) -> GuardPseudonymizationService:
    return GuardPseudonymizationService(provider, model=MODEL, hmac_secret=SECRET)


def test_dataset_loads_and_validates() -> None:
    data = load_dataset(DEFAULT_DATASET)
    assert data["version"] == "echo-identity-fixtures-v1"
    assert len(data["cases"]) == data["source"]["case_count"]
    assert dict(json.loads(json.dumps(data["source"]["counts"]))) == {
        case["category"]: sum(
            1 for other in data["cases"] if other["category"] == case["category"]
        )
        for case in data["cases"]
    }


async def test_every_case_builds_a_valid_service_request() -> None:
    """The dataset's conversations all map onto the service's input
    contract (no invalid_input — the envelope, roster, senders and
    bounds are accepted)."""
    data = load_dataset(DEFAULT_DATASET)
    for case in data["cases"]:
        provider = ScriptedProvider([IdentityPlan(mentions=[])])
        result = await _service(provider).pseudonymize(_request_for(case))
        assert result.failure_code != "invalid_input", case["case_id"]
        assert result.status in ("ready", "review_required"), case["case_id"]
        assert provider.calls == 1


async def test_score_contract_on_fully_scripted_ready_case() -> None:
    """End-to-end scoring through the service with a hand-verified
    plan (the validated experiment's participant-link case: both
    occurrences of the roster name are replaced)."""
    data = load_dataset(DEFAULT_DATASET)
    case = next(c for c in data["cases"] if c["case_id"] == "participant-link")
    provider = ScriptedProvider(
        [
            IdentityPlan(
                mentions=[
                    IdentityMention(
                        message_id="M2",
                        surface="שלומי",
                        occurrence=occurrence,
                        role="participant",
                        entity_id="P1",
                        evidence_message_id=None,
                    )
                    for occurrence in (1, 2)
                ]
            )
        ]
    )
    result = await _service(provider).pseudonymize(_request_for(case))
    assert result.status == "ready"
    assert result.messages is not None
    assert [message.text for message in result.messages] == case["texts"]
    assert score(case, result) is True


async def test_score_detects_a_wrong_transformation() -> None:
    data = load_dataset(DEFAULT_DATASET)
    case = next(c for c in data["cases"] if c["case_id"] == "participant-link")
    provider = ScriptedProvider([IdentityPlan(mentions=[])])
    result = await _service(provider).pseudonymize(_request_for(case))
    # Under the approved partial-pseudonymization policy (Phase 2E:
    # name uncertainty never blocks monitoring), an empty plan is a
    # LOCAL refusal — the name stays verbatim, validated replacements
    # apply independently, and the run is ready with partial coverage.
    # The scoring must still reflect the gap (the name was NOT
    # pseudonymized — not a pass).
    assert result.status == "ready"
    assert score(case, result) is False


async def test_unified_namespace_allocates_next_p_for_external_people() -> None:
    """Phase 2D unified namespace: a mentioned external person draws
    the NEXT P label from the one shared sequence (seeded above every
    roster/sender label) — never an E label, never a colliding one."""
    data = load_dataset(DEFAULT_DATASET)
    case = next(c for c in data["cases"] if c["case_id"] == "no-roster-external")
    provider = ScriptedProvider(
        [
            IdentityPlan(
                mentions=[
                    IdentityMention(
                        message_id="M1",
                        surface="שלומי",
                        occurrence=1,
                        role="other_person",
                        entity_id="E1",
                        evidence_message_id=None,
                    ),
                    IdentityMention(
                        message_id="M2",
                        surface="שלומי",
                        occurrence=1,
                        role="other_person",
                        entity_id="E1",
                        evidence_message_id=None,
                    ),
                ]
            )
        ]
    )
    result = await _service(provider).pseudonymize(_request_for(case))
    assert result.status == "ready", result.failure_code
    assert result.messages is not None
    assert [message.text for message in result.messages] == case["texts"]
    assert score(case, result) is True


async def test_unified_namespace_same_name_roster_collision_becomes_alternatives() -> (
    None
):
    """Phase 2D unified namespace: a mention whose name two roster
    participants share becomes the explicit alternative-identity token
    (P1/P2) — preserved uncertainty, never a guessed participant and
    never a new identity for the ambiguity."""
    data = load_dataset(DEFAULT_DATASET)
    case = next(c for c in data["cases"] if c["case_id"] == "same-name-ambiguous")
    provider = ScriptedProvider(
        [
            IdentityPlan(
                mentions=[
                    IdentityMention(
                        message_id="M1",
                        surface="שלומי",
                        occurrence=1,
                        role="ambiguous",
                        entity_id=None,
                        evidence_message_id=None,
                    )
                ]
            )
        ]
    )
    result = await _service(provider).pseudonymize(_request_for(case))
    assert result.status == "ready", result.failure_code
    assert result.messages is not None
    assert [message.text for message in result.messages] == case["texts"]
    assert result.counts.get("alternatives") == 1
    assert score(case, result) is True


async def test_unified_namespace_distinct_external_scoring() -> None:
    """The structural distinct-external contract under the unified
    namespace: two distinct external people get distinct NEW P labels
    and a later reference reuses the first one's label."""
    data = load_dataset(DEFAULT_DATASET)
    case = next(c for c in data["cases"] if c["case_id"] == "distinct-external")
    provider = ScriptedProvider(
        [
            IdentityPlan(
                mentions=[
                    IdentityMention(
                        message_id="M1",
                        surface="אלון",
                        occurrence=1,
                        role="other_person",
                        entity_id="E1",
                        evidence_message_id=None,
                    ),
                    IdentityMention(
                        message_id="M1",
                        surface="רונית",
                        occurrence=1,
                        role="other_person",
                        entity_id="E2",
                        evidence_message_id=None,
                    ),
                    IdentityMention(
                        message_id="M2",
                        surface="אלון",
                        occurrence=1,
                        role="other_person",
                        entity_id="E1",
                        evidence_message_id=None,
                    ),
                ]
            )
        ]
    )
    result = await _service(provider).pseudonymize(_request_for(case))
    assert result.status == "ready", result.failure_code
    assert result.messages is not None
    assert score(case, result) is True
    texts = [message.text for message in result.messages]
    assert texts[0].index("P3") < texts[0].index("P4") or "P4" not in texts[0]
    assert "P3" in texts[1] and "P4" not in texts[1]


async def test_child_collision_pattern_accepts_both_representations() -> None:
    """The same-name child/roster collision may be represented either
    as the preserved surface (a corroborated child reference) or as
    the explicit alternative-identity token — never a single guessed
    identity. Both correct representations score as a pass; a bare
    participant label does not."""
    data = load_dataset(DEFAULT_DATASET)
    case = next(
        c for c in data["cases"] if c["case_id"] == "child-exact-name-collision"
    )
    assert case.get("text_patterns") is not None
    # The corroborated-child representation (first mention preserved).
    preserved = SimpleNamespace(
        status="ready",
        messages=[
            SimpleNamespace(text="מיקה, את באה?"),
            SimpleNamespace(text="כן אני באה"),
            SimpleNamespace(text="monitored_child/P1 השנייה לא תבוא"),
        ],
        counts={"alternatives": 1},
    )
    assert score(case, preserved) is True
    # A single guessed identity (bare P1) must NOT pass.
    guessed = SimpleNamespace(
        status="ready",
        messages=[
            SimpleNamespace(text="P1, את באה?"),
            SimpleNamespace(text="כן אני באה"),
            SimpleNamespace(text="monitored_child/P1 השנייה לא תבוא"),
        ],
        counts={"alternatives": 1},
    )
    assert score(case, guessed) is False
    # The token form on the first message passes too.
    tokenized = SimpleNamespace(
        status="ready",
        messages=[
            SimpleNamespace(text="monitored_child/P1, את באה?"),
            SimpleNamespace(text="כן אני באה"),
            SimpleNamespace(text="monitored_child/P1 השנייה לא תבוא"),
        ],
        counts={"alternatives": 2},
    )
    assert score(case, tokenized) is True


def test_cli_dry_run_makes_no_provider_calls(capsys: Any, monkeypatch: Any) -> None:
    import evaluate_guard_pseudonymization as cli

    monkeypatch.setattr(sys, "argv", ["evaluate_guard_pseudonymization.py"])
    code = cli.main()
    assert code == 0
    out = capsys.readouterr().out
    assert "no provider calls" in out


def test_cli_refuses_unsupported_dataset_versions(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"version": "unknown-v9", "cases": []}), "utf-8")
    with pytest.raises(SystemExit, match="unsupported dataset version"):
        load_dataset(bad)


def test_live_refuses_without_a_configured_model() -> None:
    """Live evaluation requires an explicit model — the guard lives in
    the settings loader (legacy operation: zero AI calls)."""
    from echo_v2.services.guard_pseudonymization import (
        load_guard_pseudonymization_settings,
    )

    assert load_guard_pseudonymization_settings({}) is None
