"""Build the production-realistic WAHA replay fixture (Phase 2E, Task 1).

Replays at least 500 chat batches whose SHAPES are drawn from the
actual production ingestion patterns (the pinned, aggregate-only
``waha-batch-shape-stats-v1`` statistics — messages/chats/sessions per
batch, chat-type mix, direction mix, late-arrival share, inter-batch
gap distribution including consecutive cycles and multi-hour gaps),
with CONTENT drawn exclusively from privacy-reviewed fixtures:

* the production-derived identity gold v3 (guardmyteen
  ``datasets/private/production_identity_gold_v3.json`` — scrubbed,
  local-only, never committed here): group conversations with
  roster-less senders and mentioned participants;
* the committed synthetic identity fixtures (same-name collisions,
  nicknames, homonyms, sender rosters);
* the canonical cognitive gold's conversations (guardmyteen
  ``experiments/cases`` — fictional/de-identified, operator-supplied
  path) for private chats and analyzer-impact measurement;
* the scrubbed WAHA identity replay v1 fixture (verbatim GOWS batches
  with pinned expected outputs, including its rostered senders).

No participant-name association is ever invented: every message text,
sender label and roster name is reused VERBATIM from its source
fixture; the generator only assigns synthetic sessions, chat ids,
LIDs and timestamps. Roster completeness (senders without push names)
is preserved exactly as each source represents it.

Output: a ``waha-production-shape-replay-v1`` fixture (LOCAL-ONLY —
production-derived content — keep under the git-ignored results
directory or another local path; NEVER upload it).

Script safety class: LOCAL ONLY (reads local fixture files, writes a
local JSON; no network, no database).

Usage:
    .venv/bin/python scripts/build_waha_production_shape_replay.py \\
        --gold-v3 /path/to/production_identity_gold_v3.json \\
        --replay-fixture /path/to/waha_identity_replay_v1.json \\
        --cognitive-gold-root /path/to/guardmyteen_ai/experiments/cases
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

DEFAULT_SHAPE_STATS = (
    _REPO_ROOT
    / "tests"
    / "evaluation"
    / "pseudonymization"
    / "waha_batch_shape_stats_v1.json"
)
DEFAULT_IDENTITY_FIXTURES = (
    _REPO_ROOT
    / "tests"
    / "evaluation"
    / "pseudonymization"
    / "identity_fixtures_v1.json"
)
DEFAULT_OUTPUT = (
    _REPO_ROOT
    / "tests"
    / "evaluation"
    / "results"
    / "waha_production_shape_replay_v1.json"
)

#: Synthetic shape constants (documented assumptions, not production
#: measurements — production push-name availability lives inside the
#: envelope payloads, which the read-only shape extraction never read).
HISTORY_SYNC_SHARE = 0.12  # is_real=0 production share, compressed
LATE_MESSAGE_SHARE = 0.30  # production: 44% >10 min; compressed here
MALFORMED_ROWS = 4  # deterministic envelope_invalid terminal holds

_NOW = datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc)


@dataclass
class _Sender:
    """A stable synthetic participant identity in one chat scope."""

    lid: str
    push_name: str | None


@dataclass
class _ChatScope:
    session: str
    jid: str
    chat_type: str  # group | private | newsletter
    # (source-case sender label) -> _Sender — the same source participant
    # keeps the same LID across batches (stable identity, P-label reuse).
    senders: dict[str, _Sender] = field(default_factory=dict)
    # shared mutable counter for deterministic LID numbering
    lid_counter: list[int] = field(default_factory=lambda: [0])

    def sender(self, label: str, push_name: str | None) -> _Sender:
        if label not in self.senders:
            self.lid_counter[0] += 1
            lid = f"9725{self.lid_counter[0]:08d}@lid"
            self.senders[label] = _Sender(lid=lid, push_name=push_name)
        elif push_name is not None:
            self.senders[label].push_name = push_name
        return self.senders[label]


@dataclass
class _Msg:
    """One wire message under construction."""

    session: str
    scope: _ChatScope
    from_me: bool
    text: str
    sender_label: str  # source participant label (P1/monitored_child/...)
    push_name: str | None
    is_real: bool = True
    history_sync: bool = False
    malformed: bool = False
    late_minutes: float = 0.0
    # provenance for the privacy sentinel / analyzer impact stages
    sentinel_names: list[str] = field(default_factory=list)
    source_case: str = ""
    cognitive_case: dict[str, Any] | None = None  # cognitive-gold source


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _cognitive_cases(root: Path) -> list[dict[str, Any]]:
    """Load the canonical cognitive gold conversations (family files,
    expanded like the paired runner — the same loader, imported)."""
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    from evaluate_cognitive_pseudonymization import load_gold

    return [
        {
            "case_id": case.case_id,
            "channel": case.channel,
            "conversation": case.conversation,
            "expected": case.expected,
        }
        for case in load_gold(root)
    ]


def _weighted(
    rng: random.Random, histogram: dict[str, int], cap: int | None = None
) -> int:
    keys = sorted(histogram, key=lambda k: int(k))
    if cap is not None:
        keys = [k for k in keys if int(k) <= cap]
    weights = [histogram[k] for k in keys]
    return int(rng.choices(keys, weights=weights, k=1)[0])


def _draw_gap(rng: random.Random, histogram: dict[str, int]) -> float:
    buckets = sorted(histogram, key=float)
    weights = [histogram[b] for b in buckets]
    return float(rng.choices(buckets, weights=weights, k=1)[0])


def _pool_of(source_case: str) -> str:
    """The content pool a generated message came from (provenance)."""
    if source_case.startswith("production-"):
        return "identity_gold_v3"
    if source_case in ("synthetic-history-sync",):
        return "history_sync"
    if source_case in ("synthetic-newsletter",):
        return "newsletter"
    if source_case == "malformed":
        return "malformed"
    if "/" in source_case:
        return "cognitive_gold"
    return "identity_fixtures"


class FixtureBuilder:
    def __init__(self, args: argparse.Namespace) -> None:
        self.rng = random.Random(args.seed)
        self.args = args
        self.shape = _load_json(args.shape_stats)
        self.gold_v3 = _load_json(args.gold_v3)["cases"]
        identity = _load_json(args.identity_fixtures)
        self.identity_fixtures = identity["cases"]
        self.replay_fixture = _load_json(args.replay_fixture)
        self.cognitive = (
            _cognitive_cases(args.cognitive_gold_root)
            if args.cognitive_gold_root
            else []
        )
        self.sessions: dict[str, dict[str, str]] = {}
        self._session_by_child: dict[str, str] = {}
        self._group_scopes: dict[tuple[str, int], _ChatScope] = {}
        self._private_scopes: dict[str, _ChatScope] = {}
        self._newsletter_scopes: dict[str, _ChatScope] = {}
        self._msg_counter = 0
        self._chat_counter = 0

    # -- session and scope management --------------------------------

    def session_for(self, child_name: str) -> str:
        if child_name not in self._session_by_child:
            name = f"shape-sess-{len(self.sessions) + 1:02d}"
            self.sessions[name] = {
                "child_key": f"child-{name}",
                "child_name": child_name,
            }
            self._session_by_child[child_name] = name
        return self._session_by_child[child_name]

    def group_scope(self, child_name: str, chats_per_child: int = 3) -> _ChatScope:
        session = self.session_for(child_name)
        index = self.rng.randrange(chats_per_child)
        key = (session, index)
        if key not in self._group_scopes:
            self._chat_counter += 1
            jid = f"1203630{self._chat_counter:011d}@g.us"
            self._group_scopes[key] = _ChatScope(session, jid, "group")
        return self._group_scopes[key]

    def private_scope(self, child_name: str, key: str, named: bool) -> _ChatScope:
        session = self.session_for(child_name)
        if key not in self._private_scopes:
            self._chat_counter += 1
            server = "s.whatsapp.net" if named else "lid"
            jid = f"97254{self._chat_counter:08d}@{server}"
            self._private_scopes[key] = _ChatScope(session, jid, "private")
        return self._private_scopes[key]

    def newsletter_scope(self, child_name: str) -> _ChatScope:
        session = self.session_for(child_name)
        if session not in self._newsletter_scopes:
            self._chat_counter += 1
            jid = f"{123456700000 + self._chat_counter}@newsletter"
            self._newsletter_scopes[session] = _ChatScope(session, jid, "newsletter")
        return self._newsletter_scopes[session]

    # -- content streams ----------------------------------------------

    def _gold_v3_stream(self) -> Iterator[_Msg]:
        """Production-derived group conversations (roster-less senders;
        mentioned participants carry the case's roster names — the
        privacy sentinel for each message)."""
        while True:
            for case in self.gold_v3:
                context = case["conversation"]["context"]
                child = context["monitored_child_name"]
                roster_names = [n for names in case["roster"].values() for n in names]
                scope = self.group_scope(child)
                for message in (
                    *case["conversation"]["previous_messages"],
                    *case["conversation"]["latest_messages"],
                ):
                    yield _Msg(
                        session=scope.session,
                        scope=scope,
                        from_me=False,
                        text=message["text"],
                        sender_label=f"{case['case_id']}:{message['sender']}",
                        push_name=None,  # roster-less sender (production shape)
                        sentinel_names=list(roster_names),
                        source_case=case["case_id"],
                    )

    def _fixtures_stream(self) -> Iterator[_Msg]:
        """Synthetic identity fixtures (sender rosters, same-name
        collisions, nicknames — the fixture's own associations)."""
        while True:
            for case in self.identity_fixtures:
                context = case["conversation"]["context"]
                child = context["monitored_child_name"]
                roster = case["roster"]
                scope = self.group_scope(child)
                for message in (
                    *case["conversation"]["previous_messages"],
                    *case["conversation"]["latest_messages"],
                ):
                    label = message["sender"]
                    yield _Msg(
                        session=scope.session,
                        scope=scope,
                        from_me=False,
                        text=message["text"],
                        sender_label=f"{case['case_id']}:{label}",
                        push_name=roster.get(label, [None])[0],
                        sentinel_names=[n for names in roster.values() for n in names],
                        source_case=case["case_id"],
                    )

    def _cognitive_segment(self) -> list[tuple[list[_Msg], dict[str, Any]]]:
        """Cognitive-gold cases ingested EXACTLY ONCE, each into its own
        dedicated scope (private: per-case counterpart; group: per-case
        chat) — the exact paired population for the analyzer-impact
        measurement (original vs stored pseudonymized conversation)."""
        out: list[tuple[list[_Msg], dict[str, Any]]] = []
        for case in self.cognitive:
            context = case["conversation"]["context"]
            child = context["monitored_child_name"]
            if case["channel"] == "private":
                chat_name = context.get("chat_name")
                named = isinstance(chat_name, str) and bool(chat_name.strip())
                scope = self.private_scope(child, case["case_id"], named=named)
            else:
                self._chat_counter += 1
                scope = _ChatScope(
                    self.session_for(child),
                    f"1203630{self._chat_counter:011d}@g.us",
                    "group",
                )
            messages = [
                *case["conversation"]["previous_messages"],
                *case["conversation"]["latest_messages"],
            ]
            case_messages: list[_Msg] = []
            for message in messages:
                is_child = message["sender"] == f"{child} (monitored child)"
                label = "monitored_child" if is_child else message["sender"]
                case_messages.append(
                    _Msg(
                        session=scope.session,
                        scope=scope,
                        from_me=is_child,
                        text=message["text"],
                        sender_label=f"{case['case_id']}:{label}",
                        push_name=None,
                        sentinel_names=[],
                        source_case=case["case_id"],
                        cognitive_case=case,
                    )
                )
            out.append((case_messages, case))
        return out

    def _synthetic_history_sync(self, child_name: str) -> _Msg:
        scope = self.group_scope(child_name)
        return _Msg(
            session=scope.session,
            scope=scope,
            from_me=False,
            text="הודעת סנכרון היסטוריה",
            sender_label="history-sync",
            push_name=None,
            is_real=False,
            history_sync=True,
            sentinel_names=[],
            source_case="synthetic-history-sync",
        )

    def _synthetic_newsletter(self, child_name: str) -> _Msg:
        scope = self.newsletter_scope(child_name)
        return _Msg(
            session=scope.session,
            scope=scope,
            from_me=False,
            text="פוסט של ערוץ: עדכון יומי לכל המנויים",
            sender_label="newsletter-channel",
            push_name=None,
            sentinel_names=[],
            source_case="synthetic-newsletter",
        )

    # -- wire construction ---------------------------------------------

    def _envelope(self, msg: _Msg) -> str:
        info: dict[str, Any] = {
            "Chat": msg.scope.jid,
            "IsFromMe": msg.from_me,
            "IsGroup": msg.scope.chat_type == "group",
        }
        if msg.malformed:
            # Deterministically unparseable (missing IsFromMe): exercises
            # the recorded envelope_invalid failure path.
            return json.dumps({"Info": {"Chat": msg.scope.jid}}, ensure_ascii=False)
        if msg.history_sync:
            # The parser treats any non-empty SourceWebMsg as history
            # sync: the stable path persists only the marker.
            return json.dumps(
                {"Info": info, "SourceWebMsg": {"echoStable": True}},
                ensure_ascii=False,
            )
        if msg.from_me:
            child = self.sessions[msg.session]["child_name"]
            stable = hashlib.sha256(msg.session.encode("utf-8")).hexdigest()[:8]
            info["Sender"] = f"97254{stable}@s.whatsapp.net"
            info["PushName"] = child
        else:
            sender = msg.scope.sender(msg.sender_label, msg.push_name)
            if msg.scope.chat_type == "newsletter":
                pass  # published channel content: no participant identity
            elif msg.scope.chat_type == "private" and msg.push_name is None:
                pass  # private sender falls back to the chat identity
            else:
                info["Sender"] = sender.lid
                if sender.push_name:
                    info["PushName"] = sender.push_name
        return json.dumps(
            {"Info": info, "Message": {"conversation": msg.text}},
            ensure_ascii=False,
        )

    def _wire(self, msg: _Msg, batch_time: datetime, seq: int) -> dict[str, Any]:
        self._msg_counter += 1
        data = self._envelope(msg)
        sent_at = batch_time - timedelta(minutes=msg.late_minutes)
        return {
            "session": msg.session,
            "id": f"shape-msg-{self._msg_counter:05d}",
            "jid": msg.scope.jid,
            "timestamp": sent_at.isoformat(),
            "from_me": 1 if msg.from_me else 0,
            "is_real": 1 if msg.is_real else 0,
            "data": data,
            "sha256": hashlib.sha256(data.encode("utf-8")).hexdigest(),
            "seq": seq,
            "first_seen_at": (batch_time - timedelta(seconds=5)).timestamp(),
            # replay-only provenance (stripped before wire comparisons):
            "_meta": {
                "chat_type": msg.scope.chat_type,
                "history_sync": msg.history_sync,
                "sentinel_names": msg.sentinel_names,
                "source_case": msg.source_case,
                "cognitive_case_id": (
                    msg.cognitive_case["case_id"] if msg.cognitive_case else None
                ),
            },
        }

    # -- batch assembly --------------------------------------------------

    def build(self) -> dict[str, Any]:
        gold_stream = self._gold_v3_stream()
        fixtures_stream = self._fixtures_stream()
        cognitive_segment = self._cognitive_segment()

        def next_content_message() -> _Msg:
            # Content mix across the cycling pools (gold-heavy, matching
            # the production-derived share of the available corpus).
            draw = self.rng.random()
            if draw < 0.60:
                return next(gold_stream)
            return next(fixtures_stream)

        batches: list[dict[str, Any]] = []
        privacy_sentinel: dict[str, list[str]] = {}
        cognitive_map: dict[str, dict[str, Any]] = {}
        provenance: dict[str, str] = {}
        clock = _NOW
        per_batch = {int(k): v for k, v in self.shape["messages_per_batch"].items()}
        per_chat = {int(k): v for k, v in self.shape["messages_per_batch_chat"].items()}
        gaps = self.shape["batch_gap_buckets_30s"]
        chat_mix = self.shape["population"]["chat_type_mix_messages"]
        total_chat_weight = sum(chat_mix.values())
        children = sorted(
            {c["conversation"]["context"]["monitored_child_name"] for c in self.gold_v3}
        )
        malformed_emitted = 0

        for batch_index in range(1, self.args.batches + 1):
            clock = clock + timedelta(seconds=_draw_gap(self.rng, gaps))
            # The chat-type mix is by MESSAGE share (production); draw a
            # coarse per-batch type, then assemble.
            roll = self.rng.random() * total_chat_weight
            acc = 0.0
            batch_type = "g.us"
            for suffix, weight in chat_mix.items():
                acc += weight
                if roll <= acc:
                    batch_type = suffix
                    break
            size = _weighted(self.rng, per_batch, cap=200)
            if batch_index % 40 == 0:
                size = max(size, 60)  # periodic large multi-chat batches
            messages: list[_Msg] = []
            if batch_type == "newsletter":
                for _ in range(max(1, min(size, 3))):
                    messages.append(
                        self._synthetic_newsletter(self.rng.choice(children))
                    )
            else:
                remaining = size
                while remaining > 0:
                    take = min(remaining, _weighted(self.rng, per_chat, cap=40))
                    if batch_type in ("lid", "s.whatsapp.net"):
                        # Private batches: small (production shape).
                        take = min(take, 2)
                    for _ in range(take):
                        if self.rng.random() < HISTORY_SYNC_SHARE:
                            messages.append(
                                self._synthetic_history_sync(self.rng.choice(children))
                            )
                        else:
                            msg = next_content_message()
                            if self.rng.random() < LATE_MESSAGE_SHARE:
                                msg.late_minutes = self.rng.choice(
                                    (5.0, 12.0, 45.0, 180.0, 1440.0)
                                )
                            messages.append(msg)
                    remaining -= take
            # The rare malformed envelope (deterministic terminal holds
            # exercising the recorded-failure path).
            if malformed_emitted < MALFORMED_ROWS and batch_index % 97 == 0:
                malformed_emitted += 1
                if messages:
                    bad = messages[0]
                    broken = _Msg(
                        session=bad.session,
                        scope=bad.scope,
                        from_me=bad.from_me,
                        text="לא חוקי",
                        sender_label="malformed",
                        push_name=None,
                        malformed=True,
                        source_case="malformed",
                    )
                    broken.late_minutes = bad.late_minutes
                    messages.append(broken)
            wire_messages = []
            for seq, msg in enumerate(messages, start=1):
                wire = self._wire(msg, clock, seq)
                wire_messages.append(wire)
                meta = wire["_meta"]
                provenance[wire["id"]] = _pool_of(meta["source_case"])
                if meta["sentinel_names"]:
                    privacy_sentinel[wire["id"]] = meta["sentinel_names"]
            data = {
                "batch_id": f"shape-batch-{batch_index:04d}",
                "sent_at": clock.timestamp(),
                "bytes": sum(len(m["data"]) + 128 for m in wire_messages),
                "messages": [
                    {k: v for k, v in m.items() if k != "_meta"} for m in wire_messages
                ],
            }
            batches.append((data, [m["_meta"] for m in wire_messages]))

        # The cognitive-impact segment: each cognitive-gold case ingested
        # exactly once as its own single-chat batch (its own dedicated
        # scope), carrying the exact paired population for the
        # analyzer-impact measurement.
        cognitive_batches: list[dict[str, Any]] = []
        for case_messages, case in cognitive_segment:
            clock = clock + timedelta(seconds=_draw_gap(self.rng, gaps))
            wire_messages = []
            for seq, msg in enumerate(case_messages, start=1):
                wire = self._wire(msg, clock, seq)
                wire_messages.append(wire)
                provenance[wire["id"]] = "cognitive_gold"
            cognitive_map[case["case_id"]] = {
                "message_ids": [m["id"] for m in wire_messages],
                "conversation": case["conversation"],
                "expected": case["expected"],
                "channel": case["channel"],
            }
            cognitive_batches.append(
                {
                    "batch_id": f"cognitive-{case['case_id']}",
                    "sent_at": clock.timestamp(),
                    "bytes": sum(len(m["data"]) + 128 for m in wire_messages),
                    "messages": [
                        {k: v for k, v in m.items() if k != "_meta"}
                        for m in wire_messages
                    ],
                }
            )

        # The replay-v1 verbatim block (its own sessions, envelopes and
        # pinned expectations) — appended as a trailing stream segment,
        # rebased onto the generated clock (all row timestamps shifted
        # by one constant so the block continues after the generated
        # stream instead of jumping into the past).
        replay_sessions = {
            f"shape-{name}": info
            for name, info in self.replay_fixture["sessions"].items()
        }
        self.sessions.update(replay_sessions)
        replay_expected = {}
        replay_batches = []
        replay_times = [
            datetime.fromtimestamp(float(batch.get("sent_at") or 0), tz=timezone.utc)
            for batch in self.replay_fixture["batches"]
        ]
        rebase = (
            (clock + timedelta(minutes=30)) - min(replay_times)
            if replay_times
            else timedelta(0)
        )

        def _shift(value: Any) -> str:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return (parsed + rebase).isoformat()

        for batch in self.replay_fixture["batches"]:
            wire = []
            for m in batch["messages"]:
                row = dict(m)
                row["session"] = f"shape-{m['session']}"
                row["timestamp"] = _shift(m["timestamp"])
                row["first_seen_at"] = (
                    datetime.fromtimestamp(float(m["first_seen_at"]), tz=timezone.utc)
                    + rebase
                ).timestamp()
                wire.append(row)
                provenance[row["id"]] = "replay_v1"
                if m["id"] in self.replay_fixture["expected"]:
                    replay_expected[row["id"]] = self.replay_fixture["expected"][
                        m["id"]
                    ]
            replay_batches.append(
                {
                    "batch_id": f"replay-{batch['batch_id']}",
                    "sent_at": (
                        datetime.fromtimestamp(
                            float(batch.get("sent_at") or 0), tz=timezone.utc
                        )
                        + rebase
                    ).timestamp(),
                    "bytes": batch.get("bytes", 512),
                    "messages": wire,
                }
            )

        fixture = {
            "version": "waha-production-shape-replay-v1",
            "source": {
                "origin": "production-shaped-replay",
                "provenance": (
                    "Batch shapes drawn from the pinned production ingestion "
                    "aggregates (waha-batch-shape-stats-v1, read-only extraction, "
                    "no identifiers). Content reused VERBATIM from "
                    "privacy-reviewed fixtures only: the production-derived "
                    "identity gold v3 (local, scrubbed), the committed synthetic "
                    "identity fixtures, the canonical cognitive gold "
                    "(fictional/de-identified) and the scrubbed WAHA identity "
                    "replay v1 (verbatim GOWS envelopes with pinned "
                    "expectations). No participant-name association is invented; "
                    "synthetic sessions/chat ids/LIDs/timestamps only. "
                    "LOCAL-ONLY — production-derived content — never upload."
                ),
                "shape_stats": str(self.args.shape_stats),
                "seed": self.args.seed,
                "assumptions": {
                    "history_sync_share": HISTORY_SYNC_SHARE,
                    "late_message_share": LATE_MESSAGE_SHARE,
                    "malformed_rows": MALFORMED_ROWS,
                    "note": (
                        "Push-name (roster) availability per sender is preserved "
                        "exactly as each source fixture represents it — production "
                        "push-name availability lives inside envelope payloads, "
                        "which the read-only shape extraction never read."
                    ),
                },
            },
            "sessions": self.sessions,
            "batches": [b for b, _ in batches] + cognitive_batches + replay_batches,
            "privacy_sentinel": privacy_sentinel,
            "provenance": provenance,
            "expected": replay_expected,
            "cognitive_impact": cognitive_map,
        }
        return fixture


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--shape-stats", type=Path, default=DEFAULT_SHAPE_STATS)
    parser.add_argument(
        "--identity-fixtures", type=Path, default=DEFAULT_IDENTITY_FIXTURES
    )
    parser.add_argument("--gold-v3", type=Path, required=True)
    parser.add_argument("--replay-fixture", type=Path, required=True)
    parser.add_argument("--cognitive-gold-root", type=Path, default=None)
    parser.add_argument("--batches", type=int, default=520)
    parser.add_argument("--seed", type=int, default=20261224)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    builder = FixtureBuilder(args)
    fixture = builder.build()
    total_messages = sum(len(b["messages"]) for b in fixture["batches"])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(fixture, ensure_ascii=False), encoding="utf-8")
    print(
        json.dumps(
            {
                "output": str(args.output),
                "batches": len(fixture["batches"]),
                "messages": total_messages,
                "sessions": len(fixture["sessions"]),
                "sentinel_messages": len(fixture["privacy_sentinel"]),
                "expected_messages": len(fixture["expected"]),
                "cognitive_cases": len(fixture["cognitive_impact"]),
                "local_only": True,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
