"""WAHA identity batch replay — Phase 2B end-to-end integration test.

Replays fully SYNTHETIC WAHA wire batches (the
``waha-identity-replay-v1`` fixture format from the validated
guardmyteen experiment, rebuilt with fictional data) through the
complete Phase 2B stack on a real migrated Postgres:

wire batch → P allocation (Phase 2A registry) → trusted roster → the
standalone pseudonymization service (reference gold plans as the
provider — no network) → durable E-registry commit → transformed
message store.

Covers: participant name references (plain, Hebrew-prefixed), the
monitored child's outbound messages and preserved nickname, external
people across batches and days (stable E labels), participants
returning after several days (stable P labels), the device-suffix
JID equivalence, same-name participants (unique-roster link, then
explicit self-identification once a second same-named participant
exists), scope isolation between chats, restart and worker migration
between every batch (fresh repositories and services per batch),
resend idempotency under the same and different batch ids (zero
model calls), an injected transaction rollback (the Phase 2C commit
contract: nothing persists), a revision conflict (held, never
overwritten), and durable-state privacy (fingerprints only).

Not production ingestion: the transformed-message store is an
in-memory stand-in for the Phase 2C message-table write (no
production persistence is changed); the reference provider does not
assess the live model's semantic accuracy (see the live evaluation
command for that).
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest
from guardmyteen_ai.identity_pseudonymizer import IdentityMention, IdentityPlan
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
)

from echo_v2.persistence.postgres_guard_identity import (
    PostgresGuardParticipantIdentityRepository,
)
from echo_v2.services.guard_identity_registry import (
    GuardParticipantIdentityRegistry,
    canonicalize_chat_identity,
    canonicalize_participant_identity,
    parse_guard_identity_hmac_secret,
    scope_fingerprint,
)
from echo_v2.services.guard_pseudonymization import (
    MONITORED_CHILD_SENDER,
    GuardPseudonymizationMessage,
    GuardPseudonymizationRequest,
    GuardPseudonymizationService,
)

pytestmark = pytest.mark.asyncio

SECRET = parse_guard_identity_hmac_secret("5f" * 32)
MODEL = "replay-reference-model"
ZONE = timezone(timedelta(hours=2))  # Asia/Jerusalem equivalent for the fixture

CHILD_NAME = "מיקה"
CHILD_MARKER = f"{CHILD_NAME} (monitored child)"
CHAT_A = "169776148148341@g.us"
CHAT_B = "987654321098@g.us"
SESSION = "waha-replay-session"

# Fictional third-party identities (never real): S1 appears in both
# chats; S3 exercises the device-suffix equivalence.
S1_PHONE_JID = "972501111111@s.whatsapp.net"
S2_LID = "9876543210@lid"
S3_JID_DEVICE = "972503333333:70@s.whatsapp.net"
S4_JID = "972504444444@s.whatsapp.net"
S5_JID = "972505555555@s.whatsapp.net"
S6_JID = "972506666666@s.whatsapp.net"


class HeldBatch(Exception):
    """A replayed batch was held (never silently committed)."""


# ---------------------------------------------------------------------------
# Synthetic wire fixture (waha-identity-replay-v1 format)
# ---------------------------------------------------------------------------


def _wire(
    wire_id: str,
    jid: str,
    sender: str | None,
    push_name: str | None,
    body: str,
    *,
    from_me: bool = False,
    timestamp: datetime,
    seq: int,
    session: str = SESSION,
) -> dict:
    envelope = {
        "Info": {
            "Chat": jid,
            "IsFromMe": from_me,
            "IsGroup": True,
            "Sender": sender,
            "PushName": push_name,
        },
        "Message": {"conversation": body},
    }
    data = json.dumps(envelope, ensure_ascii=False)
    return {
        "session": session,
        "id": wire_id,
        "jid": jid,
        "data": data,
        "sha256": hashlib.sha256(data.encode("utf-8")).hexdigest(),
        "from_me": 1 if from_me else 0,
        "is_real": 0,
        "seq": seq,
        "first_seen_at": timestamp.timestamp() - 5,
        "timestamp": timestamp.isoformat(),
    }


def _batch(batch_id: str, messages: list[dict], *, sent_at: datetime) -> dict:
    return {"batch_id": batch_id, "sent_at": sent_at.timestamp(), "messages": messages}


DAY1 = datetime(2026, 12, 20, 9, 0, tzinfo=ZONE)
DAY1_LATE = datetime(2026, 12, 20, 15, 0, tzinfo=ZONE)
DAY2 = datetime(2026, 12, 21, 11, 0, tzinfo=ZONE)
DAY9 = datetime(2026, 12, 28, 10, 0, tzinfo=ZONE)


def _batches() -> list[dict]:
    """Chat A carries the main storyline; chat B exercises scope
    isolation and same-name participants."""
    return [
        # b1 (day 1, chat A): the child references a participant; the
        # participant references an external person (→ E1).
        _batch(
            "b1",
            [
                _wire(
                    "wA1",
                    CHAT_A,
                    None,
                    None,
                    "שלומי בא מחר?",
                    from_me=True,
                    timestamp=DAY1,
                    seq=1,
                ),
                _wire(
                    "wA2",
                    CHAT_A,
                    S1_PHONE_JID,
                    "שלומי",
                    "כן, אני מגיע עם דני",
                    timestamp=DAY1 + timedelta(minutes=1),
                    seq=2,
                ),
            ],
            sent_at=DAY1 + timedelta(minutes=2),
        ),
        # b2 (day 1 later, chat A): the child's affectionate nickname
        # is preserved verbatim; a second participant joins (P2); the
        # external person returns → the SAME durable E1.
        _batch(
            "b2",
            [
                _wire(
                    "wA3",
                    CHAT_A,
                    S2_LID,
                    "דנה",
                    "מיקוש, את באה? דני גם מגיע",
                    timestamp=DAY1_LATE,
                    seq=1,
                ),
            ],
            sent_at=DAY1_LATE + timedelta(minutes=1),
        ),
        # b3 (day 2, chat A): a Hebrew-prefixed participant reference
        # and the durable external entity again; the child answers
        # (outbound, nickname preserved). Injected rollback first.
        _batch(
            "b3",
            [
                _wire(
                    "wA4",
                    CHAT_A,
                    S3_JID_DEVICE,
                    "רוני",
                    "אמרתי לדנה שדני לא בא",
                    timestamp=DAY2,
                    seq=1,
                ),
                _wire(
                    "wA5",
                    CHAT_A,
                    None,
                    None,
                    "כן מיקוש יודעת, דני באמת לא יבוא",
                    from_me=True,
                    timestamp=DAY2 + timedelta(minutes=1),
                    seq=2,
                ),
            ],
            sent_at=DAY2 + timedelta(minutes=2),
        ),
        # b4 (day 9, chat A): the participant returns after several
        # days (same P label) with a new sender (next label).
        _batch(
            "b4",
            [
                _wire(
                    "wA6",
                    CHAT_A,
                    S1_PHONE_JID,
                    "שלומי",
                    "חזרתי! דנה באה איתי",
                    timestamp=DAY9,
                    seq=1,
                ),
                _wire(
                    "wA7",
                    CHAT_A,
                    S4_JID,
                    "טל",
                    "אני חדשה פה, נעים מאוד דנה",
                    timestamp=DAY9 + timedelta(minutes=1),
                    seq=2,
                ),
            ],
            sent_at=DAY9 + timedelta(minutes=2),
        ),
        # bB1 (chat B): scope isolation — the SAME sender identity
        # allocates a fresh P label there; a same-name participant
        # links uniquely while it is still unambiguous.
        _batch(
            "bB1",
            [
                _wire(
                    "wB1",
                    CHAT_B,
                    S1_PHONE_JID,
                    "שלומי",
                    "היי, מה קורה פה",
                    timestamp=DAY2,
                    seq=1,
                ),
                _wire(
                    "wB2",
                    CHAT_B,
                    S5_JID,
                    "יוני",
                    "יוני בא איתי?",
                    timestamp=DAY2 + timedelta(minutes=1),
                    seq=2,
                ),
            ],
            sent_at=DAY2 + timedelta(minutes=3),
        ),
        # bB2 (chat B): a SECOND same-named participant arrives — the
        # mention is now ambiguous for roster linking, but the sender
        # explicitly self-identifies (the validated evidence path).
        _batch(
            "bB2",
            [
                _wire(
                    "wB3",
                    CHAT_B,
                    S6_JID,
                    "יוני",
                    "כן אני יוני, מי חיפש?",
                    timestamp=DAY2 + timedelta(minutes=5),
                    seq=1,
                ),
            ],
            sent_at=DAY2 + timedelta(minutes=6),
        ),
    ]


# ---------------------------------------------------------------------------
# Wire decoding (mirrors the validated harness contract)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Decoded:
    raw: dict
    sender: str | None
    alias: str | None
    text: str
    epoch: float


def _decode_batch(batch: dict) -> list[_Decoded]:
    if not isinstance(batch.get("batch_id"), str) or not batch["batch_id"]:
        raise ValueError("invalid batch_id")
    if type(batch.get("sent_at")) not in (int, float):
        raise ValueError("invalid sent_at")
    if not isinstance(batch.get("messages"), list):
        raise TypeError("invalid messages")
    decoded: list[_Decoded] = []
    for raw in batch["messages"]:
        for field in ("session", "id", "jid", "data", "sha256", "timestamp"):
            if not isinstance(raw.get(field), str) or not raw[field]:
                raise ValueError("invalid wire string")
        if (
            hashlib.sha256(raw["data"].encode("utf-8")).hexdigest()
            != raw["sha256"].lower()
        ):
            raise ValueError("sha256 mismatch")
        if any(
            type(raw.get(k)) is not int or raw[k] not in (0, 1)
            for k in ("from_me", "is_real")
        ):
            raise ValueError("invalid wire flag")
        if type(raw.get("seq")) is not int or type(raw.get("first_seen_at")) not in (
            int,
            float,
        ):
            raise ValueError("invalid wire sequence")
        timestamp = datetime.fromisoformat(raw["timestamp"])
        if timestamp.tzinfo is None:
            raise ValueError("missing timezone")
        envelope = json.loads(raw["data"])
        info, content = envelope["Info"], envelope["Message"]
        if info["Chat"] != raw["jid"] or type(info.get("IsFromMe")) is not bool:
            raise ValueError("inconsistent envelope identity")
        if info["IsFromMe"] != bool(raw["from_me"]):
            raise ValueError("inconsistent direction")
        if not raw["jid"].endswith("@g.us") or info.get("IsGroup") is not True:
            raise ValueError("text group replay only")
        text = content.get("conversation")
        if not isinstance(text, str) or not text:
            text = content.get("extendedTextMessage", {}).get("text")
        if not isinstance(text, str) or not text:
            raise ValueError("unsupported non-text message")
        if envelope.get("SourceWebMsg"):
            raise ValueError("history sync not covered by this replay")
        if not raw["from_me"] and not info.get("Sender"):
            raise ValueError("missing sender identity")
        if info.get("PushName") is not None and not isinstance(
            info.get("PushName"), str
        ):
            raise ValueError("invalid display name")
        decoded.append(
            _Decoded(
                raw=raw,
                sender=info.get("Sender"),
                alias=info.get("PushName"),
                text=text,
                epoch=timestamp.timestamp(),
            )
        )
    return decoded


# ---------------------------------------------------------------------------
# Reference provider (gold plans — no network, no semantic assessment)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Completion:
    decision: IdentityPlan
    model: str
    input_tokens: int
    output_tokens: int


class ReferencePlansProvider:
    """Returns the fixture's gold plan for the conversation the
    service built (keyed by envelope sender + original text — the plan
    never sees wire ids or raw JIDs). ``"self"`` as an evidence id
    refers to the mention's own message (explicit self-identification)."""

    def __init__(self, plans: dict[tuple[str, str], list[dict]]) -> None:
        self.plans = plans
        self.calls = 0

    async def complete_structured(
        self, *, prompt: str, data: str, decision_type: object, schema_name: str
    ) -> _Completion:
        self.calls += 1
        payload = json.loads(data)
        mentions: list[IdentityMention] = []
        for message in payload["conversation"]["latest_messages"]:
            key = (message["sender"], message["text"])
            if key not in self.plans:
                raise KeyError(f"no reference plan for sender: {key[0]}")
            for row in self.plans[key]:
                row = dict(row)
                if row.get("evidence_message_id") == "self":
                    row["evidence_message_id"] = message["id"]
                mentions.append(IdentityMention(message_id=message["id"], **row))
        return _Completion(
            decision=IdentityPlan(mentions=mentions),
            model=MODEL,
            input_tokens=10,
            output_tokens=5,
        )


def _reference_plans() -> dict[tuple[str, str], list[dict]]:
    """Gold plans keyed by (envelope sender, original text)."""
    return {
        (CHILD_MARKER, "שלומי בא מחר?"): [
            {
                "surface": "שלומי",
                "occurrence": 1,
                "role": "participant",
                "entity_id": "P1",
                "evidence_message_id": None,
            },
        ],
        ("P1", "כן, אני מגיע עם דני"): [
            {
                "surface": "דני",
                "occurrence": 1,
                "role": "other_person",
                "entity_id": "E1",
                "evidence_message_id": None,
            },
        ],
        ("P3", "מיקוש, את באה? דני גם מגיע"): [
            {
                "surface": "מיקוש",
                "occurrence": 1,
                "role": "monitored_child",
                "entity_id": None,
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
        ("P4", "אמרתי לדנה שדני לא בא"): [
            {
                "surface": "דנה",
                "occurrence": 1,
                "role": "participant",
                "entity_id": "P3",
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
        (CHILD_MARKER, "כן מיקוש יודעת, דני באמת לא יבוא"): [
            {
                "surface": "מיקוש",
                "occurrence": 1,
                "role": "monitored_child",
                "entity_id": None,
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
        ("P1", "חזרתי! דנה באה איתי"): [
            {
                "surface": "דנה",
                "occurrence": 1,
                "role": "participant",
                "entity_id": "P3",
                "evidence_message_id": None,
            },
        ],
        ("P5", "אני חדשה פה, נעים מאוד דנה"): [
            {
                "surface": "דנה",
                "occurrence": 1,
                "role": "participant",
                "entity_id": "P3",
                "evidence_message_id": None,
            },
        ],
        ("P1", "היי, מה קורה פה"): [],
        # Chat B: S1 allocates P1 there; while only ONE participant is
        # named יוני the mention links uniquely to it.
        ("P2", "יוני בא איתי?"): [
            {
                "surface": "יוני",
                "occurrence": 1,
                "role": "participant",
                "entity_id": "P2",
                "evidence_message_id": None,
            },
        ],
        # Once a SECOND participant is also named יוני, roster linking
        # is ambiguous — the sender's explicit self-identification is
        # the only acceptable evidence (the validated path).
        ("P3", "כן אני יוני, מי חיפש?"): [
            {
                "surface": "יוני",
                "occurrence": 1,
                "role": "participant",
                "entity_id": "P3",
                "evidence_message_id": "self",
            },
        ],
    }


def _expected() -> dict[str, dict[str, str]]:
    """Post-transform expectations per wire message id — the UNIFIED
    namespace: every person (sender or mentioned) allocates from the
    one sequence in first-contact order. Chat A: P1=שלומי (sender),
    P2=דני (mentioned, name key — kept across batches and days),
    P3=דנה (sender), P4=רוני (device-suffix JID sender), P5=טל
    (sender); chat B allocates independently (P1=S1, P2=יוני#1,
    P3=יוני#2)."""
    return {
        "wA1": {"sender": MONITORED_CHILD_SENDER, "text": "P1 בא מחר?"},
        "wA2": {"sender": "P1", "text": "כן, אני מגיע עם P2"},
        "wA3": {"sender": "P3", "text": "מיקוש, את באה? P2 גם מגיע"},
        "wA4": {"sender": "P4", "text": "אמרתי ל־P3 ש־P2 לא בא"},
        "wA5": {
            "sender": MONITORED_CHILD_SENDER,
            "text": "כן מיקוש יודעת, P2 באמת לא יבוא",
        },
        "wA6": {"sender": "P1", "text": "חזרתי! P3 באה איתי"},
        "wA7": {"sender": "P5", "text": "אני חדשה פה, נעים מאוד P3"},
        "wB1": {"sender": "P1", "text": "היי, מה קורה פה"},
        "wB2": {"sender": "P2", "text": "P2 בא איתי?"},
        "wB3": {"sender": "P3", "text": "כן אני P3, מי חיפש?"},
    }


# ---------------------------------------------------------------------------
# The replay store: Phase 2A registry + Phase 2B service + E registry
# ---------------------------------------------------------------------------


class ReplayStore:
    """In-memory transformed-message store over the real Postgres
    identity registries — the Phase 2C commit-contract stand-in."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        child_id: str,
        provider: ReferencePlansProvider,
    ) -> None:
        self._session_factory = session_factory
        self._child_id = child_id
        self._provider = provider
        # (session, wire_id) -> (sender, text, epoch, scope, sha256)
        self.messages: dict[tuple[str, str], tuple[str, str, float, str, str]] = {}
        self.roster_by_scope: dict[str, dict[str, list[str]]] = {}

    def _repos(self) -> GuardParticipantIdentityRegistry:
        # Fresh instances per ingest: restart / worker migration
        # between every batch is exercised by construction.
        return GuardParticipantIdentityRegistry(
            PostgresGuardParticipantIdentityRepository(self._session_factory),
            hmac_secret=SECRET,
        )

    def _service(self) -> GuardPseudonymizationService:
        return GuardPseudonymizationService(
            self._provider, model=MODEL, hmac_secret=SECRET
        )

    def _scope(self, jid: str) -> str:
        chat = canonicalize_chat_identity(jid)
        assert chat.value is not None
        # The recommended Phase 2C opaque scope: the Phase 2A scope
        # fingerprint (no raw identifier ever reaches the model or the
        # E registry — only this HMAC fingerprint does).
        return scope_fingerprint(
            SECRET, monitored_child_id=self._child_id, canonical_chat_id=chat.value
        )

    async def ingest(self, batch: dict, *, fail_before_commit: bool = False) -> dict:
        decoded = _decode_batch(batch)
        by_chat: dict[str, list[_Decoded]] = {}
        duplicates = 0
        seen: dict[tuple[str, str], str] = {}
        for item in decoded:
            key = (item.raw["session"], item.raw["id"])
            prior = seen.get(key) or (
                self.messages[key][4] if key in self.messages else None
            )
            if prior is not None:
                if prior != item.raw["sha256"]:
                    raise HeldBatch("revision conflict: no overwrite")
                duplicates += 1
                continue
            seen[key] = item.raw["sha256"]
            by_chat.setdefault(item.raw["jid"], []).append(item)
        inserted = 0
        for jid, items in by_chat.items():
            items.sort(key=lambda m: (m.epoch, m.raw["seq"], m.raw["id"]))
            if len(items) > 40:
                raise HeldBatch("replay supports at most 40 new messages per chat")
            registry = self._repos()
            scope = self._scope(jid)
            # Unified sender allocation (the sole P authority) happens
            # before the model call in its own transaction; labels are
            # idempotent, so a later rollback and retry changes
            # nothing (the same identities map to the same labels).
            # Senders carry their push names: a person previously only
            # MENTIONED (a persisted name key) reuses that P when their
            # own push name matches — exclusively.
            sender_resolution = await registry.resolve_or_allocate_senders(
                self._child_id,
                jid,
                [
                    (item.sender, item.alias)
                    for item in items
                    if not item.raw["from_me"]
                ],
            )
            sender_labels = sender_resolution.labels
            roster = self.roster_by_scope.setdefault(scope, {})
            new_messages: list[GuardPseudonymizationMessage] = []
            for item in items:
                if item.raw["from_me"]:
                    sender = MONITORED_CHILD_SENDER
                else:
                    identity = canonicalize_participant_identity(item.sender)
                    assert identity.value is not None
                    sender = sender_labels[identity.value]
                    if item.alias and item.alias not in roster.setdefault(sender, []):
                        roster[sender].append(item.alias)
                new_messages.append(
                    GuardPseudonymizationMessage(
                        message_id=item.raw["id"],
                        sender=sender,
                        text=item.text,
                        timestamp=datetime.fromtimestamp(item.epoch),
                    )
                )
            earliest = items[0].epoch
            day = datetime.fromtimestamp(earliest, ZONE).date()
            if any(datetime.fromtimestamp(m.epoch, ZONE).date() != day for m in items):
                raise HeldBatch("cross-day input must be split")
            # Already-pseudonymized same-day context only — never raw
            # historical names — capped at 10, byte-identical.
            history = [
                (key, row)
                for key, row in sorted(
                    self.messages.items(), key=lambda kv: (kv[1][2], kv[0][1])
                )
                if row[3] == scope
                and datetime.fromtimestamp(row[2], ZONE).date() == day
                and row[2] <= earliest
            ][-10:]
            context = tuple(
                GuardPseudonymizationMessage(
                    message_id=key[1],
                    sender=row[0],
                    text=row[1],
                    timestamp=datetime.fromtimestamp(row[2]),
                )
                for key, row in history
            )
            state = await registry.load_unified_state(self._child_id, jid)
            request = GuardPseudonymizationRequest(
                monitored_child_name=CHILD_NAME,
                chat_type="group",
                scope=scope,
                new_messages=tuple(new_messages),
                participant_roster=roster,
                monitored_child_aliases=("מיקוש",),
                context_messages=context,
                identity_state=state,
            )
            result = await self._service().pseudonymize(request)
            if result.status != "ready" or result.messages is None:
                raise HeldBatch(
                    f"detector {result.status} ({result.failure_code}); no commit"
                )
            assert result.staged_entities is not None
            staging = registry.staged_identity_state(state, result.staged_entities)
            staged_rows = list(zip(items, result.messages, strict=True))
            if fail_before_commit:
                # The Phase 2C atomic commit fails inside the
                # caller-managed transaction: NOTHING persists —
                # neither identity keys nor messages.
                async with self._session_factory() as session:
                    await registry.commit_staged(
                        self._child_id, jid, staging, session=session
                    )
                    await session.rollback()
                raise HeldBatch("injected transaction failure")
            inserted_keys = await registry.commit_staged(self._child_id, jid, staging)
            # A no-op staging (nothing new to persist) commits nothing.
            assert inserted_keys >= 0
            for item, row in staged_rows:
                self.messages[(item.raw["session"], item.raw["id"])] = (
                    row.sender,
                    row.text,
                    item.epoch,
                    scope,
                    item.raw["sha256"],
                )
                inserted += 1
        return {"inserted": inserted, "duplicates": duplicates}


async def _insert_user(session_factory: async_sessionmaker[AsyncSession]) -> str:
    user_id = uuid.uuid4()
    async with session_factory() as session:
        await session.execute(
            text("INSERT INTO users (id, phone_number) VALUES (:id, :p)"),
            {"id": user_id, "p": f"+97250{user_id.int % 10_000_000:07d}"},
        )
        await session.commit()
    return str(user_id)


# ---------------------------------------------------------------------------
# The replay
# ---------------------------------------------------------------------------


async def test_waha_identity_replay_end_to_end(session_factory, clean_db) -> None:
    child_id = await _insert_user(session_factory)
    provider = ReferencePlansProvider(_reference_plans())
    store = ReplayStore(session_factory, child_id=child_id, provider=provider)
    expected = _expected()

    for batch in _batches():
        if batch["batch_id"] == "b3":
            # Injected rollback: the whole commit fails — nothing
            # persists (neither entity state nor messages).
            with pytest.raises(HeldBatch, match="injected transaction failure"):
                await store.ingest(batch, fail_before_commit=True)
            assert not any(key[1] in ("wA4", "wA5") for key in store.messages)
        result = await store.ingest(batch)
        assert result["duplicates"] == 0
        # Resend the same batch under a different batch id: fully
        # idempotent — zero model calls, zero inserts, no changes.
        committed = dict(store.messages)
        calls = provider.calls
        resend = await store.ingest(dict(batch, batch_id=batch["batch_id"] + "-resend"))
        assert resend["inserted"] == 0
        assert resend["duplicates"] == len(batch["messages"])
        assert provider.calls == calls  # zero AI calls on the resend
        assert store.messages == committed
        # Every stored row matches the expected pseudonymized output.
        for item in _decode_batch(batch):
            sender, text_, _, _, _ = store.messages[
                (item.raw["session"], item.raw["id"])
            ]
            want = expected[item.raw["id"]]
            assert sender == want["sender"], (item.raw["id"], sender, want["sender"])
            assert text_ == want["text"], (item.raw["id"], text_, want["text"])

    # The stable identity contracts across the whole replay:
    messages = store.messages
    # The MENTIONED person דני keeps P2 in chat A across batches and
    # days — the unified namespace (a name key, never a sender).
    assert messages[(SESSION, "wA2")][1].endswith("P2")
    assert "P2 לא בא" in messages[(SESSION, "wA4")][1]
    assert "P2 באמת לא יבוא" in messages[(SESSION, "wA5")][1]
    # The participant שלומי keeps P1 after several days; a returning
    # participant is never renumbered.
    assert messages[(SESSION, "wA6")][0] == "P1"
    # The child's nickname is preserved verbatim (never pseudonymized).
    assert "מיקוש" in messages[(SESSION, "wA5")][1]
    # Scope isolation: chat B allocated its own independent labels.
    assert messages[(SESSION, "wB1")][0] == "P1"
    assert messages[(SESSION, "wB2")][0] == "P2"
    assert messages[(SESSION, "wB3")][0] == "P3"
    assert messages[(SESSION, "wB2")][1] == "P2 בא איתי?"
    assert messages[(SESSION, "wB3")][1] == "כן אני P3, מי חיפש?"
    # A revision conflict is held, never overwritten.
    conflict = _batch(
        "b-conflict",
        [
            _wire(
                "wA1",
                CHAT_A,
                None,
                None,
                "revision probe",
                from_me=True,
                timestamp=DAY1,
                seq=1,
            )
        ],
        sent_at=DAY1 + timedelta(minutes=2),
    )
    before = dict(store.messages)
    with pytest.raises(HeldBatch, match="revision conflict"):
        await store.ingest(conflict)
    assert store.messages == before
    # The durable unified registry holds only fingerprints, key kinds
    # and P labels — every persisted column is a digest or a label.
    async with session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT participant_hash, participant_label, key_kind"
                    " FROM guard_participant_identities"
                    " WHERE key_kind = 'name'"
                )
            )
        ).fetchall()
    assert rows, "expected durable name-key mappings"
    for participant_hash, label, key_kind in rows:
        assert re.fullmatch(r"[0-9a-f]{64}", participant_hash)
        assert re.fullmatch(r"P[1-9][0-9]{0,3}", label)
        assert key_kind == "name"
