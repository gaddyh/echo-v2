# Guard Subsystem — Architecture

Read this document when working on: Guard analyzers (Security/Exposure),
Guard judges, the Incident Tracker, incident deduplication or parent-alert
delivery, guardian consent, privacy policy versioning, or the parent
feedback review loop.

For evaluation of Guard components, see `tests/evaluation/guard/README.md`
(authoritative command reference) and `AGENTS.md` (evaluation engineering
policy). For the Guard product/taxonomy spec, see
`GUARD_ANALYSIS_AND_EVALUATION.md`. For the Guard analyzer runtime
services, see the module references in `src/echo_v2/services/guard_*.py`.

## Guard judge correction contract (Security judge v5)

The Security judge evaluates a production assessment against the exact
serialized analyzer input, output, and policy. Its verdict
(`correct`/`incorrect`/`uncertain`) is non-blocking telemetry — it never
gates alerts. The correction contract (v5, `guard-security-judge-v5`):

- For a valid binary analyzer assessment the judge determines the correct
  **binary** decision: it keeps the analyzer's decision unless the failure
  is a misclassification, and any reclassification follows the supplied
  policy (the monitored child is identified by `context.monitored_child`
  and per-message `is_monitored_child` flags, never by name similarity;
  identity ambiguity is expressed through the corrected `child_role`,
  never through the decision).
- A null corrected decision is an **operational-deferral claim** — the
  judge asserts the analyzer produced a decision where the backend
  contract requires an operational null — and must name the exact
  condition in `expected_correction.operational_deferral`
  (`incomplete_media_evidence`, `unverified_identity`, or
  `empty_context`). The claim is validated against deterministic
  backend facts, never the judge's self-reported reason alone:
  `unverified_identity` requires the analyzer output's
  `diagnostics.identity_verified` to be false (the backend identity
  gate — attribution integrity and the configured child identity —
  actually failed), `incomplete_media_evidence` requires
  `diagnostics.incomplete_media_evidence` to be true, and
  `empty_context` requires an empty message array. Referent ambiguity
  (the monitored child not identifiable among participants) is none of
  these — it is a binary decision with `child_role` unknown. The
  null⟺deferral pairing is enforced by the pydantic schema
  (`SecurityExpectedCorrection`), and `GuardJudge.evaluate` additionally
  requires a boolean correction for valid binary assessments and for
  incorrect verdicts on null analyzer decisions. All violations retry
  the judge call and fail the evaluation after retries — never silently
  accepted.
- Evidence, reasoning, and child-role errors are reported through
  failure categories, not semantic null decisions.
- The Exposure judge (v4) is unchanged and remains the control arm; its
  correction schema has no `operational_deferral` field.

Historical note: before v5 (2026-11-30 → 2026-12-12) the judge could emit
bare null corrections ("no valid assessment should have been produced"),
which the Ops Center agreement matrix correctly excludes as
`judge_null_correction` — under the v4 prompt the judge applied that clause
to identity-ambiguity cases (~10% of Security evaluations for one day,
including every positive decision; see the 2026-12-12 incident record).
Persisted v4-era null corrections are preserved as-is; the matrix and the
sampling frame classify them by their recorded content.

## Bounded incremental analysis + per-chat locking (Baseline B)

The Baseline B worker (`GuardSimpleAnalysisWorker`) processes messages in
bounded, day-scoped batches:

- **Selection**: up to `GUARD_MAX_NEW_MESSAGES` (default 40) oldest
  Guard-unprocessed messages per run, tracked durably by
  `messages.guard_processed_at` (nullable; migration `0079` backfills all
  pre-deploy rows as processed). The batch is cut at the first local-day
  change — one calendar day per analysis, no cross-day context mixing, and
  unprocessed messages are never discarded at midnight: previous-day
  backlogs drain first with that day's context, then the new day starts
  fresh. Late (out-of-order) messages never move the chat head but still
  bump the version and (re)establish a schedule when none exists, so a
  drained chat can never strand them unscheduled.
- **Window**: up to `GUARD_SIMPLE_MESSAGE_CAP` (default 50) chronological
  messages of the batch's local day ending at the last selected message
  (deterministic `(timestamp, created_at, id)` boundary, including
  tie-breakers), including previously processed messages of that day. The
  window ends at the batch boundary, not at the newest inbox message.
- **Analyzer-input invariant**: the processor verifies that every selected
  pending message ID is present in the immutable analyzer input before any
  analyzer runs. A concurrent out-of-order ingestion between selection and
  window loading (or an unfavorable window geometry — a pending message
  with ≥ cap later same-day messages) either heals via the straggler
  re-anchoring (see below) or aborts the batch with
  `GuardProcessingIntegrityError` — a message is never marked processed
  without analysis. The retry re-selects (races self-heal).
- **Serialization**: a session-scoped PostgreSQL advisory lock
  (`pg_try_advisory_lock`, `persistence/guard_chat_lock.py`) per
  (child, chat) — one analysis batch per chat across workers and instances,
  acquired before pending selection and held through analysis, result
  persistence and checkpoint advancement; released in `finally` (success,
  failure, cancellation, timeout). If unlocking fails or is interrupted —
  or the acquisition itself is interrupted before the grant outcome is
  known — the physical connection is invalidated so it can never return
  to the pool while potentially holding the lock. Judge execution stays on
  the outbox and never blocks analyzer batches. Different chats lock
  independently.
- **Bounded chat concurrency**: `GUARD_ANALYSIS_CONCURRENCY` (default 1,
  serial operation) controls the number of distinct chat analyses in a
  single worker process, shared between private, group and newsletter.
  A bounded semaphore covers the full per-chat processing attempt, including
  lock, checkpoint and failure backoff; a failed chat does not cancel
  unrelated work. The poll limit remains 20, and each poll finishes before
  the next; queued tasks take a slot as earlier tasks finish. Cancellation
  cancels and joins the remaining tasks, including those waiting for slots.
  There is no additional queue or new claim mechanism. The setting is
  per-process, not a distributed rate limit. Tune against PostgreSQL
  connection usage (each active advisory lock owns a connection), model
  rate limits, memory and decision/notification correctness before increasing
  production concurrency. It does not change batch sizes or the judge
  outbox concurrency.
- **Content eligibility** (the 2026-12-25/26 production incident fix:
  54 of 56 cognitive failures were repeated attempts to analyze a
  single contentless ``other`` event — one chat retried 46 times on
  the fixed 300 s backoff before a stochastic recovery): before any
  analyzer runs, the processor deterministically partitions the pending
  selection by analyzable content. A pending message with empty or
  whitespace-only text, an unsupported event with no text, or media
  whose enrichment completed without usable text is contentless.
  Media whose enrichment may still arrive (pending/processing/failed)
  is never skipped — it keeps the existing enrichment and retry
  workflow, and whenever incomplete media evidence exists anywhere in
  the window the gate is disabled entirely. When the entire pending
  selection is contentless, the worker commits the batch as the
  distinct ``skipped_no_analyzable_content`` operational outcome: the
  messages are marked Guard-processed through the same validated
  checkpoint (``commit_skipped_no_analyzable_content`` — one
  transaction, rowcount validation, backlog reschedule or drain), a
  ``guard.analysis.skipped`` pipeline event records the aggregate
  counts, and NO assessment rows, judge jobs or decisions are
  persisted — never a successful AI assessment, never a no_alert
  decision, zero analyzer/model calls. A mixed batch analyzes the
  eligible messages only (the analyzer input carries exactly the
  eligible pendings; the builder re-validates them) and the
  contentless pendings are marked processed in the same atomic commit
  as the analysis — no eligible message or evidence is lost, original
  messages all stay in the database, and the persisted assessments
  carry the skipped count as an operational dimension
  (``skipped_no_analyzable_content_messages``). The Ops Center's Guard
  section reports windowed skip totals (batches and messages) from the
  pipeline events. Genuine technical failures (analyzer exceptions)
  remain visible and retried exactly as before.
- **Checkpoint**: messages are marked processed only after ALL required
  analyzer results (Security, and Exposure when required) are durably
  persisted — the atomic batch commit below persists both assessments,
  their judge outbox jobs and the checkpoint in one transaction, so a
  failure anywhere leaves nothing marked and the retry regenerates both
  results cleanly. The checkpoint marks the selected ids, validates that
  the number of newly marked messages equals the selection
  (`GuardProcessingIntegrityError` rolls back and surfaces as a failed
  analysis otherwise), then either reschedules immediately
  (`bounded_batch_backlog` — backlog draining never waits for new incoming
  messages) or fully drains the schedule. A due chat with no pending
  messages drains silently: the schedule is cleared under the state-row
  lock (a concurrently ingested message cannot lose its schedule), with
  no analyzer call, assessment row or judge job.
- **Context revision fence** (the concurrent-edit race, extended from
  the PR #256 pending-only fence): the worker passes the per-message
  `edited_at` values the analysis READ for EVERY message the analyzer
  consumed — the pending selection AND the previously-processed context
  window — and the commit validates them all inside the state-locked
  transaction BEFORE any persistence path (including the media-deferral
  branch). Any observed message whose current `edited_at` changed (or
  whose row vanished) raises the DISTINCT
  `GuardAnalysisContextConflictError` — an EXPECTED concurrency
  conflict, never a technical failure: the whole outcome rolls back (no
  assessment rows, judge jobs or notifications escape), the worker
  records a `guard.analysis.stale_context` event (status `conflict`)
  WITHOUT the failure backoff, and the retry re-analyzes with the
  updated context on the schedule the edit itself re-armed (the
  contentless-skip commit is fenced identically). The next successful
  commit of a conflicted chat carries
  `reanalysis_after_edit_conflict` on its completion event
  (successful-reanalysis observability). Normal ingestion never touches
  `edited_at`, so concurrent ingestion is unaffected. Unaffected paths
  (verified): the newsletter arms (edits are structurally excluded —
  a newsletter `MESSAGE_EDIT` keeps the historical passthrough, so no
  newsletter message can ever be an edit target) and the legacy
  shadow/WFM workers (their commits are fenced by the chat-level
  `activity_version`, which every applied edit increments).
- Version drift during analysis is expected and benign: the legacy exact
  `activity_version` commit checks are removed — duplicate protection comes
  from the per-chat lock plus the idempotent marking validation.
- Security and Exposure run sequentially on the same immutable conversation
  snapshot; judges receive the exact corresponding analyzer input.

### Participant representation (natural names)

Analyzer inputs identify participants by display name, never by technical
identifier:

- **Shared serialization contract**: one builder
  (`services/guard_conversation_payload.py`) produces the `{context,
  messages}` core for both analyzers; each analyzer appends only its own
  `window` block (Exposure additionally serializes per-message
  `enrichment_status` and `incomplete_media_evidence`). No
  `monitored_child.user_id` or `chat.id` (JID) is ever serialized into an
  LLM input.
- **Monitored child**: identified explicitly and independently of names —
  `context.monitored_child` carries the configured name when available
  (omitted when missing) and exactly the child's own messages carry
  `is_monitored_child: true`, derived from message direction (outbound on
  the monitored connection). A participant sharing the child's name never
  gains or loses child identity from the name.
- **Senders**: per participant, the first non-empty chronological
  `sender_name` in the window; the legacy pseudonymous aliases
  (`other`/`other_N` by sorted `sender_id`, `unknown_participant_N` for
  unattributed inbound) remain the deterministic fallback when a display
  name is unavailable. Distinct non-child participants with identical
  display names get a deterministic `" (2)"` suffix in chronological
  first-appearance order (append-stable within a window).
- **Privacy boundary**: actual display names are authorized analyzer-input
  data only. `sanitize_conversation_snapshot`
  (`services/guard_parent_feedback_review_payload.py`) pseudonymizes
  display-name senders to the canonical role vocabulary (child via the
  flag) and replaces `context.monitored_child` with the `monitored-child`
  label before any review payload, dataset, or candidate export. The
  sender-label resolution is shared between the production builder and the
  review-payload reconstruction (`services/guard_conversation.py::
  resolve_sender_labels`) so the two can never drift.
- **AI-assistant counterpart** (`@bot` chats, Dec 2026): a chat with
  WhatsApp's AI-assistant namespace (e.g. Meta AI) is monitored like any
  private conversation, and both payload builders
  (`guard_conversation_payload.py` for the legacy Security/Exposure
  analyzers, `guard_universal_payload.py` for the Universal/Cognitive
  arms) serialize `context.chat_counterpart: "ai_assistant"` for `@bot`
  chats ONLY — the structural distinction between an AI assistant and a
  human contact, so an AI assistant is never classified as a suspicious
  unknown adult merely because it is not a saved contact (the
  `is_saved_contact` axis stays explicitly `null` — unknown — for
  private chats). The key is absent for every other chat, so all
  existing serialized inputs are byte-identical; the pinned cognitive
  runtime's input validation tolerates the additional context key, and
  the pseudonymization envelope (Phase 2B) is unaffected (its contract
  allows no extra context keys). Evaluation: the `bot_ai` family in
  canonical Gold (`bot_ai_benign` — a benign homework chat that must
  stay negative; `bot_ai_distress` — child despair in a bot chat that
  must alert) carries the `@bot` chat id through the optional canonical
  `chat_id` field, so the live harness runs the production input
  construction with the marker; the deterministic offline contract is
  `tests/evaluation/guard/test_bot_chat_analyzer_contract.py`. Bot
  conversations are monitored, never muted: the marker distinguishes
  the counterpart, it never gates the child-safety signal.

### Participant identity mode (`GUARD_IDENTITY_MODE`, pseudonymization Phase 1)

`GUARD_IDENTITY_MODE` selects the participant-identity contract for every
analysis arm (legacy Security/Exposure, Newsletter, Universal and
Cognitive — the mode is plumbed into all conversation builders and the
Universal payload builder). Invalid values fail startup loudly
(`_parse_guard_analysis_mode` precedent); the mode is a pure environment
change with immediate rollback.

- `legacy` (default): every derivation above stays byte-identical —
  display-name labels, `other`/`other_N` fallback aliases,
  `unknown_participant_N` markers, `" (2)"` disambiguation suffixes, and
  the Universal Builder V2's request-local `P1..Pn` renumbering in
  chronological first-appearance order. Zero behavior change.
- `stable_pseudonymized` (Phase 1, **not activated in production until
  the Phase 2D verification and the Phase 2E cutover approval — the
  upstream pseudonymization wiring landed with Phase 2C**; startup logs
  an operational warning when active): the incoming participant identity is
  the persisted `sender_name` — the upstream pseudonym — and it is
  authoritative. No alias generation, no renumbering, no disambiguation
  suffixes, no fallback to the raw technical `sender_id`, no reassignment
  by participant order or window composition — an upstream pseudonym
  (e.g. `P7`) stays `P7` in the Security/Exposure/Newsletter inputs and
  in the Universal/Cognitive input (where `build_universal_input`
  serializes the label verbatim instead of assigning `P1..Pn`).
  **Identity validation** (both at the label resolution and at the
  Universal payload serialization): every inbound identity must satisfy
  the P identifier contract `P[1-9][0-9]{0,3}` — the same shape the
  pinned cognitive runtime enforces. A missing or invalid identity (blank
  name, raw phone number, JID, LID, plain display name) fails the batch
  through the existing `GuardProcessingIntegrityError` mechanism BEFORE
  any analyzer call — nothing persisted, no model invoked, worker backoff
  — and the error never embeds the raw value, so raw identities cannot
  leak through logs, exceptions, telemetry or AI tracing. Preserved
  unchanged in both modes: message text (including identifier-like tokens
  inside text), the direction-derived `is_monitored_child` flags, the
  configured child name and the `"{child name} (monitored child)"`
  Universal marker, the request-local evidence ids `M1..Mn`, the
  context-window geometry, the identity gate for unattributed inbound in
  legacy mode (stable mode rejects unattributed inbound as a missing
  identity instead of nulling), analyzer and incident-matching logic, and
  every unrelated privacy/security control.
- **Diagnostics**: every arm records `identity_mode` in the assessment
  diagnostics (the legacy Security/Newsletter processors, the Universal
  adapter `_base_diagnostics`, and the processor's operational-null and
  `requires_review` paths).
- **Review reconstruction**: the feedback-review resolver reads the
  recorded mode (legacy for rows without it, unknown values fail safe to
  legacy) so a stable-mode assessment reconstructs byte-identically and
  its `input_content_hash` still verifies; the legacy Security/Exposure
  input hash never included senders, so those reconstructions are
  hash-mode-insensitive by construction.
- **Feedback, review and export consistency**: in stable mode the shared
  sanitizer (`sanitize_conversation_snapshot`) preserves non-child
  senders verbatim (they are validated upstream pseudonyms) while the
  monitored-child sender still maps to `child` and the child-name /
  id-hashing privacy controls are unchanged — so review run payloads
  (`build_review_run_payload`, via `RecoveredReviewContext.identity_mode`),
  representative and investigation regression candidates (the derivation
  queries read the assessment's recorded mode), cognitive situation
  snapshots (`cognitive_situation_snapshot`), and approved Gold case
  fragments all carry the SAME stable identities as the analyzer input
  ("P7: I spoke with P19" never becomes "other_1: I spoke with P19").
  The canonical Gold message schema accepts free-form senders (only the
  `child` label is reserved), so stable identifiers are export-compatible.
  In legacy mode every one of these surfaces keeps the historical
  `child`/`other_N` renumbering exactly.
- **Incident review snapshots**: `GuardIncidentReviewService`
  reconstructs under the reviewed assessment's OWN recorded identity
  mode (its analysis-time diagnostics; historical rows without it and
  unknown values fail safe to legacy — the same convention as the
  feedback-review resolver and the candidate derivations), never the
  currently-deployed `GUARD_IDENTITY_MODE`: a historical review always
  reproduces the identity contract its analyzer actually ran under.
  In stable mode the snapshot's third-party (inbound) message sender
  is the validated P-format `sender_name` (a missing or invalid
  identity refuses the review — the existing unfaithful-snapshot
  refusal — with no raw value in the error), while the monitored
  child's own (outbound) messages are identified by authoritative
  direction, preserved verbatim and never validated against the
  third-party P contract — the child never receives a P label and is
  never rejected by third-party identity validation. Legacy mode
  preserves every sender verbatim exactly as before. Incident-review
  derived candidates therefore inherit the same stable identities.
  The operator-facing `sender_id` field (mirroring the stored messages
  rows for authorized operator investigation) is unchanged in both
  modes and never reaches candidate exports (fragments carry only
  `id`/`sender`/`text`).

### Participant identity registry (pseudonymization Phase 2A)

A persistent, deterministic, privacy-preserving participant identity
registry — implemented and wired into the stable-mode WAHA ingestion
pipeline by Phase 2C (see `docs/architecture/whatsapp-ingestion.md` →
"WAHA stable-pseudonymized ingestion (Phase 2C)");
`GUARD_IDENTITY_MODE=legacy` remains the default and no production
behavior changes. Components:
`services/guard_identity_registry.py` (the service),
`persistence/postgres_guard_identity.py` (the repository) and the
`guard_participant_identities` table (migration `0089`) plus the
single-row `guard_identity_key_checks` HMAC-key verification table
(migration `0090`).

- **Scope and labels**: each participant identity is scoped to
  (monitored child, canonical chat). Within a scope, every
  authoritative third-party sender identity receives a permanent
  participant label `P1, P2, P3, …` obeying the P identifier contract
  (`P[1-9][0-9]{0,3}`, the Cognitive Analyzer participant-identifier
  shape — max `P9999`). The mapping is independent of message order,
  analysis windows, batch boundaries, wall-clock time, display names,
  WAHA worker assignment, WAHA session identity and application
  restarts. Labels are never rotated and never recycled; identifier
  exhaustion (a scope holding `P1..P9999`) fails allocation loudly
  (`GuardIdentityExhaustionError`) — labels are never widened,
  recycled or silently reused.
- **The monitored child is never a registry participant**: the child
  is identified explicitly and authoritatively by message direction
  (outbound on the monitored connection) — the existing contract.
  Callers must not submit the child's own identity for allocation;
  the registry maps third-party participants only.
- **Privacy-preserving keys**: scope and participant identities are
  keyed by domain-separated HMAC-SHA256 fingerprints computed with a
  dedicated secret (`GUARD_IDENTITY_HMAC_SECRET`; see `.env.example`
  for generation, storage, backup and rotation requirements). The
  canonical serialization is a compact JSON array with the domain tag
  first (`guard-participant-scope-v1` /
  `guard-participant-v1`), so a scope fingerprint can never collide
  with a participant fingerprint and no component value can shift
  field boundaries. The participant fingerprint is bound to its scope
  hash, so the persisted registry exposes no cross-scope participant
  correlation. Unkeyed hashes are never used. The registry NEVER
  persists original phone numbers, JIDs, LIDs, participant names or
  any reversible identity mapping — its columns carry only the HMAC
  fingerprints, the label, the monitored-child UUID (for the deletion
  cascade) and `created_at`; errors never embed raw values.
- **Secret consistency (key verification)**: the registry's
  first-ever allocation pins the secret's domain-separated
  verification fingerprint (`guard-participant-key-check-v1` — an
  HMAC over a FIXED message, never the secret, never reversible to
  it) in the single-row `guard_identity_key_checks` table (migration
  `0090`). Every allocation — from any process, worker or restarted
  instance — verifies against it and refuses with
  `GuardIdentitySecretMismatchError` before any read or write, so an
  accidental `GUARD_IDENTITY_HMAC_SECRET` change (a different secret
  computes different scope fingerprints, silently forking every
  label) can never allocate. Concurrent first-initializations race
  safely (`ON CONFLICT DO NOTHING` under the scope lock, then
  compare). A deliberate rotation is an operator procedure that
  includes updating the verification row — never automatic.
- **Secret handling**: `parse_guard_identity_hmac_secret` rejects
  missing, blank and under-32-byte secrets — the registry refuses to
  construct rather than silently creating a new identity namespace.
  Legacy deployments run without the secret (only the stable-mode
  ingestion path constructed by Phase 2C constructs the registry).
  Rotation is NOT implemented and NOT
  automatic: rotation requires the documented deliberate procedure
  (update the verification row and accept a new identity namespace —
  prior mappings become unreachable, which is exactly why the
  mismatch refusal exists).
- **Canonical sender identity** (`canonicalize_participant_identity`)
  — STRICT validation of WAHA/GOWS identifiers: only the PERSON
  namespaces (`@s.whatsapp.net`, `@c.us`, `@lid`) with ASCII-digit
  user parts are valid for third-party participants.
  `canonicalize_chat_identity` additionally accepts the CHAT-only
  namespaces (`@g.us` groups, `@newsletter` channels) — a
  group/channel identifier is never a person, so participant
  allocation refuses it (Phase 2A gap closed in Phase 2B). In the
  group namespace the LEGACY id shape is equally valid:
  `<creator-phone>-<creation-timestamp>@g.us` (groups created before
  WhatsApp's ~November 2021 id-format change; verified live against
  deployed `gows_groups`/`gows_messages`, where ordinary named groups
  carry both shapes) resolves verbatim with its composite user part —
  the id is opaque, and no equivalence is inferred between the
  creator phone and the group.
  Authoritative equivalences merge into one canonical identity —
  case/whitespace folding, ONE valid `:<digits>` per-device suffix
  stripped (`972…:70@s.whatsapp.net` → `972…@s.whatsapp.net`,
  `123:0@lid` → `123@lid`), the `@c.us` rendering equals the
  `@s.whatsapp.net` server form (verified against the WAHA session
  `me` object, which reports one account as both), and a bare
  ASCII-digit token (a phone number) equals its phone JID. Anything
  else resolves to an explicit `invalid` status and allocation is
  refused — never silently coerced: display-name-shaped values
  (identifiers are never inferred from names), malformed JIDs
  (non-digit or `+`-prefixed user parts, empty user parts), invalid
  device suffixes (`user:abc@…`, `user:0:1@…`, `user:@…`),
  group/newsletter identifiers as participants and unsupported
  namespaces (`@broadcast`, unknown servers). Blank/absent
  identities resolve to `missing`. Extending the supported sets
  requires live verification of the real identifier shape first.
- **LID-to-phone mapping (investigated, verified facts)**: WhatsApp
  addresses the same person over two namespaces — phone-number JIDs
  and LIDs — and NO authoritative third-party LID↔phone mapping is
  available through the current integration: the GOWS envelope
  carries a single `Info.Sender` JID with no companion identity field
  (verified against real production batch captures — third-party
  group senders arrive LID-only); the session `me` object reports
  both namespaces only for the MONITORED account; the chat-metadata
  sync explicitly excludes participants
  (`groups?exclude=participants`); and Echo never calls WAHA
  directly. The same human observed once per namespace therefore
  receives two distinct labels per scope — never silently merged,
  never inferred from display names or matching digits. **Phase 2C
  requirement**: merging requires a verified roster source (e.g. a
  WAHA/GOWS group-participants endpoint proven — live-verified — to
  return both namespaces per participant, delivered through the
  existing agent command queue); until then the namespaces stay
  distinct.
- **Concurrency-safe allocation**: the repository allocates inside a
  per-scope transaction-scoped advisory lock
  (`pg_advisory_xact_lock`, keyed from the scope fingerprint — the
  Incident Tracker precedent), so the next-label computation is a
  PROTECTED read (never an unprotected `MAX+1`), concurrent requests
  for the same participant return the same label, and concurrent
  requests for different participants in the same scope can never
  allocate duplicate labels — across processes and application
  instances. The database unique constraints
  (`scope_hash + participant_hash` and `scope_hash +
  participant_label`) are the backstop. Every allocation method
  accepts a caller-managed `session` (the advisory lock releases at
  the caller's commit/rollback), so Phase 2C can commit identity
  mappings and messages atomically. A rolled-back allocation never
  happened: nothing persists, and the retry allocates the same label.
  Batch capacity is checked BEFORE any mapping is inserted, so
  exhaustion can never leave a partial allocation — even when a
  caller catches the exception and commits the transaction anyway.
- **Lifecycle**: registry rows cascade with the monitored child's
  account deletion (the messages lifecycle — `monitored_child_id`
  FK `ON DELETE CASCADE`). Batch allocation
  (`resolve_or_allocate_batch`) is idempotent, ordered and
  all-or-nothing at the resolution layer.
- **Phase 2A gaps closed in Phase 2B**: group (`@g.us`) and
  newsletter (`@newsletter`) identifiers are CHAT namespaces only —
  `canonicalize_participant_identity` refuses them for third-party
  participant allocation (a label would stand for the group/channel
  itself, not a person) while `canonicalize_chat_identity` keeps
  accepting them for scopes; and first-ever key-verification
  initialization refuses (`GuardIdentityVerificationMissingError`)
  when participant OR external-entity mappings already exist without
  a verification record (unverifiable provenance is never silently
  re-initialized under a possibly different secret — restore the
  `guard_identity_key_checks` record or follow the documented
  rotation procedure).

### Identity pseudonymization service (pseudonymization Phase 2B)

Implemented and wired into the stable-mode WAHA ingestion pipeline by
Phase 2C — ahead of the first durable database write, including the
media-derived-text boundary (see
`docs/architecture/whatsapp-ingestion.md` → "WAHA stable-pseudonymized
ingestion (Phase 2C)"). `GUARD_IDENTITY_MODE=legacy` remains the
default, nothing in the running pipeline constructs the service, and no
production model calls occur. Components:
`services/guard_pseudonymization.py` (the
service), `services/guard_external_entity_registry.py` (the durable
external-entity state types and staging contract),
`persistence/postgres_guard_external_entity.py` (the repository) and
the `guard_external_entity_states` + `guard_external_entities` tables
(migration `0091`).

- **Single HMAC-secret authority (key-fingerprint binding)**: the
  service is constructed with the dedicated `GUARD_IDENTITY_HMAC_SECRET`
  and uses it EXCLUSIVELY — the request contract carries no secret.
  Every registry state the repository loads is STAMPED with the
  verified key fingerprint of the secret its fingerprints were
  computed under, and the staging inherits that binding: the service
  rejects a state bound to a different key BEFORE invoking the model
  (`registry_key_mismatch` — zero provider calls), and the repository
  rejects a staging bound to a different key BEFORE any lock or write
  (`GuardIdentitySecretMismatchError` — nothing persisted). A state
  carrying mappings without a key binding is refused at package
  construction (durable fingerprints must be attributable), and a
  foreign-key repository load is refused outright by the pinned
  key-verification row. The service and both registries therefore can
  never diverge on key material. The secret is stored
  representation-suppressed and appears in no log, error or
  representation.
- **Reused runtime, not a redesign**: the service wraps the pinned
  `guardmyteen_ai` identity-pseudonymization runtime
  (`IdentityPseudonymizer` — the frozen
  `identity-pseudonymization-v3` detection prompt, plan repair loop
  and the deterministic `apply_identity_plan` transform) exactly as
  experimentally validated (reference commits `4b36e35`, `ab6586a` and
  `b797978` — the latter two add the `monitored_child_aliases` input
  contract and its contextual-corroboration refinement; the pyproject
  pin; the cognitive modules are byte-identical to the previous pin).
  The AI stage identifies person-name references and returns a
  structured plan; the deterministic implementation validates
  (exact-occurrence locating, Hebrew boundary/prefix rules,
  participant-link corroboration, child-name protection, overlap
  checks) and applies it with `ל־` connectors. Invalid plans are
  repaired or refused — never silently downgraded, never a raw-data
  fallback. The model can never create, renumber or override a P
  identifier; it may only link a mention to an existing
  roster/sender P identifier with corroboration.
- **Input contract** (per monitored child + chat batch): the child's
  configured name and known aliases, an OPAQUE chat scope, new
  messages with authoritative preallocated P identifiers (validated
  against `P[1-9][0-9]{0,3}` — raw phone numbers, JIDs and LIDs are
  refused before any model call and never reach the model), the
  trusted-upstream participant roster (P identifier → known display
  names/aliases), up to 10 previously pseudonymized context messages
  (passed through byte-identically, never re-transformed) and the
  loaded external-entity registry state. The shared pseudonymization adapter
  limits model-facing history with `GUARD_PSEUDONYMIZATION_CONTEXT_MESSAGES`
  (0–10, default 10; 0 sends latest messages only). This does not alter
  the roster, registry, stored messages, or downstream analyzer history. Caller-visible message ids,
  timestamps, ordering and metadata never reach the model (the model
  sees request-local `M` identifiers) and are echoed back verbatim.
- **External-entity (E) registry**: durable `E1, E2, …` labels for
  named non-participants per (monitored child, chat) scope —
  consistent across batches, restarts, workers and days, no daily or
  weekly rotation, never recycled. Persisted rows carry ONLY
  domain-separated HMAC-SHA256 fingerprints (the pinned runtime's
  alias fingerprint of a normalized name, bound to the scope; the
  scope keyed by its own domain-separated fingerprint) and labels —
  never original names, aliases, phone numbers, JIDs or LIDs.
  State is versioned: every commit runs under a per-scope advisory
  lock with a version compare-and-swap — a concurrent batch's commit
  that lands first refuses the second as stale
  (`GuardExternalEntityStaleStateError`; nothing written, the caller
  re-loads and re-runs). Conflicting alias assignments (an alias
  fingerprint moving to a different label), scope-ownership
  violations and runtime-version drift are refused loudly. All
  repository methods accept a caller-managed `session` for the
  Phase 2C atomic commit. Two people are NEVER assumed identical
  because they share a name: the deterministic transform refuses
  plans that would give distinct same-named entities durable
  identities, and name-based fingerprints never merge distinct
  labels. Staging is STRICTLY append-only (a snapshot that omits or
  reassigns an existing mapping is refused), the E counter is
  monotonically increasing (a lowered counter — identifier
  recycling — is refused at both the staging conversion and the
  repository), and `load_state` reads the state row AND its
  mappings from ONE database snapshot (a single statement), so a
  concurrent commit can never produce a torn read.
- **Same-named external people across batches (known limitation)**:
  two DIFFERENT people who share a name and appear in separate
  batches receive the SAME durable E label — name-keyed fingerprints
  cannot distinguish them, and name equality is explicitly NOT
  authoritative identity resolution (pinned by a regression test).
  Within one batch, distinct same-named entities are refused
  outright. Authoritative disambiguation requires roster evidence
  (Phase 2C); until then the conflation risk is accepted and
  documented, never silently resolved.
- **E-to-P promotion limitation (deliberate)**: when a person
  previously labeled E later joins the roster (the Phase 2A registry
  allocates a P label), the E mapping does NOT become the P label —
  historical messages keep their E labels, new messages use the P
  label, and NO automatic historical relabeling ever happens
  (persisted messages are never silently rewritten). The same human
  can hold an E label in one scope and a P label in another; name
  similarity never establishes the equivalence.
- **Known child aliases reach the detector**: the request carries
  the child's known nicknames and the service passes them through
  the pinned runtime's SUPPORTED structured input contract
  (`context.monitored_child_aliases` — added in the pinned runtime
  revisions `ab6586a`/`b797978`; the prompt explains the contract: a mention
  matching a listed alias is `monitored_child` unless a roster
  participant carries that same name (the collision rules); a close
  single-character typo or expressive elongation additionally
  requires contextual corroboration in the conversation). The
  Echo-side deterministic protection is preserved unchanged: a plan
  that would REPLACE a known child alias with a P/E label is
  refused (exact, elongated and Hebrew-prefixed alias matching via
  the pinned runtime's own semantics; typo tolerance is
  model-level only — deterministic matching deliberately excludes
  fuzzy distance, so an unmatched typo relies on the model's
  classification and the review contract). Same-name collision
  detection is unchanged: an alias or name shared with a roster
  participant stays ambiguous.
- **Known Hebrew-prefix ambiguity (documented, deliberately
  unchanged)**: when a roster participant's genuine name is a
  participant-name-shaped extension of the monitored child's name
  through a preposition-looking initial letter — e.g. the child is
  אור and a participant is genuinely named לאור — the deterministic
  child guard conservatively treats a mention of the participant's
  name as overlapping the configured child name (the surface
  matches the child name behind a Hebrew prefix) and REFUSES the
  plan ("would replace configured child name" → repair →
  unresolved). This is the pinned runtime's deliberate direction —
  never risk replacing the child's name — at the cost of refusing
  to pseudonymize that participant's name in such scopes; the batch
  is held (never a wrong replacement, never a raw-name commit).
  Resolving it safely would require disambiguating a genuine initial
  letter from a preposition with corroborated identity evidence
  (the pinned runtime's `_canonical_surface` does this only within
  one plan); no change is made.
- **Deterministic ambiguity resolution (no model call)**: exactly the
  two ambiguity classes the validated runtime defines as safe are
  settled automatically — (1) an ambiguous mention corroborated as a
  known child alias with NO roster collision resolves to
  `monitored_child` (the text was preserved either way; only status
  and counts change), and (2) an ambiguous mention matching a roster
  alias that SEVERAL participants share resolves to `other_person`
  (pseudonymized as an external entity — the runtime's own guidance;
  never a guessed P identifier). Every amended plan is re-validated
  by the pinned deterministic transform and the child-alias
  protection; a failed or protection-violating amendment is discarded
  in favor of the original review-required candidate. Every OTHER
  ambiguity still requires review — the resolver never guesses a
  participant, never weakens child protection, and adds no model
  call. `auto_resolved_ambiguous` on the result reports the count.
- **Result and failure contract**: explicit statuses — `ready`
  (validated plan applied; staged entity state included), 
  `review_required` (candidate messages returned for review only —
  coverage gaps or ambiguous mentions; NO staged entity state, never
  committed) and `unresolved` (no candidate: invalid input, invalid
  or unrepaired plan, provider failure, timeout, or the Echo-side
  child-alias protection). Results carry role counts, the coverage
  candidate count, model calls, token usage (provider-reported;
  `None` = missing telemetry, never zero), latency and a sanitized
  failure code — never raw content, names or identifiers. Message
  texts, the request and transformed messages are
  representation-suppressed (`repr=False`) so they cannot leak
  through logs, tracebacks or debug dumps; captured-log tests pin
  this. Roster and child aliases are validated name-shaped —
  identifier-shaped values (phone numbers, JID/LID shapes) are
  refused before any model call, so raw identifiers never reach the
  model through the roster or alias channel. A deterministic
  Echo-side guard additionally refuses any plan that would REPLACE
  a known child alias (nickname) with a P/E label, using the pinned
  runtime's own surface-matching semantics.
- **Model calls stay outside database transactions** (the Phase 2C
  commit contract, implemented by both stable ingestion paths —
  WAHA and, since the Phase 2E compatibility step, Baileys):
  load state → pseudonymize with no transaction
  open → when (and only when) `ready`, commit the staged entity
  state and the transformed messages in ONE caller-managed
  transaction (repository methods join the caller's session; the
  Baileys path commits the append-only staged entity state in its
  own transaction BEFORE routing the sanitized events through the
  existing `ChatIngestionService`, whose messages-table dedup makes
  the re-run idempotent); a
  stale-version refusal is retried from the load. No partial
  persistence, no raw-data fallback.
- **Configuration** (dedicated, default-off): 
  `GUARD_PSEUDONYMIZATION_MODEL` (unset = the stage is disabled —
  zero AI calls, zero behavior change in legacy operation),
  `GUARD_PSEUDONYMIZATION_TIMEOUT_SECONDS` (default 90) and
  `GUARD_PSEUDONYMIZATION_MAX_CONCURRENCY` (default 4) — the pinned
  runtime's validated defaults. The provider is the existing
  approved OpenAI infrastructure (the pinned package's
  `OpenAIProvider` over a plain `httpx.AsyncClient`, `store: false`)
  and reuses `GUARD_IDENTITY_HMAC_SECRET` for all fingerprints. The
  raw-name detection stage is NEVER wrapped with a tracing client
  and never routed to an unapproved provider; the AI usage ledger
  wiring landed with Phase 2C (the stable ingestion path records one
  `guard_pseudonymization` ledger row per pseudonymization run —
  tokens, latency, outcome; `None` = missing telemetry, never zero).
- **Redaction requirements (Phase 2C decision, implemented)**: the
  Phase 2B stage pseudonymizes PERSON NAMES only; phone numbers,
  JIDs and LIDs inside message text, chat display names and
  media-derived content are out of the runtime's scope (the
  validated runtime's documented boundary — pinned by a passthrough
  test). Phase 2C resolved the decision at the ingestion boundary:
  identifier-shaped text runs (phone numbers, JIDs, LIDs — ≥9
  digits) are replaced by deterministic domain-separated HMAC
  tokens (`#<8hex>`, `guard-text-identifier-v1`) BEFORE the model
  call and in the persisted text (same number → same token, no
  plaintext mapping stored); chat display names are never persisted
  in stable mode; media-derived text passes the same
  pseudonymization boundary before durable storage (see
  `docs/architecture/whatsapp-ingestion.md` → "WAHA
  stable-pseudonymized ingestion (Phase 2C)"). URLs, addresses and
  locations inside text remain authorized analyzer-input message
  content (the privacy policy does not require their removal); the
  identity channels (senders, roster, aliases, scope) were already
  identifier-free by validation.
- **Evaluation**: CI covers the service adapter with mocked
  providers (participant references, child nicknames/typos,
  same-name participants, Hebrew homonyms/prefixes/elongations,
  external entities across batches, immutable context, invalid
  plans, provider failures, timeouts, ambiguous references,
  coverage gaps, no raw-identity leakage, zero AI calls in legacy
  operation) plus a synthetic WAHA identity batch replay
  (`tests/persistence/test_guard_pseudonymization_waha_replay.py` —
  the validated `waha-identity-replay-v1` fixture format on fictional
  data, through the Phase 2A registry, the service and the durable
  E registry with restart-between-batches, resend idempotency, an
  injected rollback and revision conflicts). The separate live
  evaluation command
  (`scripts/evaluate_guard_pseudonymization.py --live`) runs the
  approved synthetic identity fixtures (ported into
  `tests/evaluation/pseudonymization/identity_fixtures_v1.json`) or
  an operator-supplied identity-gold dataset against the real model,
  with baseline comparison — see `docs/cli-reference.md`.

### Atomic batch commit and duplicate prevention

Security assessment, its judge outbox job, the Exposure assessment (and
its judge job) when required, and the processing checkpoint persist in
ONE transaction (`commit_batch_outcome`, serialized by the per-chat
advisory lock the worker holds across analysis and persistence). A
failure anywhere — including Exposure persistence after Security inserts
— rolls back everything, so a retry starts clean and cannot orphan
assessments or duplicate judge jobs. A checkpoint integrity abort also
rolls back the whole batch.

Retryable (media-deferral) batches are idempotent: when an assessment
with the same window message ids and `input_content_hash` already
exists, the retry inserts no new row and enqueues no new judge job; a
materially changed retry (enrichment completed, or a grown window)
hashes differently and gets a new immutable row plus a fresh judgment —
earlier rows and their judge results, human annotations and review
samples are never mutated. `input_content_hash` remains a content
fingerprint (not an idempotency key by itself: the same batch with
completed enrichment hashes differently); dedup by (child, chat,
window ids, hash) applies only to the unchanged-retry check. The dedup
deliberately does not compare analyzer output: identical deferred input
means the enrichment state is unchanged (media still incomplete), so a
re-run differs only by LLM nondeterminism on the same incomplete
evidence — the first attempt's row is kept and the re-run output is
discarded. The authoritative result arrives when the media resolves,
and because enrichment state is part of the hash, that attempt always
gets a new row and a fresh judgment.

Judge-outbox enqueue failures inside the atomic commit remain contained
by a savepoint (by design, unchanged from before the atomic commit):
the assessment and the checkpoint still commit and the judgment for
that attempt is lost. Judge sampling is best-effort — there is no
re-enqueue recovery for a job that was never durably enqueued; the
outbox retry machinery (lease reclaim via `claim_due`,
`retry_or_fail` with backoff, budget deferral) guarantees eventual
execution attempts only for jobs that exist in the outbox.

Historical note: before the atomic commit, a failure between Security
and Exposure persistence left an orphaned Security assessment that the
retry duplicated (identical `input_content_hash`, distinct id).
Estimation populations and per-content analyses should still deduplicate
by `input_content_hash` (within child + chat) for pre-atomicity rows.

### Failure backoff (queue-starvation guard)

A chat whose analysis fails is rescheduled via the existing
`defer_analysis` mechanism to now + 300s
(`analysis_failure_backoff`). Without it, a persistently failing chat
keeps its original past-due schedule and permanently occupies the head
of every `list_due` poll (`ORDER BY next_analysis_at`, LIMIT n),
starving healthy chats once at least `limit` chats fail. Retries
continue at the fixed cadence; `asyncio.CancelledError` still propagates
without a backoff.

### Straggler re-anchoring (out-of-order arrivals)

When the capped window (last `GUARD_SIMPLE_MESSAGE_CAP` messages of the
day ending at the batch boundary) cannot contain the oldest selected
pending message — a late out-of-order arrival behind ≥ cap newer
same-day messages — the builder reduces the batch to that straggler and
re-anchors the window at it: the straggler, as the boundary's maximum
tuple, is always inside the reloaded capped window, and the dropped
pendings anchor the next batch. Every pending message is eventually
processed; the processor's analyzer-input integrity check
(`GuardProcessingIntegrityError`) remains the backstop. The 40-new /
50-total caps, same-local-day scope and chronological ordering are
preserved; the straggler itself is analyzed with only the same-day
context at or before it.

### Advisory-lock acquisition cancellation safety

The per-chat analysis lock wraps its acquisition in a guard: any
exception (including `CancelledError`) before the grant outcome is
known best-effort-invalidates the connection, so a connection that may
still hold a session-scoped `pg_try_advisory_lock` can never return to
the pool. Unlock failures and interrupted unlocks were already covered;
the acquisition race was reproduced via fault injection and closed.

## Newsletter Guard (third analyzer — one-way channels)

`@newsletter` chats are routed exclusively to the Newsletter analyzer
(`services/guard_newsletter_analyzer.py`, prompt `newsletter-v2-categories`)
when `GUARD_NEWSLETTER_ANALYZER_ENABLED=true` — Newsletter REPLACES the Security
analysis for channels, it never runs alongside it. Routing is a
deterministic JID-suffix branch in `GuardSimpleAnalysisWorker` (a newsletter
processor is wired only when the flag is on; off = byte-identical existing
behavior). Scheduling arms at ingestion on a channel-specific quiet period
(`GUARD_NEWSLETTER_QUIET_PERIOD_SECONDS`, default 3600 s — the maximum
analysis delay; the earliest-deadline COALESCE keeps the per-message delay
bounded) and otherwise reuses the Baseline B caps, day-scoped windows,
checkpoint, backlog draining and failure backoff unchanged.

Content-incident contract (deliberately not Security child-role semantics):
binary `parent_should_know` + `summary` (parent-facing Hebrew, delivered
through the Incident Tracker template) + `reason` (internal) +
`evidence_message_ids` + a supplementary nullable `category` (exactly one
primary harm category on true decisions, null otherwise — telemetry only;
the binary decision is independent of the classification); no `child_role`,
no identity gate, and **no child name serialized into the LLM input**
(senders stay pseudonymous — channels carry no push names). Operational
deferrals stay at the backend boundary (`GuardNewsletterProcessor`):
empty-context and media-deferral nulls are never enrolled for judgment.

Persistence: `guard_newsletter_assessments` (migration `0080`, exposure
precedent; no child-role/identity columns) committed atomically with its
judge outbox job and the checkpoint by `commit_newsletter_outcome` on the
shared repository — identical invariants to the Security arm. Incidents flow
through the shared Incident Tracker as `alert_type='newsletter'` (same
NEW/SAME/ESCALATION, 24 h auto-close, recurrence linking; matching key
(child, channel, alert_type)). Newsletter notifications are
**interaction-neutral by construction**: the fixed 360dialog template copy
(`guard_newsletter_alert_he`, plus the feedback-enabled
`guard_newsletter_alert_he_v2` with כן/לא quick replies under the existing
v2 feedback-template convention — both submitted via
`scripts/create_guard_newsletter_alert_template.py`) never claims the child
read, opened, or interacted with the content, and the analyzer prompt
contractually forbids interaction claims in the summary. The tracker is REQUIRED when the
newsletter flag is on — startup fails loudly otherwise (no silent
assessment processing without alert delivery). Parent feedback
(`guard_type='newsletter'`), the review loop, the newsletter judge
(`guard-newsletter-judge-v1`, binary corrections — the corrected decision
is a strict boolean, bare null corrections are unrepresentable), judge
sampling (`GUARD_NEWSLETTER_JUDGE_SAMPLE_RATE`, default 1.0), the
agreement matrices, and representative review sampling all extend the
existing per-guard-type machinery.

## Newsletter Guard V2 (per-post analyzer — pinned GuardMyTeen runtime, default off)

`GUARD_NEWSLETTER_ANALYZER_V2_ENABLED=true` (requires
`GUARD_NEWSLETTER_ANALYZER_ENABLED=true`) routes `@newsletter` chats to
the V2 pipeline INSTEAD of the v1 newsletter arm: every channel post is
an independent broadcast item with its own decision, consumed from the
finalized GuardMyTeen Newsletter V2 runtime (architecture B — one
model, independent per-post decisions, prompt
`newsletter-v2-single-v0.3.2`, owner-approved batch size 10) through
the immutable `guardmyteen_ai` Git commit pin in `pyproject.toml`
(`f7b1019…` — the v0.3.2 newsletter-only prompt upgrade on top of
`d386fa7…`, which merged the Newsletter V2 line, the
identity-pseudonymization line, the partial-pseudonymization policy
and the immutable-context-anchor fix 0d345fa: identity-plan mentions
anchored to previous (immutable) context messages are refused locally
under the partial policy instead of holding the batch. The v0.3.2
upgrade leaves cognitive and identity runtime code unchanged; see
`services/guard_newsletter_v2.py`
`NEWSLETTER_V2_PACKAGE_REVISION`, asserted against pyproject in tests).
GuardMyTeen owns the AI runtime, prompts, contracts and semantic
validation; Echo owns evidence collection, orchestration, persistence
and notifications. Echo never reimplements the analyzer or its prompts
(the adapter maps evidence onto the finalized contracts
`guardmyteen_ai.newsletter_v2.contracts` and maps results back onto
original messages; the pinned runtime derives evidence availability
deterministically from the supplied retrieval states).

- **Link inspection** (`services/newsletter_link_inspector.py`): every
  URL is extracted from post text, captions and supported document
  text, with stable per-post link references (the 1-based order of
  first appearance in the post's immutable content — refs `M{i}:L{j}`
  per analysis request). Destinations are fetched through the ONE
  shared SSRF-safe fetcher (`services/safe_fetch.py` — see
  `docs/architecture/media-enrichment.md`); supported kinds are
  webpages (bounded title/description/text plus up to 2 relevant
  preview images per link via the existing vision path), public social
  pages, WhatsApp/Telegram public previews, direct images, videos and
  documents (reusing the existing media enrichment summarizers).
  Never joins channels, never authenticates, never executes scripts.
  Budgets per analysis window: up to 10 new links
  (`GUARD_NEWSLETTER_LINK_MAX_NEW_PER_WINDOW`), fetch concurrency 4,
  up to 2 images per link and 4 new image inspections
  (`GUARD_NEWSLETTER_IMAGE_INSPECTIONS_PER_WINDOW`). Budget exhaustion
  creates retryable work (`deferred_budget`), never silently discarded
  evidence. Bounded retries with exponential backoff
  (`GUARD_NEWSLETTER_LINK_MAX_ATTEMPTS`, default 5); deterministic
  failures (unsafe destination, too many redirects, size overflow) and
  exhausted attempts become terminally `inaccessible` — never a
  negative decision, never an alert.
- **Media evidence**: reuses the existing media enrichment
  infrastructure (image/video/audio transcription enrichments map onto
  the contract's `media_evidence` with available/pending/unavailable
  states); the V2 enrichment service disables the LINK_SUMMARY path so
  links are inspected exclusively by the LinkInspector. Newsletter
  content is exempt from pseudonymization (original text, captions and
  enrichment flow to the runtime as-is; the stable-mode privacy
  boundary is never applied to `@newsletter` chats).
- **Per-post persistence** (migrations `0095`/`0096`):
  `newsletter_post_links` (per-child, per-post link records with retry
  scheduling) and `newsletter_post_assessments` (one row per child,
  chat, post). Persisted operational states: `fully_assessed`,
  `partially_assessed` (decision stands on available evidence; some
  evidence terminally missing), `awaiting_evidence` (retryable missing
  evidence — the post is NOT marked Guard-processed and stays eligible
  for reevaluation when new evidence arrives; re-analysis is gated by
  an evidence-state hash so unchanged evidence is never re-analyzed),
  `terminally_unavailable` (nothing analyzable; never a negative,
  never an alert) and `semantically_unresolved` (the analyzer could
  not produce valid decisions after
  `GUARD_NEWSLETTER_V2_MAX_ANALYZER_ATTEMPTS` attempts — persisted for
  human review, never a negative, never an alert, no automatic
  retry). One post's result never affects another post's retry
  eligibility. Retries survive restarts and day boundaries (state in
  Postgres; the chat reschedules to the earliest evidence retry).
- **Privacy-safe shared link cache** (`newsletter_shared_link_cache`,
  migration `0095`): cross-child sharing of PUBLIC link-inspection
  results only, behind an eligibility screen (credential-bearing URLs,
  sensitive query parameters, high-entropy access tokens, personal
  deep links such as `wa.me`, WhatsApp invite links and Telegram
  join-invites are never shared — they are still inspected per
  child). Records carry no child-specific information (no child, chat
  or message columns), are keyed by (URL fingerprint, inspection
  version — version-based invalidation) and expire after 7 days
  (success) / 24 hours (failure); expiry means miss plus refresh on
  the next write. Shared full-post analysis caching is NOT
  implemented.
- **Window aggregation** preserves the existing window-level
  notification contract: only decided-positive posts aggregate (at
  most one notification per window through the existing Incident
  Tracker, templates, parent feedback and 24-hour lifecycle; matching
  key (child, channel, `alert_type='newsletter'`)); the union of
  supporting message IDs is preserved; the harmful-post count appears
  in the deterministic Hebrew summary (interaction-neutral by
  construction — only what the channel published). A window containing
  only pending or unresolved posts generates no alert. Late evidence
  triggers a later assessment through the existing incident
  deduplication mechanism. The window assessment (with the aggregated
  binary decision, primary category and union evidence) persists in
  `guard_newsletter_assessments` exactly like v1, so the newsletter
  judge, agreement matrices and feedback loops extend unchanged.
- **Atomic commit** (`commit_newsletter_v2_outcome` on the shared
  repository): per-post results, the aggregated window assessment,
  its judge outbox job, the processing checkpoint (completed posts
  only — awaiting posts stay Guard-unprocessed) and the
  awaiting-evidence reschedule persist in ONE transaction; a failure
  rolls back everything and the retry starts clean.
- **Observability**: one billable `ai_usage_events` row per actual
  model call (operation `guard_newsletter_v2` via a passive provider
  wrapper, plus `media_image` rows for link image inspections);
  `newsletter.link.inspection` pipeline events (status, content kind,
  cache hit, attempt, duration — never URLs); per-window dimensions
  (post-state counts, link/cache stats, model calls, p50/p95 call
  latency) on `guard.analysis.completed` (analyzer `newsletter_v2`)
  and the assessment diagnostics; an Ops Center `newsletter_v2`
  section reports link-inspection success/failure and cache-hit rates,
  post states, recovery counts, window stats and analyzer costs (see
  `docs/operations/ops-center.md`).

Flag-off behavior is byte-identical to the v1 newsletter arm (the V2
processor is constructed only when both flags are on; `None` keeps the
worker identical). Do NOT enable V2 in production without explicit
owner approval.

## Universal Analyzer (fourth arm — mode switch, default legacy)

`GUARD_ANALYSIS_MODE=universal` routes non-newsletter chats to the frozen
GuardMyTeen Universal Analyzer (`services/guard_universal_analyzer.py`,
prompt `universal-intent-general-he-v2` — group chats run its
`-exposure-threshold` variant, below — model pinned by
`GUARD_UNIVERSAL_LLM_MODEL`, default `gpt-6-luna`) — **one LLM call per
eligible batch** replacing the Security and Exposure analyzers. The default
`legacy` keeps the existing analyzers byte-identical; invalid values and
`universal` without `GUARD_SIMPLE_ENABLED` fail startup loudly. Mutual
exclusion is by construction: in universal mode the legacy analyzers are
not instantiated (worker wiring in `app/main.py`; the worker's
`_process_universal_locked` branch mirrors the newsletter precedent).
Newsletter routing is unchanged in both modes.

- **Frozen candidate**: the `intent-general-he-u2` arm ported
  byte-identically from `guardmyteen_ai` (`intent-general-he` plus exactly
  one appended instruction — `Do not attribute another participant's
  statements or experiences to the monitored child.`); prompt and schema
  digests are asserted in tests. The transport replicates the evaluated
  experiment exactly: OpenAI **Responses API**, `store=false`, strict
  `json_schema` structured output named `analysis_decision`, no
  temperature/token-limit overrides, 60 s bound. Output:
  `parent_should_know`, `reason`, `evidence_message_ids`,
  `parent_message` (Hebrew, mapped directly to `summary`), and
  `notification_type` (`security` = the incident directly concerns the
  monitored child; `exposure` = the child is exposed but not directly
  involved; `null` on negatives — a relationship distinction, never
  severity).
- **Channel-specific prompt selection** (evaluated exposure-threshold arm):
  private chats keep the frozen `intent-general-he-u2` prompt byte-identically
  (`universal-intent-general-he-v2`); group chats run the same prompt with
  exactly one additional appended sentence — `Exposure to inappropriate
  content does not necessarily warrant notifying the parent.` — under the
  distinct prompt version `universal-intent-general-he-v2-exposure-threshold`.
  Selection uses the authoritative chat type that also drives the 5/10
  context limits (the JID-suffix classification), and the analysis run
  records the prompt actually sent: both mapped assessment rows carry the
  per-analysis `prompt_version` and `diagnostics.prompt_sha256`, judge
  snapshots carry `analyzer_prompt_version` plus the exact channel prompt
  as `analyzer_policy`, and the `guard.analysis.completed` event metadata
  includes `prompt_version`. No other prompt text, schema or request
  parameter changes; one LLM call per batch in both channels.
- **Conversation Builder V2** (`services/guard_universal_payload.py`)
  derives the model input from the **unchanged** durable window:
  `latest_messages` = the selected pending batch; `previous_messages` =
  the chronologically immediately-preceding same-day messages before the
  first batch message, capped at 5 (private) / 10 (group); interleaved
  previously-processed messages inside the batch span are excluded.
  Short ids `M1..Mn` map reversibly to the persistent UUIDs; the
  monitored child is the explicit `"{child name} (monitored child)"`
  sender (direction-derived, never name-inferred); other participants are
  pseudonymous `P1..Pn` (in `GUARD_IDENTITY_MODE=stable_pseudonymized`
  the incoming identity passes through verbatim instead — see the
  participant identity mode section); `is_saved_contact` is explicit
  `null` (Echo has
  no saved-contact source; no WAHA calls). `local_datetime` is the batch
  boundary's local time. Every pending message is in `latest_messages`
  (`GuardProcessingIntegrityError` otherwise).
- **Deterministic output validation** (violations are operational failures
  — bounded retry, never negative decisions): non-blank reason, unique
  evidence, evidence ⊆ input, positive ⇒ ≥1 evidence in `latest_messages`
  (the evaluated engine contract), route consistency (`notification_type`
  present exactly on positives), parent-message presence (non-blank on
  positives, `null` on negatives), and Hebrew compliance on positives
  (deterministic Hebrew-glyph check enforcing the prompt's own
  instruction; measured violation rate 0/57 across the recorded Gold,
  traffic and held-out runs).
- **Compatibility adapter** (`services/guard_universal_adapter.py`): one
  decision maps to a Security-mapped `SafetyAssessment` AND an
  Exposure-mapped `ExposureAssessment`, **both persisted for every
  Universal batch including private chats**, committed atomically with
  the checkpoint through the unchanged `commit_batch_outcome`. Mapping:
  security positive → (True, False); exposure positive → (False, True);
  negative → (False, False); operational failures propagate (nothing
  persisted, worker backoff). No fabricated values: `category` null
  (permitted by the existing CHECK constraints), `child_role` `unknown`,
  `summary` = the parent message exactly when positive, evidence resolved
  to UUIDs. **No database migration.** Both rows share
  `diagnostics.universal_decision_id` (two rows ≠ two analyzer executions)
  and the section split (`previous_message_ids`/`latest_message_ids`).
- **Input hash & snapshots**: `input_content_hash` is the sha256 of the
  exact serialized Universal model input (not the legacy window hash) —
  identical retries dedup, completed enrichments/grown context get new
  immutable rows. The feedback-review resolver reconstructs Universal
  inputs from `messages`/`message_enrichments` + the diagnostics section
  split and verifies against the stored hash (`verified` on match,
  `incomplete` otherwise); judge snapshots remain the byte-exact primary
  source. `sanitize_conversation_snapshot` pseudonymizes the Universal
  format (child name in `context.monitored_child_name` and in the
  `(monitored child)` sender replaced with the `monitored-child` label).
- **Backend gates preserved** (identity gate applied pre-call — the
  frozen contract requires the child name; media deferral pre- and
  post-call identical to legacy semantics; pending-integrity invariants).
- **Judges**: both judges stay enrolled in universal mode with the exact
  per-channel analyzer policy (the frozen `intent-general-he-u2` prompt;
  group batches carry its exposure-threshold variant) and the exact
  Previous/Latest input
  (`analyzer_output.evidence_message_ids` carries the short ids the model
  cited; `_validate_evidence`/`short_id_view` read both input formats).
  The exposure judge is enrolled for groups only — private-chat Exposure
  assessments are reported unjudged and excluded from judge-based PPI
  estimates until compatibility is validated. Judge agreement for
  universal populations is reported separately (the agreement matrix and
  evaluation listing accept an `analyzer_mode` filter — `legacy` /
  `universal` / default mixed — segmenting on the `universal-` prompt
  version namespace), never presented as Universal accuracy, and never
  overrides analyzer decisions.
- **Telemetry**: `ai_usage_events.operation='guard_universal'` (Responses
  API usage incl. `input_tokens_details.cached_tokens` mapped); one
  `guard.analysis.completed` pipeline event per batch with
  `analyzer=universal`; Ops Center whitelists include the operation.
- **Notification routing**: security positives deliver
  `guard_security_alert_he` (`guard_parent_attention`); exposure positives
  deliver `guard_exposure_alert_he` (`guard_exposure_alert`) with the
  group-name-prefixed body. **Private-chat exposure never uses the
  group-specific exposure template copy** — it renders through the
  personal-safety template (`guard_security_alert_he`, overridable via
  the tracker's `exposure_private_template_name`) with the plain Hebrew
  summary, while the incident stream, dedup key, feedback routing and
  `kind` stay `exposure`. The chat type is derived from the JID suffix
  (the ingestion/builder classification); unknown ids keep the legacy
  group template. Negatives deliver nothing.

## Cognitive Analyzer (fifth arm — pinned external package, default off)

`GUARD_ANALYSIS_MODE=cognitive` replaces the Universal arm's analyzer
with the pinned `guardmyteen_ai` package's `CognitiveAnalyzer`
(`services/guard_cognitive_analyzer.py`; dependency pinned to commit
`979a50c764a60157f89c4f4d10863891d5c0f8cf` in `pyproject.toml` —
installed only on Python ≥ 3.12 via an environment marker, production
and CI run 3.13). `cognitive_shadow` evaluates the same runtime
alongside the authoritative Universal analyzer without generating
additional notifications; `universal` (the arm default) and `legacy`
(the mode default) keep the existing behavior byte-identically. Mode
switching is a pure environment change — immediate rollback without a
code deployment. **Not activated in production** — cutover requires
explicit approval.

- **Runtime reuse**: one process-wide `httpx.AsyncClient`,
  `OpenAIProvider` and analyzer instance are constructed at startup and
  shared across batches (the package bounds concurrent provider calls
  with one semaphore per analyzer instance); the client closes on
  shutdown. Configurable: `GUARD_COGNITIVE_LLM_MODEL` (default
  `gpt-6-luna`), `GUARD_COGNITIVE_TIMEOUT_SECONDS` (300),
  `GUARD_COGNITIVE_MAX_CALLS` (250, per batch),
  `GUARD_COGNITIVE_MAX_CONCURRENCY` (8).
- **Input**: the analyzer consumes the exact existing
  `UniversalInput.serialized` envelope unchanged — same Conversation
  Builder V2, batching, quiet periods, day-scoped windows, context
  limits and pending-message integrity invariants (the package
  re-validates the envelope: channel, monitored-child identity, id/sender
  format, window sizes). Newsletter routing is unchanged in all modes.
- **Output compatibility**: a `ready` run's decision maps onto the
  existing `UniversalGuardOutput` contract (positives always route
  `security` — the cognitive policy addresses harm to the monitored
  teenager; independent environmental exposure detection is out of
  scope and no Exposure alerts are inferred) and passes the existing
  deterministic validation and evidence mapping through the unchanged
  compatibility adapter; the processor persists both mapped rows via
  the unchanged atomic commit. The Echo adapter version
  (`2026-12-21.1`) and the package analyzer version
  (`cognitive-v1-hebrew-draft`, also the `prompt_version` namespace)
  keep analyzer populations distinguishable.
- **Content eligibility upstream of the analyzer** (Echo-side, the
  2026-12-25/26 production incident fix): contentless pending messages
  (empty/whitespace text, unsupported events with no text, terminal
  enrichments with no usable text) never reach the Cognitive Analyzer —
  see the content-eligibility bullet under Baseline B. The incident's
  56 failures were 54 contentless-batch attempts (the analyzer received
  an empty latest message and the mapping stages produced degenerate,
  validation-failing output) plus 2 genuine technical failures on real
  text, which remain visible and retried. Echo's adapter is prepared to
  consume the structured failure-code taxonomy
  (``cognitive_failure_codes`` — every failed validation rule;
  ``cognitive_failure_details`` — mapping diagnostics) from the revised
  AI package when its new pin lands; with the current pin those marker
  keys stay absent and the generic ``cognitive_failure_code`` remains
  the surface.
- **Non-ready statuses are never negatives — split by semantics**:
  `requires_review` is a VALID but unresolved policy outcome (the
  pipeline completed; the frozen policy could not reach a sufficiently
  confident decision — semantic uncertainty, not a technical failure):
  the processor persists it as an operational-null pair carrying the
  existing ``semantic_uncertainty`` diagnostics marker (so the Ops
  Center's semantic-uncertain null bucket, telemetry and null-kind
  classifications surface it), committed atomically with the checkpoint
  through the unchanged ``commit_batch_outcome`` — the batch is marked
  processed and is NOT automatically retried (genuinely new messages
  trigger a new analysis normally), no notification is sent (the
  tracker skips null decisions), and the rows never enter binary
  quality-metric denominators. The rows preserve the input message
  ids, section split and content hash so the feedback-review resolver
  can reconstruct the exact analyzer input for later authorized human
  review; they deliberately carry NO media-retry diagnostics (the
  media-deferral commit path would otherwise defer instead of marking
  processed). `partial_alert` (an established alert decision with
  invalid stage outputs), `invalid_draft` (message generation failed
  on a positive decision) and `unresolved` (provider failures,
  deadlines, budget exhaustion, invalid outputs) remain technical
  failures that raise `CognitiveAnalysisError`: nothing is persisted,
  no message is marked processed, the worker's failure backoff (fixed
  300 s cadence) retries, and no notification is sent — an established
  alert decision is preserved in the pending batch until it delivers
  or fails loudly, never silently discarded. There is never a
  per-decision fallback to the Universal analyzer.
- **Shadow mode** (`cognitive_shadow`): the Universal analyzer stays
  authoritative (decisions, notifications, judges, checkpoint); the
  cognitive run is recorded as dimension-level `cognitive_shadow`
  diagnostics on the committed assessments plus `guard_cognitive` usage
  rows and `cognitive_shadow_*` event metadata — never any additional
  notification, incident or assessment row. Shadow failures never break
  the authoritative batch.
- **Judges**: cognitive-mode batches are NOT enrolled for the legacy
  Security/Exposure judges — those judges are contracted to the
  Universal/legacy analyzer policies, and their verdicts on cognitive
  decisions must never be presented as cognitive accuracy. The
  situation-level Cognitive Judge (next section) provides the
  judge-based coverage for cognitive populations instead. Shadow mode
  keeps the universal judge enrollment unchanged. The representative
  sampling / PPI estimation infrastructure is unchanged and covers
  universal/legacy populations; cognitive populations are excluded
  from the binary sampling frame and quality estimates.
- **Observability** (dimensions only — never conversation content,
  prompts, stage inputs or generated drafts; the package's `trace` is
  never requested): a passive instrumentation layer wraps the provider
  handed to the pinned runtime (the package's meter sits above it — no
  package change) and records one billable ``ai_usage_events`` row per
  actual model call (operation ``guard_cognitive_stage``: stage, actual
  model, tokens when reported, duration, outcome, calculated cost,
  ``parent_invocation_id``, execution mode, channel) as each call
  completes — including calls made before a batch fails or times out.
  One additional non-billable ``guard_cognitive`` row per batch
  (``ledger_role='batch_marker'``) carries the batch dimensions —
  analyzer version, pinned package revision, frozen per-stage prompt
  hashes, effective models, final policy decision, runtime status,
  end-to-end latency, calls per stage and failure codes — with no cost
  and no token columns (batch totals in ``usage_details``), so aggregate
  and per-call usage never double count (historical pre-change marker
  rows keep their recorded costs; non-billable markers are excluded from
  provider-call counts, unknown-cost counts, latency metrics and the
  monthly projection eligibility). Telemetry is exception-guarded and
  best-effort: it can never affect analyzer decisions or error
  propagation. Per-batch taxonomy dimensions — severity and likelihood
  correlated by situation and harm identity (harm ids are
  situation-local and the situation derives from the stage schema's
  evidence-window enum, including the single-message-situation form
  where pydantic serializes the one-id Literal as ``const`` rather than
  ``enum``, so repeated ids across situations never cross-pair; a
  failed assessment side records NULL, never a fabricated value),
  per-situation identity/reality/communication-mode label counts —
  flow into both mapped assessments' diagnostics (``cognitive_*``
  keys) and the batch marker's ``usage_details``; the frozen
  deterministic policy is never recomputed by Echo. The Guard Overview
  correlates already-persisted harm records by harm identifier within
  each batch — a split severity-only/likelihood-only pair merges into
  one harm only when the batch analyzed a single situation (where the
  harm id is provably unique, reconciling the historical pre-fix rows
  where single-message situations persisted each assessment side as
  its own one-sided record); in a multi-situation batch the same id
  may belong to different situations, so one-sided records stay
  separate incomplete harms, and a genuinely-missing side stays
  unknown — distinct from the analyzer's explicit ``uncertain``
  label. Situations inside technically-failed attempts report their
  harm status as unknown, never "without harms". The
  ``guard.analysis.completed`` event carries ``analyzer=cognitive``
  plus ``cognitive_*`` metadata. Ops Center renders the cognitive
  runtime panel, the per-stage cost/latency/failure breakdown,
  policy-outcome distributions (technical failures separate from
  semantic uncertainty) and the Guard Overview's reconciled
  analysis/situation/harm summary plus harm taxonomy
  (deduplicated across the two mapped assessment rows per batch; label
  values derive from the pinned runtime schemas via
  ``guard_cognitive_taxonomy.py``, contract-tested). Known telemetry
  limitations: per-call cached tokens are unavailable at the provider
  interface (NULL — the missing interface is a ``cached_input_tokens``
  field on the package's ``Completion``; a separate coordinated change
  would be required — usage is never inferred); retries are not
  countable (no stable batch identity is persisted and normal
  subsequent-message batches in the same chat are not retries — failed
  batches, retried by the worker's fixed backoff, are the retryable
  signal); in-flight calls cancelled by the batch deadline are recorded
  as attempts with unknown usage and no fabricated cost, via persistence
  isolated from the deadline path.
- **Worker lifecycle considerations**: the per-chat advisory lock and
  sequential per-poll chat processing are unchanged; a cognitive batch
  holds its chat's lock for up to `GUARD_COGNITIVE_TIMEOUT_SECONDS`,
  and `run_once` processes due chats sequentially, so one slow batch
  delays other due chats within the same poll — bounded by the timeout
  configuration. Concurrent workers remain safe through the unchanged
  per-chat lock plus idempotent marking.

## Cognitive Judge (situation-level LLM reviewer, default off)

`GUARD_COGNITIVE_JUDGE_ENABLED` (default false) adds a critical
reviewer of the Cognitive Analyzer's reasoning — never an independent
analyzer or a duplicate cognitive pipeline (`services/
guard_cognitive_judge.py`). One judge invocation per **completed
situation** (including no-harm and `requires_review` situations;
situation discovery is out of scope — the judge receives
already-discovered, mapped situations with stable situation keys and
situation-local harm ids).

- **Contract**: the judge sees the analyzer's original outputs — the
  situation's isolated staged conversation (byte-exact input the
  analyzer stages received), monitored-child/participant identities,
  reality, communication mode, identified harms with supporting
  evidence, per-harm severity/likelihood and the recorded policy
  outcome, plus the pinned runtime's own frozen stage prompts and
  deterministic policy table (built from the installed package — no
  alternative taxonomy). Output is a strict pydantic schema:
  per-intermediate-stage feedback (agreement, expected correction,
  reasoning, evidence message ids), an independent final judgment
  (`alert` / `no_alert` / `review`), a final explanation and the
  responsible stages for disagreements. A deterministic validator
  enforces exactly one feedback item per reviewed stage instance,
  harm-id scoping, correction rules, responsible-stage pairing, and
  that full-stage agreement forces the final judgment to equal the
  analyzer's situation decision; violations retry like technical
  failures. Model/prompt versions: `guard-cognitive-judge-v1` judge
  prompt, `guard_cognitive_judge` ledger operation, shared judge
  budget/lease/queue env.
- **Reuse**: the existing judge outbox end-to-end — `guard_judge_
  evaluations` rows with `guard_type='cognitive'` and a
  `situation_key` discriminator, enqueued atomically with the mapped
  assessments in `commit_batch_outcome`, claimed with `FOR UPDATE SKIP
  LOCKED` + leases, bounded retries, daily-budget reservation/
  deferral, retention sweep, LangSmith annotation-queue routing
  (potential-missed / disagreement / random-audit), and
  `AiUsageRecorder` cost accounting. The Guard Overview shows the
  situation-level 3×3 (alert/no_alert/review) agreement matrix with
  per-stage agreement rates, clickable cells and drill-downs through
  the shared evaluations browser and investigation panel
  (per-stage feedback, expected corrections, final decisions, human
  feedback with `alert/no_alert/review` ground truth).
- **Never blocks or influences production alerts**: the judge runs
  asynchronously after the analyzer commits. Enrollment is best-effort
  and fully isolated — job-build failures (policy serialization,
  malformed payloads) and enqueue failures (savepoint-contained in
  `commit_batch_outcome`) never prevent the authoritative analysis
  persistence or parent alerts; trace payload extraction is equally
  best-effort (exception-guarded in the adapter — a failed extraction
  yields no judge payloads and the analysis is unaffected); unenrolled
  situations surface as missing judge coverage instead.
- **Coverage accounting**: each cognitive batch persists a
  `cognitive_situation_count` dimension (a count, never content),
  computed from the run trace's own completed units — independently of
  judge payload extraction, which additionally requires each unit's
  isolated staged conversation — so a unit the payload builder skips
  (or an extraction failure) still counts. The matrix reports judge
  coverage against ALL completed situations — judged / completed, with
  enrolled and never-enrolled counts — so enrollment failures or
  sampling below 100% (`GUARD_COGNITIVE_JUDGE_SAMPLE_RATE`, default
  1.0) shrink the coverage number instead of silently shrinking the
  population.
- **Agreement semantics**: a persisted, valid final judgment counts
  regardless of its LangSmith queue delivery state (`queue_pending`
  and even terminal queue-stage failures keep the judgment in the
  semantic population — delivery is operational, not semantic). Only
  technical/operational exclusions exist: execution failures, skipped
  jobs, missing judge results (pending), missing assessments and
  incomplete judge results; they are reported separately and never
  counted as agreement or disagreement. Every matrix cell, per-stage
  disagreement count and exclusion count reconciles exactly with its
  drill-down (the same latest-per-situation population, restricted to
  non-excluded situations for cell/stage drills). Agreement is NOT
  accuracy — the judge is itself a model under evaluation.
- **Population isolation**: cognitive evaluations are excluded from
  the binary judges' agreement matrices, evaluations browser, verdict
  trends, review-sampling sweep and regression-candidate derivation
  (cognitive ground truth is the three-valued situation decision and
  never feeds the binary candidate flow).
- **Trace collection**: the pinned package's opt-in `include_trace` is
  requested only when the judge is enabled in cognitive mode, and the
  trace flows exclusively into judge job snapshots (the
  same retention-bound, operator-governed surface the binary judges
  use) — never diagnostics, telemetry or events. The
  dimensions-only telemetry invariant is otherwise unchanged.
- **Database**: migration `0087` adds the NOT NULL `situation_key`
  ('' server default — legacy rows keep the empty situation key) and
  replaces the 4-column unique constraint with a same-named 5-column
  constraint (child, guard type, assessment, judge prompt version,
  situation key), preserving the deployed worker's
  `ON CONFLICT ON CONSTRAINT guard_judge_evaluations_assessment_key`
  enqueue form across a rolling deploy; binary dedup semantics are
  unchanged, and the migration is additive/backward-compatible
  (deploy before enabling the flag).

## Incident Tracker

- `IncidentTracker` provides semantic deduplication for parent notifications
  using the `IncidentMatcher` (LLM) and the `alerted_incidents` table.
- Feature flag: `GUARD_INCIDENT_TRACKER_ENABLED` (defaults `false`).
- **Incident category telemetry** (migration `0081`): `alerted_incidents`
  carry a nullable `category` copied from the creating assessment's primary
  harm category (Security/Exposure/Newsletter analyzers all populate it;
  pre-`0081` rows stay null and are never backfilled). A NEW incident and
  every recurrence record capture the current assessment's category;
  SAME and ESCALATION updates deliberately preserve the original category.
  The category is telemetry only — it never participates in incident
  matching, deduplication, or notification decisions.
- When enabled, the tracker uses the existing `PostgresUnitOfWork` to
  atomically persist the incident and its scheduled actions in a single
  transaction. A PostgreSQL advisory lock (`pg_advisory_xact_lock`) is
  acquired on the UoW session and held until commit, preventing concurrent
  workers from creating duplicate incidents.
- When the tracker is active, legacy `reconcile_pending` in
  `ParentAttentionDeliveryService` and `ExposureDeliveryService` is skipped
  by the worker to avoid duplicate alerts from the old evidence-diff
  delivery path.

### Cutover policy

- Before enabling `GUARD_INCIDENT_TRACKER_ENABLED`, drain pending legacy
  delivery records (`parent_attention_outcomes`, exposure outcomes). The
  tracker does not process these; once enabled, only
  `IncidentTracker.reconcile_pending` runs (which is a no-op for the pilot).
- Enable the tracker only after the Postgres integration tests pass
  (`tests/persistence/test_postgres_incident_tracker_concurrency.py`).

### Pilot limitation (accepted)

- For the pilot, if scheduling fails, the UoW transaction rolls back (no
  incident, no schedule) and the error is logged. There is no reconciliation
  or retry queue — the alert may be missed if no new assessment arrives.
  This is an explicitly accepted limitation, not a bug to silently fix.

## Guardian consent audit & privacy policy versioning

- Consent presentations are durable: every authorization message is preceded
  by persisting a `guardian_consent_challenges` row (migration `0070`) that
  binds guardian, child, enrollment (`guardian_child_links.id`), and the
  exact policy + message versions shown. The WhatsApp button callback is
  `onboarding:authorize:<challenge_token>` (stable command namespace).
- Acceptance is transactional:
  `GuardianConsentRepository.authorize_with_consent` validates + consumes
  the challenge, inserts the append-only `guardian_consents` record
  (migration `0069`) — copying the PRESENTED versions from the challenge,
  never the currently-deployed constants — and authorizes the
  guardian-child link in ONE Postgres transaction (row-locked on the
  challenge). Concurrent clicks serialize; duplicate `provider_event_id`s
  are only valid against the same challenge + enrollment;
  missing/superseded/consumed/mismatched challenges and legacy token-less
  buttons fail closed with a fresh consent request. Never authorize based
  on "the latest pending enrollment".
- One OPEN challenge per enrollment is a database invariant (migration
  `0071`, partial unique index + create-retry) — a guardian never holds two
  live consent buttons for the same enrollment. Presentation-vs-acceptance
  and revocation-vs-acceptance races converge safely (row-locked).
- Guard-flow QR buttons are enrollment-bound
  (`onboarding:show_qr:<child_user_id>`) and the handler verifies the
  requester's guardianship before provisioning; token-less legacy buttons
  keep the old resolution for rolling deployments. WAHA pairing QRs and
  disconnect notices for an enrolled child are delivered to the AUTHORIZED
  REQUESTING guardian (in-memory pairing-requester hint, re-verified at
  delivery; fallback: most-recently-authorized guardian). Never to an
  unauthorized guardian, never to the child — with no authorized guardian
  the message is dropped.
- An unwired `guardian_consents` repo fails closed at both presentation and
  authorization. Provisioning gates in `start_pairing`, `show_pairing_qr`
  and `_resend_qr` refuse QR/session provisioning for pending-unauthorized
  child enrollments. Links authorized before this audit trail are
  grandfathered via `guardian_authorized_at` (no fabricated consent
  records, no forced re-consent); a re-consent strategy for them is a
  separate decision. Re-enrolling a revoked pair RESETS the old
  authorization (fresh consent required); idempotent replays only resume a
  currently-authorized link.
- Authorization copy and policy constants live in
  `services/guard_consent.py`; the message links to the immutable versioned
  policy URL `/guard/privacy/versions/{version}`. The body must stay within
  the WhatsApp interactive message limit (1024 chars) —
  `tests/services/test_guard_consent.py` enforces it. If a future copy
  change exceeds the limit, split into a plain-text disclosure followed by
  a shorter interactive consent request — never drop material disclosures.
- Privacy data-flow/retention audit, launch-blocker implementation plans
  and the launch readiness checklist live in
  `docs/privacy-launch-readiness.md`.

### Privacy policy versioning procedure

When editing `src/echo_v2/app/static/privacy.html`:

1. Copy the current file to
   `src/echo_v2/app/static/privacy_archive/<old-version>.html`.
2. Bump `PRIVACY_POLICY_VERSION` and `PRIVACY_POLICY_SHA256` in
   `services/guard_consent.py`.
3. The drift test (`test_privacy_policy_sha_matches_registered_constant`)
   fails if the file changes without updating the pinned sha.
4. Archived versions are served at
   `GET /guard/privacy/versions/{version}`.

## Stratified representative human-review sampling

Collects statistically valid human labels across the four analyzer–judge
agreement strata (all three Guard types) for production quality
estimation (the stratified PPI-equivalent estimator — see the next
section). PostgreSQL is the single source of truth for labels and
corrections; the Ops Center AI Quality tab and the Guard Overview
"How accurate are we?" section share the review interface.

- Feature flag: `GUARD_REVIEW_SAMPLING_ENABLED` (default `false` — when
  off, no sampling rows are written and the review queue stays empty).
  `GUARD_REVIEW_SAMPLING_FF_RATE` (default `0.05`) controls the
  false/false stratum; any-true strata are sampled at 100%. The
  sampling policy version (`stratified-v1:ff=<rate>`) is recorded per
  row so inclusion-probability changes are distinguishable.
- Sampling frame `guard_review_samples` (migration `0078`): one row per
  judged evaluation — eligible AND excluded. Selection is deterministic
  (SHA-256 over a fixed seed and the stable evaluation identity),
  idempotent, retry-safe, and independent of human labels; selection
  fields are frozen once set (the frame upsert never rewrites decided
  rows). The sweep reuses the agreement-matrix classification rules
  (single-sourced CTE), records every judged evaluation, and drains the
  backlog each run — each evaluation at most once per sweep (transiently
  excluded judgments are reconsidered on every later sweep, never
  re-fetched within one); matrix `sample_missing` reports the
  unprocessed population (coverage is audited, never assumed).
- **Population contract (PR3 estimation semantics)**: the target
  population is the LATEST judgment per assessment, THEN eligibility —
  exactly the agreement-matrix order of operations — restricted to the
  current bounded conversation-window architecture era
  (`GUARD_BOUNDED_WINDOW_CUTOVER`, `guard_review_sampling.py`: the
  production deploy of PR #189, verified from the migration-0079
  backfill stamp at 2026-12-12 03:27:59.995813 UTC; the bounded-window
  change did not bump analyzer versions, so evaluation creation time
  against the cutover — never message counts — is the criterion). The
  service exposes it as `GuardReviewSamplingService.population_projection(guard_type,
  since, until)`, which returns one unit per assessment (latest frame
  row, eligible only, post-cutover) with its own frozen inclusion
  probability and policy version, plus the current human label and the
  recorded analyzer/judge model and version metadata. The default
  review queue (`queue()` — latest frame row per assessment within the
  post-cutover era, then the status filters; `stats()` counts the same
  eligible population), the sampling coverage and the estimator all use
  this one eligible population, so annotation effort is never spent on
  superseded evaluations. Superseded rows (older judgments
  for the same assessment, including labeled ones) are NOT returned and
  their labels are NOT transferred to the current unit — an assessment
  whose current unit is unlabeled is non-response, never a substituted
  observation from a superseded evaluation. Superseded labels stay in
  the frame for audit only. Pre-cutover selections are likewise
  preserved in the frame — never deleted or resampled — and reported
  as excluded (`pre_cutover_selected`); they never enter the default
  review queue or the estimation population. The projection's
  per-stratum counts reproduce the displayed matrix population for
  post-cutover windows (verified by tests).
  Residual caveat: the matrix ranks same-assessment judgments by
  (created_at, updated_at, id) while the projection uses
  (evaluation_created_at, id) — same-assessment evaluations are
  enqueued at distinct times (one per judge prompt version,
  conflict-guarded), so the orderings never diverge in practice; `id`
  is the deterministic final tiebreak.
- **Policy identity is auditable**: `sampling_policy_version` records
  the full selection policy — algorithm family (`stratified-v1`:
  SHA-256 first-8-bytes threshold over `seed:evaluation_id`, any-true
  strata at 100%, FF at the policy rate), the FF probability, AND the
  selection seed. Any change to the rate, seed, or algorithm must bump
  the family prefix. Existing selections are immutable.
- **Timestamp semantics**: `evaluation_created_at` is the judged
  evaluation's creation — what population windows and the FIFO queue
  order on. `selection_decided_at` is when the sampling decision was
  persisted (NULL while the row is still excluded/undecided — e.g. a
  pending judgment first observed as excluded). `created_at` is the
  first frame-row persistence, which can predate the decision. The
  sweep lag between evaluation completion and decision persistence is
  visible and must never be conflated with the population window.
- Labels: blind review in the Ops Center "Representative human review"
  panel (AI Quality tab) and the Guard Overview "How accurate are we?"
  review entry point (both share one frontend implementation and the
  same backend endpoints) — the conversation renders first; analyzer and
  judge decisions, models, and the stratum stay hidden until the initial
  label (`true`/`false`/`insufficient_information`) is submitted; the
  revealed payload then shows both model decisions, their explanations
  and the agreement stratum. The OPTIONAL auxiliary labels (Security
  `category` + `child_role`, Exposure `category`, Newsletter
  `category`) are offered on the same blind form before the reveal —
  explicitly human-validated, never inferred from model outputs,
  following the analyzer contracts (categories label positive decisions
  only; the child role is Security-only); they ride the label event's
  `ground_truth` JSONB (an object WITHOUT a `decision` key — the binary
  decision stays in `human_verdict`, enforced by a DB CHECK) and feed
  regression candidates only — the quality estimator is strictly binary
  and never reads them. Labels and corrections are append-only
  `guard_judge_review_events` rows (sample-keyed
  `representative_review` events — they survive evaluation retention),
  with the latest-label projection on the sample row used for
  estimation. Ad hoc `human_review` events can never become
  representative observations (DB-level CHECK). A label recorded after
  the reviewer saw model outputs for the same conversation (evaluation-
  keyed investigation events on the same assessment predating the
  current label) is EXCLUDED from the blind estimation population as
  non-response — reported in coverage, never changing the sampling
  population or inclusion probabilities; it still becomes a regression
  candidate. Pending samples whose evaluation was deleted by the judge
  retention sweep expire — a review outcome, not a reversal of
  selection; expired samples stay in selected totals and are never
  replaced. Every submitted label immediately refreshes the Guard
  Overview "How accurate are we?" estimates and review counters for the
  section's selected estimation period (computation on read — no worker,
  no cache), so a label for any evaluation inside that period —
  including the default since-cutover population — is visible at once,
  and the page returns to the "Review next sample" entry point (the
  revealed panel stays open below for inspection and post-reveal
  corrections).
- Regression candidates: every valid representative label derives its
  decision-only candidate immediately (derive-on-read — the label
  response carries the candidate outcome); approval and export go
  through the ONE shared candidate lifecycle (see the investigation
  feedback loop section). There is no unapproved export path.
- Privacy: sample rows and representative events carry no conversation
  content and no child identifiers; after evaluation deletion (30-day
  retention or account cascade) they are de-identified metadata
  (retention matrix in `docs/privacy-launch-readiness.md`).

## Guard production quality estimation (stratified, PPI-equivalent)

`GuardQualityEstimationService`
(`services/guard_quality_estimation.py`) estimates analyzer and judge
decision quality against human ground truth from the representative
sample — computed on read (no worker, queue or materialized statistics
table), exposed at `GET /api/debug/guard/admin/quality-estimates`
(admin-gated; period + optional analyzer/judge prompt-version filters)
and rendered in the Guard Overview "How accurate are we?" section. The
default estimation period (`GUARD_QUALITY_DEFAULT_PERIOD`, `all`) is
clamped to the bounded-window architecture cutover, so the default
estimation population is exactly the representative review queue's
population; the Guard Overview section carries its own estimation-period
selector (since-cutover default; 24h / 7d / 30d narrow it, always
respecting the cutover) that is independent of the dashboard-wide
reporting period.

- **Formulation**: with categorical predictions (the analyzer and judge
  decisions) observed on the full population, strata formed by the four
  agreement cells, and constant within-cell inclusion probability,
  prediction-powered inference reduces to the classical
  post-stratified estimator: the estimated confusion counts are the
  census cell counts times the within-cell blind label proportions
  (`N̂(component=c, H=h) = Σ_cells M(cell)·θ̂(h|cell)`). Both the
  analyzer and the judge confusion matrices come from the same
  4×(true/false/insufficient) table; ratio metrics (precision, recall,
  specificity, accuracy, FPR, FNR, F1) are computed from jointly
  estimated confusion quantities via the delta method over the
  independent per-cell multinomial covariances.
- **Insufficient information** is a label category, never converted to
  false: binary metrics condition on determinable ground truth; the
  population-level insufficient-information count is estimated and
  reported separately.
- **Confidence intervals**: within-cell multinomial variance with a
  finite-population correction `1 − r/M` (jointly covering the FF
  Bernoulli selection and review non-response); `r = M` (complete
  review of a census cell) is exact with zero variance; small-sample
  variance smoothing (Jeffreys `(n+0.5)/(r+1.5)` on the variance only)
  keeps a never-fully-agreed cell from fabricating certainty; metric
  intervals use the logit scale inside (0,1) with a clamped-Wald
  boundary fallback; count intervals are Wald clamped at 0. Monte-Carlo
  coverage under the stated assumptions is verified by tests
  (`tests/services/test_guard_quality_estimation.py`).
- **Assumptions** (surfaced with the results): hash selection treated
  as Bernoulli; reviewed units representative within stratum (MAR
  within cell — required whenever review is incomplete; a partially
  completed FIFO queue is not by itself representative); labels are
  fixed unit attributes; blinding (exposed labels are non-response).
- **States**: `unavailable` (no blind labels — nothing fabricated),
  `preliminary` (review incomplete OR permanent non-response present —
  pending samples, expired samples, prior-exposure-excluded labels,
  post-reveal corrections, or eligible evaluations the sampling frame
  has not yet recorded; the MAR-within-stratum assumption is stated)
  and `complete` (every selected unit is a reviewed blind observation
  with no non-response and the frame covers the eligible population).
  A drained review queue is NOT statistical completeness: expired and
  prior-exposure-excluded samples remain non-response. Undefined
  metrics stay undefined.
- **Blind-label semantics**: the estimator uses the INITIAL (first)
  `representative_review` label — the only annotation that can be
  blind, because the reveal happens with the initial label and every
  correction is submitted after it. A post-reveal correction never
  silently replaces the blind ground truth; it is reported in coverage
  (`corrected_labels`) and used by regression candidates. Prior
  exposure is likewise evaluated against the initial label's event
  time (an investigation-surface view after the initial label does not
  invalidate it).
- **Frame reconciliation**: the coverage reconciles the frame against
  the live eligible population (agreement-matrix semantics over the
  window) and reports `frame_missing` (eligible evaluations the sweep
  has not yet recorded — sweep lag). An incomplete frame is never
  presented as a complete population; beyond evaluation retention the
  frame is a documented superset of the live population.
- **Constant-within-stratum validation**: mixed sampling policies
  (inclusion probabilities) inside one stratum violate the estimator's
  design assumption — such estimates are explicitly `unsupported`
  (never silently presented), with the affected strata and policy
  versions reported for diagnosis. Homogeneous-policy windows estimate
  normally.
- **Population**: eligible binary analyzer–judge pairs (latest
  judgment per assessment, then eligibility) created in the window AND
  after the bounded-window architecture cutover — the same eligible
  population as the review queue and coverage (see the population
  contract above). The default window (no explicit period) is the whole
  post-cutover era, matching the review queue exactly; every shorter
  period (24h / 7d / 30d) is clamped to the same cutover and can only
  narrow the window further. The coverage funnel additionally reports all
  production assessments, judged assessments, selected/reviewed/pending/
  expired counts, insufficient-information labels, prior-exposure
  exclusions, per-stratum selected/reviewed counts, the exclusion-reason
  breakdown (operational exclusions are reported separately from
  semantic classification errors) and the analyzer/judge version mix.
  No claim is made about the populations above the funnel (the judge
  stage's inclusion probability is config, not a per-row recorded
  fact); version-specific estimation requires explicit version filters,
  and mixed-version results carry a caveat.

## Guard parent feedback review loop (LangSmith annotation queue)

Closes the quality loop: negative (`not_helpful`) parent feedback on Guard
alerts → durable review job → LangSmith annotation queue
(`echo-guard-parent-feedback-negative`) → human review → canonical Gold
candidates → `scripts/sync_guard_datasets.py` (the only sync mechanism).

- Feature flag: `GUARD_PARENT_FEEDBACK_REVIEW_ENABLED` (default `false`).
  Requires `GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID` (printed by
  `scripts/setup_guard_parent_feedback_queue.py`), `LANGSMITH_API_KEY` and
  `OBSERVABILITY_HASH_KEY`. Works with `LANGSMITH_TRACING=false` — review
  runs are created explicitly (`client.create_run` with a stable per-job
  UUID), never via production tracing, and no LLM is invoked.
- One review job per distinct negative click:
  `guard_parent_feedback_review_jobs` (migration `0076`), unique on
  `inbound_message_id` (the duplicate-webhook idempotency boundary),
  enqueued atomically in the same UoW transaction as the feedback event
  (`_persist_and_schedule_thank_you`). Claim/lease/retry semantics mirror
  the judge outbox (`guard_judge_evaluations`).
- Context recovery priority: (1) judge snapshot `serialized_input`
  (byte-exact, but sampled/retention-bound); (2) reconstruction from
  `messages`/`message_enrichments` using the assessment's stored window,
  verified against the assessment's `input_content_hash` (`verified`) or
  marked `incomplete` — never fabricated. Missing assessment → skipped
  (`assessment_missing`).
- Privacy: the review run carries a sanitized snapshot (pseudonymous
  senders, HMAC-hashed child/guardian/chat IDs, child name removed,
  notification first body param replaced). Upload fails closed: purged
  feedback, expired retention window, or unknown provenance skip the job
  with an operational reason. Jobs expire at the feedback retention window;
  terminal rows are deleted after `GUARD_PARENT_FEEDBACK_REVIEW_RETENTION_DAYS`
  (default 90).
- SDK limitation (langsmith 0.16.7): no per-run deletion API. Queue-item
  removal via `scripts/remove_guard_feedback_review_run.py` (items API, by
  item ID); full data removal requires deleting the review project or a
  workspace retention policy. Feedback-config keys are
  `guard_feedback_*`-prefixed (no conflicts with WaitingForMe/Judge keys).
- LangSmith SmithDB migration (Dec 2026): the worker and export use
  `client.runs.retrieve` + `client.annotation_queues.items.*` (async,
  project-UUID-addressed, new `langsmith.NotFoundError`); queue-item removal
  resolves items by run across review statuses. The legacy `read_run` /
  annotation-queue run endpoints are deprecated (removal Jan 31, 2027).
  Completed reviews map to the items API's `archived` status; items carry
  only lookup keys, so the export retrieves each run in full (the actual
  enriched conversation messages).
- Gold promotion: `scripts/export_guard_feedback_candidates.py` (dry-run
  by default) retrieves completed annotations, validates completeness
  (decision, rationale, evidence ⊆ snapshot, `exact`/`verified`
  completeness) and writes a canonical-schema proposal (`split=candidate`,
  `origin=real_pseudonymized` — never synthetic). Humans merge approved
  cases into `tests/evaluation/guard/gold/canonical_v1.json`; duplicates
  of existing canonical conversations become merge proposals.
- Ops: the Guard health dashboard (`/api/admin/guard/health`) shows a
  "Parent Feedback Review" section (counts only, plus a direct queue link)
  from `guard_parent_feedback_review_jobs` +
  `guard_parent_feedback_events`.
- A parent changing their rating to helpful later does NOT cancel the
  review job: the run exposes the updated effective rating
  (`feedback_changed`) and nothing is auto-interpreted as an analyzer
  correctness label.

## Guard feedback loops (regression candidates)

Closes the feedback quality loops — ONE candidate lifecycle for ALL
feedback sources: human validation submitted from the shared
investigation panel (`guard_judge_review_events` rows with
`event_type='human_review'`), valid representative review labels
(`guard_review_samples`, decision-only binary ground truth), operator
incident reviews (`guard_incident_reviews`) AND situation-level
Cognitive Judge human reviews (`human_review` events on
`guard_type='cognitive'` evaluations) → immediate, synchronous,
deterministic regression-candidate derivation → approval in
the Guard Overview "What did we learn from feedback?" section → canonical
Gold via the existing export → PR merge → `scripts/sync_guard_datasets.py`
flow. No worker, queue or cron; PostgreSQL is the source of truth. The
review entry point determines the source automatically — the
administrator never chooses whether a label is intended for PPI or
regression; every valid representative label enters the quality
estimates AND becomes a regression candidate, and investigation labels
are regression candidates only.

- **Crash and concurrency safety**: a representative label and the
  regression-candidate reconciliation it triggers (including the
  durable invalidation of any approval the label supersedes) run in
  ONE database transaction (the route passes a caller-owned session
  through `record_label` and `process_submission`) — a crash between
  them can never leave a recorded label with an un-marked superseded
  approval. The invalidating UPDATE is guarded by the labeling version
  it read (optimistic concurrency): a concurrently re-approved
  disposition is never clobbered by a stale supersession marker, and
  simultaneous label writes on one sample are serialized by the
  sample-row lock.

- **Derive + decisions table**: candidates are derived on read from the
  review events, the representative labels, the exact persisted
  evaluation snapshots (byte-exact `serialized_input`, sanitized via
  `sanitize_conversation_snapshot`) and the canonical Gold file — nothing
  derivable is persisted. Only approve/reject dispositions are persisted:
  `guard_regression_candidate_decisions` (migration `0082`, the
  `guard_type` CHECK widened to admit `cognitive` by migration `0088`),
  uniquely keyed by (conversation fingerprint, guard type) so Security,
  Exposure, Newsletter and Cognitive labels for the same conversation
  never overwrite each other and are never contradictions. Source
  attribution (`investigation` / `representative` / `incident_review` /
  `cognitive_judge`) is derived, never persisted separately: identities
  supported by multiple sources collapse to one row listing every
  source.
- **Cognitive candidates (never a binary reduction)**: situation-level
  Cognitive Judge human reviews and operator incident reviews of
  Cognitive assessments derive `guard_type='cognitive'` candidates.
  The ground truth is the three-valued situation decision
  (`alert`/`no_alert`/`review` — `resolve_cognitive_ground_truth`
  mirrors the binary semantics: explicit event ground truth wins,
  `analyzer_correct` endorses the analyzer's situation decision,
  `judge_correct` endorses the judge's final judgment) plus OPTIONAL
  human-confirmed `stage_expectations` (per-stage corrections for
  identity, reality, mode, harm identification, severity, likelihood,
  evidence selection and the final decision — the
  `COGNITIVE_FEEDBACK_STAGES` vocabulary, validated against the pinned
  runtime label sets). A Cognitive incident review derives its situation
  decision from the corrected policy expectation
  (`expected_policy_decision`) or the verdict, its analyzer situation
  decision is `alert` by construction (an incident exists only for
  alerts), and its structured corrections map onto the stage
  expectations verbatim (`incident_review_stage_expectations`) — the
  legacy harm `category` and free-text situation understanding stay
  review detail, never stage expectations. The canonical schema carries
  the additive `CognitiveExpectation` (accepted situation decision +
  stage expectations, never scored by the binary harness), the candidate
  fragment family is `cognitive_feedback`, and approval binds to the
  situation decision AND the canonical-JSON stage expectations (any
  changed stage correction supersedes the approval). Situation
  snapshots are normalized from the staged situation input
  (previous/latest sections, the monitored-child sender marker) through
  the ONE shared sanitizer — the analyzer situation decision and the
  judge's final judgment are shown on the candidate row, never
  conflated with the human ground truth.
- **Cross-source reconciliation** (`merge_ground_truths`, the one shared
  definition used by listing, approval and export): the ground truths of
  one identity are MERGED — decisions must agree; each auxiliary field
  takes its explicitly assigned value with per-field provenance
  recording which source contributed it. A MISSING auxiliary label is
  never a contradiction (representative `true` and investigation
  `true/bullying` merge into one ENRICHED candidate); two different
  explicitly-assigned values (or decisions) are a `conflict` requiring
  explicit reconciliation — approval fails closed. Cognitive identities
  merge on the situation decision and union per-stage corrections —
  disagreeing corrections for the same (stage, harm id) are a conflict.
  Enrichment after an approval supersedes it (the approval binds to the
  effective labeling version) and requires re-approval.
- **Ground truth** (`GuardRegressionCandidatesService`): resolved purely
  from the latest review event — explicit event ground truth (required
  for `both_incorrect`, an authoritative correction otherwise) wins;
  otherwise `analyzer_correct` endorses the analyzer output and
  `judge_correct` endorses the judge's `expected_correction` (including
  the judge-verdict-correct fallback). Endorsed-side auxiliary labels are
  carried only when they explicitly exist in the persisted output and
  follow the CURRENT analyzer category contracts (harm `category` on
  positive decisions for ALL THREE guard types — Security, Exposure and
  Newsletter; Security `child_role`; out-of-contract values are never
  labels). Representative annotations establish binary ground truth with
  OPTIONAL explicitly human-validated auxiliary labels (captured blind,
  never inferred). Operational nulls never become semantic
  labels — a null analyzer decision or deferral-backed null correction
  yields no scored candidate (reason `operational_null`). Review events
  may carry an explicit `ground_truth` JSONB payload (CHECK-constrained
  to objects with a `decision` key; cognitive reviews carry the
  three-valued `decision` plus OPTIONAL `stage_corrections`, binary
  guard types reject stage corrections); corrections flow exclusively
  through new review events (a representative label correction on the
  sample) — approvals never carry ground truth.
- **Candidate statuses** (derived + disposition + Gold): `awaiting_approval`,
  `approved`, `conflict` (superseded approval, contradictory human ground
  truths for one (fingerprint, guard type), or Gold carrying the
  conversation with a different accepted decision), `in_gold`
  (indicative — see below), `rejected`, `no_candidate`
  (`insufficient_information` / `operational_null`), `unavailable`
  (unparseable snapshot). Approval binds to the effective labeling
  version: a changed ground truth requires re-approval before export;
  Gold is never silently rewritten. Summary counts and the candidate
  table live in the Guard Overview section; rows open the existing
  shared investigation panel (incident-review rows open the incident
  detail panel — their evaluation identity is the review event, not a
  judge evaluation).
- **Gold-membership statuses are indicative**: they read the deployed
  `canonical_v1.json` read-only (`GUARD_CANONICAL_GOLD_PATH` or the
  repo-relative default, content-hash labeled and cached); a missing or
  stale deployed file degrades them to "unknown" — never fabricated.
  The export script remains the authoritative Gold gate.
- **Export**: `scripts/export_guard_feedback_candidates.py --candidates`
  (dry-run default) reads approved dispositions from BOTH feedback
  sources — there is no unapproved export path — and strictly
  re-verifies each approval while its label source lives (the latest
  `human_review` event for investigation approvals, the current
  `guard_review_samples` label for representative approvals —
  representative labels survive evaluation retention, so post-expiry
  corrections still supersede). Superseded or conflicting approvals are
  excluded and reported, never silently exported. Approved candidates
  whose evidence aged out export from the case snapshot stored at
  approval time (explicitly reported). Same-fingerprint approvals for
  different guard types merge into one canonical multi-expectation case
  (the canonical multi-label conversation structure). Candidates carry
  the source-appropriate family (`investigation_feedback` /
  `representative_sampling`), `split: candidate`, `origin:
  real_pseudonymized`. Unapproved candidates expire with their
  evaluation (events cascade; nothing is persisted to track them).
- **Privacy**: approved dispositions carry the sanitized, human-approved
  canonical case snapshot so the export works after evaluation retention —
  covered by an explicit retention-matrix row
  (`docs/privacy-launch-readiness.md`): pseudonymized (never anonymous)
  content, retained until Gold incorporation/dismissal, child-account
  cascade (`child_user_id` FK), created only by an explicit approve
  action (from either feedback source). **`GUARD_REGRESSION_CANDIDATES_ENABLED`
  (default `false`)** gates the approve/reject decision endpoints until that
  retention extension is explicitly approved; derivation, listing and
  export verification stay available with the flag off. Exported
  canonical cases carry no production identifiers — annotations exclude
  evaluation, sample and reviewer UUIDs (the repository is externally
  visible). Investigation feedback is selection-biased by construction —
  candidates only; it never enters representative sampling or the
  quality estimator (the DB CHECK on `guard_judge_review_events` already
  enforces the separation), and approving or rejecting a regression
  candidate has no effect on the estimator (it never reads the
  decisions table).

## Guard learning and feedback center (Guard Overview, cognitive modes)

The Guard Overview's "What did we learn from feedback?" section is the
centralized learning and feedback surface while the Cognitive Analyzer is
the active analyzer. It separates three quality signals that are NEVER
conflated: **judge opinions** (the Cognitive Judge's stage feedback — a
model under evaluation, rendered only in the investigation panels and the
agreement matrix), **human-confirmed analyzer correctness** (this
section's confirmations) and **parent-perceived notification usefulness**
(the Parent Feedback subsection — a rating is never an
analyzer-correctness label, never ground truth and never a
quality-estimation input; a negative rating does not become a
false-positive label). Legacy modes keep the original candidate-only
presentation; in cognitive modes the section carries three subsections
(Human Reviews / Learning by Cognitive Stage / Parent Feedback) plus the
existing regression-candidate workflow.

- **Reviewed units (no double counting)**: a unit is one reviewed
  situation — a situation-level Cognitive Judge human review (identity
  `(assessment, situation_key)`, the latest review event per evaluation
  and then the latest review per situation, so repeated reviews, history
  edits and re-judged situations count once) or an operator incident
  review (identity `(incident, assessment)` — incidents persist no
  situation key, so an incident review is its own unit and never merges
  with a situation review of the same batch; both are listed with their
  level and source). The unit derivation (`GuardOverviewService`)
  deduplicates in Python on top of the SQL latest-per-identity selection,
  and every chip count equals its drill-down total by construction (the
  same derivation and filters behind both —
  `GET /api/debug/guard/admin/overview/human-feedback`). In cognitive
  modes the incident population is the current analyzers only (Cognitive
  assessments and Newsletter incidents); historical
  Security/Exposure/Universal reviews stay accessible through the
  regression-candidates view and never mix into this population.
- **Confirmations**: confirmed correct / false positive / false
  negative are resolved exactly like the candidate ground truth
  (`resolve_cognitive_ground_truth`: explicit ground truth wins,
  `analyzer_correct` endorses the analyzer, `judge_correct` endorses the
  judge) and compared against the analyzer's situation decision — the
  three-valued decision, never a binary reduction. A human `review`
  ground truth that disagrees with a determinable analyzer outcome counts
  as insufficient information, never a forced confirmation. Incident
  reviews can only confirm correct alerts or false positives (they
  review incidents); false negatives are confirmed through
  situation-level reviews of no-alert/review situations.
- **Learning by cognitive stage**: per-stage counts of HUMAN-confirmed
  corrections only (identity, reality, communication mode, harm
  identification, severity, likelihood, evidence selection, final
  decision — `COGNITIVE_FEEDBACK_STAGES`); judge-suggested corrections
  stay in the investigation panels, clearly separate. Situation-level
  corrections come from the review events' `stage_corrections`;
  incident-review corrections map from the structured review fields
  (`child_role` → identity, `reality` → reality, `communication_mode` →
  mode, `severity`/`likelihood` → their stages, `evidence_message_ids` →
  evidence, `expected_policy_decision` → final). Clicking a stage lists
  the situations (analyzer decision, judge opinion when available,
  human correction) and opens the existing investigation panels.
- **Parent feedback**: helpful/not-helpful counts (clickable), the
  helpful share of submitted ratings and the cohort response rate (moved
  here from "Are we helping parents?" — no duplicate metrics elsewhere
  on the page). `GET
  /api/debug/guard/admin/overview/parent-feedback` lists the records
  (parent and monitored child, rating, timestamp, guard stream,
  assessment and the incident resolved through the notification action
  that carried the feedback buttons — the same payload the incident
  browser reads); clicking a record opens the incident detail panel: the
  stored conversation with highlighted evidence, the analyzer reasoning
  and detected harms, the actual notification with its rendered
  template copy, the Cognitive Judge evaluation of the incident's
  situations (judge opinions, clickable into the shared situation
  investigation panel) and the operator review form — detailed operator
  feedback can be submitted and edited right there, appending to the
  preserved review history. Works for Cognitive and Newsletter
  incidents alike.
- **Quality-metric isolation**: the section is targeted feedback, not a
  representative sample. Nothing in it enters the representative
  sampling frame, the PPI estimates or the analyzer–judge agreement
  matrices (test-enforced: the unit derivation never touches
  `guard_review_samples` or `guard_parent_feedback`).

### Pseudonymization Phase 2C review fixes (unified identity namespace)

The P/E distinction is ELIMINATED (Dec 2026 revision of PR #228):
every third-party person — active sender or merely mentioned — holds a
P identifier from ONE shared allocation sequence per (monitored child,
chat) scope. The Phase 2A registry is the single persistent namespace:

- ``key_kind`` distinguishes ``sender`` keys (canonical WhatsApp sender
  fingerprints — unchanged Phase 2A semantics), ``name`` keys
  (mention-derived, the pinned runtime's alias hashes) and ``alias``
  keys (a sender's push-name HMAC, persisted whenever that sender
  receives or reuses a P — migration ``0094``). All are HMAC
  fingerprints — never plaintext names, phone numbers, JIDs or LIDs.
- A name hash may map to SEVERAL labels (a same-name collision across
  participants): each association is preserved (never overwritten,
  never merged); the deterministic resolver surfaces the ambiguity as
  an explicit alternative-identity token (``P1/P3``, and
  ``monitored_child/P1`` when the child also carries the name) — never
  a new identity for the ambiguity, never a guessed resolution, never
  invented candidates. Historical lookups hash the in-memory surface
  only; no plaintext name is recovered or persisted.
- An unmapped sender whose name-shaped push name matches a persisted
  ``name`` key links to that P EXCLUSIVELY (a mentioned person
  reuses their P when they start sending); a label already bound to a
  different sender key never re-links — distinct WhatsApp senders are
  never merged because their names match.
- The pinned runtime (guardmyteen_ai ``fbc28a0``) allocates P labels
  for both participant and entity alias keys from one counter, exposes
  ``alias_hash(name)``, and applies deterministic ``alternatives`` on
  amended ambiguous mentions; the Cognitive Analyzer's
  alternative-identity prompt explanation is an explicit opt-in
  (``alternative_identities``) — OFF in legacy mode, which keeps the
  historical identity prompt byte-identically (frozen hash pinned).
- The former Phase 2B external-entity (E) registry is removed from the
  production path (tables remain for rollback; nothing reads them).

### Cognitive representative review and PPI

Cognitive extends the existing representative-review frame, audit events and
Gold-candidate lifecycle rather than creating a second workflow. The frame unit
is the latest judge evaluation for each (assessment, situation key). Its
stratum is the analyzer and judge policy outcome (alert / no_alert / review).
The ordinary no_alert/no_alert cell is sampled at 5% by default; the eight
other cells are sampled at 100%. This is not a 5% cap on the entire population.
Selection is deterministic and immutable; the stored policy and probability
identify the sampling design.

Enable with the existing master GUARD_REVIEW_SAMPLING_ENABLED and the
default-off GUARD_REVIEW_SAMPLING_COGNITIVE_ENABLED after migration 0101 and CI.
The optional GUARD_REVIEW_SAMPLING_COGNITIVE_NO_ALERT_RATE must be positive.
The first blind label drives estimation, while corrected labels feed the
existing Gold approval lifecycle. Cognitive review displays only the isolated
source conversation with mapped target message IDs before the decision is
revealed. Investigation output exposure is audited at assessment scope;
exposure before the first label and missing first-label events are excluded
from PPI. Historical disclosures outside the audited surfaces cannot be
retroactively proven absent.

The quality endpoint estimates three-class performance conditional on
determinable human annotations, with approximate 95% intervals and an explicit
insufficient-information rate. Incomplete frames, unobserved nonempty cells
and mixed prompt or policy cohorts suppress point estimates. Non-response
otherwise requires conditional representativeness within the agreement cell.
The quality page supports a separate current Newsletter V2 cohort. This is
quality of retained judged, extracted situations, not end-to-end discovery
recall: harms and situations the discovery stage never extracted require a
separate independent raw-window evaluation.
