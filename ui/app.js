import { connect } from './bridge.js';

const APP_ID = 'rocko-talking-studio';
const BACKENDS = ['musetalk', 'liveportrait'];
const SESSION_FIELD_IDS = ['s-name', 's-avatar', 's-audio', 's-script', 's-bbox', 's-fps'];
const POLL_INTERVAL_MS = 1500;
const $ = (id) => document.getElementById(id);

let host = null;
let sessions = [];
let renders = [];
let batchPlans = [];
let activeBatchPlan = null;
let selected = null;
let formDirty = false;
let remoteConflict = null;
let runtime;
let installStatuses = {};
let installPollTimer = null;
let wasInstalling = false;
let liveSyncInFlight = false;
let pendingLiveSync = false;
let busyCount = 0;

function isBusy() {
  return busyCount > 0;
}

async function runBusy(fn) {
  busyCount += 1;
  try {
    return await fn();
  } finally {
    busyCount = Math.max(0, busyCount - 1);
    if (!isBusy() && pendingLiveSync) {
      scheduleLiveSync();
    }
  }
}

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
  await runBusy(async () => {
    try {
      const full = (await api('session_get', { session_id: targetId })).session;
      populateSessionForm(full);
      renderSessions();
      banner(`Reloaded "${full.name}" (rev ${full.revision}).`);
    } catch (error) {
      banner(error.message, true);
    }
  });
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

async function readBatchPlans() {
  const items = [];
  let offset = 0;
  do {
    const page = await api('batch_plan', { action: 'list', offset });
    items.push(...(page.plans || []));
    offset = page.next_offset;
  } while (offset !== undefined);
  return items;
}

async function refresh() {
  const [sess, rend, rt, inst, plans] = await Promise.all([
    readList('session_list', 'sessions'),
    readList('render_list', 'renders'),
    api('runtime_status'),
    api('runtime_install_status', { backend: 'all' }),
    readBatchPlans().catch(() => []),
  ]);
  sessions = sess;
  renders = rend;
  runtime = rt;
  installStatuses = inst.backends || {};
  batchPlans = plans;
  syncEngine();
  renderRt(runtime);
  renderEngines();
  renderSessions();
  renderRenders();
  renderBatchPlanList();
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

function verdictTone(verdict) {
  if (verdict === 'ready') return 'ok';
  if (verdict === 'warning') return 'warn';
  if (verdict === 'fail') return 'danger';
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

function makeMetricCard(label, value) {
  const card = document.createElement('div');
  card.className = 'metric-card';
  const lbl = document.createElement('span');
  lbl.className = 'metric-label';
  lbl.textContent = label;
  const val = document.createElement('span');
  val.className = 'metric-value';
  val.textContent = value;
  card.append(lbl, val);
  return card;
}

function syncAudioSourceField() {
  const mode = $('ai-source')?.value || 'session';
  const wrap = $('ai-target-wrap');
  const input = $('ai-target');
  if (!wrap || !input) return;
  wrap.hidden = mode === 'session';
  input.placeholder = mode === 'ref'
    ? 'sha256:<64 hex chars> in data/inbox/'
    : 'Relative forward-slash path (e.g. takes/intro.wav)';
}

function renderAudioInspection(res) {
  const verdictEl = $('ai-verdict');
  const summaryEl = $('ai-summary');
  const metricsEl = $('ai-metrics');
  const issuesEl = $('ai-issues');

  const labelMap = { ready: 'Lip-Sync Ready', warning: 'Warnings', fail: 'Not Ready' };
  verdictEl.textContent = labelMap[res.verdict] || res.verdict;
  const tone = verdictTone(res.verdict);
  if (tone) verdictEl.dataset.tone = tone;
  else delete verdictEl.dataset.tone;

  summaryEl.textContent = res.summary || '';
  metricsEl.replaceChildren(
    makeMetricCard('Duration', `${Number(res.duration_s).toFixed(2)} s`),
    makeMetricCard('Active Speech', `${Number(res.speech_active_s).toFixed(2)} s`),
    makeMetricCard('Sample Rate', `${res.sample_rate} Hz`),
    makeMetricCard('Format', `${res.channels}ch · ${res.bit_depth}-bit`),
    makeMetricCard('Peak', `${Number(res.peak_dbfs).toFixed(2)} dBFS`),
    makeMetricCard('RMS', `${Number(res.rms_dbfs).toFixed(2)} dBFS`),
    makeMetricCard('Silence L / T', `${res.leading_silence_ms} / ${res.trailing_silence_ms} ms`),
    makeMetricCard('Clipping', `${res.clipping_count} samples`),
  );
  metricsEl.hidden = false;

  issuesEl.replaceChildren();
  for (const issue of res.issues || []) {
    const item = document.createElement('div');
    item.className = 'notice';
    item.dataset.tone = issue.level === 'error' ? 'danger' : 'warn';
    item.textContent = issue.message;
    issuesEl.append(item);
  }
  for (const rec of res.recommendations || []) {
    const item = document.createElement('div');
    item.className = 'engine-meta';
    item.textContent = `• ${rec}`;
    issuesEl.append(item);
  }
}

function renderActiveBatchPlan(plan) {
  activeBatchPlan = plan;
  const summaryEl = $('bp-summary');
  const tableWrap = $('bp-table-wrap');
  const tbody = $('bp-shots-body');
  if (!plan) {
    summaryEl.replaceChildren();
    summaryEl.hidden = true;
    tbody.replaceChildren();
    tableWrap.hidden = true;
    return;
  }
  summaryEl.replaceChildren(
    makeMetricCard('Shots', String(plan.shot_count)),
    makeMetricCard('Words', String(plan.total_words)),
    makeMetricCard('Total Dur', `${Number(plan.total_duration_s).toFixed(2)} s`),
    makeMetricCard('Est Frames', `${plan.total_frames} @ ${plan.fps} fps`),
  );
  summaryEl.hidden = false;

  tbody.replaceChildren();
  for (const shot of plan.shots || []) {
    const tr = document.createElement('tr');
    const cIdx = document.createElement('td');
    cIdx.textContent = String(shot.index);
    const cTime = document.createElement('td');
    cTime.textContent = `${Number(shot.start_s).toFixed(1)}–${Number(shot.end_s).toFixed(1)}s`;
    const cEmo = document.createElement('td');
    cEmo.textContent = shot.emotion;
    const cFrame = document.createElement('td');
    const shift = shot.bbox_shift >= 0 ? `+${shot.bbox_shift}` : String(shot.bbox_shift);
    cFrame.textContent = `${shot.framing} (${shift})`;
    const cDur = document.createElement('td');
    cDur.textContent = `${Number(shot.estimated_duration_s).toFixed(2)}s`;
    const cLine = document.createElement('td');
    cLine.className = 'shot-line';
    cLine.textContent = shot.speaker ? `${shot.speaker}: ${shot.text}` : shot.text;
    tr.append(cIdx, cTime, cEmo, cFrame, cDur, cLine);
    tbody.append(tr);
  }
  tableWrap.hidden = !(plan.shots && plan.shots.length);
}

function renderBatchPlanList() {
  const pill = $('bp-count-pill');
  const box = $('bp-saved-list');
  if (pill) {
    pill.textContent = `${batchPlans.length} saved plan${batchPlans.length === 1 ? '' : 's'}`;
  }
  if (!box) return;
  box.replaceChildren();
  if (!batchPlans.length) {
    const empty = document.createElement('div');
    empty.className = 'muted-empty';
    empty.textContent = 'No batch plans saved yet.';
    box.append(empty);
    return;
  }
  for (const p of batchPlans) {
    const row = document.createElement('div');
    row.className = 'item item-static' + (activeBatchPlan?.id === p.id ? ' selected' : '');
    const info = document.createElement('div');
    info.className = 'stack min-w-0';
    const title = document.createElement('strong');
    title.textContent = p.name;
    const meta = document.createElement('span');
    meta.className = 'engine-meta num';
    meta.textContent = `${p.shot_count} shots · ${p.total_words} words · ${Number(p.total_duration_s).toFixed(1)}s · ${p.wpm} WPM`;
    info.append(title, meta);

    const actions = document.createElement('div');
    actions.className = 'row';
    const loadBtn = document.createElement('button');
    loadBtn.type = 'button';
    loadBtn.className = 'btn btn-sm';
    loadBtn.textContent = 'Inspect';
    loadBtn.addEventListener('click', async () => {
      try {
        const res = await api('batch_plan', { action: 'get', plan_id: p.id });
        renderActiveBatchPlan(res.plan);
        renderBatchPlanList();
      } catch (error) {
        banner(error.message, true);
      }
    });
    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'btn btn-sm btn-danger';
    delBtn.textContent = 'Delete';
    delBtn.addEventListener('click', async () => {
      try {
        await api('batch_plan', { action: 'delete', plan_id: p.id });
        if (activeBatchPlan?.id === p.id) renderActiveBatchPlan(null);
        banner(`Deleted batch plan "${p.name}".`);
        await refresh();
      } catch (error) {
        banner(error.message, true);
      }
    });
    actions.append(loadBtn, delBtn);
    row.append(info, actions);
    box.append(row);
  }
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
    d.className = 'muted-empty';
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
    d.className = 'muted-empty';
    d.textContent = 'No renders yet.';
    box.appendChild(d);
    return;
  }
  for (const r of renders) {
    const row = document.createElement('div');
    row.className = 'item item-static';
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
  await runBusy(async () => {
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
  });
}

async function handleRemove(backend) {
  const errEl = $(`err-${backend}`);
  errEl.hidden = true;
  errEl.textContent = '';
  await runBusy(async () => {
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
  });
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
$('btn-prep')?.addEventListener('click', () => {
  $('studio-prep-panel')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
});
$('btn-engines').addEventListener('click', () => {
  $('engines-panel').scrollIntoView({ behavior: 'smooth', block: 'start' });
});
$('btn-engines-refresh').addEventListener('click', () => refreshInstallStatusOnly());
$('btn-runtime').addEventListener('click', () => { $('drawer-rt').hidden = false; });
$('close-rt').addEventListener('click', () => { $('drawer-rt').hidden = true; });

$('ai-source')?.addEventListener('change', syncAudioSourceField);
syncAudioSourceField();

$('btn-audio-inspect')?.addEventListener('click', async () => {
  const mode = $('ai-source').value;
  const threshold = Number($('ai-threshold').value);
  const fps = Math.max(1, Math.min(60, Number($('s-fps').value) || 25));
  const payload = {
    silence_threshold_dbfs: Number.isFinite(threshold) ? threshold : -45,
    fps,
  };
  if (mode === 'session') {
    if (!selected?.id) {
      banner('Select or save a session with speech audio first, or switch Audio Source.', true);
      return;
    }
    payload.session_id = selected.id;
  } else if (mode === 'ref') {
    payload.audio_ref = $('ai-target').value.trim();
  } else {
    payload.relative_path = $('ai-target').value.trim();
  }
  try {
    const res = await api('audio_inspect', payload);
    renderAudioInspection(res);
    banner(`Audio pre-check (${res.verdict}): ${res.summary}`);
  } catch (error) {
    banner(error.message, true);
  }
});

$('btn-bp-copy-script')?.addEventListener('click', () => {
  const scriptVal = $('s-script').value;
  if (!scriptVal.trim()) {
    banner('Session script is currently empty.', true);
    return;
  }
  $('bp-script').value = scriptVal;
  if (!$('bp-name').value.trim() && $('s-name').value.trim()) {
    $('bp-name').value = `${$('s-name').value.trim()} Batch`;
  }
  $('bp-fps').value = $('s-fps').value || '25';
  banner('Copied active session script into Batch Planner.');
});

$('btn-bp-create')?.addEventListener('click', async () => {
  const script = $('bp-script').value;
  const wpm = Number($('bp-wpm').value) || 150;
  const fps = Number($('bp-fps').value) || 25;
  const pause = Number($('bp-pause').value);
  const payload = {
    action: 'create',
    name: $('bp-name').value.trim(),
    script,
    wpm,
    fps,
    default_framing: $('bp-framing').value,
    pause_between_shots_s: Number.isFinite(pause) ? pause : 0.4,
    sync_to_session: $('bp-sync').checked,
  };
  if (payload.sync_to_session && !selected?.id) {
    banner('Select or save a session before syncing a batch plan.', true);
    return;
  }
  const previousScript = $('s-script').value;
  const previousFps = $('s-fps').value;
  if (selected?.id) {
    payload.session_id = selected.id;
    payload.expected_revision = selected.revision;
  }
  await runBusy(async () => {
    try {
      const res = await api('batch_plan', payload);
      renderActiveBatchPlan(res.plan);
      if (payload.sync_to_session && selected?.id === payload.session_id &&
          selected.revision === payload.expected_revision && res.session_revision !== undefined) {
        selected = { ...selected, script, fps, revision: res.session_revision };
        if ($('s-script').value === previousScript) $('s-script').value = script;
        if ($('s-fps').value === previousFps) $('s-fps').value = String(fps);
      }
      banner(`Saved batch plan "${res.plan.name}" (${res.plan.shot_count} shots · ${Number(res.plan.total_duration_s).toFixed(2)}s).`);
      await refresh();
    } catch (error) {
      if (error.code === 'talk.revision_conflict') {
        const curRev = error.details?.current_revision;
        showConflictBanner(
          `Batch sync conflict: session changed on disk${curRev !== undefined ? ` (server rev ${curRev})` : ''}. Reload latest before syncing.`,
          selected?.id || null,
          curRev ?? null,
        );
      }
      banner(error.message, true);
    }
  });
});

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
  await runBusy(async () => {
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
  await runBusy(async () => {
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
});

async function performLiveSync() {
  if (liveSyncInFlight || isBusy()) {
    pendingLiveSync = true;
    return;
  }
  liveSyncInFlight = true;
  pendingLiveSync = false;
  try {
    await refresh();
    if (activeBatchPlan?.id && !batchPlans.some((p) => p.id === activeBatchPlan.id)) {
      renderActiveBatchPlan(null);
    }
    if (!selected?.id) {
      if (remoteConflict) clearConflictBanner();
      return;
    }
    const updated = sessions.find((s) => s.id === selected.id);
    if (!updated) {
      if (remoteConflict?.sessionId === selected.id) clearConflictBanner();
      return;
    }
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
  } finally {
    liveSyncInFlight = false;
    if (pendingLiveSync && !isBusy()) {
      scheduleLiveSync();
    }
  }
}

function scheduleLiveSync() {
  if (isBusy() || liveSyncInFlight) {
    pendingLiveSync = true;
    return;
  }
  queueMicrotask(() => {
    if (!isBusy() && !liveSyncInFlight) {
      performLiveSync();
    } else {
      pendingLiveSync = true;
    }
  });
}

window.addEventListener('beforeunload', () => stopInstallPolling());

host = connect(APP_ID, {
  onInit: () => refresh().catch((e) => banner(e.message, true)),
  onState: () => scheduleLiveSync(),
});
