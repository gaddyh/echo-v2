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
from echo_v2.persistence.postgres_guard_external_entity import (
    PostgresGuardExternalEntityRepository,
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
from echo_v2.services.chat_ingestion import ChatIngestionService
from echo_v2.services.guard_external_entity_registry import (
    staged_external_entity_state,
)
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
        entities=PostgresGuardExternalEntityRepository(
            session_factory, hmac_secret=SECRET
        ),
        pseudonymization=GuardPseudonymizationService(
            provider, model=MODEL, hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
        excluded_chat_ids=excluded,
        settings=settings or WahaStableIngestionSettings(),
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
                "entity_id": "P2",
                "evidence_message_id": None,
            }
        ],
        ("P2", "דנה פה, דני בא?"): [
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
                "entity_id": "P2",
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
    assert w2["Message"]["conversation"] == "כן, אני מגיע עם E1"

    # Model input contract: the request carried no raw identifiers —
    # senders were the child marker / P label, the scope is opaque.
    payload = provider.payloads[0]
    senders = [m["sender"] for m in payload["conversation"]["latest_messages"]]
    assert senders == [CHILD_MARKER, "P1"]
    assert S1_JID not in json.dumps(payload)
    roster = payload["participant_roster"]
    assert roster == {"P1": [S1_PUSH]}

    # The registries persist only fingerprints and labels.
    async with session_factory() as session:
        participants = (
            (
                await session.execute(
                    text("SELECT participant_label FROM guard_participant_identities")
                )
            )
            .scalars()
            .all()
        )
        entities = (
            (
                await session.execute(
                    text("SELECT entity_label FROM guard_external_entities")
                )
            )
            .scalars()
            .all()
        )
    assert participants == ["P1"]
    assert entities == ["E1"]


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
    # E1 persists — and the request context is batch 1's TRANSFORMED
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
        ("P1", "כן, אני מגיע עם E1"),
    ]
    roster = payload["participant_roster"]
    assert roster["P1"] == [S1_PUSH]
    assert roster["P2"] == [S2_PUSH]

    rows = {row["message_id"]: row for row in await _inbox_rows(session_factory)}
    assert json.loads(rows["wA3"]["data"])["Info"]["Sender"] == "P1"
    assert json.loads(rows["wA4"]["data"])["Info"]["Sender"] == "P2"
    assert json.loads(rows["wA4"]["data"])["Message"]["conversation"] == "P2 פה, E1 בא?"

    # The P allocations did not renumber: P1 stayed S1 across batches.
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
    assert sorted(labels.values()) == ["P1", "P2"]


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
    assert rows[1]["text"] == "כן, אני מגיע עם E1"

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


async def test_stable_held_review_required_records_bounded_failures(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    # An empty plan leaves the roster name unclassified → coverage gap →
    # review_required (a deterministic, content-stage failure).
    provider = ReferencePlansProvider({("P1", "שלומי בא?"): []})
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
            "wH1",
            _envelope(
                jid=CHAT_GROUP, sender=S1_JID, push_name=S1_PUSH, body="שלומי בא?"
            ),
            timestamp=DAY1,
            seq=1,
        )
    ]
    outcome = await service.ingest_batch("h1", batch)
    assert not outcome.persisted
    assert not outcome.duplicates
    assert len(outcome.held) == 1
    assert outcome.held[0].failure_code == "review_required"
    assert outcome.review_required == 1
    # Nothing was persisted and no ACK may claim otherwise.
    assert await _inbox_rows(session_factory) == []

    records = await _failure_rows(session_factory)
    assert len(records) == 1
    assert records[0]["failure_code"] == "review_required"
    assert records[0]["attempts"] == 1
    assert not records[0]["terminal"]

    # The backoff gate: a redelivery inside the window fast-fails
    # without any model call.
    calls = provider.calls
    outcome = await service.ingest_batch("h1-retry", batch)
    assert not outcome.persisted
    assert outcome.held[0].failure_code == "review_required"
    assert provider.calls == calls

    # Attempts are bounded: the second recorded failure is terminal,
    # and later redeliveries fast-fail forever (no model calls).

    await PostgresWahaIngestionFailureRepository(session_factory).record_failure(
        session=batch[0].session,
        message_id=batch[0].message_id,
        sha256=batch[0].sha256,
        failure_code="review_required",
        batch_id="h1",
        max_attempts=2,
        backoff_base_seconds=0,
    )
    calls = provider.calls
    outcome = await service.ingest_batch("h1-retry2", batch)
    assert not outcome.persisted
    assert outcome.held[0].failure_code == "review_required"
    assert provider.calls == calls
    records = await _failure_rows(session_factory)
    assert records[0]["terminal"] is True

    # Recovery: deleting the record re-enables delivery attempts.
    async with session_factory() as session:
        await session.execute(text("DELETE FROM waha_ingestion_failures"))
        await session.commit()
    fixed = ReferencePlansProvider(
        {
            ("P1", "שלומי בא?"): [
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
    service2 = _build_service(
        session_factory, fixed, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    outcome = await service2.ingest_batch("h1-fixed", batch)
    assert len(outcome.persisted) == 1
    assert not outcome.held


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


async def test_stale_state_retry_reloads_and_recommits(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    provider = ReferencePlansProvider(_plans())
    service = _build_service(
        session_factory, provider, child_id=child_id, users=_Users(child_id, CHILD_NAME)
    )
    real_entities = service._entities

    class RacingEntities:
        """Simulates a concurrent batch committing the same scope first.

        The first ``commit_staged`` for this chunk is preceded by a
        competing commit (a different alias mapping, so the version
        moves) — the chunk's own commit is then refused as stale, and
        the orchestrator must reload and re-run.
        """

        def __init__(self) -> None:
            self.raced = False

        async def load_state(self, *, monitored_child_id: str, scope: str):
            return await real_entities.load_state(
                monitored_child_id=monitored_child_id, scope=scope
            )

        async def commit_staged(self, **kwargs: Any) -> int:
            if not self.raced:
                self.raced = True
                base = await real_entities.load_state(
                    monitored_child_id=kwargs["monitored_child_id"],
                    scope=kwargs["staging"].scope,
                )
                racing = staged_external_entity_state(
                    base,
                    {
                        "version": base.runtime_version or _RUNTIME_VERSION,
                        "participants": {},
                        "entities": {**base.alias_hashes, "f" * 64: "E7"},
                        "next_p": 1,
                        "next_e": max(base.next_entity_number, 8),
                    },
                )
                await real_entities.commit_staged(
                    monitored_child_id=kwargs["monitored_child_id"],
                    staging=racing,
                )
            return await real_entities.commit_staged(**kwargs)

    # First batch commits normally (E1 exists, version 1).
    await service.ingest_batch("s0", _batch1())
    service._entities = RacingEntities()
    outcome = await service.ingest_batch(
        "s1",
        [
            _wire(
                "wS1",
                _envelope(
                    jid=CHAT_GROUP,
                    sender=S2_JID,
                    push_name=S2_PUSH,
                    body="דנה פה, דני בא?",
                ),
                timestamp=DAY2,
                seq=1,
            )
        ],
    )
    assert not outcome.held
    assert outcome.stale_retries >= 1
    assert len(outcome.persisted) == 1
    # The racing E7 mapping is durable AND the retried commit kept E1.
    async with session_factory() as session:
        labels = sorted(
            (
                await session.execute(
                    text("SELECT entity_label FROM guard_external_entities")
                )
            )
            .scalars()
            .all()
        )
    assert labels == ["E1", "E7"]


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
    assert labels == ["P1"]


async def test_stable_concurrent_batches_different_chats(
    session_factory, clean_db
) -> None:
    child_id = await _insert_child(session_factory, CHILD_NAME)
    await _insert_waha_connection(session_factory, child_id, SESSION)
    other_chat = "987654321098@g.us"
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
    # Each scope allocated its own label space: one participant per
    # chat, each the scope-local P1 (the scope is child + chat).
    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT scope_hash, participant_label"
                    " FROM guard_participant_identities"
                    " ORDER BY scope_hash"
                )
            )
        ).all()
    assert len(rows) == 2
    assert {row[1] for row in rows} == {"P1"}
    assert rows[0][0] != rows[1][0]
