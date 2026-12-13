# Echo Guard — Risk-Based Conversation Monitoring Investigation

**Date:** 2026-12-13
**Type:** Investigation only. No implementation, no production mutations, no
policy changes, no additional AI calls were performed.
**Method:** Read-only SQL against the production Render PostgreSQL
(`BEGIN; SET TRANSACTION READ ONLY; ... COMMIT;` for every statement),
code-path tracing, and derivation of policy simulations from measured
production aggregates. All conversation/child identifiers below are
anonymized (SHA-256 prefix stored locally only, never published).

**Evidence classification legend** (per `docs/engineering-procedures.md` →
Production investigation policy):
- **[F]** verified fact (observed in production DB / repo code)
- **[E]** estimate (derived from measurements with stated assumptions)
- **[H]** hypothesis (consistent with evidence, unproven)
- **[U]** unknown (no data)

**Measurement context:** windows are trailing `now() − 30d`
(2026-11-13 → 2026-12-13) and `now() − 7d` (2026-12-06 → 2026-12-13);
population = messages/assessments of the **7 children with active
`guardian_child_links`** (8 active links, 14 total users); costs are
`ai_usage_events.estimated_cost_usd` (cost source
`measured_usage_priced`, price version `2026-11-18.1`) — **list-price
exposure, not provider invoices** (the OpenAI incentivized tier makes
current invoices ≈ $0; `docs/operations/ai-costs.md`).

---

## 1. Executive summary

1. **Cost is driven by window count, not message volume.** [F] A security
   analysis window averages **2.7 messages** (26,817 messages ÷ 9,963
   windows, 30d) because the Guard quiet period is 300 s and any burst
   creates a new window. Each window pays a near-fixed analyzer + judge
   cost. Reducing *window count* (exclusions, longer quiet periods for
   low-risk chats) is the dominant cost lever; message volume alone is a
   weak proxy (corr(messages, cost) = 0.89 only because activity → windows).
2. **One-way "conversations" are a third of the cost with ~4% of the
   detections.** [F] WhatsApp **channels (`@newsletter`)** are ingested and
   Security-analyzed like conversations: 6,922 messages, 61 chats, **5,412
   security windows (54% of all windows), $8.09 of $24.62 (33%) of 30d
   Guard AI cost**, producing 1 security detection and 1 incident of 23
   (4%). `@broadcast` chats add 0 detections for 0.9% of cost. The child
   cannot reply inside a channel — interaction-based risks (grooming,
   coercion, bullying between participants) cannot manifest there.
3. **Group chats and LID direct messages carry essentially all detected
   risk.** [F] 30d: all 51 Exposure detections and 17 of 23 incidents are
   `@g.us` groups; 15 of 24 Security detections and 5 of 23 incidents are
   `@lid` one-on-one DMs (where grooming manifests one-on-one). LID DMs
   are cheap (6% of cost) — no policy should exclude them.
4. **Cost is extremely concentrated.** [F] Top 10 of 522 active
   conversations = **57%** of 30d Guard AI cost; top 25% of conversations
   = 98%. Two single-sender newsletter subscriptions alone are 24%.
   507/522 conversations produced zero detections in 30d and carry 69% of
   cost — but **absence of historical alerts is not evidence of safety**
   (23 incidents in 30d is too low a base rate for outcome-based triage;
   classification must be structural, not alert-history-based).
5. **A minimal architecture exists without a new subsystem.** [F/H] Guard
   chat scheduling already lives per (child, chat) in `guard_chat_state`,
   the worker already branches per chat (`include_exposure` = group-only),
   and a code-level chat exclusion precedent exists (`excluded_chat_ids`,
   the bot's own chat). A nullable per-chat `monitoring_policy` column +
   two small gates (ingestion enrichment/scheduling + `list_due` filter)
   is the smallest change; WFM is untouched (separate `AnalysisTarget`,
   separate `chats` state table — verified).
6. **Steady-state cost is ≈ $2.4/child/month at list prices.** [E] 7d
   Guard AI $3.32 + monitored-children media ≈ $0.53 → $14.4 + $2.3 per
   30.4-day month for 7 children. The 30d ledger total ($24.62) is
   inflated by a one-time judge-backlog catch-up ($15.80 on Nov 30–Dec 1)
   when judges were first enabled. [F]

---

## 2. Production traffic and cost distribution

### 2.1 Population and volume

| Metric | 30d | 7d | Class |
|---|---|---|---|
| Monitored children (active links) | 7 (8 links) | 7 | [F] |
| Guard chats known (`guard_chat_state`) | 538 (230 group / 308 non-group) | — | [F] |
| Conversations with activity (messages or windows) | 522 | 197 | [F] |
| Messages (monitored children) | 26,817 | 9,584 | [F] |
| Security analysis windows | 9,963 | 3,103 | [F] |
| Exposure analysis windows (groups only) | 3,078 | 1,191 | [F] |
| Judge jobs (security+exposure) | 3,812 | 2,575 | [F] |
| Messages per security window | 2.7 | 3.1 | [E] |
| Media enrichments completed (monitored children; 1,834 terminal) | 2,693 | — | [F] |

### 2.2 Traffic by conversation kind (monitored children, 30d) [F]

Kind is derived deterministically from the chat JID (`@g.us`,
`@newsletter`, `@lid`, `@broadcast`, `@bot`); there were **zero `@c.us`
phone-JID chats** in the window (LID-era WhatsApp hides phone numbers).

| JID kind | Messages | Chats | Sec windows | Exp windows | Sec true | Exp true | Incidents | Guard AI cost (30d) |
|---|---|---|---|---|---|---|---|---|
| `@g.us` group | 16,304 | 105 | 2,956 | 2,956 | 8 | 51 | 17 | **$14.95 (60.7%)** |
| `@newsletter` channel | 6,922 | 61 | 5,412 | 0 | 1 | 0 | 1 | **$8.09 (32.9%)** |
| `@lid` direct message | 3,102 | 132 | 1,108 | 0 | 15 | 0 | 5 | **$1.36 (5.5%)** |
| `@broadcast` | 302 | 4 | 209 | 0 | 0 | 0 | 0 | $0.22 (0.9%) |
| `@bot` | 188 | 1 | 3 | 0 | 0 | 0 | 0 | $0.002 |

(The per-kind windows sum to 9,688; the remaining ~275 windows belong to
chats with no messages inside the window — day-scoped backlog drains of
older messages.)

Group-sender composition (30d, 105 group chats with messages): 1 sender
24, 2 senders 12, 3–5 senders 18, 6–10 senders 18, 11+ senders 26, 0
inbound senders 7. The monitored child never speaks in 55 group chats and
86 non-group chats. [F]

### 2.3 Cost composition and per-component economics [F/E]

30d ledger (list-price estimates, all users): Guard analyzers $7.67
(Security $5.78, Exposure $1.82, incident matcher $0.07), Guard judges
$17.49 (Security $12.21, Exposure $5.28 — incl. **$15.80 one-time
backlog** Nov 30–Dec 1 when judging was enabled), media enrichment $4.81
($2.27 for monitored children), WFM product (separate, one parent user)
$22.77 (`wfm_analyzer` $6.03 + `analysis_judge` $16.74).

Steady state (Dec 8–13 daily averages): analyzers ≈ $0.22/d, judges ≈
$0.28/d, monitored media ≈ $0.08/d → **≈ $0.58/day for 7 children ≈
$2.4/child/month** [E].

Per-window economics [E]: security window ≈ $0.0006 (analyzer) + judge
call when sampled (~81% of assessments judged Dec 8+ [F]) ≈ $0.001–0.0025
all-in. Judges are ~55–69% of Guard AI cost — **excluding a window
excludes its judge cost too**, making exclusions doubly effective.

### 2.4 Concentration — who drives the cost [F]

- Top 1 conversation: 9% (30d) / 17% (7d) of Guard cost; top 10: **57%**
  (30d) / 62% (7d); top 25% of conversations: 98% (30d).
- Top cost conversation overall: a **newsletter with 1,523 messages, 1
  sender, 0 detections, 0 incidents — 15.1% of total cost** (anonymized
  key `0875e998…`).
- Of the 12 most expensive conversations, 5 produced detections/incidents
  (all multi-sender groups) and 7 produced none (2 newsletters + 5
  ordinary multi-sender groups with 9–31 senders). High cost ≠ high risk
  and no cost ≠ no risk.

### 2.5 Detections, incidents, notifications, disagreements [F]

30d: Security `parent_should_know=true` 24 (15 LID DM, 8 group, 1
newsletter); Exposure `significant_exposure=true` 51 (groups only);
`alerted_incidents` 23 of 24 all-time; parent notifications **36 succeeded
scheduler sends** (19 exposure + 17 security; attributable notified chats:
22 group, 5 LID DM, 1 newsletter). Analyzer–judge disagreements
(`verdict=incorrect`): 335 all-time, 99 in 7d (~4% of judged windows) —
non-blocking telemetry, never gates alerts.

### 2.6 Coverage and processing lag [F/E]

7d: 132 of 11,366 messages (1.2%) still unprocessed. The naive
timestamp→`guard_processed_at` lag for pre-Dec-12 messages is **an artifact of
the migration `0079` backfill stamp** (all pre-deploy rows were stamped
`NOW()` at deploy, 2026-12-12 ~03:28 UTC) — corrected in the addendum: for
messages ingested after that stamp, true ingestion→processed latency is
**median 4.1 min, p95 5.2 min, max 8.6 min** (n=1,615, zero pending).

---

## 3. Conversation classification feasibility

### 3.1 What metadata exists today [F]

| Signal | Source | Availability |
|---|---|---|
| JID kind (group / channel / broadcast / LID DM / phone DM / bot) | `chat_id` suffix; provider `is_group` flag | Deterministic, 100% |
| Chat display name | `guard_chat_state.chat_name` | Baileys: 34/41 group chats named; WAHA: **0/189 group chats named** (GOWS envelopes carry no group name) |
| Per-message sender id + display name (push name) | `messages.sender_id/sender_name` | sender_id on 100% of inbound; sender_name on 71% |
| Group participant count / roster | — | **Not ingested from either connector** (no such field in Baileys events or GOWS envelopes) |
| Distinct-sender count (derived) | SQL over messages | Deterministic given a trailing window |
| Child participation (outbound messages) | message direction | Deterministic |
| Saved-contact identity | `contacts` table | Effectively empty (2 rows) — **no known-contact mapping exists**; LID DMs hide phone numbers entirely |

### 3.2 Classification routes per requested category

| Category | Route | Basis |
|---|---|---|
| Announcement-only groups | **Deterministic signal** (≤1–2 distinct inbound senders over trailing window, child outbound = 0) + parent confirmation | 31 such groups in 30d, 0 detections [F] |
| Channels/newsletters, broadcast lists | **Deterministic** (JID) | one-way by platform construction [F] |
| Private vs group | **Deterministic** (JID / `is_group`) | [F] |
| Private with *known* contacts | **Parent input** (phone-JID chats are absent; LID DMs are not resolvable to phone numbers) | [F] — cannot be established from data |
| Family groups | Parent input (AI may *suggest* from content; never from names alone) | names prove nothing (per investigation constraints) |
| School administrative groups | Parent input or AI-classification suggestion from name/content | pattern (1–2 senders) suggests announcement-like, not "school" |
| Classmate / social / extracurricular groups | Parent input or AI-classification suggestion | no deterministic signal; multi-sender interactive groups |
| Other / unclassified | Default → **monitor** | mandated default |

### 3.3 Feasibility verdict

- **Deterministic today:** private/group, channel/newsletter, broadcast,
  announcement-pattern groups (trailing sender count), child participation
  level, activity level.
- **Parent input required:** family, school-admin, classmate,
  extracurricular, known-contact labels. For **WAHA-monitored children
  (370/538 chats) group names are missing** — a parent cannot identify a
  group by name; a suggestion UX would have to surface sender display
  names or a content sample (a privacy decision in itself).
- **AI classification:** possible as a *suggestion layer* (one cheap call
  per new chat, ~$0.001/chat [E] vs $0.05/chat/month monitoring [E]) but
  accuracy is unproven [U], misclassification of a family/classmate group
  could gate the wrong chat, and it must never auto-exclude — suggestions
  only, parent confirms, uncertain → monitor. Any AI-classifier change
  follows the evaluation-engineering procedure (Gold datasets, acceptance
  criteria before implementation).

---

## 4. Monitoring policy evaluation

Baseline for comparisons: **Policy A (current)** — all conversations of a
monitored child are ingested, media-enriched, and analyzed (Security
everywhere; Exposure for groups only), quiet period 300 s, judges on
~81–85% of new assessments (measured Dec 8+). Steady-state ≈ $2.4/child/month [E].

| Policy | Est. analysis-call reduction | Est. cost reduction | Stored sensitive content | Recall risk | Detection delay | Trusted-relationship risk | Complexity |
|---|---|---|---|---|---|---|---|
| **A. Status quo** | — | — | baseline | baseline | baseline | baseline | — |
| **B. Parent-approved exclusions** | Depends on adoption; newsletters are 33% of cost, so adoption-capped ≈ 0–35% | ≈ same | Excluded chats still stored (unless ingestion also skipped) | Bounded by excluded volume | none for monitored chats | **High if parents exclude family/classmate groups** — bullying/coercion/distress inside trusted relationships is exactly where 51 exposure detections and 17 group incidents occurred [F] | Per-chat policy storage + parent UX (bot buttons, consent-style) |
| **C. Auto-suggested exclusions + parental confirmation** | ≈ 30–35% (newsletter+broadcast+1-sender groups are the suggestible set) | ≈ 30–35% of Guard AI | Same as B | Low if suggestions restricted to one-way categories (they produced 1/23 incidents, 4% [F]) | none | Low — interactive chats never suggested | Deterministic classifier + suggestion UX + policy columns |
| **D. Reduced frequency for low-risk conversations** | Up to 78% of windows theoretical (9,685 → 2,156 floor = 1 window/active-day + 40-msg cap) [E]; realistic 30–50% | ≈ proportional to window reduction on affected chats (≈ 30–50% of remaining cost) | No reduction (still stored, still enriched) | **Content is still analyzed, not skipped** — recall loss only from larger windows/late context; magnitude unknown | +10–25 min worst case on a 900–1800 s quiet period; cap-bound busy groups unaffected | Medium — "low-risk" inferred from trailing decisions is an outcome-based signal; do not use alert history as the safety proof | Quiet-period parameter per chat (ingestion-side arithmetic) |
| **E. Full monitoring of social groups + DMs, selective exclusions elsewhere** | ≈ 33–36% (excludes channels, broadcasts, announcement groups; keeps every interactive context) | ≈ 33–36% | Same as B | Lowest exclusion-based risk of the reduction policies — all interactive contexts stay fully monitored | none | Lowest consistent with material savings | Same as C |

Quantified anchors (30d, measured) [F]: excluding `@newsletter` +
`@broadcast` + 1-sender groups removes **34.2%** of Guard AI cost
($8.42 of $24.62), **~57%** of security windows (5,678 of 9,963), and
would have removed 1 security detection, 0 exposure detections, and 1
of 23 incidents (4.3%).
The 7d structure is the same (newsletter = 32.7% of cost, 1/3 security
detections... 1 sec_true of 3, 0 of 14 exposure).

Policy-specific notes:
- **B**: parents can only exclude what they can identify — WAHA group
  chats have no names, so B's effective surface is smaller than C's
  unless the naming gap is fixed first. [F]
- **C**: the deterministic suggestion set is exactly the set with the
  worst detection yield per dollar; parents confirming a "channels your
  child follows" list is a natural, low-risk UX. [E]
- **D**: day-scoped analysis bounds the floor at ≥1 window per active day
  per chat; the 40-new-message cap keeps high-volume groups (≥75
  windows/month for a 3,000-message group) unaffected regardless of quiet
  period. [F]
- **D + C combined** is the largest realistic reduction: ≈ 55–70% of
  Guard AI cost [E].

---

## 5. Architecture assessment

### 5.1 Where policy can be applied

| Point | Feasible? | Notes |
|---|---|---|
| Message ingestion | Yes | `ChatIngestionService.ingest_message` (`services/chat_ingestion.py:101`); already skips excluded service chats (`:123`) and non-guard groups (`:148`); **eager media enrichment happens here (`:248-265`) — the only place media cost can be gated** |
| Analysis scheduling | Yes (primary) | `guard_chat_state.next_analysis_at` set at ingestion (`fixed_parent_attention_quiet_period`, 300 s); worker selection in `PostgresGuardChatStateRepository.list_due` (`persistence/postgres_guard.py:743-759`) |
| Media enrichment | Only via ingestion gate | enrichment is eager per message, before any analysis |
| Analyzer execution | Too late | enrichment + scheduling already paid |

### 5.2 Recommended minimal architecture [H→design proposal]

1. **Storage:** add nullable `monitoring_policy` (`monitor` default when
   NULL / `reduced` / `excluded`) + `policy_source` (`parent` /
   `suggested` / `system`) columns to `guard_chat_state` (additive,
   nullable, backward-compatible; `chat_mutes` is the per-(user, chat)
   settings precedent). A separate table is equally valid; columns avoid
   a new subsystem entirely.
2. **Gates (two small ones, no new worker):**
   - Ingestion: if policy = `excluded` → still persist the message
     (reversibility, evidence retention), skip eager media enrichment, and
     do not (re)establish `next_analysis_at`. If `reduced` → schedule at
     `message_time + GUARD_REDUCED_QUIET_PERIOD_SECONDS` instead of 300 s.
   - Worker: filter `excluded` chats in `list_due` SQL (cheapest — avoids
     claim/lock churn; the in-memory `excluded_chat_ids` skip at
     `guard_simple_worker.py:219` is the existing precedent for exactly
     this shape).
3. **Existing settings suffice** — no new subsystem: the worker already
   branches per chat on `is_group` (`include_exposure`,
   `guard_simple_worker.py:329`), and `excluded_chat_ids` already flows
   from `main.py` into ingestion and all three workers.
4. **WFM is preserved by construction** [F]: guard children's messages
   update exactly one queue (`AnalysisTarget.GUARD` → `guard_chat_state`;
   WFM users → `chats`, `postgres_chat.py:858-892`). Guard chat policy
   cannot touch WFM scheduling; verified the WFM product runs only for
   non-guard users (0 WFM calls for monitored children except 1 stray
   manual event).
5. **New/changed/uncertain chats default to `monitor`** (no row / NULL
   policy). Group-membership changes don't alter policy, but they should
   be a **re-review trigger** (e.g., new-sender burst in an
   announcement-classified group re-suggests review). Un-exclusion
   re-arms scheduling on the next message; the bounded-batch backlog
   drain will then analyze the excluded period day-by-day — decide
   deliberately whether to cap or accept that backlog cost (design
   decision, not settled here).
6. **Feature flags default false** (e.g. `GUARD_CHAT_POLICY_ENABLED`),
   zero behavior change when off, per repo policy.

### 5.3 Compliance coupling

Changing what is monitored changes the monitoring promise: the privacy
policy version + guardian consent flow may need a bump
(`docs/architecture/guard.md` → policy versioning;
`docs/privacy-launch-readiness.md`) — a legal/product checkpoint, not a
code concern. Note the retention matrix: `messages` (incl. channel
content), `message_enrichments`, and `waha_event_inbox.data` (raw
envelopes incl. content) are retained **indefinitely today**; a
scheduling-only exclusion does **not** reduce stored sensitive content —
only an ingestion-side persistence change would, at the cost of
irreversibility (media CDN links expire in hours anyway).

---

## 6. Financial projections (monthly, list-price estimates [E])

Baseline ≈ **$2.4/child/month** steady state (Guard AI + monitored-child
media; measured Dec 2026 mix; per-child observed spread roughly 0.5–2.2×
around the mean [E]). Current production invoices ≈ $0 due to the
OpenAI incentivized tier; at 1,000+ children the quotas are irrelevant
and list prices apply [F, per `docs/operations/ai-costs.md`].

| Scale | Baseline | Policy C/E savings (≈34%) | C/E + D savings (≈55–70%) |
|---|---|---|---|
| 7 children (pilot) | ≈ $17/mo | ≈ $6/mo | ≈ $9–12/mo |
| 1,000 children | ≈ $2,400/mo | ≈ $820/mo | ≈ $1,300–1,700/mo |
| 7,000 children | ≈ $16,800/mo | ≈ $5,700/mo | ≈ $9,200–11,800/mo |

Caveats: excludes infra (WAHA agents, Modal minimums, Render), excludes
the separate WFM product costs; assumes current model mix (gpt-6-luna
analyzers, gpt-5.4/gpt-6-luna judges) and current window geometry;
linear per-child extrapolation is an estimate — real populations will
shift the group/DM/channel mix. These are projections, not commitments.

---

## 7. EDD strategy — measuring coverage loss before enabling exclusions

(EDD = evaluation-driven development: measure before enabling. No AI
calls were made for this investigation; every step below that calls
models requires explicit approval.)

**Phase 0 — retrospective yield analysis (done, this report).** Per
category: windows, detections, incidents, notifications, cost
(§2.2). Newsletter/broadcast/announcement-pattern yield: 1 incident per
~5,735 windows vs groups 1 per ~348 windows [F].

**Phase 1 — shadow classification (no enforcement, no AI calls).** Ship
the deterministic classifier behind `GUARD_CHAT_POLICY_ENABLED=false`
semantics: compute the would-be policy per chat and emit a metadata-only
pipeline event (category + decision, no content — matches the
`pipeline_events` no-conversation-text invariant). Run 2–4 weeks.
Metrics: would-be-excluded window volume, cost-equivalent savings, and —
critically — **would-be-missed detections** (analyzer decisions on
would-be-excluded chats).

**Phase 2 — acceptance gates before any default-on enforcement
(defined before rollout, per evaluation procedure):**
- Zero Security/Exposure incidents and zero parent-notified alerts in the
  would-be-excluded set during the shadow window (newsletter/broadcast /
  announcement-pattern only).
- No exclusions ever suggested for multi-sender groups or DMs.
- Judge-disagreement rate on monitored chats unchanged (policy gating is
  routing, not analyzer change — analyzer/judge behavior is untouched, so
  Gold evals need no rerun; assert this via the existing contract tests).

**Phase 3 — parent-confirm rollout (Policy C).** Suggestions only;
measure acceptance rate, time-to-decision, re-include ("regret") rate,
and parent-feedback complaints via the existing feedback loop. Any
category whose accepted-exclusion later produces a missed-harm report is
disqualified for future suggestions.

**Phase 4 — frequency reduction (Policy D) replay EDD.** Before enabling:
reconstruct merged windows (longer quiet periods) from stored production
messages for a stratified sample of low-risk chats and re-run the real
analyzers offline on original vs merged windows (COST — approval
required; follow the read-only replay precedent of
`scripts/replay_guard_null_corrections.py`: read-only transactions, local
reports, no conversation text in outputs). Compare per-window
decisions (FN/FP deltas on identical evidence) and the detection-delay
distribution. Acceptance: no FN increase on identical evidence beyond a
pre-declared tolerance; delay p95 ≤ pre-declared bound.

**Standing rule:** never tune expectations or categories against the
holdout; canonical Gold is for analyzer behavior, not routing policy;
production-policy evidence lives in dated investigation docs like this
one.

---

## 8. Facts / assumptions / projections — separation

**Verified facts:** all §2 tables (measured, read-only, windows and
population stated); Exposure = group-only
(`guard_simple_worker.py:329`); WFM/Guard queue separation
(`postgres_chat.py:858-892`); WAHA group chats unnamed / Baileys named;
no `@c.us` chats; contacts table empty; participant rosters not ingested;
one-time judge backlog $15.80 (Nov 30–Dec 1); 36 succeeded notification
sends 30d; judges sample ≈ 81–85% of recent assessments.

**Estimates:** $2.4/child/month steady state and all §6 projections;
per-window cost figures; policy D window-reduction ranges (30–50%
realistic, 78% theoretical floor); AI-classifier cost ≈ $0.001/chat.

**Hypotheses:** monitoring-policy columns on `guard_chat_state` + two
gates is the minimal architecture; parents will accept channel/announcement
suggestions at useful rates; newsletter detections carry little
child-safety value (1 incident shows non-zero value — needs product
review before excluding by default).

**Unknowns:** true end-to-end detection latency; production
`GUARD_SIMPLE_QUIET_PERIOD_SECONDS` override on Render (local default
300 s, consistent with observed 2.7 msgs/window); long-run incident base
rates per category (30d, 7 children is a small sample); whether the
`@bot` chat should be excluded like the Echo bot chat.

## 9. Recommendations (for decision, not implemented)

1. Treat **channel/newsletter + broadcast + announcement-pattern groups**
   as the first exclusion class (Policy C/E): ~34% cost reduction, 4% of
   incidents, deterministic classification, parent-confirmable.
2. Keep **all interactive contexts (multi-sender groups + all DMs)** at
   full monitoring under every policy.
3. Prefer **Policy C (suggested + confirmed)** over B (pure parent choice)
   because parents cannot identify unnamed WAHA groups and because
   structured suggestions bound the exclusion surface.
4. Consider **Policy D** only after the Phase-4 replay EDD; it is the
   largest lever (up to ~70% combined) but is the only policy that
   changes detection latency.
5. Fix the **WAHA group-name gap** if parent-facing classification is
   pursued (agent-side contract change, separate repo).
6. Run Phase 1 (shadow) next — it is read-only, costs nothing, and
   produces the acceptance-gate data.

---

# Addendum — Newsletter/Channel Deep-Dive (2026-12-13)

Same constraints as the main report: investigation only, read-only
transactions, no AI calls, no implementation. Focus: the simplest
opportunity identified above — WhatsApp newsletters/channels — examined
before considering any general monitoring-policy subsystem. Ordinary
groups and private conversations are out of scope for change throughout.

## A1. The single Security-positive newsletter incident

**What happened [F].** Exactly one `@newsletter` chat has ever produced a
Security-positive assessment (`parent_should_know=true`, 2026-12-10
07:10 UTC) and one `alerted_incidents` row (alert_type `security`, still
open). Paraphrased (no verbatim quoting of conversation-derived text): a
channel the child follows posted a message promoting/inviting readers to
**another channel explicitly described as 18+ adults-only content**. The
assessment framed it as "a possible exposure to age-inappropriate content
— the sending of the invitation itself justifies parental attention,
with no evidence the child opened the link."

- **Genuine concern or false positive?** Judge-confirmed genuine: the
  Security judge (gpt-6-luna, `guard-security-judge-v1`) returned
  `verdict=correct` with no failure categories and no correction
  [F]. Caveat per repo policy: analyzer–judge agreement is **not** human
  ground truth [F], and no human review or parent feedback exists — the
  parent-feedback feature was disabled in that period, so there is no
  `helpful`/`not_helpful` signal for this or any alert of that era [F].
  The notification was delivered successfully 3 seconds after the
  assessment committed [F].
- **Security concern, Exposure concern, or neither?** It was *detected* by
  the **Security** analyzer (Exposure never runs on newsletters —
  `include_exposure` is group-only, `guard_simple_worker.py:329`). The
  harm type, however, is content-*exposure* (child received adult-content
  promotion). Reasoned from the Exposure contract
  (`guard_exposure_analyzer.py:66-96`): its categories are
  interaction-oriented — sexual_harm is "pressure to share intimate
  images or distribution of such images" — and the prompt explicitly
  returns false for "merely inappropriate content". **[H] The current
  Exposure analyzer would likely NOT have flagged this incident.** The
  one harm we actually observed in a newsletter is covered by Security's
  broader parent-should-know lens, not by Exposure's event categories.
- **Correctly classified as a newsletter?** Yes, structurally beyond
  doubt [F]: JID ends `@newsletter`; all 181 historical messages in that
  chat are inbound; the single "sender" equals the channel JID; zero
  child outbound ever; no push names; carried on the Baileys path. One
  nuance: the *analyzers* were told `chat_type='private'` (the JID-level
  classification is correct; the analyzer-facing label is "private",
  which is also why the judge's explanation says "sent in a private chat
  to the child").
- **Latency [F].** Message 07:04:59 → assessment 07:10:14 → notification
  executed 07:10:17: **~5.3 minutes end-to-end** (300 s quiet period +
  seconds of processing). The apparent "processed 2 days later" stamp on
  the evidence message is the migration `0079` backfill artifact, not
  real delay.

## A2. Structural verification — newsletters and broadcasts

**Newsletters/channels (both ingestion paths) [F]:**

| Property | Measurement (30d, monitored children) |
|---|---|
| Chats | 61 active (45 Baileys, 21 WAHA); 66 known |
| Messages | 6,922 — **100% inbound, 0 outbound ever** |
| Sender | `sender_id == chat_id` on **100%** of messages; `sender_name` empty on 100% |
| Composition | 1,295 text, 4,616 media, 11 other |
| Media retrievability | **4,572/4,616 (99%) have no `media_reference` and no download URL** → 1,732 terminal enrichments "media download URL is unavailable" |
| Enrichments that do run | link/YouTube-link summaries in the analysis window build (30d: 269; terminal media costs nothing) |
| WAHA GOWS envelope | carries `IsGroup=false`, `IsFromMe=false`, `Sender=Chat`, no `SourceWebMsg`, no `PushName`; extra keys `IsNewsletterStatus`, `VerifiedName` (null in all sampled rows), `Multicast`, `BroadcastRecipients` — the parser currently ignores them |
| Baileys connector payload | `chat_id` (newsletter JID), `is_group=false`, `sender`, `kind`, `text` — same deterministic shape |

Channels are one-way by construction in our data: the child cannot post
(0 outbound of 6,922), cannot be addressed individually, and interaction
harms (grooming, coercion, bullying between participants) cannot
manifest. The analyzers see only channel-authored content.

**Broadcasts are NOT the same semantics [F].** The 4 `@broadcast` chats
are: `status@broadcast` ×2 (300 messages, **277 media, all inbound, 4
distinct senders** — these are WhatsApp Status updates from the child's
actual contacts, media-heavy and media-*retrievable*: 256 completed media
summaries) plus 2 negligible chats (2 messages). Status broadcasts are
contact-originated ephemeral content — semantically closer to private
conversations than to channels, cost $0.22/30d with 0 detections, and are
**excluded from any newsletter policy** per scope. Do not fold
`@broadcast` into a channel exclusion without a separate decision.

## A3. Newsletter-only policy comparison

Measured basis [E]: Dec 8–13 steady-state volumes (post judge-backlog,
gpt-6-luna era) with post-cache-live per-call costs (static-prefix caching
enabled in production 2026-12-12 12:00Z; per-call costs measured from
telemetry: newsletter Security $0.000258, newsletter Security judge
$0.000465, avg 2,608 prompt tokens with 1,577 cached). Monthly figures =
7 children, list price.

| Policy | Newsletter cost/month (7 children) | Saved vs A | Assessment |
|---|---|---|---|
| **A. Current Security monitoring** | ≈ $4.1 ($0.59/child) | — | Caught the one observed harm; 54% of all Security windows for ~4% of incidents |
| **B. No monitoring** | $0 | ≈ $4.1 (100% of newsletter cost; ~27% of post-cache Guard AI) | Deterministic, smallest; loses the observed harm class entirely |
| **C. Exposure-only, reduced frequency** | ≈ $1.7–2.4 (6 h/24 h quiet period) | ≈ $1.7–2.4 (42–59% of newsletter cost) | **Not viable as specified** — see below |

**Why C is not the smallest path [F/H — H now confirmed experimentally].** The Exposure analyzer is
group-framed ("You assess whether a WhatsApp GROUP conversation…"),
its categories are interaction harms, it has **zero newsletter/channel
cases in canonical Gold** (checked; 47 cases, none one-way), and it would
likely have missed the one real incident (A1). Making it work means a
new category/prompt contract — an AI-behavior change requiring the full
evaluation-engineering procedure (hypothesis, Gold cases, acceptance
criteria, judge re-evaluation) — a *larger* project than the exclusion,
with unproven recall on the exact harm class observed. If pursued later,
reduced-frequency modeling: 61 channels × current ~3.2 windows/chat/day →
~1.5 (6 h quiet) or 1 (24 h, the day-scoped floor) → the cost figures
above. Terminal channel media does not block analysis
(`guard_simple.py:58-68` — only pending/processing/failed defer), so no
deferral-loop risk.

**Experimental confirmation (same day, see
`tests/evaluation/guard/NEWSLETTER_EXPOSURE_EDD_2026-12-13.md`):** the full
EDD run routed the recovered incident conversation through the unmodified
production Exposure analyzer at candidate intervals 60/30/15/5 min (5 reps
each, byte-faithful reconstruction verified against the production judge
snapshot). Result: **false in 24/24 runs**, no category, no evidence;
root cause classified as a taxonomy gap (the model itself reasons "an
adults-only channel invitation is inappropriate content, not violence /
bullying / intimate-image sexual harm / coercion") — not representation,
context dilution, or stochasticity. No interval passed, so the synthetic
Gold and judge-validation phase was skipped per protocol.

**Security reduced-frequency follow-up (same day, see
`tests/evaluation/guard/NEWSLETTER_SECURITY_FREQUENCY_EDD_2026-12-13.md`):**
the recovered incident window was routed through the CURRENT production
Security analyzer (v8 binary contract, gpt-6-luna) at candidate intervals
60/30/15/5 min. All intervals share a byte-identical serialized input
(verified), so detection is interval-invariant: **2/10 repetitions
detected** (the historical Dec-10 catch was under the older v5 prompt).
Root observation: with zero child-authored messages in a channel, the
v8 analyzer's child attribution wobbles (target/participant/unknown) and
the decision follows — a pre-existing one-way-chat quality issue, not a
scheduling one. Scheduling safety held everywhere (100% coverage, 0
cap-bound windows at ≤29 msgs/hour, delay bounded at Q). 60-min
monitoring would save ≈ 38% of newsletter cost (≈ $235/mo @1k children)
but no interval met the 5/5 acceptance criterion — and reducing cadence
also reduces same-day re-evaluation draws (4→3), lowering cumulative catch
on unstable cases. Recommendation: keep the current cadence if newsletters
stay monitored; full exclusion remains the dominant deterministic option.

**Dedicated NewsletterAnalyzer PoC (same day, see
`tests/evaluation/guard/NEWSLETTER_ANALYZER_EDD_2026-12-13.md`):** a
minimal standalone analyzer judging only whether received channel
content warrants parental attention (no child attribution, no
interpersonal dynamics) was written with a pre-registered prompt and
acceptance criteria, then replayed against the same incident window and
a 19-case pre-labeled synthetic suite. **Incident: 10/10 detected with
correct evidence (vs Security 2/10, Exposure 0/24), $0.000137/call.**
Suite: 18/19 cases (94.7%), zero false positives, every passing case
5/5 stable; the one FN (drug-purchase link, 0/5) is a pre-registered
taxonomy-scope gap — the model itself names the cause — with a one-line
fix deliberately left for a follow-up run (no mid-EDD prompt tuning).
At a 60-minute interval the analyzer alone costs ≈ $72/mo @1k children
and ≈ $505/mo @7k (≈ 80% below current newsletter monitoring); a future
judge would dominate cost, so judge sampling is the key design decision
before integration.

**What B does NOT change [F]:** ordinary groups, LID/phone DMs, WFM
(non-guard users), `@broadcast`/status, ingestion/storage of channel
messages (they remain in `messages` unless the implementation chooses
otherwise — see A5), and the raw-envelope retention in
`waha_event_inbox`/connector inbox (indefinite — a pre-existing privacy
gap independent of monitoring policy).

## A4. Savings — steady state, cache-adjusted, no double counting

Method [E]: volumes from Dec 8–13 (excludes the Nov 30–Dec 1 judge
backlog entirely); unit costs measured from post-cache telemetry
(2026-12-12 12:00 → 12-13 03:18 UTC); newsletter link enrichments
(window-build path, `guard_conversation.py:322`) included in newsletter
cost, so removing analysis removes them too.

- Pre-cache newsletter cost ≈ $5.3/month (7 children); post-cache ≈
  **$4.1/month** (caching cut the newsletter Security call 23% — channels
  cache better than average because the static prefix dominates their
  small windows: 1,577/2,608 tokens cached vs 593/2,466 on other
  Security calls) [F].
- Post-cache Guard AI total ≈ $15.3/month for 7 children; **newsletters
  ≈ 27%** of it [E].
- **No double counting:** exclusion savings are computed at post-cache
  unit costs, i.e. they stack multiplicatively with the (already live)
  cache savings — combined newsletter elimination vs the pre-cache world
  ≈ 1 − (1 − cache effect) × (1 − newsletter share) ≈ 34% of pre-cache
  Guard AI.

| Scale | Guard AI baseline (post-cache) [E] | Policy B savings [E] |
|---|---|---|
| 7 children | ≈ $15/month | ≈ $4/month |
| 1,000 children | ≈ $2,200/month | ≈ **$590/month** |
| 7,000 children | ≈ $15,300/month | ≈ **$4,100/month** |

Non-cost benefits of B, quantified [F]: −54% of Security analysis windows
and −31% of judge jobs (queue/worker load), and channel content —
currently shipped to the AI provider for near-zero protective value —
stops being sent (relevant to the OpenAI data-sharing-tier compliance
note for a minors' product, `docs/operations/ai-costs.md`).

Caveats [E]: 27-hour post-cache measurement window (cold-start writes
included; Saturday traffic); window-rate variance between recent days
(126–223 newsletter Security calls/day); list-price exposure — pilot
invoices ≈ $0 under the incentivized tier.

## A5. Smallest deterministic implementation (proposal — NOT implemented)

**Signal:** `chat_id.endswith('@newsletter')` — deterministic on both
paths (A2). No classification model, no parent UI, no DB columns.

**Shape:** one guard-path condition in
`ChatIngestionService.ingest_message`, directly after the guard-enabled
determination (`chat_ingestion.py:148`), mirroring the existing
`excluded_chat_ids` precedent (`main.py:429-431`, the bot's own chat):

- When the child is Guard-monitored AND the flag is on AND the chat is
  `@newsletter`: return early (message not persisted, not enriched, not
  scheduled) — exactly the bot-chat treatment.
- WFM users' newsletters: untouched (separate `AnalysisTarget` path) —
  preserves WFM behavior by construction.
- Already-scheduled newsletter chats: no worker change needed — the
  schedule drains naturally on the next due analysis (one final analysis
  per chat, ≈ $0.05 one-time total) and never re-arms because ingestion
  no longer schedules. (A worker-side skip *without* draining would
  park chats at the head of `list_due` — the documented queue-starvation
  failure mode — so the ingestion gate is also the correct place.)
- **Feature flag:** one, e.g. `GUARD_NEWSLETTER_EXCLUSION_ENABLED`,
  default `false` = current behavior (repo policy: flags default off,
  zero behavior change). This is the only strictly required flag.
- Trade-off to decide explicitly: skipping persistence also removes
  newsletter volume from Ops Center daily stats and forecloses
  after-the-fact review of the excluded period (raw envelopes remain in
  the WAHA/connector inboxes regardless). The alternative — persist but
  don't schedule/enrich — needs a small change to the GUARD branch of
  `ingest_if_new` (which currently requires a schedule) and keeps
  storage unchanged.

**Privacy-policy checkpoint:** changing what is monitored changes the
monitoring promise; the privacy policy version / consent copy may need a
bump (`docs/architecture/guard.md` versioning procedure) — a
product/legal decision, not code.

## A6. Detection delay and missed-harm risk (Policy B)

- **Observed base rate [F]:** 1 newsletter incident in 30d across 7
  children (1 of 23 incidents; ~1 per 5,735 newsletter windows). That
  incident was judge-confirmed genuine (an adult-content channel
  invitation) — Policy B would have missed it. No parent-feedback signal
  exists either way.
- **Harmful media exposure [F]:** already structurally unmonitored — 99%
  of channel media has no download URL, so images/videos in channels are
  *not* assessed today either; the observed detection was text-based.
  Policy B removes text-based detection (channel names, captions, link
  text) — the only channel coverage that exists. It does not reduce
  media coverage that never was.
- **Interaction harms [F]:** grooming, coercion, bullying-between-
  participants cannot occur in channels (0 outbound of 6,922; sender =
  channel on 100%). The classes that DO occur (exposure to adult/harmful
  *content* via channels) are exactly what Policy B gives up.
- **Detection delay:** not applicable in the binary case (coverage
  removed, not delayed). Current newsletter latency is excellent
  (~5 min end-to-end, A1); any future reduced-frequency variant would
  trade that for up to the quiet-period bound — a decision for the
  general policy subsystem, not this one.
- **`@broadcast`/status:** unchanged (A2) — different semantics, contacts'
  statuses, media retrievable.

**Bottom line:** newsletters are 27% of post-cache Guard AI cost, 54% of
Security windows, structurally one-way, and produced 1 judge-confirmed
incident in 30d. "No monitoring" is the smallest deterministic,
highest-savings-per-complexity policy, at the cost of the one harm class
channels have demonstrated. If that trade is unacceptable, the
alternative is keeping newsletters monitored and taking savings
elsewhere — "Exposure-only" as currently contracted is not a middle
path: it would likely miss the observed harm while still paying most of
the analyzer cost.

## A7. Evidence classification for the addendum

- **[F]:** A1 incident record, judge verdict, notification delivery,
  absence of parent feedback; A2 all structural measurements; A3
  group-only Exposure gate, Gold containing no channel cases; A4
  measured per-call costs and token/cached profiles; A5 code anchors
  (`chat_ingestion.py:148`, `main.py:429-431`, `postgres_chat.py`
  GUARD-branch schedule requirement); A6 media-unavailability share and
  latency measurements.
- **[E]:** all monthly/scaling projections (A3 table, A4 table), window
  rates, savings shares.
- **[H]:** "the current Exposure analyzer would not have flagged the
  incident" (reasoned from the prompt contract — not tested, no AI
  calls); the un-run exposure-on-newsletter policy behaviors.
- **[U]:** long-run incident base rate per category; parent acceptance
  of dropping channel coverage; Render-side env overrides for quiet
  period / judge rates.
