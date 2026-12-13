"""Echo Operations Center admin dashboard page (vanilla JS, no framework).

Renders the /api/debug/guard/admin snapshot: one page that answers the
operational health of the entire Echo platform in five seconds, then drills
into any problem. Strictly admin-only (wls session cookie +
GUARD_OPERATIONS_ADMIN_USER_IDS); parent-facing Guard Activity stays a
separate page. Read-only — the dashboard never enqueues WAHA management
commands or makes provider HTTP calls.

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

ADMIN_DASHBOARD_PAGE = r"""<!doctype html>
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
.pill.healthy,.pill.connected_processing,.pill.connected,.pill.ok,.pill.completed,.pill.success,.pill.processed,.pill.sent,.pill.good{background:#e4f6ec;color:#176b43}
.pill.warning,.pill.degraded,.pill.pairing_required,.pill.retryable,.pill.pending,.pill.scheduled,.pill.claimed,.pill.processing,.pill.starting,.pill.provisioning,.pill.inactive,.pill.awaiting_pairing,.pill.ingestion_backlog,.pill.status_stale,.pill.recovered{background:#fdf3e0;color:#9a6300}
.pill.critical,.pill.failed,.pill.terminal,.pill.exhausted,.pill.disconnected,.pill.blocked,.pill.suspended,.pill.stale,.pill.error,.pill.worker_unavailable,.pill.processing_failures,.pill.bad{background:#fdeaea;color:#a32020}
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
}
.judge-config{background:#f8fafb;border:1px solid #e6ecf0;border-radius:9px;padding:10px 12px;margin:8px 0}
.judge-config h4{margin:0 0 6px;font-size:.8rem}
.judge-config .kv b{max-width:65%;overflow-wrap:anywhere}
.judge-metrics{display:grid;grid-template-columns:repeat(auto-fill,minmax(135px,1fr));gap:7px;margin:8px 0}
.judge-metric{border:1px solid #edf0f3;border-radius:8px;padding:7px 9px;min-width:0}
.judge-metric span{display:block;color:#6d7b86;font-size:.69rem;text-transform:uppercase;letter-spacing:.03em}
.judge-metric b{display:block;font-size:.95rem;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.judge-health{border-top:1px solid #edf0f3;margin-top:8px;padding-top:8px}
.judge-health h4{margin:0 0 4px;font-size:.78rem}
.judge-drill{width:100%;text-align:left;background:#fff;color:inherit;font:inherit;cursor:pointer}
.judge-drill:hover,.judge-category:hover{border-color:#7aa6d8;background:#f3f8ff}
.judge-category{font:inherit;font-size:.75rem;cursor:pointer;margin:3px;padding:4px 8px}
.judge-message{border:1px solid #dfe6ec;border-radius:8px;padding:8px;margin:6px 0;white-space:pre-wrap;overflow-wrap:anywhere}
.judge-message.analyzer-only{border-left:5px solid #2e75b6}.judge-message.judge-only{border-left:5px solid #d38b20;background:#fffaf0}.judge-message.both{border-left:5px solid #6c4bb8;background:#f8f4ff}
.agreement-matrices{display:flex;gap:18px;flex-wrap:wrap;margin-top:10px}.agreement-matrix{flex:1 1 360px;min-width:0}.agreement-matrix table{width:100%;border-collapse:separate;border-spacing:4px;table-layout:fixed}.agreement-matrix th{font-size:.72rem;color:#5d6b76;text-align:center;padding:4px}.agreement-matrix td{padding:0}.agreement-cell{width:100%;min-height:58px;border:1px solid #dce4e9;border-radius:8px;background:#fff;cursor:pointer;display:flex;flex-direction:column;align-items:center;justify-content:center;color:#17202a}.agreement-cell strong{font-size:1rem}.agreement-cell span{font-size:.72rem;color:#5d6b76}.agreement-cell.agreement{background:#e8f6ee;border-color:#b8dfc8}.agreement-cell.disagreement{background:#fff4e5;border-color:#f0d3a7}.agreement-cell:hover{filter:brightness(.97);box-shadow:0 0 0 2px #2a78d055}.agreement-cell:focus-visible{outline:2px solid #2a78d0;outline-offset:1px}
.judge-compare{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:8px}.judge-diff{border:1px solid #dfe6ec;border-radius:8px;padding:10px}.judge-diff.changed{border-color:#d38b20;background:#fffaf0}.judge-raw{max-height:420px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;background:#f6f8fa;padding:10px;border-radius:8px}.judge-actions{display:flex;gap:8px;flex-wrap:wrap}.judge-actions button,.judge-copy{font:inherit;border:1px solid #cbd5dc;border-radius:8px;padding:6px 10px;background:#fff;cursor:pointer}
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

<nav class="tabs" role="tablist" aria-label="Dashboard sections"><button type="button" role="tab" id="tab-system-health" class="tab active" aria-controls="pane-system-health" aria-selected="true">System Health</button><button type="button" role="tab" id="tab-ai-quality" class="tab" aria-controls="pane-ai-quality" aria-selected="false" tabindex="-1">AI Quality</button><button type="button" role="tab" id="tab-costs-performance" class="tab" aria-controls="pane-costs-performance" aria-selected="false" tabindex="-1">Costs & Performance</button><button type="button" role="tab" id="tab-errors-incidents" class="tab" aria-controls="pane-errors-incidents" aria-selected="false" tabindex="-1">Errors & Incidents</button></nav>
<section class="tab-pane" id="pane-system-health" role="tabpanel" aria-labelledby="tab-system-health">

<section class="panel"><h2>WAHA infrastructure</h2><p class="muted">Echo-assigned session counts are authoritative; agent-reported counts are observational. CPU / RAM come from optional agent resource telemetry; missing telemetry shows N/A. Click a worker for secondary detail.</p>
<div id="waha-summary" class="grid"></div><div id="workers"></div></section>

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
<div id="judge-budget" class="grid"></div><div class="row"><div><h3>Security Judge</h3><div id="judge-security"></div></div><div><h3>Exposure Judge</h3><div id="judge-exposure"></div></div><div><h3>Newsletter Judge</h3><div id="judge-newsletter"></div></div></div>
<h3 style="margin-top:14px">Analyzer–Judge Agreement</h3><p class="muted">Persisted analyzer decisions by judge-proposed decisions under the binary analyzer contract (2×2). Historical semantic-null analyzer decisions from the tri-state contract era are counted as false at the reporting layer only — persisted records are unchanged. Operational nulls, missing judgments, execution failures, uncertain judge verdicts without an explicit decision, and nulls that cannot be reliably classified are never counted as false; they are excluded and reported with counts and reasons under each matrix. This is analyzer–judge agreement, not ground-truth accuracy. Select any cell to inspect examples.</p><div id="judge-agreement"></div><h3 style="margin-top:14px">Verdict trends by day and version</h3><div id="judge-verdict-trends"></div><h3 style="margin-top:14px">Recent disagreements</h3><div id="judge-disagreements"></div><h3 style="margin-top:14px">Waiting For Me Judge</h3><div id="wfm-judge-status"></div><section id="judge-evaluation-browser" class="panel" hidden><div class="panel-head"><h3 id="judge-evaluation-title">Filtered evaluations</h3><button type="button" class="btn" id="judge-evaluation-close">Close</button></div><div id="judge-evaluation-list"></div><button type="button" class="more" id="judge-evaluation-more" hidden>Load more</button></section><section id="judge-investigation" class="panel" hidden><div id="judge-investigation-body"></div></section></section>

<section class="panel" id="review-sampling"><h2>Representative human review · stratified sampling</h2><p class="muted">A fixed stratified sample of the four analyzer–judge agreement strata (any-true strata at 100%, false/false at the configured policy rate) for statistically valid production quality estimation. Reviews are blind: the conversation is shown first and analyzer/judge decisions, models, and the stratum stay hidden until the initial human label is submitted. Labels and corrections are audited in guard_judge_review_events; the sampling frame (guard_review_samples) preserves inclusion probabilities and non-selected denominators. Expired samples keep their selection — expiration is a review outcome, not a reversal. Ad hoc validation elsewhere never enters this dataset.</p>
<div class="toolbar"><label class="tiny" for="review-status-filter">Status</label><select id="review-status-filter"><option value="">All statuses</option><option value="selected">Selected · unreviewed</option><option value="reviewed">Reviewed</option><option value="expired">Expired</option><option value="not_selected">Not selected</option><option value="excluded">Excluded</option></select><label class="tiny" for="review-guard-filter">Guard</label><select id="review-guard-filter"><option value="">All guards</option><option value="security">Security</option><option value="exposure">Exposure</option><option value="newsletter">Newsletter</option></select><button id="review-refresh">Refresh samples</button></div>
<div id="review-sample-stats" class="grid"></div><div id="review-sample-list"></div><button type="button" class="more" id="review-sample-more" hidden>Load more</button><section id="review-sample-detail" class="panel" hidden><div id="review-sample-detail-body"></div></section></section>
</section>
<section class="tab-pane" id="pane-costs-performance" role="tabpanel" aria-labelledby="tab-costs-performance" hidden>
<section class="panel" id="ai-center"><h2>AI Intelligence Center</h2><p class="muted">Production AI telemetry from persisted assessments, provider usage, pipeline events, and local judge records. No conversation content is loaded here.</p><div id="ai-center-kpis" class="grid"></div><div class="row"><div><h3>Daily estimated cost</h3><div id="ai-cost-trend" class="chart"></div></div><div><h3>Component cost mix</h3><div id="ai-component-mix"></div></div></div><p class="tiny" id="ai-center-notes"></p></section>

<section class="panel" id="ai-cost-panel"><h2>AI cost intelligence</h2><p class="muted">Estimated list-price exposure from versioned pricing.yaml, not provider invoices or discounted amounts. Unpriced usage remains unknown.</p>
<div id="ai-overview" class="grid"></div><div id="ai-costs"></div></section>

<section class="panel" id="ai-history"><h2>Recent AI execution history</h2><p class="muted">One row per persisted provider attempt. Raw prompts, outputs, user IDs, chat IDs, and provider error text are excluded. Decisions and judge verdicts are unavailable because no invocation-to-assessment link is persisted.</p><div class="toolbar"><select id="ai-history-component"><option value="">All components</option><option>guard_security</option><option>guard_exposure</option><option>wfm_analyzer</option><option>analysis_judge</option><option>media_audio</option><option>media_image</option><option>media_document</option><option>media_video</option><option>media_link</option><option>guard_incident_match</option><option>summary_rewriter</option><option>time_parser</option><option>other</option></select><select id="ai-history-provider"><option value="">All providers</option><option value="openai">OpenAI</option><option value="google">Google</option><option value="modal">Modal</option></select><select id="ai-history-model"><option value="">All models</option></select><select id="ai-history-status"><option value="">All statuses</option><option value="success">Success</option><option value="error">Error</option></select><input id="ai-history-failure" placeholder="Failure category" size="18"><button id="ai-history-refresh">Refresh history</button></div><div id="ai-history-table"></div><button id="ai-history-more" class="more" hidden>Load more</button><p class="tiny" id="ai-history-note"></p></section>
</section>
<section class="tab-pane" id="pane-errors-incidents" role="tabpanel" aria-labelledby="tab-errors-incidents" hidden>

<section class="panel"><h2>Recent errors and operational incidents</h2>
<div class="err-filters"><select id="err-sub"><option value="">All subsystems</option></select><select id="err-sev"><option value="">All severities</option><option value="retryable">Retryable</option><option value="terminal">Terminal</option></select><button id="err-more">Load more</button></div>
<div id="err-aggregates" class="counters"></div><div id="errors"></div></section>
</section>

<p class="tiny" style="margin-top:18px">UTC internally; times shown in your local timezone. Live sections (workers, backlogs, commands) always reflect current state regardless of the selected window.</p>
</main><script>
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&','<':'<','>':'>','"':'"',"'":'&#39;'}[c]));
const fmt=v=>v?new Date(v).toLocaleString():'—';
const ago=v=>{if(!v)return null;const s=(Date.now()-new Date(v).getTime())/1000;if(s<0)return'just now';if(s<60)return Math.round(s)+'s ago';if(s<3600)return Math.round(s/60)+'m ago';if(s<86400)return Math.round(s/3600)+'h ago';return Math.round(s/86400)+'d ago'};
const agoCell=v=>`<span title="${esc(fmt(v))}">${ago(v)||'—'}</span>`;
const num=(v,d=0)=>v===null||v===undefined?'<span class="na">N/A</span>':(typeof v==='number'?v.toLocaleString(undefined,{maximumFractionDigits:d}):esc(v));
const usd=v=>v===null||v===undefined?'<span class="na">N/A</span>':'$'+Number(v).toFixed(4);
const secs=v=>v===null||v===undefined?'<span class="na">N/A</span>':(v<10?Number(v).toFixed(1)+'s':Math.round(v)+'s');
const pill=(v,label)=>v===null||v===undefined?'<span class="pill na">N/A</span>':`<span class="pill ${esc(v)}"${label&&label!==v?` title="${esc(v)}"`:''}>${esc(label||v)}</span>`;
const cell=v=>v===null||v===undefined?'<span class="na">N/A</span>':esc(v);
let state={paused:false,users:[],errors:[],errOffset:0,sortUsers:{key:null,dir:1},expanded:new Set(),drawerUser:null,workersCache:[],wahaNotes:{},userNotes:'',judgeSnapshot:null,aiHistory:[],aiHistoryCursor:null,judgeEvaluationFilters:null,judgeEvaluationCursor:null};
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
const HEALTH_LABELS={connected_processing:'Monitoring',worker_unavailable:'Worker down',disconnected:'Disconnected',awaiting_pairing:'Awaiting pairing',provisioning:'Onboarding',processing_failures:'Delivery failures',ingestion_backlog:'Backlog',status_stale:'Stale status',unknown:'Unknown'};
const STATUS_LABELS={connected:'Connected',pairing_required:'Pairing required',provisioning:'Provisioning',disconnected:'Disconnected',blocked:'Blocked',suspended:'Suspended',degraded:'Degraded',init:'Init'};
const ISSUE_LABELS={worker_stale:'Worker unavailable',worker_degraded:'Worker degraded',session_count_mismatch:'Session count mismatch',capacity_exhausted:'Capacity exhausted',disk_utilization:'Disk utilization',awaiting_account_identity:'Account identity missing',awaiting_account_verification:'Awaiting verification',inbox_retries_exhausted:'Inbox retries exhausted',inbox_backlog_aging:'Inbox backlog aging',expired_leases:'Expired leases',agent_backlog:'Agent delivery backlog',media_backlog_url_expiry:'Media URLs expiring',analysis_overdue:'Analysis overdue',analysis_backlog_growing:'Analysis backlog growing',analyzer_failures:'Analyzer failures',notification_failure:'Notification failed',notification_overdue:'Notification overdue',section_unavailable:'Section unavailable',users_awaiting_pairing:'Users awaiting pairing'};
const ATTENTION=new Set(['worker_unavailable','processing_failures','disconnected','status_stale','ingestion_backlog','awaiting_pairing','provisioning']);
const RANK={worker_unavailable:0,processing_failures:1,disconnected:2,status_stale:3,ingestion_backlog:4,awaiting_pairing:5,provisioning:6,connected_processing:8,unknown:9};

async function loadSnapshot(){
  const q=new URLSearchParams({period:$('period').value,provider:$('provider').value});
  if($('worker').value)q.set('worker_id',$('worker').value);
  if($('user').value.trim())q.set('user_id',$('user').value.trim());
  const r=await fetch('/api/debug/guard/admin?'+q);
  if(!r.ok){$('sub').textContent=r.status===401?'Admin access denied':'Snapshot failed ('+r.status+')';return}
  const d=await r.json();render(d);
}
function judgeFilterParams(){
  const q=new URLSearchParams({period:$('judge-period').value});
  if($('judge-guard-filter').value)q.set('guard_type',$('judge-guard-filter').value);
  if($('judge-verdict-filter').value)q.set('verdict',$('judge-verdict-filter').value);
  if($('judge-category-filter').value)q.set('failure_category',$('judge-category-filter').value);
  return q;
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
async function loadJudgeAgreement(){
  const response=await fetch('/api/debug/guard/admin/judge-agreement?'+judgeFilterParams());
  if(!response.ok){$('judge-agreement').innerHTML=unavailable('Analyzer–Judge Agreement');return}
  renderJudgeAgreement(await response.json());
}
function renderJudgeAgreement(data){
  const selected=$('judge-guard-filter').value;
  const guards=['security','exposure','newsletter'].filter(name=>!selected||name===selected);
  const decisions=['true','false'];
  $('judge-agreement').innerHTML=`<div class="agreement-matrices">${guards.map(guard=>{
    const matrix=data.matrices?.[guard]||{total:0,population:0,cells:[]};
    const counts=new Map((matrix.cells||[]).map(cell=>[cell.analyzer_decision+'|'+cell.judge_decision,cell]));
    const body=decisions.map(analyzer=>`<tr><th scope="row">${analyzer}</th>${decisions.map(judge=>{
      const cell=counts.get(analyzer+'|'+judge)||{count:0,percent:null};
      const percent=cell.percent===null||cell.percent===undefined?'—':Number(cell.percent).toFixed(1)+'%';
      const agreement=analyzer===judge;
      const sampled=cell.sample_selected===undefined?null:num(cell.sample_selected);
      const reviewed=cell.sample_reviewed===undefined?null:num(cell.sample_reviewed);
      const sampleLine=sampled===null?'':`<span>sample: ${sampled} selected · ${reviewed} reviewed</span>`;
      return `<td><button type="button" class="agreement-cell ${agreement?'agreement':'disagreement'}" data-agreement-cell data-guard-type="${guard}" data-analyzer-decision="${analyzer}" data-judge-decision="${judge}" aria-label="${esc(guard)}: analyzer ${analyzer}, judge ${judge}, ${num(cell.count)} evaluations, ${percent}"><strong>${num(cell.count)}</strong><span>${percent}</span>${sampleLine}</button></td>`;
    }).join('')}</tr>`).join('');
    const coverage=matrix.population>0?((100*matrix.total)/matrix.population).toFixed(1)+'%':'—';
    const excluded=(matrix.excluded||[]).map(entry=>{
      const chips=Object.entries(entry.analyzer_decisions||{}).map(([decision,count])=>`<button type="button" class="judge-category" data-exclusion-drill data-guard-type="${guard}" data-exclusion-reason="${esc(entry.reason)}" data-analyzer-decision="${esc(decision)}">${num(count)} analyzer=${esc(decision)}</button>`).join('');
      return `<button type="button" class="judge-category" data-exclusion-drill data-guard-type="${guard}" data-exclusion-reason="${esc(entry.reason)}"><b>${num(entry.count)}</b> ${esc(entry.reason)}</button>${chips?'<span class="tiny">'+chips+'</span>':''}`;
    }).join(' ')||'none';
    return `<div class="agreement-matrix"><h3>${guard==='security'?'Security':guard==='newsletter'?'Newsletter':'Exposure'} · ${num(matrix.total)} paired binary evaluations · population: ${num(matrix.population)} latest judge evaluations · paired coverage: ${coverage}</h3><p class="tiny">Historical semantic-null decisions counted as false (reporting layer only): ${num(matrix.reconciled_semantic_null||0)}</p><p class="tiny">Excluded, never counted as false (select a reason or analyzer decision to inspect): ${excluded}</p><p class="tiny">Sampling coverage: ${num(matrix.sample_missing)} population evaluations not yet processed by the sampling sweep${matrix.sample_missing?' — selected/reviewed counts below are incomplete':''}</p><table><thead><tr><th scope="col">Analyzer ↓ / Judge →</th>${decisions.map(value=>`<th scope="col">${value}</th>`).join('')}</tr></thead><tbody>${body}</tbody></table></div>`;
  }).join('')}</div>`;
}

async function loadJudgeEvaluations(filters,append=false){
  if(!append){state.judgeEvaluationFilters=filters;state.judgeEvaluationCursor=null;$('judge-investigation').hidden=true;$('judge-investigation-body').innerHTML=''}
  const active=state.judgeEvaluationFilters||{},q=new URLSearchParams({period:$('judge-period').value,limit:50});
  for(const [key,value] of Object.entries(active))if(value!==undefined&&value!==null&&value!=='')q.set(key,value);
  if(append&&state.judgeEvaluationCursor){q.set('before_created_at',state.judgeEvaluationCursor.created_at);q.set('before_id',state.judgeEvaluationCursor.id)}
  $('judge-evaluation-browser').hidden=false;$('judge-investigation').hidden=true;
  const response=await fetch('/api/debug/guard/admin/judge-evaluations?'+q);
  if(!response.ok){$('judge-evaluation-list').innerHTML=unavailable('filtered judge evaluations');$('judge-evaluation-more').hidden=true;return}
  const data=await response.json();
  state.judgeEvaluationItems=append?(state.judgeEvaluationItems||[]).concat(data.items||[]):(data.items||[]);
  state.judgeEvaluationCursor=data.next_cursor;
  renderJudgeEvaluationList(data);
  $('judge-evaluation-browser').scrollIntoView({behavior:'smooth',block:'nearest'});
}
function renderJudgeEvaluationList(data){
  const filters=state.judgeEvaluationFilters||{};
  const decisionFilter=filters.analyzer_decision!==undefined||filters.judge_decision!==undefined;
  $('judge-evaluation-title').textContent=`${filters.guard_type||'Guard'} evaluations${decisionFilter?` · Analyzer ${filters.analyzer_decision} / Judge ${filters.judge_decision}`:''}${filters.exclusion_reason?` · excluded: ${filters.exclusion_reason}`:''}${filters.verdict?' · '+filters.verdict:''}${filters.failure_category?' · '+filters.failure_category:''}${filters.potential_category?' · '+filters.potential_category:''}`;
  const rows=state.judgeEvaluationItems||[];
  $('judge-evaluation-list').innerHTML=rows.length?table(['Timestamp','Guard','Assessment','Analyzer decision','Judge decision','Judge verdict','Failure categories','Exclusion','Analyzer / judge model','Status'],rows.map(x=>`<tr class="clickable" data-judge-evaluation-id="${esc(x.evaluation_id)}"><td>${fmt(x.created_at)}</td><td>${esc(x.guard_type)}</td><td class="mono">${esc(x.assessment_id)}</td><td>${esc(x.analyzer_decision??'N/A')}${x.analyzer_null_kind==='semantic'?' <span class="tiny">(semantic null → false)</span>':''}</td><td>${esc(x.judge_decision??'N/A')}</td><td>${pill(x.verdict)}</td><td>${(x.failure_categories||[]).map(esc).join(', ')||'—'}</td><td>${x.exclusion_reason?esc(x.exclusion_reason):'—'}</td><td class="mono">${esc(x.analyzer_model||'N/A')} / ${esc(x.judge_model||'N/A')}</td><td>${pill(x.status)}</td></tr>`),{tall:true}):'<p class="empty">No persisted judge evaluations match these filters.</p>';
  $('judge-evaluation-more').hidden=!state.judgeEvaluationCursor;
}
async function openJudgeInvestigation(evaluationId){
  const panel=$('judge-investigation');panel.hidden=false;$('judge-investigation-body').innerHTML='<p class="empty">Loading persisted evaluation snapshot…</p>';
  const response=await fetch('/api/debug/guard/admin/judge-evaluations/'+encodeURIComponent(evaluationId));
  if(response.status===404){$('judge-investigation-body').innerHTML='<p class="empty">Snapshot unavailable: it expired or was deleted under the configured retention policy.</p>';panel.scrollIntoView({behavior:'smooth',block:'start'});return}
  if(!response.ok){$('judge-investigation-body').innerHTML=unavailable('authorized judge investigation');return}
  renderJudgeInvestigation(await response.json());panel.scrollIntoView({behavior:'smooth',block:'start'});
}
function renderJudgeInvestigation(d){
  const analyzer=d.analyzer_output||{},judge=d.judge_result||{},correction=judge.expected_correction||{};
  let input={};try{input=JSON.parse(d.serialized_input)}catch{}
  const actual=d.guard_type==='exposure'?analyzer.significant_exposure:analyzer.parent_should_know;
  const expected=correction.decision;
  const deferral=correction.operational_deferral?`<div class="tiny">Operational deferral claimed: ${esc(correction.operational_deferral)}</div>`:'';
  const value=v=>v===undefined?'Unavailable':v===null?'null':String(v);
  const diff=(label,a,e)=>`<div class="judge-diff ${e!==undefined&&JSON.stringify(a)!==JSON.stringify(e)?'changed':''}"><b>${esc(label)}</b><div>Analyzer: ${esc(value(a))}</div><div>Judge-proposed: ${esc(value(e))}</div></div>`;
  const analyzerIds=new Set(analyzer.evidence_message_ids||[]);
  const judgeIds=new Set([...(judge.evidence_message_ids||[]),...(correction.evidence_message_ids||[])]);
  const messages=Array.isArray(input.messages)?input.messages:[];
  const kind=id=>analyzerIds.has(id)&&judgeIds.has(id)?'both':analyzerIds.has(id)?'analyzer-only':judgeIds.has(id)?'judge-only':'';
  const context=messages.length?messages.map(m=>{const evidence=kind(m.id),label=evidence==='both'?'Analyzer + judge evidence':evidence==='analyzer-only'?'Analyzer evidence':evidence==='judge-only'?'Judge evidence — missed by analyzer':'Context';return `<div class="judge-message ${evidence}"><b>${esc(label)} · ${esc(m.id||'No message ID')}</b><div>${esc(m.sender||'Unknown sender')}${m.timestamp?` · ${esc(m.timestamp)}`:''}</div><div>${esc(m.text??JSON.stringify(m))}</div>${m.enrichment_status?`<div class="tiny">Media status: ${esc(m.enrichment_status)}</div>`:''}</div>`}).join(''):'<p class="empty">No message array in the persisted snapshot. See the exact raw input below.</p>';
  const contextMetadata={context:input.context,monitored_child:input.monitored_child,chat:input.chat,window:input.window,unresolved_prior_concern:input.unresolved_prior_concern};
  const json=v=>JSON.stringify(v,null,2);
  const evidence=(label,ids)=>`<div><b>${esc(label)}</b><div>${(ids||[]).map(id=>`<span class="pill unknown">${esc(id)}</span>`).join(' ')||'None recorded'}</div></div>`;
  const humanReviews=d.human_reviews||[];
  const humanControls=[['analyzer_correct','Analyzer correct'],['judge_correct','Judge correct'],['both_incorrect','Both incorrect'],['insufficient_information','Insufficient information']].map(([value,label])=>`<button type="button" data-human-verdict="${value}" data-evaluation-id="${esc(d.evaluation_id)}">${label}</button>`).join('');
  const raw=[['judge-raw-input','Exact analyzer input',d.serialized_input],['judge-raw-analyzer-output','Persisted analyzer output JSON',json(analyzer)],['judge-raw-judge-output','Persisted judge output JSON',json(judge)],['judge-raw-policy','Production analyzer policy',d.analyzer_policy],['judge-raw-metadata','Model, prompt, context hash and execution metadata',json({analyzer_model:d.analyzer_model,analyzer_prompt_version:d.analyzer_prompt_version,analyzer_version:d.analyzer_version,judge_model:d.judge_model,judge_provider:d.judge_provider,judge_prompt_version:d.judge_prompt_version,configured_judge_model:d.configured_judge_model,configured_judge_provider:d.configured_judge_provider,context_hash:d.context_hash,status:d.status,attempt_count:d.attempt_count,queue_attempt_count:d.queue_attempt_count,created_at:d.created_at,updated_at:d.updated_at,latency_ms:d.latency_ms,prompt_tokens:d.prompt_tokens,completion_tokens:d.completion_tokens,total_tokens:d.total_tokens,estimated_cost_usd:d.estimated_cost_usd,price_version:d.price_version})]];
  $('judge-investigation-body').innerHTML=`<div class="panel-head"><div><h3>${esc(d.guard_type)} investigation · ${esc(d.assessment_id)}</h3><p class="muted">The judge’s expected correction is a proposal, not confirmed ground truth.</p></div><button type="button" data-close-judge-investigation>Close</button></div><h4>Actual analyzer output vs. judge-proposed correction</h4><div class="judge-compare">${diff('Decision',actual,expected)}${deferral}${d.guard_type==='security'?diff('Child role',analyzer.child_role,correction.child_role):d.guard_type==='exposure'?diff('Exposure category',analyzer.category,correction.category):''}<div class="judge-diff"><b>Original analyzer reasoning</b><div>${esc(analyzer.reason||'Unavailable')}</div></div><div class="judge-diff"><b>Judge verdict and explanation</b><div>${esc(judge.verdict||'Unavailable')}</div><div>${esc(judge.explanation||'Unavailable')}</div></div></div><div class="judge-compare">${evidence('Analyzer evidence',analyzer.evidence_message_ids)}${evidence('Judge evidence',judge.evidence_message_ids)}${evidence('Judge-proposed correction evidence',correction.evidence_message_ids)}${evidence('Failure categories',judge.failure_categories)}</div><h4>Exact persisted conversation context</h4><p class="tiny">Rendered only from the stored serialized input, never reconstructed from live messages. Window ${esc(input.window?.start||'N/A')} → ${esc(input.window?.end||'N/A')} · conversation type ${esc(input.chat?.type||input.context?.chat_type||'N/A')} · child ${esc(input.monitored_child?.name||input.context?.monitored_child||'not included')}</p><pre class="judge-raw">${esc(json(contextMetadata))}</pre><p class="tiny">Evidence markers: blue = analyzer, amber = judge evidence missed by analyzer, purple = both.</p>${context}<h4>Human validation</h4><div class="judge-actions">${humanControls}</div><div id="judge-human-review-status"></div>${humanReviews.length?table(['Recorded at','Reviewer ID','Human verdict'],humanReviews.map(r=>`<tr><td>${fmt(r.created_at)}</td><td class="mono">${esc(r.reviewer_user_id)}</td><td>${esc(r.human_verdict)}</td></tr>`)):'<p class="tiny">No human validation recorded.</p>'}<h4>Raw inspection</h4>${raw.map(([id,title,content])=>`<details><summary>${esc(title)} <button class="judge-copy" type="button" data-copy-target="${id}">Copy</button></summary><pre class="judge-raw" id="${id}">${esc(content||'Unavailable')}</pre></details>`).join('')}<p>${d.langsmith_url?`<a href="${esc(d.langsmith_url)}" target="_blank" rel="noopener noreferrer">Open LangSmith trace</a>`:'LangSmith trace unavailable; local snapshot is complete.'}</p>`;
}
async function submitHumanJudgeReview(evaluationId,verdict){
  const response=await fetch('/api/debug/guard/admin/judge-evaluations/'+encodeURIComponent(evaluationId)+'/review',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({verdict})});
  if(!response.ok){$('judge-human-review-status').textContent=response.status===404?'Snapshot unavailable for review.':'Review could not be saved.';return}
  await openJudgeInvestigation(evaluationId);
  $('judge-human-review-status').textContent='Human review saved separately from the model verdict.';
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
    stat('Reviewed',stats.reviewed,`true ${num(stats.reviewed_true)} · false ${num(stats.reviewed_false)} · insufficient ${num(stats.reviewed_insufficient_information)}`),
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
  renderReviewSampleDetail(await response.json());
  panel.scrollIntoView({behavior:'smooth',block:'start'});
}
function reviewConversation(d){
  let input={};try{input=JSON.parse(d.serialized_input)}catch{}
  const messages=Array.isArray(input.messages)?input.messages:[];
  return messages.length?messages.map(m=>`<div class="judge-message"><b>Context · ${esc(m.id||'No message ID')}</b><div>${esc(m.sender||'Unknown sender')}${m.timestamp?` · ${esc(m.timestamp)}`:''}</div><div>${esc(m.text??JSON.stringify(m))}</div>${m.enrichment_status?`<div class="tiny">Media status: ${esc(m.enrichment_status)}</div>`:''}</div>`).join(''):'<p class="empty">No message array in the persisted snapshot.</p>';
}
function renderReviewSampleDetail(d){
  const question=d.guard_type==='security'?'Should the parent know about this conversation?':d.guard_type==='newsletter'?'Did this channel publish content a parent should know about?':'Was there significant exposure in this conversation?';
  if(d.status==='expired'){
    $('review-sample-detail-body').innerHTML=`<div class="panel-head"><div><h3>Representative review · expired</h3><p class="muted">The evaluation snapshot expired or was deleted under the retention policy before review. The selection itself is preserved — expiration is a review outcome, not a reversal.</p></div><button type="button" data-close-review-sample>Close</button></div>`;
    return;
  }
  if(d.status==='selected'){
    $('review-sample-detail-body').innerHTML=`<div class="panel-head"><div><h3>Blind representative review</h3><p class="muted">${esc(question)} Analyzer and judge decisions, models, and the stratum stay hidden until the initial label is submitted.</p></div><button type="button" data-close-review-sample>Close</button></div><h4>Conversation (evaluation created ${esc(fmt(d.evaluation_created_at))})</h4><p class="tiny">Rendered only from the stored serialized input; this access is audited.</p>${reviewConversation(d)}<h4>Human label</h4><div class="judge-actions" id="review-label-controls">${[['true','True'],['false','False'],['insufficient_information','Insufficient information']].map(([value,label])=>`<button type="button" data-review-label="${value}" data-review-sample-id="${esc(d.sample_id)}">${label}</button>`).join('')}</div><div id="review-label-status"></div>`;
    return;
  }
  const history=(d.label_history||[]);
  $('review-sample-detail-body').innerHTML=`<div class="panel-head"><div><h3>Representative review · labeled</h3><p class="muted">Decisions revealed after the initial label. PostgreSQL remains authoritative for corrected labels; the latest label is used for estimation.</p></div><button type="button" data-close-review-sample>Close</button></div><div class="judge-compare"><div class="judge-diff"><b>Analyzer decision</b><div>${esc(d.analyzer_decision??'N/A')}</div></div><div class="judge-diff"><b>Judge decision</b><div>${esc(d.judge_decision??'N/A')}</div></div><div class="judge-diff"><b>Inclusion probability</b><div>${d.inclusion_probability===null||d.inclusion_probability===undefined?'—':d.inclusion_probability} (${esc(d.sampling_policy_version||'N/A')})</div></div></div><div class="judge-compare"><div class="judge-diff"><b>Current human label</b><div>${esc(d.human_label??'N/A')}</div></div><div class="judge-diff"><b>Models</b><div class="mono">${esc(d.analyzer_model||'N/A')} / ${esc(d.judge_model||'N/A')}</div></div><div class="judge-diff"><b>Sampling policy</b><div>${esc(d.sampling_policy_version||'N/A')}</div></div></div>${history.length?table(['Reviewed at','Reviewer ID','Label'],history.map(r=>`<tr><td>${fmt(r.reviewed_at)}</td><td class="mono">${esc(r.reviewer_user_id)}</td><td>${esc(r.human_label)}</td></tr>`)):'<p class="tiny">No label history.</p>'}<h4>Conversation (evaluation created ${esc(fmt(d.evaluation_created_at))})</h4>${d.serialized_input?reviewConversation(d):'<p class="empty">Evaluation snapshot expired; the conversation is no longer available.</p>'}<h4>Correct label</h4><div class="judge-actions">${[['true','True'],['false','False'],['insufficient_information','Insufficient information']].map(([value,label])=>`<button type="button" data-review-label="${value}" data-review-sample-id="${esc(d.sample_id)}">${label}</button>`).join('')}</div><div id="review-label-status"></div><p class="tiny">Full investigation: <button type="button" class="btn" data-open-evaluation="${esc(d.evaluation_id)}">open judge investigation</button></p>`;
}
async function submitReviewLabel(sampleId,label){
  const status=$('review-label-status');if(status)status.textContent='';
  const response=await fetch('/api/debug/guard/admin/review-samples/'+encodeURIComponent(sampleId)+'/label',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({label})});
  if(!response.ok){if(status)status.textContent=response.status===404?'Sample unavailable for review.':'Label could not be saved.';return}
  renderReviewSampleDetail(await response.json());
  await loadReviewSamples();
  if(status)status.textContent='Label saved. Corrections append to the audit trail; the latest label is used for estimation.';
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
  renderIssues(h,s.overview||{});
  renderWaha(s.waha_infrastructure||{});
  renderUsers(s.users||{});
  renderProviders(s.providers||{});
  renderIngestion(s.ingestion||{});
  renderMedia(s.media||{});
  renderGuard(s.guard_analysis||{},d.ai_runtime_config||{},s.notifications||{});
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
function renderIssues(h,o){
  const rows=(h.issues||[]).map(i=>{
    const label=ISSUE_LABELS[i.category]||i.category;
    const click=i.user_id?`data-user="${esc(i.user_id)}"`:i.worker_id?`data-worker="${esc(i.worker_id)}"`:'';
    return `<div class="issue clickable ${esc(i.severity)}" ${click} title="subsystem: ${esc(i.subsystem)}"><span>${pill(i.severity,i.severity.toUpperCase())}</span><b>${esc(label)}</b><span class="imsg">${esc(i.message)}</span>${i.user_id?`<span class="scope">${esc(String(i.user_id).slice(0,8))}…</span>`:i.worker_id?`<span class="scope">${esc(i.worker_id)}</span>`:''}</div>`;
  });
  const pairing=o.pairing_required_users||0;
  if(pairing>0)rows.push(`<div class="issue clickable warning" id="pairing-issue"><span>${pill('warning','WARNING')}</span><b>${esc(ISSUE_LABELS.users_awaiting_pairing)}</b><span class="imsg">${num(pairing)} user(s) need device pairing before monitoring can start.</span><span class="scope">${num(pairing)} users</span></div>`);
  (h.unavailable_sections||[]).forEach(name=>rows.push(`<div class="issue info"><span>${pill('unknown','UNKNOWN')}</span><b>${esc(ISSUE_LABELS.section_unavailable)}</b><span class="imsg">Section "${esc(name)}" could not be loaded — its metrics are not reflected here.</span></div>`));
  const total=(h.issues||[]).length+(pairing>0?1:0)+(h.unavailable_sections||[]).length;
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
function renderWaha(w){
  if(!w.available){$('waha-summary').innerHTML='';$('workers').innerHTML=unavailable('WAHA infrastructure');state.workersCache=[];state.wahaNotes={};return}
  const s=w.worker_summary||{};
  state.workersCache=w.workers||[];state.wahaNotes=w.notes||{};
  $('waha-summary').innerHTML=[['Registered',s.registered],['Starting',s.starting],['Degraded',s.degraded,'warn'],['Stale',s.stale,'bad'],['Mgmt capable',s.management_capable],['Eligible capacity',s.eligible_capacity],['Assigned (eligible)',s.assigned_sessions]]
    .map(([l,v,c])=>`<div class="card ${v>0&&c==='bad'?'bad':v>0&&c==='warn'?'warn':c==='good'?'good':''}"><span>${esc(l)}</span><strong>${num(v)}</strong></div>`).join('');
  const workers=w.workers||[];
  const sel=$('worker');const cur=sel.value;
  const ids=['',...workers.map(x=>x.worker_id)];
  if(sel.options.length!==ids.length||[...sel.options].every((o,i)=>o.value!==ids[i])){sel.innerHTML=ids.map(i=>`<option value="${esc(i)}">${i===''?'All workers':esc(i)}</option>`).join('');sel.value=cur}
  renderWorkersTable(workers,state.wahaNotes);
}
function renderWorkersTable(workers,notes){
  const rows=workers.map(x=>{
    const main=`<tr class="clickable" data-wid="${esc(x.worker_id)}"><td class="mono">${state.expanded.has(x.worker_id)?'▾':'▸'} ${esc(x.worker_id)}</td><td>${cell(x.region)}</td><td>${pill(x.derived_availability)}${x.reported_health&&x.reported_health!==x.derived_availability?` <span class="tiny" title="agent-reported health: ${esc(x.reported_health)}">(agent: ${esc(x.reported_health)})</span>`:''}</td><td class="num">${pctCell(vmCpu(x))}</td><td class="num">${pctCell(vmRam(x))}</td><td>${hbCell(x)}</td><td class="mono">${cell(x.agent_version)}</td><td>${sessionsCell(x)}</td><td class="num">${num(x.reported_active_sessions)}</td><td class="num ${x.session_count_mismatch>0?'warn-text':''}">${num(x.session_count_mismatch)}</td><td class="num">${num(x.reported_pending_backlog)}</td><td class="num">${num(x.pending_commands)}</td><td class="num ${x.failed_commands>0?'bad-text':''}">${num(x.failed_commands)}</td></tr>`;
    return state.expanded.has(x.worker_id)?main+workerExpandRow(x):main;
  });
  $('workers').innerHTML=table(['Worker','Region','Health','CPU','RAM','Heartbeat','Agent','Sessions','Reported','Mismatch','Backlog','Pending cmds','Failed cmds'],rows)
    +`<p class="tiny">Sessions: Echo-assigned / maximum. ${esc(notes.assigned_vs_reported||'')} ${esc(notes.resources||'')}</p>`;
}
function workerExpandRow(x){
  const r=x.resources||{};
  const disk=r.disk_total_bytes?Math.round(100*(r.disk_used_bytes||0)/r.disk_total_bytes):null;
  const kv=(l,v)=>`<div class="kv"><span>${esc(l)}</span><b>${v}</b></div>`;
  return `<tr class="xrow"><td colspan="13"><div class="row"><div>
  ${kv('Management protocol',num(x.management_protocol)+(x.management_capable?' (capable)':' (not capable)'))}
  ${kv('First registered',fmt(x.first_registered_at))}
  ${kv('Agent-reported health',pill(x.reported_health))}
  ${kv('Claimed commands',num(x.claimed_commands))}
  ${kv('Completed commands',num(x.completed_commands))}
  ${kv('Expired command leases',num(x.expired_command_leases))}
  ${kv('Oldest outstanding command',fmt(x.oldest_outstanding_command_at))}
  ${kv('Sessions with pending effects',num(x.sessions_with_pending_effects))}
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
  const rows=sortedUsers().map(x=>`<tr class="clickable" data-uid="${esc(x.user_id)}"><td class="user-cell"><b dir="auto">${esc(x.display_name)}</b><span class="uid mono">${esc(x.user_id).slice(0,8)}…</span></td><td>${pill(x.provider)}</td><td class="mono tiny">${x.worker_id?esc(x.worker_id)+(x.worker_available===false?' ⚠':''):'—'}</td><td>${pill(x.persisted_status,STATUS_LABELS[x.persisted_status])}</td><td>${pill(x.monitoring_health,HEALTH_LABELS[x.monitoring_health])}</td><td class="tiny reason">${esc(x.monitoring_health_reason||'')}</td><td class="num" title="messages in selected window">${num(x.messages_period)}</td><td>${agoCell(x.last_whatsapp_at)}</td><td>${agoCell(x.last_ingested_at)}</td></tr>`);
  $('users').innerHTML=table(['User','Provider','Worker','Status','Monitoring health','Reason','Msgs','Last WhatsApp','Last ingest'],rows,{sortKeys:['display_name','provider','worker_id','persisted_status','monitoring_health','monitoring_health_reason','messages_period','last_whatsapp_at','last_ingested_at'],tall:true})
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
  ${row?`<div style="margin-top:8px">${stat('Status age',secs(row.status_age_seconds))}${stat('Messages (window)',num(row.messages_period))}${stat('Incoming',num(row.incoming_period))}${stat('Phone-sent',num(row.phone_sent_period))}${stat('Group',num(row.group_messages_period))}${stat('Inbox pending',num(row.inbox_pending))}${stat('Retryable',num(row.inbox_failed_retryable))}${stat('Exhausted',num(row.inbox_failed_exhausted))}${stat('Oldest pending',ago(row.oldest_pending_at)||'—')}${stat('Media disc/failed',num(row.media_discovered_period)+'/'+num(row.media_failed_period))}${stat('Last security',fmt(row.last_security_analysis_at))}${stat('Last exposure',fmt(row.last_exposure_analysis_at))}${stat('Scheduled (overdue)',num(row.scheduled_analyses)+' ('+num(row.overdue_analyses)+')')}${stat('Alerts (window)',num(row.alerts_period))}${stat('Notifications sent',num(row.notifications_sent_period))}${stat('Activity',esc(row.message_activity)+(row.inactive_hours!=null?' ('+Math.round(row.inactive_hours)+'h)':''))}</div>`:''}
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
  const cards=[card('security','Security Guard',build(sec.committed,secCalls,secEvents,[['parent_should_know=true',sec.parent_should_know_true],['parent_should_know=false',sec.parent_should_know_false],['parent_should_know=null',sec.parent_should_know_null]],g.security_versions||[],securityExtra)),card('exposure','Exposure Guard',build(exp.committed,expCalls,expEvents,[['significant_exposure=true',exp.significant_true],['significant_exposure=false',exp.significant_false],['significant_exposure=null',exp.significant_null]],g.exposure_versions||[],exposureExtra)),card('newsletter','Newsletter Guard',build(nws.committed,nwsCalls,{skipped:null,empty:null,context:null},[['parent_should_know=true',nws.parent_should_know_true],['parent_should_know=false',nws.parent_should_know_false],['parent_should_know=null',nws.parent_should_know_null]],g.newsletter_versions||[],newsletterExtra)),card('wfm','Waiting For Me',build(wfm.committed,wfmCalls,{skipped:null,empty:null,context:null},[['waiting_for_me',wfm.waiting_for_me],['not_waiting_for_me',wfm.not_waiting_for_me],['uncertain',wfm.uncertain]],g.wfm_versions||[],wfmExtra))];
  $('guard').innerHTML=`<div class="row">${cards.join('')}</div><h3>Decision mix by day and version</h3>${table(['Day','Analyzer','Native decision','Model','Prompt version','Analyzer version','Assessments'],(g.decision_trends||[]).map(x=>`<tr><td>${new Date(x.day).toLocaleDateString()}</td><td>${esc(x.analyzer)}</td><td>${esc(x.decision)}</td><td class="mono">${esc(x.model||'N/A')}</td><td class="mono">${esc(x.prompt_version||'N/A')}</td><td class="mono">${esc(x.analyzer_version||'N/A')}</td><td class="num">${num(x.count)}</td></tr>`))}<h3>Current Guard scheduling backlog</h3>${table(['Scheduled','Overdue','Significantly overdue','Oldest due','Oldest pending since'],[`<tr><td class="num">${num(sch.scheduled)}</td><td class="num">${num(sch.overdue)}</td><td class="num">${num(sch.significantly_overdue)}</td><td>${fmt(sch.oldest_due_at)}</td><td>${fmt(sch.oldest_pending_since)}</td></tr>`])}<p class="tiny">Decision mix is descriptive and is not evidence of quality regression. ${esc(g.notes||'')}</p>`;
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
  const cards=[['Provider invocations',o.calls],['Successful',o.successful_calls],['Failed',o.failed_calls],['Success rate',success===null?null:num(success,2)+'%'],['Input tokens',o.prompt_tokens],['Output tokens',o.completion_tokens],['Cached input tokens',o.cached_tokens],['Reasoning tokens',o.reasoning_tokens],['Active models',(a.by_model||[]).length],['Unknown-cost invocations',o.unknown_cost_calls],['Estimated cost',usd(o.total_cost_usd)],['Cost / invocation',usd(a.cost_per_execution_usd)],['Latency avg / p95',o.latency_avg_ms==null?null:num(o.latency_avg_ms,0)+' / '+num(o.latency_p95_ms,0)+' ms'],['Monitored users (current)',a.monitored_users],['Cost / currently monitored user',usd(a.cost_per_monitored_user_usd)],['Active users with AI usage',a.active_ai_users],['Cost / active AI-attributed user',usd(a.cost_per_active_ai_user_usd)],['Monthly run rate (7d sample; >=3 active days)',usd(a.monthly_run_rate_usd)],['Token cache hit rate',cmTokenHit],['Request cache hit rate',cmReqHit],['Cache telemetry coverage',cmCov],['Est. cache savings',cmNoCache?usd(cmSave):null],['Est. savings %',cmSavePct]];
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
  const agreementCell=e.target.closest('[data-agreement-cell]');
  if(agreementCell){
    loadJudgeEvaluations({guard_type:agreementCell.dataset.guardType,analyzer_decision:agreementCell.dataset.analyzerDecision,judge_decision:agreementCell.dataset.judgeDecision,verdict:$('judge-verdict-filter').value,failure_category:$('judge-category-filter').value});return
  }
  const exclusionDrill=e.target.closest('[data-exclusion-drill]');
  if(exclusionDrill){
    const filters={guard_type:exclusionDrill.dataset.guardType,exclusion_reason:exclusionDrill.dataset.exclusionReason,verdict:$('judge-verdict-filter').value,failure_category:$('judge-category-filter').value};
    if(exclusionDrill.dataset.analyzerDecision)filters.analyzer_decision=exclusionDrill.dataset.analyzerDecision;
    loadJudgeEvaluations(filters);return
  }
  const judgeFilter=e.target.closest('[data-judge-filter]');
  if(judgeFilter){loadJudgeEvaluations(JSON.parse(decodeURIComponent(judgeFilter.dataset.judgeFilter)));return}
  const moreEvaluations=e.target.closest('#judge-evaluation-more');
  if(moreEvaluations){loadJudgeEvaluations(state.judgeEvaluationFilters||{},true);return}
  const closeEvaluations=e.target.closest('#judge-evaluation-close');
  if(closeEvaluations){$('judge-evaluation-browser').hidden=true;return}
  const closeInvestigation=e.target.closest('[data-close-judge-investigation]');
  if(closeInvestigation){$('judge-investigation').hidden=true;$('judge-investigation-body').innerHTML='';return}
  const evaluation=e.target.closest('[data-judge-evaluation-id]');
  if(evaluation){openJudgeInvestigation(evaluation.dataset.judgeEvaluationId);return}
  const humanVerdict=e.target.closest('[data-human-verdict]');
  if(humanVerdict){submitHumanJudgeReview(humanVerdict.dataset.evaluationId,humanVerdict.dataset.humanVerdict);return}
  const reviewLabel=e.target.closest('[data-review-label]');
  if(reviewLabel){submitReviewLabel(reviewLabel.dataset.reviewSampleId,reviewLabel.dataset.reviewLabel);return}
  const closeReview=e.target.closest('[data-close-review-sample]');
  if(closeReview){closeReviewSample();return}
  const openEvaluation=e.target.closest('[data-open-evaluation]');
  if(openEvaluation){$('judge-evaluation-browser').hidden=false;openJudgeInvestigation(openEvaluation.dataset.openEvaluation);return}
  const reviewRow=e.target.closest('[data-review-sample-id]:not([data-review-label])');
  if(reviewRow&&!e.target.closest('button')){openReviewSample(reviewRow.dataset.reviewSampleId);return}
  const copy=e.target.closest('[data-copy-target]');
  if(copy){const source=$(copy.dataset.copyTarget);if(source&&navigator.clipboard)navigator.clipboard.writeText(source.textContent).then(()=>{copy.textContent='Copied'}).catch(()=>{copy.textContent='Copy unavailable'});return}
  const th=e.target.closest('#users th[data-k]');
  if(th){const key=th.dataset.k;state.sortUsers={key,dir:state.sortUsers.key===key?-state.sortUsers.dir:1};renderUsers({available:true,users:state.users,notes:''});return}
  const issue=e.target.closest('.issue[data-user],.issue[data-worker],#pairing-issue');
  if(issue){
    if(issue.dataset.user){openDrawer(issue.dataset.user);return}
    if(issue.dataset.worker){activateTab('pane-system-health');toggleWorker(issue.dataset.worker);$('workers').closest('.panel').scrollIntoView({behavior:'smooth',block:'start'});return}
    if(issue.id==='pairing-issue'){activateTab('pane-system-health');$('view').value='attention';renderUsers({available:true,users:state.users,notes:''});$('users').closest('.panel').scrollIntoView({behavior:'smooth',block:'start'});return}
  }
  const ur=e.target.closest('#users tbody tr[data-uid]');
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
$('refresh').onclick=()=>{loadSnapshot();loadErrors(false);loadJudges();loadAIHistory()};
$('judge-refresh').onclick=loadJudges;
$('review-refresh').onclick=()=>loadReviewSamples();
$('review-status-filter').onchange=()=>loadReviewSamples();
$('review-guard-filter').onchange=()=>loadReviewSamples();
$('review-sample-more').onclick=()=>loadReviewSamples(true);
$('ai-history-refresh').onclick=()=>loadAIHistory(false);
$('ai-history-more').onclick=()=>loadAIHistory(true);
for(const id of ['ai-history-component','ai-history-provider','ai-history-model','ai-history-status'])$(id).onchange=()=>loadAIHistory(false);
$('ai-history-model').oninput=()=>{clearTimeout(state.aiModelTimer);state.aiModelTimer=setTimeout(()=>loadAIHistory(false),300)};
$('judge-period').onchange=loadJudges;$('judge-guard-filter').onchange=loadJudges;
$('judge-verdict-filter').onchange=loadJudges;$('judge-category-filter').onchange=loadJudges;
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
setInterval(()=>{if(!state.paused){loadSnapshot();loadJudges();loadAIHistory()}},30000);
setInterval(()=>{if(!state.paused){loadErrors(false)}},120000);
</script></body></html>"""

__all__ = ["ADMIN_DASHBOARD_PAGE"]
