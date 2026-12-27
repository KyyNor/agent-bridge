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
const { buildSwitches, verifyRuntimeSwitches, VERIFIED_BOOLEAN_SWITCHES, VERIFIED_STRING_SWITCHES } = require('../src/switches');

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

test('L1 switches 仅保留 Windows Electron 45.8.2 二进制可验证的开关，并可在运行时校验', () => {
  const switches = buildSwitches({
    origin: 'http://192.168.0.118:18765',
    host: '192.168.0.118',
    port: 18765,
  });
  const map = new Map(switches);
  assert.equal(map.size, 3);
  assert.equal(map.get('host-resolver-rules'), 'MAP * ~NOTFOUND, EXCLUDE 192.168.0.118');
  assert.equal(map.get('disable-quic'), null);
  assert.equal(
    map.get('unsafely-treat-insecure-origin-as-secure'),
    'http://192.168.0.118:18765',
  );
  assert.deepEqual(VERIFIED_BOOLEAN_SWITCHES, ['disable-quic']);
  assert.deepEqual(VERIFIED_STRING_SWITCHES, ['host-resolver-rules']);

  const noConfig = new Map(buildSwitches(null));
  assert.equal(noConfig.get('host-resolver-rules'), 'MAP * ~NOTFOUND');
  assert.equal(noConfig.has('unsafely-treat-insecure-origin-as-secure'), false);

  const loopbackTarget = new Map(
    buildSwitches({
      origin: 'http://127.0.0.1:8765',
      host: '127.0.0.1',
      port: 8765,
    }),
  );
  assert.equal(loopbackTarget.get('host-resolver-rules'), 'MAP * ~NOTFOUND, EXCLUDE 127.0.0.1');

  const ipv6Switches = new Map(
    buildSwitches({
      origin: 'http://[::1]:8765',
      host: '::1',
      port: 8765,
    }),
  );
  assert.equal(
    ipv6Switches.get('host-resolver-rules'),
    'MAP * ~NOTFOUND, EXCLUDE ::1, EXCLUDE [::1]',
  );
  assert.equal(ipv6Switches.get('unsafely-treat-insecure-origin-as-secure'), 'http://[::1]:8765');

  // 运行时校验：开关不匹配必须抛错（fail-closed）
  const makeApp = (values) => ({
    commandLine: {
      getSwitchValue: (name) => values[name] || '',
      hasSwitch: (name) => Object.prototype.hasOwnProperty.call(values, name),
    },
  });
  const config = { origin: 'http://192.168.0.118:18765', host: '192.168.0.118', port: 18765 };
  assert.doesNotThrow(() =>
    verifyRuntimeSwitches(
      makeApp({
        'host-resolver-rules': 'MAP * ~NOTFOUND, EXCLUDE 192.168.0.118',
        'disable-quic': '',
      }),
      config,
    ),
  );
  assert.throws(
    () =>
      verifyRuntimeSwitches(
        makeApp({ 'host-resolver-rules': 'MAP * ~NOTFOUND', 'disable-quic': '' }),
        config,
      ),
    /host-resolver-rules 未生效/,
  );
  assert.throws(
    () =>
      verifyRuntimeSwitches(
        makeApp({ 'host-resolver-rules': 'MAP * ~NOTFOUND, EXCLUDE 192.168.0.118' }),
        config,
      ),
    /disable-quic/,
  );
});

test('verifyProductionPackage：校验源码一致、无测试入口且 exe 含关键开关字符串', async () => {
  const { pathToFileURL } = require('node:url');
  const { verifyProductionPackage } = await import(
    pathToFileURL(path.join(__dirname, '..', 'scripts', 'package-verify.mjs')).href
  );
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'ab-pkg-verify-'));
  try {
    const outputDir = path.join(tmp, 'AgentBridgeClient-win32-x64');
    const appDir = path.join(outputDir, 'resources', 'app');
    const srcDir = path.join(appDir, 'src');
    const sourceDir = path.join(tmp, 'source-src');
    fs.mkdirSync(path.join(srcDir, 'assets'), { recursive: true });
    fs.mkdirSync(path.join(sourceDir, 'assets'), { recursive: true });
    for (const iconName of ['icon-light.png', 'icon-dark.png']) {
      fs.copyFileSync(
        path.join(__dirname, '..', 'src', 'assets', iconName),
        path.join(srcDir, 'assets', iconName),
      );
      fs.copyFileSync(
        path.join(__dirname, '..', 'src', 'assets', iconName),
        path.join(sourceDir, 'assets', iconName),
      );
    }
    const mainText = "'use strict';\nconsole.log('production main');\n";
    fs.writeFileSync(path.join(srcDir, 'main.js'), mainText, 'utf8');
    fs.writeFileSync(path.join(sourceDir, 'main.js'), mainText, 'utf8');
    fs.writeFileSync(
      path.join(appDir, 'package.json'),
      JSON.stringify({ name: 'agent-bridge-desktop-client', main: 'src/main.js' }),
      'utf8',
    );
    fs.writeFileSync(
      path.join(outputDir, 'AgentBridgeClient.exe'),
      'binary host-resolver-rules disable-quic unsafely-treat-insecure-origin-as-secure',
    );
    const ok = verifyProductionPackage(outputDir, {
      exeName: 'AgentBridgeClient.exe',
      sourceSrcDir: sourceDir,
    });
    assert.equal(ok.ok, true, ok.errors.join('; '));
    assert.equal(ok.binaryChecked, true);

    // 测试入口环境变量出现在生产源码 -> 失败
    fs.writeFileSync(
      path.join(srcDir, 'main.js'),
      "const x = process.env.AGENT_BRIDGE_CLIENT_E2E_SCRIPT;\n",
      'utf8',
    );
    fs.writeFileSync(
      path.join(sourceDir, 'main.js'),
      fs.readFileSync(path.join(srcDir, 'main.js'), 'utf8'),
      'utf8',
    );
    const badMain = verifyProductionPackage(outputDir, {
      exeName: 'AgentBridgeClient.exe',
      sourceSrcDir: sourceDir,
    });
    assert.equal(badMain.ok, false);
    assert.ok(badMain.errors.some((line) => line.includes('AGENT_BRIDGE_CLIENT_E2E_SCRIPT')));

    // package.json 含 scripts 测试入口 -> 失败
    fs.writeFileSync(path.join(srcDir, 'main.js'), mainText, 'utf8');
    fs.writeFileSync(path.join(sourceDir, 'main.js'), mainText, 'utf8');
    fs.writeFileSync(
      path.join(appDir, 'package.json'),
      JSON.stringify({ main: 'src/main.js', scripts: { e2e: 'node scripts/e2e-verify.mjs' } }),
      'utf8',
    );
    const badPkg = verifyProductionPackage(outputDir, {
      exeName: 'AgentBridgeClient.exe',
      sourceSrcDir: sourceDir,
    });
    assert.equal(badPkg.ok, false);
    assert.ok(badPkg.errors.some((line) => line.includes('scripts/devDependencies')));
    fs.writeFileSync(
      path.join(appDir, 'package.json'),
      JSON.stringify({ main: 'src/main.js' }),
      'utf8',
    );

    // 包含 test 目录 -> 失败
    fs.mkdirSync(path.join(appDir, 'test'), { recursive: true });
    const badTestDir = verifyProductionPackage(outputDir, {
      exeName: 'AgentBridgeClient.exe',
      sourceSrcDir: sourceDir,
    });
    assert.equal(badTestDir.ok, false);
    fs.rmSync(path.join(appDir, 'test'), { recursive: true, force: true });

    // exe 缺少关键开关字符串 -> 失败
    fs.writeFileSync(path.join(outputDir, 'AgentBridgeClient.exe'), 'no switches');
    const badExe = verifyProductionPackage(outputDir, {
      exeName: 'AgentBridgeClient.exe',
      sourceSrcDir: sourceDir,
    });
    assert.equal(badExe.ok, false);
    assert.ok(badExe.errors.some((line) => line.includes('host-resolver-rules')));

    // 缺少图标资源 -> 失败
    fs.writeFileSync(
      path.join(outputDir, 'AgentBridgeClient.exe'),
      'binary host-resolver-rules disable-quic unsafely-treat-insecure-origin-as-secure',
    );
    fs.rmSync(path.join(srcDir, 'assets', 'icon-dark.png'));
    fs.rmSync(path.join(sourceDir, 'assets', 'icon-dark.png'));
    const badIcon = verifyProductionPackage(outputDir, {
      exeName: 'AgentBridgeClient.exe',
      sourceSrcDir: sourceDir,
    });
    assert.equal(badIcon.ok, false);
    assert.ok(badIcon.errors.some((line) => line.includes('icon-dark.png')));
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});
