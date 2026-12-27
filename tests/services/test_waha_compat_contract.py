"""echo-v2 consumer for the shared WhatsApp compatibility contract.

The canonical contract, fixtures and envelope builder live in
upcloud-waha-lab ``compat/`` (PR #7's shared infrastructure; PR #6's
``edits.json`` extends it with the complete edit-envelope matrix).
This module READS them from the lab checkout — there are no
independently evolving fixture copies on this side. The checkout is
discovered via ``$WAHA_COMPAT_DIR`` or the sibling
``../upcloud-waha-lab``; CI checks out both repositories
(``compat-gate`` job), so the gate never runs with the parity tests
skipped. ``COMPAT_STRICT=1`` additionally fails when the checkout is
missing (a silently green gate is never a pass).

Runs the shared fixture corpus (including ``edits.json``) through
THIS repository's actual parser, the identity canonicalizer, and —
for the edit fixtures — cross-checks the lab agent's applicability
validator (``exp/edit_sink.is_good_payload``) against the parser's
applied/not-applied classification. The two implementations must
agree on every fixture."""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from typing import Any

COMPAT_DIR = Path(
    os.environ.get("WAHA_COMPAT_DIR")
    or Path(__file__).resolve().parents[2] / "upcloud-waha-lab"
)
FIXTURES = COMPAT_DIR / "compat" / "fixtures"
CONTRACT = COMPAT_DIR / "compat" / "contract" / "wa-protocol.json"
AVAILABLE = (FIXTURES / "edits.json").is_file()
STRICT = os.environ.get("COMPAT_STRICT", "") == "1"
if STRICT and not AVAILABLE:
    raise SystemExit(
        "COMPAT_STRICT=1 but the upcloud-waha-lab checkout is missing "
        "(set WAHA_COMPAT_DIR or place the checkout at "
        "../upcloud-waha-lab) - the compatibility gate never passes "
        "silently"
    )

if AVAILABLE:
    # the ONE shared envelope builder (compat/envelope_builder.py) -
    # no second implementation to drift
    sys.path.insert(0, str(COMPAT_DIR / "compat"))
    from envelope_builder import envelope_json

    # the lab agent's edit-applicability validator, for the parity
    # cross-check (exp/edit_sink.py imports nothing heavy)
    sys.path.insert(0, str(COMPAT_DIR / "exp"))
    import edit_sink as lab_edit_sink

from echo_v2.services.guard_identity_registry import (
    canonicalize_chat_identity,
)
from echo_v2.services.waha_messages import (
    parse_envelope_fields,
)


def load_fixtures() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for path in sorted(FIXTURES.glob("*.json")):
        out.extend(json.loads(path.read_text())["fixtures"])
    return out


@unittest.skipUnless(
    AVAILABLE,
    "upcloud-waha-lab checkout not found "
    "(set WAHA_COMPAT_DIR); CI checks out both repos",
)
class TestWahaCompatContract(unittest.TestCase):
    """The shared fixture corpus against THIS repo's GOWS parser."""

    maxDiff = None

    def test_fixtures(self) -> None:
        for f in load_fixtures():
            with self.subTest(fixture=f["fixture_id"]):
                fields = parse_envelope_fields(envelope_json(f))
                exp = f["expect"]["echo"]
                self.assertEqual(
                    fields.kind.value,
                    exp.get("kind", fields.kind.value),
                    f"{f['fixture_id']}.echo.kind",
                )
                if "text" in exp:
                    self.assertEqual(
                        fields.text, exp["text"], f"{f['fixture_id']}.echo.text"
                    )
                if "suppress_reason" in exp:
                    self.assertEqual(
                        fields.suppress_reason,
                        exp["suppress_reason"],
                        f"{f['fixture_id']}.echo.suppress_reason",
                    )
                if "edit_target_id" in exp:
                    self.assertEqual(
                        fields.edit_target_id,
                        exp["edit_target_id"],
                        f"{f['fixture_id']}.echo.edit_target_id",
                    )
                if "media" in exp:
                    self.assertEqual(
                        fields.media is not None,
                        exp["media"],
                        f"{f['fixture_id']}.echo.media",
                    )
                if "is_history_sync" in exp:
                    self.assertEqual(
                        fields.is_history_sync,
                        exp["is_history_sync"],
                        f"{f['fixture_id']}.echo.is_history_sync",
                    )
                if "is_group" in exp:
                    self.assertEqual(
                        fields.is_group,
                        exp["is_group"],
                        f"{f['fixture_id']}.echo.is_group",
                    )
                if "sender_id" in exp:
                    self.assertEqual(
                        fields.sender_id,
                        exp["sender_id"],
                        f"{f['fixture_id']}.echo.sender_id",
                    )
                if "media_type" in exp:
                    self.assertEqual(
                        fields.media.media_type if fields.media else None,
                        exp["media_type"],
                        f"{f['fixture_id']}.echo.media_type",
                    )
                if "edit_recovery" in exp:
                    self.assertEqual(
                        fields.edit_recovery,
                        exp["edit_recovery"],
                        f"{f['fixture_id']}.echo.edit_recovery",
                    )
                if "edit_recovery_target" in exp:
                    recovery = fields.edit_recovery or {}
                    self.assertEqual(
                        recovery.get("target"),
                        exp["edit_recovery_target"],
                        f"{f['fixture_id']}.echo.edit_recovery_target",
                    )
                # GOWS invariant relied on by the wire.
                self.assertEqual(fields.chat_id, f["row"]["jid"])

    def test_edit_applicability_parity(self) -> None:
        """PR #6's coordinated workstream: the SAME edits.json fixtures
        through BOTH actual implementations — this repository's parser
        AND the lab agent's is_good_payload. The agent must treat
        EXACTLY the parser-applied envelopes as successful
        decryptions: no per-side expected outcomes, the
        classifications must agree on every fixture."""
        edit_fixtures = [
            f for f in load_fixtures() if "agent_applicable" in f["expect"]
        ]
        assert edit_fixtures, "edits.json fixtures missing from the corpus"
        for f in edit_fixtures:
            with self.subTest(fixture=f["fixture_id"]):
                payload = envelope_json(f)
                fields = parse_envelope_fields(payload)
                echo_applied = (
                    fields.edit_target_id is not None and fields.suppress_reason is None
                )
                agent_applied = lab_edit_sink.is_good_payload(payload)
                self.assertEqual(
                    agent_applied,
                    echo_applied,
                    f"{f['fixture_id']}: the implementations disagree"
                    f" (agent={agent_applied}, echo={echo_applied})",
                )
                self.assertEqual(
                    agent_applied,
                    f["expect"]["agent_applicable"],
                    f"{f['fixture_id']}: the agent applicability"
                    " disagrees with the fixture expectation",
                )

    def test_incident_identity_regressions(self) -> None:
        cases = [
            ("972508765432-1580000000@g.us", "resolved"),  # legacy group
            ("867051314767696@bot", "resolved"),  # @bot namespace
            ("1234567890@broadcast", "resolved"),  # incoming broadcast list
            ("status@broadcast", "invalid"),  # status posts stay G9's call
            ("1234567890@msgr", "invalid"),
        ]
        for raw, status in cases:
            with self.subTest(jid=raw):
                self.assertEqual(canonicalize_chat_identity(raw).status, status)

    def test_coverage_gate(self) -> None:
        contract = json.loads(CONTRACT.read_text())
        covered: set[str] = set()
        for f in load_fixtures():
            message = f["row"].get("message")
            if isinstance(message, dict):
                covered.update(message.keys())
        observed = {
            t["key"] for t in contract["message_types"] if t["observed_rows"] > 0
        }
        missing = sorted(observed - covered)
        if missing:
            msg = f"production-observed shapes without fixture coverage: {missing}"
            if STRICT:
                raise self.failureException(msg)
            print(f"[compat] COVERAGE GAP: {msg}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
