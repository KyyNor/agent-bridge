'use strict';

const { restartClient } = require('./restart');

/**
 * 隔离客户端主流程：顶栏壳层 BrowserWindow + 多个 WebContentsView 标签页。
 *
 * 网络锁在 Session 层执行（proxy + webRequest + UA），导航/弹窗/权限/下载在
 * WebContents 层执行；顶栏壳层使用独立本地 Session，不允许任何网络访问。
 */

const fs = require('node:fs');
const path = require('node:path');

const {
  buildUserAgent,
  configureSessionNetworkLock,
  configureDenyAllNetworkLock,
  isShellLocalUrlAllowed,
  guardDownloadEvent,
  verifyDnsLock,
  describeTarget,
  redactUrlForLog,
} = require('./networkLock');
const { createClipboardWatcher } = require('./clipboardWatch');
const { createTabManager } = require('./tabManager');
const { createCompletionNotifications, createCompletionRequest } = require('./completionNotifications');
const {
  KETTU_PARTITIONS,
  kettuRouteHeaderFor,
  syncKettuPartition,
} = require('./kettuPartitions');

const ASSETS_DIR = path.join(__dirname, 'assets');
const APP_ICON_PATHS = {
  light: path.join(ASSETS_DIR, 'icon-light.png'),
  dark: path.join(ASSETS_DIR, 'icon-dark.png'),
};
const SHELL_PARTITION = 'agent-bridge-shell';
const WORKSPACE_PARTITION = 'persist:agent-bridge-workspace';
const TOP_BAR_HEIGHT = 40;
const BLOCK_LOG_LIMIT = 500;
// 剪贴板轮询间隔：不依赖窗口 focus 事件（WebContentsView 获得焦点或同一窗口内复制时
// focus 不会再次触发），同时覆盖从其它应用复制后切回本窗口、以及在客户端内复制两种路径。
const CLIPBOARD_POLL_INTERVAL_MS = 500;
function iconPathForTheme(theme) {
  return theme === 'dark' ? APP_ICON_PATHS.dark : APP_ICON_PATHS.light;
}

function applyThemeIcon(options = {}) {
  const { theme, app, shellWindow, platform = process.platform } = options;
  const iconPath = iconPathForTheme(theme);
  if (platform === 'darwin') {
    if (app && app.dock && typeof app.dock.setIcon === 'function') {
      app.dock.setIcon(iconPath);
    }
    return iconPath;
  }
  if (shellWindow && typeof shellWindow.isDestroyed === 'function' && shellWindow.isDestroyed()) {
    return iconPath;
  }
  if (shellWindow && typeof shellWindow.setIcon === 'function') {
    shellWindow.setIcon(iconPath);
  }
  return iconPath;
}

const ALLOWED_CLIPBOARD_PERMISSIONS = new Set([
  'clipboard-read',
  'clipboard-sanitized-write',
  'deprecated-sync-clipboard-read',
]);

function originOf(value) {
  if (!value) return '';
  try {
    return new URL(String(value)).origin;
  } catch {
    return String(value).replace(/\/+$/, '');
  }
}

function permissionOrigin(details, fallback = '') {
  if (details && details.requestingUrl) return originOf(details.requestingUrl);
  if (details && details.securityOrigin) return originOf(details.securityOrigin);
  return originOf(fallback);
}

async function clipWriteText(clipboardApi, text) {
  const result = clipboardApi.writeText(text);
  if (result && typeof result.then === 'function') await result;
}

function checkClipboardSafely(watcher) {
  if (!watcher) return;
  Promise.resolve(watcher.check()).catch(() => {
    /* 剪贴板读取失败不影响客户端主流程 */
  });
}

/**
 * 禁用默认菜单栏（Windows/Linux）或仅保留无外链的精简菜单（macOS），
 * 避免 Electron 默认 Help 菜单调用外部链接，并消除 Windows 顶部原生菜单条干扰。
 */
function configureApplicationMenu(Menu) {
  if (!Menu || typeof Menu.setApplicationMenu !== 'function') return;
  if (process.platform !== 'darwin') {
    Menu.setApplicationMenu(null);
    return;
  }
  const template = [
    {
      label: 'Agent Bridge 隔离客户端',
      submenu: [{ role: 'hide' }, { role: 'hideOthers' }, { role: 'unhide' }, { type: 'separator' }, { role: 'quit' }],
    },
    {
      label: '编辑',
      submenu: [
        { role: 'undo' },
        { role: 'redo' },
        { type: 'separator' },
        { role: 'cut' },
        { role: 'copy' },
        { role: 'paste' },
        { role: 'selectAll' },
      ],
    },
    {
      label: '窗口',
      submenu: [{ role: 'minimize' }, { role: 'close' }],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

async function startClient(electron, loaded, options = {}) {
  const {
    app,
    BrowserWindow,
    WebContentsView,
    Menu,
    session,
    clipboard: electronClipboard,
    ipcMain,
    nativeTheme,
    Notification,
    net,
  } = electron;
  const clipboardApi = options.clipboard || electronClipboard;
  // 默认亮色：同步 Chromium 的 prefers-color-scheme，让「跟随系统」的工作台页面与外壳一致。
  if (nativeTheme) nativeTheme.themeSource = 'light';
  const config = loaded && loaded.ok ? loaded.config : null;
  const shellDir = path.join(__dirname, 'shell');

  let shellContentTop = TOP_BAR_HEIGHT;
  let blockCount = 0;
  const blockLog = [];
  let stateTimer = null;
  let watcher = null;
  let clipboardTimer = null;
  let agentsMenuWindow = null;
  let startupNotice = '';
  const LOGIN_EXPIRED_MESSAGE = '登录已失效，请回到 Agent Bridge 的 Agent 工作台重新复制隔离客户端链接。';
  const LOGIN_UNAVAILABLE_MESSAGE = '暂时无法确认登录状态，请确认 Agent Bridge 服务可用后重试。';
  let shellWindow = null;
  let shellSession = null;
  let workspaceSession = null;
  let kettuSessions = {};
  const kettuBindings = {};
  let kettuBindingsLoaded = false;
  let userAgent = '';
  let tabManager = null;
  let completionNotifications = null;
  let currentTheme = 'light';

  configureApplicationMenu(Menu);

  function buildState() {
    return {
      mode: config ? 'ready' : 'config-error',
      configPath: loaded ? loaded.configPath : '',
      configError: loaded && !loaded.ok ? loaded.error || '配置无效' : '',
      configExample: loaded && loaded.example ? loaded.example : '',
      server: config
        ? { origin: config.origin, host: config.host, port: config.port }
        : null,
      tabs: tabManager ? tabManager.serializeTabs() : [],
      activeTabId: tabManager ? tabManager.getActiveTabId() : null,
      blockCount,
      recentBlocks: blockLog.slice(-20).reverse(),
    };
  }

  function sendState() {
    if (stateTimer) {
      clearTimeout(stateTimer);
      stateTimer = null;
    }
    if (!shellWindow || shellWindow.isDestroyed()) return;
    const wc = shellWindow.webContents;
    if (wc.isDestroyed()) return;
    wc.send('shell:state', buildState());
  }

  function scheduleState() {
    completionNotifications?.startWhenWorkspaceOpens();
    if (stateTimer) return;
    stateTimer = setTimeout(() => {
      stateTimer = null;
      sendState();
    }, 25);
  }

  function sendNotice(message, noticeOptions = {}) {
    if (!shellWindow || shellWindow.isDestroyed()) return;
    const wc = shellWindow.webContents;
    if (wc.isDestroyed()) return;
    wc.send('shell:notice', {
      message: String(message || ''),
      kind: noticeOptions.kind || 'info',
      duration: Number.isFinite(noticeOptions.duration) ? noticeOptions.duration : 2500,
    });
  }

  async function checkSession() {
    if (!config || !workspaceSession) return 'unavailable';
    try {
      const response = await workspaceSession.fetch(`${config.origin}/api/v1/access/me`, {
        credentials: 'include',
        cache: 'no-store',
        redirect: 'error',
        signal: AbortSignal.timeout(5000),
      });
      if (response.ok) return 'valid';
      if (response.status === 401 || response.status === 403) return 'expired';
    } catch {
      // Keep saved tabs when the server cannot confirm the session.
    }
    return 'unavailable';
  }

  function kettuBindingsPath() {
    return path.join(app.getPath('userData'), 'kettu-partition-bindings.json');
  }

  function loadKettuBindings() {
    if (kettuBindingsLoaded) return;
    kettuBindingsLoaded = true;
    try {
      const raw = fs.readFileSync(kettuBindingsPath(), 'utf8');
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === 'object') {
        for (const scope of ['personal', 'shared']) {
          if (typeof parsed[scope] === 'string') kettuBindings[scope] = parsed[scope];
        }
      }
    } catch {
      /* 首次运行或文件损坏时从空绑定开始，首次打开会清理旧分区存储 */
    }
  }

  function persistKettuBindings() {
    try {
      fs.mkdirSync(app.getPath('userData'), { recursive: true });
      fs.writeFileSync(kettuBindingsPath(), JSON.stringify({ ...kettuBindings }), 'utf8');
    } catch {
      /* 绑定记录写入失败不阻塞打开，下次打开会保守清理该分区存储 */
    }
  }

  async function fetchCurrentUserId() {
    if (!config || !workspaceSession) return '';
    try {
      const response = await workspaceSession.fetch(`${config.origin}/api/v1/access/me`, {
        credentials: 'include',
        cache: 'no-store',
        redirect: 'error',
        signal: AbortSignal.timeout(5000),
      });
      if (!response.ok) return '';
      const payload = await response.json();
      return payload && typeof payload.user_id === 'string' ? payload.user_id : '';
    } catch {
      return '';
    }
  }

  async function prepareKettuTab(scope) {
    if (!config || !kettuSessions[scope]) throw new Error('Kettu 工作台配置无效');
    loadKettuBindings();
    const userId = await fetchCurrentUserId();
    if (!userId) throw new Error(LOGIN_EXPIRED_MESSAGE);
    await syncKettuPartition({
      kettuSession: kettuSessions[scope],
      workspaceSession,
      config,
      scope,
      userId,
      bindings: kettuBindings,
      onBindingsChange: persistKettuBindings,
    });
    return { scope, userId };
  }

  async function checkKettuRefreshAccess(scope) {
    try {
      const response = await workspaceSession.fetch(
        `${config.origin}/api/v1/agent-workspace/kettu/refresh-access?scope=${scope}`,
        { method: 'POST', credentials: 'include', cache: 'no-store', redirect: 'error',
          signal: AbortSignal.timeout(5000) },
      );
      if (response.status === 204) return 'allowed';
      if (response.status === 409 || response.status === 401) return 'reenter';
      if (response.status === 403) return 'denied';
    } catch {
      // 无法确认权限时不重载 Kettu 内页。
    }
    return 'unavailable';
  }

  async function checkOrcaRefreshAccess(scope) {
    try {
      const response = await workspaceSession.fetch(
        `${config.origin}/api/v1/agent-workspace/orca/refresh-access?scope=${scope}`,
        { method: 'POST', credentials: 'include', cache: 'no-store', redirect: 'error',
          signal: AbortSignal.timeout(5000) },
      );
      if (response.status === 204) return 'allowed';
      if (response.status === 409 || response.status === 401) return 'reenter';
      if (response.status === 403) return 'denied';
    } catch {
      // 无法确认权限时不重载 Orca 内页。
    }
    return 'unavailable';
  }

  async function openAgentTab(agent) {
    const allowed = ['dsh', 'pi', 'dshbot', 'orca', 'kettu'];
    const slug = String(agent || '').toLowerCase();
    if (!allowed.includes(slug)) return { ok: false, error: '不支持的 Coding Agent' };
    if (!config || !tabManager) return { ok: false, error: '配置无效，无法打开工作台' };
    const sessionStatus = await checkSession();
    if (sessionStatus !== 'valid') {
      return { ok: false, error: sessionStatus === 'expired' ? LOGIN_EXPIRED_MESSAGE : LOGIN_UNAVAILABLE_MESSAGE };
    }
    const query = new URLSearchParams({ agent: slug, scope: 'personal', mode: 'web' }).toString();
    tabManager.createTab(`${config.origin}/agent-bridge/workspace/live?${query}`, { activate: true });
    return { ok: true, agent: slug };
  }

  function notifyAgentsMenuState(open) {
    if (!shellWindow || shellWindow.isDestroyed()) return;
    const wc = shellWindow.webContents;
    if (wc.isDestroyed()) return;
    wc.send('shell:agents-menu-state', { open: Boolean(open) });
  }

  function closeAgentsMenu() {
    if (agentsMenuWindow && !agentsMenuWindow.isDestroyed()) {
      agentsMenuWindow.close();
    }
  }

  function showAgentsMenu(anchor) {
    if (!config || !shellWindow || shellWindow.isDestroyed()) return;
    closeAgentsMenu();
    const rect = shellWindow.getContentBounds();
    const width = 220;
    const height = 204;
    const offsetX = Math.max(0, Number(anchor && anchor.x) || 0);
    const offsetY = Math.max(0, Number(anchor && anchor.y) || TOP_BAR_HEIGHT);
    const menuWindow = new BrowserWindow({
      x: Math.round(rect.x + offsetX),
      y: Math.round(rect.y + offsetY),
      width,
      height,
      parent: shellWindow,
      frame: false,
      transparent: true,
      backgroundColor: '#00000000',
      resizable: false,
      movable: false,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      skipTaskbar: true,
      show: false,
      hasShadow: true,
      webPreferences: {
        partition: SHELL_PARTITION,
        preload: path.join(shellDir, 'agents-menu-preload.js'),
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
        spellcheck: false,
        webSecurity: true,
      },
    });
    agentsMenuWindow = menuWindow;
    menuWindow.once('ready-to-show', () => {
      if (agentsMenuWindow !== menuWindow || menuWindow.isDestroyed()) return;
      menuWindow.show();
      notifyAgentsMenuState(true);
    });
    menuWindow.on('blur', () => {
      if (agentsMenuWindow === menuWindow) closeAgentsMenu();
    });
    menuWindow.on('closed', () => {
      if (agentsMenuWindow !== menuWindow) return;
      agentsMenuWindow = null;
      notifyAgentsMenuState(false);
    });
    const theme = nativeTheme && nativeTheme.themeSource === 'dark' ? 'dark' : 'light';
    menuWindow.loadFile(path.join(shellDir, 'agents-menu.html'), { query: { theme } }).catch(() => {
      if (agentsMenuWindow === menuWindow) closeAgentsMenu();
    });
  }

  function addBlock(entry) {
    blockCount += 1;
    const normalized = {
      id: blockCount,
      timestamp: new Date().toISOString(),
      layer: entry.layer || 'unknown',
      method: entry.method || '',
      url: entry.url || '',
      target: entry.target || '(unknown-target)',
    };
    if (entry.resourceType) normalized.resourceType = entry.resourceType;
    blockLog.push(normalized);
    if (blockLog.length > BLOCK_LOG_LIMIT) blockLog.shift();
    scheduleState();
  }

  function openPastePanel() {
    if (!shellWindow || shellWindow.isDestroyed()) return;
    shellWindow.webContents.send('shell:open-paste');
    try {
      shellWindow.focus();
    } catch {
      /* ignore */
    }
  }

  function openAgentsPanel() {
    if (!shellWindow || shellWindow.isDestroyed()) return;
    shellWindow.webContents.send('shell:open-agents');
    try {
      shellWindow.focus();
    } catch {
      /* ignore */
    }
  }

  function handleShortcut(event, input) {
    if (!input || input.type !== 'keyDown') return;
    const ctrl = Boolean(input.control || input.meta);
    const alt = Boolean(input.alt);
    const shift = Boolean(input.shift);
    const key = String(input.key || '').toLowerCase();
    // 使用 Ctrl+Alt+V（macOS Cmd+Alt+V）或 Ctrl+Shift+L 打开顶栏粘贴直达面板，
    // 不劫持 Ctrl+Shift+V，避免与工作台终端/编辑器的纯文本粘贴冲突。
    if ((ctrl && alt && !shift && key === 'v') || (ctrl && shift && !alt && key === 'l')) {
      event.preventDefault();
      openPastePanel();
      return;
    }
    if (!tabManager) return;
    if (ctrl && !shift && key === 't') {
      event.preventDefault();
      openAgentsPanel();
      return;
    }
    if (ctrl && !shift && key === 'w') {
      event.preventDefault();
      const id = tabManager.getActiveTabId();
      if (id != null) tabManager.closeTab(id);
      return;
    }
    if ((ctrl && !shift && key === 'r') || key === 'f5') {
      event.preventDefault();
      tabManager.reloadActive();
      return;
    }
    if (ctrl && key === 'tab') {
      event.preventDefault();
      tabManager.cycleTab(shift ? -1 : 1);
      return;
    }
    if (ctrl && !shift && /^[1-9]$/.test(key)) {
      event.preventDefault();
      const target = tabManager.tabs[Number(key) - 1];
      if (target) tabManager.activateTab(target.id);
    }
  }

  function installPermissionHandlers(sess, allowClipboardForOrigin) {
    const allowed = (permission, origin, requestingOrigin) => {
      if (!ALLOWED_CLIPBOARD_PERMISSIONS.has(permission)) return false;
      if (!allowClipboardForOrigin || !config) return false;
      const resolved = permissionOrigin(origin, requestingOrigin);
      return resolved === config.origin;
    };
    sess.setPermissionRequestHandler((_wc, permission, callback, details) => {
      callback(allowed(permission, details, ''));
    });
    sess.setPermissionCheckHandler((_wc, permission, requestingOrigin, details) => {
      return allowed(permission, details, requestingOrigin);
    });
  }

  function installDownloadHandler(sess) {
    sess.on('will-download', (event, item) => {
      // fail-closed：必须成功读取完整重定向链与当前 URL，且每一项都在白名单内。
      guardDownloadEvent(event, item, config, addBlock);
    });
  }

  function isShellSender(event) {
    return Boolean(
      shellWindow &&
      !shellWindow.isDestroyed() &&
      event &&
      event.sender === shellWindow.webContents,
    );
  }

  function registerIpc() {
    ipcMain.handle('shell:get-state', (event) => {
      if (!isShellSender(event)) throw new Error('未授权的 IPC 调用来源');
      return buildState();
    });
    ipcMain.handle('shell:action', async (event, payload) => {
      if (!isShellSender(event)) throw new Error('未授权的 IPC 调用来源');
      const type = payload && payload.type;
      const data = (payload && payload.payload) || {};
      switch (type) {
        case 'new-tab':
          openAgentsPanel();
          return { ok: true };
        case 'open-agent':
          return await openAgentTab(data.agent);
        case 'set-theme': {
          const theme = data.theme === 'dark' ? 'dark' : 'light';
          currentTheme = theme;
          if (nativeTheme) nativeTheme.themeSource = theme;
          applyThemeIcon({ theme, app, shellWindow, platform: process.platform });
          return { ok: true, theme };
        }
        case 'close-tab':
          if (tabManager) tabManager.closeTab(Number(data.id));
          return { ok: true };
        case 'activate-tab':
          if (tabManager) tabManager.activateTab(Number(data.id));
          return { ok: true };
        case 'reload':
          if (tabManager) tabManager.reloadActive();
          return { ok: true };
        case 'back':
          if (tabManager) tabManager.goBackActive();
          return { ok: true };
        case 'forward':
          if (tabManager) tabManager.goForwardActive();
          return { ok: true };
        case 'open-manual-bootstrap': {
          if (!watcher) return { ok: false, error: '配置无效，无法打开直达链接。' };
          return watcher.submitManual(String(data.text || ''));
        }
        case 'relaunch':
          try {
            await restartClient(app);
            return { ok: true };
          } catch {
            return { ok: false, error: '无法重新启动，请关闭窗口后重新打开客户端。' };
          }
        case 'copy-config-path':
          try {
            await clipWriteText(clipboardApi, String((loaded && loaded.configPath) || ''));
            sendNotice('已复制配置文件路径', { kind: 'info', duration: 2000 });
            return { ok: true };
          } catch {
            return { ok: false, error: '复制失败' };
          }
        case 'quit':
          app.quit();
          return { ok: true };
        default:
          return { ok: false, error: `未知操作：${type}` };
      }
    });
    ipcMain.handle('shell:open-agents-menu', (event, anchor) => {
      if (!isShellSender(event)) throw new Error('未授权的 IPC 调用来源');
      if (!config) return { ok: false, error: '配置无效' };
      showAgentsMenu(anchor);
      return { ok: true };
    });
    ipcMain.on('shell:close-agents-menu', (event) => {
      if (
        agentsMenuWindow &&
        !agentsMenuWindow.isDestroyed() &&
        event.sender === agentsMenuWindow.webContents
      ) {
        closeAgentsMenu();
      }
    });
    ipcMain.handle('shell:agents-menu-choose', async (event, agent) => {
      if (
        !agentsMenuWindow ||
        agentsMenuWindow.isDestroyed() ||
        event.sender !== agentsMenuWindow.webContents
      ) {
        throw new Error('未授权的 IPC 调用来源');
      }
      const result = await openAgentTab(agent);
      closeAgentsMenu();
      if (!result.ok && result.error) {
        sendNotice(result.error, { kind: 'error', duration: 6000 });
      }
      return result;
    });
    ipcMain.on('shell:set-content-top', (event, value) => {
      if (!isShellSender(event)) return;
      const numeric = Number(value);
      if (!Number.isFinite(numeric)) return;
      shellContentTop = Math.max(0, Math.min(1200, Math.round(numeric)));
      if (tabManager) tabManager.layout();
    });
  }

  // -- 初始化顺序 --
  // 启动前完成 DNS 零解析运行时自检；失败直接抛错，由主进程 fail-closed 退出。
  await verifyDnsLock(session, config);
  userAgent = buildUserAgent(session.defaultSession.getUserAgent());
  app.userAgentFallback = userAgent;
  workspaceSession = session.fromPartition(WORKSPACE_PARTITION);

  const hideWindow = options.hideWindow === true;
  shellWindow = new BrowserWindow({
    width: 1440,
    height: 920,
    minWidth: 1024,
    minHeight: 640,
    backgroundColor: '#f1f4f9',
    autoHideMenuBar: true,
    show: false,
    title: '智能中枢 Agent 客户端',
    icon: iconPathForTheme(currentTheme),
    webPreferences: {
      partition: SHELL_PARTITION,
      preload: path.join(shellDir, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
      webSecurity: true,
    },
  });
  shellSession = shellWindow.webContents.session;
  applyThemeIcon({ theme: currentTheme, app, shellWindow, platform: process.platform });

  // 壳层 Session：仅允许加载本地壳层文件，禁止任何网络访问。
  await configureSessionNetworkLock({
    session: shellSession,
    config: null,
    onBlock: addBlock,
    allowedPredicate: (url) => isShellLocalUrlAllowed(url, shellDir),
  });
  installPermissionHandlers(shellSession, false);
  installDownloadHandler(shellSession);
  shellWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  const blockShellNavigation = (details, legacyUrl) => {
    const url = (details && details.url) || legacyUrl || '';
    if (isShellLocalUrlAllowed(url, shellDir)) return;
    if (details && typeof details.preventDefault === 'function') details.preventDefault();
    addBlock({
      layer: 'navigation',
      url: redactUrlForLog(url),
      target: describeTarget(url),
    });
  };
  shellWindow.webContents.on('will-navigate', blockShellNavigation);
  shellWindow.webContents.on('will-frame-navigate', blockShellNavigation);
  shellWindow.webContents.on('will-redirect', blockShellNavigation);

  tabManager = createTabManager({
    app,
    WebContentsView,
    workspacePartition: WORKSPACE_PARTITION,
    config,
    userAgent,
    getShellWindow: () => shellWindow,
    getContentTop: () => shellContentTop,
    onBlock: addBlock,
    onStateChange: scheduleState,
    onWorkspaceFrameNavigation: () => completionNotifications?.startWhenWorkspaceOpens(),
    onShortcut: handleShortcut,
    checkSession,
    checkOrcaRefreshAccess,
    checkKettuRefreshAccess,
    prepareKettuTab,
    onRefreshDenied: status => sendNotice(
      status === 'denied' ? '当前工作台已不可访问，请从工作台入口重新进入。'
        : '暂时无法确认工作台访问权限，请稍后重试。',
      { kind: 'error', duration: 6000 },
    ),
  });

  kettuSessions = {
    personal: session.fromPartition(KETTU_PARTITIONS.personal),
    shared: session.fromPartition(KETTU_PARTITIONS.shared),
  };

  if (config) {
    await configureSessionNetworkLock({
      session: workspaceSession,
      config,
      userAgent,
      onBlock: addBlock,
    });
    await configureSessionNetworkLock({
      session: session.defaultSession,
      config,
      userAgent,
      onBlock: addBlock,
    });
    for (const scope of ['personal', 'shared']) {
      // 每个 Kettu 分区复用完整四层网络锁，并只在发往目标源的请求上注入
      // 确定性路由头；默认分区不传 requestHeaders，且统一剥离同名头。
      await configureSessionNetworkLock({
        session: kettuSessions[scope],
        config,
        userAgent,
        onBlock: addBlock,
        requestHeaders: kettuRouteHeaderFor(scope),
      });
      installPermissionHandlers(kettuSessions[scope], true);
      installDownloadHandler(kettuSessions[scope]);
    }
    installPermissionHandlers(workspaceSession, true);
    installPermissionHandlers(session.defaultSession, true);
    installDownloadHandler(workspaceSession);
    installDownloadHandler(session.defaultSession);
    if (process.platform === 'win32') {
      completionNotifications = createCompletionNotifications({
        Notification, origin: config.origin,
        request: createCompletionRequest({ WebSocket: net.WebSocket, session: workspaceSession, origin: config.origin }),
        getWindow: () => shellWindow, tabs: tabManager, icon: APP_ICON_PATHS.light,
        onUnavailable: () => sendNotice('此工作台会话暂不可访问，请确认登录状态。', { kind: 'error' }),
      });
    }
    watcher = createClipboardWatcher({
      clipboard: clipboardApi,
      allowedOrigin: config.origin,
      onOpen: ({ url }) => {
        tabManager.openBootstrapUrl(url);
      },
      onNotice: (message, noticeOptions) => sendNotice(message, noticeOptions),
    });
  } else {
    await configureDenyAllNetworkLock({
      session: workspaceSession,
      userAgent,
      onBlock: addBlock,
    });
    await configureDenyAllNetworkLock({
      session: session.defaultSession,
      userAgent,
      onBlock: addBlock,
    });
    for (const scope of ['personal', 'shared']) {
      await configureDenyAllNetworkLock({
        session: kettuSessions[scope],
        userAgent,
        onBlock: addBlock,
      });
      installPermissionHandlers(kettuSessions[scope], false);
      installDownloadHandler(kettuSessions[scope]);
    }
    installPermissionHandlers(workspaceSession, false);
    installPermissionHandlers(session.defaultSession, false);
    installDownloadHandler(workspaceSession);
    installDownloadHandler(session.defaultSession);
  }

  registerIpc();
  shellWindow.webContents.on('before-input-event', handleShortcut);
  shellWindow.on('focus', () => {
    checkClipboardSafely(watcher);
  });
  shellWindow.on('resize', () => tabManager.layout());
  shellWindow.on('closed', () => {
    completionNotifications?.stop();
    closeAgentsMenu();
    shellWindow = null;
  });
  shellWindow.on('resize', () => closeAgentsMenu());
  shellWindow.on('move', () => closeAgentsMenu());

  await shellWindow.loadFile(path.join(shellDir, 'index.html'));
  if (!hideWindow) shellWindow.show();

  if (config) {
    const saved = tabManager.loadSavedTabs();
    if (saved.length) {
      const sessionStatus = await checkSession();
      if (sessionStatus === 'valid') {
        for (const url of saved) tabManager.createTab(url, { activate: false });
        tabManager.activateTab(tabManager.tabs[0].id);
      } else {
        if (sessionStatus === 'expired') tabManager.clearSavedTabs();
        startupNotice = sessionStatus === 'expired' ? LOGIN_EXPIRED_MESSAGE : LOGIN_UNAVAILABLE_MESSAGE;
      }
    }
  }
  sendState();
  if (startupNotice) {
    sendNotice(startupNotice, { kind: 'error', duration: 12000 });
  }

  if (watcher) {
    // 首次窗口就绪时检查一次剪贴板，随后持续轮询；focus 事件也会触发检查（已消费票据按 hash 去重）。
    setTimeout(() => checkClipboardSafely(watcher), 120);
    clipboardTimer = setInterval(() => checkClipboardSafely(watcher), CLIPBOARD_POLL_INTERVAL_MS);
  }

  return {
    config,
    loaded,
    userAgent,
    shellWindow,
    workspaceSession,
    shellSession,
    kettuSessions,
    tabs: tabManager.tabs,
    getActiveTab: tabManager.getActiveTab,
    createTab: tabManager.createTab,
    closeTab: tabManager.closeTab,
    activateTab: tabManager.activateTab,
    openBootstrapUrl: tabManager.openBootstrapUrl,
    getBlockLog: () => blockLog.slice(),
    getBlockCount: () => blockCount,
    getState: buildState,
    getCurrentTheme: () => currentTheme,
    getThemeIconPath: () => iconPathForTheme(currentTheme),
    checkClipboard: () => (watcher ? watcher.check() : Promise.resolve(null)),
    submitManual: (text) =>
      watcher
        ? watcher.submitManual(text)
        : Promise.resolve({ ok: false, error: '配置无效，无法打开直达链接。' }),
    layout: tabManager.layout,
    sendNotice,
    getAgentsMenuWindow: () => agentsMenuWindow,
    async shutdown() {
      if (stateTimer) clearTimeout(stateTimer);
      if (clipboardTimer) clearInterval(clipboardTimer);
      clipboardTimer = null;
      closeAgentsMenu();
      tabManager.shutdown();
      if (shellWindow && !shellWindow.isDestroyed()) shellWindow.destroy();
    },
  };
}

module.exports = {
  startClient,
  TOP_BAR_HEIGHT,
  SHELL_PARTITION,
  WORKSPACE_PARTITION,
  APP_ICON_PATHS,
  iconPathForTheme,
  applyThemeIcon,
};
