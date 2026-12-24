"""Read-only extraction of PRODUCTION WAHA batch-ingestion shape statistics.

Derives the ACTUAL production ingestion patterns (the Phase 2E
production-realistic replay's shape parameters) from the
``waha_event_inbox`` table WITHOUT reading any message content:

* messages per agent batch, chats per batch, sessions per batch;
* messages per (batch, chat) — the chunking axis (≤40 model messages);
* chat-type mix by server suffix (group / newsletter / private);
* ``from_me`` / ``is_real`` direction mix;
* inter-batch gap distribution (consecutive cycles vs long gaps) per
  session and overall;
* agent delivery latency (``agent_first_seen_at`` → arrival);
* late-arriving messages (WhatsApp timestamp far before arrival);
* per-session batch cadence and per-chat activity.

Privacy: the connection runs ONE explicit READ-ONLY transaction
(``BEGIN; SET TRANSACTION READ ONLY;``); only METADATA columns are
touched (never ``data``); the output contains aggregates and
distributions ONLY — no session ids, chat ids, phone numbers, message
ids or timestamps of individual messages (batch boundary times are
exported as RELATIVE gaps, never absolute clock times).

Script safety class: PRODUCTION READ-ONLY (no writes, no external
uploads; the output file stays local under the git-ignored
``tests/evaluation/results/`` directory).

Usage:
    .venv/bin/python scripts/extract_waha_batch_shape_stats.py
    .venv/bin/python scripts/extract_waha_batch_shape_stats.py \\
        --database-url "$DATABASE_URL" --output shape_stats.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

DEFAULT_OUTPUT = _REPO_ROOT / "tests" / "evaluation" / "results"

#: Aggregate-only SQL. Never selects ``data``; never returns identifiers.
QUERIES: dict[str, str] = {
    "totals": """
        SELECT count(*) AS rows,
               count(DISTINCT session) AS sessions,
               count(DISTINCT batch_id) AS batches,
               count(DISTINCT chat_jid) AS chats,
               min(first_received_at) IS NOT NULL AS has_time,
               max(whatsapp_timestamp) - min(whatsapp_timestamp)
                   AS message_span
        FROM waha_event_inbox
    """,
    "messages_per_batch": """
        SELECT cnt AS messages_per_batch, count(*) AS batches
        FROM (SELECT batch_id, count(*) AS cnt
              FROM waha_event_inbox GROUP BY batch_id) t
        GROUP BY cnt ORDER BY cnt
    """,
    "chats_per_batch": """
        SELECT cnt AS chats_per_batch, count(*) AS batches
        FROM (SELECT batch_id, count(DISTINCT chat_jid) AS cnt
              FROM waha_event_inbox GROUP BY batch_id) t
        GROUP BY cnt ORDER BY cnt
    """,
    "sessions_per_batch": """
        SELECT cnt AS sessions_per_batch, count(*) AS batches
        FROM (SELECT batch_id, count(DISTINCT session) AS cnt
              FROM waha_event_inbox GROUP BY batch_id) t
        GROUP BY cnt ORDER BY cnt
    """,
    "messages_per_batch_chat": """
        SELECT cnt AS messages_per_batch_chat, count(*) AS pairs
        FROM (SELECT batch_id, chat_jid, count(*) AS cnt
              FROM waha_event_inbox GROUP BY batch_id, chat_jid) t
        GROUP BY cnt ORDER BY cnt
    """,
    "chat_type_mix": """
        SELECT split_part(chat_jid, '@', 2) AS chat_suffix, count(*) AS messages
        FROM waha_event_inbox GROUP BY 1 ORDER BY 2 DESC
    """,
    "direction_mix": """
        SELECT from_me, is_real, count(*) AS messages
        FROM waha_event_inbox GROUP BY 1, 2 ORDER BY 1, 2
    """,
    "batch_gaps_seconds": """
        WITH batches AS (
            SELECT session, batch_id, min(first_received_at) AS t
            FROM waha_event_inbox GROUP BY session, batch_id
        ), ordered AS (
            SELECT session, t,
                   lag(t) OVER (PARTITION BY session ORDER BY t) AS prev
            FROM batches
        )
        SELECT floor(extract(epoch FROM (t - prev)) / 30) * 30 AS gap_bucket_seconds,
               count(*) AS gaps
        FROM ordered WHERE prev IS NOT NULL
        GROUP BY 1 ORDER BY 1
    """,
    "agent_latency_ms": """
        SELECT percentile_disc(0.5) WITHIN GROUP (ORDER BY
                   extract(epoch FROM (first_received_at - agent_first_seen_at)) * 1000) AS p50,
               percentile_disc(0.95) WITHIN GROUP (ORDER BY
                   extract(epoch FROM (first_received_at - agent_first_seen_at)) * 1000) AS p95
        FROM waha_event_inbox
    """,
    "late_messages": """
        SELECT count(*) FILTER (
                   WHERE first_received_at - whatsapp_timestamp > interval '10 minutes') AS late_10m,
               count(*) FILTER (
                   WHERE first_received_at - whatsapp_timestamp > interval '1 hour') AS late_1h,
               count(*) FILTER (
                   WHERE first_received_at - whatsapp_timestamp > interval '1 day') AS late_1d,
               count(*) AS total
        FROM waha_event_inbox
    """,
    "session_cadence": """
        WITH per_hour AS (
            SELECT session,
                   date_trunc('hour', first_received_at) AS hour,
                   count(DISTINCT batch_id) AS batches
            FROM waha_event_inbox GROUP BY 1, 2
        )
        SELECT percentile_disc(0.5) WITHIN GROUP (ORDER BY batches) AS p50_batches_per_hour,
               percentile_disc(0.95) WITHIN GROUP (ORDER BY batches) AS p95_batches_per_hour,
               count(DISTINCT session) AS sessions
        FROM per_hour
    """,
    "chat_activity_deciles": """
        WITH per_chat AS (
            SELECT chat_jid, count(*) AS messages
            FROM waha_event_inbox GROUP BY chat_jid
        )
        SELECT percentile_disc(0.1) WITHIN GROUP (ORDER BY messages) AS d10,
               percentile_disc(0.5) WITHIN GROUP (ORDER BY messages) AS d50,
               percentile_disc(0.9) WITHIN GROUP (ORDER BY messages) AS d90,
               max(messages) AS max_messages
        FROM per_chat
    """,
}


def _rows(cursor: Any, query: str) -> list[dict[str, Any]]:
    cursor.execute(query)
    columns = [d[0] for d in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _jsonable(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, __import__("datetime").timedelta):
        return value.total_seconds()
    if isinstance(value, __import__("decimal").Decimal):
        return float(value)
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def extract(database_url: str) -> dict[str, Any]:
    import psycopg

    with psycopg.connect(database_url) as conn, conn.cursor() as cursor:
        cursor.execute("BEGIN READ ONLY")
        cursor.execute("SET LOCAL statement_timeout = '60s'")
        results: dict[str, Any] = {}
        for name, query in QUERIES.items():
            rows = _rows(cursor, query)
            results[name] = [{k: _jsonable(v) for k, v in row.items()} for row in rows]
        cursor.execute("COMMIT")
    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="production DATABASE_URL (read-only transaction; default: $DATABASE_URL)",
    )
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    database_url = args.database_url or os.environ.get("DATABASE_URL", "")
    if not database_url:
        raise SystemExit("set --database-url or DATABASE_URL")
    # Fail closed unless the operator explicitly allows a remote host
    # for this read-only extraction (production reads are the point,
    # but never silently).
    from urllib.parse import urlsplit

    host = (urlsplit(database_url).hostname or "").lower()
    remote_allowed = os.environ.get("WAHA_SHAPE_STATS_ALLOW_REMOTE", "")
    if host not in ("localhost", "127.0.0.1", "::1", "") and remote_allowed not in (
        "1",
        "true",
        "yes",
    ):
        raise SystemExit(
            f"refusing the non-local database host {host!r} without"
            " WAHA_SHAPE_STATS_ALLOW_REMOTE=1 — the extraction is a"
            " read-only production query; export the variable"
            " deliberately to run it"
        )

    results = extract(database_url)
    payload = {
        "extracted_at": __import__("time").strftime("%Y-%m-%d"),
        "database_host": database_url.split("@")[-1].split("/")[0],
        "safety": "read-only transaction; aggregates only; no identifiers",
        **results,
    }
    output = args.output or (DEFAULT_OUTPUT / "waha_batch_shape_stats.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    print(f"shape statistics written to {output}")
    for key in ("totals", "chat_type_mix", "session_cadence"):
        print(key, json.dumps(payload[key], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
