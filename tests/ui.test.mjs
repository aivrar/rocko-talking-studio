import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const APP_ROOT = path.resolve(__dirname, '..');
const MANIFEST_PATH = path.join(APP_ROOT, 'rocko-app.json');
const HTML_PATH = path.join(APP_ROOT, 'ui', 'index.html');
const APP_JS_PATH = path.join(APP_ROOT, 'ui', 'app.js');
const BRIDGE_JS_PATH = path.join(APP_ROOT, 'ui', 'bridge.js');

test('rocko-app.json meets schema, size, version, and dependency caps', () => {
  const stat = fs.statSync(MANIFEST_PATH);
  assert.ok(stat.size <= 60_000, `rocko-app.json exceeds 60 KB cap: ${stat.size}`);

  const manifest = JSON.parse(fs.readFileSync(MANIFEST_PATH, 'utf8'));
  assert.equal(manifest.app_id, 'rocko-talking-studio');
  assert.equal(manifest.version, '1.0.0');
  assert.deepEqual(manifest.python.requirements, []);
  assert.equal(manifest.resources.gpu, false);
  assert.equal(manifest.ui.entrypoint, 'ui/index.html');
  assert.equal(manifest.tools.length, 22);

  const names = new Set(manifest.tools.map((t) => t.name));
  for (const required of [
    'session_list', 'session_get', 'session_save', 'preflight',
    'lipsync_render', 'render_list', 'runtime_status', 'portrait_animate',
    'runtime_install', 'runtime_install_status', 'runtime_remove',
    'audio_inspect', 'batch_plan',
    'speaker_manage', 'scene_manage', 'voice_generate', 'scene_render',
    'quality_score', 'send_to_video', 'pack_list', 'pack_manage', 'media_bus',
  ]) {
    assert.ok(names.has(required), `Missing tool: ${required}`);
  }
});

test('ui/index.html enforces strict CSP with zero inline handlers, styles, or CDN URLs', () => {
  const html = fs.readFileSync(HTML_PATH, 'utf8');
  assert.match(html, /http-equiv=["']Content-Security-Policy["']/i);
  assert.match(html, /default-src\s+'none'/i);
  assert.match(html, /script-src\s+'self'/i);
  assert.match(html, /style-src\s+'self'/i);
  assert.match(html, /connect-src\s+'none'/i);
  assert.match(html, /base-uri\s+'none'/i);
  assert.match(html, /form-action\s+'none'/i);
  assert.match(html, /object-src\s+'none'/i);
  assert.match(html, /<span class="pill">v1\.0\.0<\/span>/);
  assert.match(html, /id="multi-studio-panel"/);
  assert.match(html, /id="drawer-packs"/);
  assert.match(html, /id="btn-send-video"/);
  assert.match(html, /id="scn-layout"/);
  assert.match(html, /id="spk-consent"/);

  // Zero inline <style> blocks or style="" attributes
  assert.doesNotMatch(html, /<style\b/i);
  assert.doesNotMatch(html, /\bstyle\s*=/i);

  // Zero inline on*= event handler attributes
  assert.doesNotMatch(html, /\son[a-z]+\s*=/i);

  // Only external module script src="app.js" (no inline script bodies)
  const scripts = [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)];
  assert.equal(scripts.length, 1);
  assert.match(scripts[0][1], /\bsrc=["']app\.js["']/i);
  assert.equal(scripts[0][2].trim(), '');

  // Zero remote CDN script/link/img URLs
  for (const attr of html.matchAll(/\b(?:src|href)=["']([^"']+)["']/gi)) {
    assert.doesNotMatch(attr[1], /^https?:\/\//i, `Remote resource blocked by CSP: ${attr[1]}`);
  }
});

test('ui/app.js and ui/bridge.js pass syntax check and security hygiene', () => {
  execFileSync(process.execPath, ['--check', APP_JS_PATH], { stdio: 'pipe' });
  execFileSync(process.execPath, ['--check', BRIDGE_JS_PATH], { stdio: 'pipe' });

  const appJs = fs.readFileSync(APP_JS_PATH, 'utf8');
  for (const banned of ['innerHTML', 'outerHTML', 'document.write', 'eval(', 'new Function', 'fetch(', 'XMLHttpRequest']) {
    assert.ok(!appJs.includes(banned), `Disallowed pattern found in ui/app.js: ${banned}`);
  }
});

test('ui/app.js wires coalesced read-only host live sync and dirty conflict guards', () => {
  const appJs = fs.readFileSync(APP_JS_PATH, 'utf8');
  for (const token of [
    'connect(APP_ID',
    'onInit:',
    'onState:',
    'pendingLiveSync',
    'liveSyncInFlight',
    'runBusy',
    'scheduleLiveSync',
    'performLiveSync',
    'formDirty',
    'showConflictBanner',
    'clearConflictBanner',
    'populateSessionForm',
    'reloadSelectedSession',
    'document.hasFocus',
    'isFocusInEditor',
    'send_to_video',
    'scene_render',
    'speaker_manage',
    'quality_score',
    'pack_list',
  ]) {
    assert.ok(appJs.includes(token), `Missing live-sync token in ui/app.js: ${token}`);
  }

  // Extract performLiveSync body and confirm it never calls mutating tools
  const start = appJs.indexOf('async function performLiveSync()');
  assert.ok(start >= 0);
  const end = appJs.indexOf('function scheduleLiveSync()', start);
  assert.ok(end > start);
  const body = appJs.slice(start, end);
  for (const mutator of [
    'session_save', 'lipsync_render', 'portrait_animate', 'runtime_install',
    'runtime_remove', 'batch_plan', 'scene_render', 'send_to_video', 'voice_generate', 'pack_manage',
  ]) {
    assert.ok(!body.includes(mutator), `performLiveSync must stay read-only, found: ${mutator}`);
  }
});

test('ui/bridge.js handles host.init, host.state.changed, and dispose cleanly', async () => {
  const { connect } = await import(pathToFileURL(BRIDGE_JS_PATH).href);
  const listeners = new Map();
  const posted = [];
  let initPayload = null;
  let stateUpdates = 0;

  const doc = {
    documentElement: { dataset: {}, clientWidth: 1024, clientHeight: 768 },
    body: { dataset: {} },
    getElementById: () => ({ textContent: '', hidden: true }),
  };
  const win = {
    document: doc,
    innerWidth: 1024,
    innerHeight: 768,
    parent: { postMessage: (msg) => posted.push(msg) },
    addEventListener: (type, fn) => listeners.set(type, fn),
    removeEventListener: (type) => listeners.delete(type),
  };

  const bridge = connect(
    'rocko-talking-studio',
    {
      onInit: (payload) => { initPayload = payload; },
      onState: () => { stateUpdates += 1; },
    },
    { win, readyIntervalMs: 60_000 },
  );

  assert.equal(posted.length, 1);
  assert.equal(posted[0].type, 'app.ready');

  const onMessage = listeners.get('message');
  assert.equal(typeof onMessage, 'function');

  onMessage({
    source: win.parent,
    data: {
      protocol: 'rocko-app-bridge',
      version: 1,
      type: 'host.init',
      app_id: 'rocko-talking-studio',
      session_nonce: 'nonce-1',
      theme: 'dark',
      density: 'normal',
      state_revision: 3,
      initial_state: {},
      tools: [],
    },
  });
  assert.equal(initPayload?.state_revision, 3);
  assert.equal(doc.body.dataset.mode, 'wide');

  onMessage({
    source: win.parent,
    data: {
      protocol: 'rocko-app-bridge',
      version: 1,
      type: 'host.state.changed',
      app_id: 'rocko-talking-studio',
      session_nonce: 'nonce-1',
      state_revision: 4,
      state: {},
    },
  });
  assert.equal(stateUpdates, 1);

  // Wrong nonce is ignored
  onMessage({
    source: win.parent,
    data: {
      protocol: 'rocko-app-bridge',
      version: 1,
      type: 'host.state.changed',
      app_id: 'rocko-talking-studio',
      session_nonce: 'wrong-nonce',
      state_revision: 5,
      state: {},
    },
  });
  assert.equal(stateUpdates, 1);

  bridge.dispose();
  assert.equal(listeners.size, 0);
});
