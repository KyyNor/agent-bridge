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
    return { status: 200, data: { cursor: 'new-cursor', events: [event, event] } };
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
