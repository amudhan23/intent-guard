"""Dashboard v0 (FR-41): one self-contained page over the read API. The page asks for a
read-scoped API key, keeps it in the browser's localStorage, and draws its own SVG."""

DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>IntentGuard</title>
<style>
  :root { --ink:#1b1f24; --muted:#5f6b7a; --line:#e3e7ec; --bg:#f7f8fa; --card:#fff;
          --allow:#2f7d5b; --hold:#c98a1b; --deny:#b23a3a; --accent:#2b5fd9; }
  @media (prefers-color-scheme: dark) { :root { --ink:#e8ebef; --muted:#9aa5b1; --line:#2a3139; --bg:#0f1317; --card:#171c22; } }
  * { box-sizing: border-box; }
  body { margin:0; font: 14px/1.45 -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; color:var(--ink); background:var(--bg); }
  header { display:flex; align-items:center; gap:16px; padding:14px 24px; border-bottom:1px solid var(--line); background:var(--card); }
  header h1 { font-size:16px; margin:0; }
  header .spacer { flex:1 }
  input, button, select { font:inherit; padding:6px 10px; border:1px solid var(--line); border-radius:6px; background:var(--card); color:var(--ink); }
  button.primary { background:var(--accent); color:#fff; border-color:var(--accent); }
  main { padding:20px 24px; display:grid; gap:18px; grid-template-columns: repeat(12, 1fr); }
  .card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:16px; grid-column: span 12; }
  .card h2 { font-size:13px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); margin:0 0 10px; }
  .tiles { display:grid; grid-template-columns: repeat(5, 1fr); gap:12px; grid-column: span 12; }
  .tile { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }
  .tile .n { font-size:26px; font-weight:600; } .tile .l { color:var(--muted); font-size:12px; }
  .half { grid-column: span 6; } @media (max-width: 900px) { .half { grid-column: span 12; } .tiles { grid-template-columns: repeat(2,1fr);} }
  table { width:100%; border-collapse:collapse; } th, td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--line); font-variant-numeric: tabular-nums; }
  th { color:var(--muted); font-weight:500; font-size:12px; }
  td.num, th.num { text-align:right; }
  .pill { display:inline-block; padding:1px 8px; border-radius:999px; font-size:12px; color:#fff; }
  .pill.allow{background:var(--allow)} .pill.hold{background:var(--hold)} .pill.deny{background:var(--deny)}
  pre { background:var(--bg); border:1px solid var(--line); border-radius:8px; padding:10px; overflow:auto; max-height:360px; font-size:12px; }
  .legend span { display:inline-flex; align-items:center; gap:6px; margin-right:14px; color:var(--muted); font-size:12px; }
  .legend i { width:10px; height:10px; border-radius:2px; display:inline-block; }
  .muted { color:var(--muted); } .err { color:var(--deny); }
  svg text { font-size:11px; fill:var(--muted); }
</style>
</head>
<body>
<header>
  <h1>IntentGuard</h1>
  <span class="muted" id="asof"></span>
  <div class="spacer"></div>
  <label class="muted">Days <select id="days"><option>7</option><option selected>30</option><option>90</option></select></label>
  <input id="key" type="password" placeholder="read API key" size="28">
  <button class="primary" id="go">Load</button>
</header>
<main>
  <div class="tiles" id="tiles"></div>
  <section class="card half"><h2>Spend over time by <select id="by"><option value="agent">agent</option><option value="intent">intent</option><option value="policy">policy version</option></select></h2><div id="spend"></div><div class="legend" id="spend-legend"></div></section>
  <section class="card half"><h2>Decisions by outcome</h2><div id="outcomes"></div><div class="legend"><span><i style="background:var(--allow)"></i>allow</span><span><i style="background:var(--hold)"></i>hold</span><span><i style="background:var(--deny)"></i>deny</span></div></section>
  <section class="card half"><h2>Open holds</h2><div id="holds"></div></section>
  <section class="card half"><h2>Top counterparties</h2><div id="cps"></div></section>
  <section class="card half"><h2>Receipt lookup <span class="muted">(receipt id, decision id, hash, amount in minor units, or counterparty)</span></h2>
    <div style="display:flex;gap:8px;margin-bottom:10px"><input id="q" style="flex:1" placeholder="rcpt_… / dec_… / 41000 / united.com"><button id="search">Search</button></div><pre id="receipts" class="muted">—</pre></section>
  <section class="card half"><h2>Alerts</h2><div id="alerts"></div></section>
  <section class="card"><h2>Policy versions</h2><div id="policies"></div></section>
</main>
<script>
const $ = s => document.querySelector(s);
const fmt = n => (n/100).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
const PAL = ['#2b5fd9','#2f7d5b','#c98a1b','#8a4bd3','#1f9aa8','#b23a3a','#6b7280','#d9772b'];
function key(){ return localStorage.getItem('ig_key') || ''; }
async function api(path){
  const r = await fetch(path, {headers:{authorization:'Bearer '+key()}});
  if(!r.ok){ throw new Error(path+' -> '+r.status+' '+(await r.text()).slice(0,160)); }
  return r.json();
}
function esc(s){ return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function bars(el, days, seriesList, colors, stacked=true){
  const W=620,H=200,L=52,B=28,T=8,R=8; const n=days.length||1; const bw=Math.max(2,(W-L-R)/n-3);
  const totals=days.map((d,i)=>seriesList.reduce((a,s)=>a+(s.values[i]||0),0)); const max=Math.max(1,...totals);
  let svg=`<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="bar chart">`;
  for(let g=0; g<=4; g++){ const y=T+(H-T-B)*(1-g/4); svg+=`<line x1="${L}" x2="${W-R}" y1="${y}" y2="${y}" stroke="var(--line)"/><text x="${L-6}" y="${y+4}" text-anchor="end">${fmt(max*g/4)}</text>`; }
  days.forEach((d,i)=>{ let y0=T+(H-T-B); const x=L+i*((W-L-R)/n)+1.5;
    seriesList.forEach((s,si)=>{ const v=s.values[i]||0; const h=(H-T-B)*v/max; y0-=h; svg+=`<rect x="${x}" y="${y0}" width="${bw}" height="${h}" fill="${colors[si%colors.length]}"><title>${esc(d)} ${esc(s.name)}: ${fmt(v)}</title></rect>`; });
    if(n<=31 && (i%Math.ceil(n/8)===0)) svg+=`<text x="${x+bw/2}" y="${H-10}" text-anchor="middle">${d.slice(5)}</text>`; });
  el.innerHTML=svg+'</svg>';
}
function countBars(el, days, perDay){
  const W=620,H=200,L=36,B=28,T=8,R=8; const n=days.length||1; const bw=Math.max(2,(W-L-R)/n-3);
  const tot=days.map(d=>['allow','hold','deny'].reduce((a,k)=>a+(perDay[d]?.[k]||0),0)); const max=Math.max(1,...tot);
  let svg=`<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="decisions by outcome">`;
  for(let g=0; g<=4; g++){ const y=T+(H-T-B)*(1-g/4); svg+=`<line x1="${L}" x2="${W-R}" y1="${y}" y2="${y}" stroke="var(--line)"/><text x="${L-6}" y="${y+4}" text-anchor="end">${Math.round(max*g/4)}</text>`; }
  const col={allow:'var(--allow)',hold:'var(--hold)',deny:'var(--deny)'};
  days.forEach((d,i)=>{ let y0=T+(H-T-B); const x=L+i*((W-L-R)/n)+1.5;
    ['allow','hold','deny'].forEach(k=>{ const v=perDay[d]?.[k]||0; const h=(H-T-B)*v/max; y0-=h; svg+=`<rect x="${x}" y="${y0}" width="${bw}" height="${h}" fill="${col[k]}"><title>${esc(d)} ${k}: ${v}</title></rect>`; });
    if(i%Math.ceil(n/8)===0) svg+=`<text x="${x+bw/2}" y="${H-10}" text-anchor="middle">${d.slice(5)}</text>`; });
  el.innerHTML=svg+'</svg>';
}
function table(cols, rows){
  return `<table><thead><tr>${cols.map(c=>`<th class="${c.num?'num':''}">${esc(c.h)}</th>`).join('')}</tr></thead><tbody>${
    rows.map(r=>`<tr>${cols.map(c=>`<td class="${c.num?'num':''}">${c.f(r)}</td>`).join('')}</tr>`).join('') || `<tr><td colspan="${cols.length}" class="muted">none</td></tr>`}</tbody></table>`;
}
async function load(){
  localStorage.setItem('ig_key', $('#key').value || key());
  const days=$('#days').value, by=$('#by').value;
  try{
    const [sum, sp, oc, holds, cps, al, pol] = await Promise.all([api('/v1/stats/summary'), api(`/v1/stats/spend?days=${days}&by=${by}`),
      api(`/v1/stats/outcomes?days=${days}`), api('/v1/stats/holds'), api(`/v1/stats/counterparties?days=${days}`), api('/v1/alerts'), api('/v1/policies')]);
    $('#asof').textContent = 'as of '+sum.as_of;
    const bo=sum.by_outcome_today||{};
    $('#tiles').innerHTML=[['Decisions today',sum.decisions_today],['Captured today',fmt(sum.captured_net_today)],['Open holds',sum.open_holds],
      ['Denied today',bo.deny||0],['Receipts in chain',sum.receipts]].map(([l,n])=>`<div class="tile"><div class="n">${n}</div><div class="l">${l}</div></div>`).join('');
    const names=Object.keys(sp.series); const list=names.map(nm=>({name:nm, values: sp.days.map(d=>(sp.series[nm][d]||{}).captured_net||0)}));
    bars($('#spend'), sp.days, list, PAL); $('#spend-legend').innerHTML=names.map((nm,i)=>`<span><i style="background:${PAL[i%PAL.length]}"></i>${esc(nm)}</span>`).join('')+'<span class="muted">captured net of refunds, in major units</span>';
    countBars($('#outcomes'), oc.days, oc.per_day);
    $('#holds').innerHTML=table([{h:'Agent',f:r=>esc(r.agent_id)},{h:'Amount',num:1,f:r=>fmt(r.amount)},{h:'Counterparty',f:r=>esc(r.counterparty)},{h:'Rules',f:r=>r.rules.map(x=>`<code>${esc(x)}</code>`).join(' ')},{h:'Age',num:1,f:r=>r.age_minutes+' min'},{h:'Approvals',num:1,f:r=>r.approvals},{h:'Slack',f:r=>r.slack?'posted':'—'}], holds.holds);
    $('#cps').innerHTML=table([{h:'Counterparty',f:r=>esc(r.counterparty)},{h:'Captured',num:1,f:r=>fmt(r.captured_net)},{h:'Decisions',num:1,f:r=>r.decisions},{h:'Denies',num:1,f:r=>r.denies}], cps.counterparties);
    $('#alerts').innerHTML=table([{h:'When',f:r=>esc(r.created_at)},{h:'Kind',f:r=>`<code>${esc(r.kind)}</code>`},{h:'Message',f:r=>esc(r.message)},{h:'Slack',f:r=>r.delivered_slack?'sent':'—'}], al.alerts.slice(0,20));
    $('#policies').innerHTML=table([{h:'Version',num:1,f:r=>r.version},{h:'Status',f:r=>esc(r.status)},{h:'Hash',f:r=>`<code>${esc((r.hash||'').slice(0,23))}…</code>`},{h:'Published',f:r=>esc(r.published_at||'')},{h:'By',f:r=>esc(r.published_by||'')}], pol.policies);
  }catch(e){ $('#tiles').innerHTML=`<div class="tile err">${esc(e.message)}</div>`; }
}
$('#go').onclick=load; $('#days').onchange=load; $('#by').onchange=load;
$('#search').onclick=async()=>{ try{ const r=await api('/v1/receipts/search?q='+encodeURIComponent($('#q').value)); $('#receipts').textContent=JSON.stringify(r.receipts,null,1); $('#receipts').className=''; }catch(e){ $('#receipts').textContent=e.message; } };
$('#key').value=key(); if(key()) load();
</script>
</body>
</html>
"""
