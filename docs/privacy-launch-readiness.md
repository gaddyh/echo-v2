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
| WAHA GOWS agents (UpCloud VMs) → `POST /internal/waha/batch` | child WhatsApp → Echo | Raw Whatsmeow envelopes (text, JIDs, media keys), SHA-256 verified, persisted verbatim in `waha_event_inbox.data` | `app/waha_routes.py`, migration `0062` |
| Baileys connector (Render) → `whatsapp_connector.event_inbox` (same DB) | child WhatsApp → Echo | Raw events claimed by `BaileysMessageConsumer` | `services/baileys_message_consumer.py` |
| 360dialog webhooks | parent WhatsApp (bot) → Echo | Parent messages, button clicks, contacts (vCard) | `app/webhooks/dialog360.py` |
| Green API webhooks | user WhatsApp → Echo | Legacy ingestion path | `app/webhooks/green.py` |

### 1.2 Persistence of conversation data (all ✅ repo-verified)

- `messages` — raw message text (including media-derived transcripts/summaries
  written back over `text`), `sender_id`/`chat_id` (phone-bearing JIDs in
  private chats), `sender_name`, `chat_name`, timestamps, media metadata.
  Migration `0005` + later column additions.
- `message_enrichments` — AI-generated media/link summaries. Migration `0046`.
- `waha_event_inbox.data` — **raw envelope JSON including message text**, kept
  after `processed` (see retention matrix). Migration `0062`.
- Guard assessments/incidents/alerts — AI summaries, reasons, evidence
  message IDs, chat names. Migrations `0040`, `0050`, `0057`, `0038`.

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
pseudonymized to role labels (`child`, `other_1`, …) in
`services/guard_conversation.py`; child's name and chat ID are sent; message
text is sent unredacted. No other redaction exists.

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
| `waha_event_inbox.data` raw envelopes (incl. content) | `waha_event_inbox` | Durable intake / retry | **Indefinite** after `processed` (no delete path exists) | None — **missing** | Purge processed rows after 7–30 days (highest-priority gap: contains raw history-sync content) |
| Media binaries | Content-addressed temp cache (`WAHA_MEDIA_CACHE_DIR` / `$TMPDIR`) | Enrichment | ~24 h best-effort unlink | Automatic (best-effort) | OK as-is; document best-effort nature |
| Media-derived text (transcripts/summaries) | `messages.text`, `message_enrichments` | Analysis | Indefinite | Account deletion cascade | Same as raw messages |
| Guard assessments/incidents/alerts | `guard_*`, `alerted_incidents`, outcome tables | Audit trail, dedup | Indefinite | Account deletion cascade | Define retention aligned with legal advice |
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

- **Table** `guardian_consents` (migration `0069`): guardian, child,
  `consented_at` (UTC), `privacy_policy_version` + `privacy_policy_sha256`,
  `consent_message_version` + full `consent_message_snapshot`,
  `provider_event_id` (unique — idempotent on provider redelivery), append-only.
- **Enforcement:** `handle_onboarding_authorize` persists the record
  **before** authorizing the link; persistence failure or missing repository
  ⇒ fail closed (no authorization, no QR). Provisioning gates added to
  `start_pairing`, `show_pairing_qr`, `_resend_qr` for pending-unauthorized
  child enrollments. `_activate_child_connection` already required
  `guardian_authorized_at`.
- **Stale/duplicate events:** authorize clicks are bound to the enrollment the
  message was presented for (in-memory challenge map); clicks whose enrollment
  is no longer pending are rejected and the current enrollment re-presented.
- **Legacy users:** links authorized before this deployment keep working
  (grandfathered via `guardian_authorized_at`); **no consent records are
  fabricated** for them. A re-consent strategy for them is decision D2 below.
- **Policy versioning:** `PRIVACY_POLICY_VERSION` + pinned SHA-256
  (`services/guard_consent.py`); archived versions served at
  `/guard/privacy/versions/{version}` (`static/privacy_archive/`); drift test
  forces conscious version bumps.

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
- **O10 — In-memory consent challenge map** is per-process; after a restart
  the stale-click check is skipped until the next authorization message.
  Acceptable for the single-process bot; documented in code.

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
- [ ] O10: Persist consent challenges if the service becomes multi-process.
