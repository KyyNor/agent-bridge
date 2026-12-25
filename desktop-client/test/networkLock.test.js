'use strict';

const assert = require('node:assert/strict');
const http = require('node:http');
const net = require('node:net');
const test = require('node:test');

const {
  ISOLATED_CLIENT_UA_TOKEN,
  buildUserAgent,
  configureProxyLock,
  describeTarget,
  formatHostPort,
  isShellLocalUrlAllowed,
  isUrlAllowed,
  proxySettingsFor,
  sanitizeUrlForDisplay,
  setUserAgentHeader,
  startBlockerProxy,
} = require('../src/networkLock');

const CONFIG = {
  origin: 'http://127.0.0.1:18765',
  host: '127.0.0.1',
  port: 18765,
  proxyBypassRule: '127.0.0.1:18765',
};
const LAN_CONFIG = {
  origin: 'http://192.168.0.118:18765',
  host: '192.168.0.118',
  port: 18765,
  proxyBypassRule: '192.168.0.118:18765',
};

test('buildUserAgent 去掉 Electron 段、保留 Chrome 并追加 AgentBridgeClient/1.0', () => {
  const base =
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) agent-bridge-desktop-client/1.0.0 Chrome/146.0.7680.65 Electron/45.8.2 Safari/537.36';
  const ua = buildUserAgent(base);
  assert.equal(
    ua,
    `Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) agent-bridge-desktop-client/1.0.0 Chrome/146.0.7680.65 Safari/537.36 ${ISOLATED_CLIENT_UA_TOKEN}`,
  );
  assert.ok(!/Electron\//.test(ua));
  assert.ok(/Chrome\//.test(ua));
  assert.equal(buildUserAgent(ua), ua, '重复调用不应追加多个 AgentBridgeClient 段');
  assert.throws(() => buildUserAgent('NoChromeHere'), /Chrome/);
  assert.throws(() => buildUserAgent(''), /User-Agent/);
});

test('isUrlAllowed：同源 HTTP/WS、blob/data/about:blank 放行，其余全部拒绝', () => {
  assert.equal(isUrlAllowed('http://127.0.0.1:18765/agent-bridge/workspace', CONFIG), true);
  assert.equal(isUrlAllowed('http://127.0.0.1:18765/agent-client/bootstrap?ticket=abc', CONFIG), true);
  assert.equal(isUrlAllowed('ws://127.0.0.1:18765/api/remote.mux', CONFIG), true);
  assert.equal(isUrlAllowed('http://192.168.0.118:18765/health', LAN_CONFIG), true);
  assert.equal(isUrlAllowed('ws://192.168.0.118:18765/ws', LAN_CONFIG), true);
  assert.equal(isUrlAllowed('blob:http://127.0.0.1:18765/1234-5678', CONFIG), true);
  assert.equal(isUrlAllowed('data:text/plain,hello', CONFIG), true);
  assert.equal(isUrlAllowed('about:blank', CONFIG), true);

  const denied = [
    'http://127.0.0.1:18766/',
    'http://127.0.0.1/',
    'http://192.168.0.118:18766/',
    'http://192.168.0.119:18765/',
    'http://dshfind.com/',
    'http://localhost:18765/',
    'https://127.0.0.1:18765/',
    'wss://127.0.0.1:18765/ws',
    'ws://127.0.0.1:18766/ws',
    'ws://dshfind.com/',
    'ftp://127.0.0.1:18765/',
    'file:///etc/passwd',
    'mailto:a@b.com',
    'blob:http://127.0.0.1:18766/1234',
    'blob:null/1234',
    'about:srcdoc',
    'http://user:pass@127.0.0.1:18765/',
  ];
  for (const url of denied) {
    assert.equal(isUrlAllowed(url, CONFIG), false, `应拒绝：${url}`);
  }
  assert.equal(isUrlAllowed('http://127.0.0.1:18765/', null), false);
});

test('isShellLocalUrlAllowed 只允许本地壳层目录文件与内联资源', () => {
  assert.equal(isShellLocalUrlAllowed('file:///repo/desktop-client/src/shell/index.html', '/repo/desktop-client/src/shell'), true);
  assert.equal(isShellLocalUrlAllowed('file:///etc/passwd', '/repo/desktop-client/src/shell'), false);
  assert.equal(isShellLocalUrlAllowed('file:///repo/desktop-client/src/shell-other/a.js', '/repo/desktop-client/src/shell'), false);
  assert.equal(isShellLocalUrlAllowed('http://127.0.0.1:18765/health', '/repo/desktop-client/src/shell'), false);
  assert.equal(isShellLocalUrlAllowed('about:blank', '/repo/desktop-client/src/shell'), true);
  assert.equal(isShellLocalUrlAllowed('data:text/css,body{}', '/repo/desktop-client/src/shell'), true);
});

test('describeTarget / sanitizeUrlForDisplay 不泄露 ticket 明文', () => {
  assert.equal(
    describeTarget('http://dshfind.com/path?ticket=secret'),
    'dshfind.com:80/path',
  );
  assert.equal(describeTarget('http://127.0.0.1:18766/x'), '127.0.0.1:18766/x');
  assert.equal(describeTarget('ws://dshfind.com/'), 'dshfind.com:80');
  assert.equal(describeTarget('https://example.com/'), 'example.com:443');
  assert.ok(!describeTarget('http://127.0.0.1:18765/agent-client/bootstrap?ticket=abc').includes('ticket=abc'));
  const display = sanitizeUrlForDisplay('http://127.0.0.1:18765/agent-client/bootstrap?ticket=secret');
  assert.ok(!display.includes('secret'));
  assert.ok(display.includes('ticket=***'));
  const { redactSensitiveText } = require('../src/networkLock');
  assert.equal(redactSensitiveText('<a href="http://x/?ticket=secret">hi</a>'), '<a href="http://x/?ticket=***">hi</a>');
  assert.equal(redactSensitiveText('<http://x/?ticket=secret>'), '<http://x/?ticket=***>');
  assert.equal(formatHostPort('::1', 8765), '[::1]:8765');
  assert.equal(formatHostPort('127.0.0.1', 8765), '127.0.0.1:8765');
});

test('setUserAgentHeader 覆盖大小写不同的 User-Agent，proxySettings 使用 <-loopback>', () => {
  const headers = setUserAgentHeader(
    { 'user-agent': 'old', Accept: 'text/html', 'User-Agent': 'older' },
    'AgentBridgeClient/1.0',
  );
  assert.equal(headers['User-Agent'], 'AgentBridgeClient/1.0');
  assert.equal(headers['user-agent'], undefined);
  assert.equal(headers.Accept, 'text/html');

  const settings = proxySettingsFor(CONFIG, 45678);
  assert.equal(settings.mode, 'fixed_servers');
  assert.equal(settings.proxyRules, 'http://127.0.0.1:45678');
  assert.equal(settings.proxyBypassRules, '<-loopback>;127.0.0.1:18765');
  const settingsNoConfig = proxySettingsFor(null, 45678);
  assert.equal(settingsNoConfig.proxyBypassRules, '<-loopback>');

  const fakeSession = {
    setProxy: async (value) => {
      fakeSession.proxy = value;
    },
  };
  return configureProxyLock(fakeSession, CONFIG, 45678).then(() => {
    assert.deepEqual(fakeSession.proxy, settings);
  });
});

function readAll(socket) {
  return new Promise((resolve) => {
    let data = '';
    socket.setEncoding('utf8');
    socket.on('data', (chunk) => {
      data += chunk;
    });
    socket.on('close', () => resolve(data));
    socket.on('error', () => resolve(data));
  });
}

test('403 阻断代理：HTTP 代理请求与 CONNECT 隧道均返回 403 并记录拦截，不发任何出站连接', async () => {
  const blocks = [];
  const blocker = await startBlockerProxy({ onBlock: (entry) => blocks.push(entry) });
  try {
    const status = await new Promise((resolve, reject) => {
      const req = http.request(
        {
          host: '127.0.0.1',
          port: blocker.port,
          method: 'GET',
          path: 'http://dshfind.com/secret',
          headers: { Host: 'dshfind.com' },
        },
        (res) => {
          let body = '';
          res.setEncoding('utf8');
          res.on('data', (chunk) => {
            body += chunk;
          });
          res.on('end', () => resolve({ code: res.statusCode, body }));
        },
      );
      req.on('error', reject);
      req.end();
    });
    assert.equal(status.code, 403);
    assert.match(status.body, /403 Forbidden/);
    assert.equal(blocks.length, 1);
    assert.equal(blocks[0].layer, 'proxy');
    assert.equal(blocks[0].target, 'dshfind.com:80');

    const connectResponse = await new Promise((resolve, reject) => {
      const socket = net.connect({ host: '127.0.0.1', port: blocker.port }, () => {
        socket.write('CONNECT 127.0.0.1:18766 HTTP/1.1\r\nHost: 127.0.0.1:18766\r\n\r\n');
      });
      socket.on('error', reject);
      readAll(socket).then(resolve);
    });
    assert.match(connectResponse, /^HTTP\/1\.1 403 Forbidden/);
    assert.equal(blocks.length, 2);
    assert.equal(blocks[1].layer, 'proxy');
    assert.equal(blocks[1].method, 'CONNECT');
    assert.equal(blocks[1].target, '127.0.0.1:18766');

    const upgradeResponse = await new Promise((resolve, reject) => {
      const socket = net.connect({ host: '127.0.0.1', port: blocker.port }, () => {
        socket.write(
          'GET http://dshfind.com/ws HTTP/1.1\r\nHost: dshfind.com\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n',
        );
      });
      socket.on('error', reject);
      readAll(socket).then(resolve);
    });
    assert.match(upgradeResponse, /^HTTP\/1\.1 403 Forbidden/);
    assert.equal(blocks.length, 3);
    assert.equal(blocks[2].layer, 'proxy');
    assert.equal(blocks[2].method, 'UPGRADE');
    assert.equal(blocks[2].target, 'dshfind.com:80');
  } finally {
    await blocker.close();
  }
});

test('源码护栏：desktop-client/src 中严禁调用 shell.openExternal', () => {
  const fs = require('node:fs');
  const path = require('node:path');
  const srcRoot = path.join(__dirname, '..', 'src');
  const walk = (dir) => {
    const files = [];
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) files.push(...walk(full));
      else if (entry.isFile() && /\.(js|mjs|html)$/.test(entry.name)) files.push(full);
    }
    return files;
  };
  for (const file of walk(srcRoot)) {
    const content = fs.readFileSync(file, 'utf8');
    assert.equal(/openExternal/.test(content), false, `禁止出现 openExternal：${file}`);
  }
});
