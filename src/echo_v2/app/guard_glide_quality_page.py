"""Standalone, read-only GLIDE quality view (admin API uses existing auth)."""

GUARD_GLIDE_QUALITY_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI Quality · GLIDE</title>
<style>
:root{font:15px system-ui,sans-serif;color:#172331;background:#f5f7fa}
body{margin:0}main{max-width:1100px;margin:auto;padding:28px 18px}
header{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
h1{font-size:26px;margin:0}h2{font-size:20px;margin:0 0 12px}h3{font-size:15px;margin:18px 0 10px}
a{color:#245d9b}select,button{font:inherit;padding:8px;border:1px solid #d3dce6;border-radius:7px;background:white}
section{background:white;border:1px solid #dde4ec;border-radius:12px;padding:20px;margin-top:18px}
p{margin:8px 0;color:#536475}small{color:#536475}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(135px,1fr));gap:12px;margin:18px 0}
.card{padding:14px;border:1px solid #e1e7ee;border-radius:8px}
.card b{display:block;font-size:24px;font-variant-numeric:tabular-nums;margin:4px 0}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:13px}
th,td{padding:8px;text-align:left;border-bottom:1px solid #e8ecf2}
.scroll{overflow-x:auto}.target{color:#21734a;font-weight:600}.notice{color:#986317}
</style></head><body><main>
<header><div><a href="/debug/guard/overview">Guard Overview</a><h1>AI Quality · GLIDE</h1></div>
<label>Period <select id="period"><option value="all">All retained</option><option value="24h">24h</option><option value="7d">7 days</option><option value="30d">30 days</option></select></label>
<button id="reload">Refresh</button></header>
<p>95% confidence · target margin ±5 percentage points · separate judged populations.</p>
<section id="cognitive"><h2>Cognitive Analyzer</h2><p>Loading…</p></section>
<section id="newsletter"><h2>Newsletter V2</h2><p>Loading…</p></section>
</main><script>
const $=id=>document.getElementById(id);
const el=(tag,text)=>{const node=document.createElement(tag);if(text!==undefined)node.textContent=text;return node};
const pct=x=>Number.isFinite(x)?(100*x).toFixed(1)+'%':'—';
const num=x=>Number.isFinite(x)?x.toLocaleString():'—';
function add(parent,tag,text,cls){const n=el(tag,text);if(cls)n.className=cls;parent.append(n);return n}
function table(parent,headers,rows){
  const wrap=add(parent,'div',undefined,'scroll'),t=add(wrap,'table'),head=add(t,'thead'),tr=add(head,'tr');
  headers.forEach(x=>add(tr,'th',x));const body=add(t,'tbody');
  rows.forEach(row=>{const tr=add(body,'tr');row.forEach(x=>add(tr,'td',String(x)))});
}
function card(parent,label,value,sub){const c=add(parent,'div',undefined,'card');add(c,'small',label);add(c,'b',value);if(sub)add(c,'small',sub)}
const why=x=>(x||'unavailable').replaceAll('_',' ');
function metric(m){return m?.available?pct(m.value)+' ('+pct(m.ci_low)+' – '+pct(m.ci_high)+')':'— '+why(m?.reason)}
function render(section,name,d){
  section.replaceChildren(el('h2',name));
  add(section,'p',d.unit+' · retained eligible population');
  const cards=add(section,'div',undefined,'cards');
  card(cards,'Population',num(d.eligible_population),'frame missing: '+num(d.frame_missing));
  card(cards,'Blind labels',num(d.blind_labels),'selected: '+num(d.selected));
  card(cards,'Pending / non-blind',num(d.pending_or_nonblind));
  card(cards,'Insufficient information',num(d.insufficient_information_labels));
  if(d.mixed_versions)add(section,'p','Mixed model/prompt versions: narrow the period to a homogeneous cohort.','notice');
  const metrics=add(section,'div',undefined,'cards');
  for(const key of ['analyzer','judge']){
    const a=d[key]?.accuracy;
    card(metrics,key==='analyzer'?'Analyzer accuracy':'Judge accuracy',a?.available?pct(a.value):'—',a?.available?'95% CI: '+pct(a.ci_low)+' – '+pct(a.ci_high):why(a?.reason));
    if(a?.available){
      const reached=Math.max(a.value-a.ci_low,a.ci_high-a.value)<=d.target_half_width;
      add(metrics,'p',key+': '+(reached?'target reached':'target not reached'),reached?'target':'notice');
    }
  }
  for(const key of ['analyzer','judge']){
    const rows=Object.entries(d[key]?.classes||{}).map(([label,m])=>[label,metric(m.precision),metric(m.recall)]);
    if(rows.length){add(section,'h3',key==='analyzer'?'Analyzer by class':'Judge by class');table(section,['Class','Precision (95% CI)','Recall (95% CI)'],rows)}
  }
  add(section,'h3','GLIDE sampling plan');
  const p=d.sampling;
  if(p?.available){
    const plan=add(section,'div',undefined,'cards');
    card(plan,'Projected annotation budget',num(p.planning_budget));
    card(plan,'Simulated selected',num(p.simulated_selected));
    card(plan,'Excluded by sampler cutoff',num(p.cutoff_excluded));
    table(section,['Analyzer','Judge','Population','RMSE','Planned probability','Simulated selected'],p.cells.map(c=>[c.analyzer,c.judge,num(c.population),c.uncertainty.toFixed(3),pct(c.planned_probability),num(c.simulated_selected)]));
    add(section,'p','Shadow plan for a future cohort with the same cell distribution. GLIDE allocates the reviews; the projected budget is approximate, not a coverage guarantee. No existing selections are changed.');
  }else add(section,'p','Plan unavailable: '+why(p?.reason),'notice');
  add(section,'small','First blind labels only; estimates exclude indeterminate truth from accuracy denominators. Agreement is a proxy, not ground truth. This measures judged decisions, not missed discovery.');
}
let generation=0;
async function load(){
 const g=++generation;
 for(const [key,name] of [['cognitive','Cognitive Analyzer'],['newsletter','Newsletter V2']]){
  const root=$(key);root.replaceChildren(el('h2',name),el('p','Loading…'));
  fetch('/api/debug/guard/admin/glide-quality?guard_type='+key+'&period='+encodeURIComponent($('period').value))
  .then(async r=>{if(!r.ok)throw Error('HTTP '+r.status);return r.json()})
  .then(d=>{if(g===generation)render(root,name,d)})
  .catch(e=>{if(g===generation)root.replaceChildren(el('h2',name),el('p','Unavailable: '+e.message))});
 }
}
$('period').addEventListener('change',load);$('reload').addEventListener('click',load);load();
</script></body></html>"""
