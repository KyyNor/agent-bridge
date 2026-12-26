'use strict';

const path = require('node:path');
const electron = require('electron');
const { app, BrowserWindow, WebContentsView, session, clipboard, ipcMain } = electron;

const { loadConfig, resolveConfigPath, isTestMode } = require('./config');
const { applySwitches } = require('./switches');
const { startClient } = require('./clientApp');

// 测试模式必须显式开启且仅限未打包运行；生产包（app.isPackaged）无条件关闭所有测试入口。
const testMode = isTestMode({ env: process.env, isPackaged: app.isPackaged });

// 清理可能影响 Chromium 代理/网络行为的环境变量，避免通过环境变量绕开单端口锁定。
for (const name of [
  'http_proxy',
  'https_proxy',
  'all_proxy',
  'no_proxy',
  'HTTP_PROXY',
  'HTTPS_PROXY',
  'ALL_PROXY',
  'NO_PROXY',
]) {
  delete process.env[name];
}

// 测试隔离：仅在显式测试模式下允许覆盖临时 userData，避免污染真实用户目录与持久化分区。
if (testMode && process.env.AGENT_BRIDGE_CLIENT_USER_DATA) {
  app.setPath('userData', path.resolve(String(process.env.AGENT_BRIDGE_CLIENT_USER_DATA)));
}

const configPath = resolveConfigPath({
  env: process.env,
  isPackaged: app.isPackaged,
  moduleDir: __dirname,
  execPath: process.execPath,
  testMode,
});
const loaded = loadConfig(configPath);

// L1 必须在 app.whenReady() 之前完成；配置无效时同样启用域名阻断，并叠加全部拒绝锁。
applySwitches(app, loaded.ok ? loaded.config : null);

app.on('web-contents-created', (_event, contents) => {
  contents.on('will-attach-webview', (event) => event.preventDefault());
});

app.whenReady().then(async () => {
  const e2eScript = testMode ? String(process.env.AGENT_BRIDGE_CLIENT_E2E_SCRIPT || '').trim() : '';
  const controller = await startClient(electron, loaded, {
    hideWindow: Boolean(e2eScript),
  });
  app.on('window-all-closed', () => app.quit());

  if (e2eScript) {
    try {
      const driver = require(path.resolve(e2eScript));
      await driver.run({ app, electron, controller, loaded });
    } catch (error) {
      // 测试驱动失败时输出可读诊断（不包含票据/URL 明细）。
      console.error(`[e2e] 失败：${error && error.message ? error.message : error}`);
      try {
        await controller.shutdown();
      } catch {
        /* ignore */
      }
      app.exit(1);
    }
  }
});

app.on('activate', () => {
  if (BrowserWindow.getAllWindows().length === 0) {
    // 当前客户端单窗口；关闭后直接退出，不自动重建。
  }
});

module.exports = { electron, app, BrowserWindow, WebContentsView, session, clipboard, ipcMain };
