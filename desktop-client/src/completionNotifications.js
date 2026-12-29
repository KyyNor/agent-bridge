'use strict';

const COMPLETIONS_PATH = '/api/v1/agent-workspace/client/completions';
const WORKSPACE_PATH = '/agent-bridge/workspace/live';
const VALID_ID = /^[A-Za-z0-9_-]{1,128}$/;
const VALID_RECEIPT = /^[a-f0-9]{32}$/;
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

function isPersonalWorkspace(tab, origin) {
  const contents = tab?.view?.webContents;
  if (!contents || tab.destroyed || contents.isDestroyed()) return false;
  const url = workspaceUrl(contents.getURL(), origin);
  return url !== null && ['dsh', 'dshbot', 'pi'].includes(url.searchParams.get('agent') || 'dsh');
}

function displaysSession(tab, origin, event) {
  if (!tab?.view || tab.destroyed || tab.view.webContents.isDestroyed()) return false;
  const contents = tab.view.webContents;
  const workspace = workspaceUrl(contents.getURL(), origin);
  if (!workspace) return false;
  // 外层 URL 可保留点击通知时的参数，当前会话只取活动 Agent frame。
  return contents.mainFrame.frames.some((frame) => {
    let url;
    try {
      url = new URL(frame.url);
    } catch {
      return false;
    }
    if (url.origin !== origin) return false;
    if (event.agent === 'pi') {
      return url.pathname === '/agent-workspace-pi/' && url.searchParams.get('session') === event.session;
    }
    return url.pathname === '/agent-workspace/' && url.hash === `#agent-bridge-session=${event.session}`;
  });
}

function validEvent(event) {
  return event && typeof event.id === 'string' && VALID_RECEIPT.test(event.id)
    && typeof event.session === 'string' && VALID_ID.test(event.session)
    && ['dsh', 'pi'].includes(event.agent) && OUTCOMES.has(event.outcome);
}

function createCompletionNotifications({ Notification, session, origin, getWindow, tabs, icon, onUnavailable }) {
  const pending = new Map();
  const seen = new Map();
  let cursor = '';
  let timer;
  let stopped = false;
  let started = false;

  async function request(suffix) {
    return session.fetch(origin + COMPLETIONS_PATH + suffix, {
      credentials: 'include',
      cache: 'no-store',
      redirect: 'error',
      signal: AbortSignal.timeout(5000),
    });
  }

  async function open(event) {
    const win = getWindow();
    if (!win || win.isDestroyed()) return;
    if (win.isMinimized()) win.restore();
    win.show();
    win.focus();
    try {
      const response = await request(`/${event.id}`);
      if (!response.ok || stopped) {
        if (!stopped) onUnavailable();
        return;
      }
      const destination = await response.json();
      if (stopped || destination.agent !== event.agent || destination.session !== event.session) return;
      const existing = tabs.tabs.find((tab) => displaysSession(tab, origin, event));
      if (existing) {
        tabs.activateTab(existing.id);
        return;
      }
      const query = new URLSearchParams({
        agent: event.agent, scope: 'personal', mode: 'web', session: event.session,
      });
      if (typeof destination.profile === 'string' && destination.profile) {
        query.set('profile', destination.profile);
      }
      tabs.createTab(`${origin}${WORKSPACE_PATH}?${query}`, { activate: true });
    } catch {
      if (!stopped) onUnavailable();
    }
  }

  Notification.handleActivation((activation) => {
    if (stopped || activation.type !== 'click' || !VALID_RECEIPT.test(activation.arguments)) return;
    const receipt = pending.get(activation.arguments);
    if (!receipt) return;
    pending.delete(activation.arguments);
    void open(receipt.event);
  });

  function notify(event) {
    if (!validEvent(event) || seen.has(event.id)) return;
    seen.set(event.id, true);
    if (seen.size > 2048) seen.delete(seen.keys().next().value);
    const win = getWindow();
    if (!win || win.isDestroyed()) return;
    if (win.isFocused() && !win.isMinimized() && displaysSession(tabs.getActiveTab(), origin, event)) return;
    if (pending.size >= 64) {
      const [id, oldest] = pending.entries().next().value;
      pending.delete(id);
      oldest.toast?.close();
    }
    const toast = new Notification({
      toastXml: `<toast launch="${event.id}"><visual><binding template="ToastGeneric">`
        + `<text>智能中枢 Agent 客户端</text><text>${OUTCOMES.get(event.outcome)}</text>`
        + '</binding></visual></toast>',
      icon,
    });
    const receipt = { event, toast };
    pending.set(event.id, receipt);
    toast.once('close', () => { receipt.toast = null; });
    toast.once('failed', () => {
      pending.delete(event.id);
      console.warn('[client] Windows 完成通知提交失败');
    });
    toast.show();
  }

  async function poll() {
    try {
      const response = await request(`?cursor=${encodeURIComponent(cursor)}`);
      if (stopped) return;
      if (response.status === 401 || response.status === 403) {
        cursor = '';
        for (const receipt of pending.values()) receipt.toast?.close();
        pending.clear();
      } else if (response.ok) {
        const data = await response.json();
        if (stopped) return;
        if (typeof data.cursor === 'string' && Array.isArray(data.events)) {
          cursor = data.cursor;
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
      if (started || stopped || !tabs.tabs.some((tab) => isPersonalWorkspace(tab, origin))) return;
      started = true;
      if (Notification.isSupported()) void poll();
    },
    stop() {
      stopped = true;
      clearTimeout(timer);
      for (const receipt of pending.values()) receipt.toast?.close();
      pending.clear();
    },
  };
}

module.exports = { createCompletionNotifications, displaysSession };
