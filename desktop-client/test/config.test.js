'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const {
  DEFAULT_PLACEHOLDER_URL,
  ConfigValidationError,
  loadConfig,
  loadConfigFromText,
  loadClientConfig,
  validateServerUrl,
} = require('../src/config');

test('validateServerUrl 接受规范 IPv4 / IPv6 与显式/默认端口', () => {
  assert.deepEqual(validateServerUrl('http://127.0.0.1:8765'), {
    origin: 'http://127.0.0.1:8765',
    host: '127.0.0.1',
    port: 8765,
    proxyBypassRule: '127.0.0.1:8765',
  });
  assert.deepEqual(validateServerUrl('http://192.168.0.118:18765/'), {
    origin: 'http://192.168.0.118:18765',
    host: '192.168.0.118',
    port: 18765,
    proxyBypassRule: '192.168.0.118:18765',
  });
  const v6 = validateServerUrl('http://[::1]:8765');
  assert.equal(v6.origin, 'http://[::1]:8765');
  assert.equal(v6.host, '::1');
  assert.equal(v6.port, 8765);
  assert.equal(v6.proxyBypassRule, '[::1]:8765');
  const v6Ula = validateServerUrl('http://[fd00::1]:8765');
  assert.equal(v6Ula.origin, 'http://[fd00::1]:8765');
  const defaultPort = validateServerUrl('http://127.0.0.1');
  assert.equal(defaultPort.port, 80);
  assert.equal(defaultPort.origin, 'http://127.0.0.1');
  assert.equal(defaultPort.proxyBypassRule, '127.0.0.1:80');
});

test('validateServerUrl 严格拒绝域名、localhost、https、凭据、路径、查询与占位符', () => {
  const badInputs = [
    '',
    'not a url',
    DEFAULT_PLACEHOLDER_URL,
    'http://<SERVER_IP>:8765',
    'https://127.0.0.1:8765',
    'ftp://127.0.0.1:8765',
    'http://localhost:8765',
    'http://example.com:8765',
    'http://gateway.local:8765',
    'http://127.0.0.1.evil.com:8765',
    'http://user:pass@127.0.0.1:8765',
    'http://user@127.0.0.1:8765',
    'http://127.0.0.1:8765/?a=1',
    'http://127.0.0.1:8765?',
    'http://127.0.0.1:8765/agent-bridge',
    'http://127.0.0.1:8765/#hash',
    'http://127.0.0.1:8765#',
    'http://127.0.0.1:0',
    'http://127.0.0.1:70000',
  ];
  for (const input of badInputs) {
    assert.throws(
      () => validateServerUrl(input),
      ConfigValidationError,
      `应拒绝：${input}`,
    );
  }
  assert.throws(() => validateServerUrl(null), ConfigValidationError);
  assert.throws(() => validateServerUrl(123), ConfigValidationError);
});

test('validateServerUrl 拒绝十进制/十六进制/八进制/简写 IPv4、未指定/广播/组播/保留地址与漂移写法', () => {
  const badInputs = [
    'http://3221225985:8765', // 十进制 192.0.2.1
    'http://2130706433:8765', // 十进制 127.0.0.1
    'http://0x7f000001:8765', // 十六进制
    'http://0177.0.0.1:8765', // 八进制
    'http://127.1:8765', // 简写
    'http://127.0.1:8765',
    'http://0.0.0.0:8765',
    'http://0.1.2.3:8765',
    'http://255.255.255.255:8765',
    'http://224.0.0.1:8765',
    'http://239.255.255.250:8765',
    'http://240.0.0.1:8765',
    'http://169.254.1.1:8765',
    'http://192.0.2.1:8765',
    'http://198.51.100.1:8765',
    'http://203.0.113.1:8765',
    'http://198.18.0.1:8765',
    'http://192.0.0.1:8765',
    'http://127.0.0.1:08765', // 前导零端口
    'http://127.0.0.1:',
    'http://127.0.0.1:8765\\evil',
    'http://[::]:8765',
    'http://[ff02::1]:8765',
    'http://[fe80::1]:8765',
    'http://[::ffff:127.0.0.1]:8765',
    'http://[::ffff:7f00:1]:8765',
    'http://[::2]:8765',
    'http://[0:0:0:0:0:0:0:1]:8765',
    'http://[100::1]:8765',
    'http://[3fff::1]:8765',
    'http://[3fff:0fff::1]:8765',
    'http://[2001:db8::1]:8765',
    'http://[2001:DB8::1]:8765',
    'http://[2001::1]:8765',
    'http://[2001:2::1]:8765',
    'http://[2001:10::1]:8765',
    'http://[2001:20::1]:8765',
    'http://[2002::1]:8765',
    'http://[64:ff9b::1]:8765',
    'http://[ff02::1]:8765',
    'http://[fec0::1]:8765',
    'http://[4000::1]:8765',
    'http://[5f00::1]:8765',
    'http://[::]:8765',
    'http://[::2]:8765',
    'http://[fe80::1%25en0]:8765',
    'http://[::1]:08765',
    'http://127.0.0.1.:8765',
    'http://127.0.0.1:8765//',
  ];
  for (const input of badInputs) {
    assert.throws(
      () => validateServerUrl(input),
      ConfigValidationError,
      `应拒绝：${input}`,
    );
  }
});

test('便携客户端使用内置地址，用户配置覆盖且无效时拒网', (t) => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'ab-client-config-'));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const appDir = path.join(tmp, 'app');
  const userDataDir = path.join(tmp, 'profile');
  fs.mkdirSync(appDir);
  fs.mkdirSync(userDataDir);
  const bundled = path.join(appDir, 'config.json');
  const override = path.join(userDataDir, 'config.json');
  const options = { isPackaged: true, appDir, userDataDir };

  fs.writeFileSync(bundled, '{"serverUrl":"http://<SERVER_IP>:8765"}');
  assert.equal(loadClientConfig(options).ok, false);
  assert.equal(loadClientConfig(options).configPath, override);

  fs.writeFileSync(bundled, '{"serverUrl":"http://127.0.0.1:18765"}');
  assert.equal(loadClientConfig(options).config.origin, 'http://127.0.0.1:18765');
  fs.writeFileSync(override, '{"serverUrl":"http://10.0.0.1:8765"}');
  assert.equal(loadClientConfig(options).config.origin, 'http://10.0.0.1:8765');
  assert.equal(loadClientConfig({ ...options, isPackaged: false }).configPath, bundled);

  fs.writeFileSync(override, '{"serverUrl":"http://user:secret@10.0.0.1:8765"}');
  assert.equal(loadClientConfig(options).ok, false);
  assert.equal(loadClientConfig(options).configPath, override);
});

test('边界：私有/回环/全局单播 IPv4 与 IPv6 可用，保留/文档/丢弃专用段拒绝', () => {
  const allowed = [
    'http://127.0.0.1:8765',
    'http://10.0.0.1:8765',
    'http://172.16.0.1:8765',
    'http://192.168.1.1:8765',
    'http://8.8.8.8:8765',
    'http://[::1]:8765',
    'http://[fd00::1]:8765',
    'http://[fc00::1]:8765',
    'http://[2606:4700::1111]:8765',
    'http://[2a00:1450:4001::1]:8765',
  ];
  for (const input of allowed) {
    assert.doesNotThrow(() => validateServerUrl(input), `应接受：${input}`);
  }
  const denied = [
    'http://0.0.0.0:8765',
    'http://0.1.2.3:8765',
    'http://100.64.0.1:8765',
    'http://169.254.1.1:8765',
    'http://192.0.0.1:8765',
    'http://192.0.2.1:8765',
    'http://192.88.99.1:8765',
    'http://198.18.0.1:8765',
    'http://198.51.100.1:8765',
    'http://203.0.113.1:8765',
    'http://224.0.0.1:8765',
    'http://240.0.0.1:8765',
    'http://255.255.255.255:8765',
    'http://[::]:8765',
    'http://[::1:0:0:1]:8765',
    'http://[100::1]:8765',
    'http://[100::ffff:1]:8765',
    'http://[3fff::1]:8765',
    'http://[3fff:fff::1]:8765',
    'http://[2001:db8::1]:8765',
    'http://[2001::1]:8765',
    'http://[2002::1]:8765',
    'http://[fe80::1]:8765',
    'http://[fec0::1]:8765',
    'http://[ff00::1]:8765',
    'http://[::ffff:127.0.0.1]:8765',
    'http://[64:ff9b::7f00:1]:8765',
  ];
  for (const input of denied) {
    assert.throws(() => validateServerUrl(input), ConfigValidationError, `应拒绝：${input}`);
  }
});

test('源码护栏：生产 src 不含 E2E 环境变量测试入口，测试入口独立在 test/ 目录', () => {
  const srcRoot = path.join(__dirname, '..', 'src');
  const files = [];
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (entry.isFile() && /\.(js|mjs|cjs)$/.test(entry.name)) files.push(full);
    }
  };
  walk(srcRoot);
  const forbidden = [
    'AGENT_BRIDGE_CLIENT_E2E_SCRIPT',
    'AGENT_BRIDGE_CLIENT_CONFIG',
    'AGENT_BRIDGE_CLIENT_USER_DATA',
    'AGENT_BRIDGE_CLIENT_TEST_MODE',
    'e2e-driver',
    'e2e-main',
  ];
  for (const file of files) {
    const content = fs.readFileSync(file, 'utf8');
    for (const token of forbidden) {
      assert.equal(content.includes(token), false, `生产源码禁止包含测试入口：${path.relative(srcRoot, file)} -> ${token}`);
    }
  }
  assert.equal(fs.existsSync(path.join(__dirname, 'e2e-main.js')), true);
});

test('loadConfig / loadConfigFromText：缺失、非法 JSON、UTF-8 BOM、占位符与合法配置', () => {
  const good = loadConfigFromText('{"serverUrl":"http://127.0.0.1:18765"}', '/tmp/config.json');
  assert.equal(good.ok, true);
  assert.equal(good.config.origin, 'http://127.0.0.1:18765');

  const withBom = loadConfigFromText('\uFEFF{"serverUrl":"http://192.168.0.118:8765"}', '/tmp/config.json');
  assert.equal(withBom.ok, true);
  assert.equal(withBom.config.origin, 'http://192.168.0.118:8765');

  const placeholder = loadConfigFromText('{"serverUrl":"http://<SERVER_IP>:8765"}', '/tmp/config.json');
  assert.equal(placeholder.ok, false);
  assert.match(placeholder.error, /占位符/);
  assert.equal(placeholder.configPath, '/tmp/config.json');
  assert.match(placeholder.example, /serverUrl/);

  const broken = loadConfigFromText('{oops', '/tmp/config.json');
  assert.equal(broken.ok, false);
  assert.match(broken.error, /合法 JSON/);

  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'ab-config-'));
  try {
    const missing = loadConfig(path.join(tmp, 'missing.json'));
    assert.equal(missing.ok, false);
    assert.match(missing.error, /未找到配置文件/);
    assert.equal(missing.configPath, path.join(tmp, 'missing.json'));

    fs.writeFileSync(path.join(tmp, 'config.json'), '{"serverUrl":"http://10.1.2.3:9000"}', 'utf8');
    const loaded = loadConfig(path.join(tmp, 'config.json'));
    assert.equal(loaded.ok, true);
    assert.equal(loaded.config.port, 9000);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});
