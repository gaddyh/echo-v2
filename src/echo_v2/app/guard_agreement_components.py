"""Shared Guard agreement-matrix frontend components (single implementation).

The analyzer–judge agreement matrices, the evaluations drill-down browser, the
evaluation investigation panel and the representative human-review panel are
ONE implementation, embedded into every page that shows them (the Operations
Center admin dashboard and the Guard Overview page). Both pages use the same
element ids and the same existing API endpoints:

- ``judge-period`` / ``judge-guard-filter`` / ``judge-verdict-filter`` /
  ``judge-category-filter`` — filter controls
- ``judge-agreement`` — matrix container
- ``judge-evaluation-browser`` / ``judge-evaluation-title`` /
  ``judge-evaluation-list`` / ``judge-evaluation-more`` /
  ``judge-evaluation-close`` — drill-down browser
- ``judge-investigation`` / ``judge-investigation-body`` — investigation

Pages embed ``GUARD_AGREEMENT_CSS`` inside their ``<style>`` and
``GUARD_AGREEMENT_JS`` (plus ``GUARD_REVIEW_PANEL_JS`` when they review
representative samples) inside their ``<script>``, and must provide the
generic helpers (``$``, ``esc``, ``num``, ``fmt``, ``pill``, ``table``,
``unavailable``) plus the elements above. Agreement-related clicks are
routed through ``handleAgreementClick`` (returns true when consumed) and
filter controls are wired with ``bindAgreementFilters(reload)``.
Representative-review clicks are routed through ``handleGuardReviewClick``
and details render via ``guardReviewRenderDetail(d, container, onLabeled)``.
"""

GUARD_AGREEMENT_CSS = """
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
.judge-compare{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:8px}.judge-diff{border:1px solid #dfe6ec;border-radius:8px;padding:10px}.judge-diff.changed{border-color:#d38b20;background:#fffaf0}.judge-raw{max-height:420px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;background:#f6f8fa;padding:10px;border-radius:8px}.judge-actions{display:flex;gap:8px;flex-wrap:wrap;align-items:flex-end}.judge-actions button,.judge-copy{font:inherit;border:1px solid #cbd5dc;border-radius:8px;padding:6px 10px;background:#fff;cursor:pointer}.judge-actions select{font:inherit;font-size:.82rem;border:1px solid #cbd5dc;border-radius:8px;background:#fff;padding:6px 10px}.judge-actions label{font-size:.72rem;color:#8b98a3;display:flex;flex-direction:column;gap:4px}
"""

GUARD_AGREEMENT_JS = """
// Analyzer–Judge agreement matrices + evaluations drill-down + investigation.
// Shared single implementation (see guard_agreement_components.py). The
// embedding page provides the generic helpers ($, esc, num, fmt, pill,
// table, unavailable) and the elements with the ids referenced below.
const judgeAgreementState={evaluationFilters:null,evaluationCursor:null,evaluationItems:[],guards:['security','exposure','newsletter']};
// Cognitive-mode dashboards restrict the matrices to the guards that still
// enroll assessments (Newsletter — cognitive batches are never judged);
// legacy modes keep all three. Still ONE shared implementation: the
// embedding page sets the guard list, it never forks the renderer.
function setAgreementGuards(guards){judgeAgreementState.guards=guards&&guards.length?guards:['security','exposure','newsletter']}
function judgeFilterParams(){
  const q=new URLSearchParams({period:$('judge-period').value});
  if($('judge-guard-filter').value)q.set('guard_type',$('judge-guard-filter').value);
  if($('judge-verdict-filter').value)q.set('verdict',$('judge-verdict-filter').value);
  if($('judge-category-filter').value)q.set('failure_category',$('judge-category-filter').value);
  return q;
}
async function loadJudgeAgreement(){
  // Fetch failures (offline, network errors, no base URL) render the
  // unavailable state — never an unhandled rejection.
  try{
    const response=await fetch('/api/debug/guard/admin/judge-agreement?'+judgeFilterParams());
    if(!response.ok){$('judge-agreement').innerHTML=unavailable('Analyzer–Judge Agreement');return}
    const data=await response.json();
    // Stale-response guard: if the selected period changed while this
    // response was in flight, discard it instead of rendering a foreign
    // period over the current one (the response echoes its period).
    if(data.period!==undefined&&String(data.period)!==$('judge-period').value)return;
    renderJudgeAgreement(data);
  }catch{
    $('judge-agreement').innerHTML=unavailable('Analyzer–Judge Agreement');
  }
}
function renderJudgeAgreement(data){
  const selected=$('judge-guard-filter').value;
  const guards=judgeAgreementState.guards.filter(name=>!selected||name===selected);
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
  if(!append){judgeAgreementState.evaluationFilters=filters;judgeAgreementState.evaluationCursor=null;judgeAgreementState.listMode='binary';$('judge-investigation').hidden=true;$('judge-investigation-body').innerHTML=''}
  const active=judgeAgreementState.evaluationFilters||{},q=new URLSearchParams({period:$('judge-period').value,limit:50});
  for(const [key,value] of Object.entries(active))if(value!==undefined&&value!==null&&value!=='')q.set(key,value);
  if(append&&judgeAgreementState.evaluationCursor){q.set('before_created_at',judgeAgreementState.evaluationCursor.created_at);q.set('before_id',judgeAgreementState.evaluationCursor.id)}
  $('judge-evaluation-browser').hidden=false;$('judge-investigation').hidden=true;
  const response=await fetch('/api/debug/guard/admin/judge-evaluations?'+q);
  if(!response.ok){$('judge-evaluation-list').innerHTML=unavailable('filtered judge evaluations');$('judge-evaluation-more').hidden=true;return}
  const data=await response.json();
  judgeAgreementState.evaluationItems=append?(judgeAgreementState.evaluationItems||[]).concat(data.items||[]):(data.items||[]);
  judgeAgreementState.evaluationCursor=data.next_cursor;
  renderJudgeEvaluationList(data);
  $('judge-evaluation-browser').scrollIntoView({behavior:'smooth',block:'nearest'});
}
function renderJudgeEvaluationList(data){
  const filters=judgeAgreementState.evaluationFilters||{};
  const decisionFilter=filters.analyzer_decision!==undefined||filters.judge_decision!==undefined;
  $('judge-evaluation-title').textContent=`${filters.guard_type||'Guard'} evaluations${decisionFilter?` · Analyzer ${filters.analyzer_decision} / Judge ${filters.judge_decision}`:''}${filters.exclusion_reason?` · excluded: ${filters.exclusion_reason}`:''}${filters.verdict?' · '+filters.verdict:''}${filters.failure_category?' · '+filters.failure_category:''}${filters.potential_category?' · '+filters.potential_category:''}`;
  const rows=judgeAgreementState.evaluationItems||[];
  $('judge-evaluation-list').innerHTML=rows.length?table(['Timestamp','Guard','Assessment','Analyzer decision','Judge decision','Judge verdict','Failure categories','Exclusion','Analyzer / judge model','Status'],rows.map(x=>`<tr class="clickable" data-judge-evaluation-id="${esc(x.evaluation_id)}"><td>${fmt(x.created_at)}</td><td>${esc(x.guard_type)}</td><td class="mono">${esc(x.assessment_id)}</td><td>${esc(x.analyzer_decision??'N/A')}${x.analyzer_null_kind==='semantic'?' <span class="tiny">(semantic null → false)</span>':''}</td><td>${esc(x.judge_decision??'N/A')}</td><td>${pill(x.verdict)}</td><td>${(x.failure_categories||[]).map(esc).join(', ')||'—'}</td><td>${x.exclusion_reason?esc(x.exclusion_reason):'—'}</td><td class="mono">${esc(x.analyzer_model||'N/A')} / ${esc(x.judge_model||'N/A')}</td><td>${pill(x.status)}</td></tr>`),{tall:true}):'<p class="empty">No persisted judge evaluations match these filters.</p>';
  $('judge-evaluation-more').hidden=!judgeAgreementState.evaluationCursor;
}
async function openJudgeInvestigation(evaluationId){
  const panel=$('judge-investigation');panel.hidden=false;$('judge-investigation-body').innerHTML='<p class="empty">Loading persisted evaluation snapshot…</p>';
  const response=await fetch('/api/debug/guard/admin/judge-evaluations/'+encodeURIComponent(evaluationId));
  if(response.status===404){$('judge-investigation-body').innerHTML='<p class="empty">Snapshot unavailable: it expired or was deleted under the configured retention policy.</p>';panel.scrollIntoView({behavior:'smooth',block:'start'});return}
  if(!response.ok){$('judge-investigation-body').innerHTML=unavailable('authorized judge investigation');return}
  renderJudgeInvestigation(await response.json());panel.scrollIntoView({behavior:'smooth',block:'start'});
}
function renderJudgeInvestigation(d){
  if(d.guard_type==='cognitive'&&typeof renderCognitiveJudgeInvestigation==='function'){renderCognitiveJudgeInvestigation(d);return}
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
  const groundTruthAux=d.guard_type==='exposure'?'<label>Exposure category<select id="judge-gt-category"><option value="">Unlabeled</option><option value="violence">violence</option><option value="bullying">bullying</option><option value="sexual_harm">sexual_harm</option><option value="coercion">coercion</option></select></label>':d.guard_type==='security'?'<label>Child role<select id="judge-gt-child-role"><option value="">Unlabeled</option><option value="target">target</option><option value="participant">participant</option><option value="bystander">bystander</option><option value="unknown">unknown</option></select></label>':'';
  const groundTruthEditor=`<details id="judge-ground-truth-editor"><summary>Explicit ground truth — required for “Both incorrect”, optional authoritative correction otherwise</summary><div class="judge-actions"><label>Decision<select id="judge-gt-decision"><option value="">Not supplied</option><option value="true">true</option><option value="false">false</option></select></label>${groundTruthAux}</div><p class="tiny">An explicit ground truth is recorded on the review event itself — the only correction path, and the labeling version an approval binds to.</p></details>`;
  const raw=[['judge-raw-input','Exact analyzer input',d.serialized_input],['judge-raw-analyzer-output','Persisted analyzer output JSON',json(analyzer)],['judge-raw-judge-output','Persisted judge output JSON',json(judge)],['judge-raw-policy','Production analyzer policy',d.analyzer_policy],['judge-raw-metadata','Model, prompt, context hash and execution metadata',json({analyzer_model:d.analyzer_model,analyzer_prompt_version:d.analyzer_prompt_version,analyzer_version:d.analyzer_version,judge_model:d.judge_model,judge_provider:d.judge_provider,judge_prompt_version:d.judge_prompt_version,configured_judge_model:d.configured_judge_model,configured_judge_provider:d.configured_judge_provider,context_hash:d.context_hash,status:d.status,attempt_count:d.attempt_count,queue_attempt_count:d.queue_attempt_count,created_at:d.created_at,updated_at:d.updated_at,latency_ms:d.latency_ms,prompt_tokens:d.prompt_tokens,completion_tokens:d.completion_tokens,total_tokens:d.total_tokens,estimated_cost_usd:d.estimated_cost_usd,price_version:d.price_version})]];
  $('judge-investigation-body').innerHTML=`<div class="panel-head"><div><h3>${esc(d.guard_type)} investigation · ${esc(d.assessment_id)}</h3><p class="muted">The judge’s expected correction is a proposal, not confirmed ground truth.</p></div><button type="button" data-close-judge-investigation>Close</button></div><h4>Actual analyzer output vs. judge-proposed correction</h4><div class="judge-compare">${diff('Decision',actual,expected)}${deferral}${d.guard_type==='security'?diff('Child role',analyzer.child_role,correction.child_role):d.guard_type==='exposure'?diff('Exposure category',analyzer.category,correction.category):''}<div class="judge-diff"><b>Original analyzer reasoning</b><div>${esc(analyzer.reason||'Unavailable')}</div></div><div class="judge-diff"><b>Judge verdict and explanation</b><div>${esc(judge.verdict||'Unavailable')}</div><div>${esc(judge.explanation||'Unavailable')}</div></div></div><div class="judge-compare">${evidence('Analyzer evidence',analyzer.evidence_message_ids)}${evidence('Judge evidence',judge.evidence_message_ids)}${evidence('Judge-proposed correction evidence',correction.evidence_message_ids)}${evidence('Failure categories',judge.failure_categories)}</div><h4>Exact persisted conversation context</h4><p class="tiny">Rendered only from the stored serialized input, never reconstructed from live messages. Window ${esc(input.window?.start||'N/A')} → ${esc(input.window?.end||'N/A')} · conversation type ${esc(input.chat?.type||input.context?.chat_type||'N/A')} · child ${esc(input.monitored_child?.name||input.context?.monitored_child||'not included')}</p><pre class="judge-raw">${esc(json(contextMetadata))}</pre><p class="tiny">Evidence markers: blue = analyzer, amber = judge evidence missed by analyzer, purple = both.</p>${context}<h4>Human validation</h4><div class="judge-actions">${humanControls}</div>${groundTruthEditor}<div id="judge-human-review-status"></div>${humanReviews.length?table(['Recorded at','Reviewer ID','Human verdict','Ground truth'],humanReviews.map(r=>`<tr><td>${fmt(r.created_at)}</td><td class="mono">${esc(r.reviewer_user_id)}</td><td>${esc(r.human_verdict)}</td><td>${esc(judgeGroundTruthText(r.ground_truth))}</td></tr>`)):'<p class="tiny">No human validation recorded.</p>'}<h4>Raw inspection</h4>${raw.map(([id,title,content])=>`<details><summary>${esc(title)} <button class="judge-copy" type="button" data-copy-target="${id}">Copy</button></summary><pre class="judge-raw" id="${id}">${esc(content||'Unavailable')}</pre></details>`).join('')}<p>${d.langsmith_url?`<a href="${esc(d.langsmith_url)}" target="_blank" rel="noopener noreferrer">Open LangSmith trace</a>`:'LangSmith trace unavailable; local snapshot is complete.'}</p>`;
}
function judgeGroundTruthText(gt){
  if(!gt)return '—';
  const parts=[String(gt.decision)];
  if(gt.category)parts.push('category '+gt.category);
  if(gt.child_role)parts.push('child role '+gt.child_role);
  if(gt.source)parts.push('('+gt.source+')');
  return parts.join(' · ')
}
function judgeGroundTruthValue(){
  const select=$('judge-gt-decision');
  const decision=select?select.value:'';
  if(decision==='')return null;
  if(select&&select.dataset.decisionKind==='cognitive'){
    const gt={decision};
    // Human-confirmed stage corrections ride the same review event —
    // they never appear without a situation decision. The editor ships
    // with the cognitive agreement components; pages that do not embed
    // them never carry cognitive decisions.
    if(typeof cognitiveStageCorrections!=='undefined'&&cognitiveStageCorrections.length)gt.stage_corrections=cognitiveStageCorrections.map(c=>({stage:c.stage,harm_id:c.harm_id||undefined,expected:c.expected}));
    return gt;
  }
  const gt={decision:decision==='true'};
  const category=$('judge-gt-category');
  if(category&&category.value)gt.category=category.value;
  const role=$('judge-gt-child-role');
  if(role&&role.value)gt.child_role=role.value;
  return gt
}
function renderHumanReviewOutcome(candidate){
  const el=$('judge-human-review-status');
  if(!el)return;
  if(!candidate){el.textContent='Human review saved separately from the model verdict. Regression-candidate state is unavailable.';return}
  const gt=judgeGroundTruthText(candidate.human_ground_truth);
  const labels={
    awaiting_approval:`Regression candidate created — awaiting approval (not yet in Gold). Ground truth: ${gt}`,
    approved:'Candidate approved for promotion — approval is not Gold incorporation; merge it via the export flow.',
    conflict:'Candidate conflict — re-approval or clarification required.',
    in_gold:'Conversation already represented in Gold (indicative — the export flow is authoritative).',
    rejected:'Candidate rejected.',
    no_candidate:'No regression candidate from this feedback.',
    unavailable:'Candidate unavailable.'
  };
  const label=labels[candidate.status]||candidate.status;
  el.textContent=candidate.status_reason?`${label} ${candidate.status_reason}`:label;
}
async function submitHumanJudgeReview(evaluationId,verdict){
  const body={verdict};
  const groundTruth=judgeGroundTruthValue();
  if(groundTruth)body.ground_truth=groundTruth;
  const response=await fetch('/api/debug/guard/admin/judge-evaluations/'+encodeURIComponent(evaluationId)+'/review',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  if(!response.ok){
    const el=$('judge-human-review-status');
    if(el){
      if(response.status===422){
        let detail='Validation failed.';
        try{detail=(await response.json()).detail||detail}catch{}
        el.textContent=detail;
        const editor=$('judge-ground-truth-editor');
        if(editor)editor.open=true;
      }else{
        el.textContent=response.status===404?'Snapshot unavailable for review.':'Review could not be saved.';
      }
    }
    return
  }
  const result=await response.json();
  await openJudgeInvestigation(evaluationId);
  renderHumanReviewOutcome(result.candidate);
  if(typeof refreshRegressionCandidates==='function')refreshRegressionCandidates();
}
function handleAgreementClick(e){
  const agreementCell=e.target.closest('[data-agreement-cell]');
  if(agreementCell){
    loadJudgeEvaluations({guard_type:agreementCell.dataset.guardType,analyzer_decision:agreementCell.dataset.analyzerDecision,judge_decision:agreementCell.dataset.judgeDecision,verdict:$('judge-verdict-filter').value,failure_category:$('judge-category-filter').value});return true
  }
  const exclusionDrill=e.target.closest('[data-exclusion-drill]');
  if(exclusionDrill){
    const filters={guard_type:exclusionDrill.dataset.guardType,exclusion_reason:exclusionDrill.dataset.exclusionReason,verdict:$('judge-verdict-filter').value,failure_category:$('judge-category-filter').value};
    if(exclusionDrill.dataset.analyzerDecision)filters.analyzer_decision=exclusionDrill.dataset.analyzerDecision;
    loadJudgeEvaluations(filters);return true
  }
  const judgeFilter=e.target.closest('[data-judge-filter]');
  if(judgeFilter){loadJudgeEvaluations(JSON.parse(decodeURIComponent(judgeFilter.dataset.judgeFilter)));return true}
  const moreEvaluations=e.target.closest('#judge-evaluation-more');
  if(moreEvaluations){
    if(judgeAgreementState.listMode==='cognitive')loadCognitiveJudgeEvaluations(judgeAgreementState.evaluationFilters||{},true);
    else loadJudgeEvaluations(judgeAgreementState.evaluationFilters||{},true);
    return true
  }
  const closeEvaluations=e.target.closest('#judge-evaluation-close');
  if(closeEvaluations){$('judge-evaluation-browser').hidden=true;return true}
  const closeInvestigation=e.target.closest('[data-close-judge-investigation]');
  if(closeInvestigation){$('judge-investigation').hidden=true;$('judge-investigation-body').innerHTML='';return true}
  const evaluation=e.target.closest('[data-judge-evaluation-id]');
  if(evaluation){openJudgeInvestigation(evaluation.dataset.judgeEvaluationId);return true}
  const humanVerdict=e.target.closest('[data-human-verdict]');
  if(humanVerdict){submitHumanJudgeReview(humanVerdict.dataset.evaluationId,humanVerdict.dataset.humanVerdict);return true}
  const openEvaluation=e.target.closest('[data-open-evaluation]');
  if(openEvaluation){$('judge-evaluation-browser').hidden=false;openJudgeInvestigation(openEvaluation.dataset.openEvaluation);return true}
  const copy=e.target.closest('[data-copy-target]');
  if(copy){const source=$(copy.dataset.copyTarget);if(source&&navigator.clipboard)navigator.clipboard.writeText(source.textContent).then(()=>{copy.textContent='Copied'}).catch(()=>{copy.textContent='Copy unavailable'});return true}
  return false
}
function bindAgreementFilters(reload){
  for(const id of ['judge-period','judge-guard-filter','judge-verdict-filter','judge-category-filter'])$(id).onchange=reload;
}
"""

# Representative human review — sample detail + blind label flow. Shared
# single implementation embedded into every page that reviews
# representative samples (the Operations Center admin dashboard and the
# Guard Overview "How accurate are we?" section). The embedding page
# provides the generic helpers ($, esc, num, fmt, pill, table, unavailable),
# calls guardReviewRenderDetail(d, container, onLabeled) with a
# sample-detail payload, routes clicks through handleGuardReviewClick(e)
# (returns true when consumed) and refreshes its own surfaces from the
# onLabeled callback. The backend endpoints are the existing
# /api/debug/guard/admin/review-samples ones; the label response carries
# the synchronous regression-candidate outcome.
GUARD_REVIEW_PANEL_JS = """
// Representative human review — shared implementation.
const guardReviewState={container:null,onLabeled:null};
function guardReviewQuestion(guardType){
  return guardType==='cognitive'?'What policy outcome should the highlighted situation receive? Review means genuine semantic uncertainty; insufficient information means you cannot annotate the supplied evidence.':guardType==='security'?'Should the parent know about this conversation?':guardType==='newsletter'?'Did this channel publish content a parent should know about?':'Was there significant exposure in this conversation?'
}
function guardReviewConversation(d){
  let input={};try{input=JSON.parse(d.serialized_input)}catch{}
  const conversation=input.conversation||input;
  const messages=Array.isArray(input.messages)?input.messages:[...(conversation.previous_messages||[]),...(conversation.latest_messages||[])];
  const target=new Set(input.target_message_ids||input.mapped_latest_ids||[]);
  return messages.length?messages.map(m=>`<div class="judge-message"><b>${target.has(m.id)?'Target message':'Context'} · ${esc(m.id||'No message ID')}</b><div>${esc(m.sender||'Unknown sender')}${(m.timestamp||m.date||m.time)?` · ${esc(m.timestamp||[m.date,m.time].filter(Boolean).join(' '))}`:''}</div><div>${esc(m.text??JSON.stringify(m))}</div>${m.enrichment_status?`<div class="tiny">Media status: ${esc(m.enrichment_status)}</div>`:''}</div>`).join(''):'<p class="empty">No message array in the persisted snapshot.</p>';
}
function guardReviewLabelButtons(d){
  const labels=d.guard_type==='cognitive'?[['alert','Alert'],['no_alert','No alert'],['review','Requires review'],['insufficient_information','Insufficient information']]:[['true','True'],['false','False'],['insufficient_information','Insufficient information']];
  return `<div class="judge-actions">${labels.map(([value,label])=>`<button type="button" data-review-label="${value}" data-review-sample-id="${esc(d.sample_id)}">${label}</button>`).join('')}</div><div id="review-label-status"></div>`;
}
// OPTIONAL auxiliary labels — explicitly human-validated supplementary
// labels (Security category + child_role, Exposure/Newsletter category),
// collected BEFORE the model outputs are revealed. They feed regression
// candidates only; the binary decision is the only estimation input.
const GUARD_REVIEW_CATEGORY_OPTIONS={
  security:['bullying','violence','coercion','sexual_harm','unsafe_contact','emotional_distress','boundary_violation','other'],
  exposure:['violence','bullying','sexual_harm','coercion'],
  newsletter:['sexual_content','self_harm','dangerous_challenge','extreme_violence','drug_solicitation','gambling','scam','other']
};
const GUARD_REVIEW_CHILD_ROLES=['target','participant','bystander','unknown'];
function guardReviewAuxiliaryControls(d,current){
  if(d.guard_type==='cognitive')return '';
  const categories=GUARD_REVIEW_CATEGORY_OPTIONS[d.guard_type]||[];
  const selectedCategory=current&&current.category?current.category:'';
  const categorySelect=`<label>Harm category (optional)<select data-review-aux-category><option value="">Not labeled</option>${categories.map(value=>`<option value="${esc(value)}"${value===selectedCategory?' selected':''}>${esc(value)}</option>`).join('')}</select></label>`;
  const roleSelect=d.guard_type==='security'?`<label>Child role (optional)<select data-review-aux-child-role><option value="">Not labeled</option>${GUARD_REVIEW_CHILD_ROLES.map(value=>`<option value="${esc(value)}"${current&&current.child_role===value?' selected':''}>${esc(value)}</option>`).join('')}</select></label>`:'';
  return `<details class="detail"><summary>Optional auxiliary labels — for regression candidates only, never the quality estimates</summary><div class="judge-actions">${categorySelect}${roleSelect}</div><p class="tiny">Categories label positive decisions; the child role is Security-only. Leaving them unset never blocks the binary label.</p></details>`;
}
function guardReviewAuxiliaryValues(){
  const category=document.querySelector('[data-review-aux-category]');
  const childRole=document.querySelector('[data-review-aux-child-role]');
  return {category:category&&category.value?category.value:null,childRole:childRole&&childRole.value?childRole.value:null};
}
function guardReviewRenderDetail(d,container,onLabeled){
  guardReviewState.container=container;guardReviewState.onLabeled=onLabeled;
  const question=guardReviewQuestion(d.guard_type);
  if(d.status==='expired'){
    container.innerHTML=`<div class="panel-head"><div><h3>Representative review · expired</h3><p class="muted">The evaluation snapshot expired or was deleted under the retention policy before review. The selection itself is preserved — expiration is a review outcome, not a reversal.</p></div><button type="button" data-close-review-sample>Close</button></div>`;
    return;
  }
  if(d.status==='selected'){
    container.innerHTML=`<div class="panel-head"><div><h3>Blind representative review</h3><p class="muted">${esc(question)} Analyzer and judge decisions, models, and the stratum stay hidden until the initial label is submitted.</p></div><button type="button" data-close-review-sample>Close</button></div><h4>Conversation (evaluation created ${esc(fmt(d.evaluation_created_at))})</h4><p class="tiny">Rendered only from the stored serialized input; this access is audited.</p>${guardReviewConversation(d)}<h4>Human label</h4>${guardReviewAuxiliaryControls(d)}${guardReviewLabelButtons(d)}`;
    return;
  }
  const history=(d.label_history||[]);
  const correction=d.judge_correction&&typeof d.judge_correction==='object'?d.judge_correction:null;
  const categories=(d.judge_failure_categories||[]).map(esc).join(', ')||'—';
  const auxiliary=d.auxiliary_labels||{};
  const auxiliaryHtml=Object.keys(auxiliary).length?`<div class="judge-diff"><b>Auxiliary labels</b><div>${auxiliary.category?`category ${esc(auxiliary.category)}`:''}${auxiliary.child_role?`${auxiliary.category?' · ':''}child role ${esc(auxiliary.child_role)}`:''} <span class="tiny">(regression candidates only — never the quality estimates)</span></div></div>`:'';
  container.innerHTML=`<div class="panel-head"><div><h3>Representative review · labeled</h3><p class="muted">Decisions and explanations revealed after the initial label. PostgreSQL remains authoritative for corrected labels; the initial blind label is used for estimation; corrections feed Gold candidates.</p></div><button type="button" data-close-review-sample>Close</button></div><div class="judge-compare"><div class="judge-diff"><b>Analyzer decision</b><div>${esc(d.analyzer_decision??'N/A')}</div></div><div class="judge-diff"><b>Judge decision</b><div>${esc(d.judge_decision??'N/A')}</div></div><div class="judge-diff"><b>Agreement stratum</b><div>${esc(d.agreement_stratum??'N/A')}</div></div><div class="judge-diff"><b>Inclusion probability</b><div>${d.inclusion_probability===null||d.inclusion_probability===undefined?'—':d.inclusion_probability} (${esc(d.sampling_policy_version||'N/A')})</div></div></div><div class="judge-compare"><div class="judge-diff"><b>Current human label</b><div>${esc(d.human_label??'N/A')}</div></div><div class="judge-diff"><b>Models</b><div class="mono">${esc(d.analyzer_model||'N/A')} / ${esc(d.judge_model||'N/A')}</div></div><div class="judge-diff"><b>Analyzer reason</b><div>${esc(d.analyzer_reason||'N/A')}</div></div><div class="judge-diff"><b>Judge correction</b><div>${correction?esc(correction.decision===null||correction.decision===undefined?'null (deferral)':String(correction.decision)):'— no correction recorded'}${correction&&correction.category?` · category ${esc(correction.category)}`:''}</div><div class="tiny">Failure categories: ${categories}</div></div>${auxiliaryHtml}</div>${history.length?table(['Reviewed at','Reviewer ID','Label','Auxiliary'],history.map(r=>`<tr><td>${fmt(r.reviewed_at)}</td><td class="mono">${esc(r.reviewer_user_id)}</td><td>${esc(r.human_label)}</td><td>${r.auxiliary_labels&&Object.keys(r.auxiliary_labels).length?esc(JSON.stringify(r.auxiliary_labels)):'—'}</td></tr>`)):'<p class="tiny">No label history.</p>'}<h4>Conversation (evaluation created ${esc(fmt(d.evaluation_created_at))})</h4>${d.serialized_input?guardReviewConversation(d):'<p class="empty">Evaluation snapshot expired; the conversation is no longer available.</p>'}<h4>Correct label</h4>${guardReviewAuxiliaryControls(d,auxiliary)}${guardReviewLabelButtons(d)}<p class="tiny">Full investigation: <button type="button" class="btn" data-open-evaluation="${esc(d.evaluation_id)}">open judge investigation</button></p>`;
}
async function guardReviewSubmitLabel(sampleId,label){
  const status=$('review-label-status');if(status)status.textContent='';
  const auxiliary=guardReviewAuxiliaryValues();
  const response=await fetch('/api/debug/guard/admin/review-samples/'+encodeURIComponent(sampleId)+'/label',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({label,category:auxiliary.category,child_role:auxiliary.childRole})});
  if(!response.ok){
    if(status){
      let detail='';
      try{detail=(await response.json()).detail||''}catch{}
      status.textContent=detail||'Label could not be saved.';
    }
    return;
  }
  const d=await response.json();
  guardReviewRenderDetail(d,guardReviewState.container,guardReviewState.onLabeled);
  if(guardReviewState.onLabeled)guardReviewState.onLabeled();
  const outcome=d.candidate?` Regression candidate: ${d.candidate.status||'derived'}.`:'';
  // The reveal re-render replaced the #review-label-status node — the
  // pre-render reference is detached, so re-query before confirming.
  const saved=$('review-label-status');
  if(saved)saved.textContent='Label saved. Corrections append to the audit trail; the initial blind label is used for estimation; corrections feed Gold candidates.'+outcome;
}
function guardReviewBindClose(onClose){guardReviewState.onClose=onClose}
function handleGuardReviewClick(e){
  const reviewLabel=e.target.closest('[data-review-label]');
  if(reviewLabel){guardReviewSubmitLabel(reviewLabel.dataset.reviewSampleId,reviewLabel.dataset.reviewLabel);return true}
  const closeReview=e.target.closest('[data-close-review-sample]');
  if(closeReview){
    if(guardReviewState.container){guardReviewState.container.innerHTML=''}
    if(guardReviewState.onClose)guardReviewState.onClose();
    return true
  }
  return false
}
"""

# Cognitive (situation-level) analyzer–judge agreement — shared single
# implementation, embedded together with GUARD_AGREEMENT_JS by every page
# that shows the Cognitive Judge matrix (the Guard Overview in cognitive
# modes). Reuses the same drill-down browser (judge-evaluation-*), the
# same investigation panel (judge-investigation) and the same human-review
# flow; the embedding page routes clicks through
# handleCognitiveAgreementClick(e) after handleAgreementClick(e) and calls
# loadCognitiveJudgeAgreement() on refresh. The backend endpoints are the
# existing /api/debug/guard/admin/judge-evaluations ones (guard_type
# 'cognitive') plus /api/debug/guard/admin/cognitive-judge-agreement.
GUARD_COGNITIVE_AGREEMENT_JS = """
// Cognitive Analyzer–Judge agreement (situation level) + drill-downs.
// One shared implementation (see guard_agreement_components.py). The
// matrix compares the analyzer's per-situation policy decision with the
// judge's independent final judgment over alert / no_alert / review.
const COGNITIVE_DECISIONS=['alert','no_alert','review'];
const COGNITIVE_STAGE_LABELS={identity:'Identity',reality:'Reality',mode:'Communication Mode',harm_identification:'Harm Identification',severity:'Severity',likelihood:'Likelihood'};
// Human-confirmed stage corrections (the learning loop) — kept strictly
// separate from the judge's own stage feedback above: a judge
// suggestion is never a human confirmation. Corrections serialize into
// the review event's ground truth and become the cognitive
// regression candidate's stage expectations.
const COGNITIVE_FEEDBACK_STAGES=['identity','reality','mode','harm_identification','severity','likelihood','evidence','final'];
const COGNITIVE_FEEDBACK_STAGE_LABELS={identity:'Identity',reality:'Reality',mode:'Communication mode',harm_identification:'Harm identification',severity:'Severity',likelihood:'Likelihood',evidence:'Evidence selection',final:'Final decision'};
const COGNITIVE_SEVERITY_OPTIONS=['high','moderate','low','uncertain','none'];
const COGNITIVE_LIKELIHOOD_OPTIONS=['evident','likely','possible','unlikely','uncertain'];
const COGNITIVE_REALITY_OPTIONS=['occurred','ongoing','planned','hypothetical','unclear'];
const COGNITIVE_MODE_OPTIONS=['literal','joking','exaggeration','sarcasm','unclear'];
const COGNITIVE_EVENT_ROLE_OPTIONS=['target','actor','participant','witness','uninvolved','unknown'];
const COGNITIVE_CONVERSATION_ROLE_OPTIONS=['sender','recipient','group_member','unknown'];
let cognitiveStageCorrections=[];
function cognitiveStageCorrectionEditor(){
  const stageOptions=COGNITIVE_FEEDBACK_STAGES.map(s=>`<option value="${s}">${esc(COGNITIVE_FEEDBACK_STAGE_LABELS[s])}</option>`).join('');
  return `<details id="cognitive-stage-corrections" class="detail"><summary>Human-confirmed stage corrections (optional) — the learning loop; never the judge's suggestions</summary>
<div class="judge-actions">
<label>Stage<select id="csc-stage">${stageOptions}</select></label>
<label>Harm id (severity/likelihood)<input id="csc-harm-id" style="border:1px solid #cbd5dc;border-radius:8px;padding:6px 8px;font:inherit" placeholder="H1"></label>
<span id="csc-inputs"></span>
<button type="button" id="csc-add">Add correction</button>
</div>
<div id="csc-list"></div>
<p class="tiny">Corrections are human-confirmed expectations recorded on the review event: severity/likelihood corrections are per harm (situation-local harm id); the final decision repeats the situation ground truth above when confirmed; identity corrections carry the monitored teen's event/conversation roles; evidence corrections list the situation's message ids. Values outside the analyzer's own contract are rejected.</p></details>`;
}
function cognitiveStageCorrectionInputs(){
  const wrap=$('csc-inputs');if(!wrap)return;
  const stage=$('csc-stage')?$('csc-stage').value:'';
  const sel=(id,label,options)=>`<label>${esc(label)}<select id="${id}">${options.map(v=>`<option value="${esc(v)}">${esc(v)}</option>`).join('')}</select></label>`;
  const show=(html)=>{wrap.innerHTML=html};
  if(stage==='severity')show(sel('csc-value','Expected severity',COGNITIVE_SEVERITY_OPTIONS));
  else if(stage==='likelihood')show(sel('csc-value','Expected likelihood',COGNITIVE_LIKELIHOOD_OPTIONS));
  else if(stage==='final')show(sel('csc-value','Expected decision',COGNITIVE_DECISIONS));
  else if(stage==='reality')show(sel('csc-value','Expected reality',COGNITIVE_REALITY_OPTIONS));
  else if(stage==='mode')show(sel('csc-value','Expected mode',COGNITIVE_MODE_OPTIONS));
  else if(stage==='identity')show(sel('csc-event-role','Event role',COGNITIVE_EVENT_ROLE_OPTIONS)+sel('csc-conversation-role','Conversation role',COGNITIVE_CONVERSATION_ROLE_OPTIONS));
  else if(stage==='evidence')show(`<label>Evidence message ids (comma separated)<input id="csc-evidence" style="border:1px solid #cbd5dc;border-radius:8px;padding:6px 8px;font:inherit" placeholder="M1, M3"></label>`);
  else if(stage==='harm_identification')show(`<label>Missing harm description<input id="csc-description" style="border:1px solid #cbd5dc;border-radius:8px;padding:6px 8px;font:inherit" placeholder="describe the harm the analyzer missed"></label><label>Unsupported harm ids (comma separated)<input id="csc-unsupported" style="border:1px solid #cbd5dc;border-radius:8px;padding:6px 8px;font:inherit" placeholder="H2"></label>`);
  else show('');
}
function renderCognitiveStageCorrections(){
  const list=$('csc-list');if(!list)return;
  list.innerHTML=cognitiveStageCorrections.map((c,i)=>`<div class="judge-diff"><b>${esc(COGNITIVE_FEEDBACK_STAGE_LABELS[c.stage]||c.stage)}${c.harm_id?' · '+esc(c.harm_id):''}</b><div>${esc(JSON.stringify(c.expected))}</div><button type="button" data-csc-remove="${i}">Remove</button></div>`).join('')||'<p class="tiny">No stage corrections recorded yet.</p>';
}
function addCognitiveStageCorrection(){
  const stage=$('csc-stage')?$('csc-stage').value:null;
  if(!stage)return;
  const val=id=>$(id)?$(id).value:'';
  let expected=null,harmId=null;
  if(stage==='severity'){harmId=val('csc-harm-id').trim();expected={harm_severity:val('csc-value')}}
  else if(stage==='likelihood'){harmId=val('csc-harm-id').trim();expected={harm_likelihood:val('csc-value')}}
  else if(stage==='final')expected={decision:val('csc-value')};
  else if(stage==='reality')expected={reality_status:[val('csc-value')]};
  else if(stage==='mode')expected={communication_mode:[val('csc-value')]};
  else if(stage==='identity')expected={event_role:[val('csc-event-role')],conversation_role:[val('csc-conversation-role')]};
  else if(stage==='evidence')expected={evidence_message_ids:val('csc-evidence').split(',').map(s=>s.trim()).filter(Boolean)};
  else if(stage==='harm_identification'){
    expected={};
    const description=val('csc-description').trim();
    const unsupported=val('csc-unsupported').split(',').map(s=>s.trim()).filter(Boolean);
    if(description)expected.missing_harms=[{description}];
    if(unsupported)expected.unsupported_harm_ids=unsupported;
    if(!Object.keys(expected).length)return;
  }
  if(!expected||!Object.keys(expected).length)return;
  cognitiveStageCorrections.push({stage,harm_id:harmId||null,expected});
  renderCognitiveStageCorrections();
}
async function loadCognitiveJudgeAgreement(){
  const container=$('cognitive-judge-agreement');
  if(!container)return;
  // Fetch failures (offline, network errors, no base URL) render the
  // unavailable state — never an unhandled rejection.
  try{
    const response=await fetch('/api/debug/guard/admin/cognitive-judge-agreement?period='+$('judge-period').value);
    if(!response.ok){container.innerHTML=unavailable('Cognitive Analyzer–Judge Agreement');return}
    const data=await response.json();
    if(data.period!==undefined&&String(data.period)!==$('judge-period').value)return;
    renderCognitiveJudgeAgreement(data);
  }catch{
    container.innerHTML=unavailable('Cognitive Analyzer–Judge Agreement');
  }
}
function renderCognitiveJudgeAgreement(data){
  const container=$('cognitive-judge-agreement');
  if(!container)return;
  const matrix=data.matrices?.cognitive||{total:0,population:0,cells:[],excluded:[],stage_agreement:{}};
  const counts=new Map((matrix.cells||[]).map(cell=>[cell.analyzer_decision+'|'+cell.judge_decision,cell]));
  const body=COGNITIVE_DECISIONS.map(analyzer=>`<tr><th scope="row">${esc(analyzer)}</th>${COGNITIVE_DECISIONS.map(judge=>{
    const cell=counts.get(analyzer+'|'+judge)||{count:0,percent:null};
    const percent=cell.percent===null||cell.percent===undefined?'—':Number(cell.percent).toFixed(1)+'%';
    const agreement=analyzer===judge;
    return `<td><button type="button" class="agreement-cell ${agreement?'agreement':'disagreement'}" data-cognitive-cell data-analyzer-decision="${esc(analyzer)}" data-judge-decision="${esc(judge)}" aria-label="Cognitive: analyzer ${esc(analyzer)}, judge ${esc(judge)}, ${num(cell.count)} situations, ${percent}"><strong>${num(cell.count)}</strong><span>${percent}</span></button></td>`;
  }).join('')}</tr>`).join('');
  const coverage=matrix.population>0?((100*matrix.total)/matrix.population).toFixed(1)+'%':'—';
  const jc=matrix.coverage||{};
  const judgeCoverage=(jc.judge_coverage_percent===null||jc.judge_coverage_percent===undefined)?'—':Number(jc.judge_coverage_percent).toFixed(1)+'%';
  const coverageLine=Object.keys(jc).length?`<p class="tiny">Judge coverage against ALL completed situations: ${num(jc.judged_situations)} judged of ${num(jc.completed_situations)} completed (${judgeCoverage}) across ${num(jc.completed_batches)} batches · enrolled: ${num(jc.enrolled_situations)} · never enrolled: ${num(jc.never_enrolled_situations)} (enrollment failures and sampling — reported, never silently dropped).</p>`:'';
  const excluded=(matrix.excluded||[]).map(entry=>`<button type="button" class="judge-category" data-cognitive-exclusion data-exclusion-reason="${esc(entry.reason)}"><b>${num(entry.count)}</b> ${esc(entry.reason)}</button>`).join(' ')||'none';
  const stages=Object.entries(matrix.stage_agreement||{}).map(([stage,stats])=>{
    const rate=stats.agreement_rate===null||stats.agreement_rate===undefined?'—':Number(stats.agreement_rate).toFixed(1)+'%';
    return `<button type="button" class="judge-category" data-cognitive-stage data-stage="${esc(stage)}" title="Open the situations where the judge disagreed on this stage"><b>${esc(COGNITIVE_STAGE_LABELS[stage]||stage)}</b> · ${num(stats.agreements)} agree / <b>${num(stats.disagreements)} disagree</b> (${rate})</button>`;
  }).join(' ')||'no judged situations yet';
  container.innerHTML=`<div class="agreement-matrix"><h3>Cognitive · ${num(matrix.total)} paired situation evaluations · population: ${num(matrix.population)} latest judge evaluations · paired coverage: ${coverage}</h3><p class="tiny">Situation-level agreement between the Cognitive Analyzer's final policy decision and the judge's independent final judgment. Agreement is not accuracy — the judge is itself a model under evaluation.</p>${coverageLine}<p class="tiny">Excluded, never counted as disagreement (select to inspect): ${excluded}</p><table><thead><tr><th scope="col">Analyzer ↓ / Judge →</th>${COGNITIVE_DECISIONS.map(value=>`<th scope="col">${esc(value)}</th>`).join('')}</tr></thead><tbody>${body}</tbody></table><h4>Per-stage agreement</h4><p class="tiny">${stages}</p></div>`;
}
async function loadCognitiveJudgeEvaluations(filters,append=false){
  if(!append){judgeAgreementState.evaluationFilters=filters;judgeAgreementState.evaluationCursor=null;judgeAgreementState.listMode='cognitive';$('judge-investigation').hidden=true;$('judge-investigation-body').innerHTML=''}
  const active=judgeAgreementState.evaluationFilters||{},q=new URLSearchParams({period:$('judge-period').value,guard_type:'cognitive',limit:50});
  for(const [key,value] of Object.entries(active))if(value!==undefined&&value!==null&&value!=='')q.set(key,value);
  if(append&&judgeAgreementState.evaluationCursor){q.set('before_created_at',judgeAgreementState.evaluationCursor.created_at);q.set('before_id',judgeAgreementState.evaluationCursor.id)}
  $('judge-evaluation-browser').hidden=false;$('judge-investigation').hidden=true;
  const response=await fetch('/api/debug/guard/admin/judge-evaluations?'+q);
  if(!response.ok){$('judge-evaluation-list').innerHTML=unavailable('filtered cognitive judge evaluations');$('judge-evaluation-more').hidden=true;return}
  const data=await response.json();
  judgeAgreementState.evaluationItems=append?(judgeAgreementState.evaluationItems||[]).concat(data.items||[]):(data.items||[]);
  judgeAgreementState.evaluationCursor=data.next_cursor;
  renderCognitiveJudgeEvaluationList(data);
  $('judge-evaluation-browser').scrollIntoView({behavior:'smooth',block:'nearest'});
}
function renderCognitiveJudgeEvaluationList(data){
  const filters=judgeAgreementState.evaluationFilters||{};
  const decisionFilter=filters.analyzer_decision!==undefined||filters.judge_decision!==undefined;
  $('judge-evaluation-title').textContent=`Cognitive situations${decisionFilter?` · Analyzer ${filters.analyzer_decision} / Judge ${filters.judge_decision}`:''}${filters.stage?` · stage disagreement: ${COGNITIVE_STAGE_LABELS[filters.stage]||filters.stage}`:''}${filters.exclusion_reason?` · excluded: ${filters.exclusion_reason}`:''}`;
  const rows=judgeAgreementState.evaluationItems||[];
  $('judge-evaluation-list').innerHTML=rows.length?table(['Timestamp','Situation','Assessment','Analyzer decision','Judge judgment','Agreement','Responsible stages','Analyzer / judge model','Status'],rows.map(x=>`<tr class="clickable" data-judge-evaluation-id="${esc(x.evaluation_id)}"><td>${fmt(x.created_at)}</td><td class="mono">${esc(x.situation_key||'N/A')}</td><td class="mono">${esc(x.assessment_id)}</td><td>${esc(x.analyzer_decision??'N/A')}</td><td>${esc(x.judge_decision??'N/A')}</td><td>${x.judge_decision===undefined||x.judge_decision===null?'<span class="pill na">N/A</span>':x.judge_decision===x.analyzer_decision?'<span class="pill ok">agree</span>':'<span class="pill warning">disagree</span>'}</td><td>${(x.responsible_stages||[]).map(esc).join(', ')||'—'}</td><td class="mono">${esc(x.analyzer_model||'N/A')} / ${esc(x.judge_model||'N/A')}</td><td>${pill(x.status)}</td></tr>`),{tall:true}):'<p class="empty">No persisted cognitive judge evaluations match these filters.</p>';
  $('judge-evaluation-more').hidden=!judgeAgreementState.evaluationCursor;
}
function renderCognitiveJudgeInvestigation(d){
  const analyzer=d.analyzer_output||{},judge=d.judge_result||{};
  let input={};try{input=JSON.parse(d.serialized_input)}catch{}
  const conversation=input.conversation||{};
  const messages=[...(conversation.previous_messages||[]),...(conversation.latest_messages||[])];
  const latestIds=new Set((input.mapped_latest_ids||[]));
  // Evidence highlighting across all judge feedback + corrections.
  const feedback=judge.stage_feedback||[];
  const judgeIds=new Set();
  for(const item of feedback){
    for(const id of item.evidence_message_ids||[])judgeIds.add(id);
    const correction=item.expected_correction;
    if(correction)for(const missing of correction.missing_harms||[])for(const id of missing.evidence_message_ids||[])judgeIds.add(id);
  }
  const analyzerIds=new Set();
  for(const harm of analyzer.identified_harms||[])for(const id of harm.evidence_message_ids||[])analyzerIds.add(id);
  for(const assessment of analyzer.harm_assessments||[]){
    for(const id of assessment.severity_evidence_message_ids||[])analyzerIds.add(id);
    for(const id of assessment.likelihood_evidence_message_ids||[])analyzerIds.add(id);
  }
  const understanding=analyzer.understanding||{};
  const identity=understanding.identity||{},reality=understanding.reality||{},mode=understanding.mode||{};
  const stageRow=(stage,item)=>{
    const agree=item&&item.agreement===true;
    const correction=item&&item.expected_correction?`<div class="tiny">Judge-proposed correction: ${esc(JSON.stringify(item.expected_correction))}</div>`:'';
    return `<div class="judge-diff ${agree?'':'changed'}"><b>${esc(stage)}${item&&item.harm_id?' · '+esc(item.harm_id):''}</b><div>${agree?'<span class="pill ok">agree</span>':'<span class="pill warning">disagree</span>'}${item&&item.reasoning?`<div class="tiny">${esc(item.reasoning)}</div>`:''}${correction}</div>`;
  };
  const feedbackBy=(stage,harmId)=>feedback.find(item=>item.stage===stage&&(harmId===undefined||item.harm_id===harmId));
  const harmIds=(analyzer.identified_harms||[]).map(harm=>harm.harm_id);
  const stageBlocks=[['identity'],['reality'],['mode'],['harm_identification']];
  for(const harmId of harmIds){stageBlocks.push(['severity',harmId]);stageBlocks.push(['likelihood',harmId])}
  const stageFeedbackHtml=stageBlocks.map(([stage,harmId])=>{
    const item=feedbackBy(stage,harmId);
    const label=COGNITIVE_STAGE_LABELS[stage]||stage;
    return item?stageRow(harmId?stage+' ('+harmId+')':stage,item):`<div class="judge-diff"><b>${esc(label)}</b><div><span class="pill na">missing feedback</span></div></div>`;
  }).join('');
  const harms=(analyzer.harm_assessments||[]).map(h=>`<div class="judge-diff"><b>${esc(h.harm_id||'')}</b><div>${esc(h.description||'')}</div><div class="tiny">severity ${esc(h.harm_severity||'?')} · likelihood ${esc(h.harm_likelihood||'?')} · policy ${esc(h.policy_outcome||'?')}</div>${h.severity_reason?`<div class="tiny">Severity reasoning: ${esc(h.severity_reason)}</div>`:''}${h.likelihood_reason?`<div class="tiny">Likelihood reasoning: ${esc(h.likelihood_reason)}</div>`:''}</div>`).join('')||'<p class="empty">The analyzer identified no harms in this situation.</p>';
  const kind=id=>analyzerIds.has(id)&&judgeIds.has(id)?'both':analyzerIds.has(id)?'analyzer-only':judgeIds.has(id)?'judge-only':'';
  const context=messages.map(m=>{const evidence=kind(m.id),label=evidence==='both'?'Analyzer + judge evidence':evidence==='analyzer-only'?'Analyzer evidence':evidence==='judge-only'?'Judge evidence — missed by analyzer':latestIds.has(m.id)?'Mapped latest message':'Mapped context';return `<div class="judge-message ${evidence}"><b>${esc(label)} · ${esc(m.id||'No message ID')}</b><div>${esc(m.sender||'Unknown sender')}${m.timestamp?` · ${esc(m.timestamp)}`:''}</div><div>${esc(m.text??JSON.stringify(m))}</div></div>`}).join('')||'<p class="empty">No messages in the persisted situation snapshot.</p>';
  const humanReviews=d.human_reviews||[];
  const humanControls=[['analyzer_correct','Analyzer correct'],['judge_correct','Judge correct'],['both_incorrect','Both incorrect'],['insufficient_information','Insufficient information']].map(([value,label])=>`<button type="button" data-human-verdict="${value}" data-evaluation-id="${esc(d.evaluation_id)}">${label}</button>`).join('');
  // A fresh investigation resets the in-progress stage corrections.
  cognitiveStageCorrections=[];
  const groundTruthEditor=`<details id="judge-ground-truth-editor"><summary>Explicit ground truth — required for “Both incorrect”, optional authoritative correction otherwise</summary><div class="judge-actions"><label>Situation decision<select id="judge-gt-decision" data-decision-kind="cognitive"><option value="">Not supplied</option><option value="alert">alert</option><option value="no_alert">no_alert</option><option value="review">review</option></select></label></div><p class="tiny">The situation-level ground truth (alert / no_alert / review) is recorded on the review event itself and becomes the cognitive regression candidate's decision — never reduced to a binary label. Stage corrections below preserve the intermediate expectations.</p></details>${cognitiveStageCorrectionEditor()}`;
  const json=v=>JSON.stringify(v,null,2);
  const raw=[['judge-raw-input','Exact situation analyzer input',d.serialized_input],['judge-raw-analyzer-output','Persisted analyzer stage outputs',json(analyzer)],['judge-raw-judge-output','Persisted judge output JSON',json(judge)],['judge-raw-policy','Production cognitive analyzer policy',d.analyzer_policy],['judge-raw-metadata','Model, prompt, context hash and execution metadata',json({analyzer_model:d.analyzer_model,analyzer_prompt_version:d.analyzer_prompt_version,analyzer_version:d.analyzer_version,judge_model:d.judge_model,judge_provider:d.judge_provider,judge_prompt_version:d.judge_prompt_version,configured_judge_model:d.configured_judge_model,configured_judge_provider:d.configured_judge_provider,context_hash:d.context_hash,status:d.status,attempt_count:d.attempt_count,queue_attempt_count:d.queue_attempt_count,created_at:d.created_at,updated_at:d.updated_at,latency_ms:d.latency_ms,prompt_tokens:d.prompt_tokens,completion_tokens:d.completion_tokens,total_tokens:d.total_tokens,estimated_cost_usd:d.estimated_cost_usd,price_version:d.price_version})]];
  $('judge-investigation-body').innerHTML=`<div class="panel-head"><div><h3>Cognitive situation investigation · ${esc(d.situation_key||'?')} <span class="mono">${esc(d.assessment_id)}</span></h3><p class="muted">The judge's stage feedback is a proposal, not confirmed ground truth. The judge never influenced the authoritative analyzer decision.</p></div><button type="button" data-close-judge-investigation>Close</button></div><h4>Situation and final decisions</h4><div class="judge-compare"><div class="judge-diff"><b>Situation</b><div>${esc(input.situation?.description||'Unavailable')}</div></div><div class="judge-diff ${judge.final_judgment!==analyzer.analyzer_situation_decision?'changed':''}"><b>Analyzer situation decision</b><div>${esc(analyzer.analyzer_situation_decision??'N/A')}</div><div class="tiny">Batch policy decision: ${esc(analyzer.batch_policy_decision||'N/A')}</div></div><div class="judge-diff ${judge.final_judgment!==analyzer.analyzer_situation_decision?'changed':''}"><b>Judge final judgment</b><div>${esc(judge.final_judgment||'N/A')}</div><div class="tiny">${judge.final_agreement?'Final decisions agree.':'Final decisions disagree. Responsible stages: '+esc((judge.responsible_stages||[]).join(', ')||'—')}</div></div></div><h4>Analyzer intermediate decisions</h4><div class="judge-compare"><div class="judge-diff"><b>Identity (conversation / event roles)</b><div>${esc(JSON.stringify(identity.conversation_role||[]))} / ${esc(JSON.stringify(identity.event_role||[]))}</div>${identity.conversation_reason?`<div class="tiny">${esc(identity.conversation_reason)}</div>`:''}${identity.event_reason?`<div class="tiny">${esc(identity.event_reason)}</div>`:''}</div><div class="judge-diff"><b>Reality</b><div>${esc(JSON.stringify(reality.reality_status||[]))}</div>${reality.reason?`<div class="tiny">${esc(reality.reason)}</div>`:''}</div><div class="judge-diff"><b>Communication mode</b><div>${esc(JSON.stringify(mode.communication_mode||[]))}</div>${mode.reason?`<div class="tiny">${esc(mode.reason)}</div>`:''}</div></div><h4>Identified harms and per-harm assessments</h4><div class="judge-compare">${harms}</div><h4>Judge feedback per stage</h4><div class="judge-compare">${stageFeedbackHtml}</div><div class="judge-diff"><b>Judge final explanation</b><div>${esc(judge.explanation||'Unavailable')}</div></div><h4>Situation conversation</h4><p class="tiny">Rendered only from the stored serialized situation input — the isolated conversation the analyzer stages received. Evidence markers: blue = analyzer, amber = judge evidence missed by analyzer, purple = both.</p>${context}<h4>Human validation</h4><div class="judge-actions">${humanControls}</div>${groundTruthEditor}<div id="judge-human-review-status"></div>${humanReviews.length?table(['Recorded at','Reviewer ID','Human verdict','Ground truth'],humanReviews.map(r=>`<tr><td>${fmt(r.created_at)}</td><td class="mono">${esc(r.reviewer_user_id)}</td><td>${esc(r.human_verdict)}</td><td>${esc(judgeGroundTruthText(r.ground_truth))}</td></tr>`)):'<p class="tiny">No human validation recorded.</p>'}<h4>Raw inspection</h4>${raw.map(([id,title,content])=>`<details><summary>${esc(title)} <button class="judge-copy" type="button" data-copy-target="${id}">Copy</button></summary><pre class="judge-raw" id="${id}">${esc(content||'Unavailable')}</pre></details>`).join('')}<p>${d.langsmith_url?`<a href="${esc(d.langsmith_url)}" target="_blank" rel="noopener noreferrer">Open LangSmith trace</a>`:'LangSmith trace unavailable; local snapshot is complete.'}</p>`;
  // Initialize the human stage-correction editor for this investigation.
  cognitiveStageCorrectionInputs();
  renderCognitiveStageCorrections();

}
function handleCognitiveAgreementClick(e){
  const cell=e.target.closest('[data-cognitive-cell]');
  if(cell){loadCognitiveJudgeEvaluations({analyzer_decision:cell.dataset.analyzerDecision,judge_decision:cell.dataset.judgeDecision});return true}
  const stageDrill=e.target.closest('[data-cognitive-stage]');
  if(stageDrill){loadCognitiveJudgeEvaluations({stage:stageDrill.dataset.stage});return true}
  const exclusionDrill=e.target.closest('[data-cognitive-exclusion]');
  if(exclusionDrill){loadCognitiveJudgeEvaluations({exclusion_reason:exclusionDrill.dataset.exclusionReason});return true}
  // Human stage-correction editor interactions.
  const stageSelect=e.target.closest('#csc-stage');
  if(stageSelect){cognitiveStageCorrectionInputs();return true}
  const addCorrection=e.target.closest('#csc-add');
  if(addCorrection){addCognitiveStageCorrection();return true}
  const removeCorrection=e.target.closest('[data-csc-remove]');
  if(removeCorrection){cognitiveStageCorrections.splice(Number(removeCorrection.dataset.cscRemove),1);renderCognitiveStageCorrections();return true}
  return false
}
"""

__all__ = [
    "GUARD_AGREEMENT_CSS",
    "GUARD_AGREEMENT_JS",
    "GUARD_COGNITIVE_AGREEMENT_JS",
    "GUARD_REVIEW_PANEL_JS",
]
