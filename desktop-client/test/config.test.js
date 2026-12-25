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
  resolveConfigPath,
  validateServerUrl,
} = require('../src/config');

test('validateServerUrl 接受 IPv4 / IPv6 与显式/默认端口', () => {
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

test('resolveConfigPath 优先级：环境变量 > 打包目录 > 开发目录', () => {
  const envPath = resolveConfigPath({
    env: { AGENT_BRIDGE_CLIENT_CONFIG: '/tmp/custom.json' },
    isPackaged: true,
    moduleDir: '/app/src',
    execPath: '/app/bin/AgentBridgeClient.exe',
  });
  assert.equal(envPath, path.resolve('/tmp/custom.json'));
  const packaged = resolveConfigPath({
    env: {},
    isPackaged: true,
    moduleDir: '/app/resources/app/src',
    execPath: '/app/AgentBridgeClient.exe',
  });
  assert.equal(packaged, path.join('/app', 'config.json'));
  const dev = resolveConfigPath({
    env: {},
    isPackaged: false,
    moduleDir: '/repo/desktop-client/src',
    execPath: '/x/electron',
  });
  assert.equal(dev, path.join('/repo/desktop-client', 'config.json'));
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
