'use strict';

/**
 * 测试构建专用 Electron 主进程入口：仅由 E2E 脚本显式启动。
 * 生产入口 `src/main.js` 与生产包完全不包含本文件，也不读取任何 E2E 环境变量；
 * 测试配置、临时 userData、netlog 与驱动脚本通道全部集中在此测试入口。
 */

const path = require('node:path');
const electron = require('electron');
const { app } = electron;

const { loadConfig } = require('../src/config');
const { prepareApplication, launchApplication, sanitizeNetworkEnv } = require('../src/main');

const env = process.env;

if (String(env.AGENT_BRIDGE_CLIENT_TEST_MODE || '') !== '1') {
  console.error('[e2e] 仅允许显式 AGENT_BRIDGE_CLIENT_TEST_MODE=1 的测试构建启动');
  process.exit(2);
}

function requireEnvPath(name) {
  const raw = String(env[name] || '').trim();
  if (!raw) throw new Error(`缺少测试环境变量：${name}`);
  return path.resolve(raw);
}

let loaded = null;
let driverPath = '';
try {
  sanitizeNetworkEnv();
  app.setPath('userData', requireEnvPath('AGENT_BRIDGE_CLIENT_USER_DATA'));
  const configPath = requireEnvPath('AGENT_BRIDGE_CLIENT_CONFIG');
  driverPath = requireEnvPath('AGENT_BRIDGE_CLIENT_E2E_SCRIPT');
  const netLogPath = String(env.AGENT_BRIDGE_CLIENT_E2E_NETLOG || '').trim();
  if (netLogPath) {
    app.commandLine.appendSwitch('log-net-log', path.resolve(netLogPath));
    app.commandLine.appendSwitch('net-log-capture-mode', 'Everything');
  }
  // netlog 开关也必须在 ready 前添加；prepareApplication 内部负责 L1 与全局策略。
  loaded = loadConfig(configPath);
  prepareApplication(electron, loaded);
} catch (error) {
  console.error(`[e2e] 测试入口初始化失败：${error && error.message ? error.message : error}`);
  process.exit(2);
}

app.whenReady().then(async () => {
  let controller = null;
  try {
    controller = await launchApplication(electron, loaded, { hideWindow: true });
    const driver = require(driverPath);
    await driver.run({ app, electron, controller, loaded, prepareApplication, launchApplication });
  } catch (error) {
    console.error(`[e2e] 失败：${error && error.message ? error.message : error}`);
    try {
      if (controller) await controller.shutdown();
    } catch {
      /* ignore */
    }
    app.exit(1);
  }
});
