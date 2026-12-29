'use strict';

const electron = require('electron');
const { app, BrowserWindow, WebContentsView, session, clipboard, ipcMain } = electron;

const { loadClientConfig } = require('./config');
const { applySwitches, verifyRuntimeSwitches } = require('./switches');
const { startClient } = require('./clientApp');

const PROXY_ENV_NAMES = [
  'http_proxy',
  'https_proxy',
  'all_proxy',
  'no_proxy',
  'HTTP_PROXY',
  'HTTPS_PROXY',
  'ALL_PROXY',
  'NO_PROXY',
];

/** 清理可能影响 Chromium 代理/网络行为的环境变量，避免通过环境变量绕开单端口锁定。 */
function sanitizeNetworkEnv(env = process.env) {
  for (const name of PROXY_ENV_NAMES) delete env[name];
}

/** 应用启动前准备：L1 开关与全局 WebContents 会话策略（必须在 app ready 前调用）。 */
function prepareApplication(electronApi, loaded) {
  const appApi = electronApi && electronApi.app ? electronApi.app : app;
  if (process.platform === 'win32') appApi.setAppUserModelId('io.agentbridge.desktopclient');
  applySwitches(appApi, loaded && loaded.ok ? loaded.config : null);
  verifyRuntimeSwitches(appApi, loaded && loaded.ok ? loaded.config : null);
  appApi.on('web-contents-created', (_event, contents) => {
    contents.on('will-attach-webview', (event) => event.preventDefault());
    try {
      if (typeof contents.setWebRTCIPHandlingPolicy === 'function') {
        contents.setWebRTCIPHandlingPolicy('disable_non_proxied_udp');
      }
    } catch {
      /* 具体受管标签页会再次强制校验并 fail-closed */
    }
    try {
      contents.setWindowOpenHandler(() => ({ action: 'deny' }));
    } catch {
      /* ignore */
    }
  });
}

async function launchApplication(electronApi, loaded, options = {}) {
  const appApi = electronApi && electronApi.app ? electronApi.app : app;
  const controller = await startClient(electronApi, loaded, options);
  appApi.on('window-all-closed', () => appApi.quit());
  return controller;
}

if (require.main === module) {
  sanitizeNetworkEnv();
  const loaded = loadClientConfig({
    isPackaged: app.isPackaged,
    appDir: app.getAppPath(),
    userDataDir: app.getPath('userData'),
  });
  try {
    prepareApplication(electron, loaded);
  } catch (error) {
    console.error(`[client] 安全策略初始化失败：${error && error.message ? error.message : error}`);
    process.exit(1);
  }
  app.whenReady()
    .then(() => launchApplication(electron, loaded))
    .catch((error) => {
      console.error(`[client] 启动失败：${error && error.message ? error.message : error}`);
      process.exit(1);
    });
  app.on('activate', () => {
    // 当前客户端单窗口；关闭后直接退出，不自动重建。
  });
}

module.exports = {
  electron,
  app,
  BrowserWindow,
  WebContentsView,
  session,
  clipboard,
  ipcMain,
  prepareApplication,
  launchApplication,
  sanitizeNetworkEnv,
};
