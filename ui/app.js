import { connect } from './bridge.js';

const APP_ID = 'rocko-talking-studio';
const BACKENDS = ['musetalk', 'liveportrait'];
const SESSION_FIELD_IDS = ['s-name', 's-avatar', 's-audio', 's-script', 's-bbox', 's-fps'];
const SPEAKER_FIELD_IDS = ['spk-name', 'spk-bbox', 'spk-portrait', 'spk-voice-engine', 'spk-voice-id', 'spk-consent', 'spk-consent-note'];
const SCENE_FIELD_IDS = ['scn-name', 'scn-layout', 'scn-engine', 'scn-res', 'scn-fps'];
const EDITOR_INPUT_SELECTOR = 'input:not([type="checkbox"]):not([type="radio"]):not([type="button"]):not([type="range"]),textarea,select';
const POLL_INTERVAL_MS = 1500;
const $ = (id) => document.getElementById(id);

let host = null;
let sessions = [];
let renders = [];
let batchPlans = [];
let speakers = [];
let sceneList = [];
let packCatalog = { packs: [], gpus: [], engines: {} };
let activeBatchPlan = null;
let selected = null;
let selectedSpeaker = null;
let selectedScene = null;
let lastQualityReport = null;
let formDirty = false;
let speakerDirty = false;
let sceneDirty = false;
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

function isFocusInEditor() {
  const active = document.activeElement;
  if (!active || (typeof document.hasFocus === 'function' && !document.hasFocus())) {
    return false;
  }
  return Boolean(active.matches?.(EDITOR_INPUT_SELECTOR));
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

async function readPaged(tool, argsBase, key) {
  const items = [];
  let offset = 0;
  do {
    const page = await api(tool, { ...argsBase, offset });
    items.push(...(page[key] || []));
    offset = page.next_offset;
  } while (offset !== undefined);
  return items;
}

async function readList(tool, key) {
  return readPaged(tool, {}, key);
}

async function readBatchPlans() {
  return readPaged('batch_plan', { action: 'list' }, 'plans');
}

async function readSpeakers() {
  return readPaged('speaker_manage', { action: 'list' }, 'speakers');
}

async function readScenes() {
  return readPaged('scene_manage', { action: 'list' }, 'scenes');
}

async function refresh() {
  const [sess, rend, rt, inst, plans, spks, scns, packs] = await Promise.all([
    readList('session_list', 'sessions'),
    readList('render_list', 'renders'),
    api('runtime_status'),
    api('runtime_install_status', { backend: 'all' }),
    readBatchPlans().catch((err) => { banner(err.message, true); return batchPlans; }),
    readSpeakers().catch((err) => { banner(err.message, true); return speakers; }),
    readScenes().catch((err) => { banner(err.message, true); return sceneList; }),
    api('pack_list', {}).catch((err) => { banner(err.message, true); return packCatalog; }),
  ]);
  sessions = sess;
  renders = rend;
  runtime = rt;
  installStatuses = inst.backends || {};
  batchPlans = plans;
  speakers = spks;
  sceneList = scns;
  packCatalog = packs;

  const gpuPill = $('gpu-pill');
  if (gpuPill) {
    const gpus = packCatalog.gpus || [];
    const tierLabel = gpus.length
      ? (gpus[0].tier === 'cpu' ? 'CPU tier' : `${gpus[0].tier}GB tier`)
      : '';
    gpuPill.textContent = gpus.length
      ? `${gpus.length} GPU${gpus.length > 1 ? 's' : ''} · ${tierLabel}`
      : 'CPU Compositor Ready';
    gpuPill.dataset.tone = gpus.length ? 'ok' : '';
  }

  syncEngine();
  renderRt(runtime);
  renderEngines();
  renderSpeakers();
  renderSceneList();
  renderPackStore();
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

const engineNames = {
  musetalk: 'MuseTalk',
  liveportrait: 'LivePortrait',
  combined: 'Combined',
  compositor: 'FFmpeg Compositor',
  hallo3: 'Hallo3',
  auto: 'Auto',
};

const stateLabels = {
  not_installed: 'Not Installed',
  installing: 'Installing…',
  ready: 'Ready',
  failed: 'Failed',
};

function stateTone(state) {
  if (state === 'ready' || state === 'installed') return 'ok';
  if (state === 'installing') return 'busy';
  if (state === 'failed') return 'danger';
  return '';
}

function verdictTone(verdict) {
  if (verdict === 'ready' || verdict === 'pass' || verdict === 'technical_pass') return 'ok';
  if (verdict === 'warning' || verdict === 'repair' || verdict === 'incomplete') return 'warn';
  if (verdict === 'fail' || verdict === 'reject') return 'danger';
  return '';
}

function outputUseTone(use) {
  if (use === 'commercial') return 'ok';
  if (use === 'noncommercial' || use === 'research') return 'warn';
  return 'danger';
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
      musetalk: runtime.ready,
      liveportrait: runtime.liveportrait?.ready,
      combined: runtime.ready && runtime.liveportrait?.ready,
    };
    const instBusy = BACKENDS.some((b) => installStatuses[b]?.state === 'installing');
    $('rt-pill').textContent = instBusy
      ? 'Installing Engine…'
      : engineNames[engine] + (ready[engine] ? ': Ready' : ': Compositor Ready');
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

// ---------------------------------------------------------------------------
// Multi-Speaker Cards, Scene Editor, Turn Timeline, Retake & Send to Video
// ---------------------------------------------------------------------------

function populateSpeakerForm(spk) {
  selectedSpeaker = spk;
  $('spk-name').value = spk ? spk.name : '';
  $('spk-bbox').value = String(spk ? (spk.bbox_shift ?? 0) : 0);
  $('spk-portrait').value = spk ? (spk.portrait_ref || spk.portrait_bus_ref || '') : '';
  const vp = spk?.voice_profile || {};
  $('spk-voice-engine').value = vp.engine || 'chatterbox';
  $('spk-voice-id').value = vp.voice_id || vp.sample_ref || '';
  const consent = Boolean(spk?.consent_recorded);
  $('spk-consent').checked = consent;
  $('spk-consent-note').value = spk?.consent_note || '';
  const pill = $('spk-consent-pill');
  if (pill) {
    pill.textContent = consent ? 'Consent Recorded' : 'No Clone Consent';
    pill.dataset.tone = consent ? 'ok' : 'warn';
  }
  speakerDirty = false;
}

function renderSpeakers() {
  const box = $('speaker-list');
  const select = $('trn-speaker');
  if (box) {
    box.replaceChildren();
    if (!speakers.length) {
      const empty = document.createElement('div');
      empty.className = 'muted-empty';
      empty.textContent = 'No speakers yet. Register speakers with portrait & consent.';
      box.append(empty);
    } else {
      for (const spk of speakers) {
        const row = document.createElement('button');
        row.type = 'button';
        row.className = 'btn item' + (selectedSpeaker?.speaker_id === spk.speaker_id ? ' selected' : '');
        const left = document.createElement('div');
        left.className = 'stack min-w-0';
        const nm = document.createElement('strong');
        nm.textContent = spk.name;
        const sub = document.createElement('span');
        sub.className = 'engine-meta';
        sub.textContent = spk.portrait_ref || spk.portrait_bus_ref ? 'Portrait linked' : 'Auto studio card';
        left.append(nm, sub);
        const badge = document.createElement('span');
        badge.className = 'pill';
        badge.dataset.tone = spk.consent_recorded ? 'ok' : 'warn';
        badge.textContent = spk.consent_recorded ? 'Consent OK' : 'No Clone';
        row.append(left, badge);
        row.addEventListener('click', () => {
          populateSpeakerForm(spk);
          renderSpeakers();
        });
        box.append(row);
      }
    }
  }

  if (select) {
    const prev = select.value;
    select.replaceChildren();
    if (!speakers.length) {
      const opt = document.createElement('option');
      opt.value = '';
      opt.textContent = '(Register a speaker first)';
      select.append(opt);
    } else {
      for (const spk of speakers) {
        const opt = document.createElement('option');
        opt.value = spk.speaker_id;
        opt.textContent = spk.name + (spk.consent_recorded ? ' [Consent OK]' : '');
        select.append(opt);
      }
      if (speakers.some((s) => s.speaker_id === prev)) {
        select.value = prev;
      }
    }
  }
}

function populateSceneForm(scene) {
  selectedScene = scene;
  $('scn-name').value = scene ? scene.name : '';
  $('scn-layout').value = scene ? scene.layout : 'split';
  $('scn-engine').value = scene ? scene.engine : 'auto';
  const resVal = scene ? `${scene.width}x${scene.height}` : '1280x720';
  if ([...$('scn-res').options].some((o) => o.value === resVal)) {
    $('scn-res').value = resVal;
  }
  const fpsVal = scene ? `${scene.fps_num}/${scene.fps_den}` : '25/1';
  if ([...$('scn-fps').options].some((o) => o.value === fpsVal)) {
    $('scn-fps').value = fpsVal;
  }
  $('scn-rev-pill').textContent = scene ? `rev ${scene.revision} · ${scene.layout}` : 'New Draft';

  const busPill = $('scene-bus-pill');
  if (busPill) {
    if (scene?.last_bus_ref) {
      busPill.textContent = `Bus: ${scene.last_bus_ref.slice(0, 18)}…`;
      busPill.dataset.tone = 'ok';
      busPill.hidden = false;
    } else {
      busPill.hidden = true;
    }
  }

  const qPill = $('scene-quality-pill');
  if (qPill) {
    const lq = scene?.last_quality;
    if (lq?.verdict) {
      qPill.textContent = `${lq.verdict} (${Number(lq.score || 0).toFixed(2)})`;
      qPill.dataset.tone = verdictTone(lq.verdict);
    } else {
      qPill.textContent = 'Unscored';
      delete qPill.dataset.tone;
    }
  }

  renderTurnTimeline(scene);
  sceneDirty = false;
}

function renderSceneList() {
  const box = $('scene-list');
  if (!box) return;
  box.replaceChildren();
  if (!sceneList.length) {
    const empty = document.createElement('div');
    empty.className = 'muted-empty';
    empty.textContent = 'No scenes yet. Create one or convert a Batch Plan.';
    box.append(empty);
    return;
  }
  for (const s of sceneList) {
    const row = document.createElement('button');
    row.type = 'button';
    row.className = 'btn item' + (selectedScene?.scene_id === s.scene_id ? ' selected' : '');
    const left = document.createElement('div');
    left.className = 'stack min-w-0';
    const title = document.createElement('strong');
    title.textContent = s.name;
    const meta = document.createElement('span');
    meta.className = 'engine-meta num';
    meta.textContent = `${s.layout} · ${s.turn_count} turns · ${Number(s.total_duration_s).toFixed(1)}s`;
    left.append(title, meta);
    const pill = document.createElement('span');
    pill.className = 'pill';
    pill.textContent = `r${s.revision}`;
    if (s.last_quality_verdict) pill.dataset.tone = verdictTone(s.last_quality_verdict);
    row.append(left, pill);
    row.addEventListener('click', async () => {
      try {
        const res = await api('scene_manage', { action: 'get', scene_id: s.scene_id });
        populateSceneForm(res.scene);
        renderSceneList();
      } catch (error) {
        banner(error.message, true);
      }
    });
    box.append(row);
  }
}

function renderTurnTimeline(scene) {
  const box = $('turn-timeline');
  const countPill = $('turn-count-pill');
  if (!box) return;
  const turns = scene?.turns || [];
  const renderedByTurn = new Map((scene?.last_render?.turns || []).map((t) => [t.turn_id, t]));
  const maxDur = Math.max(1.0, ...turns.map((t) => Number(t.duration_s || 1.5)));
  if (countPill) {
    countPill.textContent = `${turns.length} turn${turns.length === 1 ? '' : 's'}`;
  }
  box.replaceChildren();
  if (!turns.length) {
    const empty = document.createElement('div');
    empty.className = 'muted-empty';
    empty.textContent = 'Add turns below to build a multi-speaker dialogue timeline.';
    box.append(empty);
    return;
  }

  for (let i = 0; i < turns.length; i += 1) {
    const t = turns[i];
    const rInfo = renderedByTurn.get(t.turn_id);
    const spk = speakers.find((s) => s.speaker_id === t.speaker_id);
    const card = document.createElement('article');
    card.className = 'turn-card';

    const hdr = document.createElement('div');
    hdr.className = 'row row-between';
    const title = document.createElement('strong');
    title.textContent = `#${i + 1} · ${spk?.name || t.speaker_name || t.speaker_id || 'Speaker'}`;
    const badges = document.createElement('div');
    badges.className = 'row';

    const durPill = document.createElement('span');
    durPill.className = 'pill num';
    durPill.textContent = `${Number(rInfo?.duration_s ?? t.duration_s ?? 0).toFixed(2)}s · ${t.layout_override || scene.layout}`;
    badges.append(durPill);

    const cachePill = document.createElement('span');
    cachePill.className = 'pill';
    cachePill.textContent = rInfo ? (rInfo.cache_hit ? 'Cache Hit' : 'Rendered') : 'Pending';
    if (rInfo) cachePill.dataset.tone = 'ok';
    badges.append(cachePill);

    if (rInfo?.output_use) {
      const licPill = document.createElement('span');
      licPill.className = 'pill';
      licPill.textContent = rInfo.output_use;
      licPill.dataset.tone = outputUseTone(rInfo.output_use);
      badges.append(licPill);
    }

    hdr.append(title, badges);

    const line = document.createElement('div');
    line.className = 'engine-meta';
    line.textContent = t.text || '(No dialogue text)';

    const meter = document.createElement('meter');
    meter.className = 'turn-meter';
    meter.min = 0;
    meter.max = maxDur;
    meter.value = Number(rInfo?.duration_s ?? t.duration_s ?? 1.0);

    const actions = document.createElement('div');
    actions.className = 'row';

    const retakeBtn = document.createElement('button');
    retakeBtn.type = 'button';
    retakeBtn.className = 'btn btn-sm';
    retakeBtn.textContent = 'Retake Turn';
    retakeBtn.addEventListener('click', () => handleRetakeTurn(scene.scene_id, t.turn_id));

    const scoreBtn = document.createElement('button');
    scoreBtn.type = 'button';
    scoreBtn.className = 'btn btn-sm';
    scoreBtn.textContent = 'Score Turn';
    scoreBtn.disabled = !rInfo;
    scoreBtn.addEventListener('click', () => handleQualityScore(scene.scene_id, t.turn_id));

    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'btn btn-sm btn-danger';
    delBtn.textContent = 'Remove';
    delBtn.addEventListener('click', async () => {
      await runBusy(async () => {
        try {
          const res = await api('scene_manage', {
            action: 'delete_turn',
            scene_id: scene.scene_id,
            turn_id: t.turn_id,
            expected_revision: selectedScene?.revision,
          });
          populateSceneForm(res.scene);
          banner(`Removed turn ${t.turn_id}.`);
          await refresh();
        } catch (error) {
          banner(error.message, true);
        }
      });
    });

    actions.append(retakeBtn, scoreBtn, delBtn);
    card.append(hdr, line, meter, actions);
    box.append(card);
  }
}

function renderQualityReport(report) {
  lastQualityReport = report;
  const panel = $('quality-panel');
  if (!panel) return;
  if (!report) {
    panel.hidden = true;
    return;
  }
  panel.hidden = false;
  const vp = $('qs-verdict-pill');
  vp.textContent = `${report.verdict} · ${Number(report.score).toFixed(3)}`;
  vp.dataset.tone = verdictTone(report.verdict);

  const sp = $('qs-sync-pill');
  sp.textContent = report.has_syncnet ? 'SyncNet: Active' : 'SyncNet: CPU Offset Only';
  sp.dataset.tone = report.has_syncnet ? 'ok' : 'warn';

  const ip = $('qs-id-pill');
  ip.textContent = report.has_arcface ? 'ArcFace: Active' : 'ArcFace: Pack Not Installed';
  ip.dataset.tone = report.has_arcface ? 'ok' : 'warn';

  const metrics = $('qs-metrics');
  metrics.replaceChildren(
    makeMetricCard('Score', Number(report.score).toFixed(3)),
    makeMetricCard('Coverage', `${Math.round(Number(report.coverage || 0) * 100)}%`),
    makeMetricCard('Defects', String((report.defects || []).length)),
    makeMetricCard('A/V Offset', `${Number(report.summary?.stream_offset_s || 0).toFixed(4)}s`),
  );

  const axesBox = $('qs-axes');
  axesBox.replaceChildren();
  for (const ax of report.axes || []) {
    const row = document.createElement('div');
    row.className = 'item item-static';
    const nm = document.createElement('strong');
    nm.textContent = ax.axis;
    const val = document.createElement('span');
    val.className = 'pill num';
    val.textContent = ax.status === 'measured' ? `${Number(ax.score).toFixed(3)}` : 'unavailable';
    val.dataset.tone = ax.status === 'measured' ? (ax.score >= 0.8 ? 'ok' : 'warn') : '';
    row.append(nm, val);
    axesBox.append(row);
  }

  const defBox = $('qs-defects');
  defBox.replaceChildren();
  for (const d of report.defects || []) {
    const item = document.createElement('div');
    item.className = 'notice';
    item.dataset.tone = d.severity === 'hard_fail' || d.severity === 'error' ? 'danger' : 'warn';
    item.textContent = `[${d.severity}] ${d.code}: ${d.message}`;
    defBox.append(item);
  }
}

async function handleRetakeTurn(sceneId, turnId) {
  await runBusy(async () => {
    try {
      banner(`Retaking turn ${turnId}…`);
      const res = await api('scene_render', {
        scene_id: sceneId,
        mode: 'render_turns',
        turn_ids: [turnId],
        force_rerender: true,
      });
      if (selectedScene?.scene_id === sceneId && res.turns?.length) {
        const prevTurns = selectedScene.last_render?.turns || [];
        const updatedTurn = res.turns[0];
        const merged = prevTurns.some((t) => t.turn_id === turnId)
          ? prevTurns.map((t) => (t.turn_id === turnId ? updatedTurn : t))
          : [...prevTurns, updatedTurn];
        selectedScene = {
          ...selectedScene,
          last_render: { ...(selectedScene.last_render || {}), turns: merged },
        };
        renderTurnTimeline(selectedScene);
      }
      banner(`Retake complete for ${turnId} (${res.cache_misses} rendered, ${res.cache_hits} cached). Click Render Scene to rebuild master.`);
      await refresh();
    } catch (error) {
      banner(error.message, true);
    }
  });
}

async function handleQualityScore(sceneId, turnId = '') {
  await runBusy(async () => {
    try {
      banner('Scoring quality across all 7 axes…');
      const payload = { scene_id: sceneId, profile: 'web' };
      if (turnId) payload.turn_id = turnId;
      const report = await api('quality_score', payload);
      renderQualityReport(report);
      banner(`Quality score: ${report.verdict} (${Number(report.score).toFixed(3)}, coverage ${Math.round(report.coverage * 100)}%).`);
      const full = await api('scene_manage', { action: 'get', scene_id: sceneId });
      populateSceneForm(full.scene);
      await refresh();
    } catch (error) {
      banner(error.message, true);
    }
  });
}

function renderPackStore() {
  const box = $('pack-store-list');
  if (!box) return;
  box.replaceChildren();
  const packs = packCatalog.packs || [];
  if (!packs.length) {
    const empty = document.createElement('div');
    empty.className = 'muted-empty';
    empty.textContent = 'No packs discovered in catalog.';
    box.append(empty);
    return;
  }
  for (const p of packs) {
    const card = document.createElement('article');
    card.className = 'pack-card';

    const hdr = document.createElement('div');
    hdr.className = 'row row-between';
    const name = document.createElement('strong');
    name.textContent = p.name;
    const statusPill = document.createElement('span');
    statusPill.className = 'pill';
    statusPill.textContent = p.installed ? 'Installed' : (p.legacy_runtime_ready ? 'Runtime Ready' : `Tier ${p.recommended_tier}`);
    statusPill.dataset.tone = p.installed || p.legacy_runtime_ready ? 'ok' : '';
    hdr.append(name, statusPill);

    const licRow = document.createElement('div');
    licRow.className = 'row';
    const licPill = document.createElement('span');
    licPill.className = 'pill';
    licPill.textContent = p.license_badge || p.license;
    licPill.dataset.tone = outputUseTone(p.output_use);
    const sizePill = document.createElement('span');
    sizePill.className = 'pill num';
    sizePill.textContent = `${p.size_mb} MB · ${p.group}`;
    licRow.append(licPill, sizePill);

    const desc = document.createElement('div');
    desc.className = 'engine-meta';
    desc.textContent = p.summary || '';

    const actions = document.createElement('div');
    actions.className = 'row';
    const checkBtn = document.createElement('button');
    checkBtn.type = 'button';
    checkBtn.className = 'btn btn-sm';
    checkBtn.textContent = 'Verify Status';
    checkBtn.addEventListener('click', async () => {
      try {
        const st = await api('pack_manage', { action: 'status', pack_id: p.pack_id, verify_hashes: true });
        banner(`Pack ${p.pack_id}: ${st.status} (${st.license_badge})`);
      } catch (error) {
        banner(error.message, true);
      }
    });
    actions.append(checkBtn);

    if (p.installed) {
      const rmBtn = document.createElement('button');
      rmBtn.type = 'button';
      rmBtn.className = 'btn btn-sm btn-danger';
      rmBtn.textContent = 'Remove Pack';
      rmBtn.addEventListener('click', async () => {
        await runBusy(async () => {
          try {
            await api('pack_manage', { action: 'remove', pack_id: p.pack_id });
            banner(`Removed pack ${p.pack_id}.`);
            await refresh();
          } catch (error) {
            banner(error.message, true);
          }
        });
      });
      actions.append(rmBtn);
    }

    card.append(hdr, licRow, desc, actions);
    box.append(card);
  }
}

// ---------------------------------------------------------------------------
// Legacy Audio Inspect, Batch Plan, Engines & Sessions Renderers
// ---------------------------------------------------------------------------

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
  const toSceneBtn = $('btn-bp-to-scene');
  if (toSceneBtn) toSceneBtn.hidden = !plan;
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
    d.textContent = 'No legacy sessions yet.';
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

// ---------------------------------------------------------------------------
// Event Wiring
// ---------------------------------------------------------------------------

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

for (const id of SPEAKER_FIELD_IDS) {
  const field = $(id);
  if (!field) continue;
  field.addEventListener('input', () => { speakerDirty = true; });
  field.addEventListener('change', () => { speakerDirty = true; });
}

for (const id of SCENE_FIELD_IDS) {
  const field = $(id);
  if (!field) continue;
  field.addEventListener('input', () => { sceneDirty = true; });
  field.addEventListener('change', () => { sceneDirty = true; });
}

$('btn-speaker-new')?.addEventListener('click', () => {
  populateSpeakerForm(null);
  renderSpeakers();
});

$('btn-spk-save')?.addEventListener('click', async () => {
  await runBusy(async () => {
    try {
      const portraitVal = $('spk-portrait').value.trim();
      const voiceIdVal = $('spk-voice-id').value.trim();
      const isSampleRef = voiceIdVal.startsWith('sha256:') || voiceIdVal.startsWith('rmm:');
      const payload = {
        action: selectedSpeaker ? 'update' : 'create',
        name: $('spk-name').value.trim(),
        bbox_shift: Number($('spk-bbox').value) || 0,
        consent_recorded: $('spk-consent').checked,
        consent_note: $('spk-consent-note').value.trim(),
        portrait_ref: portraitVal.startsWith('rmm:') ? '' : portraitVal,
        portrait_bus_ref: portraitVal.startsWith('rmm:') ? portraitVal : '',
        voice_profile: {
          engine: $('spk-voice-engine').value,
          voice_id: isSampleRef ? '' : voiceIdVal,
          sample_ref: isSampleRef ? voiceIdVal : '',
        },
      };
      if (selectedSpeaker) {
        payload.speaker_id = selectedSpeaker.speaker_id;
        payload.expected_revision = selectedSpeaker.revision;
      }
      const res = await api('speaker_manage', payload);
      populateSpeakerForm(res.speaker);
      banner(`Saved speaker "${res.speaker.name}" (rev ${res.revision}).`);
      await refresh();
    } catch (error) {
      banner(error.message, true);
    }
  });
});

$('btn-spk-delete')?.addEventListener('click', async () => {
  if (!selectedSpeaker) return;
  await runBusy(async () => {
    try {
      await api('speaker_manage', { action: 'delete', speaker_id: selectedSpeaker.speaker_id });
      banner(`Deleted speaker "${selectedSpeaker.name}".`);
      populateSpeakerForm(null);
      await refresh();
    } catch (error) {
      banner(error.message, true);
    }
  });
});

$('btn-scene-new')?.addEventListener('click', () => {
  populateSceneForm(null);
  renderQualityReport(null);
  renderSceneList();
});

$('btn-scn-save')?.addEventListener('click', async () => {
  await runBusy(async () => {
    try {
      const [wStr, hStr] = ($('scn-res').value || '1280x720').split('x');
      const [numStr, denStr] = ($('scn-fps').value || '25/1').split('/');
      const payload = {
        action: selectedScene ? 'update' : 'create',
        name: $('scn-name').value.trim() || 'Talking Scene',
        layout: $('scn-layout').value,
        engine: $('scn-engine').value,
        width: Number(wStr) || 1280,
        height: Number(hStr) || 720,
        fps_num: Number(numStr) || 25,
        fps_den: Number(denStr) || 1,
      };
      if (selectedScene) {
        payload.scene_id = selectedScene.scene_id;
        payload.expected_revision = selectedScene.revision;
      }
      const res = await api('scene_manage', payload);
      populateSceneForm(res.scene);
      banner(`Saved scene "${res.scene.name}" (rev ${res.revision}).`);
      await refresh();
    } catch (error) {
      banner(error.message, true);
    }
  });
});

$('btn-trn-guide')?.addEventListener('click', async () => {
  const text = $('trn-text').value.trim();
  if (!text) {
    banner('Enter dialogue text for the turn before synthesizing a guide WAV.', true);
    return;
  }
  await runBusy(async () => {
    try {
      const dur = Number($('trn-dur').value);
      const clampedDur = Number.isFinite(dur) && dur >= 0.5 ? Math.min(120, dur) : undefined;
      const res = await api('voice_generate', {
        mode: 'synth_guide',
        text,
        speaker_id: $('trn-speaker').value || undefined,
        duration_s: clampedDur,
      });
      $('trn-audio').value = res.audio_ref;
      $('trn-dur').value = String(res.duration_s);
      banner(`Synthesized guide WAV ${res.audio_ref.slice(0, 18)}… (${res.duration_s}s).`);
    } catch (error) {
      banner(error.message, true);
    }
  });
});

$('btn-trn-add')?.addEventListener('click', async () => {
  if (!selectedScene) {
    banner('Save or select a scene before adding turns.', true);
    return;
  }
  await runBusy(async () => {
    try {
      const res = await api('scene_manage', {
        action: 'add_turn',
        scene_id: selectedScene.scene_id,
        expected_revision: selectedScene.revision,
        speaker_id: $('trn-speaker').value,
        text: $('trn-text').value.trim(),
        audio_ref: $('trn-audio').value.trim(),
        layout_override: $('trn-layout').value,
        duration_s: Number($('trn-dur').value) || 2.0,
      });
      populateSceneForm(res.scene);
      $('trn-text').value = '';
      $('trn-audio').value = '';
      banner(`Added turn (${res.scene.turn_count} total).`);
      await refresh();
    } catch (error) {
      banner(error.message, true);
    }
  });
});

$('btn-scn-plan')?.addEventListener('click', async () => {
  if (!selectedScene) {
    banner('Select a scene first.', true);
    return;
  }
  try {
    const plan = await api('scene_render', {
      scene_id: selectedScene.scene_id,
      mode: 'plan',
      engine: $('scn-engine').value,
      layout: $('scn-layout').value,
    });
    const box = $('scn-render-summary');
    box.replaceChildren(
      makeMetricCard('Turns', String(plan.turn_count)),
      makeMetricCard('Cache Hits', String(plan.cache_hits)),
      makeMetricCard('To Render', String(plan.cache_misses)),
      makeMetricCard('Job Cards', String((plan.job_cards || []).length)),
    );
    box.hidden = false;
    banner(`Render plan: ${plan.cache_hits} cached, ${plan.cache_misses} uncached, ${(plan.job_cards || []).length} job card(s).`);
  } catch (error) {
    banner(error.message, true);
  }
});

$('btn-scn-render')?.addEventListener('click', async () => {
  if (!selectedScene) {
    banner('Select a scene first.', true);
    return;
  }
  const btn = $('btn-scn-render');
  if (btn) btn.disabled = true;
  await runBusy(async () => {
    try {
      banner(`Rendering multi-speaker scene "${selectedScene.name}"…`);
      const res = await api('scene_render', {
        scene_id: selectedScene.scene_id,
        mode: 'render',
        engine: $('scn-engine').value,
        layout: $('scn-layout').value,
      });
      const box = $('scn-render-summary');
      box.replaceChildren(
        makeMetricCard('Duration', `${Number(res.duration_s).toFixed(2)}s`),
        makeMetricCard('Cache Hits', `${res.cache_hits}/${res.turn_count}`),
        makeMetricCard('Encoder', res.encoder),
        makeMetricCard('Markers', `${res.word_marker_count}w / ${res.turn_marker_count}t`),
      );
      box.hidden = false;
      banner(`Scene rendered (${res.relative_path}, ${res.cache_hits} cache hit(s), ${res.cache_misses} rendered).`);
      const full = await api('scene_manage', { action: 'get', scene_id: selectedScene.scene_id });
      populateSceneForm(full.scene);
      await refresh();
    } catch (error) {
      banner(error.message, true);
    } finally {
      if (btn) btn.disabled = false;
    }
  });
});

$('btn-scn-score')?.addEventListener('click', async () => {
  if (!selectedScene) {
    banner('Select a rendered scene first.', true);
    return;
  }
  await handleQualityScore(selectedScene.scene_id);
});

$('btn-send-video')?.addEventListener('click', async () => {
  if (!selectedScene) {
    banner('Select and render a scene before sending to Video Studio.', true);
    return;
  }
  await runBusy(async () => {
    try {
      const res = await api('send_to_video', { scene_id: selectedScene.scene_id });
      banner(`Published to Media Bus: ${res.bus_ref} (${res.clip_count} clips, ${res.voice_count} voices, ${res.marker_count} markers, OTIO ready, ${res.output_use}).`);
      const full = await api('scene_manage', { action: 'get', scene_id: selectedScene.scene_id });
      populateSceneForm(full.scene);
      await refresh();
    } catch (error) {
      banner(error.message, true);
    }
  });
});

$('btn-bp-to-scene')?.addEventListener('click', async () => {
  if (!activeBatchPlan?.id) return;
  await runBusy(async () => {
    try {
      const res = await api('scene_manage', {
        action: 'from_batch_plan',
        plan_id: activeBatchPlan.id,
        layout: 'split',
      });
      populateSceneForm(res.scene);
      banner(`Converted batch plan to multi-speaker scene "${res.scene.name}" (${res.scene.turn_count} turns).`);
      await refresh();
      $('multi-studio-panel')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    } catch (error) {
      banner(error.message, true);
    }
  });
});

$('btn-conflict-reload')?.addEventListener('click', () => reloadSelectedSession());
$('btn-conflict-dismiss')?.addEventListener('click', () => clearConflictBanner());

$('btn-refresh').addEventListener('click', () => refresh().catch((e) => banner(e.message, true)));
$('btn-scenes')?.addEventListener('click', () => {
  $('multi-studio-panel')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
});
$('btn-prep')?.addEventListener('click', () => {
  $('studio-prep-panel')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
});
$('btn-engines').addEventListener('click', () => {
  $('engines-panel').scrollIntoView({ behavior: 'smooth', block: 'start' });
});
$('btn-engines-refresh').addEventListener('click', () => refreshInstallStatusOnly());
$('btn-packs')?.addEventListener('click', () => { $('drawer-packs').hidden = false; });
$('close-packs')?.addEventListener('click', () => { $('drawer-packs').hidden = true; });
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
      region: $('s-region').value,
      strength: $('s-strength').valueAsNumber,
      eye_retargeting: $('s-eye').checked,
      lip_retargeting: $('s-lip').checked,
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
  if (liveSyncInFlight || isBusy() || isFocusInEditor()) {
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
    if (selectedScene?.scene_id) {
      const updatedScene = sceneList.find((s) => s.scene_id === selectedScene.scene_id);
      if (!updatedScene) {
        populateSceneForm(null);
      } else if (updatedScene.revision !== selectedScene.revision) {
        if (sceneDirty) {
          banner(`Scene "${updatedScene.name}" updated remotely to rev ${updatedScene.revision}; unsaved local scene edits preserved.`);
        } else {
          const fresh = await api('scene_manage', { action: 'get', scene_id: updatedScene.scene_id });
          if (!sceneDirty) populateSceneForm(fresh.scene);
        }
      }
    }
    if (selectedSpeaker?.speaker_id) {
      const updatedSpk = speakers.find((s) => s.speaker_id === selectedSpeaker.speaker_id);
      if (!updatedSpk) {
        populateSpeakerForm(null);
      } else if (updatedSpk.revision !== selectedSpeaker.revision && !speakerDirty) {
        populateSpeakerForm(updatedSpk);
      }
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
    if (pendingLiveSync && !isBusy() && !isFocusInEditor()) {
      scheduleLiveSync();
    }
  }
}

function scheduleLiveSync() {
  if (isBusy() || liveSyncInFlight || isFocusInEditor()) {
    pendingLiveSync = true;
    return;
  }
  queueMicrotask(() => {
    if (!isBusy() && !liveSyncInFlight && !isFocusInEditor()) {
      performLiveSync();
    } else {
      pendingLiveSync = true;
    }
  });
}

window.addEventListener('blur', () => {
  if (pendingLiveSync && !isBusy() && !liveSyncInFlight) {
    setTimeout(() => {
      if (pendingLiveSync && !isBusy() && !liveSyncInFlight && !isFocusInEditor()) {
        performLiveSync();
      }
    }, 0);
  }
});

document.addEventListener('focusout', () => {
  if (pendingLiveSync && !isBusy() && !liveSyncInFlight) {
    setTimeout(() => {
      if (pendingLiveSync && !isBusy() && !liveSyncInFlight && !isFocusInEditor()) {
        performLiveSync();
      }
    }, 0);
  }
});

window.addEventListener('beforeunload', () => stopInstallPolling());

host = connect(APP_ID, {
  onInit: () => refresh().catch((e) => banner(e.message, true)),
  onState: () => scheduleLiveSync(),
});
