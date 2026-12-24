"""Production-realistic stable-ingestion replay — Phase 2E, Task 1.

Replays the production-shaped fixture built by
``scripts/build_waha_production_shape_replay.py`` (batch shapes from
the pinned production ingestion aggregates; content from
privacy-reviewed fixtures only) through the REAL stable-mode
ingestion stack: a throwaway migrated testcontainer Postgres, the
real Phase 2A/2B registries and services, the real orchestrator and
the REAL pseudonymization model, then drives the agent's redelivery
loop for every held message (compressed backoff — the production
schedule is extrapolated from the failure records).

Measures:
* first-attempt hold rate (batches and messages), failure reasons;
* recovery rate after retries, the deterministic-fallback ingestion of
  terminally failed model-unusable records (the agent keeps
  redelivering unACKed rows — Phase 2E policy point 5) and the final
  parked (fail-closed) rate;
* time until successful ingestion (compressed-run empirical + the
  production 60 s-backoff schedule extrapolation);
* ingestion latency and model-call counts;
* the technical-identifier sentinel (every stored analyzable text is
  a fixed point of the deterministic redactor — no phone/JID/LID
  survives), the residual personal-name rate by sender class (the
  partial-pseudonymization policy's by-design residual population is
  roster-less senders; rostered senders are the quality gate) and the
  replay-v1 exact-output checks;
* the effective impact on cognitive analysis (paired original vs
  stored-pseudonymized Cognitive Analyzer runs on the fixture's
  dedicated cognitive segment, with held messages counted as blocked).

Script safety class: EXTERNAL API COSTS with ``--live`` (model calls)
+ LOCAL DATABASE MUTATION (a throwaway testcontainer Postgres by
default — nothing outside it is touched; ``--database-url`` accepts a
LOCAL scratch database only; NEVER production). The fixture contains
production-derived content — keep it and the results local; never
upload.

Usage:
    .venv/bin/python scripts/replay_waha_production_shapes_live.py \\
        --fixture tests/evaluation/results/waha_production_shape_replay_v1.json
    .venv/bin/python scripts/replay_waha_production_shapes_live.py ... --live
    .venv/bin/python scripts/replay_waha_production_shapes_live.py ... --live \\
        --no-cognitive-impact      # skip the analyzer-impact stage
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

os.environ.setdefault("LANGSMITH_TRACING", "false")

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from echo_v2.persistence.credential_cipher import IdentityCredentialCipher
from echo_v2.persistence.db import assert_local_database, run_migrations
from echo_v2.persistence.postgres_chat import PostgresMessageRepository
from echo_v2.persistence.postgres_guard_identity import (
    PostgresGuardParticipantIdentityRepository,
)
from echo_v2.persistence.postgres_waha_event_inbox import (
    PostgresWahaEventInboxRepository,
)
from echo_v2.persistence.postgres_waha_ingestion_failures import (
    PostgresWahaIngestionFailureRepository,
)
from echo_v2.persistence.postgres_whatsapp_connections import (
    PostgresWhatsAppConnectionRepository,
)
from echo_v2.services.guard_identity_registry import (
    GuardParticipantIdentityRegistry,
    parse_guard_identity_hmac_secret,
)
from echo_v2.services.guard_pseudonymization import (
    build_guard_pseudonymization_service,
    load_guard_pseudonymization_settings,
)
from echo_v2.services.waha_stable_ingestion import (
    WAHA_STABLE_FALLBACK_ELIGIBLE_CODES,
    WahaStableIngestionService,
    WahaStableIngestionSettings,
    redact_text_identifiers,
)

DEFAULT_OUTPUT_DIR = _REPO_ROOT / "tests" / "evaluation" / "results"

#: The evaluation-only HMAC secret (the scratch database is recreated
#: per run; never a real secret).
EVAL_SECRET = parse_guard_identity_hmac_secret("5e" * 32)

#: Unified-namespace adaptation for the replay-v1 block's expectations
#: (pre-unification ``E1`` → the scope's next shared-sequence label).
E_LABEL_ADAPTATIONS: dict[str, dict[str, str]] = {
    "stress-05": {"E1": "P5"},
    "stress-06": {"E1": "P5"},
    "stress-07": {"E1": "P5"},
}

#: The production redelivery schedule (``..._BACKOFF_SECONDS`` base,
#: exponential): the compressed run uses 1 s; the production
#: time-to-ingestion is extrapolated as backoff * 2**(attempt-1).
PRODUCTION_BACKOFF_BASE_SECONDS = 60

#: The agent's batch-redelivery cycle (~5 s, lab-repo verified) — the
#: wait between a gate opening (backoff elapsed / record terminal) and
#: the message actually being re-sent.
AGENT_CYCLE_SECONDS = 5

#: Quality gate for residual personal names among ROSTERED senders
#: (push names present — the population where replacement is expected
#: to succeed; the Phase 2D identity-gold residual rate was 0.4%).
#: Roster-less senders are the partial policy's by-design residual
#: population and are reported without a gate.
ROSTERED_RESIDUAL_GATE = 0.05


@dataclass
class _MessageState:
    message_id: str
    session: str
    sha256: str
    batch_index: int
    first_attempt_at: float
    status: str = "held"  # held | persisted | parked | terminal
    attempts: int = 0  # FAILED ingest attempts (the failure count)
    held_first_pass: bool = False
    failure_codes: list[str] = field(default_factory=list)
    persisted_at: float | None = None
    fallback: bool = False  # persisted via the deterministic-identifier fallback


def _timestamp(value: Any) -> datetime:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _inbox_message(raw: dict[str, Any]) -> Any:
    from echo_v2.domain.waha import WahaInboxMessage

    return WahaInboxMessage(
        session=raw["session"],
        message_id=raw["id"],
        chat_jid=raw["jid"],
        whatsapp_timestamp=_timestamp(raw["timestamp"]),
        from_me=raw["from_me"],
        is_real=raw["is_real"],
        data=raw["data"],
        sha256=raw["sha256"],
        seq=raw["seq"],
        agent_first_seen_at=_timestamp(raw["first_seen_at"]),
        batch_id="",
    )


class _Users:
    def __init__(self, names: dict[str, str | None]) -> None:
        self._names = names

    async def get_user_info_by_id(self, user_id: str) -> tuple[str, str | None] | None:
        if user_id in self._names:
            return ("+972500000000", self._names[user_id])
        return None


def load_fixture(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("version") != "waha-production-shape-replay-v1":
        raise SystemExit(f"unsupported fixture version: {data.get('version')!r}")
    messages = [m for b in data["batches"] for m in b["messages"]]
    if len({m["id"] for m in messages}) != len(messages):
        raise SystemExit("duplicate message ids in fixture")
    return data


async def _prepare_database(
    engine: Any, data: dict[str, Any]
) -> tuple[async_sessionmaker[AsyncSession], _Users]:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    import uuid

    async with factory() as session:
        await session.execute(
            text(
                "DELETE FROM waha_ingestion_failures;"
                " DELETE FROM waha_event_inbox;"
                " DELETE FROM guard_participant_identities;"
                " DELETE FROM whatsapp_connections WHERE provider = 'waha';"
            )
        )
        await session.commit()
    names: dict[str, str | None] = {}
    for i, (session_name, info) in enumerate(data["sessions"].items()):
        user_id = uuid.uuid4()
        async with factory() as session:
            await session.execute(
                text(
                    "INSERT INTO users (id, phone_number, first_name)"
                    " VALUES (:id, :p, :n)"
                ),
                {"id": user_id, "p": f"+9725{i:09d}", "n": info["child_name"]},
            )
            await session.commit()
        async with factory() as session:
            await session.execute(
                text(
                    "INSERT INTO whatsapp_connections"
                    " (user_id, provider, provider_connection_id, credentials,"
                    "  webhook_token_hash, connection_status)"
                    " VALUES (:u, 'waha', :s, 'x'::bytea, 'h'::bytea, 'connected')"
                ),
                {"u": str(user_id), "s": session_name},
            )
            await session.commit()
        names[str(user_id)] = info["child_name"]
    return factory, _Users(names)


def _build_service(
    factory: async_sessionmaker[AsyncSession],
    users: _Users,
    pseudonymization: Any,
) -> WahaStableIngestionService:
    return WahaStableIngestionService(
        session_factory=factory,
        inbox=PostgresWahaEventInboxRepository(factory),
        failures=PostgresWahaIngestionFailureRepository(factory),
        connections=PostgresWhatsAppConnectionRepository(
            factory, IdentityCredentialCipher()
        ),
        messages=PostgresMessageRepository(factory),
        users=users,
        identity_registry=GuardParticipantIdentityRegistry(
            PostgresGuardParticipantIdentityRepository(factory),
            hmac_secret=EVAL_SECRET,
        ),
        pseudonymization=pseudonymization,
        hmac_secret=EVAL_SECRET,
        # Compressed backoff: the production 60 s schedule is
        # extrapolated analytically from the recorded attempts.
        settings=WahaStableIngestionSettings(
            max_attempts=3, backoff_base_seconds=1, stale_retries=3
        ),
    )


async def _inbox_texts(
    factory: async_sessionmaker[AsyncSession], message_ids: list[str]
) -> dict[str, dict[str, Any]]:
    async with factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT message_id, chat_jid, data FROM waha_event_inbox"
                    " WHERE message_id = ANY(:ids)"
                ),
                {"ids": message_ids},
            )
        ).mappings()
        return {
            row["message_id"]: {
                "chat_jid": row["chat_jid"],
                "payload": json.loads(row["data"]),
            }
            for row in rows
        }


async def _failure_records(
    factory: async_sessionmaker[AsyncSession], keys: list[tuple[str, str, str]]
) -> dict[str, dict[str, Any]]:
    """The failure records for the given triples (message ids are
    globally unique in the fixture; the triple is matched in Python)."""
    by_triple = {f"{s}|{m}|{h}": None for s, m, h in keys}
    async with factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT session, message_id, sha256, failure_code, attempts,"
                    " terminal, extract(epoch FROM next_retry_at) AS next_retry"
                    " FROM waha_ingestion_failures WHERE message_id = ANY(:ids)"
                ),
                {"ids": [k[1] for k in keys]},
            )
        ).fetchall()
    records: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = f"{row[0]}|{row[1]}|{row[2]}"
        if key in by_triple:
            records[key] = {
                "failure_code": row[3],
                "attempts": row[4],
                "terminal": row[5],
                "next_retry": row[6],
            }
    return records


def _text_of(payload: dict[str, Any]) -> str:
    message = payload.get("Message") or {}
    if "conversation" in message:
        return message["conversation"]
    for key in ("imageMessage", "audioMessage", "videoMessage", "documentMessage"):
        if key in message and "caption" in message[key]:
            return message[key]["caption"]
    return ""


async def run_replay(
    engine: Any,
    data: dict[str, Any],
    *,
    pseudonymization: Any,
    redelivery_rounds: int,
    round_gap_seconds: float,
) -> dict[str, Any]:
    factory, users = await _prepare_database(engine, data)
    service = _build_service(factory, users, pseudonymization)

    states: dict[str, _MessageState] = {}
    batch_rows: list[dict[str, Any]] = []
    started = time.monotonic()
    total_messages = sum(len(b["messages"]) for b in data["batches"])
    evaluated = 0

    by_id: dict[str, dict[str, Any]] = {
        m["id"]: m for b in data["batches"] for m in b["messages"]
    }

    async def ingest(
        index: int, batch: dict[str, Any], *, redelivery: bool = False
    ) -> dict[str, Any]:
        messages = [_inbox_message(m) for m in batch["messages"]]
        t0 = time.monotonic()
        outcome = await service.ingest_batch(batch["batch_id"], messages)
        elapsed = (time.monotonic() - t0) * 1000
        row = {
            "batch_index": index,
            "batch_id": batch["batch_id"],
            "messages": len(messages),
            "persisted": len(outcome.persisted),
            "duplicates": len(outcome.duplicates),
            "held": len(outcome.held),
            "model_calls": outcome.model_calls,
            "latency_ms": round(elapsed, 1),
        }
        acked = {m.message_id for m in outcome.persisted} | {
            m.message_id for m in outcome.duplicates
        }
        for message in messages:
            state = states.setdefault(
                message.message_id,
                _MessageState(
                    message_id=message.message_id,
                    session=message.session,
                    sha256=message.sha256,
                    batch_index=index,
                    first_attempt_at=t0,
                ),
            )
            if message.message_id in acked:
                if state.status != "persisted":
                    state.status = "persisted"
                    state.persisted_at = time.monotonic()
            else:
                held_codes = [
                    h.failure_code
                    for h in outcome.held
                    if h.message.message_id == message.message_id
                ]
                state.attempts += 1
                if index <= len(data["batches"]) and not redelivery:
                    state.held_first_pass = True
                state.failure_codes.extend(held_codes)
        return row

    # -- pass 1: every batch, in arrival order -------------------------
    for index, batch in enumerate(data["batches"], start=1):
        row = await ingest(index, batch)
        batch_rows.append(row)
        evaluated += row["messages"]
        if index % 25 == 0 or index == len(data["batches"]):
            held = sum(1 for s in states.values() if s.status == "held")
            print(
                f"{index}/{len(data['batches'])} batches, {evaluated}"
                f"/{total_messages} messages, held={held}, "
                f"last latency={row['latency_ms']:.0f}ms",
                flush=True,
            )

    first_pass_rows = [dict(r) for r in batch_rows]

    # -- pass 2: the agent's redelivery loop (compressed backoff) ------
    # The agent re-sends the WHOLE unACKed set every cycle: backed-off
    # records once their gate opens; terminally failed records too —
    # Echo's gate routes terminal model-unusable records into the
    # deterministic-identifier-only fallback (Phase 2E policy point 5)
    # and ACKs them, while non-eligible terminal rows (invalid
    # envelopes, registry integrity) fast-fail forever and park (the
    # agent's validation_max_attempts path).
    redelivery_log: list[dict[str, Any]] = []
    for round_index in range(1, redelivery_rounds + 1):
        pending = [s for s in states.values() if s.status == "held"]
        if not pending:
            break
        # The gate opens per-record after its backoff elapses; sleep a
        # compressed round gap so records with attempts>=2 open up.
        await asyncio.sleep(round_gap_seconds)
        keys = [(p.session, p.message_id, p.sha256) for p in pending]
        records = await _failure_records(factory, keys)
        actionable: dict[int, list[dict[str, Any]]] = {}
        fallback_ids: set[str] = set()
        for state in pending:
            record = records.get(f"{state.session}|{state.message_id}|{state.sha256}")
            if record is None:
                # Environmental hold without a record: redeliver now.
                actionable.setdefault(state.batch_index, []).append(
                    by_id[state.message_id]
                )
                continue
            if record["terminal"]:
                if record["failure_code"] in WAHA_STABLE_FALLBACK_ELIGIBLE_CODES:
                    fallback_ids.add(state.message_id)
                    actionable.setdefault(state.batch_index, []).append(
                        by_id[state.message_id]
                    )
                else:
                    state.status = "parked"
            elif time.time() >= record["next_retry"]:
                actionable.setdefault(state.batch_index, []).append(
                    by_id[state.message_id]
                )
        for index in sorted(actionable):
            batch = {
                "batch_id": f"redelivery-r{round_index}-b{index}",
                "messages": actionable[index],
            }
            batch_rows.append(await ingest(index, batch, redelivery=True))
        for mid in fallback_ids:
            state = states.get(mid)
            if state is not None and state.status == "persisted":
                state.fallback = True
        still_held = sum(1 for s in states.values() if s.status == "held")
        redelivery_log.append(
            {
                "round": round_index,
                "attempted_batches": len(actionable),
                "fallback_eligible_messages": len(fallback_ids),
                "still_held": still_held,
            }
        )
        if still_held and not actionable:
            # Only backoff-gated or parked records remain; sleep once
            # more so their gates open within the next rounds.
            continue

    # -- failure-record state after the loop ---------------------------
    final_held = [s for s in states.values() if s.status == "held"]
    if final_held:
        keys = [(s.session, s.message_id, s.sha256) for s in final_held]
        records = await _failure_records(factory, keys)
        for state in final_held:
            record = records.get(f"{state.session}|{state.message_id}|{state.sha256}")
            if record is None:
                state.status = "terminal"  # unrecorded hold that never cleared
            elif record["terminal"]:
                state.status = "terminal"

    # -- verification tiers ---------------------------------------------
    all_ids = list(states)
    stored = await _inbox_texts(factory, all_ids)
    verification = await _verify(factory, data, states, stored)

    summary = _summarize(
        data, states, batch_rows, first_pass_rows, redelivery_log, started
    )
    return {
        "summary": summary,
        "verification": verification,
        "batch_rows": batch_rows,
        "first_pass_rows": first_pass_rows,
        "redelivery_log": redelivery_log,
        "message_states": [
            {
                "message_id": s.message_id,
                "status": s.status,
                "attempts": s.attempts,
                "failure_codes": sorted(set(s.failure_codes)),
                "batch_index": s.batch_index,
            }
            for s in states.values()
        ],
    }


async def _verify(
    factory: async_sessionmaker[AsyncSession],
    data: dict[str, Any],
    states: dict[str, _MessageState],
    stored: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    result: dict[str, Any] = {}

    # Tier 3a: mandatory technical-identifier redaction — every stored
    # analyzable text must be a fixed point of the deterministic
    # redactor (no phone number, JID or LID can survive). The newsletter
    # exemption and history-sync markers carry no analyzable text.
    identifier_leaks: list[str] = []
    identifier_checked = 0
    for message_id, row in stored.items():
        if row["chat_jid"].endswith("@newsletter"):
            continue
        text = _text_of(row["payload"])
        if not text:
            continue
        identifier_checked += 1
        if redact_text_identifiers(text, EVAL_SECRET) != text:
            identifier_leaks.append(message_id)
    result["technical_identifiers"] = {
        "checked_messages": identifier_checked,
        "leaks": identifier_leaks,
        "passed": not identifier_leaks,
    }

    # Tier 3b: residual personal-name rate by sender class. Under the
    # Phase 2E partial-pseudonymization policy an unresolvable personal
    # name stays verbatim (never a hold). Senders WITHOUT push-name
    # evidence are the expected residual population (the runtime never
    # guesses a name→participant link), so that class is reported, not
    # gated; rostered senders (push names present) are the quality gate.
    by_id = {m["id"]: m for b in data["batches"] for m in b["messages"]}
    sentinel = data.get("privacy_sentinel", {})
    leaks: list[dict[str, str]] = []
    residual: dict[str, dict[str, Any]] = {}
    checked = 0
    for message_id, names in sentinel.items():
        row = stored.get(message_id)
        if row is None:
            continue  # never persisted (held/parked) — nothing to check
        text = _text_of(row["payload"])
        checked += 1
        source = by_id.get(message_id)
        info = json.loads(source["data"]).get("Info", {}) if source else {}
        sender_class = (
            "child_outbound"
            if info.get("IsFromMe")
            else "rostered"
            if info.get("PushName")
            else "no_push_name"
        )
        entry = residual.setdefault(
            sender_class, {"checked": 0, "residual_messages": 0}
        )
        entry["checked"] += 1
        if any(name and name in text for name in names):
            entry["residual_messages"] += 1
            leaks.append(
                {
                    "message_id": message_id,
                    "sender_class": sender_class,
                    "names": [n for n in names if n and n in text],
                }
            )
    for entry in residual.values():
        entry["residual_rate"] = round(
            entry["residual_messages"] / max(1, entry["checked"]), 4
        )
    rostered_rate = residual.get("rostered", {}).get("residual_rate", 0.0)
    result["privacy_sentinel"] = {
        "checked_messages": checked,
        "residual_by_sender_class": residual,
        "leaks": leaks,
        "rostered_residual_gate": ROSTERED_RESIDUAL_GATE,
        "passed": rostered_rate <= ROSTERED_RESIDUAL_GATE,
    }

    # Tier 2: the replay-v1 block's exact expected outputs.
    expected = data.get("expected", {})
    matches = mismatches = missing = 0
    mismatch_rows: list[dict[str, str]] = []
    for message_id, row_expected in expected.items():
        stored_row = stored.get(message_id)
        source = by_id[message_id]
        adapted_text = row_expected["text"]
        for old, new in E_LABEL_ADAPTATIONS.get(
            _replay_source_key(source, data), {}
        ).items():
            adapted_text = adapted_text.replace(old, new)
        if stored_row is None:
            missing += 1
            continue
        payload = stored_row["payload"]
        info = payload["Info"]
        actual_text = _text_of(payload)
        child_expected = "(monitored child)" in row_expected["sender"]
        if child_expected:
            # The child's own envelope identity is preserved verbatim
            # on outbound (never a P label) — scored directionally.
            sender_ok = bool(info.get("IsFromMe")) and not str(
                info.get("Sender") or ""
            ).startswith("P")
        else:
            sender_ok = info.get("Sender") == row_expected["sender"]
        if sender_ok and actual_text == adapted_text:
            matches += 1
        else:
            mismatches += 1
            if len(mismatch_rows) < 10:
                mismatch_rows.append(
                    {
                        "message_id": message_id,
                        "expected_sender": row_expected["sender"],
                        "actual_sender": str(info.get("Sender")),
                        "text_match": actual_text == adapted_text,
                    }
                )
    result["replay_v1_expectations"] = {
        "checked": len(expected),
        "matches": matches,
        "mismatches": mismatches,
        "not_persisted": missing,
        "mismatch_rows": mismatch_rows,
        "passed": mismatches == 0 and missing == 0,
    }

    # Newsletter exemption: original channel ids and verbatim text.
    newsletter_ok = True
    newsletter_checked = 0
    for batch in data["batches"]:
        for m in batch["messages"]:
            if not m["jid"].endswith("@newsletter"):
                continue
            row = stored.get(m["id"])
            newsletter_checked += 1
            if row is None or row["chat_jid"] != m["jid"]:
                newsletter_ok = False
    result["newsletter_exemption"] = {
        "checked": newsletter_checked,
        "passed": newsletter_ok and newsletter_checked > 0,
    }

    # History-sync: persisted rows carry ONLY the marker (no content).
    history_ok = True
    history_checked = 0
    for batch in data["batches"]:
        for m in batch["messages"]:
            if m["is_real"] != 0:
                continue
            row = stored.get(m["id"])
            history_checked += 1
            if row is None:
                continue
            payload = row["payload"]
            if payload.get("Message") or not (
                payload.get("SourceWebMsg")
                and payload["SourceWebMsg"].get("echoStable")
            ):
                history_ok = False
    result["history_sync"] = {
        "checked": history_checked,
        "passed": history_ok,
    }
    return result


def _replay_source_key(message: dict[str, Any], data: dict[str, Any]) -> str:
    """The replay-v1 E-label adaptation key (stress-05..07 messages)."""
    for batch in data["batches"]:
        for m in batch["messages"]:
            if m["id"] == message["id"] and batch["batch_id"].startswith(
                "replay-stress"
            ):
                return message["id"]
    return ""


def _production_time_to_ingestion(state: _MessageState) -> float:
    """Extrapolated production seconds until successful ingestion.

    The compressed run uses a 1 s exponential backoff; production uses
    ``PRODUCTION_BACKOFF_BASE_SECONDS`` (60 s). ``state.attempts``
    counts the FAILED attempts before the success: each failure k
    delays the next try by backoff * 2**(k-1), so a RETRY-RECOVERED
    message waits the sum over all its failures. A TERMINAL record
    that ingests through the deterministic fallback does NOT wait the
    record's own post-terminal backoff (the gate checks ``terminal``
    before ``next_retry_at``): the fallback fires on the next agent
    cycle (~5 s) after the LAST failure, so only the backoffs gating
    attempts 2..N apply. Parked messages never ingest (NaN).
    """
    if state.status != "persisted":
        return float("nan")
    if not state.failure_codes:
        # Environmental/revision non-acks hold WITHOUT a failure record:
        # no backoff applies — the agent re-sends every cycle until the
        # condition clears.
        return state.attempts * AGENT_CYCLE_SECONDS
    budget = state.attempts - 1 if state.fallback else state.attempts
    return (
        sum(
            PRODUCTION_BACKOFF_BASE_SECONDS * 2 ** (i - 1) for i in range(1, budget + 1)
        )
        + AGENT_CYCLE_SECONDS
    )


def _segment_of(batch_id: str) -> str:
    if batch_id.startswith("cognitive-"):
        return "cognitive_segment"
    if batch_id.startswith("replay-"):
        return "replay_v1_segment"
    return "generated_segment"


def _summarize(
    data: dict[str, Any],
    states: dict[str, _MessageState],
    batch_rows: list[dict[str, Any]],
    first_pass_rows: list[dict[str, Any]],
    redelivery_log: list[dict[str, Any]],
    started: float,
) -> dict[str, Any]:
    total = len(states)
    {b["batch_id"] for b in data["batches"]}
    index_to_batch = {i + 1: b["batch_id"] for i, b in enumerate(data["batches"])}

    by_segment: dict[str, dict[str, Any]] = {}
    for state in states.values():
        segment = _segment_of(index_to_batch.get(state.batch_index, ""))
        entry = by_segment.setdefault(
            segment,
            {
                "messages": 0,
                "held_first_pass": 0,
                "persisted": 0,
                "fallback_persisted": 0,
                "parked": 0,
                "terminal": 0,
            },
        )
        entry["messages"] += 1
        if state.held_first_pass:
            entry["held_first_pass"] += 1
        if state.status == "persisted" and state.fallback:
            entry["fallback_persisted"] += 1
        else:
            entry[state.status if state.status != "held" else "terminal"] += 1
    for entry in by_segment.values():
        messages = entry.pop("messages")
        entry["messages"] = messages
        entry["held_first_pass_rate"] = round(
            entry["held_first_pass"] / max(1, messages), 4
        )
        entry["terminal_rate"] = round(entry["terminal"] / max(1, messages), 4)
    first_pass_held = sum(1 for r in first_pass_rows if r["held"] > 0)
    first_pass_held_messages = sum(r["held"] for r in first_pass_rows)
    first_pass_messages = sum(r["messages"] for r in first_pass_rows)
    persisted = sum(
        1 for s in states.values() if s.status == "persisted" and not s.fallback
    )
    fallback_persisted = sum(
        1 for s in states.values() if s.status == "persisted" and s.fallback
    )
    parked = sum(1 for s in states.values() if s.status == "parked")
    terminal = [s for s in states.values() if s.status == "terminal"]
    failure_reasons: Counter[str] = Counter()
    for state in states.values():
        if state.status != "held" and state.failure_codes:
            failure_reasons[state.failure_codes[-1]] += 1
    for state in terminal:
        if state.failure_codes:
            failure_reasons[state.failure_codes[-1]] += 1
    recovered = sum(
        1 for s in states.values() if s.status == "persisted" and s.held_first_pass
    )
    latencies = sorted(r["latency_ms"] for r in first_pass_rows)

    def pct(values: list[float], q: float) -> float:
        if not values:
            return 0.0
        return values[min(len(values) - 1, int(q * len(values)))]

    prod_times = sorted(
        t
        for t in (
            _production_time_to_ingestion(s)
            for s in states.values()
            if s.status == "persisted"
        )
        if not math.isnan(t)
    )
    return {
        "batches": len(batch_rows),
        "messages": total,
        "by_segment": by_segment,
        "first_pass": {
            "batches": len(first_pass_rows),
            "held_batches": first_pass_held,
            "held_batch_rate": round(first_pass_held / len(first_pass_rows), 4),
            "held_messages": first_pass_held_messages,
            "held_message_rate": round(
                first_pass_held_messages / max(1, first_pass_messages), 4
            ),
            "latency_ms_p50": round(pct(latencies, 0.50), 1),
            "latency_ms_p95": round(pct(latencies, 0.95), 1),
            "latency_ms_p99": round(pct(latencies, 0.99), 1),
            "model_calls": sum(r["model_calls"] for r in first_pass_rows),
        },
        "after_redelivery": {
            "persisted": persisted,
            "fallback_persisted": fallback_persisted,
            "persisted_rate": round(
                (persisted + fallback_persisted) / max(1, total), 4
            ),
            "recovered_after_retry": recovered,
            "recovery_rate_of_held": round(
                recovered / max(1, first_pass_held_messages), 4
            ),
            "parked": parked,
            "parked_rate": round(parked / max(1, total), 4),
            "terminal_held": len(terminal),
            "terminal_rate": round(len(terminal) / max(1, total), 4),
            "redelivery_rounds": len(redelivery_log),
            "model_calls_total": sum(r["model_calls"] for r in batch_rows),
        },
        "failure_reasons": dict(failure_reasons.most_common()),
        "time_to_ingestion_production_seconds": {
            "p50": round(pct(prod_times, 0.50), 1),
            "p95": round(pct(prod_times, 0.95), 1),
            "max": round(prod_times[-1], 1) if prod_times else None,
            "note": (
                "extrapolated from the recorded attempt counts under the "
                "production 60 s exponential backoff: retry-recovered "
                "messages wait every failure's backoff; terminal records "
                "ingest through the fallback on the next agent cycle "
                "(~5 s) after their LAST failure (the post-terminal "
                "backoff never delays the fallback); parked messages "
                "never ingest"
            ),
        },
        "elapsed_seconds": round(time.monotonic() - started, 1),
    }


async def run_cognitive_impact(
    engine: Any,
    data: dict[str, Any],
    *,
    model: str,
    concurrency: int,
    limit: int | None,
) -> dict[str, Any]:
    """Paired analyzer runs: the ORIGINAL cognitive-gold conversation
    vs the conversation reconstructed from the STORED pseudonymized
    texts (held messages count as blocked from analysis)."""
    import httpx
    from guardmyteen_ai.cognitive import CognitiveAnalyzer
    from guardmyteen_ai.providers.openai import OpenAIProvider

    factory = async_sessionmaker(engine, expire_on_commit=False)
    impact = data.get("cognitive_impact", {})
    cases = list(impact.items())
    if limit is not None:
        cases = cases[:limit]
    api_key = os.environ.get("OPENAI_API_KEY")
    semaphore = asyncio.Semaphore(concurrency)
    rows: list[dict[str, Any]] = []

    async with httpx.AsyncClient(timeout=300) as client:
        original_analyzer = CognitiveAnalyzer(
            OpenAIProvider(client, api_key=api_key, model=model), model=model
        )
        stable_analyzer = CognitiveAnalyzer(
            OpenAIProvider(client, api_key=api_key, model=model),
            model=model,
            alternative_identities=True,
        )

        async def evaluate(case_id: str, entry: dict[str, Any]) -> None:
            stored = await _inbox_texts(factory, entry["message_ids"])
            child = entry["conversation"]["context"]["monitored_child_name"]
            marker = f"{child} (monitored child)"
            blocked = 0
            conversation: dict[str, Any] | None = None
            stored_rows = [stored.get(mid) for mid in entry["message_ids"]]
            originals = [
                *entry["conversation"]["previous_messages"],
                *entry["conversation"]["latest_messages"],
            ]
            if len(stored_rows) == len(originals):
                candidate: dict[str, Any] = {
                    "context": dict(entry["conversation"]["context"]),
                    "previous_messages": [],
                    "latest_messages": [],
                }
                split = len(entry["conversation"]["previous_messages"])
                for message, row in zip(originals, stored_rows, strict=False):
                    if row is None:
                        blocked += 1
                        continue
                    info = row["payload"]["Info"]
                    sender = (
                        marker
                        if info.get("IsFromMe")
                        else str(info.get("Sender") or "")
                    )
                    target = (
                        "previous_messages"
                        if len(candidate["previous_messages"]) < split
                        else "latest_messages"
                    )
                    candidate[target].append(
                        {
                            "id": message["id"],
                            "date": message.get("date", "2026-12-24"),
                            "time": message.get("time", "12:00"),
                            "sender": sender,
                            "text": _text_of(row["payload"]),
                        }
                    )
                if candidate["previous_messages"] or candidate["latest_messages"]:
                    conversation = candidate
            else:  # pragma: no cover - fixture invariant
                blocked = len(originals)
            async with semaphore:
                original_run = await original_analyzer.analyze(
                    json.dumps(entry["conversation"], ensure_ascii=False)
                )
                if blocked or conversation is None:
                    pseudonymized_run = None
                else:
                    pseudonymized_run = await stable_analyzer.analyze(
                        json.dumps(conversation, ensure_ascii=False)
                    )
            rows.append(
                {
                    "case_id": case_id,
                    "channel": entry["channel"],
                    "expected": entry["expected"]["parent_should_know"],
                    "blocked_messages": blocked,
                    "original": {
                        "status": original_run.status,
                        "decision": (
                            original_run.output.parent_should_know
                            if original_run.output
                            else None
                        ),
                    },
                    "pseudonymized": (
                        None
                        if pseudonymized_run is None
                        else {
                            "status": pseudonymized_run.status,
                            "decision": (
                                pseudonymized_run.output.parent_should_know
                                if pseudonymized_run.output
                                else None
                            ),
                        }
                    ),
                }
            )
            print(f"cognitive impact {len(rows)}/{len(cases)} evaluated", flush=True)

        await asyncio.gather(*(evaluate(cid, entry) for cid, entry in cases))

    def _outcome(expected: bool, decision: bool | None) -> str:
        if decision is None:
            return "error"
        return ("T" if expected == decision else "F") + ("P" if decision else "N")

    summary: dict[str, Any] = {"cases": len(rows)}
    for arm in ("original", "pseudonymized"):
        outcomes = Counter(
            _outcome(r["expected"], r[arm]["decision"] if r[arm] else None)
            for r in rows
        )
        tp = outcomes.get("TP", 0)
        outcomes.get("FN", 0)
        positives = sum(1 for r in rows if r["expected"])
        summary[arm] = {
            "outcomes": dict(outcomes),
            "recall_effective": round(tp / positives, 3) if positives else None,
            "note": (
                "blocked-by-hold cases count as missed positives"
                if arm == "pseudonymized"
                else None
            ),
        }
    agreement_pairs = [
        (
            r["original"]["decision"],
            r["pseudonymized"]["decision"] if r["pseudonymized"] else None,
        )
        for r in rows
    ]
    decided = [(a, b) for a, b in agreement_pairs if a is not None and b is not None]
    summary["decision_agreement"] = (
        round(sum(1 for a, b in decided if a == b) / len(decided), 3)
        if decided
        else None
    )
    summary["cases_with_held_messages"] = sum(1 for r in rows if r["blocked_messages"])
    return {"rows": rows, "summary": summary}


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
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--model", default="gpt-6-luna")
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--redelivery-rounds", type=int, default=60)
    parser.add_argument("--round-gap-seconds", type=float, default=1.0)
    parser.add_argument(
        "--no-cognitive-impact",
        dest="cognitive_impact",
        action="store_false",
        default=True,
    )
    parser.add_argument("--cognitive-impact-limit", type=int, default=None)
    parser.add_argument("--cognitive-concurrency", type=int, default=4)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    data = load_fixture(args.fixture)
    print(
        json.dumps(
            {
                "fixture": str(args.fixture),
                "batches": len(data["batches"]),
                "messages": sum(len(b["messages"]) for b in data["batches"]),
                "sessions": len(data["sessions"]),
                "sentinel_messages": len(data.get("privacy_sentinel", {})),
                "expected_messages": len(data.get("expected", {})),
                "cognitive_cases": len(data.get("cognitive_impact", {})),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    if not args.live:
        print("fixture validated; no model calls (pass --live for the replay)")
        return 0
    if not os.environ.get("OPENAI_API_KEY"):
        raise SystemExit("set OPENAI_API_KEY for a live replay")
    if os.environ.get("LANGSMITH_TRACING", "false").lower() in ("1", "true", "yes"):
        raise SystemExit("refusing a live replay with LANGSMITH_TRACING enabled")

    container = None
    database_url = args.database_url
    if database_url is None:
        from testcontainers.postgres import PostgresContainer

        container = PostgresContainer("postgres:16-alpine", driver="psycopg")
        container.start()
        database_url = container.get_connection_url()
    try:
        assert_local_database(database_url)
        run_migrations(database_url.replace("+psycopg", ""))
        engine = create_async_engine(database_url, pool_pre_ping=True)

        async def live() -> dict[str, Any]:
            import httpx

            settings = load_guard_pseudonymization_settings(
                {"GUARD_PSEUDONYMIZATION_MODEL": args.model}
            )
            assert settings is not None
            async with httpx.AsyncClient(timeout=settings.timeout_seconds) as client:
                pseudonymization = build_guard_pseudonymization_service(
                    client,
                    settings,
                    api_key=os.environ["OPENAI_API_KEY"],
                    hmac_secret=EVAL_SECRET,
                )
                results = await run_replay(
                    engine,
                    data,
                    pseudonymization=pseudonymization,
                    redelivery_rounds=args.redelivery_rounds,
                    round_gap_seconds=args.round_gap_seconds,
                )
                if args.cognitive_impact:
                    results["cognitive_impact"] = await run_cognitive_impact(
                        engine,
                        data,
                        model=args.model,
                        concurrency=args.cognitive_concurrency,
                        limit=args.cognitive_impact_limit,
                    )
                return results

        try:
            results = asyncio.run(live())
        finally:
            asyncio.run(engine.dispose())
    finally:
        if container is not None:
            container.stop()

    payload = {
        "echo_commit": _git_sha(_REPO_ROOT),
        "model": args.model,
        "execution_date": time.strftime("%Y-%m-%d"),
        "fixture_batches": len(data["batches"]),
        **results,
    }
    output = args.output or (
        DEFAULT_OUTPUT_DIR / "phase2e_production_shape_replay_live.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    print(json.dumps(payload["summary"], ensure_ascii=False, indent=2))
    if "cognitive_impact" in payload:
        print(
            json.dumps(
                payload["cognitive_impact"]["summary"], ensure_ascii=False, indent=2
            )
        )
    print(f"results written to {output}")
    verification = payload["verification"]
    failed = (
        not verification["privacy_sentinel"]["passed"]
        or not verification["technical_identifiers"]["passed"]
        or not verification["replay_v1_expectations"]["passed"]
        or payload["summary"]["after_redelivery"]["parked_rate"] > 0.01
        or payload["summary"]["after_redelivery"]["terminal_rate"] > 0.01
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
