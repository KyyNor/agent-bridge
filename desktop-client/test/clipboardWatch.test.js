'use strict';

const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const test = require('node:test');

const {
  extractBootstrapLink,
  createClipboardWatcher,
} = require('../src/clipboardWatch');

const ORIGIN = 'http://127.0.0.1:18765';
const TICKET = 'abcDEF123._~-xyz';
const URL_OK = `${ORIGIN}/agent-client/bootstrap?ticket=${TICKET}`;

function sha256(value) {
  return crypto.createHash('sha256').update(value).digest('hex');
}

function fakeClipboard(initial = '') {
  let value = initial;
  return {
    readText: () => value,
    writeText: (next) => {
      value = next;
    },
    peek: () => value,
  };
}

test('extractBootstrapLink 只接受当前服务器 origin、bootstrap 路径与合法 ticket', () => {
  const parsed = extractBootstrapLink(URL_OK, ORIGIN);
  assert.ok(parsed);
  assert.deepEqual(Object.keys(parsed).sort(), ['ticketHash', 'url']);
  assert.equal(parsed.ticketHash, sha256(TICKET));
  assert.equal(parsed.url, URL_OK);
  // 返回对象不包含明文 ticket 字段
  assert.equal(parsed.ticket, undefined);
  assert.equal(JSON.stringify(parsed).includes(TICKET), true, 'url 仍用于导航');

  assert.equal(extractBootstrapLink(`  ${URL_OK}\n`, ORIGIN).ticketHash, sha256(TICKET));
  assert.equal(extractBootstrapLink(`${URL_OK}\nextra`, ORIGIN), null);
  assert.equal(extractBootstrapLink(URL_OK.replace('127.0.0.1:18765', '127.0.0.1:18766'), ORIGIN), null);
  assert.equal(extractBootstrapLink(`${URL_OK}&x=1`, ORIGIN), null);
  assert.equal(extractBootstrapLink(`${URL_OK}&ticket=second`, ORIGIN), null);
  assert.equal(extractBootstrapLink(`${URL_OK}#frag`, ORIGIN), null);
  assert.equal(extractBootstrapLink(`${URL_OK}#`, ORIGIN), null);
  assert.equal(extractBootstrapLink(`${ORIGIN}/agent-bridge/workspace?ticket=${TICKET}`, ORIGIN), null);
  assert.equal(extractBootstrapLink(`${ORIGIN}/agent-client/bootstrap`, ORIGIN), null);
  assert.equal(extractBootstrapLink(`${ORIGIN}/agent-client/bootstrap?ticket=`, ORIGIN), null);
  assert.equal(extractBootstrapLink(`${ORIGIN}/agent-client/bootstrap?ticket=bad%2Fslash`, ORIGIN), null);
  assert.equal(extractBootstrapLink(`${ORIGIN}/agent-client/bootstrap?ticket=has space`, ORIGIN), null);
  assert.equal(extractBootstrapLink(`https://127.0.0.1:18765/agent-client/bootstrap?ticket=${TICKET}`, ORIGIN), null);
  assert.equal(extractBootstrapLink('', ORIGIN), null);
  assert.equal(extractBootstrapLink(null, ORIGIN), null);
});

test('剪贴板自动识别：命中一次后清空票据并去重，集合有上限', async () => {
  const clip = fakeClipboard(URL_OK);
  const opened = [];
  const notices = [];
  const watcher = createClipboardWatcher({
    clipboard: clip,
    allowedOrigin: ORIGIN,
    onOpen: (entry) => opened.push(entry),
    onNotice: (message, options) => notices.push({ message, options }),
    maxConsumed: 2,
  });

  const hit = await watcher.check();
  assert.ok(hit);
  assert.equal(opened.length, 1);
  assert.equal(opened[0].source, 'clipboard');
  assert.equal(opened[0].ticketHash, sha256(TICKET));
  assert.equal(clip.peek(), '');
  assert.equal(notices.length, 1);
  assert.match(notices[0].message, /已从剪贴板识别直达链接/);
  assert.equal(notices[0].options.duration, 2500);

  // 相同票据再次出现不会重复消费（即使剪贴板又出现相同文本）
  clip.writeText(URL_OK);
  assert.equal(await watcher.check(), null);
  assert.equal(opened.length, 1);
  assert.equal(watcher.consumedCount(), 1);

  // 容量上限 2：第三个不同票据会淘汰最早的摘要
  clip.writeText(`${ORIGIN}/agent-client/bootstrap?ticket=ticket-two`);
  assert.ok(await watcher.check());
  clip.writeText(`${ORIGIN}/agent-client/bootstrap?ticket=ticket-three`);
  assert.ok(await watcher.check());
  assert.equal(watcher.consumedCount(), 2);
  assert.equal(watcher.hasConsumed(sha256(TICKET)), false);
  assert.equal(watcher.hasConsumed(sha256('ticket-three')), true);
});

test('Electron 45 Promise 剪贴板：异步 readText/writeText 也能识别并清空票据', async () => {
  const clip = fakeClipboard(URL_OK);
  const asyncClipboard = {
    readText: async () => clip.readText(),
    writeText: async (value) => clip.writeText(value),
  };
  const opened = [];
  const watcher = createClipboardWatcher({
    clipboard: asyncClipboard,
    allowedOrigin: ORIGIN,
    onOpen: (entry) => opened.push(entry),
  });
  const hit = await watcher.check();
  assert.ok(hit);
  assert.equal(opened.length, 1);
  assert.equal(clip.peek(), '');
});

test('手动粘贴兜底：非法链接给出中文提示，合法链接可打开且重复使用被拒', async () => {
  const clip = fakeClipboard('');
  const opened = [];
  const watcher = createClipboardWatcher({
    clipboard: clip,
    allowedOrigin: ORIGIN,
    onOpen: (entry) => opened.push(entry),
  });

  const invalid = await watcher.submitManual('http://evil.example/agent-client/bootstrap?ticket=abc');
  assert.equal(invalid.ok, false);
  assert.match(invalid.error, /不是当前服务器的合法直达链接/);
  assert.match(invalid.error, /agent-client\/bootstrap/);

  const ok = await watcher.submitManual(URL_OK);
  assert.equal(ok.ok, true);
  assert.equal(opened.length, 1);
  assert.equal(opened[0].source, 'manual');

  // 剪贴板含首尾换行/空白时，手动粘贴去空白文本后也能正确清空原剪贴板票据
  const ticketWithNewline = `${ORIGIN}/agent-client/bootstrap?ticket=trimmed-ticket`;
  clip.writeText(`  ${ticketWithNewline}\r\n`);
  const trimmedOk = await watcher.submitManual(ticketWithNewline);
  assert.equal(trimmedOk.ok, true);
  assert.equal(clip.peek(), '');

  const duplicate = await watcher.submitManual(URL_OK);
  assert.equal(duplicate.ok, false);
  assert.match(duplicate.error, /已经在本次客户端会话中使用过/);
  assert.equal(opened.length, 2);
});

test('剪贴板非直达文本或读取异常时静默忽略', async () => {
  const opened = [];
  const clip = fakeClipboard('随便一段文字');
  const watcher = createClipboardWatcher({
    clipboard: clip,
    allowedOrigin: ORIGIN,
    onOpen: (entry) => opened.push(entry),
  });
  assert.equal(await watcher.check(), null);
  const throwing = {
    readText() {
      throw new Error('clipboard busy');
    },
    writeText() {},
  };
  const watcher2 = createClipboardWatcher({
    clipboard: throwing,
    allowedOrigin: ORIGIN,
    onOpen: (entry) => opened.push(entry),
  });
  assert.equal(await watcher2.check(), null);
  const rejecting = {
    readText: () => Promise.reject(new Error('clipboard denied')),
    writeText: async () => {},
  };
  const watcher3 = createClipboardWatcher({
    clipboard: rejecting,
    allowedOrigin: ORIGIN,
    onOpen: (entry) => opened.push(entry),
  });
  assert.equal(await watcher3.check(), null);
  assert.equal(opened.length, 0);
});
