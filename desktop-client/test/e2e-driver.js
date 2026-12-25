'use strict';

/**
 * 真实 Electron 端到端驱动：由主进程在配置了 AGENT_BRIDGE_CLIENT_E2E_SCRIPT 时加载。
 * 使用真实剪贴板、真实 Session 代理/白名单与真实 WebContentsView 页面执行验证，
 * 结果写入 AGENT_BRIDGE_CLIENT_E2E_OUTPUT 指定的 JSON 文件（不含明文票据）。
 */

const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');

const { configureProxyLock } = require(path.join(__dirname, '..', 'src', 'networkLock.js'));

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

function httpGetJson(url) {
  return new Promise((resolve, reject) => {
    const req = http.get(url, (res) => {
      let body = '';
      res.setEncoding('utf8');
      res.on('data', (chunk) => {
        body += chunk;
      });
      res.on('end', () => {
        try {
          resolve(JSON.parse(body));
        } catch (error) {
          reject(error);
        }
      });
    });
    req.on('error', reject);
  });
}

async function run({ app, electron, controller }) {
  const env = process.env;
  const outputPath = env.AGENT_BRIDGE_CLIENT_E2E_OUTPUT;
  const handoffUrl = env.AGENT_BRIDGE_CLIENT_E2E_HANDOFF_URL || '';
  const origin = env.AGENT_BRIDGE_CLIENT_E2E_ORIGIN || '';
  const mockUrl = env.AGENT_BRIDGE_CLIENT_E2E_MOCK_URL || 'http://127.0.0.1:18766/';
  const mockStatsUrl = env.AGENT_BRIDGE_CLIENT_E2E_MOCK_STATS_URL || '';
  const probeAllowedUrl = env.AGENT_BRIDGE_CLIENT_E2E_PROBE_ALLOWED_URL || '';
  const probeBlockedUrl = env.AGENT_BRIDGE_CLIENT_E2E_PROBE_BLOCKED_URL || '';
  const probeConfig = env.AGENT_BRIDGE_CLIENT_E2E_PROBE_CONFIG
    ? JSON.parse(env.AGENT_BRIDGE_CLIENT_E2E_PROBE_CONFIG)
    : null;

  const report = {
    ok: false,
    origin,
    checks: {},
    errors: [],
  };

  try {
    if (!controller || !controller.config) throw new Error('客户端配置未成功加载');
    if (controller.config.origin !== origin) {
      throw new Error(`客户端配置 origin 与期望不一致：${controller.config.origin} != ${origin}`);
    }

    // 1) 启动不自动打开 Agent Bridge 页面；剪贴板自动识别 / 顶栏手动粘贴兜底
    const scriptUa = await controller.shellWindow.webContents.executeJavaScript('navigator.userAgent');
    report.checks.shellUserAgent = scriptUa;

    const startupCheck = await controller.shellWindow.webContents.executeJavaScript(`({
      emptyStateVisible: !document.getElementById('empty-state').hidden,
      title: document.querySelector('.empty-title').textContent,
    })`);
    report.checks.startup = startupCheck;
    report.checks.startsWithoutServerTabs =
      controller.tabs.length === 0 && startupCheck.emptyStateVisible === true;

    await sleep(120);
    const themeDefault = await controller.shellWindow.webContents.executeJavaScript(
      `document.documentElement.getAttribute('data-theme')`,
    );
    const nativeThemeDefault = electron.nativeTheme ? electron.nativeTheme.themeSource : '';
    const themeDark = await controller.shellWindow.webContents.executeJavaScript(`(async () => {
      document.getElementById('btn-theme').click();
      await new Promise((r) => setTimeout(r, 30));
      return document.documentElement.getAttribute('data-theme');
    })()`);
    await sleep(90);
    const nativeThemeDark = electron.nativeTheme ? electron.nativeTheme.themeSource : '';
    const themeLight = await controller.shellWindow.webContents.executeJavaScript(`(async () => {
      document.getElementById('btn-theme').click();
      await new Promise((r) => setTimeout(r, 30));
      return {
        theme: document.documentElement.getAttribute('data-theme'),
        stored: localStorage.getItem('agent-bridge-client-theme'),
      };
    })()`);
    await sleep(90);
    const nativeThemeLight = electron.nativeTheme ? electron.nativeTheme.themeSource : '';
    report.checks.themeDefaultLight =
      themeDefault === 'light' && nativeThemeDefault === 'light';
    report.checks.themeToggleWorks =
      themeDark === 'dark' &&
      themeLight.theme === 'light' &&
      themeLight.stored === 'light' &&
      nativeThemeDark === 'dark' &&
      nativeThemeLight === 'light';

    // 先验证顶栏「粘贴直达」对非法链接的提示，并验证再次点击可收起面板
    const manualInvalidCheck = await controller.shellWindow.webContents.executeJavaScript(`(async () => {
      document.getElementById('btn-paste').click();
      await new Promise((r) => setTimeout(r, 80));
      const input = document.getElementById('paste-input');
      input.value = 'http://dshfind.com/agent-client/bootstrap?ticket=fake';
      document.getElementById('paste-submit').click();
      await new Promise((r) => setTimeout(r, 120));
      const errEl = document.getElementById('paste-error');
      const result = {
        panelVisible: !document.getElementById('paste-panel').hidden,
        errorVisible: !errEl.hidden,
        errorText: errEl.textContent,
      };
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      return result;
    })()`);
    await sleep(100);
    report.checks.manualInvalidCheck = manualInvalidCheck;

    const pasteToggleCheck = await controller.shellWindow.webContents.executeJavaScript(`(async () => {
      const btn = document.getElementById('btn-paste');
      btn.click();
      await new Promise((r) => setTimeout(r, 60));
      const opened = !document.getElementById('paste-panel').hidden && btn.classList.contains('active');
      btn.click();
      await new Promise((r) => setTimeout(r, 60));
      const closed = document.getElementById('paste-panel').hidden && !btn.classList.contains('active');
      return { opened, closed };
    })()`);
    report.checks.pasteButtonTogglesPanel = pasteToggleCheck.opened && pasteToggleCheck.closed;

    await electron.clipboard.writeText(handoffUrl);
    const clipAfterWrite = await electron.clipboard.readText();
    const osClipboardAvailable = clipAfterWrite === handoffUrl;
    report.checks.osClipboardAvailable = osClipboardAvailable;

    if (osClipboardAvailable) {
      // 不手动触发 focus / 不调用 checkClipboard：验证持续轮询在真实剪贴板上自动识别并打开
    } else {
      // 沙箱/无头环境无系统剪贴板服务：改走顶栏「粘贴直达」面板提交真实直达链接
      await controller.shellWindow.webContents.executeJavaScript(`(async () => {
        document.getElementById('btn-paste').click();
        await new Promise((r) => setTimeout(r, 80));
        const input = document.getElementById('paste-input');
        input.value = ${JSON.stringify(handoffUrl)};
        document.getElementById('paste-submit').click();
      })()`);
    }

    const opened = await waitFor('直达链接打开工作台标签', 15000, async () => {
      const tab = controller.getActiveTab();
      if (!tab || tab.destroyed) return null;
      const url = tab.view.webContents.getURL();
      if (
        url.startsWith(`${origin}/agent-bridge/workspace/live`) &&
        url.includes('mode=web') &&
        !tab.loading
      ) {
        return { tab, url };
      }
      return null;
    });
    await waitFor('打开后提示条消失', 5000, async () => {
      const clean = await controller.shellWindow.webContents.executeJavaScript(
        `document.getElementById('toast').hidden === true && document.getElementById('paste-panel').hidden === true`,
      );
      return clean ? true : null;
    });
    await sleep(120);
    const baseBounds = controller.getActiveTab().view.getBounds();

    // 顶栏面板展开时 WebContentsView 自动下移，收起后恢复
    await controller.shellWindow.webContents.executeJavaScript(
      `document.getElementById('btn-paste').click()`,
    );
    await sleep(120);
    const boundsDuringPastePanel = controller.getActiveTab().view.getBounds();
    await controller.shellWindow.webContents.executeJavaScript(
      `document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))`,
    );
    await sleep(120);
    const boundsAfterPastePanel = controller.getActiveTab().view.getBounds();
    report.checks.pasteErrorMovedContentView =
      boundsDuringPastePanel.y > baseBounds.y && boundsAfterPastePanel.y === baseBounds.y;

    // 「+」/ Ctrl+T 打开独立下拉弹窗（覆盖在上层，不挤占下方 WebContentsView 空间）
    const tabsBeforePlus = controller.tabs.length;
    const boundsBeforePlusMenu = controller.getActiveTab().view.getBounds();
    await controller.shellWindow.webContents.executeJavaScript(`document.getElementById('btn-new-tab').click()`);
    const waitMenuReady = async () => {
      const win = controller.getAgentsMenuWindow ? controller.getAgentsMenuWindow() : null;
      if (!win || win.isDestroyed() || win.webContents.isLoading()) return null;
      const ready = await win.webContents
        .executeJavaScript(`document.querySelectorAll('.agents-menu-item').length === 4`)
        .catch(() => false);
      return ready ? win : null;
    };
    const menuWindow = await waitFor('新建工作台下拉弹窗', 4000, waitMenuReady);
    const plusCheck = await menuWindow.webContents.executeJavaScript(`(() => {
      const items = Array.from(document.querySelectorAll('.agents-menu-item'));
      const menu = document.querySelector('.agents-menu');
      return {
        agents: items.map((el) => el.getAttribute('data-agent')),
        labels: items.map((el) => el.textContent.trim()),
        flexDirection: menu ? getComputedStyle(menu).flexDirection : '',
        optionKeys: document.querySelectorAll('.agent-option-key').length,
        menuUrl: location.href,
      };
    })()`);
    await sleep(120);
    const boundsDuringPlusMenu = controller.getActiveTab().view.getBounds();
    report.checks.plusOpensAgentMenu =
      ['dsh', 'pi', 'dshbot', 'orca'].every((agent) => plusCheck.agents.includes(agent)) &&
      plusCheck.labels.join('|') === 'DeepSeek Harness|Pi Agent|DSH Bots|Orca' &&
      plusCheck.flexDirection === 'column' &&
      plusCheck.optionKeys === 0 &&
      controller.tabs.length === tabsBeforePlus;
    report.checks.agentMenuFloatsOverContent =
      boundsDuringPlusMenu.y === boundsBeforePlusMenu.y &&
      plusCheck.menuUrl.includes('agents-menu.html');
    // Esc 关闭弹窗
    await menuWindow.webContents.executeJavaScript(
      `document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))`,
    );
    await waitFor('新建工作台弹窗关闭', 3000, () =>
      controller.getAgentsMenuWindow() ? null : true,
    );
    await sleep(320);

    // 点击菜单里的 Pi Agent：新建对应工作台标签并自动关闭弹窗
    const tabsBeforeAgentPick = controller.tabs.length;
    await controller.shellWindow.webContents.executeJavaScript(`document.getElementById('btn-new-tab').click()`);
    const menuWindow2 = await waitFor('再次打开新建工作台弹窗', 4000, waitMenuReady);
    await menuWindow2.webContents.executeJavaScript(
      `document.querySelector('.agents-menu-item[data-agent="pi"]').click()`,
    );
    const agentTab = await waitFor('新建 Pi 工作台标签', 5000, async () => {
      if (controller.tabs.length !== tabsBeforeAgentPick + 1) return null;
      const candidate = controller.tabs[controller.tabs.length - 1];
      let url = '';
      try {
        url = candidate.view.webContents.getURL();
      } catch {
        url = '';
      }
      if (!url.includes('/agent-bridge/workspace/live') || !url.includes('agent=pi')) return null;
      return controller.getAgentsMenuWindow() ? null : { tab: candidate, url };
    });
    report.checks.agentMenuOpensTab = agentTab.url.includes('mode=web') && agentTab.url.includes('scope=personal');
    controller.closeTab(agentTab.tab.id);
    controller.activateTab(opened.tab.id);
    await sleep(150);

    // 验证顶部提示条（notice-bar）显示时会把 WebContentsView 下移，不被遮挡
    const noticeBaseBounds = controller.getActiveTab().view.getBounds();
    controller.sendNotice('已从剪贴板识别直达链接，正在打开工作台…', { kind: 'info', duration: 800 });
    await sleep(120);
    const boundsDuringNotice = controller.getActiveTab().view.getBounds();
    report.checks.noticeBarMovedContentView = boundsDuringNotice.y > noticeBaseBounds.y;
    await sleep(900);
    const boundsAfterNotice = controller.getActiveTab().view.getBounds();
    report.checks.noticeBarRestoredContentView = boundsAfterNotice.y === noticeBaseBounds.y;

    report.checks.clipboardCleared = osClipboardAvailable
      ? (await electron.clipboard.readText()) === ''
      : null;
    report.checks.finalUrl = opened.url;
    report.checks.tabCount = controller.tabs.length;

    const cookies = await controller.workspaceSession.cookies.get({ url: `${origin}/` });
    const ssoCookie = cookies.find((cookie) => cookie.name === 'agent_bridge_sso');
    report.checks.ssoCookiePresent = Boolean(ssoCookie);
    report.checks.ssoCookieHttpOnly = Boolean(ssoCookie && ssoCookie.httpOnly);

    const page = opened.tab.view.webContents;
    const headerMerge = await waitFor('工作台页内顶栏合并到标签栏', 8000, async () => {
      const info = await page.executeJavaScript(`(() => {
        const header = document.querySelector('[data-workspace-live-header]');
        return {
          hasHeader: Boolean(header),
          headerDisplay: header ? getComputedStyle(header).display : '',
          documentTitle: document.title,
        };
      })()`);
      const tabTitle = controller.getActiveTab() ? controller.getActiveTab().title : '';
      if (
        info.hasHeader &&
        info.headerDisplay === 'none' &&
        /工作台/.test(info.documentTitle) &&
        tabTitle === info.documentTitle
      ) {
        return { ...info, tabTitle };
      }
      return null;
    });
    report.checks.headerMergedIntoTopbar = true;
    report.checks.mergedHeaderTitle = headerMerge.tabTitle;
    // e2e 服务端没有可用的 DSH 组配置，页面可能停留在启动/错误态而不渲染页内 profile 徽标；
    // 这里向页内顶栏补一个 profile 节点，验证「页内徽标 → 主进程 → 顶栏徽标」链路。
    await page.executeJavaScript(`(() => {
      const header = document.querySelector('[data-workspace-live-header]');
      if (!header) return;
      let span = header.querySelector('[data-workspace-live-profile]');
      if (!span) {
        span = document.createElement('span');
        span.setAttribute('data-workspace-live-profile', '');
        header.firstElementChild.appendChild(span);
      }
      span.textContent = '未注入能力平面';
    })()`);
    const profileBadgeCheck = await waitFor('顶栏显示能力平面提示', 5000, async () => {
      const value = await controller.shellWindow.webContents.executeJavaScript(`(() => {
        const el = document.getElementById('profile-badge');
        return { hidden: el.hidden, text: el.textContent };
      })()`);
      if (!value.hidden && /能力平面/.test(value.text)) return value;
      return null;
    });
    report.checks.profileBadgeRestored = true;
    report.checks.profileBadgeText = profileBadgeCheck.text;

    const runtime = await page.executeJavaScript(`({
      isSecureContext: window.isSecureContext === true,
      userAgent: navigator.userAgent,
      locationHref: location.href,
      origin: location.origin,
    })`);
    report.checks.isSecureContext = runtime.isSecureContext;
    report.checks.rendererUserAgent = runtime.userAgent;
    report.checks.uaHasClientToken = runtime.userAgent.includes('AgentBridgeClient/1.0');
    report.checks.uaHasNoElectron = !/Electron\//.test(runtime.userAgent);
    report.checks.locationPath = new URL(runtime.locationHref).pathname;
    report.checks.locationHasModeWeb = new URL(runtime.locationHref).searchParams.get('mode') === 'web';

    // 允许目标仍可直连访问（验证代理 bypass 规则放行 allowedIp:allowedPort）
    const allowedFetch = await page.executeJavaScript(
      `fetch(new URL('/health', location.origin), { cache: 'no-store' }).then((r) => ({ ok: r.ok, status: r.status })).catch((e) => ({ ok: false, error: String(e && e.message || e) }))`,
    );
    report.checks.allowedFetch = allowedFetch;

    const statsBefore = mockStatsUrl ? await httpGetJson(mockStatsUrl) : null;
    const blocksBefore = controller.getBlockCount();

    // 2) 页面内真实触发越界外联
    const attackResults = await page.executeJavaScript(`(async () => {
      const tryFetch = async (url) => {
        try {
          const r = await fetch(url, { cache: 'no-store' });
          return { resolved: true, ok: r.ok, status: r.status };
        } catch (e) {
          return { resolved: false, error: String(e && e.message || e) };
        }
      };
      const fetches = {
        dshfind: await tryFetch('http://dshfind.com/'),
        httpsExample: await tryFetch('https://example.com/'),
        otherPort: await tryFetch(${JSON.stringify(mockUrl)}),
      };
      const websocket = await new Promise((resolve) => {
        let done = false;
        const finish = (value) => { if (!done) { done = true; resolve(value); } };
        try {
          const ws = new WebSocket('ws://dshfind.com/');
          ws.onopen = () => { finish('open'); try { ws.close(); } catch {} };
          ws.onerror = () => finish('error');
          ws.onclose = () => finish('closed');
          setTimeout(() => finish('timeout'), 2500);
        } catch (e) {
          finish('throw:' + String(e && e.message || e));
        }
      });
      let popup = null;
      let popupError = null;
      try {
        popup = window.open('https://dshfind.com/');
      } catch (e) {
        popupError = String(e && e.message || e);
      }
      const popupBlocked = popup === null || popup === undefined;
      const hrefBefore = location.href;
      try {
        const a = document.createElement('a');
        a.href = ${JSON.stringify(mockUrl)} + 'navigation-probe';
        a.textContent = 'probe';
        document.body.appendChild(a);
        a.click();
        a.remove();
      } catch {}
      await new Promise((r) => setTimeout(r, 350));
      return {
        fetches,
        websocket,
        popupBlocked,
        popupError,
        navigationPrevented: location.href === hrefBefore,
      };
    })()`);
    await sleep(400);
    const statsAfter = mockStatsUrl ? await httpGetJson(mockStatsUrl) : null;
    const blocksAfter = controller.getBlockCount();
    const blockLog = controller.getBlockLog();

    report.checks.attackResults = attackResults;
    report.checks.blockCountBefore = blocksBefore;
    report.checks.blockCountAfter = blocksAfter;
    report.checks.blockedTargets = blockLog.map((entry) => ({
      layer: entry.layer,
      method: entry.method,
      target: entry.target,
    }));
    report.checks.mockStatsBefore = statsBefore;
    report.checks.mockStatsAfter = statsAfter;

    const blockedFetch = (value) =>
      Boolean(value && (value.resolved === false || value.ok === false || value.status === 403));
    report.checks.dshfindFetchBlocked = blockedFetch(attackResults.fetches.dshfind);
    report.checks.httpsExampleBlocked = blockedFetch(attackResults.fetches.httpsExample);
    report.checks.otherPortFetchBlocked = blockedFetch(attackResults.fetches.otherPort);
    report.checks.websocketBlocked = attackResults.websocket !== 'open';
    report.checks.popupBlocked = attackResults.popupBlocked === true;
    report.checks.navigationPrevented = attackResults.navigationPrevented === true;

    const targets = blockLog.map((entry) => entry.target || '');
    report.checks.blockLogHasDshfind = targets.some((target) => target.includes('dshfind.com'));
    report.checks.blockLogHasOtherPort = targets.some((target) => target.includes('127.0.0.1:18766'));

    // 2.5) 同源 window.open 应在同一窗口新开顶部标签页（不拉起外部浏览器）
    const tabCountBeforeSameOriginOpen = controller.tabs.length;
    await page.executeJavaScript(`window.open('/agent-bridge/workspace', '_blank')`);
    await waitFor('同源 window.open 新开顶部标签页', 5000, () =>
      controller.tabs.length === tabCountBeforeSameOriginOpen + 1 ? true : null,
    );
    report.checks.sameOriginWindowOpenCreatedTab =
      controller.tabs.length === tabCountBeforeSameOriginOpen + 1;
    // 切回原工作台标签并关闭测试新建标签
    const extraTab = controller.tabs[controller.tabs.length - 1];
    if (extraTab && extraTab.id !== opened.tab.id) controller.closeTab(extraTab.id);

    // 3) 壳层 UI：已拦截计数胶囊与展开弹层（WebContentsView 随之下移）
    const shellCheck = await controller.shellWindow.webContents.executeJavaScript(`(async () => {
      const status = document.getElementById('status-text').textContent;
      const pill = document.getElementById('status-pill');
      const pillVisible = pill.getBoundingClientRect().width > 0;
      pill.click();
      await new Promise((r) => setTimeout(r, 120));
      const blocksPanel = document.getElementById('blocks-panel');
      const blocksVisible = !blocksPanel.hidden;
      const blocksText = document.getElementById('blocks-list').textContent;
      const targetText = document.getElementById('blocks-target').textContent;
      return { status, pillVisible, blocksVisible, blocksText, targetText };
    })()`);
    await sleep(120);
    const boundsWhilePanelOpen = controller.getActiveTab().view.getBounds();
    await controller.shellWindow.webContents.executeJavaScript(
      `document.getElementById('blocks-close').click()`,
    );
    await sleep(120);
    const boundsAfterPanelClose = controller.getActiveTab().view.getBounds();
    report.checks.shell = {
      ...shellCheck,
      boundsWhilePanelOpen,
      boundsAfterPanelClose,
    };
    report.checks.shellStatusShowsBlockCount =
      shellCheck.pillVisible && shellCheck.status.trim() === `已拦截 ${controller.getBlockCount()}`;
    report.checks.shellBlocksTargetShowsServer =
      shellCheck.targetText === origin;
    report.checks.shellBlocksPanelOpened = shellCheck.blocksVisible && shellCheck.blocksText.includes('dshfind.com');
    report.checks.shellPanelMovedContentView = boundsWhilePanelOpen.y > boundsAfterPanelClose.y;

    // 4) 仅代理锁探针（不叠加 webRequest）：验证 <-loopback>;allowedIp:port 语义
    if (probeConfig && probeAllowedUrl && probeBlockedUrl) {
      const probeSession = electron.session.fromPartition(`e2e-proxy-probe-${Date.now()}`);
      await configureProxyLock(probeSession, probeConfig, controller.blocker.port);
      const probe = { blocksBefore: controller.getBlockCount() };
      try {
        const allowedResponse = await probeSession.fetch(probeAllowedUrl);
        probe.allowedStatus = allowedResponse.status;
        probe.allowedOk = allowedResponse.ok;
      } catch (error) {
        probe.allowedError = String(error && error.message || error);
      }
      try {
        const blockedResponse = await probeSession.fetch(probeBlockedUrl);
        probe.blockedStatus = blockedResponse.status;
        probe.blockedBodyHas403 = (await blockedResponse.text()).includes('403 Forbidden');
        probe.blockedOk = blockedResponse.ok;
      } catch (error) {
        probe.blockedError = String(error && error.message || error);
      }
      await sleep(150);
      probe.blocksAfter = controller.getBlockCount();
      probe.proxyBlockLogged = controller
        .getBlockLog()
        .slice(-5)
        .some((entry) => entry.layer === 'proxy' && String(entry.target || '').includes('127.0.0.1:18766'));
      report.checks.proxyProbe = probe;
    }

    report.ok = Boolean(
      (report.checks.osClipboardAvailable ? report.checks.clipboardCleared : true) &&
      report.checks.startsWithoutServerTabs &&
      report.checks.themeDefaultLight &&
      report.checks.themeToggleWorks &&
      report.checks.pasteButtonTogglesPanel &&
      report.checks.headerMergedIntoTopbar &&
      report.checks.plusOpensAgentMenu &&
      report.checks.agentMenuFloatsOverContent &&
      report.checks.agentMenuOpensTab &&
      report.checks.manualInvalidCheck &&
      report.checks.manualInvalidCheck.errorVisible &&
      report.checks.pasteErrorMovedContentView &&
      report.checks.noticeBarMovedContentView &&
      report.checks.noticeBarRestoredContentView &&
      report.checks.sameOriginWindowOpenCreatedTab &&
      report.checks.ssoCookiePresent &&
      report.checks.ssoCookieHttpOnly &&
      report.checks.isSecureContext &&
      report.checks.uaHasClientToken &&
      report.checks.uaHasNoElectron &&
      report.checks.locationPath === '/agent-bridge/workspace/live' &&
      report.checks.locationHasModeWeb &&
      report.checks.allowedFetch &&
      report.checks.allowedFetch.ok &&
      report.checks.dshfindFetchBlocked &&
      report.checks.httpsExampleBlocked &&
      report.checks.otherPortFetchBlocked &&
      report.checks.websocketBlocked &&
      report.checks.popupBlocked &&
      report.checks.navigationPrevented &&
      report.checks.blockLogHasDshfind &&
      report.checks.blockLogHasOtherPort &&
      report.checks.profileBadgeRestored &&
      report.checks.shellStatusShowsBlockCount &&
      report.checks.shellBlocksTargetShowsServer &&
      report.checks.shellBlocksPanelOpened &&
      report.checks.shellPanelMovedContentView &&
      (!report.checks.mockStatsBefore || report.checks.mockStatsBefore.hits === 0) &&
      (!report.checks.mockStatsAfter || report.checks.mockStatsAfter.hits === 0),
    );
    if (report.checks.proxyProbe) {
      const probe = report.checks.proxyProbe;
      const probeOk =
        probe.allowedStatus === 200 &&
        probe.blockedStatus === 403 &&
        probe.proxyBlockLogged;
      report.checks.proxyProbe.ok = probeOk;
      report.ok = Boolean(report.ok && probeOk);
    }
  } catch (error) {
    const diagTabs = controller && Array.isArray(controller.tabs)
      ? controller.tabs.map((t) => ({
          id: t.id,
          title: t.title,
          loading: t.loading,
          url: t.destroyed ? '(destroyed)' : String(t.view.webContents.getURL() || '').replace(/(ticket=)[^&]+/gi, '$1***'),
        }))
      : [];
    report.checks.errorDiag = {
      tabs: diagTabs,
      blockCount: controller ? controller.getBlockCount() : 0,
      recentBlocks: controller ? controller.getBlockLog().slice(-10) : [],
    };
    report.errors.push(String(error && error.stack ? error.stack : error));
    report.ok = false;
  } finally {
    if (outputPath) {
      try {
        fs.writeFileSync(outputPath, JSON.stringify(report, null, 2), 'utf8');
      } catch (error) {
        console.error(`[e2e] 写入报告失败：${error.message}`);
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
