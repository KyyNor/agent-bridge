'use strict';

/**
 * 工作台 WebContentsView 多标签页管理与 L3 导航/弹窗守卫。
 *
 * 与顶栏壳层解耦：只负责标签生命周期、bounds 布局同步、持久化与导航/重定向/新窗口拦截。
 */

const fs = require('node:fs');
const path = require('node:path');

const {
  isUrlAllowed,
  describeTarget,
  redactUrlForLog,
  sanitizeUrlForDisplay,
} = require('./networkLock');

const MAX_STORED_TABS = 20;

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
    onShortcut,
  } = options;

  const tabs = [];
  let activeTabId = null;
  let nextTabId = 1;
  let persistTimer = null;

  function defaultWorkspaceUrl() {
    return `${config.origin}/agent-bridge/workspace`;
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
    if (!config) return;
    if (persistTimer) clearTimeout(persistTimer);
    persistTimer = setTimeout(() => {
      persistTimer = null;
      try {
        const urls = tabs
          .map((tab) => tabUrl(tab))
          .filter((url) => url && !isBootstrapUrl(url) && isUrlAllowed(url, config))
          .slice(0, MAX_STORED_TABS);
        fs.mkdirSync(app.getPath('userData'), { recursive: true });
        fs.writeFileSync(tabsStorePath(), JSON.stringify({ tabs: urls }), 'utf8');
      } catch {
        /* 标签持久化失败不阻塞使用 */
      }
    }, 250);
  }

  function loadSavedTabs() {
    if (!config) return [];
    try {
      const payload = JSON.parse(fs.readFileSync(tabsStorePath(), 'utf8'));
      const list = Array.isArray(payload && payload.tabs) ? payload.tabs : [];
      return list
        .filter((url) => typeof url === 'string' && !isBootstrapUrl(url) && isUrlAllowed(url, config))
        .slice(0, MAX_STORED_TABS);
    } catch {
      return [];
    }
  }

  function attachWorkspaceGuards(tab) {
    const wc = tab.view.webContents;
    wc.on('will-navigate', (details, legacyUrl) => {
      const url = (details && details.url) || legacyUrl || '';
      if (!isUrlAllowed(url, config)) {
        details.preventDefault();
        onBlock({
          layer: 'navigation',
          url: redactUrlForLog(url),
          target: describeTarget(url),
        });
      }
    });
    wc.on('will-redirect', (details, legacyUrl) => {
      const url = (details && details.url) || legacyUrl || '';
      if (!isUrlAllowed(url, config)) {
        details.preventDefault();
        onBlock({
          layer: 'redirect',
          url: redactUrlForLog(url),
          target: describeTarget(url),
        });
      }
    });
    wc.setWindowOpenHandler(({ url }) => {
      let sameOrigin = false;
      try {
        const parsed = new URL(url);
        sameOrigin =
          parsed.protocol === 'http:' &&
          parsed.origin === config.origin &&
          !parsed.username &&
          !parsed.password;
      } catch {
        sameOrigin = false;
      }
      if (sameOrigin) {
        setImmediate(() => createTab(url, { activate: true }));
      } else {
        onBlock({
          layer: 'window-open',
          url: redactUrlForLog(url),
          target: describeTarget(url),
        });
      }
      return { action: 'deny' };
    });
    wc.on('before-input-event', onShortcut);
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
    const tab = {
      id: nextTabId++,
      view: null,
      title: '加载中…',
      loading: true,
      canGoBack: false,
      canGoForward: false,
      attached: false,
      destroyed: false,
    };
    const view = new WebContentsView({
      webPreferences: {
        partition: workspacePartition,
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
      const cleaned = String(title || '').trim();
      if (cleaned) tab.title = cleaned;
      onStateChange();
    });
    wc.on('did-start-loading', () => {
      tab.loading = true;
      onStateChange();
    });
    wc.on('did-stop-loading', () => {
      tab.loading = false;
      refreshNavState(tab);
      onStateChange();
      persistTabs();
    });
    wc.on('did-finish-load', () => {
      refreshNavState(tab);
      onStateChange();
    });
    wc.on('did-fail-load', (_event, errorCode, _errorDescription, _validatedURL, isMainFrame) => {
      if (isMainFrame && errorCode !== -3) {
        tab.loading = false;
        if (tab.title === '加载中…') tab.title = '加载失败';
        refreshNavState(tab);
        onStateChange();
      }
    });
    const onNavigated = (_event, navigatedUrl) => {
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
    wc.loadURL(url).catch(() => {
      if (!tab.destroyed) {
        tab.loading = false;
        tab.title = '加载失败';
        onStateChange();
      }
    });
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

  function cycleTab(direction) {
    if (!tabs.length) return;
    const currentIndex = Math.max(0, tabs.findIndex((tab) => tab.id === activeTabId));
    const nextIndex = (currentIndex + direction + tabs.length) % tabs.length;
    activateTab(tabs[nextIndex].id);
  }

  function reloadActive() {
    const tab = activeTab();
    if (!tab || tab.destroyed) return;
    try {
      tab.view.webContents.reload();
    } catch {
      /* ignore */
    }
  }

  function goBackActive() {
    const tab = activeTab();
    if (!tab || tab.destroyed) return;
    try {
      const history = tab.view.webContents.navigationHistory;
      if (history.canGoBack()) history.goBack();
    } catch {
      /* ignore */
    }
  }

  function goForwardActive() {
    const tab = activeTab();
    if (!tab || tab.destroyed) return;
    try {
      const history = tab.view.webContents.navigationHistory;
      if (history.canGoForward()) history.goForward();
    } catch {
      /* ignore */
    }
  }

  function isReusableHomeTab(tab) {
    if (!tab || tab.destroyed) return false;
    if (tabs.length !== 1) return false;
    const current = tabUrl(tab).replace(/\/+$/, '');
    const home = defaultWorkspaceUrl().replace(/\/+$/, '');
    return !current || current === 'about:blank' || current === home;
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
    if (isReusableHomeTab(tabs[0])) {
      const tab = tabs[0];
      tab.title = '正在打开工作台…';
      tab.loading = true;
      onStateChange();
      activateTab(tab.id);
      tab.view.webContents.loadURL(url).catch(() => {
        if (!tab.destroyed) {
          tab.loading = false;
          tab.title = '直达链接打开失败';
          onStateChange();
        }
      });
      return tab;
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
    }));
  }

  function shutdown() {
    if (persistTimer) {
      clearTimeout(persistTimer);
      persistTimer = null;
    }
    for (const tab of [...tabs]) {
      closeTab(tab.id);
    }
  }

  return {
    tabs,
    getActiveTabId: () => activeTabId,
    getActiveTab: activeTab,
    defaultWorkspaceUrl,
    createTab,
    closeTab,
    activateTab,
    cycleTab,
    reloadActive,
    goBackActive,
    goForwardActive,
    openBootstrapUrl,
    loadSavedTabs,
    layout,
    serializeTabs,
    shutdown,
  };
}

module.exports = { createTabManager, MAX_STORED_TABS };
