'use strict';

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const test = require('node:test');

const {
  installNavigationGuards,
  installWebRtcGuard,
  WEBRTC_BLOCK_SCRIPT,
} = require('../src/tabManager');
const { guardDownloadEvent } = require('../src/networkLock');

const CONFIG = {
  origin: 'http://127.0.0.1:18765',
  host: '127.0.0.1',
  port: 18765,
  proxyBypassRule: '127.0.0.1:18765',
};

function makeWebContents() {
  const emitter = new EventEmitter();
  const wc = {
    windowOpenHandler: null,
    setWindowOpenHandler(handler) {
      wc.windowOpenHandler = handler;
    },
    on: (...args) => emitter.on(...args),
    emit: (...args) => emitter.emit(...args),
  };
  return wc;
}

function navEvent(url, isMainFrame) {
  const event = {
    url,
    isMainFrame,
    prevented: false,
    preventDefault() {
      event.prevented = true;
    },
  };
  return event;
}

test('导航守卫：主帧与子帧的非白名单导航一律阻断并分别记录', () => {
  const wc = makeWebContents();
  const blocks = [];
  const opened = [];
  installNavigationGuards({
    webContents: wc,
    config: CONFIG,
    onBlock: (entry) => blocks.push(entry),
    onSameOriginOpen: (url) => opened.push(url),
  });

  const mainExternal = navEvent('http://127.0.0.1:18766/escape', true);
  wc.emit('will-frame-navigate', mainExternal);
  assert.equal(mainExternal.prevented, true);
  assert.equal(blocks.at(-1).layer, 'navigation');
  assert.match(blocks.at(-1).target, /127\.0\.0\.1:18766/);

  const subExternal = navEvent('http://dshfind.com/frame', false);
  wc.emit('will-frame-navigate', subExternal);
  assert.equal(subExternal.prevented, true);
  assert.equal(blocks.at(-1).layer, 'frame-navigation');
  assert.match(blocks.at(-1).target, /dshfind\.com:80/);

  const subBrief = navEvent('http://2130706433:18765/frame', false);
  wc.emit('will-frame-navigate', subBrief);
  assert.equal(subBrief.prevented, true);

  const subAllowed = navEvent('http://127.0.0.1:18765/agent-bridge/frame', false);
  wc.emit('will-frame-navigate', subAllowed);
  assert.equal(subAllowed.prevented, false);
  assert.equal(blocks.length, 3);

  // will-navigate 兜底阻断但不重复记日志
  const fallback = navEvent('http://dshfind.com/', true);
  wc.emit('will-navigate', fallback);
  assert.equal(fallback.prevented, true);
  assert.equal(blocks.length, 3);

  // 重定向（主帧/子帧）阻断
  const redirectMain = navEvent('https://example.com/', true);
  wc.emit('will-redirect', redirectMain);
  assert.equal(redirectMain.prevented, true);
  assert.equal(blocks.at(-1).layer, 'redirect');
  const redirectSub = navEvent('http://dshfind.com/redirect', false);
  wc.emit('will-redirect', redirectSub);
  assert.equal(redirectSub.prevented, true);
  assert.equal(blocks.at(-1).layer, 'redirect');

  // window.open：同源放行到新标签回调，非同源拒绝并记录
  const same = wc.windowOpenHandler({ url: 'http://127.0.0.1:18765/agent-bridge/workspace' });
  assert.equal(same.action, 'deny');
  assert.deepEqual(opened, ['http://127.0.0.1:18765/agent-bridge/workspace']);
  const evil = wc.windowOpenHandler({ url: 'http://dshfind.com/' });
  assert.equal(evil.action, 'deny');
  assert.equal(blocks.at(-1).layer, 'window-open');
  const shorthand = wc.windowOpenHandler({ url: 'http://2130706433:18765/' });
  assert.equal(shorthand.action, 'deny');
  assert.equal(blocks.at(-1).layer, 'window-open');
});

test('下载守卫：完整链读取失败或任一项越界都会 cancel 并记录', () => {
  const blocks = [];
  const event = { prevented: false, preventDefault() { event.prevented = true; } };
  const allowed = 'http://127.0.0.1:18765/file.zip';
  const external = 'http://127.0.0.1:18766/evil.zip';
  const item = {
    getURL: () => allowed,
    getURLChain: () => [external, allowed],
  };
  assert.equal(guardDownloadEvent(event, item, CONFIG, (entry) => blocks.push(entry)), false);
  assert.equal(event.prevented, true);
  assert.equal(blocks[0].layer, 'download');
  assert.match(blocks[0].target, /127\.0\.0\.1:18766/);

  const throwing = {
    getURL: () => allowed,
    getURLChain: () => {
      throw new Error('boom');
    },
  };
  const event2 = { prevented: false, preventDefault() { event2.prevented = true; } };
  assert.equal(guardDownloadEvent(event2, throwing, CONFIG, (entry) => blocks.push(entry)), false);
  assert.equal(event2.prevented, true);

  const event3 = { prevented: false, preventDefault() { event3.prevented = true; } };
  assert.equal(
    guardDownloadEvent(event3, { getURL: () => allowed, getURLChain: () => [allowed] }, CONFIG, () => {}),
    true,
  );
  assert.equal(event3.prevented, false);
});

test('WebRTC 封堵脚本包含 RTCPeerConnection / DataChannel / getUserMedia 与守卫标记', () => {
  for (const name of [
    'RTCPeerConnection',
    'webkitRTCPeerConnection',
    'RTCDataChannel',
    'getUserMedia',
    'mediaDevices',
    '__agentBridgeClientGuard',
  ]) {
    assert.ok(WEBRTC_BLOCK_SCRIPT.includes(name), name);
  }
});

test('导航守卫：WebRTC 守卫缺失时任何非 about:blank 导航立即 fail-closed', () => {
  const wc = makeWebContents();
  const blocks = [];
  let guardFailure = 0;
  installNavigationGuards({
    webContents: wc,
    config: CONFIG,
    onBlock: (entry) => blocks.push(entry),
    isGuardActive: () => false,
    onGuardFailure: () => {
      guardFailure += 1;
    },
  });
  const allowedButUnguarded = navEvent('http://127.0.0.1:18765/agent-bridge/workspace', true);
  wc.emit('will-frame-navigate', allowedButUnguarded);
  assert.equal(allowedButUnguarded.prevented, true);
  assert.equal(blocks.at(-1).layer, 'guard-missing');
  assert.equal(guardFailure, 1);

  const blank = navEvent('about:blank', true);
  wc.emit('will-frame-navigate', blank);
  assert.equal(blank.prevented, false);
});

function makeFakeWebContentsForGuard(options = {}) {
  const { failPolicy = false, attachFails = false } = options;
  const emitter = new EventEmitter();
  const sent = [];
  const dbg = {
    attached: false,
    isAttached() {
      return this.attached;
    },
    attach() {
      if (attachFails) throw new Error('attach failed');
      this.attached = true;
    },
    detach() {
      this.attached = false;
      emitter.emit('detach', {}, 'target closed');
      dbg.emit('detach', {}, 'target closed');
    },
    on: (...args) => emitter.on(...args),
    emit: (...args) => emitter.emit(...args),
    sendCommand: async (method, params, sessionId) => {
      sent.push({ method, params, sessionId });
      if (method === 'Page.addScriptToEvaluateOnNewDocument') {
        return { identifier: sessionId ? `child-${sessionId}` : 'root-script' };
      }
      if (method === 'Target.setAutoAttach') return {};
      return {};
    },
  };
  let policy = 'disable_non_proxied_udp';
  const wc = {
    debugger: dbg,
    setWebRTCIPHandlingPolicy(value) {
      policy = value;
    },
    getWebRTCIPHandlingPolicy() {
      return failPolicy ? 'default' : policy;
    },
  };
  return { wc, dbg, sent, emitter };
}

test('installWebRtcGuard：原生策略 + 根脚本 + 自动附加子 target，失败/detach 均 fail-closed', async () => {
  const { wc, dbg, sent, emitter } = makeFakeWebContentsForGuard();
  const failures = [];
  const guard = await installWebRtcGuard(wc, {
    onFailure: (reason) => failures.push(reason),
    isDestroyed: () => false,
  });
  assert.equal(guard.isAttached(), true);
  assert.equal(
    sent.some((item) => item.method === 'Page.enable'),
    true,
  );
  assert.equal(
    sent.filter((item) => item.method === 'Page.addScriptToEvaluateOnNewDocument').length,
    1,
  );
  assert.equal(
    sent.some(
      (item) =>
        item.method === 'Target.setAutoAttach' &&
        item.params &&
        item.params.autoAttach === true &&
        item.params.waitForDebuggerOnStart === true &&
        item.params.flatten === true,
    ),
    true,
  );

  // 子 target（worker）附加：先注入再恢复执行
  emitter.emit('message', {}, 'Target.attachedToTarget', {
    sessionId: 'worker-1',
    targetInfo: { type: 'worker', url: 'blob:http://127.0.0.1:18765/x' },
  });
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(
    sent.some(
      (item) =>
        item.sessionId === 'worker-1' && item.method === 'Runtime.evaluate',
    ),
    true,
  );
  assert.equal(
    sent.some(
      (item) =>
        item.sessionId === 'worker-1' &&
        item.method === 'Runtime.runIfWaitingForDebugger',
    ),
    true,
  );
  assert.equal(
    sent.some(
      (item) => item.sessionId === 'worker-1' && item.method === 'Target.setAutoAttach',
    ),
    true,
  );

  // 子页面 target（OOPIF/iframe）：注入 Page 新文档脚本再恢复
  emitter.emit('message', {}, 'Target.attachedToTarget', {
    sessionId: 'frame-1',
    targetInfo: { type: 'iframe', url: 'http://127.0.0.1:18765/frame' },
  });
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.equal(
    sent.some(
      (item) =>
        item.sessionId === 'frame-1' &&
        item.method === 'Page.addScriptToEvaluateOnNewDocument',
    ),
    true,
  );

  // debugger detach -> onFailure
  dbg.detach();
  assert.equal(failures.length, 1);
  assert.match(failures[0], /^detach:/);
  assert.equal(guard.isAttached(), false);

  // 原生策略读取不一致 -> 抛错 fail-closed
  const mismatch = makeFakeWebContentsForGuard({ failPolicy: true });
  await assert.rejects(installWebRtcGuard(mismatch.wc), /WebRTC 原生策略未生效/);

  // attach 失败 -> 抛错 fail-closed
  const attachFail = makeFakeWebContentsForGuard({ attachFails: true });
  await assert.rejects(installWebRtcGuard(attachFail.wc), /attach failed/);

  // 不具备原生 WebRTC 策略 API -> 抛错 fail-closed
  await assert.rejects(
    installWebRtcGuard({ debugger: makeFakeWebContentsForGuard().wc.debugger }),
    /setWebRTCIPHandlingPolicy/,
  );
});
