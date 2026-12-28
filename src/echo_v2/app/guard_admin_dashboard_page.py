"""Echo Operations Center admin dashboard page (vanilla JS, no framework).

Renders the /api/debug/guard/admin snapshot: one page that answers the
operational health of the entire Echo platform in five seconds, then drills
into any problem. Strictly admin-only (wls session cookie +
GUARD_OPERATIONS_ADMIN_USER_IDS); parent-facing Guard Activity stays a
separate page. Read-only — the dashboard never enqueues WAHA management
commands or makes provider HTTP calls.

The analyzer–judge agreement matrices and their drill-down (evaluations
browser + investigation) are the shared single implementation from
``guard_agreement_components`` — the Guard Overview page embeds the same
components.

Desktop-first layout: no page-level max-width (the viewport is the limit),
every table lives inside its own horizontally scrollable wrapper so wide
tables never push the page sideways, and flex/grid children can shrink
(min-width:0). Visual hierarchy, top to bottom: global system health
summary band → attention required → tab bar. Below the tab bar the
diagnostics are grouped into four in-page tabs (System Health, AI Quality,
Costs & Performance, Errors & Incidents) with accessible tablist semantics;
legacy #anchors deep-link into their tab, and switching tabs never rewrites
the URL hash and never refetches data. All detail interactions reuse the
existing row-click detail endpoints (users in a right-side drawer, workers
in an expandable row); filters above the user table operate client-side on
already-loaded data — no additional polling or API calls are introduced.
"""

from echo_v2.app.guard_agreement_components import (
    GUARD_AGREEMENT_CSS,
    GUARD_AGREEMENT_JS,
    GUARD_COGNITIVE_AGREEMENT_JS,
    GUARD_REVIEW_PANEL_JS,
)

ADMIN_DASHBOARD_PAGE = (
    r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Echo Operations Center</title>
<style>
:root{font-family:Inter,system-ui,-apple-system,"Segoe UI",sans-serif;color:#17202a;background:#f3f6f8;line-height:1.45}
*{box-sizing:border-box}body{margin:0}
.wrap{padding:20px 24px 64px;min-width:0}
h1,h2,h3,p{margin:0}
h1{font-size:1.3rem;letter-spacing:-.01em}
h3{font-size:.86rem;margin-bottom:6px}
.muted{color:#6d7b86;font-size:.84rem}.tiny{font-size:.74rem;color:#8b98a3}
.top{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;margin-bottom:12px;flex-wrap:wrap}
.controls{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.controls select,.controls input,.controls button,.toolbar select,.toolbar input{border:1px solid #cbd5dc;border-radius:8px;background:#fff;padding:7px 10px;font:inherit;font-size:.84rem;color:#17202a}
.controls a.btn-link{border:1px solid #cbd5dc;border-radius:8px;background:#fff;padding:7px 10px;font:inherit;font-size:.84rem;color:#17202a;text-decoration:none;cursor:pointer}
.controls a.btn-link:hover{border-color:#7aa6d8}
.controls button,.btn{cursor:pointer}
.controls button.active{background:#2a78d0;color:#fff;border-color:#2a78d0}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 14px}
.tab{border:1px solid #cbd5dc;border-radius:8px;background:#fff;padding:8px 14px;font:inherit;font-size:.84rem;cursor:pointer;color:#17202a}
.tab:hover{border-color:#7aa6d8}
.tab.active{background:#2a78d0;color:#fff;border-color:#2a78d0}
.tab:focus-visible{outline:2px solid #2a78d0;outline-offset:1px}
.tab-pane[hidden]{display:none}
.badge{display:inline-flex;align-items:center;gap:6px;padding:5px 12px;border-radius:999px;font-size:.78rem;font-weight:700}
.badge.healthy{background:#e4f6ec;color:#176b43}.badge.warning{background:#fdf3e0;color:#9a6300}.badge.critical{background:#fdeaea;color:#a32020}.badge.unknown,.badge.unavailable{background:#eef1f3;color:#5d6b76}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(146px,1fr));gap:10px;margin:12px 0}
.card,.panel{background:#fff;border:1px solid #e2e7ee;border-radius:12px;box-shadow:0 1px 2px #16283b0a}
.card{padding:10px 12px;min-width:0}.card strong{display:block;font-size:1.22rem;margin-top:2px;font-variant-numeric:tabular-nums}.card span{font-size:.74rem;color:#6d7b86}.card.warn strong{color:#b45b00}.card.bad strong{color:#c23b3b}.card.good strong{color:#16834d}
.panel{padding:14px 18px 16px;margin-bottom:18px;min-width:0}
.panel h2{font-size:.95rem;margin-bottom:4px}
.row{display:flex;gap:18px;flex-wrap:wrap;align-items:flex-start}
.row>div{flex:1 1 340px;min-width:0}
.band-panel{padding:14px 18px}
.band{display:flex;flex-wrap:wrap;align-items:stretch}
.band .kpi{flex:1 1 128px;min-width:126px;padding:2px 18px;border-left:1px solid #edf0f3}
.band .kpi:first-child{border-left:none;padding-left:0}
.klabel{font-size:.7rem;color:#6d7b86;text-transform:uppercase;letter-spacing:.05em}
.kpi strong{display:block;font-size:1.55rem;font-weight:650;line-height:1.15;margin:2px 0 1px;font-variant-numeric:tabular-nums}
.ksub{display:block;font-size:.72rem;color:#8b98a3}
.kpi.good strong{color:#16834d}.kpi.warn strong{color:#b45b00}.kpi.bad strong{color:#c23b3b}
.strip{display:flex;flex-wrap:wrap;gap:4px 18px;margin-top:12px;padding-top:10px;border-top:1px solid #edf0f3}
.strip .chip{font-size:.76rem;color:#5d6b76;white-space:nowrap}.strip .chip b{color:#17202a;font-variant-numeric:tabular-nums;margin-left:5px}.strip .chip b.warn{color:#b45b00}.strip .chip b.bad{color:#c23b3b}
.issue{display:flex;gap:10px;align-items:baseline;padding:8px 12px;border-radius:9px;margin-top:6px;font-size:.84rem;border:1px solid transparent}
.issue.clickable{cursor:pointer}.issue.clickable:hover{filter:brightness(.985)}
.issue.critical{background:#fdf2f2;border-color:#f5d7d7}.issue.warning{background:#fdf8ec;border-color:#f3e3bb}.issue.info{background:#f6f8fa;border-color:#e2e7ee}
.issue b{flex:0 0 auto;white-space:nowrap}
.issue .imsg{flex:1 1 auto;min-width:0;color:#48555f}
.issue .scope{font-family:ui-monospace,monospace;font-size:.72rem;color:#8b98a3;flex:0 0 auto}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:10px 0 0}
.toolbar input{min-width:230px}
.toolbar .count{margin-left:auto}
.table-wrap{overflow-x:auto;margin-top:10px;border:1px solid #edf0f3;border-radius:9px}
.table-wrap.tall{max-height:min(68vh,620px);overflow:auto}
.table{width:100%;border-collapse:separate;border-spacing:0;font-size:.82rem}
.table th,.table td{text-align:left;padding:10px 12px;border-bottom:1px solid #eef1f4;vertical-align:middle;white-space:nowrap}
.table thead th{position:sticky;top:0;background:#fbfcfd;z-index:2;font-size:.7rem;text-transform:uppercase;letter-spacing:.04em;color:#5d6b76;font-weight:600;border-bottom:1px solid #e2e7ee}
.table tbody tr:last-child td{border-bottom:none}
.table tbody tr:hover td{background:#f8fafb}
tr.clickable{cursor:pointer}
th[data-k]{cursor:pointer;user-select:none}th[data-k]:hover{color:#17202a}
th.s-asc::after{content:" ↑";font-size:.8em}th.s-desc::after{content:" ↓";font-size:.8em}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
.warn-text{color:#b45b00;font-weight:600}.bad-text{color:#c23b3b;font-weight:600}
.pill{display:inline-block;padding:2px 9px;border-radius:999px;font-size:.72rem;font-weight:600}
.pill.healthy,.pill.connected_processing,.pill.connected,.pill.ok,.pill.completed,.pill.success,.pill.processed,.pill.sent,.pill.good,.pill.recovered{background:#e4f6ec;color:#176b43}
.pill.warning,.pill.degraded,.pill.pairing_required,.pill.retryable,.pill.pending,.pill.scheduled,.pill.claimed,.pill.processing,.pill.starting,.pill.provisioning,.pill.inactive,.pill.awaiting_pairing,.pill.ingestion_backlog,.pill.connection_unverified,.pill.retrying,.pill.worker_degraded,.pill.worker_unassigned,.pill.worker_starting{background:#fdf3e0;color:#9a6300}
.pill.critical,.pill.failed,.pill.terminal,.pill.exhausted,.pill.disconnected,.pill.blocked,.pill.suspended,.pill.stale,.pill.error,.pill.worker_offline,.pill.processing_failures,.pill.bad{background:#fdeaea;color:#a32020}
.pill.unknown,.pill.unavailable,.pill.na{background:#eef1f3;color:#7c8a94}
.mono{font-family:ui-monospace,monospace;font-size:.74rem;word-break:break-all}
.empty{padding:14px 0;color:#6d7b86;font-size:.84rem}
.empty.ok{color:#16834d}
.chart{display:flex;align-items:end;gap:3px;padding:14px 2px 26px;border-bottom:1px solid #e2e7ee;overflow-x:auto}
.bar{min-width:9px;background:#2a78d0;border-radius:3px 3px 0 0;position:relative;flex:1;max-width:34px}
.bar.amber{background:#e0a13c}.bar.red{background:#d06060}.bar.green{background:#3aa56d}.bar.gray{background:#b6c2ca}
.bar span{position:absolute;bottom:-22px;left:50%;transform:translateX(-50%);font-size:9px;color:#8b98a3;white-space:nowrap}
.legend{display:flex;gap:12px;flex-wrap:wrap;margin-top:6px}.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:-1px}
details summary{cursor:pointer;font-weight:600;padding:6px 0;color:#2a78d0}
.tooltip{border-bottom:1px dotted #9aa7b0;cursor:help}
.na{color:#9aa7b0;font-style:italic}
.user-cell b{display:block;font-weight:600;font-size:.86rem;max-width:280px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.user-cell .uid{font-size:.7rem;color:#8b98a3}
.reason{max-width:230px;overflow:hidden;text-overflow:ellipsis}
.meter{display:inline-block;width:42px;height:4px;border-radius:2px;background:#edf0f3;vertical-align:middle;margin-right:7px;overflow:hidden}
.meter>span{display:block;height:100%;background:#2a78d0;border-radius:2px}
.meter>span.full{background:#c23b3b}
.kv{display:flex;gap:8px;justify-content:space-between;font-size:.78rem;padding:3px 0;border-bottom:1px dashed #edf0f3}
.kv span{color:#6d7b86}.kv b{text-align:right}
.counters{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}
.counters .chip{background:#f2f6f8;border:1px solid #e2e9ee;border-radius:8px;padding:6px 10px;font-size:.78rem}
.counters .chip b{display:block;font-size:.95rem;font-variant-numeric:tabular-nums}
.err-filters{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0}
.err-filters select,.err-filters button{border:1px solid #cbd5dc;border-radius:8px;background:#fff;padding:6px 10px;font:inherit;font-size:.82rem}
.cognitive-perf{border-left:3px solid #2a78d0}
.chart-head{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin:18px 0 8px}
.metric-switch{display:flex;gap:4px;flex-wrap:wrap}
.metric-switch button{border:1px solid #cbd5dc;border-radius:8px;background:#fff;padding:5px 11px;font:inherit;font-size:.78rem;cursor:pointer;color:#48555f}
.metric-switch button.active{background:#2a78d0;color:#fff;border-color:#2a78d0}
.phase-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:14px}
.phase{border:1px solid #edf0f3;border-radius:10px;padding:10px 12px 12px;min-width:0}
.phase-head{display:flex;align-items:baseline;gap:8px;margin-bottom:8px}
.phase-head .dot{width:10px;height:10px;border-radius:3px;flex:0 0 auto}
.phase-head b{font-size:.76rem;letter-spacing:.08em;text-transform:uppercase;color:#48555f}
.phase-head span{font-size:.72rem;color:#8b98a3}
.srow{display:grid;grid-template-columns:132px 1fr 76px;gap:8px;align-items:center;padding:3px 0}
.srow .slbl{font-size:.78rem;color:#48555f;text-align:right;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.srow .strack{background:#f2f6f8;border-radius:4px;height:14px;position:relative;min-width:0}
.srow .sbar{position:absolute;top:0;bottom:0;left:0;border-radius:4px}
.srow .sval{font-size:.76rem;color:#5d6b76;font-variant-numeric:tabular-nums}
.stackbar{display:flex;height:16px;border-radius:6px;overflow:hidden;margin:10px 0 4px}
.stackbar span{height:100%}
.cognitive-outcomes{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0}
.ochip{border-radius:10px;padding:8px 14px;font-size:.78rem;display:flex;flex-direction:column;min-width:104px;border:1px solid transparent}
.ochip b{font-size:1.25rem;font-variant-numeric:tabular-nums;line-height:1.2}
.ochip span{font-size:.7rem;opacity:.85}
.oc-alert{background:#fdeaea;color:#a32020;border-color:#f5d7d7}
.oc-noalert{background:#e4f6ec;color:#176b43;border-color:#d5eede}
.oc-review{background:#fdf3e0;color:#9a6300;border-color:#f3e3bb}
.oc-tech{background:#eef1f3;color:#5d6b76;border-color:#e2e7ee}
.osep{flex:0 0 auto;align-self:center;color:#b6c2ca;font-size:1rem;padding:0 2px}
.drawer{position:fixed;top:0;right:0;height:100vh;width:min(480px,100vw);background:#fff;border-left:1px solid #e2e7ee;box-shadow:-12px 0 32px #16283b1f;transform:translateX(103%);transition:transform .18s ease;z-index:60;display:flex;flex-direction:column}
.drawer.open{transform:none}
.drawer-head{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:13px 18px;border-bottom:1px solid #edf0f3}
.drawer-head h3{margin:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.drawer-body{padding:14px 18px;overflow-y:auto;flex:1;min-width:0}
.user-detail{background:#f8fafb;border:1px solid #e6ecf0;border-radius:10px;padding:12px;margin:8px 0}
.drawer-body .user-detail{background:#fff}
@media(max-width:900px){
 .wrap{padding:12px}
 .band .kpi{flex:1 1 40%;padding:6px 12px}
 .band .kpi:nth-child(odd){border-left:none;padding-left:0}
 .toolbar input{min-width:0;flex:1 1 160px}
 .srow{grid-template-columns:96px 1fr 64px}
}
"""
    + GUARD_AGREEMENT_CSS
    + r"""
</style></head><body>
<aside id="drawer" class="drawer" aria-hidden="true"><div class="drawer-head"><h3 id="drawer-title">User detail</h3><button class="btn" id="drawer-close">Close</button></div><div id="drawer-body" class="drawer-body"></div></aside>
<main class="wrap">
<header class="top"><div><h1>Echo Operations Center</h1><p class="muted" id="sub">Loading operational snapshot…</p></div>
<div class="controls">
<select id="period" title="Historical window for windowed counters (live sections always show current state)"><option value="15m">15 min</option><option value="1h">1 hour</option><option value="24h" selected>24 hours</option><option value="7d">7 days</option><option value="30d">30 days</option></select>
<select id="provider" title="Server-side snapshot filter (affects API queries)"><option value="all">All providers</option><option value="waha">WAHA</option><option value="baileys">Baileys</option></select>
<select id="worker" title="Restrict worker-scoped sections to one worker"><option value="">All workers</option></select>
<input id="user" placeholder="User UUID" size="26" title="Server-side narrow by user id">
<button id="refresh" title="Refresh now">Refresh</button>
<button id="pause" title="Pause / resume auto-refresh (30s)">Pause auto</button>
<a class="btn-link" href="/debug/guard/overview" title="Product dashboard — discovery, possible misses, quality, value, economics">Guard Overview</a>
<a class="btn-link" href="/debug/guard/quality">AI Quality · GLIDE</a>
<span class="tiny" id="clock"></span>
</div></header>

<section class="panel band-panel" aria-label="System health summary">
<div class="band">
<div class="kpi"><div id="health" class="badge unknown">…</div><span class="ksub" id="band-sub">overall status</span></div>
<div class="kpi" id="k-workers"><span class="klabel">Healthy workers</span><strong>—</strong><span class="ksub"></span></div>
<div class="kpi" id="k-capacity"><span class="klabel">Available capacity</span><strong>—</strong><span class="ksub"></span></div>
<div class="kpi" id="k-connected"><span class="klabel">Connected users</span><strong>—</strong><span class="ksub"></span></div>
<div class="kpi" id="k-monitoring"><span class="klabel">Healthy monitoring</span><strong>—</strong><span class="ksub"></span></div>
<div class="kpi" id="k-attention"><span class="klabel">Users needing attention</span><strong>—</strong><span class="ksub"></span></div>
<div class="kpi" id="k-commands"><span class="klabel">Pending / failed commands</span><strong>—</strong><span class="ksub"></span></div>
</div>
<div class="strip" id="overview"></div>
</section>

<section class="panel" id="attention-panel"><h2>Attention required <span class="muted" id="issue-count"></span></h2><div id="issues"></div></section>

<section class="panel" id="live-analyzer-queue"><h2>Live analyzer queue <span id="live-queue-time" class="muted"></span></h2><div id="live-queue-body" aria-live="polite">Loading…</div><details><summary>What the states mean</summary><p class="muted">Waiting: unclaimed chats with activity beyond the last checkpoint, including collection interval, ready backlog and missing schedule (subsets shown in parentheses). Processing: worker holds the chat analysis lock. Locked: a worker skipped the chat because its current lock is occupied; the original worker may still be processing it. Retry: scheduled technical or evidence retry (due shown in parentheses). A chat appears in exactly one state. All children, independent of dashboard filters; excludes WFM and judges.</p></details></section>

<nav class="tabs" role="tablist" aria-label="Dashboard sections"><button type="button" role="tab" id="tab-system-health" class="tab active" aria-controls="pane-system-health" aria-selected="true">System Health</button><button type="button" role="tab" id="tab-ai-quality" class="tab" aria-controls="pane-ai-quality" aria-selected="false" tabindex="-1">AI Quality</button><button type="button" role="tab" id="tab-costs-performance" class="tab" aria-controls="pane-costs-performance" aria-selected="false" tabindex="-1">Costs & Performance</button><button type="button" role="tab" id="tab-errors-incidents" class="tab" aria-controls="pane-errors-incidents" aria-selected="false" tabindex="-1">Errors & Incidents</button></nav>
<section class="tab-pane" id="pane-system-health" role="tabpanel" aria-labelledby="tab-system-health">

<section class="panel cognitive-perf" id="cognitive-performance"><h2>Cognitive Analyzer — Performance</h2><p class="muted">The active analyzer for private and group conversations. Batch latency is the marker row's end-to-end duration — stages run in parallel and are never summed. Requires review is semantic uncertainty, never a failure; technical failures are reported separately.</p><div id="cognitive-performance-body"></div></section>

<section class="panel"><h2>WAHA infrastructure</h2><p class="muted">Echo-assigned session counts are authoritative; agent-reported counts are observational. Worker health: offline = stale heartbeat; healthy/degraded/starting = the agent's worker dimension (never Echo batch POST outcomes on agents 1.1+). CPU / RAM come from optional agent resource telemetry; missing telemetry shows N/A. Click a worker for secondary detail.</p>
<div id="waha-summary" class="grid"></div><div id="workers"></div>
<div id="waha-upgrade-monitor" hidden><h3>WhatsApp Upgrade Monitor</h3><div id="waha-upgrade-body"></div></div>
<h3>Session failures</h3><p class="muted">Classified WhatsApp session failures with the original whatsmeow error preserved (agent 0.7+, WAHA_FAILURE_CLASSIFICATION_ENABLED). Active = no WORKING observed since the failure. SELF_RECOVERABLE interruptions never appear here — they show as connecting-state downtime below.</p>
<div id="waha-failures-summary" class="grid"></div><div id="waha-failures"></div>
<h3>Connecting sessions (self-recovery in progress)</h3><p class="muted">Sessions in connecting state — whatsmeow auto-reconnect handling EOF / resets / stream 503. Stale = connecting longer than the escalation threshold.</p>
<div id="waha-connecting"></div></section>

<section class="panel"><h2>WAHA delivery health</h2><p class="muted">Agent-reported message delivery (worker → Echo), an independent dimension from worker health and from Echo-side inbox processing. terminal = parked messages the agent will not retry (operator intervention); retrying = temporary retries in progress; recovered = historical retries that got through — informational, never an active problem; unknown = no telemetry (pre-1.1 agents) — never assumed healthy or zero. Idle sessions are healthy: message inactivity is not a delivery failure.</p>
<div id="waha-delivery-summary" class="grid"></div><div id="waha-delivery-sessions"></div></section>

<section class="panel"><h2>Per-user monitoring health</h2><p class="muted">Monitoring health and message inactivity are separate concepts. Click a row for full detail (no message content).</p>
<div class="toolbar"><input id="q" placeholder="Search name or user ID"><select id="view"><option value="all">All users</option><option value="attention">Needs attention</option><option value="healthy">Healthy</option></select><select id="pfilter"><option value="">Provider: all</option><option value="waha">WAHA</option><option value="baileys">Baileys</option></select><span class="tiny count" id="ucount"></span></div>
<div id="users"></div></section>

<section class="panel"><h2>Message ingestion and processing</h2><p class="muted">Durable receipt vs. processed vs. canonical ingestion. Sync/catch-up rows are labeled, not counted as live latency.</p>
<div class="row"><div><h3>Throughput by provider</h3><div id="chart-throughput" class="chart"></div></div><div><h3>Inbox outcomes</h3><div id="chart-outcomes" class="chart"></div></div></div>
<div id="ingestion"></div><details><summary>Latency percentiles</summary><div id="latency"></div></details>
<details><summary>Batch delivery counters and rejected requests</summary><div id="batches"></div></details>
<details><summary>Backlog gauges (ops_metrics samples)</summary><div id="backlog-history" class="chart"></div></details></section>

<section class="panel"><h2>Provider health</h2><p class="muted">Persisted connection state per provider; messages are canonical ingested rows. N/A means not measurable for that provider — never zero.</p><div id="providers"></div></section>

<section class="panel" id="ai-media-health"><h2>Media AI execution health</h2><p class="muted">Retrieval / decryption / enrichment / transcription classified by typed errors. Success rate denominator: media with an enrichment row; retrieval and AI processing failures remain distinct where persisted.</p><div id="media"></div></section>

<section class="panel"><h2>Parent notification delivery</h2><p class="muted">Counts Guard parent notifications only (scheduled_actions with kind guard_parent_attention / guard_exposure_alert — feedback acknowledgments and other bot sends excluded). "Sent" = provider API acceptance, recorded as the action's provider message id. No device delivery receipts exist anywhere in Echo — do not read it as delivered-to-device.</p><div id="notifications"></div></section>

<section class="panel"><h2>WAHA session management and onboarding</h2><p class="muted">Command lifecycle, session lifecycle, onboarding timings. Read-only — no management actions.</p><div id="management"></div></section>
</section>
<section class="tab-pane" id="pane-ai-quality" role="tabpanel" aria-labelledby="tab-ai-quality" hidden>

<section class="panel" id="ai-analyzers"><h2>AI analyzers</h2><p class="muted">Assessments, provider invocation attempts, and skipped/empty contexts are separate measures. Analyzer decision distributions preserve each component’s native labels.</p><div id="guard"></div></section>

<section class="panel" id="ai-funnel"><h2>Guard pipeline funnel</h2><p class="muted">Stages show persisted counts only. Stages with mismatched units or no cohort linkage are not converted into rates.</p><div id="ai-funnel-body"></div></section>

<section class="panel" id="guard-judges"><h2>Judges and analysis quality · Guard Judges</h2><p class="muted">Production judge evaluations are independent judge-assessed signals, not analyzer accuracy. Human-confirmed correctness is unavailable here; offline gold evaluation is a separate test metric and is not shown as production quality. Aggregate views never load conversation content. Sensitive snapshots load only after an authorized operator opens an evaluation; those accesses and human validations are audited and retained with the evaluation.</p>
<div class="toolbar"><label class="tiny" for="judge-period">Time range</label><select id="judge-period"><option value="today">Today (UTC)</option><option value="24h" selected>Last 24 hours</option><option value="7d">Last 7 days</option><option value="30d">Last 30 days</option></select><label class="tiny" for="judge-guard-filter">Guard</label><select id="judge-guard-filter"><option value="">All guards</option><option value="security">Security</option><option value="exposure">Exposure</option><option value="newsletter">Newsletter</option></select><label class="tiny" for="judge-verdict-filter">Verdict</label><select id="judge-verdict-filter"><option value="">Incorrect and uncertain</option><option value="incorrect">Incorrect</option><option value="uncertain">Uncertain</option></select><label class="tiny" for="judge-category-filter">Failure category</label><select id="judge-category-filter"><option value="">All categories</option></select><button id="judge-refresh">Refresh judges</button></div>
<div id="judge-budget" class="grid"></div><div class="row"><div id="judge-security-col"><h3>Security Judge</h3><div id="judge-security"></div></div><div id="judge-exposure-col"><h3>Exposure Judge</h3><div id="judge-exposure"></div></div><div id="judge-newsletter-col"><h3>Newsletter Judge</h3><div id="judge-newsletter"></div></div></div>
<h3 style="margin-top:14px">Analyzer–Judge Agreement</h3><p class="muted">Persisted analyzer decisions by judge-proposed decisions under the binary analyzer contract (2×2). Historical semantic-null analyzer decisions from the tri-state contract era are counted as false at the reporting layer only — persisted records are unchanged. Operational nulls, missing judgments, execution failures, uncertain judge verdicts without an explicit decision, and nulls that cannot be reliably classified are never counted as false; they are excluded and reported with counts and reasons under each matrix. This is analyzer–judge agreement, not ground-truth accuracy. Select any cell to inspect examples.</p><div id="judge-agreement"></div><h3 style="margin-top:14px">Verdict trends by day and version</h3><div id="judge-verdict-trends"></div><h3 style="margin-top:14px">Recent disagreements</h3><div id="judge-disagreements"></div><h3 style="margin-top:14px">Waiting For Me Judge</h3><div id="wfm-judge-status"></div><section id="judge-evaluation-browser" class="panel" hidden><div class="panel-head"><h3 id="judge-evaluation-title">Filtered evaluations</h3><button type="button" class="btn" id="judge-evaluation-close">Close</button></div><div id="judge-evaluation-list"></div><button type="button" class="more" id="judge-evaluation-more" hidden>Load more</button></section><section id="judge-investigation" class="panel" hidden><div id="judge-investigation-body"></div></section></section>

<section class="panel" id="review-sampling"><h2>Representative human review · stratified sampling</h2><p class="muted">Fixed stratified samples: four binary agreement cells; nine Cognitive policy cells (all but no-alert/no-alert at 100%, the ordinary no-alert/no-alert cell at the configured rate) for statistically valid production quality estimation. Reviews are blind: the conversation is shown first and analyzer/judge decisions, models, and the stratum stay hidden until the initial human label is submitted. Labels and corrections are audited in guard_judge_review_events; the sampling frame (guard_review_samples) preserves inclusion probabilities and non-selected denominators. Expired samples keep their selection — expiration is a review outcome, not a reversal. Ad hoc validation elsewhere never enters this dataset.</p>
<div class="toolbar"><label class="tiny" for="review-status-filter">Status</label><select id="review-status-filter"><option value="">All statuses</option><option value="selected">Selected · unreviewed</option><option value="reviewed">Reviewed</option><option value="expired">Expired</option><option value="not_selected">Not selected</option><option value="excluded">Excluded</option></select><label class="tiny" for="review-guard-filter">Guard</label><select id="review-guard-filter"><option value="">All guards</option><option value="security">Security</option><option value="exposure">Exposure</option><option value="newsletter">Newsletter</option><option value="cognitive">Cognitive</option></select><button id="review-refresh">Refresh samples</button></div>
<div id="review-sample-stats" class="grid"></div><div id="review-sample-list"></div><button type="button" class="more" id="review-sample-more" hidden>Load more</button><section id="review-sample-detail" class="panel" hidden><div id="review-sample-detail-body"></div></section></section>
</section>
<section class="tab-pane" id="pane-costs-performance" role="tabpanel" aria-labelledby="tab-costs-performance" hidden>
<section class="panel" id="ai-center"><h2>AI Intelligence Center</h2><p class="muted">Production AI telemetry from persisted assessments, provider usage, pipeline events, and local judge records. No conversation content is loaded here.</p><div id="ai-center-kpis" class="grid"></div><div class="row"><div><h3>Daily estimated cost</h3><div id="ai-cost-trend" class="chart"></div></div><div><h3>Component cost mix</h3><div id="ai-component-mix"></div></div></div><p class="tiny" id="ai-center-notes"></p></section>

<section class="panel" id="ai-cost-panel"><h2>AI cost intelligence</h2><p class="muted">Estimated list-price exposure from versioned pricing.yaml, not provider invoices or discounted amounts. Unpriced usage remains unknown.</p>
<div id="ai-overview" class="grid"></div><div id="ai-costs"></div></section>

<section class="panel" id="ai-history"><h2>Recent AI execution history</h2><p class="muted">One row per persisted provider attempt. Raw prompts, outputs, user IDs, chat IDs, and provider error text are excluded. Decisions and judge verdicts are unavailable because no invocation-to-assessment link is persisted.</p><div class="toolbar"><select id="ai-history-component"><option value="">All components</option><option>guard_security</option><option>guard_exposure</option><option>guard_newsletter</option><option>guard_universal</option><option>guard_cognitive</option><option>guard_cognitive_stage</option><option>wfm_analyzer</option><option>analysis_judge</option><option>media_audio</option><option>media_image</option><option>media_document</option><option>media_video</option><option>media_link</option><option>guard_incident_match</option><option>summary_rewriter</option><option>time_parser</option><option>other</option></select><select id="ai-history-provider"><option value="">All providers</option><option value="openai">OpenAI</option><option value="google">Google</option><option value="modal">Modal</option></select><select id="ai-history-model"><option value="">All models</option></select><select id="ai-history-status"><option value="">All statuses</option><option value="success">Success</option><option value="error">Error</option></select><input id="ai-history-failure" placeholder="Failure category" size="18"><button id="ai-history-refresh">Refresh history</button></div><div id="ai-history-table"></div><button id="ai-history-more" class="more" hidden>Load more</button><p class="tiny" id="ai-history-note"></p></section>
</section>
<section class="tab-pane" id="pane-errors-incidents" role="tabpanel" aria-labelledby="tab-errors-incidents" hidden>

<section class="panel"><h2>Recent errors and operational incidents</h2>
<div class="err-filters"><select id="err-sub"><option value="">All subsystems</option></select><select id="err-sev"><option value="">All severities</option><option value="retryable">Retryable</option><option value="terminal">Terminal</option></select><button id="err-more">Load more</button></div>
<div id="err-aggregates" class="counters"></div><div id="errors"></div></section>
</section>

<p class="tiny" style="margin-top:18px">UTC internally; times shown in your local timezone. Live sections (workers, backlogs, commands) always reflect current state regardless of the selected window.</p>
</main><script>
"""
    + GUARD_AGREEMENT_JS
    + GUARD_COGNITIVE_AGREEMENT_JS
    + GUARD_REVIEW_PANEL_JS
    + r"""
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&','<':'<','>':'>','"':'"',"'":'&#39;'}[c]));
const fmt=v=>v?new Date(v).toLocaleString():'—';
const ago=v=>{if(!v)return null;const s=(Date.now()-new Date(v).getTime())/1000;if(s<0)return'just now';if(s<60)return Math.round(s)+'s ago';if(s<3600)return Math.round(s/60)+'m ago';if(s<86400)return Math.round(s/3600)+'h ago';return Math.round(s/86400)+'d ago'};
const agoCell=v=>`<span title="${esc(fmt(v))}">${ago(v)||'—'}</span>`;
const num=(v,d=0)=>v===null||v===undefined?'<span class="na">N/A</span>':(typeof v==='number'?v.toLocaleString(undefined,{maximumFractionDigits:d}):esc(v));
const usd=v=>v===null||v===undefined?'<span class="na">N/A</span>':'$'+Number(v).toFixed(4);
const secs=v=>v===null||v===undefined?'<span class="na">N/A</span>':(v<10?Number(v).toFixed(1)+'s':Math.round(v)+'s');
const pill=(v,label)=>v===null||v===undefined?'<span class="pill na">N/A</span>':`<span class="pill ${esc(v)}"${label&&label!==v?` title="${esc(v)}"`:''}>${esc(label||v)}</span>`;
const cell=v=>v===null||v===undefined?'<span class="na">N/A</span>':esc(v);
let state={paused:false,users:[],errors:[],errOffset:0,sortUsers:{key:null,dir:1},expanded:new Set(),drawerUser:null,workersCache:[],wahaNotes:{},userNotes:'',judgeSnapshot:null,aiHistory:[],aiHistoryCursor:null,cognitiveStageRows:[]};
const $=id=>document.getElementById(id);

// Four-section navigation. Panes are shown/hidden only — filters, sort state,
// expanded rows and loaded data survive tab switches. Tab clicks never
// rewrite the URL hash, so deep-link anchors are preserved; the hash is only
// read (initial load + hashchange, which also covers browser back/forward).
const TABS=[['tab-system-health','pane-system-health'],['tab-ai-quality','pane-ai-quality'],['tab-costs-performance','pane-costs-performance'],['tab-errors-incidents','pane-errors-incidents']];
function activateTab(paneId){
  for(const [tabId,pane] of TABS){
    const active=pane===paneId;
    $(pane).hidden=!active;
    const btn=$(tabId);
    btn.className='tab'+(active?' active':'');
    btn.setAttribute('aria-selected',String(active));
    btn.tabIndex=active?0:-1;
  }
}
function syncTabsFromHash(){
  const raw=(typeof location!=='undefined'&&location.hash||'').slice(1);
  const el=raw?$(raw):null;
  const pane=el&&el.closest?el.closest('[role="tabpanel"]'):null;
  activateTab(pane?pane.id:TABS[0][1]);
  if(el&&el.scrollIntoView)el.scrollIntoView({behavior:'smooth',block:'start'});
}

// Existing health classifications, relabeled for humans. Raw enum values stay
// in tooltips — no new semantics are introduced on the client.
const HEALTH_LABELS={connected_processing:'Monitoring',worker_offline:'Worker offline',worker_degraded:'Worker degraded',worker_unassigned:'No worker assignment',worker_starting:'Worker starting',disconnected:'Disconnected',awaiting_pairing:'Awaiting pairing',provisioning:'Onboarding',processing_failures:'Delivery failures',ingestion_backlog:'Backlog',connection_unverified:'Unverified socket',unknown:'Unknown'};
const STATUS_LABELS={connected:'Connected',pairing_required:'Pairing required',provisioning:'Provisioning',disconnected:'Disconnected',blocked:'Blocked',suspended:'Suspended',degraded:'Degraded',init:'Init'};
const DELIVERY_LABELS={healthy:'Healthy',recovered:'Recovered',retrying:'Retrying',terminal:'Terminal',degraded:'Scan error',unknown:'Unknown'};
const DELIVERY_RANK={terminal:0,degraded:1,retrying:2,unknown:3,recovered:4,healthy:5};
const ISSUE_LABELS={whatsapp_version_changed:"WhatsApp version changed",whatsapp_registry_changed:"WhatsApp registry version changed",waha_release_available:"WAHA release available",worker_offline:'Worker unavailable',worker_degraded:'Worker degraded',session_count_mismatch:'Session count mismatch',capacity_exhausted:'Capacity exhausted',disk_utilization:'Disk utilization',awaiting_account_identity:'Account identity missing',awaiting_account_verification:'Awaiting verification',disconnected:'Disconnected',awaiting_pairing:'Re-pairing required',initial_pairing:'Initial pairing',connecting_stale:'Reconnect stalled',connection_unverified:'Unverified socket',inbox_retries_exhausted:'Inbox retries exhausted',inbox_backlog_aging:'Inbox backlog aging',expired_leases:'Expired leases',agent_backlog:'Agent delivery backlog',agent_delivery_parked:'Messages parked (terminal)',agent_delivery_retrying:'Delivery retrying',agent_delivery_scan_error:'Session storage unreadable',media_backlog_url_expiry:'Media URLs expiring',analysis_overdue:'Analysis overdue',analysis_backlog_growing:'Analysis backlog growing',analyzer_failures:'Analyzer failures',notification_failure:'Notification failed',notification_overdue:'Notification overdue',section_unavailable:'Section unavailable'};
const ATTENTION=new Set(['worker_offline','worker_degraded','worker_unassigned','worker_starting','processing_failures','disconnected','connection_unverified','ingestion_backlog','awaiting_pairing','provisioning']);
const RANK={worker_offline:0,worker_degraded:1,worker_unassigned:2,worker_starting:3,processing_failures:4,disconnected:5,connection_unverified:6,ingestion_backlog:7,awaiting_pairing:8,provisioning:9,connected_processing:10,unknown:11};

function renderLiveQueue(d){
  if(!d?.available){$('live-queue-time').textContent='Unavailable';$('live-queue-body').innerHTML=unavailable('Live analyzer queue');return}
  const keys=['waiting','processing','locked','retry'];
  const value=(counts,k)=>{
    if(k==='waiting'&&counts){
      const parts=[];
      if(counts.ready)parts.push(num(counts.ready)+' ready');
      if(counts.backlog)parts.push(num(counts.backlog)+' backlog');
      if(counts.unscheduled)parts.push(num(counts.unscheduled)+' unscheduled');
      return num(counts.waiting)+(parts.length?' <span class="muted">('+parts.join(', ')+')</span>':'');
    }
    if(k==='retry'&&counts?.retry_due)return num(counts.retry)+' <span class="muted">('+num(counts.retry_due)+' due)</span>';
    return num(counts?.[k]);
  };
  const row=(label,counts)=>'<tr><th scope="row">'+esc(label)+'</th>'+keys.map(k=>'<td>'+value(counts,k)+'</td>').join('')+'</tr>';
  $('live-queue-body').innerHTML='<div class="table-wrap"><table class="table"><thead><tr><th>Channel</th><th>Waiting</th><th>Processing</th><th>Locked</th><th>Retry</th></tr></thead><tbody>'+row('Private',d.channels?.private)+row('Group',d.channels?.group)+row('Newsletter',d.channels?.newsletter)+row('Total',d.total)+'</tbody></table></div>';
  $('live-queue-time').textContent='Updated '+fmt(d.generated_at);
}
let liveQueueLoading=false;
async function loadLiveQueue(){
  if(liveQueueLoading)return;
  liveQueueLoading=true;
  try{
    const r=await fetch('/api/debug/guard/admin/live-analyzer-queue',{cache:'no-store'});
    renderLiveQueue(r.ok?await r.json():null);
  }catch{renderLiveQueue(null)}finally{liveQueueLoading=false}
}
async function loadSnapshot(){
  const q=new URLSearchParams({period:$('period').value,provider:$('provider').value});
  if($('worker').value)q.set('worker_id',$('worker').value);
  if($('user').value.trim())q.set('user_id',$('user').value.trim());
  const r=await fetch('/api/debug/guard/admin?'+q);
  if(!r.ok){$('sub').textContent=r.status===401?'Admin access denied':'Snapshot failed ('+r.status+')';return}
  const d=await r.json();render(d);
}
async function loadJudges(){
  const q=judgeFilterParams();
  const r=await fetch('/api/debug/guard/admin/judges?'+q);
  if(!r.ok){$('judge-security').innerHTML=unavailable('Guard judge reporting');$('judge-exposure').innerHTML='';$('judge-newsletter').innerHTML='';$('judge-disagreements').innerHTML='';$('judge-agreement').innerHTML=unavailable('Analyzer–Judge Agreement');return}
  state.judgeSnapshot=await r.json();
  renderJudges(state.judgeSnapshot);
  await loadJudgeAgreement();
  await loadReviewSamples();
  const analysis=document.querySelector('#ai-analyzers #guard');
  if(analysis)renderGuard(state.guardSnapshot||{},state.aiRuntimeConfig||{},state.notificationsSnapshot||{});
}
async function loadReviewSamples(append=false){
  if(!append){state.reviewSampleCursor=null;closeReviewSample()}
  const q=new URLSearchParams({limit:50});
  const status=$('review-status-filter').value,guard=$('review-guard-filter').value;
  if(status)q.set('status',status);if(guard)q.set('guard_type',guard);
  if(append&&state.reviewSampleCursor){q.set('before_created_at',state.reviewSampleCursor.created_at);q.set('before_id',state.reviewSampleCursor.id)}
  const response=await fetch('/api/debug/guard/admin/review-samples?'+q);
  if(!response.ok){$('review-sample-list').innerHTML=unavailable('representative review samples');$('review-sample-more').hidden=true;return}
  const data=await response.json();
  state.reviewSamples=append?(state.reviewSamples||[]).concat(data.items||[]):(data.items||[]);
  state.reviewSampleCursor=data.next_cursor;
  renderReviewSamples(data);
}
function renderReviewSamples(data){
  const stats=data.stats||{};
  const stat=(label,value,sub)=>`<div class="kpi"><span class="klabel">${esc(label)}</span><strong>${num(value)}</strong><span class="ksub">${esc(sub||'')}</span></div>`;
  $('review-sample-stats').innerHTML=[
    stat('Selected · total',stats.selected_total,'expiration is a review outcome, not a reversal'),
    stat('Selected · unreviewed',stats.selected_pending,'pending blind reviews'),
    stat('Reviewed',stats.reviewed,`true ${num(stats.reviewed_true)} · false ${num(stats.reviewed_false)} · alert ${num(stats.reviewed_alert||0)} · no alert ${num(stats.reviewed_no_alert||0)} · review ${num(stats.reviewed_review||0)} · insufficient ${num(stats.reviewed_insufficient_information)}`),
    stat('Expired',stats.expired,'evaluation deleted under retention before review'),
    stat('Not selected',stats.not_selected,'eligible, outside the sample — denominator'),
    stat('Excluded',stats.excluded,'operationally excluded judgments (frame metadata)')
  ].join('');
  const rows=state.reviewSamples||[];
  $('review-sample-list').innerHTML=rows.length?table(['Evaluation created','Guard','Status','Analyzer / judge decision','Human label','Reviewed at'],rows.map(x=>{
    const decisions=x.status==='selected'?'<span class="tiny">hidden until labeled</span>':`${esc(x.analyzer_decision??'—')} / ${esc(x.judge_decision??'—')}`;
    const label=x.status==='selected'?'—':(x.human_label?esc(x.human_label):'—');
    const reviewed=x.status==='selected'?'—':(x.reviewed_at?fmt(x.reviewed_at):'—');
    return `<tr class="clickable" data-review-sample-id="${esc(x.sample_id)}"><td>${fmt(x.evaluation_created_at)}</td><td>${esc(x.guard_type)}</td><td>${pill(x.status)}</td><td>${decisions}</td><td>${label}</td><td>${reviewed}</td></tr>`;
  }),{tall:true}):'<p class="empty">No representative review samples match these filters. Sampling runs only when GUARD_REVIEW_SAMPLING_ENABLED is on.</p>';
  $('review-sample-more').hidden=!state.reviewSampleCursor;
}
function closeReviewSample(){
  $('review-sample-detail').hidden=true;$('review-sample-detail-body').innerHTML='';
}
async function openReviewSample(sampleId){
  const panel=$('review-sample-detail');panel.hidden=false;
  $('review-sample-detail-body').innerHTML='<p class="empty">Loading sample…</p>';
  const response=await fetch('/api/debug/guard/admin/review-samples/'+encodeURIComponent(sampleId));
  if(response.status===404){$('review-sample-detail-body').innerHTML='<p class="empty">Sample unavailable for review.</p>';return}
  if(!response.ok){$('review-sample-detail-body').innerHTML=unavailable('representative review sample');return}
  // Shared blind-review implementation (guard_agreement_components).
  guardReviewRenderDetail(await response.json(),$('review-sample-detail-body'),()=>loadReviewSamples());
  panel.scrollIntoView({behavior:'smooth',block:'start'});
}
async function loadAIHistory(append=false){
  const q=new URLSearchParams({period:$('period').value,limit:50});
  for(const [id,key] of [['ai-history-component','component'],['ai-history-provider','provider'],['ai-history-model','model'],['ai-history-status','status'],['ai-history-failure','failure_category']]){const value=$(id).value.trim();if(value)q.set(key,value)}
  if(append&&state.aiHistoryCursor){q.set('before_created_at',state.aiHistoryCursor.created_at);q.set('before_id',state.aiHistoryCursor.id)}
  const r=await fetch('/api/debug/guard/admin/ai-executions?'+q);
  if(!r.ok){$('ai-history-table').innerHTML=unavailable('AI execution history');$('ai-history-more').hidden=true;return}
  const data=await r.json();
  state.aiHistory=append?state.aiHistory.concat(data.items||[]):(data.items||[]);
  state.aiHistoryCursor=data.next_cursor;
  renderAIHistory(data);
}
async function loadErrors(append){
  const q=new URLSearchParams({hours:24,limit:50,offset:append?state.errOffset:0});
  if($('err-sub').value)q.set('subsystem',$('err-sub').value);
  if($('err-sev').value)q.set('severity',$('err-sev').value);
  const r=await fetch('/api/debug/guard/admin/errors?'+q);if(!r.ok)return;
  const d=await r.json();
  if(!append){state.errors=[];state.errOffset=0}
  state.errors=state.errors.concat(d.errors||[]);state.errOffset+=d.errors?d.errors.length:0;
  renderErrors(d);
}
async function loadUserDetail(uid){
  const row=state.users.find(u=>u.user_id===uid);
  const r=await fetch('/api/debug/guard/admin/users/'+encodeURIComponent(uid));
  $('drawer-body').innerHTML=r.ok?renderUserDetail(await r.json(),row):'<p class="empty">Detail unavailable.</p>';
}

function render(d){
  const s=d.sections,h=d.health||{status:'unknown',issues:[]};
  state.guardSnapshot=s.guard_analysis||{};state.aiRuntimeConfig=d.ai_runtime_config||{};state.notificationsSnapshot=s.notifications||{};
  if(state.judgeSnapshot){const wfm=state.aiRuntimeConfig.wfm_judge||{};$('wfm-judge-status').innerHTML=`<p class="tiny">${wfm.enabled?'Enabled':'Disabled'} · ${esc(wfm.provider||'N/A')} / ${esc(wfm.model||'N/A')} · production verdicts, failure categories, evaluation coverage, and queue state are unavailable because WFM judge outcomes are not persisted locally.</p>`}
  $('sub').textContent=`Generated ${fmt(d.generated_at)} · window ${d.period} · ${d.filters.provider==='all'?'all providers':d.filters.provider}`;
  $('clock').textContent=state.paused?'auto-refresh paused':'';
  const hb=$('health');hb.className='badge '+(h.status||'unknown');
  hb.textContent=(h.status||'unknown').toUpperCase();
  $('band-sub').textContent=h.unavailable_sections&&h.unavailable_sections.length?`${h.unavailable_sections.length} section(s) unavailable`:'overall status';
  renderSummary(s.overview||{},s.waha_infrastructure||{},s.users||{});
  renderIssues(h);
  renderWaha(s.waha_infrastructure||{});
  renderWahaUpgrade(s.waha_upgrade_monitor);
  renderWahaDelivery(s.waha_delivery||{});
  renderUsers(s.users||{});
  renderProviders(s.providers||{});
  renderIngestion(s.ingestion||{});
  renderMedia(s.media||{});
  renderGuard(s.guard_analysis||{},d.ai_runtime_config||{},s.notifications||{});
  // Cognitive modes make the Cognitive Analyzer the primary presentation:
  // its performance panel is consolidated and the legacy Security/Exposure
  // analyzer surfaces (funnel, judge cards and their agreement matrices)
  // are hidden — Newsletter and WFM analyzers still enroll assessments.
  // Legacy/universal modes keep the full legacy presentation.
  const cognitiveMode=['cognitive','cognitive_shadow'].includes((d.ai_runtime_config||{}).active_mode);
  $('ai-funnel').hidden=cognitiveMode;
  $('judge-security-col').hidden=cognitiveMode;
  $('judge-exposure-col').hidden=cognitiveMode;
  $('judge-newsletter-col').hidden=false;
  setAgreementGuards(cognitiveMode?['newsletter']:['security','exposure','newsletter']);
  const guardFilter=$('judge-guard-filter');
  guardFilter.innerHTML=cognitiveMode
    ?'<option value="">All guards</option><option value="newsletter">Newsletter</option>'
    :'<option value="">All guards</option><option value="security">Security</option><option value="exposure">Exposure</option><option value="newsletter">Newsletter</option>';
  if(cognitiveMode&&guardFilter.value&&guardFilter.value!=='newsletter')guardFilter.value='';
  renderCognitivePerformance(d.ai_runtime_config||{},s.ai_costs||{},s.guard_analysis||{});
  renderAIFunnel(s);
  renderNotifications(s.notifications||{});
  renderManagement(s.management||{});
  renderAI(s.ai_costs||{});
  if(state.drawerUser&&!state.users.some(u=>u.user_id===state.drawerUser))closeDrawer();
}
function unavailable(name){return `<p class="empty">Section ${esc(name)} is currently unavailable.</p>`}
function kpi(id,cls,value,sub){const el=$(id);el.className='kpi '+(cls||'');el.innerHTML=`<span class="klabel">${esc(el.querySelector('.klabel')?.textContent||'')}</span><strong>${value}</strong><span class="ksub">${esc(sub||'')}</span>`}

function renderSummary(o,w,u){
  const workers=w.available!==false?(w.workers||[]):null;
  const users=u.available!==false?(u.users||[]):null;
  const reg=workers?workers.length:null;
  const healthy=workers?workers.filter(x=>x.derived_availability==='healthy').length:null;
  const ws=w.worker_summary||{};
  const cap=workers===null||w.available===false?null:(ws.remaining_capacity??null);
  const capTotal=ws.eligible_capacity??null;
  kpi('k-workers',healthy!==null&&o.unavailable_workers>0?'bad':healthy!==null&&healthy<reg?'warn':'good',healthy===null?'<span class="na">N/A</span>':num(healthy),healthy===null?'worker section unavailable':`of ${num(reg)} registered`);
  kpi('k-capacity',ws.capacity_exhausted?'bad':'',cap===null?'<span class="na">N/A</span>':num(cap),capTotal===null?'':`${num(capTotal)} eligible capacity`);
  kpi('k-connected',o.disconnected_users>0?'warn':'good',o.connected_users==null?'<span class="na">N/A</span>':num(o.connected_users),`of ${num(o.monitored_users)} monitored`);
  const healthyMon=users?users.filter(x=>x.monitoring_health==='connected_processing').length:null;
  const att=users?users.filter(x=>ATTENTION.has(x.monitoring_health)):null;
  kpi('k-monitoring','good',healthyMon===null?'<span class="na">N/A</span>':num(healthyMon),healthyMon===null?'user section unavailable':`of ${num(users.length)} monitored`);
  const breakdown=att?Object.entries(att.reduce((m,x)=>{const k=HEALTH_LABELS[x.monitoring_health]||x.monitoring_health;m[k]=(m[k]||0)+1;return m},{})).map(([k,v])=>`${k} ${v}`).join(' · '):'';
  kpi('k-attention',att&&att.length?'warn':'good',att===null?'<span class="na">N/A</span>':num(att.length),breakdown||'none');
  const pend=workers?workers.reduce((a,x)=>a+(x.pending_commands||0),0):null;
  const fail=workers?workers.reduce((a,x)=>a+(x.failed_commands||0),0):null;
  kpi('k-commands',fail>0?'bad':pend>0?'warn':'',pend===null?'<span class="na">N/A</span>':num(pend+fail),pend===null?'':`pending ${num(pend)} · failed ${num(fail)}`);
  const cards=[
    [`Messages (${windowLabel()})`,o.messages_received_period],['Pending processing (now)',o.messages_pending_processing,'warn'],['Failed exhausted',o.messages_failed_exhausted,'bad'],
    [`Guard analyses (${windowLabel()})`,o.guard_analyses_committed_period],['Overdue guard chats',o.overdue_guard_chats,'warn'],
    [`Notifications sent (${windowLabel()})`,o.notifications_sent_period,'good'],[`Failed (${windowLabel()})`,o.notifications_failed_period,'bad'],
    [`AI cost (${windowLabel()})`,o.estimated_ai_cost_period===null||o.estimated_ai_cost_period===undefined?null:'$'+Number(o.estimated_ai_cost_period).toFixed(4)]
  ];
  $('overview').innerHTML=cards.map(([label,v,cls])=>`<span class="chip">${esc(label)}<b class="${v>0&&cls==='bad'?'bad':v>0&&cls==='warn'?'warn':''}">${v===null||v===undefined?'N/A':num(v)}</b></span>`).join('');
}
function renderIssues(h){
  const rows=(h.issues||[]).map(i=>{
    const label=ISSUE_LABELS[i.category]||i.category;
    const click=i.subsystem==='waha_upgrade_monitor'?'data-upgrade-monitor="true"':i.user_id?`data-user="${esc(i.user_id)}"`:i.worker_id?`data-worker="${esc(i.worker_id)}"`:'';
    return `<div class="issue clickable ${esc(i.severity)}" ${click} title="subsystem: ${esc(i.subsystem)}"><span>${pill(i.severity,i.severity.toUpperCase())}</span><b>${esc(label)}</b><span class="imsg">${esc(i.message)}</span>${i.user_id?`<span class="scope">${esc(String(i.user_id).slice(0,8))}…</span>`:i.worker_id?`<span class="scope">${esc(i.worker_id)}</span>`:''}</div>`;
  });
  (h.unavailable_sections||[]).forEach(name=>rows.push(`<div class="issue info"><span>${pill('unknown','UNKNOWN')}</span><b>${esc(ISSUE_LABELS.section_unavailable)}</b><span class="imsg">Section "${esc(name)}" could not be loaded — its metrics are not reflected here.</span></div>`));
  const total=(h.issues||[]).length+(h.unavailable_sections||[]).length;
  $('issue-count').textContent=total>0?`${total} item(s)`:'';
  $('issues').innerHTML=rows.length?rows.join(''):'<p class="empty ok">No open issues — all monitored systems operational.</p>';
}
function windowLabel(){
  const v=$('period')?$('period').value:'24h';
  return {'15m':'15 min','1h':'1 hour','24h':'24 hours','7d':'7 days','30d':'30 days'}[v]||v;
}
function table(headers,rows,opts){
  if(!rows.length)return'<p class="empty">No data.</p>';
  const th=headers.map((h,i)=>`<th${opts&&opts.sortKeys&&opts.sortKeys[i]?` data-k="${esc(opts.sortKeys[i])}"`:''}>${esc(h)}</th>`).join('');
  return `<div class="table-wrap${opts&&opts.tall?' tall':''}"><table class="table"><thead><tr>${th}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`;
}
function renderProviders(p){
  if(!p.available){$('providers').innerHTML=unavailable('providers');return}
  $('providers').innerHTML=table(['Provider','Users','Connected','Pairing','Provisioning','Degraded/blocked','Stale','Messages (window)','Incoming','Phone-sent','Group','Last WhatsApp','Last ingest','Device→ingest p50/p95*','Pending backlog','Failed','Oldest pending'],
    (p.providers||[]).map(x=>`<tr><td><b>${esc(x.provider)}</b></td><td class="num">${num(x.users)}</td><td class="num">${num(x.connected)}</td><td class="num">${num(x.pairing_required)}</td><td class="num">${num(x.provisioning)}</td><td class="num">${num(x.degraded_or_blocked)}</td><td class="num">${num(x.stale)}</td><td class="num">${num(x.messages_period)}</td><td class="num">${num(x.incoming_period)}</td><td class="num">${num(x.phone_sent_period)}</td><td class="num">${num(x.group_messages_period)}</td><td>${agoCell(x.last_whatsapp_at)}</td><td>${agoCell(x.last_ingested_at)}</td><td class="num">${secs(x.device_to_ingest_p50_s)} / ${secs(x.device_to_ingest_p95_s)}</td><td class="num">${num(x.pending_backlog)}</td><td class="num">${num(x.failed_backlog)}</td><td>${agoCell(x.oldest_pending_at)||'—'}</td></tr>`))
    +`<p class="tiny">* Device timestamp → Echo insert; affected by device clock skew and historical sync. ${esc(p.provider_neutrality_note||'')}</p>`;
}
const vmCpu=x=>{const r=x.resources||{};return r.vm_cpu_percent==null?null:Math.round(r.vm_cpu_percent)};
const vmRam=x=>{const r=x.resources||{};return r.vm_ram_total_bytes?Math.round(100*(1-(r.vm_ram_available_bytes||0)/r.vm_ram_total_bytes)):null};
const pctCell=v=>v===null||v===undefined?'<span class="na">N/A</span>':`${Math.round(v)}%`;
function sessionsCell(x){
  const u=x.capacity_utilization;
  const bar=u==null?'':`<span class="meter"><span class="${u>=1?'full':''}" style="width:${Math.min(100,Math.round(u*100))}%"></span></span>`;
  return `<span>${bar}${num(x.assigned_sessions)} / ${num(x.max_sessions)}</span>`;
}
const hbCell=x=>agoCell(x.heartbeat_age_seconds!=null?new Date(Date.now()-x.heartbeat_age_seconds*1000).toISOString():null);
function renderWahaUpgrade(m){
  const panel=$('waha-upgrade-monitor');panel.hidden=!m;
  if(!m)return;
  if(!m.available){$('waha-upgrade-body').innerHTML=unavailable('WAHA upgrade monitor');return}
  const latest=m.latest;
  if(!latest){$('waha-upgrade-body').textContent='Waiting for first hourly check.';return}
  const o=latest.observation||{}, wa=o.whatsapp||{}, registry=o.wppconnect||{}, release=o.waha_release||{};
  const changes=(o.repositories||[]).map(r=>`<details><summary>${esc(r.repo)}: ${r.error?'Unavailable':num((r.commits||[]).length)+(r.possibly_truncated?'+':'')+' commits'}</summary>${(r.commits||[]).map(c=>`<div class="tiny"><a target="_blank" rel="noopener noreferrer" href="https://github.com/${esc(r.repo)}/commit/${esc(c.sha)}">${esc(c.sha.slice(0,8))}</a> ${esc(c.title)}</div>`).join('')}</details>`).join('');
  const workers=table(['Worker','Deployed WAHA','Latest stable','Comparison'],(o.workers||[]).map(w=>`<tr><td>${esc(w.worker_id)}</td><td>${esc(w.version||'Unknown')}${w.fresh?'':' (stale)'}</td><td>${esc(release.version||'Unknown')}</td><td>${esc(w.release_status)}</td></tr>`));
  const branches=o.fork_branches||{};
  const notes=(release.compatibility_notes||[]).map(n=>`<div class="tiny">${esc(n)}</div>`).join('');
  const history=table(['Checked','Active failures','New failures','WhatsApp Web','WPPConnect registry','WAHA release'],(m.history||[]).map(r=>`<tr><td>${fmt(r.checked_at)}</td><td>${num(r.active_failures)}</td><td>${num(r.new_failures)}</td><td>${esc(r.observation.whatsapp.version||'Unknown')}${r.observation.whatsapp.changed?' (changed)':''}</td><td>${esc(r.observation.wppconnect?.version||'Unknown')}${r.observation.wppconnect?.changed?' (changed)':''}</td><td>${esc(r.observation.waha_release.version||'Unknown')}</td></tr>`));
  $('waha-upgrade-body').innerHTML=`<p class="tiny">Last check: ${fmt(latest.checked_at)} · WhatsApp Web: ${esc(wa.version||'Unknown')}${wa.changed?' (changed)':''} · <a href="https://wppconnect.io/whatsapp-versions/" target="_blank" rel="noopener noreferrer">WPPConnect registry</a>: ${esc(registry.version||'Unknown')}${registry.changed?' (changed)':''}${registry.error?' ('+esc(registry.error)+')':''}${registry.released_at?' · Registry release: '+fmt(registry.released_at):''} · Latest WAHA: ${esc(release.version||'Unknown')} · <a href="https://github.com/devlikeapro/waha/releases" target="_blank" rel="noopener noreferrer">WAHA releases</a></p>${workers}<details><summary>Latest WAHA compatibility release notes</summary>${notes||'<p class="tiny">No matching notes found; not proof of a fix.</p>'}</details><details><summary>Upstream repository changes</summary>${changes}<p class="tiny">Whatsmeow fork branch changes: ${branches.changed==null?'Unknown / baseline':esc(branches.changed.join(', ')||'None')}</p></details><h4>Attention history</h4>${history}`;
}
function renderWaha(w){
  if(!w.available){$('waha-summary').innerHTML='';$('workers').innerHTML=unavailable('WAHA infrastructure');$('waha-failures-summary').innerHTML='';$('waha-failures').innerHTML='';$('waha-connecting').innerHTML='';state.workersCache=[];state.wahaNotes={};return}
  const s=w.worker_summary||{};
  state.workersCache=w.workers||[];state.wahaNotes=w.notes||{};
  $('waha-summary').innerHTML=[['Registered',s.registered],['Starting',s.starting],['Degraded',s.degraded,'warn'],['Offline',s.offline,'bad'],['Mgmt capable',s.management_capable],['Eligible capacity',s.eligible_capacity],['Assigned (eligible)',s.assigned_sessions]]
    .map(([l,v,c])=>`<div class="card ${v>0&&c==='bad'?'bad':v>0&&c==='warn'?'warn':c==='good'?'good':''}"><span>${esc(l)}</span><strong>${num(v)}</strong></div>`).join('');
  const workers=w.workers||[];
  const sel=$('worker');const cur=sel.value;
  const ids=['',...workers.map(x=>x.worker_id)];
  if(sel.options.length!==ids.length||[...sel.options].every((o,i)=>o.value!==ids[i])){sel.innerHTML=ids.map(i=>`<option value="${esc(i)}">${i===''?'All workers':esc(i)}</option>`).join('');sel.value=cur}
  renderWorkersTable(workers,state.wahaNotes);
  renderWahaFailures(w.session_failures||{});
  renderWahaConnecting(w.connecting_sessions||{});
}
const deliveryPill=x=>x.delivery_available===false?'<span class="pill na" title="no agent delivery telemetry (pre-1.1 agent) — unknown, not healthy">N/A</span>':pill(x.delivery_state,DELIVERY_LABELS[x.delivery_state]);
const epochCell=v=>v===null||v===undefined?'<span class="na">N/A</span>':ago(new Date(v*1000).toISOString())||'never';
function renderWahaDelivery(w){
  if(!w.available){$('waha-delivery-summary').innerHTML='';$('waha-delivery-sessions').innerHTML=unavailable('WAHA delivery health');return}
  const s=w.summary||{},by=s.sessions_by_state||{};
  $('waha-delivery-summary').innerHTML=[['Terminal (parked)',by.terminal||0,'bad'],['Retrying',by.retrying||0,'warn'],['Scan errors',by.degraded||0,'warn'],['Recovered',by.recovered||0,'good'],['Healthy',by.healthy||0,'good'],['Unknown',by.unknown||0,''],['Unassigned sessions',s.unassigned_sessions||0,'warn'],['Workers reporting',s.workers_reporting_delivery,'']]
    .map(([l,v,c])=>`<div class="card ${v>0&&c==='bad'?'bad':v>0&&c==='warn'?'warn':c==='good'?'good':''}"><span>${esc(l)}</span><strong>${num(v)}</strong></div>`).join('')
    +`<p class="tiny">of ${num(s.workers_registered)} registered worker(s) — agents without the telemetry (pre-1.1) report unknown, never healthy.</p>`;
  const sessions=w.sessions||[];
  if(!sessions.length){$('waha-delivery-sessions').innerHTML='<p class="empty">No delivery records.</p>';return}
  const rows=sessions.map(x=>`<tr class="clickable" ${x.user_id?`data-uid="${esc(x.user_id)}"`:''}><td class="mono">${esc(x.session)}</td><td class="mono tiny">${esc(x.worker_id)}</td><td>${x.user_id?`<b dir="auto">${esc(x.display_name||'')}</b>`:'<span class="pill warn" title="session exists on the worker but has no Echo assignment row">unassigned</span>'}</td><td>${pill(x.state,DELIVERY_LABELS[x.state])}</td><td class="num">${num(x.pending)}</td><td class="num ${x.parked>0?'bad-text':''}">${num(x.parked)}</td><td class="num">${secs(x.oldest_pending_age_s)}</td><td>${epochCell(x.last_delivered_at)}</td><td class="num">${num(x.consecutive_failed_cycles)}</td><td class="tiny reason" title="${esc(x.reason||'')}">${esc(x.reason||'')}</td></tr>`);
  $('waha-delivery-sessions').innerHTML=table(['Session','Worker','User','Delivery','Pending','Parked','Oldest pending','Last delivered','Failed cycles','Reason'],rows,{sortKeys:['session','worker_id','display_name','state','pending','parked','oldest_pending_age_s','last_delivered_at','consecutive_failed_cycles','reason'],tall:true})
    +`<p class="tiny">${esc(w.notes||'')}</p>`;
}
function renderWahaFailures(f){
  const active=f.active||[],recovered=f.recovered||[],superseded=f.superseded||[],by=f.active_by_category||{};
  $('waha-failures-summary').innerHTML=[['Repair required',by.repair_required||0,'bad'],['Upgrade required',by.upgrade_required||0,'warn'],['Other failure',by.other_failure||0,'warn'],['Recovered (window)',recovered.length,'good'],['Superseded (window)',superseded.length,'']]
    .map(([l,v,c])=>`<div class="card ${v>0&&c==='bad'?'bad':v>0&&c==='warn'?'warn':c==='good'?'good':''}"><span>${esc(l)}</span><strong>${num(v)}</strong></div>`).join('');
  if(!active.length&&!recovered.length&&!superseded.length){$('waha-failures').innerHTML='<p class="empty">No session failure records.</p>';return}
  const catPill=x=>pill(x,x?x.replace(/_/g,' '):'unknown');
  const activeRows=active.map(x=>`<tr><td class="mono">${esc(x.session)}</td><td class="mono tiny">${esc(x.worker_id)}</td><td>${catPill(x.category)}</td><td class="mono">${cell(x.event)}</td><td class="num">${num(x.error_code)}</td><td class="tiny">${cell(x.reason)}</td><td class="num">${secs(x.age_seconds)}</td><td class="tiny">${esc(x.required_action||'')}</td></tr>`);
  const recoveredRows=recovered.map(x=>`<tr><td class="mono">${esc(x.session)}</td><td class="mono tiny">${esc(x.worker_id)}</td><td>${catPill(x.category)}</td><td class="mono">${cell(x.event)}</td><td>${agoCell(x.occurred_at)}</td><td>${agoCell(x.recovered_at)}</td><td class="num">${secs(x.downtime_seconds)}</td></tr>`);
  const supersededRows=superseded.map(x=>`<tr><td class="mono">${esc(x.session)}</td><td class="mono tiny">${esc(x.worker_id)}</td><td>${catPill(x.category)}</td><td class="mono">${cell(x.event)}</td><td>${agoCell(x.occurred_at)}</td><td>${agoCell(x.superseded_at)}</td></tr>`);
  $('waha-failures').innerHTML=
    (active.length?`<h4 class="tiny">Active failures</h4>`+table(['Session','Worker','Category','Event','Code','Reason','Downtime','Required action'],activeRows):'')+
    (recovered.length?`<h4 class="tiny">Recovered (reporting window — WORKING observed)</h4>`+table(['Session','Worker','Category','Event','Occurred','Recovered','Downtime'],recoveredRows):'')+
    (superseded.length?`<h4 class="tiny">Superseded (reporting window — newer failure continued the downtime)</h4>`+table(['Session','Worker','Category','Event','Occurred','Superseded'],supersededRows):'');
}
function renderWahaConnecting(c){
  const items=c.sessions||[];
  if(!items.length){$('waha-connecting').innerHTML='<p class="empty">No sessions in connecting state.</p>';return}
  const rows=items.map(x=>`<tr><td class="mono">${esc(x.session)}</td><td class="mono tiny">${esc(x.worker_id)}</td><td class="num">${secs(x.connecting_seconds)}</td><td>${x.stale?'<span class="pill bad">stale</span>':'<span class="pill warn">connecting</span>'}</td></tr>`);
  $('waha-connecting').innerHTML=table(['Session','Worker','Connecting for','State'],rows)
    +`<p class="tiny">${num(c.stale_count)} stale (threshold ${secs(c.stale_threshold_seconds)}). ${items.length} session(s) reconnecting; GOWS owns the retry loop.</p>`;
}
function renderWorkersTable(workers,notes){
  const rows=workers.map(x=>{
    const main=`<tr class="clickable" data-wid="${esc(x.worker_id)}"><td class="mono">${state.expanded.has(x.worker_id)?'▾':'▸'} ${esc(x.worker_id)}</td><td>${cell(x.region)}</td><td>${pill(x.derived_availability)}${x.reported_health&&x.reported_health!==x.derived_availability?` <span class="tiny" title="agent-reported health: ${esc(x.reported_health)}">(agent: ${esc(x.reported_health)})</span>`:''}</td><td>${deliveryPill(x)}</td><td class="num">${pctCell(vmCpu(x))}</td><td class="num">${pctCell(vmRam(x))}</td><td>${hbCell(x)}</td><td class="mono">${cell(x.agent_version)}</td><td>${sessionsCell(x)}</td><td class="num">${num(x.reported_active_sessions)}</td><td class="num ${x.session_count_mismatch>0?'warn-text':''}">${num(x.session_count_mismatch)}</td><td class="num">${num(x.reported_pending_backlog)}</td><td class="num">${num(x.pending_commands)}</td><td class="num ${x.failed_commands>0?'bad-text':''}">${num(x.failed_commands)}</td></tr>`;
    return state.expanded.has(x.worker_id)?main+workerExpandRow(x):main;
  });
  $('workers').innerHTML=table(['Worker','Region','Health','Delivery','CPU','RAM','Heartbeat','Agent','Sessions','Reported','Mismatch','Backlog','Pending cmds','Failed cmds'],rows)
    +`<p class="tiny">Sessions: Echo-assigned / maximum. ${esc(notes.assigned_vs_reported||'')} ${esc(notes.worker_health||'')} ${esc(notes.resources||'')}</p>`;
}
function workerExpandRow(x){
  const r=x.resources||{};
  const disk=r.disk_total_bytes?Math.round(100*(r.disk_used_bytes||0)/r.disk_total_bytes):null;
  const kv=(l,v)=>`<div class="kv"><span>${esc(l)}</span><b>${v}</b></div>`;
  return `<tr class="xrow"><td colspan="14"><div class="row"><div>
  ${kv('Management protocol',num(x.management_protocol)+(x.management_capable?' (capable)':' (not capable)'))}
  ${kv('First registered',fmt(x.first_registered_at))}
  ${kv('Agent-reported health',pill(x.reported_health))}
  ${kv('Claimed commands',num(x.claimed_commands))}
  ${kv('Completed commands',num(x.completed_commands))}
  ${kv('Expired command leases',num(x.expired_command_leases))}
  ${kv('Oldest outstanding command',fmt(x.oldest_outstanding_command_at))}
  ${kv('Sessions with pending effects',num(x.sessions_with_pending_effects))}
  </div><div>
  ${kv('Delivery state',deliveryPill(x))}
  ${kv('Delivery pending / parked',num(x.delivery_pending)+' / '+num(x.delivery_parked))}
  ${kv('Delivery oldest pending',secs(x.delivery_oldest_pending_age_s))}
  ${kv('Delivery last ACK',epochCell(x.delivery_last_delivered_at))}
  ${kv('Delivery failed cycles',num(x.delivery_consecutive_failed_cycles))}
  ${kv('Delivery observed',fmt(x.delivery_observed_at))}
  </div><div>
  ${kv('CPU',pctCell(vmCpu(x)))}
  ${kv('RAM',pctCell(vmRam(x)))}
  ${kv('Disk',pctCell(disk))}
  ${kv('Resources observed',fmt(x.resources_observed_at))}
  ${kv('WAHA version',cell(r.waha_version))}
  ${kv('WAHA container memory',r.waha_container_memory_bytes?(r.waha_container_memory_bytes/1048576).toFixed(0)+' MB':'<span class="na">N/A</span>')}
  ${kv('WAHA container CPU',pctCell(r.waha_container_cpu_percent))}
  ${kv('Agent memory',r.agent_memory_bytes?(r.agent_memory_bytes/1048576).toFixed(0)+' MB':'<span class="na">N/A</span>')}
  ${kv('Last batch delivery',r.last_batch_delivery_at?ago(new Date(r.last_batch_delivery_at*1000).toISOString()):'<span class="na">N/A</span>')}
  </div></div>
  ${x.resources_available?`<details><summary>All raw resource telemetry</summary><div class="tiny">${Object.entries(r).map(([k,v])=>esc(k)+': '+esc(v)).join('<br>')}</div></details>`:''}
  </td></tr>`;
}
function pipelineStates(x){
  // Four separate operational states — a connected session is not verified,
  // and verification is not monitoring. N/A for states that do not apply.
  const chip=(label,v)=>{
    if(v===null||v===undefined)return `<span class="na" title="${label}: unknown">?</span>`;
    return v?`<span class="pill good" title="${label}: yes">${label[0]}✓</span>`:`<span class="pill bad" title="${label}: no">${label[0]}✗</span>`;
  };
  return chip('Connected',x.whatsapp_connected)+chip('Identity',x.account_identity_available)+chip('Verified',x.child_verified)+chip('Guard',x.guard_monitoring_active);
}
function renderUsers(u){
  if(!u.available){$('users').innerHTML=unavailable('per-user health');return}
  state.users=u.users||[];
  if(u.notes)state.userNotes=u.notes;
  const wrap=$('users').querySelector('.table-wrap');
  const st=wrap?{t:wrap.scrollTop,l:wrap.scrollLeft}:null;
  const rows=sortedUsers().map(x=>`<tr class="clickable" data-uid="${esc(x.user_id)}"><td class="user-cell"><b dir="auto">${esc(x.display_name)}</b><span class="uid mono">${esc(x.user_id).slice(0,8)}…</span></td><td>${pill(x.provider)}</td><td class="mono tiny">${x.worker_id?esc(x.worker_id)+(x.worker_available===false?' ⚠':''):'—'}</td><td>${pill(x.persisted_status,STATUS_LABELS[x.persisted_status])}</td><td>${pill(x.monitoring_health,HEALTH_LABELS[x.monitoring_health])}</td><td class="tiny reason">${esc(x.monitoring_health_reason||'')}</td><td>${x.provider==='waha'?(x.delivery_state?pill(x.delivery_state,DELIVERY_LABELS[x.delivery_state]):'<span class="pill na">N/A</span>'):'—'}</td><td class="num" title="messages in selected window">${num(x.messages_period)}</td><td>${agoCell(x.last_whatsapp_at)}</td><td>${agoCell(x.last_ingested_at)}</td></tr>`);
  $('users').innerHTML=table(['User','Provider','Worker','Status','Monitoring health','Reason','Delivery','Msgs','Last WhatsApp','Last ingest'],rows,{sortKeys:['display_name','provider','worker_id','persisted_status','monitoring_health','monitoring_health_reason','delivery_state','messages_period','last_whatsapp_at','last_ingested_at'],tall:true})
    +`<p class="tiny">Click a column header to sort. Click a row for detail. ${esc(state.userNotes||'')}</p>`;
  const att=state.users.filter(x=>ATTENTION.has(x.monitoring_health)).length;
  $('ucount').textContent=`${state.users.length} user(s) · ${att} needing attention`;
  const {key,dir}=state.sortUsers;
  if(key){const th=$('users').querySelector(`th[data-k="${key}"]`);if(th)th.classList.add(dir>0?'s-asc':'s-desc')}
  const w2=$('users').querySelector('.table-wrap');
  if(w2&&st){w2.scrollTop=st.t;w2.scrollLeft=st.l}
}
function userMatchesFilters(x){
  const q=$('q').value.trim().toLowerCase();
  if(q&&!(String(x.display_name||'').toLowerCase().includes(q)||String(x.user_id||'').toLowerCase().includes(q)))return false;
  const v=$('view').value;
  if(v==='attention'&&!ATTENTION.has(x.monitoring_health))return false;
  if(v==='healthy'&&x.monitoring_health!=='connected_processing')return false;
  const p=$('pfilter').value;
  if(p&&x.provider!==p)return false;
  return true;
}
function sortedUsers(){
  const {key,dir}=state.sortUsers;
  const list=state.users.filter(userMatchesFilters);
  if(!key)return [...list].sort((a,b)=>((RANK[a.monitoring_health]??7)-(RANK[b.monitoring_health]??7))||String(a.display_name||'').localeCompare(String(b.display_name||'')));
  return [...list].sort((a,b)=>{const av=a[key],bv=b[key];if(av===bv)return 0;if(av===null||av===undefined)return 1;if(bv===null||bv===undefined)return -1;return (av<bv?-1:1)*dir});
}
function renderUserDetail(d,row){
  if(!d.available)return`<div class="user-detail"><p class="empty">${esc(d.reason||'unavailable')}</p></div>`;
  const u=d.user,c=(d.connections||[])[0]||{};
  const stat=(l,v,t)=>`<div class="kv"><span>${esc(l)}</span><b title="${esc(t||'')}">${v}</b></div>`;
  return `<div class="user-detail"><b dir="auto">${esc(u.first_name||'User')}</b> <span class="tiny mono">${esc(u.user_id)}</span> · ${pill(c.connection_status,STATUS_LABELS[c.connection_status])} · ${esc(c.provider||'—')}
  <div style="margin:6px 0">${row?pipelineStates(row):''}</div>
  <span class="tiny">Connected since ${fmt(c.created_at)} · last authenticated ${fmt(c.last_authenticated_at)}</span>
  ${row?`<div style="margin-top:8px">${stat('Status age (last change)',secs(row.status_age_seconds))}${stat('Socket status',row.socket_status?esc(row.socket_status):'—')}${stat('Last verified working',row.last_verified_working_at?fmt(row.last_verified_working_at):'—')}${stat('Recent activity',row.recent_activity?'yes':'no')}${stat('Messages (window)',num(row.messages_period))}${stat('Incoming',num(row.incoming_period))}${stat('Phone-sent',num(row.phone_sent_period))}${stat('Group',num(row.group_messages_period))}${stat('Inbox pending',num(row.inbox_pending))}${stat('Retryable',num(row.inbox_failed_retryable))}${stat('Exhausted',num(row.inbox_failed_exhausted))}${stat('Oldest pending',ago(row.oldest_pending_at)||'—')}${stat('Delivery',row.delivery_state?DELIVERY_LABELS[row.delivery_state]:'N/A')}${stat('Delivery pending / parked',row.provider==='waha'?(num(row.delivery_pending)+' / '+num(row.delivery_parked)):'—')}${stat('Delivery oldest pending',row.provider==='waha'?secs(row.delivery_oldest_pending_age_s):'—')}${stat('Delivery last ACK',row.delivery_last_delivered_at!=null?(ago(new Date(row.delivery_last_delivered_at*1000).toISOString())||'never'):'—')}${stat('Delivery failed cycles',row.delivery_consecutive_failed_cycles)}${stat('Delivery recovered retries',row.delivery_recovered_retries)}${stat('Media disc/failed',num(row.media_discovered_period)+'/'+num(row.media_failed_period))}${stat('Last security',fmt(row.last_security_analysis_at))}${stat('Last exposure',fmt(row.last_exposure_analysis_at))}${stat('Scheduled (overdue)',num(row.scheduled_analyses)+' ('+num(row.overdue_analyses)+')')}${stat('Alerts (window)',num(row.alerts_period))}${stat('Notifications sent',num(row.notifications_sent_period))}${stat('Activity',esc(row.message_activity)+(row.inactive_hours!=null?' ('+Math.round(row.inactive_hours)+'h)':''))}</div>`:''}
  <div class="counters">${(d.messages_7d||[]).map(m=>`<div class="chip">${new Date(m.day).toLocaleDateString()}<b>${num(m.messages)} msgs (${num(m.incoming)} in / ${num(m.phone_sent)} sent)</b></div>`).join('')||'<p class="empty">No messages in 7 days.</p>'}</div>
  <div class="counters">${(d.inbox&&d.inbox.waha_inbox||[]).map(i=>`<div class="chip">inbox ${esc(i.status)}<b>${num(i.count)}</b></div>`).join('')}</div>
  <div class="tiny">Security 7d: ${num(d.analyses_7d&&d.analyses_7d.security&&d.analyses_7d.security.committed)} committed (${num(d.analyses_7d&&d.analyses_7d.security&&d.analyses_7d.security.parent_should_know_true)} yes / ${num(d.analyses_7d&&d.analyses_7d.security&&d.analyses_7d.security.parent_should_know_false)} no / ${num(d.analyses_7d&&d.analyses_7d.security&&d.analyses_7d.security.parent_should_know_null)} uncertain: ${num(d.analyses_7d&&d.analyses_7d.security&&d.analyses_7d.security.parent_should_know_semantic_uncertain)} semantic / ${num(d.analyses_7d&&d.analyses_7d.security&&d.analyses_7d.security.parent_should_know_operational_uncertain)} operational) · Exposure: ${num(d.analyses_7d&&d.analyses_7d.exposure&&d.analyses_7d.exposure.committed)} (${num(d.analyses_7d&&d.analyses_7d.exposure&&d.analyses_7d.exposure.significant_true)} yes / ${num(d.analyses_7d&&d.analyses_7d.exposure&&d.analyses_7d.exposure.significant_false)} no / ${num(d.analyses_7d&&d.analyses_7d.exposure&&d.analyses_7d.exposure.significant_null)} uncertain) · Newsletter: ${num(d.analyses_7d&&d.analyses_7d.newsletter&&d.analyses_7d.newsletter.committed)} (${num(d.analyses_7d&&d.analyses_7d.newsletter&&d.analyses_7d.newsletter.parent_should_know_true)} yes / ${num(d.analyses_7d&&d.analyses_7d.newsletter&&d.analyses_7d.newsletter.parent_should_know_false)} no / ${num(d.analyses_7d&&d.analyses_7d.newsletter&&d.analyses_7d.newsletter.parent_should_know_null)} uncertain)</div>
  ${(d.analyses_7d&&d.analyses_7d.pending_chats||[]).map(ch=>`<div class="tiny mono">${esc(ch.chat_name||ch.chat_id)} ${ch.overdue?'<b style="color:#b45b00">overdue</b>':''} pending Δ${ch.pending_version_delta}</div>`).join('')}
  <div class="tiny">Notifications 7d: ${((d.notifications_7d&&d.notifications_7d.security_outcomes)||[]).concat((d.notifications_7d&&d.notifications_7d.exposure_outcomes)||[]).concat((d.notifications_7d&&d.notifications_7d.newsletter_outcomes)||[]).map(o=>esc(o.status)+': '+o.count).join(', ')||'none'} · Incidents: ${num(d.notifications_7d&&d.notifications_7d.incidents&&d.notifications_7d.incidents.total)}</div>
  <p class="tiny">Full analysis history: <a href="/debug/guard/operations" target="_blank">Guard Activity →</a></p></div>`;
}
function openDrawer(uid){
  state.drawerUser=uid;
  const row=state.users.find(u=>u.user_id===uid);
  $('drawer-title').textContent=row?(row.display_name||uid):uid;
  $('drawer').classList.add('open');$('drawer').setAttribute('aria-hidden','false');
  $('drawer-body').innerHTML='<p class="empty">Loading detail…</p>';
  loadUserDetail(uid);
}
function closeDrawer(){state.drawerUser=null;$('drawer').classList.remove('open');$('drawer').setAttribute('aria-hidden','true')}
function toggleWorker(wid){state.expanded.has(wid)?state.expanded.delete(wid):state.expanded.add(wid)}

function barChart(el,series,opts){
  const el2=$(el);if(!el2)return;
  const entries=Object.entries(series);
  if(!entries.length){el2.innerHTML='<p class="empty">No data yet.</p>';return}
  const max=Math.max(1,...entries.map(([,v])=>Array.isArray(v)?Math.max(...v):v));
  el2.innerHTML=entries.map(([label,vals])=>{const arr=Array.isArray(vals)?vals:[vals];
    return `<div class="bar ${opts&&opts.cls?opts.cls(label):''}" style="height:${Math.max(6,Math.round(arr[0]/max*140))}px" title="${esc(label)}: ${arr.map(v=>num(v)).join(' / ')}"><span>${esc(label)}</span></div>`}).join('');
}
function renderIngestion(i){
  if(!i.available){$('ingestion').innerHTML=unavailable('ingestion');return}
  const w=i.waha_inbox||{},b=i.baileys_inbox||{},t=i.trends||{};
  const per=w.period||{},cur=w.current||{},bd=w.batch_delivery||{};
  $('ingestion').innerHTML=`<div class="row"><div><h3>WAHA inbox (window)</h3>${table(['Unique rows','Real messages','Non-real events','Incoming','Phone-sent','Pending','Processing','Processed','Retryable failed','Exhausted failed','Expired leases','Revised rows','Oldest retryable','Oldest exhausted'],
    [`<tr><td class="num">${num(per.unique_rows)}</td><td class="num">${num(per.real_messages)}</td><td class="num">${num(per.non_real_events)}</td><td class="num">${num(per.incoming)}</td><td class="num">${num(per.phone_sent)}</td><td class="num">${num(per.pending)}</td><td class="num">${num(per.processing)}</td><td class="num">${num(per.processed)}</td><td class="num">${num(per.failed_retryable)}</td><td class="num">${num(per.failed_exhausted)}</td><td class="num">${num(per.expired_leases)}</td><td class="num">${num(per.revised_rows)}</td><td>${fmt(per.oldest_retryable_at)}</td><td>${fmt(per.oldest_exhausted_at)}</td></tr>`])}</div>
  <div><h3>WAHA inbox (current)</h3>${table(['Pending','Processing','Retryable','Exhausted','Expired leases','Oldest pending','Unknown session rows'],
    [`<tr><td class="num">${num(cur.pending)}</td><td class="num">${num(cur.processing)}</td><td class="num">${num(cur.failed_retryable)}</td><td class="num">${num(cur.failed_exhausted)}</td><td class="num">${num(cur.expired_leases)}</td><td>${fmt(cur.oldest_pending_at)}</td><td class="num">${num(cur.unknown_session_rows)}</td></tr>`])}</div>
  <div><h3>Baileys inbox</h3><p class="tiny">Connector-owned inbox + Echo processing ledger.</p>${table(['Event type','Received (window)','Unprocessed','Oldest unprocessed','Last received'],
    (b.period||[]).map(x=>`<tr><td class="mono">${esc(x.event_type)}</td><td class="num">${num(x.received)}</td><td class="num">${num(x.unprocessed)}</td><td>${fmt(x.oldest_unprocessed_at)}</td><td>${fmt(x.last_received_at)}</td></tr>`))}
  ${table(['Ledger status','Total','Exhausted','Last updated','Claim→processed p50/p95'],
    (b.ledger||[]).map(x=>`<tr><td>${pill(x.status)}</td><td class="num">${num(x.total)}</td><td class="num">${num(x.exhausted)}</td><td>${fmt(x.last_updated_at)}</td><td class="num">${secs(x.claim_to_processed_p50_s)} / ${secs(x.claim_to_processed_p95_s)}</td></tr>`))}
  <p class="tiny">Canonical ingestion (device ts → Echo insert) p50 ${secs(b.receipt_to_canonical_p50_s)} / p95 ${secs(b.receipt_to_canonical_p95_s)} over ${num(b.receipt_to_canonical_samples)} samples.</p></div></div>
  <div class="row"><div><h3>Edit outcomes (window)</h3>${table(['Outcome','Count'],
    (w.edit_outcomes||[]).map(x=>`<tr><td class="mono">${esc(x.outcome)}</td><td class="num">${num(x.count)}</td></tr>`))}
  <p class="tiny">Edit diagnostic outcomes: <b>edit_encrypted</b> rows are UNRESOLVED EVIDENCE (end-to-end-encrypted replacement content the provider cannot currently supply — under investigation in the WAHA/GOWS lab), never successfully processed messages; edit_unresolved / edit_unsupported / edit_malformed / edit_missing_target are edits that can never be applied to a target. Retry-exhausted edits (the target original never arrived after the full attempt budget): <b>${num(w.edit_retry_exhausted)}</b>.</p></div></div>
  <p class="tiny">${esc(w.notes||'')} ${esc(b.equivalence_notes||'')}</p>`;
  const tp={};(t.throughput||[]).forEach(x=>{const k=new Date(x.bucket).toLocaleString([], {month:'numeric',day:'numeric',hour:x.bucket&&String(x.bucket).length>13?'2-digit':undefined,minute:x.bucket&&String(x.bucket).length>13?'2-digit':undefined})||x.bucket;const p=x.provider;tp[k+' '+p]=(tp[k+' '+p]||0)+x.messages});
  barChart('chart-throughput',tp,{cls:l=>l.includes('baileys')?'green':l.includes('waha')?'amber':''});
  const oc={};(t.inbox_outcomes||[]).forEach(x=>{const k=new Date(x.bucket).toLocaleString();oc[k]=(oc[k]||0)+x.count});
  barChart('chart-outcomes',oc,{cls:()=>'gray'});
  const lat=(w.latency||{});
  $('latency').innerHTML=table(['Stage','Samples','p50','p95','Sync/catch-up rows'],
    Object.entries(lat).map(([k,v])=>`<tr><td class="mono">${esc(k)}</td><td class="num">${num(v.samples)}</td><td class="num">${secs(v.p50_seconds)}</td><td class="num">${secs(v.p95_seconds)}</td><td>${v.sync_rows===null||v.sync_rows===undefined?'—':num(v.sync_rows)}</td></tr>`));
  $('batches').innerHTML=table(['Batches','Rows submitted','New unique','Duplicates','Updated revisions','In-batch dup','Discarded revisions','Bytes','Persistence Σms','Request p50/p95 ms'],
    [`<tr><td class="num">${num(bd.batches)}</td><td class="num">${num(bd.message_rows_submitted)}</td><td class="num">${num(bd.new_unique_rows)}</td><td class="num">${num(bd.duplicate_deliveries)}</td><td class="num">${num(bd.updated_revisions)}</td><td class="num">${num(bd.in_batch_duplicates)}</td><td class="num">${num(bd.discarded_revisions)}</td><td class="num">${num(bd.bytes_received)}</td><td class="num">${num(bd.persistence_ms_total,0)}</td><td class="num">${num(bd.request_p50_ms,0)} / ${num(bd.request_p95_ms,0)}</td></tr>`])
    +table(['Rejected/failed'],Object.entries(w.rejected||{}).map(([k,v])=>`<tr><td class="mono">${esc(k)}</td><td class="num">${num(v)}</td></tr>`));
  const bg={};(t.backlog_gauges||[]).forEach(x=>{const k=new Date(x.bucket).toLocaleTimeString();bg[k+' '+x.metric]=(bg[k+' '+x.metric]||0)+x.value});
  barChart('backlog-history',bg,{cls:()=>'red'});
}
function renderMedia(m){
  if(!m.available){$('media').innerHTML=unavailable('media');return}
  $('media').innerHTML=`<div class="row"><div>${table(['Media type','Discovered','Enriched','Pending','Processing','Failed','Terminal','No enrichment row'],
    (m.by_media_type||[]).map(x=>`<tr><td><b>${esc(x.media_type)}</b></td><td class="num">${num(x.discovered)}</td><td class="num">${num(x.enriched)}</td><td class="num">${num(x.pending)}</td><td class="num">${num(x.processing)}</td><td class="num">${num(x.failed)}</td><td class="num">${num(x.terminal)}</td><td class="num">${num(x.no_enrichment_row)}</td></tr>`))}</div>
  <div>${table(['Current backlog','Count','Oldest','Max attempts','Next retry'],
    (m.current_backlog||[]).map(x=>`<tr><td>${pill(x.status)}</td><td class="num">${num(x.count)}</td><td>${fmt(x.oldest_at)}</td><td class="num">${num(x.max_attempts_seen)}</td><td>${fmt(x.next_retry_at)}</td></tr>`))}
  ${table(['Failure category','Count'],(m.failure_categories||[]).map(x=>`<tr><td class="mono">${esc(x.error_type)}</td><td class="num">${num(x.count)}</td></tr>`))}
  <p class="tiny">Enrichment latency p50 ${num(m.enrichment_latency_p50_ms,0)}ms / p95 ${num(m.enrichment_latency_p95_ms,0)}ms over ${num(m.enrichment_latency_samples)} samples. Oldest pending: ${fmt(m.oldest_pending_at)}</p></div></div>
  ${table(['Enrichment kind','Status','Count'],(m.by_enrichment_kind||[]).map(x=>`<tr><td class="mono">${esc(x.kind)}</td><td>${pill(x.status)}</td><td class="num">${num(x.count)}</td></tr>`))}
  <p class="tiny">${esc(m.notes||'')}</p>`;
}
function renderGuard(g,runtime={},notifications={}){
  if(!g.available){$('guard').innerHTML=unavailable('AI analyzers');return}
  // Cognitive modes: the legacy Security/Exposure analyzers no longer enroll
  // assessments — only the Newsletter and Waiting-For-Me analyzers remain
  // active, so only their cards and decision trends are presented.
  const cognitiveMode=runtime.active_mode==='cognitive'||runtime.active_mode==='cognitive_shadow';
  if(!g.available){$('guard').innerHTML=unavailable('AI analyzers');return}
  const events=g.analysis_events||[],sch=g.scheduled||{};
  const sum=(rows,key)=>rows.reduce((total,row)=>total+Number(row[key]||0),0);
  const operation=name=>{const row=(g.ai_execution_metrics||[]).find(x=>x.operation===name)||{};return{calls:Number(row.invocations||0),priced:Number(row.priced_invocations||0),success:Number(row.successful||0),failed:Number(row.failed||0),cost:row.estimated_cost_usd==null?null:Number(row.estimated_cost_usd),prompt:row.prompt_tokens,completion:row.completion_tokens,cached:row.cached_tokens,avgLatency:row.average_latency_ms,p95:row.p95_latency_ms}};
  const eventStats=name=>{const rows=events.filter(x=>x.analyzer===name);const count=sum(rows,'count'),skipSamples=sum(rows,'llm_skip_samples');return{count,empty:sum(rows,'empty_context_count'),skipped:skipSamples?sum(rows,'skipped_llm_count'):null,context:count?rows.reduce((n,x)=>n+Number(x.average_context_messages||0)*Number(x.count||0),0)/count:null,deferred:sum(rows.filter(x=>x.status==='deferred'),'count')}};
  const distribution=(labels,values)=>{const total=values.reduce((a,x)=>a+Number(x[1]||0),0);return `<div class="tiny">${labels.map((label,i)=>`${esc(label)} ${num(values[i][1])}`).join(' · ')}</div><div class="meter" style="display:flex;width:100%;height:9px;margin:5px 0 10px">${values.map((x,i)=>`<span title="${esc(labels[i])}: ${num(x[1])}" style="width:${total?Number(x[1]||0)/total*100:0}%;background:${['#c85b68','#42a477','#d49a3a'][i]}"></span>`).join('')}</div>`};
  const judge=(name)=>{const stats=state.judgeSnapshot?.guards?.[name]?.statistics;if(!stats)return'<p class="tiny">Judge quality unavailable.</p>';return `<p class="tiny">Judge-assessed only · ${num(stats.evaluated_assessments)} evaluated · correct ${num(stats.correct_count)} (${stats.correct_percent===null?'N/A':num(stats.correct_percent,1)+'%'}) · incorrect ${num(stats.incorrect_count)} · uncertain ${num(stats.uncertain_count)} · potential false negatives ${num(stats.potential_false_negatives)} · cost ${usd(stats.estimated_cost_usd)}. <a href="#guard-judges">Detailed judge view</a></p>`};
  const card=(key,title,m)=>{const c=runtime[key]||{};return `<article class="panel"><div class="panel-head"><div><h3>${esc(title)}</h3><span class="pill ${c.enabled?'healthy':'unknown'}">${c.enabled?'Enabled':'Disabled'}</span></div><a href="#guard-judges">Judge details</a></div><div class="kv"><span>Effective runtime</span><b>${esc(c.provider||'N/A')} / ${esc(c.model||'N/A')}</b></div><div class="kv"><span>Prompt / analyzer version</span><b>${esc(c.prompt_version||'N/A')} / ${esc(c.analyzer_version||'N/A')}</b></div><div class="kv"><span>Schedule / context</span><b>${c.schedule_seconds==null?'N/A':esc(c.schedule_seconds)+'s'} / ${esc(typeof c.context_window_messages==='object'?JSON.stringify(c.context_window_messages):c.context_window_messages??'N/A')}</b></div><div class="kv"><span>Decision thresholds</span><b>${c.thresholds===null?'N/A — native decision contract; no tunable threshold':esc(c.thresholds??'N/A')}</b></div><div class="grid">${[['Assessments',m.assessments],['Provider attempts',m.calls],['Successful calls',m.success],['Failed calls',m.failed],['Skipped LLM',m.skipped],['Empty contexts',m.empty],['Deferred assessments',m.deferred],['Retried provider attempts',null],['Avg context messages',m.context===null?null:num(m.context,1)],['Input / output tokens per call',m.calls&&m.prompt!=null&&m.completion!=null?`${num(m.prompt/m.calls)} / ${num(m.completion/m.calls)}`:null],['Cached tokens',m.cached],['Estimated cost',m.cost==null?null:usd(m.cost)],['Cost per call',m.calls&&m.priced===m.calls&&m.cost!=null?usd(m.cost/m.calls):null],['Latency avg / p95',m.avgLatency==null||m.p95==null?null:`${num(m.avgLatency,0)} / ${num(m.p95,0)} ms`]].map(([label,value])=>`<div class="card"><span>${esc(label)}</span><strong>${value===null||value===undefined?'<span class="na">N/A</span>':value}</strong></div>`).join('')}</div><h4>Native decision distribution</h4>${distribution(m.decisions.map(x=>x[0]),m.decisions)}${m.extra}${m.versions.length?table(['Model','Prompt version','Analyzer version','Assessments'],m.versions.map(x=>`<tr><td class="mono">${esc(x.model||'N/A')}</td><td class="mono">${esc(x.prompt_version||'N/A')}</td><td class="mono">${esc(x.analyzer_version||'N/A')}</td><td class="num">${num(x.count)}</td></tr>`)):''}${judge(key)}</article>`};
  const sec=g.security||{},exp=g.exposure||{},wfm=g.wfm||{},nws=g.newsletter||{};
  const secCalls=operation('guard_security'),secEvents=eventStats('security');
  const expCalls=operation('guard_exposure'),expEvents=eventStats('exposure');
  const nwsCalls=operation('guard_newsletter');
  const wfmCalls=operation('wfm_analyzer');
  const statusCount=(rows,status)=>sum((rows||[]).filter(x=>x.status===status),'count');
  const securityIncident=(notifications.incidents_by_type||[]).find(x=>x.alert_type==='security')||{};
  const exposureIncident=(notifications.incidents_by_type||[]).find(x=>x.alert_type==='exposure')||{};
  const newsletterIncident=(notifications.incidents_by_type||[]).find(x=>x.alert_type==='newsletter')||{};
  const securityExtra=`<p class="tiny">Role distribution: ${(g.security_roles||[]).map(x=>`${esc(x.child_role)} ${num(x.count)}`).join(' · ')||'N/A'} · semantic / operational uncertainty ${num(sec.parent_should_know_semantic_uncertain)} / ${num(sec.parent_should_know_operational_uncertain)} · analysis delay p50/p95 ${secs(sec.analysis_delay_p50_s)} / ${secs(sec.analysis_delay_p95_s)}</p><p class="tiny">Parent alert outcomes: ${statusCount(notifications.security_outcomes,'sent')} provider-accepted · ${statusCount(notifications.security_outcomes,'failed')} failed · incidents ${num(securityIncident.created)} new / ${num(securityIncident.open)} open / ${num(securityIncident.recurrences)} linked recurrences / ${num(securityIncident.re_notified)} re-notified. Suppression reasons are not persisted.</p>`;
  const exposureExtra=table(['Exposure category','Assessments'],(g.exposure_categories||[]).map(x=>`<tr><td>${esc(x.category||'uncertain')}</td><td class="num">${num(x.count)}</td></tr>`))+`<p class="tiny">Parent alert outcomes: ${statusCount(notifications.exposure_outcomes,'sent')} provider-accepted · ${statusCount(notifications.exposure_outcomes,'failed')} failed · incidents ${num(exposureIncident.created)} new / ${num(exposureIncident.open)} open / ${num(exposureIncident.recurrences)} linked recurrences / ${num(exposureIncident.re_notified)} re-notified. Suppression reasons are not persisted.</p>`;
  const newsletterExtra=`<p class="tiny">Analysis delay p50/p95 ${secs(nws.analysis_delay_p50_s)} / ${secs(nws.analysis_delay_p95_s)}</p><p class="tiny">Parent alert outcomes: ${statusCount(notifications.newsletter_outcomes,'sent')} provider-accepted · ${statusCount(notifications.newsletter_outcomes,'failed')} failed · incidents ${num(newsletterIncident.created)} new / ${num(newsletterIncident.open)} open / ${num(newsletterIncident.recurrences)} linked recurrences / ${num(newsletterIncident.re_notified)} re-notified. Suppression reasons are not persisted.</p>`;
  const wfmExtra=`<p class="tiny">WFM judge: ${runtime.wfm_judge?.enabled?'enabled':'disabled'}; production judge verdict persistence is unavailable. <a href="#ai-history">Provider usage history</a></p>`;
  const build=(assessments,calls,events,decisions,versions,extra)=>({assessments,calls:calls.calls,success:calls.success,failed:calls.failed,skipped:events.skipped,empty:events.empty,deferred:events.deferred,context:events.context,prompt:calls.prompt,completion:calls.completion,cached:calls.cached,cost:calls.cost,avgLatency:calls.avgLatency,p95:calls.p95,decisions,versions,extra});
  const cards=[...(cognitiveMode?[]:[card('security','Security Guard',build(sec.committed,secCalls,secEvents,[['parent_should_know=true',sec.parent_should_know_true],['parent_should_know=false',sec.parent_should_know_false],['parent_should_know=null',sec.parent_should_know_null]],g.security_versions||[],securityExtra)),card('exposure','Exposure Guard',build(exp.committed,expCalls,expEvents,[['significant_exposure=true',exp.significant_true],['significant_exposure=false',exp.significant_false],['significant_exposure=null',exp.significant_null]],g.exposure_versions||[],exposureExtra))]),card('newsletter','Newsletter Guard',build(nws.committed,nwsCalls,{skipped:null,empty:null,context:null},[['parent_should_know=true',nws.parent_should_know_true],['parent_should_know=false',nws.parent_should_know_false],['parent_should_know=null',nws.parent_should_know_null]],g.newsletter_versions||[],newsletterExtra)),card('wfm','Waiting For Me',build(wfm.committed,wfmCalls,{skipped:null,empty:null,context:null},[['waiting_for_me',wfm.waiting_for_me],['not_waiting_for_me',wfm.not_waiting_for_me],['uncertain',wfm.uncertain]],g.wfm_versions||[],wfmExtra))];
  const trends=(g.decision_trends||[]).filter(x=>!cognitiveMode||(x.analyzer!=='security'&&x.analyzer!=='exposure'));
  $('guard').innerHTML=`<div class="row">${cards.join('')}</div><h3>Decision mix by day and version</h3>${table(['Day','Analyzer','Native decision','Model','Prompt version','Analyzer version','Assessments'],trends.map(x=>`<tr><td>${new Date(x.day).toLocaleDateString()}</td><td>${esc(x.analyzer)}</td><td>${esc(x.decision)}</td><td class="mono">${esc(x.model||'N/A')}</td><td class="mono">${esc(x.prompt_version||'N/A')}</td><td class="mono">${esc(x.analyzer_version||'N/A')}</td><td class="num">${num(x.count)}</td></tr>`))}<h3>Current Guard scheduling backlog</h3>${table(['Scheduled','Overdue','Significantly overdue','Oldest due','Oldest pending since'],[`<tr><td class="num">${num(sch.scheduled)}</td><td class="num">${num(sch.overdue)}</td><td class="num">${num(sch.significantly_overdue)}</td><td>${fmt(sch.oldest_due_at)}</td><td>${fmt(sch.oldest_pending_since)}</td></tr>`])}<p class="tiny">Contentless batches (empty or whitespace-only text, unsupported events with no text) are handled without any analyzer call and never recorded as assessments or no_alert decisions — window totals: ${num((g.skipped_contentless||{}).skipped_batches)} batches, ${num((g.skipped_contentless||{}).skipped_messages)} messages.</p><p class="tiny">Decision mix is descriptive and is not evidence of quality regression. ${esc(g.notes||'')}</p>`;
}
function renderJudges(d){
  const guards=d.guards||{};
  const budget=d.daily_budget_utilization||{};
  $('judge-budget').innerHTML=[
    ['Shared daily limit',budget.limit_usd===null?'Unlimited':usd(budget.limit_usd)],
    ['Reserved today',usd(budget.reserved_usd)],
    ['Daily utilization',budget.percent===null?'N/A':num(budget.percent,2)+'%']
  ].map(([label,value])=>`<div class="card"><span>${esc(label)}</span><strong>${value}</strong></div>`).join('');
  const categorySelect=$('judge-category-filter'),selected=categorySelect.value;
  for(const [name,id] of [['security','judge-security'],['exposure','judge-exposure'],['newsletter','judge-newsletter']]){
    const g=guards[name]||{},c=g.config||{},s=g.statistics||{},o=g.operations||{};
    if(!g.config){$(id).innerHTML=unavailable(name+' judge');continue}
    const categories=Object.entries(s.failure_categories||{});
    const latency=v=>v===null||v===undefined?'N/A':num(v,0)+' ms';
    const drill=(label,value,filters)=>`<button type="button" class="judge-metric judge-drill" data-judge-filter="${encodeURIComponent(JSON.stringify({guard_type:name,...filters}))}"><span>${esc(label)}</span><b>${value}</b></button>`;
    const verdictMetrics=[
      drill('Correct verdicts',`${num(s.correct_count)} · ${s.correct_percent===null?'N/A':num(s.correct_percent,2)+'%'}`,{verdict:'correct'}),
      drill('Incorrect verdicts',`${num(s.incorrect_count)} · ${s.incorrect_percent===null?'N/A':num(s.incorrect_percent,2)+'%'}`,{verdict:'incorrect'}),
      drill('Uncertain verdicts',`${num(s.uncertain_count)} · ${s.uncertain_percent===null?'N/A':num(s.uncertain_percent,2)+'%'}`,{verdict:'uncertain'}),
      drill('Potential false negatives',num(s.potential_false_negatives),{potential_category:'potential_false_negative'}),
      drill('Potential false positives',num(s.potential_false_positives),{potential_category:'potential_false_positive'}),
    ];
    const failureCategoryButtons=categories.map(([category,count])=>drill(category,num(count),{failure_category:category})).join('');
    $(id).innerHTML=`<div class="judge-config"><h4>Effective runtime configuration · ${pill(c.enabled?'healthy':'unknown',c.enabled?'Enabled':'Disabled')}</h4>
      <div class="kv"><span>Sampling</span><b>${num(Number(c.sampling_rate||0)*100,2)}%</b></div>
      <div class="kv"><span>Provider / model</span><b>${esc(c.provider)} / ${esc(c.model)}</b></div>
      <div class="kv"><span>Reasoning effort</span><b>${esc(c.reasoning_effort)}</b></div>
      <div class="kv"><span>Timeout / provider retries</span><b>${num(c.timeout_seconds)}s / ${num(c.max_retries)}</b></div>
      <div class="kv"><span>Job / LangSmith attempt caps</span><b>${num(c.job_max_attempts)} / ${num(c.langsmith_max_attempts)}</b></div>
      <div class="kv"><span>Snapshot retention</span><b>${num(c.snapshot_retention_days)} days</b></div>
      <div class="kv"><span>Shared daily evaluation limit</span><b>${d.daily_cost_limit_usd===null?'Unlimited':usd(d.daily_cost_limit_usd)}</b></div></div>
      <div class="judge-metrics">
        ${[['Eligible assessments',s.eligible_assessments],['Evaluated assessments',s.evaluated_assessments],['Actual coverage',s.evaluation_coverage_percent===null?'N/A':num(s.evaluation_coverage_percent,2)+'%'],['Avg / p95 latency',`${latency(s.average_latency_ms)} / ${latency(s.p95_latency_ms)}`],['Tokens (prompt / completion / total)',`${num(s.prompt_tokens)} / ${num(s.completion_tokens)} / ${num(s.total_tokens)}`],['Estimated evaluation cost',usd(s.estimated_cost_usd)],['Evaluations without cost estimate',s.unpriced_evaluations]]
          .map(([label,value])=>`<div class="judge-metric"><span>${esc(label)}</span><b>${value}</b></div>`).join('')}
        ${verdictMetrics.join('')}
      </div>
      <div class="judge-health"><h4>Operational health</h4><div class="counters">
        ${[['Pending',o.pending_jobs],['Running',o.running_jobs],['Completed',o.completed_jobs],['Failed',o.failed_jobs],['Skipped',o.skipped_jobs],['Budget-deferred',o.budget_deferred_jobs],['Oldest pending',o.oldest_pending_age_seconds===null?'N/A':agoDuration(o.oldest_pending_age_seconds)],['Job retries',o.execution_retries],['LangSmith retries',o.langsmith_retries],['Judge execution failures',o.execution_failures],['LangSmith delivery failures',o.langsmith_delivery_failures],['Daily reserved',usd(o.daily_reserved_cost_usd)]]
          .map(([label,value])=>`<div class="chip">${esc(label)}<b>${value}</b></div>`).join('')}
      </div><p class="tiny">LangSmith queue delivery: ${num(o.langsmith_delivered)} delivered · ${num(o.langsmith_delivery_pending)} pending · ${num(o.langsmith_delivery_failures)} failed · ${num(o.langsmith_not_required)} not required. Judge execution and LangSmith delivery failures are counted separately.</p>
      <p class="tiny">Failure categories — select to investigate:</p><div class="judge-metrics">${categories.length?failureCategoryButtons:'<span class="tiny">None in this range</span>'}</div></div>`;
  }
  const wfm=state.aiRuntimeConfig?.wfm_judge||{};
  $('wfm-judge-status').innerHTML=`<p class="tiny">${wfm.enabled?'Enabled':'Disabled'} · ${esc(wfm.provider||'N/A')} / ${esc(wfm.model||'N/A')} · production verdicts, failure categories, evaluation coverage, and queue state are unavailable because WFM judge outcomes are not persisted locally. AI usage cost may be present in the provider ledger; it is not a quality result.</p>`;
  const allCategories=[...new Set(Object.values(guards).flatMap(g=>Object.keys((g.statistics||{}).failure_categories||{})))].sort();
  categorySelect.innerHTML='<option value="">All categories</option>'+allCategories.map(x=>`<option value="${esc(x)}">${esc(x)}</option>`).join('');
  categorySelect.value=allCategories.includes(selected)?selected:'';
  $('judge-verdict-trends').innerHTML=table(['Day','Guard','Verdict','Analyzer model','Analyzer prompt / version','Judge model','Evaluations'],(d.verdict_trends||[]).map(x=>`<tr><td>${new Date(x.day).toLocaleDateString()}</td><td>${esc(x.guard_type)}</td><td>${pill(x.verdict)}</td><td class="mono">${esc(x.analyzer_model||'N/A')}</td><td class="mono">${esc(x.analyzer_prompt_version||'N/A')} / ${esc(x.analyzer_version||'N/A')}</td><td class="mono">${esc(x.judge_model||'N/A')}</td><td class="num">${num(x.count)}</td></tr>`));
  const rows=d.disagreements||[];
  $('judge-disagreements').innerHTML=rows.length?`<div class="table-wrap"><table class="table"><thead><tr><th>Timestamp</th><th>Guard</th><th>Assessment ID</th><th>Analyzer decision</th><th>Judge verdict</th><th>Failure categories</th><th>LangSmith</th></tr></thead><tbody>${rows.map(x=>`<tr class="clickable" data-judge-evaluation-id="${esc(x.evaluation_id)}"><td>${esc(fmt(x.timestamp))}</td><td>${esc(x.guard_type)}</td><td class="mono">${esc(x.assessment_id)}</td><td>${esc(x.analyzer_decision)}</td><td>${pill(x.verdict)}</td><td>${(x.failure_categories||[]).map(y=>esc(y)).join(', ')||'—'}</td><td>${x.langsmith_url?`<a href="${esc(x.langsmith_url)}" target="_blank" rel="noopener noreferrer">Open trace</a>`:'—'}</td></tr>`).join('')}</tbody></table></div>`:'<p class="empty ok">No incorrect or uncertain judge verdicts match these filters.</p>';
}
function agoDuration(seconds){if(seconds===null||seconds===undefined)return'N/A';if(seconds<60)return Math.round(seconds)+'s';if(seconds<3600)return Math.round(seconds/60)+'m';if(seconds<86400)return Math.round(seconds/3600)+'h';return Math.round(seconds/86400)+'d'}
function renderNotifications(n){
  if(!n.available){$('notifications').innerHTML=unavailable('notifications');return}
  const sum=n.summary||{};
  $('notifications').innerHTML=`<div class="counters">${['sent','scheduled','failed','skipped','cancelled','indeterminate'].map(k=>`<div class="chip">${k}<b>${num(sum[k])}</b></div>`).join('')}</div>
  <div class="row"><div><h3>Security outcomes</h3>${table(['Status','Count','Delivery p50/p95','Oldest scheduled','Last failed'],(n.security_outcomes||[]).map(x=>`<tr><td>${pill(x.status)}</td><td class="num">${num(x.count)}</td><td class="num">${secs(x.delivery_p50_s)} / ${secs(x.delivery_p95_s)}</td><td>${fmt(x.oldest_scheduled_at)}</td><td>${fmt(x.last_failed_at)}</td></tr>`))}</div>
  <div><h3>Exposure outcomes</h3>${table(['Status','Count','Delivery p50/p95','Oldest scheduled','Last failed'],(n.exposure_outcomes||[]).map(x=>`<tr><td>${pill(x.status)}</td><td class="num">${num(x.count)}</td><td class="num">${secs(x.delivery_p50_s)} / ${secs(x.delivery_p95_s)}</td><td>${fmt(x.oldest_scheduled_at)}</td><td>${fmt(x.last_failed_at)}</td></tr>`))}</div>
  <div><h3>Scheduled send actions</h3><p class="tiny">All bot/WhatsApp sends by the scheduler, not only notifications.</p>${table(['Status','Count','Overdue pending','Oldest pending','Total latency p50/p95'],(n.scheduled_actions||[]).map(x=>`<tr><td>${pill(x.status)}</td><td class="num">${num(x.count)}</td><td class="num">${num(x.overdue_pending)}</td><td>${fmt(x.oldest_pending_at)}</td><td class="num">${secs(x.total_latency_p50_s)} / ${secs(x.total_latency_p95_s)}</td></tr>`))}
  <h3>Incidents</h3>${table(['Created','Open','Recurrences','Re-notified'],[`<tr><td class="num">${num(n.incidents&&n.incidents.created)}</td><td class="num">${num(n.incidents&&n.incidents.open)}</td><td class="num">${num(n.incidents&&n.incidents.recurrences)}</td><td class="num">${num(n.incidents&&n.incidents.re_notified)}</td></tr>`])}</div></div>
  <p class="tiny">${esc(n.notes||'')}</p>`;
}
function renderManagement(m){
  if(!m.available){$('management').innerHTML=unavailable('management');return}
  const o=m.onboarding||{},c=m.commands_current||{};
  $('management').innerHTML=`<div class="row"><div><h3>Session lifecycle</h3>${table(['Status','Count','Pending effects','Last status at'],(m.session_statuses||[]).map(x=>`<tr><td>${pill(x.status)}</td><td class="num">${num(x.count)}</td><td class="num">${num(x.pending_effects)}</td><td>${fmt(x.last_status_at)}</td></tr>`))}
  ${table(['Raw WAHA status','Count'],(m.raw_statuses||[]).map(x=>`<tr><td class="mono">${esc(x.raw_status)}</td><td class="num">${num(x.count)}</td></tr>`))}</div>
  <div><h3>Commands (current)</h3>${table(['Pending','Claimed','Expired leases','Exhausted','Oldest outstanding'],[`<tr><td class="num">${num(c.pending)}</td><td class="num">${num(c.claimed)}</td><td class="num">${num(c.expired_leases)}</td><td class="num">${num(c.exhausted)}</td><td>${fmt(c.oldest_outstanding_at)}</td></tr>`])}
  ${table(['Action','Status','Count','Max attempts','Pickup p50/p95','Execution p50/p95','Total p50/p95'],(m.commands_by_action||[]).map(x=>`<tr><td class="mono">${esc(x.action)}</td><td>${pill(x.status)}</td><td class="num">${num(x.count)}</td><td class="num">${num(x.max_attempts)}</td><td class="num">${secs(x.pickup_p50_s)} / ${secs(x.pickup_p95_s)}</td><td class="num">${secs(x.execution_p50_s)} / ${secs(x.execution_p95_s)}</td><td class="num">${secs(x.total_p50_s)} / ${secs(x.total_p95_s)}</td></tr>`))}</div>
  <div><h3>Onboarding</h3>${table(['Attempts','QR ready','Working','Paired','Stuck >24h','Alloc→QR p50/p95','QR→WORKING p50/p95'],[`<tr><td class="num">${num(o.attempts)}</td><td class="num">${num(o.qr_ready)}</td><td class="num">${num(o.working)}</td><td class="num">${num(o.paired)}</td><td class="num">${num(o.stuck)}</td><td class="num">${secs(o.allocation_to_qr_p50_s)} / ${secs(o.allocation_to_qr_p95_s)}</td><td class="num">${secs(o.qr_to_working_p50_s)} / ${secs(o.qr_to_working_p95_s)}</td></tr>`])}
  ${table(['Failed commands (worker/action)','Count'],(m.failed_commands_by_worker||[]).map(x=>`<tr><td class="mono">${esc(x.worker_id)}/${esc(x.action)}</td><td class="num">${num(x.count)}</td></tr>`))}</div></div>
  <p class="tiny">${esc(m.notes||'')}</p>`;
}
// Cognitive Analyzer — the primary performance panel. The ten pipeline
// stages in execution order, grouped by phase (Perceive / Understand /
// Reason / Act — a presentation grouping only; the runtime dispatches the
// stages itself). Phase colors are distinct from the policy-outcome colors.
const COGNITIVE_STAGE_PHASES=[
  ['Perceive','#2a78d0',[['discovery','Situation Discovery'],['latest_mapping','Latest Mapping'],['previous_mapping','Previous Mapping']]],
  ['Understand','#0f9bb0',[['identity','Identity'],['reality','Reality'],['mode','Communication Mode']]],
  ['Reason','#8a63c9',[['harm_identification','Harm Identification'],['severity','Severity'],['likelihood','Likelihood']]],
  ['Act','#3aa56d',[['parent_draft','Parent Message']]]
];
const COGNITIVE_STAGE_METRICS={
  calls:{label:'Calls',fmt:v=>num(v)},
  cost:{label:'Est. cost',fmt:v=>usd(v)},
  avg:{label:'Avg latency',fmt:v=>num(v,0)+' ms'},
  p95:{label:'P95 latency',fmt:v=>num(v,0)+' ms'},
  err:{label:'Error rate',fmt:v=>num(v*100,1)+'%'}
};
let cognitiveStageMetric='calls';
function setCognitiveStageMetric(metric){
  cognitiveStageMetric=COGNITIVE_STAGE_METRICS[metric]?metric:'calls';
  document.querySelectorAll('#cognitive-metric-switch button[data-metric]').forEach(b=>b.classList.toggle('active',b.dataset.metric===cognitiveStageMetric));
  renderCognitiveStageChart();
}
// Aggregate the per-stage × model rows into one row per canonical stage, in
// execution order. Latency averages are call-weighted across models; P95
// takes the slowest model (the slowest tail defines the stage's tail —
// percentiles of mixed populations cannot be combined exactly).
function cognitiveStageRows(perStage){
  const by={};
  (perStage||[]).forEach(x=>{
    const key=x.stage;const r=by[key]=by[key]||{stage:key,calls:0,cost:null,errors:0,avgSum:0,avgCalls:0,p95:null};
    const calls=Number(x.calls||0);
    r.calls+=calls;r.errors+=Number(x.errors||0);
    if(x.cost_usd!=null)r.cost=(r.cost||0)+Number(x.cost_usd);
    if(x.latency_avg_ms!=null&&calls){r.avgSum+=Number(x.latency_avg_ms)*calls;r.avgCalls+=calls}
    if(x.latency_p95_ms!=null)r.p95=r.p95==null?Number(x.latency_p95_ms):Math.max(r.p95,Number(x.latency_p95_ms));
  });
  return COGNITIVE_STAGE_PHASES.flatMap(([, ,stages])=>stages.map(([key])=>by[key]||{stage:key,calls:0,cost:null,errors:0,avgSum:0,avgCalls:0,p95:null}));
}
const cognitiveStageValue=(r,metric)=>metric==='calls'?r.calls:metric==='cost'?r.cost:metric==='avg'?(r.avgCalls?r.avgSum/r.avgCalls:null):metric==='p95'?r.p95:(r.calls?r.errors/r.calls:null);
function renderCognitiveStageChart(){
  const rows=state.cognitiveStageRows||[];
  const metric=cognitiveStageMetric;
  const values=rows.map(r=>cognitiveStageValue(r,metric)).filter(v=>v!=null);
  const max=values.length?Math.max(...values):null;
  $('cognitive-stage-chart').innerHTML=COGNITIVE_STAGE_PHASES.map(([phase,color,stages])=>{
    const stageRows=stages.map(([key,label])=>{
      const row=rows.find(r=>r.stage===key)||{calls:0,cost:null,errors:0,avgSum:0,avgCalls:0,p95:null};
      const value=cognitiveStageValue(row,metric);
      const width=max&&value!=null?Math.max(2,value/max*100):0;
      return `<div class="srow"><span class="slbl" title="${esc(label)} (${esc(key)})">${esc(label)}</span><span class="strack"><span class="sbar" style="width:${width}%;background:${color}"></span></span><span class="sval">${value==null?'<span class="na">N/A</span>':COGNITIVE_STAGE_METRICS[metric].fmt(value)}</span></div>`;
    }).join('');
    return `<div class="phase"><div class="phase-head"><i class="dot" style="background:${color}"></i><b>${esc(phase)}</b><span>${stages.length} stage${stages.length>1?'s':''}</span></div>${stageRows}</div>`;
  }).join('');
}
function renderCognitivePerformance(runtime,costs,guard){
  const target=$('cognitive-performance-body');
  const c=runtime.cognitive||{};
  if(!c.enabled){target.innerHTML=`<p class="empty">Cognitive Analyzer is not active (mode ${esc(runtime.active_mode||'legacy')}).</p>`;return}
  const cb=(costs.available!==false?costs.cognitive_breakdown:null)||{};
  if(cb.available===false){target.innerHTML=unavailable('Cognitive Analyzer performance');return}
  const b=cb.batches||{},perStage=cb.per_stage||[],sch=guard.scheduled||{};
  state.cognitiveStageRows=cognitiveStageRows(perStage);
  const batches=Number(b.batches||0),failed=Number(b.failed_batches||0),review=Number(b.requires_review_batches||0);
  const failureRate=batches?failed/batches:null;
  // Mirror the ops health rule: ≥5 batches and ≥20% failed is critical.
  const failureCls=failureRate!=null&&batches>=5&&failureRate>=0.2?'bad':failed>0?'warn':'good';
  const totalCost=perStage.length?perStage.reduce((t,x)=>x.cost_usd==null?t:t+Number(x.cost_usd),null):null;
  const msToS=v=>v===null||v===undefined?'<span class="na">N/A</span>':(v/1000).toFixed(1)+'s';
  // Policy outcomes: requires review is counted ONCE — batches whose frozen
  // policy decision is review or whose status is requires_review (the same
  // semantic-uncertainty population). Technical failures stay separate.
  const outcomes=cb.outcomes||[];
  const outcomeSum=rows=>rows.reduce((t,x)=>t+Number(x.count||0),0);
  const readyLike=x=>x.status==='ready'||x.status==='requires_review';
  const alertCount=outcomeSum(outcomes.filter(x=>x.policy_decision==='alert'&&readyLike(x)));
  const noAlertCount=outcomeSum(outcomes.filter(x=>x.policy_decision==='no_alert'&&readyLike(x)));
  const reviewCount=outcomeSum(outcomes.filter(x=>readyLike(x)&&(x.policy_decision==='review'||x.status==='requires_review')));
  const policyTotal=alertCount+noAlertCount+reviewCount;
  const width=v=>policyTotal?Math.max(0,v/policyTotal*100):0;
  const techStatuses=[['unresolved','Unresolved'],['partial_alert','Partial alert'],['invalid_draft','Invalid draft']];
  const techCount=status=>outcomeSum(outcomes.filter(x=>x.status===status));
  const kpis=[
    ['Analyzed batches',num(batches),`${num(failed)} failed · ${num(review)} requires review`,''],
    ['Calls per batch',cb.calls_per_batch==null?'<span class="na">N/A</span>':num(cb.calls_per_batch,1),`${num(cb.model_calls)} actual model calls`,''],
    ['End-to-end latency',b.batch_latency_p50_ms==null?'<span class="na">N/A</span>':`${msToS(b.batch_latency_p50_ms)}${b.batch_latency_p95_ms==null?'':` · P95 ${msToS(b.batch_latency_p95_ms)}`}`,'P50 (median) · stages run in parallel',''],
    ['Total cost',totalCost==null?'<span class="na">N/A</span>':usd(totalCost),'list-price estimate · per-call ledger',''],
    ['Technical failure rate',failureRate==null?'<span class="na">N/A</span>':num(failureRate*100,1)+'%',`${num(failed)} failed of ${num(batches)} · retried by worker backoff`,failureCls],
  ];
  const models=[...new Set(perStage.map(x=>x.model).filter(Boolean))];
  const hashes=c.prompt_hashes||{};
  target.innerHTML=`
  <div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(170px,1fr));margin:10px 0 4px">${kpis.map(([label,value,sub,cls])=>`<div class="card${cls?' '+cls:''}"><span>${esc(label)}</span><strong>${value}</strong><span class="ksub">${esc(sub)}</span></div>`).join('')}</div>
  <div class="chart-head"><h3 style="margin:0">Pipeline stages by phase — execution order</h3><div class="metric-switch" id="cognitive-metric-switch" role="group" aria-label="Stage chart metric">${Object.entries(COGNITIVE_STAGE_METRICS).map(([key,m])=>`<button type="button" data-metric="${key}" class="${key===cognitiveStageMetric?'active':''}">${esc(m.label)}</button>`).join('')}</div></div>
  <div class="phase-grid" id="cognitive-stage-chart"></div>
  <p class="tiny">Stage metrics are individual model calls (priced per-call ledger). Per-stage cached tokens are N/A: the cognitive provider interface reports no cache telemetry. ${esc(cb.notes||'')}</p>
  <h3 style="margin-top:18px">Policy outcomes <span class="muted" style="font-weight:400">· frozen deterministic policy</span></h3>
  <div class="stackbar">${policyTotal?`<span style="width:${width(alertCount)}%;background:#c23b3b" title="Alert ${num(alertCount)}"></span><span style="width:${width(noAlertCount)}%;background:#3aa56d" title="No alert ${num(noAlertCount)}"></span><span style="width:${width(reviewCount)}%;background:#e0a13c" title="Requires review ${num(reviewCount)}"></span>`:'<p class="empty">No analyzed batches in window.</p>'}</div>
  <div class="cognitive-outcomes">
    <div class="ochip oc-alert"><b>${num(alertCount)}</b><span>Alert</span></div>
    <div class="ochip oc-noalert"><b>${num(noAlertCount)}</b><span>No alert</span></div>
    <div class="ochip oc-review"><b>${num(reviewCount)}</b><span>Requires review · semantic uncertainty</span></div>
    <div class="osep">│</div>
    ${techStatuses.map(([status,label])=>`<div class="ochip oc-tech"><b>${num(techCount(status))}</b><span>${label}${status==='unresolved'?' (technical)':''}</span></div>`).join('')}
  </div>
  <p class="tiny">Requires review is a valid-but-unresolved outcome (semantic uncertainty) — never a negative, never a technical failure. Requires-review batches (${num(review)}) persist as operational-null assessments carrying the semantic-uncertainty marker — open the <a href="/debug/guard/operations">Guard operations browser</a> for authorized investigation and reconstruction; no automatic parent notifications are generated. Technical failures (unresolved / partial alert / invalid draft) are retried by the worker's fixed backoff. Cognitive outcomes are not enrolled for the legacy judges and never enter judge accuracy or PPI estimates.</p>
  <details><summary>Runtime configuration · prompt hashes · scheduling</summary>
    <div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(200px,1fr));margin:8px 0">
    ${[['Execution',c.shadow?'Shadow (non-authoritative)':'Authoritative (production)'],['Configured model',esc(c.model||'N/A')],['Effective models (in window)',models.length?models.map(esc).join(', '):'N/A'],['Analyzer / prompt version',`${esc(c.analyzer_version||'N/A')} / ${esc(c.prompt_version||'N/A')}`],['Pinned package revision',esc(c.package_revision||'N/A')],['Prompt manifest sha256',esc(c.prompt_sha256||'N/A')],['Timeout / call budget / concurrency',`${esc(c.timeout_seconds??'N/A')}s / ${esc(c.max_calls_per_batch??'N/A')} / ${esc(c.max_concurrency??'N/A')}`],['Pending scheduled chats',num(sch.scheduled)],['Overdue / significantly overdue',`${num(sch.overdue)} / ${num(sch.significantly_overdue)}`],['Oldest pending since',agoCell(sch.oldest_pending_since)]].map(([label,value])=>`<div class="card"><span>${esc(label)}</span><strong>${value}</strong></div>`).join('')}
    </div>
    ${Object.keys(hashes).length?table(['Stage','Frozen prompt sha256'],Object.entries(hashes).map(([stage,hash])=>`<tr><td class="mono">${esc(stage)}</td><td class="mono">${esc(hash)}</td></tr>`)):''}
    <p class="tiny">Batches pending processing and delay come from guard_chat_state scheduling. A per-attempt retry count is not available (no stable batch identity is persisted; normal subsequent-message batches in the same chat are not retries) — failed batches, which the worker's fixed 300 s backoff re-attempts, are the retryable signal.</p>
  </details>
  <details><summary>Per-stage detail table</summary>
    ${table(['Stage','Model','Calls','Input tokens','Cached tokens','Output tokens','Cost','Avg latency','P95 latency','Errors','Unknown-token calls'],perStage.map(x=>`<tr${x.stage==='parent_draft'?' title="Parent Message generation"':''}><td class="mono">${esc(x.stage)}</td><td class="mono">${esc(x.model||'—')}</td><td class="num">${num(x.calls)}</td><td class="num">${num(x.input_tokens)}</td><td class="num">${x.cached_tokens==null?'<span class="na">N/A</span>':num(x.cached_tokens)}</td><td class="num">${num(x.output_tokens)}</td><td class="num">${usd(x.cost_usd)}</td><td class="num">${num(x.latency_avg_ms,0)}</td><td class="num">${num(x.latency_p95_ms,0)}</td><td class="num">${num(x.errors)}</td><td class="num">${num(x.unknown_token_calls)}</td></tr>`))}
  </details>
  <details><summary>Cost distribution · models & channels · daily trend</summary>
    <div class="row"><div><h3>Cost distribution across models</h3>${table(['Model','Calls','Cost'],(cb.by_model||[]).map(x=>`<tr><td class="mono">${esc(x.model)}</td><td class="num">${num(x.calls)}</td><td class="num">${usd(x.cost_usd)}</td></tr>`))}</div>
    <div><h3>Private vs group processing</h3>${table(['Channel','Calls','Cost'],(cb.by_channel||[]).map(x=>`<tr><td class="mono">${esc(x.channel||'—')}</td><td class="num">${num(x.calls)}</td><td class="num">${usd(x.cost_usd)}</td></tr>`))}</div></div>
    <h3>Daily cost trend (stage calls)</h3>${table(['Day','Calls','Cost','Input tokens','Output tokens'],(cb.daily||[]).map(x=>`<tr><td>${new Date(x.day).toLocaleDateString()}</td><td class="num">${num(x.calls)}</td><td class="num">${usd(x.cost_usd)}</td><td class="num">${num(x.input_tokens)}</td><td class="num">${num(x.output_tokens)}</td></tr>`))}
    <p class="tiny">Parent Message (parent_draft) stage cost is included in the per-stage table above.</p>
  </details>
  <details><summary>Technical failure detail · failure codes · failed stage calls</summary>
    <div class="row"><div>${table(['Policy outcome','Status','Batches'],outcomes.map(x=>`<tr><td class="mono">${esc(x.policy_decision??'—')}</td><td class="mono">${esc(x.status??'—')}</td><td class="num">${num(x.count)}</td></tr>`))}</div>
    <div>${table(['Failure code','Batches'],(cb.failure_codes||[]).map(x=>`<tr><td class="mono">${esc(x.failure_code)}</td><td class="num">${num(x.count)}</td></tr>`))}</div>
    <div>${table(['Stage','Failed calls','Est. cost of failed calls'],(cb.stage_errors||[]).map(x=>`<tr><td class="mono">${esc(x.stage)}</td><td class="num">${num(x.errors)}</td><td class="num">${usd(x.cost_usd)}</td></tr>`))}</div></div>
  </details>`;
  renderCognitiveStageChart();
}
function renderAI(a){
  if(!a.available){$('ai-overview').innerHTML='';$('ai-costs').innerHTML=unavailable('AI costs');$('ai-center-kpis').innerHTML=unavailable('AI overview');return}
  const o=a.overview||{},success=o.calls?Number(o.successful_calls||0)/Number(o.calls)*100:null;
  const cm=a.cache_metrics||[];
  const cmSum=k=>cm.reduce((t,r)=>t+Number(r[k]||0),0);
  const cmCalls=cmSum('calls'),cmTel=cmSum('telemetry_calls'),cmHits=cmSum('cache_hit_calls'),cmReadP=cmSum('read_telemetry_prompt_tokens'),cmReadC=cmSum('read_telemetry_cached_tokens'),cmNoCache=cmSum('cost_without_caching_usd'),cmSave=cmSum('cache_savings_usd');
  const cmTokenHit=cmReadP?num(cmReadC/cmReadP*100,1)+'%':null;
  const cmReqHit=cmTel?num(cmHits/cmTel*100,1)+'%':'N/A · no telemetry';
  const cmCov=cmCalls?num(cmTel/cmCalls*100,1)+'%':null;
  const cmSavePct=cmNoCache?num(cmSave/cmNoCache*100,1)+'%':null;
  const cards=[['Provider invocations',o.calls],['Successful',o.successful_calls],['Failed',o.failed_calls],['Success rate',success===null?null:num(success,2)+'%'],['Input tokens',o.prompt_tokens],['Output tokens',o.completion_tokens],['Cached input tokens',o.cached_tokens],['Reasoning tokens',o.reasoning_tokens],['Active models',(a.by_model||[]).length],['Unknown-cost invocations',o.unknown_cost_calls],['Estimated cost',usd(o.total_cost_usd)],['Cost / invocation',usd(a.cost_per_execution_usd)],['Latency avg / p95',o.latency_avg_ms==null?null:num(o.latency_avg_ms,0)+' / '+num(o.latency_p95_ms,0)+' ms'],['Monitored users (current)',a.monitored_users],['All-account period cost / current WhatsApp accounts',usd(a.cost_per_monitored_user_usd)],['Active users with AI usage',a.active_ai_users],['All-account period cost / AI-attributed accounts',usd(a.cost_per_active_ai_user_usd)],['Monthly run rate — all accounts (7d sample; >=3 active days)',usd(a.monthly_run_rate_usd)],['Projected monthly Guard AI / teen (incl. attributed media)',usd(a.guard_user_economics?.projected_total_monthly_per_child_usd)],['Projected monthly Guard pipeline / teen (excl. media)',usd(a.guard_user_economics?.projected_pipeline_monthly_per_child_usd)],['Guard cohort children / observed child-days',a.guard_user_economics?num(a.guard_user_economics.children)+' / '+num(a.guard_user_economics.child_days):null],['Guard cohort unpriced calls (7d)',a.guard_user_economics?.unknown_cost_calls],['Unattributed Guard + media cost (7d)',usd(a.guard_user_economics?.unattributed_cost)],['Token cache hit rate',cmTokenHit],['Request cache hit rate',cmReqHit],['Cache telemetry coverage',cmCov],['Est. cache savings',cmNoCache?usd(cmSave):null],['Est. savings %',cmSavePct]];
  $('ai-center-kpis').innerHTML=cards.map(([label,value])=>`<div class="card"><span>${esc(label)}</span><strong>${value===null||value===undefined?'<span class="na">N/A</span>':value}</strong></div>`).join('');
  $('ai-overview').innerHTML=cards.slice(0,11).map(([label,value])=>`<div class="card"><span>${esc(label)}</span><strong>${value===null||value===undefined?'<span class="na">N/A</span>':value}</strong></div>`).join('');
  const dailySeries={};(a.daily||[]).forEach(x=>{dailySeries[new Date(x.day).toLocaleDateString()]=Number(x.cost_usd||0)});
  barChart('ai-cost-trend',dailySeries,{cls:()=>'blue'});
  $('ai-component-mix').innerHTML=table(['AI component','Invocations','Estimated list cost'],(a.by_operation||[]).map(x=>`<tr><td class="mono">${esc(x.operation)}</td><td class="num">${num(x.calls)}</td><td class="num">${usd(x.cost_usd)}</td></tr>`));
  $('ai-center-notes').textContent=`${a.notes||''}`;
  const pct=v=>v===null||v===undefined?'<span class="na">N/A</span>':num(v*100,1)+'%';
  const reqHit=r=>Number(r.telemetry_calls||0)===0?'<span class="na">N/A · no telemetry</span>':pct(r.request_cache_hit_rate);
  const bucketLabel={under_1m:'< 1 min','1m_5m':'1–5 min','5m_15m':'5–15 min','15m_30m':'15–30 min','30m_60m':'30–60 min','over_60m':'> 60 min'};
  const buckets=a.cache_elapsed_buckets||[];
  const elapsedComps=a.cache_elapsed_components||[];
  $('ai-costs').innerHTML=`<div class="row"><div>${table(['Provider','Invocations','Estimated cost','Tokens'],(a.by_provider||[]).map(x=>`<tr><td>${esc(x.provider)}</td><td class="num">${num(x.calls)}</td><td class="num">${usd(x.cost_usd)}</td><td class="num">${num(x.total_tokens)}</td></tr>`))}
  ${table(['Cost source','Invocations','Estimated cost'],(a.by_cost_source||[]).map(x=>`<tr><td class="mono">${esc(x.cost_source)}</td><td class="num">${num(x.calls)}</td><td class="num">${usd(x.cost_usd)}</td></tr>`))}</div>
  <div>${table(['Provider','Model','Price version','Calls','Estimated cost','Input','Output','Cached'],(a.by_model||[]).map(x=>`<tr><td>${esc(x.provider)}</td><td class="mono">${esc(x.model)}</td><td class="mono">${esc(x.price_version||'N/A')}</td><td class="num">${num(x.calls)}</td><td class="num">${usd(x.cost_usd)}</td><td class="num">${num(x.prompt_tokens)}</td><td class="num">${num(x.completion_tokens)}</td><td class="num">${num(x.cached_tokens)}</td></tr>`))}</div></div>
  <h3>Prompt cache efficiency</h3>${cm.length?table(['Component','Provider','Model','Price ver.','Calls','Input tokens','Cached','Uncached','Cache writes','Token hit %','Request hit %','Telemetry cov.','Est. cost w/o caching','Est. actual cost','Est. savings','Est. savings %','Latency avg / p50 ms'],cm.map(x=>`<tr><td class="mono">${esc(x.operation)}</td><td>${esc(x.provider)}</td><td class="mono">${esc(x.model)}</td><td class="mono">${esc(x.price_version||'N/A')}</td><td class="num">${num(x.calls)}</td><td class="num">${num(x.prompt_tokens)}</td><td class="num">${num(x.cached_tokens)}</td><td class="num">${num(x.uncached_input_tokens)}</td><td class="num">${num(x.cache_write_tokens)}</td><td class="num">${pct(x.token_cache_hit_rate)}</td><td class="num">${reqHit(x)}</td><td class="num">${pct(x.telemetry_coverage)}</td><td class="num">${usd(x.cost_without_caching_usd)}</td><td class="num">${usd(x.actual_cost_usd)}</td><td class="num">${usd(x.cache_savings_usd)}</td><td class="num">${x.cache_savings_pct===null||x.cache_savings_pct===undefined?'<span class="na">N/A</span>':num(x.cache_savings_pct,1)+'%'}</td><td class="num">${num(x.latency_avg_ms,0)} / ${num(x.latency_p50_ms,0)}</td></tr>`)):'<p class="tiny">No token-usage calls in this period.</p>'}
  <h3>Cache efficiency by time since previous call</h3>${buckets.length?table(['Elapsed since previous invocation','Calls','Telemetry cov.','Token hit %','Request hit %','Est. cost w/o caching','Est. actual cost','Est. savings','Est. savings %'],buckets.map(x=>`<tr><td>${esc(bucketLabel[x.elapsed_bucket]||x.elapsed_bucket)}</td><td class="num">${num(x.calls)}</td><td class="num">${pct(x.telemetry_coverage)}</td><td class="num">${pct(x.token_cache_hit_rate)}</td><td class="num">${reqHit(x)}</td><td class="num">${usd(x.cost_without_caching_usd)}</td><td class="num">${usd(x.actual_cost_usd)}</td><td class="num">${usd(x.cache_savings_usd)}</td><td class="num">${x.cache_savings_pct===null||x.cache_savings_pct===undefined?'<span class="na">N/A</span>':num(x.cache_savings_pct,1)+'%'}</td></tr>`)):'<p class="tiny">No repeated chat-scoped invocations in this period.</p>'}
  ${elapsedComps.length?`<h3>Cache efficiency by elapsed time — per component</h3>${table(['Elapsed','Component','Provider','Model','Price ver.','Calls','Telemetry cov.','Token hit %','Request hit %','Est. w/o caching','Est. actual','Est. savings','Est. savings %','Lat avg / p50 ms'],elapsedComps.map(x=>`<tr><td>${esc(bucketLabel[x.elapsed_bucket]||x.elapsed_bucket)}</td><td class="mono">${esc(x.operation)}</td><td>${esc(x.provider)}</td><td class="mono">${esc(x.model)}</td><td class="mono">${esc(x.price_version||'N/A')}</td><td class="num">${num(x.calls)}</td><td class="num">${pct(x.telemetry_coverage)}</td><td class="num">${pct(x.token_cache_hit_rate)}</td><td class="num">${reqHit(x)}</td><td class="num">${usd(x.cost_without_caching_usd)}</td><td class="num">${usd(x.actual_cost_usd)}</td><td class="num">${usd(x.cache_savings_usd)}</td><td class="num">${x.cache_savings_pct===null||x.cache_savings_pct===undefined?'<span class="na">N/A</span>':num(x.cache_savings_pct,1)+'%'}</td><td class="num">${num(x.latency_avg_ms,0)} / ${num(x.latency_p50_ms,0)}</td></tr>`))}`:''}
  <p class="tiny">Elapsed buckets group calls by time since the previous invocation with the same child, chat (cache_group, falling back to logical_ref), component, provider and model; first calls per group are excluded. All cache costs are list-price estimates, not provider invoices.</p>
  ${table(['Day','Invocations','Estimated cost','Tokens'],(a.daily||[]).map(x=>`<tr><td>${new Date(x.day).toLocaleDateString()}</td><td class="num">${num(x.calls)}</td><td class="num">${usd(x.cost_usd)}</td><td class="num">${num(x.total_tokens)}</td></tr>`))}
  <p class="tiny">Judge budget covers Guard judge reservations only; there is no global provider budget/reservation ledger. Provider invoices and actual discounts are not connected.</p><p class="tiny">${esc(a.notes||'')}</p>`;
}
function renderAIFunnel(s){
  const g=s.guard_analysis||{},c=s.ai_costs||{},n=s.notifications||{},j=state.judgeSnapshot?.guards||{};
  const totalAssessments=Number(g.security?.committed||0)+Number(g.exposure?.committed||0)+Number(g.wfm?.committed||0);
  const guardCalls=(g.ai_execution_metrics||[]).reduce((sum,x)=>sum+Number(x.invocations||0),0);
  const judgeCount=Object.values(j).reduce((sum,x)=>sum+Number(x.statistics?.evaluated_assessments||0),0);
  const incidents=n.incidents?.created;
  const stages=[['Messages received',s.overview?.messages_received_period,'Message rows; not every message is eligible'],['Eligible for analysis',null,'Eligibility cohort is not persisted'],['Analysis scheduled',g.scheduled?.scheduled,'Current queue state, not a historical cohort'],['Context constructed',null,'No persisted stage event'],['LLM invocation attempts',guardCalls,'One row per provider attempt; retry may count again'],['Assessment persisted',totalAssessments,'Security + Exposure + WFM rows; not same unit as messages'],['Concern identified',Number(g.security?.parent_should_know_true||0)+Number(g.exposure?.significant_true||0),'Native positive decisions; overlaps are possible'],['Incident created',incidents,'Persisted incident count; not a positive-assessment conversion'],['Alert eligible',null,'Eligibility/suppression reasons are not fully persisted'],['Alert accepted by provider',n.summary?.sent,'Provider acceptance, not device delivery'],['Judge evaluation complete',judgeCount,'Independent quality branch; not an alert prerequisite'],['Human review complete',null,'No linked human-confirmed outcome metric']];
  $('ai-funnel-body').innerHTML=table(['Pipeline stage','Persisted count','Conversion','Cohort / limitation'],stages.map(x=>`<tr><td>${esc(x[0])}</td><td class="num">${num(x[1])}</td><td class="num"><span class="na">N/A</span></td><td class="tiny">${esc(x[2])}</td></tr>`))+`<p class="tiny">No stage-to-stage conversion is calculated because stage records do not share reliable cohort identifiers and compatible units. Alert delivery is independent of judge and human review.</p>`;
}
function renderAIHistory(data){
  const rows=state.aiHistory||[];
  $('ai-history-table').innerHTML=rows.length?table(['Timestamp','Component','Execution ID','Provider / model','Status / failure type','Latency','Input / output / cached tokens','Estimated cost','Price version','Decision / judge'],rows.map(x=>`<tr><td>${fmt(x.created_at)}</td><td class="mono">${esc(x.component)}</td><td class="mono">${esc(x.execution_id)}</td><td>${esc(x.provider)} / <span class="mono">${esc(x.model)}</span></td><td>${pill(x.status)} ${x.error_type?`<span class="mono">${esc(x.error_type)}</span>`:''}</td><td class="num">${x.duration_ms==null?'<span class="na">N/A</span>':num(x.duration_ms,0)+' ms'}</td><td class="num">${num(x.prompt_tokens)} / ${num(x.completion_tokens)} / ${num(x.cached_tokens)}</td><td class="num">${usd(x.estimated_cost_usd)}</td><td class="mono">${esc(x.price_version||'N/A')}</td><td><span class="na">N/A · not linked</span></td></tr>`),{tall:true}):'<p class="empty">No provider attempts match this window and filter.</p>';
  $('ai-history-more').hidden=!state.aiHistoryCursor;
  $('ai-history-note').textContent=(data.unavailable_fields||[]).join(' · ');
}
function renderErrors(d){
  const subs=[...new Set(state.errors.map(e=>e.subsystem))];
  const sel=$('err-sub');const cur=sel.value;
  const all=['',...new Set([...(sel.options?Array.from(sel.options).map(o=>o.value):[]),...subs])].filter(Boolean);
  sel.innerHTML='<option value="">All subsystems</option>'+all.map(s=>`<option ${s===cur?'selected':''} value="${esc(s)}">${esc(s)}</option>`).join('');sel.value=cur;
  $('err-aggregates').innerHTML=(d.aggregates||[]).slice(0,12).map(a=>`<div class="chip">${esc(a.subsystem)} / ${esc(a.category)}<b>${num(a.count)}</b></div>`).join('')||'<p class="empty">No errors in window.</p>';
  $('errors').innerHTML=(state.errors||[]).length?table(['When','Subsystem','Provider','User','Worker','Category','Description','State','Attempts'],
    state.errors.map(e=>`<tr><td>${agoCell(e.timestamp)}</td><td>${esc(e.subsystem)}</td><td>${cell(e.provider)}</td><td>${e.user_id?'<span class="mono">'+esc(e.user_id).slice(0,8)+'…</span>':'—'}</td><td>${e.worker_id?'<span class="mono">'+esc(e.worker_id)+'</span>':'—'}</td><td class="mono">${esc(e.category)}</td><td class="tiny" style="white-space:normal;max-width:340px">${esc(e.description||'')}</td><td>${pill(e.state)}</td><td class="num">${num(e.attempt_count)}</td></tr>`))
    +(state.errOffset<(d.total_in_window||0)?'<p class="tiny">More available — use Load more.</p>':''):'<p class="empty">No errors match the current filters.</p>';
}

// -- interactions ------------------------------------------------------------
document.addEventListener('click',e=>{
  if(handleAgreementClick(e))return;
  if(handleGuardReviewClick(e))return;
  const metricButton=e.target.closest('#cognitive-metric-switch button[data-metric]');
  if(metricButton){setCognitiveStageMetric(metricButton.dataset.metric);return}
  const reviewRow=e.target.closest('[data-review-sample-id]:not([data-review-label])');
  if(reviewRow&&!e.target.closest('button')){openReviewSample(reviewRow.dataset.reviewSampleId);return}
  const th=e.target.closest('#users th[data-k]');
  if(th){const key=th.dataset.k;state.sortUsers={key,dir:state.sortUsers.key===key?-state.sortUsers.dir:1};renderUsers({available:true,users:state.users,notes:''});return}
  const upgradeIssue=e.target.closest('.issue[data-upgrade-monitor]');
  if(upgradeIssue){activateTab('pane-system-health');$('waha-upgrade-monitor').scrollIntoView({behavior:'smooth',block:'start'});return}
  const issue=e.target.closest('.issue[data-user],.issue[data-worker]');
  if(issue){
    if(issue.dataset.user){openDrawer(issue.dataset.user);return}
    if(issue.dataset.worker){activateTab('pane-system-health');toggleWorker(issue.dataset.worker);$('workers').closest('.panel').scrollIntoView({behavior:'smooth',block:'start'});return}
  }
  const ur=e.target.closest('#users tbody tr[data-uid],#waha-delivery-sessions tbody tr[data-uid]');
  if(ur){openDrawer(ur.dataset.uid);return}
  const wr=e.target.closest('#workers tbody tr[data-wid]');
  if(wr&&!e.target.closest('details,summary,a')){toggleWorker(wr.dataset.wid);renderWorkersTable(state.workersCache||[],state.wahaNotes||{})}
});
$('drawer-close').onclick=closeDrawer;
for(const [tabId,pane] of TABS)$(tabId).onclick=()=>activateTab(pane);
document.addEventListener('keydown',e=>{
  if(e.key!=='ArrowLeft'&&e.key!=='ArrowRight'&&e.key!=='Home'&&e.key!=='End')return;
  const tab=e.target&&e.target.closest?e.target.closest('[role="tab"]'):null;if(!tab)return;
  e.preventDefault();
  let next=TABS.findIndex(([id])=>id===tab.id);
  if(e.key==='ArrowLeft')next=(next+TABS.length-1)%TABS.length;else if(e.key==='ArrowRight')next=(next+1)%TABS.length;else if(e.key==='Home')next=0;else next=TABS.length-1;
  activateTab(TABS[next][1]);const btn=$(TABS[next][0]);if(btn.focus)btn.focus();
});
document.addEventListener('keydown',e=>{if(e.key==='Escape')closeDrawer()});
$('refresh').onclick=()=>{loadSnapshot();loadErrors(false);loadJudges();loadAIHistory();loadLiveQueue()};
$('judge-refresh').onclick=loadJudges;
$('review-refresh').onclick=()=>loadReviewSamples();
guardReviewBindClose(()=>{$('review-sample-detail').hidden=true});
$('review-status-filter').onchange=()=>loadReviewSamples();
$('review-guard-filter').onchange=()=>loadReviewSamples();
$('review-sample-more').onclick=()=>loadReviewSamples(true);
$('ai-history-refresh').onclick=()=>loadAIHistory(false);
$('ai-history-more').onclick=()=>loadAIHistory(true);
for(const id of ['ai-history-component','ai-history-provider','ai-history-model','ai-history-status'])$(id).onchange=()=>loadAIHistory(false);
$('ai-history-model').oninput=()=>{clearTimeout(state.aiModelTimer);state.aiModelTimer=setTimeout(()=>loadAIHistory(false),300)};
bindAgreementFilters(loadJudges);
$('pause').onclick=()=>{state.paused=!state.paused;$('pause').textContent=state.paused?'Resume auto':'Pause auto';$('clock').textContent=state.paused?'auto-refresh paused':''};
$('period').onchange=()=>{loadSnapshot();loadErrors(false);loadAIHistory(false)};
$('provider').onchange=loadSnapshot;$('worker').onchange=loadSnapshot;
$('user').onchange=loadSnapshot;
$('q').oninput=()=>renderUsers({available:true,users:state.users,notes:''});
$('view').onchange=()=>renderUsers({available:true,users:state.users,notes:''});
$('pfilter').onchange=()=>renderUsers({available:true,users:state.users,notes:''});
$('err-sub').onchange=()=>loadErrors(false);$('err-sev').onchange=()=>loadErrors(false);
$('err-more').onclick=()=>loadErrors(true);
globalThis.addEventListener&&globalThis.addEventListener('hashchange',syncTabsFromHash);
loadSnapshot();loadErrors(false);loadJudges();loadAIHistory();syncTabsFromHash();
if(typeof window!=='undefined')loadLiveQueue();
setInterval(()=>{if(!state.paused&&!document.hidden){loadLiveQueue()}},5000);
setInterval(()=>{if(!state.paused){loadSnapshot();loadJudges();loadAIHistory()}},30000);
setInterval(()=>{if(!state.paused){loadErrors(false)}},120000);
</script></body></html>"""
)

__all__ = ["ADMIN_DASHBOARD_PAGE"]
