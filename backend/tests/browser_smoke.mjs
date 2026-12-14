#!/usr/bin/env node
/*
 * Browser smoke test for the backend bridge.
 *
 *   node backend/tests/browser_smoke.mjs
 *
 * It starts a fake AI upstream, the Python backend, and headless Chrome, then
 * checks the things unit tests cannot: the prebuilt app hydrates from the
 * server, a family ack reaches SQLite, the elder's chat goes through the
 * server-side AI proxy, and a server-created alert arrives by polling.
 *
 * Requirements: Node 22+ (global WebSocket) and Chrome/Edge/Chromium.
 * Override the browser with CHROME_PATH, or the interpreter with PYTHON.
 * If no browser is found the script reports SKIP and exits 0.
 */

import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(scriptDir, '..', '..');
const backendDir = path.join(repoRoot, 'backend');

const results = [];
const check = (name, ok, detail = '') => {
  results.push({ name, ok: Boolean(ok), detail });
  console.log(`${ok ? 'PASS' : 'FAIL'} ${name}${detail ? ` — ${detail}` : ''}`);
};
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const port = server.address().port;
      server.close(() => resolve(port));
    });
  });
}

async function waitFor(fn, timeout = 8000, interval = 200) {
  const start = Date.now();
  while (Date.now() - start < timeout) {
    try {
      const value = await fn();
      if (value) return value;
    } catch {
      // The page may be mid-navigation; keep polling.
    }
    await sleep(interval);
  }
  throw new Error(`timeout after ${timeout}ms`);
}

function cdpHttp(port, method, urlPath) {
  return new Promise((resolve, reject) => {
    const request = http.request(
      { host: '127.0.0.1', port, method, path: urlPath },
      (response) => {
        let raw = '';
        response.on('data', (chunk) => (raw += chunk));
        response.on('end', () => {
          let body = raw;
          try {
            body = raw ? JSON.parse(raw) : null;
          } catch {
            // Some endpoints return plain text.
          }
          resolve({ status: response.statusCode, body });
        });
      },
    );
    request.on('error', reject);
    request.end();
  });
}

class Page {
  constructor(port, target) {
    this.port = port;
    this.id = target.id;
    this.ws = new WebSocket(target.webSocketDebuggerUrl);
    this.pending = new Map();
    this.seq = 0;
    this.events = [];
    this.ws.onmessage = (event) => {
      const message = JSON.parse(event.data);
      if (message.id && this.pending.has(message.id)) {
        const { resolve, reject } = this.pending.get(message.id);
        this.pending.delete(message.id);
        if (message.error) reject(new Error(JSON.stringify(message.error)));
        else resolve(message.result);
        return;
      }
      if (
        message.method === 'Runtime.exceptionThrown' ||
        message.method === 'Runtime.consoleAPICalled' ||
        message.method === 'Log.entryAdded'
      ) {
        this.events.push(message);
      }
    };
  }

  async ready() {
    await new Promise((resolve, reject) => {
      this.ws.onopen = resolve;
      this.ws.onerror = reject;
    });
    await this.send('Runtime.enable');
    await this.send('Log.enable');
    await this.send('Page.enable');
    return this;
  }

  static async open(port, url) {
    const created = await cdpHttp(port, 'PUT', '/json/new?' + encodeURIComponent(url));
    if (created.status !== 200) {
      throw new Error(`new tab failed: ${created.status}`);
    }
    return new Page(port, created.body).ready();
  }

  send(method, params = {}) {
    return new Promise((resolve, reject) => {
      const id = ++this.seq;
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  async eval(expression) {
    const result = await this.send('Runtime.evaluate', {
      expression,
      awaitPromise: true,
      returnByValue: true,
    });
    if (result.exceptionDetails) {
      throw new Error(
        result.exceptionDetails.exception?.description || result.exceptionDetails.text,
      );
    }
    return result.result?.value;
  }

  problems() {
    return this.events
      .filter((event) => {
        if (event.method === 'Runtime.exceptionThrown') return true;
        if (event.method === 'Runtime.consoleAPICalled') {
          return ['error', 'warning'].includes(event.params.type);
        }
        if (event.method === 'Log.entryAdded') return event.params.entry.level === 'error';
        return false;
      })
      .map((event) => {
        if (event.method === 'Runtime.exceptionThrown') {
          return (
            'exception: ' +
            (event.params.exceptionDetails.exception?.description ||
              event.params.exceptionDetails.text)
          );
        }
        if (event.method === 'Runtime.consoleAPICalled') {
          return (
            'console.' +
            event.params.type +
            ': ' +
            event.params.args.map((arg) => arg.value ?? arg.description).join(' ')
          );
        }
        return 'log: ' + event.params.entry.text;
      });
  }

  async close() {
    try {
      await cdpHttp(this.port, 'GET', `/json/close/${this.id}`);
    } catch {
      // Closing an already-closed tab is fine.
    }
    try {
      this.ws.close();
    } catch {
      // Ignore.
    }
  }
}

function findBrowser() {
  const candidates = [];
  if (process.env.CHROME_PATH) candidates.push(process.env.CHROME_PATH);
  if (process.platform === 'win32') {
    for (const root of [process.env.PROGRAMFILES, process.env['PROGRAMFILES(X86)'], process.env.LOCALAPPDATA]) {
      if (!root) continue;
      candidates.push(
        path.join(root, 'Google', 'Chrome', 'Application', 'chrome.exe'),
        path.join(root, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
      );
    }
  } else if (process.platform === 'darwin') {
    candidates.push(
      '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
      '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
      '/Applications/Chromium.app/Contents/MacOS/Chromium',
    );
  } else {
    for (const name of ['google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser', 'microsoft-edge']) {
      const which = spawnSync('which', [name], { encoding: 'utf8' });
      if (which.status === 0 && which.stdout.trim()) candidates.push(which.stdout.trim());
    }
  }
  return candidates.find((candidate) => candidate && fs.existsSync(candidate)) || null;
}

function stopProcess(child, name) {
  if (!child) return;
  try {
    child.kill();
  } catch {
    // Ignore.
  }
  if (process.platform === 'win32' && child.pid) {
    spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], { stdio: 'ignore' });
  }
}

const browserPath = findBrowser();
if (!browserPath) {
  console.log('SKIP browser smoke test: Chrome/Edge/Chromium not found (set CHROME_PATH).');
  process.exit(0);
}
if (typeof WebSocket === 'undefined' || typeof fetch === 'undefined') {
  console.log('SKIP browser smoke test: Node 22+ is required (global WebSocket/fetch).');
  process.exit(0);
}

const python = process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
const fakeRequests = [];
const fake = http.createServer((request, response) => {
  let raw = '';
  request.on('data', (chunk) => (raw += chunk));
  request.on('end', () => {
    let body = {};
    try {
      body = JSON.parse(raw || '{}');
    } catch {
      body = {};
    }
    fakeRequests.push({
      url: request.url,
      authorization: request.headers.authorization || '',
      body,
    });
    const text = '後端代理回覆：早晨呀婆婆';
    const payload = request.url.includes(':generateContent')
      ? { candidates: [{ content: { role: 'model', parts: [{ text }] } }] }
      : { choices: [{ message: { role: 'assistant', content: text } }] };
    const encoded = JSON.stringify(payload);
    response.writeHead(200, {
      'Content-Type': 'application/json',
      'Content-Length': Buffer.byteLength(encoded),
    });
    response.end(encoded);
  });
});

let backend;
let chrome;
let dataDir;
let profileDir;
let base = '';
let cdpPort = 0;

try {
  await new Promise((resolve, reject) => {
    fake.once('error', reject);
    fake.listen(0, '127.0.0.1', resolve);
  });
  const fakePort = fake.address().port;
  const backendPort = await freePort();
  cdpPort = await freePort();
  dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'anzai-e2e-data-'));
  profileDir = fs.mkdtempSync(path.join(os.tmpdir(), 'anzai-e2e-chrome-'));
  base = `http://127.0.0.1:${backendPort}`;

  backend = spawn(
    python,
    [
      'run.py',
      '--port',
      String(backendPort),
      '--host',
      '127.0.0.1',
      '--data-dir',
      dataDir,
    ],
    {
      cwd: backendDir,
      stdio: ['ignore', 'ignore', 'inherit'],
      env: {
        ...process.env,
        ANZAI_AI_PROVIDER: 'openai_compat',
        ANZAI_AI_BASE_URL: `http://127.0.0.1:${fakePort}/v1`,
        ANZAI_AI_MODEL: 'e2e-model',
        ANZAI_AI_API_KEY: 'e2e-server-key',
        ANZAI_DEMO_AUTO_SESSION: '1',
        ANZAI_PAIR_CODE: 'e2e-pair',
      },
    },
  );

  await waitFor(async () => {
    const response = await fetch(`${base}/api/v1/health`);
    return response.ok;
  }, 10000, 200);
  check('backend boots', true, base);

  chrome = spawn(
    browserPath,
    [
      '--headless=new',
      `--remote-debugging-port=${cdpPort}`,
      `--user-data-dir=${profileDir}`,
      '--no-first-run',
      '--no-default-browser-check',
      '--disable-gpu',
      '--disable-extensions',
      '--autoplay-policy=no-user-gesture-required',
      '--window-size=1280,900',
      'about:blank',
    ],
    { stdio: 'ignore' },
  );
  await waitFor(async () => (await cdpHttp(cdpPort, 'GET', '/json/version')).status === 200, 12000, 200);
  check('headless browser boots', true, browserPath);

  const api = async (urlPath, token, options = {}) => {
    const response = await fetch(base + urlPath, {
      ...options,
      headers: {
        Authorization: `Bearer ${token}`,
        ...(options.headers || {}),
      },
    });
    const text = await response.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      data = null;
    }
    return { status: response.status, data };
  };

  // 1. Family page hydrates from the server, and a UI ack reaches SQLite.
  const family = await Page.open(cdpPort, `${base}/family.html`);
  await waitFor(() => family.eval('!!(window.__anzaiBridge && window.__anzaiBridge.connected)'), 8000);
  await waitFor(() => family.eval("!!document.querySelector('.modern-shell')"), 8000);
  const familyToken = await family.eval(
    "document.querySelector('meta[name=\"anzai-session\"]').content",
  );
  const initial = await family.eval(`(() => {
    const s = JSON.parse(localStorage.getItem('anzai_leju_frontend_state_v1'));
    return { alerts: s.alerts.length, version: window.__anzaiBridge.version };
  })()`);
  const state0 = await api('/api/v1/state', familyToken);
  check('family page hydrates from backend', state0.status === 200 && initial.alerts === state0.data.state.alerts.length, `alerts=${initial.alerts}`);
  const pending = state0.data.state.alerts.find((alert) => alert.status === 'pending');
  if (pending) {
    const clicked = await family.eval(`(() => {
      const button = Array.from(document.querySelectorAll('button')).find((b) => b.innerText.includes(${JSON.stringify(pending.title)}));
      if (!button) return false;
      button.click();
      return true;
    })()`);
    await sleep(400);
    const acked = await family.eval(`(() => {
      const button = Array.from(document.querySelectorAll('button')).find((b) => b.innerText.trim() === '确认接手');
      if (!button) return false;
      button.click();
      return true;
    })()`);
    await waitFor(async () => {
      const current = await api('/api/v1/state', familyToken);
      const alert = current.data.state.alerts.find((item) => item.id === pending.id);
      return alert && alert.status === 'acked';
    }, 6000, 250);
    check('family ack reaches backend', Boolean(clicked && acked), `${pending.id} -> acked`);
  } else {
    check('family ack reaches backend', false, 'seed had no pending alert');
  }

  // 2. Elder page hydrates the server-managed AI settings, then chats through
  //    the fake upstream via the backend proxy.
  const elder = await Page.open(cdpPort, `${base}/elder.html`);
  await waitFor(() => elder.eval('!!(window.__anzaiBridge && window.__anzaiBridge.connected)'), 8000);
  await waitFor(() => elder.eval("!!document.querySelector('.elder-root')"), 8000);
  const elderToken = await elder.eval(
    "document.querySelector('meta[name=\"anzai-session\"]').content",
  );
  const aiSettings = await elder.eval(`(() => {
    const s = JSON.parse(localStorage.getItem('anzai_leju_frontend_state_v1'));
    return { apiKey: s.aiSettings.apiKey, baseUrl: s.aiSettings.baseUrl, model: s.aiSettings.model };
  })()`);
  check(
    'browser never receives the provider key',
    aiSettings.apiKey === 'server-managed' &&
      aiSettings.baseUrl === '/api/v1/ai/v1' &&
      !(await elder.eval("localStorage.getItem('anzai_leju_frontend_state_v1')")).includes('e2e-server-key'),
    JSON.stringify(aiSettings),
  );

  const chatOpened = await elder.eval(`(async () => {
    const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
    const button = Array.from(document.querySelectorAll('button')).find((b) => b.innerText.includes('阿樂陪傾偈'));
    if (!button) return false;
    button.click();
    await wait(500);
    return true;
  })()`);
  const message = '早晨，今日好嗎？';
  const sent = await elder.eval(`(async () => {
    const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
    const input = document.querySelector('input[placeholder*="寫字"]');
    if (!input) return false;
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    setter.call(input, ${JSON.stringify(message)});
    input.dispatchEvent(new Event('input', { bubbles: true }));
    await wait(250);
    const button = Array.from(document.querySelectorAll('button')).find((b) => b.innerText.trim() === '發送');
    if (!button) return false;
    button.click();
    return true;
  })()`);
  await waitFor(async () => fakeRequests.length >= 1, 6000, 150);
  await waitFor(async () => {
    const current = await api('/api/v1/state', elderToken);
    return current.data.state.chatMessages.some((item) => item.text.includes('後端代理回覆'));
  }, 6000, 200);
  const upstreamCall = fakeRequests[0];
  check(
    'elder chat goes through backend AI proxy',
    Boolean(chatOpened && sent) &&
      upstreamCall.authorization === 'Bearer e2e-server-key' &&
      upstreamCall.url === '/v1/chat/completions',
    `system prompt present=${upstreamCall.body.messages?.[0]?.role === 'system'}`,
  );
  check(
    'server prompt is not replaceable by the client',
    upstreamCall.body.messages?.[0]?.role === 'system' &&
      upstreamCall.body.messages[0].content.includes('安在・樂居'),
    'gateway prepends its own system prompt',
  );
  const pageText = await elder.eval('document.body.innerText');
  check('AI reply is rendered', pageText.includes('後端代理回覆'));

  // 3. The settings panel no longer accepts a browser-held API key.
  //    The chat view replaces the home view, so go back home first.
  await elder.eval(`(async () => {
    const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
    const button = Array.from(document.querySelectorAll('button')).find((b) => b.innerText.trim() === '屋企主頁');
    if (button) button.click();
    await wait(500);
  })()`);
  const settingsSelector = `Array.from(document.querySelectorAll('button')).some((b) => ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).includes('家屬代設'))`;
  await waitFor(() => elder.eval(settingsSelector), 3000);
  await elder.eval(`(() => {
    const button = Array.from(document.querySelectorAll('button')).find((b) => ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).includes('家屬代設'));
    if (button) button.click();
  })()`);
  await waitFor(() => elder.eval("document.body.innerText.includes('測試連線')"), 3000);
  const settings = await elder.eval(`(() => ({
    text: document.body.innerText,
    inputs: Array.from(document.querySelectorAll('input')).map((input) => ({
      disabled: input.disabled,
      value: input.value,
      placeholder: input.placeholder,
    })),
  }))()`);
  check(
    'AI key field is disabled and the notice tells the truth',
    settings.text.includes('由後端托管') &&
      settings.inputs.some(
        (input) =>
          input.disabled &&
          (input.value.includes('已由後端') ||
            input.value.includes('server-managed') ||
            input.placeholder.includes('已由後端')),
      ),
  );

  // 4. A server-side alert reaches the already-open family page by polling.
  await elder.close();
  await sleep(300);
  await family.send('Page.bringToFront');
  const crossTitle = 'E2E cross-role alert';
  const created = await api('/api/v1/state/sync', elderToken, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      changes: {
        alertsCreate: [
          {
            id: 'ev-e2e-cross-1',
            title: crossTitle,
            room: 'E2E',
            time: 'now',
            status: 'pending',
            severity: 'high',
            confidence: 0.9,
            escalationStage: 'primary_family',
            summary: 'cross-role poll test',
          },
        ],
      },
    }),
  });
  const arrived = await waitFor(async () => {
    const data = await family.eval(`(() => {
      const s = JSON.parse(localStorage.getItem('anzai_leju_frontend_state_v1'));
      return { hasAlert: s.alerts.some((alert) => alert.id === 'ev-e2e-cross-1'), text: document.body.innerText };
    })()`);
    return data.hasAlert && data.text.includes(crossTitle) ? data : null;
  }, 12000, 250);
  check(
    'server-created alert reaches the open family page',
    created.status === 200 && Boolean(arrived),
    `applied=${JSON.stringify(created.data?.applied || [])}`,
  );

  // 5. No console errors and no hidden horizontal overflow on either page.
  const familyProblems = family.problems();
  const elderProblems = elder.problems();
  check('no browser console errors', familyProblems.length === 0 && elderProblems.length === 0, JSON.stringify([...familyProblems, ...elderProblems]));
  const overflow = await family.eval('document.documentElement.scrollWidth <= window.innerWidth + 1');
  check('family page has no horizontal overflow', overflow === true);
} catch (error) {
  check('browser smoke test completes', false, error.message);
} finally {
  try {
    if (chrome) {
      try {
        const version = await cdpHttp(cdpPort, 'GET', '/json/version');
        const browserWs = new WebSocket(version.body.webSocketDebuggerUrl);
        await new Promise((resolve, reject) => {
          browserWs.onopen = resolve;
          browserWs.onerror = reject;
        });
        browserWs.send(JSON.stringify({ id: 1, method: 'Browser.close' }));
        await sleep(300);
        browserWs.close();
      } catch {
        // Fall through to process cleanup.
      }
    }
  } finally {
    stopProcess(chrome, 'chrome');
    stopProcess(backend, 'backend');
    try {
      if (typeof fake.closeAllConnections === 'function') fake.closeAllConnections();
      await new Promise((resolve) => fake.close(resolve));
    } catch {
      // Ignore.
    }
    for (const dir of [dataDir, profileDir]) {
      if (!dir) continue;
      try {
        fs.rmSync(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
      } catch {
        // Windows can hold Chrome's profile for a moment; a temp dir is fine.
      }
    }
  }
}

const failed = results.filter((result) => !result.ok);
console.log(`\n${results.length} checks, ${failed.length} failed`);
process.exit(failed.length ? 1 : 0);
