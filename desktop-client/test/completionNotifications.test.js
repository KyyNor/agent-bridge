'use strict';

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { test } = require('node:test');
const { createCompletionNotifications, createCompletionRequest, displaysSession } = require('../src/completionNotifications');

const origin = 'http://127.0.0.1:8765';
const workspace = `${origin}/agent-bridge/workspace/live?agent=dshbot&scope=personal&mode=web`;
const event = { id: 'a'.repeat(32), agent: 'dsh', session: 'fixture-session', outcome: 'success' };

function tab(url, frame) {
  return { view: { webContents: {
    getURL: () => url,
    isDestroyed: () => false,
    mainFrame: { frames: [{ url: frame }] },
  } } };
}

test('以当前个人 Agent frame 判定会话，忽略外层 URL 的旧会话', () => {
  assert.equal(displaysSession(tab(workspace, `${origin}/agent-workspace/#agent-bridge-session=fixture-session`), origin, event), true);
  assert.equal(displaysSession(tab(workspace + '&session=fixture-session',
    `${origin}/agent-workspace/#agent-bridge-session=another`), origin, event), false);
  assert.equal(displaysSession(tab(workspace.replace('personal', 'shared'),
    `${origin}/agent-workspace/#agent-bridge-session=fixture-session`), origin, event), false);
});

test('同一通知只投递一次，通知中心点击重新取授权目的地', async () => {
  const requests = [];
  const shown = [];
  let activation;
  let opened;
  const navigation = new Promise((resolve) => { opened = resolve; });
  class Notification extends EventEmitter {
    static isSupported() { return true; }
    static handleActivation(handler) { activation = handler; }
    constructor(options) { super(); this.options = options; }
    show() { shown.push(this); }
    close() { this.emit('close'); }
  }
  const selected = tab(workspace, `${origin}/agent-workspace/#agent-bridge-session=another`);
  const tabs = {
    tabs: [selected],
    getActiveTab: () => selected,
    createTab: opened,
  };
  const win = { isDestroyed: () => false, isFocused: () => true, isMinimized: () => false, show() {}, focus() {} };
  const request = async (suffix) => {
    requests.push(suffix);
    if (suffix.endsWith(event.id)) return { status: 200, data: { agent: 'dsh', session: event.session, profile: 'profile' } };
    const reply = { ...event, preview: '正文 & <示例>' };
    return { status: 200, data: { cursor: 'new-cursor', events: [reply, reply] } };
  };
  const client = createCompletionNotifications({
    Notification, request, origin, getWindow: () => win, tabs, onUnavailable: assert.fail,
  });
  try {
    client.startWhenWorkspaceOpens();
    await new Promise(setImmediate);
    assert.equal(shown.length, 1);
    const toast = shown[0];
    assert.match(toast.options.toastXml, /Agent 已完成/);
    assert.match(toast.options.toastXml, /正文 &amp; &lt;示例&gt;/);
    assert.doesNotMatch(toast.options.toastXml, /fixture-session|http:/);
    toast.emit('close');
    activation({ type: 'click', arguments: 'https://example.com' });
    activation({ type: 'click', arguments: event.id });
    activation({ type: 'click', arguments: event.id });
    const destination = new URL(await navigation);
    assert.equal(destination.origin, origin);
    assert.equal(destination.searchParams.get('session'), event.session);
    assert.equal(destination.searchParams.get('profile'), 'profile');
    assert.equal(requests.length, 2);
    assert.equal(requests[1], '/' + event.id);
  } finally {
    client.stop();
  }
});

test('实时授权后复用显示同一会话的背景标签，或在原标签重新定位', async (t) => {
  const dsh = `${origin}/agent-workspace/#agent-bridge-session=fixture-session`;
  const pi = `${origin}/agent-workspace-pi/?session=fixture-session`;
  for (const [name, agent, frame, after, live, status, expected, switchBeforeToast, duplicate] of [
    ['DSH 背景标签', 'dsh', dsh, dsh, true, 200, 'activate'],
    ['Pi 背景标签', 'pi', pi, pi, true, 200, 'activate'],
    ['DSH 内部面板盖住会话', 'dsh', dsh, `${origin}/agent-workspace/`, true, 200, 'navigate'],
    ['Pi 原标签切换会话', 'pi', pi, `${origin}/agent-workspace-pi/?session=another`, true, 200, 'navigate'],
    ['Pi 收到通知前原标签已切换会话', 'pi', pi, `${origin}/agent-workspace-pi/?session=another`, true, 200, 'navigate', true],
    ['两个 DSH 标签显示同一会话时复用原标签', 'dsh', dsh, dsh, true, 200, 'activate', false, true],
    ['原标签已切走且副本仍显示时回原标签', 'dsh', dsh, `${origin}/agent-workspace/#agent-bridge-session=another`, true, 200, 'navigate', false, true],
    ['原标签关闭', 'dsh', dsh, dsh, false, 200, 'create'],
    ['权限撤销', 'dsh', dsh, dsh, true, 404, 'denied'],
  ]) {
    await t.test(name, async () => {
      let activation;
      const actions = [];
      const toasts = [];
      class Notification extends EventEmitter {
        static isSupported() { return true; }
        static handleActivation(handler) { activation = handler; }
        constructor(options) { super(); toasts.push(options.toastXml); }
        show() {}
        close() {}
      }
      const original = tab(workspace.replace('dshbot', agent), frame);
      original.id = 12;
      const other = tab(workspace, duplicate ? dsh : `${origin}/agent-workspace/`);
      other.id = 13;
      let active = duplicate ? original : other;
      const tabs = {
        tabs: [other, original],
        getActiveTab: () => active,
        activateTab(id) { assert.equal(id, original.id); actions.push('activate'); },
        async navigateTab(id, url) {
          assert.equal(id, original.id);
          assert.equal(new URL(url).searchParams.get('session'), event.session);
          actions.push('navigate');
          return true;
        },
        createTab() { actions.push('create'); },
      };
      const win = {
        isDestroyed: () => false, isFocused: () => !duplicate, isMinimized: () => false, show() {}, focus() {},
      };
      const client = createCompletionNotifications({
        Notification, origin, getWindow: () => win, tabs,
        async request(suffix) {
          if (switchBeforeToast) original.view.webContents.mainFrame.frames[0].url = after;
          return suffix.endsWith(event.id)
            ? { status, data: { agent, session: event.session, profile: 'profile' } }
            : { status: 200, data: { cursor: 'cursor', events: [{ ...event, agent, outcome: 'cancelled', preview: '不要显示' }] } };
        },
        onUnavailable: () => actions.push('denied'),
      });
      try {
        client.startWhenWorkspaceOpens();
        await new Promise(setImmediate);
        assert.match(toasts[0], /已取消/);
        assert.doesNotMatch(toasts[0], /不要显示/);
        active = other;
        original.view.webContents.mainFrame.frames[0].url = after;
        if (!live) tabs.tabs.pop();
        activation({ type: 'click', arguments: event.id });
        await new Promise(setImmediate);
        assert.deepEqual(actions, [expected]);
      } finally {
        client.stop();
      }
    });
  }
});

test('切号、运行权限失效和登出关闭已送达通知，同账号空列表保留通知', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const requested = [];
  const shown = [];
  const routes = [];
  const clicks = [];
  let finishClick;
  let activation;
  class Notification extends EventEmitter {
    static isSupported() { return true; }
    static handleActivation(handler) { activation = handler; }
    constructor(options) { super(); this.options = options; this.closed = false; }
    show() { shown.push(this); }
    close() { this.closed = true; }
  }
  const tabFixture = tab(workspace, origin + '/agent-workspace/');
  const b = { ...event, id: 'b'.repeat(32) };
  const c = { ...event, id: 'c'.repeat(32) };
  const feed = (cursor, events = [], revoked = []) => ({ status: 200, data: { cursor, events, revoked } });
  const replies = [
    feed('owner.1', [event, event]), feed('owner.2'), feed('owner.3', [event]),
    feed('other.3'), feed('other.4', [b, c]), feed('other.5', [], [b.id]), { status: 403 },
  ];
  const client = createCompletionNotifications({
    Notification, origin, tabs: {
      tabs: [tabFixture], getActiveTab: () => tabFixture, createTab: (url) => routes.push(url),
    },
    getWindow: () => ({ isDestroyed: () => false, isFocused: () => false }),
    onUnavailable: assert.fail,
    async request(suffix) {
      if (suffix.startsWith('/')) {
        clicks.push(suffix);
        return new Promise((resolve) => { finishClick = resolve; });
      }
      requested.push(new URLSearchParams(suffix));
      return replies.shift();
    },
  });
  const poll = async () => {
    t.mock.timers.tick(2000);
    await new Promise(setImmediate);
  };
  try {
    client.startWhenWorkspaceOpens();
    await new Promise(setImmediate);
    assert.equal(shown.length, 1);
    shown[0].emit('close');
    await poll();
    assert.equal(requested[1].get('pending'), event.id);
    assert.equal(shown[0].closed, false);
    await poll();
    assert.equal(shown.length, 1);
    await poll();
    assert.equal(shown[0].closed, true);
    activation({ type: 'click', arguments: event.id });
    assert.deepEqual(clicks, []);
    await poll();
    assert.equal(shown.length, 3);
    activation({ type: 'click', arguments: b.id });
    assert.deepEqual(clicks, ['/' + b.id]);
    await poll();
    finishClick({ status: 200, data: { agent: b.agent, session: b.session } });
    await new Promise(setImmediate);
    assert.deepEqual(routes, []);
    assert.equal(requested[5].get('pending'), [b.id, c.id].join(','));
    assert.equal(shown[1].closed, true);
    assert.equal(shown[2].closed, false);
    await poll();
    assert.equal(shown[2].closed, true);
  } finally {
    client.stop();
  }
});

test('通知握手绑定唯一 Bridge 和现有 Chromium 会话', async () => {
  const session = {};
  const requests = [];
  class WebSocket extends EventTarget {
    constructor(url, options) {
      super();
      requests.push({ url, options });
      queueMicrotask(() => this.dispatchEvent(new MessageEvent('message', { data: '{"status":404}' })));
    }
    close() {}
  }
  const request = createCompletionRequest({ WebSocket, session, origin });
  assert.deepEqual(await request('/' + event.id), { status: 404 });
  assert.deepEqual(requests, [{
    url: 'ws://127.0.0.1:8765/api/v1/agent-workspace/client/completions/' + event.id,
    options: { session, origin, useSessionCookies: true },
  }]);
});
