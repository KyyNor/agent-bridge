'use strict';

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const {
  KETTU_PARTITIONS,
  KETTU_SSO_COOKIE_NAME,
  KETTU_STORAGE_TYPES,
  WORKSPACE_ROUTE_HEADER,
  authorizeKettuWorkspace,
  buildKettuLiveUrl,
  clearKettuPartitionData,
  kettuPartitionFor,
  kettuRouteHeaderFor,
  resolveKettuRoute,
  syncKettuPartition,
} = require('../src/kettuPartitions');
const {
  configureSessionNetworkLock,
  redactUrlForLog,
  sanitizeUrlForDisplay,
  setUserAgentHeader,
} = require('../src/networkLock');
const { createTabManager, installNavigationGuards } = require('../src/tabManager');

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
  const profiled = resolveKettuRoute(
    `${ORIGIN}/agent-bridge/workspace/live?agent=kettu&scope=shared&mode=web&profile=plane-a`,
    ORIGIN,
  );
  assert.equal(profiled.profileKey, 'plane-a');
  assert.equal(profiled.isWorkspaceLive, true);
  assert.equal(profiled.entryUrl, `${ORIGIN}/agent-workspace-kettu-shared/`);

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

test('syncKettuPartition：换号清空存储/缓存/Cookie，只同步 SSO，不复制管理员 Cookie', async () => {
  const storageClears = [];
  const cacheClears = [];
  const removed = [];
  const stored = [];
  let targetCookies = [
    { name: 'agent_bridge_admin', value: 'must-not-survive' },
    { name: 'agent_bridge_sso', value: 'old-sso' },
  ];
  const kettuSession = {
    clearStorageData: async (options) => storageClears.push(options),
    clearCache: async () => cacheClears.push(true),
    cookies: {
      get: async () => [...targetCookies],
      remove: async (_url, name) => {
        removed.push(name);
        targetCookies = targetCookies.filter((cookie) => cookie.name !== name);
        return true;
      },
      set: async (cookie) => {
        targetCookies.push(cookie);
        stored.push(cookie);
      },
    },
  };
  const workspaceSession = {
    cookies: {
      get: async ({ url }) => {
        assert.equal(url, ORIGIN);
        return [
          { name: 'agent_bridge_admin', value: 'admin-secret', path: '/', httpOnly: true, secure: false },
          { name: 'posthog', value: 'ph', path: '/', httpOnly: false, secure: false },
          { name: KETTU_SSO_COOKIE_NAME, value: 'token-1', path: '/', httpOnly: true, secure: false, sameSite: 'lax' },
        ];
      },
    },
  };
  const bindings = {};
  const saved = [];
  const changed = await syncKettuPartition({
    kettuSession,
    workspaceSession,
    config: CONFIG,
    scope: 'personal',
    userId: 'user1',
    bindings,
    onBindingsChange: async (value) => saved.push({ ...value }),
  });
  assert.equal(changed, true);
  assert.equal(storageClears.length, 1);
  assert.deepEqual(storageClears[0], { storages: KETTU_STORAGE_TYPES });
  assert.equal(cacheClears.length, 1);
  assert.ok(removed.includes('agent_bridge_admin'));
  assert.ok(removed.includes('agent_bridge_sso'));
  assert.equal(bindings.personal, 'user1');
  assert.equal(saved.length, 1);
  assert.equal(stored.length, 1);
  assert.equal(stored[0].name, KETTU_SSO_COOKIE_NAME);
  assert.equal(stored[0].value, 'token-1');
  assert.equal(stored[0].httpOnly, true);
  assert.ok(!stored.some((cookie) => cookie.name === 'agent_bridge_admin' || cookie.name === 'posthog'));

  const changedAgain = await syncKettuPartition({
    kettuSession,
    workspaceSession,
    config: CONFIG,
    scope: 'personal',
    userId: 'user2',
    bindings,
    onBindingsChange: async (value) => saved.push({ ...value }),
  });
  assert.equal(changedAgain, true);
  assert.equal(storageClears.length, 2);
  assert.equal(cacheClears.length, 2);
  assert.equal(bindings.personal, 'user2');

  const same = await syncKettuPartition({
    kettuSession,
    workspaceSession,
    config: CONFIG,
    scope: 'personal',
    userId: 'user2',
    bindings,
    onBindingsChange: async (value) => saved.push({ ...value }),
  });
  assert.equal(same, false);
  assert.equal(storageClears.length, 2);
  assert.equal(cacheClears.length, 2);
  // 同号也会在同步前清理目标分区旧 Cookie，再只写入 SSO
  assert.equal(stored.length, 3);
  assert.ok(!stored.some((cookie) => cookie.name === 'agent_bridge_admin'));
});

test('syncKettuPartition：绑定持久化失败时不保留失败绑定并抛出阻止加载', async () => {
  const kettuSession = {
    clearStorageData: async () => {},
    clearCache: async () => {},
    cookies: {
      get: async () => [],
      remove: async () => true,
      set: async () => {},
    },
  };
  const workspaceSession = {
    cookies: {
      get: async () => [{ name: 'agent_bridge_sso', value: 'token', path: '/', httpOnly: true }],
    },
  };
  const bindings = { personal: 'old-user' };
  await assert.rejects(
    () => syncKettuPartition({
      kettuSession,
      workspaceSession,
      config: CONFIG,
      scope: 'personal',
      userId: 'new-user',
      bindings,
      onBindingsChange: async () => false,
    }),
    /绑定记录/,
  );
  assert.equal(bindings.personal, 'old-user');
});

test('authorizeKettuWorkspace：按 scope 与 profile 调用授权接口并拒绝失败', async () => {
  const calls = [];
  const workspaceSession = {
    fetch: async (url, options) => {
      calls.push({ url, options });
      return {
        ok: true,
        status: 200,
        json: async () => ({ status: 'running', profile_key: 'plane-a' }),
      };
    },
  };
  await authorizeKettuWorkspace({
    workspaceSession,
    config: CONFIG,
    scope: 'shared',
    profileKey: 'plane-a',
  });
  assert.equal(calls.length, 1);
  assert.match(calls[0].url, /\/api\/v1\/agent-workspace\/authorize\?agent=kettu&mode=web$/);
  assert.equal(calls[0].options.method, 'POST');
  assert.deepEqual(JSON.parse(calls[0].options.body), {
    scope: 'shared',
    profile_key: 'plane-a',
  });

  const deniedSession = {
    fetch: async () => ({
      ok: false,
      status: 403,
      json: async () => ({ detail: '当前工作台的能力平面已不可访问' }),
    }),
  };
  await assert.rejects(
    () => authorizeKettuWorkspace({ workspaceSession: deniedSession, config: CONFIG, scope: 'personal', profileKey: '' }),
    /能力平面已不可访问/,
  );
});

test('clearKettuPartitionData：清理存储、缓存与旧 Cookie', async () => {
  const events = [];
  const session = {
    clearStorageData: async (options) => events.push(['storage', options]),
    clearCache: async () => events.push(['cache']),
    cookies: {
      get: async () => [{ name: 'agent_bridge_sso' }, { name: 'agent_bridge_admin' }],
      remove: async (url, name) => events.push(['remove', url, name]),
    },
  };
  await clearKettuPartitionData(session, ORIGIN);
  assert.equal(events.filter((event) => event[0] === 'storage').length, 1);
  assert.equal(events.filter((event) => event[0] === 'cache').length, 1);
  assert.deepEqual(
    events.filter((event) => event[0] === 'remove').map((event) => event[2]),
    ['agent_bridge_sso', 'agent_bridge_admin'],
  );
});

test('配对片段脱敏：/pair# 与 kettu.sh/pair# 不进入日志与展示地址', () => {
  const url = 'https://kettu.sh/pair#TOP_SECRET_PAYLOAD';
  assert.ok(!redactUrlForLog(url).includes('TOP_SECRET_PAYLOAD'));
  assert.ok(!sanitizeUrlForDisplay(url).includes('TOP_SECRET_PAYLOAD'));
  const local = `${ORIGIN}/pair#ANOTHER_SECRET`;
  assert.ok(!redactUrlForLog(local).includes('ANOTHER_SECRET'));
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
    prepareKettuTab: async (route) => {
      prepared.push(route);
      return route;
    },
  });
  const liveUrl = `${ORIGIN}/agent-bridge/workspace/live?agent=kettu&scope=shared&mode=web&profile=plane-a`;
  const tab = manager.createTab(liveUrl, { activate: true });
  assert.ok(tab);
  await new Promise((resolve) => setTimeout(resolve, 10));

  assert.equal(created[0].options.webPreferences.partition, 'persist:agent-bridge-kettu-shared');
  assert.equal(prepared.length, 1);
  assert.equal(prepared[0].scope, 'shared');
  assert.equal(prepared[0].profileKey, 'plane-a');
  assert.equal(tab.kettuProfileKey, 'plane-a');
  assert.ok(created[0].webContents.loadedUrls.includes(liveUrl) === false);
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

test('tabManager：默认分区 bootstrap 303 落地 Kettu live URL 时迁移到 Kettu 分区顶层', async () => {
  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ab-kettu-redirect-'));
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
    prepareKettuTab: async (route, context) => {
      // 模拟 Cookie 通知晚于 303，空白入口必须等待授权，不能与旧页一同销毁。
      assert.equal(context.handoff, true);
      manager.closeKettuTabs(null, true);
      assert.equal(context.isClosed(), false);
      prepared.push(route);
      return route;
    },
  });
  const bootstrapUrl = `${ORIGIN}/agent-client/bootstrap?ticket=ticket-1`;
  const bootstrapTab = manager.createTab(bootstrapUrl, { activate: true });
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.equal(created.length, 1);
  assert.equal(created[0].options.webPreferences.partition, 'persist:agent-bridge-workspace');

  const liveUrl = `${ORIGIN}/agent-bridge/workspace/live?agent=kettu&scope=personal&mode=web&profile=p1`;
  const event = {
    url: liveUrl,
    isMainFrame: true,
    prevented: false,
    preventDefault() {
      this.prevented = true;
    },
  };
  created[0].webContents.emit('will-redirect', event);
  await new Promise((resolve) => setTimeout(resolve, 30));

  assert.equal(event.prevented, true);
  assert.equal(bootstrapTab.destroyed, true);
  assert.equal(created.length, 2);
  assert.equal(created[1].options.webPreferences.partition, 'persist:agent-bridge-kettu-personal');
  assert.equal(prepared.length, 1);
  assert.equal(prepared[0].scope, 'personal');
  assert.equal(prepared[0].profileKey, 'p1');
  assert.ok(
    created[1].webContents.loadedUrls.includes(`${ORIGIN}/agent-workspace-kettu/`),
    JSON.stringify(created[1].webContents.loadedUrls),
  );
  // 文档加载后即使最初来自直达链接，下一次 Cookie 变化也必须销毁。
  assert.equal(manager.closeKettuTabs(null, true), 1);
  manager.shutdown();
  fs.rmSync(tempDir, { recursive: true, force: true });
});

test('Kettu 标签刷新：401 禁止重载，409 重跑授权/同步/引导入口，不直接 reload', async () => {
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
      async prepareKettuTab(route) {
        calls.push(`prepare:${route.scope}:${route.profileKey}`);
      },
      onRefreshDenied: result => calls.push(result),
    });
    const webContents = {
      getURL: () => `${ORIGIN}/agent-workspace-kettu-shared/`,
      reload: () => calls.push('reload'),
      stop: () => calls.push('stop'),
      loadURL: async (url) => calls.push(`load:${url}`),
    };
    manager.tabs.push({
      id: 1,
      destroyed: false,
      attached: false,
      kettuScope: 'shared',
      kettuProfileKey: 'plane-a',
      kettuEntryUrl: `${ORIGIN}/agent-workspace-kettu-shared/`,
      logicalUrl: `${ORIGIN}/agent-bridge/workspace/live?agent=kettu&scope=shared&mode=web&profile=plane-a`,
      webRtcGuardInstalled: true,
      guard: { isAttached: () => true },
      view: { webContents },
    });
    manager.activateTab(1);
    return manager;
  };

  await setup().reloadActive();
  assert.deepEqual(calls, ['me', 'access:shared', 'prepare:shared:plane-a', 'reload']);

  await setup({ status: 'expired' }).reloadActive();
  assert.deepEqual(calls, ['me', 'stop', 'login_expired']);

  await setup({ access: 'reenter' }).reloadActive();
  assert.deepEqual(calls, [
    'me',
    'access:shared',
    'prepare:shared:plane-a',
    `load:${ORIGIN}/agent-workspace-kettu-shared/`,
  ]);

  await setup({ access: 'login_expired' }).reloadActive();
  assert.deepEqual(calls, ['me', 'access:shared', 'stop', 'login_expired']);

  await setup({ access: 'denied' }).reloadActive();
  assert.deepEqual(calls, ['me', 'access:shared', 'denied']);

  await setup({ access: 'unavailable' }).reloadActive();
  assert.deepEqual(calls, ['me', 'access:shared', 'unavailable']);
});

test('导航守卫：bootstrap 303 落地 Kettu live URL 时拦截并交给顶层分区迁移', () => {
  const wc = new EventEmitter();
  wc.setWindowOpenHandler = () => {};
  const handled = [];
  installNavigationGuards({
    webContents: wc,
    config: CONFIG,
    isGuardActive: () => true,
    onKettuLiveNavigation: (url) => {
      handled.push(url);
      return true;
    },
  });
  const liveUrl = `${ORIGIN}/agent-bridge/workspace/live?agent=kettu&scope=personal&mode=web&profile=p1`;
  const event = {
    url: liveUrl,
    isMainFrame: true,
    prevented: false,
    preventDefault() {
      this.prevented = true;
    },
  };
  wc.emit('will-redirect', event);
  assert.equal(event.prevented, true);
  assert.deepEqual(handled, [liveUrl]);
});

test('沙箱补发 SSO 仅限同源、43 字符令牌、无 Cookie 的不透明源请求', async () => {
  const { session, getHeaderHandler } = fakeLockSession();
  let lookups = 0;
  session.cookies = { async get(filter) {
    lookups++;
    assert.equal(filter.name, KETTU_SSO_COOKIE_NAME);
    return [{ name: 'agent_bridge_admin', value: 'admin' }, { name: KETTU_SSO_COOKIE_NAME, value: 'current' }];
  } };
  await configureSessionNetworkLock({
    session, config: CONFIG, userAgent: 'AgentBridgeClient/1', requestHeaders: kettuRouteHeaderFor('shared'),
  });
  const frame = '/frame/' + 'X'.repeat(43) + '/data.json';
  const call = (url, requestHeaders = { Origin: 'null' }, resourceType = 'xhr') =>
    new Promise(resolve => getHeaderHandler()({ url, requestHeaders, resourceType }, resolve));
  for (const url of [ORIGIN + '/api/data', ORIGIN + '/frame/test/data.json',
    ORIGIN + frame.replace('X/', 'XX/'), 'http://127.0.0.1:9876' + frame]) {
    assert.equal((await call(url)).requestHeaders.Cookie, undefined);
  }
  const target = ORIGIN + frame;
  assert.equal((await call(target, { Origin: ORIGIN })).requestHeaders.Cookie, undefined);
  assert.equal((await call(target, { Origin: 'null', cookie: 'keep=1' })).requestHeaders.cookie, 'keep=1');
  assert.equal(lookups, 0);
  const valid = await call(target);
  assert.equal(valid.requestHeaders.Cookie, 'agent_bridge_sso=current');
  assert.equal(valid.requestHeaders.Origin, 'null');
  const types = ['stylesheet', 'script', 'image', 'font', 'media', 'xhr', 'fetch', 'subFrame'];
  for (const type of types) {
    const headers = (await call(target, {}, type)).requestHeaders;
    assert.equal(headers.Cookie, 'agent_bridge_sso=current', type);
    assert.equal(headers.Origin, undefined);
  }
  assert.equal(lookups, 1 + types.length);
});

test('Cookie 变化先关闭双区并清 Cookie，身份查询超时仍完整重置，已在途沙箱请求取消', async () => {
  const { createKettuAccess } = require('../src/kettuAccess');
  const { setPartitionEnabled, sendKettuHeaders } = require('../src/kettuPartitions');
  const calls = [];
  const bindings = { personal: 'alice', shared: 'alice' };
  const cookies = new EventEmitter();
  let rejectIdentity;
  const identity = new Promise((_, reject) => { rejectIdentity = reject; });
  const workspaceSession = { cookies, fetch: () => { calls.push('identity'); return identity; } };
  const kettuSessions = {};
  for (const scope of Object.keys(bindings)) {
    kettuSessions[scope] = {
      clearCache: async () => calls.push('cache:' + scope),
      clearStorageData: async () => calls.push('storage:' + scope),
      cookies: { get: async () => [], remove: async () => calls.push('remove:' + scope) },
    };
  }
  const access = createKettuAccess({
    workspaceSession, kettuSessions, bindings, config: CONFIG, userAgent: 'AgentBridgeClient/1',
    tabManager: { closeKettuTabs() { calls.push('close'); }, hasKettuTabs() { return true; } },
    persist: () => true,
  });
  try {
    const session = kettuSessions.personal;
    setPartitionEnabled(session, true);
    const result = new Promise(resolve => sendKettuHeaders(session, CONFIG, {
      url: ORIGIN + '/frame/' + 'X'.repeat(43) + '/a',
    }, { Origin: 'null' }, resolve));
    cookies.emit('changed', {}, { name: KETTU_SSO_COOKIE_NAME, value: 'new' }, 'explicit', false);
    assert.deepEqual(calls, ['close', 'remove:personal', 'remove:shared']);
    assert.deepEqual(await result, { cancel: true });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(calls.at(-1), 'identity');
    rejectIdentity(new Error('timeout'));
    await new Promise(resolve => setImmediate(resolve));
    for (const scope of ['personal', 'shared']) {
      assert.ok(calls.includes('cache:' + scope) && calls.includes('storage:' + scope));
    }
    assert.deepEqual(bindings, {});
  } finally {
    access.dispose();
  }
});
