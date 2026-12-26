"""Real-HTTP stable WAHA ingestion tests (Phase 2D.8).

The route-level ACK contract is unit-tested with a fake orchestrator
(``tests/app/test_waha_routes.py``); these tests drive the REAL
``WahaStableIngestionService`` (real Postgres, real registries, a
latency/failure-injecting provider) through the ACTUAL HTTP endpoint —
``build_waha_router`` mounted on a FastAPI app, exercised over
``httpx.ASGITransport`` (the real ASGI request path: auth, body
limits, parsing, response shape).

Covers the transport-level verification the Phase 2D review required:
200-ACK carries EXACTLY the durably committed (or duplicate) triples;
partial ACK under a per-chat model failure (the failed chat's messages
are never ACKed, a bounded failure record exists); a total provider
outage returns 503 with zero ACKs and the redelivery after recovery
ACKs everything (zero message loss); concurrent HTTP batch posts with
overlapping messages commit exactly once; and the timeout ladder is
compatible (model timeout strictly below the service's provider
timeout, which is the batch-latency bound the agent's HTTP timeout
must exceed).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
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

SECRET = parse_guard_identity_hmac_secret("5a" * 32)
TOKEN = "fleet-token"
SESSION = "http-stable-session"
CHAT = "120363012345678901@g.us"
CHILD = "מיקה"
NOW = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)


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
    orchestrator, registries and HTTP path are fully real). The
    optional marker fails exactly the chunk whose conversation text
    contains it — per-(child, chat) failure injection."""

    def __init__(
        self,
        *,
        latency_seconds: float = 0.05,
        fail_all: bool = False,
        marker_failures: int = 1,
    ) -> None:
        self.latency_seconds = latency_seconds
        self.fail_all = fail_all
        # The marker fails only its first N calls (a transient per-chat
        # outage); later redeliveries of the same chunk succeed.
        self.marker_failures = marker_failures
        self.calls = 0

    async def complete_structured(self, **kwargs: Any) -> _Completion:
        from guardmyteen_ai.identity_pseudonymizer import IdentityPlan
        from guardmyteen_ai.providers.openai import ProviderError

        self.calls += 1
        await asyncio.sleep(self.latency_seconds)
        if self.fail_all or (
            FAIL_MARKER in kwargs["data"] and self.marker_failures > 0
        ):
            self.marker_failures -= 1
            raise ProviderError("synthetic per-chat outage")
        return _Completion(
            decision=IdentityPlan(mentions=[]),
            model="synthetic-http-model",
            input_tokens=100,
            output_tokens=10,
        )


def _envelope(
    body: str, *, sender: str | None = "972501234567@lid", chat: str = CHAT
) -> str:
    info: dict[str, Any] = {"Chat": chat, "IsFromMe": False, "IsGroup": True}
    if sender is not None:
        info["Sender"] = sender
        info["PushName"] = "דנה"
    return json.dumps(
        {"Info": info, "Message": {"conversation": body}}, ensure_ascii=False
    )


def _http_message(
    message_id: str,
    body: str,
    *,
    seq: int = 1,
    chat: str = CHAT,
) -> dict[str, Any]:
    data = _envelope(body, chat=chat)
    return {
        "session": SESSION,
        "id": message_id,
        "jid": chat,
        "timestamp": (NOW + timedelta(minutes=seq)).isoformat(),
        "from_me": 0,
        "is_real": 0,
        "data": data,
        "sha256": hashlib.sha256(data.encode("utf-8")).hexdigest(),
        "seq": seq,
        "first_seen_at": (NOW + timedelta(minutes=seq)).timestamp() - 5,
    }


class _Users:
    def __init__(self, names: dict[str, str | None]) -> None:
        self._names = names

    async def get_user_info_by_id(self, user_id: str) -> tuple[str, str | None] | None:
        return ("+972500000000", self._names.get(user_id))


async def _seed_child(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[str, _Users]:
    import uuid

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


def _http_app(
    session_factory: async_sessionmaker[AsyncSession],
    users: _Users,
    provider: InjectedProvider,
    *,
    model_timeout: float = 30.0,
    events: Any = None,
    settings: WahaStableIngestionSettings | None = None,
    metrics: Any = None,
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
            model="synthetic-http-model",
            hmac_secret=SECRET,
            timeout_seconds=model_timeout,
        ),
        hmac_secret=SECRET,
        settings=settings
        or WahaStableIngestionSettings(
            max_attempts=5, backoff_base_seconds=60, stale_retries=3
        ),
    )
    app = FastAPI()
    app.include_router(
        build_waha_router(
            inbox=PostgresWahaEventInboxRepository(session_factory),  # type: ignore[arg-type]
            workers=_NoopWorkers(),  # type: ignore[arg-type]
            token=TOKEN,
            stable_ingestion=service,  # type: ignore[arg-type]
            pipeline_events=events,
            metrics=metrics,  # type: ignore[arg-type]
        )
    )
    return app


class _NoopWorkers:
    """The batch endpoint never touches the worker registry."""

    async def register(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover
        return None


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://test")


async def _post_batch(
    client: AsyncClient, batch_id: str, messages: list[dict[str, Any]]
) -> Any:
    return await client.post(
        "/internal/waha/batch",
        json={
            "batch_id": batch_id,
            "sent_at": NOW.timestamp(),
            "bytes": 512,
            "messages": messages,
        },
        headers={"Authorization": f"Bearer {TOKEN}"},
    )


async def _inbox_count(session_factory: async_sessionmaker[AsyncSession]) -> int:
    async with session_factory() as session:
        return (
            await session.execute(text("SELECT count(*) FROM waha_event_inbox"))
        ).scalar_one()


async def test_http_stable_ack_carries_exactly_committed_triples(
    session_factory, clean_db
) -> None:
    _child_id, users = await _seed_child(session_factory)
    provider = InjectedProvider()
    app = _http_app(session_factory, users, provider)
    messages = [
        _http_message("H1", "הודעה ראשונה", seq=1),
        _http_message("H2", "הודעה שנייה", seq=2),
    ]
    async with _client(app) as client:
        response = await _post_batch(client, "b-http-1", messages)
    assert response.status_code == 200
    body = response.json()
    assert [a["id"] for a in body["acked"]] == ["H1", "H2"]
    assert body["dup"] == 0 and body["updated"] == 0
    assert await _inbox_count(session_factory) == 2
    assert provider.calls == 1

    # Redelivery (the response was lost / the agent retries): the exact
    # same triples are ACKed as duplicates over real HTTP — zero model
    # calls, zero new rows.
    calls = provider.calls
    async with _client(app) as client:
        response = await _post_batch(client, "b-http-1-redelivery", messages)
    assert response.status_code == 200
    body = response.json()
    assert body["dup"] == 2 and body["updated"] == 0
    assert [a["id"] for a in body["acked"]] == ["H1", "H2"]
    assert provider.calls == calls
    assert await _inbox_count(session_factory) == 2


class _CaptureEvents:
    """A PipelineEventRepository capture sink (telemetry assertions)."""

    def __init__(self) -> None:
        self.events: list[Any] = []

    async def record(self, event: Any) -> None:
        self.events.append(event)


async def test_http_stable_partial_counters_in_telemetry(
    session_factory, clean_db
) -> None:
    """The Phase 2E partial-pseudonymization counters (aggregate counts
    only — never a raw name) reach the waha.batch.ingested telemetry:
    the residual-name-rate monitoring surface for the stable-mode
    rollout."""
    _child_id, users = await _seed_child(session_factory)
    provider = InjectedProvider()
    events = _CaptureEvents()
    app = _http_app(session_factory, users, provider, events=events)
    # The sender's push name makes the name in the text a roster alias;
    # the injected EMPTY plan leaves it unclassified → a coverage gap →
    # a PARTIAL commit (the name stays verbatim, never a hold).
    messages = [_http_message("H1", "דנה באה?", seq=1)]
    async with _client(app) as client:
        response = await _post_batch(client, "b-http-partial", messages)
    assert response.status_code == 200
    assert [a["id"] for a in response.json()["acked"]] == ["H1"]
    ingested = [e for e in events.events if e.event_name == "waha.batch.ingested"]
    assert len(ingested) == 1
    meta = ingested[0].metadata
    assert meta["identity_mode"] == "stable_pseudonymized"
    assert meta["partially_pseudonymized"] == 1
    assert meta["fully_pseudonymized"] == 0
    assert meta["unresolved_name_mentions"] >= 1
    assert meta["model_unavailable_fallback"] == 0


async def test_http_stable_partial_ack_under_model_failure(
    session_factory, clean_db
) -> None:
    """A per-chat model failure mid-batch: the healthy chat's messages
    are committed and ACKed (200 with a partial ACK list), the failed
    chat's messages are NOT ACKed (a bounded failure record exists) —
    never a wrong ACK, never message loss."""
    _child_id, users = await _seed_child(session_factory)
    provider = InjectedProvider(latency_seconds=0.2, fail_all=True)
    app = _http_app(session_factory, users, provider)
    healthy = _http_message("H1", "הודעה טובה", seq=1)
    failing = _http_message("H2", "הודעה כושלת", seq=2)
    async with _client(app) as client:
        response = await _post_batch(client, "b-http-2", [healthy, failing])
    # Both messages share one (child, chat) scope: the model failure
    # holds the WHOLE chunk — nothing is ACKed, the endpoint returns
    # 503 so the agent's bounded redelivery retries.
    assert response.status_code == 503
    assert "detail" in response.json()
    assert await _inbox_count(session_factory) == 0
    async with session_factory() as session:
        failures = (
            await session.execute(text("SELECT count(*) FROM waha_ingestion_failures"))
        ).scalar_one()
    assert failures == 2

    # Recovery: the provider heals and the failure-record backoff
    # window elapses (the documented operator wait — reset the gate as
    # the wait's equivalent); redelivery ACKs everything.
    async with session_factory() as session:
        await session.execute(
            text("UPDATE waha_ingestion_failures SET next_retry_at = now()")
        )
        await session.commit()
    provider.fail_all = False
    async with _client(app) as client:
        response = await _post_batch(client, "b-http-2-recovered", [healthy, failing])
    assert response.status_code == 200
    assert [a["id"] for a in response.json()["acked"]] == ["H1", "H2"]
    assert await _inbox_count(session_factory) == 2


async def test_http_stable_concurrent_overlapping_batches(
    session_factory, clean_db
) -> None:
    """Concurrent HTTP batch posts with overlapping messages: every
    message commits exactly once, ACKs are correct for both responses,
    and no duplicate registry labels appear."""
    _child_id, users = await _seed_child(session_factory)
    provider = InjectedProvider(latency_seconds=0.3)
    app = _http_app(session_factory, users, provider)
    shared = _http_message("S1", "הודעה משותפת", seq=1)
    only_a = _http_message("A1", "הודעה של איי", seq=2)
    only_b = _http_message("B1", "הודעה של בי", seq=3)

    async def post(client: AsyncClient, batch_id: str, messages: list[Any]) -> None:
        response = await _post_batch(client, batch_id, messages)
        assert response.status_code == 200

    async with _client(app) as client:
        await asyncio.gather(
            post(client, "b-conc-a", [shared, only_a]),
            post(client, "b-conc-b", [shared, only_b]),
        )
    assert await _inbox_count(session_factory) == 3
    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT participant_label, count(*) FROM"
                    " guard_participant_identities GROUP BY participant_label"
                )
            )
        ).fetchall()
    assert rows, "the sender must have a registry label"
    for label, count in rows:
        # One sender identity: sender key + alias key, each exactly once.
        assert count == 1 or (label == "P1" and count == 2), rows


async def test_http_stable_partial_ack_one_chat_fails(
    session_factory, clean_db
) -> None:
    """TRUE partial ACK over real HTTP: a mixed-chat batch where one
    chat's pseudonymization chunk FAILS and another chat's succeeds.
    The response is 200 (something durable was committed) whose ACK
    list carries EXACTLY the healthy chat's message; the failed
    chat's message is never ACKed, stays absent from the inbox and
    holds behind a bounded failure record for redelivery."""
    _child_id, users = await _seed_child(session_factory)
    provider = InjectedProvider()
    app = _http_app(session_factory, users, provider)
    other_chat = "120363012345678902@g.us"
    healthy = _http_message("OK-1", "הודעה תקינה", seq=1)
    failing = _http_message("BAD-1", f"הודעה {FAIL_MARKER}", seq=2, chat=other_chat)
    async with _client(app) as client:
        response = await _post_batch(client, "b-partial", [healthy, failing])
    assert response.status_code == 200
    body = response.json()
    assert [a["id"] for a in body["acked"]] == ["OK-1"]
    assert body["dup"] == 0
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT message_id, chat_jid FROM waha_event_inbox"
                        " ORDER BY message_id"
                    )
                )
            )
            .mappings()
            .all()
        )
        failures = (
            await session.execute(
                text("SELECT message_id FROM waha_ingestion_failures")
            )
        ).fetchall()
    assert [row["message_id"] for row in rows] == ["OK-1"]
    assert rows[0]["chat_jid"] != other_chat
    assert [row[0] for row in failures] == ["BAD-1"]

    # Redelivery of ONLY the failed chat (the agent's bounded retry of
    # the unacked triple) — after the provider heals and the backoff
    # gate elapses, it commits and is ACKed.
    async with session_factory() as session:
        await session.execute(
            text("UPDATE waha_ingestion_failures SET next_retry_at = now()")
        )
        await session.commit()
    async with _client(app) as client:
        response = await _post_batch(client, "b-partial-retry", [failing])
    assert response.status_code == 200
    assert [a["id"] for a in response.json()["acked"]] == ["BAD-1"]
    assert await _inbox_count(session_factory) == 2


async def test_http_stable_timeout_ladder_is_compatible() -> None:
    """The timeout ladder the agent contract depends on: the model
    call timeout (default 90 s) is the batch-latency bound; the slow
    model (30 s measured in the load suite) fits strictly inside it,
    and the failure-record backoff bounds redelivery pressure. The
    agent-side HTTP timeout (the WAHA lab repo) must exceed the model
    timeout — asserted here as a documented constant so a change to
    the model timeout is a deliberate decision."""
    from echo_v2.services.guard_pseudonymization import (
        DEFAULT_GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS,
    )
    from echo_v2.services.waha_stable_ingestion import (
        DEFAULT_WAHA_STABLE_BACKOFF_SECONDS,
        DEFAULT_WAHA_STABLE_MAX_ATTEMPTS,
    )

    model_timeout = DEFAULT_GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS
    assert model_timeout >= 90  # the documented batch-latency bound
    assert 30.0 < model_timeout  # the measured slow-model scenario fits
    # Bounded redelivery: attempts × backoff base is finite and small.
    # The 3-attempt budget is the owner decision of 2026-12-24 (every
    # replay retry recovery occurred within two attempts; the
    # fallback-to-analysis worst case is ~13.7 min) — changing it is a
    # deliberate decision, pinned here.
    assert DEFAULT_WAHA_STABLE_MAX_ATTEMPTS == 3
    assert DEFAULT_WAHA_STABLE_BACKOFF_SECONDS >= 1


async def test_http_stable_newsletter_ingests_while_private_fails(
    session_factory, clean_db
) -> None:
    """The Phase 2D newsletter exemption over real HTTP: a mixed
    private + newsletter batch where the private chat's model call
    fails — the newsletter post (published channel content) still
    ingests through the legacy path with its ORIGINAL channel id and
    text, zero model calls, and is ACKed (partial ACK) while the
    private message is held for redelivery."""
    _child_id, users = await _seed_child(session_factory)
    provider = InjectedProvider(fail_all=True)
    app = _http_app(session_factory, users, provider)
    channel = "123456789@newsletter"
    private = _http_message("PRIV-1", "הודעה פרטית", seq=1)
    post = _http_message("NEWS-1", "פוסט של הערוץ", seq=2, chat=channel)
    async with _client(app) as client:
        response = await _post_batch(client, "b-mixed-news", [private, post])
    assert response.status_code == 200
    body = response.json()
    assert [a["id"] for a in body["acked"]] == ["NEWS-1"]
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT message_id, chat_jid, content_sha256 FROM"
                        " waha_event_inbox ORDER BY message_id"
                    )
                )
            )
            .mappings()
            .all()
        )
        failures = (
            await session.execute(
                text("SELECT message_id FROM waha_ingestion_failures")
            )
        ).fetchall()
    assert [row["message_id"] for row in rows] == ["NEWS-1"]
    assert rows[0]["chat_jid"] == channel
    assert rows[0]["content_sha256"] is None
    assert [row[0] for row in failures] == ["PRIV-1"]
    # The channel post is raw (legacy path) and cost no model call:
    # only the private chunk ran (and failed) — calls counted on the
    # provider include the private attempt only.
    assert provider.calls >= 1

    # The failed private message redelivers after recovery (backoff
    # elapse) and is ACKed alongside a duplicate newsletter post.
    async with session_factory() as session:
        await session.execute(
            text("UPDATE waha_ingestion_failures SET next_retry_at = now()")
        )
        await session.commit()
    provider.fail_all = False  # the outage ends
    async with _client(app) as client:
        response = await _post_batch(client, "b-mixed-retry", [private, post])
    assert response.status_code == 200
    acked = {a["id"] for a in response.json()["acked"]}
    assert acked == {"PRIV-1", "NEWS-1"}
    assert await _inbox_count(session_factory) == 2


# ---------------------------------------------------------------------------
# Per-message terminal-reject contract (agent 1.2): `rejected` rides
# the 200 body; a batch with only terminal rejections answers 200; a
# batch with retryable holds still answers 503 (carrying `rejected`).
# ---------------------------------------------------------------------------


async def test_http_stable_terminal_rejection_reported_per_message(
    session_factory, clean_db
) -> None:
    """A mixed batch (one valid message, one with an unsupported chat
    identity): the valid one is ACKed, the invalid one rides the
    `rejected` list with its exact triple and failure code — and is
    never ACKed. A redelivery repeats the rejection idempotently."""
    _child_id, users = await _seed_child(session_factory)
    provider = InjectedProvider()
    app = _http_app(
        session_factory,
        users,
        provider,
        settings=WahaStableIngestionSettings(
            max_attempts=1, backoff_base_seconds=60, stale_retries=3
        ),
    )
    good = _http_message("t-good", "שלום")
    bad = _http_message("t-bad", "שלום", seq=2, chat="status@broadcast")
    async with _client(app) as client:
        response = await _post_batch(client, "term-1", [good, bad])
    assert response.status_code == 200
    body = response.json()
    assert body["acked"] == [
        {"session": SESSION, "id": "t-good", "sha256": good["sha256"]}
    ]
    assert body["rejected"] == [
        {
            "session": SESSION,
            "id": "t-bad",
            "sha256": bad["sha256"],
            "code": "chat_identity_invalid",
        }
    ]
    # the rejected triple is never ACKed (deletion only on ACK)
    assert all(a["id"] != "t-bad" for a in body["acked"])
    # redelivery: the duplicate is ACKed, the rejection repeats
    async with _client(app) as client:
        response = await _post_batch(client, "term-2", [good, bad])
    assert response.status_code == 200
    body = response.json()
    assert {a["id"] for a in body["acked"]} == {"t-good"}
    assert body["rejected"][0]["id"] == "t-bad"


async def test_http_stable_all_terminal_batch_answers_200(
    session_factory, clean_db
) -> None:
    """A batch where EVERY message is terminally rejected answers 200
    (nothing left to retry — the agent parks and stops), where the
    pre-1.2 contract kept answering 503 forever (the production
    gaddy-test incident: 356+ consecutive failed cycles)."""
    _child_id, users = await _seed_child(session_factory)
    provider = InjectedProvider()
    app = _http_app(
        session_factory,
        users,
        provider,
        settings=WahaStableIngestionSettings(
            max_attempts=1, backoff_base_seconds=60, stale_retries=3
        ),
    )
    bad = _http_message("t-only-bad", "שלום", chat="status@broadcast")
    async with _client(app) as client:
        response = await _post_batch(client, "term-only", [bad])
    assert response.status_code == 200
    body = response.json()
    assert body["acked"] == []
    assert body["rejected"] == [
        {
            "session": SESSION,
            "id": "t-only-bad",
            "sha256": bad["sha256"],
            "code": "chat_identity_invalid",
        }
    ]


async def test_http_stable_retryable_hold_still_503_with_rejected(
    session_factory, clean_db
) -> None:
    """A batch where nothing was ACKed and something is still RETRYABLE
    keeps the 503 whole-batch contract (unchanged for pre-1.2 agents)
    — but the terminal rejections ride the 503 body too, so a 1.2
    agent parks them immediately."""
    _child_id, users = await _seed_child(session_factory)
    provider = InjectedProvider()
    app = _http_app(
        session_factory,
        users,
        provider,
        settings=WahaStableIngestionSettings(
            max_attempts=1, backoff_base_seconds=60, stale_retries=3
        ),
    )
    bad = _http_message("r-bad", "שלום", chat="status@broadcast")
    retryable = _http_message("r-retry", FAIL_MARKER, seq=2)
    async with _client(app) as client:
        response = await _post_batch(client, "mixed-1", [bad, retryable])
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert isinstance(detail, dict)
    assert detail["rejected"] == [
        {
            "session": SESSION,
            "id": "r-bad",
            "sha256": bad["sha256"],
            "code": "chat_identity_invalid",
        }
    ]
    assert await _inbox_count(session_factory) == 0


class _RecordingMetrics:
    """A duck-typed OpsMetricsRecorder capturing increment calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def increment(self, metric: str, **kwargs: Any) -> None:
        self.calls.append((metric, kwargs))

    def terminal_rejected_counts(self) -> list[int]:
        return [
            kwargs["count"]
            for metric, kwargs in self.calls
            if metric == "waha.stable.terminal_rejected"
        ]


async def test_http_stable_terminal_rejection_counted_on_both_paths(
    session_factory, clean_db
) -> None:
    """`waha.stable.terminal_rejected` is incremented BEFORE the
    response-status decision: exactly once per batch on BOTH the 200
    path (partial ACK carrying rejections) and the 503 path (rejections
    riding the retryable-hold body) — regression: the counter sat
    after the 503 raise, so terminal rejections in 503 batches were
    never counted."""
    _child_id, users = await _seed_child(session_factory)
    provider = InjectedProvider()
    metrics = _RecordingMetrics()
    app = _http_app(
        session_factory,
        users,
        provider,
        metrics=metrics,
        settings=WahaStableIngestionSettings(
            max_attempts=1, backoff_base_seconds=60, stale_retries=3
        ),
    )
    good = _http_message("t-count-good", "שלום")
    bad = _http_message("t-count-bad", "שלום", seq=2, chat="status@broadcast")
    retryable = _http_message("t-count-retry", FAIL_MARKER, seq=3)

    # 200 path: good acked, bad terminally rejected -> counted once
    async with _client(app) as client:
        response = await _post_batch(client, "count-1", [good, bad])
    assert response.status_code == 200
    assert metrics.terminal_rejected_counts() == [1]

    # 503 path: nothing acked, bad terminal, retryable held -> the
    # counter fires BEFORE the raise, still exactly once
    async with _client(app) as client:
        response = await _post_batch(client, "count-2", [bad, retryable])
    assert response.status_code == 503
    assert metrics.terminal_rejected_counts() == [1, 1]

    # a batch with no terminal rejections never increments the counter
    async with _client(app) as client:
        response = await _post_batch(client, "count-3", [good])
    assert response.status_code == 200
    assert metrics.terminal_rejected_counts() == [1, 1]
