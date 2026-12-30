import { connect } from './bridge.js';

const APP_ID = 'rocko-talking-studio';
const BACKENDS = ['musetalk', 'liveportrait'];
const SESSION_FIELD_IDS = ['s-name', 's-avatar', 's-audio', 's-script', 's-bbox', 's-fps'];
const POLL_INTERVAL_MS = 1500;
const $ = (id) => document.getElementById(id);

let host = null;
let sessions = [];
let renders = [];
let selected = null;
let formDirty = false;
let remoteConflict = null;
let runtime;
let installStatuses = {};
let installPollTimer = null;
let wasInstalling = false;

function banner(msg, danger = false) {
  const el = $('banner');
  el.textContent = msg;
  el.dataset.tone = danger ? 'danger' : 'info';
  el.hidden = !msg;
}

function showConflictBanner(msg, sessionId = null, revision = null) {
  if (sessionId) {
    remoteConflict = { sessionId, revision };
  }
  const box = $('conflict-banner');
  const text = $('conflict-text');
  if (box && text) {
    text.textContent = msg;
    box.hidden = false;
  } else {
    banner(msg, true);
  }
}

function clearConflictBanner() {
  remoteConflict = null;
  const box = $('conflict-banner');
  const text = $('conflict-text');
  if (box) box.hidden = true;
  if (text) text.textContent = '';
}

function populateSessionForm(full) {
  selected = full;
  $('s-name').value = full.name;
  $('s-avatar').value = full.avatar_ref;
  $('s-audio').value = full.audio_ref;
  $('s-script').value = full.script;
  $('s-bbox').value = String(full.bbox_shift);
  $('s-fps').value = String(full.fps);
  formDirty = false;
  clearConflictBanner();
}

async function reloadSelectedSession() {
  const targetId = remoteConflict?.sessionId || selected?.id;
  if (!targetId) {
    clearConflictBanner();
    return;
  }
  try {
    const full = (await api('session_get', { session_id: targetId })).session;
    populateSessionForm(full);
    renderSessions();
    banner(`Reloaded "${full.name}" (rev ${full.revision}).`);
  } catch (error) {
    banner(error.message, true);
  }
}

async function api(tool, args = {}) {
  const raw = await host.invoke(tool, args);
  const res =
    raw && typeof raw === 'object' && raw.result && typeof raw.result === 'object' && !Array.isArray(raw.result)
      ? raw.result
      : raw;
  if (res && res.ok === false) {
    const err = new Error(res.error?.message || res.error?.code || 'Error');
    err.code = res.error?.code;
    err.details = res.error || {};
    throw err;
  }
  return res;
}

async function refresh() {
  const [sess, rend, rt, inst] = await Promise.all([
    readList('session_list', 'sessions'),
    readList('render_list', 'renders'),
    api('runtime_status'),
    api('runtime_install_status', { backend: 'all' }),
  ]);
  sessions = sess;
  renders = rend;
  runtime = rt;
  installStatuses = inst.backends || {};
  syncEngine();
  renderRt(runtime);
  renderEngines();
  renderSessions();
  renderRenders();
  syncInstallPolling();
}

async function refreshInstallStatusOnly() {
  try {
    const inst = await api('runtime_install_status', { backend: 'all' });
    installStatuses = inst.backends || {};
    renderEngines();
    const stillInstalling = BACKENDS.some((b) => installStatuses[b]?.state === 'installing');
    if (wasInstalling && !stillInstalling) {
      wasInstalling = false;
      stopInstallPolling();
      await refresh();
      return;
    }
    syncInstallPolling();
  } catch (error) {
    banner(error.message, true);
    stopInstallPolling();
  }
}

function stopInstallPolling() {
  if (installPollTimer !== null) {
    clearInterval(installPollTimer);
    installPollTimer = null;
  }
}

function syncInstallPolling() {
  const active = BACKENDS.some((b) => installStatuses[b]?.state === 'installing');
  wasInstalling = active;
  if (active && installPollTimer === null) {
    installPollTimer = setInterval(() => {
      refreshInstallStatusOnly();
    }, POLL_INTERVAL_MS);
  } else if (!active) {
    stopInstallPolling();
  }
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

const stateLabels = {
  not_installed: 'Not Installed',
  installing: 'Installing…',
  ready: 'Ready',
  failed: 'Failed',
};

function stateTone(state) {
  if (state === 'ready') return 'ok';
  if (state === 'installing') return 'busy';
  if (state === 'failed') return 'danger';
  return '';
}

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
    const instBusy = BACKENDS.some((b) => installStatuses[b]?.state === 'installing');
    $('rt-pill').textContent = instBusy
      ? 'Installing Engine…'
      : engineNames[engine] + (ready[engine] ? ': Ready' : ': Setup Required');
  }
  if (clear) $('issues').replaceChildren();
}

function renderEngines() {
  for (const backend of BACKENDS) {
    const st = installStatuses[backend] || {
      backend,
      state: 'not_installed',
      phase: 'idle',
      pid: 0,
      pid_alive: false,
      log_tail: [],
      installed_path: '',
      repo_url: '',
      license: '',
      license_text: '',
      weights_ready: false,
      last_error: '',
    };
    const stateEl = $(`state-${backend}`);
    const phaseEl = $(`phase-${backend}`);
    const repoEl = $(`repo-${backend}`);
    const licTextEl = $(`lic-text-${backend}`);
    const metaEl = $(`meta-${backend}`);
    const errEl = $(`err-${backend}`);
    const logEl = $(`log-${backend}`);
    const installBtn = $(`btn-install-${backend}`);
    const removeBtn = $(`btn-remove-${backend}`);

    stateEl.textContent = stateLabels[st.state] || st.state;
    const tone = stateTone(st.state);
    if (tone) stateEl.dataset.tone = tone;
    else delete stateEl.dataset.tone;

    phaseEl.textContent = st.phase || 'idle';
    if (st.repo_url) {
      repoEl.textContent = `Repo: ${st.repo_url} · License: ${st.license}`;
    }
    if (st.license_text) {
      licTextEl.textContent = st.license_text;
    }

    const parts = [];
    if (st.installed_path) parts.push(`Path: ${st.installed_path}`);
    if (st.pid > 0) parts.push(`PID: ${st.pid} (${st.pid_alive ? 'alive' : 'exited'})`);
    if (st.state === 'ready') {
      parts.push(st.weights_ready ? 'Weights: present' : 'Weights: stage locally before render');
      if (st.reused_cuda_torch) parts.push('CUDA torch reused');
    }
    if (st.updated_at) parts.push(`Updated: ${st.updated_at}`);
    metaEl.textContent = parts.join(' · ') || 'Not installed yet.';

    if (st.last_error) {
      errEl.textContent = st.last_error;
      errEl.hidden = false;
    } else {
      errEl.textContent = '';
      errEl.hidden = true;
    }

    const lines = Array.isArray(st.log_tail) ? st.log_tail : [];
    logEl.textContent = lines.length ? lines.join('\n') : 'No install logs yet.';
    logEl.scrollTop = logEl.scrollHeight;

    const isInstalling = st.state === 'installing';
    installBtn.disabled = isInstalling;
    installBtn.textContent = isInstalling
      ? `Installing ${engineNames[backend]}…`
      : st.state === 'ready'
        ? `Reinstall ${engineNames[backend]}`
        : `Install ${engineNames[backend]}`;
    removeBtn.disabled = isInstalling || st.state === 'not_installed';
  }
  syncEngine();
}

function renderRt(rt) {
  const box = $('rt-box');
  box.replaceChildren();
  for (const [label, status] of [['MuseTalk', rt], ['LivePortrait', rt.liveportrait]]) {
    if (!status) continue;
    const title = document.createElement('strong');
    title.textContent = `${label} · ${status.ready ? 'Files Found' : 'Setup Required'}`;
    box.append(title);
    if (status.python_path || status.source_path) {
      const paths = document.createElement('div');
      paths.className = 'engine-meta';
      paths.textContent = [
        status.python_path ? `venv: ${status.python_path}` : '',
        status.source_path ? `repo: ${status.source_path}` : '',
      ].filter(Boolean).join(' · ');
      box.append(paths);
    }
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
      const sameSession = selected?.id === s.id;
      let full;
      try {
        full = (await api('session_get', { session_id: s.id })).session;
      } catch (error) {
        banner(error.message, true);
        return;
      }
      populateSessionForm(full);
      if (!sameSession) resetMotion();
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

async function handleInstall(backend) {
  const lic = $(`lic-${backend}`);
  const torch = $(`torch-${backend}`);
  const errEl = $(`err-${backend}`);
  errEl.hidden = true;
  errEl.textContent = '';
  try {
    const res = await api('runtime_install', {
      backend,
      accept_license: Boolean(lic.checked),
      reuse_system_torch: Boolean(torch.checked),
    });
    banner(`Started ${engineNames[backend]} installer (PID ${res.pid}). Watching live logs…`);
    await refreshInstallStatusOnly();
  } catch (error) {
    if (error.code === 'license_required') {
      const repo = error.details?.repo_url ? ` (${error.details.repo_url})` : '';
      const text = error.details?.license_text ? ` ${error.details.license_text}` : '';
      errEl.textContent = `${error.message}${repo}${text}`;
      errEl.hidden = false;
      lic.focus();
    } else {
      errEl.textContent = error.message;
      errEl.hidden = false;
    }
    banner(error.message, true);
  }
}

async function handleRemove(backend) {
  const errEl = $(`err-${backend}`);
  errEl.hidden = true;
  errEl.textContent = '';
  try {
    const res = await api('runtime_remove', { backend });
    banner(
      res.removed
        ? `Removed ${engineNames[backend]} runtime at ${res.removed_path}.`
        : `${engineNames[backend]} runtime was not installed.`,
    );
    await refresh();
  } catch (error) {
    errEl.textContent = error.message;
    errEl.hidden = false;
    banner(error.message, true);
  }
}

for (const backend of BACKENDS) {
  $(`btn-install-${backend}`).addEventListener('click', () => handleInstall(backend));
  $(`btn-remove-${backend}`).addEventListener('click', () => handleRemove(backend));
}

for (const id of SESSION_FIELD_IDS) {
  const field = $(id);
  if (!field) continue;
  field.addEventListener('input', () => { formDirty = true; });
  field.addEventListener('change', () => { formDirty = true; });
}

$('btn-conflict-reload')?.addEventListener('click', () => reloadSelectedSession());
$('btn-conflict-dismiss')?.addEventListener('click', () => clearConflictBanner());

$('btn-refresh').addEventListener('click', () => refresh().catch((e) => banner(e.message, true)));
$('btn-engines').addEventListener('click', () => {
  $('engines-panel').scrollIntoView({ behavior: 'smooth', block: 'start' });
});
$('btn-engines-refresh').addEventListener('click', () => refreshInstallStatusOnly());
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
  formDirty = false;
  clearConflictBanner();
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
    formDirty = false;
    clearConflictBanner();
    banner(`Saved session ${r.session_id} (rev ${r.revision}).`);
    await refresh();
  } catch (e) {
    if (e.code === 'talk.revision_conflict') {
      const curRev = e.details?.current_revision;
      showConflictBanner(
        `Save conflict: session changed on disk${curRev !== undefined ? ` (server rev ${curRev})` : ''}. Click Reload Latest before saving again.`,
        selected?.id || null,
        curRev ?? null,
      );
    }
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

window.addEventListener('beforeunload', () => stopInstallPolling());

host = connect(APP_ID, {
  onInit: () => refresh().catch((e) => banner(e.message, true)),
  onState: () =>
    refresh()
      .then(async () => {
        if (!selected?.id) return;
        const updated = sessions.find((s) => s.id === selected.id);
        if (!updated) return;
        if (updated.revision === selected.revision) {
          selected = { ...selected, status: updated.status };
          return;
        }
        if (formDirty) {
          selected = { ...selected, status: updated.status };
          showConflictBanner(
            `Session "${updated.name}" was updated elsewhere to rev ${updated.revision} (unsaved edits from rev ${selected.revision}). Click Reload Latest to refresh before saving.`,
            updated.id,
            updated.revision,
          );
          return;
        }
        try {
          const full = (await api('session_get', { session_id: updated.id })).session;
          if (formDirty) {
            selected = { ...selected, status: full.status };
            showConflictBanner(
              `Session "${full.name}" was updated elsewhere to rev ${full.revision} (unsaved edits from rev ${selected.revision}). Click Reload Latest to refresh before saving.`,
              full.id,
              full.revision,
            );
            return;
          }
          populateSessionForm(full);
          renderSessions();
        } catch (error) {
          banner(error.message, true);
        }
      })
      .catch(() => {}),
});
