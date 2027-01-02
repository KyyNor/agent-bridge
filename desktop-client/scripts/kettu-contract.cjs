'use strict';

// 在临时用户目录中运行无窗口 Electron，使用真实 Chromium 重定向、Cookie、IndexedDB 和 WS 请求。
const { app, session, WebContentsView } = require('electron');
const { execFileSync } = require('node:child_process');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const { setTimeout: sleep } = require('node:timers/promises');
const { createTabManager } = require('../src/tabManager');
const { configureSessionNetworkLock } = require('../src/networkLock');
const { createKettuAccess } = require('../src/kettuAccess');
const { KETTU_PARTITIONS, kettuRouteHeaderFor } = require('../src/kettuPartitions');

const root = path.resolve(__dirname, '../..');
const data = fs.mkdtempSync(path.join(app.getPath('temp'), 'kettu-contract-'));
app.setPath('userData', data);
app.dock?.hide();
const requests = [];
const authorizations = [];
const userAgent = 'Chrome/131 AgentBridgeClient/1.0';
const hostKey = Buffer.alloc(32, 7).toString('base64');
const bootstrap = execFileSync(process.env.PYTHON || path.join(root, '.venv/bin/python'), [
  '-c', 'from agent_bridge.agent_workspace.kettu_injection import build_kettu_bootstrap_html as build; import sys; print(build(host_key=sys.argv[1],prefix="/agent-workspace-kettu"))',
  hostKey,
], { cwd: root, encoding: 'utf8' });

async function run() {
  const record = req => ({
    path: req.url.split('?')[0], route: req.headers['x-agentbridge-workspace-route'],
    cookie: req.headers.cookie, origin: req.headers.origin,
  });
  const frame = '/frame/' + 'J'.repeat(43) + '/';
  const live = '/agent-bridge/workspace/live?agent=kettu&scope=personal&mode=web&profile=plane-a';
  const server = http.createServer(async (req, res) => {
    const request = record(req);
    requests.push(request);
    res.on('finish', () => { request.status = res.statusCode; });
    if (req.url.startsWith('/agent-client/bootstrap')) {
      const user = req.url.endsWith('second') ? 'bob' : 'alice';
      res.writeHead(303, { Location: live, 'Set-Cookie': 'agent_bridge_sso=' + user + '; HttpOnly; Path=/' });
      return res.end();
    }
    const token = /(?:^|; )agent_bridge_sso=(alice2?|bob)(?:;|$)/.exec(req.headers.cookie || '')?.[1];
    const route = req.headers['x-agentbridge-workspace-route'];
    if (!token || !req.headers['user-agent']?.includes('AgentBridgeClient/')) {
      res.writeHead(401);
      return res.end('login required');
    }
    if (req.url.endsWith('/kettu/identity')) {
      return res.end(JSON.stringify({ user_id: req.headers.cookie?.includes('sso=bob') ? 'bob' : 'alice' }));
    }
    if (!['kettu:personal', 'kettu:shared'].includes(route) || req.headers.cookie !== 'agent_bridge_sso=' + token) {
      res.writeHead(403);
      return res.end('invalid partition');
    }
    if (req.url.includes('/authorize?')) {
      let body = '';
      for await (const chunk of req) body += chunk;
      authorizations.push(JSON.parse(body));
      return res.end('{}');
    }
    res.setHeader('Content-Type', 'text/html; charset=utf-8');
    res.setHeader('Cache-Control', 'no-store');
    if (req.url === '/agent-workspace-kettu/') return res.end(bootstrap);
    if (req.url.endsWith('/_ab/pair')) return res.end(JSON.stringify({ payload: 'test' }));
    if (req.url === '/pair') return res.end(`<script>
      const r = indexedDB.open('kettu', 1);
      r.onupgradeneeded = () => r.result.createObjectStore('device');
      r.onsuccess = () => {
        const tx = r.result.transaction('device','readwrite');
        tx.objectStore('device').put({host:{hostKey:new Uint8Array(32).fill(7)}},'this');
        tx.oncomplete = () => { r.result.close(); location.replace('/agent-workspace-kettu/'); };
      };
    </script>`);
    if (req.url === '/' || req.url === '/agent-workspace-kettu-shared/') {
      return res.end(`<script>
        new WebSocket('ws://' + location.host + '/channel');
        onmessage = e => { if (e.origin === 'null') window.frameResult = e.data; };
        </script><iframe sandbox="allow-scripts" src="${frame}"></iframe>`);
    }
    if (req.url === frame) return res.end(`
      <link rel="stylesheet" href="preview.css">
      <script src="preview.js"></script>
      <img id="preview" src="preview.svg">
      <script>
        window.onload = async () => {
          const r = await fetch('${frame}data.json');
          const data = await r.json();
          parent.postMessage({
            status: r.status, value: data.value, script: window.previewScript,
            color: getComputedStyle(document.body).color,
            width: document.getElementById('preview').naturalWidth,
          }, '*');
        };
      </script>`);
    if (req.url === frame + 'preview.css') {
      res.setHeader('Content-Type', 'text/css');
      return res.end('body { color: rgb(12, 34, 56); }');
    }
    if (req.url === frame + 'preview.js') {
      res.setHeader('Content-Type', 'application/javascript');
      return res.end('window.previewScript = "loaded";');
    }
    if (req.url === frame + 'preview.svg') {
      res.setHeader('Content-Type', 'image/svg+xml');
      return res.end('<svg xmlns="http://www.w3.org/2000/svg" width="7" height="5"><rect width="7" height="5"/></svg>');
    }
    if (req.url === frame + 'data.json') {
      assert.equal(req.headers.origin, 'null');
      res.setHeader('Content-Type', 'application/json');
      res.setHeader('Access-Control-Allow-Origin', 'null');
      return res.end(JSON.stringify({ value: 'preview-ok' }));
    }
    res.end('ok');
  });
  server.on('upgrade', (req, socket) => {
    requests.push(record(req));
    socket.end('HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  const origin = 'http://127.0.0.1:' + port;
  const config = { host: '127.0.0.1', port, origin };
  const workspacePartition = 'persist:contract-workspace';
  const workspaceSession = session.fromPartition(workspacePartition);
  const kettuSessions = {};
  await configureSessionNetworkLock({ session: workspaceSession, config, userAgent });
  for (const [scope, name] of Object.entries(KETTU_PARTITIONS)) {
    const target = session.fromPartition(name);
    kettuSessions[scope] = target;
    await configureSessionNetworkLock({ session: target, config, userAgent, requestHeaders: kettuRouteHeaderFor(scope) });
  }
  const tabManager = createTabManager({
    app, WebContentsView, workspacePartition, config, userAgent, getShellWindow: () => null,
    getContentTop: () => 0, onStateChange() {}, onShortcut() {},
    prepareKettuTab: (...args) => access.prepare(...args),
  });
  const bindings = {};
  const access = createKettuAccess({ config, workspaceSession, kettuSessions, tabManager,
    userAgent, bindings, persist: () => true });
  async function until(predicate) {
    for (let i = 0; i < 200; i++) {
      if (await predicate()) return;
      await sleep(50);
    }
    throw new Error(JSON.stringify({ tabs: tabManager.serializeTabs(), requests: requests.map(r => [r.path, r.route]) }));
  }
  try {
    await workspaceSession.cookies.set({ url: origin, name: 'agent_bridge_admin', value: 'test-admin' });
    tabManager.openBootstrapUrl(origin + '/agent-client/bootstrap?ticket=test');
    const seen = scope => ['/channel', frame + 'data.json'].every(url =>
      requests.some(r => r.path === url && r.route === 'kettu:' + scope));
    await until(() => seen('personal'));
    async function checkPreview(contents) {
      await until(() => contents.executeJavaScript('!!window.frameResult'));
      assert.deepEqual(await contents.executeJavaScript('window.frameResult'), {
        status: 200, value: 'preview-ok', script: 'loaded', color: 'rgb(12, 34, 56)', width: 7,
      });
    }
    const first = tabManager.tabs[0].view.webContents;
    await checkPreview(first);
    await workspaceSession.cookies.set({ url: origin, name: 'agent_bridge_sso', value: 'alice2', httpOnly: true });
    await until(() => first.isDestroyed());
    tabManager.createTab(origin + live);
    await until(() => requests.filter(r => r.path === '/').length === 2);
    const renewed = tabManager.tabs.find(tab => tab.kettuScope === 'personal').view.webContents;
    await checkPreview(renewed);
    await renewed.executeJavaScript('window.open(' + JSON.stringify(origin + live.replace('personal', 'shared')) + '); true');
    await until(() => seen('shared'));
    await checkPreview(tabManager.tabs.find(tab => tab.kettuScope === 'shared').view.webContents);
    assert.equal(requests.filter(r => r.path.endsWith('/_ab/pair')).length, 1);
    assert.equal(requests.filter(r => r.path === '/').length, 2);
    assert(!requests.some(r => r.path === '/agent-bridge/workspace/live'));
    assert(requests.filter(r => r.path === frame + 'data.json').every(r => r.origin === 'null' && r.cookie));
    assert(requests.filter(r => r.route).every(r => !r.cookie?.includes('admin')));
    assert.deepEqual(authorizations, [
      { scope: 'personal', profile_key: 'plane-a' },
      { scope: 'personal', profile_key: 'plane-a' }, { scope: 'shared', profile_key: 'plane-a' },
    ]);
    assert.equal(tabManager.loadSavedTabs().length, 2);
    const contents = tabManager.tabs.map(tab => tab.view.webContents);
    tabManager.openBootstrapUrl(origin + '/agent-client/bootstrap?ticket=second');
    await until(() => contents.every(wc => wc.isDestroyed()) && requests.filter(r => r.path === '/').length === 3);
    assert.equal(requests.filter(r => r.path.endsWith('/_ab/pair')).length, 2);
    assert.equal(tabManager.tabs.length, 1);
    assert.equal(bindings.personal, 'bob');
    assert.equal((await kettuSessions.shared.cookies.get({})).length, 0);
    assert.deepEqual((await kettuSessions.personal.cookies.get({})).map(cookie => cookie.value), ['bob']);
    await checkPreview(tabManager.tabs[0].view.webContents);
    for (const file of ['preview.css', 'preview.js', 'preview.svg', 'data.json']) {
      const hits = requests.filter(r => r.path === frame + file);
      assert.deepEqual(hits.map(r => r.status), [200, 200, 200, 200], file);
      assert.deepEqual(hits.map(r => r.route), ['kettu:personal', 'kettu:personal', 'kettu:shared', 'kettu:personal']);
    }
    await workspaceSession.cookies.remove(origin, 'agent_bridge_sso');
    await until(async () => !tabManager.hasKettuTabs() && !bindings.personal &&
      (await kettuSessions.personal.cookies.get({})).length === 0);
    console.log('Electron Kettu 303, IndexedDB, frame, WS routing and account switch passed');
  } finally {
    access.dispose();
    tabManager.shutdown();
    server.close();
  }
}

app.whenReady().then(run).then(() => app.exit(0), error => { console.error(error); app.exit(1); });
app.on('quit', () => fs.rmSync(data, { recursive: true, force: true }));
