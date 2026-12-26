"""Tests for the WAHA message consumer.

Fakes the inbox repository, connections repository, and ingestion service;
mirrors tests/services/test_baileys_message_consumer.py. Also covers the
backlog-age warning (media CDN URLs expire).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from echo_v2.domain.waha import ClaimedWahaMessage, WahaInboxMessage
from echo_v2.persistence.whatsapp_connections import StoredConnection
from echo_v2.ports.whatsapp import ConnectionRef, ConnectionStatus, MessageDirection
from echo_v2.services.waha_message_consumer import WahaMessageConsumer

NOW = datetime(2026, 11, 26, 22, 5, 12, tzinfo=timezone.utc)
CONSUMER_LOGGER = "echo_v2.services.waha_message_consumer"


class _ListHandler(logging.Handler):
    """Capture handler immune to caplog pollution (alembic fileConfig)."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@contextmanager
def _capture_logs(level: int = logging.WARNING) -> Iterator[list[str]]:
    logger = logging.getLogger(CONSUMER_LOGGER)
    handler = _ListHandler()
    handler.setLevel(level)
    previous_level = logger.level
    logger.setLevel(level)
    logger.disabled = False
    logger.addHandler(handler)
    try:
        yield handler.messages
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


def _inbox_message(
    data: dict[str, Any],
    *,
    session: str = "gaddy-test",
    message_id: str = "M-1",
    whatsapp_timestamp: datetime = NOW,
) -> WahaInboxMessage:
    return WahaInboxMessage(
        session=session,
        message_id=message_id,
        chat_jid="61280626974807@lid",
        whatsapp_timestamp=whatsapp_timestamp,
        from_me=0,
        is_real=1,
        data=json.dumps(data),
        sha256="0" * 64,
        seq=1,
        agent_first_seen_at=NOW,
        batch_id="b-1",
    )


def _text_row(message_id: str = "M-1") -> WahaInboxMessage:
    return _inbox_message(
        {
            "Info": {
                "Chat": "61280626974807@lid",
                "IsFromMe": False,
                "IsGroup": False,
                "Type": "text",
            },
            "Message": {"conversation": "hello"},
        },
        message_id=message_id,
    )


def _history_row(message_id: str = "H-1") -> WahaInboxMessage:
    return _inbox_message(
        {
            "Info": {
                "Chat": "61280626974807@lid",
                "IsFromMe": False,
                "IsGroup": False,
                "Type": "text",
            },
            "Message": {"conversation": "synced history"},
            "SourceWebMsg": {"key": {"ID": message_id}, "status": "READ"},
        },
        message_id=message_id,
        whatsapp_timestamp=datetime(2024, 4, 22, 8, 0, 0, tzinfo=timezone.utc),
    )


class FakeRepository:
    def __init__(self, rows: list[WahaInboxMessage] | None = None) -> None:
        self.rows = list(rows or [])
        self.preclaimed: list[ClaimedWahaMessage] = []
        self.claimed: list[ClaimedWahaMessage] = []
        self.completed: list[ClaimedWahaMessage] = []
        self.failures: list[tuple[ClaimedWahaMessage, str]] = []
        self.complete_result = True
        self.backlog: tuple[int, int, float | None] = (0, 0, None)

    async def claim_pending(
        self, worker_id: str, *, batch_size: int, lease_seconds: int, max_attempts: int
    ) -> list[ClaimedWahaMessage]:
        if self.preclaimed:
            claimed = self.preclaimed[:batch_size]
            self.preclaimed = self.preclaimed[len(claimed) :]
        else:
            claimed = [
                ClaimedWahaMessage(message=row, revision=1, worker_id=worker_id)
                for row in self.rows[:batch_size]
            ]
            self.rows = self.rows[len(claimed) :]
        self.claimed.extend(claimed)
        return claimed

    async def complete_claimed(self, claimed: ClaimedWahaMessage) -> bool:
        if self.complete_result:
            self.completed.append(claimed)
            return True
        return False

    async def complete_claimed_many(self, claimed: Sequence[ClaimedWahaMessage]) -> int:
        done = 0
        for item in claimed:
            if self.complete_result:
                self.completed.append(item)
                done += 1
        return done

    async def mark_failed(self, claimed: ClaimedWahaMessage, error: str) -> None:
        self.failures.append((claimed, error))

    async def backlog_stats(self) -> tuple[int, int, float | None]:
        return self.backlog


class FakeConnections:
    def __init__(self, connection: StoredConnection | None) -> None:
        self.connection = connection

    async def get_by_provider_id(
        self, provider: str, provider_id: str
    ) -> StoredConnection | None:
        return self.connection


class FakeIngestion:
    def __init__(self, result: bool = True) -> None:
        self.calls: list[tuple[Any, str, str]] = []
        self.edit_calls: list[tuple[Any, str, str]] = []
        self.result = result
        self.edit_status = "applied"
        self.edit_statuses: list[str] | None = None

    async def ingest_message(
        self, event: Any, *, user_id: str, connection_id: str
    ) -> bool:
        self.calls.append((event, user_id, connection_id))
        return self.result

    async def apply_message_edit(
        self, event: Any, *, user_id: str, connection_id: str
    ) -> str:
        self.edit_calls.append((event, user_id, connection_id))
        if self.edit_statuses is not None:
            return self.edit_statuses.pop(0)
        return self.edit_status


def _stored_connection() -> StoredConnection:
    return StoredConnection(
        user_id="user-1",
        ref=ConnectionRef(provider="waha", provider_connection_id="gaddy-test"),
        credentials=None,  # type: ignore[arg-type]
        webhook_token_hash=b"",
        status=ConnectionStatus.CONNECTED,
        id="conn-1",
    )


def _consumer(
    repo: FakeRepository,
    connections: FakeConnections,
    ingestion: FakeIngestion,
) -> WahaMessageConsumer:
    return WahaMessageConsumer(
        repo,  # type: ignore[arg-type]
        connections,  # type: ignore[arg-type]
        ingestion,  # type: ignore[arg-type]
    )


async def test_processes_claimed_rows_end_to_end() -> None:
    repo = FakeRepository([_text_row("M-1"), _text_row("M-2")])
    connections = FakeConnections(_stored_connection())
    ingestion = FakeIngestion()
    processed = await _consumer(repo, connections, ingestion).run_once()

    assert processed == 2
    assert len(ingestion.calls) == 2
    event, user_id, connection_id = ingestion.calls[0]
    assert event.provider_message_id == "M-1"
    assert event.connection.provider == "waha"
    assert event.direction is MessageDirection.INBOUND
    assert event.text == "hello"
    assert user_id == "user-1"
    assert connection_id == "conn-1"
    assert [c.message.message_id for c in repo.completed] == ["M-1", "M-2"]
    assert repo.failures == []


async def test_history_sync_rows_are_suppressed_before_ingest() -> None:
    """SourceWebMsg-marked rows: consumed + ACKed, never ingested."""
    repo = FakeRepository([_history_row("H-1"), _history_row("H-2"), _text_row("L-1")])
    connections = FakeConnections(_stored_connection())
    ingestion = FakeIngestion()
    processed = await _consumer(repo, connections, ingestion).run_once()

    assert processed == 3
    assert {c.message.message_id for c in repo.completed} == {"H-1", "H-2", "L-1"}
    assert repo.failures == []
    # Only the live row reached ingestion; history never persisted a message.
    assert len(ingestion.calls) == 1
    assert ingestion.calls[0][0].provider_message_id == "L-1"
    assert ingestion.calls[0][0].is_history_sync is False


async def test_history_suppression_needs_no_connection() -> None:
    """Suppressed rows complete even without a mapped session connection —
    nothing resolves, schedules or enriches them."""
    repo = FakeRepository([_history_row()])
    processed = await _consumer(repo, FakeConnections(None), FakeIngestion()).run_once()

    assert processed == 1
    assert len(repo.completed) == 1
    assert repo.failures == []


async def test_replayed_history_stays_suppressed() -> None:
    """Re-pairing redelivers the same history — suppression is idempotent."""
    for _round in range(2):
        repo = FakeRepository([_history_row("H-1"), _history_row("H-2")])
        ingestion = FakeIngestion()
        processed = await _consumer(
            repo, FakeConnections(_stored_connection()), ingestion
        ).run_once()
        assert processed == 2
        assert len(repo.completed) == 2
        assert ingestion.calls == []
        assert repo.failures == []


async def test_old_catchup_message_without_sync_marker_is_ingested() -> None:
    """Age alone never suppresses: a days-old message delivered without
    SourceWebMsg (offline catch-up) is ingested normally."""
    old_ts = datetime(2026, 11, 20, 8, 0, 0, tzinfo=timezone.utc)
    row = _inbox_message(
        {
            "Info": {
                "Chat": "61280626974807@lid",
                "IsFromMe": False,
                "IsGroup": False,
                "Type": "text",
            },
            "Message": {"conversation": "missed while offline"},
        },
        message_id="CU-1",
        whatsapp_timestamp=old_ts,
    )
    repo = FakeRepository([row])
    ingestion = FakeIngestion()
    processed = await _consumer(
        repo, FakeConnections(_stored_connection()), ingestion
    ).run_once()

    assert processed == 1
    assert len(ingestion.calls) == 1
    assert len(repo.completed) == 1


async def test_large_history_flush_drains_without_ingestion() -> None:
    """A first-pairing flush drains at claim pace with zero ingest calls.

    Uses the real observed scale (~15k rows) to bound live-message delay:
    the consumer issues at most one bulk-complete per claimed batch, so a
    live row behind the flush waits ~`(backlog/batch_size)` claims, not one
    per row.
    """
    repo = FakeRepository([_history_row(f"H-{i}") for i in range(15_000)])
    repo.rows.extend([_text_row("LIVE-1")])  # live message mid-flush
    ingestion = FakeIngestion()
    consumer = WahaMessageConsumer(
        repo,  # type: ignore[arg-type]
        FakeConnections(_stored_connection()),  # type: ignore[arg-type]
        ingestion,  # type: ignore[arg-type]
        batch_size=500,
    )

    total = 0
    while processed := await consumer.run_once():
        total += processed

    assert total == 15_001
    assert len(repo.completed) == 15_001
    assert repo.failures == []
    assert [call[0].provider_message_id for call in ingestion.calls] == ["LIVE-1"]


async def test_unknown_connection_marks_row_failed() -> None:
    repo = FakeRepository([_text_row()])
    connections = FakeConnections(None)
    ingestion = FakeIngestion()
    processed = await _consumer(repo, connections, ingestion).run_once()

    assert processed == 0
    assert ingestion.calls == []
    assert repo.completed == []
    assert len(repo.failures) == 1
    assert "link the session" in repo.failures[0][1]


async def test_invalid_envelope_marks_row_failed() -> None:
    bad = _text_row()
    object.__setattr__(bad, "data", "{broken")
    repo = FakeRepository([bad])
    connections = FakeConnections(_stored_connection())
    ingestion = FakeIngestion()
    processed = await _consumer(repo, connections, ingestion).run_once()

    assert processed == 0
    assert ingestion.calls == []
    assert len(repo.failures) == 1


async def test_lost_completion_marks_row_failed() -> None:
    repo = FakeRepository([_text_row()])
    repo.complete_result = False
    connections = FakeConnections(_stored_connection())
    ingestion = FakeIngestion()
    processed = await _consumer(repo, connections, ingestion).run_once()

    assert processed == 0
    assert len(ingestion.calls) == 1  # the ingest happened, completion was fenced
    assert len(repo.failures) == 1
    assert "claim was lost" in repo.failures[0][1]


async def test_duplicate_ingestion_still_completes() -> None:
    repo = FakeRepository([_text_row()])
    connections = FakeConnections(_stored_connection())
    ingestion = FakeIngestion(result=False)  # dedup/skip
    processed = await _consumer(repo, connections, ingestion).run_once()

    assert processed == 1
    assert len(repo.completed) == 1
    assert repo.failures == []


async def test_stale_backlog_logs_warning() -> None:
    repo = FakeRepository([])
    repo.backlog = (3, 1, 7200.0)
    consumer = _consumer(repo, FakeConnections(None), FakeIngestion())
    with _capture_logs() as messages:
        await consumer._warn_on_stale_backlog(__import__("time").monotonic())
    combined = "\n".join(messages)
    assert "backlog aging" in combined
    assert "pending=3" in combined
    assert "oldest_age_seconds=7200" in combined


async def test_fresh_backlog_logs_nothing() -> None:
    repo = FakeRepository([])
    repo.backlog = (5, 0, 120.0)
    consumer = _consumer(repo, FakeConnections(None), FakeIngestion())
    with _capture_logs() as messages:
        await consumer._warn_on_stale_backlog(__import__("time").monotonic())
    assert not any("backlog aging" in m for m in messages)


async def test_backlog_warning_is_throttled() -> None:
    import time

    repo = FakeRepository([])
    repo.backlog = (3, 0, 7200.0)
    consumer = _consumer(repo, FakeConnections(None), FakeIngestion())
    with _capture_logs() as messages:
        await consumer._warn_on_stale_backlog(time.monotonic())
        await consumer._warn_on_stale_backlog(time.monotonic())
    assert sum("backlog aging" in m for m in messages) == 1


# --- MESSAGE_EDIT protocol events (AI-assistant edit streams) ------------


def _bot_edit_row(message_id: str = "E-1") -> WahaInboxMessage:
    """A non-real MESSAGE_EDIT protocol event of a bot reply (the
    parked waha-01 shape: bot chat JID, protocolMessage MESSAGE_EDIT,
    IsReal=false)."""
    return _inbox_message(
        {
            "Info": {
                "Chat": "867051314767696@bot",
                "IsFromMe": False,
                "IsGroup": False,
                "Type": "text",
            },
            "Message": {
                "protocolMessage": {
                    "key": {"remoteJID": "867051314767696@bot", "ID": "3AF0"},
                    "type": "MESSAGE_EDIT",
                    "editedMessage": {"conversation": "streamed edit"},
                }
            },
            "IsReal": False,
        },
        message_id=message_id,
    )


def _bot_reply_row(message_id: str = "R-1") -> WahaInboxMessage:
    return _inbox_message(
        {
            "Info": {
                "Chat": "867051314767696@bot",
                "Sender": "867051314767696@bot",
                "IsFromMe": False,
                "IsGroup": False,
                "Type": "text",
                "PushName": "Meta AI",
            },
            "Message": {
                "richResponseMessage": {"submessages": [{"messageText": "תשובת הבוט"}]}
            },
        },
        message_id=message_id,
    )


async def test_protocol_edit_rows_are_applied_not_ingested() -> None:
    """MESSAGE_EDIT protocol events of a bot chat complete their
    claims (durably received, ACKed) and are APPLIED to their target
    message — never ingested as new conversational messages (an edit
    targets an EARLIER message, so persisting it would duplicate the
    reply; the target keeps the final edited text)."""
    repo = FakeRepository(
        [
            _bot_reply_row("R-1"),
            _bot_edit_row("E-1"),
            _bot_edit_row("E-2"),
            _bot_edit_row("E-3"),
        ]
    )
    ingestion = FakeIngestion()
    processed = await _consumer(
        repo, FakeConnections(_stored_connection()), ingestion
    ).run_once()

    assert processed == 4
    assert {c.message.message_id for c in repo.completed} == {
        "R-1",
        "E-1",
        "E-2",
        "E-3",
    }
    assert repo.failures == []
    # Only the real reply was ingested; the three edit events were
    # applied to the target instead.
    assert [call[0].provider_message_id for call in ingestion.calls] == ["R-1"]
    assert ingestion.calls[0][0].text == "תשובת הבוט"
    assert [call[0].edit_target_id for call in ingestion.edit_calls] == [
        "3AF0",
        "3AF0",
        "3AF0",
    ]
    assert all(call[0].text == "streamed edit" for call in ingestion.edit_calls)
    assert {call[1] for call in ingestion.edit_calls} == {"user-1"}


async def test_protocol_edit_missing_target_is_retried_not_dropped() -> None:
    """An edit whose target message is not (yet) persisted is RETRIED
    durably — the claim is marked failed (immediately re-claimable,
    attempt-capped) instead of silently completed, so an edit arriving
    before its original is never lost."""
    repo = FakeRepository([_bot_edit_row()])
    ingestion = FakeIngestion()
    ingestion.edit_status = "missing"
    processed = await _consumer(
        repo, FakeConnections(_stored_connection()), ingestion
    ).run_once()

    assert processed == 0
    assert repo.completed == []
    assert len(repo.failures) == 1
    assert "not yet ingested" in repo.failures[0][1]
    assert len(ingestion.edit_calls) == 1
    # The real inbox re-claims failed rows (attempt-capped): once the
    # original message lands, the next cycle applies the edit and
    # completes the claim — the edit is never silently lost.


async def test_protocol_edit_stale_target_completes_claim() -> None:
    """A stale edit (a same-or-newer edit already applied) is a
    completed no-op — nothing to retry."""
    repo = FakeRepository([_bot_edit_row()])
    ingestion = FakeIngestion()
    ingestion.edit_status = "stale"
    processed = await _consumer(
        repo, FakeConnections(_stored_connection()), ingestion
    ).run_once()

    assert processed == 1
    assert len(repo.completed) == 1
    assert repo.failures == []
    assert len(ingestion.edit_calls) == 1


async def test_private_chat_protocol_edit_is_applied() -> None:
    """Generic edit support: a MESSAGE_EDIT of a private (non-bot)
    conversation is applied to its target — never ingested as a new
    conversational message."""
    row = _inbox_message(
        {
            "Info": {
                "Chat": "61280626974807@lid",
                "IsFromMe": False,
                "IsGroup": False,
                "Type": "text",
            },
            "Message": {
                "protocolMessage": {
                    "key": {"remoteJid": "61280626974807@lid", "id": "3AF0"},
                    "type": "MESSAGE_EDIT",
                    "editedMessage": {"conversation": "edited human text"},
                }
            },
            "IsReal": False,
        },
        message_id="HE-1",
    )
    repo = FakeRepository([row])
    ingestion = FakeIngestion()
    processed = await _consumer(
        repo, FakeConnections(_stored_connection()), ingestion
    ).run_once()

    assert processed == 1
    assert len(repo.completed) == 1
    assert ingestion.calls == []
    assert len(ingestion.edit_calls) == 1
    event = ingestion.edit_calls[0][0]
    assert event.edit_target_id == "3AF0"
    assert event.text == "edited human text"


async def test_newsletter_protocol_edit_keeps_historical_ingestion() -> None:
    """Scope: newsletter channels are one-way — a MESSAGE_EDIT of a
    channel keeps the historical behavior (ingested as a content-free
    OTHER event, never applied)."""
    row = _inbox_message(
        {
            "Info": {
                "Chat": "120363402083931628@newsletter",
                "IsFromMe": False,
                "IsGroup": False,
                "Type": "text",
            },
            "Message": {
                "protocolMessage": {
                    "key": {
                        "remoteJid": "120363402083931628@newsletter",
                        "id": "N-1",
                    },
                    "type": "MESSAGE_EDIT",
                    "editedMessage": {"conversation": "edited post"},
                }
            },
            "IsReal": False,
        },
        message_id="NE-1",
    )
    repo = FakeRepository([row])
    ingestion = FakeIngestion()
    processed = await _consumer(
        repo, FakeConnections(_stored_connection()), ingestion
    ).run_once()

    assert processed == 1
    assert len(repo.completed) == 1
    assert len(ingestion.calls) == 1
    assert ingestion.edit_calls == []
    assert ingestion.calls[0][0].text is None
    assert ingestion.calls[0][0].kind.value == "other"


# --- Edit outcome classification, diagnostics and retry exhaustion ------------


class FakePipelineEvents:
    def __init__(self, *, fail: bool = False) -> None:
        self.events: list[Any] = []
        self.fail = fail

    async def record(self, event: Any) -> None:
        if self.fail:
            raise RuntimeError("telemetry unavailable")
        self.events.append(event)


def _outcome_row(
    suppress_reason: str, *, message_id: str = "X-1", chat: str = "972502024942@g.us"
) -> WahaInboxMessage:
    """A sanitized stable-mode row carrying an explicit edit outcome."""
    return _inbox_message(
        {
            "Info": {"Chat": chat, "IsFromMe": False, "IsGroup": True},
            "EchoStable": {"suppress": suppress_reason},
        },
        message_id=message_id,
    )


async def test_edit_outcome_rows_complete_with_distinct_diagnostics() -> None:
    """An edit that can never be applied (missing target, encrypted,
    unresolved, unsupported or malformed) completes its claim with an
    explicit machine-readable outcome and a diagnostic pipeline event —
    durably received, never routed, and never counted in the history-sync
    suppression bucket."""
    events = FakePipelineEvents()
    rows = [
        _outcome_row("edit_missing_target", message_id="X-1"),
        _outcome_row("edit_encrypted", message_id="X-2"),
        _outcome_row("edit_unresolved", message_id="X-3"),
        _outcome_row("edit_unsupported", message_id="X-4"),
        _outcome_row("edit_malformed", message_id="X-5"),
    ]
    repo = FakeRepository(rows)
    consumer = WahaMessageConsumer(
        repo,  # type: ignore[arg-type]
        FakeConnections(_stored_connection()),  # type: ignore[arg-type]
        FakeIngestion(),  # type: ignore[arg-type]
        pipeline_events=events,  # type: ignore[arg-type]
    )
    processed = await consumer.run_once()

    assert processed == 5
    assert {c.message.message_id for c in repo.completed} == {
        "X-1",
        "X-2",
        "X-3",
        "X-4",
        "X-5",
    }
    assert repo.failures == []
    statuses = sorted(event.status for event in events.events)
    assert statuses == [
        "edit_encrypted",
        "edit_malformed",
        "edit_missing_target",
        "edit_unresolved",
        "edit_unsupported",
    ]
    for event in events.events:
        assert event.event_name == "waha.edit.outcome"
        assert event.pipeline == "waha_ingestion"
        # Dimensions only: no message/user/chat identifiers, never content.
        assert set(event.metadata) == {"chat_namespace"}
        assert event.metadata["chat_namespace"] == "group"


async def test_edit_outcome_rows_need_no_connection() -> None:
    """Edit-outcome rows complete without any session-connection
    resolution — nothing is routed, scheduled or enriched."""
    repo = FakeRepository([_outcome_row("edit_encrypted")])
    ingestion = FakeIngestion()
    processed = await _consumer(repo, FakeConnections(None), ingestion).run_once()

    assert processed == 1
    assert len(repo.completed) == 1
    assert ingestion.calls == []
    assert ingestion.edit_calls == []


async def test_stable_excluded_chat_suppression_stays_suppressed() -> None:
    """The stable-mode chat-level exclusion marker (never an edit
    outcome) keeps the historical suppression path — the
    ``edit_``-prefix branch never swallows it."""
    repo = FakeRepository([_outcome_row("excluded_chat")])
    processed = await _consumer(repo, FakeConnections(None), FakeIngestion()).run_once()

    assert processed == 1
    assert len(repo.completed) == 1


async def test_missing_edit_target_retries_with_exhaustion_event() -> None:
    """A missing original message keeps the durable retry; the FINAL
    allowed attempt surfaces a retry-exhausted diagnostic event so an
    edit whose original never arrives is visible in operations (never
    invisibly dropped)."""
    events = FakePipelineEvents()
    repo = FakeRepository()
    repo.preclaimed.append(
        ClaimedWahaMessage(
            message=_bot_edit_row(), revision=1, worker_id="w", attempt_count=10
        )
    )
    ingestion = FakeIngestion()
    ingestion.edit_status = "missing"
    consumer = WahaMessageConsumer(
        repo,  # type: ignore[arg-type]
        FakeConnections(_stored_connection()),  # type: ignore[arg-type]
        ingestion,  # type: ignore[arg-type]
        max_attempts=10,
        pipeline_events=events,  # type: ignore[arg-type]
    )

    processed = await consumer.run_once()

    assert processed == 0
    assert repo.completed == []
    assert len(repo.failures) == 1
    assert "not yet ingested" in repo.failures[0][1]
    exhausted = [
        e for e in events.events if e.event_name == "waha.edit.retry_exhausted"
    ]
    assert len(exhausted) == 1
    assert exhausted[0].status == "failed"
    assert exhausted[0].metadata["outcome"] == "edit_missing_original"
    assert exhausted[0].metadata["attempt_count"] == 10
    assert exhausted[0].metadata["chat_namespace"] == "bot"


async def test_missing_edit_target_intermediate_retry_records_no_event() -> None:
    """Intermediate retries stay quiet (the failed row plus the backlog
    stats already surface them) — only exhaustion emits an event."""
    events = FakePipelineEvents()
    repo = FakeRepository()
    repo.preclaimed.append(
        ClaimedWahaMessage(
            message=_bot_edit_row(), revision=1, worker_id="w", attempt_count=3
        )
    )
    ingestion = FakeIngestion()
    ingestion.edit_status = "missing"
    consumer = WahaMessageConsumer(
        repo,  # type: ignore[arg-type]
        FakeConnections(_stored_connection()),  # type: ignore[arg-type]
        ingestion,  # type: ignore[arg-type]
        max_attempts=10,
        pipeline_events=events,  # type: ignore[arg-type]
    )

    await consumer.run_once()

    assert events.events == []
    assert len(repo.failures) == 1


async def test_edit_targeting_history_suppressed_original_exhausts_visibly() -> None:
    """An edit whose target original was history-sync-suppressed (never
    persisted — the suppression happens before any message row) keeps
    retrying durably and surfaces the retry-exhausted diagnostic: the
    target will never arrive, so the exhaustion event is the visible
    record that potentially meaningful edit content was not applied
    (never silently dropped, never classified contentless)."""
    events = FakePipelineEvents()
    repo = FakeRepository()
    repo.preclaimed.append(
        ClaimedWahaMessage(
            message=_bot_edit_row(), revision=1, worker_id="w", attempt_count=10
        )
    )
    ingestion = FakeIngestion()
    ingestion.edit_status = "missing"
    consumer = WahaMessageConsumer(
        repo,  # type: ignore[arg-type]
        FakeConnections(_stored_connection()),  # type: ignore[arg-type]
        ingestion,  # type: ignore[arg-type]
        max_attempts=10,
        pipeline_events=events,  # type: ignore[arg-type]
    )

    await consumer.run_once()

    assert repo.completed == []
    exhausted = [
        e for e in events.events if e.event_name == "waha.edit.retry_exhausted"
    ]
    assert len(exhausted) == 1
    assert exhausted[0].metadata["outcome"] == "edit_missing_original"


async def test_applied_and_stale_edits_emit_outcome_events_before_completion() -> None:
    """Successful and stale edits emit the same structured
    ``waha.edit.outcome`` event as the diagnostic classes — recorded
    BEFORE the claim completes, so a crash between the two can only
    replay the event (at-least-once), never lose it."""
    events = FakePipelineEvents()
    repo = FakeRepository([_bot_edit_row("E-1"), _bot_edit_row("E-2")])
    ingestion = FakeIngestion()
    ingestion.edit_statuses = ["applied", "stale"]
    consumer = WahaMessageConsumer(
        repo,  # type: ignore[arg-type]
        FakeConnections(_stored_connection()),  # type: ignore[arg-type]
        ingestion,  # type: ignore[arg-type]
        pipeline_events=events,  # type: ignore[arg-type]
    )

    processed = await consumer.run_once()

    assert processed == 2
    assert len(repo.completed) == 2
    statuses = [event.status for event in events.events]
    assert statuses == ["applied", "stale"]
    for event in events.events:
        assert event.event_name == "waha.edit.outcome"
        assert event.pipeline == "waha_ingestion"
        assert set(event.metadata) == {"chat_namespace", "empty_content"}
        assert event.metadata["chat_namespace"] == "bot"
    assert events.events[0].metadata["empty_content"] is False


async def test_edit_outcome_event_precedes_completion_crash_window() -> None:
    """Durable-by-ordering: if the claim completion is lost after the
    outcome event was recorded (the crash window), the event is already
    durable and the row stays retryable — the diagnostic can never
    silently disappear."""
    events = FakePipelineEvents()
    repo = FakeRepository()
    repo.preclaimed.append(
        ClaimedWahaMessage(
            message=_bot_edit_row(), revision=1, worker_id="w", attempt_count=1
        )
    )
    repo.complete_result = False  # the completion is lost (crash window)
    ingestion = FakeIngestion()
    consumer = WahaMessageConsumer(
        repo,  # type: ignore[arg-type]
        FakeConnections(_stored_connection()),  # type: ignore[arg-type]
        ingestion,  # type: ignore[arg-type]
        pipeline_events=events,  # type: ignore[arg-type]
    )

    processed = await consumer.run_once()

    assert processed == 0
    # The completion was lost, so the row stays retryable...
    assert repo.completed == []
    assert len(repo.failures) == 1
    # ...but the outcome event was already recorded BEFORE the
    # completion attempt — the diagnostic survives the crash window.
    assert len(events.events) == 1
    assert events.events[0].event_name == "waha.edit.outcome"
    assert events.events[0].status == "applied"


async def test_edit_outcome_telemetry_failure_keeps_row_retryable() -> None:
    """A telemetry failure on an edit outcome never silently drops the
    diagnostic: the claim is NOT completed, the row is marked failed
    (immediately re-claimable) so the retry re-records the event when
    telemetry recovers — the unresolved edit cannot disappear from the
    operational counters."""
    events = FakePipelineEvents(fail=True)
    repo = FakeRepository([_outcome_row("edit_encrypted", message_id="X-9")])
    consumer = WahaMessageConsumer(
        repo,  # type: ignore[arg-type]
        FakeConnections(_stored_connection()),  # type: ignore[arg-type]
        FakeIngestion(),  # type: ignore[arg-type]
        pipeline_events=events,  # type: ignore[arg-type]
    )

    processed = await consumer.run_once()

    assert processed == 0
    assert repo.completed == []
    assert len(repo.failures) == 1
    assert "telemetry unavailable" in repo.failures[0][1]
    assert events.events == []


async def test_consumer_without_telemetry_sink_still_completes() -> None:
    """No configured telemetry sink: nothing to make durable — the
    outcome completes normally (the diagnostic-ordering guarantee
    applies only when a sink exists)."""
    repo = FakeRepository([_outcome_row("edit_unresolved", message_id="X-8")])
    processed = await _consumer(repo, FakeConnections(None), FakeIngestion()).run_once()

    assert processed == 1
    assert len(repo.completed) == 1
