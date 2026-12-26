import { connect } from './bridge.js';

const APP_ID = 'rocko-talking-studio';
const $ = (id) => document.getElementById(id);

let host = null;
let sessions = [];
let renders = [];
let selected = null;
let runtime;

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
  [sessions, renders, runtime] = await Promise.all([
    readList('session_list', 'sessions'), readList('render_list', 'renders'), api('runtime_status'),
  ]);
  syncEngine();
  renderRt(runtime);
  renderSessions();
  renderRenders();
}

async function readList(tool, key) {
  const items = [];
  let offset = 0;
  do {
    const page = await api(tool, { offset });
    items.push(...page[key]);
    offset = page.next_offset;
  } while (offset !== undefined);
  return items;
}

const engineNames = {
  musetalk: 'MuseTalk', liveportrait: 'LivePortrait', combined: 'Combined',
};

function syncEngine(clear = false) {
  const engine = $('s-engine').value;
  $('motion-fields').hidden = engine === 'musetalk';
  $('btn-plan').hidden = engine === 'musetalk';
  for (const id of ['audio-field', 'script-field', 'lipsync-fields']) {
    $(id).hidden = engine === 'liveportrait';
  }
  if (runtime) {
    const ready = {
      musetalk: runtime.ready, liveportrait: runtime.liveportrait?.ready,
      combined: runtime.ready && runtime.liveportrait?.ready,
    };
    $('rt-pill').textContent = engineNames[engine] + (ready[engine] ? ': Ready' : ': Setup Required');
  }
  if (clear) $('issues').replaceChildren();
}

function renderRt(rt) {
  const box = $('rt-box');
  box.replaceChildren();
  for (const [label, status] of [['MuseTalk', rt], ['LivePortrait', rt.liveportrait]]) {
    if (!status) continue;
    const title = document.createElement('strong');
    title.textContent = `${label} · ${status.ready ? 'Files Found' : 'Setup Required'}`;
    box.append(title);
    for (const [tag, items] of [['ul', status.missing], ['ol', status.steps]]) {
      if (!items?.length) continue;
      const list = document.createElement(tag);
      for (const text of items) {
        const item = document.createElement('li');
        item.textContent = text;
        list.append(item);
      }
      box.append(list);
    }
  }
}

function renderSessions() {
  const box = $('session-list');
  box.replaceChildren();
  if (!sessions.length) {
    const d = document.createElement('div');
    d.style.color = 'var(--muted)';
    d.textContent = 'No sessions yet. Fill the editor and click Save Session.';
    box.appendChild(d);
    return;
  }
  for (const s of sessions) {
    const row = document.createElement('button');
    row.type = 'button';
    row.className = 'btn item' + (selected?.id === s.id ? ' selected' : '');
    const l = document.createElement('div');
    l.textContent = s.name;
    const b = document.createElement('span');
    b.className = 'pill';
    b.textContent = `${s.status} · r${s.revision}`;
    row.append(l, b);
    row.addEventListener('click', async () => {
      let full;
      try {
        full = (await api('session_get', { session_id: s.id })).session;
      } catch (error) {
        banner(error.message, true);
        return;
      }
      selected = full;
      $('s-name').value = full.name;
      $('s-avatar').value = full.avatar_ref;
      $('s-audio').value = full.audio_ref;
      $('s-script').value = full.script;
      $('s-bbox').value = String(full.bbox_shift);
      $('s-fps').value = String(full.fps);
      resetMotion();
      renderSessions();
    });
    box.appendChild(row);
  }
}

function renderRenders() {
  const box = $('render-list');
  box.replaceChildren();
  if (!renders.length) {
    const d = document.createElement('div');
    d.style.color = 'var(--muted)';
    d.textContent = 'No renders yet.';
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
  resetMotion();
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
function resetMotion() {
  $('s-driving').value = '';
  $('s-region').value = 'all';
  $('s-strength').value = '1';
  $('s-eye').checked = false;
  $('s-lip').checked = false;
  $('issues').replaceChildren();
}

$('s-engine').addEventListener('change', () => syncEngine(true));

function jobOptions() {
  if (!selected) throw new Error('Select or save a session first.');
  const engine = $('s-engine').value;
  const options = { session_id: selected.id, engine };
  if (engine !== 'musetalk') {
    if (!$('s-strength').reportValidity() || $('s-strength').value === '') {
      throw new Error('Enter a motion strength between 0 and 2.');
    }
    options.driving_ref = $('s-driving').value.trim();
    options.motion = {
      region: $('s-region').value, strength: $('s-strength').valueAsNumber,
      eye_retargeting: $('s-eye').checked, lip_retargeting: $('s-lip').checked,
    };
  }
  return options;
}

function showIssues(result, title) {
  const box = $('issues');
  box.replaceChildren();
  const status = document.createElement('strong');
  status.textContent = title;
  box.append(status);
  for (const issue of result.issues || []) {
    const item = document.createElement('div');
    item.className = 'notice';
    if (issue.level === 'error') item.dataset.tone = 'danger';
    item.textContent = issue.message;
    box.append(item);
  }
}

$('btn-preflight').addEventListener('click', async () => {
  try {
    const result = await api('preflight', jobOptions());
    showIssues(result, result.ready ? 'Ready to render' : 'Preflight found missing requirements');
  } catch (error) {
    banner(error.message, true);
  }
});

$('btn-plan').addEventListener('click', async () => {
  try {
    const result = await api('portrait_animate', { ...jobOptions(), mode: 'plan' });
    const stages = result.plan.stages.map((stage) => engineNames[stage]).join(' → ');
    showIssues(result, `${stages} · ${result.plan.motion.region} motion · rev ${result.plan.revision}`);
  } catch (error) {
    banner(error.message, true);
  }
});

$('btn-render').addEventListener('click', async () => {
  const button = $('btn-render');
  button.disabled = true;
  try {
    const job = jobOptions();
    banner(`Rendering with ${engineNames[job.engine]}…`);
    const result = job.engine === 'musetalk'
      ? await api('lipsync_render', { session_id: job.session_id })
      : await api('portrait_animate', { ...job, mode: 'render' });
    banner(`Video saved to ${result.relative_path} · SHA-256 ${result.sha256}`);
    await refresh();
  } catch (error) {
    banner(error.message, true);
  } finally {
    button.disabled = false;
  }
});

host = connect(APP_ID, {
  onInit: () => refresh().catch((e) => banner(e.message, true)),
  onState: () => refresh().catch(() => {}),
});
