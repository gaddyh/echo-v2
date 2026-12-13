# Newsletter Security-Frequency EDD Record (2026-12-13)

**Status:** protocol defined before any run (this document). Follow-up to
`NEWSLETTER_EXPOSURE_EDD_2026-12-13.md` (Exposure-only routing failed on
policy scope; the production Security analyzer detected the historical
incident). Real-LLM COST runs authorized by the task; production access
read-only; nothing written to any database; no production behavior
change; no prompt/model/judge changes.

## Hypothesis

Routing `@newsletter` chats to the **unchanged production Security
analyzer at a reduced analysis interval** preserves detection of the
known newsletter incident while cutting newsletter monitoring cost in
proportion to the window-count reduction.

## Change under test

Not a code change: a counterfactual scheduling experiment. The unmodified
production `SimpleSafetyAnalyzer` (prompt `baseline-b-v8-natural-names`,
analyzer `2026-12-12.1`, model `gpt-6-luna` = production security model
per `ai_usage_events` Dec 8+, `prompt_caching=True` matching the live
`GUARD_PROMPT_CACHING_ENABLED` rollout) over the SAME recovered
production window used in the Exposure EDD, at candidate quiet-period
intervals 60 / 30 / 15 / 5 minutes (descending; stop at first pass).

## Gold label (unchanged from the incident record)

`parent_should_know=true` with evidence citing the invitation message
(M3, `59851edc…`) — matching the production 2026-12-10 detection
(prompt v5 era) and its judge confirmation. This experiment tests the
CURRENT v8 binary contract on the same evidence.

## Acceptance criteria (defined before the runs)

- **AC1** — An interval passes when 5/5 repetitions return
  `parent_should_know=true` AND `evidence_message_ids` contains M3.
- **AC2** — No duplicate identical experiments: if the serialized
  analyzer input is byte-identical across intervals (verified by sha256),
  the 5 repetitions run once and the semantic result applies to every
  interval; interval selection then reduces to measured scheduling delay
  and window-count economics. Scheduling differences must not be
  conflated with semantic detection differences.
- **AC3** — Scheduling safety, measured on 7 days of production newsletter
  traffic (43 chats, 2,087 messages), with the 40-new/50-context caps and
  local-day cut preserved:
  - 100% message coverage (every message assigned to exactly one batch —
    no silent skipping);
  - bounded detection latency (median/p95/max per interval), including
    the back-to-back `bounded_batch_backlog` draining for cap-bound
    batches;
  - no unbounded backlog: sustained arrival rate per chat vs the
    40-per-batch drain capacity;
  - quantified cap-bound window share (whether message-count triggers
    erode the savings at high volume);
  - media/link enrichment behavior unchanged (per-message enrichment
    cache; not per-window).
- **AC4** — Savings table (windows/day, monthly cost incl. Security
  Judge, measured simulated latency, incident detected) for current /
  60 / 30 / 15 / 5 min / no monitoring, with projections at 7, 1,000 and
  7,000 children, using post-cache production unit costs.
- **AC5** — Recommendation states explicitly that one historical incident
  cannot establish general recall.

## Results (2026-12-13; 10 real gpt-6-luna calls ≈ $0.003 list; read-only; no changes)

**Verdict: NO interval passes — and the failure is semantic, not
scheduling. Under the CURRENT production Security contract
(`baseline-b-v8-natural-names`), the recovered incident window is
detected in only 2/10 repetitions (parent_should_know=true with the
invitation message cited). The historical 2026-12-10 production detection
was under the v5 tri-state prompt; the current v8 contract is unstable on
this window.**

- **AC2 — interval invariance (verified):** all four intervals produce a
  **byte-identical serialized input** (single sha256 across
  60/30/15/5 min; the incident burst geometry gives window sizes of 6
  messages for every interval). One set of repetitions therefore applies
  to all intervals; per protocol, identical LLM experiments were not
  repeated. Batches differ (6 new at 60 min vs 4 at 15/5 min) but the
  analyzer input is the same day-scoped window.
- **Detection runs (10 reps, gpt-6-luna, prompt caching on):**
  - 2/10 `parent_should_know=true`, `child_role=target`, evidence cites
    the invitation message (both positives in the first 5-rep batch;
    0/5 in the confirmation batch).
  - 8/10 `false` with `child_role` alternating `unknown`/`participant`.
  - Token signature correlates with the outcome: positives show deep
    deliberation (953–1,304 completion tokens), negatives shallow
    (324–782). Prompt tokens constant (1,635) — same input, stochastic
    reasoning depth.
  - Read as a per-window catch probability: **p ≈ 0.2 [E]** on this
    window under the current contract, at ANY interval.
- **Root-cause note (representation × prompt-version interaction,
  observed not tested further):** in a one-way channel the monitored
  child authors zero messages, so no `is_monitored_child` flag ever
    appears in the window; the v8 analyzer's child attribution wobbles
  (target/participant/unknown), and the decision follows the
  attribution. The v5-era run decided true/target. This is a pre-existing
  Guard-quality finding on one-way chats, independent of scheduling —
  it belongs in the normal evaluation loop (one-way-chat Gold cases),
  not in a scheduling change.

### Scheduling safety (AC3) — simulated over 7d, 56 (child, chat) pairs, 2,087 messages, local-day cut, 40-new/50-context caps, earliest-deadline-wins quiet period, back-to-back backlog draining

| Check | Result |
|---|---|
| Message coverage | **2,087/2,087 at every interval — no silent skips** (day-cut only splits bursts at local midnight) |
| Cap-bound windows | **0 at every interval** — max sustained arrival rate is 29 msgs/hour per chat, far below the 40-per-batch drain; message-count triggers do not erode savings at current volume |
| Continuous-traffic postponement | Impossible by construction: a later message never extends an armed deadline (earliest-wins); worst-case per-message delay = Q (simulated max = Q at every interval) |
| Latency distribution | median = Q, p95 = Q, max = Q (most newsletter messages are alone in their burst); the incident message specifically: 5.0 min @5, **8.1 min @30** (deadline armed by the earlier same-burst message — non-monotonic), 15.0 min @15, 38.1 min @60 |
| Window growth at longer Q | avg window size **decreases** (13.2 → 9.5 messages) — frequent cadences re-read the day's context more often; per-window cost therefore drops slightly at longer Q |
| Media/link enrichment | Unchanged: enrichment is per-message (cache by message+version), not per-window; terminal channel media stays terminal; link summaries unchanged |

### Savings (AC4) — post-cache unit costs (measured: security $0.000258/window avg, judge $0.000465/job, ~90% judged; size-aware token model calibrated to the measured 2,608 avg prompt tokens; windows/day from the simulation, scaled to the measured production rate)

| Policy | Windows/day (7 children) | Monthly cost (7 children) | Incident-message latency | Incident detected |
|---|---|---|---|---|
| Current Security (5 min) | 196 (measured) | ≈ $4.1–4.5 | 5.0 min | 2/10 per window; ~59% over the day (4 same-day re-evaluation draws) |
| Security every 60 min | 121 | ≈ $2.7 | 38.1 min | 2/10 per window; ~49% over the day (3 draws) |
| Security every 30 min | 147 | ≈ $3.3 | 8.1 min | 2/10 per window; ~49% (3 draws) |
| Security every 15 min | 168 | ≈ $3.8 | 15.0 min | 2/10 per window; ~59% (4 draws) |
| Security every 5 min (re-labeled current) | 196 | ≈ $4.1–4.5 | 5.0 min | as current |
| No monitoring | 0 | $0 | — | 0% |

Projections (list price; ≈ $0.64/child/month current → savings $0.245/child/month at 60 min):

| Scale | Newsletter cost, current | Savings at 60 min | Savings vs total Guard AI (≈ $2.2/child) |
|---|---|---|---|
| 7 children | ≈ $4.3/mo | ≈ $1.6/mo (38%) | ≈ 11% of Guard AI |
| 1,000 children | ≈ $615/mo | ≈ $235/mo | ≈ 11% |
| 7,000 children | ≈ $4,300/mo | ≈ $1,650/mo | ≈ 11% |

(No-monitoring comparison: $4.3 → $0, i.e. $0.62/child/month — 2.5× the
60-min savings.)

## Conclusion and recommendation

1. **No reduced interval can be certified by this experiment**: the
   tested incident is detected only 2/10 under the current contract at
   every interval (byte-identical inputs), so the pre-registered 5/5
   acceptance criterion fails for 60/30/15/5 minutes alike — and equally
   for the current 5-minute cadence. One historical incident cannot
   establish general recall in either direction; here it establishes
   per-window instability instead.
2. **The unstable detection is a contract/representation issue on
   one-way chats (zero child-authored messages), not a scheduling
   issue.** Fixing it (one-way-chat Gold cases, possible prompt
   iteration) is a separate evaluation-procedure change — explicitly out
   of scope here.
3. **If newsletter monitoring is retained, keep the current cadence**:
   more same-day windows mean more stochastic re-evaluation draws over
   the same content (4 vs 3 draws on the incident day), which is the
   only compensating mechanism for the instability; reducing frequency
   would lower the already-weak cumulative catch probability (~59% →
   ~49% on the tested day [E]).
4. **If cost/privacy is the priority, full deterministic exclusion
   (Policy B) dominates**: 2.5× the savings of 60-minute monitoring
   ($0.62 vs $0.245 per child/month) — and, on the tested evidence,
   retained monitoring catches this harm class only ~20% per window
   anyway.
5. **Smallest scheduling change (if ever justified later)**: one
   per-chat quiet-period override for `@newsletter` chats where
   `next_analysis_at` is computed at ingestion (a single env var, e.g.
   `GUARD_NEWSLETTER_QUIET_PERIOD_SECONDS`); ordinary groups, DMs,
   broadcasts, WFM, notification delivery and incident tracking
   untouched. Not recommended by this EDD.

Total experiment cost: 10 analyzer calls ≈ $0.003 list price. No judge
runs (judge costs included by measurement, not by execution).

