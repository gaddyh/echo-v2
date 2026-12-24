"""Baileys stable-pseudonymized ingestion — Phase 2E compatibility tests.

Replays fully SYNTHETIC Baileys connector events (fictional identities,
the Phase 2B replay fixture style) through the REAL stable stack on a
migrated Postgres: the EXISTING ``BaileysMessageConsumer`` claim/lease/
ledger path, the stable-pseudonymization orchestrator
(``services/baileys_stable_ingestion.py``), the Phase 2A/2B registries
and services, the ``ChatIngestionService`` persistence and the
consumer's completion semantics.

Covers: sanitized durable messages (P-label senders, opaque chat ids,
pseudonymized text, identifier redaction, media file names dropped,
media decryption fields kept), the monitored child's preserved
identity on outbound, stable P/E labels across batches and freshly
constructed services (restart semantics), byte-identical
previously-pseudonymized context, private chats and groups, multiple
chats and multiple children in one batch, duplicate delivery, worker
restart after a partial commit (idempotent recovery, no duplicates),
partial failure and retry through the existing ledger, ambiguous
names (distinct senders never merged; alternative-identity tokens),
newsletter bypass, the excluded service chat, the legacy→stable
cutover (new chat rows, legacy rows never context and never valid
stable-mode analysis input), claim-lease renewal, the concurrent
allocation fence, unknown connections, invalid sender identities,
missing child names, and durable-storage privacy scans (no raw
JIDs/LIDs/names/phones anywhere).
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from guardmyteen_ai.identity_pseudonymizer import IdentityMention, IdentityPlan
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.integrations.baileys.events import BaileysMessageEvent
from echo_v2.persistence.baileys_events import BaileysEventRepository
from echo_v2.persistence.postgres_chat import (
    PostgresIngestionRepository,
    PostgresMessageRepository,
)
from echo_v2.persistence.postgres_guard_identity import (
    PostgresGuardParticipantIdentityRepository,
)
from echo_v2.persistence.postgres_whatsapp_connections import (
    PostgresWhatsAppConnectionRepository,
)
from echo_v2.services.baileys_message_consumer import BaileysMessageConsumer
from echo_v2.services.baileys_stable_ingestion import (
    BaileysStableIngestionService,
    BaileysStableItem,
)
from echo_v2.services.chat_ingestion import ChatIngestionService
from echo_v2.services.guard_conversation import resolve_sender_labels
from echo_v2.services.guard_identity_registry import (
    GuardParticipantIdentityRegistry,
    parse_guard_identity_hmac_secret,
    scope_fingerprint,
)
from echo_v2.services.guard_pseudonymization import GuardPseudonymizationService
from echo_v2.services.waha_stable_ingestion import (
    pseudonymized_chat_id,
    redact_text_identifiers,
)

pytestmark = pytest.mark.asyncio

SECRET = parse_guard_identity_hmac_secret("7c" * 32)
MODEL = "stable-test-model"
CHILD_NAME = "מיקה"
CHILD_MARKER = f"{CHILD_NAME} (monitored child)"
CHILD_JID = "972505555555@s.whatsapp.net"
CHAT_GROUP = "169776148148341@g.us"
CHAT_GROUP_2 = "181200112233@g.us"
CHAT_PRIVATE = "972509876543@s.whatsapp.net"
CHAT_LID = "7123456789@lid"
CHAT_NEWSLETTER = "123456789@newsletter"
BOT_CHAT = "972559937256@s.whatsapp.net"
BOT_CHAT_CUS = "972559937256@c.us"
S1_JID = "972501111111@s.whatsapp.net"
S1_PUSH = "שלומי"
S2_JID = "972502222222@s.whatsapp.net"
S2_PUSH = "דנה"
DAY1 = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
DAY2 = DAY1 + timedelta(days=5)


# ---------------------------------------------------------------------------
# Wire helpers (fictional connector events — the versioned contract)
# ---------------------------------------------------------------------------


def _message_event(
    *,
    event_id: str,
    message_id: str,
    connection_id: str,
    chat_id: str,
    is_group: bool,
    direction: str,
    timestamp: datetime,
    text: str | None = None,
    sender: dict[str, str] | None = None,
    chat_name: str | None = None,
    kind: str = "text",
    media: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": 1,
        "event_type": "message",
        "event_id": event_id,
        "provider": "baileys",
        "connection_id": connection_id,
        "chat_id": chat_id,
        "provider_message_id": message_id,
        "direction": direction,
        "source": "user" if direction == "outbound" else None,
        "timestamp": timestamp.isoformat(),
        "kind": kind,
        "is_group": is_group,
    }
    if text is not None:
        payload["text"] = text
    if sender is not None:
        payload["sender"] = sender
    if chat_name is not None:
        payload["chat_name"] = chat_name
    if media is not None:
        payload.update(media)
    return payload


def _sender(jid: str, push: str | None) -> dict[str, str]:
    sender: dict[str, str] = {"canonical_id": jid}
    if push is not None:
        sender["display_name"] = push
    return sender


_MEDIA_FIELDS = {
    "media_reference": "baileys:conn:m1",
    "media_download_url": "https://mmg-fna.whatsapp.net/d/abc123",
    "media_mime_type": "audio/ogg; codecs=opus",
    "media_size": 7023,
    "media_file_name": "voice-note-שלומי.ogg",
}


async def _create_connector_tables(session_factory) -> None:
    async with session_factory() as session:
        await session.execute(text("CREATE SCHEMA IF NOT EXISTS whatsapp_connector"))
        await session.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS whatsapp_connector.connections (
                    id uuid PRIMARY KEY,
                    status text NOT NULL DEFAULT 'provisioning',
                    raw_status text,
                    state_version bigint NOT NULL DEFAULT 0
                )
                """
            )
        )
        await session.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS whatsapp_connector.event_inbox (
                    id bigserial PRIMARY KEY,
                    event_id text NOT NULL,
                    connection_id uuid NOT NULL
                        REFERENCES whatsapp_connector.connections(id) ON DELETE CASCADE,
                    event_type text NOT NULL,
                    payload jsonb NOT NULL,
                    received_at timestamptz NOT NULL DEFAULT now(),
                    processed_at timestamptz,
                    UNIQUE(connection_id, event_id)
                )
                """
            )
        )
        await session.commit()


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


async def _insert_baileys_connection(
    session_factory: async_sessionmaker[AsyncSession],
    user_id: str,
    connector_id: str,
) -> str:
    async with session_factory() as session:
        row = (
            await session.execute(
                text(
                    "INSERT INTO whatsapp_connections"
                    " (user_id, provider, provider_connection_id, credentials,"
                    "  webhook_token_hash, connection_status)"
                    " VALUES (:u, 'baileys', :s, 'x'::bytea, 'h'::bytea, 'connected')"
                    " RETURNING id"
                ),
                {"u": user_id, "s": connector_id},
            )
        ).scalar_one()
        await session.commit()
    return str(row)


async def _insert_events(
    session_factory: async_sessionmaker[AsyncSession],
    payloads: list[dict[str, Any]],
) -> None:
    async with session_factory() as session:
        for payload in payloads:
            await session.execute(
                text(
                    "INSERT INTO whatsapp_connector.event_inbox"
                    " (event_id, connection_id, event_type, payload)"
                    " VALUES (:event_id, :connection_id, 'message',"
                    " CAST(:payload AS jsonb))"
                ),
                {
                    "event_id": payload["event_id"],
                    "connection_id": payload["connection_id"],
                    "payload": json.dumps(payload, ensure_ascii=False),
                },
            )
        await session.commit()


class _Users:
    """ChildNameResolver stand-in backed by the inserted users row."""

    def __init__(self, child_id: str, first_name: str | None) -> None:
        self._child_id = child_id
        self._first_name = first_name

    async def get_user_info_by_id(self, user_id: str) -> tuple[str, str | None] | None:
        if user_id == self._child_id:
            return ("+972500000000", self._first_name)
        return None


class _MapUsers:
    """ChildNameResolver stand-in for several children."""

    def __init__(self, names: dict[str, str | None]) -> None:
        self._names = names

    async def get_user_info_by_id(self, user_id: str) -> tuple[str, str | None] | None:
        if user_id in self._names:
            return ("+972500000000", self._names[user_id])
        return None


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
    """Gold plans keyed by (request sender, redacted input text).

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
# Harness: child, connection, consumer + stable stack
# ---------------------------------------------------------------------------


def _build_stack(
    session_factory: async_sessionmaker[AsyncSession],
    provider: ReferencePlansProvider,
    *,
    users: _Users | _MapUsers,
    excluded: frozenset[str] = frozenset(),
    worker_id: str = "stable-worker",
) -> tuple[BaileysMessageConsumer, BaileysStableIngestionService]:
    ingestion = ChatIngestionService(
        PostgresIngestionRepository(session_factory), private_only=False
    )
    stable = BaileysStableIngestionService(
        messages=PostgresMessageRepository(session_factory),
        ingestion=ingestion,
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
    )
    consumer = BaileysMessageConsumer(
        BaileysEventRepository(session_factory),
        ingestion,
        worker_id=worker_id,
        stable_ingestion=stable,
    )
    return consumer, stable


async def _messages_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[dict[str, Any]]:
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT provider_message_id, chat_id, direction, sender_id,"
                        " sender_name, chat_name, text, message_type, media_file_name,"
                        " media_mime_type, media_size FROM messages"
                        " ORDER BY timestamp, provider_message_id"
                    )
                )
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]


async def _ledger_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, dict[str, Any]]:
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT event_id, status, last_error, attempt_count"
                        " FROM baileys_connector_event_processing ORDER BY event_id"
                    )
                )
            )
            .mappings()
            .all()
        )
        return {row["event_id"]: dict(row) for row in rows}


async def _inbox_processed(
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, bool]:
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT event_id, processed_at IS NOT NULL AS done"
                        " FROM whatsapp_connector.event_inbox ORDER BY event_id"
                    )
                )
            )
            .mappings()
            .all()
        )
        return {row["event_id"]: bool(row["done"]) for row in rows}


async def _registry_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[tuple[str, ...]]:
    async with session_factory() as session:
        return sorted(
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


def _scope(child_id: str, chat: str = CHAT_GROUP) -> str:
    return scope_fingerprint(
        SECRET, monitored_child_id=child_id, canonical_chat_id=chat
    )


def _pchat(child_id: str, chat: str = CHAT_GROUP) -> str:
    return pseudonymized_chat_id(_scope(child_id, chat), chat.rpartition("@")[2])


def _mention(
    surface: str, role: str = "other_person", entity: str | None = "E1"
) -> dict[str, Any]:
    return {
        "surface": surface,
        "occurrence": 1,
        "role": role,
        "entity_id": entity,
        "evidence_message_id": None,
    }


def _plans() -> dict[tuple[str, str], list[dict[str, Any]]]:
    return {
        (CHILD_MARKER, "שלומי בא מחר?"): [
            _mention("שלומי", role="participant", entity="P1")
        ],
        ("P1", "כן, אני מגיע עם דני"): [_mention("דני")],
        ("P1", "חזרתי! דנה באה איתי"): [
            _mention("דנה", role="participant", entity="P3")
        ],
        ("P3", "דנה פה, דני בא?"): [
            _mention("דני"),
            _mention("דנה", role="participant", entity="P3"),
        ],
    }


async def _setup_child(
    session_factory: async_sessionmaker[AsyncSession],
    first_name: str | None = CHILD_NAME,
) -> tuple[str, str, _Users]:
    await _create_connector_tables(session_factory)
    child_id = await _insert_child(session_factory, first_name)
    connector_id = str(uuid.uuid4())
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO whatsapp_connector.connections(id, status, raw_status)"
                " VALUES (:id, 'connected', 'open')"
            ),
            {"id": connector_id},
        )
        await session.commit()
    await _insert_baileys_connection(session_factory, child_id, connector_id)
    return child_id, connector_id, _Users(child_id, first_name)


def _group_events(
    connector_id: str, start: int = 1, *, day: datetime = DAY1
) -> list[dict[str, Any]]:
    return [
        _message_event(
            event_id="e1",
            message_id="m1",
            connection_id=connector_id,
            chat_id=CHAT_GROUP,
            is_group=True,
            direction="outbound",
            timestamp=day,
            text="שלומי בא מחר?",
            sender=_sender(CHILD_JID, CHILD_NAME),
            chat_name="חברים",
        ),
        _message_event(
            event_id="e2",
            message_id="m2",
            connection_id=connector_id,
            chat_id=CHAT_GROUP,
            is_group=True,
            direction="inbound",
            timestamp=day + timedelta(minutes=1),
            text="כן, אני מגיע עם דני",
            sender=_sender(S1_JID, S1_PUSH),
        ),
    ]


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------


async def test_stable_end_to_end_sanitized_messages_and_identities(
    session_factory, clean_db
) -> None:
    child_id, connector_id, users = await _setup_child(session_factory)
    provider = ReferencePlansProvider(_plans())
    consumer, _ = _build_stack(session_factory, provider, users=users)

    processed = await consumer.run_once()
    assert processed == 0  # nothing claimed yet

    await _insert_events(session_factory, _group_events(connector_id))
    processed = await consumer.run_once()
    assert processed == 2

    rows = await _messages_rows(session_factory)
    assert len(rows) == 2
    expected_chat = _pchat(child_id)
    outbound, inbound = rows
    # The opaque chat id (scope fingerprint + server suffix).
    assert {row["chat_id"] for row in rows} == {expected_chat}
    # The monitored child's identity is preserved on outbound; the raw
    # group display name never persists (third-party data).
    assert outbound["direction"] == "outbound"
    assert outbound["sender_id"] == CHILD_JID
    assert outbound["sender_name"] == CHILD_NAME
    assert outbound["chat_name"] is None
    assert outbound["text"] == "P1 בא מחר?"
    # Third-party identity: the P label, never the raw JID or name.
    assert inbound["direction"] == "inbound"
    assert inbound["sender_id"] == "P1"
    assert inbound["sender_name"] == "P1"
    assert inbound["chat_name"] is None
    assert inbound["text"] == "כן, אני מגיע עם P2"

    # Model input contract: the request carried no raw identifiers —
    # senders were the child marker / P label, the scope is opaque, the
    # roster is this batch's own push-name evidence.
    assert provider.calls == 1
    payload = provider.payloads[0]
    senders = [m["sender"] for m in payload["conversation"]["latest_messages"]]
    assert senders == [CHILD_MARKER, "P1"]
    assert S1_JID not in json.dumps(payload)
    assert payload["participant_roster"] == {"P1": [S1_PUSH]}

    # The unified registry persists only fingerprints and labels.
    assert await _registry_rows(session_factory) == [
        ("P1", "alias"),
        ("P1", "sender"),
        ("P2", "name"),
    ]

    # The claim ledger and the transport inbox are marked consumed.
    ledger = await _ledger_rows(session_factory)
    assert {row["status"] for row in ledger.values()} == {"processed"}
    assert all((await _inbox_processed(session_factory)).values())

    # Privacy sentinel: nothing raw survives into durable message
    # storage (the connector inbox keeps the raw payload — the accepted
    # transitional transport buffer, outside the messages boundary).
    blob = json.dumps(rows, ensure_ascii=False, default=str)
    for sentinel in (S1_JID, S1_PUSH, CHAT_GROUP, "חברים", "דני", "שלומי בא מחר?"):
        assert sentinel not in blob


async def test_stable_private_chats_groups_and_multiple_chats_one_batch(
    session_factory, clean_db
) -> None:
    child_id, connector_id, users = await _setup_child(session_factory)
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="m1",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY1,
                text="מי בא?",
                sender=_sender(S1_JID, S1_PUSH),
            ),
            _message_event(
                event_id="e2",
                message_id="m2",
                connection_id=connector_id,
                chat_id=CHAT_PRIVATE,
                is_group=False,
                direction="inbound",
                timestamp=DAY1 + timedelta(minutes=1),
                text="הכל טוב?",
                sender=_sender(S2_JID, S2_PUSH),
            ),
            _message_event(
                event_id="e3",
                message_id="m3",
                connection_id=connector_id,
                chat_id=CHAT_LID,
                is_group=False,
                direction="inbound",
                timestamp=DAY1 + timedelta(minutes=2),
                text="בוקר",
                sender=_sender("7123456789@lid", "לידור"),
            ),
        ],
    )
    provider = ReferencePlansProvider(
        {
            ("P1", "מי בא?"): [],
            ("P1", "הכל טוב?"): [],
            ("P1", "בוקר"): [],
        }
    )
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 3

    rows = {
        row["provider_message_id"]: row for row in await _messages_rows(session_factory)
    }
    assert len(rows) == 3
    # Each canonical chat is its own scope; the suffix is preserved so
    # every downstream suffix-based branch keeps working.
    assert rows["m1"]["chat_id"] == _pchat(child_id, CHAT_GROUP)
    assert rows["m2"]["chat_id"] == _pchat(child_id, CHAT_PRIVATE)
    assert rows["m3"]["chat_id"] == _pchat(child_id, CHAT_LID)
    assert rows["m3"]["chat_id"].endswith("@lid")
    # Per-scope label sequences: each chat's first sender is its P1.
    assert all(row["sender_name"] == "P1" for row in rows.values())
    # A private chat displays the P label (the effective chat name).
    assert rows["m2"]["chat_name"] == "P1"


async def test_stable_multiple_children_isolated_namespaces(
    session_factory, clean_db
) -> None:
    child_id, connector_id, _users = await _setup_child(session_factory)
    other_child = await _insert_child(session_factory, "אחר")
    other_connector = str(uuid.uuid4())
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO whatsapp_connector.connections(id, status, raw_status)"
                " VALUES (:id, 'connected', 'open')"
            ),
            {"id": other_connector},
        )
        await session.commit()
    await _insert_baileys_connection(session_factory, other_child, other_connector)

    events = _group_events(connector_id) + [
        _message_event(
            event_id="e3",
            message_id="m3",
            connection_id=other_connector,
            chat_id=CHAT_GROUP,
            is_group=True,
            direction="inbound",
            timestamp=DAY1 + timedelta(minutes=2),
            text="שלומי בא מחר?",
            sender=_sender(S1_JID, S1_PUSH),
        )
    ]
    await _insert_events(session_factory, events)
    provider = ReferencePlansProvider(
        {
            (CHILD_MARKER, "שלומי בא מחר?"): [
                _mention("שלומי", role="participant", entity="P1")
            ],
            ("P1", "כן, אני מגיע עם דני"): [_mention("דני")],
            ("P1", "שלומי בא מחר?"): [
                _mention("שלומי", role="participant", entity="P1")
            ],
        }
    )
    consumer, _ = _build_stack(
        session_factory,
        provider,
        users=_MapUsers({child_id: CHILD_NAME, other_child: "אחר"}),
    )
    assert await consumer.run_once() == 3

    rows = {
        row["provider_message_id"]: row for row in await _messages_rows(session_factory)
    }
    # The same physical chat maps to DIFFERENT pseudonymized ids per
    # monitored child (the scope includes the child) — the children's
    # identity namespaces never mix.
    assert rows["m1"]["chat_id"] == _pchat(child_id)
    assert rows["m3"]["chat_id"] == _pchat(other_child)
    assert rows["m1"]["chat_id"] != rows["m3"]["chat_id"]


async def test_stable_consecutive_batches_stable_labels_and_context(
    session_factory, clean_db
) -> None:
    _child_id, connector_id, users = await _setup_child(session_factory)
    provider = ReferencePlansProvider(_plans())
    consumer, _ = _build_stack(session_factory, provider, users=users)
    await _insert_events(session_factory, _group_events(connector_id))
    assert await consumer.run_once() == 2

    # Batch 2, days later, with FRESH service instances (restart
    # semantics): P1 returns, a new sender allocates the next label, and
    # the request context is batch 1's TRANSFORMED text, byte-identical
    # (never re-transformed).
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e3",
                message_id="m3",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY2,
                text="חזרתי! דנה באה איתי",
                sender=_sender(S1_JID, S1_PUSH),
            ),
            _message_event(
                event_id="e4",
                message_id="m4",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY2 + timedelta(minutes=1),
                text="דנה פה, דני בא?",
                sender=_sender(S2_JID, S2_PUSH),
            ),
        ],
    )
    provider2 = ReferencePlansProvider(_plans())
    consumer2, _ = _build_stack(
        session_factory, provider2, users=users, worker_id="stable-worker-2"
    )
    assert await consumer2.run_once() == 2

    payload = provider2.payloads[0]
    previous = payload["conversation"]["previous_messages"]
    assert [(m["sender"], m["text"]) for m in previous] == [
        (CHILD_MARKER, "P1 בא מחר?"),
        ("P1", "כן, אני מגיע עם P2"),
    ]
    roster = payload["participant_roster"]
    assert roster["P1"] == [S1_PUSH]
    assert roster["P3"] == [S2_PUSH]

    rows = {
        row["provider_message_id"]: row for row in await _messages_rows(session_factory)
    }
    assert rows["m3"]["sender_name"] == "P1"
    assert rows["m4"]["sender_name"] == "P3"
    assert rows["m4"]["text"] == "P3 פה, P2 בא?"
    # Stable across batches, restarts and workers: the sender P1 kept
    # its label; the mentioned person kept P2; the new sender took P3.
    labels = {row[0] for row in await _registry_rows(session_factory)}
    assert {"P1", "P2", "P3"} <= labels


async def test_stable_private_chat_missing_sender_falls_back_to_chat_jid(
    session_factory, clean_db
) -> None:
    _child_id, connector_id, users = await _setup_child(session_factory)
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="m1",
                connection_id=connector_id,
                chat_id=CHAT_PRIVATE,
                is_group=False,
                direction="inbound",
                timestamp=DAY1,
                text="הכל טוב",
            ),
        ],
    )
    provider = ReferencePlansProvider({("P1", "הכל טוב"): []})
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 1
    rows = await _messages_rows(session_factory)
    # A private 1:1 inbound with no sender: the chat JID IS the
    # counterpart identity (exact equivalence, not a guess).
    assert rows[0]["sender_name"] == "P1"
    assert CHAT_PRIVATE not in json.dumps(rows, ensure_ascii=False, default=str)


async def test_stable_group_missing_sender_holds(session_factory, clean_db) -> None:
    _child_id, connector_id, users = await _setup_child(session_factory)
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="m1",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY1,
                text="מי פה?",
            ),
        ],
    )
    provider = ReferencePlansProvider()
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 0
    assert await _messages_rows(session_factory) == []
    ledger = await _ledger_rows(session_factory)
    assert ledger["e1"]["status"] == "failed"
    assert ledger["e1"]["last_error"] == "sender_identity_invalid"
    assert not (await _inbox_processed(session_factory))["e1"]


async def test_stable_phone_number_and_jid_redaction(session_factory, clean_db) -> None:
    _child_id, connector_id, users = await _setup_child(session_factory)
    raw_text = "שלומי בא מחר? תתקשר 0521234567 או 972501111111@s.whatsapp.net"
    redacted = redact_text_identifiers(raw_text, SECRET)
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="m1",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="outbound",
                timestamp=DAY1,
                text=raw_text,
                sender=_sender(CHILD_JID, CHILD_NAME),
            ),
        ],
    )
    provider = ReferencePlansProvider({(CHILD_MARKER, redacted): [_mention("שלומי")]})
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 1

    rows = await _messages_rows(session_factory)
    text = rows[0]["text"]
    assert text.startswith("P1 בא מחר?")
    assert "0521234567" not in text
    assert "@s.whatsapp.net" not in text
    assert text.count("#") == 2
    # The model request itself never saw the raw identifiers (the
    # redaction precedes the model call).
    assert "0521234567" not in json.dumps(provider.payloads[0])
    # Stable tokens: the same number maps to the same token forever.
    assert text == redacted.replace("שלומי", "P1")


async def test_stable_ambiguous_names_distinct_senders_not_merged(
    session_factory, clean_db
) -> None:
    _child_id, connector_id, users = await _setup_child(session_factory)
    # Seed the name key: the child mentions דנה (P1).
    seed_provider = ReferencePlansProvider(
        {(CHILD_MARKER, "דנה כעסה"): [_mention("דנה")]}
    )
    seed_consumer, _ = _build_stack(session_factory, seed_provider, users=users)
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="m1",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="outbound",
                timestamp=DAY1,
                text="דנה כעסה",
                sender=_sender(CHILD_JID, CHILD_NAME),
            )
        ],
    )
    assert await seed_consumer.run_once() == 1

    # Sender A (push דנה) links to P1; sender B (same push) must NOT —
    # distinct senders are never merged because their names match.
    provider = ReferencePlansProvider(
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
    consumer, _ = _build_stack(session_factory, provider, users=users)
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e2",
                message_id="m2",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY2,
                text="שלום",
                sender=_sender(S1_JID, "דנה"),
            ),
            _message_event(
                event_id="e3",
                message_id="m3",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY2 + timedelta(minutes=1),
                text="דנה אמרה משהו",
                sender=_sender(S2_JID, "דנה"),
            ),
        ],
    )
    assert await consumer.run_once() == 2
    rows = {
        row["provider_message_id"]: row for row in await _messages_rows(session_factory)
    }
    assert rows["m2"]["sender_name"] == "P1"
    assert rows["m3"]["sender_name"] == "P2"
    # The mention of the shared name (both senders in the roster)
    # becomes the explicit alternative token — preserved uncertainty.
    assert rows["m3"]["text"] == "P1/P2 אמרה משהו"


async def test_stable_media_fields_preserved_file_name_dropped(
    session_factory, clean_db
) -> None:
    _child_id, connector_id, users = await _setup_child(session_factory)
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="m1",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY1,
                text="הקלטה של שלומי",
                sender=_sender(S1_JID, S1_PUSH),
                kind="audio",
                media=_MEDIA_FIELDS,
            ),
        ],
    )
    provider = ReferencePlansProvider(
        {("P1", "הקלטה של שלומי"): [_mention("שלומי", role="participant", entity="P1")]}
    )
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 1

    rows = await _messages_rows(session_factory)
    row = rows[0]
    # Media handling is preserved end-to-end: the decryption/routing
    # fields survive so the existing enrichment pipeline works; the
    # file name (a third-party name carrier) is dropped; the caption
    # was pseudonymized at ingestion.
    assert row["message_type"] == "audio"
    assert row["media_file_name"] is None
    assert row["media_mime_type"] == _MEDIA_FIELDS["media_mime_type"]
    assert row["media_size"] == _MEDIA_FIELDS["media_size"]
    assert row["text"] == "הקלטה של P1"
    blob = json.dumps(rows, ensure_ascii=False, default=str)
    assert "voice-note" not in blob and "שלומי" not in blob


async def test_stable_newsletter_bypass(session_factory, clean_db) -> None:
    _child_id, connector_id, users = await _setup_child(session_factory)
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="m1",
                connection_id=connector_id,
                chat_id=CHAT_NEWSLETTER,
                is_group=False,
                direction="inbound",
                timestamp=DAY1,
                text="בלוג: טיפים לשנה החדשה",
                chat_name="הערוץ של דנה",
            ),
        ],
    )
    provider = ReferencePlansProvider()
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 1

    rows = await _messages_rows(session_factory)
    # Published channel content: the ORIGINAL channel id, text and
    # metadata, exactly like legacy — zero model calls, zero registry
    # allocations, no HMAC scope.
    assert rows[0]["chat_id"] == CHAT_NEWSLETTER
    assert rows[0]["text"] == "בלוג: טיפים לשנה החדשה"
    assert rows[0]["chat_name"] == "הערוץ של דנה"
    assert provider.calls == 0
    assert await _registry_rows(session_factory) == []
    assert (await _inbox_processed(session_factory))["e1"]


async def test_stable_newsletter_ingests_before_private_chat_failure(
    session_factory, clean_db
) -> None:
    """A single batch may mix newsletter and conversation chats: the
    channel post is durably ingested even when the conversation chat's
    pseudonymization fails (partial progress, independent commits)."""
    _child_id, connector_id, users = await _setup_child(session_factory)
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="m1",
                connection_id=connector_id,
                chat_id=CHAT_NEWSLETTER,
                is_group=False,
                direction="inbound",
                timestamp=DAY1,
                text="עדכון ערוץ",
            ),
            _message_event(
                event_id="e2",
                message_id="m2",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY1 + timedelta(minutes=1),
                text="משהו קורה",
                sender=_sender(S1_JID, S1_PUSH),
            ),
        ],
    )
    provider = ReferencePlansProvider()
    provider.fail_on.add(("P1", "משהו קורה"))
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 1

    rows = await _messages_rows(session_factory)
    assert [row["chat_id"] for row in rows] == [CHAT_NEWSLETTER]
    ledger = await _ledger_rows(session_factory)
    assert ledger["e1"]["status"] == "processed"
    assert ledger["e2"]["status"] == "failed"


async def test_stable_excluded_service_chat_completes_without_ingestion(
    session_factory, clean_db
) -> None:
    _child_id, connector_id, users = await _setup_child(session_factory)
    # The Green-format ``…@c.us`` bot chat id: the authoritative
    # equivalence makes it equal the connector's ``@s.whatsapp.net``
    # rendering, so the exclusion can never miss.
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="m1",
                connection_id=connector_id,
                chat_id=BOT_CHAT,
                is_group=False,
                direction="inbound",
                timestamp=DAY1,
                text="תזכורת מהבוט",
                sender=_sender(BOT_CHAT, "Echo"),
            ),
        ],
    )
    provider = ReferencePlansProvider()
    consumer, _ = _build_stack(
        session_factory, provider, users=users, excluded=frozenset({BOT_CHAT_CUS})
    )
    assert await consumer.run_once() == 1

    # Durably received, never routed: no message row, no model call, no
    # registry allocation — and the claim completes (like the legacy
    # ingestion skip).
    assert await _messages_rows(session_factory) == []
    assert provider.calls == 0
    assert await _registry_rows(session_factory) == []
    assert (await _ledger_rows(session_factory))["e1"]["status"] == "processed"
    assert (await _inbox_processed(session_factory))["e1"]


async def test_stable_duplicate_delivery_dedups(session_factory, clean_db) -> None:
    _child_id, connector_id, users = await _setup_child(session_factory)
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="m1",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY1,
                text="שלום",
                sender=_sender(S1_JID, S1_PUSH),
            ),
        ],
    )
    provider = ReferencePlansProvider({("P1", "שלום"): []})
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 1

    # A duplicate delivery of the SAME message under a new event id:
    # the claim completes, but the messages-table dedup
    # (connection_id, provider_message_id) prevents a second row.
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e2",
                message_id="m1",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY1,
                text="שלום",
                sender=_sender(S1_JID, S1_PUSH),
            ),
        ],
    )
    provider2 = ReferencePlansProvider({("P1", "שלום"): []})
    consumer2, _ = _build_stack(
        session_factory, provider2, users=users, worker_id="stable-worker-2"
    )
    assert await consumer2.run_once() == 1
    # The committed-message fast path: the duplicate completed with
    # ZERO model calls (no repeated pseudonymization, no identity
    # changes).
    assert provider2.calls == 0
    rows = await _messages_rows(session_factory)
    assert len(rows) == 1
    assert rows[0]["sender_name"] == "P1"
    assert all(
        row["status"] == "processed"
        for row in (await _ledger_rows(session_factory)).values()
    )


async def test_stable_worker_restart_after_partial_commit_recovers(
    session_factory, clean_db
) -> None:
    """A crash AFTER the message commit but BEFORE the claim completion:
    the expired claim is re-claimed by a fresh worker and the re-run is
    idempotent — no duplicate rows, no label churn, claim completes."""
    _child_id, connector_id, users = await _setup_child(session_factory)
    await _insert_events(session_factory, _group_events(connector_id))

    repository = BaileysEventRepository(session_factory)
    claimed = await repository.claim_batch(
        "crashed-worker",
        batch_size=50,
        lease_seconds=60,
        event_type="message",
    )
    assert len(claimed) == 2
    items: list[BaileysStableItem] = []
    for item in claimed:
        event = BaileysMessageEvent.from_payload(item.event.payload)
        resolved = await repository.resolve_message_user(event)
        assert resolved is not None
        items.append(
            BaileysStableItem(
                claimed=item,
                event=event,
                user_id=resolved[0],
                connection_id=resolved[1],
            )
        )
    provider = ReferencePlansProvider(_plans())
    _, stable = _build_stack(session_factory, provider, users=users)
    result = await stable.process_batch(items)
    assert len(result.completed) == 2
    assert not result.failed
    # The messages are durable — but the claims were never completed
    # (the simulated crash): the events stay retryable.
    assert len(await _messages_rows(session_factory)) == 2
    assert all(
        row["status"] == "claimed"
        for row in (await _ledger_rows(session_factory)).values()
    )
    assert not any((await _inbox_processed(session_factory)).values())

    # The lease expires; a fresh worker re-claims and re-processes. The
    # already-committed messages complete through the fast path with
    # ZERO model calls — the recovery never re-pseudonymizes them.
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE baileys_connector_event_processing"
                " SET claimed_at = now() - interval '120 seconds'"
            )
        )
        await session.commit()
    provider2 = ReferencePlansProvider(_plans())
    consumer2, _ = _build_stack(
        session_factory, provider2, users=users, worker_id="fresh-worker"
    )
    assert await consumer2.run_once() == 2
    assert provider2.calls == 0

    rows = await _messages_rows(session_factory)
    assert len(rows) == 2  # no duplicates
    assert rows[0]["text"] == "P1 בא מחר?"
    assert rows[1]["sender_name"] == "P1"
    assert all(
        row["status"] == "processed"
        for row in (await _ledger_rows(session_factory)).values()
    )
    assert all((await _inbox_processed(session_factory)).values())


async def test_stable_partial_failure_then_retry_recovers(
    session_factory, clean_db
) -> None:
    _child_id, connector_id, users = await _setup_child(session_factory)
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="m1",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY1,
                text="מי בא?",
                sender=_sender(S1_JID, S1_PUSH),
            ),
            _message_event(
                event_id="e2",
                message_id="m2",
                connection_id=connector_id,
                chat_id=CHAT_GROUP_2,
                is_group=True,
                direction="inbound",
                timestamp=DAY1 + timedelta(minutes=1),
                text="מה נשמע",
                sender=_sender(S2_JID, S2_PUSH),
            ),
        ],
    )
    provider = ReferencePlansProvider({("P1", "מה נשמע"): []})
    provider.fail_on.add(("P1", "מי בא?"))
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 1

    # The healthy chat completed; the failing chat held with a
    # sanitized code and nothing persisted for it — unrelated chats
    # keep processing.
    rows = await _messages_rows(session_factory)
    assert [row["provider_message_id"] for row in rows] == ["m2"]
    ledger = await _ledger_rows(session_factory)
    assert ledger["e1"]["status"] == "failed"
    assert ledger["e1"]["last_error"] == "provider_error"
    assert ledger["e2"]["status"] == "processed"
    assert not (await _inbox_processed(session_factory))["e1"]
    assert (await _inbox_processed(session_factory))["e2"]

    # The ledger's existing retry semantics recover the held event
    # once the model stage works again (failed events are immediately
    # re-claimable; the re-run is idempotent for the healthy chat's
    # already-persisted message).
    provider2 = ReferencePlansProvider({("P1", "מי בא?"): []})
    consumer2, _ = _build_stack(
        session_factory, provider2, users=users, worker_id="stable-worker-2"
    )
    assert await consumer2.run_once() == 1
    rows = await _messages_rows(session_factory)
    assert [row["provider_message_id"] for row in rows] == ["m1", "m2"]
    assert (await _ledger_rows(session_factory))["e1"]["status"] == "processed"
    assert (await _inbox_processed(session_factory))["e1"]


async def test_stable_missing_child_name_holds_all(session_factory, clean_db) -> None:
    _child_id, connector_id, users = await _setup_child(session_factory, None)
    await _insert_events(session_factory, _group_events(connector_id))
    provider = ReferencePlansProvider(_plans())
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 0
    assert await _messages_rows(session_factory) == []
    ledger = await _ledger_rows(session_factory)
    assert {row["last_error"] for row in ledger.values()} == {"child_name_missing"}
    assert provider.calls == 0


async def test_stable_unknown_connection_marks_event_failed(
    session_factory, clean_db
) -> None:
    await _create_connector_tables(session_factory)
    orphan_connector = str(uuid.uuid4())
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO whatsapp_connector.connections(id, status, raw_status)"
                " VALUES (:id, 'connected', 'open')"
            ),
            {"id": orphan_connector},
        )
        await session.commit()
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="m1",
                connection_id=orphan_connector,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY1,
                text="שלום",
                sender=_sender(S1_JID, S1_PUSH),
            ),
        ],
    )
    provider = ReferencePlansProvider()
    consumer, _ = _build_stack(session_factory, provider, users=_Users("nobody", None))
    assert await consumer.run_once() == 0
    ledger = await _ledger_rows(session_factory)
    assert ledger["e1"]["status"] == "failed"
    assert ledger["e1"]["last_error"] == "error_ValueError"
    assert provider.calls == 0


async def test_stable_claim_lease_renewal_blocks_claim_stealing(
    session_factory, clean_db
) -> None:
    """A live worker's renewed claim cannot be stolen by another
    worker; an expired claim still can (the crash safety net)."""
    _child_id, connector_id, _users = await _setup_child(session_factory)
    await _insert_events(session_factory, _group_events(connector_id))
    repository = BaileysEventRepository(session_factory)

    first = await repository.claim_batch(
        "worker-a", batch_size=50, lease_seconds=60, event_type="message"
    )
    assert len(first) == 2
    # Age the claim past the lease, then renew it: the touch resets
    # claimed_at, so another worker's claim poll finds nothing.
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE baileys_connector_event_processing"
                " SET claimed_at = now() - interval '120 seconds'"
            )
        )
        await session.commit()
    renewed = await repository.touch_claims(
        [item.event.event_id for item in first], "worker-a"
    )
    assert renewed == 2
    assert (
        await repository.claim_batch(
            "worker-b", batch_size=50, lease_seconds=60, event_type="message"
        )
        == []
    )
    # The renewal never resurrects a foreign or completed claim.
    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE baileys_connector_event_processing"
                " SET claimed_at = now() - interval '120 seconds'"
                " WHERE event_id = 'e1'"
            )
        )
        await session.commit()
    assert await repository.touch_claims(["e1"], "worker-b") == 0
    stolen = await repository.claim_batch(
        "worker-b", batch_size=50, lease_seconds=60, event_type="message"
    )
    assert [item.event.event_id for item in stolen] == ["e1"]


async def test_stable_concurrent_allocation_fence_reloads_and_recommits(
    session_factory, clean_db
) -> None:
    """The unified registry's optimistic fence: a concurrent batch that
    commits a colliding name key after this run loaded its state
    refuses the commit (nothing written), and the chunk reloads and
    re-runs with a fresh, non-colliding label."""
    _child_id, connector_id, users = await _setup_child(session_factory)
    provider = ReferencePlansProvider(_plans())
    consumer, stable = _build_stack(session_factory, provider, users=users)
    await _insert_events(session_factory, _group_events(connector_id))
    assert await consumer.run_once() == 2

    real_registry = stable._identity_registry

    class RacingRegistry:
        """Simulates a concurrent batch committing the same scope
        first: before this chunk's first name-key commit, a competing
        commit inserts a foreign name key holding the label this run
        staged."""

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

    stable._identity_registry = RacingRegistry()
    # A later batch mentions a NEW person — its staged label collides
    # with the racing commit, so the fence refuses and the chunk
    # reloads and re-runs.
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e3",
                message_id="m3",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY2,
                text="רוני אמר שדני בא?",
                sender=_sender(S2_JID, S2_PUSH),
            ),
        ],
    )
    repository = BaileysEventRepository(session_factory)
    claimed = await repository.claim_batch(
        "racing-worker", batch_size=50, lease_seconds=60, event_type="message"
    )
    assert len(claimed) == 1
    event = BaileysMessageEvent.from_payload(claimed[0].event.payload)
    resolved = await repository.resolve_message_user(event)
    assert resolved is not None
    provider2 = ReferencePlansProvider(
        {
            ("P3", "רוני אמר שדני בא?"): [
                _mention("רוני", entity="E1"),
                _mention("דני", entity="E2"),
            ]
        }
    )
    stable._pseudonymization = GuardPseudonymizationService(
        provider2, model=MODEL, hmac_secret=SECRET
    )
    result = await stable.process_batch(
        [
            BaileysStableItem(
                claimed=claimed[0],
                event=event,
                user_id=resolved[0],
                connection_id=resolved[1],
            )
        ]
    )
    assert not result.failed
    assert result.stale_retries >= 1
    assert len(await _messages_rows(session_factory)) == 3
    labels = {row[0] for row in await _registry_rows(session_factory)}
    assert {"P1", "P2"} <= labels


async def test_stable_legacy_to_stable_cutover_excludes_legacy_context(
    session_factory, clean_db
) -> None:
    """The legacy→stable cutover: the pseudonymized chat id starts NEW
    chat rows for the same physical chat; historical legacy rows are
    never migrated, never stable-mode context, and never valid
    stable-mode analysis input (the fail-closed Phase 1 behavior)."""
    child_id, connector_id, users = await _setup_child(session_factory)

    # A legacy-era message for the same physical chat: raw chat id, raw
    # sender identity — the exact pre-stable-mode persistence.
    legacy_ingestion = ChatIngestionService(
        PostgresIngestionRepository(session_factory), private_only=False
    )
    legacy_event = BaileysMessageEvent.from_payload(
        _message_event(
            event_id="legacy-e1",
            message_id="legacy-m1",
            connection_id=connector_id,
            chat_id=CHAT_GROUP,
            is_group=True,
            direction="inbound",
            timestamp=DAY1 - timedelta(days=1),
            text="הודעה ישנה של שלומי",
            sender=_sender(S1_JID, S1_PUSH),
        )
    )
    resolved = await BaileysEventRepository(session_factory).resolve_message_user(
        legacy_event
    )
    assert resolved is not None
    assert await legacy_ingestion.ingest_message(
        legacy_event, user_id=resolved[0], connection_id=resolved[1]
    )

    # Stable mode ingests new messages for the same physical chat.
    await _insert_events(session_factory, _group_events(connector_id))
    provider = ReferencePlansProvider(_plans())
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 2

    rows = await _messages_rows(session_factory)
    assert len(rows) == 3
    legacy_rows = [row for row in rows if row["chat_id"] == CHAT_GROUP]
    stable_rows = [row for row in rows if row["chat_id"] == _pchat(child_id)]
    assert len(legacy_rows) == 1
    assert len(stable_rows) == 2
    # The legacy row is untouched — never migrated, never rewritten.
    assert legacy_rows[0]["sender_name"] == S1_PUSH
    assert legacy_rows[0]["text"] == "הודעה ישנה של שלומי"

    # The stable-mode context request NEVER saw the legacy row (it
    # fails the P contract, so it is not context).
    for payload in provider.payloads:
        assert payload["conversation"]["previous_messages"] == []

    # Stable-mode analysis inputs: the stable rows pass the P contract;
    # the legacy row fails it (fail-closed, before any analyzer call).
    from echo_v2.domain.chat import Message
    from echo_v2.ports.whatsapp import MessageDirection

    def _as_domain(row: dict[str, Any]) -> Message:
        return Message(
            id=str(uuid.uuid4()),
            user_id=child_id,
            connection_id="conn",
            chat_id=row["chat_id"],
            provider_message_id=row["provider_message_id"],
            direction=MessageDirection(row["direction"]),
            sender_id=row["sender_id"],
            sender_name=row["sender_name"],
            timestamp=DAY1,
            message_type=row["message_type"],
            text=row["text"],
        )

    stable_labels = resolve_sender_labels(
        [_as_domain(row) for row in stable_rows],
        CHILD_NAME,
        identity_mode="stable_pseudonymized",
    )
    assert {label for label, _ in stable_labels} == {CHILD_NAME, "P1"}
    with pytest.raises(Exception, match="P-format"):
        resolve_sender_labels(
            [_as_domain(legacy_rows[0])],
            CHILD_NAME,
            identity_mode="stable_pseudonymized",
        )


async def test_stable_privacy_sentinel_sweep(session_factory, clean_db) -> None:
    """Ingest connector events carrying KNOWN synthetic sentinel names,
    phone numbers, JIDs and LIDs (in message text, captions and file
    names) and verify NO sentinel survives into the messages table,
    the chats/guard chat state, the identity registry or the ledger's
    error codes."""
    sentinel_name = "סנטינלה"
    sentinel_phone = "972529876543"
    sentinel_jid = "972521112222@s.whatsapp.net"
    sender_jid = "972523333333@s.whatsapp.net"

    _child_id, connector_id, users = await _setup_child(session_factory)
    sentinel_text = (
        f"{sentinel_name} בא לבקר, הנייד שלו {sentinel_phone} וגם {sentinel_jid}"
    )
    provider = ReferencePlansProvider(
        {
            ("P1", redact_text_identifiers(sentinel_text, SECRET)): [
                _mention(sentinel_name)
            ],
            ("P1", f"תמונה של {sentinel_name}"): [_mention(sentinel_name)],
        }
    )
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="m1",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY1,
                text=sentinel_text,
                sender=_sender(sender_jid, "דנה"),
            ),
            _message_event(
                event_id="e2",
                message_id="m2",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY1 + timedelta(minutes=1),
                text=f"תמונה של {sentinel_name}",
                sender=_sender(sender_jid, "דנה"),
                kind="image",
                media=_MEDIA_FIELDS,
            ),
        ],
    )
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 2

    sentinels = (sentinel_name, sentinel_phone, sentinel_jid, sender_jid, "דנה")
    tables_and_columns = (
        ("messages", "text"),
        ("messages", "sender_name"),
        ("messages", "sender_id"),
        ("messages", "chat_id"),
        ("messages", "chat_name"),
        ("messages", "media_file_name"),
        ("chats", "chat_name"),
        ("chats", "chat_id"),
        ("guard_chat_state", "chat_name"),
        ("guard_chat_state", "chat_id"),
        ("guard_participant_identities", "participant_hash"),
        ("baileys_connector_event_processing", "last_error"),
    )
    async with session_factory() as session:
        for table, column in tables_and_columns:
            rows = (
                await session.execute(text(f"SELECT {column} FROM {table}"))
            ).fetchall()
            for (value,) in rows:
                for sentinel in sentinels:
                    assert sentinel not in str(value), (table, column)
        # Identifier-shaped text runs became deterministic HMAC tokens,
        # never the plaintext number; the mentioned person became a P.
        rows = (
            await session.execute(text("SELECT text FROM messages ORDER BY id"))
        ).fetchall()
        joined = " ".join(str(row[0]) for row in rows)
        assert sentinel_phone not in joined
        assert sentinel_jid not in joined
        assert sentinel_name not in joined
        # The mentioned person became a P label; identifiers became
        # deterministic HMAC tokens.
        import re as _re

        assert _re.search(r"P[1-9][0-9]{0,3}", joined)
        assert "#FIXME" not in joined and "#" in joined
    # Captured logs never carry the sentinels either.
    import logging

    class _SentinelLogHandler(logging.Handler):
        def __init__(self) -> None:
            super().__init__()
            self.records: list[str] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.records.append(record.getMessage())

    handler = _SentinelLogHandler()
    stable_logger = logging.getLogger("echo_v2.services.baileys_stable_ingestion")
    consumer_logger = logging.getLogger("echo_v2.services.baileys_message_consumer")
    stable_logger.addHandler(handler)
    consumer_logger.addHandler(handler)
    try:
        # A duplicate redelivery re-runs the whole stable path with
        # captured logs (idempotent — no new rows).
        await _insert_events(
            session_factory,
            [
                _message_event(
                    event_id="e3",
                    message_id="m1",
                    connection_id=connector_id,
                    chat_id=CHAT_GROUP,
                    is_group=True,
                    direction="inbound",
                    timestamp=DAY1,
                    text=sentinel_text,
                    sender=_sender(sender_jid, "דנה"),
                ),
            ],
        )
        redeliver = ReferencePlansProvider(
            {
                ("P1", redact_text_identifiers(sentinel_text, SECRET)): [
                    _mention(sentinel_name)
                ]
            }
        )
        consumer2, _ = _build_stack(
            session_factory, redeliver, users=users, worker_id="stable-worker-2"
        )
        assert await consumer2.run_once() == 1
        assert len(await _messages_rows(session_factory)) == 2
    finally:
        stable_logger.removeHandler(handler)
        consumer_logger.removeHandler(handler)
    for message in handler.records:
        for sentinel in sentinels:
            assert sentinel not in message


# ---------------------------------------------------------------------------
# Cross-provider equivalence: the same logical conversation through the
# WAHA stack and the Baileys stack produces equivalent analyzer inputs.
# ---------------------------------------------------------------------------


async def test_stable_baileys_and_waha_equivalent_analyzer_inputs(
    session_factory, clean_db
) -> None:
    """For an equivalent conversation (same monitored child, same
    canonical chat, same senders, same texts), both ingestion providers
    persist the SAME analyzer-relevant shape: the identical opaque chat
    id (the scope fingerprint), the identical P labels (one registry),
    the identical pseudonymized texts and directions — differing only
    in the fields that are genuinely provider-specific (the connection,
    the provider message ids)."""
    import hashlib

    from echo_v2.domain.waha import WahaInboxMessage
    from echo_v2.persistence.credential_cipher import IdentityCredentialCipher
    from echo_v2.persistence.postgres_waha_event_inbox import (
        PostgresWahaEventInboxRepository,
    )
    from echo_v2.persistence.postgres_waha_ingestion_failures import (
        PostgresWahaIngestionFailureRepository,
    )
    from echo_v2.services.waha_message_consumer import WahaMessageConsumer
    from echo_v2.services.waha_stable_ingestion import WahaStableIngestionService

    child_id, connector_id, users = await _setup_child(session_factory)
    waha_session = "echo-equiv"
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO whatsapp_connections"
                " (user_id, provider, provider_connection_id, credentials,"
                "  webhook_token_hash, connection_status)"
                " VALUES (:u, 'waha', :s, 'x'::bytea, 'h'::bytea, 'connected')"
            ),
            {"u": child_id, "s": waha_session},
        )
        await session.commit()

    def _waha_envelope(
        *, jid: str, sender: str | None, push_name: str | None, body: str, from_me: bool
    ) -> str:
        info: dict[str, Any] = {
            "Chat": jid,
            "IsFromMe": from_me,
            "IsGroup": True,
        }
        if sender is not None:
            info["Sender"] = sender
        if push_name is not None:
            info["PushName"] = push_name
        return json.dumps(
            {"Info": info, "Message": {"conversation": body}}, ensure_ascii=False
        )

    def _waha_wire(wire_id: str, data: str, *, timestamp: datetime, seq: int) -> Any:
        return WahaInboxMessage(
            session=waha_session,
            message_id=wire_id,
            chat_jid=CHAT_GROUP,
            whatsapp_timestamp=timestamp,
            from_me=0,
            is_real=0,
            data=data,
            sha256=hashlib.sha256(data.encode("utf-8")).hexdigest(),
            seq=seq,
            agent_first_seen_at=timestamp - timedelta(seconds=5),
            batch_id="",
        )

    waha_texts = [
        _waha_envelope(
            jid=CHAT_GROUP,
            sender=None,
            push_name=None,
            body="שלומי בא מחר?",
            from_me=True,
        ),
        _waha_envelope(
            jid=CHAT_GROUP,
            sender=S1_JID,
            push_name=S1_PUSH,
            body="כן, אני מגיע עם דני",
            from_me=False,
        ),
    ]
    waha_provider = ReferencePlansProvider(_plans())
    connections = PostgresWhatsAppConnectionRepository(
        session_factory, IdentityCredentialCipher()
    )
    waha_service = WahaStableIngestionService(
        session_factory=session_factory,
        inbox=PostgresWahaEventInboxRepository(session_factory),
        failures=PostgresWahaIngestionFailureRepository(session_factory),
        connections=connections,
        messages=PostgresMessageRepository(session_factory),
        users=users,
        identity_registry=GuardParticipantIdentityRegistry(
            PostgresGuardParticipantIdentityRepository(session_factory),
            hmac_secret=SECRET,
        ),
        pseudonymization=GuardPseudonymizationService(
            waha_provider, model=MODEL, hmac_secret=SECRET
        ),
        hmac_secret=SECRET,
    )
    outcome = await waha_service.ingest_batch(
        "eq-waha",
        [
            _waha_wire("wA1", waha_texts[0], timestamp=DAY1, seq=1),
            _waha_wire(
                "wA2", waha_texts[1], timestamp=DAY1 + timedelta(minutes=1), seq=2
            ),
        ],
    )
    assert not outcome.held
    waha_consumer = WahaMessageConsumer(
        PostgresWahaEventInboxRepository(session_factory),
        connections,
        ChatIngestionService(
            PostgresIngestionRepository(session_factory), private_only=False
        ),
    )
    assert await waha_consumer.run_once() == 2

    # The Baileys path: the SAME logical conversation (the same child,
    # chat, senders and texts), different provider message ids.
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="be1",
                message_id="bm1",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="outbound",
                timestamp=DAY1,
                text="שלומי בא מחר?",
            ),
            _message_event(
                event_id="be2",
                message_id="bm2",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY1 + timedelta(minutes=1),
                text="כן, אני מגיע עם דני",
                sender=_sender(S1_JID, S1_PUSH),
            ),
        ],
    )
    baileys_provider = ReferencePlansProvider(_plans())
    consumer, _ = _build_stack(session_factory, baileys_provider, users=users)
    assert await consumer.run_once() == 2

    rows = {
        row["provider_message_id"]: row for row in await _messages_rows(session_factory)
    }
    assert set(rows) == {"wA1", "wA2", "bm1", "bm2"}
    # Equivalent analyzer inputs: identical opaque chat ids (one scope
    # fingerprint formula), identical P labels (one registry — the
    # Baileys run reuses the WAHA run's allocations), identical
    # pseudonymized texts and directions.
    for baileys_id, waha_id in (("bm1", "wA1"), ("bm2", "wA2")):
        b, w = rows[baileys_id], rows[waha_id]
        assert b["chat_id"] == w["chat_id"] == _pchat(child_id)
        assert b["direction"] == w["direction"]
        assert b["text"] == w["text"]
        assert b["sender_name"] == w["sender_name"]
    assert rows["bm2"]["sender_name"] == "P1"
    assert rows["bm1"]["text"] == "P1 בא מחר?"
    assert rows["bm2"]["text"] == "כן, אני מגיע עם P2"


# ---------------------------------------------------------------------------
# Review fixes — explicit outcomes for every claimed event, and the
# committed-message fast path (no repeated pseudonymization).
# ---------------------------------------------------------------------------


def _bulk_events(
    connector_id: str, *, count: int = 50, prefix: str = "m", event_prefix: str = "e"
) -> list[dict[str, Any]]:
    return [
        _message_event(
            event_id=f"{event_prefix}-{prefix}{i:02d}",
            message_id=f"{prefix}{i:02d}",
            connection_id=connector_id,
            chat_id=CHAT_GROUP,
            is_group=True,
            direction="inbound",
            timestamp=DAY1 + timedelta(minutes=i),
            text=f"שלומי הודעה {i:02d}",
            sender=_sender(S1_JID, S1_PUSH),
        )
        for i in range(count)
    ]


def _bulk_plans(
    events: list[dict[str, Any]],
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    return {
        ("P1", event["text"]): [_mention("שלומי", role="participant", entity="P1")]
        for event in events
    }


async def test_stable_first_chunk_failure_explicit_outcomes_and_recovery(
    session_factory, clean_db
) -> None:
    """A 50-message chat (two ≤40-message chunks) whose FIRST chunk fails
    at the model: the first chunk's events fail with the model failure
    code and consume their attempts; the second chunk's events — never
    attempted — are DEFERRED with the ``chunk_not_attempted`` code and
    consume NO retry attempt (their attempt counter stays at 1 while
    the examined chunk's grows), nothing is persisted, and the ledger's
    retry recovers all 50 messages without duplicates."""
    _child_id, connector_id, users = await _setup_child(session_factory)
    events = _bulk_events(connector_id)
    await _insert_events(session_factory, events)

    # The model fails for the FIRST chunk's 40 messages; the second
    # chunk never runs.
    provider = ReferencePlansProvider(
        _bulk_plans(events),
        fail_on={("P1", event["text"]) for event in events[:40]},
    )
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 0
    assert provider.calls == 1  # only the first chunk ran

    ledger = await _ledger_rows(session_factory)
    assert len(ledger) == 50
    first_chunk = [f"e-m{i:02d}" for i in range(40)]
    second_chunk = [f"e-m{i:02d}" for i in range(40, 50)]
    assert {ledger[event_id]["last_error"] for event_id in first_chunk} == {
        "provider_error"
    }
    assert {ledger[event_id]["last_error"] for event_id in second_chunk} == {
        "chunk_not_attempted"
    }
    # The deferral refunded the claim's attempt increment: never-examined
    # events keep attempt_count == 1 while examined events consume one.
    assert {ledger[event_id]["attempt_count"] for event_id in second_chunk} == {1}
    assert {ledger[event_id]["attempt_count"] for event_id in first_chunk} == {1}
    assert await _messages_rows(session_factory) == []
    assert not any((await _inbox_processed(session_factory)).values())

    # A second failing cycle: the examined chunk's attempts grow, the
    # deferred events' attempt counter DOES NOT (the budget counts only
    # examined attempts).
    failing2 = ReferencePlansProvider(
        _bulk_plans(events),
        fail_on={("P1", event["text"]) for event in events[:40]},
    )
    consumer_fail2, _ = _build_stack(
        session_factory, failing2, users=users, worker_id="stable-worker-x"
    )
    assert await consumer_fail2.run_once() == 0
    ledger = await _ledger_rows(session_factory)
    assert {ledger[event_id]["attempt_count"] for event_id in first_chunk} == {2}
    assert {ledger[event_id]["attempt_count"] for event_id in second_chunk} == {1}

    # Recovery: the failed events are immediately re-claimable; with the
    # model stage healthy, all 50 ingest exactly once.
    provider2 = ReferencePlansProvider(_bulk_plans(events))
    consumer2, _ = _build_stack(
        session_factory, provider2, users=users, worker_id="stable-worker-2"
    )
    assert await consumer2.run_once() == 50
    rows = await _messages_rows(session_factory)
    assert len(rows) == 50  # no duplicates
    assert all(row["sender_name"] == "P1" for row in rows)
    assert {row["text"] for row in rows} == {f"P1 הודעה {i:02d}" for i in range(50)}
    assert all(
        row["status"] == "processed"
        for row in (await _ledger_rows(session_factory)).values()
    )


async def test_stable_deferred_events_outlive_a_terminally_failing_chunk(
    session_factory, clean_db
) -> None:
    """The deferral's purpose: a first chunk that NEVER recovers exhausts
    its own attempt budget and goes terminal, and the deferred later
    chunk is STILL examined and completes — the never-attempted events
    can no longer burn out their retry quota without ever reaching the
    model."""
    _child_id, connector_id, users = await _setup_child(session_factory)
    events = _bulk_events(connector_id)
    await _insert_events(session_factory, events)
    fail_first_chunk = {("P1", event["text"]) for event in events[:40]}

    # The first chunk fails deterministically for the FULL attempt
    # budget (10 claim cycles); every cycle defers the second chunk
    # without consuming its attempts.
    for cycle in range(10):
        provider = ReferencePlansProvider(_bulk_plans(events), fail_on=fail_first_chunk)
        consumer, _ = _build_stack(
            session_factory,
            provider,
            users=users,
            worker_id=f"cycle-worker-{cycle}",
        )
        assert await consumer.run_once() == 0

    ledger = await _ledger_rows(session_factory)
    first_chunk = [f"e-m{i:02d}" for i in range(40)]
    second_chunk = [f"e-m{i:02d}" for i in range(40, 50)]
    # The examined chunk exhausted its own budget and went terminal...
    assert {ledger[event_id]["attempt_count"] for event_id in first_chunk} == {10}
    # ...while the never-attempted events' counter never grew: they
    # remain eligible, not terminal.
    assert {ledger[event_id]["attempt_count"] for event_id in second_chunk} == {1}
    assert {ledger[event_id]["status"] for event_id in second_chunk} == {"failed"}

    # The next claim window reaches ONLY the deferred events (the
    # terminal first chunk is excluded by claim eligibility): they are
    # now the chat's first chunk, get examined, and complete.
    provider2 = ReferencePlansProvider(_bulk_plans(events[40:]))
    consumer2, _ = _build_stack(
        session_factory, provider2, users=users, worker_id="recovery-worker"
    )
    assert await consumer2.run_once() == 10
    rows = await _messages_rows(session_factory)
    assert {row["provider_message_id"] for row in rows} == {
        f"m{i:02d}" for i in range(40, 50)
    }
    ledger = await _ledger_rows(session_factory)
    assert {ledger[event_id]["status"] for event_id in second_chunk} == {"processed"}
    # The examined events consumed their own (first real) attempt.
    assert {ledger[event_id]["attempt_count"] for event_id in second_chunk} == {2}


async def test_stable_committed_messages_fast_path_on_redelivery(
    session_factory, clean_db
) -> None:
    """Partial batch commit (chunk 1 committed, chunk 2 held) followed by
    a full redelivery under NEW event ids: the 40 already-committed
    messages complete with ZERO model calls and no identity changes;
    only the 10 uncommitted messages are re-pseudonymized — and when the
    model is unavailable for exactly those, the committed ones still
    complete and the uncommitted ones fail sanitized."""
    _child_id, connector_id, users = await _setup_child(session_factory)
    events = _bulk_events(connector_id)
    await _insert_events(session_factory, events)

    # Run 1: chunk 1 (40 messages) succeeds, chunk 2 (10) fails.
    provider = ReferencePlansProvider(
        _bulk_plans(events[:40]),
        fail_on={("P1", event["text"]) for event in events[40:]},
    )
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 40
    assert provider.calls == 2  # both chunks ran
    rows = await _messages_rows(session_factory)
    assert len(rows) == 40
    registry_before = await _registry_rows(session_factory)
    ledger = await _ledger_rows(session_factory)
    assert {ledger[f"e-m{i:02d}"]["last_error"] for i in range(40, 50)} == {
        "provider_error"
    }

    # Redelivery of ALL 50 under new event ids; the model is unavailable
    # for the 10 uncommitted messages. The claim also legitimately
    # re-picks the 10 original failed events (failed events are
    # immediately re-claimable) — the claim window (50) covers them
    # plus the first 40 redelivery events.
    redelivery = _bulk_events(connector_id, event_prefix="e2")
    await _insert_events(session_factory, redelivery)
    provider2 = ReferencePlansProvider(
        {},
        fail_on={("P1", event["text"]) for event in events[40:]},
    )
    consumer2, _ = _build_stack(
        session_factory, provider2, users=users, worker_id="stable-worker-2"
    )
    processed = await consumer2.run_once()
    # The 40 committed messages completed via the fast path — WITH THE
    # MODEL DOWN for the uncommitted ones: the model ran only for the
    # 10-message chunk of uncommitted messages (the original failed
    # events, re-claimed first).
    assert processed == 40
    assert provider2.calls == 1
    assert len(provider2.payloads[0]["conversation"]["latest_messages"]) == 10
    assert len(await _messages_rows(session_factory)) == 40  # no duplicate rows
    assert (
        await _registry_rows(session_factory) == registry_before
    )  # no identity changes
    ledger2 = await _ledger_rows(session_factory)
    assert {ledger2[f"e2-m{i:02d}"]["status"] for i in range(40)} == {"processed"}
    assert {ledger2[f"e-m{i:02d}"]["last_error"] for i in range(40, 50)} == {
        "provider_error"
    }

    # Final recovery: the remaining 10 redelivery events plus the
    # re-tried originals — every message ingested exactly once (the
    # duplicate provider_message_ids dedup at the messages table).
    provider3 = ReferencePlansProvider(_bulk_plans(events[40:]))
    consumer3, _ = _build_stack(
        session_factory, provider3, users=users, worker_id="stable-worker-3"
    )
    assert await consumer3.run_once() == 20
    rows = await _messages_rows(session_factory)
    assert len(rows) == 50
    assert {row["provider_message_id"] for row in rows} == {
        f"m{i:02d}" for i in range(50)
    }
    assert all(
        row["status"] == "processed"
        for row in (await _ledger_rows(session_factory)).values()
    )


async def test_stable_legacy_row_is_not_treated_as_committed(
    session_factory, clean_db
) -> None:
    """A legacy-era row with the SAME (connection, provider_message_id)
    under the RAW chat id is never mistaken for a stable-pseudonymized
    row: the redelivered event runs the full pseudonymization path (the
    model is called), and the legacy row is left untouched."""
    _child_id, connector_id, users = await _setup_child(session_factory)

    legacy_ingestion = ChatIngestionService(
        PostgresIngestionRepository(session_factory), private_only=False
    )
    legacy_event = BaileysMessageEvent.from_payload(
        _message_event(
            event_id="legacy-e1",
            message_id="lm1",
            connection_id=connector_id,
            chat_id=CHAT_GROUP,
            is_group=True,
            direction="inbound",
            timestamp=DAY1 - timedelta(days=1),
            text="הודעה ישנה של שלומי",
            sender=_sender(S1_JID, S1_PUSH),
        )
    )
    resolved = await BaileysEventRepository(session_factory).resolve_message_user(
        legacy_event
    )
    assert resolved is not None
    assert await legacy_ingestion.ingest_message(
        legacy_event, user_id=resolved[0], connection_id=resolved[1]
    )

    # The same message id redelivered in stable mode: the legacy row's
    # raw chat id never matches the pseudonymized id, so the fast path
    # does NOT apply — the model runs.
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="lm1",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY1 - timedelta(days=1),
                text="הודעה ישנה של שלומי",
                sender=_sender(S1_JID, S1_PUSH),
            )
        ],
    )
    provider = ReferencePlansProvider(
        {
            ("P1", "הודעה ישנה של שלומי"): [
                _mention("שלומי", role="participant", entity="P1")
            ]
        }
    )
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 1
    assert provider.calls == 1  # NOT fast-pathed: pseudonymization ran

    rows = await _messages_rows(session_factory)
    # The messages-table dedup keeps the legacy row (pre-existing
    # semantics); it is untouched and no duplicate was created.
    assert len(rows) == 1
    assert rows[0]["chat_id"] == CHAT_GROUP
    assert rows[0]["sender_name"] == S1_PUSH
    assert rows[0]["text"] == "הודעה ישנה של שלומי"


async def test_stable_same_batch_duplicate_events_share_outcome(
    session_factory, clean_db
) -> None:
    """Two claimed events carrying the SAME durable message (a redelivery
    racing its original inside one claim): the duplicate never enters
    the pseudonymization request (duplicate message ids would be
    refused as invalid input) — both claims complete with ONE model
    call and ONE message row; on failure both carry the same code."""
    _child_id, connector_id, users = await _setup_child(session_factory)
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e1",
                message_id="m1",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY1,
                text="שלום",
                sender=_sender(S1_JID, S1_PUSH),
            ),
            _message_event(
                event_id="e2",
                message_id="m1",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY1,
                text="שלום",
                sender=_sender(S1_JID, S1_PUSH),
            ),
        ],
    )
    provider = ReferencePlansProvider({("P1", "שלום"): []})
    consumer, _ = _build_stack(session_factory, provider, users=users)
    assert await consumer.run_once() == 2
    assert provider.calls == 1
    rows = await _messages_rows(session_factory)
    assert len(rows) == 1
    ledger = await _ledger_rows(session_factory)
    assert {row["status"] for row in ledger.values()} == {"processed"}

    # The failure variant: both duplicate claims carry the same code.
    await _insert_events(
        session_factory,
        [
            _message_event(
                event_id="e3",
                message_id="m2",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY2,
                text="קורה?",
                sender=_sender(S1_JID, S1_PUSH),
            ),
            _message_event(
                event_id="e4",
                message_id="m2",
                connection_id=connector_id,
                chat_id=CHAT_GROUP,
                is_group=True,
                direction="inbound",
                timestamp=DAY2,
                text="קורה?",
                sender=_sender(S1_JID, S1_PUSH),
            ),
        ],
    )
    failing = ReferencePlansProvider({}, fail_on={("P1", "קורה?")})
    consumer2, _ = _build_stack(
        session_factory, failing, users=users, worker_id="stable-worker-2"
    )
    assert await consumer2.run_once() == 0
    ledger2 = await _ledger_rows(session_factory)
    assert {ledger2["e3"]["last_error"], ledger2["e4"]["last_error"]} == {
        "provider_error"
    }
