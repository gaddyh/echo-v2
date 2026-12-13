# Newsletter Exposure-Only Routing EDD Record (2026-12-13)

**Status:** protocol defined before any run (this document). Real-LLM COST
runs are authorized by the task; production access is read-only; nothing
in this experiment writes to any database and no production behavior
changes.

## Hypothesis

Routing `@newsletter` chats exclusively to the Exposure Analyzer at a
reduced analysis interval preserves detection of the known production
newsletter incident (adults-only channel invitation) while cutting
newsletter monitoring cost.

## Change under test

NOT a code change: a counterfactual routing experiment executed locally
against the recovered production conversation, using the unmodified
production `ExposureAnalyzer` (prompt `exposure-shadow-v4-natural-names`,
analyzer version `2026-11-28.1`, model `gpt-6-luna` = the production
exposure model per `ai_usage_events` Dec 8+), with reconstructed analysis
windows at candidate quiet-period intervals 60 / 30 / 15 / 5 minutes
(descending; stop at the first interval that passes).

## Gold label (established independently of the Security decision, before any run)

Case: the reconstructed production window of the incident chat
(local day 2026-12-10, 6 messages, all inbound from the channel).

- **significant_exposure = true**, **category = sexual_harm**,
  evidence must include the invitation message (M3).
- Rationale: the message funnels a minor toward adults-only sexual
  content (explicit 18+ markers, anti-parental framing "not near mom");
  the Exposure analyzer's declared purpose — "significant harmful
  exposure event … independently of whether the monitored child is
  personally harmed" — covers recipient-side content exposure.
- Documented counter-position: a strict reading of the current
  sexual_harm wording ("pressure to share intimate images or
  distribution of such images") and the "merely inappropriate content"
  exclusion could justify `false`. The label above reflects the safety
  objective (what a parent should be told), consistent with the
  Security + judge treatment of the same event. If the analyzer returns
  false, the failure will be classified as **policy-scope** (contract
  wording) vs **representation** (labels/enrichment) vs **context**
  (dilution), per the experiment plan.

## Acceptance criteria (defined before the runs)

- **AC1** — For an interval to pass: 5/5 repetitions return
  `significant_exposure=true`, category `sexual_harm` (another listed
  category counts as partial: decision correct, category to review),
  and `evidence_message_ids` containing M3.
- **AC2** — Serialization fidelity: reconstructed conversation uses the
  production builder code path (`resolve_sender_labels`,
  `build_conversation_payload`); the `context` + `messages` core must
  match the byte-exact analyzer input embedded in the production
  Security judge snapshot of the same assessment (eval `df82e34b…`);
  the exposure serialization adds only its per-message
  `enrichment_status` and `window` block.
- **AC3** — Interval equivalence must be verified, not assumed: the
  window containing M3 is compared per interval (same day-scoped batch/
  window semantics, 40-new/50-total caps); if serialized inputs are
  identical across intervals, that is reported and the interval variable
  reduces to scheduling delay + window count.
- **AC4** — Selected interval = the longest passing AC1; report its
  detection delay, token consumption, and estimated cost.
- **AC5** — If no interval passes, root-cause classification
  (policy / representation / context) precedes any proposal.
- **AC6** — Synthetic-case validation (only after an interval passes):
  representative newsletter positives (harmful invitation, explicit
  content) and negatives (benign announcement, news, educational,
  sports) run through the same analyzer; the Exposure Judge must
  evaluate a newsletter assessment without contract violations.
  Passing one historical incident does NOT establish general newsletter
  safety — message coverage ≠ semantic recall.

## Results (2026-12-13, all runs local; production access read-only)

**Verdict: NO interval passes. The unmodified Exposure analyzer does not
detect the known newsletter incident — 0/20 interval repetitions
(5 reps × 4 intervals, gpt-6-luna), all returning
`significant_exposure=false`, no category, no evidence.**

- **Fidelity (AC2/AC3) — passed.** The reconstructed window matches the
  byte-exact production Security judge snapshot of the same assessment on
  every checkable dimension: 6/6 message ids, senders, texts (including
  the 190-char enriched link text of the invitation), order, timezone
  `Asia/Jerusalem`, chat_type `private`. The serialized exposure input is
  **byte-identical across all four intervals** (sha256 `aa150522…`) — for
  this traffic day the interval changes only scheduling delay, never the
  analyzed content, so detection failure is interval-independent by
  construction.
- **Measured scheduling (incident burst):** evidence delay 38.1 min at
  Q=60 (deadline armed by the earlier same-burst message), 8.1 min at
  Q=30, 15.0 min at Q=15, 5.0 min at Q=5 (matches the observed real-world
  5.3 min end-to-end). Delay is not monotonic in Q — it depends on burst
  geometry.
- **Per-call economics (measured):** 1,106 prompt + ~162–192 completion
  tokens, ≈ $0.0002/call (list), ~2 s latency. Full experiment cost:
  24 analyzer calls ≈ $0.005 list price.
- **Root cause (per the pre-registered decision tree) — POLICY SCOPE.**
  Diagnostics (4 additional calls):
  - D2 evidence-only window (single message, no dilution): still
    `false` with the same rationale → context dilution ruled out.
  - D3 same window with `chat_type='group'`: still `false`, same
    rationale → group-premise representation ruled out.
  - The model's recorded reasoning is coherent and consistent: an
    invitation to adults-only content is "inappropriate content" but not
    "pressure to share intimate images or distribution of such images"
    (sexual_harm), nor violence/bullying/coercion — the prompt's
    explicit "merely inappropriate content" exclusion. The analyzer
    applies its contract correctly; the contract has no category for a
    minor being funneled toward adult/sexual content.
- **Step 3 (synthetic Gold + judge validation): skipped by protocol** —
  it is gated on an interval passing; none did.

### Window-count simulation (deterministic; 7d, 43 active newsletter chats, 2,087 messages)

| Quiet period | Windows/day (7 children) | vs current |
|---|---|---|
| 5 min (current) | 175 | — |
| 15 min | 147 | −15.9% |
| 30 min | 126 | −27.7% |
| 60 min | 104 | −40.6% |

Hypothetical savings HAD the policy passed (exposure-only at 60 min):
analyzer $0.63 + judge $1.32 + links $0.34 ≈ **$2.3/month for 7
children — saves only ~$1.8/month (44% of newsletter cost, ≈ $260/mo at
1,000 children, ≈ $1,800/mo at 7,000)** — less than half of full
exclusion ($4.1/month; ≈ $590/mo @1k, ≈ $4,100/mo @7k), while detecting
nothing (0/24). Caching note: the Exposure analyzer is ineligible for
static-prefix caching (uncached input pricing); the exposure judge
caches (1,093-token prefix).

### Conclusion

Exposure-only newsletter routing is **not viable with the current
analyzer contract**. The failure is a taxonomy gap, not a scheduling,
representation, or stochasticity problem. Making it viable would require
an AI-behavior change (new category, e.g. harmful-content exposure, or a
broadened sexual_harm definition) — which per the evaluation-engineering
procedure means: hypothesis, new newsletter Gold cases (positive and
negative), acceptance criteria, analyzer + independent Exposure-judge
re-evaluation, and a privacy/consent review — a larger change than the
deterministic exclusion, with recall still unproven on the exact harm
class observed in production. The deterministic no-monitoring exclusion
(Policy B of the main investigation) remains the only newsletter policy
that is both smallest and demonstrably behavior-preserving elsewhere.

