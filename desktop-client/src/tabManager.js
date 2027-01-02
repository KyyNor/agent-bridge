'use strict';

/**
 * 工作台 WebContentsView 多标签页管理与 L3 导航/弹窗守卫。
 *
 * 与顶栏壳层解耦：只负责标签生命周期、bounds 布局同步、持久化与导航/重定向/新窗口拦截。
 */

const fs = require('node:fs');
const path = require('node:path');
const { orcaRefreshTarget, refreshPairedOrca } = require('./orcaRefresh');
const { kettuPrefixFor, resolveKettuRoute } = require('./kettuPartitions');

const {
  isUrlAllowed,
  describeTarget,
  redactUrlForLog,
  sanitizeUrlForDisplay,
} = require('./networkLock');

const MAX_STORED_TABS = 20;
const WEBRTC_GUARD_MARKER = '__agentBridgeClientGuard';

/**
 * 注入全部帧/worker 主世界的 WebRTC 封堵脚本：在页面脚本执行前移除
 * RTCPeerConnection / RTCDataChannel / getUserMedia / mediaDevices 等入口，
 * 并写入不可伪造的守卫标记供 E2E 验证“脚本先于页面执行”。
 */
const WEBRTC_BLOCK_SCRIPT = `(() => {
  const g = typeof globalThis !== 'undefined' ? globalThis : self;
  const kill = (target, prop) => {
    try {
      Object.defineProperty(target, prop, { value: undefined, writable: false, configurable: false });
    } catch (error) {}
  };
  for (const name of [
    'RTCPeerConnection',
    'webkitRTCPeerConnection',
    'RTCDataChannel',
    'RTCSessionDescription',
    'RTCIceCandidate',
  ]) {
    kill(g, name);
    try { if (typeof window !== 'undefined' && window !== g) kill(window, name); } catch (error) {}
  }
  try {
    if (typeof Navigator !== 'undefined' && Navigator.prototype) {
      for (const name of ['getUserMedia', 'webkitGetUserMedia', 'mozGetUserMedia']) {
        kill(Navigator.prototype, name);
      }
      Object.defineProperty(Navigator.prototype, 'mediaDevices', {
        get: () => undefined,
        configurable: false,
      });
    }
  } catch (error) {}
  try {
    if (typeof MediaDevices !== 'undefined' && MediaDevices.prototype) {
      kill(MediaDevices.prototype, 'getUserMedia');
    }
  } catch (error) {}
  try {
    if (g.navigator) {
      kill(g.navigator, 'getUserMedia');
      try {
        Object.defineProperty(g.navigator, 'mediaDevices', { get: () => undefined, configurable: false });
      } catch (error) {}
    }
  } catch (error) {}
  try {
    Object.defineProperty(g, ${JSON.stringify(WEBRTC_GUARD_MARKER)}, {
      value: 1,
      writable: false,
      configurable: false,
      enumerable: false,
    });
  } catch (error) {}
})();`;

function assertWebRtcPolicy(webContents) {
  if (typeof webContents.setWebRTCIPHandlingPolicy !== 'function') {
    throw new Error('当前 Electron 环境不支持 setWebRTCIPHandlingPolicy');
  }
  if (typeof webContents.getWebRTCIPHandlingPolicy !== 'function') {
    throw new Error('当前 Electron 环境缺少 getWebRTCIPHandlingPolicy 校验接口');
  }
  webContents.setWebRTCIPHandlingPolicy('disable_non_proxied_udp');
  const actual = webContents.getWebRTCIPHandlingPolicy();
  if (actual !== 'disable_non_proxied_udp') {
    throw new Error(`WebRTC 原生策略未生效（当前 ${actual}）`);
  }
}

/**
 * 安装 WebRTC 双重守卫：Electron 原生 WebRTC IP 策略 + CDP 全 target 注入。
 * 覆盖主帧/子帧/独立 OOPIF/worker/新 target；任一步失败或 debugger 被 detach 都立即
 * 触发 onFailure（由调用方 fail-closed 停止页面）。页面脚本执行前脚本已注入完成。
 */
async function installWebRtcGuard(webContents, options = {}) {
  const onFailure = typeof options.onFailure === 'function' ? options.onFailure : () => {};
  const isDestroyed = typeof options.isDestroyed === 'function' ? options.isDestroyed : () => false;
  assertWebRtcPolicy(webContents);
  const dbg = webContents.debugger;
  if (
    !dbg ||
    typeof dbg.attach !== 'function' ||
    typeof dbg.sendCommand !== 'function' ||
    typeof dbg.on !== 'function'
  ) {
    throw new Error('当前 Electron 环境不支持 debugger 注入');
  }
  if (!dbg.isAttached()) dbg.attach('1.3');
  if (!dbg.isAttached()) throw new Error('debugger 附加失败');

  let failed = false;
  let failedReason = '';
  const failGuard = (reason) => {
    if (failed || isDestroyed()) return;
    failed = true;
    failedReason = String(reason || 'guard-failure');
    try {
      onFailure(failedReason);
    } catch {
      /* ignore */
    }
  };

  dbg.on('detach', (_event, reason) => {
    if (isDestroyed()) return;
    failGuard(`detach:${reason || 'unknown'}`);
  });

  const prepareChildTarget = async (childSessionId, targetInfo) => {
    const type = String((targetInfo && targetInfo.type) || '');
    try {
      await dbg.sendCommand(
        'Target.setAutoAttach',
        { autoAttach: true, waitForDebuggerOnStart: true, flatten: true },
        childSessionId,
      );
    } catch (error) {
      failGuard(`target-auto-attach:${type || 'unknown'}:${error && error.message}`);
      return;
    }
    try {
      if (type === 'page' || type === 'iframe' || type === 'node') {
        const result = await dbg.sendCommand(
          'Page.addScriptToEvaluateOnNewDocument',
          { source: WEBRTC_BLOCK_SCRIPT },
          childSessionId,
        );
        if (!result || !result.identifier) {
          throw new Error('Page.addScriptToEvaluateOnNewDocument 未返回 identifier');
        }
      } else {
        // worker/service_worker 等独立 target：waitForDebuggerOnStart 暂停在脚本执行前，
        // 先在全局移除 WebRTC 入口再恢复，确保 worker 页面脚本前守卫已生效。
        await dbg.sendCommand(
          'Runtime.evaluate',
          { expression: WEBRTC_BLOCK_SCRIPT, awaitPromise: false },
          childSessionId,
        );
      }
    } catch (error) {
      failGuard(`target-inject:${type || 'unknown'}:${error && error.message}`);
      return;
    }
    try {
      await dbg.sendCommand('Runtime.runIfWaitingForDebugger', {}, childSessionId);
    } catch (error) {
      failGuard(`target-resume:${type || 'unknown'}:${error && error.message}`);
    }
  };

  dbg.on('message', (_event, method, params) => {
    if (method !== 'Target.attachedToTarget' || !params || !params.sessionId) return;
    prepareChildTarget(params.sessionId, params.targetInfo || {}).catch((error) => {
      failGuard(`target-prepare:${error && error.message}`);
    });
  });

  try {
    await dbg.sendCommand('Page.enable');
    const scriptResult = await dbg.sendCommand('Page.addScriptToEvaluateOnNewDocument', {
      source: WEBRTC_BLOCK_SCRIPT,
    });
    if (!scriptResult || !scriptResult.identifier) {
      throw new Error('WebRTC 守卫脚本注册失败（缺少 identifier）');
    }
    await dbg.sendCommand('Target.setAutoAttach', {
      autoAttach: true,
      waitForDebuggerOnStart: true,
      flatten: true,
    });
  } catch (error) {
    try {
      if (dbg.isAttached()) dbg.detach();
    } catch {
      /* ignore */
    }
    throw error;
  }
  if (failed) throw new Error(`WebRTC 守卫目标初始化失败：${failedReason}`);
  if (!dbg.isAttached()) throw new Error('debugger 在初始化后意外脱离');
  return {
    isAttached: () => {
      try {
        return dbg.isAttached();
      } catch {
        return false;
      }
    },
    detach: () => {
      try {
        if (dbg.isAttached()) dbg.detach();
      } catch {
        /* ignore */
      }
    },
    failedReason: () => failedReason,
  };
}

/**
 * 导航守卫（主帧 + 子帧 + 重定向 + window.open）：任何非白名单导航一律阻断并记录。
 * 同时要求 WebRTC 守卫已生效；守卫缺失时任何非 about:blank 导航直接 fail-closed。
 */
function installNavigationGuards(options) {
  const {
    webContents,
    config,
    onBlock = () => {},
    onSameOriginOpen = () => {},
    onKettuLiveNavigation = null,
    isGuardActive = null,
    onGuardFailure = null,
  } = options;
  const record = (entry) => {
    try {
      onBlock(entry);
    } catch {
      /* ignore */
    }
  };
  const guardNavigation = (layer, details, legacyUrl, { log = true, fallbackIsMainFrame = true } = {}) => {
    const url = (details && details.url) || legacyUrl || '';
    const guardRequired = typeof isGuardActive === 'function';
    if (guardRequired && url && url !== 'about:blank') {
      let guardOk = false;
      try {
        guardOk = isGuardActive() === true;
      } catch {
        guardOk = false;
      }
      if (!guardOk) {
        if (details && typeof details.preventDefault === 'function') details.preventDefault();
        record({
          layer: 'guard-missing',
          url: redactUrlForLog(url),
          target: describeTarget(url),
        });
        if (typeof onGuardFailure === 'function') {
          try {
            onGuardFailure(url);
          } catch {
            /* ignore */
          }
        }
        return false;
      }
    }
    if (typeof onKettuLiveNavigation === 'function' && isUrlAllowed(url, config) && url !== 'about:blank') {
      const mainFrame =
        details && typeof details.isMainFrame === 'boolean' ? details.isMainFrame : fallbackIsMainFrame;
      if (mainFrame) {
        let intercepted = false;
        try {
          intercepted = onKettuLiveNavigation(url, { layer, details }) === true;
        } catch {
          intercepted = false;
        }
        if (intercepted) {
          if (details && typeof details.preventDefault === 'function') details.preventDefault();
          return false;
        }
      }
    }
    if (isUrlAllowed(url, config)) return true;
    if (details && typeof details.preventDefault === 'function') details.preventDefault();
    if (log) {
      const isMainFrame =
        details && typeof details.isMainFrame === 'boolean' ? details.isMainFrame : fallbackIsMainFrame;
      record({
        layer: isMainFrame || layer !== 'navigation' ? layer : 'frame-navigation',
        url: redactUrlForLog(url),
        target: describeTarget(url),
      });
    }
    return false;
  };

  webContents.on('will-frame-navigate', (details, legacyUrl) => {
    const isMainFrame =
      details && typeof details.isMainFrame === 'boolean' ? details.isMainFrame : true;
    guardNavigation(isMainFrame ? 'navigation' : 'frame-navigation', details, legacyUrl);
  });
  // 兼容兜底：即使 will-frame-navigate 未触发也会阻断主帧导航（不再重复记录，避免一次拦截计两次）。
  webContents.on('will-navigate', (details, legacyUrl) => {
    guardNavigation('navigation', details, legacyUrl, { log: false });
  });
  webContents.on('will-redirect', (details, legacyUrl) => {
    guardNavigation('redirect', details, legacyUrl);
  });
  webContents.setWindowOpenHandler(({ url }) => {
    let sameOrigin = false;
    try {
      const parsed = new URL(url);
      sameOrigin =
        parsed.protocol === 'http:' &&
        !parsed.username &&
        !parsed.password &&
        isUrlAllowed(url, config);
    } catch {
      sameOrigin = false;
    }
    if (sameOrigin) {
      onSameOriginOpen(url);
    } else {
      record({
        layer: 'window-open',
        url: redactUrlForLog(url),
        target: describeTarget(url),
      });
    }
    return { action: 'deny' };
  });
}

function createTabManager(options) {
  const {
    app,
    WebContentsView,
    workspacePartition,
    config,
    userAgent,
    getShellWindow,
    getContentTop,
    onBlock,
    onStateChange,
    onWorkspaceFrameNavigation = () => {},
    onShortcut = () => {},
    checkSession,
    checkOrcaRefreshAccess,
    checkKettuRefreshAccess = async () => 'allowed',
    prepareKettuTab = async () => ({}),
    onRefreshDenied = () => {},
  } = options;

  const tabs = [];
  let activeTabId = null;
  let nextTabId = 1;
  let shuttingDown = false;

  function isWorkbenchLiveUrl(rawUrl) {
    try {
      const parsed = new URL(rawUrl);
      return (
        parsed.origin === config.origin &&
        parsed.pathname === '/agent-bridge/workspace/live'
      );
    } catch {
      return false;
    }
  }

  function activeTab() {
    if (activeTabId == null) return null;
    return tabs.find((tab) => tab.id === activeTabId) || null;
  }

  function layout() {
    const win = getShellWindow();
    if (!win || win.isDestroyed()) return;
    const [width, height] = win.getContentSize();
    const top = Math.max(0, Math.min(getContentTop(), height));
    const tab = activeTab();
    if (!tab || tab.destroyed) return;
    const bounds = {
      x: 0,
      y: top,
      width: Math.max(0, width),
      height: Math.max(0, height - top),
    };
    try {
      tab.view.setBounds(bounds);
    } catch {
      /* 窗口销毁过程中的竞态 */
    }
  }

  function syncViewAttachment() {
    const win = getShellWindow();
    if (!win || win.isDestroyed()) return;
    for (const tab of tabs) {
      if (tab.destroyed) continue;
      const shouldShow = tab.id === activeTabId;
      if (shouldShow && !tab.attached) {
        win.contentView.addChildView(tab.view);
        tab.attached = true;
      } else if (!shouldShow && tab.attached) {
        try {
          win.contentView.removeChildView(tab.view);
        } catch {
          /* ignore */
        }
        tab.attached = false;
      }
    }
    layout();
  }

  function refreshNavState(tab) {
    if (!tab || tab.destroyed) return;
    try {
      const wc = tab.view.webContents;
      if (wc.isDestroyed()) return;
      const history = wc.navigationHistory;
      tab.canGoBack = history.canGoBack();
      tab.canGoForward = history.canGoForward();
    } catch {
      /* ignore */
    }
  }

  function tabUrl(tab) {
    try {
      return tab.view.webContents.getURL();
    } catch {
      return '';
    }
  }

  function isBootstrapUrl(rawUrl) {
    try {
      return new URL(rawUrl).pathname === '/agent-client/bootstrap';
    } catch {
      return false;
    }
  }

  function tabsStorePath() {
    return path.join(app.getPath('userData'), 'tabs.json');
  }

  function persistTabs() {
    if (!config || shuttingDown) return;
    try {
      const urls = tabs
        .map((tab) => (tab.kettuScope ? tab.logicalUrl : tabUrl(tab)))
        .filter(
          (url) =>
            url &&
            !isBootstrapUrl(url) &&
            isWorkbenchLiveUrl(url) &&
            isUrlAllowed(url, config),
        )
        .slice(0, MAX_STORED_TABS);
      fs.mkdirSync(app.getPath('userData'), { recursive: true });
      fs.writeFileSync(tabsStorePath(), JSON.stringify({ tabs: urls }), 'utf8');
    } catch {
      /* 标签持久化失败不阻塞使用 */
    }
  }

  function clearSavedTabs() {
    if (!config) return;
    try {
      fs.mkdirSync(app.getPath('userData'), { recursive: true });
      fs.writeFileSync(tabsStorePath(), JSON.stringify({ tabs: [] }), 'utf8');
    } catch {
      /* 清理失败不影响启动 */
    }
  }

  function loadSavedTabs() {
    if (!config) return [];
    try {
      const payload = JSON.parse(fs.readFileSync(tabsStorePath(), 'utf8'));
      const list = Array.isArray(payload && payload.tabs) ? payload.tabs : [];
      return list
        .filter(
          (url) =>
            typeof url === 'string' &&
            !isBootstrapUrl(url) &&
            isWorkbenchLiveUrl(url) &&
            isUrlAllowed(url, config),
        )
        .slice(0, MAX_STORED_TABS);
    } catch {
      return [];
    }
  }

  const WORKSPACE_WEB_HEADER_CSS = '[data-workspace-live-header]{display:none !important;}';
  const WORKSPACE_PROFILE_PREFIX = '__AB_WORKSPACE_PROFILE__';
  const WORKSPACE_HEADER_MERGE_SCRIPT = `(() => {
    const existing = window.__agentBridgeShellHeaderMerge;
    const state = existing || { lastProfile: null };
    const sync = () => {
      const header = document.querySelector('[data-workspace-live-header]');
      if (!header) return;
      const titleEl = header.querySelector('[data-workspace-live-title]');
      const profileEl = header.querySelector('[data-workspace-live-profile]');
      const title = titleEl ? String(titleEl.textContent || '').trim() : '';
      const profile = profileEl ? String(profileEl.textContent || '').trim() : '';
      if (title && document.title !== title) {
        // 设置 document.title 会改动 <title>，必须值变化时才写入，避免 MutationObserver 自激死循环。
        document.title = title;
      }
      if (state.lastProfile !== profile) {
        state.lastProfile = profile;
        try { console.log(${JSON.stringify(WORKSPACE_PROFILE_PREFIX)} + JSON.stringify({ profile: profile })); } catch (error) {}
      }
    };
    if (existing && typeof existing.sync === 'function') {
      existing.sync();
      return;
    }
    window.__agentBridgeShellHeaderMerge = { sync };
    try {
      const observer = new MutationObserver(sync);
      observer.observe(document.documentElement, { subtree: true, childList: true, characterData: true });
    } catch (error) {
      /* 页面不支持 MutationObserver 时仍执行一次同步 */
    }
    sync();
    setTimeout(sync, 150);
    setTimeout(sync, 600);
  })();`;

  function isWebWorkbenchLiveUrl(rawUrl) {
    try {
      const parsed = new URL(rawUrl);
      return (
        parsed.origin === config.origin &&
        parsed.pathname === '/agent-bridge/workspace/live' &&
        parsed.searchParams.get('mode') === 'web'
      );
    } catch {
      return false;
    }
  }

  /** 隔离客户端内把工作台页自己的白色顶栏收进标签栏：隐藏页内顶栏并把标题同步为标签标题。 */
  function mergeWorkspaceHeaderIntoTabBar(tab) {
    if (!config || !tab || tab.destroyed) return;
    const wc = tab.view.webContents;
    let url = '';
    try {
      url = wc.getURL();
    } catch {
      return;
    }
    if (!isWebWorkbenchLiveUrl(url)) return;
    wc.insertCSS(WORKSPACE_WEB_HEADER_CSS).catch(() => {});
    wc.executeJavaScript(WORKSPACE_HEADER_MERGE_SCRIPT).catch(() => {});
  }

  function handleGuardFailure(tab, reason) {
    if (!tab || tab.destroyed) return;
    tab.webRtcGuardInstalled = false;
    tab.webRtcGuardError = String(reason || 'guard-failure');
    onBlock({
      layer: 'webrtc-guard',
      url: '',
      target: `guard:${tab.webRtcGuardError}`,
    });
    try {
      tab.view.webContents.stop();
    } catch {
      /* ignore */
    }
    closeTab(tab.id);
  }

  function isTabGuardActive(tab) {
    if (!tab || tab.destroyed || !tab.webRtcGuardInstalled || !tab.guard) return false;
    try {
      return tab.guard.isAttached() === true;
    } catch {
      return false;
    }
  }

  async function verifyTabGuard(tab) {
    if (!tab || tab.destroyed || tab.initializing) return;
    if (!isTabGuardActive(tab)) {
      handleGuardFailure(tab, 'guard-inactive');
      return;
    }
    try {
      const state = await tab.view.webContents.executeJavaScript(
        `({ rtc: typeof window.RTCPeerConnection, marker: window[${JSON.stringify(WEBRTC_GUARD_MARKER)}] })`,
      );
      if (!state || state.rtc !== 'undefined' || state.marker !== 1) {
        handleGuardFailure(tab, 'guard-script-missing');
      }
    } catch (error) {
      handleGuardFailure(tab, `guard-verify-error:${error && error.message ? error.message : error}`);
    }
  }

  function ensureGuardActive(tab) {
    if (!tab || tab.destroyed) return false;
    if (isTabGuardActive(tab)) return true;
    handleGuardFailure(tab, 'guard-inactive-before-navigation');
    return false;
  }

  function attachWorkspaceGuards(tab) {
    const wc = tab.view.webContents;
    installNavigationGuards({
      webContents: wc,
      config,
      onBlock,
      onSameOriginOpen: (url) => setImmediate(() => createTab(url, { activate: true })),
      onKettuLiveNavigation: (url) => {
        const route = resolveKettuRoute(url, config.origin);
        if (!route) return false;
        // Kettu 分区顶层标签加载前缀文档时允许正常导航；其余情况（bootstrap 303
        // 落地、默认分区 window.open/跳转到 Kettu live URL 等）迁移到对应分区顶层。
        if (!route.isWorkspaceLive && tab.kettuScope === route.scope) return false;
        const activate = tab.id === activeTabId;
        setImmediate(() => {
          if (tab.destroyed || shuttingDown) return;
          closeTab(tab.id);
          createTab(url, { activate, handoff: tab.bootstrap });
        });
        return true;
      },
      isGuardActive: () => isTabGuardActive(tab),
      onGuardFailure: () => handleGuardFailure(tab, 'guard-missing-navigation'),
    });
    wc.on('before-input-event', onShortcut);
    wc.on('dom-ready', () => {
      mergeWorkspaceHeaderIntoTabBar(tab);
      verifyTabGuard(tab).catch(() => {});
    });
    wc.on('console-message', (_event, ...args) => {
      const details = args[0];
      const message =
        details && typeof details === 'object' && typeof details.message === 'string'
          ? details.message
          : typeof args[1] === 'string'
            ? args[1]
            : '';
      if (!message || !message.startsWith(WORKSPACE_PROFILE_PREFIX)) return;
      try {
        const payload = JSON.parse(message.slice(WORKSPACE_PROFILE_PREFIX.length));
        const profile = payload && typeof payload.profile === 'string' ? payload.profile.trim() : '';
        if (tab.profileLabel !== profile) {
          tab.profileLabel = profile;
          onStateChange();
        }
      } catch {
        /* 忽略格式异常的页面消息 */
      }
    });
  }

  function createTab(url, tabOptions = {}) {
    if (!config) return null;
    if (!isUrlAllowed(url, config)) {
      onBlock({
        layer: 'navigation',
        url: redactUrlForLog(url),
        target: describeTarget(url),
      });
      return null;
    }
    const kettuRoute = resolveKettuRoute(url, config.origin);
    const tabPartition = kettuRoute ? kettuRoute.partition : workspacePartition;
    const targetUrl = kettuRoute ? kettuRoute.documentUrl : url;
    const tab = {
      id: nextTabId++,
      view: null,
      title: '加载中…',
      loading: true,
      canGoBack: false,
      canGoForward: false,
      attached: false,
      destroyed: false,
      profileLabel: '',
      initializing: true,
      bootstrap: isBootstrapUrl(url),
      handoff: Boolean(tabOptions.handoff),
      guard: null,
      webRtcGuardInstalled: false,
      webRtcGuardError: '',
      kettuScope: kettuRoute ? kettuRoute.scope : null,
      kettuProfileKey: kettuRoute ? kettuRoute.profileKey || '' : '',
      kettuEntryUrl: kettuRoute
        ? kettuRoute.entryUrl || new URL(kettuPrefixFor(kettuRoute.scope) + '/', config.origin).href
        : null,
      logicalUrl: kettuRoute ? kettuRoute.logicalUrl : null,
    };
    const view = new WebContentsView({
      webPreferences: {
        partition: tabPartition,
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
        spellcheck: false,
        webSecurity: true,
        allowRunningInsecureContent: false,
        backgroundThrottling: false,
      },
    });
    tab.view = view;
    const wc = view.webContents;
    if (userAgent) wc.setUserAgent(userAgent);
    attachWorkspaceGuards(tab);

    wc.on('page-title-updated', (event, title) => {
      event.preventDefault();
      if (tab.initializing) return;
      const cleaned = String(title || '').trim();
      if (cleaned) tab.title = cleaned;
      onStateChange();
    });
    wc.on('did-start-loading', () => {
      if (tab.initializing) return;
      tab.loading = true;
      tab.profileLabel = '';
      onStateChange();
    });
    wc.on('did-stop-loading', () => {
      if (tab.initializing) return;
      tab.loading = false;
      refreshNavState(tab);
      onStateChange();
      persistTabs();
    });
    wc.on('did-finish-load', () => {
      if (tab.initializing) return;
      refreshNavState(tab);
      onStateChange();
    });
    wc.on('did-fail-load', (_event, errorCode, _errorDescription, _validatedURL, isMainFrame) => {
      if (tab.initializing) return;
      if (isMainFrame && errorCode !== -3) {
        tab.loading = false;
        if (tab.title === '加载中…') tab.title = '加载失败';
        refreshNavState(tab);
        onStateChange();
      }
    });
    const onNavigated = (_event, navigatedUrl) => {
      if (tab.initializing) return;
      if (typeof navigatedUrl === 'string') {
        const display = sanitizeUrlForDisplay(navigatedUrl);
        if (display) tab.displayUrl = display;
      }
      refreshNavState(tab);
      onStateChange();
      persistTabs();
    };
    wc.on('did-navigate', onNavigated);
    wc.on('did-navigate-in-page', onNavigated);
    wc.on('did-frame-navigate', onWorkspaceFrameNavigation);
    wc.on('destroyed', () => {
      tab.destroyed = true;
    });

    tabs.push(tab);
    if (tabOptions.activate !== false) {
      activateTab(tab.id);
    } else {
      syncViewAttachment();
      onStateChange();
    }
    // 先加载 about:blank，attach debugger 注入 WebRTC 封堵脚本并设置全 target 自动附加，
    // 确认守卫生效后才导航到目标页面；注入失败或 debugger detach 即 fail-closed。
    (async () => {
      try {
        await wc.loadURL('about:blank');
        if (tab.destroyed || shuttingDown) return;
        const guard = await installWebRtcGuard(wc, {
          isDestroyed: () => tab.destroyed || shuttingDown,
          onFailure: (reason) => handleGuardFailure(tab, reason),
        });
        if (tab.destroyed || shuttingDown) {
          guard.detach();
          return;
        }
        tab.guard = guard;
        tab.webRtcGuardInstalled = true;
      } catch (error) {
        tab.webRtcGuardInstalled = false;
        tab.webRtcGuardError = String((error && error.message) || error);
        if (!tab.destroyed) {
          tab.initializing = false;
          tab.loading = false;
          tab.title = '安全初始化失败';
          onStateChange();
        }
        return;
      }
      if (tab.destroyed || shuttingDown) return;
      if (kettuRoute) {
        try {
          await prepareKettuTab(kettuRoute, {
            tabId: tab.id, initializing: true, handoff: tab.handoff, isClosed: () => tab.destroyed,
          });
        } catch (error) {
          if (!tab.destroyed) {
            tab.initializing = false;
            tab.loading = false;
            tab.title = (error && error.message) || '无法打开 Kettu 工作台';
            onStateChange();
          }
          return;
        }
        if (tab.destroyed || shuttingDown) return;
      }
      tab.initializing = false;
      wc.loadURL(targetUrl).catch(() => {
        if (!tab.destroyed) {
          tab.loading = false;
          tab.title = '加载失败';
          onStateChange();
        }
      });
    })();
    return tab;
  }

  function closeTab(id) {
    const index = tabs.findIndex((tab) => tab.id === id);
    if (index < 0) return;
    const [tab] = tabs.splice(index, 1);
    const win = getShellWindow();
    if (tab.attached && win && !win.isDestroyed()) {
      try {
        win.contentView.removeChildView(tab.view);
      } catch {
        /* ignore */
      }
      tab.attached = false;
    }
    tab.destroyed = true;
    try {
      if (tab.guard) tab.guard.detach();
    } catch {
      /* ignore */
    }
    try {
      tab.view.webContents.close();
    } catch {
      /* ignore */
    }
    if (activeTabId === id) {
      const next = tabs[index] || tabs[index - 1] || null;
      activeTabId = next ? next.id : null;
      if (next) refreshNavState(next);
    }
    syncViewAttachment();
    onStateChange();
    persistTabs();
  }

  function closeKettuTabs(exceptId = null, keepBlankHandoff = false) {
    let closed = 0;
    for (const tab of [...tabs]) {
      if (!tab.kettuScope) continue;
      if (tab.initializing && (tab.id === exceptId || (keepBlankHandoff && tab.handoff))) continue;
      closeTab(tab.id);
      closed += 1;
    }
    return closed;
  }

  function hasKettuTabs() {
    return tabs.some((tab) => Boolean(tab.kettuScope) && !tab.destroyed);
  }

  function activateTab(id) {
    if (!tabs.some((tab) => tab.id === id)) return;
    activeTabId = id;
    refreshNavState(activeTab());
    syncViewAttachment();
    onStateChange();
    const tab = activeTab();
    if (tab && tab.attached) {
      try {
        tab.view.webContents.focus();
      } catch {
        /* ignore */
      }
    }
  }

  async function navigateTab(id, url) {
    const tab = tabs.find((item) => item.id === id);
    if (!tab || tab.destroyed) return false;
    if (!isUrlAllowed(url, config) || !ensureGuardActive(tab)) throw new Error('工作台标签无法安全跳转');
    if (resolveKettuRoute(url, config.origin) || tab.kettuScope) {
      closeTab(tab.id);
      return Boolean(createTab(url, { activate: true }));
    }
    activateTab(id);
    await tab.view.webContents.loadURL(url);
    return true;
  }

  function cycleTab(direction) {
    if (!tabs.length) return;
    const currentIndex = Math.max(0, tabs.findIndex((tab) => tab.id === activeTabId));
    const nextIndex = (currentIndex + direction + tabs.length) % tabs.length;
    activateTab(tabs[nextIndex].id);
  }

  async function reloadActive() {
    const tab = activeTab();
    if (!ensureGuardActive(tab) || tab.refreshing) return;
    const webContents = tab.view.webContents;
    const url = tabUrl(tab);
    tab.refreshing = true;
    if (tab.kettuScope) {
      // Kettu 顶层标签刷新前先校验平台会话与当前工作台授权；401 禁止重载，
      // 409 重跑完整授权/SSO 同步/引导页入口流程，绝不在 reenter 分支直接 reload。
      try {
        const status = await checkSession();
        if (activeTab() !== tab || !ensureGuardActive(tab)) return;
        if (status !== 'valid') {
          if (typeof webContents.stop === 'function') webContents.stop();
          if (status === 'expired') closeKettuTabs();
          onRefreshDenied(status === 'expired' ? 'login_expired' : 'unavailable');
          return;
        }
        const access = await checkKettuRefreshAccess(tab.kettuScope);
        if (activeTab() !== tab || !ensureGuardActive(tab)) return;
        const route = {
          scope: tab.kettuScope,
          profileKey: tab.kettuProfileKey || '',
        };
        if (access === 'allowed') {
          await prepareKettuTab(route, { tabId: tab.id, syncOnly: true });
          if (activeTab() === tab && tabUrl(tab) === url && ensureGuardActive(tab)) {
            webContents.reload();
          }
        } else if (access === 'reenter') {
          await prepareKettuTab(route, { tabId: tab.id });
          const entryUrl =
            tab.kettuEntryUrl ||
            new URL(kettuPrefixFor(tab.kettuScope) + '/', config.origin).href;
          if (activeTab() === tab && !tab.destroyed && ensureGuardActive(tab)) {
            await webContents.loadURL(entryUrl);
          }
        } else if (access === 'login_expired') {
          if (activeTab() === tab && ensureGuardActive(tab) && typeof webContents.stop === 'function') {
            webContents.stop();
          }
          closeKettuTabs();
          onRefreshDenied('login_expired');
        } else {
          onRefreshDenied(access);
        }
      } catch (error) {
        onRefreshDenied(error?.status === 401 ? 'login_expired' : 'unavailable');
      } finally {
        tab.refreshing = false;
      }
      return;
    }
    const target = orcaRefreshTarget(url, config?.origin);
    try {
      if (target) {
        const status = await checkSession();
        if (activeTab() !== tab || tabUrl(tab) !== url || !ensureGuardActive(tab)) return;
        if (status === 'valid') {
          const access = await checkOrcaRefreshAccess(target.scope);
          if (activeTab() !== tab || tabUrl(tab) !== url || !ensureGuardActive(tab)) return;
          if (access === 'allowed') {
            if (await refreshPairedOrca(webContents, target)) return;
          } else if (access !== 'reenter') {
            onRefreshDenied(access);
            return;
          }
        }
      }
      if (activeTab() === tab && tabUrl(tab) === url && ensureGuardActive(tab)) webContents.reload();
    } catch {
      // 帧关闭或导航发生竞态时，保留用户当前页面。
    } finally {
      tab.refreshing = false;
    }
  }

  function goBackActive() {
    const tab = activeTab();
    if (!ensureGuardActive(tab)) return;
    try {
      const history = tab.view.webContents.navigationHistory;
      if (history.canGoBack()) history.goBack();
    } catch {
      /* ignore */
    }
  }

  function goForwardActive() {
    const tab = activeTab();
    if (!ensureGuardActive(tab)) return;
    try {
      const history = tab.view.webContents.navigationHistory;
      if (history.canGoForward()) history.goForward();
    } catch {
      /* ignore */
    }
  }

  function openBootstrapUrl(url) {
    if (!config) return null;
    if (!isUrlAllowed(url, config)) {
      onBlock({
        layer: 'navigation',
        url: redactUrlForLog(url),
        target: describeTarget(url),
      });
      return null;
    }
    return createTab(url, { activate: true });
  }

  function serializeTabs() {
    return tabs.map((tab) => ({
      id: tab.id,
      title: tab.title,
      loading: tab.loading,
      active: tab.id === activeTabId,
      canGoBack: tab.canGoBack,
      canGoForward: tab.canGoForward,
      profileLabel: tab.profileLabel || '',
      webRtcGuardInstalled: tab.webRtcGuardInstalled === true,
    }));
  }

  function shutdown() {
    // 退出回收标签时不能把 tabs.json 覆盖为空，保留上次打开的工作台供下次恢复。
    shuttingDown = true;
    for (const tab of [...tabs]) {
      closeTab(tab.id);
    }
  }

  return {
    tabs,
    getActiveTabId: () => activeTabId,
    getActiveTab: activeTab,
    createTab,
    closeTab,
    closeKettuTabs,
    hasKettuTabs,
    activateTab,
    navigateTab,
    cycleTab,
    reloadActive,
    goBackActive,
    goForwardActive,
    openBootstrapUrl,
    loadSavedTabs,
    clearSavedTabs,
    layout,
    serializeTabs,
    shutdown,
  };
}

module.exports = {
  createTabManager,
  installNavigationGuards,
  installWebRtcGuard,
  WEBRTC_BLOCK_SCRIPT,
  MAX_STORED_TABS,
};
