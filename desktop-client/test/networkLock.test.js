'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');

const {
  DEAD_PROXY_URL,
  ISOLATED_CLIENT_UA_TOKEN,
  buildUserAgent,
  configureProxyLock,
  describeTarget,
  verifyDnsLock,
  verifyProxyLock,
  evaluateDownloadItem,
  formatHostPort,
  isShellLocalUrlAllowed,
  isUrlAllowed,
  proxySettingsFor,
  sanitizeUrlForDisplay,
  setUserAgentHeader,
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
    // 归一化漂移 / 非规范 IP 字面量 / 前导零端口
    'http://2130706433:18765/',
    'http://0x7f000001:18765/',
    'http://0177.0.0.1:18765/',
    'http://127.1:18765/',
    'http://127.0.0.1:08765/',
    'http://127.0.0.1.:18765/',
    'http://[::ffff:127.0.0.1]:18765/',
    'ws://2130706433:18765/ws',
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
  assert.equal(isShellLocalUrlAllowed('file://evil.example/repo/desktop-client/src/shell/index.html', '/repo/desktop-client/src/shell'), false);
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

test('setUserAgentHeader 覆盖大小写不同的 User-Agent，proxySettings 使用 0.0.0.0:0 死胡同代理与精确旁路', () => {
  const headers = setUserAgentHeader(
    { 'user-agent': 'old', Accept: 'text/html', 'User-Agent': 'older' },
    'AgentBridgeClient/1.0',
  );
  assert.equal(headers['User-Agent'], 'AgentBridgeClient/1.0');
  assert.equal(headers['user-agent'], undefined);
  assert.equal(headers.Accept, 'text/html');

  const settings = proxySettingsFor(CONFIG);
  assert.equal(settings.mode, 'fixed_servers');
  assert.equal(settings.proxyRules, DEAD_PROXY_URL);
  assert.equal(settings.proxyRules, 'http://0.0.0.0:0');
  assert.equal(settings.proxyBypassRules, '<-loopback>;127.0.0.1:18765');
  const settingsNoConfig = proxySettingsFor(null);
  assert.equal(settingsNoConfig.proxyBypassRules, '<-loopback>');
  assert.equal(settingsNoConfig.proxyRules, DEAD_PROXY_URL);

  const fakeSession = {
    setProxy: async (value) => {
      fakeSession.proxy = value;
    },
    resolveProxy: async (url) => {
      if (url === 'http://127.0.0.1:18765/' || url === 'ws://127.0.0.1:18765/') return 'DIRECT';
      return 'PROXY 0.0.0.0:0';
    },
  };
  return configureProxyLock(fakeSession, CONFIG).then(() => {
    assert.deepEqual(fakeSession.proxy, settings);
  });
});

test('verifyProxyLock：目标必须 DIRECT，同 IP 其它端口/域名必须死胡同代理且无 DIRECT 回退', async () => {
  const makeSession = (overrides = {}) => ({
    resolveProxy: async (url) => {
      if (overrides[url]) return overrides[url];
      if (url === 'http://127.0.0.1:18765/' || url === 'ws://127.0.0.1:18765/') return 'DIRECT';
      return 'PROXY 0.0.0.0:0';
    },
  });
  await verifyProxyLock(makeSession(), CONFIG);

  // 同 IP 其它端口返回 DIRECT -> 必须报错
  await assert.rejects(
    verifyProxyLock(
      makeSession({ 'http://127.0.0.1:1/': 'DIRECT' }),
      CONFIG,
    ),
    /代理白名单自检失败/,
  );
  // 非目标出现 DIRECT fallback -> 必须报错
  await assert.rejects(
    verifyProxyLock(
      makeSession({ 'http://blocked-host.invalid/': 'PROXY 0.0.0.0:0; DIRECT' }),
      CONFIG,
    ),
    /代理白名单自检失败/,
  );
  // 目标没有 DIRECT -> 必须报错
  await assert.rejects(
    verifyProxyLock(
      makeSession({ 'http://127.0.0.1:18765/': 'PROXY 0.0.0.0:0' }),
      CONFIG,
    ),
    /代理白名单自检失败/,
  );
  // config 为空时所有地址必须走死胡同代理
  await verifyProxyLock(
    { resolveProxy: async () => 'PROXY 0.0.0.0:0' },
    null,
  );
  await assert.rejects(
    verifyProxyLock({ resolveProxy: async () => 'DIRECT' }, null),
    /全拒网代理自检失败/,
  );
  await assert.rejects(
    verifyProxyLock({}, CONFIG),
    /无法验证代理锁定/,
  );
});

test('verifyDnsLock：localhost 必须返回 ERR_NAME_NOT_RESOLVED，否则 fail-closed', async () => {
  const makeModule = (fetchError) => ({
    fromPartition: () => ({
      setProxy: async () => {},
      fetch: async () => {
        if (fetchError) throw new Error(fetchError);
        return { status: 200 };
      },
    }),
  });
  assert.equal(await verifyDnsLock(makeModule('net::ERR_NAME_NOT_RESOLVED (-105)'), CONFIG), true);
  await assert.rejects(verifyDnsLock(makeModule('net::ERR_CONNECTION_REFUSED'), CONFIG), /DNS 零解析自检失败/);
  await assert.rejects(verifyDnsLock(makeModule(''), CONFIG), /DNS 零解析自检失败/);
  await assert.rejects(verifyDnsLock(null, CONFIG), /无法验证 DNS 锁/);
});

test('evaluateDownloadItem 校验完整重定向链：任一读取失败或任一项非白名单都 fail-closed', () => {
  const makeItem = (current, chain) => ({
    getURL: () => current,
    getURLChain: () => chain,
  });
  const allowed = 'http://127.0.0.1:18765/agent-bridge/file.zip';
  const allowed2 = 'http://127.0.0.1:18765/agent-bridge/file-v2.zip';
  const external = 'http://127.0.0.1:18766/external.zip';
  const domain = 'http://dshfind.com/external.zip';

  assert.equal(evaluateDownloadItem(makeItem(allowed, [allowed]), CONFIG).ok, true);
  assert.equal(evaluateDownloadItem(makeItem(allowed2, [allowed, allowed2]), CONFIG).ok, true);

  // 链中任一项越界（即使末项/当前 URL 合法）也必须拒绝
  assert.equal(evaluateDownloadItem(makeItem(allowed2, [external, allowed2]), CONFIG).ok, false);
  assert.equal(evaluateDownloadItem(makeItem(allowed2, [allowed, domain, allowed2]), CONFIG).ok, false);
  assert.equal(evaluateDownloadItem(makeItem(external, [allowed, external]), CONFIG).ok, false);
  assert.equal(evaluateDownloadItem(makeItem(allowed, [external]), CONFIG).ok, false);

  // getURLChain 抛错、返回非数组、空数组、空项都必须 fail-closed
  assert.equal(
    evaluateDownloadItem(
      {
        getURL: () => allowed,
        getURLChain: () => {
          throw new Error('read failed');
        },
      },
      CONFIG,
    ).ok,
    false,
  );
  assert.equal(
    evaluateDownloadItem(
      {
        getURL: () => {
          throw new Error('read failed');
        },
        getURLChain: () => [allowed],
      },
      CONFIG,
    ).ok,
    false,
  );
  assert.equal(evaluateDownloadItem(makeItem(allowed, null), CONFIG).ok, false);
  assert.equal(evaluateDownloadItem(makeItem(allowed, []), CONFIG).ok, false);
  assert.equal(evaluateDownloadItem(makeItem(allowed, [allowed, '']), CONFIG).ok, false);
  assert.equal(evaluateDownloadItem(makeItem(allowed, [allowed, 123]), CONFIG).ok, false);
  assert.equal(evaluateDownloadItem({ getURL: () => allowed }, CONFIG).ok, false);
  assert.equal(evaluateDownloadItem(makeItem(allowed, [allowed]), null).ok, false);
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

test('源码护栏：networkLock 不启动本地监听端口（无 http.createServer/listen）', () => {
  const fs = require('node:fs');
  const path = require('node:path');
  const content = fs.readFileSync(path.join(__dirname, '..', 'src', 'networkLock.js'), 'utf8');
  assert.equal(/createServer\s*\(/.test(content), false);
  assert.equal(/\.listen\s*\(/.test(content), false);
});
