"""Real-agent end-to-end WAHA batch delivery tests (Phase 2E precondition).

Runs the ACTUAL UpCloud lab agent (``upcloud-waha-lab/exp/agent.py``,
subprocess) against the REAL Echo stable-pseudonymized ingestion stack:
a migrated testcontainer Postgres, the real orchestrator/registries, a
latency/failure-injecting pseudonymization provider, and the real HTTP
endpoint (``build_waha_router`` served by uvicorn on a loopback port).

This is the transport-level verification the Phase 2D report could not
do from Echo alone (the agent's HTTP timeout was recorded as UNKNOWN):
the worst realistic batch shapes are exercised through the agent's own
client behavior — HTTP timeout aborts, cycle-paced redelivery, the
local acked-state bookkeeping, delete-only-acked semantics — against
the endpoint's hold-or-commit contract.

Verified invariants (zero message loss, zero incorrect ACKs, zero
duplicate durable messages) under:

* a too-short agent HTTP timeout on a multi-chunk single-chat batch
  (the 30 s default vs the 90 s model timeout, scaled): delivery still
  completes through idempotent redelivery, at the cost of redundant
  model work;
* a raised agent timeout covering the batch-latency bound: one post,
  one ACK, zero redundant model calls;
* a per-chat provider outage inside a mixed batch (partial ACK — the
  agent retains exactly the unACKed rows and redelivers them after
  recovery).

The lab repository is NOT a dependency of Echo: the tests skip unless
the agent file is found (``WAHA_LAB_AGENT`` env var, or the standard
sibling checkout). CI therefore runs the rest of the suite unchanged.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.app.waha_routes import build_waha_router
from echo_v2.persistence.credential_cipher import IdentityCredentialCipher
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
from echo_v2.services.guard_pseudonymization import GuardPseudonymizationService
from echo_v2.services.waha_stable_ingestion import (
    WahaStableIngestionService,
    WahaStableIngestionSettings,
)

pytestmark = pytest.mark.asyncio

SECRET = parse_guard_identity_hmac_secret("7b" * 32)
TOKEN = "fleet-token-e2e"
SESSION = "e2e-agent-session"
CHAT = "120363098765432101@g.us"
CHILD = "מיקה"
NOW = datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: The message count of the worst realistic agent batch (the agent's
#: ``--batch-max`` default and the endpoint's ``max_messages``).
WORST_SHAPE_MESSAGES = 200

#: Pseudonymization chunk size (MAX_NEW_MESSAGES) — 200 messages in a
#: single chat means 5 sequential model calls.
EXPECTED_CHUNKS = 5


def _lab_agent_path() -> Path | None:
    """Locate the UpCloud lab agent (never a hard Echo dependency)."""
    override = os.environ.get("WAHA_LAB_AGENT")
    if override:
        path = Path(override)
        return path if path.is_file() else None
    home = Path.home()
    for candidate in (
        home / "dev" / "upcloud-waha-lab" / "exp" / "agent.py",
        _REPO_ROOT.parent / "upcloud-waha-lab" / "exp" / "agent.py",
        home / "dev_ai" / "upcloud-waha-lab" / "exp" / "agent.py",
    ):
        if candidate.is_file():
            return candidate
    return None


LAB_AGENT = _lab_agent_path()
requires_agent = pytest.mark.skipif(
    LAB_AGENT is None,
    reason=(
        "WAHA lab agent not found — set WAHA_LAB_AGENT to the "
        "upcloud-waha-lab exp/agent.py path to run the real-agent E2E tests"
    ),
)


@dataclass
class _Completion:
    decision: Any
    model: str
    input_tokens: int
    output_tokens: int


FAIL_MARKER = "צאטכושל"


class InjectedProvider:
    """A latency/failure-injecting stand-in for the pseudonymization
    model (empty plans — deterministic passthrough texts; the
    orchestrator, registries and HTTP path are fully real)."""

    def __init__(
        self,
        *,
        latency_seconds: float = 0.05,
        marker_failures: int = 1,
    ) -> None:
        self.latency_seconds = latency_seconds
        self.marker_failures = marker_failures
        self.calls = 0

    async def complete_structured(self, **kwargs: Any) -> _Completion:
        from guardmyteen_ai.identity_pseudonymizer import IdentityPlan
        from guardmyteen_ai.providers.openai import ProviderError

        self.calls += 1
        await asyncio.sleep(self.latency_seconds)
        if FAIL_MARKER in kwargs["data"] and self.marker_failures > 0:
            self.marker_failures -= 1
            raise ProviderError("synthetic per-chat outage")
        return _Completion(
            decision=IdentityPlan(mentions=[]),
            model="synthetic-e2e-model",
            input_tokens=100,
            output_tokens=10,
        )


def _envelope(body: str, *, chat: str = CHAT) -> str:
    return json.dumps(
        {
            "Info": {
                "Chat": chat,
                "IsFromMe": False,
                "IsGroup": True,
                "Sender": "9725011122233@lid",
                "PushName": "דנה",
            },
            "Message": {"conversation": body},
        },
        ensure_ascii=False,
    )


class _Users:
    def __init__(self, names: dict[str, str | None]) -> None:
        self._names = names

    async def get_user_info_by_id(self, user_id: str) -> tuple[str, str | None] | None:
        return ("+972500000000", self._names.get(user_id))


class _NoopWorkers:
    async def register(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover
        return None


def _build_app(
    session_factory: async_sessionmaker[AsyncSession],
    users: _Users,
    provider: InjectedProvider,
) -> FastAPI:
    service = WahaStableIngestionService(
        session_factory=session_factory,
        inbox=PostgresWahaEventInboxRepository(session_factory),
        failures=PostgresWahaIngestionFailureRepository(session_factory),
        connections=PostgresWhatsAppConnectionRepository(
            session_factory, IdentityCredentialCipher()
        ),
        messages=PostgresMessageRepository(session_factory),
        users=users,
        identity_registry=GuardParticipantIdentityRegistry(
            PostgresGuardParticipantIdentityRepository(session_factory),
            hmac_secret=SECRET,
        ),
        pseudonymization=GuardPseudonymizationService(
            provider,
            model="synthetic-e2e-model",
            hmac_secret=SECRET,
            timeout_seconds=30.0,
        ),
        hmac_secret=SECRET,
        # A short backoff so redelivery after an injected outage is
        # testable in seconds (production default: 60 s).
        settings=WahaStableIngestionSettings(
            max_attempts=5, backoff_base_seconds=1, stale_retries=3
        ),
    )
    app = FastAPI()
    app.include_router(
        build_waha_router(
            inbox=PostgresWahaEventInboxRepository(session_factory),  # type: ignore[arg-type]
            workers=_NoopWorkers(),  # type: ignore[arg-type]
            token=TOKEN,
            stable_ingestion=service,  # type: ignore[arg-type]
        )
    )
    return app


async def _seed_child(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[str, _Users]:
    user_id = uuid.uuid4()
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO users (id, phone_number, first_name) VALUES (:id, :p, :n)"
            ),
            {"id": user_id, "p": "+972509876543", "n": CHILD},
        )
        await session.commit()
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO whatsapp_connections"
                " (user_id, provider, provider_connection_id, credentials,"
                "  webhook_token_hash, connection_status)"
                " VALUES (:u, 'waha', :s, 'x'::bytea, 'h'::bytea, 'connected')"
            ),
            {"u": str(user_id), "s": SESSION},
        )
        await session.commit()
    return str(user_id), _Users({str(user_id): CHILD})


async def _inbox_totals(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[int, int]:
    """(row count, distinct (session, message_id) count)."""
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT count(*) AS total, count(DISTINCT"
                        " (session, message_id)) AS distinct_keys"
                        " FROM waha_event_inbox"
                    )
                )
            )
            .mappings()
            .one()
        )
    return rows["total"], rows["distinct_keys"]


class _AgentHarness:
    """The real lab agent as a subprocess, driving one gows session DB."""

    def __init__(
        self,
        *,
        app: FastAPI,
        workdir: Path,
        messages: list[tuple[str, str]],
        http_timeout: float,
    ) -> None:
        import uvicorn

        self.workdir = workdir
        self.messages = messages
        self.http_timeout = http_timeout
        config = uvicorn.Config(
            app, host="127.0.0.1", port=0, log_level="warning", lifespan="off"
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(200):
            if self.server.started:
                break
            time.sleep(0.05)
        assert self.server.started, "uvicorn failed to start"
        sockets = list(self.server.servers[0].sockets) if self.server.servers else []
        self.port = sockets[0].getsockname()[1] if sockets else 0
        assert self.port, "no bound port"
        self.agent: subprocess.Popen[str] | None = None

    def _make_gows_db(self) -> Path:
        session_dir = self.workdir / "sessions" / SESSION
        session_dir.mkdir(parents=True, exist_ok=True)
        db_path = session_dir / "gows.db"
        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "CREATE TABLE gows_messages ("
                " id TEXT PRIMARY KEY, jid TEXT, timestamp TEXT,"
                " from_me INTEGER, is_real INTEGER, data TEXT)"
            )
            con.executemany(
                "INSERT INTO gows_messages VALUES (?,?,?,?,?,?)",
                [
                    (
                        mid,
                        CHAT,
                        (NOW + timedelta(minutes=i + 1)).isoformat(),
                        0,
                        0,
                        envelope,
                    )
                    for i, (mid, envelope) in enumerate(self.messages)
                ],
            )
            con.commit()
        finally:
            con.close()
        return db_path

    def start(self) -> None:
        assert LAB_AGENT is not None
        gows_db = self._make_gows_db()
        self.agent = subprocess.Popen(
            [
                sys.executable,
                str(LAB_AGENT),
                "--echo-url",
                f"http://127.0.0.1:{self.port}/internal/waha/batch",
                "--no-management",
                "--sessions-glob",
                str(gows_db),
                "--state",
                str(self.workdir / "state.db"),
                "--log",
                str(self.workdir / "agent.jsonl"),
                "--interval",
                "0.3",
                "--http-timeout",
                str(self.http_timeout),
                "--batch-max",
                str(WORST_SHAPE_MESSAGES),
            ],
            env={**os.environ, "ECHO_AGENT_TOKEN": TOKEN},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    async def stop(self) -> None:
        assert self.agent is not None
        self.agent.send_signal(signal.SIGTERM)
        try:
            await asyncio.wait_for(asyncio.to_thread(self.agent.wait), timeout=10)
        except TimeoutError:
            self.agent.kill()
            await asyncio.wait_for(asyncio.to_thread(self.agent.wait), timeout=10)
        self.server.should_exit = True
        self.thread.join(timeout=10)

    def _tail(self, lines: int = 10) -> str:
        log = self.workdir / "agent.jsonl"
        if not log.exists():
            return "(no agent log)"
        return "\n".join(log.read_text(encoding="utf-8").splitlines()[-lines:])

    async def gows_rows(self) -> int:
        return await asyncio.to_thread(self._gows_rows_sync)

    def _gows_rows_sync(self) -> int:
        db_path = self.workdir / "sessions" / SESSION / "gows.db"
        if not db_path.exists():
            return 0
        con = sqlite3.connect(db_path)
        try:
            return con.execute("SELECT count(*) FROM gows_messages").fetchone()[0]
        finally:
            con.close()

    def state_acked(self) -> set[tuple[str, str, str]]:
        if not (self.workdir / "state.db").exists():
            return set()
        con = sqlite3.connect(self.workdir / "state.db")
        try:
            return {
                (session, mid, sha)
                for session, mid, sha in con.execute(
                    "SELECT session, id, sha256 FROM acked"
                )
            }
        except sqlite3.OperationalError:
            return set()
        finally:
            con.close()

    async def wait_until(
        self,
        predicate: Callable[[], Awaitable[bool]],
        *,
        timeout: float,
        description: str,
    ) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if await predicate():
                return
            assert self.agent is not None and self.agent.poll() is None, (
                f"agent exited early while waiting for: {description}\n{self._tail()}"
            )
            await asyncio.sleep(0.2)
        raise AssertionError(f"timed out waiting for: {description}\n{self._tail()}")


@pytest_asyncio.fixture
async def seeded(session_factory, clean_db) -> tuple[async_sessionmaker, _Users]:
    _child_id, users = await _seed_child(session_factory)
    return session_factory, users


@requires_agent
async def test_agent_e2e_short_timeout_still_delivers_without_loss(
    seeded, tmp_path
) -> None:
    """The Phase 2E-relevant failure mode, at a scaled size: the agent's
    HTTP timeout is SHORTER than the batch's end-to-end latency (the
    30 s default vs a multi-chunk batch under a slow model — here 200
    messages = 5 sequential chunks at 0.3 s each, timeout 0.5 s). The
    agent aborts and redelivers; through the endpoint's idempotent
    hold-or-commit contract every message is still durably ingested
    exactly once, ACKs are only ever returned for committed triples,
    and the agent deletes exactly the ACKed rows — but at the
    documented cost of redundant model work."""
    session_factory, users = seeded
    provider = InjectedProvider(latency_seconds=0.3)
    app = _build_app(session_factory, users, provider)
    messages = [(f"E2E-S-{i:03d}", _envelope(f"הודעה מספר {i}")) for i in range(1, 201)]
    harness = _AgentHarness(
        app=app, workdir=tmp_path, messages=messages, http_timeout=0.5
    )
    harness.start()
    try:

        async def delivered() -> bool:
            total, distinct = await _inbox_totals(session_factory)
            return total == WORST_SHAPE_MESSAGES and distinct == total

        async def gows_empty() -> bool:
            return await harness.gows_rows() == 0

        await harness.wait_until(
            delivered, timeout=120, description="all 200 messages ingested once"
        )
        await harness.wait_until(
            gows_empty, timeout=30, description="agent deleted the acked gows rows"
        )
        total, distinct = await _inbox_totals(session_factory)
        assert (total, distinct) == (WORST_SHAPE_MESSAGES, WORST_SHAPE_MESSAGES)
        # Redundant model work happened: the aborted posts re-ran the
        # chunk (the documented cost of a too-short client timeout).
        assert provider.calls > EXPECTED_CHUNKS, provider.calls
    finally:
        await harness.stop()
    # The agent's recorded acked set matches the durable inbox exactly.
    acked = harness.state_acked()
    assert len(acked) == WORST_SHAPE_MESSAGES
    assert {mid for _s, mid, _h in acked} == {mid for mid, _ in messages}


@requires_agent
async def test_agent_e2e_raised_timeout_single_post_zero_redundancy(
    seeded, tmp_path
) -> None:
    """With the agent timeout raised past the batch-latency bound, the
    SAME worst-shape batch is one POST, one ACK, zero redundant model
    calls, zero message loss."""
    session_factory, users = seeded
    provider = InjectedProvider(latency_seconds=0.3)
    app = _build_app(session_factory, users, provider)
    messages = [(f"E2E-L-{i:03d}", _envelope(f"הודעה מספר {i}")) for i in range(1, 201)]
    harness = _AgentHarness(
        app=app, workdir=tmp_path, messages=messages, http_timeout=30.0
    )
    harness.start()
    try:

        async def delivered() -> bool:
            total, distinct = await _inbox_totals(session_factory)
            return total == WORST_SHAPE_MESSAGES and distinct == total

        await harness.wait_until(
            delivered, timeout=60, description="all 200 messages ingested once"
        )
        total, distinct = await _inbox_totals(session_factory)
        assert (total, distinct) == (WORST_SHAPE_MESSAGES, WORST_SHAPE_MESSAGES)
        # One pass: exactly the chunk count, no abort-driven re-runs.
        assert provider.calls == EXPECTED_CHUNKS, provider.calls
    finally:
        await harness.stop()
    assert len(harness.state_acked()) == WORST_SHAPE_MESSAGES


@requires_agent
async def test_agent_e2e_extreme_multichat_within_raised_timeout(
    seeded, tmp_path
) -> None:
    """The EXTREME MULTI-CHAT shape (the production reconnect-backfill:
    36 chats in one batch, the worst measured production shape) under
    the raised timeout. The chats' chunk chains fan out concurrently,
    bounded by the pseudonymization semaphore (4): one POST, one chunk
    call per chat, zero redundancy, zero loss. Scaled latency (0.3 s
    per chunk): the real-model wall times for this shape were measured
    at 91–115 s in the production-shape replay (91.4–114.7 s for
    22–36-chat batches) — well inside the deployed 480 s timeout. The
    theoretical all-chunks-at-deadline bound (36 calls / 4 concurrent ×
    90 s = 810 s) EXCEEDS the 480 s default: that pathological batch
    aborts client-side, which is SAFE (retained rows, idempotent
    redelivery) at the documented cost of redundant model work — see
    the Phase 2E report's timeout-bound analysis."""
    session_factory, users = seeded
    provider = InjectedProvider(latency_seconds=0.3)
    app = _build_app(session_factory, users, provider)
    messages: list[tuple[str, str]] = []
    for chat_index in range(1, 37):
        chat = f"12036300000000{chat_index:03d}@g.us"
        for i in range(1, 7):
            messages.append(
                (f"E2E-M-{chat_index:02d}-{i:02d}", _envelope(f"הודעה {i}", chat=chat))
            )
    harness = _AgentHarness(
        app=app, workdir=tmp_path, messages=messages, http_timeout=30.0
    )
    harness.start()
    try:

        async def delivered() -> bool:
            total, distinct = await _inbox_totals(session_factory)
            return total == 216 and distinct == total

        await harness.wait_until(
            delivered,
            timeout=120,
            description="all 216 multi-chat messages ingested once",
        )
        total, distinct = await _inbox_totals(session_factory)
        assert (total, distinct) == (216, 216)
        # One chunk call per chat, with the documented bounded CAS
        # stale-retry cost (a concurrent same-chat commit reloads state
        # and re-runs the model call) — but NO abort-driven re-runs:
        # the batch completed well inside the raised timeout.
        assert 36 <= provider.calls <= 40, provider.calls

        async def gows_empty() -> bool:
            return await harness.gows_rows() == 0

        await harness.wait_until(
            gows_empty, timeout=30, description="agent deleted the acked gows rows"
        )
    finally:
        await harness.stop()
    assert len(harness.state_acked()) == 216


@requires_agent
async def test_agent_e2e_outage_then_recovery_no_loss(seeded, tmp_path) -> None:
    """A per-chat provider outage inside a mixed-chat batch: the
    healthy chat commits (partial ACK — the agent deletes exactly its
    rows), the failing chat's rows are retained by the agent and
    redelivered after recovery once the failure-record gate elapses
    (1 s backoff here). Zero loss, zero wrong ACKs, zero duplicates."""
    session_factory, users = seeded
    provider = InjectedProvider(latency_seconds=0.05)
    app = _build_app(session_factory, users, provider)
    other_chat = "120363098765432109@g.us"
    healthy = [(f"E2E-O-{i:03d}", _envelope(f"הודעה תקינה {i}")) for i in range(1, 6)]
    failing = [
        (f"E2E-F-{i:03d}", _envelope(f"הודעה {FAIL_MARKER} {i}", chat=other_chat))
        for i in range(1, 4)
    ]
    harness = _AgentHarness(
        app=app,
        workdir=tmp_path,
        messages=healthy + failing,
        http_timeout=30.0,
    )
    harness.start()
    try:

        async def healthy_delivered() -> bool:
            total, _distinct = await _inbox_totals(session_factory)
            return total == len(healthy)

        async def all_delivered() -> bool:
            total, distinct = await _inbox_totals(session_factory)
            return total == len(healthy) + len(failing) and distinct == total

        await harness.wait_until(
            healthy_delivered,
            timeout=60,
            description="the healthy chat's messages committed",
        )
        total, _distinct = await _inbox_totals(session_factory)
        assert total == len(healthy)
        async with session_factory() as session:
            failures = (
                await session.execute(
                    text(
                        "SELECT message_id, attempts FROM waha_ingestion_failures"
                        " ORDER BY message_id"
                    )
                )
            ).fetchall()
        assert sorted(row[0] for row in failures) == [
            f"E2E-F-{i:03d}" for i in range(1, 4)
        ]
        assert all(1 <= row[1] <= 5 for row in failures)

        # The failure gate elapses (1 s backoff) and the provider heals
        # after its first failure — the agent's redeliveries commit the
        # failing chat without any operator action.
        await harness.wait_until(
            all_delivered,
            timeout=60,
            description="the failing chat redelivered and committed after recovery",
        )
        total, distinct = await _inbox_totals(session_factory)
        assert (total, distinct) == (len(healthy) + len(failing),) * 2
    finally:
        await harness.stop()
    acked = harness.state_acked()
    assert len(acked) == len(healthy) + len(failing)


# ---------------------------------------------------------------------------
# Per-message terminal-reject contract with the REAL agent (agent 1.2):
# a terminal rejection parks the message (no infinite retry), and a
# seeded terminal record for a legacy-group message — the exact
# production state of the 2026-12-25 incident — self-heals.
# ---------------------------------------------------------------------------

#: A synthetic legacy-format group chat: the id shape of the
#: production incident (creator phone + "-" + creation timestamp),
#: with synthetic digits.
LEGACY_GROUP_CHAT = "972509876543-1357924680@g.us"


def _agent_parked(workdir: Path) -> list[tuple[str, str, str]]:
    """The agent's parked rows; [] before the state DB exists."""
    if not (workdir / "state.db").exists():
        return []
    con = sqlite3.connect(workdir / "state.db")
    try:
        return [
            (session, mid, reason)
            for session, mid, reason in con.execute(
                "SELECT session, id, reason FROM parked"
            )
        ]
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


async def _failure_attempts(
    session_factory: async_sessionmaker[AsyncSession],
    message_id: str,
) -> int | None:
    async with session_factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT attempts FROM waha_ingestion_failures"
                    " WHERE session = :s AND message_id = :m"
                ),
                {"s": SESSION, "m": message_id},
            )
        ).scalar_one_or_none()
    return row


@requires_agent
async def test_agent_e2e_terminal_rejection_parks_and_others_flow(
    seeded, tmp_path
) -> None:
    """A permanently rejected message (unsupported chat identity, 5th
    attempt) is parked by the agent — kept in gows_messages, never
    ACKed, never re-sent — while an unrelated message in the same
    batch is delivered. The pre-1.2 behavior retried forever (the
    production gaddy-test incident: 356+ consecutive failed cycles)."""
    session_factory, users = seeded
    provider = InjectedProvider()
    app = _build_app(session_factory, users, provider)
    bad_env = _envelope("עדכון סטטוס", chat="status@broadcast")
    good_env = _envelope("שלום")
    harness = _AgentHarness(
        app=app,
        workdir=tmp_path,
        messages=[("e2e-bad", bad_env), ("e2e-good", good_env)],
        http_timeout=30.0,
    )
    # four prior attempts: the agent's first delivery is the 5th, so
    # the record turns terminal in ONE POST (fast test, same contract)
    repo = PostgresWahaIngestionFailureRepository(session_factory)
    for _ in range(4):
        await repo.record_failure(
            session=SESSION,
            message_id="e2e-bad",
            sha256=hashlib.sha256(bad_env.encode("utf-8")).hexdigest(),
            failure_code="chat_identity_invalid",
            batch_id="seeded",
            max_attempts=5,
            backoff_base_seconds=0,
        )
    harness.start()
    try:
        await harness.wait_until(
            lambda: asyncio.to_thread(_agent_parked, tmp_path),
            timeout=60,
            description="terminal rejection parked by the agent",
        )
        parked = _agent_parked(tmp_path)
        assert parked == [(SESSION, "e2e-bad", "echo-terminal:chat_identity_invalid")]
        # the unrelated message is delivered while the bad one parks
        good_triple = (
            SESSION,
            "e2e-good",
            hashlib.sha256(good_env.encode("utf-8")).hexdigest(),
        )

        async def _good_acked() -> bool:
            return await asyncio.to_thread(harness.state_acked) == {good_triple}

        await harness.wait_until(
            _good_acked,
            timeout=60,
            description="unrelated message acked",
        )
        assert await harness.gows_rows() == 1, (
            "the parked row must stay in gows_messages (never deleted)"
        )
        # the parked message is never re-sent: the record's attempts
        # stay at the terminal value across later cycles
        await asyncio.sleep(2)
        assert await _failure_attempts(session_factory, "e2e-bad") == 5
        assert _agent_parked(tmp_path) == parked
    finally:
        await harness.stop()


@requires_agent
async def test_agent_e2e_seeded_terminal_record_self_heals(seeded, tmp_path) -> None:
    """The production incident, end to end: a TERMINAL
    chat_identity_invalid record written by the previous canonicalizer
    for a legacy-group message (a deployed worker's session,
    2026-12-25). With the canonicalizer fixed, the agent's
    next redelivery self-heals — the record is cleared, the message
    ingests through the normal pseudonymization pipeline and is ACKed
    (no operator database surgery, no parked residue)."""
    session_factory, users = seeded
    provider = InjectedProvider()
    app = _build_app(session_factory, users, provider)
    legacy_env = _envelope("שלום מהקהילה", chat=LEGACY_GROUP_CHAT)
    harness = _AgentHarness(
        app=app,
        workdir=tmp_path,
        messages=[("e2e-legacy", legacy_env)],
        http_timeout=30.0,
    )
    repo = PostgresWahaIngestionFailureRepository(session_factory)
    for _ in range(3):
        await repo.record_failure(
            session=SESSION,
            message_id="e2e-legacy",
            sha256=hashlib.sha256(legacy_env.encode("utf-8")).hexdigest(),
            failure_code="chat_identity_invalid",
            batch_id="seeded",
            max_attempts=3,
            backoff_base_seconds=0,
        )
    harness.start()
    try:
        legacy_triple = (
            SESSION,
            "e2e-legacy",
            hashlib.sha256(legacy_env.encode("utf-8")).hexdigest(),
        )

        async def _legacy_acked() -> bool:
            return await asyncio.to_thread(harness.state_acked) == {legacy_triple}

        await harness.wait_until(
            _legacy_acked,
            timeout=60,
            description="legacy-group message acked after self-heal",
        )
        assert await harness.gows_rows() == 0
        assert await _failure_attempts(session_factory, "e2e-legacy") is None, (
            "the stale terminal record must be cleared"
        )
        assert _agent_parked(tmp_path) == [], "nothing parks when it heals"
        async with session_factory() as session:
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT chat_jid FROM waha_event_inbox"
                            " WHERE message_id = 'e2e-legacy'"
                        )
                    )
                )
                .mappings()
                .one()
            )
        assert row["chat_jid"].endswith("@g.us")
        assert LEGACY_GROUP_CHAT not in row["chat_jid"]
    finally:
        await harness.stop()
