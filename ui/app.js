import {
  connect,
  unwrapResponse,
  MAX_BRIDGE_BYTES,
  BridgeError,
} from './bridge.js';

const APP_ID = 'rocko-torrent';
const QUEUE_PAGE_SIZE = 25;
const AUTO_REFRESH_MS = 3000;

const MODEL_PRESETS = new Set(['torrents', 'hub', 'lora', 'omni', 'tts']);

const CATEGORY_PRESETS = {
  model: [
    { value: 'torrents', label: 'Models / torrents (/var/lib/agent-rocko/models/torrents)' },
    { value: 'hub', label: 'Models / hub (/var/lib/agent-rocko/models/hub)' },
    { value: 'lora', label: 'Models / lora (/var/lib/agent-rocko/models/lora)' },
    { value: 'omni', label: 'Models / omni (/var/lib/agent-rocko/models/omni)' },
    { value: 'tts', label: 'Models / tts (/var/lib/agent-rocko/models/tts)' },
    { value: 'custom', label: 'Custom E: / /var/lib/agent-rocko path…' },
  ],
  dataset: [
    { value: '', label: 'Datasets (/var/lib/agent-rocko/models/hf_datasets)' },
    { value: 'custom', label: 'Custom E: / /var/lib/agent-rocko path…' },
  ],
  media: [
    { value: '', label: 'Default media folder (settings or downloads/media)' },
    { value: 'custom', label: 'Custom E: / /var/lib/agent-rocko path…' },
  ],
  files: [
    { value: '', label: 'Default files folder (settings or downloads/files)' },
    { value: 'custom', label: 'Custom E: / /var/lib/agent-rocko path…' },
  ],
};

const POLICY_LABELS = {
  download_only: 'Download Only',
  seed_until_ratio: 'Seed Until Ratio',
  seed_forever: 'Seed Forever',
};

const SOURCE_LABELS = {
  pirateface: 'PirateFace',
  nostrface: 'NostrFace',
  academictorrents: 'AcademicTorrents',
  archive: 'Internet Archive',
  custom_feeds: 'Custom Feeds',
};

const state = {
  activeTab: 'discover',
  connected: false,
  runtime: null,
  // Discover
  searchSources: new Set(['pirateface', 'nostrface', 'academictorrents', 'archive', 'custom_feeds']),
  searchResults: [],
  sourceStatus: null,
  piratefaceData: null,
  piratefaceQuantFilter: '',
  // Add Torrent / Magnet
  uploadedFile: null, // { name, size, base64 }
  preview: null,
  previewFiles: [], // [{ index, path, sizeBytes, sha256, checked }]
  previewFilter: '',
  categoryTouched: false,
  lastPreflight: null,
  // Queue & Seeding
  queue: {
    torrents: [],
    total: 0,
    active_downloads: 0,
    active_seeds: 0,
    engine_ready: false,
    revision: 0,
    status_filter: '',
    category_filter: '',
    offset: 0,
    limit: QUEUE_PAGE_SIZE,
    loading: false,
    pendingRefresh: false,
  },
  openPolicyEditorId: null,
  openRemoveConfirmId: null,
  ggufScanResults: {},
  bundleVerifyResults: {},
  // Settings & Indexers
  settings: null,
  settingsRevision: null,
  feeds: [],
  feedsRevision: null,
  editingFeedId: null,
  editingFeedRevision: null,
  confirmDeleteFeedId: null,
};

let host = null;
let autoRefreshTimer = null;
let syncInFlight = false;
let pendingSync = false;
let pointerActive = false;

const $ = (id) => document.getElementById(id);

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'className') {
      node.className = v;
    } else if (k === 'text') {
      node.textContent = String(v);
    } else if (k === 'dataset' && typeof v === 'object') {
      for (const [dk, dv] of Object.entries(v)) {
        if (dv !== undefined && dv !== null) node.dataset[dk] = String(dv);
      }
    } else if (k === 'style' && typeof v === 'object') {
      Object.assign(node.style, v);
    } else if (k.startsWith('on') && typeof v === 'function') {
      node.addEventListener(k.slice(2).toLowerCase(), v);
    } else if (k === 'checked' || k === 'disabled' || k === 'selected' || k === 'hidden') {
      node[k] = Boolean(v);
    } else if (v === true) {
      node.setAttribute(k, '');
    } else {
      node.setAttribute(k, String(v));
    }
  }
  const list = Array.isArray(children) ? children : [children];
  for (const child of list) {
    if (child === null || child === undefined || child === false) continue;
    if (typeof child === 'string' || typeof child === 'number') {
      node.appendChild(document.createTextNode(String(child)));
    } else {
      node.appendChild(child);
    }
  }
  return node;
}

function formatBytes(bytes) {
  if (bytes === null || bytes === undefined || Number.isNaN(Number(bytes))) return '—';
  const n = Number(bytes);
  if (n < 0) return '—';
  if (n === 0) return '0 B';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'];
  const idx = Math.min(Math.floor(Math.log(n) / Math.log(1024)), units.length - 1);
  const val = n / Math.pow(1024, idx);
  return `${val >= 100 || idx === 0 ? val.toFixed(0) : val >= 10 ? val.toFixed(1) : val.toFixed(2)} ${units[idx]}`;
}

function formatSpeed(bytesPerSec) {
  const n = Number(bytesPerSec || 0);
  if (!Number.isFinite(n) || n <= 0) return '0 B/s';
  return `${formatBytes(n)}/s`;
}

function normalizeProgressPct(t) {
  if (typeof t.progress_pct === 'number' && Number.isFinite(t.progress_pct)) {
    return Math.max(0, Math.min(100, t.progress_pct));
  }
  if (typeof t.progress_percent === 'number' && Number.isFinite(t.progress_percent)) {
    return Math.max(0, Math.min(100, t.progress_percent));
  }
  if (typeof t.progress === 'number' && Number.isFinite(t.progress)) {
    return Math.max(0, Math.min(100, t.progress));
  }
  if (t.total_size_bytes > 0 && t.downloaded_bytes >= 0) {
    return Math.max(0, Math.min(100, (t.downloaded_bytes / t.total_size_bytes) * 100));
  }
  return 0;
}

function formatRatio(r) {
  const n = Number(r);
  if (!Number.isFinite(n) || n < 0) return '0.00';
  return n.toFixed(2);
}

function shortHash(hash, len = 14) {
  if (!hash || typeof hash !== 'string') return '';
  return hash.length > len ? `${hash.slice(0, len)}…` : hash;
}

function showBanner(message, tone = 'info') {
  const bar = $('global-banner');
  const txt = $('global-banner-text');
  if (!message) {
    bar.hidden = true;
    txt.textContent = '';
    return;
  }
  bar.dataset.tone = tone;
  txt.textContent = message;
  bar.hidden = false;
}

function toast(message, tone = 'info', durationMs = 4200) {
  const region = $('toast-region');
  const item = el('div', { className: 'toast', dataset: { tone } }, [
    el('span', { text: message }),
    el('button', {
      type: 'button',
      className: 'btn btn-ghost btn-sm',
      'aria-label': 'Close notification',
      text: '×',
      onClick: () => item.remove(),
    }),
  ]);
  region.appendChild(item);
  setTimeout(() => {
    if (item.parentNode) item.remove();
  }, durationMs);
}

async function api(tool, args = {}, options = {}) {
  if (!host) {
    throw new BridgeError('Canvas bridge is not initialized.', 'bridge.not_ready');
  }
  const raw = await host.invoke(tool, args, options);
  return unwrapResponse(raw);
}

function isRevisionConflict(err) {
  return Boolean(
    err &&
      (err.isRevisionConflict ||
        err.code === 'apps.revision_conflict' ||
        /revision[._-]?conflict/i.test(String(err.code || '')) ||
        /revision conflict/i.test(String(err.message || '')))
  );
}

/* ============================================================================
 * TABS & NAVIGATION
 * ========================================================================== */

const TAB_ORDER = ['discover', 'add', 'queue', 'settings'];

function switchTab(tabName) {
  if (!TAB_ORDER.includes(tabName)) return;
  state.activeTab = tabName;
  for (const name of TAB_ORDER) {
    const btn = $(`tab-${name}`);
    const panel = $(`panel-${name}`);
    const active = name === tabName;
    if (btn) {
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
      btn.setAttribute('tabindex', active ? '0' : '-1');
    }
    if (panel) {
      panel.hidden = !active;
    }
  }
  if (tabName === 'queue' && state.connected) {
    refreshQueue({ silent: true });
  } else if (tabName === 'settings' && state.connected) {
    refreshSettings({ silent: true, preserveDirty: true });
    refreshFeeds({ silent: true });
  }
}

function setupTabs() {
  for (const name of TAB_ORDER) {
    const btn = $(`tab-${name}`);
    if (!btn) continue;
    btn.addEventListener('click', () => switchTab(name));
    btn.addEventListener('keydown', (e) => {
      const idx = TAB_ORDER.indexOf(name);
      if (e.key === 'ArrowRight') {
        e.preventDefault();
        const next = TAB_ORDER[(idx + 1) % TAB_ORDER.length];
        switchTab(next);
        $(`tab-${next}`)?.focus();
      } else if (e.key === 'ArrowLeft') {
        e.preventDefault();
        const prev = TAB_ORDER[(idx - 1 + TAB_ORDER.length) % TAB_ORDER.length];
        switchTab(prev);
        $(`tab-${prev}`)?.focus();
      }
    });
  }
}

/* ============================================================================
 * 1. RUNTIME STATUS
 * ========================================================================== */

async function refreshRuntime({ silent = false } = {}) {
  try {
    const rt = await api('runtime_status', {});
    state.runtime = rt;
    renderRuntimeHeader(rt);
    renderRuntimeDetails(rt);
    return rt;
  } catch (err) {
    renderRuntimeHeader(null, err.message);
    if (!silent) toast(`Runtime check failed: ${err.message}`, 'danger');
    return null;
  }
}

function renderRuntimeHeader(rt, errMsg = null) {
  const pill = $('header-engine-pill');
  const txt = $('header-engine-text');
  pill.className = 'pill';
  if (errMsg) {
    pill.classList.add('pill-danger');
    txt.textContent = 'Runtime error';
    return;
  }
  if (!rt) {
    txt.textContent = 'Connecting…';
    return;
  }
  if (rt.ready && rt.libtorrent_available) {
    pill.classList.add('pill-emerald');
    const ver = rt.libtorrent_version ? ` ${rt.libtorrent_version}` : '';
    txt.textContent = `Engine Ready (libtorrent${ver})`;
  } else if (rt.libtorrent_available) {
    pill.classList.add('pill-cobalt');
    txt.textContent = `libtorrent ${rt.libtorrent_version || 'ready'}`;
  } else {
    pill.classList.add('pill-amber');
    const missCount = Array.isArray(rt.missing) ? rt.missing.length : 1;
    txt.textContent = `Engine Degraded (${missCount} missing)`;
  }
}

function renderRuntimeDetails(rt) {
  const box = $('runtime-details');
  box.replaceChildren();
  if (!rt) {
    box.appendChild(el('span', { className: 'small muted', text: 'Runtime status unavailable.' }));
    return;
  }

  const topBadges = el('div', { className: 'row' }, [
    el('span', {
      className: `pill ${rt.ready ? 'pill-emerald' : 'pill-amber'}`,
      text: rt.ready ? 'Ready for live downloads' : 'Graceful mode (search, parse & queue active)',
    }),
    el('span', {
      className: `pill ${rt.libtorrent_available ? 'pill-emerald' : 'pill-amber'}`,
      text: rt.libtorrent_available
        ? `libtorrent ${rt.libtorrent_version || 'available'}`
        : 'libtorrent missing',
    }),
    el('span', {
      className: `pill ${rt.websockets_available ? 'pill-emerald' : 'pill-amber'}`,
      text: rt.websockets_available ? 'websockets available' : 'websockets optional/missing',
    }),
  ]);
  box.appendChild(topBadges);

  const kv = el('div', { className: 'kv-grid' }, [
    el('div', { className: 'kv-key', text: 'Python Version' }),
    el('div', { className: 'kv-val mono', text: rt.python_version || 'unknown' }),
    el('div', { className: 'kv-key', text: 'Models Directory' }),
    el('div', { className: 'kv-val mono', text: rt.models_dir || '—' }),
    el('div', { className: 'kv-key', text: 'Datasets Directory' }),
    el('div', { className: 'kv-val mono', text: rt.datasets_dir || '—' }),
    el('div', { className: 'kv-key', text: 'Media Directory' }),
    el('div', { className: 'kv-val mono', text: rt.media_dir || '—' }),
    el('div', { className: 'kv-key', text: 'Cache Directory' }),
    el('div', { className: 'kv-val mono', text: rt.cache_dir || '—' }),
  ]);
  box.appendChild(kv);

  if (Array.isArray(rt.missing) && rt.missing.length > 0) {
    const missList = el('div', { className: 'stack' }, [
      el('strong', { className: 'small', text: 'Missing Components' }),
      ...rt.missing.map((m) =>
        el('div', { className: 'issue-item warning', text: typeof m === 'string' ? m : JSON.stringify(m) })
      ),
    ]);
    box.appendChild(missList);
  }

  if (Array.isArray(rt.steps) && rt.steps.length > 0) {
    const stepsWrap = el('div', { className: 'stack' }, [
      el('strong', { className: 'small', text: 'Setup Steps' }),
      el(
        'ol',
        { className: 'small muted steps-list' },
        rt.steps.map((s) => el('li', { text: String(s) }))
      ),
    ]);
    box.appendChild(stepsWrap);
  }
}

/* ============================================================================
 * 2. DISCOVER & SEARCH + PIRATEFACE LOOKUP
 * ========================================================================== */

function getDefaultSeedingPolicy() {
  const s = state.settings || {};
  return s.default_seeding_policy || s.seeding_policy || 'download_only';
}

function getDefaultTargetRatio() {
  const s = state.settings || {};
  const val = Number(s.default_target_ratio ?? s.target_ratio ?? 1.5);
  return Number.isFinite(val) && val > 0 ? val : 1.5;
}

function getDefaultMaxSeedMinutes() {
  const s = state.settings || {};
  const val = Number(s.default_max_seed_minutes ?? s.max_seed_minutes ?? 0);
  return Number.isFinite(val) && val >= 0 ? val : 0;
}

async function runSearch(e) {
  if (e) e.preventDefault();
  const query = $('search-query').value.trim();
  if (!query) {
    toast('Enter a search query first.', 'warn');
    $('search-query').focus();
    return;
  }
  const sources = Array.from(state.searchSources);
  if (sources.length === 0) {
    toast('Enable at least one search source.', 'warn');
    return;
  }
  const limit = Number($('search-limit').value) || 20;
  const use_cache = Boolean($('search-use-cache').checked);

  const btn = $('btn-search-submit');
  btn.disabled = true;
  btn.textContent = 'Searching…';
  try {
    const res = await api('search_catalogs', { query, sources, limit, use_cache });
    state.searchResults = Array.isArray(res.results) ? res.results : [];
    state.sourceStatus = res.source_status || null;
    $('badge-discover').textContent = String(state.searchResults.length);
    renderSourceStatus(state.sourceStatus);
    renderSearchResults(state.searchResults, res.query || query);
  } catch (err) {
    toast(`Search failed: ${err.message}`, 'danger');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Search Catalogs';
  }
}

function renderSourceStatus(statusData) {
  const bar = $('source-status-bar');
  bar.replaceChildren();
  let entries = [];
  if (Array.isArray(statusData)) {
    entries = statusData.map((info) => [info?.source || 'source', info]);
  } else if (statusData && typeof statusData === 'object') {
    entries = Object.entries(statusData);
  }
  if (entries.length === 0) {
    bar.hidden = true;
    return;
  }
  bar.hidden = false;
  for (const [src, info] of entries) {
    const label = SOURCE_LABELS[src] || src;
    let tone = 'pill';
    let detail = '';
    if (typeof info === 'string') {
      detail = info;
      if (/ok|ready|cached/i.test(info)) tone = 'pill pill-emerald';
      else if (/err|fail/i.test(info)) tone = 'pill pill-danger';
      else tone = 'pill pill-amber';
    } else if (info && typeof info === 'object') {
      const ok = info.ok !== false && !info.error;
      tone = ok ? 'pill pill-emerald' : info.degraded ? 'pill pill-amber' : 'pill pill-danger';
      const parts = [];
      if (typeof info.count === 'number') parts.push(`${info.count} hits`);
      else if (typeof info.results === 'number') parts.push(`${info.results} hits`);
      if (info.cached) parts.push('cached');
      if (info.status && typeof info.status === 'string') parts.push(info.status);
      if (info.message && typeof info.message === 'string') parts.push(info.message);
      if (info.error) parts.push(String(info.error));
      detail = parts.join(' · ') || (ok ? 'ok' : 'unavailable');
    }
    bar.appendChild(
      el('span', { className: tone }, [
        el('span', { className: 'status-dot', 'aria-hidden': 'true' }),
        `${label}: ${detail}`,
      ])
    );
  }
}

function resolveResultSourceSpec(item) {
  const magnet = item.magnet || item.magnet_uri || '';
  const torrentUrl = item.torrent_url || item.torrent || '';
  const repoId = item.repo_id || item.repo || '';
  if (item.source === 'pirateface' && repoId) {
    return { source_type: 'pirateface', value: repoId };
  }
  if (magnet && magnet.startsWith('magnet:')) {
    return { source_type: 'magnet', value: magnet };
  }
  if (torrentUrl && /^https?:\/\//i.test(torrentUrl)) {
    return { source_type: 'torrent_url', value: torrentUrl };
  }
  if (repoId) {
    return { source_type: 'repo', value: repoId };
  }
  return null;
}

function inferCategoryFromResult(item) {
  const cat = String(item.category || item.suggested_category || '').toLowerCase();
  if (['model', 'dataset', 'media', 'files'].includes(cat)) return cat;
  if (item.source === 'pirateface' || item.source === 'nostrface') return 'model';
  if (item.source === 'academictorrents') return 'dataset';
  if (item.source === 'archive') return 'media';
  return 'files';
}

function renderSearchResults(results, queryText) {
  const box = $('search-results-container');
  box.replaceChildren();
  if (!results || results.length === 0) {
    box.appendChild(
      el('div', { className: 'empty-state' }, [
        el('strong', { text: `No catalog matches for "${queryText}"` }),
        el('span', {
          className: 'small',
          text: 'Try broadening your query, enabling additional sources, or pasting a direct magnet/.torrent in the Add Torrent / Magnet tab.',
        }),
      ])
    );
    return;
  }

  for (const item of results) {
    const sourceName = SOURCE_LABELS[item.source] || item.source || 'Catalog';
    const category = inferCategoryFromResult(item);
    const title = item.title || item.name || item.repo_id || item.identifier || 'Untitled Torrent';
    const sizeBytes = item.total_size_bytes ?? item.size_bytes ?? item.item_size ?? null;
    const seeders = item.seeders ?? item.seeds ?? null;
    const leechers = item.leechers ?? item.peers ?? null;
    const infohash = item.infohash || '';
    const quants = Array.isArray(item.quants) ? item.quants : [];
    const hasSha256 = Boolean(
      item.sha256_verified ||
        item.has_sha256 ||
        item.sha256 ||
        (Array.isArray(item.files) && item.files.some((f) => f && f.sha256))
    );
    const statusText = item.status || (typeof seeders === 'number' && seeders > 0 ? 'active' : '');

    const badges = [
      el('span', { className: 'pill pill-cobalt', text: sourceName }),
      el('span', { className: 'pill', text: category }),
    ];
    if (statusText) {
      badges.push(
        el('span', {
          className: `pill ${/active|healthy|ready|ok/i.test(statusText) ? 'pill-emerald' : ''}`,
          text: statusText,
        })
      );
    }
    if (hasSha256) {
      badges.push(el('span', { className: 'pill pill-emerald', text: 'SHA-256 Verified' }));
    }
    for (const q of quants.slice(0, 8)) {
      const qLabel = typeof q === 'string' ? q : q?.name || q?.quant || '';
      if (qLabel) badges.push(el('span', { className: 'pill', text: qLabel }));
    }
    if (quants.length > 8) {
      badges.push(el('span', { className: 'pill', text: `+${quants.length - 8} quants` }));
    }

    const metaParts = [];
    if (sizeBytes !== null) {
      metaParts.push(el('span', { className: 'meta-kv' }, ['Size: ', el('strong', { text: formatBytes(sizeBytes) })]));
    }
    if (seeders !== null) {
      metaParts.push(el('span', { className: 'meta-kv' }, ['Seeders: ', el('strong', { text: String(seeders) })]));
    }
    if (leechers !== null) {
      metaParts.push(el('span', { className: 'meta-kv' }, ['Leechers: ', el('strong', { text: String(leechers) })]));
    }
    if (typeof item.downloads === 'number') {
      metaParts.push(el('span', { className: 'meta-kv' }, ['Downloads: ', el('strong', { text: item.downloads.toLocaleString() })]));
    }
    if (infohash) {
      metaParts.push(el('span', { className: 'meta-kv mono', title: infohash, text: `IH: ${shortHash(infohash, 16)}` }));
    }

    const spec = resolveResultSourceSpec(item);
    const actions = [];

    const addBtn = el('button', {
      type: 'button',
      className: 'btn btn-emerald btn-sm',
      text: 'One-Click Add',
      disabled: !spec,
      onClick: () => quickAddItem(item, addBtn),
    });
    actions.push(addBtn);

    const cfgBtn = el('button', {
      type: 'button',
      className: 'btn btn-sm',
      text: 'Configure & Preview',
      disabled: !spec,
      onClick: () => sendToAddTab(spec, category, item.slug || ''),
    });
    actions.push(cfgBtn);

    const repoId = item.repo_id || item.repo || (item.source === 'pirateface' ? item.title : '');
    if (repoId && repoId.includes('/')) {
      actions.push(
        el('button', {
          type: 'button',
          className: 'btn btn-ghost btn-sm',
          text: 'Inspect SHA-256 / Quants',
          onClick: () => lookupPiratefaceRepo(repoId),
        })
      );
    }

    const summaryText = item.summary || item.description || '';
    const card = el('article', { className: 'result-card' }, [
      el('div', { className: 'row-between' }, [
        el('div', { className: 'item-title', text: title }),
        el('div', { className: 'row' }, actions),
      ]),
      el('div', { className: 'row' }, badges),
      summaryText ? el('div', { className: 'small muted', text: String(summaryText).slice(0, 260) }) : null,
      metaParts.length ? el('div', { className: 'meta-strip' }, metaParts) : null,
    ]);
    box.appendChild(card);
  }
}

async function quickAddItem(item, btnEl) {
  const spec = resolveResultSourceSpec(item);
  if (!spec) {
    toast('Result does not include a usable magnet, torrent URL, or repo ID.', 'warn');
    return;
  }
  const category = inferCategoryFromResult(item);
  const policy = getDefaultSeedingPolicy();
  const payload = {
    source_type: spec.source_type,
    value: spec.value,
    category,
    seeding_policy: policy,
    start_immediately: true,
  };
  if (policy === 'seed_until_ratio') {
    payload.target_ratio = getDefaultTargetRatio();
    const maxMin = getDefaultMaxSeedMinutes();
    if (maxMin > 0) payload.max_seed_minutes = maxMin;
  }

  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = 'Adding…';
  }
  try {
    const res = await api('torrent_add', payload);
    const engineMsg = res.engine_started ? 'Download started.' : 'Queued (engine standby).';
    toast(`Added "${res.name || item.title || spec.value}" → ${res.destination_dir || category}. ${engineMsg}`, 'success');
    await refreshQueue({ silent: true });
  } catch (err) {
    toast(`Failed to add torrent: ${err.message}`, 'danger');
  } finally {
    if (btnEl) {
      btnEl.disabled = false;
      btnEl.textContent = 'One-Click Add';
    }
  }
}

async function lookupPiratefaceRepo(repoArg) {
  const repo = (typeof repoArg === 'string' ? repoArg : $('pirateface-repo').value).trim();
  if (!repo) {
    toast('Enter an author/model repository ID (e.g. Qwen/Qwen2.5-7B-Instruct).', 'warn');
    $('pirateface-repo').focus();
    return;
  }
  $('pirateface-repo').value = repo;
  const btn = $('btn-pirateface-lookup');
  btn.disabled = true;
  btn.textContent = 'Looking up…';
  try {
    const res = await api('lookup_pirateface', { repo });
    state.piratefaceData = res;
    state.piratefaceQuantFilter = '';
    renderPiratefaceCard();
    toast(`Loaded PirateFace manifest for ${res.repo_id || repo}.`, 'success');
  } catch (err) {
    toast(`PirateFace lookup failed: ${err.message}`, 'danger');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Lookup Repo';
  }
}

function renderPiratefaceCard() {
  const card = $('pirateface-card');
  const pf = state.piratefaceData;
  if (!pf) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  $('pf-title').textContent = `PirateFace · ${pf.repo_id || 'Repository'}`;
  const cachedPill = $('pf-cached-pill');
  cachedPill.hidden = !pf.cached;

  const meta = $('pf-meta');
  meta.replaceChildren(
    pf.revision ? el('span', { className: 'meta-kv' }, ['Rev: ', el('strong', { className: 'mono', text: shortHash(pf.revision, 12) })]) : null,
    el('span', { className: 'meta-kv' }, ['Size: ', el('strong', { text: formatBytes(pf.total_size_bytes) })]),
    el('span', { className: 'meta-kv' }, ['Seeders: ', el('strong', { text: String(pf.seeders ?? 0) })]),
    el('span', { className: 'meta-kv' }, ['Leechers: ', el('strong', { text: String(pf.leechers ?? 0) })]),
    pf.infohash ? el('span', { className: 'meta-kv mono', title: pf.infohash, text: `Infohash: ${shortHash(pf.infohash, 20)}` }) : null
  );

  const quantsBox = $('pf-quants');
  quantsBox.replaceChildren();
  const quants = Array.isArray(pf.quants) ? pf.quants : [];
  if (quants.length > 0) {
    quantsBox.appendChild(el('span', { className: 'small muted', text: 'Quants:' }));
    quantsBox.appendChild(
      el('button', {
        type: 'button',
        className: 'chip',
        'aria-pressed': state.piratefaceQuantFilter === '' ? 'true' : 'false',
        text: 'All',
        onClick: () => {
          state.piratefaceQuantFilter = '';
          renderPiratefaceCard();
        },
      })
    );
    for (const q of quants) {
      const qName = typeof q === 'string' ? q : q?.name || q?.quant || '';
      if (!qName) continue;
      quantsBox.appendChild(
        el('button', {
          type: 'button',
          className: 'chip',
          'aria-pressed': state.piratefaceQuantFilter === qName ? 'true' : 'false',
          text: qName,
          onClick: () => {
            state.piratefaceQuantFilter = state.piratefaceQuantFilter === qName ? '' : qName;
            renderPiratefaceCard();
          },
        })
      );
    }
  }

  const filesBox = $('pf-files');
  filesBox.replaceChildren();
  const files = Array.isArray(pf.files) ? pf.files : [];
  const filterLower = state.piratefaceQuantFilter.toLowerCase();
  const shown = filterLower
    ? files.filter((f) => String(f?.path || f || '').toLowerCase().includes(filterLower))
    : files;

  if (shown.length === 0) {
    filesBox.appendChild(el('div', { className: 'file-row muted', text: 'No manifest files match the active filter.' }));
  } else {
    for (const f of shown) {
      const fPath = typeof f === 'string' ? f : f.path || f.name || '';
      const fSize = typeof f === 'object' ? (f.size_bytes ?? f.size ?? f.length ?? null) : null;
      const fSha = typeof f === 'object' ? f.sha256 || '' : '';
      filesBox.appendChild(
        el('div', { className: 'file-row' }, [
          el('div', { className: 'file-path mono', text: fPath }),
          el('div', { className: 'row' }, [
            fSha ? el('span', { className: 'pill pill-emerald mono', title: fSha, text: `sha256:${shortHash(fSha, 10)}` }) : null,
            fSize !== null ? el('span', { className: 'file-size', text: formatBytes(fSize) }) : null,
          ]),
        ])
      );
    }
  }
}

/* ============================================================================
 * 3. ADD TORRENT / MAGNET (STANDALONE)
 * ========================================================================== */

function detectSourceType(rawText) {
  if (state.uploadedFile) return 'torrent_base64';
  const v = (rawText || '').trim();
  if (!v) return null;
  if (/^magnet:\?/i.test(v)) return 'magnet';
  if (/^pirateface:\/\//i.test(v)) return 'pirateface';
  if (/^https?:\/\//i.test(v)) return 'torrent_url';
  if (/^[A-Za-z0-9._-]+\/[A-Za-z0-9._-]+$/.test(v)) return 'repo';
  return 'magnet';
}

function getEffectiveSource() {
  const manual = $('add-source-type').value;
  if (state.uploadedFile && (manual === 'auto' || manual === 'torrent_base64')) {
    return { source_type: 'torrent_base64', value: state.uploadedFile.base64 };
  }
  const textVal = $('add-source-input').value.trim();
  if (!textVal) return null;
  const sourceType = manual === 'auto' ? detectSourceType(textVal) : manual;
  return { source_type: sourceType, value: textVal };
}

function updateDetectedSourceBadge() {
  const pill = $('add-detected-pill');
  const eff = getEffectiveSource();
  pill.className = 'pill';
  if (!eff) {
    pill.textContent = 'Waiting for input';
    return;
  }
  const labels = {
    magnet: 'Detected: magnet URI',
    torrent_url: 'Detected: .torrent URL',
    pirateface: 'Detected: PirateFace URI',
    repo: 'Detected: author/model repo',
    torrent_base64: `File: ${state.uploadedFile?.name || '.torrent (base64)'}`,
  };
  pill.classList.add('pill-cobalt');
  pill.textContent = labels[eff.source_type] || eff.source_type;
}

function populateDestinationPresets(category, selectedPreset = null) {
  const sel = $('add-preset');
  const list = CATEGORY_PRESETS[category] || CATEGORY_PRESETS.files;
  sel.replaceChildren(
    ...list.map((p) => el('option', { value: p.value, text: p.label }))
  );
  if (selectedPreset && list.some((p) => p.value === selectedPreset)) {
    sel.value = selectedPreset;
  } else {
    sel.value = list[0].value;
  }
}

function getSelectedAddPolicy() {
  const checked = document.querySelector('input[name="add-seeding-policy"]:checked');
  return checked ? checked.value : 'download_only';
}

function setAddPolicyUI(policy) {
  const valid = ['download_only', 'seed_until_ratio', 'seed_forever'].includes(policy) ? policy : 'download_only';
  const radios = document.querySelectorAll('input[name="add-seeding-policy"]');
  for (const r of radios) {
    r.checked = r.value === valid;
    const label = r.closest('.policy-option');
    if (label) label.classList.toggle('selected', r.checked);
  }
  $('add-ratio-fields').hidden = valid !== 'seed_until_ratio';
}

function arrayBufferToBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  const chunkSize = 0x8000;
  let binary = '';
  for (let i = 0; i < bytes.length; i += chunkSize) {
    const sub = bytes.subarray(i, Math.min(i + chunkSize, bytes.length));
    binary += String.fromCharCode.apply(null, sub);
  }
  return btoa(binary);
}

function handleTorrentFileSelection(file) {
  if (!file) return;
  // Base64 expands by 4/3; reserve overhead for JSON envelope within 256 KiB bridge cap.
  const maxRawBytes = Math.floor((MAX_BRIDGE_BYTES - 4096) * 0.75);
  if (file.size > maxRawBytes) {
    toast(
      `".torrent" file is ${formatBytes(file.size)}, which exceeds the 256 KiB Canvas bridge limit (~${formatBytes(maxRawBytes)} raw). Use a magnet URI or HTTPS .torrent URL instead.`,
      'danger',
      6500
    );
    return;
  }
  const reader = new FileReader();
  reader.onload = () => {
    try {
      const base64 = arrayBufferToBase64(reader.result);
      state.uploadedFile = { name: file.name, size: file.size, base64 };
      $('loaded-file-pill').textContent = `${file.name} (${formatBytes(file.size)})`;
      $('loaded-file-bar').hidden = false;
      $('add-source-type').value = 'torrent_base64';
      updateDetectedSourceBadge();
      runParsePreview();
    } catch (err) {
      toast(`Failed to encode .torrent file: ${err.message}`, 'danger');
    }
  };
  reader.onerror = () => {
    toast('Failed to read selected .torrent file.', 'danger');
  };
  reader.readAsArrayBuffer(file);
}

function clearUploadedFile() {
  state.uploadedFile = null;
  $('add-file-input').value = '';
  $('loaded-file-bar').hidden = true;
  if ($('add-source-type').value === 'torrent_base64') {
    $('add-source-type').value = 'auto';
  }
  updateDetectedSourceBadge();
}

function sendToAddTab(spec, category = null, slug = '') {
  if (!spec) return;
  clearUploadedFile();
  $('add-source-input').value = spec.value;
  $('add-source-type').value = spec.source_type || 'auto';
  if (category && CATEGORY_PRESETS[category]) {
    $('add-category').value = category;
    populateDestinationPresets(category);
    state.categoryTouched = true;
  }
  if (slug) $('add-slug').value = slug;
  updateDetectedSourceBadge();
  switchTab('add');
  runParsePreview();
}

async function runParsePreview() {
  const eff = getEffectiveSource();
  if (!eff) {
    toast('Paste a magnet link, .torrent URL, repo ID, or drop a .torrent file first.', 'warn');
    return null;
  }
  const btn = $('btn-parse-preview');
  btn.disabled = true;
  btn.textContent = 'Parsing…';
  try {
    const res = await api('parse_torrent', {
      source_type: eff.source_type,
      value: eff.value,
    });
    state.preview = res;
    const rawFiles = Array.isArray(res.files) ? res.files : [];
    state.previewFiles = rawFiles.map((f, idx) => {
      if (typeof f === 'string') {
        return { index: idx, path: f, sizeBytes: null, sha256: '', checked: true };
      }
      return {
        index: f.index ?? idx,
        path: f.path || f.name || `file_${idx}`,
        sizeBytes: f.size_bytes ?? f.length ?? f.size ?? null,
        sha256: f.sha256 || '',
        checked: true,
      };
    });
    state.previewFilter = '';
    $('preview-file-filter').value = '';

    if (res.suggested_category && CATEGORY_PRESETS[res.suggested_category] && !state.categoryTouched) {
      $('add-category').value = res.suggested_category;
      populateDestinationPresets(res.suggested_category);
    }
    if (res.suggested_slug && !$('add-slug').value.trim()) {
      $('add-slug').value = res.suggested_slug;
    }

    renderPreview();
    toast(`Parsed "${res.name || 'torrent metadata'}" (${res.file_count ?? state.previewFiles.length} files).`, 'success');
    return res;
  } catch (err) {
    toast(`Preview failed: ${err.message}`, 'danger');
    return null;
  } finally {
    btn.disabled = false;
    btn.textContent = 'Preview Metadata & Files';
  }
}

function renderPreview() {
  const p = state.preview;
  const empty = $('preview-empty');
  const body = $('preview-body');
  const badge = $('preview-badge');
  if (!p) {
    empty.hidden = false;
    body.hidden = true;
    badge.className = 'pill';
    badge.textContent = 'No preview yet';
    return;
  }

  empty.hidden = true;
  body.hidden = false;
  badge.className = 'pill pill-emerald';
  badge.textContent = `${p.file_count ?? state.previewFiles.length} files · ${formatBytes(p.total_size_bytes)}`;

  $('preview-name').textContent = p.name || 'Unnamed Torrent';
  $('preview-v2-pill').hidden = !p.is_v2;

  const meta = $('preview-meta');
  meta.replaceChildren(...[
    p.infohash ? el('span', { className: 'meta-kv mono', title: p.infohash, text: `Infohash: ${shortHash(p.infohash, 20)}` }) : null,
    el('span', { className: 'meta-kv' }, ['Total: ', el('strong', { text: formatBytes(p.total_size_bytes) })]),
    p.suggested_category ? el('span', { className: 'meta-kv' }, ['Suggested: ', el('strong', { text: p.suggested_category })]) : null,
    Array.isArray(p.trackers) ? el('span', { className: 'meta-kv' }, ['Trackers: ', el('strong', { text: String(p.trackers.length) })]) : null,
    Array.isArray(p.web_seeds) && p.web_seeds.length > 0
      ? el('span', { className: 'meta-kv' }, ['Web Seeds: ', el('strong', { text: String(p.web_seeds.length) })])
      : null,
  ].filter(Boolean));

  renderPreviewFileList();

  const trackersWrap = $('preview-trackers-wrap');
  const trackers = Array.isArray(p.trackers) ? p.trackers : [];
  const webSeeds = Array.isArray(p.web_seeds) ? p.web_seeds : [];
  if (trackers.length > 0 || webSeeds.length > 0) {
    trackersWrap.hidden = false;
    const parts = [];
    if (trackers.length > 0) parts.push(`Trackers: ${trackers.slice(0, 3).join(', ')}${trackers.length > 3 ? ` (+${trackers.length - 3} more)` : ''}`);
    if (webSeeds.length > 0) parts.push(`Web seeds: ${webSeeds.slice(0, 2).join(', ')}${webSeeds.length > 2 ? ` (+${webSeeds.length - 2} more)` : ''}`);
    trackersWrap.textContent = parts.join(' · ');
  } else {
    trackersWrap.hidden = true;
  }
}

function renderPreviewFileList() {
  const listEl = $('preview-files-list');
  listEl.replaceChildren();

  const filter = state.previewFilter.trim().toLowerCase();
  const visible = filter
    ? state.previewFiles.filter((f) => f.path.toLowerCase().includes(filter))
    : state.previewFiles;

  const selectedFiles = state.previewFiles.filter((f) => f.checked);
  const selectedBytes = selectedFiles.reduce((acc, f) => acc + (Number(f.sizeBytes) || 0), 0);
  $('preview-selected-summary').textContent =
    state.previewFiles.length > 0
      ? `${selectedFiles.length}/${state.previewFiles.length} selected (${formatBytes(selectedBytes)})`
      : 'Magnet metadata will resolve file list from peers';

  if (state.previewFiles.length === 0) {
    listEl.appendChild(
      el('div', {
        className: 'file-row muted',
        text: 'No embedded file list yet (standard for magnet URIs until peer metadata exchange completes).',
      })
    );
    return;
  }

  if (visible.length === 0) {
    listEl.appendChild(el('div', { className: 'file-row muted', text: 'No files match your filter.' }));
    return;
  }

  for (const file of visible) {
    const cb = el('input', {
      type: 'checkbox',
      checked: file.checked,
      onChange: (e) => {
        file.checked = Boolean(e.target.checked);
        renderPreviewFileList();
      },
    });
    listEl.appendChild(
      el('label', { className: 'file-row clickable' }, [
        el('span', { className: 'file-path' }, [
          cb,
          el('span', { className: 'mono', text: file.path }),
        ]),
        el('span', { className: 'row' }, [
          file.sha256 ? el('span', { className: 'pill pill-emerald mono', title: file.sha256, text: shortHash(file.sha256, 8) }) : null,
          file.sizeBytes !== null ? el('span', { className: 'file-size', text: formatBytes(file.sizeBytes) }) : null,
        ]),
      ])
    );
  }
}

function buildAddDestinationArgs() {
  const category = $('add-category').value;
  const preset = $('add-preset').value;
  const customDir = $('add-dest-dir').value.trim();
  const args = { category };
  if (customDir) {
    args.destination_dir = customDir;
  } else if (category === 'model' && MODEL_PRESETS.has(preset)) {
    args.destination_preset = preset;
  }
  return args;
}

async function runPreflight({ quiet = false } = {}) {
  const destArgs = buildAddDestinationArgs();
  const eff = getEffectiveSource();
  const payload = { category: destArgs.category };
  if (destArgs.destination_dir) payload.destination_dir = destArgs.destination_dir;
  if (eff && eff.source_type !== 'torrent_base64' && eff.value.length <= 16384) {
    payload.source_input = eff.value;
  }

  const btn = $('btn-run-preflight');
  btn.disabled = true;
  try {
    const res = await api('preflight', payload);
    state.lastPreflight = res;
    renderPreflight(res);
    if (!quiet) {
      toast(
        res.ready ? 'Preflight passed.' : 'Preflight reported issues — review details.',
        res.ready ? 'success' : 'warn'
      );
    }
    return res;
  } catch (err) {
    renderPreflightError(err.message);
    if (!quiet) toast(`Preflight error: ${err.message}`, 'danger');
    return { _error: true, ready: false, message: err.message };
  } finally {
    btn.disabled = false;
  }
}

function renderPreflight(pf) {
  const badge = $('preflight-badge');
  const body = $('preflight-body');
  body.replaceChildren();
  if (!pf) {
    badge.className = 'pill';
    badge.textContent = 'Not run';
    return;
  }
  badge.className = `pill ${pf.ready ? 'pill-emerald' : 'pill-amber'}`;
  badge.textContent = pf.ready ? 'Ready' : 'Attention Needed';

  body.appendChild(
    el('div', { className: 'kv-grid' }, [
      el('div', { className: 'kv-key', text: 'Resolved Path' }),
      el('div', { className: 'kv-val mono', text: pf.resolved_destination || '—' }),
      el('div', { className: 'kv-key', text: 'Free Disk Space' }),
      el('div', { className: 'kv-val tabular', text: formatBytes(pf.free_bytes) }),
    ])
  );

  const issues = Array.isArray(pf.issues) ? pf.issues : [];
  if (issues.length === 0) {
    body.appendChild(el('div', { className: 'issue-item ok', text: 'Destination path safety and disk space verified.' }));
  } else {
    for (const iss of issues) {
      const level = typeof iss === 'object' && iss.level ? String(iss.level).toLowerCase() : 'warning';
      const msg = typeof iss === 'string' ? iss : iss.message || iss.code || JSON.stringify(iss);
      body.appendChild(el('div', { className: `issue-item ${level}`, text: `[${level.toUpperCase()}] ${msg}` }));
    }
  }
}

function renderPreflightError(message) {
  const badge = $('preflight-badge');
  const body = $('preflight-body');
  badge.className = 'pill pill-danger';
  badge.textContent = 'Blocked';
  body.replaceChildren(el('div', { className: 'issue-item error', text: message }));
}

function hasBlockingPreflightError(pf) {
  if (!pf || pf.ready) return false;
  const issues = Array.isArray(pf.issues) ? pf.issues : [];
  return issues.some((iss) => {
    if (typeof iss === 'object' && iss.level && String(iss.level).toLowerCase() === 'error') {
      // Allow queueing torrents in graceful degradation mode when libtorrent is not yet installed.
      const msg = String(iss.message || '');
      if (/libtorrent is not installed/i.test(msg)) {
        return false;
      }
      return true;
    }
    return false;
  });
}

async function submitAddTorrent(startImmediately) {
  const eff = getEffectiveSource();
  if (!eff) {
    toast('Paste a magnet URI, .torrent URL, pirateface://, author/model, or drop a .torrent file.', 'warn');
    $('add-source-input').focus();
    return;
  }

  const destArgs = buildAddDestinationArgs();
  if ($('add-preset').value === 'custom' && !destArgs.destination_dir) {
    toast('Enter a custom destination path under E: (/mnt/e/...) or /var/lib/agent-rocko/...', 'warn');
    $('add-dest-dir').focus();
    return;
  }

  if (state.previewFiles.length > 0) {
    const selectedCount = state.previewFiles.filter((f) => f.checked).length;
    if (selectedCount === 0) {
      toast('Select at least one file to download.', 'warn');
      return;
    }
  }

  const btnStart = $('btn-start-download');
  const btnPaused = $('btn-add-paused');
  btnStart.disabled = true;
  btnPaused.disabled = true;

  try {
    // Run preflight automatically before starting download so invalid paths (like C:) are caught early.
    const pf = await runPreflight({ quiet: true });
    if (pf && (pf._error || hasBlockingPreflightError(pf))) {
      toast(
        pf._error
          ? `Preflight blocked: ${pf.message}`
          : 'Preflight blocked this destination or source — see Preflight Check card.',
        'danger'
      );
      return;
    }

    const seedingPolicy = getSelectedAddPolicy();
    const payload = {
      source_type: eff.source_type,
      value: eff.value,
      category: destArgs.category,
      seeding_policy: seedingPolicy,
      start_immediately: Boolean(startImmediately),
    };
    if (destArgs.destination_preset) payload.destination_preset = destArgs.destination_preset;
    if (destArgs.destination_dir) payload.destination_dir = destArgs.destination_dir;

    const slug = $('add-slug').value.trim().slice(0, 80);
    if (slug) payload.slug = slug;

    if (seedingPolicy === 'seed_until_ratio') {
      const ratio = Number($('add-target-ratio').value);
      if (Number.isFinite(ratio) && ratio >= 0.1) payload.target_ratio = Math.min(100, ratio);
      const maxMin = Math.trunc(Number($('add-max-seed-minutes').value));
      if (Number.isFinite(maxMin) && maxMin > 0) payload.max_seed_minutes = Math.min(525600, maxMin);
    }

    if (state.previewFiles.length > 0) {
      const selected = state.previewFiles.filter((f) => f.checked);
      if (selected.length > 0 && selected.length < state.previewFiles.length) {
        const indices = selected
          .map((f) => Number(f.index))
          .filter((n) => Number.isInteger(n) && n >= 0 && n <= 100000)
          .slice(0, 1000);
        if (indices.length > 0) payload.selected_files = indices;
      }
    }

    const res = await api('torrent_add', payload);
    const label = res.name || 'Torrent';
    const note = startImmediately
      ? res.engine_started
        ? 'Download started!'
        : 'Added to queue (libtorrent standby).'
      : 'Added paused to queue.';
    toast(`${label} → ${res.destination_dir || destArgs.category}. ${note}`, 'success');
    resetAddForm();
    await refreshQueue({ silent: true });
    switchTab('queue');
  } catch (err) {
    toast(`Add failed: ${err.message}`, 'danger');
  } finally {
    btnStart.disabled = false;
    btnPaused.disabled = false;
  }
}

function resetAddForm() {
  $('add-source-input').value = '';
  $('add-source-type').value = 'auto';
  $('add-dest-dir').value = '';
  $('add-slug').value = '';
  state.categoryTouched = false;
  state.preview = null;
  state.previewFiles = [];
  state.previewFilter = '';
  state.lastPreflight = null;
  clearUploadedFile();
  setAddPolicyUI(getDefaultSeedingPolicy());
  $('add-target-ratio').value = String(getDefaultTargetRatio());
  $('add-max-seed-minutes').value = String(getDefaultMaxSeedMinutes());
  renderPreview();
  renderPreflight(null);
  updateDetectedSourceBadge();
}

/* ============================================================================
 * 4. QUEUE & SEEDING
 * ========================================================================== */

function isUserEditingQueueOrPointer() {
  if (pointerActive) return true;
  const active = typeof document !== 'undefined' ? document.activeElement : null;
  if (!active) return false;
  const tag = String(active.tagName || '').toUpperCase();
  if (tag !== 'INPUT' && tag !== 'SELECT' && tag !== 'TEXTAREA') {
    return false;
  }
  const queueList = $('queue-list');
  return Boolean(queueList && typeof queueList.contains === 'function' && queueList.contains(active));
}

async function refreshQueue({ silent = false } = {}) {
  if (silent && isUserEditingQueueOrPointer()) {
    pendingSync = true;
    return;
  }
  if (state.queue.loading) {
    state.queue.pendingRefresh = true;
    return;
  }
  state.queue.loading = true;
  state.queue.pendingRefresh = false;
  try {
    const args = {
      offset: state.queue.offset,
      limit: state.queue.limit,
    };
    if (state.queue.status_filter) args.status_filter = state.queue.status_filter;
    if (state.queue.category_filter) args.category_filter = state.queue.category_filter;

    const res = await api('torrent_list', args);
    state.queue.torrents = Array.isArray(res.torrents) ? res.torrents : [];
    state.queue.total = Number(res.total ?? state.queue.torrents.length);
    state.queue.active_downloads = Number(res.active_downloads ?? 0);
    state.queue.active_seeds = Number(res.active_seeds ?? 0);
    state.queue.engine_ready = Boolean(res.engine_ready);
    state.queue.revision = res.revision ?? state.queue.revision;

    renderQueueSummary();
    if (silent && isUserEditingQueueOrPointer()) {
      pendingSync = true;
    } else {
      renderQueueList();
    }
  } catch (err) {
    if (!silent) toast(`Queue refresh failed: ${err.message}`, 'danger');
  } finally {
    state.queue.loading = false;
    if (state.queue.pendingRefresh) {
      state.queue.pendingRefresh = false;
      if (isUserEditingQueueOrPointer()) {
        pendingSync = true;
      } else {
        void refreshQueue({ silent: true });
      }
    }
  }
}

function renderQueueSummary() {
  const q = state.queue;
  $('header-dl-text').textContent = `${q.active_downloads} downloading`;
  $('header-seed-text').textContent = `${q.active_seeds} seeding`;
  $('badge-queue').textContent = String(q.total);

  $('stat-total').textContent = String(q.total);
  $('stat-downloading').textContent = String(q.active_downloads);
  $('stat-seeding').textContent = String(q.active_seeds);
  $('stat-engine').textContent = `${q.engine_ready ? 'Engine Ready' : 'Standby'} · rev ${q.revision}`;
}

function statusPillTone(status) {
  const s = String(status || '').toLowerCase();
  if (s === 'downloading' || s === 'metadata' || s === 'verifying' || s === 'fetching_metadata' || s === 'checking') {
    return 'pill-cobalt';
  }
  if (s === 'seeding' || s === 'completed' || s === 'finished') return 'pill-emerald';
  if (s === 'paused' || s === 'queued' || s === 'stopped') return 'pill-amber';
  if (s === 'error' || s === 'failed') return 'pill-danger';
  return '';
}

function shaPillTone(shaStatus) {
  const s = String(shaStatus || '').toLowerCase();
  if (s === 'verified' || s === 'passed' || s === 'ok') return 'pill-emerald';
  if (s === 'mismatch' || s === 'failed' || s === 'error') return 'pill-danger';
  if (s === 'verifying' || s === 'checking' || s === 'pending') return 'pill-cobalt';
  return '';
}

function bundleStatusTone(status) {
  const s = String(status || '').toLowerCase();
  if (s === 'valid') return 'pill-emerald';
  if (s === 'warning' || s === 'incomplete') return 'pill-amber';
  if (s === 'corrupt') return 'pill-danger';
  if (s === 'error') return '';
  return '';
}

async function verifyTorrentBundle(id, { verifySha256 = false } = {}) {
  try {
    const res = await api('bundle_verify', { torrent_id: id, verify_sha256: Boolean(verifySha256) });
    state.bundleVerifyResults[id] = res;
    renderBundleVerifyResult(res);
    renderQueueList();
    toast(
      res.ready ? 'Bundle verification passed.' : `Bundle status: ${res.status}`,
      res.ready ? 'success' : res.status === 'corrupt' ? 'danger' : 'warn'
    );
  } catch (error) {
    const message = error?.message || 'verify failed';
    state.bundleVerifyResults[id] = { status: 'error', message };
    renderQueueList();
    toast(`Bundle verification error: ${message}`, 'warn');
  }
}

async function runBundleVerify(e) {
  if (e) e.preventDefault();
  const path = $('bundle-verify-path')?.value.trim() || '';
  const manifestPath = $('bundle-manifest-path')?.value.trim() || '';
  const verifySha = Boolean($('bundle-verify-sha256')?.checked);
  const minFreeRaw = Number($('bundle-min-free-gb')?.value.trim() || '2');
  const minFreeGb = Number.isFinite(minFreeRaw) && minFreeRaw >= 0 ? Math.min(100000, minFreeRaw) : 2;

  if (!path) {
    toast('Enter a model bundle directory on E: or /var/lib/agent-rocko.', 'warn');
    $('bundle-verify-path')?.focus();
    return;
  }

  const btn = $('btn-bundle-verify');
  const pill = $('bundle-status-pill');
  const box = $('bundle-verify-result');
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Verifying…';
  }
  if (pill) {
    pill.className = 'pill pill-cobalt';
    pill.textContent = 'Checking…';
  }
  if (box) {
    box.replaceChildren(el('span', { className: 'small muted', text: 'Inspecting shards, headers, and storage guardrails…' }));
  }

  const payload = { path, verify_sha256: verifySha, min_free_gb: minFreeGb };
  if (manifestPath) payload.sha256_manifest_path = manifestPath;

  try {
    const res = await api('bundle_verify', payload);
    renderBundleVerifyResult(res);
    toast(
      res.ready ? 'Bundle verification passed.' : `Bundle status: ${res.status}`,
      res.ready ? 'success' : res.status === 'corrupt' ? 'danger' : 'warn'
    );
  } catch (err) {
    if (pill) {
      pill.className = 'pill';
      pill.textContent = 'Error';
    }
    if (box) {
      box.replaceChildren(el('div', { className: 'issue-item warning', text: err.message || 'Verification failed.' }));
    }
    toast(`Bundle verification error: ${err.message}`, 'warn');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = 'Verify Bundle & Shards';
    }
  }
}

function renderBundleVerifyResult(res) {
  const pill = $('bundle-status-pill');
  const box = $('bundle-verify-result');
  if (!box) return;
  box.replaceChildren();
  if (!res) {
    if (pill) {
      pill.className = 'pill';
      pill.textContent = 'Idle';
    }
    box.appendChild(el('span', { className: 'small muted', text: 'No bundle verified yet.' }));
    return;
  }

  if (pill) {
    pill.className = `pill ${bundleStatusTone(res.status)}`;
    pill.textContent = String(res.status || 'unknown').toUpperCase();
  }

  const badges = el('div', { className: 'row' }, [
    el('span', {
      className: `pill ${res.portable_storage_ok ? 'pill-emerald' : 'pill-danger'}`,
      text: res.portable_storage_ok ? 'Portable Storage OK' : 'Non-Portable Path',
    }),
    el('span', {
      className: `pill ${res.disk_space_ok ? 'pill-emerald' : 'pill-amber'}`,
      text: `Free: ${formatBytes(res.free_bytes)}`,
    }),
    el('span', {
      className: `pill ${shaPillTone(res.sha256_status)}`,
      text: `SHA-256: ${res.sha256_status || 'not_available'}`,
    }),
  ]);
  box.appendChild(badges);

  const counts = res.extension_counts || {};
  const summary = el('div', { className: 'bundle-summary tabular' }, [
    el('div', { className: 'bundle-stat' }, [
      el('span', { className: 'stat-label', text: 'Model Files' }),
      el('strong', { className: 'tabular', text: `${res.model_file_count ?? 0} (${counts.gguf || 0} gguf · ${counts.safetensors || 0} st · ${counts.bin || 0} bin)` }),
    ]),
    el('div', { className: 'bundle-stat' }, [
      el('span', { className: 'stat-label', text: 'Total Size' }),
      el('strong', { className: 'tabular', text: formatBytes(res.total_size_bytes) }),
    ]),
    el('div', { className: 'bundle-stat' }, [
      el('span', { className: 'stat-label', text: 'SHA-256 Matched' }),
      el('strong', { className: 'tabular', text: `${res.sha256_matched ?? 0} / ${res.sha256_checked ?? 0}` }),
    ]),
  ]);
  box.appendChild(summary);

  if (res.path) {
    box.appendChild(el('div', { className: 'small muted mono', text: res.path }));
  }

  const shardSets = Array.isArray(res.shard_sets) ? res.shard_sets : [];
  if (shardSets.length > 0) {
    for (const s of shardSets) {
      const cardChildren = [
        el('div', { className: 'row-between' }, [
          el('span', { className: 'mono', text: s.group }),
          el('span', {
            className: `pill ${s.complete ? 'pill-emerald' : 'pill-danger'}`,
            text: `${s.present_shards}/${s.expected_shards} shards`,
          }),
        ]),
      ];
      if (Array.isArray(s.missing_files) && s.missing_files.length > 0) {
        cardChildren.push(
          el('div', { className: 'small muted', text: 'Missing shards:' }),
          el(
            'ul',
            { className: 'small mono missing-list' },
            s.missing_files.slice(0, 10).map((mf) => el('li', { text: mf }))
          )
        );
      }
      box.appendChild(el('div', { className: `shard-card${s.complete ? '' : ' incomplete'}` }, cardChildren));
    }
  }

  const corrupt = Array.isArray(res.corrupt_files) ? res.corrupt_files : [];
  for (const cf of corrupt.slice(0, 10)) {
    const reasons = Array.isArray(cf.reasons) ? cf.reasons.join(', ') : 'corrupt';
    box.appendChild(
      el('div', {
        className: 'issue-item error mono',
        text: `${cf.path} (${formatBytes(cf.size_bytes)}): ${reasons}`,
      })
    );
  }

  const issues = Array.isArray(res.issues) ? res.issues : [];
  if (issues.length === 0 && res.ready) {
    box.appendChild(el('div', { className: 'issue-item ok', text: 'All shards, headers, and storage checks passed.' }));
  } else {
    for (const iss of issues.slice(0, 12)) {
      const lvl = String(iss.level || 'info').toLowerCase();
      box.appendChild(el('div', { className: `issue-item ${lvl}`, text: `[${lvl.toUpperCase()}] ${iss.message}` }));
    }
  }
}

function renderQueueList() {
  const list = $('queue-list');
  list.replaceChildren();

  const torrents = state.queue.torrents;
  if (!torrents.length) {
    const filtered = Boolean(state.queue.status_filter || state.queue.category_filter);
    list.appendChild(
      el('div', { className: 'empty-state' }, [
        el('strong', { text: filtered ? 'No torrents match the active filters' : 'Queue is empty' }),
        el('span', {
          className: 'small',
          text: filtered
            ? 'Clear status or category filters to view all torrents.'
            : 'Paste a magnet URI or drop a .torrent file in Add Torrent / Magnet to start downloading.',
        }),
        !filtered
          ? el('button', {
              type: 'button',
              className: 'btn btn-primary btn-sm',
              text: 'Add Torrent / Magnet',
              onClick: () => switchTab('add'),
            })
          : null,
      ])
    );
  } else {
    for (const t of torrents) {
      list.appendChild(buildTorrentCard(t));
    }
  }

  const pag = $('queue-pagination');
  const total = state.queue.total;
  const limit = state.queue.limit;
  const offset = state.queue.offset;
  if (total > limit) {
    pag.hidden = false;
    const start = offset + 1;
    const end = Math.min(offset + torrents.length, total);
    $('queue-page-info').textContent = `Showing ${start}–${end} of ${total}`;
    $('btn-queue-prev').disabled = offset <= 0;
    $('btn-queue-next').disabled = offset + limit >= total;
  } else {
    pag.hidden = true;
  }
}

function buildTorrentCard(t) {
  const id = t.torrent_id || t.id;
  const status = String(t.status || 'queued').toLowerCase();
  const pct = normalizeProgressPct(t);
  const policy = t.seeding_policy || 'download_only';
  const ratio = formatRatio(t.ratio ?? t.share_ratio ?? 0);
  const dlRate = t.download_rate_bps ?? t.download_bps ?? t.download_rate ?? 0;
  const ulRate = t.upload_rate_bps ?? t.upload_bps ?? t.upload_rate ?? 0;
  const totalBytes = t.total_size_bytes ?? t.size_bytes ?? null;
  const dlBytes = t.downloaded_bytes ?? null;
  const peers = t.peers ?? t.num_peers ?? 0;
  const seeds = t.seeds ?? t.seeders ?? t.num_seeds ?? 0;
  const shaStatus = t.sha256_status || '';

  const fillClass =
    status === 'error' || status === 'failed'
      ? 'progress-bar error'
      : status === 'paused' || status === 'stopped'
      ? 'progress-bar paused'
      : pct >= 100 || status === 'seeding' || status === 'completed'
      ? 'progress-bar done'
      : 'progress-bar';

  const policyText =
    policy === 'seed_until_ratio' && t.target_ratio
      ? `${POLICY_LABELS[policy]} (${t.target_ratio}x)`
      : POLICY_LABELS[policy] || policy;

  const isPaused = status === 'paused' || status === 'stopped' || status === 'error';
  const isSeeding = status === 'seeding';
  const isCompleted = status === 'completed' || status === 'finished' || status === 'stopped' || (status === 'paused' && pct >= 100);

  const actionBtns = [];
  if (isPaused) {
    actionBtns.push(
      el('button', {
        type: 'button',
        className: 'btn btn-primary btn-sm',
        text: 'Resume',
        onClick: () => runTorrentControl(t, 'resume'),
      })
    );
  } else if (
    status === 'downloading' ||
    status === 'queued' ||
    status === 'metadata' ||
    status === 'verifying' ||
    status === 'checking' ||
    status === 'fetching_metadata'
  ) {
    actionBtns.push(
      el('button', {
        type: 'button',
        className: 'btn btn-sm',
        text: 'Pause',
        onClick: () => runTorrentControl(t, 'pause'),
      })
    );
  }

  if (isSeeding) {
    actionBtns.push(
      el('button', {
        type: 'button',
        className: 'btn btn-sm',
        text: 'Stop Seeding',
        onClick: () => runTorrentControl(t, 'stop_seeding'),
      })
    );
  } else if (isCompleted) {
    actionBtns.push(
      el('button', {
        type: 'button',
        className: 'btn btn-emerald btn-sm',
        text: 'Start Seeding',
        onClick: () => runTorrentControl(t, 'start_seeding'),
      })
    );
  }

  if (t.category === 'model' && isCompleted) {
    actionBtns.push(el('button', {
      type: 'button',
      className: 'btn btn-sm',
      text: 'Verify Bundle',
      title: 'Fast shard, header, size, and storage check (skips slow full SHA-256 read)',
      onClick: () => verifyTorrentBundle(id, { verifySha256: false }),
    }));
    actionBtns.push(el('button', {
      type: 'button',
      className: 'btn btn-sm',
      text: 'Deep SHA-256',
      title: 'Run full bundle verification with SHA-256 checksum hashing (may take longer on multi-GB models)',
      onClick: () => verifyTorrentBundle(id, { verifySha256: true }),
    }));
    actionBtns.push(el('button', {
      type: 'button', className: 'btn btn-sm', text: 'Scan GGUF',
      onClick: async () => {
        try {
          state.ggufScanResults[id] = await api('gguf_safety_scan', { torrent_id: id });
          renderQueueList();
        } catch (error) {
          state.ggufScanResults[id] = { status: 'rejected', error: error.message || 'scan failed' };
          renderQueueList();
        }
      },
    }));
  }

  actionBtns.push(
    el('button', {
      type: 'button',
      className: 'btn btn-sm',
      text: state.openPolicyEditorId === id ? 'Close Policy' : 'Policy',
      onClick: () => {
        state.openPolicyEditorId = state.openPolicyEditorId === id ? null : id;
        state.openRemoveConfirmId = null;
        renderQueueList();
      },
    }),
    el('button', {
      type: 'button',
      className: 'btn btn-sm',
      text: 'Verify SHA-256',
      onClick: () => runTorrentControl(t, 'verify_hashes'),
    }),
    el('button', {
      type: 'button',
      className: 'btn btn-danger btn-sm',
      text: 'Remove',
      onClick: () => {
        state.openRemoveConfirmId = state.openRemoveConfirmId === id ? null : id;
        state.openPolicyEditorId = null;
        renderQueueList();
      },
    })
  );

  const children = [
    el('div', { className: 'row-between' }, [
      el('div', { className: 'row' }, [
        el('span', { className: 'item-title', text: t.name || id }),
        el('span', { className: `pill ${statusPillTone(status)}` }, [
          el('span', { className: 'status-dot', 'aria-hidden': 'true' }),
          status,
        ]),
        t.category ? el('span', { className: 'pill', text: t.category }) : null,
        el('span', { className: 'pill', text: policyText }),
        shaStatus ? el('span', { className: `pill ${shaPillTone(shaStatus)}`, text: `SHA-256: ${shaStatus}` }) : null,
        state.bundleVerifyResults[id] ? el('span', { className: `pill ${bundleStatusTone(state.bundleVerifyResults[id].status)}`, title: state.bundleVerifyResults[id].message || state.bundleVerifyResults[id].error || '', text: `Bundle: ${state.bundleVerifyResults[id].status}` }) : null,
        state.ggufScanResults[id] ? el('span', { className: `pill ${state.ggufScanResults[id].suspicious ? 'pill-danger' : 'pill-emerald'}`, text: `GGUF: ${state.ggufScanResults[id].status}` }) : null,
      ]),
      el('div', { className: 'row' }, actionBtns),
    ]),
    el('div', { className: 'progress-wrap' }, [
      el('progress', {
        className: fillClass,
        max: '100',
        value: pct.toFixed(1),
        'aria-label': `${t.name || id} progress`,
      }),
      el('span', { className: 'progress-pct', text: `${pct.toFixed(1)}%` }),
    ]),
    el('div', { className: 'meta-strip' }, [
      el('span', { className: 'meta-kv' }, ['↓ ', el('strong', { text: formatSpeed(dlRate) })]),
      el('span', { className: 'meta-kv' }, ['↑ ', el('strong', { text: formatSpeed(ulRate) })]),
      totalBytes !== null
        ? el('span', { className: 'meta-kv' }, [
            'Size: ',
            el('strong', {
              text: dlBytes !== null && dlBytes < totalBytes
                ? `${formatBytes(dlBytes)} / ${formatBytes(totalBytes)}`
                : formatBytes(totalBytes),
            }),
          ])
        : null,
      el('span', { className: 'meta-kv' }, ['Ratio: ', el('strong', { text: ratio })]),
      el('span', { className: 'meta-kv' }, ['Seeds/Peers: ', el('strong', { text: `${seeds}/${peers}` })]),
      t.infohash ? el('span', { className: 'meta-kv mono', title: t.infohash, text: shortHash(t.infohash, 12) }) : null,
    ]),
    t.destination_dir
      ? el('div', { className: 'small muted mono', text: `Destination: ${t.destination_dir}` })
      : null,
    t.error_message || t.error
      ? el('div', { className: 'issue-item error', text: String(t.error_message || t.error) })
      : null,
  ];

  if (state.openPolicyEditorId === id) {
    children.push(buildInlinePolicyEditor(t));
  }

  if (state.openRemoveConfirmId === id) {
    children.push(buildInlineRemoveConfirm(t));
  }

  return el('article', { className: 'torrent-card', dataset: { torrentId: id } }, children);
}

function buildInlinePolicyEditor(t) {
  const sel = el('select', { className: 'select', 'aria-label': 'Seeding policy' }, [
    el('option', { value: 'download_only', text: 'download_only (Stop at 100%)' }),
    el('option', { value: 'seed_until_ratio', text: 'seed_until_ratio' }),
    el('option', { value: 'seed_forever', text: 'seed_forever' }),
  ]);
  sel.value = t.seeding_policy || 'download_only';

  const ratioIn = el('input', {
    className: 'input tabular',
    type: 'number',
    min: '0.1',
    max: '100',
    step: '0.1',
    value: String(t.target_ratio ?? getDefaultTargetRatio()),
    'aria-label': 'Target ratio',
  });

  const minIn = el('input', {
    className: 'input tabular',
    type: 'number',
    min: '0',
    max: '525600',
    step: '15',
    value: String(t.max_seed_minutes ?? 0),
    'aria-label': 'Max seed minutes',
  });

  const ratioWrap = el('div', { className: 'row', hidden: sel.value !== 'seed_until_ratio' }, [
    el('label', { className: 'field w-130' }, [el('span', { text: 'Target Ratio' }), ratioIn]),
    el('label', { className: 'field w-150' }, [el('span', { text: 'Max Seed Min' }), minIn]),
  ]);

  sel.addEventListener('change', () => {
    ratioWrap.hidden = sel.value !== 'seed_until_ratio';
  });

  return el('div', { className: 'inline-panel' }, [
    el('strong', { className: 'small', text: 'Update Seeding Policy' }),
    el('div', { className: 'row' }, [
      el('label', { className: 'field grow' }, [el('span', { text: 'Policy' }), sel]),
      ratioWrap,
    ]),
    el('div', { className: 'row' }, [
      el('button', {
        type: 'button',
        className: 'btn btn-primary btn-sm',
        text: 'Save Policy',
        onClick: async () => {
          const extra = { seeding_policy: sel.value };
          if (sel.value === 'seed_until_ratio') {
            const parsedRatio = Number(ratioIn.value);
            extra.target_ratio = Number.isFinite(parsedRatio) ? Math.max(0.1, Math.min(100, parsedRatio)) : 1.5;
            const parsedMin = Math.trunc(Number(minIn.value));
            extra.max_seed_minutes = Number.isFinite(parsedMin) ? Math.max(0, Math.min(525600, parsedMin)) : 0;
          }
          const ok = await runTorrentControl(t, 'set_policy', extra);
          if (ok) {
            state.openPolicyEditorId = null;
            renderQueueList();
          }
        },
      }),
      el('button', {
        type: 'button',
        className: 'btn btn-ghost btn-sm',
        text: 'Cancel',
        onClick: () => {
          state.openPolicyEditorId = null;
          renderQueueList();
        },
      }),
    ]),
  ]);
}

function buildInlineRemoveConfirm(t) {
  return el('div', { className: 'inline-panel danger' }, [
    el('strong', { className: 'small', text: `Remove "${t.name || t.torrent_id || t.id}" from queue?` }),
    el('span', { className: 'small muted', text: 'Choose whether to keep downloaded files on disk or permanently delete them.' }),
    el('div', { className: 'row' }, [
      el('button', {
        type: 'button',
        className: 'btn btn-sm',
        text: 'Remove (Keep Files)',
        onClick: async () => {
          const ok = await runTorrentControl(t, 'remove', { delete_files: false });
          if (ok) state.openRemoveConfirmId = null;
        },
      }),
      el('button', {
        type: 'button',
        className: 'btn btn-danger btn-sm',
        text: 'Remove & Delete Files',
        onClick: async () => {
          const ok = await runTorrentControl(t, 'remove', { delete_files: true });
          if (ok) state.openRemoveConfirmId = null;
        },
      }),
      el('button', {
        type: 'button',
        className: 'btn btn-ghost btn-sm',
        text: 'Cancel',
        onClick: () => {
          state.openRemoveConfirmId = null;
          renderQueueList();
        },
      }),
    ]),
  ]);
}

async function runTorrentControl(torrent, action, extra = {}, retried = false) {
  const torrentId = torrent.torrent_id || torrent.id;
  const expectedRevision = torrent.revision ?? state.queue.revision;
  const payload = {
    torrent_id: torrentId,
    action,
    ...extra,
  };
  if (typeof expectedRevision === 'number') {
    payload.expected_revision = expectedRevision;
  }

  try {
    const res = await api('torrent_control', payload);
    const labelMap = {
      pause: 'Paused',
      resume: 'Resumed',
      stop_seeding: 'Stopped seeding',
      start_seeding: 'Started seeding',
      set_policy: `Policy set to ${res.seeding_policy || extra.seeding_policy}`,
      verify_hashes: `SHA-256 check: ${res.sha256_status || 'started'}`,
      remove: extra.delete_files ? 'Removed torrent & deleted files' : 'Removed torrent (files kept)',
    };
    toast(`${torrent.name || torrentId}: ${labelMap[action] || action}.`, 'success');
    await refreshQueue({ silent: true });
    return true;
  } catch (err) {
    if (isRevisionConflict(err)) {
      await refreshQueue({ silent: true });
      if (!retried && action !== 'remove') {
        const fresh = state.queue.torrents.find((x) => (x.torrent_id || x.id) === torrentId);
        if (fresh) {
          return runTorrentControl(fresh, action, extra, true);
        }
      }
      toast('Queue changed on host (revision conflict). Refreshed latest state — please retry.', 'warn');
      return false;
    }
    toast(`Action "${action}" failed: ${err.message}`, 'danger');
    return false;
  }
}

/* ============================================================================
 * 5. SETTINGS & INDEXERS
 * ========================================================================== */

const SETTING_FIELD_SPECS = [
  { id: 'set-seeding-policy', key: 'default_seeding_policy', type: 'string', fallback: 'download_only' },
  { id: 'set-target-ratio', key: 'default_target_ratio', type: 'float', fallback: 1.0, min: 0.1, max: 100 },
  { id: 'set-max-seed-minutes', key: 'default_max_seed_minutes', type: 'int', fallback: 0, min: 0, max: 525600 },
  { id: 'set-dl-cap', key: 'max_download_kbps', type: 'int', fallback: 0, min: 0, max: 10000000 },
  { id: 'set-ul-cap', key: 'max_upload_kbps', type: 'int', fallback: 0, min: 0, max: 10000000 },
  { id: 'set-max-active-dl', key: 'max_active_downloads', type: 'int', fallback: 3, min: 1, max: 20 },
  { id: 'set-default-model-preset', key: 'default_model_preset', type: 'string', fallback: 'torrents' },
  { id: 'set-cache-ttl', key: 'cache_ttl_seconds', type: 'int', fallback: 3600, min: 60, max: 604800 },
  { id: 'set-dht-enabled', key: 'enable_dht', type: 'bool', fallback: true },
  { id: 'set-dir-media', key: 'custom_media_dir', type: 'path', fallback: '' },
  { id: 'set-dir-files', key: 'custom_files_dir', type: 'path', fallback: '' },
];

function isSettingsFormDirty() {
  if (!state.settings) return false;
  const s = state.settings;
  for (const spec of SETTING_FIELD_SPECS) {
    const input = $(spec.id);
    if (!input) continue;
    const raw = s[spec.key];
    if (spec.type === 'bool') {
      const expected = raw === undefined ? Boolean(spec.fallback) : Boolean(raw);
      if (Boolean(input.checked) !== expected) return true;
    } else if (spec.type === 'float' || spec.type === 'int') {
      const expected = raw === undefined || raw === null ? Number(spec.fallback) : Number(raw);
      const current = Number(input.value);
      if (!Number.isFinite(current) || current !== expected) return true;
    } else {
      const expected = raw === undefined || raw === null ? String(spec.fallback) : String(raw);
      const current = spec.type === 'path' ? String(input.value || '').trim() : String(input.value ?? '');
      if (current !== expected) return true;
    }
  }
  return false;
}

function isAddFormUntouched() {
  const srcInput = $('add-source-input');
  const destInput = $('add-dest-dir');
  const slugInput = $('add-slug');
  if (srcInput && srcInput.value.trim()) return false;
  if (destInput && destInput.value.trim()) return false;
  if (slugInput && slugInput.value.trim()) return false;
  if (state.uploadedFile || state.preview || state.categoryTouched) return false;
  const active = typeof document !== 'undefined' ? document.activeElement : null;
  const addPanel = $('panel-add');
  if (active && addPanel && typeof addPanel.contains === 'function' && addPanel.contains(active)) {
    return false;
  }
  return true;
}

async function refreshSettings({ silent = false, preserveDirty = false } = {}) {
  try {
    const res = await api('settings_get', {});
    const dirty = preserveDirty && isSettingsFormDirty();
    const nextSettings = res.settings && typeof res.settings === 'object' ? { ...res.settings } : {};
    if (!dirty) {
      state.settings = nextSettings;
      state.settingsRevision = res.revision;
      hydrateSettingsForm();
    }
    // Sync Add tab defaults only when user hasn't started editing the Add form
    if (isAddFormUntouched()) {
      const defaults = nextSettings;
      setAddPolicyUI(defaults.default_seeding_policy || 'download_only');
      const defRatio = Number(defaults.default_target_ratio ?? 1.5);
      $('add-target-ratio').value = String(Number.isFinite(defRatio) && defRatio > 0 ? defRatio : 1.5);
      const defMin = Number(defaults.default_max_seed_minutes ?? 0);
      $('add-max-seed-minutes').value = String(Number.isFinite(defMin) && defMin >= 0 ? defMin : 0);
      if ($('add-category').value === 'model' && defaults.default_model_preset) {
        populateDestinationPresets('model', defaults.default_model_preset);
      }
    }
  } catch (err) {
    if (!silent) toast(`Failed to load settings: ${err.message}`, 'danger');
  }
}

function hydrateSettingsForm() {
  const s = state.settings || {};
  $('settings-rev-pill').textContent = `rev ${state.settingsRevision ?? '-'}`;

  for (const spec of SETTING_FIELD_SPECS) {
    const raw = s[spec.key];
    const input = $(spec.id);
    if (!input) continue;
    if (spec.type === 'bool') {
      input.checked = raw === undefined ? Boolean(spec.fallback) : Boolean(raw);
    } else {
      input.value = raw === undefined || raw === null ? String(spec.fallback) : String(raw);
    }
  }
}

async function saveSettings(e) {
  e.preventDefault();
  const payload = {
    expected_revision: typeof state.settingsRevision === 'number' ? state.settingsRevision : 0,
  };
  for (const spec of SETTING_FIELD_SPECS) {
    const input = $(spec.id);
    if (!input) continue;
    if (spec.type === 'bool') {
      payload[spec.key] = Boolean(input.checked);
    } else if (spec.type === 'float') {
      const n = Number(input.value);
      const val = Number.isFinite(n) ? n : spec.fallback;
      payload[spec.key] = Math.max(spec.min ?? val, Math.min(spec.max ?? val, val));
    } else if (spec.type === 'int') {
      const n = Math.trunc(Number(input.value));
      const val = Number.isFinite(n) ? n : spec.fallback;
      payload[spec.key] = Math.max(spec.min ?? val, Math.min(spec.max ?? val, val));
    } else if (spec.type === 'path') {
      payload[spec.key] = input.value.trim().slice(0, 500);
    } else {
      payload[spec.key] = input.value;
    }
  }

  const btn = $('btn-settings-save');
  btn.disabled = true;
  btn.textContent = 'Saving…';
  try {
    const res = await api('settings_save', payload);
    state.settings = res.settings && typeof res.settings === 'object' ? { ...res.settings } : state.settings;
    state.settingsRevision = res.revision;
    hydrateSettingsForm();
    toast(`Settings saved (rev ${res.revision}).`, 'success');
  } catch (err) {
    if (isRevisionConflict(err)) {
      await refreshSettings({ silent: true });
      toast('Settings were updated elsewhere (revision conflict). Reloaded latest values — review and save again.', 'warn');
    } else {
      toast(`Failed to save settings: ${err.message}`, 'danger');
    }
  } finally {
    btn.disabled = false;
    btn.textContent = 'Save Settings';
  }
}

/* ============================================================================
 * 6. FEEDS / INDEXERS CRUD
 * ========================================================================== */

async function refreshFeeds({ silent = false } = {}) {
  try {
    const res = await api('feed_list', {});
    state.feeds = Array.isArray(res.feeds) ? res.feeds : [];
    state.feedsRevision = res.revision;
    $('feeds-rev-pill').textContent = `rev ${res.revision ?? '-'}`;
    $('badge-feeds').textContent = String(state.feeds.length);
    renderFeedsList();
  } catch (err) {
    if (!silent) toast(`Failed to load feeds: ${err.message}`, 'danger');
  }
}

function resetFeedForm() {
  state.editingFeedId = null;
  state.editingFeedRevision = null;
  $('feed-id').value = '';
  $('feed-name').value = '';
  $('feed-kind').value = 'torznab';
  $('feed-url').value = '';
  $('feed-api-key').value = '';
  $('feed-api-key').placeholder = 'Optional Torznab apikey';
  $('feed-enabled').checked = true;
  $('feed-allow-localhost').checked = false;
  $('btn-feed-save').textContent = 'Add Indexer';
  $('btn-feed-cancel').hidden = true;
}

function populateFeedForm(feed) {
  const id = feed.feed_id || feed.id || '';
  state.editingFeedId = id;
  state.editingFeedRevision = typeof feed.revision === 'number' ? feed.revision : null;
  $('feed-id').value = id;
  $('feed-name').value = feed.name || '';
  $('feed-kind').value = feed.kind === 'rss' ? 'rss' : 'torznab';
  $('feed-url').value = feed.url || '';
  $('feed-api-key').value = '';
  $('feed-api-key').placeholder = feed.has_api_key
    ? 'Leave blank to keep existing key (re-enter if changing host)'
    : 'Optional Torznab apikey';
  $('feed-enabled').checked = feed.enabled !== false;
  $('feed-allow-localhost').checked = Boolean(feed.allow_localhost);
  $('btn-feed-save').textContent = 'Update Indexer';
  $('btn-feed-cancel').hidden = false;
  $('feed-name').focus();
}

async function saveFeed(e) {
  e.preventDefault();
  const name = $('feed-name').value.trim();
  const kind = $('feed-kind').value === 'rss' ? 'rss' : 'torznab';
  const url = $('feed-url').value.trim();
  const apiKey = $('feed-api-key').value.trim();
  const enabled = Boolean($('feed-enabled').checked);
  const allowLocalhost = Boolean($('feed-allow-localhost').checked);

  if (!name || !url) {
    toast('Indexer name and URL are required.', 'warn');
    return;
  }

  const payload = {
    name: name.slice(0, 80),
    kind,
    url: url.slice(0, 1000),
    enabled,
    allow_localhost: allowLocalhost,
  };
  if (apiKey) payload.api_key = apiKey.slice(0, 200);
  if (state.editingFeedId) {
    payload.feed_id = state.editingFeedId;
    if (typeof state.editingFeedRevision === 'number') {
      payload.expected_revision = state.editingFeedRevision;
    }
  }

  const btn = $('btn-feed-save');
  btn.disabled = true;
  try {
    const res = await api('feed_save', payload);
    toast(
      state.editingFeedId
        ? `Updated indexer "${name}" (rev ${res.revision}).`
        : `Added indexer "${name}" (rev ${res.revision}).`,
      'success'
    );
    resetFeedForm();
    await refreshFeeds({ silent: true });
  } catch (err) {
    if (isRevisionConflict(err)) {
      await refreshFeeds({ silent: true });
      toast('Feed changed on host (revision conflict). Reloaded latest list — please retry.', 'warn');
    } else {
      toast(`Failed to save indexer: ${err.message}`, 'danger');
    }
  } finally {
    btn.disabled = false;
  }
}

async function toggleFeedEnabled(feed) {
  const id = feed.feed_id || feed.id;
  const payload = {
    feed_id: id,
    name: feed.name,
    kind: feed.kind === 'rss' ? 'rss' : 'torznab',
    url: feed.url,
    enabled: feed.enabled === false,
    allow_localhost: Boolean(feed.allow_localhost),
  };
  if (typeof feed.revision === 'number') {
    payload.expected_revision = feed.revision;
  }
  try {
    await api('feed_save', payload);
    toast(`${feed.name}: ${payload.enabled ? 'enabled' : 'disabled'}.`, 'success');
    await refreshFeeds({ silent: true });
  } catch (err) {
    if (isRevisionConflict(err)) {
      await refreshFeeds({ silent: true });
      toast('Feed revision conflict — refreshed list.', 'warn');
    } else {
      toast(`Toggle failed: ${err.message}`, 'danger');
    }
  }
}

async function deleteFeed(feed) {
  const id = feed.feed_id || feed.id;
  const payload = { feed_id: id };
  if (typeof feed.revision === 'number') {
    payload.expected_revision = feed.revision;
  }
  try {
    await api('feed_delete', payload);
    state.confirmDeleteFeedId = null;
    if (state.editingFeedId === id) resetFeedForm();
    toast(`Deleted indexer "${feed.name || id}".`, 'success');
    await refreshFeeds({ silent: true });
  } catch (err) {
    if (isRevisionConflict(err)) {
      await refreshFeeds({ silent: true });
      toast('Feed revision conflict — refreshed list.', 'warn');
    } else {
      toast(`Delete failed: ${err.message}`, 'danger');
    }
  }
}

function renderFeedsList() {
  const box = $('feeds-list');
  box.replaceChildren();
  if (!state.feeds.length) {
    box.appendChild(
      el('div', { className: 'empty-state' }, [
        el('span', { className: 'small', text: 'No custom indexers configured yet. Add a Torznab, RSS, or Atom feed above.' }),
      ])
    );
    return;
  }

  for (const feed of state.feeds) {
    const id = feed.feed_id || feed.id;
    const enabled = feed.enabled !== false;
    const children = [
      el('div', { className: 'row-between' }, [
        el('div', { className: 'row' }, [
          el('span', { className: 'item-title', text: feed.name || id }),
          el('span', { className: 'pill pill-cobalt', text: (feed.kind || 'torznab').toUpperCase() }),
          el('span', { className: `pill ${enabled ? 'pill-emerald' : 'pill-amber'}`, text: enabled ? 'Enabled' : 'Disabled' }),
          feed.allow_localhost ? el('span', { className: 'pill', text: 'Localhost Allowed' }) : null,
          feed.has_api_key || feed.api_key ? el('span', { className: 'pill', text: 'API Key Set' }) : null,
        ]),
        el('div', { className: 'row' }, [
          el('button', {
            type: 'button',
            className: 'btn btn-sm',
            text: enabled ? 'Disable' : 'Enable',
            onClick: () => toggleFeedEnabled(feed),
          }),
          el('button', {
            type: 'button',
            className: 'btn btn-sm',
            text: 'Edit',
            onClick: () => populateFeedForm(feed),
          }),
          el('button', {
            type: 'button',
            className: 'btn btn-danger btn-sm',
            text: 'Delete',
            onClick: () => {
              state.confirmDeleteFeedId = state.confirmDeleteFeedId === id ? null : id;
              renderFeedsList();
            },
          }),
        ]),
      ]),
      el('div', { className: 'small muted mono', text: feed.url || '' }),
      feed.last_error ? el('div', { className: 'issue-item warning', text: `Last error: ${feed.last_error}` }) : null,
    ];

    if (state.confirmDeleteFeedId === id) {
      children.push(
        el('div', { className: 'inline-panel danger' }, [
          el('span', { className: 'small', text: `Delete indexer "${feed.name || id}"?` }),
          el('div', { className: 'row' }, [
            el('button', {
              type: 'button',
              className: 'btn btn-danger btn-sm',
              text: 'Confirm Delete',
              onClick: () => deleteFeed(feed),
            }),
            el('button', {
              type: 'button',
              className: 'btn btn-ghost btn-sm',
              text: 'Cancel',
              onClick: () => {
                state.confirmDeleteFeedId = null;
                renderFeedsList();
              },
            }),
          ]),
        ])
      );
    }

    box.appendChild(el('article', { className: 'feed-card' }, children));
  }
}

/* ============================================================================
 * EVENT WIRING & INITIALIZATION
 * ========================================================================== */

async function refreshAll({ silent = false, preserveDirty = false } = {}) {
  await Promise.all([
    refreshRuntime({ silent: true }),
    refreshQueue({ silent: true }),
    refreshSettings({ silent: true, preserveDirty }),
    refreshFeeds({ silent: true }),
  ]);
  if (!silent) toast('Synchronized with Rocko Torrent backend.', 'info', 2500);
}

function flushPendingSync() {
  if (!pendingSync || !state.connected || syncInFlight) return;
  if (isUserEditingQueueOrPointer()) return;
  pendingSync = false;
  void runHostSync();
}

async function runHostSync() {
  if (!state.connected) return;
  if (syncInFlight || isUserEditingQueueOrPointer()) {
    pendingSync = true;
    return;
  }
  syncInFlight = true;
  pendingSync = false;
  try {
    await refreshQueue({ silent: true });
    if (state.activeTab === 'settings') {
      await Promise.all([
        refreshSettings({ silent: true, preserveDirty: true }),
        refreshFeeds({ silent: true }),
      ]);
    }
  } finally {
    syncInFlight = false;
    if (pendingSync && !isUserEditingQueueOrPointer()) {
      pendingSync = false;
      void runHostSync();
    }
  }
}

function startAutoRefreshLoop() {
  if (autoRefreshTimer) clearInterval(autoRefreshTimer);
  autoRefreshTimer = setInterval(() => {
    if (!state.connected) return;
    if (state.activeTab !== 'queue') return;
    if (!$('queue-auto-refresh')?.checked) return;
    const hasPendingWork =
      state.queue.active_downloads > 0 ||
      state.queue.active_seeds > 0 ||
      state.queue.torrents.some((t) => ['queued', 'metadata', 'downloading', 'verifying', 'seeding'].includes(t.status));
    if (hasPendingWork) {
      refreshQueue({ silent: true });
    }
  }, AUTO_REFRESH_MS);
}

function wireEvents() {
  setupTabs();

  $('btn-dismiss-banner').addEventListener('click', () => showBanner(''));
  $('btn-global-refresh').addEventListener('click', () => {
    host?.requestState();
    refreshAll({ preserveDirty: true });
  });
  $('btn-jump-add').addEventListener('click', () => {
    switchTab('add');
    $('add-source-input').focus();
  });

  // Discover & Search
  $('search-form').addEventListener('submit', runSearch);
  for (const chip of document.querySelectorAll('.chip[data-source]')) {
    chip.addEventListener('click', () => {
      const src = chip.dataset.source;
      if (state.searchSources.has(src)) {
        state.searchSources.delete(src);
        chip.setAttribute('aria-pressed', 'false');
      } else {
        state.searchSources.add(src);
        chip.setAttribute('aria-pressed', 'true');
      }
    });
  }

  $('pirateface-form').addEventListener('submit', (e) => {
    e.preventDefault();
    lookupPiratefaceRepo();
  });
  $('btn-pf-close').addEventListener('click', () => {
    state.piratefaceData = null;
    renderPiratefaceCard();
  });
  $('btn-pf-add-now').addEventListener('click', () => {
    const pf = state.piratefaceData;
    if (!pf) return;
    quickAddItem(
      {
        title: pf.repo_id,
        repo_id: pf.repo_id,
        magnet: pf.magnet,
        torrent_url: pf.torrent_url,
        source: 'pirateface',
        category: 'model',
      },
      $('btn-pf-add-now')
    );
  });
  $('btn-pf-configure').addEventListener('click', () => {
    const pf = state.piratefaceData;
    if (!pf) return;
    // The repo source keeps the SHA-256 manifest and file list; a bare magnet drops both.
    const spec = pf.repo_id
      ? { source_type: 'pirateface', value: pf.repo_id }
      : pf.magnet
      ? { source_type: 'magnet', value: pf.magnet }
      : { source_type: 'torrent_url', value: pf.torrent_url };
    sendToAddTab(spec, 'model');
  });

  // Add Torrent / Magnet (Standalone)
  populateDestinationPresets($('add-category').value);

  $('add-source-input').addEventListener('input', () => {
    if ($('add-source-input').value.trim() && state.uploadedFile) {
      clearUploadedFile();
    }
    updateDetectedSourceBadge();
  });
  $('add-source-type').addEventListener('change', updateDetectedSourceBadge);
  $('btn-parse-preview').addEventListener('click', runParsePreview);
  $('btn-add-clear').addEventListener('click', resetAddForm);

  // Dropzone & File Picker
  const dropzone = $('torrent-dropzone');
  const fileInput = $('add-file-input');
  dropzone.addEventListener('click', () => fileInput.click());
  dropzone.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      fileInput.click();
    }
  });
  fileInput.addEventListener('change', () => {
    const file = fileInput.files && fileInput.files[0];
    if (file) handleTorrentFileSelection(file);
  });
  dropzone.addEventListener('dragover', (e) => {
    e.preventDefault();
    dropzone.classList.add('drag-over');
  });
  dropzone.addEventListener('dragleave', () => {
    dropzone.classList.remove('drag-over');
  });
  dropzone.addEventListener('drop', (e) => {
    e.preventDefault();
    dropzone.classList.remove('drag-over');
    const file = e.dataTransfer?.files?.[0];
    if (file) handleTorrentFileSelection(file);
  });
  $('btn-clear-file').addEventListener('click', () => {
    clearUploadedFile();
    state.preview = null;
    state.previewFiles = [];
    renderPreview();
  });

  // Destination & Policy
  $('add-category').addEventListener('change', () => {
    state.categoryTouched = true;
    populateDestinationPresets($('add-category').value);
  });
  $('add-preset').addEventListener('change', () => {
    if ($('add-preset').value === 'custom') {
      $('add-dest-dir').focus();
    } else {
      $('add-dest-dir').value = '';
    }
  });
  $('add-dest-dir').addEventListener('input', () => {
    if ($('add-dest-dir').value.trim()) {
      $('add-preset').value = 'custom';
    }
  });
  for (const r of document.querySelectorAll('input[name="add-seeding-policy"]')) {
    r.addEventListener('change', () => setAddPolicyUI(r.value));
  }

  // Preview file checkboxes
  $('btn-files-all').addEventListener('click', () => {
    const filter = state.previewFilter.trim().toLowerCase();
    for (const f of state.previewFiles) {
      if (!filter || f.path.toLowerCase().includes(filter)) f.checked = true;
    }
    renderPreviewFileList();
  });
  $('btn-files-none').addEventListener('click', () => {
    const filter = state.previewFilter.trim().toLowerCase();
    for (const f of state.previewFiles) {
      if (!filter || f.path.toLowerCase().includes(filter)) f.checked = false;
    }
    renderPreviewFileList();
  });
  $('preview-file-filter').addEventListener('input', (e) => {
    state.previewFilter = e.target.value || '';
    renderPreviewFileList();
  });

  $('btn-run-preflight').addEventListener('click', () => runPreflight());
  $('btn-start-download').addEventListener('click', () => submitAddTorrent(true));
  $('btn-add-paused').addEventListener('click', () => submitAddTorrent(false));

  // Queue & Seeding
  for (const chip of document.querySelectorAll('#queue-status-filters .chip')) {
    chip.addEventListener('click', () => {
      const val = chip.dataset.status || '';
      state.queue.status_filter = val;
      state.queue.offset = 0;
      for (const c of document.querySelectorAll('#queue-status-filters .chip')) {
        c.setAttribute('aria-pressed', (c.dataset.status || '') === val ? 'true' : 'false');
      }
      refreshQueue();
    });
  }
  $('queue-category-filter').addEventListener('change', (e) => {
    state.queue.category_filter = e.target.value || '';
    state.queue.offset = 0;
    refreshQueue();
  });
  $('btn-gguf-scan')?.addEventListener('click', async () => {
    const path = $('gguf-scan-path')?.value.trim() || '';
    const output = $('gguf-scan-result');
    if (!output) return;
    if (!path) { output.textContent = 'Enter a downloaded GGUF file path.'; return; }
    output.textContent = 'Scanning metadata…';
    try { output.textContent = JSON.stringify(await api('gguf_safety_scan', { path }), null, 2); }
    catch (error) { output.textContent = `Scan failed: ${error.message || 'request error'}`; }
  });
  $('bundle-verify-form')?.addEventListener('submit', runBundleVerify);
  $('btn-queue-refresh').addEventListener('click', () => refreshQueue());
  $('btn-queue-prev').addEventListener('click', () => {
    state.queue.offset = Math.max(0, state.queue.offset - state.queue.limit);
    refreshQueue();
  });
  $('btn-queue-next').addEventListener('click', () => {
    if (state.queue.offset + state.queue.limit < state.queue.total) {
      state.queue.offset += state.queue.limit;
      refreshQueue();
    }
  });

  // Settings & Indexers
  $('settings-form').addEventListener('submit', saveSettings);
  $('btn-settings-reload').addEventListener('click', () => refreshSettings({ preserveDirty: false }));
  $('btn-runtime-refresh').addEventListener('click', () => refreshRuntime());
  $('feed-form').addEventListener('submit', saveFeed);
  $('btn-feed-cancel').addEventListener('click', resetFeedForm);
  $('btn-feeds-reload').addEventListener('click', () => refreshFeeds());

  // Flush queued host.state.changed syncs once pointer drag or inline input focus finishes
  if (typeof document !== 'undefined') {
    document.addEventListener('pointerdown', () => {
      pointerActive = true;
    });
    document.addEventListener('focusout', () => {
      setTimeout(() => flushPendingSync(), 0);
    });
  }
  if (typeof window !== 'undefined') {
    const endPointer = () => {
      pointerActive = false;
      flushPendingSync();
    };
    window.addEventListener('pointerup', endPointer);
    window.addEventListener('pointercancel', endPointer);
    window.addEventListener('blur', endPointer);
  }
}

wireEvents();
startAutoRefreshLoop();

host = connect(APP_ID, {
  onInit: async () => {
    state.connected = true;
    showBanner('');
    try {
      await refreshAll({ silent: true, preserveDirty: false });
    } catch (err) {
      showBanner(`Initialization error: ${err.message}`, 'danger');
    }
  },
  onState: () => runHostSync(),
});
