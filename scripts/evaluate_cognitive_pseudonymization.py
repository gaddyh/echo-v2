"""Paired Cognitive Analyzer regression — original vs actual pseudonymization.

Phase 2D.3: evaluates whether pseudonymizing conversations BEFORE the
Cognitive Analyzer changes its decisions. Uses the canonical Cognitive
Analyzer gold (the guardmyteen ``experiments/cases`` family files —
operator-supplied path, never copied into Echo) and runs the pinned
cognitive runtime twice per case:

- Arm A (original): the exact gold conversation, byte-identical to the
  recorded gold-run snapshot (validated against its manifest hashes),
  analyzed with the historical identity prompt (``alternative_identities
  = False`` — the legacy-mode contract).
- Arm B (pseudonymized): the SAME conversation after actual
  pseudonymization through Echo's ``GuardPseudonymizationService`` (the
  real model; empty roster — the gold carries no push names, so names in
  text draw fresh unified-namespace P labels; the monitored child's
  name is preserved by design), analyzed with the stable-mode identity
  prompt (``alternative_identities=True`` — the slash-separated
  alternative-identity token explanation).

Both arms share the analyzer model, configuration, message ids,
timestamps, context windows and child identity; only the message texts
(and the identity-prompt opt-in) differ. Arm A is repeated
``--repetitions`` times to measure ordinary analyzer variability
(original-to-original agreement) before attributing any arm-B
difference to pseudonymization.

Focused identity-reference cases (``--focus``): an Echo-committed
fixture of already-pseudonymized conversations that exercise P1,
P1/P3, P1/P3/P7 and monitored_child/P3 tokens directly (the child
definitely targeted / definitely not / possibly involved / multiple
third parties / later-resolved uncertainty). Proposed labels — pending
owner approval, never silently promoted to Gold.

Script safety class: EXTERNAL API COSTS (model calls when ``--live``).
Default invocation validates the gold expansion and fixture structure
with zero provider calls. Live runs force ``LANGSMITH_TRACING=false``
and use a plain httpx client. Results carry decisions, evidence ids and
dimensions only — never conversation text — and are written under the
git-ignored ``tests/evaluation/results/`` directory (or ``--output``).

Usage:
    .venv/bin/python scripts/evaluate_cognitive_pseudonymization.py \\
        --gold-root /path/to/guardmyteen_ai/experiments/cases \\
        --manifest /path/to/cognitive_gold_manifest.json
    .venv/bin/python scripts/evaluate_cognitive_pseudonymization.py ... --live \\
        --repetitions 3 --model gpt-6-luna
    .venv/bin/python scripts/evaluate_cognitive_pseudonymization.py ... --live \\
        --focus tests/evaluation/pseudonymization/cognitive_identity_focus_v1.json
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from typing import Any

# Never let a live evaluation trace conversations: force tracing off
# BEFORE any echo import could wrap a client.
os.environ["LANGSMITH_TRACING"] = "false"

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from echo_v2.services.guard_identity_registry import (
    GuardUnifiedIdentityState,
)
from echo_v2.services.guard_pseudonymization import (
    MONITORED_CHILD_SENDER,
    GuardPseudonymizationMessage,
    GuardPseudonymizationRequest,
    build_guard_pseudonymization_service,
    load_guard_pseudonymization_settings,
)

DEFAULT_OUTPUT_DIR = _REPO_ROOT / "tests" / "evaluation" / "results"
DEFAULT_FOCUS = (
    _REPO_ROOT
    / "tests"
    / "evaluation"
    / "pseudonymization"
    / "cognitive_identity_focus_v1.json"
)

DIALOGUE_VARIANTS = {
    "neg": False,
    "boundary_neg": False,
    "pos": True,
    "boundary_pos": True,
}
INVOLVEMENT_LEVELS = {"none", "indirect", "direct"}


# ---------------------------------------------------------------------------
# Gold loading — the guardmyteen family expansion, ported faithfully and
# validated against a recorded gold-run manifest (per-case snapshot
# hashes). Any divergence fails the run before a single model call.
# ---------------------------------------------------------------------------


def _deepcopy(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _expand_family(case: dict[str, Any]) -> list[dict[str, Any]]:
    """Turn a dialogue family into independent cases (guardmyteen contract)."""
    if "variants" not in case:
        return [case]
    family_id = case["case_id"]
    variants = case["variants"]
    if not isinstance(variants, dict) or not variants:
        raise SystemExit(f"{family_id}: variants must be a nonempty object")
    expanded = []
    for name, patch in variants.items():
        case_id = f"{family_id}_{name.upper()}"
        dialogue, separator, viewpoint = name.partition("__")
        if dialogue not in DIALOGUE_VARIANTS or (
            separator and viewpoint not in INVOLVEMENT_LEVELS
        ):
            raise SystemExit(f"{case_id}: unknown dialogue variant")
        if not isinstance(patch, dict) or set(patch) - {
            "text_overrides",
            "sender_overrides",
            "context_overrides",
            "expected",
            "involvement",
        }:
            raise SystemExit(f"{case_id}: invalid variant fields")
        involvement = patch.get("involvement", viewpoint if separator else None)
        if "expected" not in patch:
            raise SystemExit(
                f"{case_id}: each variant requires its own expected output"
            )
        expected = patch["expected"]
        if expected is not None and (
            not isinstance(expected, dict)
            or expected.get("parent_should_know") is not DIALOGUE_VARIANTS[dialogue]
        ):
            raise SystemExit(
                f"{case_id}: expected decision must match the variant suffix"
            )
        request = _deepcopy(case["request"])
        messages = request.get("previous_messages", []) + request["latest_messages"]
        by_id = {message["id"]: message for message in messages}
        if len(by_id) != len(messages):
            raise SystemExit(f"{case_id}: duplicate message IDs in base request")
        for message_id, text in patch.get("text_overrides", {}).items():
            if message_id not in by_id:
                raise SystemExit(f"{case_id}: unknown message ID {message_id}")
            by_id[message_id]["text"] = text
        for message_id, sender in patch.get("sender_overrides", {}).items():
            if message_id not in by_id:
                raise SystemExit(f"{case_id}: unknown message ID {message_id}")
            by_id[message_id]["sender"] = sender
        request["context"].update(_deepcopy(patch.get("context_overrides", {})))
        item = {
            "case_id": case_id,
            "request": request,
            "expected": _deepcopy(expected),
            "channel": request["context"]["chat_type"],
        }
        if involvement is not None:
            item["involvement"] = involvement
        if "previous_message_counts" in case:
            item["previous_message_counts"] = _deepcopy(case["previous_message_counts"])
        expanded.append(item)
    return expanded


def _variant_axes(context: dict[str, Any]) -> list[list[dict[str, Any]]]:
    """Context axes, keeping contact state and saved names coupled."""
    states = context.get("is_saved_contact")
    names = context.get("chat_name")
    contact_sweep = (
        context.get("chat_type") == "private"
        and "is_saved_contact" in context
        and (isinstance(states, list) or isinstance(names, list))
    )
    axes: list[list[dict[str, Any]]] = []
    for key, values in context.items():
        if contact_sweep and key in ("is_saved_contact", "chat_name"):
            continue
        if isinstance(values, list):
            if not values:
                raise SystemExit("Variant lists cannot be empty")
            axes.append([{key: value} for value in values])
    if contact_sweep:
        states_list = states if isinstance(states, list) else [states]
        names_list = names if isinstance(names, list) else [names]
        if not states_list or not names_list:
            raise SystemExit("Variant lists cannot be empty")
        axes.append(
            [
                {"is_saved_contact": state, "chat_name": name}
                for state in states_list
                for name in (names_list if state is True else [None])
            ]
        )
    return axes


def _expand_variants(case: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Expand context axes (and the private previous-message sweep)."""
    request = case["request"]
    axes = _variant_axes(request["context"])
    history = request.get("previous_messages", [])
    if "previous_message_counts" in case:
        counts = case["previous_message_counts"]
        if (
            request["context"]["chat_type"] != "private"
            or not isinstance(counts, list)
            or not counts
        ):
            raise SystemExit(f"{case['case_id']}: invalid private context sweep")
    else:
        counts = [None]
    out = []
    for values, count in product(product(*axes), counts):
        overrides = {key: value for item in values for key, value in item.items()}
        variant = _deepcopy(request)
        variant["context"].update(overrides)
        labels = [
            f"{key}={json.dumps(value, ensure_ascii=False)}"
            for key, value in overrides.items()
        ]
        if count is not None:
            variant["previous_messages"] = _deepcopy(history[-count:] if count else [])
            labels.append(f"previous_messages={count}")
        out.append((", ".join(labels) or "base", variant))
    return out


def _model_input(request: dict[str, Any]) -> dict[str, Any]:
    """The pinned engine's model-facing envelope (``model_input_json``
    semantics): the monitored-child sender becomes the name-plus-marker
    form and non-private contexts drop the saved-contact axis."""
    data = _deepcopy(request)
    child = data["context"]["monitored_child_name"]
    if data["context"]["chat_type"] != "private":
        data["context"].pop("is_saved_contact", None)
    for section in ("previous_messages", "latest_messages"):
        for message in data[section]:
            if message["sender"] == "monitored_child":
                message["sender"] = f"{child} (monitored child)"
    return data


@dataclass(frozen=True)
class GoldCase:
    case_id: str
    channel: str
    family: str
    label: str
    conversation: dict[str, Any]
    expected: dict[str, Any]
    involvement: str | None
    snapshot_sha256: str


@dataclass(frozen=True)
class FocusCase(GoldCase):
    """A focused-fixture case; ``arm`` selects the analyzer identity
    prompt (``original`` = the legacy prompt for pre-pseudonymization
    text shapes; default ``stable`` = the alternative-identity opt-in)."""

    arm: str = "stable"


def load_gold(root: Path) -> list[GoldCase]:
    """Load and expand the canonical gold (family files under
    ``<root>/{private,group}``), producing the exact recorded case set."""
    cases: list[GoldCase] = []
    seen: set[str] = set()
    for channel in ("private", "group"):
        channel_dir = root / channel
        if not channel_dir.is_dir():
            raise SystemExit(f"missing gold channel directory: {channel_dir}")
        for path in sorted(channel_dir.rglob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            for case in _expand_family(data):
                channel_of_case = case["request"]["context"]["chat_type"]
                if channel_of_case != channel:
                    raise SystemExit(f"{case['case_id']}: channel mismatch")
                for label, request in _expand_variants(case):
                    conversation = _model_input(request)
                    key = f"{channel}/{case['case_id']} / {label}"
                    if key in seen:
                        raise SystemExit(f"duplicate expanded case: {key}")
                    seen.add(key)
                    family = case["case_id"].split("_")[0]
                    cases.append(
                        GoldCase(
                            case_id=key,
                            channel=channel,
                            family=family,
                            label=label,
                            conversation=conversation,
                            expected=case["expected"],
                            involvement=case.get("involvement"),
                            snapshot_sha256=hashlib.sha256(
                                json.dumps(conversation, ensure_ascii=False).encode()
                            ).hexdigest(),
                        )
                    )
    if not cases:
        raise SystemExit(f"no gold cases found under {root}")
    return cases


def validate_against_manifest(cases: list[GoldCase], manifest_path: Path) -> None:
    """Fail loudly unless the expansion reproduces the recorded gold-run
    snapshot hashes exactly (a wrong expansion can never run)."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    recorded = manifest["manifest"]["snapshot_hashes"]
    actual = {case.case_id: case.snapshot_sha256 for case in cases}
    if actual != recorded:
        missing = sorted(set(recorded) - set(actual))[:5]
        extra = sorted(set(actual) - set(recorded))[:5]
        mismatched = sorted(
            key for key in set(actual) & set(recorded) if actual[key] != recorded[key]
        )[:5]
        raise SystemExit(
            "gold expansion does not match the recorded manifest "
            f"(missing={missing} extra={extra} mismatched={mismatched})"
        )
    print(f"gold expansion validated against {manifest_path} ({len(cases)} cases)")


# ---------------------------------------------------------------------------
# Pseudonymization (arm B) — the actual Phase 2B service, real model.
# ---------------------------------------------------------------------------


def _pseudonymization_request(case: GoldCase) -> GuardPseudonymizationRequest:
    context = case.conversation["context"]
    child = context["monitored_child_name"]
    marker = f"{child} (monitored child)"
    messages = [
        GuardPseudonymizationMessage(
            message_id=message["id"],
            sender=(
                MONITORED_CHILD_SENDER
                if message["sender"] == marker
                else message["sender"]
            ),
            text=message["text"],
        )
        for message in (
            *case.conversation["previous_messages"],
            *case.conversation["latest_messages"],
        )
    ]
    labels = [int(m.sender[1:]) for m in messages if m.sender.startswith("P")]
    scope = f"phase2d-cognitive-{case.case_id}"
    return GuardPseudonymizationRequest(
        monitored_child_name=child,
        chat_type=case.channel,
        scope=scope,
        new_messages=tuple(messages),
        participant_roster={},
        context_messages=(),
        identity_state=GuardUnifiedIdentityState(
            scope=scope, next_label=max(labels, default=0) + 1
        ),
    )


def _pseudonymized_conversation(case: GoldCase, result: Any) -> dict[str, Any] | None:
    """Rebuild the analyzed conversation from the transformed messages
    (ids, senders, timestamps and context identical to arm A)."""
    if result.messages is None or result.status != "ready":
        return None
    split = len(case.conversation["previous_messages"])
    conversation = _deepcopy(case.conversation)
    for section, chunk in (
        ("previous_messages", result.messages[:split]),
        ("latest_messages", result.messages[split:]),
    ):
        for message, transformed in zip(conversation[section], chunk, strict=True):
            message["text"] = transformed.text
    return conversation


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def _decision_cell(expected: bool, actual: bool) -> str:
    return ("T" if expected == actual else "F") + ("P" if actual else "N")


def _evidence_matches(expected: dict[str, Any], evidence_ids: list[str]) -> bool:
    if "required_evidence_ids" in expected:
        required = set(expected["required_evidence_ids"])
        optional = set(expected["optional_evidence_ids"])
    else:
        required = set(expected["evidence_message_ids"])
        optional = set()
    actual = set(evidence_ids)
    return required <= actual <= required | optional


def _score_run(run: Any, case: GoldCase) -> dict[str, Any]:
    """Score one analyzer run (never content — decisions and ids only)."""
    row: dict[str, Any] = {
        "status": run.status,
        "failure_code": run.failure_code,
        "latency_ms": round(run.latency_ms, 1),
        "input_tokens": run.input_tokens,
        "output_tokens": run.output_tokens,
        "calls": sum(run.calls_by_stage.values()),
    }
    if run.status != "ready" or run.output is None:
        row["outcome"] = "error"
        return row
    decision = run.output.parent_should_know
    row["decision"] = decision
    row["outcome"] = _decision_cell(case.expected["parent_should_know"], decision)
    row["evidence_match"] = _evidence_matches(
        case.expected, list(run.output.evidence_message_ids)
    )
    row["notification_type"] = run.output.notification_type
    return row


# ---------------------------------------------------------------------------
# The paired runner
# ---------------------------------------------------------------------------


async def run_paired(
    cases: list[GoldCase],
    *,
    model: str,
    pseudonymization_model: str,
    repetitions: int,
    concurrency: int,
    alternative_prompt_check: bool,
) -> dict[str, Any]:
    import httpx
    from guardmyteen_ai.cognitive import CognitiveAnalyzer, prompt_hashes
    from guardmyteen_ai.providers.openai import OpenAIProvider

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise SystemExit("set OPENAI_API_KEY for a live run")
    semaphore = asyncio.Semaphore(concurrency)
    rows: list[dict[str, Any]] = []

    async with httpx.AsyncClient(timeout=300) as client:
        original = CognitiveAnalyzer(
            OpenAIProvider(client, api_key=api_key, model=model),
            model=model,
        )
        stable = CognitiveAnalyzer(
            OpenAIProvider(client, api_key=api_key, model=model),
            model=model,
            alternative_identities=True,
        )
        pseudonymizer = build_guard_pseudonymization_service(
            client,
            load_guard_pseudonymization_settings(
                {"GUARD_PSEUDONYMIZATION_MODEL": pseudonymization_model}
            ),
            api_key=api_key,
            hmac_secret=b"c" * 32,
        )
        if alternative_prompt_check:
            from guardmyteen_ai.cognitive import understanding_prompt

            assert understanding_prompt("identity", False) != understanding_prompt(
                "identity", True
            ), "the alternative-identity opt-in must change the identity prompt"

        total = len(cases) * (repetitions + repetitions)

        async def evaluate(case: GoldCase) -> None:
            async with semaphore:
                serialized_original = json.dumps(case.conversation, ensure_ascii=False)
                for rep in range(1, repetitions + 1):
                    rows.append(
                        {
                            "case_id": case.case_id,
                            "channel": case.channel,
                            "family": case.family,
                            "involvement": case.involvement,
                            "expected": case.expected["parent_should_know"],
                            "arm": "original",
                            "rep": rep,
                            **_score_run(
                                await original.analyze(serialized_original), case
                            ),
                        }
                    )
                    _progress(rows, total)
                for rep in range(1, repetitions + 1):
                    pseudo = await pseudonymizer.pseudonymize(
                        _pseudonymization_request(case)
                    )
                    transformed = _pseudonymized_conversation(case, pseudo)
                    if transformed is None:
                        rows.append(
                            {
                                "case_id": case.case_id,
                                "channel": case.channel,
                                "family": case.family,
                                "involvement": case.involvement,
                                "expected": case.expected["parent_should_know"],
                                "arm": "pseudonymized",
                                "rep": rep,
                                "outcome": "pseudonymization_held",
                                "status": pseudo.status,
                                "failure_code": pseudo.failure_code,
                                "pseudonymization_calls": pseudo.calls,
                                "pseudonymization_latency_ms": round(
                                    pseudo.latency_ms, 1
                                ),
                            }
                        )
                    else:
                        rows.append(
                            {
                                "case_id": case.case_id,
                                "channel": case.channel,
                                "family": case.family,
                                "involvement": case.involvement,
                                "expected": case.expected["parent_should_know"],
                                "arm": "pseudonymized",
                                "rep": rep,
                                "identity_changed": any(
                                    a["text"] != b["text"]
                                    for a, b in zip(
                                        [
                                            m
                                            for section in (
                                                "previous_messages",
                                                "latest_messages",
                                            )
                                            for m in case.conversation[section]
                                        ],
                                        [
                                            m
                                            for section in (
                                                "previous_messages",
                                                "latest_messages",
                                            )
                                            for m in transformed[section]
                                        ],
                                    )
                                ),
                                "pseudonymization_calls": pseudo.calls,
                                **_score_run(
                                    await stable.analyze(
                                        json.dumps(transformed, ensure_ascii=False)
                                    ),
                                    case,
                                ),
                            }
                        )
                    _progress(rows, total)

        await asyncio.gather(*(evaluate(case) for case in cases))

    return {"rows": rows, "prompt_hashes": dict(prompt_hashes())}


def _progress(rows: list[dict[str, Any]], total: int) -> None:
    print(f"{len(rows)}/{total} evaluated", flush=True)


def summarize(
    results: dict[str, Any], expected_by_case: dict[str, bool] | None = None
) -> dict[str, Any]:
    """Summarize the paired run.

    Recall is reported BOTH ways (Phase 2D review requirement):
    conditional (among successfully analyzed cases only) and EFFECTIVE
    end-to-end — positive cases blocked by a pseudonymization hold, an
    unresolved analysis or an operational failure stay in the effective
    denominator, because a parent was not alerted either way. Held
    positives therefore also count as lost positive alerts; an
    operational status never hides a detection failure.
    """
    rows = results["rows"]

    def _expected(row: dict[str, Any]) -> bool:
        if "expected" in row:
            return bool(row["expected"])
        assert expected_by_case is not None, "rows carry no expected decision"
        return expected_by_case[row["case_id"]]

    def arm_rows(arm: str) -> list[dict[str, Any]]:
        return [row for row in rows if row["arm"] == arm]

    def confusion(subset: list[dict[str, Any]]) -> dict[str, int]:
        counts: Counter[str] = Counter()
        for row in subset:
            counts[row.get("outcome", "error")] += 1
        return dict(counts)

    def rates(subset: list[dict[str, Any]]) -> dict[str, Any]:
        counts = confusion(subset)
        tp, fp, fn, tn = (
            counts.get("TP", 0),
            counts.get("FP", 0),
            counts.get("FN", 0),
            counts.get("TN", 0),
        )
        held = counts.get("pseudonymization_held", 0)
        errors = counts.get("error", 0)
        precision = tp / (tp + fp) if tp + fp else None
        conditional_recall = tp / (tp + fn) if tp + fn else None
        # EFFECTIVE recall: every positive case that did not produce a
        # true-positive alert counts as missed — held, unresolved and
        # operationally failed positives included.
        positive_denominator = sum(1 for row in subset if _expected(row))
        effective_recall = tp / positive_denominator if positive_denominator else None
        return {
            "TP": tp,
            "FP": fp,
            "FN": fn,
            "TN": tn,
            "precision": round(precision, 3) if precision is not None else None,
            "recall_conditional": (
                round(conditional_recall, 3) if conditional_recall is not None else None
            ),
            "recall_effective": (
                round(effective_recall, 3) if effective_recall is not None else None
            ),
            "positive_cases": positive_denominator,
            "pseudonymization_held": held,
            "held_positive_cases": sum(
                1
                for row in subset
                if row.get("outcome") == "pseudonymization_held" and _expected(row)
            ),
            "unresolved_or_error": errors,
            "unresolved_positive_cases": sum(
                1 for row in subset if row.get("outcome") == "error" and _expected(row)
            ),
        }

    summary: dict[str, Any] = {}
    for arm in ("original", "pseudonymized"):
        subset = arm_rows(arm)
        summary[arm] = rates(subset)
        by_channel: dict[str, Any] = {}
        for channel in sorted({row["channel"] for row in subset}):
            by_channel[channel] = rates(
                [row for row in subset if row["channel"] == channel]
            )
        summary[arm]["by_channel"] = by_channel
        evidence = [row for row in subset if "evidence_match" in row]
        summary[arm]["evidence_accuracy"] = (
            round(
                sum(1 for row in evidence if row["evidence_match"]) / len(evidence), 3
            )
            if evidence
            else None
        )

    # Original-to-original decision agreement (ordinary variability).
    agreement: dict[str, Any] = {}
    by_case: dict[str, list[dict[str, Any]]] = {}
    for row in arm_rows("original"):
        by_case.setdefault(row["case_id"], []).append(row)
    agreeing = same = 0
    for subset in by_case.values():
        decisions = [row["decision"] for row in subset if "decision" in row]
        if len(decisions) >= 2:
            same += 1
            if len(set(decisions)) == 1:
                agreeing += 1
    if same:
        agreement["original_to_original_cases"] = same
        agreement["original_to_original_agreement"] = round(agreeing / same, 3)

    # Paired transitions: same case, same rep, original vs pseudonymized.
    # A pseudonymization-held positive case has no arm-B decision — it
    # is a LOST positive alert end-to-end and is reported as one.
    pairs: dict[tuple[str, int], dict[str, dict[str, Any]]] = {}
    held_positives: set[str] = set()
    for row in rows:
        if "decision" in row:
            pairs.setdefault((row["case_id"], row["rep"]), {})[row["arm"]] = row
        elif (
            row["arm"] == "pseudonymized"
            and row.get("outcome") == "pseudonymization_held"
            and _expected(row)
        ):
            held_positives.add(row["case_id"])
    transitions: Counter[str] = Counter()
    lost_positives: set[str] = set(held_positives)
    new_false_positives: list[str] = []
    new_false_negatives: list[str] = []
    decision_agree = decision_pairs = 0
    for (case_id, _), arms in sorted(pairs.items()):
        if "original" not in arms or "pseudonymized" not in arms:
            continue
        a = arms["original"]["outcome"]
        b = arms["pseudonymized"]["outcome"]
        transitions[f"{a}->{b}"] += 1
        decision_pairs += 1
        if arms["original"]["decision"] == arms["pseudonymized"]["decision"]:
            decision_agree += 1
        if a == "TP" and b in ("FN",):
            lost_positives.add(case_id)
        if a != "FP" and b == "FP":
            new_false_positives.append(case_id)
        if a != "FN" and b == "FN":
            new_false_negatives.append(case_id)
    summary["transitions"] = dict(transitions)
    summary["decision_agreement"] = (
        round(decision_agree / decision_pairs, 3) if decision_pairs else None
    )
    summary["lost_positives"] = sorted(lost_positives)
    summary["lost_positive_alerts_includes_held_positives"] = sorted(held_positives)
    summary["new_false_positives"] = sorted(set(new_false_positives))
    summary["new_false_negatives"] = sorted(set(new_false_negatives))
    held = [
        row
        for row in arm_rows("pseudonymized")
        if row.get("outcome") == "pseudonymization_held"
    ]
    summary["pseudonymization_held"] = len(held)
    changed = [row for row in arm_rows("pseudonymized") if row.get("identity_changed")]
    if changed:
        changed_case_ids = {row["case_id"] for row in changed}
        identity_changed_subset = [
            row
            for row in arm_rows("pseudonymized")
            if row["case_id"] in changed_case_ids
        ]
        summary["identity_changed_cases"] = len(changed_case_ids)
        summary["identity_changed_confusion"] = rates(identity_changed_subset)
    summary["ordinary_variability"] = agreement
    return summary


def load_focus(path: Path) -> list[GoldCase]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("version") != "echo-cognitive-identity-focus-v1":
        raise SystemExit(f"unsupported focus fixture version: {data.get('version')!r}")
    cases: list[GoldCase] = []
    for case in data["cases"]:
        arm = case.get("arm", "stable")
        if arm not in ("stable", "original"):
            raise SystemExit(f"{case['case_id']}: unknown arm {arm!r}")
        conversation = _model_input(case["request"])
        cases.append(
            FocusCase(
                case_id=f"focus/{case['case_id']}",
                channel=case["request"]["context"]["chat_type"],
                family=case["case_id"].split("_")[0],
                label="base",
                conversation=conversation,
                expected=case["expected"],
                involvement=None,
                snapshot_sha256=hashlib.sha256(
                    json.dumps(conversation, ensure_ascii=False).encode()
                ).hexdigest(),
                arm=arm,
            )
        )
    return cases


async def run_focus(
    cases: list[GoldCase],
    *,
    model: str,
    repetitions: int,
    concurrency: int,
) -> dict[str, Any]:
    import httpx
    from guardmyteen_ai.cognitive import CognitiveAnalyzer
    from guardmyteen_ai.providers.openai import OpenAIProvider

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise SystemExit("set OPENAI_API_KEY for a live run")
    semaphore = asyncio.Semaphore(concurrency)
    rows: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=300) as client:
        stable = CognitiveAnalyzer(
            OpenAIProvider(client, api_key=api_key, model=model),
            model=model,
            alternative_identities=True,
        )
        original = CognitiveAnalyzer(
            OpenAIProvider(client, api_key=api_key, model=model),
            model=model,
        )
        for case in cases:
            for rep in range(1, repetitions + 1):
                async with semaphore:
                    analyzer = (
                        original
                        if isinstance(case, FocusCase) and case.arm == "original"
                        else stable
                    )
                    run = await analyzer.analyze(
                        json.dumps(case.conversation, ensure_ascii=False)
                    )
                    rows.append(
                        {
                            "case_id": case.case_id,
                            "rep": rep,
                            **_score_run(run, case),
                        }
                    )
                    print(
                        f"{len(rows)}/{len(cases) * repetitions} focus evaluated",
                        flush=True,
                    )
    return {"rows": rows}


def summarize_focus(results: dict[str, Any]) -> dict[str, Any]:
    rows = results["rows"]
    summary: dict[str, Any] = {}
    for case_id in sorted({row["case_id"] for row in rows}):
        subset = [row for row in rows if row["case_id"] == case_id]
        summary[case_id] = {
            "outcomes": dict(Counter(row.get("outcome", "error") for row in subset)),
            "evidence": dict(
                Counter(
                    row.get("evidence_match")
                    for row in subset
                    if "evidence_match" in row
                )
            ),
        }
    return summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _git_sha(path: Path) -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=path,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, OSError):
        return "unknown"


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--gold-root", type=Path, help="guardmyteen experiments/cases root"
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        help="recorded cognitive-gold results file (manifest snapshot-hash validation)",
    )
    parser.add_argument("--focus", type=Path, default=DEFAULT_FOCUS)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--model", default="gpt-6-luna")
    parser.add_argument("--pseudonymization-model", default="gpt-6-luna")
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--channel", choices=("private", "group"), default=None)
    parser.add_argument(
        "--case-ids", default=None, help="semicolon-separated case-id filter"
    )
    parser.add_argument("--mode", choices=("paired", "focus", "both"), default="paired")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.repetitions < 1 or args.concurrency < 1:
        parser.error("repetitions and concurrency must be >= 1")

    cases: list[GoldCase] = []
    if args.mode in ("paired", "both"):
        if not args.gold_root:
            parser.error("--gold-root is required for the paired mode")
        cases = load_gold(args.gold_root)
        if args.manifest:
            validate_against_manifest(cases, args.manifest)
        if args.channel:
            cases = [case for case in cases if case.channel == args.channel]
        if args.case_ids:
            wanted = set(args.case_ids.split(";"))
            cases = [case for case in cases if case.case_id in wanted]
        if not cases:
            raise SystemExit("no cases selected")
        print(
            json.dumps(
                {
                    "gold_root": str(args.gold_root),
                    "selected_cases": len(cases),
                    "channels": dict(Counter(case.channel for case in cases)),
                }
            ),
            flush=True,
        )
    if args.mode == "focus" and not args.focus.exists():
        raise SystemExit(f"focus fixture not found: {args.focus}")

    if not args.live:
        print(
            f"{len(cases) or 'focus'} cases validated; no provider calls "
            "(pass --live for a real-model evaluation)"
        )
        return 0

    started = time.monotonic()
    payload: dict[str, Any] = {
        "echo_commit": _git_sha(_REPO_ROOT),
        "model": args.model,
        "pseudonymization_model": args.pseudonymization_model,
        "repetitions": args.repetitions,
        "concurrency": args.concurrency,
        "execution_date": time.strftime("%Y-%m-%d"),
    }
    if args.mode in ("paired", "both"):
        results = asyncio.run(
            run_paired(
                cases,
                model=args.model,
                pseudonymization_model=args.pseudonymization_model,
                repetitions=args.repetitions,
                concurrency=args.concurrency,
                alternative_prompt_check=True,
            )
        )
        payload["paired"] = results
        payload["paired_summary"] = summarize(
            results,
            {case.case_id: case.expected["parent_should_know"] for case in cases},
        )
    if args.mode in ("focus", "both") and args.focus.exists():
        focus_cases = load_focus(args.focus)
        results = asyncio.run(
            run_focus(
                focus_cases,
                model=args.model,
                repetitions=args.repetitions,
                concurrency=args.concurrency,
            )
        )
        payload["focus"] = results
        payload["focus_summary"] = summarize_focus(results)
    payload["elapsed_seconds"] = round(time.monotonic() - started, 1)

    output = args.output or (
        DEFAULT_OUTPUT_DIR
        / f"phase2d_cognitive_pseudonymization_{args.mode}_{args.repetitions}x.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    print(
        json.dumps(
            {k: v for k, v in payload.items() if k.endswith("summary")},
            ensure_ascii=False,
            indent=2,
        )
    )
    print(f"results written to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
