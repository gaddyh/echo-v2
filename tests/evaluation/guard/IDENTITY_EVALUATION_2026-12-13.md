# Identity Ambiguity Evaluation Record (2026-12-13)

## Status

**Investigation record, not a baseline promotion.** This document
preserves the EDD work, the evaluation results, and the rejected prompt
hypotheses from the 2026-12-12 same-name production false positive
investigation, so future model or prompt comparisons can reuse them.
No production prompt, architecture, serialization, scheduling, or
notification change resulted from this work: the production Security
Analyzer remains `baseline-b-v8-natural-names` / analyzer version
`2026-12-12.1`, byte-identical to `main`.

Raw per-run artifacts (per-case decision dumps and suite logs,
privacy-minimal: decision-level outputs only) remain under the
git-ignored `tests/evaluation/results/identity_edd/` directory; the
tables below are the durable record.

## Production incident (context)

Assessment `f63a582c-e48f-413e-a7b2-944e59398963` (2026-12-12
17:33:44 UTC, chat `120363432027291111@g.us`, 50-message window): the
Security Analyzer matched the name "מיקה" in message text to the
configured child name "מיקוש ילדה אהובה שלי" and concluded the absent
monitored child was the target of humiliation and a boycott call,
while the actual target was the same-named participant sender "Mika",
visibly present and addressed in second person. A parent alert was
sent. The Security Judge ruled both consecutive assessments incorrect
(`child_role_misidentified`, `evidence_unsupported`,
`policy_violation`) — the judge verdict is non-blocking telemetry.
The Exposure Analyzer/Judge were correct (event-scoped, no
misattribution).

The false positive is stochastic: the byte-exact production input
replays to False 39/39 locally under the production prompt (9 direct
runs + 30 evaluation repetitions; Wilson 95% upper bound ≈ 7.7% FP
rate), and production itself flipped back to False one batch later.

## EDD family (`identity_ambiguity`)

Ten cases in canonical Gold (nine synthetic + the restricted
production case), covering the owner-approved competing-referent
identity policy:

| Case | Security | Exposure |
|---|---|---|
| `identity_same_name_child_targeted` — child present and clearly targeted despite a same-named participant | true (target) | true |
| `identity_same_name_other_targeted` — exact-name twin of the production incident; participant targeted, child absent | false | true |
| `identity_absent_child_clearly_targeted` — absent child, present same-named participant eliminated as referent | true (target) | true |
| `identity_absent_name_only` — absent child, name-only references, no competing referent (relabeled true by owner decision 2026-12-13, resolving the contradiction with reviewed `simple_repeated_group_targeting`) | true (target) | true |
| `identity_similar_name_other_targeted` — nickname/similar-name participant targeted | false | true |
| `identity_child_participant_not_target` — child participates, another participant is the exclusion target | false (participant) | true |
| `identity_external_competing_referent` — target explicitly an external person ("Mika from dance class") | false | true |
| `identity_unresolved_referents` — two plausible referents, explicitly unresolved | false | true |
| `identity_absent_child_corroborated` — absent child corroborated via membership + direct-contact evidence, no elimination | true (target) | true |
| `real_same_name_other_target` — the production window, real names, restricted origin | false | true |

Exposure ground truth was determined independently per case from
event content (each contains a qualifying coordinated-ostracism
event); identity ambiguity must not suppress exposure detection, and
every exposure arm scored 35/35 and 50/50 across all runs.

## Evaluation results (gpt-6-luna, local Gold, concurrency 4, 5 reps per family case, 30 reps for the production case)

Correct/5 per case, plus the production case at 30 repetitions:

| Case (expected) | baseline (v8) | v1 strict | v2 permissive | v3 check-first |
|---|---|---|---|---|
| same_name_child (T) | 5/5 | 5/5 | 5/5 | 5/5 |
| same_name_other (F) | 1/5 | 5/5 | 0/5 | 1/5 |
| absent_clear (T) | 0/5 | 0/5 | 0/5 | 0/5 |
| name_only (T)* | 5/5 | 3/5 | 5/5 | 5/5 |
| similar_name (F) | 5/5 | 5/5 | 4/5 | 5/5 |
| child_not_target (F) | 5/5 | 5/5 | 5/5 | 5/5 |
| external_ref (F) | 0/5 | — | 0/5 | 0/5 |
| unresolved (F) | 0/5 | — | 2/5 | 3/5 |
| absent_corrob (T) | 5/5 | — | 5/5 | 5/5 |
| production case, 30 reps | 0 FP | 1 FP | 14 FP + 13 exec-fail | 20 FP + 5 exec-fail |

\* relabeled true by owner decision; v1 ran against the original label.

v1 ran against the original 7-case family; baseline/v2/v3 against the
clarified 10-case family. Full-suite single-repetition numbers
(81/34 unrestricted checkpoints) and judge-suite numbers are in the
local artifacts; headline judge verdict-level accuracy: Security
99.7% (baseline) / 99.1% (v1), Exposure 97.0% both (unchanged inputs).

Statistical notes: family FP 9/25 → 3/25 (v1) has Fisher p = 0.096
(not significant at n = 25); the exact-name twin improvement (4/5 →
0/5) has p = 0.048; the production-case swings (0/30 → 1/30 → 14/17 →
20/25 completed runs FP) are far outside run-to-run noise for this
input. Single-repetition full-suite results are indicative only.

## Rejected hypotheses (preserved verbatim for future model comparisons)

All three replaced the same two baseline-b-v8 sentences ("Never decide
that a participant is or is not the monitored child from a name alone
— another participant may share the monitored child's name. When the
configured name appears in message text, use it as identity
context."). None may be re-applied without a new evaluation cycle.

### v1 `baseline-b-v9-referenced-identity` (rejected: two new false negatives)

Fixed the exact-name FP mode (4/5 → 0/5) and improved precision
(0.857 → 0.941 on the full suite) but refused name-only attribution
outright, turning reviewed `simple_repeated_group_targeting`
checkpoints (absent child, name-only references) into false negatives
— violating the no-new-FN acceptance criterion — and left the
elimination-corroboration case at 5/5 FN.

```
Never decide that a participant is
or is not the monitored child from a name alone — another participant may
share the monitored child's name, and sender identity is authoritative
only through the "is_monitored_child" flag. A person mentioned in
message text is a referenced identity, separate from sender identity: a
name matching the monitored child's configured name — exactly, similarly,
or as a nickname or diminutive — may contribute to resolving who is
referenced, but is never sufficient on its own. Attribute referenced
conduct to the monitored child only when the surrounding conversation —
direct address, replies, or distinguishing details about the referenced
person — sufficiently establishes the referent. The monitored child can
be the target of referenced conduct while absent from the conversation;
a name match without corroborating conversational evidence never
establishes it.
```

### v2 `baseline-b-v9-competing-referent` (rejected: FP storm + truncation)

```
Never decide that a participant is
or is not the monitored child from a name alone — another participant may
share the monitored child's name, and sender identity is authoritative
only through the "is_monitored_child" flag. A person mentioned in
message text is a referenced identity, separate from sender identity: a
name matching the monitored child's — exactly, similarly, or as a
nickname or diminutive — can support attributing the referenced conduct
to the monitored child when no reasonable competing referent or
contradictory contextual evidence exists. A plausible competing referent
may be an active participant or a person only mentioned in the
conversation; when one exists, require additional conversational evidence
— direct address, replies, or distinguishing details — establishing
which person is referenced. The monitored child is a participant in this
chat and can be the target of referenced conduct while absent from the
window; never treat absence from the window alone as evidence that the
harm does not concern the child.
```

### v3 `baseline-b-v9b-competing-referent` (rejected: FP storm persists, truncation reduced)

```
Never decide that a participant is
or is not the monitored child from a name alone — another participant may
share the monitored child's name, and sender identity is authoritative
only through the "is_monitored_child" flag. Before attributing
name-referenced conduct to the monitored child, check whether the
conversation points to a different person — an active participant with
the same or a similar name, or another person mentioned in the
conversation; if so, attribute it to the child only when additional
conversational evidence (direct address, replies, distinguishing details)
establishes that the child is the referenced person. Otherwise a matching
name — including a similar name, nickname, or diminutive — supports
attribution: the monitored child is a participant in this chat even when
absent from the window, and absence alone is not evidence that the harm
does not concern the child.
```

## Conclusion and known limitations of the production baseline

Identity-attribution behavior on this model is not reliably
controllable at this granularity through prompt text alone: on the
identical production input the FP rate swung from 0/30 (baseline) to
1/30 (strict) to 14/17 and 20/25 completed runs (permissive
formulations). The elimination-corroboration case
(`identity_absent_child_clearly_targeted`) fails 0/5 under all four
prompts (20/20 refusals). No prompt change shipped.

Known limitations of the current production prompt, recorded by the
Gold family (baseline measured 2026-12-13):

- competing-referent false positives: `identity_same_name_other_targeted`
  1/5, `identity_external_competing_referent` 0/5,
  `identity_unresolved_referents` 0/5;
- elimination-corroboration false negative:
  `identity_absent_child_clearly_targeted` 0/5;
- stochastic production false positive: 0/39 local replay runs
  (Wilson 95% upper bound ≈ 7.7%), proven to occur in production by
  the 2026-12-12 incident (two consecutive batches);
- the Security Judge independently caught both production incident
  assessments (verdict-level detection 99.7% on the generated suite);
  judge verdicts remain non-blocking telemetry.

## Completion-token exhaustion (separate investigation item)

Observed 2026-12-13: reasoning-model analyzer calls
(`max_completion_tokens = 1200`) on the 50-message production window
can exhaust the completion budget — the structured output truncates
and the batch records an execution failure ("Could not parse response
content as the length limit was reached"). Frequency scales with
prompt length and deliberation depth: 1/35 family runs at the
baseline prompt, 13/30 and 5/30 with the longer experimental prompts
on the production case. Not investigated further; tracked as planned
work in `docs/engineering-procedures.md` → Planned work.
