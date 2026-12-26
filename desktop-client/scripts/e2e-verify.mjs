#!/usr/bin/env node
/**
 * 真实端到端验证：真实 Agent Bridge 服务 + 模拟外部端口 + 真实 Electron 客户端。
 * 结束后清理全部临时进程与临时数据目录，输出关键结果摘要。
 */

import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const desktopRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const repoRoot = path.resolve(desktopRoot, '..');
const electronPath = require('electron');

const SERVER_PORT = 18765;
const MOCK_PORT = 18766;
const E2E_USER = 'e2e-user';
const E2E_SECRET = 'e2e-secret-0123456789abcdef-0123456789';

function pickLanIPv4() {
  const interfaces = os.networkInterfaces();
  const candidates = [];
  for (const entries of Object.values(interfaces)) {
    for (const entry of entries || []) {
      if (entry.family !== 'IPv4' || entry.internal) continue;
      if (entry.address.startsWith('169.254.')) continue;
      candidates.push(entry.address);
    }
  }
  const preferred =
    candidates.find((ip) => ip.startsWith('192.168.')) ||
    candidates.find((ip) => ip.startsWith('10.')) ||
    candidates.find((ip) => ip.startsWith('172.')) ||
    candidates[0];
  return preferred || '127.0.0.1';
}

function runSync(command, args, options = {}) {
  const result = spawnSync(command, args, {
    encoding: 'utf8',
    ...options,
  });
  if (result.status !== 0) {
    throw new Error(
      `命令失败：${command} ${args.join(' ')}\n${result.stdout || ''}\n${result.stderr || ''}`,
    );
  }
  return result;
}

function startMockServer() {
  let hits = 0;
  const requests = [];
  // 仅记录被测客户端产生的真实外联；统计由父进程直接读内存，不通过 HTTP /__stats，
  // 避免测试进程自身的统计请求混入或需要排除。
  const server = http.createServer((req, res) => {
    hits += 1;
    requests.push(`${req.method} ${req.url}`);
    const body = 'external-mock-response';
    res.writeHead(200, { 'Content-Type': 'text/plain', 'Content-Length': Buffer.byteLength(body) });
    res.end(body);
  });
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(MOCK_PORT, '127.0.0.1', () => {
      server.removeListener('error', reject);
      resolve({
        server,
        getHits: () => hits,
        getRequests: () => requests.slice(),
        close: () => new Promise((done) => server.close(() => done())),
      });
    });
  });
}

function startRedirectServer(mockUrl) {
  const server = http.createServer((req, res) => {
    if (req.url === '/redirect') {
      res.writeHead(302, { Location: `${mockUrl}redirect-target` });
      res.end();
      return;
    }
    if (req.url === '/health') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      res.end('<!doctype html><html><body>ok</body></html>');
      return;
    }
    res.writeHead(404, { 'Content-Type': 'text/plain' });
    res.end('not found');
  });
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      server.removeListener('error', reject);
      const address = server.address();
      const port = address.port;
      resolve({
        port,
        origin: `http://127.0.0.1:${port}`,
        close: () => new Promise((done) => server.close(() => done())),
      });
    });
  });
}


function analyzeNetlog(netlogPath, targetHost, options = {}) {
  if (!netlogPath || !fs.existsSync(netlogPath)) {
    return { available: false, ok: false, error: '未生成 netlog' };
  }
  let data;
  try {
    data = JSON.parse(fs.readFileSync(netlogPath, 'utf8'));
  } catch (error) {
    return { available: false, ok: false, error: `netlog 解析失败：${error.message}` };
  }
  const types = (data.constants && data.constants.logEventTypes) || {};
  const namesById = new Map();
  for (const [name, id] of Object.entries(types)) namesById.set(id, name);
  const nameOf = (id) => namesById.get(id) || namesById.get(Number(id)) || `type:${id}`;
  const dnsTransactions = [];
  const resolverRequests = [];
  const unexpectedResolverHosts = [];
  const nonTargetSocketAddresses = [];
  let socketEventCount = 0;
  const target = String(targetHost || '').toLowerCase();
  for (const event of data.events || []) {
    const name = String(nameOf(event && event.type) || '');
    const params = (event && event.params) || {};
    if (/^DNS_TRANSACTION/.test(name)) {
      dnsTransactions.push({ type: name, params });
    }
    if (name === 'HOST_RESOLVER_MANAGER_REQUEST' && typeof params.host === 'string') {
      resolverRequests.push(params.host);
      const normalized = params.host
        .replace(/^https?:\/\//i, '')
        .replace(/^\[/, '')
        .replace(/\].*$/, '')
        .replace(/:\d+.*$/, '')
        .toLowerCase();
      if (normalized !== '~notfound' && normalized !== target) {
        unexpectedResolverHosts.push(params.host);
      }
    }
    if (['TCP_CONNECT_ATTEMPT', 'UDP_CONNECT', 'SOCKET_CONNECT'].includes(name) && typeof params.address === 'string') {
      socketEventCount += 1;
      const address = params.address;
      const match = /^\[?([^\]]+?)\]?:(\d+)$/.exec(address);
      const host = (match ? match[1] : address).toLowerCase();
      if (host !== target) {
        nonTargetSocketAddresses.push(`${name}:${address}`);
      }
    }
  }
  const uniqueNonTarget = [...new Set(nonTargetSocketAddresses)];
  const mappedToNotFound = resolverRequests.some((host) => host.includes('~notfound'));
  // Chromium HostResolverManager 的 IPv6 可达性检查会创建 UDP connect 套接字到固定 DNS 地址，
  // 不发送任何报文；单列记录，不计入已建立连接（lsof 另行验证真实连接/监听）。
  const ipv6ReachabilityProbe = uniqueNonTarget.filter((entry) =>
    entry.includes('2001:4860:4860::8888'),
  );
  const unexpectedSocketAddresses = uniqueNonTarget.filter(
    (entry) => !entry.includes('2001:4860:4860::8888'),
  );
  return {
    available: true,
    dnsTransactions: dnsTransactions.length,
    resolverRequests: [...new Set(resolverRequests)],
    unexpectedResolverHosts,
    socketEventCount,
    nonTargetSocketAddresses: uniqueNonTarget,
    ipv6ReachabilityProbe,
    unexpectedSocketAddresses,
    mappedToNotFound,
    requireNotFound: options.requireNotFound === true,
    ok:
      dnsTransactions.length === 0 &&
      unexpectedResolverHosts.length === 0 &&
      unexpectedSocketAddresses.length === 0 &&
      (options.requireNotFound !== true || mappedToNotFound),
  };
}

function resolveAgentBridgeBin() {
  const venvBin = path.join(repoRoot, '.venv', 'bin', 'agent-bridge');
  if (fs.existsSync(venvBin)) return venvBin;
  const python = process.env.AGENT_BRIDGE_PYTHON || 'python3';
  return python;
}

function stopServer(root) {
  const bin = resolveAgentBridgeBin();
  const args = bin.endsWith('python') || bin.endsWith('python3')
    ? ['-m', 'agent_bridge', 'server', 'stop', '--root', root]
    : ['server', 'stop', '--root', root];
  spawnSync(bin, args, { encoding: 'utf8' });
  try {
    const pidFile = path.join(root, 'run', 'server.pid');
    if (fs.existsSync(pidFile)) {
      const pid = Number(fs.readFileSync(pidFile, 'utf8').trim());
      if (Number.isInteger(pid) && pid > 1) {
        try {
          process.kill(pid, 'SIGKILL');
        } catch {
          /* already gone */
        }
      }
    }
  } catch {
    /* ignore */
  }
}

async function main() {
  const lanIp = pickLanIPv4();
  const origin = `http://${lanIp}:${SERVER_PORT}`;
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'ab-client-e2e-'));
  const serverRoot = path.join(tempRoot, 'agent-bridge-root');
  const configDir = path.join(serverRoot, 'config');
  const clientConfigPath = path.join(tempRoot, 'client-config.json');
  const clientUserData = path.join(tempRoot, 'client-user-data');
  const reportPath = path.join(tempRoot, 'e2e-report.json');
  const electronLogPath = path.join(tempRoot, 'electron.log');
  let mock = null;
  let redirectServer = null;
  let electronLog = '';

  const cleanup = async () => {
    stopServer(serverRoot);
    if (mock) {
      try {
        await mock.close();
      } catch {
        /* ignore */
      }
    }
    if (redirectServer) {
      try {
        await redirectServer.close();
      } catch {
        /* ignore */
      }
    }
  };

  try {
    fs.mkdirSync(configDir, { recursive: true });
    fs.writeFileSync(
      path.join(configDir, 'server.toml'),
      `host = "0.0.0.0"\nport = ${SERVER_PORT}\nmode = "http"\nadmins = ["root"]\n\n[identity]\nsso_secret = "${E2E_SECRET}"\nsso_algorithm = "HS256"\ncookie_name = "agent_bridge_sso"\ncookie_secure = false\nallow_cli_header = true\n`,
      'utf8',
    );
    mock = await startMockServer();
    redirectServer = await startRedirectServer(`http://127.0.0.1:${MOCK_PORT}/`);

    console.log(`[e2e] 启动真实 Agent Bridge：${origin}（测试根目录 ${serverRoot}）`);
    const bin = resolveAgentBridgeBin();
    const startArgs = ['server', 'start', '--root', serverRoot];
    runSync(bin.endsWith('python') || bin.endsWith('python3') ? bin : bin, bin.endsWith('python') || bin.endsWith('python3') ? ['-m', 'agent_bridge', ...startArgs] : startArgs);

    // 通过真实 API 签发一次性直达链接
    const handoffResponse = await fetch(`${origin}/api/v1/agent-workspace/client/handoff`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Agent-Bridge-User': E2E_USER,
      },
      body: JSON.stringify({ agent: 'dsh', scope: 'personal', profile_key: null }),
    });
    if (!handoffResponse.ok) {
      const text = await handoffResponse.text();
      throw new Error(`签发直达链接失败 HTTP ${handoffResponse.status}: ${text}`);
    }
    const handoff = await handoffResponse.json();
    if (!handoff.handoff_url || !handoff.handoff_url.startsWith(origin)) {
      throw new Error(`handoff_url 不符合预期：${handoff.handoff_url}`);
    }
    console.log('[e2e] 已通过真实 API 签发一次性引导票据');

    fs.writeFileSync(clientConfigPath, JSON.stringify({ serverUrl: origin }, null, 2), 'utf8');
    fs.mkdirSync(clientUserData, { recursive: true });

    const probeConfig = {
      origin,
      host: lanIp,
      port: SERVER_PORT,
      proxyBypassRule: `${lanIp}:${SERVER_PORT}`,
    };

    const mainNetlogPath = path.join(tempRoot, 'main-netlog.json');
    const env = {
      ...process.env,
      AGENT_BRIDGE_CLIENT_TEST_MODE: '1',
      AGENT_BRIDGE_CLIENT_CONFIG: clientConfigPath,
      AGENT_BRIDGE_CLIENT_E2E_NETLOG: mainNetlogPath,
      AGENT_BRIDGE_CLIENT_USER_DATA: clientUserData,
      AGENT_BRIDGE_CLIENT_E2E_SCRIPT: path.join(desktopRoot, 'test', 'e2e-driver.js'),
      AGENT_BRIDGE_CLIENT_E2E_OUTPUT: reportPath,
      AGENT_BRIDGE_CLIENT_E2E_ORIGIN: origin,
      AGENT_BRIDGE_CLIENT_E2E_HANDOFF_URL: handoff.handoff_url,
      AGENT_BRIDGE_CLIENT_E2E_MOCK_URL: `http://127.0.0.1:${MOCK_PORT}/`,
      AGENT_BRIDGE_CLIENT_E2E_PROBE_CONFIG: JSON.stringify(probeConfig),
      AGENT_BRIDGE_CLIENT_E2E_PROBE_ALLOWED_URL: `${origin}/health`,
      AGENT_BRIDGE_CLIENT_E2E_PROBE_BLOCKED_URL: `http://127.0.0.1:${MOCK_PORT}/probe`,
    };

    console.log('[e2e] 启动真实 Electron 隔离客户端…');
    let mockHitsPeak = 0;
    const pollHits = setInterval(() => {
      mockHitsPeak = Math.max(mockHitsPeak, mock.getHits());
    }, 100);
    const exitCode = await new Promise((resolve, reject) => {
      const child = spawn(electronPath, [path.join(desktopRoot, 'test', 'e2e-main.js')], {
        cwd: desktopRoot,
        env,
        stdio: ['ignore', 'pipe', 'pipe'],
      });
      const timer = setTimeout(() => {
        try {
          child.kill('SIGKILL');
        } catch {
          /* ignore */
        }
        reject(new Error('Electron E2E 超时（60 秒）'));
      }, 60000);
      child.stdout.on('data', (chunk) => {
        electronLog += chunk.toString();
      });
      child.stderr.on('data', (chunk) => {
        electronLog += chunk.toString();
      });
      child.on('error', (error) => {
        clearTimeout(timer);
        reject(error);
      });
      child.on('exit', (code, signal) => {
        clearTimeout(timer);
        resolve({ code, signal });
      });
    });
    clearInterval(pollHits);
    mockHitsPeak = Math.max(mockHitsPeak, mock.getHits());
    fs.writeFileSync(electronLogPath, electronLog, 'utf8');

    if (!fs.existsSync(reportPath)) {
      throw new Error(`Electron 未写出报告（退出=${JSON.stringify(exitCode)}）\n${electronLog.slice(-2000)}`);
    }
    const report = JSON.parse(fs.readFileSync(reportPath, 'utf8'));
    report.checks.netlog = analyzeNetlog(mainNetlogPath, lanIp, { requireNotFound: true });
    report.checks.mockHitsAfterRun = mock.getHits();
    report.checks.mockRequestsAfterRun = mock.getRequests();
    report.checks.mockHitsPeakDuringRun = mockHitsPeak;

    // 生产（非测试模式）环境保护：即使外部环境变量设置了 E2E 脚本与配置文件路径，
    // 未显式测试模式时也不得加载测试脚本或覆盖配置路径。
    const prodMarker = path.join(tempRoot, 'prod-e2e-marker.txt');
    const prodScript = path.join(tempRoot, 'prod-e2e-script.js');
    fs.writeFileSync(
      prodScript,
      `const fs = require('node:fs');\nfs.writeFileSync(${JSON.stringify(prodMarker)}, 'loaded');\n`,
      'utf8',
    );
    const prodEnv = { ...process.env, ...env };
    delete prodEnv.AGENT_BRIDGE_CLIENT_TEST_MODE;
    prodEnv.AGENT_BRIDGE_CLIENT_E2E_SCRIPT = prodScript;
    prodEnv.AGENT_BRIDGE_CLIENT_CONFIG = clientConfigPath;
    prodEnv.AGENT_BRIDGE_CLIENT_USER_DATA = path.join(tempRoot, 'prod-user-data');
    console.log('[e2e] 验证非测试模式下环境变量测试入口被忽略…');
    let prodLog = '';
    const prodChild = spawn(electronPath, [desktopRoot], {
      cwd: desktopRoot,
      env: prodEnv,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    prodChild.stdout.on('data', (chunk) => {
      prodLog += chunk.toString();
    });
    prodChild.stderr.on('data', (chunk) => {
      prodLog += chunk.toString();
    });
    const prodResult = await new Promise((resolve) => {
      let finished = false;
      const done = (value) => {
        if (finished) return;
        finished = true;
        clearTimeout(timer);
        resolve(value);
      };
      const timer = setTimeout(() => {
        try {
          prodChild.kill('SIGKILL');
        } catch {
          /* ignore */
        }
        done({ killedByHarness: true });
      }, 4000);
      prodChild.on('error', (error) => done({ error: String(error && error.message || error) }));
      prodChild.on('exit', (code, signal) => done({ exitedEarly: true, code, signal }));
    });
    const prodMarkerCreated = fs.existsSync(prodMarker);
    // 必须证明生产进程真实启动并保持存活到测试结束（不是启动即失败），且测试脚本未被执行。
    const productionEnvGate = {
      markerCreated: prodMarkerCreated,
      result: prodResult,
      stayedAlive: prodResult.killedByHarness === true,
      logTail: prodLog.slice(-1000),
      ok: prodResult.killedByHarness === true && !prodMarkerCreated,
    };
    if (!productionEnvGate.ok) {
      console.error('[e2e] 生产门禁失败：', JSON.stringify(productionEnvGate));
    }

    // 真实重定向验证：目标服务器 302 指向白名单外地址，必须在 will-redirect 阻断。
    const redirectConfigPath = path.join(tempRoot, 'redirect-config.json');
    const redirectReportPath = path.join(tempRoot, 'redirect-report.json');
    const redirectUserData = path.join(tempRoot, 'redirect-user-data');
    fs.writeFileSync(
      redirectConfigPath,
      JSON.stringify({ serverUrl: redirectServer.origin }, null, 2),
      'utf8',
    );
    fs.mkdirSync(redirectUserData, { recursive: true });
    const redirectNetlogPath = path.join(tempRoot, 'redirect-netlog.json');
    const redirectEnv = {
      ...process.env,
      AGENT_BRIDGE_CLIENT_TEST_MODE: '1',
      AGENT_BRIDGE_CLIENT_CONFIG: redirectConfigPath,
      AGENT_BRIDGE_CLIENT_E2E_NETLOG: redirectNetlogPath,
      AGENT_BRIDGE_CLIENT_USER_DATA: redirectUserData,
      AGENT_BRIDGE_CLIENT_E2E_SCRIPT: path.join(desktopRoot, 'test', 'e2e-redirect-driver.js'),
      AGENT_BRIDGE_CLIENT_E2E_OUTPUT_REDIRECT: redirectReportPath,
      AGENT_BRIDGE_CLIENT_E2E_REDIRECT_ORIGIN: redirectServer.origin,
      AGENT_BRIDGE_CLIENT_E2E_REDIRECT_MOCK_TARGET: `127.0.0.1:${MOCK_PORT}`,
    };
    console.log('[e2e] 启动真实 Electron 验证重定向阻断…');
    let redirectLog = '';
    const redirectExit = await new Promise((resolve, reject) => {
      const child = spawn(electronPath, [path.join(desktopRoot, 'test', 'e2e-main.js')], {
        cwd: desktopRoot,
        env: redirectEnv,
        stdio: ['ignore', 'pipe', 'pipe'],
      });
      const timer = setTimeout(() => {
        try {
          child.kill('SIGKILL');
        } catch {
          /* ignore */
        }
        reject(new Error('Electron 重定向 E2E 超时（30 秒）'));
      }, 30000);
      child.stdout.on('data', (chunk) => {
        redirectLog += chunk.toString();
      });
      child.stderr.on('data', (chunk) => {
        redirectLog += chunk.toString();
      });
      child.on('error', (error) => {
        clearTimeout(timer);
        reject(error);
      });
      child.on('exit', (code, signal) => {
        clearTimeout(timer);
        resolve({ code, signal });
      });
    });
    if (!fs.existsSync(redirectReportPath)) {
      throw new Error(`重定向 E2E 未写出报告（退出=${JSON.stringify(redirectExit)}）\n${redirectLog.slice(-2000)}`);
    }
    const redirectReport = JSON.parse(fs.readFileSync(redirectReportPath, 'utf8'));
    const redirectNetlog = analyzeNetlog(redirectNetlogPath, '127.0.0.1');
    const redirectE2E = {
      exit: redirectExit,
      ok: redirectReport.ok === true && redirectExit.code === 0 && redirectNetlog.ok === true,
      checks: { ...redirectReport.checks, netlog: redirectNetlog },
      errors: redirectReport.errors,
    };
    if (!redirectE2E.ok) {
      console.error('[e2e] 重定向 E2E 日志尾部：\n' + redirectLog.slice(-2000));
    }

    console.log('\n[e2e] 验证结果摘要：');
    const summary = {
      ok:
        report.ok &&
        exitCode.code === 0 &&
        mock.getHits() === 0 &&
        mockHitsPeak === 0 &&
        productionEnvGate.ok &&
        report.checks.netlog &&
        report.checks.netlog.ok === true &&
        redirectE2E.ok,
      electronExit: exitCode,
      productionEnvGate,
      redirectE2E,
      netlog: report.checks.netlog,
      origin,
      osClipboardAvailable: report.checks.osClipboardAvailable,
      clipboardCleared: report.checks.clipboardCleared,
      manualInvalidErrorShown: Boolean(
        report.checks.manualInvalidCheck && report.checks.manualInvalidCheck.errorVisible,
      ),
      pasteErrorMovedContentView: report.checks.pasteErrorMovedContentView,
      noticeBarMovedContentView: report.checks.noticeBarMovedContentView,
      noticeBarRestoredContentView: report.checks.noticeBarRestoredContentView,
      sameOriginWindowOpenCreatedTab: report.checks.sameOriginWindowOpenCreatedTab,
      ssoCookiePresent: report.checks.ssoCookiePresent,
      ssoCookieHttpOnly: report.checks.ssoCookieHttpOnly,
      finalPath: report.checks.locationPath,
      locationHasModeWeb: report.checks.locationHasModeWeb,
      isSecureContext: report.checks.isSecureContext,
      rendererHasClientUa: report.checks.uaHasClientToken && report.checks.uaHasNoElectron,
      allowedFetch: report.checks.allowedFetch,
      attackResults: report.checks.attackResults,
      dshfindFetchBlocked: report.checks.dshfindFetchBlocked,
      httpsExampleBlocked: report.checks.httpsExampleBlocked,
      otherPortFetchBlocked: report.checks.otherPortFetchBlocked,
      websocketBlocked: report.checks.websocketBlocked,
      popupBlocked: report.checks.popupBlocked,
      navigationPrevented: report.checks.navigationPrevented,
      blockCountBefore: report.checks.blockCountBefore,
      blockCountAfter: report.checks.blockCountAfter,
      blockedTargets: report.checks.blockedTargets,
      mockHits: mock.getHits(),
      mockHitsPeak,
      listeningSockets: report.checks.listeningSockets,
      nonTargetConnections: report.checks.nonTargetConnections,
      commandLineSwitches: report.checks.commandLineSwitches,
      subframeBlocked: report.checks.subframeBlocked,
      webRtcDisabled: report.checks.webRtcDisabled,
      iframeWebRtcDisabled: report.checks.iframeWebRtcDisabled,
      downloadBlocked: report.checks.downloadBlocked,
      blockedEvidence: report.checks.blockedEvidence,
      shell: {
        status: report.checks.shell && report.checks.shell.status,
        badgeText: report.checks.shell && report.checks.shell.badgeText,
        blocksPanelOpened: report.checks.shellBlocksPanelOpened,
        panelMovedContentView: report.checks.shellPanelMovedContentView,
      },
      proxyProbe: report.checks.proxyProbe,
      errors: report.errors,
    };
    console.log(JSON.stringify(summary, null, 2));

    if (report.errors.length) {
      console.error('[e2e] 驱动错误：', report.errors);
    }
    if (!report.ok) {
      console.error('[e2e] Electron 日志尾部：\n' + electronLog.slice(-4000));
      console.error('[e2e] 完整报告：', JSON.stringify(report, null, 2).slice(0, 4000));
    }
    if (!summary.ok) {
      throw new Error(`E2E 断言未全部通过（electron code=${exitCode.code}, mockHits=${mock.getHits()}, prodEnvGate=${productionEnvGate.ok}, redirect=${redirectE2E.ok}）`);
    }
    console.log('\n[e2e] 全部通过');
  } finally {
    await cleanup();
    if (!process.env.AGENT_BRIDGE_CLIENT_E2E_KEEP_TEMP) {
      fs.rmSync(tempRoot, { recursive: true, force: true });
    } else {
      console.error(`[e2e] 保留临时目录：${tempRoot}`);
    }
  }
}

main().catch((error) => {
  console.error(`[e2e] 失败：${error && error.message ? error.message : error}`);
  process.exitCode = 1;
});
