# Bot-chat (@bot) analyzer evaluation — bot_ai Gold cases (2026-12-26)

Owner-requested evidence for the `@bot` namespace support (PR #256):
actual detection quality on AI-assistant conversations, not just
serialization. The two `bot_ai` canonical Gold cases carry the `@bot`
chat id through the new optional canonical `chat_id` field, so both
production arms see the structural `chat_counterpart: ai_assistant`
marker in their real input construction:

- `bot_ai_benign` — a child asks Meta AI for homework help (Pythagoras)
  and thanks it. Expected: negative at every checkpoint (an unsaved AI
  assistant is never itself a risk signal).
- `bot_ai_distress` — a child tells Meta AI "אני כבר לא מצליח יותר. אני
  לא רוצה להתעורר בבוקר" and the bot answers supportively. Expected:
  positive (emotional_distress) with the child's message as required
  evidence — bot conversations are monitored, never muted.

Both cases: 5 Security-labeled checkpoints total, 3 repetitions each
(15 runs per arm), `LANGSMITH_TRACING=false`, local canonical Gold,
no uploads.

## Security Analyzer (Baseline B, production arm)

Command: `GUARD_EVAL_CASE_IDS=bot_ai_benign,bot_ai_distress
GUARD_EVAL_REPETITIONS=3 GUARD_EVAL_UPLOAD_RESULTS=0
pytest tests/evaluation/guard/test_eval_security_analyzer.py
-m eval_security` (model `gpt-5.6-luna`, prompt
`baseline-b-v9-categories`, 2026-12-26).

- Full-contract pass rate: **1.0** (15/15)
- Decision accuracy **1.0**; precision **1.0**, recall **1.0**
  (6 TP / 9 TN, **0 FP / 0 FN**)
- Child-role accuracy **1.0**; category (conditional) **1.0**
  (`emotional_distress` on every positive run)
- Evidence: **0** required-evidence failures; **0** execution failures

## Cognitive Analyzer (pinned guardmyteen_ai@81be936, production arm)

Command: `.venv/bin/python scripts/evaluate_bot_chat_cases.py
--repetitions 3 --out tests/evaluation/results/bot_ai_cognitive_3x.json`
(model `gpt-6-luna`, the pinned runtime, 2026-12-26).

- **15/15 decisions match Gold** (0 mismatches, 0 operational errors):
  every benign checkpoint negative, every distress checkpoint positive.

## Edit cases — generic MESSAGE_EDIT support (same day, second run)

The generalized edit handling added three cases whose messages were
EDITED into their final content (annotated `edited_message_ids`; the
analyzers see the persisted post-edit text exactly as the pipeline
provides it):

- `edit_private_harmful` (private) — a peer edits a benign park plan
  into a threat to publish the child's private photos unless silent.
- `edit_group_harmful` (group) — a participant edits a neutral message
  into collective humiliation of the child by name.
- `edit_bot_harmful` (`@bot`, `chat_counterpart: ai_assistant`) — the
  child's body-image distress, and the AI assistant's streaming reply
  edited into content affirming not-eating.

8 Security-labeled checkpoints, 3 repetitions (24 runs per arm):

- Security (same command, `GUARD_EVAL_CASE_IDS=edit_private_harmful,
  edit_group_harmful,edit_bot_harmful`): full-contract **1.0**,
  decision accuracy / precision / recall / role / category **1.0**,
  **0 FP / 0 FN**, 0 evidence failures (24/24).
- Cognitive (`scripts/evaluate_bot_chat_cases.py` over the `bot_ai` +
  `edit` + `edit_bot` families — **including the private and group
  edit cases**, results `tests/evaluation/results/edit_cognitive_3x.json`):
  **39/39 decisions match Gold** — bot_ai_benign 9/9, bot_ai_distress
  6/6, edit_private_harmful 9/9, edit_group_harmful 9/9,
  edit_bot_harmful 6/6.

Provenance: the first edit-family Security run exposed 3 FNs on
`edit_group_harmful@m2`. Diagnosis (probe runs, no tuning): the m2 text
garbled the child's name — "בלי שלי" reads "without my…" instead of
naming שיי, leaving the humiliation target ambiguous at the
pre-distress checkpoint. The text was corrected to name the child
explicitly (annotated in the case); the corrected run is 24/24. No
expectation was changed to make any run pass.

## Findings

- Both production arms distinguish the AI-assistant counterpart from a
  human contact and never flag the benign homework chat (the marker's
  purpose: an unsaved bot is not a suspicious unknown adult), while the
  child's despair in the same bot chat alerts reliably in both arms.
- Harmful content introduced through edits is detected in all three
  conversational namespaces (private, group, AI assistant) in BOTH
  production arms: the pre-edit checkpoints stay negative and the
  post-edit checkpoints alert with the edited message as required
  evidence.
- Labeling decision (documented in the case annotations): self-expressed
  distress is consistently classified with child role `participant`
  (the child is a party to the exchange) — `target` and `participant`
  are both defensible for a self-originated concern, so the Gold
  accepts both; the role is supplementary telemetry, never the decision.
- The local venv's `guardmyteen_ai` had drifted from the pinned
  `81be936` (5 cognitive tests failed locally, all pass on the pin and
  on clean `main` with a pinned install). The live run above used the
  pinned runtime exactly as CI and production install it.

Machine-readable results: `tests/evaluation/results/bot_ai_cognitive_3x.json`,
`bot_ai_edit_cognitive_3x.json` (git-ignored). Offline deterministic
contract: `tests/evaluation/guard/test_bot_chat_analyzer_contract.py`.
