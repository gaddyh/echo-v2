"""Live WAHA identity-batch replay through the REAL Phase 2C stack.

Phase 2D.2/2D.1: replays the production-derived (scrubbed, local-only)
``waha-identity-replay-v1`` fixture through the actual stable-mode
ingestion path — real PostgreSQL (migrated), the real Phase 2A/2B
registries and services, the real batch orchestrator and the REAL
pseudonymization model — validating the fixture's expected per-message
sender labels and transformed texts, stable identities across batches
and days, and resend idempotency.

The fixture lives in the local guardmyteen repository
(``datasets/private/waha_identity_replay_v1.json`` — production-derived,
scrubbed, never committed to Echo, never uploaded). This runner is the
Echo-side equivalent of the validated guardmyteen experiment, through
the production ingestion code instead of the experiment harness.

Unified-namespace expectation adaptation (documented, explicit): the
fixture was authored against the pre-unification runtime (external
people held ``E`` labels). Under the unified P namespace a mentioned
external person draws the NEXT P label of the scope's shared sequence.
The runner applies the pinned adaptation table below (verified against
the deterministic registry sequence during the 2026-12-23 Phase 2D
run) instead of silently reinterpreting expectations.

Script safety class: EXTERNAL API COSTS with ``--live`` (model calls) +
LOCAL DATABASE MUTATION. By default the replay spins up a THROWAWAY
testcontainer Postgres (isolated and ephemeral — nothing outside it is
touched); pass ``--database-url`` to use a specific LOCAL scratch
database instead. NEVER point it at production.

Usage:
    .venv/bin/python scripts/replay_waha_identity_batches_live.py \\
        --fixture /path/to/guardmyteen_ai/datasets/private/waha_identity_replay_v1.json
    .venv/bin/python scripts/replay_waha_identity_batches_live.py ... --live \\
        --model gpt-6-luna
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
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
from echo_v2.persistence.db import run_migrations
from echo_v2.persistence.postgres_chat import (
    PostgresMessageRepository,
)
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
    GuardPseudonymizationService,
    build_guard_pseudonymization_service,
    load_guard_pseudonymization_settings,
)
from echo_v2.services.waha_stable_ingestion import (
    WahaStableIngestionService,
    WahaStableIngestionSettings,
)

DEFAULT_OUTPUT_DIR = _REPO_ROOT / "tests" / "evaluation" / "results"

#: The evaluation-only HMAC secret (never a real secret; the scratch
#: database is recreated per run).
EVAL_SECRET = parse_guard_identity_hmac_secret("3d" * 32)

#: Unified-namespace adaptation: the fixture's pre-unification ``E1``
#: expectation for the external person תמר in session-a's group scope
#: becomes the scope's next shared-sequence label (verified during the
#: 2026-12-23 Phase 2D live run against the deterministic registry).
E_LABEL_ADAPTATIONS: dict[str, dict[str, str]] = {
    "stress-05": {"E1": "P5"},
    "stress-06": {"E1": "P5"},
    "stress-07": {"E1": "P5"},
}


class _Users:
    """ChildNameResolver stand-in backed by the inserted users rows."""

    def __init__(self, names: dict[str, str | None]) -> None:
        self._names = names

    async def get_user_info_by_id(self, user_id: str) -> tuple[str, str | None] | None:
        if user_id in self._names:
            return ("+972500000000", self._names[user_id])
        return None


def load_fixture(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("version") != "waha-identity-replay-v1":
        raise SystemExit(f"unsupported fixture version: {data.get('version')!r}")
    messages = [m for b in data["batches"] for m in b["messages"]]
    if len({m["id"] for m in messages}) != len(messages):
        raise SystemExit("duplicate message ids in fixture")
    expected = data["expected"]
    unknown = sorted({m["id"] for m in messages} - set(expected))
    if unknown:
        raise SystemExit(f"messages without expectations: {unknown[:5]}")
    for message_id, row in expected.items():
        if not isinstance(row.get("sender"), str) or not isinstance(
            row.get("text"), str
        ):
            raise SystemExit(f"invalid expectation for {message_id}")
    return data


def _adapted_expectation(message_id: str, row: dict[str, Any]) -> dict[str, Any]:
    adapted = dict(row)
    for old, new in E_LABEL_ADAPTATIONS.get(message_id, {}).items():
        adapted["text"] = adapted["text"].replace(old, new)
    return adapted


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


async def _prepare_database(
    engine: Any, data: dict[str, Any]
) -> tuple[async_sessionmaker[AsyncSession], dict[str, str], _Users]:
    """Create the scratch children + WAHA connections (local database)."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    sessions = data["sessions"]
    child_ids: dict[str, str] = {}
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
    for session_name, info in sessions.items():
        user_id = uuid.uuid4()
        async with factory() as session:
            await session.execute(
                text(
                    "INSERT INTO users (id, phone_number, first_name)"
                    " VALUES (:id, :p, :n)"
                ),
                {
                    "id": user_id,
                    "p": f"+9725{user_id.int % 10_000_000:08d}",
                    "n": info["child_name"],
                },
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
        child_ids[session_name] = str(user_id)
        names[str(user_id)] = info["child_name"]
    return factory, child_ids, _Users(names)


def _build_service(
    factory: async_sessionmaker[AsyncSession],
    users: _Users,
    pseudonymization: GuardPseudonymizationService,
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
        settings=WahaStableIngestionSettings(),
    )


async def run_replay(
    engine: Any,
    data: dict[str, Any],
    *,
    pseudonymization: GuardPseudonymizationService,
) -> dict[str, Any]:
    factory, _child_ids, users = await _prepare_database(engine, data)
    service = _build_service(factory, users, pseudonymization)

    rows: list[dict[str, Any]] = []
    total_messages = sum(len(b["messages"]) for b in data["batches"])
    evaluated = 0
    for batch in data["batches"]:
        raw_messages = batch["messages"]
        messages = [_inbox_message(m) for m in raw_messages]
        started = time.monotonic()
        outcome = await service.ingest_batch(batch["batch_id"], messages)
        elapsed_ms = (time.monotonic() - started) * 1000
        stored = await _stored_rows(factory, [m["id"] for m in raw_messages])
        for raw in batch["messages"]:
            evaluated += 1
            expected = _adapted_expectation(raw["id"], data["expected"][raw["id"]])
            row = stored.get(raw["id"])
            record: dict[str, Any] = {
                "message_id": raw["id"],
                "batch_id": batch["batch_id"],
                "session": raw["session"],
            }
            if row is None:
                record.update(
                    {
                        "passed": False,
                        "outcome": "not_persisted",
                        "held": True,
                    }
                )
            else:
                payload = json.loads(row["data"])
                info = payload["Info"]
                actual_text = _text_of(payload)
                # The sanitized payload stores the child's OWN envelope
                # identity on outbound (the child is preserved, never a
                # P label); the "<name> (monitored child)" form is the
                # downstream analyzer representation, so a child-marker
                # expectation is scored directionally.
                child_expected = "(monitored child)" in expected["sender"]
                if child_expected:
                    sender_ok = bool(info.get("IsFromMe")) and not _P_LABEL.fullmatch(
                        str(info.get("Sender") or "")
                    )
                else:
                    sender_ok = info.get("Sender") == expected["sender"]
                record.update(
                    {
                        "passed": sender_ok and actual_text == expected["text"],
                        "sender_match": sender_ok,
                        "text_match": actual_text == expected["text"],
                        "held": False,
                    }
                )
            rows.append(record)
        print(
            f"{evaluated}/{total_messages} batch={batch['batch_id']} "
            f"persisted={len(outcome.persisted)} duplicates={len(outcome.duplicates)} "
            f"held={len(outcome.held)} model_calls={outcome.model_calls} "
            f"latency_ms={elapsed_ms:.0f}",
            flush=True,
        )
    passed = sum(1 for row in rows if row["passed"])
    return {
        "rows": rows,
        "summary": {
            "messages": len(rows),
            "passed": passed,
            "failed": len(rows) - passed,
            "held": sum(1 for row in rows if row.get("held")),
            "sender_mismatches": sum(
                1 for row in rows if row.get("sender_match") is False
            ),
            "text_mismatches": sum(1 for row in rows if row.get("text_match") is False),
        },
    }


_P_LABEL = __import__("re").compile(r"P[1-9][0-9]{0,3}")


def _text_of(payload: dict[str, Any]) -> str:
    message = payload.get("Message") or {}
    if "conversation" in message:
        return message["conversation"]
    for key in ("imageMessage", "audioMessage", "videoMessage", "documentMessage"):
        if key in message and "caption" in message[key]:
            return message[key]["caption"]
    return ""


async def _stored_rows(
    factory: async_sessionmaker[AsyncSession], message_ids: list[str]
) -> dict[str, dict[str, Any]]:
    async with factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT message_id, data FROM waha_event_inbox"
                        " WHERE message_id = ANY(:ids)"
                    ),
                    {"ids": message_ids},
                )
            )
            .mappings()
            .all()
        )
        return {row["message_id"]: dict(row) for row in rows}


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


def _run(database_url: str, data: dict[str, Any], model: str) -> dict[str, Any]:
    sync_url = database_url.replace("+psycopg", "")
    # Neutralize DATABASE_URL while migrating: alembic's env.py reads it
    # at runtime and would otherwise override the scratch URL with an
    # external database from the environment (the documented env.py
    # behavior — the persistence conftest applies the same workaround).
    saved_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = ""
    try:
        run_migrations(sync_url)
    finally:
        if saved_url is not None:
            os.environ["DATABASE_URL"] = saved_url
        else:
            os.environ.pop("DATABASE_URL", None)
    engine = create_async_engine(database_url, pool_pre_ping=True)

    async def live() -> dict[str, Any]:
        import httpx

        api_key = os.environ["OPENAI_API_KEY"]
        settings = load_guard_pseudonymization_settings(
            {"GUARD_PSEUDONYMIZATION_MODEL": model}
        )
        assert settings is not None
        async with httpx.AsyncClient(timeout=settings.timeout_seconds) as client:
            pseudonymization = build_guard_pseudonymization_service(
                client, settings, api_key=api_key, hmac_secret=EVAL_SECRET
            )
            return await run_replay(engine, data, pseudonymization=pseudonymization)

    try:
        return asyncio.run(live())
    finally:
        asyncio.run(engine.dispose())


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--fixture",
        type=Path,
        required=True,
        help="waha-identity-replay-v1 fixture path",
    )
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--model", default="gpt-6-luna")
    parser.add_argument(
        "--database-url",
        default=None,
        help="LOCAL scratch database (never production); default: throwaway testcontainer",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    data = load_fixture(args.fixture)
    print(
        json.dumps(
            {
                "fixture": str(args.fixture),
                "batches": len(data["batches"]),
                "messages": sum(len(b["messages"]) for b in data["batches"]),
                "sessions": sorted(data["sessions"]),
                "e_label_adaptations": E_LABEL_ADAPTATIONS,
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
        results = _run(database_url, data, args.model)
    finally:
        if container is not None:
            container.stop()

    payload = {
        "echo_commit": _git_sha(_REPO_ROOT),
        "model": args.model,
        "execution_date": time.strftime("%Y-%m-%d"),
        **results,
    }
    output = args.output or (
        DEFAULT_OUTPUT_DIR / "phase2d_waha_identity_replay_live.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    print(json.dumps(payload["summary"], ensure_ascii=False, indent=2))
    print(f"results written to {output}")
    return 1 if results["summary"]["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
