"""Echo Guard Overview — product dashboard page (vanilla JS, no framework).

Answers five product questions at a glance: what Guard discovered, what it
might have missed, how accurate it is, what value parents received, and
whether the system is healthy and economical. Complements the Operations
Center (infrastructure) — detailed diagnostics stay there. Strictly
admin-only data endpoints (wls session cookie + GUARD_OPERATIONS_ADMIN_USER_IDS);
the page shell itself is static HTML like the other admin pages.

The analyzer–judge agreement matrices and their drill-down are the shared
single implementation from ``guard_agreement_components`` — the same
components the Operations Center embeds, fed by the same existing API
endpoints. Incident discovery counts come from the Guard Overview service;
notification, cost and health metrics are reused from the Operations Center
snapshot API.
"""

from echo_v2.app.guard_agreement_components import (
    GUARD_AGREEMENT_CSS,
    GUARD_AGREEMENT_JS,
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
h1{font-size:1.3rem;letter-spacing:-.01em}
h2{font-size:1.05rem}
h3{font-size:.86rem;margin:14px 0 6px}
.muted{color:#6d7b86;font-size:.84rem}.tiny{font-size:.74rem;color:#8b98a3}
.top{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;margin-bottom:14px;flex-wrap:wrap}
.controls{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.controls select,.controls button,.btn-link{border:1px solid #cbd5dc;border-radius:8px;background:#fff;padding:7px 10px;font:inherit;font-size:.84rem;color:#17202a;text-decoration:none;cursor:pointer}
.panel{background:#fff;border:1px solid #e2e7ee;border-radius:12px;box-shadow:0 1px 2px #16283b0a;padding:14px 18px 16px;margin-bottom:18px;min-width:0}
.panel h2{margin-bottom:4px}
.band{display:flex;flex-wrap:wrap;align-items:stretch;margin-bottom:8px}
.band .kpi{flex:1 1 128px;min-width:126px;padding:2px 18px;border-left:1px solid #edf0f3}
.band .kpi:first-child{border-left:none;padding-left:0}
.klabel{font-size:.7rem;color:#6d7b86;text-transform:uppercase;letter-spacing:.05em}
.kpi strong{display:block;font-size:1.55rem;font-weight:650;line-height:1.15;margin:2px 0 1px;font-variant-numeric:tabular-nums}
.ksub{display:block;font-size:.72rem;color:#8b98a3}
.count-link{background:none;border:none;padding:0;font:inherit;font-size:inherit;font-weight:650;color:#2a78d0;text-decoration:underline dotted;cursor:pointer;font-variant-numeric:tabular-nums}
.count-link:hover{color:#1a5a9e}
.count-link.zero{color:#9aa7b0;text-decoration:none;cursor:default}
.table-wrap{overflow-x:auto;margin-top:10px;border:1px solid #edf0f3;border-radius:9px}
.table{width:100%;border-collapse:separate;border-spacing:0;font-size:.82rem}
.table th,.table td{text-align:left;padding:10px 12px;border-bottom:1px solid #eef1f4;vertical-align:middle;white-space:nowrap}
.table thead th{background:#fbfcfd;z-index:2;font-size:.7rem;text-transform:uppercase;letter-spacing:.04em;color:#5d6b76;font-weight:600;border-bottom:1px solid #e2e7ee}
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
.na{color:#9aa7b0;font-style:italic}
.summary{max-width:230px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.counters{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}
.counters .chip{background:#f2f6f8;border:1px solid #e2e9ee;border-radius:9px;padding:7px 12px;font-size:.76rem;color:#5d6b76}
.counters .chip b{display:block;font-size:.95rem;font-variant-numeric:tabular-nums}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(158px,1fr));gap:10px;margin:12px 0}
.card{background:#fff;border:1px solid #e2e7ee;border-radius:12px;box-shadow:0 1px 2px #16283b0a;padding:10px 12px;min-width:0}
.card strong{display:block;font-size:1.22rem;margin-top:2px;font-variant-numeric:tabular-nums}
.card span{font-size:.74rem;color:#6d7b86}
.card.warn strong{color:#b45b00}.card.bad strong{color:#c23b3b}
.panel-head{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:4px}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px}
.toolbar select{border:1px solid #cbd5dc;border-radius:8px;background:#fff;padding:6px 10px;font:inherit;font-size:.82rem}
.btn{border:1px solid #cbd5dc;border-radius:8px;background:#fff;padding:6px 10px;font:inherit;cursor:pointer}
.muted a,.tiny a{color:#2a78d0}
</style>
"""
    + GUARD_AGREEMENT_CSS
    + r"""
</head><body>
<main class="wrap">
<header class="top"><div><h1>Echo Guard Overview</h1><p class="muted" id="sub">Loading product snapshot…</p></div>
<div class="controls">
<select id="judge-period" title="Reporting period for matrices, feedback, notifications and costs (the incident discovery table always keeps its fixed Today / 7 days / 30 days / Cumulative columns)"><option value="today">Today (UTC)</option><option value="24h" selected>Last 24 hours</option><option value="7d">Last 7 days</option><option value="30d">Last 30 days</option></select>
<button id="refresh" title="Refresh now">Refresh</button>
<button id="pause" title="Pause / resume auto-refresh (60s)">Pause auto</button>
<a class="btn-link" href="/debug/guard/admin" title="Infrastructure diagnostics, workers, costs and errors">Operations Center</a>
<span class="tiny" id="clock"></span>
</div></header>

<section class="panel" id="discovery"><h2>What Guard discovered</h2>
<p class="muted">Counts are unique incident records (Incident Tracker). An incident record is a deduplicated tracker entry, not necessarily a globally unique real-world event (security and exposure streams are independent), and never a human-confirmed discovery. Today = UTC calendar day; 7 / 30 days = rolling windows; cumulative = retained rows (deleted only with the account). Click any count to list the incidents.</p>
<div class="band" id="discovery-kpis"></div>
<div id="incidents-by-analyzer"></div>
<h3>Separate measures — never counted as incidents</h3>
<div id="discovery-context"></div>
<h3>Exposure positive assessments by category</h3>
<p class="muted">Assessment-level counts from the structured exposure category field. Incidents are not categorized (no category exists on incident records or the Security / Newsletter contracts), so these are deliberately not incident counts.</p>
<div id="exposure-categories"></div>
<p class="tiny" id="discovery-notes"></p>
<section class="panel" id="incident-browser" hidden><div class="panel-head"><h3 id="incident-title">Incidents</h3><div style="display:flex;gap:8px"><button type="button" class="btn" id="incident-more" hidden>Load more</button><button type="button" class="btn" id="incident-close">Close</button></div></div><div id="incident-list"></div><p class="tiny" id="incident-meta"></p></section>
</section>

<section class="panel" id="missed"><h2>What Guard might have missed</h2>
<p class="muted">Analyzer–judge agreement for the selected period, from the same shared matrices as the Operations Center. This is model agreement, not ground-truth accuracy — judges are themselves models under evaluation. Historical semantic-null decisions are counted as false at the reporting layer only; operational nulls, missing judgments and exclusions are never counted as false and stay visible below each matrix. Select any cell to inspect examples.</p>
<div class="toolbar"><label class="tiny" for="judge-guard-filter">Guard</label><select id="judge-guard-filter"><option value="">All guards</option><option value="security">Security</option><option value="exposure">Exposure</option><option value="newsletter">Newsletter</option></select>
<label class="tiny" for="judge-verdict-filter">Verdict</label><select id="judge-verdict-filter"><option value="">Incorrect and uncertain</option><option value="incorrect">Incorrect</option><option value="uncertain">Uncertain</option></select>
<label class="tiny" for="judge-category-filter">Failure category</label><select id="judge-category-filter"><option value="">All categories</option></select></div>
<div id="judge-agreement"></div>
<section id="judge-evaluation-browser" class="panel" hidden><div class="panel-head"><h3 id="judge-evaluation-title">Filtered evaluations</h3><button type="button" class="btn" id="judge-evaluation-close">Close</button></div><div id="judge-evaluation-list"></div><button type="button" class="btn" id="judge-evaluation-more" hidden>Load more</button></section>
<section id="judge-investigation" class="panel" hidden><div id="judge-investigation-body"></div></section>
</section>

<section class="panel" id="quality"><h2>Actual AI quality</h2>
<div id="quality-body"></div></section>

<section class="panel" id="value"><h2>Value delivered to parents</h2>
<p class="muted">Sent = WhatsApp Business API acceptance (provider message id recorded). No device delivery or read receipts are captured anywhere in Echo — pending and failed sends are shown rather than guessed. Feedback response rate is a cohort rate over feedback-enabled notifications sent in the period.</p>
<div id="value-body"></div></section>

<section class="panel" id="economics"><h2>System health and economics</h2>
<p class="muted">Per-child cost denominator: distinct WhatsApp-connected child accounts (all-time), identical to the Operations Center definition. Costs are list-price estimates from the AI usage ledger, not provider invoices. Operational detail, retries, workers and timings stay in the <a href="/debug/guard/admin">Operations Center</a>.</p>
<div id="economics-body"></div></section>

<p class="tiny">UTC internally; times shown in your local timezone. Analyzer-detected incidents are not human-confirmed discoveries.</p>
</main><script>
"""
    + GUARD_AGREEMENT_JS
    + r"""
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&','<':'<','>':'>','"':'"',"'":'&#39;'}[c]));
const fmt=v=>v?new Date(v).toLocaleString():'—';
const ago=v=>{if(!v)return null;const s=(Date.now()-new Date(v).getTime())/1000;if(s<0)return'just now';if(s<60)return Math.round(s)+'s ago';if(s<3600)return Math.round(s/60)+'m ago';if(s<86400)return Math.round(s/3600)+'h ago';return Math.round(s/86400)+'d ago'};
const num=(v,d=0)=>v===null||v===undefined?'<span class="na">N/A</span>':(typeof v==='number'?v.toLocaleString(undefined,{maximumFractionDigits:d}):esc(v));
const usd=v=>v===null||v===undefined?'<span class="na">N/A</span>':'$'+Number(v).toFixed(2);
const pct=v=>v===null||v===undefined?'<span class="na">N/A</span>':(100*v).toFixed(1)+'%';
const pill=(v,label)=>v===null||v===undefined?'<span class="pill na">N/A</span>':`<span class="pill ${esc(v)}">${esc(label||v)}</span>`;
const cell=v=>v===null||v===undefined?'<span class="na">N/A</span>':esc(v);
const cardValue=v=>v===null||v===undefined?'<span class="na">N/A</span>':(typeof v==='number'?v.toLocaleString():v);
const dur=v=>v===null||v===undefined?'<span class="na">N/A</span>':ago(new Date(Date.now()-v*1000).toISOString()).replace(' ago','');
const NUM_HEADERS=new Set(['Today','7 days','30 days','Cumulative','Open','Assessments','Evidence','Notified v']);
function table(headers,rows){return rows.length?`<div class="table-wrap"><table class="table"><thead><tr>${headers.map(h=>`<th scope="col"${NUM_HEADERS.has(h)?' class="num"':''}>${esc(h)}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`:'<p class="empty">No rows.</p>'}
function unavailable(name){return `<p class="empty">${esc(name)} is currently unavailable.</p>`}
const $=id=>document.getElementById(id);
let state={paused:false,overviewSnapshot:null,opsSnapshot:null};
const ANALYZERS=[['security','Security'],['exposure','Exposure'],['newsletter','Newsletter']];
const WINDOWS=[['today','Today'],['last_7d','7 days'],['last_30d','30 days'],['cumulative_retained','Cumulative']];
const DRILL_WINDOWS={today:'today',last_7d:'7d',last_30d:'30d',cumulative_retained:'all'};
function countLink(count,alertType,windowKey,status){
  const zero=count===0;
  return `<button type="button" class="count-link${zero?' zero':''}"${zero?' disabled':''} data-incident-drill${alertType?` data-alert-type="${alertType}"`:''}${status?` data-status="${status}"`:''} data-window="${DRILL_WINDOWS[windowKey]}" title="${zero?'No incident records':status==='open'?'List open incidents':'List these incidents'}">${count.toLocaleString()}</button>`;
}
function renderIncidents(section){
  if(!section.available){$('discovery-kpis').innerHTML='';$('incidents-by-analyzer').innerHTML=unavailable('incident discovery');return}
  const totals=section.totals||{};
  $('discovery-kpis').innerHTML=WINDOWS.map(([key,label])=>`<div class="kpi"><span class="klabel">${label==='Cumulative'?'Cumulative (retained)':label}</span><strong>${countLink(totals[key]||0,null,key)}</strong><span class="ksub">${label==='Today'?'UTC calendar day':label==='Cumulative'?'incident records':'rolling window'}</span></div>`).join('')+`<div class="kpi"><span class="klabel">Open now</span><strong>${countLink(totals.open||0,null,'cumulative_retained','open')}</strong><span class="ksub">not auto-closed after 24h</span></div>`;
  const byType=section.by_type||{};
  const rows=ANALYZERS.map(([key,label])=>`<tr><td>${label}</td>${WINDOWS.map(([w])=>`<td class="num">${countLink((byType[key]||{})[w]||0,key,w)}</td>`).join('')}<td class="num">${countLink((byType[key]||{}).open||0,key,'cumulative_retained','open')}</td></tr>`);
  rows.push(`<tr><td><b>All incidents</b></td>${WINDOWS.map(([w])=>`<td class="num">${countLink(totals[w]||0,null,w)}</td>`).join('')}<td class="num">${countLink(totals.open||0,null,'cumulative_retained','open')}</td></tr>`);
  $('incidents-by-analyzer').innerHTML=table(['Incidents by analyzer','Today','7 days','30 days','Cumulative','Open'],rows);
  $('discovery-notes').textContent=section.notes||'';
}
function renderAssessments(section,incidents){
  if(!section.available){$('discovery-context').innerHTML=unavailable('assessment context');$('exposure-categories').innerHTML='';return}
  const lifecycle=(incidents&&incidents.totals)||{};
  const posRows=ANALYZERS.map(([key,label])=>{const c=section[key]||{};return `<tr><td>${label} — positive assessments</td>${WINDOWS.map(([w])=>`<td class="num">${num(c[w]??0)}</td>`).join('')}</tr>`});
  $('discovery-context').innerHTML=`<div class="counters">
  <div class="chip">Recurrences (linked, retained)<b>${num(lifecycle.recurrences)}</b></div>
  <div class="chip">Escalations re-notified (retained)<b>${num(lifecycle.re_notified)}</b></div>
  <div class="chip">Parent notifications sent (period)<b id="ctx-notifications">…</b></div>
</div>${table(['Measure — not incident counts','Today','7 days','30 days','Cumulative'],posRows)}
<p class="tiny">Positive assessments are analyzer YES decisions; repeated positives merged into one open incident never create a new incident record. Recurrences and escalations are all-retained counts. ${esc(section.notes||'')}</p>`;
  const cats=section.exposure_categories||{};
  const catRows=Object.keys(cats).sort().map(cat=>`<tr><td>${esc(cat)}</td>${WINDOWS.map(([w])=>`<td class="num">${num(cats[cat][w]??0)}</td>`).join('')}</tr>`);
  $('exposure-categories').innerHTML=catRows.length?table(['Exposure category (assessments)','Today','7 days','30 days','Cumulative'],catRows):'<p class="empty">No positive exposure assessments with a category yet.</p>';
}
function renderQuality(stats){
  const s=stats||{};
  $('quality-body').innerHTML=`<p class="empty">Statistically valid production precision and recall are <b>not yet available</b>: the stratified human-review sample is still being labeled and the PPI estimator is planned, not implemented. Analyzer–judge agreement above is not ground truth and is never reported as accuracy here.</p>
<div class="counters">
<div class="chip">Representative samples selected<b>${num(s.selected_total)}</b></div>
<div class="chip">Human-labeled<b>${num(s.reviewed)}</b></div>
<div class="chip">Pending review<b>${num(s.selected_pending)}</b></div>
<div class="chip">Expired (a review outcome)<b>${num(s.expired)}</b></div>
</div>
<p class="tiny">Blind human review of a stratified sample of analyzer–judge strata. <a href="/debug/guard/admin#review-sampling">Open the review queue in the Operations Center</a>.</p>`;
}
function renderValue(overview,ops){
  const feedback=overview.sections?.feedback||{},latency=overview.sections?.latency||{},incidents=overview.sections?.incidents||{};
  const notif=ops.sections?.notifications||{};
  const unavailableCount=(!feedback.available||feedback.available===undefined)&&!(notif.summary);
  if(unavailableCount&&!notif.summary){$('value-body').innerHTML=unavailable('parent value');return}
  const ctxCell=$('ctx-notifications');if(ctxCell)ctxCell.textContent=notif.summary?num(notif.summary.sent).replace(/<[^>]*>/g,''):'N/A';
  const ratings=feedback.available?(feedback.ratings||{}):{};
  const cards=[
    ['Incidents detected',incidents.available?incidents.totals?.period:null,'in selected period'],
    ['Notifications sent',notif.summary?notif.summary.sent:null,'provider-accepted'],
    ['Pending / in progress',notif.summary?notif.summary.scheduled:null,'scheduled'],
    ['Failed sends',notif.summary?notif.summary.failed:null,'requires attention'],
    ['Skipped (no provider send)',notif.summary?notif.summary.skipped:null,'e.g. expired window'],
    ['Feedback: helpful',feedback.available?(ratings.helpful||0):null,'parent clicks'],
    ['Feedback: not helpful',feedback.available?(ratings.not_helpful||0):null,'parent clicks'],
  ];
  $('value-body').innerHTML=`<div class="grid">${cards.map(([label,value,sub])=>`<div class="card${label==='Failed sends'?' bad':''}"><span>${esc(label)}</span><strong>${cardValue(value)}</strong><span>${esc(sub)}</span></div>`).join('')}
<div class="card"><span>Feedback response rate</span><strong>${feedback.available?pct(feedback.response_rate):'<span class="na">N/A</span>'}</strong><span>${feedback.available?`${num(feedback.feedback_rated)} of ${num(feedback.feedback_eligible_sent)} feedback-enabled sends`:'unavailable'}</span></div>
<div class="card"><span>Incident → first notification</span><strong>${latency.available?dur(latency.p50_s):'<span class="na">N/A</span>'}</strong><span>${latency.available?`p50 · p95 ${dur(latency.p95_s)} · ${num(latency.notified_incidents)} notified incidents`:'unavailable'}</span></div>
</div>
<p class="tiny">${esc(feedback.notes||'')} ${esc(latency.notes||'')}</p>`;
}
function renderEconomics(ops){
  const costs=ops.sections?.ai_costs||{},ov=ops.sections?.overview||{};
  if(!costs.available&&!ov.available){$('economics-body').innerHTML=unavailable('health and economics');return}
  const cards=[
    ['Monitored children',costs.available?costs.monitored_users:null,'connected child accounts'],
    ['Total AI cost',costs.available?usd(costs.overview?.total_cost_usd):null,'list-price estimate, period'],
    ['AI cost per child',costs.available?usd(costs.cost_per_monitored_user_usd):null,'total ÷ monitored children'],
    ['Notifications failed',ov.available?ov.notifications_failed_period:null,'period'],
    ['Messages failed (exhausted)',ov.available?ov.messages_failed_exhausted:null,'needs attention'],
    ['Messages pending processing',ov.available?ov.messages_pending_processing:null,'current'],
    ['Guard chats overdue',ov.available?ov.overdue_guard_chats:null,'current'],
  ];
  $('economics-body').innerHTML=`<div class="grid">${cards.map(([label,value,sub])=>{const warn=(label.includes('failed')||label.includes('overdue')||label.includes('pending'))&&value;return `<div class="card${warn?' warn':''}"><span>${esc(label)}</span><strong>${cardValue(value)}</strong><span>${esc(sub)}</span></div>`}).join('')}</div>
<p class="tiny"><a href="/debug/guard/admin#notifications">Notification diagnostics</a> · <a href="/debug/guard/admin#ai-cost-panel">Costs & performance</a> · <a href="/debug/guard/admin#users">Per-user monitoring health</a></p>`;
}
// Stale-response guards: every loader captures the sequence of the load that
// started it and discards its render when a newer period/filter/drill-down
// superseded it, so responses from different reporting periods are never
// mixed. The agreement matrices guard themselves on the echoed period.
let overviewSeq=0,statsSeq=0,incidentSeq=0;
async function loadOverview(seq){
  const r=await fetch('/api/debug/guard/admin/overview?period='+$('judge-period').value);
  if(!r.ok){if(seq===overviewSeq)$('sub').textContent=r.status===401?'Admin access denied':'Overview failed ('+r.status+')';return}
  const d=await r.json();
  if(seq!==overviewSeq)return;
  state.overviewSnapshot=d;
  const incidents=d.sections?.incidents||{available:false};
  renderIncidents(incidents);
  renderAssessments(d.sections?.assessments||{available:false},incidents);
  renderValue(d,state.opsSnapshot||{sections:{}});
  $('sub').textContent=`Product snapshot · ${$('judge-period').selectedOptions[0].text}`;
}
async function loadOpsSnapshot(seq){
  const r=await fetch('/api/debug/guard/admin?period='+$('judge-period').value);
  if(!r.ok){if(seq!==overviewSeq)return;renderValue(state.overviewSnapshot||{sections:{}},{sections:{}});renderEconomics({sections:{}});return}
  const d=await r.json();
  if(seq!==overviewSeq)return;
  state.opsSnapshot=d;
  renderValue(state.overviewSnapshot||{sections:{}},d);
  renderEconomics(d);
}
async function loadReviewStats(seq){
  const r=await fetch('/api/debug/guard/admin/review-samples?limit=1');
  if(!r.ok){if(seq===statsSeq)renderQuality(null);return}
  const d=await r.json();
  if(seq!==statsSeq)return;
  renderQuality(d.stats||{});
}
let incidentFilters=null,incidentCursor=null,incidentItems=[];
async function loadIncidents(filters,append=false){
  if(!append){incidentFilters=filters;incidentCursor=null;incidentItems=[];incidentSeq++}
  const active=incidentFilters||{},seq=incidentSeq;
  const q=new URLSearchParams({window:active.window||'all',limit:50});
  if(active.alert_type)q.set('alert_type',active.alert_type);
  if(active.status)q.set('status',active.status);
  if(append&&incidentCursor){q.set('before_created_at',incidentCursor.created_at);q.set('before_id',incidentCursor.id)}
  const r=await fetch('/api/debug/guard/admin/overview/incidents?'+q);
  if(!r.ok){if(!append&&seq===incidentSeq)$('incident-list').innerHTML=unavailable('incident list');return}
  const d=await r.json();
  if(seq!==incidentSeq)return;
  incidentItems=append?incidentItems.concat(d.items||[]):(d.items||[]);
  incidentCursor=d.next_cursor;
  $('incident-title').textContent=`Incidents${active.alert_type?' · '+active.alert_type:''}${active.status?' · '+active.status:''} · ${d.window==='all'?'all retained':d.window}`;
  $('incident-browser').hidden=false;
  const rows=incidentItems.map(x=>`<tr><td>${fmt(x.created_at)}</td><td class="mono" title="${esc(x.id)}">${esc(String(x.id||'').slice(0,8))}</td><td>${pill(x.alert_type)}</td><td>${cell(x.child_name)}</td><td>${pill(x.closed_at?'closed':'open')}</td><td class="num">${num(x.notification_version)}</td><td>${x.related_incident_id?'recurrence':'—'}</td><td class="num">${num(x.assessment_count)}</td><td class="num">${num(x.evidence_count)}</td><td>${ago(x.last_seen_at)||'—'}</td><td class="summary" title="${esc(x.summary)}">${esc(x.summary)}</td></tr>`);
  $('incident-list').innerHTML=rows.length?table(['Created','ID','Type','Child','Status','Notified v','Recurrence','Assessments','Evidence','Last seen','Summary'],rows):'<p class="empty">No incident records match.</p>';
  $('incident-more').hidden=!incidentCursor;
  $('incident-meta').textContent=`${d.total_matching} matching incident record(s); showing ${incidentItems.length}. Counts are unique incident records, not assessments.`;
  if(!append)$('incident-browser').scrollIntoView({behavior:'smooth',block:'nearest'});
}
async function loadAll(){
  const seq=++overviewSeq,stats=++statsSeq;
  await Promise.all([loadOverview(seq),loadOpsSnapshot(seq),loadJudgeAgreement(),loadReviewStats(stats)]);
  if(seq!==overviewSeq)return;
  renderValue(state.overviewSnapshot||{sections:{}},state.opsSnapshot||{sections:{}});
  $('clock').textContent='generated '+new Date(state.overviewSnapshot?.generated_at||Date.now()).toLocaleTimeString();
}
document.addEventListener('click',e=>{
  if(handleAgreementClick(e))return;
  const drill=e.target.closest('[data-incident-drill]');
  if(drill){loadIncidents({alert_type:drill.dataset.alertType||null,window:drill.dataset.window,status:drill.dataset.status||null});return}
  const moreIncidents=e.target.closest('#incident-more');
  if(moreIncidents){loadIncidents(null,true);return}
  const closeIncidents=e.target.closest('#incident-close');
  if(closeIncidents){$('incident-browser').hidden=true;return}
});
$('refresh').onclick=loadAll;
$('pause').onclick=()=>{state.paused=!state.paused;$('pause').textContent=state.paused?'Resume auto':'Pause auto';$('clock').textContent=state.paused?'auto-refresh paused':''};
bindAgreementFilters(()=>{const stats=++statsSeq;loadJudgeAgreement();loadReviewStats(stats)});
$('judge-period').onchange=loadAll;
loadAll();
setInterval(()=>{if(!state.paused)loadAll()},60000);
</script></body></html>"""
)

__all__ = ["GUARD_OVERVIEW_PAGE"]
