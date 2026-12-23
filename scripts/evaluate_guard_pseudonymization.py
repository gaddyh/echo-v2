"""Live evaluation of the Phase 2B identity pseudonymization service.

Runs the approved synthetic identity fixtures (ported into
``tests/evaluation/pseudonymization/identity_fixtures_v1.json``) —
or an identity-gold dataset file supplied with ``--dataset`` — through
the standalone ``GuardPseudonymizationService`` on the REAL configured
model. The prompts, plan validation and deterministic replacement are
the pinned ``guardmyteen_ai`` runtime, reused verbatim; this command
evaluates the integrated Echo service exactly as Phase 2C calls it
(per-case fresh scope, empty external-entity state, per-case
versioned commit contract simulated in memory — never the database).

Phase 2D (2026-12-23): expected results and scoring are adapted to the
UNIFIED P identity namespace (one shared allocation sequence for
senders and mentioned people; external people draw the next P label,
never an E label; ambiguous known-candidate mentions become explicit
alternative-identity tokens such as ``P1/P3``). Semantic assertions
are unchanged — only the label namespace is. Fresh evaluation scopes
seed ``next_label`` above every roster/sender label, mirroring the
Phase 2A registry contract.

Script safety class: EXTERNAL API COSTS (model calls when ``--live``
is passed). Default invocation is a local read-only dataset
validation (``--dry-run`` semantics — no provider calls). Live runs
force ``LANGSMITH_TRACING=false`` and use a plain httpx client: raw
names never reach a tracing service. Results are written only under
the git-ignored ``tests/evaluation/results/`` directory (or
``--output``); failure reports carry case ids and categories only,
never message text or identifiers.

Usage:
    .venv/bin/python scripts/evaluate_guard_pseudonymization.py
    .venv/bin/python scripts/evaluate_guard_pseudonymization.py --live --repeat 3
    .venv/bin/python scripts/evaluate_guard_pseudonymization.py \\
        --live --dataset /path/to/production_identity_gold_v3.json

Requires GUARD_PSEUDONYMIZATION_MODEL (or --model) and OPENAI_API_KEY
for live runs. Compare against the recorded pseudonymization baseline
with --baseline <previous --output file> (category-level pass rates).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

# Never let a live evaluation trace raw names: force tracing off
# BEFORE any echo import could wrap a client (the service uses its
# own plain httpx client regardless — this is defense in depth).
os.environ["LANGSMITH_TRACING"] = "false"

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from echo_v2.services.guard_identity_registry import GuardUnifiedIdentityState
from echo_v2.services.guard_pseudonymization import (
    MONITORED_CHILD_SENDER,
    GuardPseudonymizationMessage,
    GuardPseudonymizationRequest,
    GuardPseudonymizationService,
    build_guard_pseudonymization_service,
    load_guard_pseudonymization_settings,
)

DEFAULT_DATASET = (
    _REPO_ROOT
    / "tests"
    / "evaluation"
    / "pseudonymization"
    / "identity_fixtures_v1.json"
)
DEFAULT_OUTPUT_DIR = _REPO_ROOT / "tests" / "evaluation" / "results"

SUPPORTED_VERSIONS = ("echo-identity-fixtures-v1", "production-identity-gold-v3")

_CHILD_MARKER = re.compile(r"^(.*) \(monitored child\)$")
_P_LABEL = re.compile(r"P[1-9][0-9]{0,3}")


def load_dataset(path: Path) -> dict[str, Any]:
    """Load and structurally validate an identity evaluation dataset."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("version") not in SUPPORTED_VERSIONS:
        raise SystemExit(
            f"unsupported dataset version {data.get('version')!r}: expected one of "
            + ", ".join(SUPPORTED_VERSIONS)
        )
    cases = data["cases"]
    if len({case["case_id"] for case in cases}) != len(cases):
        raise SystemExit("duplicate case_id in dataset")
    for case in cases:
        rows = case["conversation"]["latest_messages"]
        if case.get("texts") is not None and len(rows) != len(case["texts"]):
            raise SystemExit(f"{case['case_id']}: texts length mismatch")
        patterns = case.get("text_patterns")
        if patterns is not None:
            if case.get("texts") is not None:
                raise SystemExit(
                    f"{case['case_id']}: texts and text_patterns are exclusive"
                )
            if len(rows) != len(patterns) or not patterns:
                raise SystemExit(f"{case['case_id']}: text_patterns length mismatch")
            for pattern in patterns:
                re.compile(pattern)
        if not rows:
            raise SystemExit(f"{case['case_id']}: no latest messages")
        if case.get("status") not in ("ready", "review_required"):
            raise SystemExit(f"{case['case_id']}: invalid expected status")
        for participant, aliases in case.get("roster", {}).items():
            if not re.fullmatch(r"P[1-9][0-9]{0,3}", participant) or not aliases:
                raise SystemExit(f"{case['case_id']}: invalid roster entry")
    return data


def _unified_next_label(case: dict[str, Any]) -> int:
    """The next label of the unified P sequence for one case.

    Mirrors the Phase 2A production contract: every roster/sender label
    was allocated from the ONE shared sequence, so a fresh evaluation
    scope must seed ``next_label`` above every label the case already
    uses (an external-person allocation can never collide with a
    participant identifier — the pinned runtime refuses that).
    """
    labels = [0]
    for participant in case.get("roster", {}) or {}:
        labels.append(int(participant[1:]))
    conversation = case["conversation"]
    for message in (
        *conversation.get("previous_messages", ()),
        *conversation["latest_messages"],
    ):
        sender = message["sender"]
        if _P_LABEL.fullmatch(sender):
            labels.append(int(sender[1:]))
    return max(labels) + 1


def _request_for(case: dict[str, Any]) -> GuardPseudonymizationRequest:
    """Build the service request for one case (the Phase 2C shape)."""
    conversation = case["conversation"]
    child = conversation["context"]["monitored_child_name"]
    messages: list[GuardPseudonymizationMessage] = []
    for index, message in enumerate(
        (*conversation.get("previous_messages", ()), *conversation["latest_messages"])
    ):
        sender = message["sender"]
        marker = _CHILD_MARKER.match(sender)
        if marker and marker.group(1) == child:
            sender = MONITORED_CHILD_SENDER
        messages.append(
            GuardPseudonymizationMessage(
                message_id=f"case-{index + 1}",
                sender=sender,
                text=message["text"],
            )
        )
    split = len(conversation.get("previous_messages", ()))
    scope = f"eval-{case['case_id']}"
    return GuardPseudonymizationRequest(
        monitored_child_name=child,
        chat_type=conversation["context"].get("chat_type", "group"),
        scope=scope,
        new_messages=tuple(messages[split:]),
        participant_roster={
            participant: list(aliases)
            for participant, aliases in case.get("roster", {}).items()
        },
        monitored_child_aliases=tuple(case.get("monitored_child_aliases", ())),
        context_messages=tuple(messages[:split]),
        identity_state=GuardUnifiedIdentityState(
            scope=scope, next_label=_unified_next_label(case)
        ),
    )


def _eval_secret() -> bytes:
    """A deterministic evaluation-only secret (never a real secret)."""
    return b"e" * 32


def _case_labels(case: dict[str, Any]) -> set[str]:
    """Every P label the case already owns (roster keys + senders)."""
    labels = set(case.get("roster", {}) or {})
    conversation = case["conversation"]
    for message in (
        *conversation.get("previous_messages", ()),
        *conversation["latest_messages"],
    ):
        sender = message["sender"]
        if _P_LABEL.fullmatch(sender):
            labels.add(sender)
    return labels


def _new_entity_labels(text: str, owned: set[str]) -> list[str]:
    """Unified-namespace entity labels allocated inside one output text
    (P labels that the case did not already own as roster/sender
    labels — external people now draw from the one shared sequence)."""
    return [label for label in _P_LABEL.findall(text) if label not in owned]


def score(case: dict[str, Any], result: Any) -> bool:
    """The validated experiment's scoring contract, on service results."""
    if result.messages is None:
        return False
    if result.status != case["status"]:
        return False
    if any(
        result.counts.get(role, 0) < minimum
        for role, minimum in case.get("min_roles", {}).items()
    ):
        return False
    if any(
        result.counts.get(role, 0) > maximum
        for role, maximum in case.get("max_roles", {}).items()
    ):
        return False
    actual = [message.text for message in result.messages]
    if case.get("texts") is not None:
        return actual == case["texts"]
    patterns = case.get("text_patterns")
    if patterns is not None:
        # Alternative-representation cases: each message must match its
        # pinned pattern — the union of the unified namespace's correct
        # representations (preserved surface or the explicit
        # alternative-identity token), never a single guessed identity.
        return len(actual) == len(patterns) and all(
            re.fullmatch(pattern, text) is not None
            for pattern, text in zip(patterns, actual, strict=True)
        )
    if not case.get("distinct_external_reference"):
        return False
    owned = _case_labels(case)
    first = _new_entity_labels(actual[0], owned)
    second = _new_entity_labels(actual[1], owned)
    return (
        result.status == "ready"
        and len(first) == 2
        and first[0] != first[1]
        and second == [first[0]]
    )


async def run(
    service: GuardPseudonymizationService,
    data: dict[str, Any],
    *,
    repeat: int,
    concurrency: int,
) -> dict[str, Any]:
    """Evaluate every case `repeat` times; dimensions-only reporting."""
    semaphore = asyncio.Semaphore(concurrency)
    rows: list[dict[str, Any]] = []
    totals: dict[str, Counter] = defaultdict(Counter)

    async def evaluate_case(repetition: int, case: dict[str, Any]) -> None:
        async with semaphore:
            record: dict[str, Any] = {
                "case_id": case["case_id"],
                "category": case.get("category", "uncategorized"),
                "source_cluster": case.get("source_cluster"),
                "rep": repetition,
            }
            if "pair_id" in case:
                record["pair_id"] = case["pair_id"]
                record["contrast_side"] = case.get("contrast_side")
            try:
                result = await service.pseudonymize(_request_for(case))
                record.update(
                    {
                        "passed": score(case, result),
                        "status": result.status,
                        "failure_code": result.failure_code,
                        "counts": dict(result.counts),
                        "calls": result.calls,
                        "retries": max(0, result.calls - 1),
                        "coverage_candidates": result.coverage_candidate_count,
                        "auto_resolved_ambiguous": result.auto_resolved_ambiguous,
                        "input_tokens": result.input_tokens,
                        "output_tokens": result.output_tokens,
                        "latency_ms": round(result.latency_ms, 1),
                    }
                )
            except Exception as exc:  # noqa: BLE001 — recorded, never content
                record.update(
                    {
                        "passed": False,
                        "status": "error",
                        "error_type": type(exc).__name__,
                    }
                )
            outcome = "passed" if record["passed"] else "failed"
            totals["all"][outcome] += 1
            totals[record["category"]][outcome] += 1
            for metric in (
                "calls",
                "retries",
                "coverage_candidates",
                "auto_resolved_ambiguous",
                "latency_ms",
            ):
                totals["all"][metric] += record.get(metric, 0) or 0
            if record.get("status") == "review_required":
                totals["all"]["review_required"] += 1
            if record.get("failure_code") == "child_alias_protection":
                totals["all"]["child_alias_protection"] += 1
            rows.append(record)
            print(
                f"{len(rows)}/{len(data['cases']) * repeat} "
                f"{case['case_id']} {record['category']} "
                f"{'PASS' if record['passed'] else 'FAIL'} {record['status']}",
                flush=True,
            )

    await asyncio.gather(
        *(
            evaluate_case(repetition, case)
            for repetition in range(1, repeat + 1)
            for case in data["cases"]
        )
    )
    summary: dict[str, Any] = {key: dict(value) for key, value in totals.items()}
    # Contrast-pair discipline (both sides of a minimal pair must
    # pass — correlated cases never count as independent evidence).
    pairs: dict[tuple[Any, Any], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row.get("pair_id"):
            pairs[(row["rep"], row["pair_id"])].append(row)
    if pairs:
        summary["contrast_pairs"] = {
            "pairs": len(pairs),
            "both_passed": sum(
                len(pair) == 2 and all(item["passed"] for item in pair)
                for pair in pairs.values()
            ),
        }
    # Operation metrics: mean latency, token totals, retry rate and
    # the review burden (dimensions only, never content).
    latencies = [row["latency_ms"] for row in rows if "latency_ms" in row]
    input_tokens = [
        row["input_tokens"] for row in rows if row.get("input_tokens") is not None
    ]
    output_tokens = [
        row["output_tokens"] for row in rows if row.get("output_tokens") is not None
    ]
    summary["operations"] = {
        "mean_latency_ms": (
            round(sum(latencies) / len(latencies), 1) if latencies else None
        ),
        "total_input_tokens": sum(input_tokens) if input_tokens else None,
        "total_output_tokens": sum(output_tokens) if output_tokens else None,
        "token_telemetry_missing_rows": sum(
            1 for row in rows if row.get("input_tokens") is None
        ),
        "retry_rate": (
            round(totals["all"]["retries"] / max(totals["all"]["calls"], 1), 3)
        ),
        "review_required": totals["all"]["review_required"],
        "review_rate": round(
            totals["all"]["review_required"]
            / max(totals["all"]["passed"] + totals["all"]["failed"], 1),
            3,
        ),
        "missed_name_candidates": totals["all"]["coverage_candidates"],
        "auto_resolved_ambiguous": totals["all"]["auto_resolved_ambiguous"],
        "child_alias_protection_refusals": totals["all"]["child_alias_protection"],
    }
    return {
        "dataset_version": data["version"],
        "repeat": repeat,
        "runtime_version": str(_identity_runtime_version()),
        "summary": summary,
        "rows": rows,
    }


def _identity_runtime_version() -> str:
    from guardmyteen_ai.identity_pseudonymizer import VERSION

    return str(VERSION)


def compare_baseline(current: dict[str, Any], baseline: dict[str, Any]) -> None:
    """Category-level pass-rate comparison against a previous run."""
    print("\n=== Baseline comparison (category pass rates) ===")
    baseline_summary = baseline.get("summary", {})
    current_summary = current.get("summary", {})
    for category in sorted(set(current_summary) | set(baseline_summary)):
        if category == "all":
            continue
        base = baseline_summary.get(category, {})
        curr = current_summary.get(category, {})
        base_rate = _rate(base)
        curr_rate = _rate(curr)
        marker = ""
        if base_rate is not None and curr_rate is not None:
            if curr_rate < base_rate:
                marker = "  REGRESSION"
            elif curr_rate > base_rate:
                marker = "  improvement"
        print(
            f"{category}: baseline={_fmt_rate(base_rate)} "
            f"current={_fmt_rate(curr_rate)}{marker}"
        )


def _rate(counts: dict[str, Any]) -> float | None:
    total = counts.get("passed", 0) + counts.get("failed", 0)
    if not total:
        return None
    return counts.get("passed", 0) / total


def _fmt_rate(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate:.0%}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--model", help="override GUARD_PSEUDONYMIZATION_MODEL")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument(
        "--case-ids",
        help="semicolon-separated case-id filter (targeted re-runs)",
    )
    args = parser.parse_args()
    if args.repeat < 1 or args.concurrency < 1:
        parser.error("repeat and concurrency must be >= 1")
    data = load_dataset(args.dataset)
    if args.case_ids:
        wanted = set(args.case_ids.split(";"))
        data["cases"] = [c for c in data["cases"] if c["case_id"] in wanted]
        if not data["cases"]:
            parser.error("no cases selected by --case-ids")
    print(
        json.dumps(
            {
                "dataset": str(args.dataset),
                "version": data["version"],
                "case_count": len(data["cases"]),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    if not args.live:
        print(
            f"{len(data['cases'])} cases validated; no provider calls "
            "(pass --live for a real-model evaluation)"
        )
        return 0
    settings = load_guard_pseudonymization_settings()
    if settings is None:
        if not args.model:
            parser.error(
                "set GUARD_PSEUDONYMIZATION_MODEL (or pass --model) for a live run"
            )
        settings = load_guard_pseudonymization_settings(
            {
                "GUARD_PSEUDONYMIZATION_MODEL": args.model,
                "GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS": os.environ.get(
                    "GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS", ""
                ),
                "GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY": str(args.concurrency),
            }
        )
    assert settings is not None
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        parser.error("set OPENAI_API_KEY for a live run")
    if os.environ.get("LANGSMITH_TRACING", "false").lower() in ("1", "true", "yes"):
        parser.error(
            "refusing a live run with LANGSMITH_TRACING enabled — raw names must "
            "never reach a tracing service"
        )

    async def live() -> dict[str, Any]:
        import httpx

        async with httpx.AsyncClient(timeout=settings.timeout_seconds) as client:
            service = build_guard_pseudonymization_service(
                client, settings, api_key=api_key, hmac_secret=_eval_secret()
            )
            return await run(
                service, data, repeat=args.repeat, concurrency=args.concurrency
            )

    results = asyncio.run(live())
    print(json.dumps(results["summary"], ensure_ascii=False, indent=2))
    output = args.output or (
        DEFAULT_OUTPUT_DIR
        / f"guard_pseudonymization_{data['version']}_{args.repeat}x.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            {**results, "model": settings.model},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"results written to {output}")
    if args.baseline:
        compare_baseline(results, load_dataset_results(args.baseline))
    return 1 if results["summary"]["all"].get("failed") else 0


def load_dataset_results(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    raise SystemExit(main())
