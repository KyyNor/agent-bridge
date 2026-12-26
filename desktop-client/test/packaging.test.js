'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const {
  PLACEHOLDER_SERVER_URL,
  PORTABLE_README,
  formatConfigJson,
  parseServerToml,
  serverUrlFromToml,
  writePortableConfig,
  writePortableReadme,
} = require('../src/packaging');
const { buildSwitches } = require('../src/switches');

test('parseServerToml 只读取顶层 host/port/mode，忽略分节与注释', () => {
  const text = `
# Agent Bridge server config
host = "192.168.0.118" # 局域网地址
port = 18765
mode = "http"
admins = ["root"]

[identity]
host = "should-be-ignored"
port = 9999
mode = "https"
`;
  assert.deepEqual(parseServerToml(text), { host: '192.168.0.118', port: 18765, mode: 'http' });
  assert.deepEqual(parseServerToml("host = '10.0.0.5'\nport = 8000\n"), {
    host: '10.0.0.5',
    port: 8000,
    mode: undefined,
  });
  assert.deepEqual(parseServerToml(''), { host: undefined, port: undefined, mode: undefined });
});

test('serverUrlFromToml：具体 IP 自动填入，https/通配/域名回落占位符并说明原因', () => {
  const concrete = serverUrlFromToml('host = "192.168.0.118"\nport = 18765\nmode = "http"\n');
  assert.equal(concrete.serverUrl, 'http://192.168.0.118:18765');
  assert.equal(concrete.placeholder, false);

  const httpsMode = serverUrlFromToml('host = "192.168.0.118"\nport = 18765\nmode = "https"\n');
  assert.equal(httpsMode.serverUrl, PLACEHOLDER_SERVER_URL);
  assert.equal(httpsMode.placeholder, true);
  assert.match(httpsMode.reason, /https/i);

  const httpsUpper = serverUrlFromToml('host = "192.168.0.118"\nport = 18765\nmode = "HTTPS"\n');
  assert.equal(httpsUpper.serverUrl, PLACEHOLDER_SERVER_URL);
  assert.equal(httpsUpper.placeholder, true);
  assert.match(httpsUpper.reason, /https/i);

  const v6 = serverUrlFromToml('host = "::1"\nport = 8765\n');
  assert.equal(v6.serverUrl, 'http://[::1]:8765');
  assert.equal(v6.placeholder, false);

  const wildcard = serverUrlFromToml('host = "0.0.0.0"\nport = 18765\n');
  assert.equal(wildcard.serverUrl, PLACEHOLDER_SERVER_URL);
  assert.equal(wildcard.placeholder, true);
  assert.match(wildcard.reason, /通配/);

  const wildcardV6 = serverUrlFromToml('host = "::"\nport = 18765\n');
  assert.equal(wildcardV6.placeholder, true);

  const localhost = serverUrlFromToml('host = "localhost"\nport = 18765\n');
  assert.equal(localhost.serverUrl, PLACEHOLDER_SERVER_URL);
  assert.equal(localhost.placeholder, true);
  assert.match(localhost.reason, /不是具体 IP/);

  const badPort = serverUrlFromToml('host = "127.0.0.1"\nport = 70000\n');
  assert.equal(badPort.placeholder, true);
  assert.match(badPort.reason, /port/);

  const defaults = serverUrlFromToml('');
  assert.equal(defaults.serverUrl, 'http://127.0.0.1:8765');
});

test('config.json 与 使用说明.txt 生成逻辑', () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'ab-pack-'));
  try {
    const config = writePortableConfig(tmp, 'http://192.168.0.118:18765');
    assert.equal(config.path, path.join(tmp, 'config.json'));
    assert.deepEqual(JSON.parse(fs.readFileSync(config.path, 'utf8')), {
      serverUrl: 'http://192.168.0.118:18765',
    });
    assert.equal(
      formatConfigJson('http://127.0.0.1:8765'),
      '{\n  "serverUrl": "http://127.0.0.1:8765"\n}\n',
    );
    const readme = writePortableReadme(tmp);
    const content = fs.readFileSync(readme.path, 'utf8');
    assert.ok(content.startsWith('\uFEFF'));
    assert.ok(content.includes('config.json'));
    assert.ok(content.includes('AgentBridgeClient.exe'));
    assert.ok(PORTABLE_README.includes('Ctrl+Alt+V'));
    assert.ok(PORTABLE_README.includes('Ctrl+Shift+L'));
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('L1 switches 覆盖零 DNS、WebRTC、DNS 预取/DoH/预连接、后台联网与不安全来源放行', () => {
  const switches = buildSwitches({
    origin: 'http://192.168.0.118:18765',
    host: '192.168.0.118',
    port: 18765,
    proxyBypassRule: '192.168.0.118:18765',
  });
  const map = new Map(switches);
  assert.equal(map.get('host-resolver-rules'), 'MAP * ~NOTFOUND, EXCLUDE 192.168.0.118');
  assert.equal(map.get('force-webrtc-ip-handling-policy'), 'disable_non_proxied_udp');
  assert.equal(map.get('dns-over-https-mode'), 'off');
  for (const flag of [
    'disable-background-networking',
    'disable-component-update',
    'disable-component-extensions-with-background-pages',
    'disable-domain-reliability',
    'disable-sync',
    'no-pings',
    'disable-client-side-phishing-detection',
    'disable-default-apps',
    'disable-extensions',
    'dns-prefetch-disable',
    'disable-preconnect',
    'disable-quic',
  ]) {
    assert.equal(map.has(flag), true, flag);
    assert.equal(map.get(flag), null);
  }
  const disabledFeatures = map.get('disable-features').split(',');
  for (const feature of [
    'MediaRouter',
    'DialMediaRouteProvider',
    'AutofillServerCommunication',
    'OptimizationHints',
    'Translate',
    'DnsOverHttps',
    'AsyncDns',
    'CertificateTransparencyComponentUpdater',
    'NetworkTimeServiceQuerying',
    'WebRtcHideLocalIpsWithMdns',
    'NetworkPrediction',
  ]) {
    assert.ok(disabledFeatures.includes(feature), feature);
  }
  assert.equal(
    map.get('unsafely-treat-insecure-origin-as-secure'),
    'http://192.168.0.118:18765',
  );

  const noConfig = new Map(buildSwitches(null));
  assert.equal(noConfig.get('host-resolver-rules'), 'MAP * ~NOTFOUND');
  assert.equal(noConfig.has('unsafely-treat-insecure-origin-as-secure'), false);

  const loopbackTarget = new Map(
    buildSwitches({
      origin: 'http://127.0.0.1:8765',
      host: '127.0.0.1',
      port: 8765,
      proxyBypassRule: '127.0.0.1:8765',
    }),
  );
  assert.equal(loopbackTarget.get('host-resolver-rules'), 'MAP * ~NOTFOUND, EXCLUDE 127.0.0.1');

  const ipv6Switches = new Map(
    buildSwitches({
      origin: 'http://[::1]:8765',
      host: '::1',
      port: 8765,
      proxyBypassRule: '[::1]:8765',
    }),
  );
  assert.equal(
    ipv6Switches.get('host-resolver-rules'),
    'MAP * ~NOTFOUND, EXCLUDE ::1, EXCLUDE [::1]',
  );
  assert.equal(ipv6Switches.get('unsafely-treat-insecure-origin-as-secure'), 'http://[::1]:8765');
});
