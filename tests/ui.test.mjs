import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const MANIFEST_PATH = path.join(ROOT, 'rocko-app.json');
const UI_DIR = path.join(ROOT, 'ui');
const INDEX_HTML = path.join(UI_DIR, 'index.html');
const APP_JS = path.join(UI_DIR, 'app.js');

test('rocko-app.json manifest size <= 64 KiB, version 0.1.8, and genuine requirements intact', () => {
  const raw = fs.readFileSync(MANIFEST_PATH);
  assert.ok(raw.length <= 65536, `rocko-app.json exceeds 64 KiB (${raw.length} bytes)`);
  const manifest = JSON.parse(raw.toString('utf8'));
  assert.equal(manifest.app_id, 'rocko-torrent');
  assert.equal(manifest.version, '0.1.8');
  assert.deepEqual(manifest.python.requirements, ['libtorrent==2.1.3', 'websockets==15.0.1']);
  assert.ok(Array.isArray(manifest.tools) && manifest.tools.length === 15);
});

test('ui/index.html enforces strict CSP with zero inline scripts/styles/handlers or CDN URLs', () => {
  const html = fs.readFileSync(INDEX_HTML, 'utf8');
  const cspMatch = html.match(/<meta\s+http-equiv="Content-Security-Policy"\s+content="([^"]+)"/i);
  assert.ok(cspMatch, 'Missing Content-Security-Policy meta tag');
  const csp = cspMatch[1];
  for (const directive of [
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self'",
    "connect-src 'none'",
    "object-src 'none'",
  ]) {
    assert.ok(csp.includes(directive), `CSP missing directive: ${directive}`);
  }
  assert.doesNotMatch(html, /<script(?![^>]*\bsrc=)[^>]*>/i, 'Inline <script> prohibited');
  assert.doesNotMatch(html, /<style\b/i, 'Inline <style> prohibited');
  assert.doesNotMatch(html, /\sstyle\s*=/i, 'Inline style= attribute prohibited');
  assert.doesNotMatch(html, /\son[a-z]+\s*=/i, 'Inline on*= HTML event handler prohibited');
  assert.doesNotMatch(html, /<(?:script|link|img)[^>]+(?:src|href)\s*=\s*["']https?:\/\//i, 'External CDN URL prohibited');

  for (const file of fs.readdirSync(UI_DIR).filter((f) => f.endsWith('.js'))) {
    const src = fs.readFileSync(path.join(UI_DIR, file), 'utf8');
    assert.doesNotMatch(src, /\b(?:innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b/, `Unsafe DOM API in ${file}`);
    assert.doesNotMatch(src, /\b(?:eval\s*\(|new\s+Function\s*\()/, `Dynamic code execution in ${file}`);
  }
});

test('all ui/*.js files pass node --check syntax validation', () => {
  const jsFiles = fs.readdirSync(UI_DIR).filter((f) => f.endsWith('.js'));
  assert.ok(jsFiles.length >= 2);
  for (const file of jsFiles) {
    execFileSync(process.execPath, ['--check', path.join(UI_DIR, file)], { stdio: 'pipe' });
  }
});

function createAppHarness(invokeImpl) {
  let raw = fs.readFileSync(APP_JS, 'utf8');
  raw = raw.replace(/^import[\s\S]*?from '\.\/bridge\.js';/m, '');

  const listeners = { document: {}, window: {} };
  const byId = new Map();
  let activeElement = null;
  let capturedHandlers = null;

  function makeEl(id = '', tagName = 'DIV') {
    const node = {
      id,
      tagName: tagName.toUpperCase(),
      children: [],
      dataset: {},
      className: '',
      textContent: '',
      value: '',
      checked: false,
      disabled: false,
      hidden: false,
      classList: {
        add() {},
        remove() {},
        toggle() {},
      },
      appendChild(c) {
        if (c && typeof c === 'object') c.parentNode = node;
        node.children.push(c);
        return c;
      },
      replaceChildren(...items) {
        node.children = [];
        for (const item of items) {
          if (item !== null && item !== undefined && item !== false) node.appendChild(item);
        }
      },
      contains(target) {
        if (target === node) return true;
        return node.children.some((c) => c && typeof c.contains === 'function' && c.contains(target));
      },
      setAttribute(k, v) {
        node[k] = v;
      },
      addEventListener() {},
      remove() {},
      focus() {
        activeElement = node;
      },
      closest() {
        return null;
      },
    };
    return node;
  }

  const document = {
    get activeElement() {
      return activeElement;
    },
    getElementById(id) {
      if (!byId.has(id)) {
        const tag = id.startsWith('set-') || id.startsWith('search-') || id.startsWith('add-') || id.startsWith('feed-')
          ? 'INPUT'
          : 'DIV';
        byId.set(id, makeEl(id, tag));
      }
      return byId.get(id);
    },
    createElement(tag) {
      return makeEl('', tag);
    },
    createTextNode(text) {
      return String(text);
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    addEventListener(type, fn) {
      (listeners.document[type] ||= []).push(fn);
    },
  };

  const windowObj = {
    addEventListener(type, fn) {
      (listeners.window[type] ||= []).push(fn);
    },
  };

  const fakeHost = {
    invoke: invokeImpl,
    requestState() {},
  };

  const timers = [];
  const ctx = vm.createContext({
    document,
    window: windowObj,
    setTimeout(fn) {
      timers.push(fn);
      return timers.length;
    },
    clearTimeout() {},
    setInterval() {
      return 0;
    },
    clearInterval() {},
    connect(_appId, handlers) {
      capturedHandlers = handlers;
      return fakeHost;
    },
    unwrapResponse: (x) => x,
    MAX_BRIDGE_BYTES: 256 * 1024,
    BridgeError: class BridgeError extends Error {},
  });

  vm.runInContext(raw, ctx);
  return {
    ctx,
    byId,
    document,
    handlers: capturedHandlers,
    setActiveElement(node) {
      activeElement = node;
    },
    emitDocument(type) {
      for (const fn of listeners.document[type] || []) fn();
    },
    emitWindow(type) {
      for (const fn of listeners.window[type] || []) fn();
    },
    flushTimers() {
      while (timers.length) {
        const fn = timers.shift();
        fn();
      }
    },
  };
}

test('onState live sync refreshes cleanly, never writes back, queues pendingSync, and preserves unsaved settings', async () => {
  const calls = [];
  let queueRevision = 1;
  let releasePendingQueue = null;
  let serverSettings = {
    default_seeding_policy: 'download_only',
    default_target_ratio: 1.0,
    default_max_seed_minutes: 0,
    max_download_kbps: 0,
    max_upload_kbps: 0,
    max_active_downloads: 3,
    default_model_preset: 'torrents',
    cache_ttl_seconds: 3600,
    enable_dht: true,
    custom_media_dir: '',
    custom_files_dir: '',
  };
  let settingsRev = 1;

  const h = createAppHarness(async (tool, args) => {
    calls.push({ tool, args });
    if (tool === 'runtime_status') {
      return { ok: true, ready: true, libtorrent_available: true, websockets_available: true, missing: [], steps: [] };
    }
    if (tool === 'torrent_list') {
      if (releasePendingQueue === 'HOLD') {
        await new Promise((resolve) => {
          releasePendingQueue = resolve;
        });
      }
      return {
        ok: true,
        total: 1,
        active_downloads: 1,
        active_seeds: 0,
        engine_ready: true,
        revision: queueRevision,
        torrents: [{ torrent_id: 'tor-1', name: 'Model', status: 'downloading', revision: queueRevision }],
      };
    }
    if (tool === 'settings_get') {
      return { ok: true, revision: settingsRev, settings: { ...serverSettings } };
    }
    if (tool === 'feed_list') {
      return { ok: true, revision: 0, feeds: [] };
    }
    throw new Error(`Unexpected write/tool call during read-only sync: ${tool}`);
  });

  // 1. Initial host.init hydrates state
  await h.handlers.onInit();
  const afterInitCalls = calls.length;

  // 2. host.state.changed refreshes queue with ZERO write-back tool calls
  queueRevision = 2;
  await h.handlers.onState({ type: 'host.state.changed' });
  const syncTools = calls.slice(afterInitCalls).map((c) => c.tool);
  assert.deepEqual(syncTools, ['torrent_list']);
  assert.equal(vm.runInContext('state.queue.revision', h.ctx), 2);

  // 3. Missed refresh while sync is in flight queues pendingSync and flushes in finally
  releasePendingQueue = 'HOLD';
  queueRevision = 3;
  const firstSync = h.handlers.onState({ type: 'host.state.changed' });
  await Promise.resolve();
  queueRevision = 4;
  await h.handlers.onState({ type: 'host.state.changed' });
  assert.equal(vm.runInContext('pendingSync', h.ctx), true);
  releasePendingQueue();
  await firstSync;
  await new Promise((r) => setImmediate(r));
  assert.equal(vm.runInContext('state.queue.revision', h.ctx), 4);
  assert.equal(vm.runInContext('pendingSync', h.ctx), false);

  // 4. Pointer interaction defers refresh and flushes on pointerup
  h.emitDocument('pointerdown');
  queueRevision = 5;
  await h.handlers.onState({ type: 'host.state.changed' });
  assert.equal(vm.runInContext('pendingSync', h.ctx), true);
  assert.equal(vm.runInContext('state.queue.revision', h.ctx), 4);
  h.emitWindow('pointerup');
  await new Promise((r) => setImmediate(r));
  assert.equal(vm.runInContext('state.queue.revision', h.ctx), 5);
  assert.equal(vm.runInContext('pendingSync', h.ctx), false);

  // 5. Inline queue input focus defers refresh and flushes on focusout
  const queueList = h.document.getElementById('queue-list');
  const inlineInput = h.document.createElement('input');
  queueList.appendChild(inlineInput);
  h.setActiveElement(inlineInput);
  queueRevision = 6;
  await h.handlers.onState({ type: 'host.state.changed' });
  assert.equal(vm.runInContext('pendingSync', h.ctx), true);
  assert.equal(vm.runInContext('state.queue.revision', h.ctx), 5);
  h.setActiveElement(null);
  h.emitDocument('focusout');
  h.flushTimers();
  await new Promise((r) => setImmediate(r));
  assert.equal(vm.runInContext('state.queue.revision', h.ctx), 6);

  // 6. Unsaved settings edits are preserved during onState and never get stuck dirty
  vm.runInContext("state.activeTab = 'settings';", h.ctx);
  const dlCapInput = h.document.getElementById('set-dl-cap');
  dlCapInput.value = '2048'; // user typing unsaved edit
  serverSettings = { ...serverSettings, max_download_kbps: 512 };
  settingsRev = 2;
  await h.handlers.onState({ type: 'host.state.changed' });
  assert.equal(dlCapInput.value, '2048', 'Unsaved settings input was overwritten!');

  // Reverting input back to saved value clears dirtiness automatically (never stuck!)
  dlCapInput.value = '0';
  await h.handlers.onState({ type: 'host.state.changed' });
  assert.equal(dlCapInput.value, '512', 'Settings did not resume syncing after dirtiness cleared');
  assert.equal(vm.runInContext('state.settingsRevision', h.ctx), 2);
});
