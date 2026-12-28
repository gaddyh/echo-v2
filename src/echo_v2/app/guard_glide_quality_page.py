"""GLIDE quality and shared blind review view (existing authenticated APIs)."""

from echo_v2.app.guard_agreement_components import (
    GUARD_AGREEMENT_CSS,
    GUARD_REVIEW_PANEL_JS,
)

GUARD_GLIDE_QUALITY_PAGE = (
    """<!doctype html>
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
.review-actions{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin:10px 0}
.review-actions button{background:#245d9b;color:white;border:0;cursor:pointer}
.review-actions button:disabled{opacity:.6;cursor:default}
#review-panel[hidden]{display:none}.panel-head{display:flex;justify-content:space-between;align-items:flex-start;gap:12px}
"""
    + GUARD_AGREEMENT_CSS
    + """
</style></head><body><main>
<header><div><a href="/debug/guard/overview">Guard Overview</a><h1>AI Quality · GLIDE</h1></div>

<button id="reload">Refresh</button></header>
<p>95% confidence · target margin ±5 percentage points · separate judged populations.</p>
<section id="cognitive"><h2>Cognitive Analyzer</h2><p>Loading…</p></section>
<section id="newsletter"><h2>Newsletter V2</h2><p>Loading…</p></section>
<section id="review-panel" hidden><div id="review-body"></div></section>
</main><script>
"""
    + GUARD_REVIEW_PANEL_JS
    + """
const $=id=>document.getElementById(id);
const el=(tag,text)=>{const node=document.createElement(tag);if(text!==undefined)node.textContent=text;return node};
const pct=x=>Number.isFinite(x)?(100*x).toFixed(1)+'%':'—';
const num=x=>Number.isFinite(x)?x.toLocaleString():'—';
const esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt=x=>x?new Date(x).toLocaleString():'—';
function table(headers,rows){return '<div class="scroll"><table><thead><tr>'+headers.map(x=>'<th>'+esc(x)+'</th>').join('')+'</tr></thead><tbody>'+rows.join('')+'</tbody></table></div>'}
function removeInvestigationLink(){const button=$('review-body').querySelector('[data-open-evaluation]');if(button)button.parentElement.remove()}
function add(parent,tag,text,cls){const n=el(tag,text);if(cls)n.className=cls;parent.append(n);return n}
function renderTable(parent,headers,rows){
  const wrap=add(parent,'div',undefined,'scroll'),t=add(wrap,'table'),head=add(t,'thead'),tr=add(head,'tr');
  headers.forEach(x=>add(tr,'th',x));const body=add(t,'tbody');
  rows.forEach(row=>{const tr=add(body,'tr');row.forEach(x=>add(tr,'td',String(x)))});
}
function card(parent,label,value,sub){const c=add(parent,'div',undefined,'card');add(c,'small',label);add(c,'b',value);if(sub)add(c,'small',sub)}
const why=x=>(x||'unavailable').replaceAll('_',' ');
function metric(m){return m?.available?pct(m.value)+' ('+pct(m.ci_low)+' – '+pct(m.ci_high)+')':'— '+why(m?.reason)}
function render(section,name,d){
  section.replaceChildren(el('h2',name));
  if(d.state==='awaiting_frozen_frame'){add(section,'p','Waiting for the reconciled evaluation frame.');return}
  add(section,'p',d.unit+' · frozen study: '+fmt(d.study_start)+' – '+fmt(d.study_end));
  add(section,'p',d.state==='reviewing'?'Review the fixed study sample.':'Collecting new data until '+fmt(d.next_cutoff));
  if(d.estimate_end)add(section,'small','Displayed estimates from completed study ending '+fmt(d.estimate_end));
  const cards=add(section,'div',undefined,'cards');
  card(cards,'Population',num(d.eligible_population),'frame missing: '+num(d.frame_missing));
  card(cards,'Blind labels',num(d.blind_labels),'selected: '+num(d.selected));
  card(cards,'Pending / non-blind',num(d.pending_or_nonblind));
  card(cards,'Insufficient information',num(d.insufficient_information_labels));
  const review=add(section,'div',undefined,'review-actions');
  const next=add(review,'button','Review next sample');next.type='button';next.disabled=!d.next_sample_id;
  const message=add(review,'small',d.next_sample_id?'Complete the fixed blind sample to estimate quality.':d.invalid_labels?'Some selected cases are no longer blind-reviewable.':'No outstanding blind reviews in this study.');
  next.onclick=()=>reviewNext(d.guard_type,next,message);
  if(d.mixed_versions)add(section,'p','Other model/prompt versions excluded from this study: '+num(d.excluded_versions)+' cases.','notice');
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
    if(rows.length){add(section,'h3',key==='analyzer'?'Analyzer by class':'Judge by class');renderTable(section,['Class','Precision (95% CI)','Recall (95% CI)'],rows)}
  }
  add(section,'h3','Sampling');
  const p=d.sampling;
  if(p?.available){
    const plan=add(section,'div',undefined,'cards');
    card(plan,'Frozen study population',num(p.active_population));
    card(plan,'Expected GLIDE labels',num(p.expected_reviews));
    card(plan,'GLIDE selected',num(p.selected_reviews));

    add(section,'p',d.method==='uniform_pilot'?'GLIDE uniform calibration pilot: up to 100 cases. The original census draw is superseded for this study only.':'GLIDE active sampling: probabilities and actual draws are frozen.');
    if(d.monitor){
      const m=d.monitor;
      add(section,'h3','Sequential drift monitoring');
      if(!m.available)add(section,'p','Awaiting sufficient completed studies or variance.');
      for(const [key,signal] of Object.entries(m.components||{})){
        add(section,'p',key+': '+(signal.available?(signal.drift?'Significant quality drop ≥2 points':'No significant drop detected'):why(signal.reason)),signal.drift?'notice':undefined);
      }
    }
    add(section,'small','The achieved interval is calculated after the entire selected sample is blind-labeled. New data requires new prospective draws; no early stopping on ordinary fixed-sample intervals.');
  }else add(section,'p','Sampling unavailable: '+why(p?.reason),'notice');
  add(section,'small','First blind labels only; estimates exclude indeterminate truth from accuracy denominators. Agreement is a proxy, not ground truth. This measures judged decisions, not missed discovery.');
}
let generation=0;
let reviewGeneration=0, reviewSubmitting=false;
function closeReview(){if(reviewSubmitting)return;reviewGeneration++;$('review-panel').hidden=true;$('review-body').replaceChildren()}
guardReviewBindClose(closeReview);
document.addEventListener('click',async e=>{
  const label=e.target.closest('[data-review-label]');
  if(label){
    if(reviewSubmitting)return;
    reviewSubmitting=true;
    const controls=[...$('review-body').querySelectorAll('button')];
    controls.forEach(b=>b.disabled=true);
    try{await guardReviewSubmitLabel(label.dataset.reviewSampleId,label.dataset.reviewLabel)}
    catch(e){const status=$('review-label-status');if(status)status.textContent='Label submission failed: '+e.message}
    finally{reviewSubmitting=false;controls.forEach(b=>b.disabled=false)}
    return;
  }
  if(!reviewSubmitting)handleGuardReviewClick(e);
});
async function reviewNext(guard,button,message){
  // Never open two shared-review panels at once.
  if(reviewSubmitting){message.textContent='Wait for the current label to save.';return}
  button.disabled=true;
  const token=++reviewGeneration;
  const query=new URLSearchParams({guard_type:guard});
  try{
    const response=await fetch('/api/debug/guard/admin/glide-studies?'+query);
    if(!response.ok)throw Error('HTTP '+response.status);
    const data=await response.json();
    if(token!==reviewGeneration)return;
    const sample=data.next_sample_id;
    if(!sample){message.textContent='No pending blind review in this study.';return}
    const detail=await fetch('/api/debug/guard/admin/review-samples/'+encodeURIComponent(sample));
    if(!detail.ok)throw Error('HTTP '+detail.status);
    const d=await detail.json();
    if(token!==reviewGeneration)return;
    $('review-panel').hidden=false;
    guardReviewRenderDetail(d,$('review-body'),()=>{
      removeInvestigationLink();load();
      const actions=add($('review-body'),'div',undefined,'review-actions');
      const next=add(actions,'button','Review next sample');next.type='button';
      const status=add(actions,'small','');
      next.onclick=()=>reviewNext(guard,next,status);
    });
    removeInvestigationLink();
    $('review-panel').scrollIntoView({behavior:'smooth',block:'start'});
  }catch(e){if(token===reviewGeneration)message.textContent='Review unavailable: '+e.message}
  finally{button.disabled=false}
}
async function load(){
 const g=++generation;
 for(const [key,name] of [['cognitive','Cognitive Analyzer'],['newsletter','Newsletter V2']]){
  const root=$(key);root.replaceChildren(el('h2',name),el('p','Loading…'));
  fetch('/api/debug/guard/admin/glide-studies?guard_type='+key)
  .then(async r=>{if(!r.ok)throw Error('HTTP '+r.status);return r.json()})
  .then(d=>{if(g===generation)render(root,name,d)})
  .catch(e=>{if(g===generation)root.replaceChildren(el('h2',name),el('p','Unavailable: '+e.message))});
 }
}
$('reload').addEventListener('click',load);load();setInterval(()=>{if(!reviewSubmitting)load()},30000);
</script></body></html>"""
)
