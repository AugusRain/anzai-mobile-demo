/*
 * Backend bridge for the prebuilt Anzai mobile demo.
 *
 * The app itself has no fetch() calls: every alert, song, letter and chat
 * message lives in localStorage.  This module adds the missing network edge
 * without rebuilding the bundles:
 *
 *   1. hydrate the local store from GET /api/v1/state before the app boots;
 *   2. push entity-level changes to POST /api/v1/state/sync and poll for
 *      changes made by the other role;
 *   3. route the app's direct provider calls to the server-side AI proxy, so
 *      API keys never live in the browser;
 *   4. keep the UI's AI key field from accepting a key (the server owns it).
 *
 * When the pages are served without a backend (GitHub Pages) there is no
 * meta token and this module exits; the original offline demo keeps working.
 */

const STATE_KEY = 'anzai_leju_frontend_state_v1';
const SYNCED_KEYS = [
  'alerts',
  'songs',
  'pushedSongQueue',
  'chatMessages',
  'memories',
  'letters',
  'moodSummary',
];
const POLL_MS = 5000;
const PUSH_DEBOUNCE_MS = 350;

const meta = (name) => {
  const element = document.querySelector(`meta[name="${name}"]`);
  return element ? element.content : '';
};

const injected =
  window.__ANZAI__ && typeof window.__ANZAI__ === 'object' ? window.__ANZAI__ : {};

const role = meta('anzai-role') || injected.role || '';
const token =
  meta('anzai-session') || injected.token || localStorage.getItem('anzai_token') || '';
const apiBase = (meta('anzai-api-base') || injected.apiBase || '/api/v1').replace(/\/$/, '');
const apiOriginUrl = new URL(apiBase, location.origin);
const apiBasePath = apiOriginUrl.pathname.replace(/\/$/, '');

const origFetch = window.fetch.bind(window);
const origSetItem = Storage.prototype.setItem;
const origRemoveItem = Storage.prototype.removeItem;

let version = 0;
let baseline = null;
let managedAI = null;
let syncing = false;
let again = false;
let disabled = false;
let localEpoch = 0;
let pendingTimer = null;
let pollTimer = null;

const debugLog = (...args) => console.info('[anzai]', ...args);
const clone = (value) => (value === undefined ? undefined : JSON.parse(JSON.stringify(value)));

function snapshotAI(settings) {
  if (!settings) return null;
  return {
    provider: settings.provider,
    baseUrl: settings.baseUrl,
    model: settings.model,
    apiKey: settings.apiKey,
  };
}

function sanitize(state) {
  if (!state || !state.aiSettings || !managedAI) return state;
  Object.assign(state.aiSettings, managedAI);
  return state;
}

function readLocal() {
  try {
    const raw = localStorage.getItem(STATE_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

function writeLocal(state, raw = false) {
  const text = raw ? state : JSON.stringify(state);
  origSetItem.call(localStorage, STATE_KEY, text);
  return text;
}

function pickBaseline(state) {
  const next = {};
  for (const key of SYNCED_KEYS) {
    next[key] = clone(state[key]);
  }
  next.elderName = state.aiSettings ? state.aiSettings.elderName || '' : '';
  return next;
}

async function api(path, options = {}) {
  const headers = {
    Authorization: `Bearer ${token}`,
    ...(options.headers || {}),
  };
  let body = options.body;
  const isBlob = typeof Blob !== 'undefined' && body instanceof Blob;
  if (body !== undefined && !isBlob && typeof body !== 'string') {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(body);
  }
  const controller =
    typeof AbortController !== 'undefined' ? new AbortController() : null;
  const timeout = controller
    ? setTimeout(() => controller.abort(), options.timeoutMs || 15000)
    : null;
  let response;
  try {
    response = await origFetch(apiBase + path, {
      method: options.method || 'GET',
      headers,
      body,
      cache: 'no-store',
      signal: controller ? controller.signal : undefined,
    });
  } finally {
    if (timeout) clearTimeout(timeout);
  }
  const text = await response.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = null;
  }
  if (!response.ok) {
    const error = new Error(
      (data && data.error && data.error.message) || `HTTP ${response.status}`,
    );
    error.status = response.status;
    error.code = data && data.error && data.error.code;
    throw error;
  }
  return data;
}

function byId(list) {
  const map = new Map();
  for (const item of list || []) {
    if (item && item.id) map.set(item.id, item);
  }
  return map;
}

function same(a, b) {
  return JSON.stringify(a) === JSON.stringify(b);
}

function queueKey(entry) {
  return `${entry.songId}\u0000${entry.time || ''}`;
}

function computeChanges(current) {
  if (!baseline || !current) return null;
  const changes = {};

  const baseAlerts = byId(baseline.alerts);
  const createdAlerts = [];
  const updatedAlerts = [];
  for (const alert of current.alerts || []) {
    const base = baseAlerts.get(alert.id);
    if (!base) {
      createdAlerts.push(alert);
    } else if (
      alert.status !== base.status ||
      alert.escalationStage !== base.escalationStage
    ) {
      updatedAlerts.push({
        id: alert.id,
        status: alert.status,
        escalationStage: alert.escalationStage,
      });
    }
  }
  if (createdAlerts.length) changes.alertsCreate = createdAlerts;
  if (updatedAlerts.length) changes.alertsUpdate = updatedAlerts;

  const baseChat = byId(baseline.chatMessages);
  const newChat = [];
  for (const message of current.chatMessages || []) {
    if (!message || baseChat.has(message.id)) continue;
    newChat.push(message);
  }
  if (newChat.length) changes.chatMessages = newChat;

  const baseMemories = byId(baseline.memories);
  const newMemories = [];
  for (const memory of current.memories || []) {
    if (!memory || baseMemories.has(memory.id)) continue;
    newMemories.push(memory);
  }
  if (newMemories.length) changes.memories = newMemories;

  const baseLetters = byId(baseline.letters);
  const newLetters = [];
  const repliedLetters = [];
  for (const letter of current.letters || []) {
    const base = baseLetters.get(letter.id);
    if (!base) {
      newLetters.push(letter);
    } else if (!same(letter.familyReply || null, base.familyReply || null)) {
      repliedLetters.push({ id: letter.id, familyReply: letter.familyReply });
    }
  }
  if (newLetters.length) changes.lettersCreate = newLetters;
  if (repliedLetters.length) changes.lettersReply = repliedLetters;

  const baseSongs = byId(baseline.songs);
  const changedSongs = [];
  for (const song of current.songs || []) {
    const base = baseSongs.get(song.id);
    if (!base) continue;
    if (
      base.pushedBy !== song.pushedBy ||
      base.pushedMessage !== song.pushedMessage ||
      base.pushedAt !== song.pushedAt
    ) {
      changedSongs.push({
        id: song.id,
        pushedBy: song.pushedBy,
        pushedMessage: song.pushedMessage,
        pushedAt: song.pushedAt,
      });
    }
  }
  if (changedSongs.length) changes.songs = changedSongs;

  const baseQueue = new Map();
  for (const entry of baseline.pushedSongQueue || []) {
    baseQueue.set(queueKey(entry), entry);
  }
  const newQueue = [];
  const playedQueue = [];
  for (const entry of current.pushedSongQueue || []) {
    const base = baseQueue.get(queueKey(entry));
    if (!base) {
      newQueue.push(entry);
    } else if (!base.played && entry.played) {
      playedQueue.push({ songId: entry.songId, time: entry.time });
    }
  }
  if (newQueue.length) changes.songPushes = newQueue;
  if (playedQueue.length) changes.queuePlayed = playedQueue;

  if (!same(current.moodSummary || null, baseline.moodSummary || null)) {
    changes.moodSummary = current.moodSummary;
  }

  const name = current.aiSettings ? current.aiSettings.elderName || '' : '';
  if (name !== baseline.elderName) changes.elderName = name;

  return Object.keys(changes).length ? changes : null;
}

async function uploadLetterAudio(changes) {
  if (!changes.lettersCreate) return;
  for (const letter of changes.lettersCreate) {
    if (!letter || typeof letter.audioUrl !== 'string') continue;
    if (!letter.audioUrl.startsWith('blob:')) continue;
    try {
      const blob = await (await origFetch(letter.audioUrl)).blob();
      const result = await api(`/letters/${encodeURIComponent(letter.id)}/audio`, {
        method: 'POST',
        headers: { 'Content-Type': blob.type || 'audio/webm' },
        body: blob,
      });
      if (result && result.url) letter.audioUrl = result.url;
    } catch (error) {
      debugLog('letter audio upload failed:', error.message);
      delete letter.audioUrl;
    }
  }
}

function applyServerState(serverState, nextVersion) {
  const local = readLocal() || {};
  const merged = { ...local };
  for (const key of SYNCED_KEYS) {
    if (Object.prototype.hasOwnProperty.call(serverState, key)) {
      merged[key] = serverState[key];
    }
  }
  const localAI = local.aiSettings || {};
  const serverAI = serverState.aiSettings || {};
  merged.aiSettings = {
    ...localAI,
    ...serverAI,
    voiceReply:
      localAI.voiceReply !== undefined ? localAI.voiceReply : serverAI.voiceReply,
  };
  managedAI = snapshotAI(merged.aiSettings);
  sanitize(merged);
  version = nextVersion;
  baseline = pickBaseline(serverState);
  const serialized = writeLocal(merged);
  try {
    window.dispatchEvent(
      new StorageEvent('storage', {
        key: STATE_KEY,
        newValue: serialized,
        url: location.href,
      }),
    );
  } catch {
    // StorageEvent construction is available in current WebViews; the
    // periodic poll will still update on the next change.
  }
}

function schedulePush(delay = PUSH_DEBOUNCE_MS) {
  if (disabled) return;
  if (pendingTimer !== null) clearTimeout(pendingTimer);
  pendingTimer = window.setTimeout(() => {
    pendingTimer = null;
    push();
  }, delay);
}

async function push() {
  if (disabled) return;
  if (syncing) {
    again = true;
    return;
  }
  const current = readLocal();
  if (!current) return;
  const changes = computeChanges(current);
  if (!changes) return;
  syncing = true;
  const startEpoch = localEpoch;
  try {
    await uploadLetterAudio(changes);
    const result = await api('/state/sync', {
      method: 'POST',
      body: { baseVersion: version, changes },
    });
    if (result && result.state) {
      if (localEpoch === startEpoch) {
        applyServerState(result.state, result.version);
      } else {
        // Newer local changes arrived while this request was in flight; the
        // next push will send them against the new baseline instead of
        // clobbering the local edit.
        version = result.version;
        baseline = pickBaseline(result.state);
      }
    }
  } catch (error) {
    if (error.status === 401) {
      disabled = true;
      debugLog('session expired; reload the page to get a new demo session');
    } else {
      debugLog('state sync failed:', error.message);
    }
  } finally {
    syncing = false;
    if (again || localEpoch !== startEpoch) {
      again = false;
      schedulePush();
    }
  }
}

async function poll() {
  if (disabled || syncing) return;
  if (pendingTimer !== null) return;
  const current = readLocal();
  if (!current) return;
  if (computeChanges(current)) {
    schedulePush();
    return;
  }
  try {
    const data = await api(`/state?since=${version}`);
    if (data && data.upToDate) return;
    if (data && data.state) applyServerState(data.state, data.version);
  } catch (error) {
    if (error.status === 401) {
      disabled = true;
      debugLog('session expired; reload the page to get a new demo session');
    }
  }
}

function installFetchProxy() {
  window.fetch = function (input, init) {
    let target;
    try {
      if (typeof input === 'string') {
        target = new URL(input, location.href);
      } else if (input instanceof URL) {
        target = new URL(input.href);
      } else {
        return origFetch(input, init);
      }
    } catch {
      return origFetch(input, init);
    }

    const sameOrigin = target.origin === location.origin;
    let isAI = sameOrigin && target.pathname.startsWith(`${apiBasePath}/ai/`);
    if (isAI && apiOriginUrl.origin !== location.origin) {
      // Host-served pages can point at a backend on another origin; the AI
      // base URL in the state is path-relative, so move it to the API origin.
      target = new URL(target.pathname + target.search, apiOriginUrl.origin);
    }

    if (!sameOrigin && /\/chat\/completions\/?$/.test(target.pathname)) {
      target = new URL(`${apiBase}/ai/v1/chat/completions`, location.origin);
      isAI = true;
    } else if (!sameOrigin && /:generateContent$/.test(target.pathname)) {
      const match = target.pathname.match(/\/models\/([^/]+):generateContent$/);
      if (match) {
        target = new URL(
          `${apiBase}/ai/gemini/v1beta/models/${match[1]}:generateContent`,
          location.origin,
        );
        isAI = true;
      }
    }

    if (!isAI) return origFetch(input, init);
    const options = init ? { ...init } : {};
    const headers = new Headers(options.headers || {});
    headers.set('Authorization', `Bearer ${token}`);
    options.headers = headers;
    target.searchParams.delete('key');
    return origFetch(target.toString(), options);
  };
}

function installStorageHook() {
  Storage.prototype.setItem = function (key, value) {
    if (this === window.localStorage && key === STATE_KEY) {
      try {
        const parsed = JSON.parse(value);
        sanitize(parsed);
        value = JSON.stringify(parsed);
      } catch {
        // Leave malformed values alone; the app will behave as before.
      }
      const result = origSetItem.call(this, key, value);
      localEpoch += 1;
      schedulePush();
      return result;
    }
    return origSetItem.apply(this, arguments);
  };
  Storage.prototype.removeItem = function (key) {
    const result = origRemoveItem.apply(this, arguments);
    if (this === window.localStorage && key === STATE_KEY) {
      localEpoch += 1;
      schedulePush();
    }
    return result;
  };
}

function maskLegacyKeyField() {
  const placeholder = managedAI && managedAI.apiKey
    ? '已由後端託管，無需填寫'
    : '後端未設定 AI，請聯絡管理員';
  const apply = () => {
    for (const input of document.querySelectorAll('input[placeholder]')) {
      if (!input.placeholder.includes('sk-...')) continue;
      input.disabled = true;
      input.type = 'text';
      input.placeholder = placeholder;
      input.value = placeholder;
      input.title = 'AI 金鑰由後端保管，不再從瀏覽器發出';
    }
    for (const node of document.querySelectorAll('p, small')) {
      if (node.children.length === 0 && node.textContent.includes('金鑰僅存本機')) {
        node.textContent = 'AI 由後端托管：API 金鑰只存在伺服器，不再送入瀏覽器。';
      }
    }
  };
  const observer = new MutationObserver(apply);
  observer.observe(document.documentElement, { childList: true, subtree: true });
  apply();
}

try {
  if (role && token) {
    const data = await api('/state', { timeoutMs: 4000 });
    if (data && data.state) {
      const serverState = data.state;
      const local = readLocal();
      if (
        local &&
        local.aiSettings &&
        typeof local.aiSettings.voiceReply === 'boolean' &&
        serverState.aiSettings
      ) {
        serverState.aiSettings.voiceReply = local.aiSettings.voiceReply;
      }
      version = data.version || 0;
      baseline = pickBaseline(serverState);
      managedAI = snapshotAI(serverState.aiSettings);
      writeLocal(serverState);
      installFetchProxy();
      installStorageHook();
      maskLegacyKeyField();
      pollTimer = window.setInterval(poll, POLL_MS);
      window.__anzaiBridge = {
        role,
        get version() {
          return version;
        },
        get connected() {
          return !disabled;
        },
        push,
        poll,
      };
      debugLog(`connected as ${role}, state version ${version}`);
    }
  }
} catch (error) {
  debugLog('backend unavailable, keeping the offline demo:', error.message);
}

// The app bundle is imported only after the bridge has finished booting.
// That guarantees the app reads the hydrated localStorage state on startup
// (and that the fetch proxy is installed before its first AI call).
const appEntry = meta('anzai-app-entry');
if (appEntry) {
  try {
    await import(appEntry);
  } catch (error) {
    console.error('[anzai] app entry failed to load:', error);
  }
}
