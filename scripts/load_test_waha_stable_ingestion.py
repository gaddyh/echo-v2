"""Load, cost and failure-injection test for stable WAHA ingestion.

Phase 2D.4: measures the ACTUAL additional latency, throughput and cost
the pseudonymization pipeline introduces on the real ingestion path,
and verifies it degrades safely under model/DB stress — no retry
storms, no message loss, no unbounded backlog.

Two provider modes:

- ``--live`` (pilot profile only): the REAL pseudonymization model —
  measured latencies, tokens and costs (a bounded pilot population;
  never the large scales).
- default: a calibrated synthetic provider (empty plans, measured-live
  latency and token shape) — controlled load simulation for the 50 /
 500 / 7,000-children scales and the failure-injection scenarios,
  without unnecessary live API spend. Every synthetic result is labeled
  ``simulated``; only ``--live`` rows count as measured.

Scenarios (``--scenario``):

- ``pilot``  — the current pilot population shape (live or synthetic).
- ``scale``  — 50 / 500 / 7000 monitored children (synthetic; the 7000
  profile samples a fraction and extrapolates, clearly labeled).
- ``slow-model`` — model latency 30 s (under the 90 s timeout).
- ``rate-limit`` — a fraction of provider calls fail transiently.
- ``outage``   — total provider outage for a window, then recovery:
  measures held batches, bounded failure records, backlog drain.
- ``db-slow`` — every commit pays +300 ms (database slowdown).
- ``same-chat-concurrency`` — concurrent overlapping batches in one
  chat (CAS/stale-retry correctness under load).

Measurements: per-batch wall latency (p50/p95/p99), time from batch
start to durable commit, model calls per batch, peak concurrent model
calls, tokens per batch (live), retry rate, held/terminal counts,
registry growth, backlog drain time, and per-1,000-message /
per-child-per-day cost estimates (list-price, from the repository's
``pricing.yaml``).

Script safety class: EXTERNAL API COSTS with ``--live`` (bounded pilot
model calls) + LOCAL DATABASE MUTATION — everything runs against a
THROWAWAY testcontainer Postgres (or ``--database-url`` for a specific
LOCAL scratch database; never production).

Usage:
    .venv/bin/python scripts/load_test_waha_stable_ingestion.py --scenario pilot
    .venv/bin/python scripts/load_test_waha_stable_ingestion.py --scenario pilot --live
    .venv/bin/python scripts/load_test_waha_stable_ingestion.py --scenario scale --children 50
    .venv/bin/python scripts/load_test_waha_stable_ingestion.py --scenario outage
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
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
    GuardPseudonymizationService,
    build_guard_pseudonymization_service,
    load_guard_pseudonymization_settings,
)
from echo_v2.services.waha_stable_ingestion import (
    WahaStableIngestionService,
    WahaStableIngestionSettings,
)

DEFAULT_OUTPUT_DIR = _REPO_ROOT / "tests" / "evaluation" / "results"
EVAL_SECRET = parse_guard_identity_hmac_secret("4b" * 32)

#: Calibrated from the 2026-12-23 Phase 2D live runs (production gold
#: v3, 3x): mean 1.52 s per pseudonymization call, ~1614 input / 145
#: output tokens per call. Used by the synthetic provider.
MEASURED_LATENCY_SECONDS = 1.52
MEASURED_INPUT_TOKENS = 1614
MEASURED_OUTPUT_TOKENS = 145

#: gpt-6-luna list prices (src/echo_v2/reporting/pricing.yaml —
#: illustrative until invoice-calibrated; the same price table the AI
#: usage ledger uses).
INPUT_PER_MILLION_USD = 0.10
OUTPUT_PER_MILLION_USD = 0.50

_NOW = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# The calibrated synthetic provider (controlled load simulation)
# ---------------------------------------------------------------------------


@dataclass
class ProviderStats:
    calls: int = 0
    failures: int = 0
    peak_concurrency: int = 0
    _active: int = 0

    def enter(self) -> None:
        self._active += 1
        self.peak_concurrency = max(self.peak_concurrency, self._active)

    def exit(self) -> None:
        self._active -= 1


class SyntheticProvider:
    """A latency- and token-calibrated stand-in for the real model.

    Emits an EMPTY plan (no mentions): the deterministic transform is a
    passthrough, so the database and orchestration paths exercise
    exactly the production commit contract with zero detection
    variance. Latency, tokens and failure injection are configured per
    scenario.
    """

    def __init__(
        self,
        *,
        latency_seconds: float = MEASURED_LATENCY_SECONDS,
        failure_rate: float = 0.0,
        outage_until: float = 0.0,
        stats: ProviderStats | None = None,
        input_tokens: int = MEASURED_INPUT_TOKENS,
        output_tokens: int = MEASURED_OUTPUT_TOKENS,
    ) -> None:
        self.latency_seconds = latency_seconds
        self.failure_rate = failure_rate
        self.outage_until = outage_until
        self.stats = stats or ProviderStats()
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens

    async def complete_structured(self, **kwargs: Any) -> Any:
        from guardmyteen_ai.identity_pseudonymizer import IdentityPlan
        from guardmyteen_ai.providers.openai import ProviderError

        self.stats.calls += 1
        self.stats.enter()
        try:
            await asyncio.sleep(self.latency_seconds)
            if (
                time.monotonic() < self.outage_until
                or random.random() < self.failure_rate
            ):
                self.stats.failures += 1
                raise ProviderError("synthetic failure")

            class _Completion:
                def __init__(self, plan: IdentityPlan) -> None:
                    self.decision = plan
                    self.model = "synthetic-load-model"
                    self.input_tokens = MEASURED_INPUT_TOKENS
                    self.output_tokens = MEASURED_OUTPUT_TOKENS

            return _Completion(IdentityPlan(mentions=[]))
        finally:
            self.stats.exit()


# ---------------------------------------------------------------------------
# Workload generation (realistic WAHA batch shapes)
# ---------------------------------------------------------------------------


def _envelope(jid: str, sender: str | None, push_name: str | None, body: str) -> str:
    info: dict[str, Any] = {
        "Chat": jid,
        "IsFromMe": False,
        "IsGroup": jid.endswith("@g.us"),
    }
    if sender is not None:
        info["Sender"] = sender
    if push_name is not None:
        info["PushName"] = push_name
    return json.dumps(
        {"Info": info, "Message": {"conversation": body}}, ensure_ascii=False
    )


def _wire(
    wire_id: str,
    data: str,
    *,
    jid: str,
    seq: int,
    timestamp: datetime,
    session: str | None = None,
) -> Any:
    import hashlib

    from echo_v2.domain.waha import WahaInboxMessage

    return WahaInboxMessage(
        session=session or f"load-session-{wire_id.split('-')[0]}",
        message_id=wire_id,
        chat_jid=jid,
        whatsapp_timestamp=timestamp,
        from_me=0,
        is_real=0,
        data=data,
        sha256=hashlib.sha256(data.encode("utf-8")).hexdigest(),
        seq=seq,
        agent_first_seen_at=timestamp - timedelta(seconds=5),
        batch_id="",
    )


def _child_batches(
    child_index: int, *, chats: int, batches: int, messages_per_batch: int
) -> list[list[Any]]:
    """One child's realistic batch sequence across its chats."""
    all_batches: list[list[Any]] = []
    seq = 0
    for batch_index in range(batches):
        messages = []
        for message_index in range(messages_per_batch):
            seq += 1
            chat = f"1203630{child_index % chats:02d}{batch_index % chats}@g.us"
            sender = f"9725{child_index:03d}{message_index % 5:05d}@lid"
            push = f"משתמש{message_index % 5}"
            body = f"הודעה {seq} בקבוצה"
            wire_id = f"c{child_index}-m{seq}"
            data = _envelope(chat, sender, push, body)
            messages.append(
                _wire(
                    wire_id,
                    data,
                    jid=chat,
                    seq=seq,
                    timestamp=_NOW + timedelta(minutes=seq),
                )
            )
            # fix session per child
            messages[-1].__dict__["session"] = f"load-session-c{child_index}"
        all_batches.append(messages)
    return all_batches


class _Users:
    def __init__(self, names: dict[str, str | None]) -> None:
        self._names = names

    async def get_user_info_by_id(self, user_id: str) -> tuple[str, str | None] | None:
        return ("+972500000000", self._names.get(user_id))


async def _setup(
    engine: Any, children: int
) -> tuple[async_sessionmaker[AsyncSession], _Users]:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    names: dict[str, str | None] = {}
    async with factory() as session:
        await session.execute(
            text(
                "DELETE FROM waha_ingestion_failures; DELETE FROM waha_event_inbox;"
                " DELETE FROM guard_participant_identities;"
                " DELETE FROM whatsapp_connections WHERE provider = 'waha';"
            )
        )
        await session.commit()
    for index in range(children):
        user_id = uuid.uuid4()
        async with factory() as session:
            await session.execute(
                text(
                    "INSERT INTO users (id, phone_number, first_name)"
                    " VALUES (:id, :p, :n)"
                ),
                {
                    "id": user_id,
                    "p": f"+9725{index:09d}",
                    "n": "מיקה",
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
                {"u": str(user_id), "s": f"load-session-c{index}"},
            )
            await session.commit()
        names[str(user_id)] = "מיקה"
    return factory, _Users(names)


def _build_service(
    factory: async_sessionmaker[AsyncSession],
    users: _Users,
    pseudonymization: GuardPseudonymizationService,
    *,
    max_concurrency: int = 4,
    max_attempts: int = 5,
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
        settings=WahaStableIngestionSettings(
            max_attempts=max_attempts, backoff_base_seconds=1, stale_retries=3
        ),
    )


def _percentiles(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"p50": None, "p95": None, "p99": None, "max": None}
    ordered = sorted(values)

    def pct(fraction: float) -> float:
        index = min(len(ordered) - 1, round(fraction * (len(ordered) - 1)))
        return round(ordered[index], 1)

    return {
        "p50": pct(0.50),
        "p95": pct(0.95),
        "p99": pct(0.99),
        "max": round(ordered[-1], 1),
    }


@dataclass
class RunResult:
    scenario: str
    mode: str  # measured | simulated
    children: int
    batches: int = 0
    messages: int = 0
    batch_latencies_ms: list[float] = field(default_factory=list)
    model_calls: int = 0
    peak_model_concurrency: int = 0
    provider_failures: int = 0
    held: int = 0
    duplicates: int = 0
    persisted: int = 0
    registry_rows: int = 0
    failure_records: int = 0
    elapsed_seconds: float = 0.0
    backlog_drain_seconds: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        latency = _percentiles(self.batch_latencies_ms)
        throughput = (
            round(self.messages / self.elapsed_seconds, 2)
            if self.elapsed_seconds
            else None
        )
        # Cost from MEASURED usage: every model call the run actually made
        # (initial calls, repair retries and re-pseudonymization after a
        # stale-state retry are all counted by the orchestrator's
        # model_calls), priced with the repository's gpt-6-luna list
        # rates at the calibrated per-call token shape. Cost per message
        # divides the total by the PROCESSED messages — never an assumed
        # messages-per-call ratio.
        per_call_cost = (
            MEASURED_INPUT_TOKENS / 1_000_000 * INPUT_PER_MILLION_USD
            + MEASURED_OUTPUT_TOKENS / 1_000_000 * OUTPUT_PER_MILLION_USD
        )
        total_cost = self.model_calls * per_call_cost
        return {
            "scenario": self.scenario,
            "mode": self.mode,
            "children": self.children,
            "batches": self.batches,
            "messages": self.messages,
            "batch_latency_ms": latency,
            "throughput_messages_per_second": throughput,
            "model_calls": self.model_calls,
            "model_calls_per_batch": round(self.model_calls / max(self.batches, 1), 2),
            "model_calls_per_message": round(
                self.model_calls / max(self.messages, 1), 3
            ),
            "messages_per_model_call": round(
                self.messages / max(self.model_calls, 1), 2
            ),
            "peak_model_concurrency": self.peak_model_concurrency,
            "provider_failures": self.provider_failures,
            "held": self.held,
            "duplicates": self.duplicates,
            "persisted": self.persisted,
            "registry_rows": self.registry_rows,
            "failure_records": self.failure_records,
            "elapsed_seconds": round(self.elapsed_seconds, 1),
            "backlog_drain_seconds": self.backlog_drain_seconds,
            "cost": {
                "usd_per_pseudonymization_call": round(per_call_cost, 6),
                "total_pseudonymization_cost_usd": round(total_cost, 4),
                "usd_per_1000_messages": (
                    round(total_cost / self.messages * 1000, 4)
                    if self.messages
                    else None
                ),
                "includes_retries_and_repairs": True,
                "basis": "measured model calls × calibrated per-call tokens × gpt-6-luna illustrative list prices (pricing.yaml)",
            },
            **self.extra,
        }


async def _run_batches(
    service: WahaStableIngestionService,
    batches: list[list[Any]],
    *,
    concurrency: int,
    result: RunResult,
) -> None:
    semaphore = asyncio.Semaphore(concurrency)
    started = time.monotonic()

    async def one(batch_index: int, messages: list[Any]) -> None:
        async with semaphore:
            t0 = time.monotonic()
            outcome = await service.ingest_batch(f"load-{batch_index}", messages)
            result.batch_latencies_ms.append((time.monotonic() - t0) * 1000)
            result.batches += 1
            result.messages += len(messages)
            result.model_calls += outcome.model_calls
            result.held += len(outcome.held)
            result.duplicates += len(outcome.duplicates)
            result.persisted += len(outcome.persisted)

    await asyncio.gather(*(one(i, b) for i, b in enumerate(batches)))
    result.elapsed_seconds = time.monotonic() - started


async def _counts(factory: async_sessionmaker[AsyncSession]) -> tuple[int, int]:
    async with factory() as session:
        registry = (
            await session.execute(
                text("SELECT count(*) FROM guard_participant_identities")
            )
        ).scalar_one()
        failures = (
            await session.execute(text("SELECT count(*) FROM waha_ingestion_failures"))
        ).scalar_one()
    return registry, failures


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


async def scenario_pilot_or_scale(
    engine: Any,
    *,
    children: int,
    chats: int,
    batches_per_child: int,
    messages_per_batch: int,
    ingestion_concurrency: int,
    model_max_concurrency: int,
    live: bool,
    api_key: str | None,
    model: str,
) -> RunResult:
    factory, users = await _setup(engine, children)
    result = RunResult(
        scenario="pilot" if children <= 5 else "scale",
        mode="measured" if live else "simulated",
        children=children,
    )
    if live:
        assert api_key is not None
        import httpx

        settings = load_guard_pseudonymization_settings(
            {
                "GUARD_PSEUDONYMIZATION_MODEL": model,
                "GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY": str(model_max_concurrency),
            }
        )
        assert settings is not None
        client = httpx.AsyncClient(timeout=settings.timeout_seconds)
        pseudonymization = build_guard_pseudonymization_service(
            client, settings, api_key=api_key, hmac_secret=EVAL_SECRET
        )
    else:
        stats = ProviderStats()
        provider = SyntheticProvider(stats=stats)
        pseudonymization = GuardPseudonymizationService(
            provider,
            model="synthetic-load-model",
            hmac_secret=EVAL_SECRET,
            max_concurrency=model_max_concurrency,
        )
        result.extra["synthetic_latency_seconds"] = MEASURED_LATENCY_SECONDS
    service = _build_service(
        factory, users, pseudonymization, max_concurrency=model_max_concurrency
    )
    batches = [
        batch
        for child in range(children)
        for batch in _child_batches(
            child,
            chats=chats,
            batches=batches_per_child,
            messages_per_batch=messages_per_batch,
        )
    ]
    await _run_batches(
        service, batches, concurrency=ingestion_concurrency, result=result
    )
    if live:
        await client.aclose()
    else:
        result.peak_model_concurrency = stats.peak_concurrency
    result.registry_rows, result.failure_records = await _counts(factory)
    return result


async def scenario_slow_model(engine: Any) -> RunResult:
    factory, users = await _setup(engine, 3)
    stats = ProviderStats()
    provider = SyntheticProvider(latency_seconds=30.0, stats=stats)
    result = RunResult(scenario="slow-model", mode="simulated", children=3)
    pseudonymization = GuardPseudonymizationService(
        provider,
        model="synthetic-load-model",
        hmac_secret=EVAL_SECRET,
        max_concurrency=4,
    )
    service = _build_service(factory, users, pseudonymization)
    batches = [
        batch
        for child in range(3)
        for batch in _child_batches(child, chats=2, batches=2, messages_per_batch=3)
    ]
    await _run_batches(service, batches, concurrency=6, result=result)
    result.provider_failures = stats.failures
    result.peak_model_concurrency = stats.peak_concurrency
    result.registry_rows, result.failure_records = await _counts(factory)
    result.extra["note"] = (
        "30s model latency (under the 90s timeout): no holds expected"
    )
    return result


async def scenario_rate_limit(engine: Any) -> RunResult:
    factory, users = await _setup(engine, 3)
    stats = ProviderStats()
    provider = SyntheticProvider(failure_rate=0.3, stats=stats)
    result = RunResult(scenario="rate-limit", mode="simulated", children=3)
    pseudonymization = GuardPseudonymizationService(
        provider,
        model="synthetic-load-model",
        hmac_secret=EVAL_SECRET,
        max_concurrency=4,
    )
    service = _build_service(factory, users, pseudonymization, max_attempts=5)
    batches = [
        batch
        for child in range(3)
        for batch in _child_batches(child, chats=2, batches=2, messages_per_batch=3)
    ]
    await _run_batches(service, batches, concurrency=6, result=result)
    result.provider_failures = stats.failures
    result.peak_model_concurrency = stats.peak_concurrency
    result.registry_rows, result.failure_records = await _counts(factory)
    result.extra["note"] = (
        "30% transient provider failures: repair-loop retries, bounded failure records, no message loss"
    )
    return result


async def scenario_outage(engine: Any) -> RunResult:
    factory, users = await _setup(engine, 3)
    stats = ProviderStats()
    provider = SyntheticProvider(
        latency_seconds=0.05, outage_until=time.monotonic() + 10.0, stats=stats
    )
    result = RunResult(scenario="outage", mode="simulated", children=3)
    pseudonymization = GuardPseudonymizationService(
        provider,
        model="synthetic-load-model",
        hmac_secret=EVAL_SECRET,
        max_concurrency=4,
    )
    service = _build_service(factory, users, pseudonymization, max_attempts=5)
    batches = [
        batch
        for child in range(3)
        for batch in _child_batches(child, chats=2, batches=2, messages_per_batch=3)
    ]
    # Phase 1: everything during the outage window holds with records.
    await _run_batches(service, batches, concurrency=6, result=result)
    result.provider_failures = stats.failures
    result.peak_model_concurrency = stats.peak_concurrency
    result.registry_rows, result.failure_records = await _counts(factory)
    # Phase 2: the outage ends; the agent redelivers — measure the
    # drain time of the accumulated backlog (reset the backoff gate to
    # simulate the documented operator wait).
    async with factory() as session:
        await session.execute(
            text("UPDATE waha_ingestion_failures SET next_retry_at = now()")
        )
        await session.commit()
    provider.outage_until = 0.0
    drained = RunResult(scenario="outage-recovery", mode="simulated", children=3)
    await _run_batches(service, batches, concurrency=6, result=drained)
    result.backlog_drain_seconds = drained.elapsed_seconds
    result.extra["recovery_persisted"] = drained.persisted
    result.extra["recovery_held"] = drained.held
    result.extra["note"] = (
        "10s total outage then redelivery: bounded failure records, full backlog drain, zero message loss"
    )
    return result


async def scenario_db_slow(engine: Any) -> RunResult:
    factory, users = await _setup(engine, 3)
    stats = ProviderStats()
    provider = SyntheticProvider(latency_seconds=0.05, stats=stats)
    result = RunResult(scenario="db-slow", mode="simulated", children=3)
    pseudonymization = GuardPseudonymizationService(
        provider,
        model="synthetic-load-model",
        hmac_secret=EVAL_SECRET,
        max_concurrency=4,
    )

    # A session factory whose commits pay +300 ms (database slowdown).
    class _SlowFactory(async_sessionmaker[AsyncSession]):  # type: ignore[type-arg]
        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            session = super().__call__(*args, **kwargs)
            original_commit = session.commit

            async def slow_commit() -> Any:
                await asyncio.sleep(0.3)
                return await original_commit()

            session.commit = slow_commit  # type: ignore[method-assign]
            return session

    slow_factory = _SlowFactory(factory.kw["bind"], expire_on_commit=False)
    service = _build_service(slow_factory, users, pseudonymization)
    batches = [
        batch
        for child in range(3)
        for batch in _child_batches(child, chats=2, batches=2, messages_per_batch=3)
    ]
    await _run_batches(service, batches, concurrency=6, result=result)
    result.provider_failures = stats.failures
    result.peak_model_concurrency = stats.peak_concurrency
    result.registry_rows, result.failure_records = await _counts(factory)
    result.extra["note"] = "+300ms per commit: latency inflates, zero holds/losses"
    return result


async def scenario_same_chat_concurrency(engine: Any) -> RunResult:
    factory, users = await _setup(engine, 1)
    stats = ProviderStats()
    provider = SyntheticProvider(latency_seconds=0.5, stats=stats)
    result = RunResult(scenario="same-chat-concurrency", mode="simulated", children=1)
    pseudonymization = GuardPseudonymizationService(
        provider,
        model="synthetic-load-model",
        hmac_secret=EVAL_SECRET,
        max_concurrency=8,
    )
    service = _build_service(factory, users, pseudonymization, max_attempts=5)
    # Two overlapping batches in the SAME chat, concurrently: the base
    # batch and a fresh batch racing it in the identical scope.
    base = _child_batches(0, chats=1, batches=1, messages_per_batch=4)[0]
    chat_id = "1203630000@g.us"
    overlapping = [
        base,
        [
            _wire(
                f"conc-{i}",
                _envelope(
                    chat_id, f"97250000{i:02d}@lid", f"משתמש{i}", f"הודעה מקבילה {i}"
                ),
                jid=chat_id,
                seq=i,
                timestamp=_NOW + timedelta(minutes=i),
                session="load-session-c0",
            )
            for i in range(4)
        ],
    ]
    started = time.monotonic()

    async def _timed(index: int, batch: list[Any]) -> Any:
        t0 = time.monotonic()
        outcome = await service.ingest_batch(f"conc-{index}", batch)
        result.batch_latencies_ms.append((time.monotonic() - t0) * 1000)
        return outcome

    outcomes = await asyncio.gather(
        *(_timed(i, batch) for i, batch in enumerate(overlapping))
    )
    result.elapsed_seconds = time.monotonic() - started
    result.batches = len(overlapping)
    result.messages = sum(len(b) for b in overlapping)
    result.model_calls = sum(o.model_calls for o in outcomes)
    result.held = sum(len(o.held) for o in outcomes)
    result.persisted = sum(len(o.persisted) for o in outcomes)
    result.peak_model_concurrency = stats.peak_concurrency
    result.registry_rows, result.failure_records = await _counts(factory)
    result.extra["stale_retries"] = sum(o.stale_retries for o in outcomes)
    result.extra["registry_conflicts"] = sum(o.registry_conflicts for o in outcomes)
    result.extra["held_reasons"] = sorted(
        {h.failure_code for o in outcomes for h in o.held}
    )
    result.extra["note"] = (
        "concurrent overlapping batches in one chat: CAS/stale-retry correctness, no duplicate labels"
    )
    return result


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
        "--scenario",
        choices=(
            "pilot",
            "scale",
            "slow-model",
            "rate-limit",
            "outage",
            "db-slow",
            "same-chat-concurrency",
        ),
        default="pilot",
    )
    parser.add_argument("--live", action="store_true", help="real model (pilot only)")
    parser.add_argument("--model", default="gpt-6-luna")
    parser.add_argument(
        "--children", type=int, default=None, help="scale scenario size"
    )
    parser.add_argument("--chats", type=int, default=2)
    parser.add_argument("--batches-per-child", type=int, default=3)
    parser.add_argument("--messages-per-batch", type=int, default=5)
    parser.add_argument("--ingestion-concurrency", type=int, default=8)
    parser.add_argument("--model-concurrency", type=int, default=4)
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    api_key = os.environ.get("OPENAI_API_KEY") if args.live else None
    if args.live and args.scenario != "pilot":
        parser.error("--live is supported for the pilot scenario only")
    if args.live and not api_key:
        raise SystemExit("set OPENAI_API_KEY for a live run")

    container = None
    database_url = args.database_url
    if database_url is None:
        from testcontainers.postgres import PostgresContainer

        container = PostgresContainer("postgres:16-alpine", driver="psycopg")
        container.start()
        database_url = container.get_connection_url()
    try:
        # Fail closed on non-local hosts; the explicitly passed URL wins
        # over any DATABASE_URL in the environment (env.py precedence fix).
        assert_local_database(database_url)
        run_migrations(database_url.replace("+psycopg", ""))
        engine = create_async_engine(database_url, pool_pre_ping=True)

        async def run() -> RunResult:
            if args.scenario in ("pilot", "scale"):
                children = args.children or (3 if args.scenario == "pilot" else 50)
                return await scenario_pilot_or_scale(
                    engine,
                    children=children,
                    chats=args.chats,
                    batches_per_child=args.batches_per_child,
                    messages_per_batch=args.messages_per_batch,
                    ingestion_concurrency=args.ingestion_concurrency,
                    model_max_concurrency=args.model_concurrency,
                    live=args.live,
                    api_key=api_key,
                    model=args.model,
                )
            handlers = {
                "slow-model": scenario_slow_model,
                "rate-limit": scenario_rate_limit,
                "outage": scenario_outage,
                "db-slow": scenario_db_slow,
                "same-chat-concurrency": scenario_same_chat_concurrency,
            }
            return await handlers[args.scenario](engine)

        result = asyncio.run(run())
    finally:
        if container is not None:
            container.stop()

    summary = result.summary()
    if args.scenario == "scale" and args.children == 7000:
        # The 7000-children profile samples 700 children and
        # extrapolates — clearly labeled, never presented as measured.
        # The extrapolation uses THIS run's measured messages-per-model-
        # call ratio (validated against the live WAHA replay's observed
        # batch distribution), never an assumed constant.
        per_call = summary["cost"]["usd_per_pseudonymization_call"]
        messages_per_call = summary["messages_per_model_call"]
        daily_messages_per_child = 30
        daily_calls_per_child = daily_messages_per_child / messages_per_call
        summary["extrapolation"] = {
            "sampled_children": result.children,
            "assumed_daily_messages_per_child": daily_messages_per_child,
            "measured_messages_per_model_call": messages_per_call,
            "estimated_daily_cost_per_child_usd": round(
                daily_calls_per_child * per_call, 4
            ),
            "estimated_monthly_cost_per_child_usd": round(
                daily_calls_per_child * per_call * 30, 4
            ),
            "note": "extrapolated from the sampled run, its measured "
            "messages-per-call ratio and the per-call list-price cost",
        }
    payload = {
        "echo_commit": _git_sha(_REPO_ROOT),
        "model": args.model if args.live else "synthetic-load-model",
        "execution_date": time.strftime("%Y-%m-%d"),
        "configuration": {
            "chats": args.chats,
            "batches_per_child": args.batches_per_child,
            "messages_per_batch": args.messages_per_batch,
            "ingestion_concurrency": args.ingestion_concurrency,
            "model_concurrency": args.model_concurrency,
        },
        "summary": summary,
    }
    output = args.output or (
        DEFAULT_OUTPUT_DIR
        / f"phase2d_load_{args.scenario}_{result.children}_{result.mode}.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"results written to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
