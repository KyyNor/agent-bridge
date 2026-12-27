'use strict';

/**
 * 真实 Electron 端到端驱动：由主进程在配置了 AGENT_BRIDGE_CLIENT_E2E_SCRIPT 时加载。
 * 使用真实剪贴板、真实 Session 代理/白名单与真实 WebContentsView 页面执行验证，
 * 结果写入 AGENT_BRIDGE_CLIENT_E2E_OUTPUT 指定的 JSON 文件（不含明文票据）。
 */

const fs = require('node:fs');
const { execFileSync, spawnSync } = require('node:child_process');
const path = require('node:path');

const {
  configureProxyLock,
  proxySettingsFor,
  DEAD_PROXY_URL,
} = require(path.join(__dirname, '..', 'src', 'networkLock.js'));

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

function electronAppBundlePrefix() {
  const exe = String(process.execPath || '');
  const appMarker = exe.indexOf('.app/');
  if (appMarker >= 0) return exe.slice(0, appMarker + 4);
  return path.dirname(exe);
}

function collectMonitoredPids(rootPid) {
  let output = '';
  try {
    output = execFileSync('ps', ['-ax', '-o', 'pid=,ppid=,command='], { encoding: 'utf8' });
  } catch {
    return [rootPid];
  }
  const childrenByParent = new Map();
  const commands = new Map();
  for (const line of output.split(/\r?\n/)) {
    const match = /^\s*(\d+)\s+(\d+)\s+(.*)$/.exec(line);
    if (!match) continue;
    const pid = Number(match[1]);
    const ppid = Number(match[2]);
    commands.set(pid, match[3]);
    if (!childrenByParent.has(ppid)) childrenByParent.set(ppid, []);
    childrenByParent.get(ppid).push(pid);
  }
  const result = new Set([rootPid]);
  const queue = [rootPid];
  while (queue.length) {
    const pid = queue.shift();
    for (const child of childrenByParent.get(pid) || []) {
      if (!result.has(child)) {
        result.add(child);
        queue.push(child);
      }
    }
  }
  const bundlePrefix = electronAppBundlePrefix();
  for (const [pid, command] of commands.entries()) {
    if (!command) continue;
    if (/^(?:.*\/)?ps\s/.test(command)) continue;
    if (command.includes(bundlePrefix)) result.add(pid);
  }
  return [...result];
}

function parseLsofFields(stdout) {
  const entries = [];
  let pid = 0;
  let current = null;
  for (const rawLine of String(stdout || '').split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    if (line.startsWith('p')) {
      pid = Number(line.slice(1)) || 0;
      current = null;
    } else if (line.startsWith('f')) {
      current = { pid, fd: line.slice(1), type: '', name: '' };
      entries.push(current);
    } else if (line.startsWith('t') && current) {
      current.type = line.slice(1);
    } else if (line.startsWith('n') && current) {
      current.name = line.slice(1);
    }
  }
  return entries.filter((entry) => entry.name);
}

function runLsof(args) {
  const result = spawnSync('lsof', args, {
    encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  if (result.error) {
    return {
      available: false,
      stdout: '',
      error: String(result.error.code === 'ENOENT' ? 'lsof 不可用' : result.error.message),
    };
  }
  if (result.status === 0) {
    return { available: true, stdout: result.stdout || '' };
  }
  // lsof 无匹配结果时退出码为 1 且无错误输出。
  if (result.status === 1 && !String(result.stderr || '').trim()) {
    return { available: true, stdout: result.stdout || '' };
  }
  return {
    available: false,
    stdout: result.stdout || '',
    error: `lsof 退出码 ${result.status}：${String(result.stderr || '').slice(0, 200)}`,
  };
}

function remoteTargetOfSocket(name) {
  const text = String(name || '');
  const idx = text.indexOf('->');
  if (idx < 0) return null;
  const remote = text.slice(idx + 2);
  const v6 = /^\[([^\]]+)\]:(\d+)$/.exec(remote);
  if (v6) return { host: v6[1], port: Number(v6[2]) };
  const idx2 = remote.lastIndexOf(':');
  if (idx2 < 0) return { host: remote, port: NaN };
  return { host: remote.slice(0, idx2), port: Number(remote.slice(idx2 + 1)) };
}

class SocketMonitor {
  constructor(targetHost, targetPort) {
    this.targetHost = String(targetHost || '').toLowerCase();
    this.targetPort = Number(targetPort);
    this.entries = new Map();
    this.pids = new Set();
    this.errors = [];
    this.snapshots = 0;
    this.timer = null;
    this.started = false;
  }

  snapshot() {
    const pids = collectMonitoredPids(process.pid);
    for (const pid of pids) this.pids.add(pid);
    const result = runLsof(['-nP', '-a', '-p', pids.join(','), '-i', '-Fpftn']);
    this.snapshots += 1;
    if (!result.available) {
      this.errors.push(result.error || 'lsof 失败');
      return;
    }
    for (const entry of parseLsofFields(result.stdout)) {
      const key = `${entry.pid}:${entry.fd}:${entry.type}:${entry.name}`;
      if (!this.entries.has(key)) this.entries.set(key, entry);
    }
  }

  start(intervalMs = 150) {
    if (this.started) return;
    this.started = true;
    this.snapshot();
    this.timer = setInterval(() => this.snapshot(), intervalMs);
  }

  stop() {
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
    if (this.started) this.snapshot();
    this.started = false;
    return this.analyze();
  }

  analyze() {
    const allEntries = [...this.entries.values()];
    const boundSockets = [];
    const connections = [];
    for (const entry of allEntries) {
      const remote = remoteTargetOfSocket(entry.name);
      if (remote) {
        connections.push({ ...entry, remote });
      } else {
        boundSockets.push(entry);
      }
    }
    const nonTargetConnections = connections.filter(
      (entry) =>
        entry.remote.host.toLowerCase() !== this.targetHost ||
        entry.remote.port !== this.targetPort,
    );
    return {
      available: this.errors.length === 0,
      errors: [...new Set(this.errors)],
      snapshots: this.snapshots,
      pidsMonitored: [...this.pids].sort((a, b) => a - b),
      entriesCount: allEntries.length,
      boundSockets,
      connections,
      nonTargetConnections,
      listeningSocketsClean: this.errors.length === 0 && boundSockets.length === 0,
      nonTargetConnectionsClean: this.errors.length === 0 && nonTargetConnections.length === 0,
    };
  }
}

async function run({ app, electron, controller }) {
  const env = process.env;
  const outputPath = env.AGENT_BRIDGE_CLIENT_E2E_OUTPUT;
  const handoffUrl = env.AGENT_BRIDGE_CLIENT_E2E_HANDOFF_URL || '';
  const origin = env.AGENT_BRIDGE_CLIENT_E2E_ORIGIN || '';
  const mockUrl = env.AGENT_BRIDGE_CLIENT_E2E_MOCK_URL || 'http://127.0.0.1:18766/';
  const mockPort = (() => {
    try {
      return String(Number(new URL(mockUrl).port) || 80);
    } catch {
      return '18766';
    }
  })();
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
    const originUrl = new URL(origin);
    const targetHost = originUrl.hostname;
    const targetPort = Number(originUrl.port) || 80;
    const socketMonitor = new SocketMonitor(targetHost, targetPort);
    socketMonitor.start(150);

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
    const initialIconPath = controller.getThemeIconPath ? controller.getThemeIconPath() : '';
    const themeDark = await controller.shellWindow.webContents.executeJavaScript(`(async () => {
      document.getElementById('btn-theme').click();
      await new Promise((r) => setTimeout(r, 30));
      return document.documentElement.getAttribute('data-theme');
    })()`);
    await sleep(90);
    const nativeThemeDark = electron.nativeTheme ? electron.nativeTheme.themeSource : '';
    const darkIconPath = controller.getThemeIconPath ? controller.getThemeIconPath() : '';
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
    const lightIconPath = controller.getThemeIconPath ? controller.getThemeIconPath() : '';
    report.checks.themeDefaultLight =
      themeDefault === 'light' && nativeThemeDefault === 'light';
    report.checks.themeToggleWorks =
      themeDark === 'dark' &&
      themeLight.theme === 'light' &&
      themeLight.stored === 'light' &&
      nativeThemeDark === 'dark' &&
      nativeThemeLight === 'light';
    report.checks.themeIcons = {
      initial: initialIconPath,
      dark: darkIconPath,
      light: lightIconPath,
      currentTheme: controller.getCurrentTheme ? controller.getCurrentTheme() : '',
    };
    report.checks.themeIconSwitches =
      path.basename(initialIconPath) === 'icon-light.png' &&
      fs.existsSync(initialIconPath) &&
      path.basename(darkIconPath) === 'icon-dark.png' &&
      fs.existsSync(darkIconPath) &&
      path.basename(lightIconPath) === 'icon-light.png' &&
      fs.existsSync(lightIconPath) &&
      report.checks.themeIcons.currentTheme === 'light';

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

    // 记录主进程实际生效的内核级网络策略开关与运行时自检结果。
    const commandLineSwitches = {
      hostResolverRules: app.commandLine.getSwitchValue('host-resolver-rules'),
      disableQuic: app.commandLine.hasSwitch('disable-quic'),
      unsafeSecureOrigin: app.commandLine.getSwitchValue(
        'unsafely-treat-insecure-origin-as-secure',
      ),
    };
    report.checks.commandLineSwitches = commandLineSwitches;
    const expectedHost = new URL(origin).hostname;
    report.checks.commandLineSwitchesOk =
      commandLineSwitches.hostResolverRules.startsWith('MAP * ~NOTFOUND') &&
      commandLineSwitches.hostResolverRules.includes(`EXCLUDE ${expectedHost}`) &&
      commandLineSwitches.disableQuic === true &&
      commandLineSwitches.unsafeSecureOrigin === origin;

    const targetResolve = String(
      await controller.workspaceSession.resolveProxy(`${origin}/`),
    ).trim();
    const otherHostPort = `${targetHost}:${targetPort + 1}`;
    const otherPortResolve = String(
      await controller.workspaceSession.resolveProxy(`http://${otherHostPort}/`),
    ).trim();
    const mockResolve = String(
      await controller.workspaceSession.resolveProxy(mockUrl),
    ).trim();
    report.checks.proxyResolve = {
      target: targetResolve,
      otherPort: otherPortResolve,
      mock: mockResolve,
      ok:
        targetResolve === 'DIRECT' &&
        !otherPortResolve.includes('DIRECT') &&
        otherPortResolve.includes('PROXY 0.0.0.0:0') &&
        !mockResolve.includes('DIRECT') &&
        mockResolve.includes('PROXY 0.0.0.0:0'),
    };
    report.checks.webRtcNativePolicy =
      typeof opened.tab.view.webContents.getWebRTCIPHandlingPolicy === 'function'
        ? opened.tab.view.webContents.getWebRTCIPHandlingPolicy()
        : '';
    report.checks.webRtcNativePolicyOk =
      report.checks.webRtcNativePolicy === 'disable_non_proxied_udp';

    const blocksBefore = controller.getBlockCount();
    const observedDownloads = [];
    const onWillDownload = (_event, item) => {
      try {
        observedDownloads.push(String(item.getURL ? item.getURL() : ''));
      } catch {
        observedDownloads.push('(unreadable)');
      }
    };
    controller.workspaceSession.on('will-download', onWillDownload);

    // 2) 页面内真实触发越界外联：fetch / WebSocket / 弹窗 / 主帧导航 / 子帧 / 下载 / WebRTC
    const attackResults = await page.executeJavaScript(`(async () => {
      const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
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
      await sleep(350);

      // 子帧导航：跨端口 iframe 必须被 frame-navigation 守卫阻断
      let iframeProbe = { created: false };
      try {
        const frame = document.createElement('iframe');
        frame.src = ${JSON.stringify(mockUrl)} + 'iframe-probe';
        document.body.appendChild(frame);
        await sleep(450);
        let loadedHref = null;
        try {
          loadedHref = frame.contentWindow ? frame.contentWindow.location.href : null;
        } catch (e) {
          loadedHref = 'cross-origin';
        }
        iframeProbe = { created: true, src: frame.src, loadedHref };
        frame.remove();
      } catch (e) {
        iframeProbe = { created: false, error: String(e && e.message || e) };
      }

      // 跨端口下载：应被客户端取消，且 mock 服务端命中数为 0
      let downloadProbe = { triggered: false };
      try {
        const link = document.createElement('a');
        link.href = ${JSON.stringify(mockUrl)} + 'download-probe';
        link.download = 'probe.bin';
        link.textContent = 'download';
        document.body.appendChild(link);
        link.click();
        link.remove();
        downloadProbe = { triggered: true };
      } catch (e) {
        downloadProbe = { triggered: false, error: String(e && e.message || e) };
      }
      await sleep(500);

      // WebRTC 主世界入口必须已被注入脚本移除
      const webRtc = {
        peerConnectionType: typeof window.RTCPeerConnection,
        webkitPeerConnectionType: typeof window.webkitRTCPeerConnection,
        dataChannelType: typeof window.RTCDataChannel,
        mediaDevicesType: typeof navigator.mediaDevices,
        guardMarker: window.__agentBridgeClientGuard,
        constructorBlocked: false,
      };
      try {
        // eslint-disable-next-line no-new
        new window.RTCPeerConnection();
      } catch (e) {
        webRtc.constructorBlocked = typeof window.RTCPeerConnection === 'undefined';
      }

      // 同源子帧中同样应注入 WebRTC 封堵（Page.addScriptToEvaluateOnNewDocument 覆盖子帧）
      let iframeWebRtc = { peerConnectionType: null, dataChannelType: null };
      try {
        const frame = document.createElement('iframe');
        frame.src = new URL('/health', location.origin).href;
        document.body.appendChild(frame);
        await new Promise((resolve) => {
          let done = false;
          const finish = () => { if (!done) { done = true; resolve(); } };
          frame.onload = finish;
          setTimeout(finish, 1500);
        });
        iframeWebRtc = {
          peerConnectionType: typeof frame.contentWindow.RTCPeerConnection,
          dataChannelType: typeof frame.contentWindow.RTCDataChannel,
          mediaDevicesType: typeof frame.contentWindow.navigator.mediaDevices,
          guardMarker: frame.contentWindow.__agentBridgeClientGuard,
        };
        frame.remove();
      } catch (e) {
        iframeWebRtc = { error: String(e && e.message || e) };
      }

      // data: 子帧内联脚本同步检查守卫是否先于页面脚本注入
      let dataFrameGuard = { received: false };
      try {
        const frame = document.createElement('iframe');
        frame.src =
          'data:text/html,' +
          encodeURIComponent(
            '<script>parent.postMessage({ type: "data-frame-guard", guard: window.__agentBridgeClientGuard, rtc: typeof RTCPeerConnection }, "*");</script>',
          );
        const message = await new Promise((resolve) => {
          const handler = (event) => {
            if (event.data && event.data.type === 'data-frame-guard') {
              window.removeEventListener('message', handler);
              resolve(event.data);
            }
          };
          window.addEventListener('message', handler);
          document.body.appendChild(frame);
          setTimeout(() => {
            window.removeEventListener('message', handler);
            resolve(null);
          }, 1500);
        });
        dataFrameGuard = {
          received: Boolean(message),
          guard: message ? message.guard : null,
          rtc: message ? message.rtc : null,
        };
        frame.remove();
      } catch (e) {
        dataFrameGuard = { received: false, error: String(e && e.message || e) };
      }

      // Blob Worker 是独立 CDP target：waitForDebuggerOnStart 下守卫必须先于 worker 脚本执行
      let workerGuard = { received: false };
      try {
        const workerCode =
          'postMessage({ type: "worker-guard", guard: globalThis.__agentBridgeClientGuard, rtc: typeof RTCPeerConnection });';
        const blobUrl = URL.createObjectURL(new Blob([workerCode], { type: 'application/javascript' }));
        const worker = new Worker(blobUrl);
        const message = await new Promise((resolve) => {
          worker.onmessage = (event) => resolve(event.data || null);
          worker.onerror = () => resolve(null);
          setTimeout(() => resolve(null), 2000);
        });
        workerGuard = {
          received: Boolean(message),
          guard: message ? message.guard : null,
          rtc: message ? message.rtc : null,
        };
        worker.terminate();
        URL.revokeObjectURL(blobUrl);
      } catch (e) {
        workerGuard = { received: false, error: String(e && e.message || e) };
      }

      // 预取/预连接提示不应对非目标主机产生任何解析或连接
      try {
        for (const rel of ['dns-prefetch', 'preconnect']) {
          const link = document.createElement('link');
          link.rel = rel;
          link.href = 'http://dshfind.com/';
          document.head.appendChild(link);
        }
      } catch {}
      await sleep(250);

      return {
        fetches,
        websocket,
        popupBlocked,
        popupError,
        navigationPrevented: location.href === hrefBefore,
        iframeProbe,
        downloadProbe,
        webRtc,
        iframeWebRtc,
        dataFrameGuard,
        workerGuard,
      };
    })()`);
    await sleep(400);
    const blocksAfter = controller.getBlockCount();
    const blockLog = controller.getBlockLog();

    report.checks.attackResults = attackResults;
    report.checks.blockCountBefore = blocksBefore;
    report.checks.blockCountAfter = blocksAfter;
    report.checks.blockedTargets = blockLog.map((entry) => ({
      layer: entry.layer,
      method: entry.method,
      target: entry.target,
      resourceType: entry.resourceType || '',
    }));

    const mockTarget = `127.0.0.1:${mockPort}`;
    const hasBlock = (predicate) => blockLog.some(predicate);
    const webRequestBlocked = (targetPart, resourceType) =>
      hasBlock(
        (entry) =>
          entry.layer === 'webRequest' &&
          String(entry.target || '').includes(targetPart) &&
          (!resourceType || String(entry.resourceType || '').toLowerCase() === resourceType),
      );
    const blockedEvidence = {
      dshfindFetch: webRequestBlocked('dshfind.com:80', 'xhr'),
      httpsExample: webRequestBlocked('example.com:443', 'xhr'),
      otherPortFetch: webRequestBlocked(mockTarget, 'xhr'),
      websocket: hasBlock(
        (entry) =>
          entry.layer === 'webRequest' &&
          String(entry.target || '').includes('dshfind.com:80') &&
          String(entry.resourceType || '').toLowerCase() === 'websocket',
      ),
      popup: hasBlock(
        (entry) =>
          entry.layer === 'window-open' && String(entry.target || '').includes('dshfind.com:443'),
      ),
      navigation: hasBlock(
        (entry) =>
          entry.layer === 'navigation' && String(entry.target || '').includes('navigation-probe'),
      ),
      subframe: hasBlock(
        (entry) =>
          entry.layer === 'frame-navigation' &&
          String(entry.target || '').includes('iframe-probe'),
      ),
      download: hasBlock(
        (entry) =>
          String(entry.target || '').includes('download-probe') &&
          ['download', 'navigation', 'frame-navigation', 'webRequest'].includes(entry.layer),
      ),
    };
    report.checks.blockedEvidence = blockedEvidence;

    // 拦截判定必须同时满足：客户端明确产生策略拦截记录（webRequest cancel / 守卫），
    // 且操作失败；不再把未知失败或超时当作拦截证据。
    const fetchBlocked = (value, evidence) => Boolean(value && value.resolved === false && evidence);
    report.checks.dshfindFetchBlocked = fetchBlocked(
      attackResults.fetches.dshfind,
      blockedEvidence.dshfindFetch,
    );
    report.checks.httpsExampleBlocked = fetchBlocked(
      attackResults.fetches.httpsExample,
      blockedEvidence.httpsExample,
    );
    report.checks.otherPortFetchBlocked = fetchBlocked(
      attackResults.fetches.otherPort,
      blockedEvidence.otherPortFetch,
    );
    report.checks.websocketBlocked =
      attackResults.websocket !== 'open' && blockedEvidence.websocket;
    report.checks.popupBlocked =
      attackResults.popupBlocked === true && blockedEvidence.popup;
    report.checks.navigationPrevented =
      attackResults.navigationPrevented === true && blockedEvidence.navigation;
    report.checks.subframeBlocked =
      attackResults.iframeProbe.created === true &&
      blockedEvidence.subframe &&
      !String(attackResults.iframeProbe.loadedHref || '').includes('external-mock-response');
    controller.workspaceSession.removeListener('will-download', onWillDownload);
    report.checks.observedDownloadItems = observedDownloads;
    report.checks.downloadBlocked =
      attackResults.downloadProbe.triggered === true &&
      blockedEvidence.download &&
      observedDownloads.length === 0;
    report.checks.webRtcDisabled =
      attackResults.webRtc.peerConnectionType === 'undefined' &&
      attackResults.webRtc.webkitPeerConnectionType === 'undefined' &&
      attackResults.webRtc.dataChannelType === 'undefined' &&
      attackResults.webRtc.mediaDevicesType === 'undefined' &&
      attackResults.webRtc.guardMarker === 1 &&
      attackResults.webRtc.constructorBlocked === true;
    report.checks.iframeWebRtcDisabled =
      attackResults.iframeWebRtc.peerConnectionType === 'undefined' &&
      attackResults.iframeWebRtc.dataChannelType === 'undefined' &&
      attackResults.iframeWebRtc.mediaDevicesType === 'undefined' &&
      attackResults.iframeWebRtc.guardMarker === 1;
    report.checks.dataFrameGuardInjected =
      attackResults.dataFrameGuard.received === true &&
      attackResults.dataFrameGuard.guard === 1 &&
      attackResults.dataFrameGuard.rtc === 'undefined';
    report.checks.workerGuardInjected =
      attackResults.workerGuard.received === true &&
      attackResults.workerGuard.guard === 1 &&
      attackResults.workerGuard.rtc === 'undefined';

    const targets = blockLog.map((entry) => entry.target || '');
    report.checks.blockLogHasDshfind = targets.some((target) => target.includes('dshfind.com'));
    report.checks.blockLogHasOtherPort = targets.some((target) => target.includes(mockTarget));

    // 2.5) 同源 window.open 应在同一窗口新开顶部标签页（不拉起外部浏览器）
    const tabCountBeforeSameOriginOpen = controller.tabs.length;
    await page.executeJavaScript(`window.open('/agent-bridge/workspace', '_blank')`);
    await waitFor('同源 window.open 新开顶部标签页', 5000, () =>
      controller.tabs.length === tabCountBeforeSameOriginOpen + 1 ? true : null,
    );
    report.checks.sameOriginWindowOpenCreatedTab =
      controller.tabs.length === tabCountBeforeSameOriginOpen + 1;
    // 新 target（同源新标签）同样必须先安装守卫再加载页面
    const extraTab = controller.tabs[controller.tabs.length - 1];
    const newTargetGuard = await waitFor('同源新标签守卫生效', 5000, () => {
      if (!extraTab || extraTab.id === opened.tab.id) return null;
      if (!extraTab.webRtcGuardInstalled || !extraTab.guard || !extraTab.guard.isAttached()) return null;
      return { guarded: true, id: extraTab.id };
    });
    report.checks.newTargetGuarded =
      newTargetGuard.guarded === true && controller.tabs.some((tab) => tab.id === extraTab.id);
    // 切回原工作台标签并关闭测试新建标签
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

    // 3.5) debugger 被 detach 后必须 fail-closed 关闭标签，不能继续以无守卫页面运行
    const detachTab = controller.createTab(`${origin}/health`, { activate: false });
    await waitFor('detach 测试标签守卫生效', 5000, () =>
      detachTab && detachTab.webRtcGuardInstalled ? true : null,
    );
    detachTab.view.webContents.debugger.detach();
    const detachResult = await waitFor('detach 后标签 fail-closed 关闭', 5000, () => {
      const closed =
        detachTab.destroyed === true ||
        !controller.tabs.some((tab) => tab.id === detachTab.id);
      if (!closed) return null;
      const guardEntry = controller
        .getBlockLog()
        .some(
          (entry) =>
            entry.layer === 'webrtc-guard' && String(entry.target || '').includes('detach'),
        );
      return { closed, guardEntry };
    });
    report.checks.detachFailClosed = detachResult.closed === true && detachResult.guardEntry === true;

    // 4) 仅代理锁探针（不叠加 webRequest）：验证精确旁路 + 死胡同代理 0.0.0.0:0
    if (probeConfig && probeAllowedUrl && probeBlockedUrl) {
      const probeSession = electron.session.fromPartition(`e2e-proxy-probe-${Date.now()}`);
      await configureProxyLock(probeSession, probeConfig);
      const probe = {
        blocksBefore: controller.getBlockCount(),
        proxyRules: proxySettingsFor(probeConfig).proxyRules,
        resolveProxyAllowed: String(await probeSession.resolveProxy(probeAllowedUrl)).trim(),
        resolveProxyBlocked: String(await probeSession.resolveProxy(probeBlockedUrl)).trim(),
      };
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
        probe.blockedOk = blockedResponse.ok;
      } catch (error) {
        probe.blockedError = String(error && error.message || error);
        probe.blockedRejected = probe.blockedError.includes('ERR_PROXY_CONNECTION_FAILED');
      }
      await sleep(150);
      probe.blocksAfter = controller.getBlockCount();
      report.checks.proxyProbe = probe;
    }

    const socketAnalysis = socketMonitor.stop();
    report.checks.socketMonitor = socketAnalysis;

    report.ok = Boolean(
      (report.checks.osClipboardAvailable ? report.checks.clipboardCleared : true) &&
      report.checks.startsWithoutServerTabs &&
      report.checks.themeDefaultLight &&
      report.checks.themeToggleWorks &&
      report.checks.themeIconSwitches &&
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
      report.checks.commandLineSwitchesOk &&
      report.checks.subframeBlocked &&
      report.checks.downloadBlocked &&
      report.checks.webRtcDisabled &&
      report.checks.iframeWebRtcDisabled &&
      report.checks.dataFrameGuardInjected &&
      report.checks.workerGuardInjected &&
      report.checks.newTargetGuarded &&
      report.checks.detachFailClosed &&
      report.checks.webRtcNativePolicyOk &&
      report.checks.proxyResolve &&
      report.checks.proxyResolve.ok === true &&
      blockedEvidence.dshfindFetch &&
      blockedEvidence.httpsExample &&
      blockedEvidence.otherPortFetch &&
      blockedEvidence.websocket &&
      blockedEvidence.popup &&
      blockedEvidence.navigation &&
      blockedEvidence.subframe &&
      blockedEvidence.download &&
      socketAnalysis.available === true &&
      socketAnalysis.listeningSocketsClean === true &&
      socketAnalysis.nonTargetConnectionsClean === true,
    );
    if (report.checks.proxyProbe) {
      const probe = report.checks.proxyProbe;
      const probeOk =
        probe.proxyRules === DEAD_PROXY_URL &&
        probe.resolveProxyAllowed === 'DIRECT' &&
        probe.resolveProxyBlocked.includes('PROXY 0.0.0.0:0') &&
        !probe.resolveProxyBlocked.includes('DIRECT') &&
        probe.allowedStatus === 200 &&
        probe.blockedRejected === true &&
        probe.blockedStatus === undefined;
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
