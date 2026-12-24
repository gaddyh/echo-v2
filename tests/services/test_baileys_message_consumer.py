from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from echo_v2.integrations.baileys.events import BaileysConnectionStateEvent
from echo_v2.persistence.baileys_events import BaileysMessageEnvelope
from echo_v2.persistence.chat_repositories import (
    InMemoryChatStateRepository,
    InMemoryIngestionRepository,
    InMemoryMessageRepository,
)
from echo_v2.ports.whatsapp import ConnectionStatus
from echo_v2.services.baileys_message_consumer import BaileysMessageConsumer
from echo_v2.services.chat_ingestion import ChatIngestionService


class FakeRepository:
    def __init__(
        self,
        envelope: BaileysMessageEnvelope,
        *,
        resolve_result: tuple[str, str] | None = ("user-1", "connection-db-id"),
        complete_result: bool = True,
    ) -> None:
        self.envelope = envelope
        self.resolve_result = resolve_result
        self.complete_result = complete_result
        self.completed: list[str] = []
        self.failed: list[tuple[str, str, str]] = []
        self.touch_calls: list[tuple[list[str], str]] = []
        self.deferred: list[tuple[tuple[str, ...], str, str]] = []
        self.touched: asyncio.Event | None = None

    async def claim_batch(self, worker_id: str, **kwargs: object):
        return [type("Claimed", (), {"event": self.envelope, "worker_id": worker_id})()]

    async def resolve_message_user(self, event):
        return self.resolve_result

    async def complete_claimed_event(self, claimed):
        self.completed.append(claimed.event.event_id)
        return self.complete_result

    async def mark_failed(self, event_id: str, worker_id: str, error: str) -> None:
        self.failed.append((event_id, worker_id, error))

    async def defer_claimed(self, event_id: str, worker_id: str, code: str) -> bool:
        self.deferred.append((event_id, worker_id, code))
        return True

    async def touch_claims(self, event_ids, worker_id: str) -> int:
        self.touch_calls.append((list(event_ids), worker_id))
        if self.touched is not None:
            self.touched.set()
        return len(event_ids)


def _payload() -> dict[str, object]:
    return {
        "schema_version": 1,
        "event_type": "message",
        "event_id": "message:connection:message:in",
        "provider": "baileys",
        "connection_id": "connection",
        "chat_id": "15551234567@s.whatsapp.net",
        "is_group": False,
        "provider_message_id": "message",
        "direction": "inbound",
        "source": None,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "kind": "text",
        "text": "hello",
    }


async def test_message_consumer_ingests_and_completes_event() -> None:
    messages = InMemoryMessageRepository()
    chats = InMemoryChatStateRepository()
    ingestion = ChatIngestionService(
        InMemoryIngestionRepository(messages, chats),
        quiet_period_seconds=300,
        private_only=True,
    )
    envelope = BaileysMessageEnvelope(
        event_id="message:connection:message:in",
        inbox_id=1,
        connection_id="connection",
        payload=_payload(),
    )
    repository = FakeRepository(envelope)

    processed = await BaileysMessageConsumer(
        repository,  # type: ignore[arg-type]
        ingestion,
        worker_id="worker-1",
    ).run_once()

    assert processed == 1
    assert repository.completed == [envelope.event_id]
    assert repository.failed == []
    stored = await messages.list_recent_for_chat(
        user_id="user-1", chat_id="15551234567@s.whatsapp.net"
    )
    assert len(stored) == 1
    assert stored[0].text == "hello"
    state = await chats.get("user-1", "15551234567@s.whatsapp.net")
    assert state is not None
    assert state.activity_version == 1
    assert state.next_analysis_at is not None


async def test_message_consumer_ignores_state_envelope_as_failure() -> None:
    event = BaileysConnectionStateEvent(
        event_id="state:connection:1",
        inbox_id=4,
        connection_id="connection",
        status=ConnectionStatus.CONNECTED,
        provider_raw_status="open",
        timestamp=datetime.now(timezone.utc),
    )
    repository = FakeRepository(
        BaileysMessageEnvelope("message", 4, "connection", _payload())
    )
    repository.envelope = event  # type: ignore[assignment]
    ingestion = ChatIngestionService(
        InMemoryIngestionRepository(
            InMemoryMessageRepository(), InMemoryChatStateRepository()
        ),
        private_only=True,
    )

    assert (
        await BaileysMessageConsumer(
            repository, ingestion, worker_id="worker-1"
        ).run_once()
        == 0
    )  # type: ignore[arg-type]
    assert repository.failed and "connection-state" in repository.failed[0][2]


async def test_message_consumer_loop_sleeps_and_propagates_cancel() -> None:
    envelope = BaileysMessageEnvelope("message", 5, "connection", _payload())
    repository = FakeRepository(envelope)
    ingestion = ChatIngestionService(
        InMemoryIngestionRepository(
            InMemoryMessageRepository(), InMemoryChatStateRepository()
        ),
        private_only=True,
    )
    consumer = BaileysMessageConsumer(repository, ingestion, poll_interval_seconds=0)
    calls = 0

    async def run_once() -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("poll failed")
        if calls == 2:
            return 1
        raise asyncio.CancelledError

    consumer.run_once = run_once  # type: ignore[method-assign]
    try:
        await consumer.run_loop()
    except asyncio.CancelledError:
        pass
    assert calls == 3


async def test_message_consumer_marks_unknown_connection_failed() -> None:
    envelope = BaileysMessageEnvelope(
        event_id="message:unknown:message:in",
        inbox_id=2,
        connection_id="unknown",
        payload=_payload(),
    )
    repository = FakeRepository(envelope, resolve_result=None)
    ingestion = ChatIngestionService(
        InMemoryIngestionRepository(
            InMemoryMessageRepository(), InMemoryChatStateRepository()
        ),
        private_only=True,
    )

    assert (
        await BaileysMessageConsumer(
            repository, ingestion, worker_id="worker-1"
        ).run_once()
        == 0
    )  # type: ignore[arg-type]
    assert repository.completed == []
    assert repository.failed and "unknown Echo" in repository.failed[0][2]


async def test_message_consumer_marks_lost_completion_failed() -> None:
    envelope = BaileysMessageEnvelope(
        event_id="message:connection:message:in",
        inbox_id=3,
        connection_id="connection",
        payload=_payload(),
    )
    repository = FakeRepository(envelope, complete_result=False)
    ingestion = ChatIngestionService(
        InMemoryIngestionRepository(
            InMemoryMessageRepository(), InMemoryChatStateRepository()
        ),
        private_only=True,
    )

    assert (
        await BaileysMessageConsumer(
            repository, ingestion, worker_id="worker-1"
        ).run_once()
        == 0
    )  # type: ignore[arg-type]
    assert repository.failed and "claim was lost" in repository.failed[0][2]


# ---------------------------------------------------------------------------
# Stable-pseudonymized path (Phase 2E compatibility) — the claim/ledger/
# completion semantics around the stable ingestion service.
# ---------------------------------------------------------------------------


class _FakeStable:
    """A controllable stable-ingestion stand-in (no model calls)."""

    def __init__(
        self,
        *,
        completed: bool = True,
        failure_code: str = "provider_error",
        deferred: bool = False,
        started: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
    ) -> None:
        self.completed = completed
        self.failure_code = failure_code
        self.deferred = deferred
        self.started = started
        self.release = release
        self.batches: list[list[object]] = []

    async def process_batch(self, items):
        from echo_v2.services.baileys_stable_ingestion import BaileysStableBatchResult

        self.batches.append(list(items))
        if self.started is not None:
            self.started.set()
        if self.release is not None:
            await self.release.wait()
        if self.deferred:
            # Never examined (an earlier chunk of their chat held):
            # deferred without consuming a retry attempt.
            return BaileysStableBatchResult(
                completed=(), failed=(), deferred=tuple(items)
            )
        if self.completed:
            return BaileysStableBatchResult(completed=tuple(items), failed=())
        return BaileysStableBatchResult(
            completed=(), failed=tuple((item, self.failure_code) for item in items)
        )


def _stable_payload(
    event_id: str = "message:connection:message:in",
) -> dict[str, object]:
    payload = _payload()
    payload["event_id"] = event_id
    return payload


async def test_stable_path_completes_claims_for_ingested_items() -> None:
    envelope = BaileysMessageEnvelope(
        event_id="message:connection:message:in",
        inbox_id=10,
        connection_id="connection",
        payload=_stable_payload(),
    )
    repository = FakeRepository(envelope)
    stable = _FakeStable()
    ingestion = ChatIngestionService(
        InMemoryIngestionRepository(
            InMemoryMessageRepository(), InMemoryChatStateRepository()
        ),
        private_only=True,
    )

    processed = await BaileysMessageConsumer(
        repository,  # type: ignore[arg-type]
        ingestion,
        worker_id="worker-1",
        stable_ingestion=stable,  # type: ignore[arg-type]
    ).run_once()

    assert processed == 1
    assert repository.completed == [envelope.event_id]
    assert repository.failed == []
    # The stable service received the parsed, user-resolved items.
    assert len(stable.batches) == 1
    assert stable.batches[0][0].user_id == "user-1"
    assert stable.batches[0][0].connection_id == "connection-db-id"


async def test_stable_path_marks_failed_items_with_sanitized_codes() -> None:
    envelope = BaileysMessageEnvelope(
        event_id="message:connection:message:in",
        inbox_id=11,
        connection_id="connection",
        payload=_stable_payload(),
    )
    repository = FakeRepository(envelope)
    stable = _FakeStable(completed=False, failure_code="review_required")
    ingestion = ChatIngestionService(
        InMemoryIngestionRepository(
            InMemoryMessageRepository(), InMemoryChatStateRepository()
        ),
        private_only=True,
    )

    assert (
        await BaileysMessageConsumer(
            repository,  # type: ignore[arg-type]
            ingestion,
            worker_id="worker-1",
            stable_ingestion=stable,  # type: ignore[arg-type]
        ).run_once()
        == 0
    )
    assert repository.completed == []
    assert repository.failed == [(envelope.event_id, "worker-1", "review_required")]


async def test_stable_path_marks_lost_completion_failed() -> None:
    envelope = BaileysMessageEnvelope(
        event_id="message:connection:message:in",
        inbox_id=12,
        connection_id="connection",
        payload=_stable_payload(),
    )
    repository = FakeRepository(envelope, complete_result=False)
    stable = _FakeStable()
    ingestion = ChatIngestionService(
        InMemoryIngestionRepository(
            InMemoryMessageRepository(), InMemoryChatStateRepository()
        ),
        private_only=True,
    )

    assert (
        await BaileysMessageConsumer(
            repository,  # type: ignore[arg-type]
            ingestion,
            worker_id="worker-1",
            stable_ingestion=stable,  # type: ignore[arg-type]
        ).run_once()
        == 0
    )
    assert repository.failed and "claim_lost" in repository.failed[0][2]


async def test_stable_path_rejects_malformed_payload_with_sanitized_code() -> None:
    payload = _stable_payload()
    payload["schema_version"] = 99  # unsupported contract version
    envelope = BaileysMessageEnvelope(
        event_id="message:connection:message:in",
        inbox_id=13,
        connection_id="connection",
        payload=payload,
    )
    repository = FakeRepository(envelope)
    stable = _FakeStable()
    ingestion = ChatIngestionService(
        InMemoryIngestionRepository(
            InMemoryMessageRepository(), InMemoryChatStateRepository()
        ),
        private_only=True,
    )

    assert (
        await BaileysMessageConsumer(
            repository,  # type: ignore[arg-type]
            ingestion,
            worker_id="worker-1",
            stable_ingestion=stable,  # type: ignore[arg-type]
        ).run_once()
        == 0
    )
    # A sanitized exception-type code — never the raw payload content.
    assert repository.failed == [(envelope.event_id, "worker-1", "error_ValueError")]
    assert stable.batches == []


async def test_stable_path_renews_claims_while_batch_runs() -> None:
    envelope = BaileysMessageEnvelope(
        event_id="message:connection:message:in",
        inbox_id=14,
        connection_id="connection",
        payload=_stable_payload(),
    )
    repository = FakeRepository(envelope)
    repository.touched = asyncio.Event()
    started = asyncio.Event()
    release = asyncio.Event()
    stable = _FakeStable(started=started, release=release)
    ingestion = ChatIngestionService(
        InMemoryIngestionRepository(
            InMemoryMessageRepository(), InMemoryChatStateRepository()
        ),
        private_only=True,
    )
    consumer = BaileysMessageConsumer(
        repository,  # type: ignore[arg-type]
        ingestion,
        worker_id="worker-1",
        lease_seconds=60,
        stable_ingestion=stable,  # type: ignore[arg-type]
    )

    task = asyncio.create_task(consumer.run_once())
    await started.wait()  # the stable batch is in flight
    await repository.touched.wait()  # the lease was renewed meanwhile
    release.set()
    assert await task == 1
    assert repository.completed == [envelope.event_id]
    assert repository.touch_calls == [([envelope.event_id], "worker-1")]


async def test_stable_path_unknown_connection_marks_event_failed() -> None:
    envelope = BaileysMessageEnvelope(
        event_id="message:unknown:message:in",
        inbox_id=15,
        connection_id="unknown",
        payload=_stable_payload("message:unknown:message:in"),
    )
    repository = FakeRepository(envelope, resolve_result=None)
    stable = _FakeStable()
    ingestion = ChatIngestionService(
        InMemoryIngestionRepository(
            InMemoryMessageRepository(), InMemoryChatStateRepository()
        ),
        private_only=True,
    )

    assert (
        await BaileysMessageConsumer(
            repository,  # type: ignore[arg-type]
            ingestion,
            worker_id="worker-1",
            stable_ingestion=stable,  # type: ignore[arg-type]
        ).run_once()
        == 0
    )
    assert repository.failed == [(envelope.event_id, "worker-1", "error_ValueError")]
    assert stable.batches == []


async def test_stable_path_defers_never_examined_items_without_attempts() -> None:
    """Never-examined items (an earlier chunk of their chat held) are
    DEFERRED through the ledger's deferral transition — not marked
    failed — so their retry budget is not consumed."""
    envelope = BaileysMessageEnvelope(
        event_id="message:connection:message:in",
        inbox_id=16,
        connection_id="connection",
        payload=_stable_payload(),
    )
    repository = FakeRepository(envelope)
    stable = _FakeStable(deferred=True)
    ingestion = ChatIngestionService(
        InMemoryIngestionRepository(
            InMemoryMessageRepository(), InMemoryChatStateRepository()
        ),
        private_only=True,
    )

    assert (
        await BaileysMessageConsumer(
            repository,  # type: ignore[arg-type]
            ingestion,
            worker_id="worker-1",
            stable_ingestion=stable,  # type: ignore[arg-type]
        ).run_once()
        == 0
    )
    assert repository.completed == []
    assert repository.failed == []
    assert repository.deferred == [
        (envelope.event_id, "worker-1", "chunk_not_attempted")
    ]
