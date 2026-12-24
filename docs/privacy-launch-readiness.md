# Echo Guard — Privacy Launch Readiness Audit

**Scope:** Pre-commercial-launch audit of data flows, retention, consent and
deletion capabilities for Echo Guard, supporting the rewritten privacy policy
(`/guard/privacy`, version `2026-11-29.1`) and the guardian consent audit
trail (`guardian_consents`, migration `0069`).

**Status classification used below:**

- ✅ **Verified (repo)** — behavior enforced by code in this repository, with file references.
- ⚠️ **Assumption / configured elsewhere** — depends on production env or an external service; not verifiable from the repo.
- ❌ **Missing** — capability does not exist; launch-readiness issue.

This document is an operational draft for legal/privacy review, not a
certification of compliance.

---

## 1. Data flow audit

### 1.1 Collection paths

| Path | Direction | Content | Evidence |
|---|---|---|---|
| WAHA GOWS agents (UpCloud VMs) → `POST /internal/waha/batch` | child WhatsApp → Echo | Raw Whatsmeow envelopes (text, JIDs, media keys), SHA-256 verified. Legacy mode: persisted verbatim in `waha_event_inbox.data`. Stable-pseudonymized mode (`GUARD_IDENTITY_MODE=stable_pseudonymized`, default off, not activated in production): the raw envelope is transient in memory only — text is pseudonymized (names → P/E labels, identifier-shaped runs → HMAC tokens) and only a sanitized payload is durably stored | `app/waha_routes.py`, `services/waha_stable_ingestion.py`, migrations `0062`/`0092` |
| Baileys connector (Render) → `whatsapp_connector.event_inbox` (same DB) | child WhatsApp → Echo | Raw events claimed by `BaileysMessageConsumer`. Stable-pseudonymized mode (`GUARD_IDENTITY_MODE=stable_pseudonymized`, default off, not activated in production — Phase 2E compatibility): the raw payload is transient in memory only — text is pseudonymized (names → P labels, identifier-shaped runs → HMAC tokens) and only a sanitized `ProviderMessageEvent` is routed into `messages`; the connector's `event_inbox` row itself remains the temporary raw transport buffer (accepted transitional limitation; the existing `processed_at` marking + the connector's 7-day consumed-row retention sweep apply unchanged) | `services/baileys_message_consumer.py`, `services/baileys_stable_ingestion.py` |
| 360dialog webhooks | parent WhatsApp (bot) → Echo | Parent messages, button clicks, contacts (vCard) | `app/webhooks/dialog360.py` |
| Green API webhooks | user WhatsApp → Echo | Legacy ingestion path | `app/webhooks/green.py` |

### 1.2 Persistence of conversation data (all ✅ repo-verified)

- `messages` — raw message text (including media-derived transcripts/summaries
  written back over `text`), `sender_id`/`chat_id` (phone-bearing JIDs in
  private chats), `sender_name`, `chat_name`, timestamps, media metadata.
  Migration `0005` + later column additions. In stable-pseudonymized mode the
  WAHA path stores pseudonymized text, P-label `sender_name`/`sender_id`,
  opaque HMAC chat ids and no third-party display names; derived text
  (transcripts/summaries) passes the pseudonymization boundary before
  durable storage (`services/waha_stable_ingestion.py`).
- `message_enrichments` — AI-generated media/link summaries. Migration
  `0046`; in stable mode the summaries are pseudonymized before persisting.
- `waha_event_inbox.data` — **raw envelope JSON including message text**, kept
  after `processed` (see retention matrix). Migration `0062`. In
  stable-pseudonymized mode `data` holds the SANITIZED payload only
  (pseudonymized text, P-label senders, opaque chat id, media decryption
  fields; `fileName` and all other envelope fields dropped) with
  `content_sha256` as its digest, while `sha256` keeps the agent's original
  transport digest for ACK verification (migration `0092`).
- Guard assessments/incidents/alerts — AI summaries, reasons, evidence
  message IDs, chat names. Migrations `0040`, `0050`, `0057`, `0038`.
- Newsletter V2 per-post state (default off,
  `GUARD_NEWSLETTER_ANALYZER_V2_ENABLED`) — `newsletter_post_links`
  (original post URLs per child, inspection state),
  `newsletter_post_assessments` (per-post decisions/reasons), and the
  cross-child `newsletter_shared_link_cache` (eligibility-screened
  PUBLIC link-inspection results only — no child, chat or message
  identifiers; the screen excludes credential-bearing, personalized,
  high-entropy and invite-token URLs). Migrations `0095`/`0096`;
  newsletter content is exempt from pseudonymization (original text,
  captions and enrichment flow to the pinned runtime as-is; the
  stable-mode boundary is never applied to `@newsletter` chats). All
  external fetching goes through the shared SSRF-safe fetcher (public
  HTTPS only, per-hop redirect re-validation, DNS-rebinding IP
  pinning, no auth/cookies, sanitized errors).

### 1.3 External processors

| Processor | Receives | Purpose | Status |
|---|---|---|---|
| OpenAI | Message text (role-labeled senders), child's name, chat IDs, images (base64), document/link text | Text/image/document analysis | ⚠️ account runs on **data-sharing incentives program** (`service_tier=incentivized-tier`) — API traffic shared with OpenAI; flagged in AGENTS.md as a decision to revisit for a minors' product |
| Google (Gemini) | Whole video files ≤15 MB inline; YouTube URLs | Video description | ⚠️ flag `GEMINI_VIDEO_ENABLED` default off; retention/training terms not in repo |
| Modal | Raw audio bytes | Hebrew Whisper transcription | ⚠️ self-hosted endpoint; retention terms not in repo |
| LangSmith | LLM prompts/completions (conversation content), HMAC-hashed IDs | Observability/tracing | ⚠️ see issue L1 below — inputs/outputs NOT hidden by default when tracing is on |
| Render | App + database hosting | Infrastructure | ⚠️ region/backup config not in repo |
| UpCloud | VMs running WAHA/agents | Connection software | ⚠️ see issue L2 |
| 360dialog | Parent phone, child name, alert summary text | Parent notifications (WhatsApp Business templates) | ✅ templates; no raw excerpts sent |

**Anonymization actually applied before AI:** participant senders are
labeled with their display names in
`services/guard_conversation.py` (with deterministic pseudonymous fallback
labels `other_N`/`unknown_participant_N` when a display name is
unavailable — never a technical identifier or JID); the child's
configured name and chat type are sent; message text is sent unredacted.
`GUARD_IDENTITY_MODE=stable_pseudonymized` (Phase 1 of the
pseudonymization architecture, default `legacy`, not activated in
production until Phase 2 upstream pseudonymization is complete) instead
passes the incoming persisted identities through the analysis pipeline
verbatim — it presumes the upstream pseudonymization layer (Phase 2)
already replaced display names with stable P-identifier pseudonyms
before persistence, validates every identity against that contract
before any AI call (a missing or invalid identity — including raw phone
numbers, JIDs and LIDs — fails the batch with no raw value in the
error), and preserves the same stable identities through review
payloads, candidate exports and Gold cases. No other redaction exists.

**Guard judge evaluation (new, default off):** when enabled, each judge receives
both the exact current analyzer input and its complete assessment output. The judge
provider is configurable (OpenAI or Google); the full judge run input/output is also
available in the LangSmith trace referenced by annotation-queue items. This adds
another AI processing purpose/provider call and human-review exposure of children's
conversation context. Existing consent language does not explicitly distinguish
judge evaluation or human annotation review; legal/privacy review should consider
whether policy disclosure, provider terms, reviewer access restrictions, and external
retention/deletion procedures need updating before enabling these flags. No new
consent mechanism is implemented by this change. The judges intentionally receive the
current analyzer payload unchanged: Security receives the configured child name and
role-labeled messages, while Exposure receives role labels without participant display
names or sender IDs. That identity-context gap is not changed here and should be tracked
as a separate product improvement. The evaluation flags default off.

### 1.4 Parent-facing surfaces (what guardians see) — ✅ verified

- Guard alerts via WhatsApp templates: `[child_name, AI summary]`
  (`incident_tracker.py`, `parent_attention_delivery_service.py`) and
  `[chat_name-or-chat_id, summary]` for exposure alerts
  (`guard_exposure_delivery_service.py`). No raw message excerpts are sent.
- The waiting-list mini-app surfaces excerpts to guardians — that is the
  separate WaitingForMe product (same bot), out of scope for this PR.

---

## 2. History-sync suppression — verified behavior

- **WAHA path:** history-synced messages are detected via the Whatsmeow
  `SourceWebMsg` envelope flag (`services/waha_messages.py`), stored in
  `waha_event_inbox` (full content), then **skipped after claim, before
  message persistence/analysis** (`services/waha_message_consumer.py`).
  Suppressed rows are marked processed and **remain stored with content**.
  Logs emitted before suppression include `chat_id` (JID) for every envelope.
- **Baileys path:** **no history detection and no suppression exist** in this
  repo. Whether the connector forwards history is decided connector-side.
- **Green/360dialog:** live webhooks only, no history mechanism.

Privacy policy wording (§3) reflects this: historical messages may be
received into technical queues; when filtered they are not analyzed or
persisted to the analysis DB, but we do **not** claim they are never received.

---

## 3. Data retention matrix

| Data category | Storage location | Purpose | Current retention (verified) | Deletion mechanism | Recommended before commercial launch |
|---|---|---|---|---|---|
| Raw messages + metadata | `messages` (Postgres) | Analysis, evidence | **Indefinite** while account exists | Only via account deletion script (cascade) | Define retention (e.g. N months) + purge job; or explicit keep-until-deletion statement enforced operationally |
| `waha_event_inbox.data` raw envelopes (incl. content) | `waha_event_inbox` | Durable intake / retry | **Indefinite** after `processed` (no delete path exists) | None — **missing** | Purge processed rows after 7–30 days (highest-priority gap: contains raw history-sync content). In stable-pseudonymized mode (Phase 2C, default off) the stored payload is sanitized (pseudonymized text, P-label senders, opaque chat id — no raw content), which removes the raw-content exposure for rows ingested under the flag; the purge gap still applies to legacy-era rows |
| Media binaries | Content-addressed temp cache (`WAHA_MEDIA_CACHE_DIR` / `$TMPDIR`) | Enrichment | ~24 h best-effort unlink | Automatic (best-effort) | OK as-is; document best-effort nature |
| Media-derived text (transcripts/summaries) | `messages.text`, `message_enrichments` | Analysis | Indefinite | Account deletion cascade | Same as raw messages |
| Guard assessments/incidents/alerts | `guard_*`, `alerted_incidents`, outcome tables | Audit trail, dedup | Indefinite | Account deletion cascade | Define retention aligned with legal advice |
| Guard judge outbox snapshots/results | `guard_judge_evaluations` (Postgres), plus LangSmith traces/annotation queues | Async QA, feedback and human review | Terminal Postgres rows: 30 days by default (`GUARD_JUDGE_RETENTION_DAYS`); active/retryable jobs retained; LangSmith provider-controlled | Postgres cascades on child-user deletion; LangSmith deletion/retention is external | Verify LangSmith deletion/retention before enabling; consider whether local TTL is sufficient |
| Stratified review sampling metadata (labels, strata, frozen inclusion probabilities) | `guard_review_samples` + `guard_judge_review_events` (sample-keyed `representative_review`) | Production quality estimation data collection | Indefinite (metadata only: no conversation content, no child identifiers; de-identified once the evaluation row is deleted) | None — rows persist as audit metadata by design | Documented in this row; reviewer identity is staff audit data |
| Participant identity registry (pseudonymization Phase 2A) | `guard_participant_identities` (migration `0089`) | Stable per-(child, chat) participant labels for pseudonymization | Indefinite while the child account exists (written by the Phase 2A registry; the stable-mode WAHA ingestion path — Phase 2C, default off, not activated in production — allocates through it before the pseudonymization model call) | Account deletion cascade (`monitored_child_id` FK); contains ONLY domain-separated HMAC-SHA256 fingerprints + `P1..P9999` labels — no phone numbers, JIDs, LIDs, names or reversible mapping | Documented in this row (added Dec 2026): key derivation requires `GUARD_IDENTITY_HMAC_SECRET` (never commit; loss = unrecoverable mapping; rotation starts a new namespace — deliberate procedure only, no automatic rotation) |
| External-entity registry (pseudonymization Phase 2B) | `guard_external_entities` + `guard_external_entity_states` (migration `0091`) | Durable `E1, E2, …` labels for named non-participants mentioned in message text (stable pseudonymization across batches/restarts/days — no rotation) | Indefinite while the child account exists (written by the Phase 2B service's staged commit; the stable-mode WAHA ingestion path — Phase 2C, default off — commits stagings atomically with the sanitized inbox rows, and the media-derived-text boundary commits idempotently) | Account deletion cascade (`monitored_child_id` FKs); contains ONLY domain-separated HMAC-SHA256 fingerprints (the pinned runtime's alias fingerprint of a normalized name, bound to the scope) + E labels + counters — no names, aliases, phone numbers, JIDs, LIDs or reversible mapping | Documented in this row (added Dec 2026): same `GUARD_IDENTITY_HMAC_SECRET` key derivation as the participant registry (never commit; loss = unrecoverable mapping; the alias fingerprints silently stop matching under a different secret — the shared key-verification guard refuses loads and commits); E-to-P promotion never rewrites historical messages |
| Stable-mode WAHA ingestion failures (pseudonymization Phase 2C) | `waha_ingestion_failures` (migration `0092`) + the inbox `content_sha256` column | Durable, sanitized records that a transported (session, message_id, sha256) triple was HELD (pseudonymization review/unresolved, invalid identities): bounded retry attempts with exponential backoff, terminal fast-fail, operator recovery by row deletion | Indefinite while the child account exists (active only under `GUARD_IDENTITY_MODE=stable_pseudonymized`, default off, not activated in production) | Account deletion: rows are transport-keyed (no child FK); the documented operator recovery deletes rows explicitly | Documented in this row (added Dec 2026): rows carry ONLY transport keys, sanitized failure codes, attempt counters and retry timestamps — never raw envelopes, message text, names, JIDs, LIDs or phone numbers |
| Sender-name alias keys (Phase 2C review) | `guard_participant_identities` `key_kind='alias'` rows (migration `0094`) | The HMAC of a sender's normalized push name, persisted whenever that sender receives or reuses a P — future mentions of the name resolve to their P even while they are inactive | Indefinite while the child account exists (active only under `GUARD_IDENTITY_MODE=stable_pseudonymized`, default off) | Account deletion cascade (`monitored_child_id` FK); rows carry ONLY domain-separated HMAC-SHA256 fingerprints + P labels — no plaintext names, phone numbers, JIDs, LIDs or reversible mapping | Documented in this row (added Dec 2026): the same name hash may map to several labels (a same-name ambiguity, never merged); an existing association is never overwritten; distinct identities are never merged by name |
| Identity-registry HMAC key verification (Phase 2A) | `guard_identity_key_checks` (migration `0090`; single row) | Detecting accidental `GUARD_IDENTITY_HMAC_SECRET` changes across restarts/workers — allocations under a changed secret are refused | Indefinite while the registry is in use | One row: a 64-hex HMAC digest of a FIXED domain tag — never the secret, never reversible to it, no child/chat/participant data | Documented in this row (added Dec 2026): part of the registry's secret-consistency guard; a deliberate rotation procedure updates this row explicitly |
| Approved Guard regression-candidate snapshots (sanitized canonical Gold case payloads + approve/reject dispositions, from BOTH feedback sources — investigation validations and representative review labels) | `guard_regression_candidate_decisions` (fingerprint + guard-type keyed; migration `0082`) | Closing the feedback quality loops: canonical Gold regression candidates approved for promotion | Until Gold incorporation, dismissal or account deletion | Child-account deletion cascade (`child_user_id` FK); rows are created only by an explicit admin approve action, gated behind `GUARD_REGRESSION_CANDIDATES_ENABLED` (default off) until this row's retention extension is explicitly approved | Documented in this row (added Dec 2026, extended to both sources Dec 2026): pseudonymized — never anonymous — human-approved-for-Gold content, equivalent to the repo candidate proposal files; exported canonical cases exclude production identifiers (evaluation/sample/reviewer UUIDs) |
| WhatsApp session/auth data | `whatsapp_connections` (credentials Fernet-encrypted), connector `auth_credentials`/`auth_keys`, WAHA VM session state | Connection | While link/connection exists | Deleted on account deletion (scripts); **disconnect does NOT delete** | Document; consider auth-purge on prolonged disconnect |
| Conversation snapshots (WFM feedback) | feedback tables | Product feedback | 90 days | Automatic | OK |
| Ops metrics | `ops_metrics` | Monitoring | 30 days | Automatic sweep | OK |
| Pipeline events | `pipeline_events` | Telemetry | Indefinite (hashed IDs only) | None | Purge job recommended |
| Connector `event_inbox` | connector schema (owned by connector service) | Delivery | 7 d consumed / 30 d unconsumed | Connector sweep (external) | Verify connector config |
| Operational logs | Render log platform | Debugging | Provider-dependent (not in repo) | Provider rotation | Verify Render log retention setting |
| DB backups | Managed Postgres (if enabled) | DR | Unknown — **not in repo** | Rotation | Verify backup config + document in policy |
| `guardian_consents` (new) | Postgres | Consent audit trail | Indefinite (append-only) | Cascades with user deletion | Keep — legal record |

---

## 4. Deletion capabilities today

| Action | Effect on data | Status |
|---|---|---|
| Disconnect WhatsApp (linked devices) | Stops new collection; **nothing deleted** | ✅ documented in policy |
| Cancel subscription | No billing integration exists yet; no data effect | ⚠️ commercial terms pending |
| Delete child enrollment (revoke link) | `status='revoked'` supported by schema; **no code path revokes or purges** | ❌ manual ops only (flagged in policy §8) |
| Delete account | `scripts/remove_user_cleanly.py` (Baileys: logout + connector cleanup + user delete, cascades to messages/assessments/consents); `scripts/delete_user_by_name.py` (Green) | ⚠️ manual scripts; no self-serve API, no SLA |
| GDPR-style access/export request | **No automated mechanism**; manual via operator email | ❌ needs process + response-time commitment |

Account deletion cascades are FK-based (`users` → messages, links, consents,
assessments) and are covered by tests (`test_postgres_guard_consents.py::
test_consent_records_cascade_with_user_deletion`).

---

## 5. Consent audit trail (this PR)

- **Challenges** `guardian_consent_challenges` (migration `0070`): every
  consent presentation is persisted BEFORE the interactive message is sent —
  unique challenge token, guardian, child, enrollment
  (`guardian_child_links.id`), the exact `privacy_policy_version` + SHA-256
  and `consent_message_version` + full message snapshot shown, creation
  timestamp, and consumption status (`open` / `consumed` / `superseded`).
  The button callback carries the token under the stable
  `onboarding:authorize:<token>` namespace.
- **Acceptance** `guardian_consents` (migration `0069`): append-only record
  per acceptance — guardian, child, UTC `consented_at`, the PRESENTED policy
  version + SHA-256 and message snapshot (copied from the challenge, never
  re-read from the deployed constants), `provider_event_id` (unique), and
  `challenge_token` linking back to the presentation.
- **Transactional authorization** (`authorize_with_consent`,
  Postgres row-locked `SELECT … FOR UPDATE` on the challenge): challenge
  validation + consumption, consent insertion, and guardian-child link
  authorization commit as ONE transaction. Concurrent clicks serialize;
  a duplicate provider event is only valid against the exact same challenge
  and enrollment (replays across enrollments raise
  `provider_event_conflict` and are never re-recorded); any failure rolls
  everything back (verified by a DB-trigger rollback test).
- **Fail-closed semantics:** missing, superseded, consumed-unexplainable,
  mismatched-guardian, revoked-enrollment and legacy (token-less) clicks
  authorize nothing and trigger a fresh consent request. Authorization is
  never resolved from "the latest pending enrollment" — only from the
  challenge's enrollment.
- **Provisioning gates** in `start_pairing` / `show_pairing_qr` /
  `_resend_qr` block QR provisioning for pending-unauthorized child
  enrollments and re-present the authorization message.
- **Legacy users:** links authorized before this deployment keep working
  (grandfathered via `guardian_authorized_at`); **no consent records are
  fabricated** for them. A re-consent strategy for them is decision D2 below.
- **Policy versioning:** `PRIVACY_POLICY_VERSION` + pinned SHA-256
  (`services/guard_consent.py`); the authorization message links to the
  immutable versioned URL `/guard/privacy/versions/{version}`; archived
  versions served from `static/privacy_archive/`; drift test forces
  conscious version bumps.

---

## 6. Unresolved legal & operational issues

### Legal / compliance (require qualified legal review)

- **L1 — LangSmith default leaks prompts/outputs.** `app/main.py` setdefaults
  `LANGSMITH_HIDE_INPUTS/OUTPUTS=false` when tracing is enabled (with a TODO
  to re-enable hiding). If production tracing is on with defaults, raw
  conversation content reaches LangSmith. Contradicts
  `observability/tracing.py` docstring. **Recommended pre-launch action:**
  default both to true (or set explicitly in production env) and update the
  docstring.
- **L2 — OpenAI incentivized (data-sharing) tier** for a minors' product.
  Account-level setting; revisit in OpenAI org settings before launch. Policy
  discloses it honestly; whether to keep it is a business/legal decision.
- **L3 — Legal basis for processing third-party communications** (non-customer
  minors' messages) — flagged in policy §7; needs counsel opinion.
- **L4 — Operator legal entity details** (name, registration, address) are not
  in the repo; policy promises publication before commercial signup. Required
  for consumer contracts and privacy-law identity requirements.
- **L5 — Children's data / parental authorization age policy** — no minimum
  child age or verification step exists; policy requires age-appropriate
  transparency but the product performs no age checks.
- **L6 — Regulator registration / DPO** — Israeli privacy-law obligations
  (registrar of databases, data-protection officer, etc.) unassessed.
- **L7 — Gemini/Modal/360dialog/Render/UpCloud DPAs** — data-processing
  agreements and their retention/training terms not verified in repo.

### Operational gaps (engineering)

- **O1 — `waha_event_inbox` processed rows never purged** (raw content,
  including history-sync). Highest-priority privacy gap.
- **O2 — No automated retention for `messages`/assessments/incidents.**
- **O3 — No self-serve access/export/deletion request pipeline** (email-based
  manual process only; no response-time commitment).
- **O4 — Child enrollment deletion (revoke + purge) unimplemented.**
- **O5 — Backup strategy/retention undocumented** (managed DB config).
- **O6 — PII in operational logs:** `chat_id` JIDs logged in plaintext on
  ingestion paths; transcript excerpts logged (`transcription.py`,
  `chat_analysis_worker.py`); Dialog360 response bodies logged.
- **O7 — Admin/review surfaces expose raw message text** (guard review,
  debug routes) — access control exists, but exposure should be minimized.
- **O8 — Baileys path lacks history-sync suppression** (WAHA-only feature);
  if the connector forwards history, it is persisted as normal messages.
- **O9 — Re-consent mechanism for material policy changes** is documented
  (policy §13) but not implemented as a forced re-acceptance flow.
- **O10 — Unconsumed consent challenges accumulate** (tiny rows; no TTL or
  cleanup job). Low priority; superseded automatically per enrollment.

### Decisions needed from the business

- **D1** — Retention periods for messages/assessments/incidents (none
  enforced today; policy intentionally avoids inventing numbers).
- **D2** — Re-consent strategy for grandfathered pilot enrollments
  (recommended: prompt on next re-pairing or a one-time in-chat re-consent
  campaign; do not block existing connections).
- **D3** — Keep or exit the OpenAI data-sharing tier (L2).
- **D4** — Whether disconnect should also purge connection/auth data after a
  grace period.
- **D5** — Whether account deletion should be self-serve before launch.

---

## 7. Commercial terms requiring definition & legal review (kept OUT of the privacy policy)

The `/guard-v2` marketing page advertises: first month free, then **29 ₪/month**.
The privacy policy deliberately contains no commercial terms. Before charging:

1. Free-trial conditions (length, what happens at trial end, trial without
   payment method vs. with card-upfront).
2. Monthly price and VAT treatment (29 ₪ incl./excl. VAT).
3. Pricing granularity — per child or per family/guardian.
4. Billing authorization, charge timing, and automatic renewal terms.
5. Cancellation flow (must exist before charging; currently none).
6. Refund policy.
7. Service availability / maintenance windows (no SLA exists).
8. Liability limitations (belong in Terms of Service, legally reviewed — not
   blanket waivers).
9. Account termination by operator (grounds, notice, data handling).
10. Applicable consumer rights (Israeli consumer protection law; cancellation
    of distance contracts, etc.).
11. A separate Terms of Service document must be drafted and linked from the
    signup flow and the authorization message.
12. Billing/payment processor selection (none integrated today) and its
    privacy implications (would require a policy update per §2).

---

## 8. Launch readiness checklist

**Must fix before commercial launch (blockers):**

- [ ] L4: Publish operator legal entity identity + verified privacy contact.
- [ ] L1: Default `LANGSMITH_HIDE_INPUTS/OUTPUTS` to true (or verify prod env).
- [ ] O1: Purge job for processed `waha_event_inbox` rows.
- [ ] O3: Data-access/deletion request process with an owner and SLA (even
      if email-based and manual — documented).
- [ ] Legal review of this policy draft (the file carries a draft notice).
- [ ] Terms of Service drafted (commercial terms list above) and reviewed.
- [ ] D3 decision on OpenAI data-sharing tier.

**Should fix before launch:**

- [ ] O2: Retention periods defined (D1) and enforced for messages/assessments.
- [ ] O4: Child enrollment deletion capability.
- [ ] O6: Redact JIDs and transcript excerpts from operational logs.
- [ ] O5: Verify and document backup retention.
- [ ] O8: History-sync suppression for the Baileys path (or verify the
      connector filters it).
- [ ] D2: Grandfathered re-consent campaign.

**Nice to have:**

- [ ] O7: Minimize raw text on admin surfaces.
- [ ] O9: Forced re-consent flow on material policy change.
- [ ] Self-serve account deletion (O5/D5).
- [ ] O10: Add a cleanup job for old unconsumed consent challenges.

---

## 9. Privacy launch blockers — implementation plans & PR scoping

Assessment requested during PR #151 review. **None of these behavior changes
ship in PR #151** (it is already scoped to the consent audit trail + policy);
each has a concrete plan below. PR #151 DOES land the wording changes and the
audit trail they depend on.

### 9.1 OpenAI data-sharing incentives (L2 / D3)

**Verified (repo):** `service_tier=incentivized-tier` is set nowhere in code —
it is an OpenAI account/project-level setting. Repository evidence:
`AGENTS.md` ("production OpenAI account runs on the data-sharing incentives
program"), `src/echo_v2/reporting/pricing.yaml` (`openai_incentivized_tier`
quota config), `pricing_service.py`, `ops_center_service.py` (quota
monitoring). **Not verifiable from the repo:** the actual account setting —
must be confirmed in OpenAI org settings → data controls.

**Implications of disabling:**
- Lose complimentary daily tokens (~10M/day mini family, ~1M/day large
  family). Pilot-scale usage would begin billing at list prices.
- `estimated_cost_usd` semantics improve: today they are list-price exposure
  while invoices ≈ $0; after disabling they approximate real billing.
- `pricing.yaml` `openai_incentivized_tier` quota monitoring and the daily
  pool alerts become obsolete and should be removed in the same PR.
- Privacy policy §4 currently discloses the tier honestly ("חשבון ה־OpenAI
  של השירות פועל, נכון למועד עדכון מדיניות זו, במסגרת תוכנית שיתוף נתונים…").
  If disabled, the sentence must be removed/updated in the same change
  (bump `PRIVACY_POLICY_VERSION` + sha).

**Plan (separate focused PR, ~half a day):** flip the account setting →
verify with one live request that responses no longer carry
`service_tier=incentivized-tier` → remove quota monitoring from
`pricing.yaml`/ops dashboards → update AGENTS.md + policy §4 + drift-test
sha. Alternatively keep the tier and accept the disclosure — explicit
business/legal decision (D3) either way.

### 9.2 LangSmith — prevent child conversation content in traces (L1)

**Verified tracing paths (repo):**
1. `app/main.py:104-120` — when `LANGSMITH_TRACING` is on, the shared OpenAI
   client is wrapped with `wrap_openai`, and `LANGSMITH_HIDE_INPUTS/OUTPUTS`
   are setdefault to **`"false"`** (with a TODO). Unless the production env
   explicitly sets them to `true`, raw Guard analysis prompts (conversation
   text, child name, chat JIDs) and model outputs are exported to LangSmith.
2. `@traceable` service spans (`observability/sanitizers.py`) — PII-safe:
   IDs HMAC-hashed, text/phones/payloads stripped (verified by
   `tests/observability/test_sanitizers.py`).
3. `feedback_service.py` — WFM false-positive runs are enqueued to a LangSmith
   annotation queue for human review (gated by `USER_ANNOTATION_QUEUE_ID`;
   best-effort). This is the WaitingForMe (adult, own-account) product — but
   the runs live in the same LangSmith project as any Guard traces.
4. `chat_analysis_worker.py` attaches run IDs to WFM results (same project).

**Plan (separate focused PR, ~1 day):**
- Change `main.py` setdefaults to `"true"` (or delete the setdefaults so the
  SDK default — hide — applies); update the `observability/tracing.py`
  docstring that currently contradicts the behavior.
- Add a startup assertion/warning when tracing is on and either env var is
  explicitly `"false"` in production.
- Decide the annotation-queue path (D3-adjacent): keep it disabled in
  production (`USER_ANNOTATION_QUEUE_ID` unset) or move WFM review traffic to
  a separate LangSmith project with its own retention.
- Verify no other custom metadata path attaches raw content
  (`run_tree.add_metadata` callers — currently hashes only).
- Update policy §4 (tracing disclosure stays accurate either way — it
  already says traces "may include" content).

### 9.3 WAHA inbox — purge suppressed history + bounded retention (O1)

**Verified (repo):** history-sync rows are identified
(`SourceWebMsg` flag), stored verbatim (full content) in
`waha_event_inbox.data`, skipped before analysis, marked `processed` — and
**never deleted** (`postgres_waha_event_inbox.py` has no delete path). The
ingest transaction and `(session, message_id)` dedup key rely on rows
existing until claimed.

**Plan (separate focused PR, ~1–2 days):**
1. At suppression time (in `WahaMessageConsumer.run_once`'s bulk
   `complete_claimed_many` path), blank the `data` payload of
   history-suppressed rows (set to `{}` / a tombstone) — content never
   needed again since the row is already processed and will never be
   reprocessed (`processed_at` guard + revision checks protect redelivery).
2. Add a bounded retention sweeper for ALL processed rows (configurable
   `WAHA_INBOX_RETENTION_DAYS`, no invented default — business decision D1
   required; propose 7 days to match the connector's own sweep). Batched
   `DELETE ... WHERE processed_at < now() - interval ... LIMIT` in a periodic
   worker; only ever deletes `processed_at IS NOT NULL` rows so delivery
   reliability and dedup are untouched (unprocessed rows are never purged).
3. Guard the sweeper with a feature flag default-off until tested at volume
   (the 2026-11 event_inbox incident showed index/poll sensitivity).
4. Tests: suppression blanks payload; sweeper deletes only processed+old
   rows; dedup key behavior unchanged for fresh batches.

### 9.4 Retention for raw messages and media-derived content (O2 / D1)

**Verified (repo):** no automated retention exists for `messages`,
`message_enrichments`, guard assessments/incidents/alerts; transcripts are
written back into `messages.text`; media binaries already auto-expire (~24 h
best-effort). Backups unverified (hosting config).

**Plan (separate focused PR, ~2–3 days after D1 decides the periods):**
- New periodic retention worker (pattern: `ops_metrics_recorder`'s 30-day
  sweep) with per-table configurable periods (`MESSAGES_RETENTION_DAYS`,
  `ASSESSMENTS_RETENTION_DAYS`, …) — defaults deliberately not invented here.
- Deleting per child means deleting `messages` + `chats` state +
  `message_enrichments` + guard records scoped by `child_user_id`
  (all have the FK / column).
- Coordinate with backup rotation so the policy can state the effective
  worst-case retention (active systems vs backups).
- Update policy §8 matrix rows from "כל עוד החשבון פעיל" to the enforced
  periods once they exist; drift-test the sha.

### 9.5 Comprehensive child/account deletion (O4/O5/D5)

**Verified (repo):** manual scripts only — `scripts/remove_user_cleanly.py`
(Baileys: connector logout + connection/auth/`media_blobs` deletion + user
delete with FK cascade) and `scripts/delete_user_by_name.py` (Green). No
self-serve path, no WAHA session cleanup in scripts, no external-processor
handling.

**Plan (separate focused PR(s), ~3–5 days):**
1. One "delete account" service operation (admin-triggered initially, per
   decision D5 on self-serve) that orchestrates, with a completion report:
   - Echo DB: `users` delete (cascades messages, enrichments, links,
     consents, challenges, assessments, incidents, outcomes).
   - Baileys connector: logout + delete `whatsapp_connections` row,
     `auth_credentials`/`auth_keys`, `media_blobs`, remaining `event_inbox`
     rows (reuse `remove_user_cleanly.py` logic as a service).
   - WAHA sessions: stop/delete session via the existing agent command path
     (`waha_sessions` + agent command); verify the agent purges local state.
   - Media cache: temp-only, 24 h auto-expiry — verify with a forced sweep.
   - External processors (OpenAI/Gemini/Modal/LangSmith): cannot be deleted
     — must be documented in the policy (already worded accurately).
   - Backups: document rotation bounds.
2. Same operation for a single child enrollment (link revoke + child-scoped
   purge of the tables in 9.4).
3. Idempotent + resumable (a checklist table or per-step statuses), since
   connector/agent calls can partially fail.
4. Tests: Postgres cascade coverage (exists for consents — extend), service
   orchestration with fake connectors/agents, partial-failure resume.

### 9.6 Scoping summary

| Change | PR |
|---|---|
| Consent challenges, transactional authorization, policy rewrite, audit doc | **PR #151 (this PR)** |
| OpenAI tier disable + monitoring/policy cleanup | Separate PR (after D3 decision) |
| LangSmith hide-inputs default + annotation-queue decision | Separate PR (~1 day) |
| WAHA inbox content purge + processed-row retention | Separate PR (~1–2 days; needs D1) |
| Messages/assessments retention worker | Separate PR (~2–3 days; needs D1) |
| Comprehensive deletion service (account + child) | Separate PR(s) (~3–5 days; needs D5) |

Items requiring business/legal decisions before the separate PRs: D1
(retention periods), D3 (OpenAI tier), D5 (self-serve deletion), plus L4
(operator entity) which blocks commercial launch regardless of code.

---

## 10. Final regression & integration review (commit series ending at head)

### 10.1 New regression tests and the production invariants they protect

| Test | Production invariant |
|---|---|
| `test_show_qr_provisions_the_intended_child_with_two_enrollments` | A guardian's QR action provisions the exact child whose consent they accepted — never whichever pending enrollment resolves first (multi-enrollment guardians). |
| `test_show_qr_legacy_button_resolves_authorized_enrollment` | Rolling deployment: old token-less `onboarding:show_qr` buttons keep resolving the authorized enrollment (existing users' flows don't break). |
| `test_show_qr_foreign_child_id_fails_closed` | A forged/foreign child id in a QR callback never provisions a session and leaks nothing. |
| `test_show_qr_unauthorized_enrollment_re_presents_consent` | A QR action for an un-authorized enrollment re-presents consent instead of a QR. |
| `test_consent_commits_message_fails_restart_then_retry_resumes` | Acceptance is exactly-once; WhatsApp delivery is at-least-once: a post-commit send failure + restart + guardian retry converges on the authorized state with ONE consent record, no re-consent, one QR flow, no duplicate session. |
| `test_consent_disclosure_send_failure_after_challenge_persisted` | A persisted-but-undelivered challenge is superseded by the next presentation and can never be consumed out of band; nothing is authorized. |
| `test_revoked_then_re_enrolled_pair_requires_fresh_consent` (+ Postgres twin) | Re-enrolling a revoked pair is a fresh enrollment: authorization state resets; consumed challenges and old provider events fail closed; a new consent presentation is required. |
| Postgres `test_concurrent_challenge_creation_single_open` | At most one OPEN consent challenge per enrollment — the database-level invariant (partial unique index + retry), enforced under true concurrent transactions. |
| Postgres `test_challenge_creation_racing_acceptance` | A presentation racing an acceptance converges: either the acceptance stands (consumed + authorized + consent) or the newer presentation superseded the clicked challenge (fail-closed). Never both, never neither. |
| Postgres `test_revocation_concurrent_with_acceptance` | Revocation racing an acceptance always ends revoked and non-resumable via replay; row locks serialize the writers. |
| `test_full_guard_lifecycle_through_real_routing_and_waha` | The complete commercial funnel works through the REAL boundaries — 360dialog webhook parsing, bot command routing, consent challenges, WAHA agent protocol, account-identity verification, message ingestion, Guard analysis and parent notification — with correct guardian/child/session identities at every step. Notably caught and fixed: the WAHA pairing QR and disconnect notices for an enrolled child were delivered to the CHILD's phone; they now go to the guardian's conversation. |
| `test_second_guardian_requesting_pairing_receives_async_qr` | With two guardians for the same child, the asynchronous WAHA QR event reaches the AUTHORIZED REQUESTING guardian (the one who clicked the QR button) — never the other guardian, never the child. QR refreshes keep routing to the requester. |
| `test_async_qr_never_reaches_unauthorized_guardian` | A pairing QR is NEVER sent to an unauthorized guardian: when the requesting guardian's enrollment is revoked mid-pairing (and the only other guardian is pending-unauthorized), the async QR is dropped. Unauthorized guardians cannot even request pairing (the gate re-presents consent). |
| `test_async_qr_falls_back_to_most_recent_authorized_guardian` | After a restart mid-pairing (no requester recorded), the QR falls back to the most-recently-authorized guardian — deterministic and still never unauthorized. |
| `test_pre_migration_customer_stays_active_and_notified` | Existing (pre-0069) enrollments: still active, still receiving Guard notifications, reconnect after auth loss without re-consent, no fabricated consent records. |
| `test_pre_migration_customer_enrolls_additional_child_via_consent` | An existing guardian enrolling an additional child goes through the NEW consent process for that child only; the grandfathered child keeps no fabricated record. |
| Postgres `test_populated_0068_upgrades_to_head_unchanged` | Rollout safety: upgrading a populated revision-0068 database (users, links in all statuses, connections, sessions, messages, incidents) through 0069-0071 changes no existing record, status or connection identity, and creates the consent tables EMPTY. The one-open-challenge index and consent→challenge FK exist. |
| `test_legacy_button_routes_end_to_end_fail_closed` | Rolling deployment: an OLD token-less `onboarding:authorize` button, through the real 360dialog parser + router, fails closed into a fresh challenge-bound request — never authorizes. |

### 10.2 QR binding fix (review finding 1)

`handle_onboarding_show_qr()` no longer resolves the child via
`_pending_for_guardian()`. Guard-flow QR buttons now carry the enrolled child
id (`onboarding:show_qr:<child_user_id>`); the handler verifies the
requester's guardianship link for that child (fail-closed otherwise) and
provisions exactly that child. Legacy token-less buttons keep the old
resolution so in-flight buttons from before the deployment keep working.
`_prepare_instance`'s ready button is also child-bound when the provisioned
user is an enrolled child.

### 10.2b Multi-guardian QR recipient resolution

`_guardian_phone_for_child()` no longer picks `links[0]` or falls back to
unauthorized pending links. Recipient resolution for a child's asynchronous
system messages (WAHA pairing QR, disconnect notices) is now:

1. The **authorized requesting guardian** — recorded in-memory when a
   guardian clicks a child-bound QR/provisioning action
   (`_pairing_requesters`), and re-verified against their link at delivery
   time (a revoked requester receives nothing).
2. Fallback (restart mid-pairing, or notices without a requester): the
   **most-recently-authorized** guardian (pending-authorized links first,
   then active links).
3. If NO authorized guardian exists → the message is **dropped** with a
   warning — never sent to the child's own phone and never to an
   unauthorized guardian.

The routing hint is deliberately in-memory: it covers an in-flight pairing
interaction (QR TTL ~120 s); a restart falls back to the deterministic
authorized-first resolution, and the guardian can re-request the QR via the
on-demand path (which delivers synchronously to the requester).

### 10.3 Rollback behavior (documented, not auto-executed)

- **0071 → 0070** (safe, verified by test): drops only the partial unique
  index `uq_guardian_consent_challenges_open_enrollment`. Consent tables and
  data untouched.
- **0070 / 0069 downgrade** would DROP `guardian_consent_challenges` /
  `guardian_consents`. These are **consent audit records** — a production
  downgrade must export them and get legal sign-off first. Do not downgrade
  past 0070 without that review; the migrations' docstrings repeat this.
- Rolling deployment order: application first (new code parses both old and
  new button formats), then migrations. Old-format clicks fail closed with a
  fresh consent request (tested end-to-end).

## Pseudonymization policy revision (Dec 2026, owner-directed)

Stable-pseudonymized ingestion follows the revised Phase 2E policy:
**personal-name pseudonymization is best-effort; technical-identifier
pseudonymization is mandatory.** Uncertainty about personal names never
blocks monitoring: a message whose name replacement is ambiguous,
refused or unresolvable still ingests with the unresolved personal name
verbatim (partial pseudonymization), while phone numbers, JIDs, LIDs
and chat identifiers always undergo deterministic HMAC redaction.
Technical privacy failures, registry integrity failures and invalid
envelopes remain fail-closed. After bounded model retries, a
model-unavailable message ingests through the deterministic-identifier-
only fallback (names verbatim, no model output persisted) — monitoring
continuity for child safety takes precedence over name privacy in the
model-unavailable window. Aggregate telemetry distinguishes fully from
partially pseudonymized messages and unresolved-name counts; residual
personal names in partially-pseudonymized content are a documented,
measured privacy trade-off approved by the owner (see
`tests/evaluation/pseudonymization/PHASE_2E_PRECONDITIONS_REPORT_2026-12-24.md`).
