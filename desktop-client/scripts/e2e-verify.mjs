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
  const server = http.createServer((req, res) => {
    if (req.url === '/__stats') {
      const body = JSON.stringify({ hits, requests });
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(body);
      return;
    }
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
  };

  try {
    fs.mkdirSync(configDir, { recursive: true });
    fs.writeFileSync(
      path.join(configDir, 'server.toml'),
      `host = "0.0.0.0"\nport = ${SERVER_PORT}\nmode = "http"\nadmins = ["root"]\n\n[identity]\nsso_secret = "${E2E_SECRET}"\nsso_algorithm = "HS256"\ncookie_name = "agent_bridge_sso"\ncookie_secure = false\nallow_cli_header = true\n`,
      'utf8',
    );
    mock = await startMockServer();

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
      origin: `http://127.0.0.1:${SERVER_PORT}`,
      host: '127.0.0.1',
      port: SERVER_PORT,
      proxyBypassRule: `127.0.0.1:${SERVER_PORT}`,
    };

    const env = {
      ...process.env,
      AGENT_BRIDGE_CLIENT_CONFIG: clientConfigPath,
      AGENT_BRIDGE_CLIENT_USER_DATA: clientUserData,
      AGENT_BRIDGE_CLIENT_E2E_SCRIPT: path.join(desktopRoot, 'test', 'e2e-driver.js'),
      AGENT_BRIDGE_CLIENT_E2E_OUTPUT: reportPath,
      AGENT_BRIDGE_CLIENT_E2E_ORIGIN: origin,
      AGENT_BRIDGE_CLIENT_E2E_HANDOFF_URL: handoff.handoff_url,
      AGENT_BRIDGE_CLIENT_E2E_MOCK_URL: `http://127.0.0.1:${MOCK_PORT}/`,
      AGENT_BRIDGE_CLIENT_E2E_MOCK_STATS_URL: `http://127.0.0.1:${MOCK_PORT}/__stats`,
      AGENT_BRIDGE_CLIENT_E2E_PROBE_CONFIG: JSON.stringify(probeConfig),
      AGENT_BRIDGE_CLIENT_E2E_PROBE_ALLOWED_URL: `http://127.0.0.1:${SERVER_PORT}/health`,
      AGENT_BRIDGE_CLIENT_E2E_PROBE_BLOCKED_URL: `http://127.0.0.1:${MOCK_PORT}/probe`,
    };

    console.log('[e2e] 启动真实 Electron 隔离客户端…');
    const exitCode = await new Promise((resolve, reject) => {
      const child = spawn(electronPath, [desktopRoot], {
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
    fs.writeFileSync(electronLogPath, electronLog, 'utf8');

    if (!fs.existsSync(reportPath)) {
      throw new Error(`Electron 未写出报告（退出=${JSON.stringify(exitCode)}）\n${electronLog.slice(-2000)}`);
    }
    const report = JSON.parse(fs.readFileSync(reportPath, 'utf8'));
    report.checks.mockHitsAfterRun = mock.getHits();
    report.checks.mockRequestsAfterRun = mock.getRequests();

    console.log('\n[e2e] 验证结果摘要：');
    const summary = {
      ok: report.ok && exitCode.code === 0 && mock.getHits() === 0,
      electronExit: exitCode,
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
      throw new Error(`E2E 断言未全部通过（electron code=${exitCode.code}, mockHits=${mock.getHits()}）`);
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
