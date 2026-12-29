'use strict';

const COMPLETIONS_PATH = '/api/v1/agent-workspace/client/completions';
const WORKSPACE_PATH = '/agent-bridge/workspace/live';
const VALID_ID = /^[A-Za-z0-9_-]{1,128}$/;
const VALID_RECEIPT = /^[a-f0-9]{32}$/;
const MAX_TAB_SESSIONS = 16;
const OUTCOMES = new Map([
  ['success', 'Agent 已完成，点击查看'],
  ['failure', 'Agent 运行失败，点击查看'],
  ['cancelled', 'Agent 运行已取消，点击查看'],
]);

function workspaceUrl(input, origin) {
  try {
    const url = new URL(input);
    const scope = url.searchParams.get('scope');
    const mode = url.searchParams.get('mode');
    if (url.origin === origin && url.pathname === WORKSPACE_PATH
        && (scope === null || scope === 'personal')
        && (mode === null || mode === 'web')) return url;
  } catch {
    return null;
  }
  return null;
}

function tabWorkspace(tab, origin) {
  const contents = tab?.view?.webContents;
  if (!contents || tab.destroyed || contents.isDestroyed()) return null;
  const url = workspaceUrl(contents.getURL(), origin);
  if (!url) return null;
  const entry = url.searchParams.get('agent') || 'dsh';
  if (!['dsh', 'dshbot', 'pi'].includes(entry)) return null;
  const agent = entry === 'pi' ? 'pi' : 'dsh';
  const framePath = agent === 'pi' ? '/agent-workspace-pi/' : '/agent-workspace/';
  // 外层 URL 可能还带上一次定位的会话，仅用实际 iframe 判断显示内容。
  const frameUrl = contents.mainFrame?.frames.map((frame) => URL.parse(frame.url))
    .find((frame) => frame?.origin === origin && frame.pathname === framePath);
  const match = /^#agent-bridge-session=(.+)$/.exec(frameUrl?.hash || '');
  const session = agent === 'pi' ? frameUrl?.searchParams.get('session') : match?.[1];
  return { url: url.href, agent, session: VALID_ID.test(session || '') ? session : null };
}

function displaysSession(tab, origin, event) {
  const workspace = tabWorkspace(tab, origin);
  return workspace?.agent === event.agent && workspace.session === event.session;
}

function xmlText(value) {
  return value.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
}

function validEvent(event) {
  return event && typeof event.id === 'string' && VALID_RECEIPT.test(event.id)
    && typeof event.session === 'string' && VALID_ID.test(event.session)
    && ['dsh', 'pi'].includes(event.agent) && OUTCOMES.has(event.outcome);
}

// Chromium 的 WebSocket 连接池独立于页面的 HTTP 长连接。每次握手使用当前分区登录态。
function createCompletionRequest({ WebSocket, session, origin }) {
  const endpoint = new URL(COMPLETIONS_PATH, origin);
  endpoint.protocol = endpoint.protocol === 'https:' ? 'wss:' : 'ws:';
  return (suffix) => new Promise((resolve, reject) => {
    const socket = new WebSocket(endpoint.href + suffix, { session, origin, useSessionCookies: true });
    let settled = false;
    const timer = setTimeout(() => finish(), 5000);
    function finish(response) {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      socket.close();
      if (Number.isInteger(response?.status)) resolve(response);
      else reject(new Error('完成提醒连接不可用'));
    }
    socket.addEventListener('message', ({ data }) => {
      let response;
      try {
        response = JSON.parse(data);
      } catch {
        finish();
        return;
      }
      finish(response);
    }, { once: true });
    socket.addEventListener('error', () => finish(), { once: true });
    socket.addEventListener('close', () => finish(), { once: true });
  });
}

function createCompletionNotifications({ Notification, request, origin, getWindow, tabs, icon, onUnavailable }) {
  const pending = new Map();
  const seen = new Map();
  const observedTabs = new WeakMap();
  const openingTabs = new WeakMap();
  let sessionOrder = 0;
  let cursor = '';
  let timer;
  let stopped = false;
  let started = false;

  function observeTabs() {
    let hasWorkspace = false;
    const active = tabs.getActiveTab();
    for (const tab of tabs.tabs) {
      const current = tabWorkspace(tab, origin);
      if (!current) {
        observedTabs.delete(tab);
        continue;
      }
      hasWorkspace = true;
      let previous = observedTabs.get(tab);
      if (previous?.url !== current.url) {
        previous = { url: current.url, agent: current.agent, session: null, visits: new Map() };
        observedTabs.set(tab, previous);
      }
      if (!current.session || (current.session === previous.session && tab !== active)) continue;
      previous.session = current.session;
      const visit = previous.visits.get(current.session);
      const order = ++sessionOrder;
      previous.visits.delete(current.session);
      previous.visits.set(current.session, { order, selected: tab === active ? order : visit?.selected || 0 });
      if (previous.visits.size > MAX_TAB_SESSIONS) previous.visits.delete(previous.visits.keys().next().value);
    }
    return hasWorkspace;
  }

  function originalTabFor(event) {
    let latest;
    let original;
    for (const tab of tabs.tabs) {
      const observed = observedTabs.get(tab);
      const visit = observed?.agent === event.agent && observed.visits.get(event.session);
      if (visit && (!latest || visit.selected > latest.selected
          || (visit.selected === latest.selected && visit.order > latest.order))) {
        latest = visit;
        original = tab;
      }
    }
    return original;
  }

  function withdraw(id) {
    const receipt = pending.get(id);
    pending.delete(id);
    try {
      receipt?.toast.close();
    } catch {
      console.warn('[client] 无法撤回已提交的 Windows 完成通知');
    }
  }

  function withdrawAll() {
    for (const id of pending.keys()) withdraw(id);
    for (const tab of tabs.tabs) observedTabs.delete(tab);
  }

  async function open(receipt) {
    const { event, originalTab } = receipt;
    const win = getWindow();
    if (!win || win.isDestroyed()) return;
    try {
      const response = await request(`/${event.id}`);
      if (stopped || pending.get(event.id) !== receipt) return;
      if (response.status !== 200) {
        if (response.status === 401 || response.status === 403) {
          cursor = '';
          withdrawAll();
        } else {
          withdraw(event.id);
        }
        if (!win.isDestroyed()) {
          win.show();
          win.focus();
          onUnavailable();
        }
        return;
      }
      const destination = response.data;
      withdraw(event.id);
      if (win.isDestroyed() || destination?.agent !== event.agent || destination.session !== event.session) return;
      if (win.isMinimized()) win.restore();
      win.show();
      win.focus();
      const query = new URLSearchParams({
        agent: event.agent, scope: 'personal', mode: 'web', session: event.session,
      });
      if (typeof destination.profile === 'string' && destination.profile) {
        query.set('profile', destination.profile);
      }
      const url = `${origin}${WORKSPACE_PATH}?${query}`;
      if (originalTab && !originalTab.destroyed && tabs.tabs.includes(originalTab)) {
        if (displaysSession(originalTab, origin, event)) {
          tabs.activateTab(originalTab.id);
          return;
        }
        if (await tabs.navigateTab(originalTab.id, url)) return;
      }
      const active = tabs.getActiveTab();
      const existing = [active, ...tabs.tabs].find((tab) => {
        if (displaysSession(tab, origin, event)) return true;
        if (!tab || tab.destroyed || !tab.loading || openingTabs.get(tab) !== url) return false;
        const current = tab.view.webContents.getURL();
        return current === 'about:blank' || current === '' || current === url;
      });
      if (existing) {
        tabs.activateTab(existing.id);
        return;
      }
      const opened = tabs.createTab(url, { activate: true });
      if (opened && typeof opened === 'object') openingTabs.set(opened, url);
    } catch {
      if (!stopped) onUnavailable();
    } finally {
      receipt.opening = false;
    }
  }

  Notification.handleActivation((activation) => {
    if (stopped || activation.type !== 'click' || !VALID_RECEIPT.test(activation.arguments)) return;
    const receipt = pending.get(activation.arguments);
    if (!receipt || receipt.opening) return;
    receipt.opening = true;
    void open(receipt);
  });

  function notify(event) {
    if (!validEvent(event) || seen.has(event.id)) return;
    seen.set(event.id, true);
    if (seen.size > 2048) seen.delete(seen.keys().next().value);
    const win = getWindow();
    if (!win || win.isDestroyed()) return;
    if (win.isFocused() && !win.isMinimized() && displaysSession(tabs.getActiveTab(), origin, event)) return;
    if (pending.size >= 64) {
      withdraw(pending.keys().next().value);
    }
    const preview = event.outcome === 'success' && typeof event.preview === 'string' && event.preview.trim();
    const toast = new Notification({
      toastXml: `<toast launch="${event.id}"><visual><binding template="ToastGeneric">`
        + `<text>智能中枢 Agent 客户端</text><text>${OUTCOMES.get(event.outcome)}</text>`
        + (preview ? `<text>${xmlText(preview)}</text>` : '')
        + '</binding></visual></toast>',
      icon,
    });
    const receipt = {
      event: { id: event.id, agent: event.agent, session: event.session },
      originalTab: originalTabFor(event),
      toast,
    };
    pending.set(event.id, receipt);
    toast.once('failed', () => {
      pending.delete(event.id);
      console.warn('[client] Windows 完成通知提交失败');
    });
    toast.show();
  }

  async function poll() {
    try {
      const requestedCursor = cursor;
      const query = new URLSearchParams({ cursor });
      if (pending.size) query.set('pending', [...pending.keys()].join(','));
      const response = await request(`?${query}`);
      if (stopped) return;
      if (requestedCursor !== cursor) return;
      if (response.status === 401 || response.status === 403) {
        cursor = '';
        withdrawAll();
      } else if (response.status === 200) {
        const data = response.data;
        if (stopped) return;
        if (typeof data?.cursor === 'string' && Array.isArray(data.events)) {
          if (cursor && cursor.split('.')[0] !== data.cursor.split('.')[0]) withdrawAll();
          if (Array.isArray(data.revoked)) for (const id of data.revoked) withdraw(id);
          cursor = data.cursor;
          observeTabs();
          for (const event of data.events) notify(event);
        }
      }
    } catch {
      // 连接恢复时沿用最后一次成功游标。
    } finally {
      if (!stopped) timer = setTimeout(poll, 2000);
    }
  }

  return {
    startWhenWorkspaceOpens() {
      if (stopped) return;
      const hasWorkspace = observeTabs();
      if (started || !hasWorkspace) return;
      started = true;
      if (Notification.isSupported()) void poll();
    },
    stop() {
      stopped = true;
      clearTimeout(timer);
      withdrawAll();
    },
  };
}

module.exports = { createCompletionNotifications, createCompletionRequest, displaysSession };
