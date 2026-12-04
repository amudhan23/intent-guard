"""v2 web inbox: open holds, Approve / Deny / Approve-with-limit signed with the approver's
passkey (WebAuthn), and passkey registration. One self-contained page over the API."""

INBOX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>IntentGuard inbox</title>
<style>
  :root { --ink:#1b1f24; --muted:#5f6b7a; --line:#e3e7ec; --bg:#f7f8fa; --card:#fff; --accent:#2b5fd9; --deny:#b23a3a; --ok:#2f7d5b; }
  @media (prefers-color-scheme: dark) { :root { --ink:#e8ebef; --muted:#9aa5b1; --line:#2a3139; --bg:#0f1317; --card:#171c22; } }
  * { box-sizing:border-box } body { margin:0; font:14px/1.45 -apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; color:var(--ink); background:var(--bg); }
  header { display:flex; align-items:center; gap:12px; padding:14px 24px; border-bottom:1px solid var(--line); background:var(--card); }
  header h1 { font-size:16px; margin:0 } .spacer { flex:1 }
  input, button { font:inherit; padding:6px 10px; border:1px solid var(--line); border-radius:6px; background:var(--card); color:var(--ink); }
  button.primary { background:var(--accent); color:#fff; border-color:var(--accent) } button.danger { background:var(--deny); color:#fff; border-color:var(--deny) }
  main { padding:20px 24px; max-width:1000px; margin:0 auto; display:grid; gap:16px }
  .card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:16px }
  .hold { display:grid; grid-template-columns: 1fr auto; gap:12px; align-items:start }
  .hold h3 { margin:0 0 4px; font-size:15px } .hold .meta { color:var(--muted); font-size:12.5px }
  .hold .why { margin:8px 0 0; padding-left:16px } .actions { display:flex; gap:8px; flex-wrap:wrap; justify-content:flex-end }
  .muted { color:var(--muted) } .err { color:var(--deny) } .ok { color:var(--ok) } code { font-size:12px }
  .status { font-size:12.5px; margin-top:8px }
</style>
</head>
<body>
<header>
  <h1>IntentGuard inbox</h1><span class="muted" id="who"></span>
  <div class="spacer"></div>
  <input id="key" type="password" placeholder="approve-scoped API key" size="28"><button class="primary" id="go">Load</button>
  <button id="register">Register passkey</button>
</header>
<main>
  <div id="msg" class="muted"></div>
  <div id="keys" class="card"><span class="muted">Passkeys: —</span></div>
  <div id="holds"></div>
</main>
<script>
const $ = s => document.querySelector(s);
const fmt = n => (n/100).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
const esc = s => String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const key = () => localStorage.getItem('ig_approve_key') || '';
const b64u = {
  toBuf: s => Uint8Array.from(atob(s.replace(/-/g,'+').replace(/_/g,'/') + '='.repeat((4 - s.length % 4) % 4)), c => c.charCodeAt(0)),
  fromBuf: b => btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,''),
};
async function api(method, path, body){
  const r = await fetch(path, {method, headers:{authorization:'Bearer '+key(), 'content-type':'application/json'}, body: body===undefined?undefined:JSON.stringify(body)});
  const j = r.status===204 ? {} : await r.json().catch(()=>({}));
  if(!r.ok) throw new Error((j.error&&j.error.message) || (r.status+' '+path));
  return j;
}
function say(t, cls){ $('#msg').textContent=t; $('#msg').className=cls||'muted'; }
async function load(){
  localStorage.setItem('ig_approve_key', $('#key').value || key());
  try{
    const keys = await api('GET','/v1/passkeys');
    $('#keys').innerHTML = keys.keys.length ? 'Passkeys: ' + keys.keys.map(k=>`<code>${esc(k.approver_id)}</code> ${esc(k.label||'')} <span class="muted">${esc(k.fingerprint)}</span>`).join(' · ')
                                            : '<span class="muted">No passkey registered for this tenant yet. Register one to sign approvals.</span>';
    const r = await api('GET','/v1/approvals?status=open');
    $('#holds').innerHTML = r.approvals.length ? r.approvals.map(h => `
      <div class="card hold" id="h-${esc(h.approval_id)}">
        <div>
          <h3>${esc(h.agent_id)} wants to spend ${fmt(h.amount)} at ${esc(h.counterparty)}</h3>
          <div class="meta">needs ${h.approvals_required} approval(s) · ${h.resolutions} so far · tier ${esc(h.tier)} · expires ${esc(h.expires_at)} · eligible: ${h.eligible.map(esc).join(', ')}</div>
          <ul class="why">${h.reasons.map(x=>`<li><code>${esc(x.rule)}</code> ${esc(x.message)}</li>`).join('')}</ul>
          <div class="status" id="s-${esc(h.approval_id)}"></div>
        </div>
        <div class="actions">
          <button class="primary" onclick="resolve('${esc(h.approval_id)}','approve')">Approve</button>
          <button class="danger" onclick="resolve('${esc(h.approval_id)}','deny')">Deny</button>
          <button onclick="resolveLimit('${esc(h.approval_id)}')">Approve with new limit</button>
        </div>
      </div>`).join('') : '<div class="card muted">No open holds.</div>';
    say('Loaded ' + r.approvals.length + ' open hold(s).');
  }catch(e){ say(e.message,'err'); }
}
async function register(){
  try{
    const opts = await api('POST','/v1/passkeys/register/options');
    opts.challenge = b64u.toBuf(opts.challenge); opts.user.id = b64u.toBuf(opts.user.id);
    (opts.excludeCredentials||[]).forEach(c=>c.id=b64u.toBuf(c.id));
    const cred = await navigator.credentials.create({publicKey: opts});
    const body = { credential: { id: cred.id, rawId: b64u.fromBuf(cred.rawId), type: cred.type,
      response: { clientDataJSON: b64u.fromBuf(cred.response.clientDataJSON), attestationObject: b64u.fromBuf(cred.response.attestationObject) } },
      label: navigator.platform };
    const out = await api('POST','/v1/passkeys/register/verify', body);
    say('Passkey registered for ' + out.approver_id + ' (' + out.fingerprint + '). Keep this fingerprint in your own records: it is what makes approvals verifiable without IntentGuard.', 'ok');
    load();
  }catch(e){ say('Passkey registration failed: ' + e.message, 'err'); }
}
async function resolve(id, resolution, newLimit){
  const st = $('#s-'+id);
  try{
    st.textContent = 'Requesting signature…';
    const ch = await api('POST', `/v1/approvals/${id}/passkey/challenge`, {resolution, new_limit: newLimit ?? null});
    const opts = ch.options; opts.challenge = b64u.toBuf(opts.challenge); (opts.allowCredentials||[]).forEach(c=>c.id=b64u.toBuf(c.id));
    const a = await navigator.credentials.get({publicKey: opts});
    const passkey = { id: a.id, rawId: b64u.fromBuf(a.rawId), type: a.type, response: {
      clientDataJSON: b64u.fromBuf(a.response.clientDataJSON), authenticatorData: b64u.fromBuf(a.response.authenticatorData),
      signature: b64u.fromBuf(a.response.signature), userHandle: a.response.userHandle ? b64u.fromBuf(a.response.userHandle) : null } };
    const out = await api('POST', `/v1/approvals/${id}/resolve`, {resolution, new_limit: newLimit ?? null, channel: 'web', passkey});
    st.innerHTML = `<span class="ok">${esc(out.result)}</span> · decision now <b>${esc(out.outcome)}</b> (${esc(out.state)}) · passkey-signed`;
    setTimeout(load, 1200);
  }catch(e){
    if(/no registered passkey/.test(e.message)) st.innerHTML = '<span class="err">Register a passkey first (button in the header).</span>';
    else st.innerHTML = '<span class="err">' + esc(e.message) + '</span>';
  }
}
function resolveLimit(id){ const v = prompt('One-time ceiling for this decision, in minor units (e.g. 95000):'); if(v && /^\d+$/.test(v.replace(/,/g,''))) resolve(id,'approve',parseInt(v.replace(/,/g,''),10)); }
$('#go').onclick = load; $('#register').onclick = register; $('#key').value = key(); if(key()) load();
</script>
</body>
</html>
"""
