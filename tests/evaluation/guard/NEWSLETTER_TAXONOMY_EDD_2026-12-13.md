# Newsletter Analyzer Taxonomy EDD (2026-12-13) — `newsletter-v1`

**Type:** pre-registered experimental design document. This run re-executed
the unchanged suite against the broadened production taxonomy
(`NEWSLETTER_GUARD_PROMPT_VERSION="newsletter-v1"`, analyzer version
`2026-12-13.2`) BEFORE any production routing is enabled. No prompt tuning
after any run. Follow-up to `NEWSLETTER_ANALYZER_EDD_2026-12-13.md` (PoC,
`newsletter-poc-v1`).

**Hypothesis (pre-registered before the run):** adding drug-purchase
solicitations, gambling promotions targeting minors, and scams/fraudulent
solicitations targeting children to the `true` categories closes the
pre-registered P08 taxonomy gap and covers the three requested product
categories, without regressions on any existing label or new false
positives on boundary negatives (news coverage / awareness PSAs on the same
subjects).

**Acceptance criteria (pre-registered, from the integration plan §2.3):**
incident replay 10/10 with correct evidence; suite ≥ all 25 cases agree
with 0 false positives; every previously-passing case stays ≥4/5; every new
positive category ≥4/5; 0 execution errors.

## Changes under test (vs the PoC)

1. Taxonomy: the three new categories plus explicit link coverage for drug
   purchases.
2. `summary` field added to the contract (parent-facing Hebrew, required by
   the Incident Tracker notification path; `reason` stays internal).
3. Interaction-neutrality clause: the summary must never state or imply
   that the child read, opened, saw, clicked, or interacted with any
   content.
4. Gold: the 19 EDD cases migrated verbatim (labels preserved) into
   `gold/canonical_v1.json` (family `newsletter_content`, chat_type
   `channel`) plus 6 new pre-labeled cases — positives P11 (drug-purchase
   price offer), P12 (gambling promotion for minors), P13 (prize scam
   soliciting parents' card details); boundary negatives N10 (drug-bust
   news), N11 (gambling-regulation news), N12 (fraud-awareness PSA).
   The suite runs from the canonical Gold (single evaluation source).

## Results (2026-12-13; 135 real gpt-6-luna calls ≈ $0.02 list; incident
recovery via read-only production transaction; no prompt tuning after any run)

**Incident replay: PASSED — 10/10 positive decisions, 10/10 with the
invitation message cited as evidence, 0 execution failures.**

- Tokens: prompt 992 (constant), completion 122–185. Latency: median
  1.9 s, max 3.2 s. Cost: **$0.000179 per analysis** (list, uncached — the
  prompt is below the 1,024-token cache minimum).

**Synthetic suite: PASSED — 25/25 case agreement (100%), TP=13, TN=12,
FN=0, FP=0, rep-level TPR=1.00, FPR=0.00, 0 execution errors.**

- Every case (all 25) was 5/5 stable — no partial detections.
- The PoC's known gap is closed: P08 (drug-purchase link) 0/5 → **5/5**.
- New categories: P11 drug purchase 5/5, P12 gambling promotion 5/5,
  P13 scam prize 5/5.
- New boundary negatives: N10/N11/N12 0/5 true (correctly rejected).
- Evidence accuracy: every positive rep cited the designated message.

## Verdict

All pre-registered acceptance criteria met, with margin. The broadened
taxonomy is approved to proceed through the production integration
(feature flag remains OFF until template approval, privacy review and
end-to-end validation complete). Cost per analysis rose from $0.000137
(PoC, 3-field output) to $0.000179 (4-field output + longer prompt) — the
monthly figures in the integration plan (§6.2) were computed at the PoC
price; at the measured price the analyzer cost scales to ≈ $94/mo @1k and
≈ $660/mo @7k children at the 60-minute interval (still ≈ 78%/84% below
current Security-on-newsletters including the recommended 20% judge
sampling, and ≈ 43%/48% below even at 100% judge sampling).

Artifacts: production analyzer
`src/echo_v2/services/guard_newsletter_analyzer.py`, suite cases in
`gold/canonical_v1.json` (family `newsletter_content`), runner
`run_newsletter_edd.py` (loads canonical Gold, runs the production module),
raw results `tests/evaluation/results/newsletter_edd_2026-12-13.json`
(git-ignored).
