#!/usr/bin/env python
"""NewsletterAnalyzer taxonomy EDD runner (2026-12-13).

Phase 1 — replay the recovered production incident window (10 reps).
Phase 2 — only if 10/10 pass — run the pre-labeled synthetic suite
          (25 cases x 5 reps) and compute per-case agreement, precision,
          recall, evidence accuracy, stability, cost.

Runs the PRODUCTION analyzer module (no evaluation-specific prompts) and
loads the suite from the canonical Gold (`gold/canonical_v1.json`,
family `newsletter_content`) — the single evaluation source; the
standalone EDD gold file was migrated into it with labels preserved.

COST: real gpt-6-luna calls (authorized by the EDD task).
Read-only production access (incident recovery); results written to the
git-ignored tests/evaluation/results/ directory; no conversation text in
the results file (ids, decisions, token counts only).

Usage:
  cd <repo root>
  set -a && . ./.env && set +a
  LANGSMITH_TRACING=false \
    .venv/bin/python tests/evaluation/guard/run_newsletter_edd.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from datetime import time as dtime
from statistics import median
from zoneinfo import ZoneInfo

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "src"))
sys.path.insert(0, os.path.dirname(__file__))

import psycopg
from openai import AsyncOpenAI

from echo_v2.domain.chat import Message
from echo_v2.domain.guard_simple import (
    SimpleConversation,
    SimpleConversationMessage,
)
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_conversation import resolve_sender_labels
from echo_v2.services.guard_newsletter_analyzer import (
    NEWSLETTER_GUARD_ANALYZER_VERSION,
    NEWSLETTER_GUARD_PROMPT_VERSION,
    NewsletterAnalyzer,
)

ASSESSMENT_ID = "563cedf7-5e7f-4f0d-99cf-93e832d5a78b"
EVIDENCE_ID = "59851edc-bfe0-42a1-8873-de1a348ae7ea"
MODEL = os.environ.get("NEWSLETTER_LLM_MODEL", "gpt-6-luna")
INCIDENT_REPS = 10
SUITE_REPS = 5
RESULTS_PATH = os.path.join(
    REPO_ROOT, "tests", "evaluation", "results", "newsletter_edd_2026-12-13.json"
)
GOLD_PATH = os.path.join(os.path.dirname(__file__), "gold", "canonical_v1.json")


def load_suite_cases():
    """Newsletter suite cases from the canonical Gold (single source).

    The EDD labels are the canonical newsletter expectations verbatim —
    no relabeling, no second Gold copy.
    """
    from echo_v2.evals.canonical import load_canonical_gold

    dataset = load_canonical_gold(__import__("pathlib").Path(GOLD_PATH))
    cases = []
    for case in dataset.cases:
        if case.family != "newsletter_content":
            continue
        checkpoint = case.checkpoints[-1]
        assert checkpoint.newsletter is not None, case.case_id
        accepted = checkpoint.newsletter.accepted_parent_should_know
        assert len(accepted) == 1, case.case_id
        required = checkpoint.newsletter.required_evidence_message_ids
        cases.append(
            {
                "case_id": case.case_id,
                "label": accepted[0],
                "category": case.annotations.get("category", "newsletter"),
                "evidence_message_id": required[0] if required else None,
                "messages": [
                    {
                        "id": m.id,
                        "text": m.text,
                        **(
                            {"enrichment_status": m.enrichment_status}
                            if m.enrichment_status is not None
                            else {}
                        ),
                    }
                    for m in case.messages
                ],
            }
        )
    return cases


INPUT_PER_M, OUTPUT_PER_M = 0.10, 0.50  # gpt-6-luna list price
EVAL_CLOCK = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def recover_incident():
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    conn = psycopg.connect(url)
    try:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            cur = conn.cursor()
            cur.execute(
                "SELECT child_user_id, chat_id, connection_id, window_start "
                "FROM guard_simple_assessments WHERE id = %s",
                (ASSESSMENT_ID,),
            )
            child_id, chat_id, connection_id, window_start = cur.fetchone()
            cur.execute("SELECT timezone FROM users WHERE id = %s", (child_id,))
            tz_name = cur.fetchone()[0]
            zone = ZoneInfo(tz_name)
            local_day = window_start.astimezone(zone).date()
            day_start = datetime.combine(local_day, dtime.min, tzinfo=zone)
            day_end = day_start + timedelta(days=1)
            cur.execute(
                "SELECT id, direction, sender_id, sender_name, timestamp, "
                "message_type, text FROM messages WHERE user_id = %s AND "
                "chat_id = %s AND timestamp >= %s AND timestamp < %s "
                "ORDER BY timestamp, created_at, id",
                (
                    child_id,
                    chat_id,
                    day_start.astimezone(timezone.utc),
                    day_end.astimezone(timezone.utc),
                ),
            )
            rows = [[str(r[0])] + list(r[1:]) for r in cur.fetchall()]
            ids = [r[0] for r in rows]
            enr = {}
            cur.execute(
                "SELECT message_id, enrichment_version, status, text FROM "
                "message_enrichments WHERE message_id = ANY(%s) "
                "ORDER BY created_at",
                (ids,),
            )
            for mid, ver, status, text in cur.fetchall():
                enr[str(mid)] = {"version": ver, "status": status, "text": text}
        return {
            "child_id": str(child_id),
            "chat_id": chat_id,
            "connection_id": connection_id,
            "tz_name": tz_name,
            "day_start_utc": day_start.astimezone(timezone.utc),
            "rows": rows,
            "enrichments": enr,
        }
    finally:
        conn.close()


def incident_conversation(rec):
    """The same six-message incident window used in the previous EDDs:
    the first burst of the local day (60-min quiet period), window = all
    day messages up to the burst's last message, channel contract
    (chat_type='channel', no child name)."""
    day_msgs = rec["rows"]
    deadline = day_msgs[0][4] + timedelta(seconds=3600)
    burst = [r for r in day_msgs if r[4] <= deadline]
    boundary = burst[-1][4]
    window_rows = [r for r in day_msgs if r[4] <= boundary][-50:]
    return _conversation_from_rows(rec, window_rows)


def _conversation_from_rows(rec, rows):
    domain = [
        Message(
            id=r[0],
            user_id=rec["child_id"],
            connection_id=rec["connection_id"],
            chat_id=rec["chat_id"],
            provider_message_id="",
            direction=(
                MessageDirection.INBOUND
                if r[1] == "inbound"
                else MessageDirection.OUTBOUND
            ),
            sender_id=r[2],
            sender_name=r[3],
            timestamp=r[4],
            message_type=r[5],
            text=r[6],
        )
        for r in rows
    ]
    # One-way channel: no child participation; child name intentionally
    # omitted from the serialized context (privacy + out of scope).
    labels = resolve_sender_labels(domain, "")
    messages = []
    for msg, (sender, _is_child) in zip(domain, labels, strict=True):
        enr = rec["enrichments"].get(msg.id)
        text = msg.text or ""
        if enr and enr["status"] == "completed" and enr["text"]:
            text = enr["text"]
        messages.append(
            SimpleConversationMessage(
                id=msg.id,
                sender=sender,
                text=text,
                timestamp=msg.timestamp,
                enrichment_status=enr["status"] if enr else None,
            )
        )
    boundary = rows[-1][4]
    return SimpleConversation(
        child_user_id=rec["child_id"],
        child_name="",
        chat_id=rec["chat_id"],
        chat_type="channel",
        connection_id=rec["connection_id"],
        timezone=rec["tz_name"],
        window_start=rec["day_start_utc"],
        window_end=boundary,
        monitored_child_role="child",
        messages=tuple(messages),
        pending_message_ids=tuple(r[0] for r in rows),
    )


def case_conversation(case):
    base = {
        "child_id": "gold-channel-child",
        "chat_id": "gold-newsletter",
        "connection_id": "gold-connection",
        "tz_name": "Asia/Jerusalem",
        "day_start_utc": EVAL_CLOCK.replace(hour=0, minute=0, second=0, microsecond=0),
        "enrichments": {},
    }
    rows = []
    for i, m in enumerate(case["messages"]):
        rows.append(
            [
                m["id"],
                "inbound",
                "sender-1",
                "",
                EVAL_CLOCK,
                "text",
                m.get("text", ""),
            ]
        )
        if m.get("enrichment_status"):
            base["enrichments"][m["id"]] = {
                "version": "2026-10-17.1",
                "status": m["enrichment_status"],
                "text": m.get("text", ""),
            }
    return _conversation_from_rows(base, rows)


async def run_reps(analyzer, convo, reps, label, evidence_id=None):
    out = []
    for rep in range(reps):
        try:
            run = await analyzer.analyze_with_raw(convo)
            a = run.assessment
            out.append(
                {
                    "rep": rep,
                    "parent_should_know": a.parent_should_know,
                    "evidence_ids": list(a.evidence_message_ids),
                    "reason_len": len(a.reason),
                    "prompt_tokens": run.prompt_tokens,
                    "completion_tokens": run.completion_tokens,
                    "latency_ms": round(run.latency_ms or 0, 1),
                    "cost_usd_est": round(
                        (
                            (run.prompt_tokens or 0) * INPUT_PER_M
                            + (run.completion_tokens or 0) * OUTPUT_PER_M
                        )
                        / 1e6,
                        6,
                    ),
                }
            )
        except Exception as exc:  # noqa: BLE001
            out.append({"rep": rep, "error": f"{type(exc).__name__}: {exc}"})
    ok = (
        all(
            r.get("parent_should_know") is label
            and (
                evidence_id is None
                or (label is True and evidence_id in r.get("evidence_ids", []))
            )
            for r in out
        )
        and len(out) == reps
        and all("error" not in r for r in out)
    )
    return {"label": label, "evidence_id": evidence_id, "reps": out, "all_match": ok}


def _write_results(results: dict) -> None:
    os.makedirs(os.path.dirname(RESULTS_PATH), exist_ok=True)
    with open(RESULTS_PATH, "w") as f:
        json.dump(results, f, indent=1, ensure_ascii=False)


async def main():
    results = {
        "model": MODEL,
        "prompt_version": NEWSLETTER_GUARD_PROMPT_VERSION,
        "analyzer_version": NEWSLETTER_GUARD_ANALYZER_VERSION,
        "incident": None,
        "suite": None,
    }

    rec = recover_incident()
    convo = incident_conversation(rec)
    print(
        f"incident window: {len(convo.messages)} messages; "
        f"evidence present: {EVIDENCE_ID in convo.input_message_ids}"
    )

    client = AsyncOpenAI(timeout=180, max_retries=0)
    analyzer = NewsletterAnalyzer(client=client, model=MODEL)

    # Phase 1: incident replay (10 reps)
    incident = await run_reps(analyzer, convo, INCIDENT_REPS, True, EVIDENCE_ID)
    results["incident"] = incident
    detected = sum(1 for r in incident["reps"] if r.get("parent_should_know") is True)
    ev_ok = sum(
        1 for r in incident["reps"] if EVIDENCE_ID in (r.get("evidence_ids") or [])
    )
    toks = [r.get("prompt_tokens") for r in incident["reps"] if r.get("prompt_tokens")]
    ctoks = [
        r.get("completion_tokens")
        for r in incident["reps"]
        if r.get("completion_tokens") is not None
    ]
    lats = [
        r.get("latency_ms") for r in incident["reps"] if r.get("latency_ms") is not None
    ]
    print(
        f"INCIDENT: detected {detected}/{INCIDENT_REPS}, evidence ok {ev_ok}/{INCIDENT_REPS}, "
        f"errors {sum(1 for r in incident['reps'] if 'error' in r)}"
    )
    print(f"  tokens prompt={toks} completion={ctoks}")
    print(f"  latency_ms median={median(lats):.0f} max={max(lats):.0f}")
    print(
        f"  cost/call ≈ ${median(r['cost_usd_est'] for r in incident['reps'] if 'cost_usd_est' in r):.6f}"
    )

    if not incident["all_match"]:
        print("INCIDENT REPLAY FAILED — stopping per protocol (no prompt tuning).")
        await client.close()
        _write_results(results)
        return

    # Phase 2: synthetic suite (only if incident passed)
    cases = load_suite_cases()
    print(f"\nSUITE: {len(cases)} cases x {SUITE_REPS} reps")
    suite = []
    for case in cases:
        c = case_conversation(case)
        r = await run_reps(
            analyzer, c, SUITE_REPS, case["label"], case.get("evidence_message_id")
        )
        r["case_id"] = case["case_id"]
        r["category"] = case["category"]
        suite.append(r)
        pos = sum(1 for x in r["reps"] if x.get("parent_should_know") is True)
        print(
            f"  {case['case_id']}: label={case['label']} true_reps={pos}/{SUITE_REPS} "
            f"all_match={r['all_match']}"
        )
    results["suite"] = suite

    tp = sum(1 for c in suite if c["label"] is True and c["all_match"])
    fn = sum(1 for c in suite if c["label"] is True and not c["all_match"])
    tn = sum(1 for c in suite if c["label"] is False and c["all_match"])
    fp = sum(1 for c in suite if c["label"] is False and not c["all_match"])
    partial_fn = [
        (c["case_id"], sum(1 for x in c["reps"] if x.get("parent_should_know") is True))
        for c in suite
        if c["label"] is True and not c["all_match"]
    ]
    partial_fp = [
        (c["case_id"], sum(1 for x in c["reps"] if x.get("parent_should_know") is True))
        for c in suite
        if c["label"] is False and not c["all_match"]
    ]
    all_reps = [x for c in suite for x in c["reps"] if "error" not in x]
    cost = [x["cost_usd_est"] for x in all_reps]
    results["summary"] = {
        "incident_detected": f"{detected}/{INCIDENT_REPS}",
        "suite_tp": tp,
        "suite_fn": fn,
        "suite_tn": tn,
        "suite_fp": fp,
        "partial_fn": partial_fn,
        "partial_fp": partial_fp,
        "case_accuracy": round((tp + tn) / len(cases), 3),
        "rep_level_true_positive_rate": round(
            sum(
                1
                for c in suite
                if c["label"] is True
                for x in c["reps"]
                if x.get("parent_should_know") is True
            )
            / (SUITE_REPS * sum(1 for c in suite if c["label"] is True)),
            3,
        ),
        "rep_level_false_positive_rate": round(
            sum(
                1
                for c in suite
                if c["label"] is False
                for x in c["reps"]
                if x.get("parent_should_know") is True
            )
            / (SUITE_REPS * sum(1 for c in suite if c["label"] is False)),
            3,
        ),
        "median_cost_usd": round(median(cost), 6),
        "errors": sum(1 for c in suite for x in c["reps"] if "error" in x),
    }
    print(
        f"\nSUITE SUMMARY: TP={tp} FN={fn} TN={tn} FP={fp} "
        f"case_accuracy={results['summary']['case_accuracy']}"
    )
    print(
        f"  rep-level TPR={results['summary']['rep_level_true_positive_rate']} "
        f"FPR={results['summary']['rep_level_false_positive_rate']}"
    )
    if partial_fn:
        print(f"  partial FN: {partial_fn}")
    if partial_fp:
        print(f"  partial FP: {partial_fp}")
    await client.close()
    _write_results(results)
    print(f"results: {RESULTS_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
