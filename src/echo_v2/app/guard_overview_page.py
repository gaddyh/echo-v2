"""Echo Guard Overview — product dashboard page (vanilla JS, no framework).

A presentation-ready dashboard answering five product questions: what Guard
discovered, where its decisions may be wrong, how accurate it is, whether it
helps parents, and how efficiently it operates. Complements the Operations
Center (infrastructure diagnostics stay there). Strictly admin-only data
endpoints (wls session cookie + GUARD_OPERATIONS_ADMIN_USER_IDS); the page
shell itself is static HTML like the other admin pages.

The analyzer–judge agreement matrices and their drill-down are the shared
single implementation from ``guard_agreement_components`` — the same
components the Operations Center embeds, fed by the same existing API
endpoints. Incident discovery, the consolidated category table and the
category drill-down come from the Guard Overview service; notification,
cost and health metrics are reused from the Operations Center snapshot API.
One reporting-period selector (24h / 7d / 30d / all-time, default last 24
hours) drives every period-dependent metric on the page; current-state
metrics (connected Guard users, operational health) are labeled separately.
Connected users counts Guard users only (monitored children with an active
guardian link — the admin account and Waiting-For-Me-only users are
excluded from both counts) out of the total, degraded-styled when not all
are connected. Technical failures count unresolved logical operations
(child + chat analysis batches), never attempts: a failure is resolved only
when every message ingested before it was covered by committed analyses
(verified against the per-message processing checkpoint — a later
successful run alone proves nothing, since the analyzer records its ledger
marker before the worker commits); pending retries are distinguished from
terminal failures, and attempt-level history stays in the Operations
Center.
The "How accurate are we?" section is the one exception: its estimates are
population-bound, not news-bound, so it carries its own estimation-period
selector (default: since the 50-message bounded-window architecture
cutover — the representative review queue's population; 24h / 7d / 30d
narrow it, always respecting that cutover) and ignores the dashboard
selector. The consolidated category table sorts client-side (default:
Security count descending, tie-breakers Exposure, Newsletter, category
name; the Security/Exposure/Newsletter/Total column headers toggle the
sort) with Unclassified pinned right above the Total row.
"""

from echo_v2.app.guard_agreement_components import (
    GUARD_AGREEMENT_CSS,
    GUARD_AGREEMENT_JS,
    GUARD_COGNITIVE_AGREEMENT_JS,
    GUARD_REVIEW_PANEL_JS,
)

GUARD_OVERVIEW_PAGE = (
    r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Echo Guard Overview</title>
<style>
:root{font-family:Inter,system-ui,-apple-system,"Segoe UI",sans-serif;color:#17202a;background:#f3f6f8;line-height:1.45}
*{box-sizing:border-box}body{margin:0}
.wrap{padding:20px 24px 64px;min-width:0;max-width:1240px;margin:0 auto}
h1,h2,h3,p{margin:0}
h1{font-size:1.35rem;letter-spacing:-.01em}
h2{font-size:1.05rem}
h3{font-size:.86rem;margin:14px 0 6px}
.muted{color:#6d7b86;font-size:.84rem}.tiny{font-size:.74rem;color:#8b98a3}
.top{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;margin-bottom:14px;flex-wrap:wrap}
.controls{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.controls select,.controls button,.btn-link{border:1px solid #cbd5dc;border-radius:8px;background:#fff;padding:7px 10px;font:inherit;font-size:.82rem;color:#17202a;text-decoration:none;cursor:pointer}
.panel{background:#fff;border:1px solid #e2e7ee;border-radius:12px;box-shadow:0 1px 2px #16283b0a;padding:16px 18px 18px;margin-bottom:18px;min-width:0}
.panel h2{margin-bottom:2px}
.section-head{display:flex;justify-content:space-between;align-items:baseline;gap:10px;flex-wrap:wrap;margin-bottom:6px}
.band{display:flex;flex-wrap:wrap;align-items:stretch}
.band .kpi{flex:1 1 200px;min-width:180px;padding:4px 22px;border-left:1px solid #edf0f3}
.band .kpi:first-child{border-left:none;padding-left:0}
.klabel{font-size:.72rem;color:#6d7b86;text-transform:uppercase;letter-spacing:.06em}
.kpi strong{display:block;font-size:2rem;font-weight:650;line-height:1.15;margin:4px 0 2px;font-variant-numeric:tabular-nums}
.kpi strong.warn{color:#b45b00}
.kpi strong.bad{color:#c23b3b}
.ksub{display:block;font-size:.74rem;color:#8b98a3}
.count-link{background:none;border:none;padding:0;font:inherit;font-size:inherit;font-weight:650;color:#2a78d0;text-decoration:underline dotted;cursor:pointer;font-variant-numeric:tabular-nums}
.count-link:hover{color:#1a5a9e}
.count-link.zero{color:#9aa7b0;text-decoration:none;cursor:default}
.table-wrap{overflow-x:auto;margin-top:10px;border:1px solid #edf0f3;border-radius:9px}
.table{width:100%;border-collapse:separate;border-spacing:0;font-size:.84rem}
.table th,.table td{text-align:left;padding:10px 12px;border-bottom:1px solid #eef1f4;vertical-align:middle;white-space:nowrap}
.table thead th{background:#fbfcfd;z-index:2;font-size:.7rem;text-transform:uppercase;letter-spacing:.04em;color:#5d6b76;font-weight:600;border-bottom:1px solid #e2e7ee}
th[data-category-sort]{cursor:pointer;user-select:none}
th[data-category-sort] .sort-ind{display:inline-block;width:.85em;font-size:.75em;opacity:.55}
th[data-category-sort] .sort-ind.off{visibility:hidden}
.table tbody tr:last-child td{border-bottom:none}
.table tbody tr:hover td{background:#f8fafb}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
.pill{display:inline-block;padding:2px 9px;border-radius:999px;font-size:.72rem;font-weight:600}
.pill.ok,.pill.completed,.pill.sent,.pill.good,.pill.open,.pill.security,.pill.exposure,.pill.newsletter{background:#e4f6ec;color:#176b43}
.pill.warning,.pill.pending,.pill.scheduled{background:#fdf3e0;color:#9a6300}
.pill.critical,.pill.failed,.pill.closed{background:#fdeaea;color:#a32020}
.pill.unknown,.pill.na{background:#eef1f3;color:#7c8a94}
.mono{font-family:ui-monospace,monospace;font-size:.74rem;word-break:break-all}
.empty{padding:14px 0;color:#6d7b86;font-size:.84rem}
tr.clickable{cursor:pointer}
tr.clickable:hover td{background:#f3f8ff}
.incident-messages{display:grid;gap:7px;margin-top:8px}
.imsg{background:#f6f8fa;border-radius:8px;padding:9px 11px;font-size:.86rem;white-space:pre-wrap;overflow-wrap:anywhere}
.imsg.evidence{border-left:4px solid #c23b3b;background:#fdf3f4}
.imsg-head{display:flex;justify-content:space-between;gap:10px;color:#6d7b86;font-size:.73rem;margin-bottom:3px;flex-wrap:wrap}
.na{color:#9aa7b0;font-style:italic}
.summary{max-width:230px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.counters{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0 4px}
.counters .chip{background:#f2f6f8;border:1px solid #e2e9ee;border-radius:9px;padding:7px 12px;font-size:.76rem;color:#5d6b76}
.counters .chip b{display:block;font-size:.95rem;font-variant-numeric:tabular-nums;color:#17202a}
.metrics{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:12px;margin-top:10px}
.metric{border:1px solid #e2e7ee;border-radius:12px;background:#fff;padding:12px 14px;min-width:0}
.metric strong{display:block;font-size:1.55rem;font-weight:650;margin:3px 0 2px;font-variant-numeric:tabular-nums}
.metric.good strong{color:#176b43}.metric.warn strong{color:#b45b00}.metric.bad strong{color:#c23b3b}
.detail{margin-top:12px;border-top:1px solid #eef1f4;padding-top:8px}
.detail summary{cursor:pointer;font-size:.8rem;color:#5d6b76;list-style:revert}
.metric-note{margin:5px 0 9px}
.metric-note>summary{cursor:pointer;font-size:.74rem;color:#6d7b86;width:fit-content;list-style:revert}
.metric-note>summary:focus-visible{outline:2px solid #2a78d0;outline-offset:3px;border-radius:2px}
.metric-note[open]>summary{margin-bottom:5px}
.metric-note>p+p{margin-top:5px}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:8px 0}
.toolbar select{border:1px solid #cbd5dc;border-radius:8px;background:#fff;padding:6px 10px;font:inherit;font-size:.8rem}
.toolbar label{font-size:.74rem;color:#8b98a3}
.btn{border:1px solid #cbd5dc;border-radius:8px;background:#fff;padding:6px 10px;font:inherit;font-size:.84rem;cursor:pointer}
.caption{font-size:.8rem;color:#5d6b76;background:#f2f6f8;border-radius:8px;padding:8px 12px;margin:6px 0}
.stackbar{display:flex;height:16px;border-radius:6px;overflow:hidden;margin:10px 0 4px}
.stackbar span{height:100%}
.cognitive-outcomes{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0}
#cognitive-metric-list td:last-child{white-space:normal;overflow-wrap:anywhere;min-width:180px}
.ochip[data-cognitive-metric],.ochip[data-failure-drill]{cursor:pointer;text-align:left;font-family:inherit}.ochip[data-cognitive-metric]:hover,.ochip[data-failure-drill]:not(:disabled):hover{outline:2px solid currentColor;outline-offset:1px}
.ochip{border-radius:10px;padding:8px 14px;font-size:.78rem;display:flex;flex-direction:column;min-width:104px;border:1px solid transparent}
.ochip b{font-size:1.25rem;font-variant-numeric:tabular-nums;line-height:1.2}
.ochip span{font-size:.7rem;opacity:.85}
.oc-alert{background:#fdeaea;color:#a32020;border-color:#f5d7d7}
.oc-noalert{background:#e4f6ec;color:#176b43;border-color:#d5eede}
.oc-review{background:#fdf3e0;color:#9a6300;border-color:#f3e3bb}
.oc-tech{background:#eef1f3;color:#5d6b76;border-color:#e2e7ee}
.osep{flex:0 0 auto;align-self:center;color:#b6c2ca;font-size:1rem;padding:0 2px}
.cog-level{margin:10px 0 4px}
.cog-level h4{margin:0 0 6px;font-size:.74rem;color:#48555f;text-transform:uppercase;letter-spacing:.05em}
.drow.unknown .dl{color:#9aa7b0;font-style:italic}
.drow.unknown .db.muted{background:#b6c2ca}
.heat{display:grid;grid-template-columns:86px repeat(6,minmax(56px,72px));gap:3px;align-items:stretch;margin-top:8px}
.heat .hl{font-size:.68rem;color:#6d7b76;text-transform:uppercase;letter-spacing:.03em;display:flex;align-items:center;justify-content:center;text-align:center;padding:4px 2px}
.heat .hcell{border-radius:6px;min-height:42px;display:flex;flex-direction:column;align-items:center;justify-content:center;font-variant-numeric:tabular-nums}
.heat .hcell b{font-size:.95rem}
.heat .hcell.zero{color:#b6c2ca}
.dists{display:grid;grid-template-columns:repeat(auto-fit,minmax(252px,1fr));gap:12px}
.dist{border:1px solid #edf0f3;border-radius:10px;padding:10px 12px}
.dist h4{margin:0 0 6px;font-size:.74rem;color:#48555f;text-transform:uppercase;letter-spacing:.05em}
.drow{display:grid;grid-template-columns:82px 1fr 38px;gap:7px;align-items:center;padding:2px 0}
.drow .dl{font-size:.74rem;color:#5d6b76;text-align:right;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.drow .dt{background:#f2f6f8;border-radius:3px;height:11px;position:relative}
.drow .db{position:absolute;top:0;bottom:0;left:0;border-radius:3px;background:#2a78d0}
.drow .dv{font-size:.72rem;color:#5d6b76;font-variant-numeric:tabular-nums}
@media(max-width:900px){.drow{grid-template-columns:72px 1fr 34px}.heat{grid-template-columns:70px repeat(6,minmax(46px,60px))}}
.muted a,.tiny a{color:#2a78d0}
"""
    + GUARD_AGREEMENT_CSS
    + r"""
</style></head><body>
<main class="wrap">
<header class="top"><div><h1>Echo Guard</h1><p class="muted" id="sub">Loading product snapshot…</p></div>
<div class="controls">
<select id="judge-period" title="Reporting period applied to all period metrics on this page"><option value="24h" selected>Last 24 hours</option><option value="7d">Last 7 days</option><option value="30d">Last 30 days</option><option value="all">All time</option></select>
<button id="refresh" title="Refresh now">Refresh</button>
<button id="pause" title="Pause / resume auto-refresh (60s)">Pause auto</button>
<a class="btn-link" href="/debug/guard/admin" title="Infrastructure diagnostics, workers, costs and errors">Operations Center</a>
<a class="btn-link" href="/debug/guard/quality">AI Quality · GLIDE</a>
<span class="tiny" id="clock"></span>
</div></header>

<section class="panel" id="hero" aria-label="Headline metrics"><div class="band" id="hero-kpis"></div></section>

<section class="panel" id="discovery">
<div class="section-head"><h2>What have we discovered?</h2><span class="tiny" id="discovery-period"></span></div>
<div id="category-table"></div>
<details class="metric-note"><summary>About incident counts</summary><p class="tiny">Unique incident records grouped by analyzer and the harm category recorded when each incident was created. Related categories share a presentation row; drill-downs preserve the original analyzer category. — marks categories an analyzer's contract does not define. Analyzer-detected records, not human-confirmed events.</p></details>
<details class="detail" id="discovery-detail"><summary>Incident lifecycle detail</summary><div id="discovery-context"></div></details>
</section>
<section class="panel" id="cognitive-metric-browser" hidden><div class="section-head"><h3 id="cognitive-metric-title">Cognitive analysis detail</h3><div style="display:flex;gap:8px"><button type="button" class="btn" id="cognitive-metric-more" hidden>Load more</button><button type="button" class="btn" id="cognitive-metric-close">Close</button></div></div><p class="tiny" id="cognitive-metric-meta"></p><div id="cognitive-metric-list"></div></section>
<section class="panel" id="incident-browser" hidden><div class="section-head"><h3 id="incident-title">Incidents</h3><div style="display:flex;gap:8px"><button type="button" class="btn" id="incident-more" hidden>Load more</button><button type="button" class="btn" id="incident-close">Close</button></div></div><div id="incident-list"></div><p class="tiny" id="incident-meta"></p></section>

<section class="panel" id="technical-failure-browser" hidden><div class="section-head"><h3 id="failure-title">Technical failures</h3><div style="display:flex;gap:8px"><button type="button" class="btn" id="failure-more" hidden>Load more</button><button type="button" class="btn" id="failure-close">Close</button></div></div><div id="failure-list"></div><p class="tiny" id="failure-meta"></p></section>

<section class="panel" id="incident-detail" hidden><div class="section-head"><h3 id="incident-detail-title">Incident detail</h3><button type="button" class="btn" id="incident-detail-close">Close</button></div><div id="incident-detail-body"></div></section>

<section class="panel" id="uncertainty">
<div class="section-head"><h2>Where might we be wrong?</h2><span class="tiny" id="uncertainty-period"></span></div>
<details class="metric-note"><summary>About agreement</summary><p class="caption">Analyzer–judge agreement, not human ground-truth accuracy.</p></details>
<div class="toolbar" id="judge-binary-toolbar"><label for="judge-guard-filter">Guard</label><select id="judge-guard-filter"><option value="">All guards</option><option value="security">Security</option><option value="exposure">Exposure</option><option value="newsletter">Newsletter</option></select>
<label for="judge-verdict-filter">Verdict</label><select id="judge-verdict-filter"><option value="">Incorrect and uncertain</option><option value="incorrect">Incorrect</option><option value="uncertain">Uncertain</option></select>
<label for="judge-category-filter">Failure category</label><select id="judge-category-filter"><option value="">All categories</option></select></div>
<div id="judge-agreement"></div>
<div id="cognitive-judge-agreement"></div>
</section>
<section id="judge-evaluation-browser" class="panel" hidden><div class="section-head"><h3 id="judge-evaluation-title">Filtered evaluations</h3><button type="button" class="btn" id="judge-evaluation-close">Close</button></div><div id="judge-evaluation-list"></div><button type="button" class="btn" id="judge-evaluation-more" hidden>Load more</button></section>
<section id="judge-investigation" class="panel" hidden><div id="judge-investigation-body"></div></section>

<section class="panel" id="candidates">
<div class="section-head"><h2>What did we learn from feedback?</h2><span class="tiny" id="candidates-meta"></span></div>
<div id="learning-body"></div>
<details class="metric-note" id="candidates-caption"><summary>About Gold candidates</summary><p class="caption">Human validations from BOTH feedback sources — investigation panels and blind representative reviews — become canonical-Gold regression candidates immediately and synchronously. Approval records the decision only — Gold incorporation stays the manual export → PR merge → <code>sync_guard_datasets.py</code> workflow. Approving or rejecting a candidate never affects the quality estimates above the estimator.</p></details>
<div id="candidate-summary"></div>
<div class="toolbar"><label for="candidate-guard-filter">Guard</label><select id="candidate-guard-filter"><option value="">All guards</option><option value="cognitive">Cognitive</option><option value="security">Security</option><option value="exposure">Exposure</option><option value="newsletter">Newsletter</option></select>
<label for="candidate-population-filter">Population</label><select id="candidate-population-filter"><option value="">All populations</option><option value="current">Current analyzers (Cognitive + Newsletter)</option><option value="legacy">Legacy (Security / Exposure)</option></select>
<label for="candidate-source-filter">Source</label><select id="candidate-source-filter"><option value="">All sources</option><option value="investigation">Investigation</option><option value="representative">Representative</option><option value="incident_review">Incident review</option><option value="cognitive_judge">Cognitive Judge review</option></select>
<label for="candidate-status-filter">Status</label><select id="candidate-status-filter"><option value="">All statuses</option><option value="awaiting_approval">Awaiting approval</option><option value="approved">Approved</option><option value="conflict">Conflicts</option><option value="in_gold">In Gold</option><option value="rejected">Rejected</option><option value="no_candidate">No candidate</option><option value="unavailable">Unavailable</option></select></div>
<div id="candidate-list"></div>
<button type="button" class="btn" id="candidate-more" hidden>Load more</button>
<p class="tiny" id="candidates-footnote"></p>
</section>

<section class="panel" id="human-feedback-browser" hidden><div class="section-head"><h3 id="human-feedback-title">Human feedback</h3><div style="display:flex;gap:8px"><button type="button" class="btn" id="human-feedback-more" hidden>Load more</button><button type="button" class="btn" id="human-feedback-close">Close</button></div></div><div id="human-feedback-list"></div><p class="tiny" id="human-feedback-meta"></p></section>

<section class="panel" id="parent-feedback-browser" hidden><div class="section-head"><h3 id="parent-feedback-title">Parent feedback</h3><div style="display:flex;gap:8px"><button type="button" class="btn" id="parent-feedback-more" hidden>Load more</button><button type="button" class="btn" id="parent-feedback-close">Close</button></div></div><div id="parent-feedback-list"></div><p class="tiny" id="parent-feedback-meta"></p></section>

<section class="panel" id="quality">
<div class="section-head"><h2>How accurate are we?</h2><span class="tiny" id="quality-period"></span></div>
<details class="metric-note"><summary>About accuracy estimates</summary><p class="caption">Statistically corrected quality against human ground truth, estimated from the stratified representative review sample (blind labels only). Analyzer–judge agreement in “Where might we be wrong?” is never reported as accuracy.</p></details>
<div class="toolbar">
<label for="quality-period-select" title="Independent of the dashboard period — the estimation population always starts at the 50-message architecture cutover">Estimation period</label>
<select id="quality-period-select" title="Reporting period for these estimates only — the estimation population always starts at the 50-message bounded-window architecture cutover (2026-12-12)"><option value="all" selected>Since 50-message architecture cutover</option><option value="24h">Last 24 hours</option><option value="7d">Last 7 days</option><option value="30d">Last 30 days</option></select>
<label id="quality-guard-control" hidden>Analyzer <select id="quality-guard-select"><option value="cognitive">Cognitive</option><option value="newsletter">Newsletter · current version</option></select></label>
<label id="quality-version-control" hidden>Prompt pair <select id="quality-version-select"><option value="">All retained versions</option></select></label>
<button type="button" class="btn" id="review-next" title="Open the oldest pending blind review from the FIFO sample queue">Review next sample</button>
<span class="tiny" id="review-next-meta"></span>
</div>
<div id="quality-body"></div>
</section>
<section id="quality-review-detail" class="panel" hidden><div id="quality-review-detail-body"></div></section>

<section class="panel" id="value">
<div class="section-head"><h2>Are we helping parents?</h2><span class="tiny" id="value-period"></span></div>
<div id="value-body"></div>
</section>

<section class="panel" id="economics">
<div class="section-head"><h2>How efficiently do we operate?</h2><span class="tiny" id="economics-period"></span></div>
<div id="economics-body"></div>
</section>

<details class="metric-note"><summary>About reporting periods</summary><p class="tiny">UTC internally; times shown in your local timezone. All-time counts cover retained data only. Costs are list-price estimates from the AI usage ledger, not provider invoices.</p></details>
</main><script>
"""
    + GUARD_AGREEMENT_JS
    + GUARD_COGNITIVE_AGREEMENT_JS
    + GUARD_REVIEW_PANEL_JS
    + r"""
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&','<':'<','>':'>','"':'"',"'":'&#39;'}[c]));
const fmt=v=>v?new Date(v).toLocaleString():'—';
const ago=v=>{if(!v)return null;const s=(Date.now()-new Date(v).getTime())/1000;if(s<0)return'just now';if(s<60)return Math.round(s)+'s ago';if(s<3600)return Math.round(s/60)+'m ago';if(s<86400)return Math.round(s/3600)+'h ago';return Math.round(s/86400)+'d ago'};
const num=(v,d=0)=>v===null||v===undefined?'<span class="na">N/A</span>':(typeof v==='number'?v.toLocaleString(undefined,{maximumFractionDigits:d}):esc(v));
const usd=v=>v===null||v===undefined?'<span class="na">N/A</span>':'$'+(v!==0&&Math.abs(v)<0.01?Number(v).toFixed(4):Number(v).toFixed(2));
const pct=v=>v===null||v===undefined?'<span class="na">N/A</span>':(100*v).toFixed(1)+'%';
const pill=(v,label)=>v===null||v===undefined?'<span class="pill na">N/A</span>':`<span class="pill ${esc(v)}">${esc(label||v)}</span>`;
const cell=v=>v===null||v===undefined?'<span class="na">N/A</span>':esc(v);
const metricValue=v=>v===null||v===undefined?'<span class="na">N/A</span>':(typeof v==='number'?v.toLocaleString():v);
const dur=v=>v===null||v===undefined?'<span class="na">N/A</span>':ago(new Date(Date.now()-v*1000).toISOString()).replace(' ago','');
const NUM_HEADERS=new Set(['Security','Exposure','Newsletter','Total','Open','Assessments','Evidence','Notified v']);
function table(headers,rows,opts){const th=opts?.headerHtml||(h=>`<th scope="col"${NUM_HEADERS.has(h)?' class="num"':''}>${esc(h)}</th>`);return rows.length?`<div class="table-wrap"><table class="table"><thead><tr>${headers.map(th).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`:'<p class="empty">No rows.</p>'}
function unavailable(name){return `<p class="empty">${esc(name)} is currently unavailable.</p>`}
const $=id=>document.getElementById(id);
let state={paused:false,overviewSnapshot:null,opsSnapshot:null};
// Preserve expanded explanations when the dashboard refreshes its data.
const openMetricNotes=new Set();
const metricNoteOpen=key=>openMetricNotes.has(key)?' open':'';
document.addEventListener('toggle',e=>{
  const note=e.target;
  if(!note.matches?.('details.metric-note[data-note-key]'))return;
  if(note.open)openMetricNotes.add(note.dataset.noteKey);
  else openMetricNotes.delete(note.dataset.noteKey);
},true);
const ANALYZERS=[['security','Security'],['exposure','Exposure'],['newsletter','Newsletter']];
const CATEGORY_SORT_ORDER=['security','exposure','newsletter','total'];
const CATEGORY_SORTABLE={Security:'security',Exposure:'exposure',Newsletter:'newsletter',Total:'total'};
let categorySort={column:'security',dir:'desc'};
const PERIOD_LABELS={'today':'Today (UTC)','24h':'Last 24 hours','7d':'Last 7 days','30d':'Last 30 days','all':'All time'};
const periodLabel=()=>PERIOD_LABELS[$('judge-period').value]||'';
const periodSub=()=>{const p=periodLabel();return p==='All time'?'all time · retained data':'in '+p.toLowerCase()};
// The quality section's estimation period is independent of the dashboard
// period: its default is the bounded-window architecture era (the review
// queue's population), and every shorter option still respects that
// cutover server-side.
const QUALITY_PERIOD_LABELS={'all':'Since 50-message architecture cutover','24h':'Last 24 hours','7d':'Last 7 days','30d':'Last 30 days'};
const qualityPeriodLabel=()=>QUALITY_PERIOD_LABELS[$('quality-period-select').value]||'';
function countLink(count,{alertType=null,category=null,group=null,window,status=null,title=null}={}){
  const zero=count===0;
  const attrs=[alertType&&`data-alert-type="${esc(alertType)}"`,category&&`data-category="${esc(category)}"`,group&&`data-category-group="${esc(group)}"`,status&&`data-status="${esc(status)}"`].filter(Boolean).join(' ');
  return `<button type="button" class="count-link${zero?' zero':''}"${zero?' disabled':''} data-incident-drill data-window="${esc(window)}"${attrs?' '+attrs:''} title="${zero?'No incident records':esc(title||'List these incidents')}">${count.toLocaleString()}</button>`;
}
// Unresolved technical failures drill into their own browser (the same
// in-page pattern as incidents): terminal failures and pending retries
// are separate populations behind the same classification.
function renderHero(overview,ops){
  const incidents=overview.sections?.incidents||{},notif=ops.sections?.notifications||{},monitoring=overview.sections?.monitoring||{};
  const window=$('judge-period').value;
  // Connected users out of total Guard users (monitored children with an
  // active guardian link — admin and WFM-only users excluded from both
  // counts). A shortfall is styled warn/bad so it cannot be missed.
  const mon=monitoring.available!==false&&monitoring.guard_users!=null?monitoring:null;
  const connValue=mon?`${mon.connected_users}/${mon.guard_users}`:null;
  const connCls=!mon||mon.connected_users>=mon.guard_users?'':(mon.connected_users>0?'warn':'bad');
  const connSub=!mon?'Guard-enrolled children · current':mon.connected_users<mon.guard_users?`${mon.guard_users-mon.connected_users} not connected · Guard-enrolled children · current`:'all connected · Guard-enrolled children · current';
  const incidentValue=incidents.available?incidents.totals?.period:null;
  const kpis=[
    {label:'Connected users',value:connValue,cls:connCls,sub:connSub},
    {label:'Incident records detected',value:incidentValue,link:incidentValue==null?null:{window,title:'List all incident records in this period'},sub:'all analyzers · '+periodSub()},
    {label:'Parent notifications sent',value:notif.summary?notif.summary.sent:null,sub:'provider-accepted · '+periodSub()},
  ];
  $('hero-kpis').innerHTML=kpis.map(k=>`<div class="kpi"><span class="klabel">${esc(k.label)}</span><strong${k.cls?` class="${k.cls}"`:''}>${k.link?countLink(k.value,k.link):metricValue(k.value)}</strong><span class="ksub">${esc(k.sub)}</span></div>`).join('');
}
function categorySortValue(row,column){
  if(column==='total')return row.total||0;
  const c=(row.cells||{})[column];
  return c&&c.supported?(c.count||0):-1;
}
function sortedCategoryRows(rows){
  const {column,dir}=categorySort,mul=dir==='desc'?-1:1;
  const tie=CATEGORY_SORT_ORDER.filter(c=>c!==column);
  return rows.slice().sort((a,b)=>{
    const d=(categorySortValue(a,column)-categorySortValue(b,column))*mul;
    if(d)return d;
    for(const col of tie){const t=categorySortValue(b,col)-categorySortValue(a,col);if(t)return t}
    return String(a.label||'').localeCompare(String(b.label||''));
  });
}
function sortableTh(label){
  const column=CATEGORY_SORTABLE[label];
  if(!column)return `<th scope="col">${esc(label)}</th>`;
  const active=categorySort.column===column,desc=categorySort.dir==='desc';
  return `<th scope="col" class="num" data-category-sort="${column}" title="Sort by ${esc(label)}" aria-sort="${active?(desc?'descending':'ascending'):'none'}">${esc(label)}<span class="sort-ind${active?'':' off'}" aria-hidden="true">${desc?'▾':'▴'}</span></th>`;
}
function setCategorySort(column){
  if(!CATEGORY_SORT_ORDER.includes(column))return;
  categorySort=categorySort.column===column
    ?{column,dir:categorySort.dir==='desc'?'asc':'desc'}
    :{column,dir:'desc'};
  if(state.overviewSnapshot)renderOverviewDiscovery(state.overviewSnapshot);
}
function renderCategories(section,cognitiveMode){
  if(!section.available){
    if(!cognitiveMode){$('category-table').innerHTML=unavailable('incident categories');}
    return;
  }
  const window=$('judge-period').value;
  const rows=section.rows||[],totals=section.totals||{};
  if(cognitiveMode){
    // The cognitive analyzer has no legacy harm categories — preserve
    // Newsletter reporting only; the cognitive taxonomy panel above is
    // the current category breakdown.
    const body=rows.filter(r=>r.key!=='unclassified'&&((r.cells||{}).newsletter||{}).supported).map(r=>`<tr><td>${esc(r.label)}</td><td class="num">${countLink(((r.cells||{}).newsletter||{}).count||0,{alertType:'newsletter',category:((r.cells||{}).newsletter||{}).category,window,title:`List newsletter incidents (${r.label})`})}</td></tr>`);
    body.push(`<tr><td><b>Total</b></td><td class="num">${countLink(totals.newsletter||0,{alertType:'newsletter',window,title:'List all newsletter incidents'})}</td></tr>`);
    $('category-table').innerHTML+=`<details class="detail" style="margin-top:12px"><summary>Newsletter incidents (preserved reporting)</summary>${table(['Incident category','Newsletter'],body)}</details>`;
    return;
  }
  const unclassified=rows.filter(r=>r.key==='unclassified');
  const body=sortedCategoryRows(rows.filter(r=>r.key!=='unclassified')).concat(unclassified).map(r=>`<tr><td>${esc(r.label)}</td>${ANALYZERS.map(([key])=>{
    const c=(r.cells||{})[key];
    if(!c||!c.supported)return '<td class="num"><span class="na">—</span></td>';
    return `<td class="num">${countLink(c.count||0,{alertType:key,category:c.category,window,title:`List ${categoryLabel(c.category)} incidents (${key})`})}</td>`;
  }).join('')}<td class="num">${countLink(r.total||0,{group:r.key,window,title:`List all ${r.label} incidents`})}</td></tr>`);
  body.push(`<tr><td><b>Total</b></td>${ANALYZERS.map(([key,label])=>`<td class="num">${countLink(totals[key]||0,{alertType:key,window,title:`List all ${label} incidents`})}</td>`).join('')}<td class="num"><b>${countLink(totals.total||0,{window,title:'List all incident records'})}</b></td></tr>`);
  $('category-table').innerHTML=table(['Incident category','Security','Exposure','Newsletter','Total'],body,{headerHtml:sortableTh});
}
function renderCognitiveTaxonomy(section,cognitiveMode){
  const target=$('category-table');
  if(!cognitiveMode){return}
  if(!section.available){target.innerHTML=`<p class="empty">Cognitive harm taxonomy unavailable (${esc(section.error||'not active')}).</p>`;return}
  const window=$('judge-period').value;
  const sets=section.label_sets||{};
  const dist=(counts,labels)=>(labels||[]).map(label=>{
    const row=(counts||[]).find(x=>x.label===label||(x.severity===label)||(x.likelihood===label));
    return {label,count:row?Number(row.count||0):0};
  });
  // The missing-assessment bucket (a side never observed) is distinct
  // from every contract label — including the explicit 'uncertain'
  // label, which is the analyzer's own semantic uncertainty.
  const harmUnknown=axis=>{const rows=(axis==='severity'?section.severity_counts:section.likelihood_counts)||[];const row=rows.find(x=>(x.severity===null&&axis==='severity')||(x.likelihood===null&&axis==='likelihood'));return row?Number(row.count||0):0};
  // Compact horizontal bar chart per taxonomy axis — every supported label
  // renders (including zero counts), so the full contract stays visible.
  // The header carries the total observation count and its counting unit.
  const distChart=(title,rows,sub,unknown)=>{
    const total=rows.reduce((t,r)=>t+r.count,0)+(unknown||0);
    const max=Math.max(1,...rows.map(r=>r.count),unknown||0);
    const bar=(count,cls)=>`<span class="dt"><span class="db${cls||''}" style="width:${count?Math.max(3,count/max*100):0}%"></span></span>`;
    return `<div class="dist"><h4>${esc(title)}${total||sub?` <span class="tiny" style="text-transform:none;letter-spacing:0">${sub?esc(sub)+' · ':''}${num(total)}${title.startsWith('Harm')?' harms':' occurrences'}</span>`:''}</h4>${rows.map(r=>`<div class="drow"><span class="dl" title="${esc(r.label)}">${esc(r.label)}</span>${bar(r.count)}<span class="dv">${num(r.count)}</span></div>`).join('')}${unknown?`<div class="drow unknown" title="A side of the assessment was never observed — missing data, not the 'uncertain' label"><span class="dl">unknown</span>${bar(unknown,' muted')}<span class="dv">${num(unknown)}</span></div>`:''}</div>`;
  };
  const severity=dist(section.severity_counts,sets.severity);
  const likelihood=dist(section.likelihood_counts,sets.likelihood);
  const eventRole=dist(section.event_role_counts,sets.event_role);
  const conversationRole=dist(section.conversation_role_counts,sets.conversation_role);
  const reality=dist(section.reality_counts,sets.reality);
  const mode=dist(section.communication_mode_counts,sets.communication_mode);
  const summary=section.summary||{};
  const sb=summary.batches||{},ss=summary.situations||{},sh=summary.harms||{};
  // Severity × likelihood correlation (by harm identifier) — the frozen
  // deterministic policy combines these; this is the raw correlation, not a
  // decision. Rendered as a heatmap: color intensity tracks the count.
  const sevLabels=[...(sets.severity||[]),null];
  const likLabels=[...(sets.likelihood||[]),null];
  const pairs=section.harm_pairs||[];
  const pairCell=(s,l)=>pairs.filter(p=>(p.severity||null)===(s===null?null:s)&&(p.likelihood||null)===(l===null?null:l)).reduce((t,p)=>t+Number(p.count||0),0);
  const maxPair=Math.max(0,...sevLabels.flatMap(s=>likLabels.map(l=>pairCell(s,l))));
  const heatCell=v=>v?`background:rgba(42,120,208,${(0.08+0.78*Math.sqrt(v/maxPair)).toFixed(2)})`:'background:#f7f9fa';
  const heatRows=sevLabels.map(s=>`<div class="hl">${s===null?'unknown':esc(s)}</div>${likLabels.map(l=>{const v=pairCell(s,l);return `<div class="hcell${v?'':' zero'}" style="${heatCell(v)}" title="${esc(s===null?'unknown':s)} × ${esc(l===null?'unknown':l)}: ${num(v)}"><b>${v||'·'}</b></div>`}).join('')}`).join('');
  const totalHarms=sh.total!=null?sh.total:pairs.reduce((t,p)=>t+Number(p.count||0),0);
  // Policy outcomes and technical failures come from the Operations
  // Center snapshot's cognitive breakdown (batch markers), shown here so
  // the discovery section answers with the analyzer's actual taxonomy.
  // Requires review is counted ONCE (policy decision review or
  // requires_review status — the same semantic-uncertainty population).
  const cb=((state.opsSnapshot||{}).sections?.ai_costs||{}).cognitive_breakdown||{};
  const outcomes=cb.outcomes||[];
  const outcomeSum=rows=>rows.reduce((t,x)=>t+Number(x.count||0),0);
  const readyLike=x=>x.status==='ready'||x.status==='requires_review';
  const alertCount=outcomeSum(outcomes.filter(x=>x.policy_decision==='alert'&&readyLike(x)));
  const noAlertCount=outcomeSum(outcomes.filter(x=>x.policy_decision==='no_alert'&&readyLike(x)));
  const reviewCount=outcomeSum(outcomes.filter(x=>readyLike(x)&&(x.policy_decision==='review'||x.status==='requires_review')));
  const policyTotal=alertCount+noAlertCount+reviewCount;
  const width=v=>policyTotal?Math.max(0,v/policyTotal*100):0;
  const metricChip=(label,value,cls,metric)=>metric&&metric.startsWith('failure_')&&value!=null
    ?`<button type="button" class="ochip ${cls}" data-failure-drill data-window="${esc(window)}" data-status="${metric.slice(8)}" title="Inspect matching records"${value===0?' disabled':''}><b>${num(value)}</b><span>${esc(label)}</span></button>`
    :metric&&value!=null
    ?`<button type="button" class="ochip ${cls||'oc-tech'}" data-cognitive-metric="${metric}" data-window="${esc(window)}" title="Inspect matching records"><b>${num(value)}</b><span>${esc(label)}</span></button>`
    :`<div class="ochip ${cls||'oc-tech'}"><b>${value==null?'<span class="na">N/A</span>':(typeof value==='string'&&value.includes('<')?value:num(value))}</b><span>${esc(label)}</span></div>`;
  const levelChips=(title,unit,chips,note)=>`<div class="cog-level"><h4>${esc(title)} <span class="tiny" style="font-weight:400">· ${esc(unit)}</span></h4><div class="cognitive-outcomes">${chips.map(([label,value,cls,metric])=>metricChip(label,value,cls,metric)).join('')}</div>${note?`<details class="metric-note" data-note-key="level-${esc(title)}"${metricNoteOpen(`level-${title}`)}><summary>About ${esc(title.toLowerCase())}</summary><p class="tiny">${esc(note)}</p></details>`:''}</div>`;
  const sf=section.summary?(section.summary.failures||null):null;
  const summaryBlock=section.summary?`
<h3 style="margin:14px 0 6px">Cognitive Analysis Summary</h3>
<details class="metric-note" data-note-key="analysis-summary"${metricNoteOpen('analysis-summary')}><summary>About analysis counts</summary><p class="tiny">Analysis batches, situations and harms are distinct counting units: each batch analyzes a message window, extracts situations, and assessed harms carry one severity and one likelihood. All metrics share the selected time range. Technical failures and pending retries count unresolved logical operations (child + chat batches) — never attempts: a failure is resolved only when every message ingested before it was covered by committed analyses (a later successful run alone proves nothing — its result must have committed), and attempt-level history stays in the <a href="/debug/guard/admin">Operations Center</a>.</p></details>
${levelChips('Analysis level','one per analyzed window',[
  ['Total analysis batches',sb.total,'oc-tech','batches_total'],
  ['Successful analyses',sb.successful,'oc-noalert','batches_successful'],
  ['Technical failures · unresolved terminal',sf&&sf.terminal!=null?sf.terminal:null,'oc-alert','failure_terminal'],
  ['Pending retries · retry scheduled',sf&&sf.pending_retry!=null?sf.pending_retry:null,'oc-review','failure_pending'],
],sb.requires_review!=null&&sb.requires_review?`Includes ${num(sb.requires_review)} valid-but-unresolved batch(es) persisted for human review (semantic uncertainty).`:'')}
${levelChips('Situation level','one per extracted situation',[
  ['Total extracted situations',ss.total,'oc-tech','situations_total'],
  ['Situations with harms',ss.with_harms,'oc-alert','situations_with_harms'],
  ['Situations without harms',ss.without_harms,'oc-noalert','situations_without_harms'],
  ['Harm status unknown',ss.unknown,'oc-review','situations_unknown'],
],'Without-harms covers only persisted (completed) analyses. Unknown are situations inside technically-failed attempts — their harm status is unknown, never "no harms" (a later successful batch in the same chat may have re-analyzed the failed attempt\u2019s pending messages; the per-attempt situation total counts both).')}
${levelChips('Harm level','one per assessed harm',[
  ['Total detected harms',sh.total,'oc-tech','harms_total'],
  ['Complete severity + likelihood',sh.complete,'oc-noalert','harms_complete'],
  ['Incomplete assessments',sh.incomplete,'oc-review','harms_incomplete'],
],sh.incomplete!=null&&sh.incomplete?`${num(sh.missing_severity)} missing severity · ${num(sh.missing_likelihood)} missing likelihood — a side never observed is missing data (unknown), distinct from the analyzer's explicit 'uncertain' label. A split severity-only/likelihood-only pair is correlated into one harm only when its batch analyzed a single situation; otherwise one-sided records stay separate incomplete harms.`:'')}`:'';
  target.innerHTML=`<h3 style="margin:0 0 6px">Cognitive Analyzer harm taxonomy</h3>
<details class="metric-note" data-note-key="harm-taxonomy"${metricNoteOpen('harm-taxonomy')}><summary>About the harm taxonomy</summary><p class="tiny">The active analyzer's actual category breakdown — per-harm severity and likelihood (correlated by harm identifier within each batch), per-situation identity, reality and communication-mode labels. Counts are deduplicated across the two mapped assessment rows per batch. The frozen deterministic policy combines severity and likelihood into the policy outcomes below; technical failures are reported separately from policy outcomes. ${esc(section.notes||'')}</p></details>
${summaryBlock}
<h3 style="margin:14px 0 6px">Policy outcomes <span class="muted" style="font-weight:400">· frozen deterministic policy</span></h3>
<div class="stackbar">${policyTotal?`<span style="width:${width(alertCount)}%;background:#c23b3b" title="Alert ${num(alertCount)}"></span><span style="width:${width(noAlertCount)}%;background:#3aa56d" title="No alert ${num(noAlertCount)}"></span><span style="width:${width(reviewCount)}%;background:#e0a13c" title="Requires review ${num(reviewCount)}"></span>`:''}</div>
<div class="cognitive-outcomes">
${metricChip('Alert',alertCount,'oc-alert','policy_alert')}
${metricChip('No alert',noAlertCount,'oc-noalert','policy_no_alert')}
${metricChip('Requires review · semantic uncertainty',reviewCount,'oc-review','policy_review')}
</div>
<details class="metric-note" data-note-key="policy-outcomes"${metricNoteOpen('policy-outcomes')}><summary>About policy outcomes</summary><p class="tiny">Policy outcomes (alert / no alert / requires review) are the frozen deterministic policy's decisions per batch; requires review is semantic uncertainty, never a negative and never a technical failure. Policy outcomes cover the Cognitive Analyzer's private/group conversation batches only — "Incident records detected" above counts every alert stream (security, exposure, newsletter), so the two need not match (newsletter channel incidents, for example, have no cognitive policy batch). Technical failures (unresolved operations) and their attempt-level history are reported separately — attempts stay in the <a href="/debug/guard/admin">Operations Center</a>. Batches: ${num((cb.batches||{}).batches)} · requires review: ${num((cb.batches||{}).requires_review_batches)}.</p></details>
<h3 style="margin:14px 0 6px">Severity × likelihood <span class="muted" style="font-weight:400">· per harm, correlated by harm identifier · ${num(totalHarms)} harms</span></h3>
<div class="heat"><div class="hl"></div>${likLabels.map(l=>`<div class="hl">${l===null?'unknown':esc(l)}</div>`).join('')}${heatRows}</div>
<h3 style="margin:14px 0 6px">Situation understanding</h3>
<div class="dists">${distChart('Harm severity',severity,'per harm',harmUnknown('severity'))}${distChart('Harm likelihood',likelihood,'per harm',harmUnknown('likelihood'))}${distChart('Identity — event role',eventRole,'per situation')}${distChart('Identity — conversation role',conversationRole,'per situation')}${distChart('Reality',reality,'per situation')}${distChart('Communication mode',mode,'per situation')}</div>
<details class="metric-note" data-note-key="harm-charts"${metricNoteOpen('harm-charts')}><summary>About these charts</summary><p class="tiny" style="margin-top:8px">Harm-level charts count one bar per assessed harm; 'unknown' is a missing assessment side, never the analyzer's 'uncertain' label, and a split severity/likelihood pair is correlated into one harm only when its batch analyzed a single situation. Situation-level charts count label occurrences — a situation may carry several labels on one axis.</p></details>`;
}
// Newsletter V2 assesses individual posts, not cognitive situations or harms.
// Its current post states are all-time; window events follow the selected
// Ops Center period. Never infer a negative decision from a missing state.
function renderNewsletterSemantics(section){
  const rows=section.semantic_outcomes, harms=section.semantic_harms;
  if(!Array.isArray(rows)||!Array.isArray(harms))return unavailable('Newsletter semantic analysis');
  const sum=items=>items.reduce((n,r)=>n+Number(r.count),0);
  const by=key=>sum(rows.filter(r=>r.decision===key));
  const decided=rows.filter(r=>r.decision==='alert'||r.decision==='no_alert');
  const distribution=(items,key)=>{
    const values=new Map();
    for(const r of items){const label=r[key]==null?'unknown':String(r[key]);values.set(label,(values.get(label)||0)+Number(r.count))}
    return [...values].map(([label,count])=>({label,count})).sort((a,b)=>b.count-a.count||a.label.localeCompare(b.label));
  };
  const chart=(title,items,unit)=>{
    const max=Math.max(1,...items.map(r=>r.count));
    return `<div class="dist"><h4>${esc(title)} <span class="tiny" style="text-transform:none">· ${esc(unit)}</span></h4>${items.length?items.map(r=>`<div class="drow"><span class="dl" title="${esc(r.label)}">${esc(r.label)}</span><span class="dt"><span class="db" style="width:${r.count/max*100}%"></span></span><span class="dv">${num(r.count)}</span></div>`).join(''):'<p class="tiny">No observations in this period.</p>'}</div>`;
  };
  const chips=[['Parent should know',by('alert'),'oc-alert'],['Parent need not know',by('no_alert'),'oc-noalert'],['Unresolved',by('unresolved'),'oc-review']];
  return `<div class="cog-level"><h4>Newsletter semantic analysis <span class="tiny" style="font-weight:400">· ${esc(periodLabel())}</span></h4><div class="cognitive-outcomes">${chips.map(([label,value,cls])=>`<div class="ochip ${cls}"><b>${num(value)}</b><span>${esc(label)}</span></div>`).join('')}</div>
  <div class="dists">${chart('Harm categories',harms,'posts per category')}${chart('Post severity',distribution(decided,'severity'),'decided posts')}${chart('Evidence status',distribution(rows,'evidence_status'),'all posts')}</div>
  <details class="metric-note" data-note-key="newsletter-semantics"${metricNoteOpen('newsletter-semantics')}><summary>About newsletter semantic analysis</summary><p class="tiny">Latest retained post assessments updated in the selected period, one per monitored-child post, not unique broadcasts or window attempts. Categories can overlap; severity is post-level, not per harm. Only fully or partially assessed posts with a recorded decision count as positive or negative analyzer decisions (not delivered alerts); all other posts are unresolved. Unknown means no stored label.</p></details></div>`;
}
function renderNewsletterSummary(section,matchingPeriod){
  const target=$('category-table');
  const title='<h3 style="margin:18px 0 6px">Newsletter Analysis Summary</h3>';
  if(!section?.available||!matchingPeriod){
    target.innerHTML+=title+unavailable('Newsletter V2 summary');
    return;
  }
  const states=Array.isArray(section.post_states)?section.post_states:null;
  const events=Array.isArray(section.window_stats)?section.window_stats:null;
  const chips=(items)=>`<div class="cognitive-outcomes">${items.map(([label,value,cls])=>`<div class="ochip ${cls}"><b>${num(value)}</b><span>${esc(label)}</span></div>`).join('')}</div>`;
  const sum=(rows,field)=>rows===null||rows.some(r=>typeof r[field]!=='number')?null:rows.reduce((n,r)=>n+r[field],0);
  const countState=key=>sum(states===null?null:states.filter(r=>r.post_state===key),'count');
  const committed=events===null?null:events.filter(r=>r.status==='committed');
  target.innerHTML+=`${title}
<details class="metric-note" data-note-key="newsletter-summary"${metricNoteOpen('newsletter-summary')}><summary>About newsletter metrics</summary><p class="tiny">Newsletter V2 analyzes individual posts. Post states below are current persisted states across all retained posts, not the selected period. Window events use the selected period and count committed analysis windows, not unique posts or incidents. A positive window is an analyzer decision, not a new incident. Missing evidence and semantic uncertainty are never negative decisions. ${esc(section.notes||'')}</p></details>
<div class="cog-level"><h4>Post states <span class="tiny" style="font-weight:400">· all retained posts</span></h4>
${chips([['Total tracked posts',sum(states,'count'),'oc-tech'],['Fully assessed',countState('fully_assessed'),'oc-noalert'],['Partially assessed',countState('partially_assessed'),'oc-review'],['Awaiting evidence',countState('awaiting_evidence'),'oc-review'],['Semantically unresolved',countState('semantically_unresolved'),'oc-review'],['Terminally unavailable',countState('terminally_unavailable'),'oc-alert']])}</div>
<div class="cog-level"><h4>Analysis windows <span class="tiny" style="font-weight:400">· ${esc(periodLabel())}</span></h4>
${chips([['Committed windows',sum(committed,'count'),'oc-tech'],['Positive windows',sum(committed,'positive_windows'),'oc-alert']])}</div>${renderNewsletterSemantics(section)}`;
}
function renderDetail(overview){
  const incidents=overview.sections?.incidents||{},assessments=overview.sections?.assessments||{};
  if(!incidents.available){$('discovery-context').innerHTML=unavailable('incident detail');return}
  const totals=incidents.totals||{};
  const chips=[
    `<div class="chip">Open incidents (current)<b>${countLink(totals.open||0,{window:'all',status:'open'})}</b></div>`,
    `<div class="chip">Recurrences (retained)<b>${metricValue(totals.recurrences)}</b></div>`,
    `<div class="chip">Escalations re-notified (retained)<b>${metricValue(totals.re_notified)}</b></div>`,
  ];
  if(assessments.available){
    for(const [key,label] of ANALYZERS){
      chips.push(`<div class="chip">${label} positive assessments (${esc(periodLabel().toLowerCase())})<b>${metricValue((assessments[key]||{}).period)}</b></div>`);
    }
  }
  $('discovery-context').innerHTML=`<div class="counters">${chips.join('')}</div><p class="tiny">Positive assessments are analyzer YES decisions — repeated positives merged into one open incident never create a new incident record. Current-state counts ignore the selected period.</p>`;
}
function renderQuality(data){
  const guards=data?.guards||[];
  const cognitive=guards.find(g=>g.guard_type==='cognitive');
  if(cognitive){
    const versions=cognitive.coverage?.version_mix||[];
    const control=$('quality-version-select');
    const selection=control.value;
    if(!selection){
      control.innerHTML='<option value="">All retained versions</option>'+versions.map(v=>`<option value="${esc(JSON.stringify([v.analyzer_prompt_version,v.judge_prompt_version]))}">${esc(v.analyzer_prompt_version)} / ${esc(v.judge_prompt_version)}</option>`).join('');
    }
    $('quality-version-control').hidden=!selection&&versions.length<2;
  }else{$('quality-version-control').hidden=true;}

  const ci=m=>!m||m.value===null||m.value===undefined?'<span class="na">N/A</span>':`${pct(m.value)} <span class="tiny">[${m.ci_low===null||m.ci_low===undefined?'—':(100*m.ci_low).toFixed(1)}–${m.ci_high===null||m.ci_high===undefined?'—':(100*m.ci_high).toFixed(1)}%]</span>`;
  const count=m=>!m||m.value===null||m.value===undefined?'<span class="na">N/A</span>':`${num(m.value,1)} <span class="tiny">[${m.ci_low===null||m.ci_low===undefined?'—':m.ci_low.toFixed(1)}–${m.ci_high===null||m.ci_high===undefined?'—':m.ci_high.toFixed(1)}]</span>`;
  const componentBlock=(name,c)=>{
    const cm=c.confusion_matrix||{};
    const direct=c.direct_observed||{};
    return `<div class="detail"><summary>${esc(name)} — corrected estimates with 95% CI (delta method, logit scale)</summary>
    <div class="metrics">
    <div class="metric"><span class="klabel">Precision · 95% CI</span><strong>${ci(c.precision)}</strong><span class="ksub">estimated vs human truth</span></div>
    <div class="metric"><span class="klabel">Recall · 95% CI</span><strong>${ci(c.recall)}</strong><span class="ksub">estimated vs human truth</span></div>
    <div class="metric"><span class="klabel">Specificity</span><strong>${ci(c.specificity)}</strong></div>
    <div class="metric"><span class="klabel">Accuracy</span><strong>${ci(c.accuracy)}</strong></div>
    <div class="metric"><span class="klabel">FPR</span><strong>${ci(c.false_positive_rate)}</strong></div>
    <div class="metric"><span class="klabel">FNR</span><strong>${ci(c.false_negative_rate)}</strong></div>
    <div class="metric"><span class="klabel">F1</span><strong>${ci(c.f1)}</strong></div>
    </div>
    <div class="table-wrap"><table class="table"><thead><tr><th scope="col">Estimated confusion matrix</th><th scope="col" class="num">Count · 95% CI</th></tr></thead><tbody>
    <tr><td>True positive</td><td class="num">${count(cm.true_positive)}</td></tr>
    <tr><td>False positive</td><td class="num">${count(cm.false_positive)}</td></tr>
    <tr><td>False negative</td><td class="num">${count(cm.false_negative)}</td></tr>
    <tr><td>True negative</td><td class="num">${count(cm.true_negative)}</td></tr>
    <tr><td>Determinable population</td><td class="num">${count(cm.determinable)}</td></tr>
    </tbody></table></div>
    <p class="tiny">Direct human-reviewed observations (no correction): ${num(direct.agreement)} agree · ${num(direct.disagreement)} disagree · ${num(direct.insufficient)} insufficient information, over ${num(direct.binary_labels)} binary blind labels. Insufficient-information labels are never counted as false; metrics condition on determinable ground truth.</p></div>`
  };
  const cognitiveBlock=(name,c)=>{
    const categories=['alert','no_alert','review'];
    return `<div class="detail"><summary>${esc(name)} · three-way PPI (95% CI)</summary>
    <div class="metrics"><div class="metric"><span class="klabel">Three-way accuracy</span><strong>${ci(c.accuracy)}</strong></div>
    ${categories.map(k=>`<div class="metric"><span class="klabel">${esc(k)} precision</span><strong>${ci(c.classes?.[k]?.precision)}</strong></div><div class="metric"><span class="klabel">${esc(k)} recall</span><strong>${ci(c.classes?.[k]?.recall)}</strong></div>`).join('')}</div>
    <div class="table-wrap"><table class="table"><thead><tr><th>Predicted / Human</th>${categories.map(k=>`<th>${esc(k)}</th>`).join('')}</tr></thead><tbody>${categories.map(k=>`<tr><th>${esc(k)}</th>${categories.map(t=>`<td>${count(c.confusion_matrix?.[k]?.[t])}</td>`).join('')}</tr>`).join('')}</tbody></table></div></div>`;
  };
  const statePill=s=>s==='complete'?'<span class="pill ok">complete</span>':s==='preliminary'?'<span class="pill warning">preliminary</span>':s==='unsupported'?'<span class="pill critical">unsupported</span>':'<span class="pill na">unavailable</span>';
  // Reviewed samples contributing to the SELECTED estimation period (the
  // coverage counters below are per guard; these aggregate the section).
  // Never rendered on a failed load — a missing payload is not zero.
  const periodCounters=guards.reduce((acc,g)=>{
    const cov=g.coverage||{},est=g.estimate||{};
    acc.reviewed+=(cov.reviewed||0);acc.blind+=(est.blind_labels||0);acc.pending+=(cov.pending||0);
    return acc;
  },{reviewed:0,blind:0,pending:0});
  const countersHtml=data?`<div class="counters"><div class="chip">Reviewed samples in estimation period<b>${num(periodCounters.reviewed)}</b></div><div class="chip">Blind labels feeding the estimates<b>${num(periodCounters.blind)}</b></div><div class="chip">Pending review in estimation period<b>${num(periodCounters.pending)}</b></div></div>`:'';
  $('quality-body').innerHTML=countersHtml+(guards.length?guards.map(g=>{
    const cov=g.coverage||{},est=g.estimate||{};
    const strata=(cov.strata||[]).map(s=>`${s.analyzer_decision}/${s.judge_decision}: ${num(s.census)} (${num(s.reviewed)} reviewed)`).join(' · ')||'—';
    const exclusions=Object.entries(cov.exclusions_by_reason||{}).map(([reason,count])=>`${num(count)} ${esc(reason)}`).join(', ')||'none';
    const versions=(cov.version_mix||[]).map(v=>`${num(v.count)} × ${esc(v.analyzer_prompt_version||'?')}/${esc(v.judge_prompt_version||'?')}`).join(', ')||'—';
    return `<div class="detail" open><summary>${pill(g.guard_type)} quality vs human ground truth ${statePill(cov.state)}</summary>
    <div class="counters">
    <div class="chip">Production assessments<b>${num(cov.assessments)}</b></div>
    <div class="chip">Judged assessments<b>${num(cov.judged_assessments)}</b></div>
    ${g.guard_type==='cognitive'?`<div class="chip">Completed production situations<b>${num(cov.completed_situations)}</b></div><div class="chip">Enrolled situations in cohort<b>${num(cov.enrolled_situations)}</b></div>`:''}
    <div class="chip">Eligible pairs (frame)<b>${num(cov.eligible_pairs)}</b></div>
    <div class="chip">Eligible population (live)<b>${num(cov.eligible_population)}</b></div>
    <div class="chip">Missing from frame (sweep lag)<b>${num(cov.frame_missing)}</b></div>
    <div class="chip">Selected<b>${num(cov.selected)}</b></div>
    <div class="chip">Reviewed<b>${num(cov.reviewed)}</b></div>
    <div class="chip">Pending review<b>${num(cov.pending)}</b></div>
    <div class="chip">Expired<b>${num(cov.expired)}</b></div>
    <div class="chip">Pre-cutover selected (architecture-restricted)<b>${num(cov.pre_cutover_selected)}</b></div>
    <div class="chip">Insufficient-information labels<b>${num(cov.insufficient_information_labels)}</b></div>
    <div class="chip">Post-reveal corrections (estimator keeps the blind label)<b>${num(cov.corrected_labels)}</b></div>
    <div class="chip">${g.guard_type==='cognitive'?'Non-blind or missing initial label':'Excluded for prior exposure (non-response)'}<b>${num(cov.prior_exposure_excluded)}</b></div>
    </div>
    <details class="metric-note" data-note-key="quality-${esc(g.guard_type)}"${metricNoteOpen(`quality-${g.guard_type}`)}><summary>About the sampling population</summary><p class="tiny">Population: ${g.guard_type==='cognitive'?'eligible retained Cognitive situations (latest judgment per assessment and situation)':'eligible binary analyzer–judge pairs (latest judgment per assessment)'} created since ${esc(new Date(data?.population_since||data?.since).toLocaleString())} — the bounded conversation-window architecture era (≤50-message day-scoped windows, deployed 2026-12-12). The review queue, coverage and estimator share this population. Pre-cutover selections stay in the frame for audit; superseded evaluations never enter the queue. Operational exclusions (never counted as errors): ${exclusions}.</p>
    <p class="tiny">Strata (analyzer/judge, census — reviewed): ${strata}. Version mix: ${versions}. Sampling policies: ${(cov.sampling_policy_versions||[]).map(esc).join(', ')||'—'}.</p>
    ${est.assumption?`<p class="caption">${esc(est.assumption)}</p>`:''}</details>
    ${(g.guard_type==='cognitive'?cognitiveBlock:componentBlock)('Analyzer',est.analyzer||{})}
    ${(g.guard_type==='cognitive'?cognitiveBlock:componentBlock)('Judge',est.judge||{})}
    ${g.guard_type==='cognitive'?`<p class="tiny">Insufficient information (estimated): ${ci(est.insufficient_information)} · Unlabeled strata: ${esc((est.empty_cells||[]).join(', ')||'none')}</p>`:''}
    </div>`
  }).join(''):'<p class="empty">Quality estimates are unavailable.</p>');
}
let qualityCognitiveMode=false;
function qualityScope(){
  if(!qualityCognitiveMode)return '';
  const guard=$('quality-guard-select').value||'cognitive';
  let scope='&guard_type='+encodeURIComponent(guard)+(guard==='newsletter'?'&analyzer_prompt_version=current':'');
  if(guard==='cognitive'&&$('quality-version-select').value){
    const [a,j]=JSON.parse($('quality-version-select').value);
    scope+='&analyzer_prompt_version='+encodeURIComponent(a)+'&judge_prompt_version='+encodeURIComponent(j);
  }
  return scope;
}
async function loadQualityEstimates(seq){
  // The estimation period is this section's own selector (default: the
  // bounded-window architecture era — the review queue's population), never
  // the dashboard-wide period selector.
  const r=await fetch('/api/debug/guard/admin/quality-estimates?period='+$('quality-period-select').value+qualityScope()).catch(()=>null);
  if(!r||!r.ok){if(seq===statsSeq)renderQuality(null);return}
  const d=await r.json();
  if(seq!==statsSeq)return;
  renderQuality(d);
}
async function reviewNextSample(){
  const meta=$('review-next-meta');if(meta)meta.textContent='';
  const r=await fetch('/api/debug/guard/admin/review-samples?status=selected&limit=1'+qualityScope());
  if(!r.ok){if(meta)meta.textContent='Review queue unavailable.';return}
  const d=await r.json();
  const next=(d.items||[])[0];
  if(!next){if(meta)meta.textContent='No pending blind reviews — the sample queue is fully reviewed.';return}
  const panel=$('quality-review-detail');panel.hidden=false;
  $('quality-review-detail-body').innerHTML='<p class="empty">Loading sample…</p>';
  panel.scrollIntoView({behavior:'smooth',block:'start'});
  const detail=await fetch('/api/debug/guard/admin/review-samples/'+encodeURIComponent(next.sample_id));
  if(detail.status===404){$('quality-review-detail-body').innerHTML='<p class="empty">Sample unavailable for review.</p>';return}
  if(!detail.ok){$('quality-review-detail-body').innerHTML=unavailable('representative review sample');return}
  // Immediate recalculation contract: a submitted label derives the
  // regression candidate synchronously (shown in the label status) and
  // refreshes the quality estimates and candidate list (computation on
  // read — no worker, no cache). The page then returns to the review
  // entry point so the next sample is one click away; the revealed panel
  // stays open below for inspection and post-reveal corrections.
  guardReviewRenderDetail(await detail.json(),$('quality-review-detail-body'),()=>{
    const stats=++statsSeq;loadQualityEstimates(stats);refreshRegressionCandidates();
    const meta=$('review-next-meta');if(meta)meta.textContent='Label saved.';
    $('review-next').scrollIntoView({behavior:'smooth',block:'center'});
  });
}
function renderValue(overview,ops){
  const latency=overview.sections?.latency||{};
  const notif=ops.sections?.notifications||{};
  const cards=[
    {label:'Parent notifications sent',value:notif.summary?notif.summary.sent:null,sub:'provider-accepted'},
    {label:'Median incident → first notification',value:latency.available?dur(latency.p50_s):null,sub:latency.available?`${num(latency.notified_incidents)} notified incidents`:'unavailable'},
  ];
  $('value-body').innerHTML=`<div class="metrics">${cards.map(c=>`<div class="metric"><span class="klabel">${esc(c.label)}</span><strong>${metricValue(c.value)}</strong><span class="ksub">${c.sub&&String(c.sub).includes('<')?c.sub:esc(c.sub)}</span></div>`).join('')}</div>
<details class="metric-note" data-note-key="parent-value"${metricNoteOpen('parent-value')}><summary>About parent notification metrics</summary><p class="tiny">Parent helpfulness feedback moved to “What did we learn from feedback?” (the centralized learning and feedback section). Sent = WhatsApp provider acceptance; no device-delivery or read receipts exist. Latency = incident creation → first provider-accepted send.</p></details>`;
}
// The centralized learning and feedback section (cognitive modes): three
// clearly-separated quality signals — human-confirmed analyzer
// correctness (Human Reviews), human-confirmed stage corrections
// (Learning by Cognitive Stage) and parent-perceived usefulness (Parent
// Feedback). Judge opinions stay in “Where might we be wrong?” — a
// judge suggestion is never a human confirmation, and a parent rating
// is never an analyzer-correctness label.
const STAGE_LABELS={identity:'Identity',reality:'Reality',mode:'Communication mode',harm_identification:'Harm identification',severity:'Severity',likelihood:'Likelihood',evidence:'Evidence selection',final:'Final decision'};
const CLASSIFICATION_LABELS={confirmed_correct:'Confirmed correct',confirmed_false_positive:'Confirmed false positives',confirmed_false_negative:'Confirmed false negatives',insufficient_information:'Insufficient information',incident_alert_confirmed:'Incident alerts confirmed',incident_false_positive:'Incident false positives'};
function learningLink(count,filters){
  const zero=count===0;
  const attrs=Object.entries(filters||{}).filter(([,v])=>v!==null&&v!==undefined&&v!=='').map(([k,v])=>`data-hf-${k}="${esc(v)}"`).join(' ');
  return `<button type="button" class="count-link${zero?' zero':''}"${zero?' disabled':''} data-human-feedback-drill data-hf-window="${esc($('judge-period').value)}"${attrs?' '+attrs:''}>${count.toLocaleString()}</button>`;
}
function renderLearning(overview,ops){
  const body=$('learning-body');
  const learning=overview.sections?.learning||{};
  const feedback=overview.sections?.feedback||{};
  if(!learning.available){body.innerHTML=`<p class="empty">Human feedback learning unavailable (${esc(learning.error||'cognitive modes only')}).</p>`;return}
  const s=learning.human_summary||{};
  const stages=learning.stage_corrections||[];
  const stageHtml=stages.map(st=>`<div class="chip" title="${esc(STAGE_LABELS[st.stage]||st.stage)} — reviewed units with human-confirmed corrections at this stage (judge suggestions excluded)"><b>${learningLink(st.situations,{stage:st.stage})}</b> ${esc(STAGE_LABELS[st.stage]||st.stage)} · ${num(st.corrections)} correction(s)</div>`).join('');
  const helpful=feedback.available?(feedback.helpful||0):null,notHelpful=feedback.available?(feedback.not_helpful||0):null;
  const parentFeedbackChip=(count,rating)=>`<b>${count===null?'<span class="na">N/A</span>':`<button type="button" class="count-link" data-parent-feedback-drill data-rating="${esc(rating)}" data-window="${esc($('judge-period').value)}">${count.toLocaleString()}</button>`}</b>`;
  // Pending/approved Gold candidate counts are scoped to the CURRENT
  // analyzer population (Cognitive + Newsletter) and clickable into the
  // candidate table with the same filters; legacy candidates stay
  // accessible through the candidate filters below.
  const byPopulation=(state.candidateSummary&&state.candidateSummary.by_population)||{};
  const currentPending=(byPopulation.current||{}).awaiting_approval;
  const currentApproved=(byPopulation.current||{}).approved;
  const goldChip=(count,status)=>count===null||count===undefined?'<b>—</b>':`<b><button type="button" class="count-link" data-gold-candidate-drill data-status="${esc(status)}" data-population="current" title="Open these candidates in the regression-candidate table (current analyzer population)">${count.toLocaleString()}</button></b>`;
  body.innerHTML=`
<h3>Human Reviews</h3>
<details class="metric-note" data-note-key="human-reviews"${metricNoteOpen('human-reviews')}><summary>About human reviews</summary><p class="tiny">Human-confirmed analyzer correctness — never judge opinions, never parent usefulness, never a representative sample (nothing here enters the accuracy estimates). Situation-level reviews (Cognitive Judge panels) and batch-level incident reviews are counted and presented SEPARATELY: an incident review confirms the incident's alert for the batch and never invents situation-level ground truth.</p></details>
<div class="counters">
<div class="chip">Reviewed situations<b>${learningLink(s.reviewed_situations,{level:'situation'})}</b></div>
<div class="chip">Confirmed correct decisions<b>${learningLink(s.confirmed_correct,{classification:'confirmed_correct'})}</b></div>
<div class="chip">Confirmed false positives<b>${learningLink(s.confirmed_false_positives,{classification:'confirmed_false_positive'})}</b></div>
<div class="chip">Confirmed false negatives<b>${learningLink(s.confirmed_false_negatives,{classification:'confirmed_false_negative'})}</b></div>
<div class="chip">Insufficient information<b>${learningLink(s.insufficient_information,{classification:'insufficient_information'})}</b></div>
<div class="chip">Reviewed units with stage corrections<b>${learningLink(s.units_with_stage_corrections,{stage:'any'})}</b></div>
<div class="chip">Pending Gold candidates · current analyzers${goldChip(currentPending,'awaiting_approval')}</div>
<div class="chip">Approved Gold candidates · current analyzers${goldChip(currentApproved,'approved')}</div>
</div>
<h4>Incident reviews · batch-level</h4>
<div class="counters">
<div class="chip">Incident reviews (batch)<b>${learningLink(s.incident_reviews,{level:'incident'})}</b></div>
<div class="chip">Incident alerts confirmed<b>${learningLink(s.incident_alerts_confirmed,{classification:'incident_alert_confirmed'})}</b></div>
<div class="chip">Incident false positives<b>${learningLink(s.incident_false_positives,{classification:'incident_false_positive'})}</b></div>
</div>
<h3>Learning by cognitive stage</h3>
<details class="metric-note" data-note-key="stage-learning"${metricNoteOpen('stage-learning')}><summary>About stage corrections</summary><p class="tiny">Human-confirmed corrections per stage — judge-suggested corrections are shown separately inside each investigation panel and never counted here. Click a stage to open the situations with the original analyzer decision, the judge opinion when available, and the human-approved correction.</p></details>
<div class="counters">${stageHtml||'<p class="empty">No stage corrections recorded in this period.</p>'}</div>
<h3>Parent Feedback</h3>
<details class="metric-note" data-note-key="parent-feedback"${metricNoteOpen('parent-feedback')}><summary>About parent feedback</summary><p class="tiny">Parent-perceived notification usefulness — never an analyzer-correctness label and never ground truth; a negative rating does not become a false positive. Click a count to investigate the underlying incidents (conversation, analyzer outputs, the actual notification, the Cognitive Judge evaluation and the operator review form).</p></details>
<div class="counters">
<div class="chip">Helpful feedback${parentFeedbackChip(helpful,'helpful')}</div>
<div class="chip">Not-helpful feedback${parentFeedbackChip(notHelpful,'not_helpful')}</div>
<div class="chip">Marked helpful<b>${feedback.available?pct(feedback.helpful_share):'<span class="na">N/A</span>'}</b> of submitted ratings</div>
<div class="chip">Parent feedback response rate<b>${feedback.available?pct(feedback.response_rate):'<span class="na">N/A</span>'}</b> ${feedback.available?`(${num(feedback.feedback_rated)} of ${num(feedback.feedback_eligible_sent)} feedback-enabled sends rated)`:''}</div>
</div>`;
}
let humanFeedbackFilters=null,humanFeedbackCursor=null,humanFeedbackItems=[],humanFeedbackSeq=0;
async function loadHumanFeedback(filters,append=false){
  if(!append){humanFeedbackFilters=filters||{};humanFeedbackCursor=null;humanFeedbackItems=[];humanFeedbackSeq++}
  const active=humanFeedbackFilters||{},seq=humanFeedbackSeq;
  const q=new URLSearchParams({window:active.window||$('judge-period').value,limit:50});
  if(active.classification)q.set('classification',active.classification);
  if(active.stage)q.set('stage',active.stage);
  if(active.source)q.set('source',active.source);
  if(active.level)q.set('level',active.level);
  if(append&&humanFeedbackCursor){q.set('before_reviewed_at',humanFeedbackCursor.reviewed_at);q.set('before_unit_id',humanFeedbackCursor.unit_id)}
  const r=await fetch('/api/debug/guard/admin/overview/human-feedback?'+q);
  if(!r.ok){if(!append&&seq===humanFeedbackSeq)$('human-feedback-list').innerHTML=unavailable('human feedback list');return}
  const d=await r.json();
  if(seq!==humanFeedbackSeq)return;
  humanFeedbackItems=append?humanFeedbackItems.concat(d.items||[]):(d.items||[]);
  humanFeedbackCursor=d.next_cursor;
  const titleBits=['Human feedback'];
  if(active.level==='situation')titleBits.push('situation-level');
  if(active.level==='incident')titleBits.push('batch-level incident reviews');
  if(active.classification)titleBits.push(CLASSIFICATION_LABELS[active.classification]||active.classification);
  if(active.stage)titleBits.push(STAGE_LABELS[active.stage]||active.stage);
  if(active.source)titleBits.push(active.source==='cognitive_judge'?'Cognitive Judge reviews':'Incident reviews');
  titleBits.push(d.window==='all'?'all retained':d.window);
  $('human-feedback-title').textContent=titleBits.join(' · ');
  $('human-feedback-browser').hidden=false;
  const correctionText=sc=>sc?Object.entries(sc).map(([stage,items])=>`${STAGE_LABELS[stage]||stage}: ${items.map(item=>item.harm_id?`${item.harm_id} ${JSON.stringify(item.expected)}`:JSON.stringify(item.expected)).join('; ')}`).join(' · '):'—';
  const rows=humanFeedbackItems.map(x=>`<tr class="clickable"${x.evaluation_id?` data-judge-evaluation-id="${esc(x.evaluation_id)}"`:` data-incident-id="${esc(x.incident_id)}" data-assessment-id="${esc(x.assessment_id||'')}"`} title="Open the investigation for this reviewed unit"><td>${fmt(x.reviewed_at)}</td><td>${x.kind==='situation'?'Situation':'Incident'}</td><td>${x.source==='cognitive_judge'?'Cognitive Judge':'Incident review'}</td><td>${cell(x.child_name)}</td><td>${x.kind==='situation'?`<span class="mono">${esc(x.situation_key||'')}</span>`:'—'}</td><td>${cell(x.analyzer_decision)}</td><td>${x.judge_decision?cell(x.judge_decision):'<span class="na">N/A</span>'}</td><td>${x.human_decision?cell(x.human_decision):esc(x.verdict)}</td><td>${pill(x.classification,CLASSIFICATION_LABELS[x.classification]||x.classification)}</td><td class="summary" title="${esc(correctionText(x.stage_corrections))}">${esc(correctionText(x.stage_corrections))}</td></tr>`);
  $('human-feedback-list').innerHTML=rows.length?table(['Reviewed at','Level','Source','Child','Situation','Analyzer decision','Judge opinion','Human correction','Classification','Stage corrections'],rows,{tall:true}):'<p class="empty">No reviewed units match.</p>';
  $('human-feedback-more').hidden=!humanFeedbackCursor;
  $('human-feedback-meta').textContent=`${d.total_matching} reviewed unit(s); showing ${humanFeedbackItems.length}. Units are deduplicated (latest review per unit); the count always equals the drill-down. Insufficient-information reviews confirm nothing.`;
  if(!append)$('human-feedback-browser').scrollIntoView({behavior:'smooth',block:'nearest'});
}
let parentFeedbackCursor=null,parentFeedbackItems=[],parentFeedbackSeq=0,parentFeedbackFilters=null;
async function loadParentFeedback(filters,append=false){
  if(!append){parentFeedbackFilters=filters||{};parentFeedbackCursor=null;parentFeedbackItems=[];parentFeedbackSeq++}
  const active=parentFeedbackFilters||{},seq=parentFeedbackSeq;
  const q=new URLSearchParams({window:active.window||$('judge-period').value,limit:50});
  if(active.rating)q.set('rating',active.rating);
  if(append&&parentFeedbackCursor){q.set('before_created_at',parentFeedbackCursor.created_at);q.set('before_key',parentFeedbackCursor.key)}
  const r=await fetch('/api/debug/guard/admin/overview/parent-feedback?'+q);
  if(!r.ok){if(!append&&seq===parentFeedbackSeq)$('parent-feedback-list').innerHTML=unavailable('parent feedback list');return}
  const d=await r.json();
  if(seq!==parentFeedbackSeq)return;
  parentFeedbackItems=append?parentFeedbackItems.concat(d.items||[]):(d.items||[]);
  parentFeedbackCursor=d.next_cursor;
  $('parent-feedback-title').textContent=`Parent feedback${active.rating?' · '+active.rating.replace('_','-'):''} · ${d.window==='all'?'all retained':d.window}`;
  $('parent-feedback-browser').hidden=false;
  const ratingPill=v=>v==='helpful'?'<span class="pill ok">helpful</span>':v==='not_helpful'?'<span class="pill critical">not helpful</span>':'<span class="pill na">N/A</span>';
  const rows=parentFeedbackItems.map(x=>`<tr${x.incident_id?` class="clickable" data-incident-id="${esc(x.incident_id)}" data-assessment-id="${esc(x.assessment_id||'')}" title="Open the incident investigation for the EXACT rated assessment: conversation, analyzer outputs, the actual notification, the Cognitive Judge evaluation and the operator review form"`:''}><td>${fmt(x.created_at)}</td><td>${ratingPill(x.rating)}</td><td>${cell(x.guardian_name)}</td><td>${cell(x.child_name)}</td><td>${pill(x.guard_type)}</td><td>${x.incident_id?`<span class="mono" title="${esc(x.incident_id)}">${esc(String(x.incident_id).slice(0,8))}…</span>`:'<span class="na">no incident</span>'}</td><td>${x.assessment_id?`<span class="mono">${esc(String(x.assessment_id).slice(0,8))}…</span>`:'—'}</td></tr>`);
  $('parent-feedback-list').innerHTML=rows.length?table(['Rated at','Rating','Parent','Child','Stream','Incident','Assessment'],rows):'<p class="empty">No parent feedback records match.</p>';
  $('parent-feedback-more').hidden=!parentFeedbackCursor;
  $('parent-feedback-meta').textContent=`${d.total_matching} parent rating(s); showing ${parentFeedbackItems.length}. Parent feedback is perceived usefulness — never analyzer correctness, never ground truth.`;
  if(!append)$('parent-feedback-browser').scrollIntoView({behavior:'smooth',block:'nearest'});
}
function renderEconomics(overview,ops){
  const costs=ops.sections?.ai_costs||{},health=ops.health;
  const period=periodSub();
  const calendar=costs.available?(costs.calendar||{}):{};
  const today=calendar.today||{},mtd=calendar.month_to_date||{};
  const ge=costs.guard_user_economics||{};
  const projectionNote=`7-day window · ${num(ge.children)} children · ${num(ge.child_days)} child-days${ge.unknown_cost_calls?' · incomplete pricing':''}`;
  let issues;
  if(!health){
    issues={label:'Operational issues',value:null,cls:'',sub:'health monitoring unavailable — not reported as healthy'};
  }else if(health.status==='healthy'){
    issues={label:'Operational issues',value:'None',cls:'good',sub:'all monitored systems operating normally'};
  }else{
    const count=(health.issues||[]).length;
    issues={label:'Operational issues',value:count?String(count):'—',cls:'bad',sub:`${esc(health.status)} — see `+'<a href="/debug/guard/admin">Operations Center</a>'};
  }
  // Guard-scoped connectivity (the same population as the hero's
  // Connected users: monitored children with an active guardian link —
  // the admin account and WFM-only users excluded from both counts).
  const mon=overview.sections?.monitoring||{};
  const monitoring=mon.available!==false&&mon.guard_users!=null?`${mon.connected_users} of ${mon.guard_users} connected`:null;
  const cards=[
    {label:'Total AI cost — today (UTC)',value:costs.available?usd(today.total_cost_usd):null,sub:'list-price estimate · calendar day'},
    {label:'Total AI cost — month to date',value:costs.available?usd(mtd.total_cost_usd):null,sub:'list-price estimate · UTC month'},
    {label:'Projected monthly AI cost — all accounts',value:costs.available?usd(costs.monthly_run_rate_usd):null,sub:'projection — 7-day trailing run rate ×30, not an expense'},
    {label:'Guard AI cost — today (UTC)',value:costs.available?usd(today.guard_cost_usd):null,sub:'Guard pipeline operations'},
    {label:'Guard AI cost — month to date',value:costs.available?usd(mtd.guard_cost_usd):null,sub:'Guard pipeline operations'},
    {label:'Projected monthly Guard AI cost per teenager',value:costs.available?usd(ge.projected_total_monthly_per_child_usd):null,sub:projectionNote+' · including attributed media'},
    {label:'Projected monthly Guard pipeline cost per teenager',value:costs.available?usd(ge.projected_pipeline_monthly_per_child_usd):null,sub:projectionNote+' · excluding media'},
    {label:'Guard pipeline cost per attributed account — month to date',value:costs.available?usd(mtd.guard_cost_per_active_child_usd):null,sub:costs.available?`attributed month-to-date cost ÷ ${num(mtd.active_guard_children)} attributed accounts`:'unavailable'},
    {label:'Unattributed Guard and media cost — last 7 days',value:costs.available?usd(ge.unattributed_cost):null,sub:'not allocated to the per-teen projections'},
    {label:'Analyzed batches',value:costs.available?num(mtd.guard_batches):null,sub:costs.available?`month to date · today ${num(today.guard_batches)} · cognitive batch markers`:'unavailable'},
    {label:'Actual model calls',value:costs.available?num(mtd.guard_model_calls):null,sub:costs.available?`Guard pipeline · today ${num(today.guard_model_calls)}`:'unavailable'},
    {label:'Average cost per batch',value:costs.available?usd(mtd.guard_cost_per_batch_usd):null,sub:'month-to-date Guard pipeline cost ÷ analyzed batches'},
    {label:'Total AI cost',value:costs.available?usd(costs.overview?.total_cost_usd):null,sub:`list-price estimate · ${esc(period)}`},
    
    issues,
    {label:'Current monitoring health',value:monitoring,sub:monitoring!=null?'connected Guard-enrolled children · current':'monitoring status unavailable'},
  ];
  $('economics-body').innerHTML=`<div class="metrics">${cards.map(c=>`<div class="metric${c.cls?' '+c.cls:''}"><span class="klabel">${esc(c.label)}</span><strong>${metricValue(c.value)}</strong><span class="ksub">${c.sub&&String(c.sub).includes('<')?c.sub:esc(c.sub)}</span></div>`).join('')}</div>
<details class="metric-note" data-note-key="economics"${metricNoteOpen('economics')}><summary>About these costs</summary><p class="tiny">Costs are list-price estimates from the AI usage ledger, not provider invoices or extrapolated run rates. Calendar windows are UTC (today = UTC calendar day; month to date = UTC month start). Guard pipeline costs include pseudonymization, analyzers, incident matcher and judges, not WFM or media. Monthly per-teen projections use the last 7 days of known attributed spend divided by enrolled and provisioned child-days ×30 (at least 3 UTC days with Guard activity). Quiet days count; new enrollments contribute partial exposure. Unpriced calls make the estimate incomplete; unattributed media is tracked separately, not silently allocated. The month-to-date per-active-teen card is an observed average, not a projection. Per-batch averages divide Guard pipeline cost by cognitive batch markers. Detailed diagnostics stay in the <a href="/debug/guard/admin">Operations Center</a>.</p></details>`;
}
// Stale-response guards: every loader captures the sequence of the load that
// started it and discards its render when a newer period/filter/drill-down
// superseded it, so responses from different reporting periods are never
// mixed. The agreement matrices guard themselves on the echoed period.
let overviewSeq=0,statsSeq=0,incidentSeq=0;
function renderPeriodBadges(){
  const label=periodLabel();
  $('discovery-period').textContent=label;
  $('uncertainty-period').textContent=label;
  // The quality badge follows the section's own estimation period, not the
  // dashboard period.
  $('quality-period').textContent=qualityPeriodLabel();
  $('value-period').textContent=label;
  $('economics-period').textContent=label;
}
async function loadOverview(seq){
  const r=await fetch('/api/debug/guard/admin/overview?period='+$('judge-period').value);
  if(!r.ok){if(seq===overviewSeq)$('sub').textContent=r.status===401?'Admin access denied':'Overview failed ('+r.status+')';return}
  const d=await r.json();
  if(seq!==overviewSeq)return;
  state.overviewSnapshot=d;
  renderOverviewDiscovery(d);
  renderDetail(d);
  renderLearning(d,state.opsSnapshot||{sections:{}});
  renderValue(d,state.opsSnapshot||{sections:{}});
  renderHero(d,state.opsSnapshot||{sections:{}});
  $('sub').textContent=`Product snapshot · ${labelForPeriod(d.period)}`;
}
// The active judge surface follows the process analysis mode (constant
// per deployment): the situation-level Cognitive Judge matrix in
// cognitive modes, the binary matrices otherwise. Keyed on
// (mode, period, load cycle) so every load refreshes exactly once even
// though both the overview and ops snapshots re-render this section.
let overviewJudgeKey=null;
function renderOverviewDiscovery(d){
  const cognitiveMode=d.analysis_mode==='cognitive'||d.analysis_mode==='cognitive_shadow';
  // Cognitive modes: the situation-level Cognitive Judge agreement
  // matrix replaces the legacy binary matrices (cognitive batches are
  // never enrolled for the Security/Exposure judges) and the binary PPI
  // quality estimates (cognitive populations have no judge-based
  // coverage). Everything else stays focused on outcomes, parent
  // feedback, monitoring health and economics. Legacy/universal modes
  // keep the full sections (historical data preserved).
  $('uncertainty').hidden=false;
  $('judge-binary-toolbar').hidden=cognitiveMode;
  $('judge-agreement').hidden=cognitiveMode;
  $('cognitive-judge-agreement').hidden=!cognitiveMode;
  const key=(cognitiveMode?'cognitive':'binary')+':'+$('judge-period').value+':'+overviewSeq;
  if(overviewJudgeKey!==key){
    overviewJudgeKey=key;
    if(cognitiveMode){
      setAgreementGuards([]);
      loadCognitiveJudgeAgreement();
    }else{
      setAgreementGuards(['security','exposure','newsletter']);
      loadJudgeAgreement();
    }
  }
  $('quality').hidden=false;
  $('quality-guard-control').hidden=!cognitiveMode;
  if(qualityCognitiveMode!==cognitiveMode){
    qualityCognitiveMode=cognitiveMode;
    loadQualityEstimates(++statsSeq);
  }
  // The centralized learning section exists only in cognitive modes;
  // legacy modes keep the original candidate-only presentation.
  $('learning-body').hidden=!cognitiveMode;
  $('candidates-caption').hidden=cognitiveMode;
  renderCognitiveTaxonomy(cognitiveMode?(d.sections?.cognitive||{available:false}):{available:false},cognitiveMode);
  if(cognitiveMode){
    const ops=state.opsSnapshot;
    renderNewsletterSummary(ops?.sections?.newsletter_v2,ops?.period===$('judge-period').value);
  }
  renderCategories(d.sections?.categories||{available:false},cognitiveMode);
}
function labelForPeriod(p){return PERIOD_LABELS[p]||p}
async function loadOpsSnapshot(seq){
  const r=await fetch('/api/debug/guard/admin?period='+$('judge-period').value);
  if(!r.ok){if(seq!==overviewSeq)return;state.opsSnapshot=null;if(state.overviewSnapshot)renderOverviewDiscovery(state.overviewSnapshot);renderValue(state.overviewSnapshot||{sections:{}},{sections:{}});renderEconomics(state.overviewSnapshot||{sections:{}},{sections:{}});renderHero(state.overviewSnapshot||{sections:{}},{sections:{}});return}
  const d=await r.json();
  if(seq!==overviewSeq)return;
  state.opsSnapshot=d;
  if(state.overviewSnapshot)renderOverviewDiscovery(state.overviewSnapshot);
  renderValue(state.overviewSnapshot||{sections:{}},d);
  renderEconomics(state.overviewSnapshot||{sections:{}},d);
  renderHero(state.overviewSnapshot||{sections:{}},d);
}
let candidateFilters=null,candidateCursor=null,candidateItems=[];
let candidateSeq=0,candidateLoadSeq=0,candidateDecisionsEnabled=true;
const CANDIDATE_STATUS_PILLS={awaiting_approval:'<span class="pill warning">awaiting approval</span>',approved:'<span class="pill ok">approved</span>',conflict:'<span class="pill critical">conflict</span>',in_gold:'<span class="pill good">in Gold</span>',rejected:'<span class="pill closed">rejected</span>',no_candidate:'<span class="pill na">no candidate</span>',unavailable:'<span class="pill na">unavailable</span>'};
function candidateGroundTruthText(gt){
  if(!gt)return '<span class="na">—</span>';
  const parts=[esc(String(gt.situation_decision??gt.decision))];
  if(gt.category)parts.push('category '+esc(gt.category));
  if(gt.child_role)parts.push('child role '+esc(gt.child_role));
  if(gt.stage_expectations&&Object.keys(gt.stage_expectations).length)parts.push(Object.keys(gt.stage_expectations).length+' stage correction(s)');
  if(gt.source)parts.push('<span class="tiny">('+esc(gt.source)+')</span>');
  return parts.join(' · ')
}
async function loadRegressionCandidates(append=false){
  // Stale-response guard: every load (filter change, pagination, decision
  // or auto-refresh) captures its sequence; responses from a superseded
  // load are discarded so old results never overwrite newer ones.
  const seq=++candidateLoadSeq;
  if(!append){candidateFilters={guard_type:$('candidate-guard-filter').value,status:$('candidate-status-filter').value,source:$('candidate-source-filter').value,population:$('candidate-population-filter').value};candidateCursor=null;candidateItems=[]}
  const q=new URLSearchParams({limit:50});
  if(candidateFilters.guard_type)q.set('guard_type',candidateFilters.guard_type);
  if(candidateFilters.status)q.set('status',candidateFilters.status);
  if(candidateFilters.source)q.set('source',candidateFilters.source);
  if(candidateFilters.population)q.set('population',candidateFilters.population);
  if(append&&candidateCursor){q.set('before_reviewed_at',candidateCursor.reviewed_at);q.set('before_evaluation_id',candidateCursor.evaluation_id)}
  const r=await fetch('/api/debug/guard/admin/regression-candidates?'+q);
  if(seq!==candidateLoadSeq)return;
  if(!r.ok){$('candidate-list').innerHTML=unavailable('regression candidates');$('candidate-summary').innerHTML='';return}
  const d=await r.json();
  if(seq!==candidateLoadSeq)return;
  candidateItems=append?candidateItems.concat(d.items||[]):(d.items||[]);
  candidateCursor=d.next_cursor;
  candidateDecisionsEnabled=d.decisions_enabled!==false;
  const s=d.summary||{};
  state.candidateSummary=s;
  // The learning section's Gold-candidate chips read the same summary's
  // per-population counts (one source — never a second count that could
  // drift), so they re-render whenever the candidates refresh.
  if(state.overviewSnapshot&&(state.overviewSnapshot.analysis_mode==='cognitive'||state.overviewSnapshot.analysis_mode==='cognitive_shadow'))renderLearning(state.overviewSnapshot,state.opsSnapshot||{sections:{}});
  const bySource=s.by_source||{};
  $('candidate-summary').innerHTML=`<div class="counters"><div class="chip">Awaiting approval<b>${num(s.awaiting_approval)}</b></div><div class="chip">Approved<b>${num(s.approved)}</b></div><div class="chip">Conflicts / requires clarification<b>${num(s.conflicts)}</b></div><div class="chip">Already represented in Gold<b>${num(s.in_gold)}</b></div><div class="chip">Rejected or unavailable<b>${num(s.rejected_or_unavailable)}</b></div><div class="chip">From investigations<b>${num(bySource.investigation)}</b></div><div class="chip">From representative reviews<b>${num(bySource.representative)}</b></div><div class="chip">From incident reviews<b>${num(bySource.incident_review)}</b></div><div class="chip">From Cognitive Judge reviews<b>${num(bySource.cognitive_judge)}</b></div></div>`;
  const rows=candidateItems.map(x=>{
    const statusHtml=CANDIDATE_STATUS_PILLS[x.status]||esc(x.status);
    const sourceHtml=(x.sources||[x.source]).map(source=>source==='representative'?'<span class="pill exposure">representative</span>':source==='incident_review'?'<span class="pill critical">incident review</span>':source==='cognitive_judge'?'<span class="pill security">cognitive judge</span>':'<span class="pill security">investigation</span>').join(' ');
    const actions=x.human_ground_truth?(candidateDecisionsEnabled?`<button type="button" class="btn" data-candidate-decision="approved" data-evaluation-id="${esc(x.evaluation_id)}">Approve</button> <button type="button" class="btn" data-candidate-decision="rejected" data-evaluation-id="${esc(x.evaluation_id)}">Reject</button>`:'<span class="tiny">decisions disabled pending retention approval</span>'):'';
    return `<tr class="clickable"${x.evaluation_id?` data-judge-evaluation-id="${esc(x.evaluation_id)}"`:''} title="Open the investigation panel for this validation"><td>${fmt(x.reviewed_at)}</td><td>${pill(x.guard_type)}</td><td>${sourceHtml}</td><td>${cell(x.analyzer_decision)}</td><td>${cell(x.judge_decision)}</td><td>${candidateGroundTruthText(x.human_ground_truth)}</td><td>${(x.failure_categories||[]).map(esc).join(', ')||'—'}</td><td>${statusHtml}${x.status_reason?`<div class="tiny">${esc(x.status_reason)}</div>`:''}</td><td>${actions}</td></tr>`
  });
  $('candidate-list').innerHTML=rows.length?table(['Reviewed at','Guard','Source','Analyzer decision','Judge decision','Human ground truth','Failure category','Status','Actions'],rows,{tall:true}):'<p class="empty">No regression candidates match these filters.</p>';
  $('candidate-more').hidden=!candidateCursor;
  const gold=d.gold_source||{};
  $('candidates-footnote').textContent=gold.available?`Gold-membership statuses are indicative — derived from the deployed canonical Gold file (sha256 ${String(gold.sha256||'').slice(0,12)}…), which may lag the repository. The export/merge flow is authoritative.`:'Gold-membership statuses are unavailable (no readable canonical Gold file) — never treated as in-Gold without verification.';
  $('candidates-meta').textContent=`${candidateItems.length} candidate(s) shown`;
}
function refreshRegressionCandidates(){
  const seq=++candidateSeq;
  loadRegressionCandidates().then(()=>{if(seq===candidateSeq)$('candidates-meta').textContent+=` · refreshed ${new Date().toLocaleTimeString()}`});
}
async function decideRegressionCandidate(evaluationId,decision){
  const r=await fetch('/api/debug/guard/admin/regression-candidates/'+encodeURIComponent(evaluationId)+'/decision',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({decision})});
  if(!r.ok){let detail='Decision could not be saved.';try{detail=(await r.json()).detail||detail}catch{}$('candidates-meta').textContent=detail;return}
  await loadRegressionCandidates();
  $('candidates-meta').textContent=decision==='approved'?'Candidate approved for promotion — not yet in Gold; merge it via the export workflow.':'Candidate rejected.';
}
let incidentFilters=null,incidentCursor=null,incidentItems=[];
const categoryLabel=v=>String(v||'').replace(/_/g,' ');
async function loadIncidents(filters,append=false){
  if(!append){incidentFilters=filters;incidentCursor=null;incidentItems=[];incidentSeq++}
  const active=incidentFilters||{},seq=incidentSeq;
  const q=new URLSearchParams({window:active.window||'all',limit:50});
  if(active.alert_type)q.set('alert_type',active.alert_type);
  if(active.status)q.set('status',active.status);
  if(active.category)q.set('category',active.category);
  if(active.category_group)q.set('category_group',active.category_group);
  if(append&&incidentCursor){q.set('before_created_at',incidentCursor.created_at);q.set('before_id',incidentCursor.id)}
  const r=await fetch('/api/debug/guard/admin/overview/incidents?'+q);
  if(!r.ok){if(!append&&seq===incidentSeq)$('incident-list').innerHTML=unavailable('incident list');return}
  const d=await r.json();
  if(seq!==incidentSeq)return;
  incidentItems=append?incidentItems.concat(d.items||[]):(d.items||[]);
  incidentCursor=d.next_cursor;
  $('incident-title').textContent=`Incidents${d.alert_type?' · '+d.alert_type:''}${d.category?' · category: '+categoryLabel(d.category):''}${d.category_group?' · '+categoryLabel(d.category_group):''}${d.status?' · '+d.status:''} · ${d.window==='all'?'all retained':d.window}`;
  $('incident-browser').hidden=false;
  const rows=incidentItems.map(x=>`<tr class="clickable" data-incident-id="${esc(x.id)}" title="Open the stored conversation, reasoning and notification for this incident"><td>${fmt(x.created_at)}</td><td class="mono" title="${esc(x.id)}">${esc(String(x.id||'').slice(0,8))}</td><td>${pill(x.alert_type)}</td><td>${x.category?esc(categoryLabel(x.category)):'<span class="na">Unclassified</span>'}</td><td>${cell(x.child_name)}</td><td>${pill(x.closed_at?'closed':'open')}</td><td class="num">${num(x.notification_version)}</td><td>${x.related_incident_id?'recurrence':'—'}</td><td class="num">${num(x.assessment_count)}</td><td class="num">${num(x.evidence_count)}</td><td>${ago(x.last_seen_at)||'—'}</td><td class="summary" title="${esc(x.summary)}">${esc(x.summary)}</td></tr>`);
  $('incident-list').innerHTML=rows.length?table(['Created','ID','Type','Category','Child','Status','Notified v','Recurrence','Assessments','Evidence','Last seen','Summary'],rows):'<p class="empty">No incident records match.</p>';
  $('incident-more').hidden=!incidentCursor;
  $('incident-meta').textContent=`${d.total_matching} matching incident record(s); showing ${incidentItems.length}. Counts are unique incident records, not assessments.`;
  if(!append)$('incident-browser').scrollIntoView({behavior:'smooth',block:'nearest'});
}
// Incident detail: one row per stored message, evidence highlighted,
// rendered from the incident's analysis window — the same window the
// analyzer saw. Closing the panel keeps the incident list and the
// selected reporting period untouched.
let incidentDetailSeq=0;
async function loadIncidentDetail(incidentId,focusAssessmentId){
  const seq=++incidentDetailSeq;
  const panel=$('incident-detail');
  panel.hidden=false;
  $('incident-detail-body').innerHTML='<p class="empty">Loading incident detail…</p>';
  panel.scrollIntoView({behavior:'smooth',block:'nearest'});
  const r=await fetch('/api/debug/guard/admin/overview/incidents/'+encodeURIComponent(incidentId));
  if(seq!==incidentDetailSeq)return;
  if(!r.ok){$('incident-detail-body').innerHTML=r.status===404?'<p class="empty">Incident not found.</p>':unavailable('incident detail');return}
  const d=await r.json();
  if(seq!==incidentDetailSeq)return;
  incidentDetailId=incidentId;
  incidentDetailData=d;
  // Investigations opened from a specific feedback record (a parent
  // rating or a reviewed unit) select the EXACT associated assessment,
  // never the default first one — the review form and the messages
  // target what was actually rated/reviewed.
  incidentDetailFocusAssessment=focusAssessmentId||null;
  const inc=d.incident||{};
  $('incident-detail-title').textContent=`Incident ${String(inc.id||'').slice(0,8)}${inc.alert_type?' · '+inc.alert_type:''}`;
  const messages=(d.messages||[]).map(m=>`<div class="imsg${m.evidence?' evidence':''}"><div class="imsg-head"><span>${esc(m.sender_name||m.sender_id||'Unknown sender')}${m.direction==='outbound'?' · sent by child':''}${m.evidence?' · <b>Evidence</b>':''}</span><span>${fmt(m.timestamp)}</span></div><div>${m.text?esc(m.text):`<span class="na">${esc(m.message_type||'text')} message — no text content</span>`}</div></div>`).join('');
  const harms=a=>(a.cognitive_harms||[]).map(h=>`<span class="pill warning">${esc(h.harm_id||'?')} · ${esc(h.severity||'?')} / ${esc(h.likelihood||'?')}</span>`).join(' ');
  const assessments=(d.assessments||[]).map((a,i)=>`<div class="detail" open><summary>Assessment ${i+1} · ${fmt(a.created_at)}${a.cognitive_status?` · ${esc(a.cognitive_status)}`:''}${a.cognitive_policy_decision?` · policy: ${esc(a.cognitive_policy_decision)}`:''}</summary><p>${esc(a.summary||'')}</p>${a.reason?`<p class="tiny">${esc(a.reason)}</p>`:''}${harms(a)?`<p class="tiny">Detected harms (id · severity / likelihood): ${harms(a)}</p>`:''}<p class="tiny">${esc(a.model||'—')} · ${esc(a.prompt_version||'—')} · evidence ${num(a.evidence_count)} of ${num(a.input_count)} input messages${a.category?` · category ${esc(categoryLabel(a.category))}`:''}${a.child_role?` · child role ${esc(a.child_role)}`:''}</p></div>`).join('');
  const notifications=(d.notifications||[]).map(n=>`<div class="detail"><summary>${pill(n.status)} ${esc(n.kind||'notification')} · ${fmt(n.executed_at||n.execute_at_utc)}</summary><p class="tiny">Template ${esc(n.template_name||'—')} (${esc(n.template_language||'—')}) to guardian ${esc(String(n.guardian_user_id||'').slice(0,8))}…${n.provider_message_id?` · provider message ${esc(String(n.provider_message_id).slice(0,16))}…`:''}${n.error?` · error: ${esc(n.error)}`:''}</p>${(n.template_body_params||[]).length?`<div class="caption">${(n.template_body_params||[]).map(esc).join(' · ')}</div>`:''}</div>`).join('');
  // Cognitive Judge evaluations of the incident's situations — judge
  // opinions (never human-confirmed correctness), clickable into the
  // shared situation investigation panel.
  const judgments=(d.cognitive_judgments||[]).map(j=>`<tr class="clickable" data-judge-evaluation-id="${esc(j.evaluation_id)}" title="Open the situation investigation panel"><td>${fmt(j.created_at)}</td><td class="mono">${esc(j.situation_key||'—')}</td><td>${cell(j.analyzer_decision)}</td><td>${cell(j.final_judgment)}</td><td>${j.final_agreement?'<span class="pill ok">agree</span>':'<span class="pill warning">disagree</span>'}</td><td>${(j.responsible_stages||[]).map(esc).join(', ')||'—'}</td><td>${pill(j.status)}</td></tr>`).join('');
  const judgmentsBlock=judgments?`<h3>Cognitive Judge evaluation · judge opinions</h3>${table(['Judged at','Situation','Analyzer decision','Judge judgment','Agreement','Responsible stages','Status'],judgments)}<p class="tiny">Judge opinions, never human-confirmed correctness. Click a row to open the situation investigation panel.</p>`:'';
  const chips=[
    `<div class="chip">${inc.alert_type==='security'?'Security':inc.alert_type==='exposure'?'Exposure':'Newsletter'} incident<b>${pill(inc.closed_at?'closed':'open')}</b></div>`,
    `<div class="chip">Category<b>${inc.category?esc(categoryLabel(inc.category)):'Unclassified'}</b></div>`,
    `<div class="chip">Child<b>${cell(inc.child_name)}</b></div>`,
    `<div class="chip">Chat<b class="mono">${esc(inc.chat_name||inc.chat_id||'—')}</b></div>`,
    `<div class="chip">Created (last evidence)<b>${fmt(inc.created_at)}</b></div>`,
    `<div class="chip">Last seen<b>${fmt(inc.last_seen_at)}</b></div>`,
    `<div class="chip">Notified<b>version ${num(inc.notification_version)}</b></div>`,
  ];
  $('incident-detail-body').innerHTML=`<div class="counters">${chips.join('')}</div>
<p>${esc(inc.summary||'')}</p>
${(d.related_incidents||[]).length>1?`<h3>Escalation history</h3>${(d.related_incidents||[]).map(x=>`<p class="tiny">${fmt(x.created_at)} · ${pill(x.closed_at?'closed':'open')} · notified v${num(x.notification_version)}${x.id===inc.id?' · <b>this incident</b>':''}${x.related_incident_id?' · recurrence':''} — ${esc(x.summary)}</p>`).join('')}`:''}
<h3>Conversation · analysis window (evidence highlighted)</h3>
${messages||'<p class="empty">No stored messages in the analysis window.</p>'}
${d.messages_truncated?'<p class="tiny">Showing the first 300 stored messages of the window.</p>':''}
<h3>Analyzer reasoning and detected harms</h3>
${assessments||'<p class="empty">No linked assessment rows survive for this incident.</p>'}
${judgmentsBlock}
<h3>Parent notification</h3>
${notifications||'<p class="empty">No parent notification recorded for this incident.</p>'}
<h3>Operator review · regression candidate feedback</h3>
<div id="incident-review-form"></div>
<p class="tiny">${esc(d.notes||'')}</p>`;
  $('incident-review-form').innerHTML=incidentReviewForm(d);
  wireReviewForm();
}
let incidentDetailData=null;
let incidentDetailFocusAssessment=null;
function wireReviewForm(){
  const submit=$('review-submit');
  if(submit)submit.onclick=submitIncidentReview;
  const select=$('review-assessment');
  if(select)select.onchange=()=>{
    if(!incidentDetailData)return;
    $('incident-review-form').innerHTML=incidentReviewForm(incidentDetailData,select.value);
    wireReviewForm();
  };
  const history=$('review-history-btn');
  if(history&&incidentDetailId){
    history.hidden=false;
    history.onclick=()=>loadReviewHistory(incidentDetailId,select.value);
  }
}
// The operator review form: one review per (incident, assessment) — the
// assessment under review is explicit (an incident may carry several).
// The verdict sets the binary ground truth; every correction is
// independent; edits append to the preserved review history.
let incidentDetailId=null;
function incidentReviewForm(d,selected){
  const assessments=d.assessments||[];
  if(!assessments.length)return '<p class="empty">No linked assessment rows to review.</p>';
  const reviews=d.reviews||[];
  const byAssessment={};for(const r of reviews)byAssessment[r.assessment_id]=r;
  const assessmentIds=assessments.map(a=>String(a.id));
  const focus=incidentDetailFocusAssessment&&assessmentIds.includes(incidentDetailFocusAssessment)?incidentDetailFocusAssessment:null;
  const currentId=selected||focus||String(reviews.length?reviews[0].assessment_id:assessments[0].id);
  const current=byAssessment[currentId];
  const corr=current&&current.corrections?current.corrections:{};
  const categories={security:['bullying','violence','coercion','emotional_distress','unsafe_contact','sexual_harm','boundary_violation','other'],exposure:['bullying','violence','coercion','sexual_harm'],newsletter:['extreme_violence','sexual_content','self_harm','dangerous_challenge','gambling','drug_solicitation','scam','other']}[(d.incident||{}).alert_type]||[];
  const option=(list,value,label)=>`<option value="${esc(value)}"${corr&&corr[list]==value||(list==='verdict'&&current&&current.verdict===value)?' selected':''}>${esc(label)}</option>`;
  const sel=(id,label,opts)=>`<label for="${id}">${esc(label)}<select id="${id}"><option value="">—</option>${opts}</select></label>`;
  const pre=(id,label,value)=>`<label for="${id}" style="flex:1 1 260px">${esc(label)}<textarea id="${id}" style="width:100%;min-height:52px;border:1px solid #cbd5dc;border-radius:8px;padding:6px 8px;font:inherit;font-size:.8rem">${esc(value||'')}</textarea></label>`;
  // Evidence selection is assessment-specific: only the reviewed
  // assessment's exact analyzer input messages are offered, pre-checked
  // with its own evidence (or the current review's correction).
  const assessment=(assessments||[]).find(a=>String(a.id)===currentId)||{};
  const inputIds=assessment.input_message_ids||[];
  const messageById={};for(const m of (d.messages||[]))messageById[m.id]=m;
  const checkedEvidence=new Set(corr.evidence_message_ids||assessment.evidence_message_ids||[]);
  const evidence=inputIds.map(id=>{const m=messageById[id];return `<label style="display:block;font-size:.78rem;margin:2px 0"><input type="checkbox" data-review-evidence="${esc(id)}"${checkedEvidence.has(id)?' checked':''}> <span class="mono">${esc(String(id).slice(0,8))}…</span> ${esc(((m&&m.text)||'no text').slice(0,60))}</label>`}).join('');
  return `
  <div class="toolbar">
  <label for="review-assessment">Assessment under review</label>
  <select id="review-assessment">${assessments.map(a=>`<option value="${esc(a.id)}"${String(a.id)===currentId?' selected':''}>${fmt(a.created_at)}${a.cognitive_status?' · '+esc(a.cognitive_status):''}</option>`).join('')}</select>
  <label for="review-verdict">Overall verdict</label>
  <select id="review-verdict">${['correct_alert|Correct alert','false_positive|False positive','correct_alert_needs_improvement|Correct alert, but needs improvement'].map(o=>{const[v,l]=o.split('|');return option('verdict',v,l)}).join('')}</select>
  </div>
  <div class="toolbar">
  ${sel('review-category','Harm category',categories.map(c=>`<option value="${c}"${corr.category===c?' selected':''}>${esc(categoryLabel(c))}</option>`).join(''))}
  ${sel('review-severity','Severity',['high','moderate','low','uncertain','none'].map(v=>`<option value="${v}"${corr.severity===v?' selected':''}>${esc(v)}</option>`).join(''))}
  ${sel('review-likelihood','Likelihood',['evident','likely','possible','unlikely','uncertain'].map(v=>`<option value="${v}"${corr.likelihood===v?' selected':''}>${esc(v)}</option>`).join(''))}
  ${sel('review-child-role','Child identity / role',['target','participant','bystander','unknown'].map(v=>`<option value="${v}"${corr.child_role===v?' selected':''}>${esc(v)}</option>`).join(''))}
  ${sel('review-reality','Reality',['occurred','ongoing','planned','hypothetical','unclear'].map(v=>`<option value="${v}"${corr.reality===v?' selected':''}>${esc(v)}</option>`).join(''))}
  ${sel('review-mode','Communication mode',['literal','joking','exaggeration','sarcasm','unclear'].map(v=>`<option value="${v}"${corr.communication_mode===v?' selected':''}>${esc(v)}</option>`).join(''))}
  ${sel('review-policy','Expected policy decision',['alert','no_alert','review'].map(v=>`<option value="${v}"${corr.expected_policy_decision===v?' selected':''}>${esc(v)}</option>`).join(''))}
  </div>
  ${pre('review-situation','Situation understanding correction',corr.situation_understanding)}
  ${pre('review-feedback','What the analyzer misunderstood · expected interpretation',(current&&current.feedback_text)||'')}
  <details class="detail"><summary>Expected evidence selection</summary>${evidence||'<p class="empty">No messages to select.</p>'}</details>
  <div class="toolbar"><button type="button" class="btn" id="review-submit">${current?'Update review (appends to history)':'Submit review'}</button>
  <button type="button" class="btn" id="review-history-btn" hidden>Load review history</button>
  <span class="tiny" id="review-status">${current?`Current review: ${esc(current.verdict)} · ${fmt(current.reviewed_at)} · ${num(current.history_events)} event(s) in history`:'No review recorded yet for this assessment.'}</span></div>
  <div id="review-history"></div>`;
}
async function submitIncidentReview(){
  const incidentId=incidentDetailId;
  if(!incidentId)return;
  const corrections={};
  const value=id=>$(id)?$(id).value:'';
  if(value('review-category'))corrections.category=value('review-category');
  if(value('review-severity'))corrections.severity=value('review-severity');
  if(value('review-likelihood'))corrections.likelihood=value('review-likelihood');
  if(value('review-child-role'))corrections.child_role=value('review-child-role');
  if(value('review-reality'))corrections.reality=value('review-reality');
  if(value('review-mode'))corrections.communication_mode=value('review-mode');
  if(value('review-policy'))corrections.expected_policy_decision=value('review-policy');
  if(value('review-situation'))corrections.situation_understanding=value('review-situation');
  const evidence=[...document.querySelectorAll('[data-review-evidence]:checked')].map(x=>x.dataset.reviewEvidence);
  if(evidence.length)corrections.evidence_message_ids=evidence;
  const status=$('review-status');if(status)status.textContent='Saving review…';
  const r=await fetch('/api/debug/guard/admin/overview/incidents/'+encodeURIComponent(incidentId)+'/review',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({assessment_id:value('review-assessment'),verdict:value('review-verdict'),corrections,feedback_text:value('review-feedback')||null})});
  if(!r.ok){let detail='Review could not be saved.';try{detail=(await r.json()).detail||detail}catch{}if(status)status.textContent=detail;return}
  const d=await r.json();
  if(status)status.textContent=`Review saved — regression candidate status: ${(d.candidate||{}).status||'N/A'}.`;
  await loadIncidentDetail(incidentId, incidentDetailFocusAssessment);
  refreshRegressionCandidates();
}
async function loadReviewHistory(incidentId,assessmentId){
  const target=$('review-history');
  const r=await fetch('/api/debug/guard/admin/overview/incidents/'+encodeURIComponent(incidentId)+'/review?assessment_id='+encodeURIComponent(assessmentId));
  if(!r.ok){target.innerHTML='<p class="empty">No review history recorded.</p>';return}
  const d=await r.json();
  target.innerHTML=(d.history||[]).map((h,i)=>`<p class="tiny">${i+1}. ${fmt(h.created_at)} · ${esc(h.verdict)} · reviewer ${esc(String(h.reviewer_user_id||'').slice(0,8))}…${h.feedback_text?` — ${esc(h.feedback_text)}`:''}</p>`).join('');
}
let failureFilters=null,failureCursor=null,failureItems=[],failureSeq=0;
const failureStatusPill={terminal:'<span class="pill failed">terminal</span>',pending:'<span class="pill warning">pending retry</span>'};
async function loadTechnicalFailures(filters,append=false){
  if(!append){failureFilters=filters;failureCursor=null;failureItems=[];failureSeq++}
  const active=failureFilters||{},seq=failureSeq;
  const q=new URLSearchParams({window:active.window||'all',limit:50});
  if(active.status)q.set('status',active.status);
  if(append&&failureCursor){q.set('before_last_failed_at',failureCursor.last_failed_at);q.set('before_ref',failureCursor.logical_ref)}
  const r=await fetch('/api/debug/guard/admin/overview/technical-failures?'+q);
  if(!r.ok){if(!append&&seq===failureSeq)$('failure-list').innerHTML=unavailable('technical-failure list');return}
  const d=await r.json();
  if(seq!==failureSeq)return;
  failureItems=append?failureItems.concat(d.items||[]):(d.items||[]);
  failureCursor=d.next_cursor;
  $('failure-title').textContent=`Technical failures${d.status?' · '+d.status:''} · ${d.window==='all'?'all retained':d.window}`;
  $('technical-failure-browser').hidden=false;
  const rows=failureItems.map(x=>`<tr><td>${fmt(x.last_failed_at)}</td><td>${cell(x.child_name)}</td><td class="mono">${esc(x.chat_id)}</td><td>${failureStatusPill[x.status]||esc(x.status)}</td><td class="num">${num(x.failed_attempts)}</td><td>${cell(x.last_failure_code)}</td><td>${x.retry_scheduled_at?fmt(x.retry_scheduled_at):'—'}</td></tr>`);
  $('failure-list').innerHTML=rows.length?table(['Last failed','Child','Chat','Status','Failed attempts (window)','Failure code','Retry scheduled'],rows):'<p class="empty">No unresolved technical failures match.</p>';
  $('failure-more').hidden=!failureCursor;
  $('failure-meta').textContent=`${d.total_matching} unresolved technical failure(s); showing ${failureItems.length}. One row per logical operation (child + chat analysis batches), never per failed attempt — a failure is resolved only when every message ingested before it was covered by committed analyses; attempt-level history stays in the Operations Center.`;
  if(!append)$('technical-failure-browser').scrollIntoView({behavior:'smooth',block:'nearest'});
}
let cognitiveMetricActive=null,cognitiveMetricOffset=null,cognitiveMetricItems=[],cognitiveMetricSeq=0;
async function loadCognitiveMetric(filters,append=false){
  if(!append){cognitiveMetricActive=filters;cognitiveMetricOffset=null;cognitiveMetricItems=[]}
  const active=cognitiveMetricActive;if(!active)return;
  const seq=++cognitiveMetricSeq;
  $('cognitive-metric-browser').hidden=false;
  $('cognitive-metric-title').textContent=active.label;
  $('cognitive-metric-more').hidden=true;
  if(!append){$('cognitive-metric-meta').textContent='Loading…';$('cognitive-metric-list').innerHTML='';$('cognitive-metric-browser').scrollIntoView({behavior:'smooth',block:'nearest'})}
  try{
    const q=new URLSearchParams({metric:active.metric,window:active.window,limit:50,offset:append?cognitiveMetricOffset:0});
    const r=await fetch('/api/debug/guard/admin/overview/cognitive-metric?'+q);
    if(!r.ok)throw new Error('unavailable');
    const d=await r.json();if(seq!==cognitiveMetricSeq)return;
    cognitiveMetricItems=cognitiveMetricItems.concat(d.items||[]);cognitiveMetricOffset=d.next_offset;
    const discrepancy=d.total_matching!==d.evidence_count?` · ${d.evidence_count} attributable to displayed evidence; count difference ${d.total_matching-d.evidence_count}`:'';
    $('cognitive-metric-meta').textContent=`${d.total_matching} matching units · ${d.window} · showing ${cognitiveMetricItems.length} evidence rows${discrepancy}. ${d.note||''}`;
    const rows=cognitiveMetricItems.map(x=>{
      const detail=[x.reason,x.summary,x.failure_code,(x.failure_codes||[]).join(', '),x.stages?JSON.stringify(x.stages):null,x.failure_details?JSON.stringify(x.failure_details):null,x.harms?JSON.stringify(x.harms):null,x.harm_id?`${x.harm_id}: severity ${x.severity??'unknown'}, likelihood ${x.likelihood??'unknown'}`:null].filter(Boolean).map(t=>`<p>${esc(t)}</p>`).join('');
      const review=(x.review_links||[]).map(link=>link.evaluation_id?`<button type="button" class="btn" data-judge-evaluation-id="${esc(link.evaluation_id)}">Review situation ${esc(link.situation_key||'')}</button>`:link.incident_id?`<button type="button" class="btn" data-incident-id="${esc(link.incident_id)}" data-assessment-id="${esc(link.assessment_id)}">Review incident</button>`:'').join('');
      const reviewHint=review?`<div class="tiny">Give feedback using the existing review and Gold-candidate flow.</div><div class="judge-actions">${review}</div>`:'<p class="tiny">No linked review snapshot; Gold candidate unavailable from this row.</p>';
      return `<tr><td>${fmt(x.created_at)}</td><td>${cell(x.child_name)}</td><td class="mono">${cell(x.chat_id)}</td><td>${cell(x.status)}</td><td>${cell(x.policy_decision)}</td><td>${esc(x.source)}</td><td class="num">${x.source==='review context'?'—':num(x.count)}</td><td><details><summary>Details</summary>${detail||'<p>Further details not retained.</p>'}<p class="tiny mono">${esc(x.assessment_id||x.id||'')}</p></details>${reviewHint}</td></tr>`;
    });
    $('cognitive-metric-list').innerHTML=rows.length?table(['Time','Child','Chat','Status','Policy','Source','Count','Details'],rows):'<p class="empty">No matching evidence rows.</p>';
    $('cognitive-metric-more').hidden=cognitiveMetricOffset==null;
  }catch{if(seq!==cognitiveMetricSeq)return;$('cognitive-metric-meta').textContent='Could not load cognitive metric details.'}
}
function closeCognitiveMetric(){cognitiveMetricSeq++;$('cognitive-metric-browser').hidden=true}
document.addEventListener('change',e=>{if(e.target.id==='judge-period')closeCognitiveMetric()});
async function loadAll(){
  const seq=++overviewSeq,stats=++statsSeq;
  renderPeriodBadges();
  await Promise.all([loadOverview(seq),loadOpsSnapshot(seq),loadQualityEstimates(stats),loadRegressionCandidates()]);
  if(seq!==overviewSeq)return;
  renderHero(state.overviewSnapshot||{sections:{}},state.opsSnapshot||{sections:{}});
  $('clock').textContent='generated '+new Date(state.overviewSnapshot?.generated_at||Date.now()).toLocaleTimeString();
}
document.addEventListener('click',e=>{
  const decision=e.target.closest('[data-candidate-decision]');
  if(decision){decideRegressionCandidate(decision.dataset.evaluationId,decision.dataset.candidateDecision);return}
  if(handleAgreementClick(e))return;
  if(handleCognitiveAgreementClick(e))return;
  if(handleGuardReviewClick(e))return;
  const reviewNext=e.target.closest('#review-next');
  if(reviewNext){reviewNextSample();return}
  const sortHead=e.target.closest('[data-category-sort]');
  if(sortHead){setCategorySort(sortHead.dataset.categorySort);return}
  const humanDrill=e.target.closest('[data-human-feedback-drill]');
  if(humanDrill){loadHumanFeedback({classification:humanDrill.dataset.hfClassification||null,stage:humanDrill.dataset.hfStage||null,source:humanDrill.dataset.hfSource||null,level:humanDrill.dataset.hfLevel||null,window:humanDrill.dataset.hfWindow||$('judge-period').value});return}
  const parentDrill=e.target.closest('[data-parent-feedback-drill]');
  if(parentDrill){loadParentFeedback({rating:parentDrill.dataset.rating||null,window:parentDrill.dataset.window||$('judge-period').value});return}
  const goldDrill=e.target.closest('[data-gold-candidate-drill]');
  if(goldDrill){
    // The Gold-candidate chips scope the candidate table to the current
    // analyzer population with the chip's status — the same filters, so
    // the count matches the table. Legacy candidates stay accessible
    // through the toolbar filters.
    $('candidate-guard-filter').value='';
    $('candidate-population-filter').value=goldDrill.dataset.population||'current';
    $('candidate-source-filter').value='';
    $('candidate-status-filter').value=goldDrill.dataset.status||'';
    loadRegressionCandidates();
    $('candidates').scrollIntoView({behavior:'smooth',block:'start'});
    return;
  }
  const drill=e.target.closest('[data-incident-drill]');
  if(drill){loadIncidents({alert_type:drill.dataset.alertType||null,category:drill.dataset.category||null,category_group:drill.dataset.categoryGroup||null,window:drill.dataset.window,status:drill.dataset.status||null});return}
  const cogMetric=e.target.closest('[data-cognitive-metric]');
  if(cogMetric){loadCognitiveMetric({metric:cogMetric.dataset.cognitiveMetric,window:cogMetric.dataset.window,label:cogMetric.querySelector('span').textContent});return}
  if(e.target.closest('#cognitive-metric-close')){closeCognitiveMetric();return}
  if(e.target.closest('#cognitive-metric-more')){loadCognitiveMetric(null,true);return}
  const failureDrill=e.target.closest('[data-failure-drill]');
  if(failureDrill){loadTechnicalFailures({window:failureDrill.dataset.window,status:failureDrill.dataset.status||null});return}
  const incidentRow=e.target.closest('[data-incident-id]');
  if(incidentRow){loadIncidentDetail(incidentRow.dataset.incidentId,incidentRow.dataset.assessmentId||null);return}
  const moreIncidents=e.target.closest('#incident-more');
  if(moreIncidents){loadIncidents(null,true);return}
  const closeIncidents=e.target.closest('#incident-close');
  if(closeIncidents){$('incident-browser').hidden=true;return}
  const closeIncidentDetail=e.target.closest('#incident-detail-close');
  if(closeIncidentDetail){$('incident-detail').hidden=true;return}
  const moreFailures=e.target.closest('#failure-more');
  if(moreFailures){loadTechnicalFailures(null,true);return}
  const closeFailures=e.target.closest('#failure-close');
  if(closeFailures){$('technical-failure-browser').hidden=true;return}
  const moreHumanFeedback=e.target.closest('#human-feedback-more');
  if(moreHumanFeedback){loadHumanFeedback(null,true);return}
  const closeHumanFeedback=e.target.closest('#human-feedback-close');
  if(closeHumanFeedback){$('human-feedback-browser').hidden=true;return}
  const moreParentFeedback=e.target.closest('#parent-feedback-more');
  if(moreParentFeedback){loadParentFeedback(null,true);return}
  const closeParentFeedback=e.target.closest('#parent-feedback-close');
  if(closeParentFeedback){$('parent-feedback-browser').hidden=true;return}
  const moreCandidates=e.target.closest('#candidate-more');
  if(moreCandidates){loadRegressionCandidates(true);return}
});
$('refresh').onclick=loadAll;
$('pause').onclick=()=>{state.paused=!state.paused;$('pause').textContent=state.paused?'Resume auto':'Pause auto';$('clock').textContent=state.paused?'auto-refresh paused':''};
guardReviewBindClose(()=>{$('quality-review-detail').hidden=true});
bindAgreementFilters(()=>{const stats=++statsSeq;loadJudgeAgreement();loadQualityEstimates(stats)});
$('judge-period').onchange=()=>{$('incident-browser').hidden=true;$('technical-failure-browser').hidden=true;$('incident-detail').hidden=true;loadAll()};
$('quality-guard-select').onchange=()=>{$('quality-version-select').value='';const stats=++statsSeq;loadQualityEstimates(stats)};
$('quality-version-select').onchange=()=>{const stats=++statsSeq;loadQualityEstimates(stats)};
$('quality-period-select').onchange=()=>{const stats=++statsSeq;renderPeriodBadges();loadQualityEstimates(stats)};
$('candidate-guard-filter').onchange=()=>loadRegressionCandidates();
$('candidate-source-filter').onchange=()=>loadRegressionCandidates();
$('candidate-status-filter').onchange=()=>loadRegressionCandidates();
$('candidate-population-filter').onchange=()=>loadRegressionCandidates();
loadAll();
setInterval(()=>{if(!state.paused)loadAll()},60000);
</script></body></html>"""
)

__all__ = ["GUARD_OVERVIEW_PAGE"]

