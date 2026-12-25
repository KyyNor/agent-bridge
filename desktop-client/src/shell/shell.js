'use strict';

(() => {
  const api = window.agentBridgeShell;
  const chromeTop = document.getElementById('chrome-top');
  const topbar = document.getElementById('topbar');
  const tabStrip = document.getElementById('tab-strip');
  const btnBack = document.getElementById('btn-back');
  const btnForward = document.getElementById('btn-forward');
  const btnReload = document.getElementById('btn-reload');
  const btnNewTab = document.getElementById('btn-new-tab');
  const btnPaste = document.getElementById('btn-paste');
  const statusDot = document.getElementById('status-dot');
  const statusText = document.getElementById('status-text');
  const blockBadge = document.getElementById('block-badge');
  const panelSlot = document.getElementById('panel-slot');
  const pastePanel = document.getElementById('paste-panel');
  const pasteInput = document.getElementById('paste-input');
  const pasteSubmit = document.getElementById('paste-submit');
  const pasteError = document.getElementById('paste-error');
  const blocksPanel = document.getElementById('blocks-panel');
  const blocksClose = document.getElementById('blocks-close');
  const blocksList = document.getElementById('blocks-list');
  const emptyState = document.getElementById('empty-state');
  const emptyNewTab = document.getElementById('empty-new-tab');
  const configError = document.getElementById('config-error');
  const configErrorMessage = document.getElementById('config-error-message');
  const configPath = document.getElementById('config-path');
  const configExample = document.getElementById('config-example');
  const configCopyPath = document.getElementById('config-copy-path');
  const configRelaunch = document.getElementById('config-relaunch');
  const configQuit = document.getElementById('config-quit');
  const toast = document.getElementById('toast');
  const toastText = document.getElementById('toast-text');

  let currentState = null;
  let activePanel = null;
  let toastTimer = null;

  function syncContentTop() {
    if (!chromeTop) return;
    const height = Math.ceil(chromeTop.getBoundingClientRect().height);
    api.setContentTop(height > 0 ? height : 40);
  }

  function showToast(message, options = {}) {
    const text = String(message || '');
    if (!text) return;
    toastText.textContent = text;
    toast.classList.toggle('error', options.kind === 'error');
    toast.hidden = false;
    syncContentTop();
    if (toastTimer) clearTimeout(toastTimer);
    const duration = Number.isFinite(options.duration) ? Math.max(800, options.duration) : 2500;
    toastTimer = setTimeout(() => {
      toast.hidden = true;
      toastTimer = null;
      syncContentTop();
    }, duration);
  }

  function closePanel() {
    if (!activePanel) return;
    activePanel = null;
    pastePanel.hidden = true;
    blocksPanel.hidden = true;
    syncContentTop();
  }

  function openPanel(name) {
    if (activePanel === name) {
      closePanel();
      return;
    }
    activePanel = name;
    pastePanel.hidden = name !== 'paste';
    blocksPanel.hidden = name !== 'blocks';
    if (name === 'paste') {
      pasteError.hidden = true;
      pasteError.textContent = '';
      pasteSubmit.disabled = false;
      syncContentTop();
      pasteInput.focus();
      pasteInput.select();
    } else {
      renderBlocks(currentState);
      syncContentTop();
    }
  }

  function openPastePanel() {
    if (activePanel === 'paste') {
      pasteError.hidden = true;
      pasteError.textContent = '';
      pasteInput.focus();
      pasteInput.select();
      return;
    }
    activePanel = null;
    openPanel('paste');
  }

  async function submitPaste() {
    const text = pasteInput.value.trim();
    if (!text) {
      pasteError.textContent = '请先粘贴直达链接。';
      pasteError.hidden = false;
      syncContentTop();
      pasteInput.focus();
      return;
    }
    pasteSubmit.disabled = true;
    pasteError.hidden = true;
    syncContentTop();
    try {
      const result = await api.action('open-manual-bootstrap', { text });
      if (result && result.ok) {
        pasteInput.value = '';
        closePanel();
        showToast('正在打开工作台…', { kind: 'info', duration: 1800 });
      } else {
        pasteError.textContent = (result && result.error) || '无法打开该链接。';
        pasteError.hidden = false;
        syncContentTop();
        pasteInput.focus();
        pasteInput.select();
      }
    } catch {
      pasteError.textContent = '打开失败，请重试。';
      pasteError.hidden = false;
      syncContentTop();
    } finally {
      pasteSubmit.disabled = false;
    }
  }

  function renderTabs(state) {
    const tabs = Array.isArray(state.tabs) ? state.tabs : [];
    const active = state.activeTabId;
    tabStrip.textContent = '';
    for (const tab of tabs) {
      const item = document.createElement('div');
      item.className = `tab${tab.id === active ? ' active' : ''}`;
      item.setAttribute('role', 'tab');
      item.setAttribute('aria-selected', tab.id === active ? 'true' : 'false');
      item.setAttribute('tabindex', tab.id === active ? '0' : '-1');
      item.dataset.tabId = String(tab.id);
      item.title = tab.title || '';

      if (tab.loading) {
        const spinner = document.createElement('span');
        spinner.className = 'tab-spinner';
        spinner.setAttribute('aria-hidden', 'true');
        item.appendChild(spinner);
      }

      const title = document.createElement('span');
      title.className = 'tab-title';
      title.textContent = tab.title || '新标签页';
      item.appendChild(title);

      const close = document.createElement('button');
      close.type = 'button';
      close.className = 'tab-close';
      close.setAttribute('aria-label', `关闭标签 ${tab.title || ''}`);
      close.title = '关闭标签 (Ctrl+W)';
      close.textContent = '×';
      close.addEventListener('click', (event) => {
        event.stopPropagation();
        api.action('close-tab', { id: tab.id });
      });
      item.appendChild(close);

      item.addEventListener('click', () => api.action('activate-tab', { id: tab.id }));
      item.addEventListener('auxclick', (event) => {
        if (event.button === 1) {
          event.preventDefault();
          api.action('close-tab', { id: tab.id });
        }
      });
      item.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          api.action('activate-tab', { id: tab.id });
        }
      });
      tabStrip.appendChild(item);
    }
  }

  function renderBlocks(state) {
    const blocks = state && Array.isArray(state.recentBlocks) ? state.recentBlocks : [];
    blocksList.textContent = '';
    if (!blocks.length) {
      const empty = document.createElement('div');
      empty.className = 'blocks-empty';
      empty.textContent = '暂无拦截记录。';
      blocksList.appendChild(empty);
      return;
    }
    for (const block of blocks) {
      const row = document.createElement('div');
      row.className = 'block-row';

      const time = document.createElement('span');
      time.className = 'block-time';
      const date = block.timestamp ? new Date(block.timestamp) : null;
      time.textContent = date && !Number.isNaN(date.getTime())
        ? date.toLocaleTimeString('zh-CN', { hour12: false })
        : '--:--:--';
      row.appendChild(time);

      const layer = document.createElement('span');
      layer.className = 'layer-tag';
      layer.textContent = block.layer || 'blocked';
      row.appendChild(layer);

      const target = document.createElement('span');
      target.className = 'block-target';
      target.textContent = block.target || block.url || '(unknown)';
      target.title = block.url || block.target || '';
      row.appendChild(target);

      blocksList.appendChild(row);
    }
  }

  function renderConfigError(state) {
    document.body.classList.add('config-error-mode');
    topbar.hidden = true;
    panelSlot.hidden = true;
    emptyState.hidden = true;
    configError.hidden = false;
    configErrorMessage.textContent = state.configError || '配置文件无效。';
    configPath.textContent = state.configPath || '(未知路径)';
    configExample.textContent = state.configExample || '';
  }

  function render(state) {
    currentState = state;
    if (!state) return;
    if (state.mode === 'config-error') {
      renderConfigError(state);
      return;
    }
    document.body.classList.remove('config-error-mode');
    configError.hidden = true;
    topbar.hidden = false;
    panelSlot.hidden = false;

    const tabs = Array.isArray(state.tabs) ? state.tabs : [];
    const active = tabs.find((tab) => tab.id === state.activeTabId) || null;
    renderTabs(state);
    btnBack.disabled = !active || !active.canGoBack;
    btnForward.disabled = !active || !active.canGoForward;
    btnReload.disabled = !active;

    const server = state.server || {};
    const host = server.host || '';
    const displayHost = host.includes(':') && !host.startsWith('[') ? `[${host}]` : host;
    statusText.textContent = `已隔离 · ${displayHost}:${server.port}`;
    statusDot.classList.remove('warn');
    statusDot.classList.add('green');
    if (state.blockCount > 0) {
      blockBadge.hidden = false;
      blockBadge.textContent = `已拦截 ${state.blockCount}`;
    } else {
      blockBadge.hidden = true;
      blockBadge.textContent = '已拦截 0';
    }
    emptyState.hidden = tabs.length > 0;
    if (activePanel === 'blocks') {
      renderBlocks(state);
    }
  }

  btnBack.addEventListener('click', () => api.action('back'));
  btnForward.addEventListener('click', () => api.action('forward'));
  btnReload.addEventListener('click', () => api.action('reload'));
  btnNewTab.addEventListener('click', () => api.action('new-tab'));
  btnPaste.addEventListener('click', () => openPastePanel());
  blockBadge.addEventListener('click', () => openPanel('blocks'));
  blocksClose.addEventListener('click', () => closePanel());
  emptyNewTab.addEventListener('click', () => api.action('new-tab'));

  pasteSubmit.addEventListener('click', () => {
    void submitPaste();
  });
  pasteInput.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      event.preventDefault();
      void submitPaste();
    } else if (event.key === 'Escape') {
      event.preventDefault();
      closePanel();
    }
  });

  configCopyPath.addEventListener('click', () => api.action('copy-config-path'));
  configRelaunch.addEventListener('click', () => api.action('relaunch'));
  configQuit.addEventListener('click', () => api.action('quit'));

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && activePanel) {
      event.preventDefault();
      closePanel();
    }
  });

  window.addEventListener('resize', () => {
    syncContentTop();
  });

  if (typeof ResizeObserver === 'function' && chromeTop) {
    const observer = new ResizeObserver(() => syncContentTop());
    observer.observe(chromeTop);
  }

  api.onState(render);
  api.onNotice((payload) => {
    if (!payload) return;
    showToast(payload.message, { kind: payload.kind, duration: payload.duration });
  });
  api.onOpenPaste(() => openPastePanel());

  api.getState().then(render).catch(() => {});
})();
