'use strict';

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const {
  KETTU_PARTITIONS,
  KETTU_STORAGE_TYPES,
  WORKSPACE_ROUTE_HEADER,
  buildKettuLiveUrl,
  kettuPartitionFor,
  kettuRouteHeaderFor,
  resolveKettuRoute,
  syncKettuPartition,
} = require('../src/kettuPartitions');
const {
  configureSessionNetworkLock,
  setUserAgentHeader,
} = require('../src/networkLock');
const { createTabManager } = require('../src/tabManager');

const ORIGIN = 'http://127.0.0.1:18765';
const CONFIG = { origin: ORIGIN, host: '127.0.0.1', port: 18765 };

test('resolveKettuRoute：live URL 映射到对应分区与顶层文档，保留逻辑 URL', () => {
  const personal = resolveKettuRoute(
    `${ORIGIN}/agent-bridge/workspace/live?agent=kettu&scope=personal&mode=web`,
    ORIGIN,
  );
  assert.equal(personal.scope, 'personal');
  assert.equal(personal.partition, KETTU_PARTITIONS.personal);
  assert.equal(personal.documentUrl, `${ORIGIN}/agent-workspace-kettu/`);
  assert.equal(
    personal.logicalUrl,
    `${ORIGIN}/agent-bridge/workspace/live?agent=kettu&scope=personal&mode=web`,
  );
  assert.deepEqual(personal.header, { [WORKSPACE_ROUTE_HEADER]: 'kettu:personal' });

  const shared = resolveKettuRoute(
    `${ORIGIN}/agent-bridge/workspace/live?agent=kettu&scope=shared&mode=web`,
    ORIGIN,
  );
  assert.equal(shared.partition, KETTU_PARTITIONS.shared);
  assert.equal(shared.documentUrl, `${ORIGIN}/agent-workspace-kettu-shared/`);
  assert.deepEqual(shared.header, { [WORKSPACE_ROUTE_HEADER]: 'kettu:shared' });

  const direct = resolveKettuRoute(`${ORIGIN}/agent-workspace-kettu-shared/pair`, ORIGIN);
  assert.equal(direct.scope, 'shared');
  assert.equal(direct.partition, KETTU_PARTITIONS.shared);
  assert.equal(direct.documentUrl, `${ORIGIN}/agent-workspace-kettu-shared/pair`);
  assert.equal(direct.logicalUrl, buildKettuLiveUrl(ORIGIN, 'shared'));

  assert.equal(resolveKettuRoute(`${ORIGIN}/agent-bridge/workspace/live?agent=orca&scope=personal&mode=web`, ORIGIN), null);
  assert.equal(resolveKettuRoute(`${ORIGIN}/agent-workspace-kettu/?x=1`, 'http://other.invalid'), null);
  assert.equal(kettuPartitionFor('shared'), 'persist:agent-bridge-kettu-shared');
  assert.deepEqual(kettuRouteHeaderFor('invalid'), {});
});

test('setUserAgentHeader：Kettu 分区注入路由头，默认分区剥离同名头', () => {
  const withRoute = setUserAgentHeader(
    { 'User-Agent': 'old', cookie: 'a=b' },
    'Chrome/1 AgentBridgeClient/1.0',
    kettuRouteHeaderFor('personal'),
  );
  assert.equal(withRoute['X-AgentBridge-Workspace-Route'], 'kettu:personal');
  assert.equal(withRoute['User-Agent'], 'Chrome/1 AgentBridgeClient/1.0');
  assert.equal(withRoute.cookie, 'a=b');

  const defaultPartition = setUserAgentHeader(
    { 'User-Agent': 'old', 'X-AgentBridge-Workspace-Route': 'kettu:shared' },
    'Chrome/1 AgentBridgeClient/1.0',
  );
  assert.equal(defaultPartition['X-AgentBridge-Workspace-Route'], undefined);
  assert.equal(defaultPartition['User-Agent'], 'Chrome/1 AgentBridgeClient/1.0');
});

function fakeLockSession() {
  let headerHandler = null;
  const session = {
    setProxy: async () => {},
    resolveProxy: async (url) => {
      if (url.startsWith(ORIGIN + '/') || url.startsWith('ws://127.0.0.1:18765/')) return 'DIRECT';
      return 'PROXY 0.0.0.0:0';
    },
    setUserAgent() {},
    setSpellCheckerEnabled() {},
    extensions: { getAllExtensions: () => [] },
    webRequest: {
      onBeforeRequest() {},
      onBeforeSendHeaders(_filter, handler) {
        headerHandler = handler;
      },
    },
  };
  return { session, getHeaderHandler: () => headerHandler };
}

test('configureSessionNetworkLock：Kettu 分区在所有 HTTP/WS 请求注入正确路由头，默认不带', async () => {
  for (const scope of ['personal', 'shared']) {
    const { session, getHeaderHandler } = fakeLockSession();
    await configureSessionNetworkLock({
      session,
      config: CONFIG,
      userAgent: 'Chrome/1 AgentBridgeClient/1.0',
      requestHeaders: kettuRouteHeaderFor(scope),
    });
    const handler = getHeaderHandler();
    assert.ok(handler);
    const result = {};
    handler({ url: `${ORIGIN}/channel`, requestHeaders: { 'User-Agent': 'x', cookie: 'a=b' } }, (value) => {
      Object.assign(result, value);
    });
    assert.equal(result.requestHeaders['X-AgentBridge-Workspace-Route'], `kettu:${scope}`);
    assert.equal(result.requestHeaders.cookie, 'a=b');
  }

  const { session, getHeaderHandler } = fakeLockSession();
  await configureSessionNetworkLock({
    session,
    config: CONFIG,
    userAgent: 'Chrome/1 AgentBridgeClient/1.0',
  });
  const result = {};
  getHeaderHandler()(
    { url: `${ORIGIN}/api/v1/access/me`, requestHeaders: { 'X-AgentBridge-Workspace-Route': 'kettu:personal' } },
    (value) => Object.assign(result, value),
  );
  assert.equal(result.requestHeaders['X-AgentBridge-Workspace-Route'], undefined);
});

test('syncKettuPartition：换号清空分区存储并同步 SSO Cookie，同号不清', async () => {
  const cleared = [];
  const stored = [];
  const kettuSession = {
    clearStorageData: async (options) => cleared.push(options),
    cookies: {
      set: async (cookie) => stored.push(cookie),
    },
  };
  const workspaceSession = {
    cookies: {
      get: async ({ url }) => {
        assert.equal(url, ORIGIN);
        return [
          { name: 'agent_bridge_sso', value: 'token-1', path: '/', httpOnly: true, secure: false, sameSite: 'lax' },
        ];
      },
    },
  };
  const bindings = {};
  const saved = [];
  const clearedFirst = await syncKettuPartition({
    kettuSession,
    workspaceSession,
    config: CONFIG,
    scope: 'personal',
    userId: 'user1',
    bindings,
    onBindingsChange: async (value) => saved.push({ ...value }),
  });
  assert.equal(clearedFirst, true);
  assert.equal(cleared.length, 1);
  assert.deepEqual(cleared[0], { storages: KETTU_STORAGE_TYPES });
  assert.equal(bindings.personal, 'user1');
  assert.equal(saved.length, 1);
  assert.equal(stored[0].name, 'agent_bridge_sso');
  assert.equal(stored[0].value, 'token-1');
  assert.equal(stored[0].httpOnly, true);

  const clearedAgain = await syncKettuPartition({
    kettuSession,
    workspaceSession,
    config: CONFIG,
    scope: 'personal',
    userId: 'user2',
    bindings,
    onBindingsChange: async (value) => saved.push({ ...value }),
  });
  assert.equal(clearedAgain, true);
  assert.equal(cleared.length, 2);
  assert.equal(bindings.personal, 'user2');

  const clearedSame = await syncKettuPartition({
    kettuSession,
    workspaceSession,
    config: CONFIG,
    scope: 'personal',
    userId: 'user2',
    bindings,
    onBindingsChange: async (value) => saved.push({ ...value }),
  });
  assert.equal(clearedSame, false);
  assert.equal(cleared.length, 2);
  assert.equal(stored.length, 3);
});

function makeFakeElectronWebContents() {
  const emitter = new EventEmitter();
  const wc = Object.assign(emitter, {
    debuggerAttached: false,
    loadedUrls: [],
    setUserAgent() {},
    setWebRTCIPHandlingPolicy() {},
    getWebRTCIPHandlingPolicy: () => 'disable_non_proxied_udp',
    setWindowOpenHandler() {},
    insertCSS: async () => 'key',
    executeJavaScript: async () => ({}),
    getURL() {
      return this.loadedUrls.at(-1) || 'about:blank';
    },
    isDestroyed: () => false,
    close() {},
    focus() {},
    stop() {},
    loadURL(url) {
      this.loadedUrls.push(url);
      return Promise.resolve();
    },
    navigationHistory: { canGoBack: () => false, canGoForward: () => false },
    debugger: {
      attached: false,
      attach() {
        this.attached = true;
        wc.debuggerAttached = true;
      },
      isAttached() {
        return this.attached;
      },
      detach() {
        this.attached = false;
        wc.debuggerAttached = false;
      },
      on() {},
      async sendCommand(method) {
        if (method === 'Page.addScriptToEvaluateOnNewDocument') return { identifier: 'script-1' };
        return {};
      },
    },
  });
  return wc;
}

test('tabManager：Kettu live URL 以顶层 WebContentsView 在对应分区加载前缀并持久化逻辑 URL', async () => {
  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ab-kettu-tabs-'));
  const created = [];
  class FakeWebContentsView {
    constructor(options) {
      this.options = options;
      this.webContents = makeFakeElectronWebContents();
      created.push(this);
    }
  }
  const prepared = [];
  const manager = createTabManager({
    app: { getPath: () => tempDir },
    WebContentsView: FakeWebContentsView,
    workspacePartition: 'persist:agent-bridge-workspace',
    config: CONFIG,
    userAgent: 'Chrome/1 AgentBridgeClient/1.0',
    getShellWindow: () => null,
    getContentTop: () => 0,
    onStateChange: () => {},
    onShortcut: () => {},
    prepareKettuTab: async (scope) => {
      prepared.push(scope);
      return { scope };
    },
  });
  const liveUrl = `${ORIGIN}/agent-bridge/workspace/live?agent=kettu&scope=shared&mode=web`;
  const tab = manager.createTab(liveUrl, { activate: true });
  assert.ok(tab);
  await new Promise((resolve) => setTimeout(resolve, 10));

  assert.equal(created[0].options.webPreferences.partition, 'persist:agent-bridge-kettu-shared');
  assert.deepEqual(prepared, ['shared']);
  assert.ok(created[0].webContents.loadedUrls.includes(`${ORIGIN}/agent-bridge/workspace/live?agent=kettu&scope=shared&mode=web`) === false);
  assert.ok(created[0].webContents.loadedUrls.includes(`${ORIGIN}/agent-workspace-kettu-shared/`));
  assert.equal(tab.logicalUrl, liveUrl);
  assert.equal(tab.kettuScope, 'shared');

  tab.initializing = false;
  tab.view.webContents.loadedUrls.push(`${ORIGIN}/agent-workspace-kettu-shared/`);
  tab.view.webContents.emit('did-stop-loading');
  const saved = JSON.parse(fs.readFileSync(path.join(tempDir, 'tabs.json'), 'utf8'));
  assert.deepEqual(saved.tabs, [liveUrl]);

  manager.shutdown();
  fs.rmSync(tempDir, { recursive: true, force: true });
});

test('Kettu 标签刷新前校验平台会话与工作台授权，拒绝时不重载', async () => {
  const calls = [];
  const setup = ({ status = 'valid', access = 'allowed' } = {}) => {
    calls.length = 0;
    const manager = createTabManager({
      app: { getPath: () => os.tmpdir() },
      WebContentsView: class FakeView {},
      workspacePartition: 'persist:agent-bridge-workspace',
      config: CONFIG,
      userAgent: 'Chrome/1 AgentBridgeClient/1.0',
      getShellWindow: () => null,
      getContentTop: () => 0,
      onStateChange: () => {},
      onShortcut: () => {},
      async checkSession() {
        calls.push('me');
        return status;
      },
      async checkKettuRefreshAccess(scope) {
        calls.push(`access:${scope}`);
        return access;
      },
      async prepareKettuTab(scope) {
        calls.push(`prepare:${scope}`);
      },
      onRefreshDenied: result => calls.push(result),
    });
    const webContents = {
      getURL: () => `${ORIGIN}/agent-workspace-kettu-shared/`,
      reload: () => calls.push('reload'),
    };
    manager.tabs.push({
      id: 1,
      destroyed: false,
      attached: false,
      kettuScope: 'shared',
      logicalUrl: `${ORIGIN}/agent-bridge/workspace/live?agent=kettu&scope=shared&mode=web`,
      webRtcGuardInstalled: true,
      guard: { isAttached: () => true },
      view: { webContents },
    });
    manager.activateTab(1);
    return manager;
  };

  await setup().reloadActive();
  assert.deepEqual(calls, ['me', 'access:shared', 'prepare:shared', 'reload']);

  await setup({ status: 'expired' }).reloadActive();
  assert.deepEqual(calls, ['me', 'reenter']);

  await setup({ access: 'denied' }).reloadActive();
  assert.deepEqual(calls, ['me', 'access:shared', 'denied']);

  await setup({ access: 'reenter' }).reloadActive();
  assert.deepEqual(calls, ['me', 'access:shared', 'reload']);
});
