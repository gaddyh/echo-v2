# Operations Center & Admin Dashboards — Operations

Read this document when working on: the Ops Center service, Guard admin
dashboards (Operations Center, Guard Overview), Guard health dashboard, ops
digests, judge-agreement matrices, or when performing production
operational investigations through these surfaces. For AI-cost metric
semantics, see `docs/operations/ai-costs.md`.
dashboard, Guard health dashboard, ops digests, judge-agreement matrices,
or when performing production operational investigations through these
surfaces. For AI-cost metric semantics, see
`docs/operations/ai-costs.md`.

## Guard Overview (product dashboard)

- `GuardOverviewService` (`services/guard_overview_service.py`) is a
  read-only, section-isolated product snapshot (grouped SELECTs, ~15 s
  cache) exposed at `GET /api/debug/guard/admin/overview?period=today|24h|7d|30d|all`
  (API default when no period is passed: `all` = retained data) and rendered by
  `GET /debug/guard/overview` (same admin `wls` auth as
  the Operations Center). One reporting-period selector on the page
  (24h / 7d / 30d / all-time, last-24-hours default) drives every
  period-dependent metric; current-state metrics (monitored children,
  operational health) are labeled separately. The one exception is
  "How accurate are we?": its PPI estimates are population-bound, not
  news-bound, so that section has its own estimation-period selector
  (default: since the 50-message bounded-window architecture cutover —
  the representative review queue's population; 24h / 7d / 30d narrow
  it, always respecting that cutover) and ignores the dashboard
  selector. It answers five product questions — what Guard discovered,
  where its decisions may be wrong, how accurate it is, what it
  learned from feedback (the centralized learning and feedback center,
  including parent-perceived usefulness), how efficiently it operates —
  while infrastructure diagnostics stay in the Operations Center.
- The consolidated category table is sorted client-side on the page:
  default Security count descending (tie-breakers Exposure count,
  Newsletter count, then alphabetical category name); clicking the
  Security/Exposure/Newsletter/Total headers re-sorts and clicking the
  same header again toggles the direction (subtle arrow + `aria-sort`
  indicator on the active column). The selected sort survives period
  changes and refreshes; `Unclassified` stays pinned immediately above
  the fixed Total row; sorting never changes counts, category mappings,
  totals or drill-down behavior.
- Sections (`available`-isolated like the ops snapshot): `incidents`
  (unique incident records — `alerted_incidents` rows, never positive
  assessments — with FIXED windows Today (UTC calendar day) / rolling 7d
  / rolling 30d / cumulative retained rows, plus per-analyzer breakdown,
  recurrences, escalations and open counts), `categories` (the
  consolidated incident-category table: unique incident records grouped
  by analyzer and the persisted `category` recorded at creation,
  presented on rows derived from the analyzer contracts —
  `incident_category_row_models()` validates that every contract
  category is presented exactly once and fails the section loudly on
  unmapped values, so row and column totals always reconcile with the
  incident population; `Other` (an analyzer judgment) stays distinct
  from `Unclassified` (historical null categories), and compatible
  categories share a row only with the original preserved in
  drill-down), `assessments` (assessment-level YES decisions and
  structured Exposure categories, kept visually separate from incident
  counts), `feedback` (parent helpful/not_helpful ratings, the helpful
  share of submitted ratings, and a cohort response rate over
  feedback-enabled provider-accepted sends), `latency`
  (incident creation → first provider-accepted notification, p50/p95),
  and `monitoring` (current-state connected users out of total Guard
  users — see below).
- **Connected users** (hero KPI + the efficiency section's "Current
  monitoring health"): Guard users are the monitored children — users
  with an ACTIVE `guardian_child_links` row — so the system
  owner/admin account (a guardian, never a child) and
  Waiting-For-Me-only users (connected accounts with no guardian
  link) are excluded from BOTH the numerator and the denominator.
  Connected = at least one `whatsapp_connections` row with persisted
  session status `connected` (the same source of truth as the
  Operations Center connection summary). Current state, independent of
  the selected reporting period; a shortfall renders warn/bad-styled
  with the not-connected count in the sub-label.
- **Incident records vs policy outcomes** (cognitive mode — different
  populations, need not match): the hero's "Incident records detected"
  counts `alerted_incidents` rows from EVERY alert stream (security,
  exposure, newsletter), while "Policy outcomes · frozen deterministic
  policy" counts the Cognitive Analyzer's private/group conversation
  batch markers only. Newsletter channel incidents (the Newsletter
  analyzer is a separate decision stream in every mode) have no
  cognitive policy batch, so e.g. "3 incident records / 1 policy
  alert" is legitimate. Note also that an incident's `created_at` is
  its last-evidence message timestamp (not detection wall-clock time),
  which can predate the analysis that created it.
- **Technical failures** (Cognitive Analysis Summary): unresolved
  LOGICAL OPERATIONS — child + chat analysis batches grouped by their
  ledger `logical_ref` (`guard_cognitive:{child}:{chat}`) — never
  individual failed attempts. Resolution is VERIFIED against the
  durable per-message checkpoint (`messages.guard_processed_at`), never
  inferred from a later successful ledger marker: a failed batch
  commits nothing, so its pending messages stayed pending, and they
  are only marked processed inside a committed analysis (the
  never-processed-without-analysis integrity contract). A failed
  attempt at time T is resolved iff every message of that chat ingested
  before T (`messages.created_at <= T`) is now marked processed — a
  success marker without a commit (the analyzer records its marker
  before the worker commits) or a later successful batch that did not
  cover those messages never resolves it; messages ingested after T
  are a different backlog and never block resolution. An unresolved
  operation is `pending` while `guard_chat_state.next_analysis_at`
  still schedules its analysis and `terminal` when nothing schedules
  its reprocessing. The primary metric counts terminal failures;
  pending retries render as a separate chip; attempt-level history
  (including the Operations Center's unresolved / partial alert /
  invalid draft attempt chips) stays in the Operations Center only —
  the Overview renders no attempt counts. Reconciliation: failed
  attempts attributed by the per-operation query must equal the
  batch-marker failure count, else the section fails loudly.
- Drill-down: `GET /api/debug/guard/admin/overview/incidents?alert_type=
  &status=open|closed&category=&category_group=&window=today|24h|7d|30d|all&limit=`
  lists incident records (Incident Tracker records — not necessarily
  globally unique real-world events; security and exposure streams are
  independent), cursor-paginated by the `(created_at, id)` keyset
  (`before_created_at` + `before_id`, both or neither — the
  judge-evaluations convention) so cumulative counts beyond one page
  stay inspectable. The hero's "Incident records detected" count is
  itself a drill-down (the selected period, no filters — its
  `total_matching` equals the hero count by construction). `category`
  filters by the original analyzer category (`unclassified` = null);
  `category_group` filters by a presentation row and expands to that
  row's per-analyzer original
  categories, so drill-downs always preserve the analyzer and original
  category behind a presented count. Stale responses from a superseded
  reporting period are discarded client-side, never mixed.
- Technical-failure drill-down: `GET /api/debug/guard/admin/overview/
  technical-failures?status=terminal|pending&window=today|24h|7d|30d|all&limit=`
  lists the unresolved logical operations behind the Cognitive Analysis
  Summary's Technical failures / Pending retries chips (one row per
  child + chat operation with its status, failed attempts in window,
  last failure code and scheduled retry), cursor-paginated by the
  `(last_failed_at, logical_ref)` keyset (`before_last_failed_at` +
  `before_ref`, both or neither). Both chips and the endpoint derive
  from the same classification query — resolution verified against the
  per-message processing checkpoint — so the count always equals the
  records listed after clicking; resolved operations never appear.
- **Incident detail drill-down**: every incident row in the incident
  browser is clickable and opens a detail panel with the stored
  conversation messages of the reviewed assessment's analysis window
  (chronological, sender names + timestamps, evidence rows
  highlighted), the analyzer reasoning and detected harms (cognitive
  harms carry severity and likelihood; situation identity/reality/mode
  labels), the escalation history (the recurrence chain and
  notification versions), the parent notification(s) with their
  rendered template copy and delivery status, and the operator review
  state per assessment. Closing the panel keeps the incident list and
  the selected reporting period intact.
- **Operator incident reviews** (`guard_incident_reviews`, append-only
  events — latest per (incident, assessment) is the current review,
  every edit appends so the history is preserved): a review form
  inside the incident detail panel collects the overall verdict
  (correct alert / false positive / correct alert, but needs
  improvement) plus independent structured corrections — harm
  category, severity, likelihood, child identity/role, expected
  policy decision, expected evidence selection, situation
  understanding — and free-text feedback. The overall verdict, the
  expected policy decision and the structured ground truth must be
  mutually consistent (a contradiction is a 422). Each review links to
  the incident, the reviewed assessment (explicit — an incident may
  carry several), the reviewer and timestamp, the analyzer
  model/version and prompt version, and a conversation snapshot built
  from the reviewed assessment's EXACT analyzer input — its
  `input_message_ids` in the assessment's own order with its own
  `evidence_message_ids` (never the combined incident time range);
  missing input messages are detected explicitly and refuse the
  submission rather than pinning an unfaithful snapshot. Upstream
  identities are preserved verbatim (NO local pseudonymization — that
  is a separate project): message IDs, per-message `sender_id`
  (distinct participants with identical display names stay distinct;
  identity is never inferred from display names), the display name as
  provided, the message direction (outbound = the monitored child,
  the authoritative device identity) and the authoritative
  `monitored_child` block. The review insert and the regression-
  candidate reconciliation (including durable supersession) commit
  in ONE transaction — the representative-review pattern. No judge
  evaluation is required — Cognitive batches run without judges.
  Reviews are targeted investigations: they NEVER enter
  representative sampling, PPI or analyzer–judge agreement, and
  parent usefulness feedback (`guard_parent_feedback`) stays a
  separate stream. Retention: reviews live exactly as long as their
  incident (the incident FK cascade; child-account removal deletes
  incidents explicitly through the removal script) and their
  reviewer's account (the reviewer FK cascade); there is no TTL, and
  approved candidate case snapshots persist under the existing
  decisions-table retention matrix.
- **Incident-review regression candidates**: the shared regression
  candidate lifecycle derives an `incident_review`-source candidate
  from every review (correct AND incorrect alerts are both eligible;
  the incident alert implies the analyzer decision, there is no judge
  decision) — the same approval, rejection, deduplication,
  identity-conflict semantics and manual Gold export workflow as the
  investigation and representative sources, gated by
  `GUARD_REGRESSION_CANDIDATES_ENABLED`. A review of a COGNITIVE
  assessment derives a `cognitive` candidate instead (the three-valued
  situation decision plus the review's structured corrections as stage
  expectations — never reduced to a binary Security label; migration
  `0088` widened the decisions-table guard-type CHECK). Approval
  re-verification in the export reads the latest incident review for
  the fragment's (incident, assessment). The canonical Gold dataset is
  never modified automatically.
- **"What did we learn from feedback?" (cognitive modes — the
  centralized learning and feedback center)**: three subsections plus
  the existing regression-candidate workflow. *Human Reviews* counts
  deduplicated review units (situation-level Cognitive Judge human
  reviews and operator incident reviews — the latest review per unit;
  an incident review is its own unit because incidents persist no
  situation key) with HUMAN-confirmed classifications (correct / false
  positive / false negative / insufficient information — resolved like
  the candidate ground truth, never judge opinions, never parent
  usefulness), Pending/Approved Gold-candidate counts (the candidates
  API summary — one source), and situations with intermediate-stage
  corrections. *Learning by cognitive stage* counts human-confirmed
  corrections per stage (identity, reality, communication mode, harm
  identification, severity, likelihood, evidence selection, final
  decision) — judge-suggested corrections stay in the investigation
  panels. *Parent Feedback* carries the parent feedback metrics moved
  out of "Are we helping parents?" (helpful and not-helpful counts —
  clickable, the helpful share of submitted ratings, the cohort
  response rate). Every count is clickable and the drill-down matches
  it exactly: `GET /api/debug/guard/admin/overview/human-feedback`
  (classification / stage / source / window filters, cursor-paginated)
  and `GET /api/debug/guard/admin/overview/parent-feedback` (rating
  filter). The human-feedback rows open the existing investigation
  panels (situation rows → the shared Cognitive Judge panel; incident
  rows → the incident detail panel). Parent feedback records open the
  incident detail panel — the conversation with highlighted evidence,
  the analyzer reasoning, the actual notification, the Cognitive Judge
  evaluation of the incident's situations and the operator review form
  (submitting and editing detailed operator feedback from there
  appends to the preserved review history). Historical
  Security/Exposure/Universal feedback stays accessible through the
  regression-candidates filters, never mixed into the learning
  population; nothing in the section enters the representative
  sampling frame or the PPI estimates.
- The page composes existing APIs rather than duplicating them:
  notification delivery, AI costs and health gauges come from the
  Operations Center snapshot API (which additionally accepts the
  `today` and `all` periods, matching the judge-service period
  vocabulary), agreement matrices from `/judge-agreement`, and
  representative-review stats from `/review-samples`. Missing metrics
  (production precision/recall until PPI lands, device delivery/reads)
  render explicit unavailable states, never fabricated zeros.
- The agreement matrices, evaluations drill-down and investigation panel
  are ONE shared implementation (`app/guard_agreement_components.py`:
  `GUARD_AGREEMENT_CSS`/`GUARD_AGREEMENT_JS` with the same element ids and
  API endpoints) embedded by both the Operations Center dashboard and the
  Guard Overview page — never fork it per page.
- The shared investigation panel's human-validation area includes an
  explicit ground-truth editor: required for "Both incorrect" (a 422
  response re-opens the form with the reason), and an optional
  authoritative correction for the other verdicts — recorded on the review
  event itself (the only correction path). Submissions return the
  synchronous regression-candidate outcome (status, ground truth, reason),
  rendered in the panel and, on Guard Overview, followed by a refresh of
  the "Feedback & Regression Candidates" section (candidate management
  lives on Guard Overview only; see
  `docs/architecture/guard.md` → "Guard investigation feedback loop").


## Operations Center

- `OpsCenterService` (`services/ops_center_service.py`) builds a
  read-only snapshot (grouped SELECTs only, no writes; cached ~15 s)
  exposed at `GET /api/debug/guard/admin?period=...&provider=...&worker_id=...&user_id=...`
  and rendered by the admin dashboard page at `GET /debug/guard/admin`.
  Supported periods: `15m`, `1h`, `24h` (default), `7d`, `30d` (rolling),
  `today` (UTC calendar day) and `all` (retained data) — the latter two
  are accepted for the Guard Overview page; the Operations Center UI
  offers only the rolling periods.
- The admin dashboard page groups its diagnostics into four in-page tabs —
  System Health, AI Quality, Costs & Performance, Errors & Incidents —
  below the global summary band and "Attention required" panel. Legacy
  in-page anchors (`#ai-history`, `#guard-judges`, …) still resolve and
  activate their tab; tab activation never rewrites the URL. Panel
  contents, data fetching, and review workflows are unchanged by the
  grouping.
- Snapshot sections (each isolated — a failing section returns
  `{"available": false, "error": ...}`): `providers`,
  `waha_infrastructure`, `waha_delivery`, `users`, `ingestion`,
  `media`, `guard_analysis`, `newsletter_v2`, `notifications`,
  `management`, `ai_costs`, plus a derived `overview`.
- **Connection health / monitoring health** (System Health — Users
  table, the `monitoring_health` column): the PRIMARY source is the
  socket/session status Echo already receives (WAHA: the agent-reported
  session lifecycle state mirrored onto `whatsapp_connections`, with
  the durable `last_working_at` verified-working stamp; Baileys: the
  connector's connection-state events) — no new monitoring mechanism.
  A non-connected session/socket state (or a blocked/suspended/
  degraded connection) is a CONFIRMED failure with the existing
  classifications preserved: self-recoverable reconnect
  (`provisioning`/`connecting`), re-pairing required
  (`pairing_required`), upgrade required (the WAHA session-failure
  categories, separate section) and other failures. A `connected`
  status corroborated by ANY positive liveness signal — message
  activity within the freshness window (`CONNECTION_ACTIVITY_
  FRESHNESS_SECONDS`, default 24h), a recent status change, or a
  recent verified-working stamp — is healthy (`Monitoring`).
  The socket status is EVENT-DRIVEN, not periodically verified: with
  no corroborating signal the freshness is UNKNOWN — the distinct
  `connection_unverified` state ("Unverified socket"), never marked
  unhealthy and never conflated with a confirmed failure. In the
  Attention Required panel that state raises a separate yellow
  WARNING (user, provider and connection status in the message,
  clickable to the user drawer, both providers) — never a red error.
  Absence of status changes or messages is never evidence of a
  failure (the 2026-12-26 incident: all four production connections
  were flagged "Stale status" while healthy and delivering; one
  silently-dead Baileys connection surfaced as
  `connection_unverified` instead).
  Worker health, session health, delivery health and ingestion health
  remain separate dimensions (separate columns and sections, never
  merged into the connection classification). The user detail panel
  distinguishes the last status CHANGE from the last VERIFIED
  connection state (socket status, verified-working stamp, recent
  activity).
- **Attention Required — confirmed connection failures** (the
  `OpsHealthRules` connection-health rule): every ACTIVE, confirmed
  socket failure raises a red (critical) issue per affected user,
  reusing the existing lifecycle evidence and durable records — no
  new monitoring mechanism. The evaluation reads the connection's
  own persisted status and (WAHA) session socket status, INDEPENDENT
  of worker and ingestion health — dimensions that classify ahead of
  the connection in the users-table `monitoring_health` and would
  otherwise mask a confirmed failure (a blocked connection on a
  worker-offline user still raises). `blocked`/`suspended`/`degraded`
  and a non-connected session state while the connection says
  connected are confirmed failures; `pairing_required` is a
  RE-PAIRING failure only on a connection that was established
  before (WAHA: the session's durable `last_working_at` stamp — the
  same `ever_connected` evidence the lifecycle classification uses;
  Baileys: `last_authenticated_at`, the evidence the auth-loss
  notification uses) — initial pairing on a never-authenticated
  connection is onboarding, a separate yellow `initial_pairing`
  warning, never a failure. WAHA rows are enriched with their active
  `waha_session_failures` record (failure reason, downtime since
  occurrence, category-based required action: upgrade required /
  re-pairing required / investigate), and an active record whose user
  row did not raise a confirmed failure still raises on its own
  (unassigned sessions have no user row). Self-recoverable
  RECONNECTIONS of established connections escalate only when they
  exceed the existing recovery threshold
  (`WAHA_CONNECTING_STALE_SECONDS`, shared by both providers): WAHA
  through the stale connecting-sessions mechanism, Baileys through
  the connector's reconnect status age — within budget, or during
  initial onboarding, a connecting/provisioning connection never
  alerts. A stalled reconnect never double-alerts with an active
  failure record for the same session (the record's error already
  carries that failure and its downtime). Every message shows the
  affected user, provider, failure reason, downtime and required
  action. All of it is derived from the live snapshot on every read
  — nothing is persisted — so errors clear automatically upon
  verified recovery (a WORKING observation for WAHA records, a
  status transition for the rest); connection lifecycle and
  notification logic are unchanged. One alert per failure, never
  two: the former fleet-level `waha_upgrade_required` count rule and
  the client-side users-awaiting-pairing row were removed in favor
  of these per-user errors.
- **WAHA worker health** (System Health — "WAHA infrastructure"
  panel): workers are presented with distinct states — `healthy`
  (fresh heartbeat + worker-dimension health ok), `degraded` (fresh
  heartbeat, health != ok), `offline` (stale heartbeat — availability
  is heartbeat freshness only, so an agent whose batches Echo rejects
  is never offline) and `starting`; per-user views add `unassigned`
  (manually linked session without a `waha_sessions` assignment row)
  and `unknown_worker` (assignment references a worker missing from
  the registry). On agents >= 1.1 the reported `health` field is the
  worker dimension only (process + local WAHA API + session storage,
  never Echo batch POST outcomes). Resource telemetry stays optional
  (missing = N/A, unknown — never an issue by itself).
- **WAHA delivery health** (System Health — "WAHA delivery health"
  panel, section `waha_delivery`, agent 1.1 + migration `0097`): an
  INDEPENDENT dimension from worker health, connection health and
  Echo-side inbox processing. Per session and per worker fleet: pending
  messages, oldest pending age, parked (terminally failed) messages,
  last successful delivery, consecutive failed delivery cycles and
  failure classes. Echo-side classification distinguishes `terminal`
  (parked messages — the agent will not retry them; operator
  intervention), `retrying` (temporary retries in progress), `degraded`
  (the worker cannot read the session's local storage), `recovered`
  (historical retries that got through since agent start —
  informational, NEVER an active problem) and `unknown` (no telemetry —
  pre-1.1 agents or a session its worker does not report — never
  assumed healthy or zero). Sessions that exist on a worker without an
  Echo assignment row are listed as `unassigned` (the manually linked
  case); a user's delivery row is located by assignment, or across
  workers by session name for manually linked sessions. Message
  inactivity is not a delivery failure — idle sessions are healthy.
  Health rules raise `agent_delivery_parked` (critical, user/session
  scoped), `agent_delivery_retrying` and `agent_delivery_scan_error`
  (warnings) — never for recovered, idle or unknown states.
- **WAHA edit outcomes** (System Health — the "Edit outcomes (window)"
  table in the Message ingestion and processing panel, data from the
  `ingestion` section's `waha_inbox` block): windowed per-outcome
  totals for edit processing (`edit_outcomes`) plus the
  retry-exhaustion count (`edit_retry_exhausted`). `applied`/`stale`
  are normal outcomes; every `edit_*` diagnostic code is an edit that
  can never be applied to a target: `edit_encrypted` rows are
  UNRESOLVED EVIDENCE (the replacement content is end-to-end
  encrypted — whether the provider can ever supply it is under
  investigation in the WAHA/GOWS lab), never successfully processed
  messages; `edit_unresolved` (absent content is not proof of
  intentional removal), `edit_unsupported` (non-text replacement
  formats) and `edit_missing_target` complete with diagnostics.
  `edit_retry_exhausted` counts edits whose target original never
  arrived after the full attempt budget.
- **WAHA session failures** (System Health — inside the "WAHA
  infrastructure" panel; data from `waha_session_failures`, written only
  while `WAHA_FAILURE_CLASSIFICATION_ENABLED` is on): active classified
  WhatsApp session failures with the original whatsmeow event name,
  reason code, ban expiry, sanitized server message, the observing
  worker + its agent version, downtime so far, and the required action
  per canonical category (repair_required → parent must re-pair;
  upgrade_required → upgrade the deployment; other_failure →
  investigate). Active records are user-attributed through the durable
  `waha_sessions` assignment (`user_id` + `display_name`; an unassigned
  session stays unattributed — never guessed), which is what lets the
  Attention Required connection-health rule name the affected user.
  Recovered failures inside the reporting window show the
  full downtime duration (`recovered_at` − `occurred_at`) and are
  strictly `resolution='recovered'` — a WORKING observation, the only
  thing that establishes actual recovery. Superseded records (a newer
  failure continued the downtime under a new record) are listed
  separately and never counted as recoveries. Active failures and
  recovered historical interruptions are visually distinct.
  SELF_RECOVERABLE interruptions never appear here (whatsmeow
  auto-reconnects through EOF / resets / stream 503 without a FAILED
  status); they surface in the same panel's **connecting sessions**
  list, where a session connecting longer than
  `WAHA_CONNECTING_STALE_SECONDS` (default 600) is flagged stale — the
  escalation path for self-recovery that exceeds the threshold (a
  stale connecting session of an ESTABLISHED connection also raises
  the red `connecting_stale` Attention Required error — a
  reconnection, never initial onboarding; connecting entries carry
  the same user attribution plus the `established` flag). The
  unified Errors & Incidents view also carries session failures as
  `waha_session` rows (`failure_<category>` categories, `active` /
  `recovered` states).
- Auth: admin `wls` session cookie — token exchange at
  `GET /q/guard/operations/{token}`, resolved via
  `WaitingListTokenService.resolve_session`, gated by
  `GUARD_OPERATIONS_ADMIN_USER_IDS` (CSV of admin user UUIDs).
- Parent notification delivery (admin dashboard panel + overview band +
  per-user "Notifications sent" + user-detail "Notifications 7d"): Guard
  parent notifications are `scheduled_actions` rows with payload kind
  `guard_parent_attention` (Security) or `guard_exposure_alert` (Exposure),
  scheduled by the Incident Tracker and executed by the scheduler. "Sent" =
  the action succeeded with a provider message id recorded (WhatsApp
  Business API acceptance); "skipped" = succeeded without a provider send
  (e.g. an expired send window); failed/cancelled/indeterminate keep their
  own labels; pending/in_progress count as scheduled. Feedback
  acknowledgments (`guard_parent_feedback_thank_you`) and other bot sends
  are excluded from notification metrics but remain visible under
  "Scheduled send actions" (all bot/WhatsApp sends). No device delivery or
  read receipts are captured anywhere in Echo. The legacy evidence-diff
  delivery-outcome tables and the legacy alert funnel
  (`guard_alerts`/`guard_alert_evaluations`) are no longer read by Ops
  Center; failed notification sends surface through the scheduler error
  source (`action_failed:send_bot_message`).
- `ai_costs` exposes `cache_metrics` (per operation/provider/model/
  price_version over the selected period — default 24h): token/request
  cache hit rates over telemetry-reported calls only,
  `telemetry_coverage`, uncached input tokens, cost without caching,
  estimated savings, and latency. `cache_elapsed_components` preserves
  the same metrics per elapsed-time bucket × component × provider ×
  model × price_version (with latency); `cache_elapsed_buckets` is the
  token-weighted aggregate per bucket (<1m, 1–5m, 5–15m, 15–30m,
  30–60m, >60m since the previous invocation). The elapsed partition key
  is `child_user_id + coalesce(cache_group, logical_ref) + operation +
  provider + model`.
- Savings compare only cache-eligible events (`measured_usage_priced` +
  cache telemetry) recorded under the current `price_version` —
  historical rate cards show N/A rather than mixing eras. All costs are
  list-price estimates, not provider invoices. Rendered as "Prompt cache
  efficiency" in the Guard admin dashboard. Missing telemetry renders
  N/A, never a zero hit rate.
- The `guard_analysis` section reports the Newsletter analyzer alongside
  Security/Exposure (committed volume, decision distribution, model
  versions, analysis delay percentiles, daily decision trends with the
  `'newsletter'` analyzer label); notification metrics include the
  `guard_newsletter_alert` kind.
- The `newsletter_v2` section (Newsletter Guard V2 — see
  `docs/architecture/guard.md`; rows exist only while
  `GUARD_NEWSLETTER_ANALYZER_V2_ENABLED` is on) reports per-window
  dimensions for the per-post analyzer: link-inspection outcomes
  (completed / retryable / terminal, from the `newsletter.link.inspection`
  pipeline events — never URLs), the shared-cache hit rate
  (eligibility-screened public links only), link latency p50/p95,
  terminal link error codes, per-post operational states
  (`fully_assessed` / `partially_assessed` / `awaiting_evidence` /
  `terminally_unavailable` / `semantically_unresolved`) with
  retry-due counts, post recovery after retry, window decision stats
  (positive windows, end-to-end latency) and analyzer usage from the
  AI usage ledger (operation `guard_newsletter_v2` plus `media_image`
  link image inspections: calls, tokens, estimated cost per model).
  Post states are cumulative; link/usage metrics are period-scoped.
  The Overview also shows semantic decisions, categories, post-level severity
  and evidence status from latest retained assessments updated in the selected
  period (per monitored-child post). Only fully or partially assessed posts with
  a recorded decision count as positive/negative analyzer decisions, not
  delivered notifications; other states are unresolved.
  Category counts may overlap; missing labels are unknown. No raw content
  or reasoning is read by these aggregates.
- Cognitive Analyzer modes (`GUARD_ANALYSIS_MODE=cognitive_shadow` /
  `cognitive`, default off — see `docs/architecture/guard.md`): the pinned
  `guardmyteen_ai` runtime records a **two-tier ledger** — one billable
  `guard_cognitive_stage` row per actual model call (stage, actual
  model, tokens, duration, outcome, cost, `parent_invocation_id`,
  execution mode, channel) persisted as each call completes, plus one
  non-billable `guard_cognitive` batch marker per analyzed window
  (`ledger_role='batch_marker'` — decision, runtime status, calls by
  stage, end-to-end latency; no cost, no token columns; batch totals in
  `usage_details`). Historical pre-change marker rows keep their recorded
  costs — no batch is ever counted in both eras. `guard.analysis.completed`
  events carry `analyzer=cognitive` plus `cognitive_*` metadata (or
  `cognitive_shadow_*` in shadow mode, where the Universal analyzer stays
  authoritative and no additional notifications are generated).
  Contentless batches (empty or whitespace-only text, unsupported
  events with no text) are handled without any analyzer call and are
  NEVER recorded as assessments or no_alert decisions: they commit the
  distinct `skipped_no_analyzable_content` outcome, and the Guard
  section reports their windowed totals (batches and messages) from
  `guard.analysis.skipped` events — aggregate counts only, never
  message content. Genuine technical failures remain visible and
  retried as before.
  Valid-but-unresolved `requires_review` outcomes persist as
  operational-null assessments with the existing `semantic_uncertainty`
  diagnostics marker — they surface in the Guard analysis section's
  `parent_should_know_semantic_uncertain` null bucket (never as
  negatives), with no notification and no automatic retry of the same
  batch. Cognitive-mode batches are not enrolled for the legacy judges,
  so they never appear in binary judge agreement matrices or judge-based
  PPI estimates — judge agreement is not cognitive accuracy. The
  situation-level Cognitive Judge (`GUARD_COGNITIVE_JUDGE_ENABLED`,
  default off) judges every completed situation asynchronously through
  the shared judge outbox and is rendered on the Guard Overview in
  cognitive modes: a 3×3 situation-level agreement matrix
  (alert/no_alert/review) with clickable cells and per-stage agreement
  drill-downs (`/cognitive-judge-agreement`,
  `/judge-evaluations?guard_type=cognitive`), an investigation panel
  (the situation's conversation, analyzer intermediate decisions,
  per-stage judge feedback with expected corrections, final decisions
  and human-feedback controls with `alert/no_alert/review` ground
  truth), and judge coverage against ALL completed situations (judged
  / completed, with never-enrolled counts for enrollment failures and
  sampling). Persisted judgments count in the matrix regardless of
  their LangSmith delivery state; technical failures and pending jobs
  are reported separately, never as disagreement. Known
  telemetry limitations: per-call cached tokens are unavailable at the
  provider interface (NULL, rendered N/A — never zero); retries are not
  countable (no stable batch identity is persisted and normal
  subsequent-message batches in the same chat are not retries — failed
  batches, which the worker's fixed backoff re-attempts, are the
  retryable signal); in-flight calls cancelled by the batch deadline
  are recorded as attempts with unknown usage and no fabricated cost.
  Non-billable batch markers are excluded from provider-call counts,
  unknown-cost counts, provider latency metrics and the monthly
  projection eligibility; historical priced marker rows keep their
  aggregate treatment.
- **Cognitive Analyzer dashboards** (cognitive is the active analyzer for
  private/group conversations — the default presentation follows the
  process's active mode via `ai_runtime_config.active_mode`; no
  analyzer-selection controls; historical Security/Exposure/Universal
  reporting is preserved wherever the process runs those modes):
  - *System Health — "Cognitive Analyzer — Performance"* (first panel of
    the tab): the primary presentation, consolidating the former runtime /
    outcomes / breakdown panels. KPI cards — analyzed batches (batch
    markers), calls per batch (mean), end-to-end latency labeled **P50
    (median) / P95** (the marker duration; never labeled "average"), total
    cost (sum of the per-call ledger) and technical failure rate
    (failed ÷ batches, colored to mirror the health rule). The ten stages
    render in execution order as horizontal bars grouped by pipeline
    phase — Perceive (Situation Discovery, Latest Mapping, Previous
    Mapping), Understand (Identity, Reality, Communication Mode), Reason
    (Harm Identification, Severity, Likelihood), Act (Parent Message) —
    a presentation grouping only. A metric switcher re-renders the chart
    as call count, estimated cost, average latency, P95 latency or error
    rate (errors ÷ calls; per-stage × model rows are aggregated with
    call-weighted means and slowest-model P95). Policy outcomes render
    with distinct colors — alert (red) / no alert (green) / requires
    review (amber, presented exactly ONCE: batches whose frozen policy
    decision is review or whose status is requires_review — the same
    semantic-uncertainty population) — with technical failures
    (unresolved / partial alert / invalid draft, slate) in a clearly
    separate group. Detail stays available in collapsibles: runtime
    configuration + per-stage frozen prompt hashes + manifest sha256 +
    scheduling, the full per-stage table, cost distribution (models,
    channels, daily trend) and technical-failure detail (outcome rows,
    failure codes, failed stage calls).
  - *Cognitive-mode presentation*: the legacy Security/Exposure analyzer
    cards and their decision-trend rows, the Guard pipeline funnel and the
    Security/Exposure judge cards + agreement matrices are hidden
    (`ai-funnel`, `judge-security-col`, `judge-exposure-col`); the
    Newsletter and Waiting-For-Me analyzers, the Newsletter judge and its
    agreement matrix (the shared component's guard list is set to
    newsletter via `setAgreementGuards` — one shared implementation, never
    forked), the representative review panel and the general AI cost
    panels (historical data) keep rendering. Legacy/universal modes
    restore the full legacy presentation.
  - *Guard Overview (cognitive mode)*: "What have we discovered?" opens
    with a **Cognitive Analysis Summary** that keeps three counting
    units explicit and numerically reconciled — analysis level (total
    batches = successful + technical failures, from the batch
    markers), situation level (total extracted situations = with
    harms + without harms + unknown; situations counted from the
    markers' per-situation identity calls — situations inside
    technically-failed attempts report as unknown, never "without
    harms", because their analysis never completed; a later successful
    batch in the same chat may have re-analyzed a failed attempt's
    pending messages) and harm level (total detected harms = complete
    + incomplete severity/likelihood assessments). The analysis level's
    failure chips count unresolved LOGICAL OPERATIONS (child + chat
    batches), never attempts: Technical failures · unresolved terminal
    (the primary metric) and Pending retries · retry scheduled are
    separate clickable chips drilling into the technical-failure
    browser (a failure is resolved only when every message ingested
    before it was covered by committed analyses — verified against the
    per-message checkpoint, never a success marker; attempt-level
    history stays in the Operations Center). Below it: colored
    policy-outcome chips (requires review rendered exactly once, no
    attempt-level failure chips — those stay in the Operations Center
    panel). All analysis, situation, harm and policy chips are clickable via
    the admin-only, read-only cognitive-metric endpoint. Drill-downs
    group situations by their attempt or persisted analysis window and
    list correlated harms individually. The historic unknown count is
    extracted minus persisted situations; failed attempt markers provide
    diagnostic evidence (including recovered attempts), not an invented
    one-to-one linkage. Any evidence/count difference is displayed explicitly.
    Where an exact retained judge evaluation or linked incident exists,
    the drill-down opens the existing human feedback investigation and
    regression-candidate workflow. Missing snapshots never produce fabricated
    reviews or Gold candidates.
    Below these chips is the severity × likelihood heatmap (color intensity
    tracks the count; the matrix, the severity distribution and the
    likelihood distribution all sum to the harm total), followed by compact
    horizontal bar charts for the severity, likelihood, identity
    (event-role / conversation-role), reality and communication-mode
    distributions (every supported label renders, including zero
    counts; each chart's header states its counting unit and total). A
    harm's missing assessment side renders as an explicit **unknown**
    bucket — never silently dropped and always distinct from the
    analyzer's explicit `uncertain` label (semantic uncertainty).
    Persisted severity/likelihood records are correlated by harm
    identifier within each batch, and a split severity-only/
    likelihood-only pair merges into ONE harm only when the batch
    analyzed a single situation (where the harm id is provably
    unique); in a multi-situation batch the same id may belong to
    different situations, so one-sided records stay separate
    incomplete harms — missing information, never a fabricated
    pairing. Situation-level charts count label occurrences — a
    situation may carry several labels. Newsletter incident reporting
    is preserved in a collapsible. In cognitive modes the legacy
    analyzer–judge sections — "Where might we be wrong?" (binary
    agreement matrices) and "How accurate are we?" (PPI estimates) —
    are replaced by the situation-level Cognitive Judge agreement
    matrix (see the cognitive judge paragraph above; the legacy
    sections render again in legacy/universal modes). The page stays
    focused on outcomes, parent feedback, monitoring health and
    daily/monthly economics.
- **Guard Overview (cognitive mode)** — additional detail for the discovery
  section above: the exact supported label values derive from the pinned
  runtime schemas (`guard_cognitive_taxonomy.py`, contract-tested —
  categories are never invented) and counts are deduplicated across the
  two mapped assessment rows per batch (Security-mapped rows only). The
  Economics section adds fixed-calendar cards: total AI cost today
  (UTC) / month-to-date, projected monthly cost (the documented 7-day
  trailing run-rate ÷7 ×30, ≥3 active days — a projection, never an
  expense), Guard pipeline AI cost today / month-to-date (including
  pseudonymization, all Guard analyzers and judges, excluding WFM/media),
  observed month-to-date attributed cost per active teen, plus projected
  monthly cost per teen with and without attributed media. The projection
  uses the same active-linked, provisioned cohort for numerator and
  denominator: trailing 7-day known spend / elapsed enrolled child-days ×30,
  at least 3 UTC days with pipeline activity. Quiet days count, new users
  contribute partial days; connection creation approximates exposure rather
  than historical uptime. Unpriced calls mean incomplete estimates; costs
  with no child attribution (including some video rows) are shown separately.
  The same projection appears in Ops Center. Analyzed batches,
  actual model calls and average cost per batch.
- Judge operations (same admin auth): `GET
  /api/debug/guard/admin/judges`, `/judge-agreement` (analyzer–judge
  agreement matrices), `/cognitive-judge-agreement` (situation-level
  Cognitive Analyzer–Judge agreement matrix with per-stage rates,
  exclusions and coverage), `/judge-evaluations`,
  `/judge-evaluations/{id}`, `POST /judge-evaluations/{id}/review`,
  `/ai-executions`, `/users/{user_id}`, `/errors`.
- Representative review sampling (same admin auth): `GET
  /api/debug/guard/admin/review-samples` (FIFO queue ordered by the
  original evaluation creation time, plus status stats),
  `/review-samples/{sample_id}` (blind payload while pending — the
  conversation only, no analyzer/judge decisions, models, or stratum;
  revealed payload once labeled), and `POST
  /review-samples/{sample_id}/label` (records the absolute human label
  `true`/`false`/`insufficient_information`, appends the audit event,
  and returns the reveal). Pending samples whose evaluation was deleted
  by the judge retention sweep are marked `expired` — expiration is a
  review outcome, not a reversal of selection, and expired samples stay
  in selected totals. Labels and corrections live in
  `guard_judge_review_events` (sample-keyed `representative_review`
  events) with the latest-label projection on `guard_review_samples`;
  ad hoc `human_review` events can never become representative
  observations (DB-level check). Rendered as the "Representative human
  review" panel in the AI Quality tab of the admin dashboard; driven by
  the hourly `GuardReviewSamplingService` sweep, enabled only via
  `GUARD_REVIEW_SAMPLING_ENABLED` (default `false`). The queue,
  coverage and estimator population is restricted to the bounded
  conversation-window architecture era
  (`GUARD_BOUNDED_WINDOW_CUTOVER`, 2026-12-12 03:27:59 UTC — verified
  from the migration-0079 backfill stamp; pre-cutover selections stay
  in the frame for audit and are reported as `pre_cutover_*` counters,
  never deleted or resampled).
- `/judge-agreement` renders binary 2×2 matrices (Security and
  Exposure) per guard type with per-cell counts/percentages plus, since
  the stratified review sampling rollout, per-cell selected/reviewed
  sample counts and a per-guard `sample_missing` coverage count
  (matrix-population evaluations the sampling sweep has not yet
  processed — no completeness claim is made from the hourly cadence).
  The
  population (`population`, labeled `population_basis:
  latest_judge_evaluation_per_assessment`) is the latest judge
  evaluation per assessment in the selected window and filters —
  judge evaluations only, not all analyzer assessments. The matrix
  and the cell drill-through select the same latest evaluation
  before judgment eligibility filters are applied; each row lands
  in exactly one matrix cell or one exclusion bucket, so
  `total + sum(excluded) == population` always holds. The sampling
  frame (`guard_review_samples`) records EVERY judged evaluation
  (eligible and excluded) using the same classification rules, so the
  exact matrix population is reconstructable from the frame — latest
  judgment per assessment, THEN eligibility, including supersession
  by operationally excluded newer judgments
  (`GuardReviewSamplingService.population_projection` exposes that
  population for estimation; superseded judgments keep their frozen
  selection and labels for audit but are never substituted for the
  current unit). Reconciliation
  policy: historical semantic-null analyzer decisions (tri-state
  contract era; security identified by the persisted
  `diagnostics.semantic_uncertainty` flag — legacy rows only, the
  flag is no longer written for new assessments since the
  previous-day-context removal, exposure by exclusion of
  operational markers under a tri-state version — verified across
  the judged era 2026-11-30 → 2026-12-10, a single tri-state
  version pair whose only operational-null paths all leave markers:
  `empty_context` diagnostics, the media-downgrade reason sentinel,
  or the analyzer-failure sentinel, whose `model='none'` rows are
  never enqueued for judging) are counted as `false` at the
  reporting layer only — persisted records are never rewritten. An
  exposure null without present object diagnostics cannot be
  verified marker-free and remains unclassified. Operational nulls
  (`empty_context`, `llm_skipped`, `error` diagnostics, security
  `identity_verified = false`, the media-downgrade reason
  sentinels, or any null under a binary analyzer version), missing
  judgments, execution failures, non-completed judgments, missing
  assessments, judge-proposed null corrections and unpaired
  verdicts are never counted as false; they are reported as
  `excluded` entries with fixed reasons (`execution_failure`,
  `judgment_skipped` — job deliberately not executed, e.g. the
  configured judge changed, `judgment_pending`,
  `judgment_not_completed`, `missing_assessment`,
  `analyzer_operational_null`, `analyzer_unclassified_null`,
  `judge_null_correction`, `judge_uncertain_no_correction`,
  `judge_incorrect_no_correction`). Nulls that cannot be reliably
  classified (`analyzer_unclassified_null`) are reported separately
  and excluded. Each `excluded` entry also carries the
  `analyzer_decisions` composition (reconciled analyzer decisions of
  its rows, ordered true → false → null) — e.g. a
  `judge_null_correction` bucket of `{"true": 2, "false": 42}` means
  every analyzer=true decision in the window was judge-invalidated,
  which the 2×2 alone does not show. The exclusion reasons and their
  per-decision counts are clickable in the dashboard and drill through
  the evaluations browser via the `exclusion_reason` filter (plus
  `analyzer_decision` for a per-decision segment); the matrix header
  shows paired coverage (`total / population`) alongside the per-cell
  agreement percentages. The matrix is analyzer–judge agreement, not
  human-ground-truth accuracy. The evaluations browser and cell
  drill-down use the same reconciled decision
  (`analyzer_decision`) plus `analyzer_null_kind`, with semantic-null
  rows marked in the list. "Paired" drill-throughs (any
  `analyzer_decision`/`judge_decision` decision filter) select only
  evaluations that land in a matrix cell — a binary analyzer decision
  AND a binary judge decision; a judge null correction (judge
  decision `"null"`) or a null analyzer decision is never paired, so
  excluded rows are browsed by `exclusion_reason` instead (which also
  returns rows with no judge result yet — pending, skipped, failed).
- Parent-facing Guard activity: `GET /debug/guard/operations` and
  `/api/debug/guard/operations/{assessment_id}` (+ `/context`).
- `scripts/preview_ops_center.py` serves the real admin routes on a
  throwaway Postgres testcontainer (localhost:8765, seeded fake fleet)
  for local development — never against production.
- Ops telemetry persistence: `ops_metrics_recorder` /
  `persistence/ops_metrics.py` (migration `0067_ops_center_telemetry`);
  health rules in `services/ops_health_rules.py`.
- **Analyzer-failures rule (unrecovered only)**: the critical
  `analyzer_failures` alert fires only on failures whose chat is STILL
  in the failure-retry loop (`guard_chat_state.next_analysis_reason =
  'analysis_failure_backoff'` — the worker's fixed 5-minute backoff),
  surfaced by the guard-analysis section's
  `unrecovered_analysis_failures`. Windowed failures on chats that
  recovered (or were resolved operationally) remain historical
  statistics — they never affect the overall health status on their
  own; the issue message reports the unrecovered count with the
  windowed total for context.
- **Verification-warning exemptions (owner-designated)**: the
  `awaiting_account_verification` warning skips the Echo user UUIDs in
  `GUARD_VERIFICATION_EXEMPT_USER_IDS` (CSV) — e.g. the owner's own
  canary/test account, intentionally connected without a guardian link
  so it can never verify. Child-phone verification itself is untouched;
  only the Ops Center warning is suppressed for those accounts. Default:
  empty (no exemptions — every connected-but-unverified user warns).

## Guard health dashboard

- `GET /api/admin/guard/health` (HTML) and
  `/api/admin/guard/health/snapshot` — admin session cookie auth (same
  `wls` mechanism as the other admin routes).
- Includes the "Ops Digests (24h)" table, the "Parent Feedback Review"
  section (counts + queue link), and the "Prompt cache efficiency"
  rendering described above.

## Ops digests (connector log monitor)

The echo-whatsapp-connector's hourly LLM log digest is POSTed to
`POST /internal/ops-alerts` (bearer `OPS_ALERT_TOKEN`, constant-time
compare) and persisted in `ops_digests` (idempotent on
`worker_id:window_to`; migration `0061_ops_digests`). Browsed via
`GET /api/admin/guard/ops/digests?period=24h|7d` (admin session cookie,
same auth as the other admin routes) and rendered as the "Ops Digests
(24h)" table in the Guard admin health dashboard
(`/api/admin/guard/health`) — click a row for the full
happened/resolved/still-open detail. No push notifications by design
(Option B: table + history only). If `OPS_ALERT_TOKEN` is unset the
ingest endpoint returns 503.

## Connector incidents

For Baileys connector incidents (disconnects, pairing failures, message
flow stops), follow `BAILEYS_INCIDENT_COOKBOOK.md` — it documents the
separate `echo-whatsapp-connector` service, its Render deployment, and
the incident decision tree. There is no WAHA equivalent cookbook yet
(known documentation gap).


### Live analyzer queue

The Operations Center global live queue polls the admin-only, no-store
`/api/debug/guard/admin/live-analyzer-queue` endpoint every five seconds
while the page is visible and auto-refresh is enabled. It is independent of
historical filters. Each pending `guard_chat_state` child/chat pair (activity
version exceeds checkpoint) appears exactly once, grouped by private,
group or newsletter (newsletter JID suffix takes precedence over group flag).
The worker's excluded chat IDs are excluded.

- Waiting: unclaimed pending activity (collection interval, ready work, or
  missing schedule). The ready, bounded-batch backlog and unscheduled
  counts are descriptive subsets, not additional chats.
- Processing: a granted per-chat Guard advisory lock, without observed
  contention.
- Locked: a worker actually skipped a chat on its try-lock and that same
  lock is still held. This is observed contention, not proof that the
  original owner is stalled. Old contention events are excluded after
  release/reacquisition. The worker emits a metadata-only
  `guard.analysis.lock_busy` event on a failed acquisition.
- Retry: scheduled technical failure or incomplete evidence retry (due
  retries are a subset).

The UI displays only the four mutually exclusive states. The endpoint retains
the aggregate `pending` count for compatibility.

Completed checkpoints are not pending. These are chat counts, not message
counts or model invocation counts. WFM, judges, notifications and historical
failures are not part of this queue. The endpoint is a single read-only
grouped query; it never acquires locks or changes scheduling. Failure is
shown as unavailable, not zero or a stale snapshot.

### WhatsApp Upgrade Monitor

With `WAHA_UPGRADE_MONITOR_ENABLED=true`, an independent lifespan task checks
once per hour (configurable), writing a metadata-only observation to
`waha_upgrade_checks` (30-day retention). It reads the deployed WAHA version
from the existing worker resources heartbeat, probes the live WhatsApp Web
revision, independently reads the WPPConnect WhatsApp Web version registry (including
alpha/beta versions, not evidence of live rollout), checks the latest stable WAHA release, and lists recent default-branch
commits in WAHA, GOWS Plus, the whatsmeow fork/upstream and Baileys. It also
observes the dated whatsmeow fork branch heads. External source failures are
explicitly unknown, never no changes. A read-only GitHub token is optional;
private repository access requires a suitably scoped token.

Attention Required independently raises a changed live WhatsApp Web version, a
changed WPPConnect registry version, or a changed/newer WAHA stable release;
active Upgrade Required session failures raise through the per-user
connection-health rule instead of a separate fleet count. Registry and live
versions have separate
baselines and source errors; neither overwrites the other.
A newer release is a candidate, not evidence that compatibility is fixed.
The first valid observation is a baseline; a newer stable release than the
deployed version still raises attention immediately. The monitor panel shows
the last check and relevant historical rows; ordinary healthy checks are
persisted for comparison but not shown in history.


## GLIDE quality estimation and active blind review

`/debug/guard/quality` links from Guard Overview and Operations Center.
Use **Review next sample** on either analyzer panel; the shared
representative-review and Gold-candidate flow persists the first blind
label and recalculates the GLIDE estimate on refresh. Review scope
matches the selected period and the currently pinned Newsletter V2.
Cognitive (judged extracted situations) and Newsletter (judged
aggregate windows, not per-post accuracy) remain separate populations.
This is not end-to-end discovery evaluation.

Pinned `glide-py==0.13.1` supplies ASI/IPW inference. Conditional accuracy,
precision and recall are ratios of GLIDE means with approximate
simultaneous 95% intervals (97.5% marginal intervals and Bonferroni).
A fully labeled finite population is an exact census. Missing frame
rows, mixed versions, invalid probabilities and selected-label
nonresponse suppress estimates. Do not stop halfway through a frozen
draw or report an ordinary fixed-sample interval as anytime-valid.

When the existing `GUARD_REVIEW_SAMPLING_ENABLED` is true, prospective
Cognitive and current Newsletter V2 sampling uses public GLIDE
`CostOptimalSampler` by default. Set
`GUARD_GLIDE_ACTIVE_ENABLED=false` to disable this prospective mode.
Old immutable decisions, labels and probabilities are never rewritten.
The first genuinely blind labels from earlier matching-version reviews
calibrate agreement-cell residual RMSE. Missing calibration gets the
conservative maximum residual. A precision-target planning calculation
searches the GLIDE cost ratio for an approximate ±5pp accuracy margin;
the virtual cost ratio is not a monetary cost or hard label quota.
The maximum cost covers the entire frame, so GLIDE must return a positive
propensity and a finite selection indicator for every eligible item.
Any invalid draw aborts the batch; it is never replaced by a truncated
frame. Actual propensities are stored with round-trip precision.
Selected labels must all be completed before reporting an achieved interval.
The planning target is not an exact coverage or sample-size guarantee;
adaptive stopping mid-frame would require a validated anytime-valid
finite-population design, which GLIDE 0.13.1 does not provide here.

### Frozen GLIDE studies (active mode)

The AI Quality · GLIDE page uses the authenticated `glide-studies` endpoint.
The initial Cognitive study supersedes the cold-start census selection for
**this page only** with GLIDE's UniformSampler (100 cases, or a census if
fewer). Historical review selections, propensities and label events remain
unchanged. Its independent fixed-size study design uses GLIDE PPI/Classical
mean estimators, not the Bernoulli ASI estimator. Original Bernoulli
probabilities are retained for subsequent studies; GLIDE CostOptimalSampler
can independently draw from the originally certain (p=1) stratum using
completed earlier studies for calibration.

Subsequent cohorts are contiguous seven-day windows anchored at the first
successful sweep's cutoff. A new study freezes only after the preceding
study completes and a sweep has passed the next cutoff. Latest eligible
judgments are reconciled before freezing, and the newest model/prompt
version is isolated explicitly; other versions are counted and excluded.
Completed results remain visible while reviewing a new study. The study
queue is independent of the legacy representative review queue. Expired or
non-blind selected labels invalidate the study instead of silently
substituting cases. Estimates and sequential confidence bounds are
asymptotic, not exact finite-sample coverage guarantees. The ±5 pp target
is measured, not guaranteed by the 100-label pilot.

Attention Required uses GLIDE's active PPRM and IPW classical running-mean
confidence sequences over complete weekly studies (equal-weight weeks),
against the first completed study of the same model/prompt version.
A separate 97.5% baseline interval and two 98.75% one-sided sequences split
the nominal 5% error budget per component. A significant error increase of
at least two percentage points is required; an unconditional determinate
error lower bound conservatively bounds conditional error. Unsupported or
incomplete sequences do not trigger a fabricated drift signal.
