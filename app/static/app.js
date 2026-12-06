// LoadLab frontend - plain JS, no build step. All server text is escaped before display.
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const fmtMs = v => v == null ? '–' : v >= 10000 ? (v / 1000).toFixed(1) + ' s' : v >= 1000 ? (v / 1000).toFixed(2) + ' s' : v + ' ms';
const fmtTime = t => t ? new Date(t * 1000).toLocaleString() : '–';
const fmtNum = v => v == null ? '–' : Number(v).toLocaleString();

let CONFIG = {}, selectedRun = null, liveTimer = null;

async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { 'Content-Type': 'application/json' }, ...opts });
  const body = r.headers.get('content-type')?.includes('json') ? await r.json() : await r.text();
  if (!r.ok) throw new Error(body?.detail ? (typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail)) : r.statusText);
  return body;
}

// ---------------------------------------------------------------- tabs
$$('nav button').forEach(b => b.onclick = () => showTab(b.dataset.tab));
function showTab(name) {
  $$('nav button').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  $$('main > section').forEach(s => s.hidden = s.id !== 'tab-' + name);
  if (name === 'runs') loadRuns();
  if (name === 'files') loadFiles();
  if (name === 'new') loadPlans();
}

// ---------------------------------------------------------------- runs
async function loadRuns() {
  CONFIG = await api('/api/config');
  const badge = $('#running-badge');
  badge.hidden = !CONFIG.running;
  badge.textContent = CONFIG.running ? 'Running: ' + CONFIG.running : '';
  const runs = await api('/api/runs');
  $('#runs-table tbody').innerHTML = runs.map(r => `
    <tr data-id="${esc(r.id)}" class="${r.id === selectedRun ? 'sel' : ''}">
      <td><b>${esc(r.id)}</b><br><span class="muted">${esc(r.plan)}${r.note ? ' – ' + esc(r.note) : ''}</span></td>
      <td>${esc((r.steps || []).join(' → '))}</td>
      <td class="s-${esc(r.status)}">${esc(r.status)}</td>
      <td class="num">${fmtNum(r.peak_ok_throughput)}</td></tr>`).join('') ||
    '<tr><td colspan="4" class="muted">No runs yet.</td></tr>';
  $$('#runs-table tbody tr[data-id]').forEach(tr => tr.onclick = () => openRun(tr.dataset.id));
  if (!selectedRun && CONFIG.running) openRun(CONFIG.running);
}

async function openRun(id) {
  selectedRun = id;
  $$('#runs-table tbody tr').forEach(tr => tr.classList.toggle('sel', tr.dataset.id === id));
  clearInterval(liveTimer);
  await renderRun();
  liveTimer = setInterval(async () => {
    if (selectedRun !== id) return;
    const run = await renderRun();
    if (!['running', 'queued', 'stopping'].includes(run.status)) { clearInterval(liveTimer); loadRuns(); }
  }, 3000);
}

async function renderRun() {
  const id = selectedRun;
  const run = await api('/api/runs/' + encodeURIComponent(id));
  const active = ['running', 'queued', 'stopping'].includes(run.status);
  const live = active ? await api(`/api/runs/${encodeURIComponent(id)}/live`) : null;
  const base = `/runs/${encodeURIComponent(id)}/files/`;
  const req = run.request || {};
  let h = `<h2>${esc(run.id)} <span class="s-${esc(run.status)}">${esc(run.status)}</span></h2>
    <div class="muted">${esc(run.plan)} · created ${fmtTime(run.created)}${run.finished ? ' · finished ' + fmtTime(run.finished) : ''}
    ${req.ramp_seconds ? ` · ramp ${req.ramp_seconds}s, hold ${req.hold_seconds}s, cool-down ${req.cooldown_seconds}s, think ${req.think_min_ms}–${req.think_min_ms + req.think_range_ms} ms` : ''}
    ${run.estimated_requests ? ` · estimated ${fmtNum(run.estimated_requests)} requests` : ''}</div>
    ${run.note ? `<p>${esc(run.note)}</p>` : ''}
    ${run.error ? `<p class="msg err">${esc(run.error)}</p>` : ''}
    <div class="actions">
      ${active ? '<button class="danger" id="btn-stop">Stop run</button>' : ''}
      ${run.combined_report ? `<a href="${base}report_all_steps/index.html" target="_blank"><button>Open combined report</button></a>` : ''}
      ${CONFIG.verify_enabled ? '<button id="btn-verify">Check records (read-only)</button>' : ''}
      ${!active ? '<button class="danger" id="btn-delete">Delete run</button>' : ''}
    </div>`;

  if (live && live.step_users) {
    const w = live.last_30s || {}, t = live.step_total || {};
    h += `<h3>Live – step ${esc(live.step_users)} users, ${esc(live.step_elapsed_s)} s in</h3>
      <div class="tiles">
        <div class="tile"><b>${fmtNum(w.threads)}</b><span>active threads</span></div>
        <div class="tile"><b>${fmtNum(w.throughput)}</b><span>req/s (last 30 s)</span></div>
        <div class="tile"><b>${fmtNum(w.ok_throughput)}</b><span>OK req/s (last 30 s)</span></div>
        <div class="tile"><b>${w.error_pct ?? '–'}%</b><span>errors (last 30 s)</span></div>
        <div class="tile"><b>${fmtMs(w.ok_ms?.p50)}</b><span>median OK (30 s)</span></div>
        <div class="tile"><b>${fmtMs(w.ok_ms?.p95)}</b><span>p95 OK (30 s)</span></div>
        <div class="tile"><b>${fmtNum(t.requests)}</b><span>requests this step</span></div>
      </div>`;
  } else if (live && live.cooling_until) {
    h += `<p class="callout">Cooling down – next step in ${Math.max(0, Math.round(live.cooling_until - Date.now() / 1000))} s</p>`;
  }

  h += `<h3>Steps</h3><div style="overflow:auto"><table><thead><tr>
      <th class="num">Users</th><th>Status</th><th class="num">Requests</th><th class="num">Success</th><th class="num">OK/s</th>
      <th class="num">Median OK</th><th class="num">p90 OK</th><th class="num">p95 OK</th><th class="num">p99 OK</th><th class="num">Peak threads</th><th>Top errors</th><th></th></tr></thead><tbody>`;
  for (const s of run.step_results || []) {
    const m = s.summary || {};
    h += `<tr><td class="num"><b>${fmtNum(s.users)}</b></td><td class="s-${esc(s.status)}">${esc(s.status)}</td>
      <td class="num">${fmtNum(m.requests)}</td><td class="num">${m.requests ? (100 - m.error_pct).toFixed(1) + '%' : '–'}</td>
      <td class="num">${fmtNum(m.ok_throughput)}</td><td class="num">${fmtMs(m.ok_ms?.p50)}</td><td class="num">${fmtMs(m.ok_ms?.p90)}</td>
      <td class="num">${fmtMs(m.ok_ms?.p95)}</td><td class="num">${fmtMs(m.ok_ms?.p99)}</td><td class="num">${fmtNum(m.peak_threads)}</td>
      <td class="errs">${(m.top_errors || []).slice(0, 4).map(e => `${fmtNum(e[2])} × ${esc(e[0])} ${esc(e[1])}`).join('<br>')}</td>
      <td>${s.report ? `<a href="${base}report_step_${esc(s.tag)}/index.html" target="_blank">report</a>` : ''}
          <a href="${base}step_${esc(s.tag)}.log" target="_blank">log</a></td></tr>`;
  }
  h += '</tbody></table></div>';

  if (run.verify) {
    const v = run.verify, dts = CONFIG.verify_doctypes || [];
    h += `<h3>Records created (read-only check at ${fmtTime(v.checked_at)})</h3><table><thead><tr><th class="num">Users</th><th>Window (server time)</th>
      ${dts.map(d => `<th class="num">${esc(d)}</th>`).join('')}</tr></thead><tbody>
      ${v.windows.map(w => `<tr><td class="num">${fmtNum(w.users)}</td><td>${esc(w.from)} → ${esc(w.to.slice(11))}</td>
        ${dts.map(d => `<td class="num">${fmtNum(w.counts[d])}</td>`).join('')}</tr>`).join('')}</tbody></table>
      <h3>Error Log during the run</h3><table><thead><tr><th>Method</th><th class="num">Count</th><th>First</th><th>Last</th></tr></thead><tbody>
      ${(v.error_log || []).map(e => `<tr><td>${esc(e.method)}</td><td class="num">${fmtNum(e.c)}</td><td>${esc(e.first)}</td><td>${esc(e.last)}</td></tr>`).join('') || '<tr><td colspan="4" class="muted">None</td></tr>'}</tbody></table>
      ${v.errors?.length ? `<p class="msg err">${v.errors.map(esc).join('<br>')}</p>` : ''}`;
  }
  if (live && live.console_tail) h += `<h3>Console</h3><pre>${esc(live.console_tail.join('\n'))}</pre>`;

  const el = $('#run-detail');
  if (selectedRun !== id) return run;
  el.innerHTML = h;
  $('#btn-stop', el)?.addEventListener('click', async () => {
    if (!confirm('Stop this run now?')) return;
    await api(`/api/runs/${encodeURIComponent(id)}/stop`, { method: 'POST' });
  });
  $('#btn-verify', el)?.addEventListener('click', async e => {
    e.target.disabled = true; e.target.textContent = 'Checking…';
    try { await api(`/api/runs/${encodeURIComponent(id)}/verify`, { method: 'POST' }); await renderRun(); }
    catch (err) { alert(err.message); e.target.disabled = false; e.target.textContent = 'Check records (read-only)'; }
  });
  $('#btn-delete', el)?.addEventListener('click', async () => {
    if (!confirm(`Delete run ${id} and all its results and reports? This cannot be undone.`)) return;
    await api('/api/runs/' + encodeURIComponent(id), { method: 'DELETE' });
    selectedRun = null; el.innerHTML = '<p class="muted">Deleted.</p>'; loadRuns();
  });
  return run;
}

// ---------------------------------------------------------------- new run
async function loadPlans() {
  CONFIG = await api('/api/config');
  const files = await api('/api/files');
  const sel = $('#run-form select[name=plan]');
  const prev = sel.value;
  sel.innerHTML = files.plans.filter(f => f.name.endsWith('.jmx')).map(f => `<option>${esc(f.name)}</option>`).join('');
  if (prev) sel.value = prev;
  $('#confirm-word').textContent = CONFIG.confirm_word;
  await loadProps();
}

async function loadProps() {
  const plan = $('#run-form select[name=plan]').value;
  const tb = $('#props-table tbody');
  if (!plan) { tb.innerHTML = '<tr><td colspan="4" class="muted">Upload a plan first.</td></tr>'; return; }
  const p = await api(`/api/plans/${encodeURIComponent(plan)}/props`);
  const f = $('#run-form');
  const managed = ['users_prop', 'ramp_prop', 'hold_prop', 'think_min_prop', 'think_range_prop'].map(n => f[n].value);
  const names = [...new Set([...Object.keys(p.plan_defaults), ...Object.keys(p.sidecar)])].filter(n => !managed.includes(n));
  tb.innerHTML = names.map(n => `<tr><td><code>${esc(n)}</code></td><td>${esc(p.plan_defaults[n])}</td><td>${esc(p.sidecar[n])}</td>
    <td><input data-prop="${esc(n)}" placeholder="(use default)"></td></tr>`).join('') ||
    '<tr><td colspan="4" class="muted">This plan has no __P() properties.</td></tr>';
  updateEstimate();
}

function formRequest() {
  const f = $('#run-form');
  const num = n => Number(f[n].value);
  const props = {};
  $$('#props-table input[data-prop]').forEach(i => { if (i.value.trim() !== '') props[i.dataset.prop] = i.value.trim(); });
  return {
    plan: f.plan.value, steps: f.steps.value.split(',').map(s => parseInt(s.trim(), 10)).filter(n => n > 0),
    ramp_seconds: num('ramp_seconds'), hold_seconds: num('hold_seconds'), cooldown_seconds: num('cooldown_seconds'),
    think_min_ms: num('think_min_ms'), think_range_ms: num('think_range_ms'), expected_response_s: num('expected_response_s'),
    users_prop: f.users_prop.value, ramp_prop: f.ramp_prop.value, hold_prop: f.hold_prop.value,
    think_min_prop: f.think_min_prop.value, think_range_prop: f.think_range_prop.value,
    report_filter: f.report_filter.value, note: f.note.value, confirm: f.confirm.value, props,
  };
}

let estTimer;
function updateEstimate() {
  clearTimeout(estTimer);
  estTimer = setTimeout(async () => {
    const r = formRequest();
    if (!r.plan || !r.steps.length) return;
    try {
      const e = await api('/api/estimate', { method: 'POST', body: JSON.stringify(r) });
      const stepTime = r.steps.length * (r.ramp_seconds + r.hold_seconds) + (r.steps.length - 1) * r.cooldown_seconds;
      $('#estimate').innerHTML = `About <b>${fmtNum(e.estimated_requests)}</b> requests over about <b>${Math.round(stepTime / 60)} min</b>
        (${r.steps.length} steps, peak ${fmtNum(Math.max(...r.steps))} users).
        Every successful consent request can send a real OTP SMS.`;
      $('#confirm-wrap').hidden = !e.needs_confirm;
    } catch (err) { $('#estimate').textContent = err.message; }
  }, 300);
}

$('#run-form').addEventListener('input', e => { if (e.target.name !== 'confirm') updateEstimate(); });
$('#run-form select[name=plan]').addEventListener('change', loadProps);
$('#run-form').addEventListener('submit', async e => {
  e.preventDefault();
  const msg = $('#form-msg');
  msg.className = 'msg'; msg.textContent = 'Starting…';
  try {
    const r = await api('/api/runs', { method: 'POST', body: JSON.stringify(formRequest()) });
    msg.className = 'msg ok'; msg.textContent = 'Started ' + r.id;
    $('#run-form').confirm.value = '';
    selectedRun = r.id; showTab('runs'); openRun(r.id);
  } catch (err) { msg.className = 'msg err'; msg.textContent = err.message; }
});

// ---------------------------------------------------------------- files
async function loadFiles() {
  const f = await api('/api/files');
  $('#datadir').textContent = f.datafiles_dir;
  const li = (kind, x) => `<li><a href="/api/files/${kind}/${encodeURIComponent(x.name)}">${esc(x.name)}</a>
    <span class="muted">${fmtNum(Math.round(x.size / 1024))} KB · ${fmtTime(x.mtime)}</span></li>`;
  $('#plans-list').innerHTML = f.plans.map(x => li('plans', x)).join('') || '<li class="muted">None</li>';
  $('#data-list').innerHTML = f.datafiles.map(x => li('datafiles', x)).join('') || '<li class="muted">None</li>';
}
$$('form.upload').forEach(form => form.addEventListener('submit', async e => {
  e.preventDefault();
  const fd = new FormData(form);
  const r = await fetch('/api/files/' + form.dataset.kind, { method: 'POST', body: fd });
  if (!r.ok) alert((await r.json()).detail || 'Upload failed');
  form.reset(); loadFiles();
}));

showTab('runs');
