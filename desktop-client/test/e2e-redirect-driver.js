'use strict';

/**
 * 真实 Electron 重定向守卫验证驱动：目标服务器返回 302 指向白名单外地址，
 * 客户端必须在 will-redirect 阶段阻断并记录，且不得产生任何外联。
 */

const fs = require('node:fs');

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitFor(label, timeoutMs, probe) {
  const deadline = Date.now() + timeoutMs;
  let lastError = null;
  while (Date.now() < deadline) {
    try {
      const result = await probe();
      if (result) return result;
    } catch (error) {
      lastError = error;
    }
    await sleep(100);
  }
  throw new Error(`等待超时：${label}${lastError ? `（${lastError.message}）` : ''}`);
}

async function run({ app, controller }) {
  const env = process.env;
  const outputPath = env.AGENT_BRIDGE_CLIENT_E2E_OUTPUT_REDIRECT || '';
  const origin = env.AGENT_BRIDGE_CLIENT_E2E_REDIRECT_ORIGIN || '';
  const mockTarget = env.AGENT_BRIDGE_CLIENT_E2E_REDIRECT_MOCK_TARGET || '127.0.0.1:18766';

  const report = { ok: false, origin, checks: {}, errors: [] };
  try {
    if (!controller || !controller.config) throw new Error('客户端配置未成功加载');
    if (controller.config.origin !== origin) {
      throw new Error(`客户端配置 origin 与期望不一致：${controller.config.origin} != ${origin}`);
    }

    const originUrl = new URL(origin);
    const targetResolve = String(await controller.workspaceSession.resolveProxy(`${origin}/`)).trim();
    const sameHostOtherPort = `http://${originUrl.hostname}:${Number(originUrl.port) + 1}/`;
    const otherPortResolve = String(
      await controller.workspaceSession.resolveProxy(sameHostOtherPort),
    ).trim();
    const mockResolve = String(
      await controller.workspaceSession.resolveProxy(`http://${mockTarget}/`),
    ).trim();
    report.checks.targetIsLoopback = originUrl.hostname === '127.0.0.1';
    report.checks.proxyResolve = {
      target: targetResolve,
      sameHostOtherPort: otherPortResolve,
      mock: mockResolve,
      ok:
        targetResolve === 'DIRECT' &&
        !otherPortResolve.includes('DIRECT') &&
        otherPortResolve.includes('PROXY 0.0.0.0:0') &&
        !mockResolve.includes('DIRECT') &&
        mockResolve.includes('PROXY 0.0.0.0:0'),
    };

    // 1) 127.0.0.1 同 IP 其它端口直连尝试必须被 webRequest 阻断
    const allowedTab = controller.createTab(`${origin}/health`, { activate: true });
    if (!allowedTab) throw new Error('创建健康页标签失败');
    await waitFor('WebRTC 守卫安装', 5000, () => (allowedTab.webRtcGuardInstalled ? true : null));
    await waitFor('健康页加载完成', 5000, async () => {
      try {
        const state = await allowedTab.view.webContents.executeJavaScript(
          `({ marker: window.__agentBridgeClientGuard, rtc: typeof RTCPeerConnection })`,
        );
        return state && state.marker === 1 && state.rtc === 'undefined' ? state : null;
      } catch {
        return null;
      }
    });
    const sameIpOtherPortFetch = await allowedTab.view.webContents.executeJavaScript(
      `fetch(${JSON.stringify(`http://${mockTarget}/same-ip-other-port`)}, { cache: 'no-store' })
        .then((r) => ({ resolved: true, status: r.status }))
        .catch((e) => ({ resolved: false, error: String((e && e.message) || e) }))`,
    );
    await new Promise((resolve) => setTimeout(resolve, 300));
    const sameIpBlockedEvidence = controller
      .getBlockLog()
      .some(
        (entry) =>
          entry.layer === 'webRequest' &&
          String(entry.target || '').includes(mockTarget) &&
          String(entry.target || '').includes('same-ip-other-port'),
      );
    report.checks.sameIpOtherPortFetchBlocked =
      sameIpOtherPortFetch.resolved === false && sameIpBlockedEvidence;
    report.checks.webRtcGuardInstalled = allowedTab.webRtcGuardInstalled === true;
    report.checks.nativeWebRtcPolicy = allowedTab.view.webContents.getWebRTCIPHandlingPolicy();

    // 2) 真实 302 重定向到白名单外地址必须被 will-redirect 阻断
    const tab = controller.createTab(`${origin}/redirect`, { activate: true });
    if (!tab) throw new Error('创建标签页失败');
    await waitFor('重定向标签 WebRTC 守卫安装', 5000, () =>
      tab.webRtcGuardInstalled ? true : null,
    );

    const redirectBlock = await waitFor('重定向拦截记录', 10000, () => {
      const entry = controller
        .getBlockLog()
        .find(
          (item) =>
            item.layer === 'redirect' && String(item.target || '').includes(mockTarget),
        );
      return entry || null;
    });
    report.checks.redirectBlock = redirectBlock;
    report.checks.redirectBlocked = Boolean(
      redirectBlock && redirectBlock.layer === 'redirect',
    );
    // 当前页面不应导航到白名单外地址
    let currentUrl = '';
    try {
      currentUrl = tab.view.webContents.getURL();
    } catch {
      currentUrl = '';
    }
    report.checks.currentUrl = currentUrl;
    report.checks.stayedOnAllowedOrigin =
      !currentUrl || currentUrl === 'about:blank' || currentUrl.startsWith(`${origin}/`);

    report.ok = Boolean(
      report.checks.targetIsLoopback &&
        report.checks.proxyResolve.ok &&
        report.checks.sameIpOtherPortFetchBlocked &&
        report.checks.webRtcGuardInstalled &&
        report.checks.nativeWebRtcPolicy === 'disable_non_proxied_udp' &&
        report.checks.redirectBlocked &&
        report.checks.stayedOnAllowedOrigin,
    );
  } catch (error) {
    report.errors.push(String(error && error.stack ? error.stack : error));
    report.ok = false;
  } finally {
    if (outputPath) {
      try {
        fs.writeFileSync(outputPath, JSON.stringify(report, null, 2), 'utf8');
      } catch (error) {
        console.error(`[e2e-redirect] 写入报告失败：${error.message}`);
      }
    }
  }

  try {
    await controller.shutdown();
  } catch {
    /* ignore */
  }
  app.exit(report.ok ? 0 : 2);
}

module.exports = { run };
