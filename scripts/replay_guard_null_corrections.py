#!/usr/bin/env python
"""Read-only replay of historical Guard judge null-correction evaluations.

Re-judges the persisted Security judge evaluations whose recorded verdict
was ``incorrect`` with a null proposed decision (the 2026-12-12 production
regression pattern) using their ORIGINAL persisted snapshots — the exact
``serialized_input``, ``analyzer_output`` and ``analyzer_policy`` the
production judge received — with the CURRENTLY DEPLOYED judge code and
prompt.

Safety contract (RO-prod + COST):
- Reads the production DB inside an explicit read-only transaction.
- NEVER writes to the database: no new ``guard_judge_evaluations`` rows, no
  updates to existing rows, no review events, no notifications. The
  original evaluations are preserved untouched.
- Incurs real judge API costs (one call per replayed evaluation).
- Writes only a local report under ``tests/evaluation/results/``
  (git-ignored). The report contains NO conversation text — only
  evaluation IDs, decisions, verdicts and correction fields.

Usage:
    set -a; . ./.env; set +a
    export LANGSMITH_TRACING=false GUARD_JUDGE_EVAL_MODEL=gpt-6-luna \
           GUARD_JUDGE_EVAL_REASONING_EFFORT=medium
    .venv/bin/python scripts/replay_guard_null_corrections.py \
        [--guard-type security] [--limit N] [--since 2026-12-12] \
        [--evaluations ID [ID ...]]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from echo_v2.persistence.settings import load_db_settings
from echo_v2.services.guard_judge import GuardJudge

RESULT_DIR = Path("tests/evaluation/results") / "null_correction_replay"


def _build_judge(guard_type: str) -> GuardJudge:
    from openai import AsyncOpenAI

    model = os.environ.get("GUARD_JUDGE_EVAL_MODEL", "gpt-6-luna")
    effort = os.environ.get("GUARD_JUDGE_EVAL_REASONING_EFFORT", "medium")
    client: Any = AsyncOpenAI()
    return GuardJudge(
        guard_type=guard_type,  # type: ignore[arg-type]
        client=client,
        model=model,
        reasoning_effort=effort,
        max_retries=1,
    )


async def _fetch_cases(
    session: Any,
    *,
    guard_type: str,
    since: datetime | None,
    limit: int,
    evaluation_ids: list[str],
) -> list[dict[str, Any]]:
    query = """
        SELECT id::text, guard_type, assessment_id::text, analyzer_model,
               analyzer_prompt_version, analyzer_version, judge_prompt_version,
               judge_result->>'verdict' AS verdict,
               analyzer_output, analyzer_policy, serialized_input,
               context_hash
        FROM guard_judge_evaluations
        WHERE guard_type = :guard_type
          AND status = 'completed'
          AND judge_result IS NOT NULL
          AND judge_result->>'verdict' = 'incorrect'
          AND jsonb_typeof(judge_result->'expected_correction'->'decision')
              = 'null'
    """
    params: dict[str, Any] = {"guard_type": guard_type}
    if evaluation_ids:
        query += " AND id::text = ANY(:ids)"
        params["ids"] = evaluation_ids
    if since is not None:
        query += " AND created_at >= :since"
        params["since"] = since
    query += " ORDER BY created_at LIMIT :limit"
    params["limit"] = limit
    rows = await session.execute(text(query), params)
    return [dict(row) for row in rows.mappings().all()]


async def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--guard-type", default="security", choices=("security", "exposure")
    )
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument(
        "--since", default=None, help="only evaluations created on/after this UTC date"
    )
    parser.add_argument(
        "--evaluations",
        nargs="*",
        default=None,
        help="specific evaluation IDs to replay",
    )
    args = parser.parse_args()

    if os.environ.get("LANGSMITH_TRACING", "false").lower() != "false":
        raise SystemExit("refusing to replay with LangSmith tracing enabled")

    since = (
        datetime.combine(
            datetime.strptime(args.since, "%Y-%m-%d").date(),
            time.min,
            tzinfo=timezone.utc,
        )
        if args.since
        else datetime.now(timezone.utc) - timedelta(days=8)
    )
    ids = args.evaluations or []

    engine = create_async_engine(load_db_settings().database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    judge = _build_judge(args.guard_type)

    async with (
        session_factory() as session,
        session.begin(),
    ):
        await session.execute(text("SET TRANSACTION READ ONLY"))
        cases = await _fetch_cases(
            session,
            guard_type=args.guard_type,
            since=since,
            limit=args.limit,
            evaluation_ids=ids,
        )
    if not cases:
        print("no matching null-correction evaluations found")
        return
    print(
        f"replaying {len(cases)} {args.guard_type} null-correction "
        f"evaluations (originals preserved, read-only) with judge "
        f"{judge.prompt_version} / {judge.model}"
    )

    results = []
    for index, case in enumerate(cases, start=1):
        replayed_verdict = replayed_decision = replayed_deferral = None
        error = None
        try:
            evaluation = await judge.evaluate(
                serialized_input=case["serialized_input"],
                analyzer_output=case["analyzer_output"],
                assessment_id=case["assessment_id"],
                analyzer_model=case["analyzer_model"],
                analyzer_prompt_version=case["analyzer_prompt_version"],
                analyzer_version=case["analyzer_version"],
                analyzer_policy=case["analyzer_policy"],
                policy_version=case["analyzer_prompt_version"],
                context_hash=case["context_hash"],
            )
            replayed_verdict = evaluation.verdict.value
            if evaluation.expected_correction is not None:
                replayed_decision = evaluation.expected_correction.decision
                replayed_deferral = getattr(
                    evaluation.expected_correction, "operational_deferral", None
                )
        except Exception as exc:  # noqa: BLE001 - recorded per case
            error = f"{type(exc).__name__}: {exc}"
        results.append(
            {
                "evaluation_id": case["id"],
                "assessment_id": case["assessment_id"],
                "original_judge_prompt_version": case["judge_prompt_version"],
                "original_verdict": case["verdict"],
                "original_correction_decision": None,
                "replayed_judge_prompt_version": judge.prompt_version,
                "replayed_verdict": replayed_verdict,
                "replayed_correction_decision": replayed_decision,
                "replayed_operational_deferral": replayed_deferral,
                "error": error,
            }
        )
        print(
            f"[{index}/{len(cases)}] {case['id'][:8]} -> "
            f"verdict={replayed_verdict} decision={replayed_decision} "
            f"deferral={replayed_deferral} error={error}"
        )

    completed = [item for item in results if item["error"] is None]
    report = {
        "ran_at": datetime.now(timezone.utc).isoformat(),
        "judge_prompt_version": judge.prompt_version,
        "model": judge.model,
        "guard_type": args.guard_type,
        "replayed_count": len(results),
        "error_count": len(results) - len(completed),
        "verdict_counts": {
            verdict: sum(item["replayed_verdict"] == verdict for item in completed)
            for verdict in ("correct", "incorrect", "uncertain")
        },
        "correction_decision_counts": {
            "true": sum(
                item["replayed_correction_decision"] is True for item in completed
            ),
            "false": sum(
                item["replayed_correction_decision"] is False for item in completed
            ),
            "null": sum(
                item["replayed_correction_decision"] is None for item in completed
            ),
        },
        "deferral_counts": {
            deferral: sum(
                item["replayed_operational_deferral"] == deferral for item in completed
            )
            for deferral in (
                "incomplete_media_evidence",
                "unverified_identity",
                "empty_context",
            )
        },
        "results": results,
    }
    RESULT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = RESULT_DIR / (
        f"replay_{args.guard_type}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    )
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print(f"report: {out_path}")
    print(json.dumps({k: v for k, v in report.items() if k != "results"}, indent=2))
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
