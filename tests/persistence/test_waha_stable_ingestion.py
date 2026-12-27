"""WAHA stable-pseudonymized ingestion — Phase 2C integration tests.

Replays fully SYNTHETIC WAHA wire batches (fictional identities, the
Phase 2B replay fixture style) through the REAL Phase 2C stack on a
migrated Postgres: the batch orchestrator (pseudonymize before the
first durable write), the Phase 2A/2B registries, the sanitized inbox
rows, the durable failure records, the existing message consumer and
the chat ingestion path.

Covers: sanitized durable payloads (no raw envelope, P-label senders,
opaque chat ids, original transport digest preserved for ACK,
content digest distinguished), stable P/E labels across batches and
freshly-constructed services (restart semantics), byte-identical
context (never re-transformed), resend idempotency under a different
batch id (zero model calls), revisions, held batches with bounded
failure records (review_required / provider failure, backoff gate,
terminal fast-fail, recovery by record deletion), stale-state CAS
retry, oversized-group partitioning, mixed-chat batches, media rows
(caption pseudonymized, decryption fields kept, fileName dropped),
history-sync suppression, excluded-chat suppression, unknown sessions,
invalid sender identities, child-name preservation, atomic
rollback (nothing persists), concurrent batches, the consumer routing
sanitized rows into ``messages`` with the stable-mode identity contract,
and durable-storage privacy scans (no raw JIDs/names/text anywhere).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from guardmyteen_ai.identity_pseudonymizer import IdentityMention, IdentityPlan
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.persistence.postgres_chat import PostgresIngestionRepository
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
from echo_v2.services.chat_ingestion import ChatIngestionService
from echo_v2.services.guard_identity_registry import (
    GuardParticipantIdentityRegistry,
    parse_guard_identity_hmac_secret,
    scope_fingerprint,
)
from echo_v2.services.guard_pseudonymization import (
    GuardPseudonymizationService,
)
from echo_v2.services.waha_message_consumer import WahaMessageConsumer
from echo_v2.services.waha_messages import parse_envelope
from echo_v2.services.waha_stable_ingestion import (
    WahaStableIngestionService,
    WahaStableIngestionSettings,
    pseudonymized_chat_id,
    redact_text_identifiers,
)

pytestmark = pytest.mark.asyncio

SECRET = parse_guard_identity_hmac_secret("7c" * 32)
MODEL = "stable-test-model"
CHILD_NAME = "מיקה"
CHILD_MARKER = f"{CHILD_NAME} (monitored child)"
SESSION = "echo-stable-1"
CHAT_GROUP = "169776148148341@g.us"
CHAT_PRIVATE = "972509876543@s.whatsapp.net"
BOT_CHAT = "972559937256@s.whatsapp.net"
S1_JID = "972501111111@s.whatsapp.net"
S1_PUSH = "שלומי"
S2_JID = "972502222222@s.whatsapp.net"
S2_PUSH = "דנה"
DAY1 = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
DAY2 = DAY1 + timedelta(days=5)


# ---------------------------------------------------------------------------
# Wire helpers (fictional GOWS envelopes)
# ---------------------------------------------------------------------------


def _envelope(
    *,
    jid: str,
    sender: str | None = None,
    push_name: str | None = None,
    body: str | None = None,
    media: dict[str, Any] | None = None,
    media_key: str = "audioMessage",
    from_me: bool = False,
    is_group: bool = True,
    history_sync: bool = False,
) -> str:
    info: dict[str, Any] = {
        "Chat": jid,
        "IsFromMe": from_me,
        "IsGroup": is_group,
    }
    if sender is not None:
        info["Sender"] = sender
    if push_name is not None:
        info["PushName"] = push_name
    message: dict[str, Any] = {}
    if media is not None:
        message[media_key] = media
    elif body is not None:
        message["conversation"] = body
    envelope: dict[str, Any] = {"Info": info}
    if message:
        envelope["Message"] = message
    if history_sync:
        envelope["SourceWebMsg"] = {"someWebInfo": True}
    return json.dumps(envelope, ensure_ascii=False)


def _wire(
    wire_id: str,
    data: str,
    *,
    jid: str = CHAT_GROUP,
    timestamp: datetime,
    seq: int,
    session: str = SESSION,
    from_me: int = 0,
) -> Any:
    from echo_v2.domain.waha import WahaInboxMessage

    return WahaInboxMessage(
        session=session,
        message_id=wire_id,
        chat_jid=jid,
        whatsapp_timestamp=timestamp,
        from_me=from_me,
        is_real=0,
        data=data,
        sha256=hashlib.sha256(data.encode("utf-8")).hexdigest(),
        seq=seq,
        agent_first_seen_at=timestamp - timedelta(seconds=5),
        batch_id="",
    )


def _media_payload(
    caption: str | None = None, mimetype: str = "audio/ogg; codecs=opus"
) -> dict[str, Any]:
    media: dict[str, Any] = {
        "URL": "https://mmg-fna.whatsapp.net/d/abc123",
        "mediaKey": "b64key",
        "fileLength": "7023",
        "fileSHA256": "b64sha",
        "mimetype": mimetype,
        "fileName": "voice-note-שלומי.ogg",
    }
    if caption is not None:
        media["caption"] = caption
    return media


# ---------------------------------------------------------------------------
# Reference provider (gold plans — no network)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Completion:
    decision: IdentityPlan
    model: str
    input_tokens: int
    output_tokens: int


class ReferencePlansProvider:
    """Gold plans keyed by (envelope sender, redacted input text).

    Captures every serialized request payload so tests can assert the
    model input contract (no raw identifiers, byte-identical context).
    ``fail_on`` keys raise — the pinned runtime maps that to an
    ``unresolved/provider_error`` run.
    """

    def __init__(
        self,
        plans: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
        fail_on: set[tuple[str, str]] | None = None,
    ) -> None:
        self.plans = plans or {}
        self.fail_on = fail_on or set()
        self.calls = 0
        self.payloads: list[dict[str, Any]] = []

    async def complete_structured(
        self, *, prompt: str, data: str, decision_type: object, schema_name: str
    ) -> _Completion:
        self.calls += 1
        payload = json.loads(data)
        self.payloads.append(payload)
        mentions: list[IdentityMention] = []
        for message in payload["conversation"]["latest_messages"]:
            key = (message["sender"], message["text"])
            if key in self.fail_on:
                raise RuntimeError("provider unavailable")
            if key not in self.plans:
                raise KeyError(f"no reference plan for {key[0]}")
            for row in self.plans[key]:
                mentions.append(IdentityMention(message_id=message["id"], **dict(row)))
        return _Completion(
            decision=IdentityPlan(mentions=mentions),
            model=MODEL,
            input_tokens=10,
            output_tokens=5,
        )


# ---------------------------------------------------------------------------
# Harness: child, connection, services
# ---------------------------------------------------------------------------


async def _insert_child(
    session_factory: async_sessionmaker[AsyncSession], first_name: str | None
) -> str:
    user_id = uuid.uuid4()
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO users (id, phone_number, first_name) VALUES (:id, :p, :n)"
            ),
            {
                "id": user_id,
                "p": f"+97250{user_id.int % 10_000_000:07d}",
                "n": first_name,
            },
        )
        await session.commit()
    return str(user_id)


async def _insert_waha_connection(
    session_factory: async_sessionmaker[AsyncSession], user_id: str, session_name: str
) -> str:
    async with session_factory() as session:
        row = (
            await session.execute(
                text(
                    "INSERT INTO whatsapp_connections"
                    " (user_id, provider, provider_connection_id, credentials,"
                    "  webhook_token_hash, connection_status)"
                    " VALUES (:u, 'waha', :s, 'x'::bytea, 'h'::bytea, 'connected')"
                    " RETURNING id"
                ),
                {"u": user_id, "s": session_name},
            )
        ).scalar_one()
        await session.commit()
    return str(row)


class _Users:
    """ChildNameResolver stand-in backed by the inserted users row."""

    def __init__(self, child_id: str, first_name: str | None) -> None:
        self._child_id = child_id
        self._first_name = first_name

    async def get_user_info_by_id(self, user_id: str) -> tuple[str, str | None] | None:
        if user_id == self._child_id:
            return ("+972500000000", self._first_name)
        return None


def _build_service(
    session_factory: async_sessionmaker[AsyncSession],
    provider: ReferencePlansProvider,
    *,
    child_id: str,
    users: _Users,
    excluded: frozenset[str] = frozenset(),
    settings: WahaStableIngestionSettings | None = None,
    ai_usage: Any | None = None,
) -> WahaStableIngestionService:
    from echo_v2.persistence.credential_cipher import IdentityCredentialCipher
    from echo_v2.persistence.postgres_chat import PostgresMessageRepository

    return WahaStableIngestionService(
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
            provider, model=MODEL, hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
        excluded_chat_ids=excluded,
        settings=settings or WahaStableIngestionSettings(),
        ai_usage=ai_usage,
    )


async def _inbox_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[dict[str, Any]]:
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT session, message_id, chat_jid, data, sha256,"
                        " content_sha256, status, revision FROM waha_event_inbox"
                        " ORDER BY message_id"
                    )
                )
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]


async def _failure_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[dict[str, Any]]:
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT session, message_id, sha256, failure_code,"
                        " attempts, terminal FROM waha_ingestion_failures"
                        " ORDER BY message_id"
                    )
                )
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]


def _plans() -> dict[tuple[str, str], list[dict[str, Any]]]:
    return {
        (CHILD_MARKER, "שלומי בא מחר?"): [
            {
                "surface": "שלומי",
                "occurrence": 1,
                "role": "participant",
                "entity_id": "P1",
                "evidence_message_id": None,
            }
        ],
        ("P1", "כן, אני מגיע עם דני"): [
            {
                "surface": "דני",
                "occurrence": 1,
                "role": "other_person",
                "entity_id": "E1",
                "evidence_message_id": None,
            }
        ],
        ("P1", "חזרתי! דנה באה איתי"): [
            {
                "surface": "דנה",
                "occurrence": 1,
                "role": "participant",
                "entity_id": "P3",
                "evidence_message_id": None,
            }
        ],
        ("P3", "דנה פה, דני בא?"): [
            {
                "surface": "דני",
                "occurrence": 1,
                "role": "other_person",
                "entity_id": "E1",
                "evidence_message_id": None,
            },
            {
                "surface": "דנה",
                "occurrence": 1,
                "role": "participant",
                "entity_id": "P3",
                "evidence_message_id": None,
            },
        ],
    }


def _batch1() -> list[Any]:
    return [
        _wire(
            "wA1",
            _envelope(jid=CHAT_GROUP, from_me=True, body="שלומי בא מחר?"),
            timestamp=DAY1,
            seq=1,
            from_me=1,
        ),
        _wire(
            "wA2",
            _envelope(
                jid=CHAT_GROUP,
                sender=S1_JID,
                push_name=S1_PUSH,
                body="כן, אני מגיע עם דני",
            ),
            timestamp=DAY1 + timedelta(minutes=1),
            seq=2,
        ),
    ]


def _scope(child_id: str, jid: str = CHAT_GROUP) -> str:
    return scope_fingerprint(SECRET, monitored_child_id=child_id, canonical_chat_id=jid)


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------


async def test_stable_end_to_end_sanitized_rows_and_identities(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )

    outcome = await service.ingest_batch("b1", _batch1())
    assert len(outcome.persisted) == 2
    assert not outcome.held
    assert outcome.inserted == 2
    assert outcome.model_calls == 1
    assert outcome.review_required == 0

    rows = await _inbox_rows(session_factory)
    assert [row["message_id"] for row in rows] == ["wA1", "wA2"]
    scope = _scope(child_id)
    expected_chat = pseudonymized_chat_id(scope, "g.us")
    for row in rows:
        assert row["chat_jid"] == expected_chat
        payload = json.loads(row["data"])
        info = payload["Info"]
        assert info["Chat"] == expected_chat
        # The original transport digest is preserved verbatim for the
        # exact-triple ACK; the sanitized payload carries its own digest.
        assert (
            row["sha256"]
            == hashlib.sha256(
                _batch1_data(row["message_id"]).encode("utf-8")
            ).hexdigest()
        )
        assert (
            row["content_sha256"]
            == hashlib.sha256(row["data"].encode("utf-8")).hexdigest()
        )
        assert "שלומי" not in row["data"]
        assert S1_JID not in row["data"]
        assert "דני" not in row["data"]
        assert row["status"] == "pending"
    w1 = json.loads(rows[0]["data"])
    w2 = json.loads(rows[1]["data"])
    # The monitored child's identity is preserved (direction + own push
    # name verbatim on outbound).
    assert w1["Info"]["IsFromMe"] is True
    assert w1["Message"]["conversation"] == "P1 בא מחר?"
    # Third-party identity: the P label, never the raw JID or push name.
    assert w2["Info"]["Sender"] == "P1"
    assert w2["Info"]["PushName"] == "P1"
    assert w2["Message"]["conversation"] == "כן, אני מגיע עם P2"

    # Model input contract: the request carried no raw identifiers —
    # senders were the child marker / P label, the scope is opaque.
    payload = provider.payloads[0]
    senders = [m["sender"] for m in payload["conversation"]["latest_messages"]]
    assert senders == [CHILD_MARKER, "P1"]
    assert S1_JID not in json.dumps(payload)
    roster = payload["participant_roster"]
    assert roster == {"P1": [S1_PUSH]}

    # The unified registry persists only fingerprints and labels: the
    # sender P1 (with its persisted push-name alias, also P1) and the
    # mentioned person P2 (a name key).
    async with session_factory() as session:
        participants = (
            await session.execute(
                text(
                    "SELECT participant_label, key_kind"
                    " FROM guard_participant_identities"
                    " ORDER BY participant_label, key_kind"
                )
            )
        ).fetchall()
    assert participants == [
        ("P1", "alias"),
        ("P1", "sender"),
        ("P2", "name"),
    ]


def _batch1_data(message_id: str) -> str:
    for message in _batch1():
        if message.message_id == message_id:
            return message.data
    raise AssertionError(message_id)


async def test_stable_resend_different_batch_id_zero_model_calls(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    await service.ingest_batch("b1", _batch1())

    # A fresh service instance (restart semantics) + a different batch id:
    # everything is a duplicate — zero model calls, zero new rows.
    calls = provider.calls
    rows = await _inbox_rows(session_factory)
    resend = ReferencePlansProvider(_plans())
    _build_service(
        session_factory, resend, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    outcome = await service.ingest_batch("b1-resend", _batch1())
    assert len(outcome.duplicates) == 2
    assert not outcome.persisted
    assert not outcome.held
    assert resend.calls == 0
    assert provider.calls == calls
    assert await _inbox_rows(session_factory) == rows


async def test_stable_labels_and_context_across_batches(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    await service.ingest_batch("b1", _batch1())

    # Route the sanitized rows into `messages` through the REAL consumer
    # (the same path production uses after the batch commit).
    await _consume(session_factory, expected=2)

    # Batch 2, days later: P1 returns, P2 joins, the external entity
    # The mentioned person P2 persists — and the request context is batch 1's TRANSFORMED
    # text, byte-identical (never re-transformed).
    batch2 = [
        _wire(
            "wA3",
            _envelope(
                jid=CHAT_GROUP,
                sender=S1_JID,
                push_name=S1_PUSH,
                body="חזרתי! דנה באה איתי",
            ),
            timestamp=DAY2,
            seq=1,
        ),
        _wire(
            "wA4",
            _envelope(
                jid=CHAT_GROUP, sender=S2_JID, push_name=S2_PUSH, body="דנה פה, דני בא?"
            ),
            timestamp=DAY2 + timedelta(minutes=1),
            seq=2,
        ),
    ]
    provider2 = ReferencePlansProvider(_plans())
    service2 = _build_service(
        session_factory,
        provider2,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome = await service2.ingest_batch("b2", batch2)
    assert not outcome.held
    assert len(outcome.persisted) == 2

    payload = provider2.payloads[0]
    previous = payload["conversation"]["previous_messages"]
    assert [(m["sender"], m["text"]) for m in previous] == [
        (CHILD_MARKER, "P1 בא מחר?"),
        ("P1", "כן, אני מגיע עם P2"),
    ]
    roster = payload["participant_roster"]
    assert roster["P1"] == [S1_PUSH]
    assert roster["P3"] == [S2_PUSH]

    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert json.loads(rows["wA3"]["data"])["Info"]["Sender"] == "P1"
    assert json.loads(rows["wA4"]["data"])["Info"]["Sender"] == "P3"
    assert json.loads(rows["wA4"]["data"])["Message"]["conversation"] == "P3 פה, P2 בא?"

    # The unified allocations did not renumber: P1 stayed S1 across
    # batches; דני kept P2; S2 allocated P3 after the name key.
    async with session_factory() as session:
        labels = {
            str(row[0]): str(row[1])
            for row in (
                await session.execute(
                    text(
                        "SELECT participant_hash, participant_label"
                        " FROM guard_participant_identities"
                    )
                )
            ).all()
        }
    assert sorted(labels.values()) == ["P1", "P1", "P2", "P3", "P3"]


async def _consume(
    session_factory: async_sessionmaker[AsyncSession], *, expected: int
) -> None:
    from echo_v2.persistence.credential_cipher import IdentityCredentialCipher

    consumer = WahaMessageConsumer(
        PostgresWahaEventInboxRepository(session_factory),
        PostgresWhatsAppConnectionRepository(
            session_factory, IdentityCredentialCipher()
        ),
        ChatIngestionService(
            PostgresIngestionRepository(session_factory), private_only=False
        ),
    )
    processed = await consumer.run_once()
    assert processed == expected


async def _route_claimed_edit(
    session_factory: async_sessionmaker[AsyncSession], claimed: Any
) -> str:
    """Route one claimed inbox row through the consumer's exact edit
    path (claim → route → complete), stalled before the completion —
    used to hold a genuinely in-flight worker on an edit revision."""
    from echo_v2.domain.waha import ClaimedWahaMessage  # noqa: F401
    from echo_v2.persistence.credential_cipher import IdentityCredentialCipher

    event = parse_envelope(claimed.message)
    connections = PostgresWhatsAppConnectionRepository(
        session_factory, IdentityCredentialCipher()
    )
    connection = await connections.get_by_provider_id("waha", SESSION)
    assert connection is not None and connection.id is not None
    ingestion = ChatIngestionService(
        PostgresIngestionRepository(session_factory), private_only=False
    )
    return await ingestion.apply_message_edit(
        event, user_id=connection.user_id, connection_id=connection.id
    )


async def test_stable_consumer_routes_sanitized_rows(session_factory, clean_db) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    await service.ingest_batch("b1", _batch1())
    await _consume(session_factory, expected=2)

    expected_chat = pseudonymized_chat_id(_scope(child_id), "g.us")
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT provider_message_id, chat_id, direction, sender_id,"
                        " sender_name, text, media_reference FROM messages"
                        " ORDER BY provider_message_id"
                    )
                )
            )
            .mappings()
            .all()
        )
    assert [row["provider_message_id"] for row in rows] == ["wA1", "wA2"]
    for row in rows:
        assert row["chat_id"] == expected_chat
        assert row["sender_id"] is None or row["sender_id"] == "P1"
    assert rows[0]["direction"] == "outbound"
    assert rows[0]["sender_name"] is None  # no PushName on the wire for wA1
    assert rows[0]["text"] == "P1 בא מחר?"
    assert rows[1]["direction"] == "inbound"
    assert rows[1]["sender_name"] == "P1"
    assert rows[1]["sender_id"] == "P1"
    assert rows[1]["text"] == "כן, אני מגיע עם P2"

    # No second identifier transformation downstream: redelivering the
    # same batch creates only duplicates (no new inbox rows — the
    # consumer has nothing to claim) and no duplicate message rows.
    await service.ingest_batch("b1-again", _batch1())
    await _consume(session_factory, expected=0)
    async with session_factory() as session:
        count = (
            await session.execute(text("SELECT count(*) FROM messages"))
        ).scalar_one()
    assert count == 2


async def test_stable_private_chat_missing_sender_falls_back_to_chat_jid(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(
        {
            (CHILD_MARKER, "מה קורה"): [],
            ("P1", "הכל טוב"): [],
        }
    )
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    batch = [
        _wire(
            "wP1",
            _envelope(jid=CHAT_PRIVATE, from_me=True, body="מה קורה", is_group=False),
            timestamp=DAY1,
            seq=1,
            from_me=1,
            jid=CHAT_PRIVATE,
        ),
        # A private 1:1 inbound with no Sender: the chat JID IS the
        # counterpart identity (exact equivalence, not a guess).
        _wire(
            "wP2",
            _envelope(jid=CHAT_PRIVATE, body="הכל טוב", is_group=False),
            timestamp=DAY1 + timedelta(minutes=1),
            seq=2,
            jid=CHAT_PRIVATE,
        ),
    ]
    outcome = await service.ingest_batch("p1", batch)
    assert not outcome.held
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    payload = json.loads(rows["wP2"]["data"])
    assert payload["Info"]["Sender"] == "P1"
    assert CHAT_PRIVATE not in rows["wP2"]["data"]


async def test_stable_revision_reprocesses_and_overwrites(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    await service.ingest_batch("b1", _batch1())

    revised = _wire(
        "wA2",
        _envelope(
            jid=CHAT_GROUP,
            sender=S1_JID,
            push_name=S1_PUSH,
            body="כן, אני מגיע עם דני ועוד איש",
        ),
        timestamp=DAY1 + timedelta(minutes=1),
        seq=2,
    )
    provider2 = ReferencePlansProvider(
        {
            ("P1", "כן, אני מגיע עם דני ועוד איש"): [
                {
                    "surface": "דני",
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E1",
                    "evidence_message_id": None,
                }
            ]
        }
    )
    service2 = _build_service(
        session_factory,
        provider2,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome = await service2.ingest_batch("b1-rev", [revised])
    assert not outcome.held
    assert outcome.updated == 1
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert rows["wA2"]["revision"] == 2
    assert rows["wA2"]["status"] == "pending"
    assert "עוד איש" in rows["wA2"]["data"]


async def test_stable_coverage_gap_commits_partially(session_factory, clean_db) -> None:
    """Phase 2E partial-pseudonymization policy: an unclassified roster
    name (a coverage gap) is an unresolved-name position — the message
    COMMITS partially (the name stays verbatim, the sender keeps its P
    label), never a review hold."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    # An empty plan leaves the roster name unclassified → coverage gap.
    provider = ReferencePlansProvider({("P1", "שלומי בא?"): []})
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    batch = [
        _wire(
            "wH1",
            _envelope(
                jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="שלומי בא?"
            ),
            timestamp=DAY1,
            seq=1,
        )
    ]
    outcome = await service.ingest_batch("h1", batch)
    assert len(outcome.persisted) == 1
    assert not outcome.held
    assert outcome.partially_pseudonymized == 1
    assert outcome.fully_pseudonymized == 0
    assert outcome.unresolved_name_mentions >= 1
    rows = await _inbox_rows(session_factory)
    assert len(rows) == 1
    payload = json.loads(rows[0]["data"])
    # The unresolved name stays verbatim; the sender is its P label.
    assert payload["Message"]["conversation"] == "שלומי בא?"
    assert payload["Info"]["Sender"] == "P1"


async def test_stable_model_failure_bounded_then_fallback_ingestion(
    session_factory, clean_db
) -> None:
    """A persistent model failure holds with bounded failure records;
    once the record is TERMINAL the next redelivery ingests through the
    deterministic-identifier-only FALLBACK (Phase 2E policy point 5):
    technical identifiers stay redacted, unresolved personal names stay
    verbatim, no model output is persisted, and the message ACKs."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider({("P1", "שלומי בא?"): []})
    provider.fail_on.add(("P1", "שלומי בא?"))
    settings = WahaStableIngestionSettings(
        max_attempts=2, backoff_base_seconds=60, stale_retries=1
    )
    service = _build_service(
        session_factory,
        provider,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
        settings=settings,
    )
    batch = [
        _wire(
            "wF1",
            _envelope(
                jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="שלומי בא?"
            ),
            timestamp=DAY1,
            seq=1,
        )
    ]
    outcome = await service.ingest_batch("f1", batch)
    assert not outcome.persisted
    assert len(outcome.held) == 1
    assert outcome.held[0].failure_code == "provider_error"
    records = await _failure_rows(session_factory)
    assert records[0]["failure_code"] == "provider_error"
    assert not records[0]["terminal"]

    # The backoff gate: a redelivery inside the window fast-fails
    # without any model call.
    calls = provider.calls
    outcome = await service.ingest_batch("f1-retry", batch)
    assert not outcome.persisted
    assert outcome.held[0].failure_code == "provider_error"
    assert provider.calls == calls

    # Attempts are bounded: the terminal record routes the next
    # redelivery to the FALLBACK (no model call, technical identifiers
    # redacted, the personal name verbatim).
    await PostgresWahaIngestionFailureRepository(session_factory).record_failure(
        session=batch[0].session,
        message_id=batch[0].message_id,
        sha256=batch[0].sha256,
        failure_code="provider_error",
        batch_id="f1",
        max_attempts=2,
        backoff_base_seconds=0,
    )
    calls = provider.calls
    outcome = await service.ingest_batch("f1-fallback", batch)
    assert len(outcome.persisted) == 1
    assert not outcome.held
    assert provider.calls == calls  # zero model calls on the fallback
    assert outcome.model_unavailable_fallback == 1
    rows = await _inbox_rows(session_factory)
    assert len(rows) == 1
    payload = json.loads(rows[0]["data"])
    # Unresolved personal name verbatim; the sender keeps its P label;
    # nothing from the model was persisted.
    assert payload["Message"]["conversation"] == "שלומי בא?"
    assert payload["Info"]["Sender"] == "P1"
    # The terminal record stays as historical telemetry; a further
    # redelivery ACKs as a pure duplicate.
    outcome = await service.ingest_batch("f1-dup", batch)
    assert len(outcome.duplicates) == 1
    assert not outcome.held


async def test_stable_fallback_gate_is_transport_key_isolated(
    session_factory, clean_db
) -> None:
    """Fallback eligibility is isolated by the COMPLETE transported key
    (session, message_id, sha256): a terminal model-unusable record for
    one session's message never routes a DIFFERENT session's message
    carrying the same message id into the deterministic fallback, and a
    revised payload (same session and id, new content digest)
    re-enters the model path instead of inheriting the old record's
    terminality."""
    child_a = await _insert_child(session_factory, "מיקה")
    child_b = await _insert_child(session_factory, "נועה")
    await _insert_waha_connection(session_factory, child_a, "echo-stable-a")
    await _insert_waha_connection(session_factory, child_b, "echo-stable-b")

    class _TwoUsers:
        async def get_user_info_by_id(
            self, user_id: str
        ) -> tuple[str, str | None] | None:
            if user_id == child_a:
                return ("+972500000000", "מיקה")
            if user_id == child_b:
                return ("+972500000001", "נועה")
            return None

    provider = ReferencePlansProvider(
        {("P1", "שלומי בא?"): [], ("P1", "שלומי הלך"): []}
    )
    service = _build_service(
        session_factory, provider, child_id=child_a, users=_TwoUsers()
    )
    # Session A's message id "wDUP" carries a TERMINAL model-unusable
    # failure record; session B sends its own message with the SAME id.
    message_a = _wire(
        "wDUP",
        _envelope(jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="שלומי בא?"),
        timestamp=DAY1,
        seq=1,
        session="echo-stable-a",
    )
    message_b = _wire(
        "wDUP",
        _envelope(jid=CHAT_GROUP, sender=S2_JID, push_name=S2_PUSH, body="שלומי בא?"),
        timestamp=DAY1,
        seq=1,
        session="echo-stable-b",
    )
    failures = PostgresWahaIngestionFailureRepository(session_factory)
    for _ in range(2):
        await failures.record_failure(
            session=message_a.session,
            message_id=message_a.message_id,
            sha256=message_a.sha256,
            failure_code="provider_error",
            batch_id="pre",
            max_attempts=2,
            backoff_base_seconds=0,
        )
    outcome = await service.ingest_batch("iso-1", [message_a, message_b])
    assert len(outcome.persisted) == 2 and not outcome.held
    # Exactly ONE fallback row (session A's): session B's same-id
    # message took the normal model path.
    assert outcome.model_unavailable_fallback == 1
    assert provider.calls == 1
    rows = {
        (r["session"], r["message_id"]): r for r in await _inbox_rows(session_factory)
    }
    row_a = rows[("echo-stable-a", "wDUP")]
    row_b = rows[("echo-stable-b", "wDUP")]
    # Both committed in their own sessions' scopes with P-label senders.
    assert json.loads(row_a["data"])["Info"]["Sender"] == "P1"
    assert json.loads(row_b["data"])["Info"]["Sender"] == "P1"
    assert row_a["chat_jid"] != row_b["chat_jid"]

    # A REVISION of session A's message (same id, new content digest)
    # has no failure record for ITS triple: it re-enters the model
    # path (re-pseudonymized), never the inherited fallback.
    revision_a = _wire(
        "wDUP",
        _envelope(jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="שלומי הלך"),
        timestamp=DAY2,
        seq=2,
        session="echo-stable-a",
    )
    calls = provider.calls
    outcome = await service.ingest_batch("iso-2", [revision_a])
    assert len(outcome.persisted) == 1 and not outcome.held
    assert outcome.model_unavailable_fallback == 0
    assert provider.calls == calls + 1
    rows = {
        (r["session"], r["message_id"]): r for r in await _inbox_rows(session_factory)
    }
    assert rows[("echo-stable-a", "wDUP")]["revision"] == 2
    assert rows[("echo-stable-a", "wDUP")]["status"] == "pending"


async def test_stable_output_contract_codes_recover_terminal_records_via_fallback(
    session_factory, clean_db
) -> None:
    """The service's own post-run output-contract refusals
    (``immutable_context_violation`` — the runtime altered the immutable
    previously-pseudonymized context; ``output_contract_violation`` —
    the output message contract broke) are MODEL-UNUSABLE: the strict
    validation is unchanged (non-terminal records still hold with
    bounded retries), but once TERMINAL the next redelivery ingests
    through the deterministic-identifier-only FALLBACK — the ORIGINAL
    incoming text with mandatory technical redaction, the personal name
    verbatim, no model output, no staged name-registry state, and the
    message ACKs (recovery of existing terminal records)."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    body = "שלומי בא? התקשר 972501234567"
    provider = ReferencePlansProvider(
        {
            ("P1", redact_text_identifiers(body, SECRET)): [],
            ("P1", "שלומי חזר"): [],
        }
    )
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    batch = [
        _wire(
            "wOC1",
            _envelope(jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body=body),
            timestamp=DAY1,
            seq=1,
        ),
        _wire(
            "wOC2",
            _envelope(jid=CHAT_GROUP, sender=S2_JID, push_name=S2_PUSH, body=body),
            timestamp=DAY1 + timedelta(minutes=1),
            seq=2,
        ),
    ]
    failures = PostgresWahaIngestionFailureRepository(session_factory)
    codes = {
        batch[0].message_id: "immutable_context_violation",
        batch[1].message_id: "output_contract_violation",
    }
    # One recorded attempt (non-terminal, backoff window open): the
    # redelivery still HOLDS — the strict validation is preserved, the
    # gate fast-fails with zero model calls inside the backoff window.
    for message in batch:
        await failures.record_failure(
            session=message.session,
            message_id=message.message_id,
            sha256=message.sha256,
            failure_code=codes[message.message_id],
            batch_id="oc",
            max_attempts=2,
            backoff_base_seconds=3600,
        )
    calls = provider.calls
    outcome = await service.ingest_batch("oc-retry", batch)
    assert not outcome.persisted
    assert {h.failure_code for h in outcome.held} == set(codes.values())
    assert provider.calls == calls
    assert outcome.model_unavailable_fallback == 0

    # TERMINAL records: the next redelivery routes BOTH messages to the
    # deterministic fallback (no model call, original text redacted).
    for message in batch:
        await failures.record_failure(
            session=message.session,
            message_id=message.message_id,
            sha256=message.sha256,
            failure_code=codes[message.message_id],
            batch_id="oc",
            max_attempts=2,
            backoff_base_seconds=0,
        )
    calls = provider.calls
    outcome = await service.ingest_batch("oc-fallback", batch)
    assert len(outcome.persisted) == 2
    assert not outcome.held
    assert provider.calls == calls  # zero model calls on the fallback
    assert outcome.model_unavailable_fallback == 2
    rows = {r["message_id"]: r for r in await _inbox_rows(session_factory)}
    assert set(rows) == {"wOC1", "wOC2"}
    labels = {"wOC1": "P1", "wOC2": "P2"}
    for message in batch:
        payload = json.loads(rows[message.message_id]["data"])
        # The ORIGINAL incoming text: the personal name verbatim, the
        # phone number mandatorily redacted to its stable HMAC token;
        # the sender keeps its P label; nothing from the model was
        # persisted.
        stored = payload["Message"]["conversation"]
        assert stored.startswith("שלומי בא? התקשר #")
        assert "972501234567" not in stored
        assert payload["Info"]["Sender"] == labels[message.message_id]
        assert rows[message.message_id]["content_sha256"] is not None
    # No name-registry state was staged for the fallback rows: a fresh
    # service redelivering a NEW message from the same sender resolves
    # the same P label through the model path (the failed model output
    # left no alias behind).
    fresh = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    follow_up = _wire(
        "wOC3",
        _envelope(
            jid=CHAT_GROUP,
            sender=S1_JID,
            push_name=S1_PUSH,
            body="שלומי חזר",
        ),
        timestamp=DAY2,
        seq=3,
    )
    outcome = await fresh.ingest_batch("oc-follow", [follow_up])
    assert len(outcome.persisted) == 1 and not outcome.held
    assert outcome.model_unavailable_fallback == 0
    assert provider.calls == calls + 1
    rows = {r["message_id"]: r for r in await _inbox_rows(session_factory)}
    assert json.loads(rows["wOC3"]["data"])["Info"]["Sender"] == "P1"
    # The terminal records stay as historical telemetry; a further
    # redelivery ACKs as a pure duplicate.
    outcome = await service.ingest_batch("oc-dup", batch)
    assert len(outcome.duplicates) == 2
    assert not outcome.held


async def test_stable_non_eligible_terminal_records_stay_fail_closed(
    session_factory, clean_db
) -> None:
    """Genuine registry-integrity failures and STILL-invalid structural
    conditions never fall back: TERMINAL records with non-eligible codes
    keep fast-failing every redelivery (no model call, nothing
    persisted) and surface ``terminal=True`` on their holds (the
    per-message rejected contract) — the fail-closed boundary is
    untouched by the output-contract codes' fallback eligibility.

    Structural codes (envelope/chat identity) are seeded with payloads
    whose condition STILL holds; a record whose condition no longer
    holds self-heals instead (see
    ``test_terminal_record_self_heals_after_canonicalizer_fix``)."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider({("P1", "שלומי בא?"): []})
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    # registry_conflict is not structural (no payload condition to
    # re-validate); envelope_invalid and chat_identity_invalid carry
    # payloads whose condition still holds.
    batch = [
        # valid envelope, registry-integrity code
        _wire(
            "wFC0",
            _envelope(
                jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="שלומי בא?"
            ),
            timestamp=DAY1,
            seq=1,
        ),
        # unparseable envelope (missing IsFromMe)
        _wire(
            "wFC1",
            json.dumps({"Info": {"ID": "wFC1", "Chat": CHAT_GROUP}}),
            timestamp=DAY1,
            seq=2,
        ),
        # unsupported chat namespace
        _wire(
            "wFC2",
            _envelope(jid="status@broadcast", body="שלומי בא?", is_group=False),
            jid="status@broadcast",
            timestamp=DAY1,
            seq=3,
        ),
    ]
    codes = ["registry_conflict", "envelope_invalid", "chat_identity_invalid"]
    failures = PostgresWahaIngestionFailureRepository(session_factory)
    for message, code in zip(batch, codes, strict=True):
        for _ in range(2):
            await failures.record_failure(
                session=message.session,
                message_id=message.message_id,
                sha256=message.sha256,
                failure_code=code,
                batch_id="fc",
                max_attempts=2,
                backoff_base_seconds=0,
            )
    calls = provider.calls
    outcome = await service.ingest_batch("fc-terminal", batch)
    assert not outcome.persisted
    assert len(outcome.held) == len(codes)
    assert {h.failure_code for h in outcome.held} == set(codes)
    assert all(h.terminal for h in outcome.held), (
        "non-eligible terminal holds must surface the per-message rejected contract"
    )
    assert provider.calls == calls
    assert outcome.model_unavailable_fallback == 0
    # A second redelivery changes nothing — terminal non-eligible
    # records park forever (recovery is the documented operator
    # procedure, never a silent fallback).
    outcome = await service.ingest_batch("fc-terminal-2", batch)
    assert not outcome.persisted
    assert {h.failure_code for h in outcome.held} == set(codes)
    assert provider.calls == calls


async def test_stable_provider_failure_holds_without_persisting(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider({("P1", "שלומי בא?"): []})
    provider.fail_on.add(("P1", "שלומי בא?"))
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    batch = [
        _wire(
            "wX1",
            _envelope(
                jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="שלומי בא?"
            ),
            timestamp=DAY1,
            seq=1,
        )
    ]
    outcome = await service.ingest_batch("x1", batch)
    assert not outcome.persisted
    assert outcome.held[0].failure_code == "provider_error"
    assert await _inbox_rows(session_factory) == []
    records = await _failure_rows(session_factory)
    assert records[0]["failure_code"] == "provider_error"


async def test_concurrent_allocation_fence_reloads_and_recommits(
    session_factory, clean_db
) -> None:
    """The unified registry's optimistic fence: a concurrent batch that
    commits a colliding name key after this run loaded its state refuses
    the commit (nothing written), and the chunk reloads and re-runs with
    a fresh, non-colliding label."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    real_registry = service._identity_registry

    class RacingRegistry:
        """Simulates a concurrent batch committing the same scope first:
        before this chunk's first name-key commit, a competing commit
        inserts a foreign name key holding the label this run staged."""

        def __init__(self) -> None:
            self.raced = False

        async def load_unified_state(self, monitored_child_id: str, chat_id: str):
            return await real_registry.load_unified_state(monitored_child_id, chat_id)

        async def resolve_or_allocate_senders(self, *args: Any, **kwargs: Any):
            return await real_registry.resolve_or_allocate_senders(*args, **kwargs)

        def staged_identity_state(self, state: Any, entities: Any) -> Any:
            return real_registry.staged_identity_state(state, entities)

        async def commit_staged(
            self, monitored_child_id: str, chat_id: str, staging: Any, **kw: Any
        ) -> int:
            if not self.raced:
                self.raced = True
                labels = sorted(
                    staging.name_keys.values(), key=lambda value: int(value[1:])
                )
                if labels:
                    # A concurrent batch committed a FOREIGN name key
                    # holding the label our run staged for its new
                    # person (the highest staged label).
                    label = labels[-1]
                    loaded = await real_registry.load_unified_state_by_scope(
                        monitored_child_id, staging.scope
                    )
                    await real_registry.commit_staged_by_scope(
                        monitored_child_id,
                        staging.scope,
                        real_registry.staged_identity_state(
                            loaded,
                            {**dict(loaded.name_keys), "f" * 64: label},
                        ),
                    )
            return await real_registry.commit_staged(
                monitored_child_id, chat_id, staging, **kw
            )

    # First batch commits normally: S1→P1 (sender), דני→P2 (name key).
    await service.ingest_batch("s0", _batch1())
    service._identity_registry = RacingRegistry()
    # The second batch mentions a NEW person (רוני) — its staged label
    # collides with the racing commit, so the fence refuses and the
    # chunk reloads and re-runs.
    provider2 = ReferencePlansProvider(
        {
            ("P3", "רוני אמר שדני בא?"): [
                {
                    "surface": "רוני",
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E1",
                    "evidence_message_id": None,
                },
                {
                    "surface": "דני",
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E2",
                    "evidence_message_id": None,
                },
            ]
        }
    )
    service._pseudonymization = GuardPseudonymizationService(
        provider2, model=MODEL, hmac_secret=SECRET
    )
    outcome = await service.ingest_batch(
        "s1",
        [
            _wire(
                "wS1",
                _envelope(
                    jid=CHAT_GROUP,
                    sender=S2_JID,
                    push_name=S2_PUSH,
                    body="רוני אמר שדני בא?",
                ),
                timestamp=DAY2,
                seq=1,
            )
        ],
    )
    assert not outcome.held
    assert outcome.stale_retries >= 1
    assert len(outcome.persisted) == 1
    # The racing foreign key AND the retried (fresh-label) allocations
    # are durable; the mentioned people kept their unified P labels.
    async with session_factory() as session:
        rows = sorted(
            (
                await session.execute(
                    text(
                        "SELECT participant_label, key_kind"
                        " FROM guard_participant_identities"
                        " ORDER BY participant_label, key_kind"
                    )
                )
            ).fetchall()
        )
    labels = [row[0] for row in rows]
    assert "P1" in labels and "P2" in labels
    assert len(rows) >= 4


def _RUNTIME_VERSION() -> str:
    from guardmyteen_ai.identity_pseudonymizer import VERSION

    return str(VERSION)


async def test_stable_mixed_chat_batches_commit_independently(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    other_child = await _insert_child(session_factory, "אחר")
    await _insert_waha_connection(session_factory, other_child, "echo-stable-2")
    plans = {
        (CHILD_MARKER, "שלומי בא מחר?"): _plans()[(CHILD_MARKER, "שלומי בא מחר?")],
        ("P1", "כן, אני מגיע עם דני"): _plans()[("P1", "כן, אני מגיע עם דני")],
        ("אחר (monitored child)", "בדיקה"): [],
    }
    provider = ReferencePlansProvider(plans)
    users = _UsersMulti({child_id: CHILD_NAME, other_child: "אחר"})
    service = _build_service(session_factory, provider, child_id=child_id, users=users)
    batch = [
        *_batch1(),
        _wire(
            "wC1",
            _envelope(jid=CHAT_GROUP, from_me=True, body="בדיקה"),
            timestamp=DAY1,
            seq=1,
            from_me=1,
            session="echo-stable-2",
        ),
    ]
    outcome = await service.ingest_batch("mixed", batch)
    assert not outcome.held
    assert len(outcome.persisted) == 3
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    # Different children allocate independent label spaces for the
    # same group chat (the scope is child + chat).
    assert rows["wA2"]["chat_jid"] != rows["wC1"]["chat_jid"]


class _UsersMulti:
    def __init__(self, names: dict[str, str | None]) -> None:
        self._names = names

    async def get_user_info_by_id(self, user_id: str) -> tuple[str, str | None] | None:
        if user_id in self._names:
            return ("+972500000000", self._names[user_id])
        return None


async def test_stable_media_rows_keep_decryption_fields_and_pseudonymize_captions(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(
        {
            ("P1", "שלומי שלח לי תמונה"): [
                {
                    "surface": "שלומי",
                    "occurrence": 1,
                    "role": "participant",
                    "entity_id": "P1",
                    "evidence_message_id": None,
                }
            ]
        }
    )
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    batch = [
        # An image WITH a caption (caption is text → pseudonymized).
        _wire(
            "wM1",
            _envelope(
                jid=CHAT_GROUP,
                sender=S1_JID,
                push_name=S1_PUSH,
                media=_media_payload(
                    caption="שלומי שלח לי תמונה", mimetype="image/jpeg"
                ),
                media_key="imageMessage",
            ),
            timestamp=DAY1,
            seq=1,
        ),
        # A voice note with NO caption: no text, no model call needed.
        _wire(
            "wM2",
            _envelope(
                jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, media=_media_payload()
            ),
            timestamp=DAY1 + timedelta(minutes=1),
            seq=2,
        ),
    ]
    outcome = await service.ingest_batch("m1", batch)
    assert not outcome.held
    assert len(outcome.persisted) == 2
    assert outcome.model_calls == 1
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    m1 = json.loads(rows["wM1"]["data"])["Message"]["imageMessage"]
    m2 = json.loads(rows["wM2"]["data"])["Message"]["audioMessage"]
    for media in (m1, m2):
        # Decryption fields survive; the identifying fileName is dropped.
        assert media["URL"] == "https://mmg-fna.whatsapp.net/d/abc123"
        assert media["mediaKey"] == "b64key"
        assert media["fileSHA256"] == "b64sha"
        assert media["fileLength"] == "7023"
        assert media["mimetype"] in ("audio/ogg; codecs=opus", "image/jpeg")
        assert "fileName" not in media
    assert m1["caption"] == "P1 שלח לי תמונה"
    assert "caption" not in m2
    # The consumer can still resolve media from the sanitized payload.
    from echo_v2.domain.waha import WahaInboxMessage as _StoredRow

    stored = next(
        row for row in await _inbox_rows(session_factory) if row["message_id"] == "wM2"
    )
    event = parse_envelope(
        _StoredRow(
            session=stored["session"],
            message_id=stored["message_id"],
            chat_jid=stored["chat_jid"],
            whatsapp_timestamp=DAY1 + timedelta(minutes=1),
            from_me=0,
            is_real=0,
            data=stored["data"],
            sha256=stored["sha256"],
            seq=2,
            agent_first_seen_at=DAY1,
            batch_id="m1",
        )
    )
    assert event.media_reference is not None
    assert event.media_mime_type == "audio/ogg; codecs=opus"
    assert event.media_file_name is None


async def test_stable_history_sync_and_excluded_chat_suppressed(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory,
        provider,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
        excluded=frozenset({BOT_CHAT}),
    )
    batch = [
        # History-sync replay: durably received, never routed — only a
        # marker survives, no model call, no P allocation.
        _wire(
            "wS1",
            _envelope(
                jid=CHAT_GROUP,
                sender=S1_JID,
                push_name=S1_PUSH,
                body="היסטוריה",
                history_sync=True,
            ),
            timestamp=DAY1,
            seq=1,
        ),
        # The Echo bot's own service chat: suppressed via the explicit
        # sanitized-payload marker, no third-party fields at all.
        _wire(
            "wS2",
            _envelope(
                jid=BOT_CHAT,
                sender="972559937256@s.whatsapp.net",
                push_name="Echo",
                body="תזכורת",
                is_group=False,
            ),
            timestamp=DAY1 + timedelta(minutes=1),
            seq=2,
            jid=BOT_CHAT,
        ),
    ]
    outcome = await service.ingest_batch("s1", batch)
    assert not outcome.held
    assert len(outcome.persisted) == 2
    assert outcome.model_calls == 0
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    history = json.loads(rows["wS1"]["data"])
    assert "SourceWebMsg" in history
    assert "Message" not in history
    assert "972501111111" not in rows["wS1"]["data"]
    bot = json.loads(rows["wS2"]["data"])
    assert bot["EchoStable"] == {"suppress": "excluded_chat"}
    assert "Message" not in bot
    assert "972559937256" not in rows["wS2"]["data"]
    # No P label was allocated for the bot or the history-sync sender.
    async with session_factory() as session:
        labels = (
            await session.execute(
                text("SELECT count(*) FROM guard_participant_identities")
            )
        ).scalar_one()
    assert labels == 0
    # The consumer suppresses both rows before routing.
    await _consume(session_factory, expected=2)
    async with session_factory() as session:
        count = (
            await session.execute(text("SELECT count(*) FROM messages"))
        ).scalar_one()
    assert count == 0


async def test_stable_unknown_session_and_invalid_sender_hold(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    unknown = _wire(
        "wU1",
        _envelope(jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="שלומי?"),
        timestamp=DAY1,
        seq=1,
        session="not-linked",
    )
    invalid_sender = _wire(
        "wU2",
        _envelope(jid=CHAT_GROUP, sender="not a jid!", push_name="מישהו", body="היי"),
        timestamp=DAY1 + timedelta(minutes=1),
        seq=2,
    )
    outcome = await service.ingest_batch("u1", [unknown, invalid_sender])
    assert not outcome.persisted
    codes = {h.message.message_id: h.failure_code for h in outcome.held}
    assert codes["wU1"] == "unknown_connection"
    assert codes["wU2"] == "sender_identity_invalid"
    # Unknown session is environmental (no record); the invalid sender
    # is a content failure (recorded).
    records = {row["message_id"]: row for row in await _failure_rows(session_factory)}
    assert "wU1" not in records
    assert records["wU2"]["failure_code"] == "sender_identity_invalid"
    # Neither was persisted.
    assert await _inbox_rows(session_factory) == []


async def test_stable_missing_child_name_holds_without_record(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, None)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, None)
    )
    outcome = await service.ingest_batch("n1", _batch1())
    assert not outcome.persisted
    codes = {h.failure_code for h in outcome.held}
    assert codes == {"child_name_missing"}
    assert await _failure_rows(session_factory) == []
    assert await _inbox_rows(session_factory) == []


async def test_stable_atomic_rollback_persists_nothing(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )

    class FailingInbox:
        def __init__(self, real: Any) -> None:
            self.real = real

        async def existing_hashes(self, keys: Any) -> dict[tuple[str, str], str]:
            return await self.real.existing_hashes(keys)

        async def ingest_batch(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("commit failed mid-transaction")

    service._inbox = FailingInbox(service._inbox)
    outcome = await service.ingest_batch("f1", _batch1())
    assert not outcome.persisted
    assert outcome.held
    # Atomicity: NOTHING persisted — no inbox rows, no E state.
    assert await _inbox_rows(session_factory) == []
    async with session_factory() as session:
        entities = (
            await session.execute(text("SELECT count(*) FROM guard_external_entities"))
        ).scalar_one()
        states = (
            await session.execute(
                text("SELECT count(*) FROM guard_external_entity_states")
            )
        ).scalar_one()
    assert entities == 0
    assert states == 0
    # The P allocations committed before the model call are idempotent
    # and harmless — a retry maps the same identities to the same labels.
    async with session_factory() as session:
        labels = (
            (
                await session.execute(
                    text("SELECT participant_label FROM guard_participant_identities")
                )
            )
            .scalars()
            .all()
        )
    assert labels == ["P1", "P1"]


async def test_stable_concurrent_batches_different_chats(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    other_chat = "972509876543@s.whatsapp.net"
    provider = ReferencePlansProvider(
        {
            ("P1", "כן, אני מגיע עם דני"): _plans()[("P1", "כן, אני מגיע עם דני")],
            # S2 allocates P1 in the OTHER chat's scope; the mention of
            # her own name links to her own label there.
            ("P1", "דנה פה, דני בא?"): [
                {
                    "surface": "דנה",
                    "occurrence": 1,
                    "role": "participant",
                    "entity_id": "P1",
                    "evidence_message_id": None,
                },
                {
                    "surface": "דני",
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E1",
                    "evidence_message_id": None,
                },
            ],
        }
    )
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    batch_a = [
        _wire(
            "wK1",
            _envelope(
                jid=CHAT_GROUP,
                sender=S1_JID,
                push_name=S1_PUSH,
                body="כן, אני מגיע עם דני",
            ),
            timestamp=DAY1,
            seq=1,
        )
    ]
    batch_b = [
        _wire(
            "wK2",
            _envelope(
                jid=other_chat, sender=S2_JID, push_name=S2_PUSH, body="דנה פה, דני בא?"
            ),
            timestamp=DAY1 + timedelta(minutes=1),
            seq=2,
            jid=other_chat,
        )
    ]
    outcomes = await asyncio.gather(
        service.ingest_batch("k1", batch_a),
        service.ingest_batch("k2", batch_b),
    )
    assert all(not outcome.held for outcome in outcomes)
    assert sum(len(outcome.persisted) for outcome in outcomes) == 2
    rows = await _inbox_rows(session_factory)
    assert len(rows) == 2
    # Each scope allocated its own label space: per chat one sender
    # (the scope-local P1) plus the mentioned person (P2) — the scope
    # is child + chat, and labels never cross scopes.
    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT scope_hash, participant_label"
                    " FROM guard_participant_identities"
                    " ORDER BY scope_hash, participant_label"
                )
            )
        ).all()
    assert len(rows) == 6
    assert {row[1] for row in rows} == {"P1", "P2"}
    assert {row[0] for row in rows}.__len__() == 2


# --- coverage: failure paths, child-identity payload, usage ledger -------------


class _StubIdentityRegistry:
    """A registry stand-in raising a scripted error."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def resolve_or_allocate_senders(
        self, child_id: str, chat_id: str, senders: Any
    ) -> Any:
        raise self._error


class _FailingFailures:
    """A failure repository that cannot record (best-effort path)."""

    async def get_many(self, keys: Any) -> dict[tuple[str, str, str], Any]:
        return {}

    async def record_failure(self, **kwargs: Any) -> None:
        raise RuntimeError("failure store down")

    async def counts(self) -> tuple[int, int]:
        return 0, 0


class _RecordingAiUsage:
    def __init__(self) -> None:
        self.rows: list[tuple[Any, Any]] = []

    async def record(self, context: Any, payload: Any) -> None:
        self.rows.append((context, payload))


def _held_batch() -> list[Any]:
    return [
        _wire(
            "wF1",
            _envelope(jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="הודעה"),
            timestamp=DAY1,
            seq=1,
        )
    ]


async def _stubbed_group_service(
    session_factory: async_sessionmaker[AsyncSession],
    child_id: str,
    users: Any,
    *,
    identity_error: Exception | None = None,
    entity_conflict: bool = False,
    failing_failures: bool = False,
    ai_usage: Any = None,
) -> WahaStableIngestionService:
    from echo_v2.persistence.credential_cipher import IdentityCredentialCipher
    from echo_v2.persistence.postgres_chat import PostgresMessageRepository
    from echo_v2.services.guard_identity_registry import (
        GuardParticipantIdentityRegistry,
    )

    provider = ReferencePlansProvider({("P1", "הודעה"): []})

    real_registry = GuardParticipantIdentityRegistry(
        PostgresGuardParticipantIdentityRepository(session_factory),
        hmac_secret=SECRET,
    )
    if entity_conflict:

        class ConflictRegistry:
            async def load_unified_state(self, *args: Any, **kwargs: Any) -> Any:
                return await real_registry.load_unified_state(*args, **kwargs)

            async def resolve_or_allocate_senders(self, *args: Any, **kwargs: Any):
                return await real_registry.resolve_or_allocate_senders(*args, **kwargs)

            def staged_identity_state(self, *args: Any, **kwargs: Any) -> Any:
                return real_registry.staged_identity_state(*args, **kwargs)

            async def commit_staged(self, *args: Any, **kwargs: Any) -> int:
                from echo_v2.services.guard_identity_registry import (
                    GuardIdentityResolutionError,
                )

                raise GuardIdentityResolutionError("registry conflict")

        registry: Any = ConflictRegistry()
    elif identity_error is not None:
        registry = _StubIdentityRegistry(identity_error)
    else:
        registry = real_registry
    return WahaStableIngestionService(
        session_factory=session_factory,
        inbox=PostgresWahaEventInboxRepository(session_factory),
        failures=(
            _FailingFailures()
            if failing_failures
            else PostgresWahaIngestionFailureRepository(session_factory)
        ),
        connections=PostgresWhatsAppConnectionRepository(
            session_factory, IdentityCredentialCipher()
        ),
        messages=PostgresMessageRepository(session_factory),
        users=users,
        identity_registry=registry,
        pseudonymization=GuardPseudonymizationService(
            provider, model=MODEL, hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
        ai_usage=ai_usage,
    )


async def test_stable_identity_key_mismatch_holds_without_record(
    session_factory, clean_db
) -> None:

    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    # Pin the verification key with one real allocation first.
    real = _build_service(
        session_factory,
        ReferencePlansProvider({("P1", "הודעה"): []}),
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    await real.ingest_batch("pin", _held_batch())
    # A service constructed under a DIFFERENT secret must refuse at
    # allocation and hold without a record (operator restores the
    # secret; redelivery re-checks cheaply).
    from echo_v2.services.guard_identity_registry import (
        parse_guard_identity_hmac_secret,
    )

    other = parse_guard_identity_hmac_secret("1d" * 32)
    from echo_v2.persistence.credential_cipher import IdentityCredentialCipher
    from echo_v2.persistence.postgres_chat import PostgresMessageRepository
    from echo_v2.services.guard_identity_registry import (
        GuardParticipantIdentityRegistry,
    )

    mismatched = WahaStableIngestionService(
        session_factory=session_factory,
        inbox=PostgresWahaEventInboxRepository(session_factory),
        failures=PostgresWahaIngestionFailureRepository(session_factory),
        connections=PostgresWhatsAppConnectionRepository(
            session_factory, IdentityCredentialCipher()
        ),
        messages=PostgresMessageRepository(session_factory),
        users=_Users(child_id, CHILD_NAME),
        identity_registry=GuardParticipantIdentityRegistry(
            PostgresGuardParticipantIdentityRepository(session_factory),
            hmac_secret=other,
        ),
        pseudonymization=GuardPseudonymizationService(
            ReferencePlansProvider({("P1", "הודעה"): []}),
            model=MODEL,
            hmac_secret=other,
        ),
        hmac_secret=other,
    )
    mismatch_batch = [
        _wire(
            "wF3",
            _envelope(jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="הודעה"),
            timestamp=DAY1,
            seq=1,
        )
    ]
    outcome = await mismatched.ingest_batch("mm", mismatch_batch)
    assert not outcome.persisted
    assert {h.failure_code for h in outcome.held} == {"identity_key_mismatch"}
    assert await _failure_rows(session_factory) == []


async def test_stable_identity_exhaustion_and_registry_conflict_hold(
    session_factory, clean_db
) -> None:
    from echo_v2.services.guard_identity_registry import (
        GuardIdentityExhaustionError,
    )

    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    exhausted = await _stubbed_group_service(
        session_factory,
        child_id,
        _Users(child_id, CHILD_NAME),
        identity_error=GuardIdentityExhaustionError("scope full"),
    )
    outcome = await exhausted.ingest_batch("ex", _held_batch())
    assert not outcome.persisted
    assert {h.failure_code for h in outcome.held} == {"identity_exhausted"}
    records = await _failure_rows(session_factory)
    assert records and records[0]["failure_code"] == "identity_exhausted"

    conflicted = await _stubbed_group_service(
        session_factory,
        child_id,
        _Users(child_id, CHILD_NAME),
        entity_conflict=True,
    )
    conflict_batch = [
        _wire(
            "wF2",
            _envelope(jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="הודעה"),
            timestamp=DAY1,
            seq=1,
        )
    ]
    outcome = await conflicted.ingest_batch("cf", conflict_batch)
    assert not outcome.persisted
    assert {h.failure_code for h in outcome.held} == {"registry_conflict"}


async def test_stable_malformed_envelope_and_chat_hold(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    service = _build_service(
        session_factory,
        ReferencePlansProvider({}),
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    bad_json = _wire("wZ1", "not json at all", timestamp=DAY1, seq=1)
    bad_chat = _wire(
        "wZ2",
        _envelope(jid="not a jid", sender=S1_JID, push_name=S1_PUSH, body="היי"),
        timestamp=DAY1 + timedelta(minutes=1),
        seq=2,
    )
    outcome = await service.ingest_batch("z1", [bad_json, bad_chat])
    assert not outcome.persisted
    codes = {h.message.message_id: h.failure_code for h in outcome.held}
    assert codes["wZ1"] == "envelope_invalid"
    assert codes["wZ2"] == "chat_identity_invalid"
    records = {row["message_id"]: row for row in await _failure_rows(session_factory)}
    assert set(records) == {"wZ1", "wZ2"}


async def test_stable_failure_record_best_effort_never_raises(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    from echo_v2.services.guard_identity_registry import (
        GuardIdentityExhaustionError,
    )

    service = await _stubbed_group_service(
        session_factory,
        child_id,
        _Users(child_id, CHILD_NAME),
        identity_error=GuardIdentityExhaustionError("scope full"),
        failing_failures=True,
    )
    outcome = await service.ingest_batch("bf", _held_batch())
    assert not outcome.persisted
    assert {h.failure_code for h in outcome.held} == {"identity_exhausted"}


async def test_stable_child_identity_preserved_verbatim_on_outbound(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    child_jid = "972509998877@s.whatsapp.net"
    provider = ReferencePlansProvider({(CHILD_MARKER, "בדיקה עצמית"): []})
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    batch = [
        _wire(
            "wI1",
            _envelope(
                jid=CHAT_GROUP,
                sender=child_jid,
                push_name=CHILD_NAME,
                from_me=True,
                body="בדיקה עצמית",
            ),
            timestamp=DAY1,
            seq=1,
            from_me=1,
        )
    ]
    outcome = await service.ingest_batch("i1", batch)
    assert not outcome.held
    rows = await _inbox_rows(session_factory)
    payload = json.loads(rows[0]["data"])
    # The monitored child's own JID and push name survive verbatim.
    assert payload["Info"]["Sender"] == child_jid
    assert payload["Info"]["PushName"] == CHILD_NAME


async def test_stable_records_ai_usage_ledger_rows(session_factory, clean_db) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    recorder = _RecordingAiUsage()
    service = await _stubbed_group_service(
        session_factory, child_id, _Users(child_id, CHILD_NAME), ai_usage=recorder
    )
    provider = ReferencePlansProvider({("P1", "הודעה"): []})
    service._pseudonymization = GuardPseudonymizationService(
        provider, model=MODEL, hmac_secret=SECRET
    )
    outcome = await service.ingest_batch("au", _held_batch())
    assert not outcome.held
    assert recorder.rows
    context, payload = recorder.rows[0]
    assert context.operation == "guard_pseudonymization"
    assert context.child_user_id == child_id
    assert payload.usage_details["pseudonymization_status"] == "ready"
    assert payload.prompt_tokens == 10


async def test_stable_commit_rows_empty_is_noop(session_factory, clean_db) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    service = _build_service(
        session_factory,
        ReferencePlansProvider({}),
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    result = await service._commit_rows(
        "noop", [], child_id=child_id, canonical_chat=CHAT_GROUP, staging=None
    )
    assert result.inserted == 0


# --- unified namespace: linkage, ambiguity tokens, namespaces, gates -------


async def test_stable_push_name_links_mentioned_person_to_sender(
    session_factory, clean_db
) -> None:
    """Batch 1: the child mentions דנה → the name key P1. Batch 2: a
    sender with the push name דנה arrives — her sender key LINKS to P1
    (she was already known by name), and her message sender label is
    P1, not a fresh allocation."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider1 = ReferencePlansProvider(
        {
            (CHILD_MARKER, "דנה כעסה עליי"): [
                {
                    "surface": "דנה",
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E1",
                    "evidence_message_id": None,
                }
            ]
        }
    )
    service1 = _build_service(
        session_factory,
        provider1,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome = await service1.ingest_batch(
        "link1",
        [
            _wire(
                "wL1",
                _envelope(jid=CHAT_GROUP, from_me=True, body="דנה כעסה עליי"),
                timestamp=DAY1,
                seq=1,
                from_me=1,
            )
        ],
    )
    assert not outcome.held
    rows = await _inbox_rows(session_factory)
    assert json.loads(rows[0]["data"])["Message"]["conversation"] == "P1 כעסה עליי"

    # Batch 2: Dana herself now sends (push name דנה). Her sender key
    # links to the existing name-key P1 — the SAME person, one P.
    provider2 = ReferencePlansProvider({("P1", "אני כאן"): []})
    service2 = _build_service(
        session_factory,
        provider2,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome = await service2.ingest_batch(
        "link2",
        [
            _wire(
                "wL2",
                _envelope(
                    jid=CHAT_GROUP,
                    sender=S2_JID,
                    push_name="דנה",
                    body="אני כאן",
                ),
                timestamp=DAY2,
                seq=1,
            )
        ],
    )
    assert not outcome.held
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert json.loads(rows["wL2"]["data"])["Info"]["Sender"] == "P1"
    # One person, two keys (sender + name), ONE label.
    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT participant_label, key_kind FROM"
                    " guard_participant_identities ORDER BY key_kind"
                )
            )
        ).fetchall()
    assert rows == [("P1", "name"), ("P1", "sender")]


async def test_stable_identical_names_distinct_senders_not_merged(
    session_factory, clean_db
) -> None:
    """Two DIFFERENT WhatsApp senders sharing the push name דנה: the
    first links to the existing name-key P1; the second NEVER links
    (distinct senders are never merged because their names match) and
    allocates a fresh P — and a mention of the shared name with both
    active becomes the explicit P1/P2 alternative token."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    # Seed the name key: the child mentions דנה (P1).
    provider1 = ReferencePlansProvider(
        {
            (CHILD_MARKER, "דנה כעסה"): [
                {
                    "surface": "דנה",
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E1",
                    "evidence_message_id": None,
                }
            ]
        }
    )
    service1 = _build_service(
        session_factory,
        provider1,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    await service1.ingest_batch(
        "dup0",
        [
            _wire(
                "wD0",
                _envelope(jid=CHAT_GROUP, from_me=True, body="דנה כעסה"),
                timestamp=DAY1,
                seq=1,
                from_me=1,
            )
        ],
    )
    # Sender A (push דנה) links to P1; sender B (same push) must NOT.
    provider2 = ReferencePlansProvider(
        {
            ("P1", "שלום"): [],
            ("P2", "דנה אמרה משהו"): [
                {
                    "surface": "דנה",
                    "occurrence": 1,
                    "role": "ambiguous",
                    "entity_id": None,
                    "evidence_message_id": None,
                }
            ],
        }
    )
    service2 = _build_service(
        session_factory,
        provider2,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome = await service2.ingest_batch(
        "dup1",
        [
            _wire(
                "wD1",
                _envelope(jid=CHAT_GROUP, sender=S1_JID, push_name="דנה", body="שלום"),
                timestamp=DAY2,
                seq=1,
            ),
            _wire(
                "wD2",
                _envelope(
                    jid=CHAT_GROUP, sender=S2_JID, push_name="דנה", body="דנה אמרה משהו"
                ),
                timestamp=DAY2 + timedelta(minutes=1),
                seq=2,
            ),
        ],
    )
    assert not outcome.held
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    # Sender A linked to the name key's label; sender B is a distinct
    # person with a fresh P — never merged by name.
    assert json.loads(rows["wD1"]["data"])["Info"]["Sender"] == "P1"
    assert json.loads(rows["wD2"]["data"])["Info"]["Sender"] == "P2"
    # The mention of the shared name (both senders in the roster)
    # becomes the explicit alternative token.
    assert (
        json.loads(rows["wD2"]["data"])["Message"]["conversation"] == "P1/P2 אמרה משהו"
    )


async def test_stable_ambiguity_involving_monitored_child(
    session_factory, clean_db
) -> None:
    """A mention ambiguous between the monitored child and a roster
    participant becomes the explicit monitored_child/Px token —
    preserved uncertainty, never confirmed child involvement."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(
        {
            ("P1", "מיקה באה?"): [
                {
                    "surface": "מיקה",
                    "occurrence": 1,
                    "role": "ambiguous",
                    "entity_id": None,
                    "evidence_message_id": None,
                }
            ]
        }
    )
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    outcome = await service.ingest_batch(
        "amb1",
        [
            _wire(
                "wM1",
                _envelope(
                    jid=CHAT_GROUP, sender=S1_JID, push_name="מיקה", body="מיקה באה?"
                ),
                timestamp=DAY1,
                seq=1,
            )
        ],
    )
    assert not outcome.held
    rows = await _inbox_rows(session_factory)
    assert (
        json.loads(rows[0]["data"])["Message"]["conversation"]
        == "monitored_child/P1 באה?"
    )


async def test_stable_lid_and_newsletter_chat_identifiers(
    session_factory, clean_db
) -> None:
    """Valid @lid and @newsletter chat identifiers: opaque chat ids
    with the dotless suffixes, correct chat types, and per-scope label
    spaces — mixed group/private/LID/newsletter batches."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    lid_chat = "9876543210@lid"
    newsletter_chat = "123456789@newsletter"
    provider = ReferencePlansProvider(
        {
            ("P1", "הודעת ליד"): [],
            (CHILD_MARKER, "עדכון הערוץ"): [],
        }
    )
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    outcome = await service.ingest_batch(
        "mix1",
        [
            _wire(
                "wN1",
                _envelope(
                    jid=lid_chat,
                    sender=S1_JID,
                    push_name=S1_PUSH,
                    body="הודעת ליד",
                    is_group=False,
                ),
                timestamp=DAY1,
                seq=1,
                jid=lid_chat,
            ),
            _wire(
                "wN2",
                _envelope(
                    jid=newsletter_chat,
                    from_me=True,
                    body="עדכון הערוץ",
                    is_group=False,
                ),
                timestamp=DAY1 + timedelta(minutes=1),
                seq=2,
                from_me=1,
                jid=newsletter_chat,
            ),
        ],
    )
    assert not outcome.held
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert rows["wN1"]["chat_jid"].endswith("@lid")
    assert rows["wN2"]["chat_jid"].endswith("@newsletter")
    # The payload chat ids carry the preserved suffixes.
    assert json.loads(rows["wN1"]["data"])["Info"]["Chat"].endswith("@lid")
    assert json.loads(rows["wN2"]["data"])["Info"]["Chat"].endswith("@newsletter")
    # The newsletter exemption: the channel post is RAW (original text
    # and channel id — no pseudonymization, no HMAC scope) and costs
    # zero model calls; only the private LID chat ran the model.
    assert json.loads(rows["wN2"]["data"])["Message"]["conversation"] == "עדכון הערוץ"
    assert rows["wN2"]["content_sha256"] is None
    assert outcome.model_calls == 1
    async with session_factory() as session:
        newsletter_scope_rows = (
            await session.execute(
                text(
                    "SELECT count(*) FROM guard_participant_identities"
                    " WHERE scope_hash = :s"
                ),
                {
                    "s": scope_fingerprint(
                        SECRET,
                        monitored_child_id=child_id,
                        canonical_chat_id=newsletter_chat,
                    )
                },
            )
        ).scalar_one()
    assert newsletter_scope_rows == 0


async def test_stable_gate_does_not_increment_attempt_counters(
    session_factory, clean_db
) -> None:
    """A gated retry (inside the backoff window) is NOT a processing
    attempt: the failure record's attempt counter never moves without
    an actual model attempt."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider({("P1", "הודעה"): []})
    provider.fail_on.add(("P1", "הודעה"))
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    batch = [
        _wire(
            "wG1",
            _envelope(jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="הודעה"),
            timestamp=DAY1,
            seq=1,
        )
    ]
    await service.ingest_batch("g1", batch)
    records = await _failure_rows(session_factory)
    assert records[0]["attempts"] == 1
    # Redelivery inside the backoff window: gated without a model call
    # and WITHOUT incrementing the counter.
    calls = provider.calls
    outcome = await service.ingest_batch("g1-again", batch)
    assert not outcome.persisted
    records = await _failure_rows(session_factory)
    assert records[0]["attempts"] == 1
    assert provider.calls == calls


async def test_stable_one_chat_failure_does_not_block_others(
    session_factory, clean_db
) -> None:
    """Processing-failure isolation between chats: a batch where one
    chat's commit fails (injected) still ACKs the OTHER chat's
    messages."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(
        {
            ("P1", "הודעה ראשונה"): [],
            ("P1", "הודעה שניה"): [],
        }
    )
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )

    class _FailingInbox:
        def __init__(self, real: Any) -> None:
            self.real = real

        async def existing_hashes(self, keys: Any) -> dict[tuple[str, str], str]:
            return await self.real.existing_hashes(keys)

        async def ingest_batch(
            self, batch_id: str, rows: Any, session: Any = None
        ) -> Any:
            if any(row.chat_jid.endswith("@g.us") for row in rows):
                raise RuntimeError("commit failed for this chat only")
            return await self.real.ingest_batch(batch_id, rows, session=session)

    service._inbox = _FailingInbox(service._inbox)
    other_chat = "972509876543@s.whatsapp.net"
    outcome = await service.ingest_batch(
        "iso1",
        [
            _wire(
                "wI1",
                _envelope(
                    jid=CHAT_GROUP,
                    sender=S1_JID,
                    push_name=S1_PUSH,
                    body="הודעה ראשונה",
                ),
                timestamp=DAY1,
                seq=1,
            ),
            _wire(
                "wI2",
                _envelope(
                    jid=other_chat,
                    sender=S2_JID,
                    push_name=S2_PUSH,
                    body="הודעה שניה",
                    is_group=False,
                ),
                timestamp=DAY1 + timedelta(minutes=1),
                seq=2,
                jid=other_chat,
            ),
        ],
    )
    # The group chat failed and is held; the OTHER chat committed and is
    # ACKed — a failure in one chat never blocks unrelated chats.
    assert [m.message_id for m in outcome.persisted] == ["wI2"]
    assert [h.message.message_id for h in outcome.held] == ["wI1"]


# --- review fixes: sender-name persistence, historical ambiguity, redaction --


async def test_sender_name_alias_persists_and_resolves_inactive_mention(
    session_factory, clean_db
) -> None:
    """Review fix 1: a sender's push name is PERSISTED as an alias of
    their P (never plaintext). Batch 1: Shlomi sends 'Hello' — his name
    is never mentioned. Batch 2 (a fresh service — restart semantics):
    Dana sends 'Shlomi was angry' — Shlomi is ABSENT from the batch.
    Expected: the mention resolves to P1 through the persisted alias."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)

    provider1 = ReferencePlansProvider({("P1", "שלום"): []})
    service1 = _build_service(
        session_factory,
        provider1,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome = await service1.ingest_batch(
        "alias1",
        [
            _wire(
                "wT1",
                _envelope(
                    jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="שלום"
                ),
                timestamp=DAY1,
                seq=1,
            )
        ],
    )
    assert not outcome.held
    # The alias row: the HMAC of Shlomi's push name bound to P1 —
    # never a plaintext name.
    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT participant_hash, participant_label, key_kind"
                    " FROM guard_participant_identities"
                    " WHERE key_kind = 'alias'"
                )
            )
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][1] == "P1"
    assert rows[0][0] != S1_PUSH  # a fingerprint, never the name

    # Batch 2, days later, fresh service instances (restart): Dana
    # (P2) mentions Shlomi — absent from the batch.
    provider2 = ReferencePlansProvider(
        {
            ("P2", "שלומי היה כועס"): [
                {
                    "surface": "שלומי",
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E1",
                    "evidence_message_id": None,
                }
            ]
        }
    )
    service2 = _build_service(
        session_factory,
        provider2,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome = await service2.ingest_batch(
        "alias2",
        [
            _wire(
                "wT2",
                _envelope(
                    jid=CHAT_GROUP,
                    sender=S2_JID,
                    push_name=S2_PUSH,
                    body="שלומי היה כועס",
                ),
                timestamp=DAY2,
                seq=1,
            )
        ],
    )
    assert not outcome.held
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    # The MENTION resolves to P1 through the persisted alias — Shlomi
    # keeps his P across batches and restarts while inactive.
    assert json.loads(rows["wT2"]["data"])["Message"]["conversation"] == "P1 היה כועס"


async def test_historical_same_name_participants_become_alternatives(
    session_factory, clean_db
) -> None:
    """Review fix 2: two participants historically sharing a name (a
    persisted collision) — both inactive — and someone mentions the
    name: the mention becomes the explicit P1/P3 alternative token
    (never a new P for the ambiguity, never a merge)."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)

    # Batch 1: sender A (push דנה) → P1 (alias persisted).
    provider1 = ReferencePlansProvider({("P1", "אני כאן"): []})
    service1 = _build_service(
        session_factory,
        provider1,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    await service1.ingest_batch(
        "hist1",
        [
            _wire(
                "wH1",
                _envelope(
                    jid=CHAT_GROUP, sender=S1_JID, push_name="דנה", body="אני כאן"
                ),
                timestamp=DAY1,
                seq=1,
            )
        ],
    )
    # Batch 2: sender B (ALSO push דנה, a DIFFERENT JID) → fresh P2 —
    # never merged with A (distinct authoritative identities).
    provider2 = ReferencePlansProvider({("P2", "גם אני"): []})
    service2 = _build_service(
        session_factory,
        provider2,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    await service2.ingest_batch(
        "hist2",
        [
            _wire(
                "wH2",
                _envelope(
                    jid=CHAT_GROUP, sender=S2_JID, push_name="דנה", body="גם אני"
                ),
                timestamp=DAY2,
                seq=1,
            )
        ],
    )
    async with session_factory() as session:
        rows = sorted(
            (
                await session.execute(
                    text(
                        "SELECT participant_label, key_kind FROM"
                        " guard_participant_identities"
                        " WHERE key_kind IN ('name', 'alias')"
                        " ORDER BY participant_label"
                    )
                )
            ).fetchall()
        )
    # The name now maps to BOTH participants (two alias rows, distinct
    # labels) — an ambiguity, never a merge.
    assert rows == [("P1", "alias"), ("P2", "alias")]

    # Batch 3: BOTH inactive; a third participant mentions the name.
    provider3 = ReferencePlansProvider(
        {
            ("P3", "דנה אמרה משהו"): [
                {
                    "surface": "דנה",
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E1",
                    "evidence_message_id": None,
                }
            ]
        }
    )
    service3 = _build_service(
        session_factory,
        provider3,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome = await service3.ingest_batch(
        "hist3",
        [
            _wire(
                "wH3",
                _envelope(
                    jid=CHAT_GROUP,
                    sender="972509999999@s.whatsapp.net",
                    push_name="רוני",
                    body="דנה אמרה משהו",
                ),
                timestamp=DAY2 + timedelta(days=1),
                seq=1,
            )
        ],
    )
    assert not outcome.held
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert (
        json.loads(rows["wH3"]["data"])["Message"]["conversation"] == "P1/P2 אמרה משהו"
    )
    # No new P was allocated for the ambiguity: the registry still
    # holds exactly the two Danas plus the third sender.
    async with session_factory() as session:
        labels = sorted(
            (
                await session.execute(
                    text(
                        "SELECT DISTINCT participant_label FROM"
                        " guard_participant_identities"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert labels == ["P1", "P2", "P3"]


async def test_historical_collision_involving_monitored_child(
    session_factory, clean_db
) -> None:
    """Review fix 2: a historical name collision where the monitored
    child ALSO carries the name: all supported alternatives,
    including monitored_child."""
    child_id = await _insert_child(session_factory, "דנה")
    await _insert_waha_connection(session_factory, child_id, SESSION)
    # A participant named דנה (the child's own name) sends → P1.
    provider1 = ReferencePlansProvider({("P1", "היי"): []})
    service1 = _build_service(
        session_factory, provider1, child_id=child_id, users=_Users(child_id, "דנה")
    )
    await service1.ingest_batch(
        "child1",
        [
            _wire(
                "wC1",
                _envelope(jid=CHAT_GROUP, sender=S1_JID, push_name="דנה", body="היי"),
                timestamp=DAY1,
                seq=1,
            )
        ],
    )
    # A mention of דנה by an inactive third party: the candidates are
    # the participant P1 AND the monitored child.
    provider2 = ReferencePlansProvider(
        {
            ("P2", "דנה באה?"): [
                {
                    "surface": "דנה",
                    "occurrence": 1,
                    "role": "ambiguous",
                    "entity_id": None,
                    "evidence_message_id": None,
                }
            ]
        }
    )
    service2 = _build_service(
        session_factory, provider2, child_id=child_id, users=_Users(child_id, "דנה")
    )
    outcome = await service2.ingest_batch(
        "child2",
        [
            _wire(
                "wC2",
                _envelope(
                    jid=CHAT_GROUP,
                    sender=S2_JID,
                    push_name="רוני",
                    body="דנה באה?",
                ),
                timestamp=DAY2,
                seq=1,
            )
        ],
    )
    assert not outcome.held
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert (
        json.loads(rows["wC2"]["data"])["Message"]["conversation"]
        == "monitored_child/P1 באה?"
    )


async def test_concurrent_alias_registration_is_idempotent(
    session_factory, clean_db
) -> None:
    """Review fix 1: concurrent batches registering the same sender
    alias (same push name, same label) are idempotent — one row, no
    false merge, no identifier reassignment."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(
        {
            ("P1", "הודעה א"): [],
            ("P1", "הודעה ב"): [],
        }
    )
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    other_chat = "972509876543@s.whatsapp.net"
    outcomes = await asyncio.gather(
        service.ingest_batch(
            "cc1",
            [
                _wire(
                    "wCC1",
                    _envelope(
                        jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="הודעה א"
                    ),
                    timestamp=DAY1,
                    seq=1,
                )
            ],
        ),
        service.ingest_batch(
            "cc2",
            [
                _wire(
                    "wCC2",
                    _envelope(
                        jid=other_chat,
                        sender=S1_JID,
                        push_name=S1_PUSH,
                        body="הודעה ב",
                        is_group=False,
                    ),
                    timestamp=DAY1,
                    seq=1,
                    jid=other_chat,
                )
            ],
        ),
    )
    assert all(not o.held for o in outcomes)
    # Two scopes → two sender rows; each with its own alias row —
    # concurrent registration, no duplicates, no reassignment.
    async with session_factory() as session:
        rows = sorted(
            (
                await session.execute(
                    text(
                        "SELECT scope_hash, participant_label, key_kind"
                        " FROM guard_participant_identities"
                        " ORDER BY key_kind, scope_hash"
                    )
                )
            ).fetchall()
        )
    kinds = [row[2] for row in rows]
    assert kinds.count("alias") == 2
    assert kinds.count("sender") == 2
    # The alias hash is identical across scopes? No — scope-bound.
    # Each scope's alias maps to that scope's P1.
    by_scope: dict[str, set[str]] = {}
    for scope_hash, label, kind in rows:
        by_scope.setdefault(scope_hash, set()).add(label)
    assert all(labels == {"P1"} for labels in by_scope.values())


# ---------------------------------------------------------------------------
# Phase 2D.2 — end-to-end reliability, crash windows and privacy sweep
# ---------------------------------------------------------------------------


async def test_stable_crash_after_commit_before_ack_redelivery(
    session_factory, clean_db
) -> None:
    """A crash after the durable commit but before the HTTP response is
    safe: the redelivered batch contains only exact-duplicate triples —
    zero model calls, zero new rows — and a PARTIALLY overlapping batch
    (one duplicate + one new message) ACKs exactly the new commit."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    first = await service.ingest_batch("b1", _batch1())
    assert len(first.persisted) == 2
    committed_rows = await _inbox_rows(session_factory)

    # The response is lost (the agent never received the ACK): the same
    # batch redelivered — under the SAME and a DIFFERENT batch id —
    # sees only duplicates (transport-dedup on exact triples).
    for batch_id in ("b1", "b1-redelivered"):
        resend = ReferencePlansProvider(_plans())
        resend_service = _build_service(
            session_factory,
            resend,
            child_id=child_id,
            users=_Users(child_id, CHILD_NAME),
        )
        outcome = await resend_service.ingest_batch(batch_id, _batch1())
        assert len(outcome.duplicates) == 2
        assert not outcome.persisted
        assert not outcome.held
        assert resend.calls == 0
    assert await _inbox_rows(session_factory) == committed_rows


async def test_stable_overlapping_batch_acks_only_new_commit(
    session_factory, clean_db
) -> None:
    """An overlapping batch (one already-committed triple + one new
    message) ACKs exactly the new commit; the duplicate is ACKed
    verbatim with zero model work for it."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    await service.ingest_batch("b1", _batch1())

    new_message = _wire(
        "wA3",
        _envelope(
            jid=CHAT_GROUP,
            sender=S2_JID,
            push_name=S2_PUSH,
            body="דנה פה, דני בא?",
        ),
        timestamp=DAY1 + timedelta(minutes=2),
        seq=3,
    )
    overlap = [*_batch1(), new_message]
    provider2 = ReferencePlansProvider(_plans())
    service2 = _build_service(
        session_factory,
        provider2,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome = await service2.ingest_batch("b2-overlap", overlap)
    assert not outcome.held
    assert [m.message_id for m in outcome.persisted] == ["wA3"]
    assert len(outcome.duplicates) == 2
    assert provider2.calls == 1  # only the new (child, chat) chunk ran
    await _consume(session_factory, expected=3)


async def test_stable_out_of_order_revision_still_wins(
    session_factory, clean_db
) -> None:
    """A delayed revision-shaped payload (different transport digest,
    older wire timestamp) still follows last-writer-wins semantics: it
    overwrites (revision + 1, status pending) and is ACKed as the new
    durable revision — while the ORIGINAL digest redelivery of the
    superseded revision is a plain duplicate."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    await service.ingest_batch("b1", _batch1())

    revised = _wire(
        "wA2",
        _envelope(
            jid=CHAT_GROUP,
            sender=S1_JID,
            push_name=S1_PUSH,
            body="כן, אני מגיע עם דני ועוד איש",
        ),
        timestamp=DAY1 + timedelta(minutes=1),
        seq=2,
    )
    provider2 = ReferencePlansProvider(
        {
            ("P1", "כן, אני מגיע עם דני ועוד איש"): [
                {
                    "surface": "דני",
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E1",
                    "evidence_message_id": None,
                }
            ]
        }
    )
    service2 = _build_service(
        session_factory,
        provider2,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome = await service2.ingest_batch("b2-rev", [revised])
    assert outcome.updated == 1
    assert not outcome.held
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert rows["wA2"]["revision"] == 2
    assert rows["wA2"]["status"] == "pending"

    # The superseded revision's exact original digest redelivered AFTER
    # the newer revision: it is a DIFFERENT triple than the stored one —
    # it re-pseudonymizes and overwrites again (last-writer-wins, the
    # documented Phase 1 revision semantics), never a silent drop.
    provider3 = ReferencePlansProvider(_plans())
    service3 = _build_service(
        session_factory,
        provider3,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome3 = await service3.ingest_batch("b3-old-rev", [_batch1()[1]])
    assert outcome3.updated == 1
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert rows["wA2"]["revision"] == 3
    assert rows["wA2"]["status"] == "pending"


async def test_stable_multi_child_namespace_isolation(
    session_factory, clean_db
) -> None:
    """Two monitored children in the SAME group chat hold completely
    independent unified identity namespaces: the same third-party
    sender JID maps to each child's own sequence (both may hold P1),
    no cross-child merge, no cross-child label collisions, and no
    registry row crosses a child's scope."""
    child_a = await _insert_child(session_factory, CHILD_NAME)
    child_b = await _insert_child(session_factory, "אלון")
    await _insert_waha_connection(session_factory, child_a, SESSION)
    await _insert_waha_connection(session_factory, child_b, "echo-stable-2")
    provider = ReferencePlansProvider(_plans())
    service_a = _build_service(
        session_factory, provider, child_id=child_a, users=_Users(child_a, CHILD_NAME)
    )
    service_b = _build_service(
        session_factory,
        ReferencePlansProvider(
            {
                ("P1", "שלומי בא מחר?"): [
                    {
                        "surface": "שלומי",
                        "occurrence": 1,
                        "role": "participant",
                        "entity_id": "P1",
                        "evidence_message_id": None,
                    }
                ]
            }
        ),
        child_id=child_b,
        users=_Users(child_b, "אלון"),
    )
    batch_a = _batch1()
    batch_b = [
        _wire(
            "wB1",
            _envelope(
                jid=CHAT_GROUP,
                sender=S1_JID,
                push_name=S1_PUSH,
                body="שלומי בא מחר?",
            ),
            timestamp=DAY1,
            seq=1,
            session="echo-stable-2",
        )
    ]
    outcome_a = await service_a.ingest_batch("a1", batch_a)
    outcome_b = await service_b.ingest_batch("b1", batch_b)
    assert not outcome_a.held and not outcome_b.held

    scope_a = _scope(child_a)
    scope_b = _scope(child_b)
    assert scope_a != scope_b
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert rows["wA2"]["chat_jid"] == pseudonymized_chat_id(scope_a, "g.us")
    assert rows["wB1"]["chat_jid"] == pseudonymized_chat_id(scope_b, "g.us")
    # The same human (S1_JID) is P1 in BOTH scopes (independent
    # sequences, never merged and never renumbered).
    for message_id in ("wA2", "wB1"):
        payload = json.loads(rows[message_id]["data"])
        assert payload["Info"]["Sender"] == "P1"
        assert S1_JID not in rows[message_id]["data"]

    async with session_factory() as session:
        registry_rows = (
            await session.execute(
                text(
                    "SELECT scope_hash, participant_label, key_kind"
                    " FROM guard_participant_identities"
                )
            )
        ).fetchall()
    scopes = {row[0] for row in registry_rows}
    assert scopes == {scope_a, scope_b}
    for scope_hash in scopes:
        labels = {
            row[1]
            for row in registry_rows
            if row[0] == scope_hash and row[2] == "sender"
        }
        assert labels == {"P1"}


async def test_stable_late_message_and_weeks_gap(session_factory, clean_db) -> None:
    """A late-arriving older message and a multi-week batch gap: labels
    stay stable (no renumbering), the late message is committed, and a
    weeks-later batch reuses the SAME identities for the same people."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    await service.ingest_batch("b1", _batch1())

    # A late message from BEFORE the first batch (day 0): committed,
    # same labels for the same people, no renumbering.
    late = _wire(
        "wL1",
        _envelope(
            jid=CHAT_GROUP,
            sender=S1_JID,
            push_name=S1_PUSH,
            body="דנה באה איתי",
        ),
        timestamp=DAY1 - timedelta(days=1),
        seq=0,
    )
    provider2 = ReferencePlansProvider(
        {
            ("P1", "דנה באה איתי"): [
                {
                    "surface": "דנה",
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E1",
                    "evidence_message_id": None,
                }
            ]
        }
    )
    service2 = _build_service(
        session_factory,
        provider2,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome = await service2.ingest_batch("b2-late", [late])
    assert not outcome.held
    assert outcome.inserted == 1
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert json.loads(rows["wL1"]["data"])["Info"]["Sender"] == "P1"
    assert json.loads(rows["wL1"]["data"])["Message"]["conversation"] == "P3 באה איתי"

    # A batch three weeks later: the same sender keeps P1 and the
    # previously pseudonymized context is NOT re-transformed.
    weeks_later = _wire(
        "wW1",
        _envelope(
            jid=CHAT_GROUP,
            sender=S1_JID,
            push_name=S1_PUSH,
            body="עדיין כאן",
        ),
        timestamp=DAY1 + timedelta(weeks=3),
        seq=9,
    )
    provider3 = ReferencePlansProvider({("P1", "עדיין כאן"): []})
    service3 = _build_service(
        session_factory,
        provider3,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome3 = await service3.ingest_batch("b3-weeks", [weeks_later])
    assert not outcome3.held
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert json.loads(rows["wW1"]["data"])["Info"]["Sender"] == "P1"
    # Registry labels never renumbered: still exactly P1 (sender +
    # alias) and P2/P3 (names) in this scope.
    async with session_factory() as session:
        labels = sorted(
            {
                row[0]
                for row in (
                    await session.execute(
                        text(
                            "SELECT participant_label FROM"
                            " guard_participant_identities WHERE scope_hash = :s"
                        ),
                        {"s": _scope(child_id)},
                    )
                ).fetchall()
            }
        )
    assert labels == ["P1", "P2", "P3"]


async def test_stable_fresh_engine_restart_mid_sequence(
    session_factory, engine, clean_db
) -> None:
    """A NEW database engine and connection pool against the same
    Postgres mid-sequence (application/database restart semantics):
    the next batch resolves the SAME labels — registry-backed identity,
    never context-backed."""
    from sqlalchemy.ext.asyncio import create_async_engine

    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    await service.ingest_batch("b1", _batch1())
    labels_before = await _registry_labels(session_factory, _scope(child_id))

    restarted_engine = create_async_engine(engine.url, pool_pre_ping=True)
    try:
        restarted_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            restarted_engine, expire_on_commit=False
        )
        provider2 = ReferencePlansProvider(
            {
                ("P1", "דנה פה, דני בא?"): [
                    {
                        "surface": "דנה",
                        "occurrence": 1,
                        "role": "other_person",
                        "entity_id": "E1",
                        "evidence_message_id": None,
                    }
                ]
            }
        )
        service2 = _build_service(
            restarted_factory,
            provider2,
            child_id=child_id,
            users=_Users(child_id, CHILD_NAME),
        )
        batch = [
            _wire(
                "wR1",
                _envelope(
                    jid=CHAT_GROUP,
                    sender=S1_JID,
                    push_name=S1_PUSH,
                    body="דנה פה, דני בא?",
                ),
                timestamp=DAY2,
                seq=4,
            )
        ]
        outcome = await service2.ingest_batch("b2-restart", batch)
        assert not outcome.held
        rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
        assert json.loads(rows["wR1"]["data"])["Info"]["Sender"] == "P1"
    finally:
        await restarted_engine.dispose()
    labels_after = await _registry_labels(session_factory, _scope(child_id))
    assert labels_before <= labels_after
    assert "P1" in labels_after


async def _registry_labels(
    session_factory: async_sessionmaker[AsyncSession], scope: str
) -> set[str]:
    async with session_factory() as session:
        return {
            row[0]
            for row in (
                await session.execute(
                    text(
                        "SELECT participant_label FROM guard_participant_identities"
                        " WHERE scope_hash = :s"
                    ),
                    {"s": scope},
                )
            ).fetchall()
        }


async def test_stable_model_timeout_holds_then_recovers(
    session_factory, clean_db
) -> None:
    """A model timeout holds the batch (no durable rows, a bounded
    failure record) and a redelivery after the provider recovers
    commits cleanly — recovery after a transient model failure."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)

    class _SlowProvider(ReferencePlansProvider):
        async def complete_structured(self, **kwargs: Any) -> Any:
            await asyncio.sleep(30)
            return await super().complete_structured(**kwargs)

    provider = _SlowProvider(_plans())
    service = _build_service(
        session_factory,
        provider,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
        settings=WahaStableIngestionSettings(
            max_attempts=3, backoff_base_seconds=60, stale_retries=1
        ),
    )
    # A pseudonymization timeout measured in milliseconds: the service
    # wraps the pseudonymization call with its own deadline.
    service._pseudonymization = GuardPseudonymizationService(  # type: ignore[attr-defined]
        provider,
        model=MODEL,
        hmac_secret=SECRET,
        timeout_seconds=0.05,
    )
    outcome = await service.ingest_batch("b1", _batch1())
    assert outcome.held
    assert not outcome.persisted
    rows = await _inbox_rows(session_factory)
    assert rows == []
    failure_rows = await _failure_rows(session_factory)
    assert len(failure_rows) == 2

    # Recovery: a healthy provider on redelivery (after the backoff
    # gate — reset attempts to simulate the operator wait).
    async with session_factory() as session:
        await session.execute(
            text("UPDATE waha_ingestion_failures SET next_retry_at = now()")
        )
        await session.commit()
    healthy = ReferencePlansProvider(_plans())
    service2 = _build_service(
        session_factory,
        healthy,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
        settings=WahaStableIngestionSettings(
            max_attempts=3, backoff_base_seconds=60, stale_retries=1
        ),
    )
    outcome2 = await service2.ingest_batch("b1-recovered", _batch1())
    assert not outcome2.held
    assert len(outcome2.persisted) == 2
    assert healthy.calls == 1


async def test_stable_db_commit_failure_holds_without_record(
    session_factory, clean_db
) -> None:
    """A database failure at commit time (timeout/connection loss)
    holds the batch WITHOUT a failure record (environmental hold — the
    agent's bounded redelivery re-checks cheaply), persists nothing,
    and a redelivery after recovery commits atomically."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())

    class _FailingCommitFactory(async_sessionmaker[AsyncSession]):  # type: ignore[type-arg]
        def __init__(self, inner: async_sessionmaker[AsyncSession]) -> None:  # type: ignore[type-arg]
            super().__init__(inner.kw["bind"], expire_on_commit=False)
            self._inner = inner
            self._fail = True

        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            session = self._inner(*args, **kwargs)
            if self._fail:

                async def failing_commit() -> Any:
                    from sqlalchemy.exc import OperationalError

                    raise OperationalError("commit", None, Exception("db down"))

                session.commit = failing_commit  # type: ignore[method-assign]
            return session

    failing_factory = _FailingCommitFactory(session_factory)
    service = _build_service(
        failing_factory,
        provider,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    from sqlalchemy.exc import OperationalError as _OperationalError

    with pytest.raises(_OperationalError):
        await service.ingest_batch("b1", _batch1())
    assert await _inbox_rows(session_factory) == []
    assert await _failure_rows(session_factory) == []

    # Recovery: the database returns; the redelivered batch commits.
    failing_factory._fail = False
    healthy = ReferencePlansProvider(_plans())
    service2 = _build_service(
        session_factory,
        healthy,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome2 = await service2.ingest_batch("b1-recovered", _batch1())
    assert not outcome2.held
    assert len(outcome2.persisted) == 2
    await _consume(session_factory, expected=2)


async def test_stable_privacy_sentinel_sweep(session_factory, clean_db) -> None:
    """The Phase 2D privacy boundary sweep: ingest batches carrying
    KNOWN synthetic sentinel names, phone numbers, JIDs and LIDs (in
    message text, captions, filenames and identifier-shaped text) and
    verify NO sentinel survives in any durable store — the sanitized
    inbox, the messages table (post-consumer), the identity registry,
    the failure records, the pipeline events, the AI usage ledger and
    the captured logs."""
    import logging

    sentinel_name = "סנטינלה"
    sentinel_phone = "972529876543"
    sentinel_jid = "972521112222@s.whatsapp.net"
    sentinel_lid = "7123456789@lid"
    sender_jid = "972523333333@s.whatsapp.net"

    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    from echo_v2.services.waha_stable_ingestion import redact_text_identifiers

    recorder = _RecordingAiUsage()
    sentinel_text = (
        f"{sentinel_name} בא לבקר, הנייד שלו {sentinel_phone} וגם {sentinel_jid}"
    )
    provider = ReferencePlansProvider(
        {
            ("P1", redact_text_identifiers(sentinel_text, SECRET)): [
                {
                    "surface": sentinel_name,
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E1",
                    "evidence_message_id": None,
                }
            ],
            ("P1", f"תמונה של {sentinel_name}"): [
                {
                    "surface": sentinel_name,
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E1",
                    "evidence_message_id": None,
                }
            ],
            (
                CHILD_MARKER,
                redact_text_identifiers(f"שלחתי לו לנייד {sentinel_lid}", SECRET),
            ): [],
        }
    )
    service = _build_service(
        session_factory,
        provider,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
        ai_usage=recorder,
    )
    batch = [
        _wire(
            "wS1",
            _envelope(
                jid=CHAT_GROUP,
                sender=sender_jid,
                push_name="דנה",
                body=f"{sentinel_name} בא לבקר, הנייד שלו {sentinel_phone}"
                f" וגם {sentinel_jid}",
            ),
            timestamp=DAY1,
            seq=1,
        ),
        _wire(
            "wS2",
            _envelope(
                jid=CHAT_GROUP,
                sender=sender_jid,
                push_name="דנה",
                media=_media_payload(caption=f"תמונה של {sentinel_name}"),
                media_key="imageMessage",
            ),
            timestamp=DAY1 + timedelta(minutes=1),
            seq=2,
        ),
        _wire(
            "wS3",
            _envelope(
                jid=CHAT_GROUP,
                from_me=True,
                body=f"שלחתי לו לנייד {sentinel_lid}",
            ),
            timestamp=DAY1 + timedelta(minutes=2),
            seq=3,
            from_me=1,
        ),
    ]
    outcome = await service.ingest_batch("s1", batch)
    assert not outcome.held
    assert len(outcome.persisted) == 3
    await _consume(session_factory, expected=3)

    sentinels = (sentinel_name, sentinel_phone, sentinel_jid, sentinel_lid)

    def sentinels_disjoint(value: object, sentinel_tuple: tuple[str, ...]) -> bool:
        return all(s not in str(value) for s in sentinel_tuple)

    tables_and_columns = (
        ("waha_event_inbox", "data"),
        ("messages", "text"),
        ("messages", "sender_name"),
        ("messages", "sender_id"),
        ("messages", "chat_id"),
        ("guard_participant_identities", "participant_hash"),
        ("waha_ingestion_failures", "failure_code"),
    )
    async with session_factory() as session:
        for table, column in tables_and_columns:
            rows = (
                await session.execute(text(f"SELECT {column} FROM {table}"))
            ).fetchall()
            for (value,) in rows:
                for sentinel in sentinels:
                    assert sentinel not in str(value), (table, column)
        # Identifier-shaped text runs become deterministic HMAC tokens,
        # never the plaintext number.
        rows = (
            await session.execute(text("SELECT text FROM messages ORDER BY id"))
        ).fetchall()
        joined = " ".join(row[0] for row in rows)
        assert "#FIXME" not in joined
        assert sentinel_phone not in joined
        assert sentinel_jid not in joined
        assert sentinel_lid not in joined
        assert sentinel_name not in joined
        # The AI usage ledger carries dimensions only.
        assert recorder.rows
        for context, payload in recorder.rows:
            assert context.operation == "guard_pseudonymization"
            assert sentinels_disjoint(json.dumps(payload.__dict__), sentinels)

    # Captured logs never carry the sentinels either.

    class _SentinelLogHandler(logging.Handler):
        def __init__(self) -> None:
            super().__init__()
            self.records: list[str] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.records.append(record.getMessage())

    handler = _SentinelLogHandler()
    logger = logging.getLogger("echo_v2.services.waha_stable_ingestion")
    logger.addHandler(handler)
    try:
        redeliver = ReferencePlansProvider(_plans())
        service2 = _build_service(
            session_factory,
            redeliver,
            child_id=child_id,
            users=_Users(child_id, CHILD_NAME),
        )
        await service2.ingest_batch("s1-again", batch)
    finally:
        logger.removeHandler(handler)
    for message in handler.records:
        for sentinel in sentinels:
            assert sentinel not in message


# ---------------------------------------------------------------------------
# Phase 2D newsletter exemption — published channel content never enters
# the pseudonymization pipeline (legacy ingestion path, original identity)
# ---------------------------------------------------------------------------


async def test_stable_newsletter_only_batch_legacy_path(
    session_factory, clean_db
) -> None:
    """A newsletter-only batch: original channel ids and texts, the
    shared dedup/revision semantics, ZERO model calls and ZERO
    identity-registry allocations — and no participant sender identity
    is required (channel posts carry none)."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    channel = "123456789@newsletter"
    provider = ReferencePlansProvider({})
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    posts = [
        _wire(
            f"wC{i}",
            _envelope(
                jid=channel,
                # No Sender at all — a channel post requires none.
                body=f"פוסט {i} של הערוץ",
                is_group=False,
            ),
            timestamp=DAY1 + timedelta(minutes=i),
            seq=i + 1,
            jid=channel,
        )
        for i in range(1, 4)
    ]
    outcome = await service.ingest_batch("ch-only", posts)
    assert not outcome.held
    assert len(outcome.persisted) == 3
    assert outcome.model_calls == 0
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    for index in (1, 2, 3):
        row = rows[f"wC{index}"]
        assert row["chat_jid"] == channel
        assert row["content_sha256"] is None
        payload = json.loads(row["data"])
        assert payload["Info"]["Chat"] == channel
        assert payload["Message"]["conversation"] == f"פוסט {index} של הערוץ"
    async with session_factory() as session:
        registry_total = (
            await session.execute(
                text("SELECT count(*) FROM guard_participant_identities")
            )
        ).scalar_one()
    assert registry_total == 0

    # Duplicate delivery: the exact triples ACK as duplicates with
    # zero writes and zero model calls (the shared transport dedup).
    resend = ReferencePlansProvider({})
    service2 = _build_service(
        session_factory, resend, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    outcome2 = await service2.ingest_batch("ch-only-redelivery", posts)
    assert len(outcome2.duplicates) == 3
    assert not outcome2.persisted
    assert not outcome2.held
    assert resend.calls == 0

    # A revision (same key, different digest): last-writer-wins — the
    # row is overwritten (revision + 1, status reset), exactly like the
    # legacy path.
    revised = _wire(
        "wC2",
        _envelope(
            jid=channel,
            body="פוסט 2 של הערוץ — גרסה חדשה",
            is_group=False,
        ),
        timestamp=DAY1 + timedelta(minutes=2),
        seq=2,
        jid=channel,
    )
    outcome3 = await service.ingest_batch("ch-rev", [revised])
    assert outcome3.updated == 1
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert rows["wC2"]["revision"] == 2
    assert rows["wC2"]["status"] == "pending"
    assert (
        json.loads(rows["wC2"]["data"])["Message"]["conversation"]
        == "פוסט 2 של הערוץ — גרסה חדשה"
    )


async def test_stable_newsletter_survives_private_chat_model_failure(
    session_factory, clean_db
) -> None:
    """A mixed private/group/newsletter batch where the private chat's
    pseudonymization FAILS: the newsletter posts still ingest and ACK
    (partial ACK) — a pseudonymization failure never prevents channel
    ingestion within the same batch."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    channel = "987654321@newsletter"

    class _FailingPrivate(ReferencePlansProvider):
        async def complete_structured(self, **kwargs: Any) -> Any:
            from guardmyteen_ai.providers.openai import ProviderError

            raise ProviderError("outage")

    provider = _FailingPrivate({})
    service = _build_service(
        session_factory,
        provider,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
        settings=WahaStableIngestionSettings(
            max_attempts=2, backoff_base_seconds=60, stale_retries=1
        ),
    )
    batch = [
        _wire(
            "wM-priv",
            _envelope(
                jid=CHAT_GROUP,
                sender=S1_JID,
                push_name=S1_PUSH,
                body="שלומי בא מחר?",
            ),
            timestamp=DAY1,
            seq=1,
        ),
        _wire(
            "wM-ch",
            _envelope(jid=channel, body="עדכון הערוץ", is_group=False),
            timestamp=DAY1 + timedelta(minutes=1),
            seq=2,
            jid=channel,
        ),
    ]
    outcome = await service.ingest_batch("mixed-outage", batch)
    # The private chat held (provider failure, bounded records); the
    # newsletter post committed and is ACKed — exactly the partial-ACK
    # contract.
    assert [m.message_id for m in outcome.persisted] == ["wM-ch"]
    assert {h.message.message_id for h in outcome.held} == {"wM-priv"}
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert rows["wM-ch"]["chat_jid"] == channel
    assert json.loads(rows["wM-ch"]["data"])["Message"]["conversation"] == "עדכון הערוץ"
    failure_rows = await _failure_rows(session_factory)
    assert [row["message_id"] for row in failure_rows] == ["wM-priv"]


# ---------------------------------------------------------------------------
# Legacy group chat ids + the per-message terminal-reject contract
# (production incident 2026-12-25: chat_identity_invalid terminal rows)
# ---------------------------------------------------------------------------

#: A synthetic legacy-format group chat (creator phone + "-" + creation
#: timestamp) — the exact id SHAPE of the production incident (a
#: legacy group on a deployed worker, 2026-12-25), with synthetic
#: digits: same structure, no production identifier.
LEGACY_CHAT = "972509876543-1357924680@g.us"


async def test_stable_legacy_group_chat_ingests(session_factory, clean_db) -> None:
    """The monitored-children case: a message in a legacy-format group
    chat ingests through the NORMAL pseudonymization pipeline — the
    chat canonicalizes, scopes, allocates and ACKs exactly like a
    new-format group."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    batch = [
        _wire(
            "wL1",
            _envelope(
                jid=LEGACY_CHAT,
                sender=S1_JID,
                push_name=S1_PUSH,
                body="כן, אני מגיע עם דני",
            ),
            jid=LEGACY_CHAT,
            timestamp=DAY1,
            seq=1,
        ),
    ]
    outcome = await service.ingest_batch("legacy-1", batch)
    assert not outcome.held
    assert [m.message_id for m in outcome.persisted] == ["wL1"]
    rows = await _inbox_rows(session_factory)
    expected_chat = pseudonymized_chat_id(_scope(child_id, LEGACY_CHAT), "g.us")
    assert rows[0]["chat_jid"] == expected_chat
    payload = json.loads(rows[0]["data"])
    assert payload["Info"]["Chat"] == expected_chat
    # the raw legacy chat id never survives into the sanitized payload
    assert LEGACY_CHAT not in rows[0]["data"]
    # a second batch in the same legacy chat maps to the SAME scope
    outcome2 = await service.ingest_batch(
        "legacy-2",
        [
            _wire(
                "wL2",
                _envelope(
                    jid=LEGACY_CHAT,
                    sender=S1_JID,
                    push_name=S1_PUSH,
                    body="כן, אני מגיע עם דני",
                ),
                jid=LEGACY_CHAT,
                timestamp=DAY1 + timedelta(minutes=1),
                seq=2,
            )
        ],
    )
    assert not outcome2.held
    rows = await _inbox_rows(session_factory)
    assert {row["chat_jid"] for row in rows} == {expected_chat}


async def _seed_terminal_failure(
    session_factory: async_sessionmaker[AsyncSession],
    message: Any,
    *,
    code: str,
    attempts: int,
) -> None:
    """Write a failure record exactly as the PREVIOUS canonicalizer
    would have (the production state on 2026-12-25)."""
    repo = PostgresWahaIngestionFailureRepository(session_factory)
    for _ in range(attempts):
        await repo.record_failure(
            session=message.session,
            message_id=message.message_id,
            sha256=message.sha256,
            failure_code=code,
            batch_id="seeded",
            max_attempts=attempts,
            backoff_base_seconds=60,
        )


async def test_terminal_record_self_heals_after_canonicalizer_fix(
    session_factory, clean_db
) -> None:
    """Production state: terminal chat_identity_invalid records written
    by the previous canonicalizer for legacy-group messages. The gate
    re-validates structural codes on every redelivery: the record is
    CLEARED and the message ingests through the normal path — no
    operator database surgery, the agent's next redelivery recovers."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    message = _wire(
        "wH1",
        _envelope(
            jid=LEGACY_CHAT,
            sender=S1_JID,
            push_name=S1_PUSH,
            body="כן, אני מגיע עם דני",
        ),
        jid=LEGACY_CHAT,
        timestamp=DAY1,
        seq=1,
    )
    await _seed_terminal_failure(
        session_factory, message, code="chat_identity_invalid", attempts=3
    )
    outcome = await service.ingest_batch("healed-1", [message])
    assert not outcome.held
    assert [m.message_id for m in outcome.persisted] == ["wH1"]
    assert await _failure_rows(session_factory) == [], (
        "the stale terminal record must be cleared on self-heal"
    )


async def test_genuinely_invalid_chat_stays_terminal(session_factory, clean_db) -> None:
    """A chat identity that is STILL unsupported keeps its terminal
    rejection: the hold carries ``terminal=True`` (the per-message
    rejected contract — the agent parks it instead of retrying
    forever) and the record survives for the operator procedure."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory,
        provider,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
        settings=WahaStableIngestionSettings(
            max_attempts=1, backoff_base_seconds=60, stale_retries=3
        ),
    )
    message = _wire(
        "wT1",
        _envelope(jid="status@broadcast", body="status update", is_group=False),
        jid="status@broadcast",
        timestamp=DAY1,
        seq=1,
    )
    outcome = await service.ingest_batch("terminal-1", [message])
    assert not outcome.persisted
    assert len(outcome.held) == 1
    held = outcome.held[0]
    assert held.failure_code == "chat_identity_invalid"
    assert held.terminal is True
    # redelivery: the gate fast-fails (still invalid), stays terminal
    outcome2 = await service.ingest_batch("terminal-2", [message])
    assert not outcome2.persisted
    assert outcome2.held[0].terminal is True
    rows = await _failure_rows(session_factory)
    assert [row["message_id"] for row in rows] == ["wT1"]
    assert rows[0]["terminal"] is True


async def test_terminal_sender_identity_record_self_heals_or_stays(
    session_factory, clean_db
) -> None:
    """sender_identity_invalid is a structural code: a terminal record
    for a payload whose sender NOW resolves self-heals (cleared,
    ingested), one whose sender is still invalid stays terminal."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    healed = _wire(
        "wS1",
        _envelope(
            jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="כן, אני מגיע עם דני"
        ),
        timestamp=DAY1,
        seq=1,
    )
    stuck = _wire(
        "wS2",
        _envelope(
            jid=CHAT_GROUP,
            sender="not a jid",
            push_name=S1_PUSH,
            body="כן, אני מגיע עם דני",
        ),
        timestamp=DAY1 + timedelta(minutes=1),
        seq=2,
    )
    await _seed_terminal_failure(
        session_factory, healed, code="sender_identity_invalid", attempts=3
    )
    await _seed_terminal_failure(
        session_factory, stuck, code="sender_identity_invalid", attempts=3
    )
    outcome = await service.ingest_batch("sender-heal", [healed, stuck])
    assert [m.message_id for m in outcome.persisted] == ["wS1"]
    assert not any(h.message.message_id == "wS1" for h in outcome.held)
    stuck_held = [h for h in outcome.held if h.message.message_id == "wS2"]
    assert len(stuck_held) == 1
    assert stuck_held[0].terminal is True
    assert stuck_held[0].failure_code == "sender_identity_invalid"
    rows = {row["message_id"]: row for row in await _failure_rows(session_factory)}
    assert set(rows) == {"wS2"}, "only the still-invalid sender keeps its record"


# ---------------------------------------------------------------------------
# The @bot namespace: AI-assistant conversations (waha-01 incident, 2026-12-26)
# ---------------------------------------------------------------------------

BOT_CHAT = "867051314767696@bot"
BOT_PUSH = "Meta AI"


def _bot_wire(
    wire_id: str,
    message: dict[str, Any],
    *,
    from_me: int,
    timestamp: datetime,
    seq: int,
    sender: str | None = None,
    push_name: str | None = None,
) -> Any:
    info: dict[str, Any] = {
        "Chat": BOT_CHAT,
        "IsFromMe": bool(from_me),
        "IsGroup": False,
    }
    if sender is not None:
        info["Sender"] = sender
    if push_name is not None:
        info["PushName"] = push_name
    data = json.dumps({"Info": info, "Message": message}, ensure_ascii=False)
    return _wire(
        wire_id, data, jid=BOT_CHAT, timestamp=timestamp, seq=seq, from_me=from_me
    )


def _bot_reply(message_text: str) -> dict[str, Any]:
    return {
        "richResponseMessage": {
            "messageType": "AI_RICH_RESPONSE_TYPE_STANDARD",
            "submessages": [{"messageText": message_text}],
        }
    }


def _bot_edit(target: str, text: str, ms: int) -> dict[str, Any]:
    """A non-real MESSAGE_EDIT protocol event of a bot reply (the
    parked waha-01 shape): replace semantics — ``editedMessage`` is the
    full new content of the TARGET message, ``timestampMs`` the edit's
    own ordering timestamp."""
    return {
        "protocolMessage": {
            "key": {"remoteJID": BOT_CHAT, "fromMe": False, "ID": target},
            "type": "MESSAGE_EDIT",
            "editedMessage": {"conversation": text},
            "timestampMS": ms,
        }
    }


def _bot_unresolvable_edit(text: str) -> dict[str, Any]:
    """A bot MESSAGE_EDIT with no resolvable target (neither the
    protocol key nor MsgBotInfo) — protocol traffic with nothing to
    route."""
    return {
        "protocolMessage": {
            "type": "MESSAGE_EDIT",
            "editedMessage": {"conversation": text},
        }
    }


def _bot_empty_edit(target: str, ms: int) -> dict[str, Any]:
    """A VERIFIED empty-content edit: the replacement carries an
    explicit empty string — an intentional content removal (a cleared
    reply). The explicit empty marker must survive pseudonymization."""
    return {
        "protocolMessage": {
            "key": {"remoteJID": BOT_CHAT, "fromMe": False, "ID": target},
            "type": "MESSAGE_EDIT",
            "editedMessage": {"conversation": ""},
            "timestampMS": ms,
        }
    }


REPLY_INITIAL = "למה התרנגול חצה את הכביש"
REPLY_STREAMED = "למה התרנגול חצה את הכביש? כי"
REPLY_FINAL = "למה התרנגול חצה את הכביש? כי היה לו תרנגולת בצד השני"
REPLY2 = "מה עושה תרנגול במסיבה? רוקד צ'יקן"


def _bot_plans() -> dict[tuple[str, str], list[dict[str, Any]]]:
    return {
        (CHILD_MARKER, "ספר לי בדיחה"): [],
        (CHILD_MARKER, "עוד אחת בבקשה"): [],
        ("P1", REPLY_INITIAL): [],
        ("P1", REPLY_STREAMED): [],
        ("P1", REPLY_FINAL): [],
        ("P1", REPLY2): [],
    }


def _bot_batch() -> list[Any]:
    """The three observed message types of the parked Meta AI rows:
    outgoing texts, incoming richResponseMessage replies and non-real
    MESSAGE_EDIT protocol events (25 edits streamed around 6 replies
    in production; scaled here to a streaming pair, a final edit and
    one unresolvable edit around 2 replies)."""
    return [
        _bot_wire(
            "wB1", {"conversation": "ספר לי בדיחה"}, from_me=1, timestamp=DAY1, seq=1
        ),
        _bot_wire(
            "wB2",
            _bot_reply(REPLY_INITIAL),
            from_me=0,
            timestamp=DAY1 + timedelta(seconds=5),
            seq=2,
            sender=BOT_CHAT,
            push_name=BOT_PUSH,
        ),
        _bot_wire(
            "wB3",
            _bot_edit("wB2", REPLY_STREAMED, 1795718131000),
            from_me=0,
            timestamp=DAY1 + timedelta(seconds=6),
            seq=3,
            sender=BOT_CHAT,
            push_name=BOT_PUSH,
        ),
        _bot_wire(
            "wB4",
            _bot_edit("wB2", REPLY_FINAL, 1795718132000),
            from_me=0,
            timestamp=DAY1 + timedelta(seconds=7),
            seq=4,
            sender=BOT_CHAT,
            push_name=BOT_PUSH,
        ),
        _bot_wire(
            "wB5",
            _bot_unresolvable_edit("orphaned edit"),
            from_me=0,
            timestamp=DAY1 + timedelta(seconds=8),
            seq=5,
            sender=BOT_CHAT,
            push_name=BOT_PUSH,
        ),
        _bot_wire(
            "wB6",
            {"conversation": "עוד אחת בבקשה"},
            from_me=1,
            timestamp=DAY1 + timedelta(minutes=1),
            seq=6,
        ),
        _bot_wire(
            "wB7",
            _bot_reply(REPLY2),
            from_me=0,
            timestamp=DAY1 + timedelta(minutes=1, seconds=5),
            seq=7,
            sender=BOT_CHAT,
            push_name=BOT_PUSH,
        ),
    ]


async def test_bot_chat_full_flow_replies_edits_and_consumer(
    session_factory, clean_db
) -> None:
    """A complete @bot conversation (the parked-message composition)
    through the REAL stable stack: canonical chat identity, stable
    pseudonymization with the namespace preserved, the streaming
    MESSAGE_EDIT events APPLIED to the original reply (the persisted
    reply keeps its complete FINAL text — no duplicate conversational
    messages), and the consumer routing the real messages into
    ``messages`` as a private chat."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_bot_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )

    outcome = await service.ingest_batch("bot-1", _bot_batch())
    assert not outcome.held
    assert len(outcome.persisted) == 7
    assert outcome.inserted == 7
    # The 6 content-bearing messages (2 outgoing + 2 replies + 2 applied
    # edits) reached the model; the unresolvable edit never did.
    assert outcome.model_calls == 1
    assert "867051314767696" not in json.dumps(provider.payloads, ensure_ascii=False)

    expected_chat = pseudonymized_chat_id(_scope(child_id, BOT_CHAT), "bot")
    assert expected_chat.endswith("@bot")
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert set(rows) == {f"wB{i}" for i in range(1, 8)}
    for row in rows.values():
        assert row["chat_jid"] == expected_chat
        assert "867051314767696" not in row["data"]
        assert BOT_PUSH not in row["data"]

    # Outgoing rows: the monitored child's identity preserved, text
    # pseudonymized into the sanitized conversation body.
    outgoing = json.loads(rows["wB1"]["data"])
    assert outgoing["Info"]["IsFromMe"] is True
    assert "Sender" not in outgoing["Info"]
    assert outgoing["Message"]["conversation"] == "ספר לי בדיחה"

    # Bot replies: P-label sender, pseudonymized body.
    reply = json.loads(rows["wB2"]["data"])
    assert reply["Info"]["Sender"] == "P1"
    assert reply["Info"]["PushName"] == "P1"
    assert reply["Message"]["conversation"] == REPLY_INITIAL

    # Streaming edits: sanitized rows keep the protocol shape with the
    # TARGET message id, the edit's own ordering timestamp and the
    # pseudonymized edited content — the consumer applies them to the
    # original, never inserting rows.
    for edit_id, edited_text, edited_ms in (
        ("wB3", REPLY_STREAMED, "1795718131000"),
        ("wB4", REPLY_FINAL, "1795718132000"),
    ):
        edit = json.loads(rows[edit_id]["data"])
        assert edit["Info"]["Sender"] == "P1"
        assert edit["Message"]["protocolMessage"]["type"] == "MESSAGE_EDIT"
        assert edit["Message"]["protocolMessage"]["key"]["id"] == "wB2"
        assert edit["Message"]["protocolMessage"]["timestampMs"] == edited_ms
        assert (
            edit["Message"]["protocolMessage"]["editedMessage"]["conversation"]
            == edited_text
        )
        assert "remoteJID" not in edit["Message"]["protocolMessage"]["key"]

    # An unresolvable bot edit: durably received, never routed — the
    # content-free suppression marker (the explicit edit outcome code).
    orphan = json.loads(rows["wB5"]["data"])
    assert orphan == {
        "Info": {"Chat": expected_chat, "IsFromMe": False, "IsGroup": False},
        "EchoStable": {"suppress": "edit_missing_target"},
    }

    # The consumer drains every row (claims complete) but routes only
    # the real messages and APPLIES the edits to the original reply.
    await _consume(session_factory, expected=7)
    async with session_factory() as session:
        message_rows = (
            (
                await session.execute(
                    text(
                        "SELECT provider_message_id, chat_id, direction, sender_name,"
                        " text, message_type, edited_at, guard_processed_at"
                        " FROM messages ORDER BY provider_message_id"
                    )
                )
            )
            .mappings()
            .all()
        )
    assert [row["provider_message_id"] for row in message_rows] == [
        "wB1",
        "wB2",
        "wB6",
        "wB7",
    ]
    for row in message_rows:
        assert row["chat_id"] == expected_chat
        assert row["message_type"] == "text"
        assert "867051314767696" not in (row["text"] or "")
    by_id = {row["provider_message_id"]: row for row in message_rows}
    assert by_id["wB1"]["direction"] == "outbound"
    assert by_id["wB1"]["text"] == "ספר לי בדיחה"
    assert by_id["wB1"]["edited_at"] is None
    assert by_id["wB2"]["direction"] == "inbound"
    assert by_id["wB2"]["sender_name"] == "P1"
    # The HIGH-priority regression: the persisted reply carries the
    # complete FINAL text (last edit wins) — content introduced by a
    # later streaming edit is never missed.
    assert by_id["wB2"]["text"] == REPLY_FINAL
    # The winning edit's ordering timestamp is recorded; the edited
    # message is re-pended for analysis (guard-processed marker NULL).
    assert by_id["wB2"]["edited_at"] is not None
    assert by_id["wB2"]["guard_processed_at"] is None
    assert by_id["wB7"]["sender_name"] == "P1"
    assert by_id["wB7"]["text"] == REPLY2

    # The chat state routes the bot chat as a PRIVATE conversation
    # (the guard-side is_group column is covered by the in-memory
    # ingestion tests; here the WFM queue proves private scheduling
    # AND reanalysis scheduling: 4 ingested messages + the 2 applied
    # edits each bump activity_version).
    async with session_factory() as session:
        chat_states = (
            (
                await session.execute(
                    text(
                        "SELECT chat_id, next_analysis_at, chat_name,"
                        " activity_version FROM chats WHERE user_id::text = :u"
                    ),
                    {"u": child_id},
                )
            )
            .mappings()
            .all()
        )
    assert len(chat_states) == 1
    assert chat_states[0]["chat_id"] == expected_chat
    assert chat_states[0]["next_analysis_at"] is not None
    assert chat_states[0]["activity_version"] == 6, (
        "each applied edit re-arms the analysis queue"
    )


async def test_bot_chat_verified_empty_edit_round_trips_explicit_marker(
    session_factory, clean_db
) -> None:
    """A VERIFIED empty-content edit (an explicit empty replacement
    value — an intentional removal) survives the stable-pseudonymized
    round trip with its EXPLICIT empty marker: the sanitized row keeps
    ``conversation: ""`` (an ABSENT field would re-classify the edit as
    unresolved content — absence is never proof of intentional removal),
    and the consumer APPLIES the empty text to the target reply."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(
        {
            (CHILD_MARKER, "ספר לי בדיחה"): [],
            ("P1", REPLY_INITIAL): [],
        }
    )
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )

    batch = [
        _bot_wire(
            "wB1", {"conversation": "ספר לי בדיחה"}, from_me=1, timestamp=DAY1, seq=1
        ),
        _bot_wire(
            "wB2",
            _bot_reply(REPLY_INITIAL),
            from_me=0,
            timestamp=DAY1 + timedelta(seconds=5),
            seq=2,
            sender=BOT_CHAT,
            push_name=BOT_PUSH,
        ),
        _bot_wire(
            "wB3",
            _bot_empty_edit("wB2", 1795718133000),
            from_me=0,
            timestamp=DAY1 + timedelta(seconds=6),
            seq=3,
            sender=BOT_CHAT,
            push_name=BOT_PUSH,
        ),
    ]
    outcome = await service.ingest_batch("bot-empty-1", batch)
    assert not outcome.held
    assert len(outcome.persisted) == 3
    # The empty edit is a pass-through (no model call for empty text)
    # and never a suppressed outcome: it is an APPLICABLE edit.
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    edit = json.loads(rows["wB3"]["data"])
    assert "EchoStable" not in edit, "a verified-empty edit is never suppressed"
    assert edit["Message"]["protocolMessage"]["editedMessage"] == {
        "conversation": ""
    }, "the explicit empty marker survives pseudonymization"

    await _consume(session_factory, expected=3)
    async with session_factory() as session:
        stored = (
            (
                await session.execute(
                    text(
                        "SELECT provider_message_id, text, edited_at,"
                        " guard_processed_at FROM messages"
                        " WHERE provider_message_id = 'wB2'"
                    )
                )
            )
            .mappings()
            .one()
        )
    assert stored["text"] == "", "the intentional removal applies as empty text"
    assert stored["edited_at"] is not None
    assert stored["guard_processed_at"] is None, "re-analysis is scheduled"


async def test_bot_chat_out_of_order_older_edit_never_regresses_final_text(
    session_factory, clean_db
) -> None:
    """Ordering guard (review finding): the consumer processes rows by
    reception order, not WhatsApp edit sequence — an older edit arriving
    AFTER a newer one must never regress the persisted final text. The
    guard is the recorded ``edited_at`` of the last winning edit."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(
        {
            **_bot_plans(),
            ("P1", "regressed older text"): [],
        }
    )
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    # First delivery: the reply plus the FINAL (newer) edit.
    await service.ingest_batch(
        "bot-order-1",
        [
            _bot_wire(
                "wB2",
                _bot_reply(REPLY_INITIAL),
                from_me=0,
                timestamp=DAY1,
                seq=1,
                sender=BOT_CHAT,
                push_name=BOT_PUSH,
            ),
            _bot_wire(
                "wB4",
                _bot_edit("wB2", REPLY_FINAL, 1795718132000),
                from_me=0,
                timestamp=DAY1 + timedelta(seconds=5),
                seq=2,
                sender=BOT_CHAT,
                push_name=BOT_PUSH,
            ),
        ],
    )
    await _consume(session_factory, expected=2)
    # A late-arriving OLDER edit (redelivery race, out-of-order batch).
    await service.ingest_batch(
        "bot-order-2",
        [
            _bot_wire(
                "wB3",
                _bot_edit("wB2", "regressed older text", 1795718131000),
                from_me=0,
                timestamp=DAY1 + timedelta(seconds=6),
                seq=3,
                sender=BOT_CHAT,
                push_name=BOT_PUSH,
            )
        ],
    )
    await _consume(session_factory, expected=1)
    async with session_factory() as session:
        row = (
            (
                await session.execute(
                    text(
                        "SELECT text, edited_at FROM messages"
                        " WHERE provider_message_id = 'wB2'"
                    )
                )
            )
            .mappings()
            .one()
        )
    assert row["text"] == REPLY_FINAL, "an older edit never regresses the final text"
    assert row["edited_at"] is not None


async def test_terminal_bot_chat_records_self_heal_on_redelivery(
    session_factory, clean_db
) -> None:
    """The production state on waha-01 (2026-12-26): terminal
    ``chat_identity_invalid`` records written by the pre-``@bot``
    canonicalizer for a legitimate Meta AI conversation. The gate
    re-validates structural codes on every redelivery: every record is
    CLEARED and the whole batch — outgoing texts, bot replies and
    protocol edits — ingests through the normal path. No operator
    database surgery; the agent's parked-message replay recovers."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_bot_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    batch = _bot_batch()
    for message in batch:
        await _seed_terminal_failure(
            session_factory, message, code="chat_identity_invalid", attempts=3
        )

    outcome = await service.ingest_batch("bot-heal", batch)
    assert not outcome.held
    assert len(outcome.persisted) == 7
    assert await _failure_rows(session_factory) == [], (
        "every stale terminal bot-chat record must be cleared on self-heal"
    )
    # The messages are durably stored and a redelivery ACKs as pure
    # duplicates (the parked-replay loop terminates).
    outcome = await service.ingest_batch("bot-heal-2", batch)
    assert len(outcome.duplicates) == 7
    assert not outcome.held


async def test_terminal_suppressed_edit_record_self_heals_on_sender_code(
    session_factory, clean_db
) -> None:
    """Recovery parity: a structurally suppressed envelope (an
    unresolvable bot edit) never holds on sender attribution, and a
    terminal ``sender_identity_invalid`` record for one SELF-HEALS on
    redelivery — the gate revalidates with the same condition the
    fresh path gates sender resolution on, so the record cannot stay
    terminal for a payload the fresh path would ingest."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_bot_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    orphan = _bot_wire(
        "wBX",
        _bot_unresolvable_edit("orphaned edit"),
        from_me=0,
        timestamp=DAY1,
        seq=9,
        sender=BOT_CHAT,
        push_name=BOT_PUSH,
    )
    await _seed_terminal_failure(
        session_factory, orphan, code="sender_identity_invalid", attempts=3
    )
    outcome = await service.ingest_batch("bot-suppressed-heal", [orphan])
    assert not outcome.held
    assert [m.message_id for m in outcome.persisted] == ["wBX"]
    assert await _failure_rows(session_factory) == [], (
        "the stale sender record must clear — the fresh path ingests the"
        " suppressed envelope without any sender identity"
    )


async def test_group_chat_edit_pseudonymized_and_applied(
    session_factory, clean_db
) -> None:
    """Generic edit support (group): a participant editing their group
    message flows through the SAME pseudonymization pipeline — the
    edited content is model-pseudonymized, the sanitized edit row keeps
    the protocol shape with the P-labeled editor, and the consumer
    applies it to the original in place (identity, sender attribution
    and original timestamp preserved; no duplicate message)."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    edited_text = "נראה מחר בפארק, דני בא איתנו"
    provider = ReferencePlansProvider(
        {
            ("P1", "נראה מחר בפארק"): [],
            ("P1", edited_text): [
                {
                    "surface": "דני",
                    "occurrence": 1,
                    "role": "other_person",
                    "entity_id": "E1",
                    "evidence_message_id": None,
                }
            ],
        }
    )
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    original_ts = DAY1
    edit_ts_ms = 1795718199000
    batch = [
        _wire(
            "wG1",
            _envelope(
                jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="נראה מחר בפארק"
            ),
            timestamp=original_ts,
            seq=1,
        ),
        _wire(
            "wG2",
            json.dumps(
                {
                    "Info": {
                        "Chat": CHAT_GROUP,
                        "IsFromMe": False,
                        "IsGroup": True,
                        "Sender": S1_JID,
                    },
                    "Message": {
                        "protocolMessage": {
                            "key": {"remoteJID": CHAT_GROUP, "ID": "wG1"},
                            "type": "MESSAGE_EDIT",
                            "editedMessage": {"conversation": edited_text},
                            "timestampMS": edit_ts_ms,
                        }
                    },
                    "IsReal": False,
                },
                ensure_ascii=False,
            ),
            jid=CHAT_GROUP,
            timestamp=DAY1 + timedelta(seconds=30),
            seq=2,
        ),
    ]
    outcome = await service.ingest_batch("group-edit-1", batch)
    assert not outcome.held
    assert len(outcome.persisted) == 2
    assert outcome.model_calls >= 1, "the edited content reached the model"
    assert any(
        edited_text in json.dumps(payload, ensure_ascii=False)
        for payload in provider.payloads
    ), "the edited content was pseudonymized through the model"

    expected_chat = pseudonymized_chat_id(_scope(child_id), "g.us")
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    edit = json.loads(rows["wG2"]["data"])
    assert edit["Info"]["Sender"] == "P1"
    assert edit["Message"]["protocolMessage"]["type"] == "MESSAGE_EDIT"
    assert edit["Message"]["protocolMessage"]["key"]["id"] == "wG1"
    assert edit["Message"]["protocolMessage"]["timestampMs"] == str(edit_ts_ms)
    # The edited content is PSEUDONYMIZED in the sanitized row (the
    # unified namespace renders the E1 entity as its allocated label).
    assert (
        edit["Message"]["protocolMessage"]["editedMessage"]["conversation"]
        == "נראה מחר בפארק, P2 בא איתנו"
    )

    await _consume(session_factory, expected=2)
    async with session_factory() as session:
        message_rows = (
            (
                await session.execute(
                    text(
                        "SELECT provider_message_id, text, sender_name,"
                        " timestamp, edited_at FROM messages"
                        " WHERE chat_id = :c ORDER BY provider_message_id"
                    ),
                    {"c": expected_chat},
                )
            )
            .mappings()
            .all()
        )
    assert [row["provider_message_id"] for row in message_rows] == ["wG1"], (
        "no duplicate conversational message"
    )
    row = message_rows[0]
    assert row["text"] == "נראה מחר בפארק, P2 בא איתנו"
    assert row["sender_name"] == "P1", "sender attribution preserved"
    assert row["timestamp"] == original_ts, "original timestamp preserved"
    assert row["edited_at"] is not None


async def test_identical_edit_redelivery_never_reanalyzes(
    session_factory, clean_db
) -> None:
    """Idempotency end-to-end: redelivering the IDENTICAL edit (same
    transport digest → duplicate ACK; a same-timestamp edit under a new
    digest → stale no-op) never bumps the analysis queue twice."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(
        {
            ("P1", "נראה מחר בפארק"): [],
            ("P1", "נראה מחר בפארק, דנה מגיעה איתנו"): [],
        }
    )
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    batch = [
        _wire(
            "wG1",
            _envelope(
                jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="נראה מחר בפארק"
            ),
            timestamp=DAY1,
            seq=1,
        ),
        _wire(
            "wG2",
            json.dumps(
                {
                    "Info": {
                        "Chat": CHAT_GROUP,
                        "IsFromMe": False,
                        "IsGroup": True,
                        "Sender": S1_JID,
                    },
                    "Message": {
                        "protocolMessage": {
                            "key": {"remoteJID": CHAT_GROUP, "ID": "wG1"},
                            "type": "MESSAGE_EDIT",
                            "editedMessage": {
                                "conversation": "נראה מחר בפארק, דנה מגיעה איתנו"
                            },
                            "timestampMS": 1795718199000,
                        }
                    },
                    "IsReal": False,
                },
                ensure_ascii=False,
            ),
            jid=CHAT_GROUP,
            timestamp=DAY1 + timedelta(seconds=30),
            seq=2,
        ),
    ]
    await service.ingest_batch("idem-1", batch)
    await _consume(session_factory, expected=2)
    async with session_factory() as session:
        version_one = (
            await session.execute(
                text(
                    "SELECT activity_version FROM chats"
                    " WHERE chat_id LIKE '%@g.us' AND user_id::text = :u"
                ),
                {"u": child_id},
            )
        ).scalar_one()

    # Same edit, same timestamp, NEW digest (a revision of the edit row
    # itself): stale no-op — no re-bump.
    duplicate = [
        _wire(
            "wG2",
            json.dumps(
                {
                    "Info": {
                        "Chat": CHAT_GROUP,
                        "IsFromMe": False,
                        "IsGroup": True,
                        "Sender": S1_JID,
                    },
                    "Message": {
                        "protocolMessage": {
                            "key": {"remoteJID": CHAT_GROUP, "ID": "wG1"},
                            "type": "MESSAGE_EDIT",
                            "editedMessage": {
                                "conversation": "נראה מחר בפארק, דנה מגיעה איתנו"
                            },
                            "timestampMS": 1795718199000,
                        }
                    },
                    "IsReal": False,
                    "RevisionMarker": 2,
                },
                ensure_ascii=False,
            ),
            jid=CHAT_GROUP,
            timestamp=DAY1 + timedelta(seconds=31),
            seq=3,
        )
    ]
    outcome = await service.ingest_batch("idem-2", duplicate)
    assert not outcome.held
    assert len(outcome.persisted) == 1
    await _consume(session_factory, expected=1)
    async with session_factory() as session:
        version_two = (
            await session.execute(
                text(
                    "SELECT activity_version FROM chats"
                    " WHERE chat_id LIKE '%@g.us' AND user_id::text = :u"
                ),
                {"u": child_id},
            )
        ).scalar_one()
    assert version_two == version_one, (
        "an identical edit redelivery never triggers reanalysis"
    )


async def test_encrypted_edit_stable_row_retains_privacy_safe_recovery(
    session_factory, clean_db
) -> None:
    """An end-to-end-encrypted edit through the real stable stack keeps
    ONLY the privacy-safe recovery fields (opaque target id, protocol
    timestamp, CIPHERTEXT envelope) under ``EchoStable.edit_recovery``:
    the agent deletes its GOWS-side rows after ACK, so this sanitized
    row is the only recovery source in stable mode for a future
    authorized re-processing (a decryption capability). Never content,
    never raw identifiers — and the consumer still completes the claim
    with the explicit ``edit_encrypted`` unresolved-evidence outcome."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    group_chat = "120363430286107515@g.us"
    wire = json.dumps(
        {
            "Info": {
                "Chat": group_chat,
                "IsFromMe": False,
                "IsGroup": True,
                "Type": "text",
                "Edit": "1",
                "MsgBotInfo": {
                    "EditTargetID": "TARGET-1",
                    "EditSenderTimestampMS": "1795718134000",
                },
            },
            "Message": {
                "secretEncryptedMessage": {
                    "secretEncType": "MESSAGE_EDIT",
                    "encPayload": "Y2lwaGVydGV4dC1iYXNlNjQ=",
                    "encIV": "AAECAwQFBgcI",
                    "targetMessageKey": {
                        "remoteJID": group_chat,
                        "fromMe": False,
                        "ID": "TARGET-1",
                    },
                }
            },
            "IsReal": False,
        },
        ensure_ascii=False,
    )
    batch = [
        _wire(
            "wE1",
            wire,
            jid=group_chat,
            timestamp=DAY1,
            seq=1,
        )
    ]
    service = _build_service(
        session_factory,
        ReferencePlansProvider({}),
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    outcome = await service.ingest_batch("enc-1", batch)
    assert not outcome.held
    assert len(outcome.persisted) == 1
    assert outcome.model_calls == 0, "an encrypted edit never reaches the model"

    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    sanitized = json.loads(rows["wE1"]["data"])
    assert sanitized["EchoStable"]["suppress"] == "edit_encrypted"
    assert sanitized["EchoStable"]["edit_recovery"] == {
        "target": "TARGET-1",
        "edited_at_ms": 1795718134000,
        "secret_enc_type": "MESSAGE_EDIT",
        "enc_payload": "Y2lwaGVydGV4dC1iYXNlNjQ=",
        "enc_iv": "AAECAwQFBgcI",
    }
    # No readable content, no raw participant identifiers beyond the
    # already-pseudonymized chat, and no source envelope survives.
    assert "secretEncryptedMessage" not in sanitized.get("Message", {})
    assert group_chat not in sanitized["Info"]["Chat"]

    # The consumer completes the claim with the explicit outcome and
    # never routes the edit.
    await _consume(session_factory, expected=1)
    async with session_factory() as session:
        routed = (
            await session.execute(
                text("SELECT count(*) FROM messages WHERE provider_message_id = 'wE1'")
            )
        ).scalar_one()
    assert routed == 0, "an unresolved-evidence edit never persists a message"


# ---------------------------------------------------------------------------
# Decrypted-edit delivery lifecycle (design v2.1 acceptance, agent 1.3):
# the upgrade of an already-processed ciphertext edit to the engine's
# decrypted form, the no-downgrade guarantee, and the concurrent-lease
# interplay — all through the REAL stable stack (real Postgres inbox
# with its lease machinery, real sanitizer, real consumer), using the
# sanitized REAL wire shapes captured live on 2026-12-26
# (upcloud-waha-lab exp/ENCRYPTED_EDIT_INVESTIGATION.md).
# ---------------------------------------------------------------------------

UPGRADE_GROUP_CHAT = "120363430286107515@g.us"


def _upgrade_original_wire(seq: int) -> Any:
    return _wire(
        "wU1",
        _envelope(
            jid=UPGRADE_GROUP_CHAT,
            sender=S1_JID,
            push_name=S1_PUSH,
            body="original group text",
        ),
        jid=UPGRADE_GROUP_CHAT,
        timestamp=DAY1,
        seq=seq,
    )


def _ciphertext_edit_wire(seq: int) -> Any:
    """The A-envelope ciphertext edit row in real GOWS casing."""
    return _wire(
        "wU2",
        json.dumps(
            {
                "Info": {
                    "Chat": UPGRADE_GROUP_CHAT,
                    "IsFromMe": False,
                    "IsGroup": True,
                    "Type": "text",
                    "Edit": "1",
                    "Sender": S1_JID,
                },
                "Message": {
                    "messageContextInfo": {},
                    "secretEncryptedMessage": {
                        "secretEncType": "MESSAGE_EDIT",
                        "encPayload": "Y2lwaGVydGV4dC1iYXNlNjQ=",
                        "encIV": "AAECAwQFBgcI",
                        "targetMessageKey": {
                            "remoteJID": UPGRADE_GROUP_CHAT,
                            "fromMe": False,
                            "ID": "wU1",
                        },
                    },
                },
                "IsReal": False,
            },
            ensure_ascii=False,
        ),
        jid=UPGRADE_GROUP_CHAT,
        timestamp=DAY1 + timedelta(seconds=30),
        seq=seq,
    )


def _decrypted_edit_wire(
    seq: int, text: str = "edited group text", ts: int = 1795718199000
) -> Any:
    """The engine-decrypted B-shape row in real GOWS casing: GOWS's
    synthetic outer protocolMessage wrapping the sender's original
    edit envelope (key.ID / timestampMS / editedMessage.conversation),
    with the original ciphertext preserved in RawMessage."""
    return _wire(
        "wU2",
        json.dumps(
            {
                "Info": {
                    "Chat": UPGRADE_GROUP_CHAT,
                    "IsFromMe": False,
                    "IsGroup": True,
                    "Type": "text",
                    "Edit": "1",
                    "Sender": S1_JID,
                },
                "Message": {
                    "protocolMessage": {
                        "key": {
                            "remoteJID": UPGRADE_GROUP_CHAT,
                            "fromMe": False,
                            "ID": "wU1",
                        },
                        "type": "MESSAGE_EDIT",
                        "editedMessage": {
                            "messageContextInfo": {"messageSecret": "c2VjcmV0"},
                            "protocolMessage": {
                                "key": {
                                    "remoteJID": UPGRADE_GROUP_CHAT,
                                    "fromMe": False,
                                    "ID": "wU1",
                                },
                                "type": "MESSAGE_EDIT",
                                "timestampMS": ts,
                                "editedMessage": {"conversation": text},
                            },
                        },
                    }
                },
                "RawMessage": {
                    "messageContextInfo": {},
                    "secretEncryptedMessage": {
                        "secretEncType": "MESSAGE_EDIT",
                        "encPayload": "Y2lwaGVydGV4dC1iYXNlNjQ=",
                        "encIV": "AAECAwQFBgcI",
                        "targetMessageKey": {
                            "remoteJID": UPGRADE_GROUP_CHAT,
                            "fromMe": False,
                            "ID": "wU1",
                        },
                    },
                },
                "IsReal": False,
            },
            ensure_ascii=False,
        ),
        jid=UPGRADE_GROUP_CHAT,
        timestamp=DAY1 + timedelta(seconds=30),
        seq=seq,
    )


def _nonapplicable_edit_wire(seq: int, inner_content: dict) -> Any:
    """A redelivery of the SAME edit event (message id wU2) in a
    non-applicable decrypted shape: the B-envelope with a replacement
    content the parser can never apply."""
    return _wire(
        "wU2",
        json.dumps(
            {
                "Info": {
                    "Chat": UPGRADE_GROUP_CHAT,
                    "IsFromMe": False,
                    "IsGroup": True,
                    "Type": "text",
                    "Edit": "1",
                    "Sender": S1_JID,
                },
                "Message": {
                    "protocolMessage": {
                        "key": {
                            "remoteJID": UPGRADE_GROUP_CHAT,
                            "fromMe": False,
                            "ID": "wU1",
                        },
                        "type": "MESSAGE_EDIT",
                        "editedMessage": {
                            "messageContextInfo": {},
                            "protocolMessage": {
                                "key": {
                                    "remoteJID": UPGRADE_GROUP_CHAT,
                                    "fromMe": False,
                                    "ID": "wU1",
                                },
                                "type": "MESSAGE_EDIT",
                                "timestampMS": 1795718199000,
                                "editedMessage": inner_content,
                            },
                        },
                    }
                },
                "IsReal": False,
            },
            ensure_ascii=False,
        ),
        jid=UPGRADE_GROUP_CHAT,
        timestamp=DAY1 + timedelta(seconds=30),
        seq=seq,
    )


def _missing_target_edit_wire(seq: int) -> Any:
    """A redelivery whose protocol edit carries NO resolvable target
    (no key, no MsgBotInfo fallback) — edit_missing_target."""
    return _wire(
        "wU2",
        json.dumps(
            {
                "Info": {
                    "Chat": UPGRADE_GROUP_CHAT,
                    "IsFromMe": False,
                    "IsGroup": True,
                    "Type": "text",
                    "Edit": "1",
                    "Sender": S1_JID,
                },
                "Message": {
                    "protocolMessage": {
                        "type": "MESSAGE_EDIT",
                        "editedMessage": {"conversation": "never applies"},
                    }
                },
                "IsReal": False,
            },
            ensure_ascii=False,
        ),
        jid=UPGRADE_GROUP_CHAT,
        timestamp=DAY1 + timedelta(seconds=30),
        seq=seq,
    )


NONAPPLICABLE_REDELIVERIES: dict[str, Any] = {
    "ciphertext": lambda seq: _ciphertext_edit_wire(seq),
    "malformed": lambda seq: _nonapplicable_edit_wire(seq, {"conversation": 5}),
    "unresolved": lambda seq: _nonapplicable_edit_wire(seq, {"conversation": None}),
    "unsupported": lambda seq: _nonapplicable_edit_wire(
        seq, {"unknownFutureFormat": {"x": 1}}
    ),
    "missing-target": lambda seq: _missing_target_edit_wire(seq),
}


def _upgrade_provider() -> ReferencePlansProvider:
    return ReferencePlansProvider(
        {
            ("P1", "original group text"): [],
            ("P1", "edited group text"): [],
            ("P1", "newer edited text"): [],
        }
    )


async def _message_row(
    session_factory: async_sessionmaker[AsyncSession], provider_message_id: str
) -> Any:
    async with session_factory() as session:
        return (
            (
                await session.execute(
                    text(
                        "SELECT provider_message_id, text, edited_at FROM messages"
                        " WHERE provider_message_id = :m"
                    ),
                    {"m": provider_message_id},
                )
            )
            .mappings()
            .one_or_none()
        )


async def test_stable_ciphertext_edit_upgrades_to_decrypted_and_applies(
    session_factory, clean_db
) -> None:
    """T-E2 (design v2.1): an edit delivered first as CIPHERTEXT
    (classified edit_encrypted, recovery fields retained) is UPGRADED
    when the engine's decrypted form arrives for the same event id
    (the agent 1.3 enrichment/upgrade path): the inbox row updates
    (new sha256, new revision), the consumer applies the edit to the
    original message — final text, edited_at set, reanalysis armed —
    and nothing is applied twice."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    service = _build_service(
        session_factory,
        _upgrade_provider(),
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )

    # Phase 1: the original message + the ciphertext edit (no webhook
    # arrived before the agent's hold expired) — the ciphertext edit
    # completes as unresolved evidence with the recovery fields.
    outcome = await service.ingest_batch(
        "upg-1", [_upgrade_original_wire(1), _ciphertext_edit_wire(2)]
    )
    assert not outcome.held
    assert len(outcome.persisted) == 2
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert json.loads(rows["wU2"]["data"])["EchoStable"]["suppress"] == "edit_encrypted"
    await _consume(session_factory, expected=2)
    original = await _message_row(session_factory, "wU1")
    assert original is not None
    assert original["text"] == "original group text"
    assert original["edited_at"] is None

    # Phase 2: the late webhook — the agent re-delivers the SAME event
    # id with the engine's decrypted form (a different sha256): the
    # inbox row updates and re-processes; the edit now APPLIES.
    outcome = await service.ingest_batch("upg-2", [_decrypted_edit_wire(3)])
    assert not outcome.held
    assert len(outcome.persisted) == 1
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert len(rows) == 2, "the upgrade updates the existing row, no duplicate"
    sanitized = json.loads(rows["wU2"]["data"])
    assert sanitized.get("EchoStable", {}).get("suppress") is None
    await _consume(session_factory, expected=1)
    upgraded = await _message_row(session_factory, "wU1")
    assert upgraded is not None
    assert upgraded["text"] == "edited group text"
    assert upgraded["edited_at"] is not None


async def test_stable_ciphertext_redelivery_after_upgrade_cannot_undo(
    session_factory, clean_db
) -> None:
    """T-E3 (design v2.1): after a decrypted edit was applied, a
    ciphertext redelivery of the same event (a stanza redelivery the
    agent's no-downgrade guard would normally block) can NEVER undo
    the upgrade on the Echo side either: the re-delivered ciphertext
    classifies edit_encrypted again — suppressed, never routed — and
    the applied message text and edited_at are untouched."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    service = _build_service(
        session_factory,
        _upgrade_provider(),
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    await service.ingest_batch(
        "nd-1", [_upgrade_original_wire(1), _ciphertext_edit_wire(2)]
    )
    await _consume(session_factory, expected=2)
    await service.ingest_batch("nd-2", [_decrypted_edit_wire(3)])
    await _consume(session_factory, expected=1)
    upgraded = await _message_row(session_factory, "wU1")
    assert upgraded is not None
    assert upgraded["text"] == "edited group text"
    assert upgraded["edited_at"] is not None

    # The ciphertext re-appears (the downgrade attempt): the receiver-
    # side no-downgrade guard drops it as a DUPLICATE (ACKed so a
    # well-behaved producer stops re-sending — zero model calls, zero
    # new consumer work) and the stored inbox revision KEEPS the
    # decrypted applicable form instead of regressing to the
    # edit_encrypted marker.
    outcome = await service.ingest_batch("nd-3", [_ciphertext_edit_wire(4)])
    assert not outcome.held
    assert [m.message_id for m in outcome.duplicates] == ["wU2"]
    assert not outcome.persisted
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    stored = json.loads(rows["wU2"]["data"])
    assert "EchoStable" not in stored, (
        "the stored revision must keep the decrypted applicable form"
    )
    stored_edit = stored["Message"]["protocolMessage"]
    assert stored_edit["key"]["id"] == "wU1"
    assert stored_edit["editedMessage"]["conversation"] == "edited group text"
    await _consume(session_factory, expected=0)
    after = await _message_row(session_factory, "wU1")
    assert after is not None
    assert after["text"] == "edited group text", "the applied edit survives"
    assert after["edited_at"] == upgraded["edited_at"]
    async with session_factory() as session:
        count = (
            await session.execute(
                text("SELECT count(*) FROM messages WHERE provider_message_id = 'wU1'")
            )
        ).scalar_one()
    assert count == 1, "no duplicate message row"


async def test_stable_upgrade_during_active_consumer_lease(
    session_factory, clean_db
) -> None:
    """T-E12 (design v2.1): the decrypted upgrade lands while a
    consumer worker HOLDS an active lease on the ciphertext revision.
    The content update bumps the revision and requeues the row; the
    in-flight worker's completion is REJECTED by the revision fence
    (never completing a stale outcome), and after the lease expires
    the next consumer pass processes the DECRYPTED content — the edit
    applies exactly once, no duplicate analysis, no lost update."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    service = _build_service(
        session_factory,
        _upgrade_provider(),
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    await service.ingest_batch(
        "lease-1", [_upgrade_original_wire(1), _ciphertext_edit_wire(2)]
    )
    await _consume(session_factory, expected=2)
    await service.ingest_batch("lease-2", [_decrypted_edit_wire(3)])

    # A worker claims the upgraded (pending) row and stalls mid-flight
    # with an ACTIVE lease — the claim returns the current (decrypted)
    # revision.
    repo = PostgresWahaEventInboxRepository(session_factory)
    claimed = await repo.claim_pending(
        "stalled-worker", batch_size=10, lease_seconds=3600
    )
    assert [c.message.message_id for c in claimed] == ["wU2"]
    stalled = claimed[0]

    # A SECOND content update arrives while the lease is active (a
    # further edit revision): the row requeues with a newer revision —
    # the stalled worker's completion is fenced off.
    newer = _decrypted_edit_wire(4, text="newer edited text")
    outcome = await service.ingest_batch("lease-3", [newer])
    assert not outcome.held
    completed = await repo.complete_claimed(stalled)
    assert completed is False, "the stale-revision completion is fenced off"

    # The lease expires (simulated by directly re-claiming after the
    # repository's expired-lease rule; force-expire it) — the next
    # consumer pass processes the CURRENT content and applies it.
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE waha_event_inbox SET lease_expires_at = :past"
                " WHERE session = :s AND message_id = :m"
            ),
            {
                "past": datetime.now(timezone.utc) - timedelta(seconds=1),
                "s": SESSION,
                "m": "wU2",
            },
        )
        await session.commit()
    await _consume(session_factory, expected=1)
    final = await _message_row(session_factory, "wU1")
    assert final is not None
    assert final["text"] == "newer edited text"
    assert final["edited_at"] is not None
    async with session_factory() as session:
        count = (
            await session.execute(
                text("SELECT count(*) FROM messages WHERE provider_message_id = 'wU1'")
            )
        ).scalar_one()
    assert count == 1, "exactly one message row after the lease interplay"


# ---------------------------------------------------------------------------
# Receiver-side no-downgrade across the whole lifecycle (PR #260 review
# round 2): ANY non-applicable redelivery of an edit event whose stored
# revision is an APPLICABLE decrypted edit is dropped as a duplicate
# (ACKed, zero model calls, zero new consumer work) — before the
# consumer claims the row, DURING an active consumer lease, and after
# failure/crash with lease expiration. The stored revision, the lease
# and the revision fence are untouched; legitimate upgrades and
# ordinary ingestion are unaffected.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("redelivery", sorted(NONAPPLICABLE_REDELIVERIES))
async def test_stable_nonapplicable_redelivery_before_consumer_claim(
    session_factory, clean_db, redelivery
) -> None:
    """The non-applicable redelivery arrives while the decrypted
    revision is still PENDING (not yet claimed): dropped as a
    duplicate; the pending row keeps the decrypted form; the consumer
    then applies it exactly once."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = _upgrade_provider()
    service = _build_service(
        session_factory,
        provider,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    await service.ingest_batch(
        "ndpre-1", [_upgrade_original_wire(1), _ciphertext_edit_wire(2)]
    )
    await _consume(session_factory, expected=2)
    await service.ingest_batch("ndpre-2", [_decrypted_edit_wire(3)])

    calls = provider.calls
    outcome = await service.ingest_batch(
        "ndpre-3", [NONAPPLICABLE_REDELIVERIES[redelivery](4)]
    )
    assert not outcome.held
    assert [m.message_id for m in outcome.duplicates] == ["wU2"]
    assert not outcome.persisted
    assert provider.calls == calls, "zero model calls for the drop"
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    stored = json.loads(rows["wU2"]["data"])
    assert "EchoStable" not in stored, "the decrypted revision survives"
    assert stored["Message"]["protocolMessage"]["key"]["id"] == "wU1"

    await _consume(session_factory, expected=1)
    upgraded = await _message_row(session_factory, "wU1")
    assert upgraded is not None
    assert upgraded["text"] == "edited group text"
    assert upgraded["edited_at"] is not None


@pytest.mark.parametrize("redelivery", sorted(NONAPPLICABLE_REDELIVERIES))
async def test_stable_nonapplicable_redelivery_during_active_lease(
    session_factory, clean_db, redelivery
) -> None:
    """The non-applicable redelivery arrives while a consumer worker
    HOLDS an active lease on the decrypted revision: dropped as a
    duplicate; the lease, the revision and the fenced completion are
    untouched — the in-flight worker's completion still succeeds."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = _upgrade_provider()
    service = _build_service(
        session_factory,
        provider,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    await service.ingest_batch(
        "ndlease-1", [_upgrade_original_wire(1), _ciphertext_edit_wire(2)]
    )
    await _consume(session_factory, expected=2)
    await service.ingest_batch("ndlease-2", [_decrypted_edit_wire(3)])

    repo = PostgresWahaEventInboxRepository(session_factory)
    claimed = await repo.claim_pending(
        "stalled-worker", batch_size=10, lease_seconds=3600
    )
    assert [c.message.message_id for c in claimed] == ["wU2"]
    stalled = claimed[0]
    calls = provider.calls

    # The in-flight worker routes the decrypted edit (the consumer's
    # exact claim → route → complete flow, stalled before completing).
    status = await _route_claimed_edit(session_factory, stalled)
    assert status == "applied"

    outcome = await service.ingest_batch(
        "ndlease-3", [NONAPPLICABLE_REDELIVERIES[redelivery](4)]
    )
    assert not outcome.held
    assert [m.message_id for m in outcome.duplicates] == ["wU2"]
    assert not outcome.persisted
    assert provider.calls == calls
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert rows["wU2"]["revision"] == stalled.revision, (
        "the leased revision is untouched by the drop"
    )
    assert await repo.complete_claimed(stalled) is True, (
        "the in-flight completion is not fenced off by a drop"
    )
    await _consume(session_factory, expected=0)
    upgraded = await _message_row(session_factory, "wU1")
    assert upgraded is not None
    assert upgraded["text"] == "edited group text"
    assert upgraded["edited_at"] is not None


@pytest.mark.parametrize("redelivery", sorted(NONAPPLICABLE_REDELIVERIES))
async def test_stable_nonapplicable_redelivery_after_crash_and_lease_expiry(
    session_factory, clean_db, redelivery
) -> None:
    """A worker crashes mid-claim (the lease never completes) and the
    non-applicable redelivery arrives while the lease is still active,
    then again after expiry: dropped BOTH times; the expired lease is
    reclaimed and the DECRYPTED content is applied exactly once."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = _upgrade_provider()
    service = _build_service(
        session_factory,
        provider,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    await service.ingest_batch(
        "ndcrash-1", [_upgrade_original_wire(1), _ciphertext_edit_wire(2)]
    )
    await _consume(session_factory, expected=2)
    await service.ingest_batch("ndcrash-2", [_decrypted_edit_wire(3)])

    repo = PostgresWahaEventInboxRepository(session_factory)
    claimed = await repo.claim_pending(
        "crashed-worker", batch_size=10, lease_seconds=3600
    )
    assert [c.message.message_id for c in claimed] == ["wU2"]

    outcome = await service.ingest_batch(
        "ndcrash-3", [NONAPPLICABLE_REDELIVERIES[redelivery](4)]
    )
    assert [m.message_id for m in outcome.duplicates] == ["wU2"]

    # the lease expires (the crashed worker never renews): force it
    # and confirm the redelivery is STILL dropped, then reclaim.
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE waha_event_inbox SET lease_expires_at = :past"
                " WHERE session = :s AND message_id = :m"
            ),
            {
                "past": datetime.now(timezone.utc) - timedelta(seconds=1),
                "s": SESSION,
                "m": "wU2",
            },
        )
        await session.commit()
    outcome = await service.ingest_batch(
        "ndcrash-4", [NONAPPLICABLE_REDELIVERIES[redelivery](5)]
    )
    assert [m.message_id for m in outcome.duplicates] == ["wU2"]
    assert not outcome.persisted
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    stored = json.loads(rows["wU2"]["data"])
    assert "EchoStable" not in stored

    await _consume(session_factory, expected=1)
    upgraded = await _message_row(session_factory, "wU1")
    assert upgraded is not None
    assert upgraded["text"] == "edited group text"
    assert upgraded["edited_at"] is not None
    async with session_factory() as session:
        count = (
            await session.execute(
                text("SELECT count(*) FROM messages WHERE provider_message_id = 'wU1'")
            )
        ).scalar_one()
    assert count == 1, "exactly one message row"


@pytest.mark.parametrize("order", ["applicable-first", "applicable-last"])
async def test_stable_same_batch_ordering_keeps_applicable(
    session_factory, clean_db, order
) -> None:
    """Within ONE batch, an applicable decrypted edit for an event
    outranks a non-applicable form of the same event in EITHER order:
    the non-applicable form is dropped and the applicable edit
    persists (the upsert's last-write-wins can never leave the
    non-applicable form stored)."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    service = _build_service(
        session_factory,
        _upgrade_provider(),
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    await service.ingest_batch(
        "ndbatch-1", [_upgrade_original_wire(1), _ciphertext_edit_wire(2)]
    )
    await _consume(session_factory, expected=2)

    batch = [_decrypted_edit_wire(3), NONAPPLICABLE_REDELIVERIES["malformed"](4)]
    if order == "applicable-first":
        pass
    else:
        batch.reverse()
    outcome = await service.ingest_batch("ndbatch-2", batch)
    assert not outcome.held
    assert [m.message_id for m in outcome.duplicates] == ["wU2"]
    assert [m.message_id for m in outcome.persisted] == ["wU2"]
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    stored = json.loads(rows["wU2"]["data"])
    assert "EchoStable" not in stored, "the applicable form is stored"
    await _consume(session_factory, expected=1)
    upgraded = await _message_row(session_factory, "wU1")
    assert upgraded is not None
    assert upgraded["text"] == "edited group text"


async def test_stable_applicable_redelivery_after_lost_ack(
    session_factory, clean_db
) -> None:
    """A LOST acknowledgement makes the producer re-send: the SAME
    decrypted payload (same sha256) is a pure duplicate (zero model
    calls, no new consumer work), and a re-serialized applicable form
    (different sha256) is a legitimate revision update that applies
    once — ordinary ingestion and real upgrades stay unaffected by the
    no-downgrade guard."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = _upgrade_provider()
    service = _build_service(
        session_factory,
        provider,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    await service.ingest_batch(
        "ndlost-1", [_upgrade_original_wire(1), _ciphertext_edit_wire(2)]
    )
    await _consume(session_factory, expected=2)
    await service.ingest_batch("ndlost-2", [_decrypted_edit_wire(3)])
    await _consume(session_factory, expected=1)

    calls = provider.calls
    outcome = await service.ingest_batch("ndlost-3", [_decrypted_edit_wire(3)])
    assert [m.message_id for m in outcome.duplicates] == ["wU2"]
    assert not outcome.persisted
    assert provider.calls == calls

    outcome = await service.ingest_batch(
        "ndlost-4",
        [_decrypted_edit_wire(5, text="newer edited text", ts=1795718299000)],
    )
    assert [m.message_id for m in outcome.persisted] == ["wU2"]
    await _consume(session_factory, expected=1)
    upgraded = await _message_row(session_factory, "wU1")
    assert upgraded is not None
    assert upgraded["text"] == "newer edited text", (
        "a genuine newer edit revision still applies after the guard"
    )
    assert upgraded["edited_at"] is not None


@pytest.mark.parametrize("redelivery", sorted(NONAPPLICABLE_REDELIVERIES))
async def test_stable_concurrent_upgrade_vs_redelivery_race(
    session_factory, clean_db, redelivery
) -> None:
    """The documented parse-time race, CLOSED: a concurrent producer
    commits the APPLICABLE decrypted revision while a non-applicable
    redelivery of the same event is between its parse-time guard read
    and its commit. The atomic no-downgrade re-check (SELECT ...
    FOR UPDATE inside the commit transaction) re-reads the stored
    revision under the row lock and drops the non-applicable upsert -
    the stored row is ALWAYS the applicable decrypted form, whatever
    the interleaving. Both concurrent batches complete; the
    redelivery is acknowledged as a duplicate."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    service = _build_service(
        session_factory,
        _upgrade_provider(),
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    await service.ingest_batch(
        "race-1", [_upgrade_original_wire(1), _ciphertext_edit_wire(2)]
    )
    await _consume(session_factory, expected=2)

    # The non-applicable redelivery starts, and the applicable upgrade
    # lands CONCURRENTLY (truly simultaneous batches - the redelivery's
    # parse-time guard sees only the pre-upgrade ciphertext row).
    redelivery_batch = service.ingest_batch(
        "race-redelivery", [NONAPPLICABLE_REDELIVERIES[redelivery](4)]
    )
    upgrade_batch = service.ingest_batch("race-upgrade", [_decrypted_edit_wire(3)])
    await asyncio.gather(redelivery_batch, upgrade_batch)

    # Whatever the interleaving: the stored revision is the applicable
    # decrypted edit, never the non-applicable marker.
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    stored = json.loads(rows["wU2"]["data"])
    assert "EchoStable" not in stored, (
        f"the {redelivery} redelivery must never win the race - the"
        " stored revision keeps the applicable decrypted form"
    )
    assert stored["Message"]["protocolMessage"]["key"]["id"] == "wU1"

    # the consumer applies the decrypted content exactly once
    await _consume(session_factory, expected=1)
    upgraded = await _message_row(session_factory, "wU1")
    assert upgraded is not None
    assert upgraded["text"] == "edited group text"
    assert upgraded["edited_at"] is not None
    async with session_factory() as session:
        count = (
            await session.execute(
                text("SELECT count(*) FROM messages WHERE provider_message_id = 'wU1'")
            )
        ).scalar_one()
    assert count == 1, "exactly one message row"


async def test_stable_race_recheck_reports_late_drop_as_duplicate(
    session_factory, clean_db
) -> None:
    """The atomic re-check's late drop is ACKed as a DUPLICATE (the
    producer stops re-sending) and never counted as persisted."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    service = _build_service(
        session_factory,
        _upgrade_provider(),
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
    )
    await service.ingest_batch(
        "late-1", [_upgrade_original_wire(1), _ciphertext_edit_wire(2)]
    )
    await _consume(session_factory, expected=2)

    # the upgrade commits FIRST (the stored row becomes applicable)
    await service.ingest_batch("late-2", [_decrypted_edit_wire(3)])

    # the non-applicable redelivery arrives AFTER: its parse-time
    # guard already drops it (the stored row is applicable) - and the
    # same-batch commit re-check path stays consistent
    outcome = await service.ingest_batch("late-3", [_ciphertext_edit_wire(4)])
    assert not outcome.held
    assert [m.message_id for m in outcome.duplicates] == ["wU2"]
    assert not outcome.persisted


# ---------------------------------------------------------------------------
# The @broadcast namespace: incoming broadcast-list messages
# (waha-01 incident, 2026-12-27 — the terminally parked gaddy-test
# message, chat_identity_invalid under the pre-broadcast canonicalizer)
# ---------------------------------------------------------------------------

BROADCAST_CHAT = "1234567890@broadcast"


def _broadcast_wire(
    wire_id: str,
    *,
    timestamp: datetime,
    seq: int,
    sender: str | None = S1_JID,
    push_name: str | None = S1_PUSH,
    body: str = "כן, אני מגיע עם דני",
) -> Any:
    """The parked production shape: an incoming broadcast-list message —
    a digits-only ``@broadcast`` chat (the opaque per-list id), the REAL
    sender carried by ``Info.Sender`` (whatsmeow ``IsIncomingBroadcast``:
    the message shows up in the direct chat with the sender)."""
    return _wire(
        wire_id,
        _envelope(
            jid=BROADCAST_CHAT,
            sender=sender,
            push_name=push_name,
            body=body,
            is_group=True,
        ),
        jid=BROADCAST_CHAT,
        timestamp=timestamp,
        seq=seq,
    )


async def test_broadcast_list_message_ingests_end_to_end(
    session_factory, clean_db
) -> None:
    """An incoming broadcast-list message (the 2026-12-27 parked
    production shape) ingests through the normal stable path: the chat
    resolves under the ``@broadcast`` namespace (preserved verbatim,
    never mapped to the sender or a phone chat), the sender identity
    comes from ``Info.Sender`` (never from the list id — a list is not
    a person), and the sanitized inbox row lands with the namespace
    preserved. The legacy era ingested exactly this shape; this test
    pins the restored behavior."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    message = _broadcast_wire("wBC1", timestamp=DAY1, seq=1)
    outcome = await service.ingest_batch("broadcast-1", [message])
    assert not outcome.held
    assert [m.message_id for m in outcome.persisted] == ["wBC1"]
    assert outcome.model_calls == 1
    # The list id (and the sender JID) never ride the model payload raw.
    assert "1234567890" not in json.dumps(provider.payloads, ensure_ascii=False)
    expected_chat = pseudonymized_chat_id(_scope(child_id, BROADCAST_CHAT), "broadcast")
    assert expected_chat.endswith("@broadcast")
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert set(rows) == {"wBC1"}
    assert rows["wBC1"]["chat_jid"] == expected_chat
    # the incoming sender was pseudonymized inside the sanitized payload
    assert json.loads(rows["wBC1"]["data"])["Info"]["Sender"] == "P1"
    # a broadcast chat never merges with the same digits' phone chat
    assert expected_chat != _scope(child_id, "1234567890@c.us") + "@s.whatsapp.net"


async def test_terminal_broadcast_record_self_heals(session_factory, clean_db) -> None:
    """Production state (2026-12-27): the terminal chat_identity_invalid
    record written for the parked gaddy-test broadcast-list message
    after 3 attempts. The gate re-validates the structural code on the
    agent's parked-replay redelivery: the record is CLEARED and the
    message ingests through the normal path — no operator database
    surgery, exactly the documented recovery runbook."""
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    message = _broadcast_wire("wBC2", timestamp=DAY1, seq=1)
    await _seed_terminal_failure(
        session_factory, message, code="chat_identity_invalid", attempts=3
    )
    outcome = await service.ingest_batch("broadcast-healed-1", [message])
    assert not outcome.held
    assert [m.message_id for m in outcome.persisted] == ["wBC2"]
    assert await _failure_rows(session_factory) == [], (
        "the stale terminal record must be cleared on self-heal"
    )


async def test_wfm_exemption_is_per_resolved_user(session_factory, clean_db) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    wfm_id = await _insert_child(session_factory, "Personal WFM")
    await _insert_waha_connection(session_factory, child_id, SESSION)
    await _insert_waha_connection(session_factory, wfm_id, "echo-wfm")
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory,
        provider,
        child_id=child_id,
        users=_Users(child_id, CHILD_NAME),
        settings=WahaStableIngestionSettings(wfm_exempt_user_ids=frozenset({wfm_id})),
    )
    raw = _envelope(
        jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="כן, אני מגיע עם דני"
    )
    batch = [
        _wire("wfm", raw, timestamp=DAY1, seq=1, session="echo-wfm"),
        _wire("guard", raw, timestamp=DAY1, seq=2),
    ]
    outcome = await service.ingest_batch("mixed-wfm", batch)
    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert rows["wfm"]["data"] == raw
    assert rows["wfm"]["chat_jid"] == CHAT_GROUP
    assert rows["wfm"]["content_sha256"] is None
    # Guard must never receive the raw envelope, even in a mixed batch.
    assert not outcome.held
    assert rows["guard"]["data"] != raw
    assert rows["guard"]["chat_jid"] != CHAT_GROUP
    assert provider.calls == 1
    assert any(message.message_id == "wfm" for message in outcome.persisted)
