import { connect } from './bridge.js';

const APP_ID = 'rocko-talking-studio';
const $ = (id) => document.getElementById(id);

let host = null;
let sessions = [];
let renders = [];
let selected = null;

function banner(msg, danger = false) {
  const el = $('banner');
  el.textContent = msg;
  el.dataset.tone = danger ? 'danger' : 'info';
  el.hidden = !msg;
}

async function api(tool, args = {}) {
  const raw = await host.invoke(tool, args);
  const res =
    raw && typeof raw === 'object' && raw.result && typeof raw.result === 'object' && !Array.isArray(raw.result)
      ? raw.result
      : raw;
  if (res && res.ok === false) throw new Error(res.error?.message || res.error?.code || 'Error');
  return res;
}

async function refresh() {
  const [sR, rR, rtR] = await Promise.all([api('session_list'), api('render_list'), api('runtime_status')]);
  sessions = sR.sessions || [];
  renders = rR.renders || [];
  $('rt-pill').textContent = rtR.ready ? 'MuseTalk: Ready' : `MuseTalk: Optional (${(rtR.missing || []).length} missing)`;
  renderRt(rtR);
  renderSessions();
  renderRenders();
}

function renderRt(rt) {
  const box = $('rt-box');
  box.innerHTML = '';
  const n = document.createElement('div');
  n.className = 'notice';
  n.textContent = rt.ready ? 'MuseTalk runtime and weights verified.' : 'Optional MuseTalk GPU runtime is not installed yet. Zero weights auto-download.';
  box.appendChild(n);
  if ((rt.missing || []).length) {
    const ul = document.createElement('ul');
    for (const m of rt.missing) {
      const li = document.createElement('li');
      li.textContent = m;
      ul.appendChild(li);
    }
    box.appendChild(ul);
  }
  const ol = document.createElement('ol');
  for (const s of rt.steps || []) {
    const li = document.createElement('li');
    li.textContent = s;
    ol.appendChild(li);
  }
  box.appendChild(ol);
}

function renderSessions() {
  const box = $('session-list');
  box.innerHTML = '';
  if (!sessions.length) {
    const d = document.createElement('div');
    d.style.color = 'var(--muted)';
    d.textContent = 'No sessions yet. Fill the editor and click Save Session.';
    box.appendChild(d);
    return;
  }
  for (const s of sessions) {
    const row = document.createElement('div');
    row.className = 'item' + (selected?.id === s.id ? ' selected' : '');
    const l = document.createElement('div');
    l.textContent = s.name;
    const b = document.createElement('span');
    b.className = 'pill';
    b.textContent = `${s.status} · r${s.revision}`;
    row.append(l, b);
    row.addEventListener('click', async () => {
      const full = (await api('session_get', { session_id: s.id })).session;
      selected = full;
      $('s-name').value = full.name;
      $('s-avatar').value = full.avatar_ref;
      $('s-audio').value = full.audio_ref;
      $('s-script').value = full.script;
      $('s-bbox').value = String(full.bbox_shift);
      $('s-fps').value = String(full.fps);
      renderSessions();
    });
    box.appendChild(row);
  }
}

function renderRenders() {
  const box = $('render-list');
  box.innerHTML = '';
  if (!renders.length) {
    const d = document.createElement('div');
    d.style.color = 'var(--muted)';
    d.textContent = 'No lip-sync renders yet.';
    box.appendChild(d);
    return;
  }
  for (const r of renders) {
    const row = document.createElement('div');
    row.className = 'item';
    row.textContent = `${r.id} · ${r.status} · ${r.relative_path || ''}`;
    box.appendChild(row);
  }
}

$('btn-refresh').addEventListener('click', () => refresh().catch((e) => banner(e.message, true)));
$('btn-runtime').addEventListener('click', () => { $('drawer-rt').hidden = false; });
$('close-rt').addEventListener('click', () => { $('drawer-rt').hidden = true; });
$('btn-new').addEventListener('click', () => {
  selected = null;
  $('s-name').value = '';
  $('s-avatar').value = '';
  $('s-audio').value = '';
  $('s-script').value = '';
  $('s-bbox').value = '0';
  $('s-fps').value = '25';
  renderSessions();
});
$('btn-save').addEventListener('click', async () => {
  try {
    const payload = {
      name: $('s-name').value.trim(),
      avatar_ref: $('s-avatar').value.trim(),
      audio_ref: $('s-audio').value.trim(),
      script: $('s-script').value,
      bbox_shift: Number($('s-bbox').value) || 0,
      fps: Number($('s-fps').value) || 25,
    };
    if (selected) {
      payload.session_id = selected.id;
      payload.expected_revision = selected.revision;
    }
    const r = await api('session_save', payload);
    selected = { ...(selected || {}), ...payload, id: r.session_id, revision: r.revision };
    banner(`Saved session ${r.session_id} (rev ${r.revision}).`);
    await refresh();
  } catch (e) {
    banner(e.message, true);
  }
});
$('btn-preflight').addEventListener('click', async () => {
  if (!selected) return banner('Select a saved session first.', true);
  try {
    const r = await api('preflight', { session_id: selected.id });
    const box = $('issues');
    box.innerHTML = '';
    for (const iss of r.issues || []) {
      const n = document.createElement('div');
      n.className = 'notice';
      if (iss.level === 'error') n.dataset.tone = 'danger';
      n.textContent = `[${iss.level.toUpperCase()}] ${iss.message}`;
      box.appendChild(n);
    }
  } catch (e) {
    banner(e.message, true);
  }
});

host = connect(APP_ID, {
  onInit: () => refresh().catch((e) => banner(e.message, true)),
  onState: () => refresh().catch(() => {}),
});
