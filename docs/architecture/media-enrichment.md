# Media & Link Enrichment — Architecture

Read this document when working with: media enrichment, media summarizers,
Gemini video analysis, video link handling, YouTube analysis, enrichment
versioning/caching, or the media download security boundaries (SSRF guard).

## Revision-aware enrichment (edited messages, Dec 2026)

Enrichment is **revision-aware across its whole lifecycle**: every
`message_enrichments` row carries the message revision it belongs to
(`source_edited_at` — the message's `edited_at`; migration `0100`; NULL =
a never-edited message), and the recorded revision governs every state
transition:

- **Claim**: the claim RECORDS the revision it is producing for, and
  supersession is **DIRECTIONAL — only a strictly NEWER revision may
  reclaim an existing row** (fresh: attempt budget reset, previous
  text/kind cleared), whatever its status, backoff or lease. The
  reverse ordering never supersedes: a worker holding a STALE message
  snapshot (an older revision, or a never-edited one against an edited
  row — NULL is the oldest revision) is **rejected outright, regardless
  of the newer row's status** (active or expired lease, failed with
  elapsed or active backoff, pending, completed, terminal) — it can
  never clobber a newer revision's claim, retry counter or enrichment.
  A row for the SAME revision follows the normal ladder: the attempt
  counter advances across failures (retries are **bounded**, never
  reset to 1 by the fence), the retry backoff is respected, and a
  concurrent claim for the same revision **cannot steal an active
  lease**.
- **Fail/defer**: preserve the claimed revision — the retry ladder and
  backoff stay bound to the revision they were earned for.
- **Cache hit / terminal / backoff gate (service)**: the revision is
  checked FIRST. A COMPLETED row is a cache hit only for its own
  revision; a TERMINAL row or a retry backoff belonging to an OLDER
  revision never blocks the edited content (e.g. an unreachable URL
  replaced by a working one is re-enriched, not permanently blocked);
  a TERMINAL row for the CURRENT revision keeps the historical
  behavior (the primary path serves the message's CURRENT text).
- Never-edited messages keep the exact historical behavior (NULL
  revisions match NULL — the fence only ever rejects rows whose
  recorded revision differs).
- Scope by target: media messages whose caption is served directly
  (image/document with caption — the analyzer input is the message
  text) are inherently fresh; the fence matters for the summaries that
  EMBED the caption (video summaries always include the caption) and
  for replaced-URL link summaries.

## Gemini Video Enrichment

- `GeminiVideoSummarizer` (`services/gemini_video_summarizer.py`) provides
  semantic understanding of WhatsApp videos using Gemini's native
  video+audio input.
- Feature flag: `GEMINI_VIDEO_ENABLED` (defaults `false`). When disabled,
  videos fall back to the existing `_video_placeholder` path.
- Default model: `gemini-3.5-flash-lite` (configurable via
  `GEMINI_VIDEO_MODEL`). Measured ~15s per 16MB video vs ~244s with
  `gemini-3.8-flash` (historical measurement, not a guarantee).
- The whole video file is sent inline (no ffmpeg trimming). A bounded
  streaming download aborts on overflow with `VideoTooLargeError` (default
  cap `GEMINI_VIDEO_MAX_BYTES=15MB`), which is marked terminal immediately
  (no retry).
- Gemini describes; the existing Guard analyzers decide. No risk
  classification or notification policy is added.
- Videos are always enriched (`_target` returns `MEDIA_SUMMARY` for all
  videos, including captioned ones). Caption is preserved alongside the
  Gemini description (`caption | description`).
- Per-kind versioning: `VIDEO_ENRICHMENT_VERSION`
  (default `2026-10-23.video.1`) is used only for video messages, so
  existing image/document/audio/link enrichments are not reprocessed on a
  version bump.
- Processing mode: `GEMINI_VIDEO_MEDIA_PROCESSING` selects `static`
  (1 FPS frame extraction, Gemini default) or `agentic` (model-driven
  timeline navigation; the model reads transcripts first and loads only
  relevant segments on demand). No special pricing — billed per token.
  Applies only to inline (downloaded) videos; the YouTube path always stays
  static because its `GEMINI_VIDEO_YOUTUBE_MAX_SECONDS` clipping cap is a
  static-only feature. Supported by `gemini-3.5-flash-lite` and later
  Flash models (no model change needed; `gemini-3.7-flash` also works).
  Google's guidance: agentic is best for long-form video (>5–10 min); on
  short clips it can use MORE tokens and latency (navigation thought tokens
  + tool round-trips), so a one-week trial should compare `total_tokens`
  in `ai_usage_events` before/after (`total_token_count` already includes
  thought + tool-use tokens, so measured costs stay accurate).

### Environment variables

| Variable | Default | Description |
|---|---|---|
| `GEMINI_VIDEO_ENABLED` | `false` | Enable Gemini video enrichment |
| `GEMINI_API_KEY` | — | Gemini API key (required when enabled) |
| `GEMINI_VIDEO_MODEL` | `gemini-3.5-flash-lite` | Gemini model for video analysis |
| `GEMINI_VIDEO_MAX_BYTES` | `15728640` (15MB) | Max accepted video size; oversized → terminal |
| `GEMINI_VIDEO_MEDIA_PROCESSING` | unset (SDK default: static) | `static` or `agentic` processing for inline videos |
| `VIDEO_ENRICHMENT_VERSION` | `2026-10-23.video.1` | Per-kind enrichment version for videos |

## Video Link Enrichment

- Detects direct video file URLs (`.mp4`/`.mov`/`.webm`/`.mkv`) and
  YouTube URLs (`/watch`, `youtu.be/`, `/shorts/`, `/embed/`) in text
  messages and routes them through the existing `GeminiVideoSummarizer`
  instead of the webpage summarizer.
- Feature flag: `VIDEO_LINK_ENRICHMENT_ENABLED` (defaults `false`). When
  disabled, video links fall through to the existing `LINK_SUMMARY`
  webpage path (no behavior change).
- Direct video URLs reuse the existing `summarize_media` path (download →
  Gemini), including the 15 MB cap, caching, and retries. YouTube URLs use
  a separate `summarize_youtube` method that passes the URL directly to
  Gemini via the Interactions API (no local download).
- SSRF guard (security invariant): the existing `_download_bounded`
  validates every destination **before** connecting — HTTPS-only, rejects
  private/loopback/link-local/reserved/cloud-metadata IPs, disables
  auto-redirects and re-validates each redirect hop. The request to an
  unsafe destination never happens.
- YouTube cost cap: `GEMINI_VIDEO_YOUTUBE_MAX_SECONDS` (default 60) clips
  analysis to the first N seconds via Gemini's `video_metadata`
  (`start_offset`/`end_offset`). Static processing (1 FPS frame
  extraction) is Gemini's default; clipping is only supported in static
  mode. If the installed `google-genai` SDK rejects `video_metadata`, the
  YouTube path raises `MediaSummaryError` (terminal) rather than silently
  processing the whole video. **Validate with a real YouTube URL before
  enabling.**
- Fallback: transient Gemini failures use the existing enrichment retry
  mechanism; permanent failures terminate. No webpage-summarizer fallback
  is added (the existing `LINK_SUMMARY` path still handles non-video
  links).
- Cache separation: the enrichment cache is keyed by
  `(message_id, enrichment_version)`, not `kind`. A distinct
  `VIDEO_LINK_ENRICHMENT_VERSION` ensures previously-summarized YouTube
  URLs (under the shared `LINK_SUMMARY` version) are reanalyzed as
  `VIDEO_LINK_SUMMARY` when the feature is enabled. The old rows remain
  but are no longer consulted.
- Metrics: `url_kind` (`direct_video` / `youtube`) is classified in
  `_enrich_message` **before** `_produce` is called, so it is available on
  both success and failure `media.enrichment.completed/failed` pipeline
  events. `outcome` is derived from `event_name` in pilot SQL.
- Privacy: `pipeline_events` carries only `url_kind`, not the URL itself.
  The enrichment text includes the URL for the analyzer's context (same
  as today's `LINK_SUMMARY`).
- Pilot limitation: YouTube support is preview-only and works for public
  videos. Private/unlisted videos will fail and terminate (no fallback).

### Environment variables

| Variable | Default | Description |
|---|---|---|
| `VIDEO_LINK_ENRICHMENT_ENABLED` | `false` | Enable video link enrichment |
| `VIDEO_LINK_ENRICHMENT_VERSION` | `2026-10-24.video_link.1` | Per-kind enrichment version for video links |
| `GEMINI_VIDEO_YOUTUBE_MAX_SECONDS` | `60` | Cap YouTube analysis to first N seconds |

## Shared SSRF-safe fetcher (`services/safe_fetch.py`)

One fetcher for every external link/media retrieval in Echo — webpage
link summarization (`summarize_link`), video-link download
(`GeminiVideoSummarizer._download_bounded` delegates to it) and the
Newsletter V2 LinkInspector. Do not add a second fetcher; route new
callers through `SafeFetcher`.

Security invariants (preserve in any change):

- **Public HTTPS destinations only** — non-HTTPS schemes, URLs with
  embedded credentials (userinfo) and URLs without a hostname are
  rejected before any connection. Note: the `summarize_link` path
  previously accepted plain-HTTP URLs; it now rejects them (a
  deliberate security hardening — the enrichment fails retryably and
  the analyzer still sees the original message text).
- **Validation before connecting** — the hostname is resolved and the
  fetch is rejected when ANY resolved address is private, loopback,
  link-local, reserved, unspecified or the cloud-metadata address.
  This includes every redirect hop: auto-redirects are disabled and
  each hop is re-validated manually (bounded redirect chain).
- **DNS-rebinding protection through IP pinning** — the connection is
  made to the pre-validated resolved IP with SNI/`Host` set to the
  original hostname, so a DNS answer cannot change between validation
  and connection; TLS certificate verification runs against the
  original hostname.
- **Bounded downloads, timeouts and redirect limits** — streaming
  reads abort as soon as the running total exceeds `max_bytes`; the
  client has a total request timeout.
- **No authentication, cookies or user sessions** — a plain
  unauthenticated GET; no credential headers are ever attached.
- **Sanitized errors and logging** — error messages carry the
  hostname, status codes and exception class names only; never full
  (possibly signed) URLs, never response bodies.

`download_media` (WhatsApp CDN media for image/document/audio
summarization) remains the connector-trusted path for pre-authorized
signed CDN URLs; remote fetches inside the enrichment providers route
through the shared fetcher's validation surface.
