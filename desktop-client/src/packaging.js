'use strict';

/**
 * Windows 绿色便携包配置解析：读取 server.toml 并生成 config.json。
 */

const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');

const { unwrapHostname, validateServerUrl } = require('./config');

const PLACEHOLDER_SERVER_URL = 'http://<SERVER_IP>:8765';
const DEFAULT_TOML_HOST = '127.0.0.1';
const DEFAULT_TOML_PORT = 8765;

function stripTomlComment(line) {
  let quote = null;
  let escaped = false;
  let output = '';
  for (const char of line) {
    if (escaped) {
      output += char;
      escaped = false;
      continue;
    }
    if (char === '\\' && quote === '"') {
      output += char;
      escaped = true;
      continue;
    }
    if (quote) {
      output += char;
      if (char === quote) quote = null;
      continue;
    }
    if (char === '"' || char === "'") {
      quote = char;
      output += char;
      continue;
    }
    if (char === '#') break;
    output += char;
  }
  return output;
}

function parseTomlScalar(raw) {
  const text = raw.trim();
  if (!text) return '';
  if (text.startsWith('"') && text.endsWith('"')) {
    try {
      return JSON.parse(text);
    } catch {
      return text.slice(1, -1);
    }
  }
  if (text.startsWith("'") && text.endsWith("'")) {
    return text.slice(1, -1);
  }
  if (/^[+-]?\d+$/.test(text)) return Number(text);
  return text;
}

/** 只解析顶层 host/port/mode（server.toml 里这些键位于首个 [section] 之前）。 */
function parseServerToml(text) {
  const source = String(text || '');
  const result = { host: undefined, port: undefined, mode: undefined };
  let inTopLevel = true;
  for (const rawLine of source.split(/\r?\n/)) {
    const line = stripTomlComment(rawLine).trim();
    if (!line) continue;
    if (line.startsWith('[')) {
      inTopLevel = false;
      continue;
    }
    if (!inTopLevel) continue;
    const match = /^([A-Za-z0-9_-]+)\s*=\s*(.*)$/.exec(line);
    if (!match) continue;
    const [, key, valueText] = match;
    if (key === 'host') result.host = String(parseTomlScalar(valueText));
    else if (key === 'port') {
      const parsed = parseTomlScalar(valueText);
      result.port = typeof parsed === 'number' ? parsed : Number(String(parsed));
    } else if (key === 'mode') {
      result.mode = String(parseTomlScalar(valueText)).trim();
    }
  }
  return result;
}

function formatHostForUrl(host) {
  return net.isIP(host) === 6 ? `[${host}]` : host;
}

function isWildcardHost(host) {
  return !host || host === '0.0.0.0' || host === '::' || host === '[::]' || host === '::0';
}

/**
 * 从 server.toml 文本推导可用的 serverUrl；mode 为 https 或 host 非具体 IP（含通配地址）时回落占位符。
 */
function serverUrlFromToml(text) {
  const parsed = parseServerToml(text);
  const host = unwrapHostname(parsed.host ?? DEFAULT_TOML_HOST).trim();
  const port = parsed.port ?? DEFAULT_TOML_PORT;
  const mode = parsed.mode ? String(parsed.mode).trim().toLowerCase() : 'http';
  if (mode === 'https') {
    return {
      serverUrl: PLACEHOLDER_SERVER_URL,
      placeholder: true,
      host,
      port,
      mode,
      reason: 'server.toml 配置了 mode = "https"，但隔离客户端仅支持纯 HTTP 单点目标，已回落占位符，请确认接入地址后手动配置 config.json',
    };
  }
  if (isWildcardHost(host) || net.isIP(host) === 0) {
    return {
      serverUrl: PLACEHOLDER_SERVER_URL,
      placeholder: true,
      host,
      port,
      reason: isWildcardHost(host)
        ? `server.toml 的 host=${parsed.host ?? host} 是通配监听地址，不是可连接的具体 IP`
        : `server.toml 的 host=${parsed.host ?? host} 不是具体 IP 字面量`,
    };
  }
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    return {
      serverUrl: PLACEHOLDER_SERVER_URL,
      placeholder: true,
      host,
      port,
      reason: `server.toml 的 port=${parsed.port} 不在 1..65535 范围内`,
    };
  }
  // 用方括号包裹 IPv6，再交给统一校验器验证。
  const candidate = `http://${formatHostForUrl(host)}:${port}`;
  try {
    validateServerUrl(candidate);
  } catch (exc) {
    return {
      serverUrl: PLACEHOLDER_SERVER_URL,
      placeholder: true,
      host,
      port,
      reason: `server.toml 地址无效：${exc.message}`,
    };
  }
  return { serverUrl: candidate, placeholder: false, host, port, reason: '' };
}

function readTomlFile(filePath) {
  return fs.readFileSync(filePath, 'utf8');
}

function formatConfigJson(serverUrl) {
  return `${JSON.stringify({ serverUrl }, null, 2)}\n`;
}

function writePortableConfig(targetDir, serverUrl, options = {}) {
  const targetPath = path.join(targetDir, 'config.json');
  const content = formatConfigJson(serverUrl);
  if (options.dryRun) return { path: targetPath, content };
  fs.writeFileSync(targetPath, content, 'utf8');
  return { path: targetPath, content };
}

const PORTABLE_README = `Agent Bridge 隔离客户端（Windows x64 绿色版）

1. 用记事本打开本目录下的 config.json，把 serverUrl 改成 Agent Bridge 服务器的 IP 与端口：
   {
     "serverUrl": "http://192.168.0.118:8765"
   }
   只允许 http://<IPv4 或 IPv6>:<端口>，禁止填写域名 / localhost / https。
2. 双击 AgentBridgeClient.exe 启动，客户端会停在「等待直达链接」页，不会自动打开 Agent Bridge 首页。
3. 在普通浏览器打开 Agent Bridge「Agent 工作台」，选择「Web 工作台」并点击
   「复制隔离客户端链接」，复制后客户端会自动识别剪贴板并打开工作台（无需切换窗口）。
   也可以点击顶栏「粘贴直达」或按 Ctrl+Alt+V（或 Ctrl+Shift+L）手动粘贴。
4. 客户端只允许访问 config.json 中的单 IP 单端口，其它域名/IP/端口与协议一律拦截。
   顶栏右侧显示拦截计数，点击可查看最近被拦截的外联记录；月亮/太阳按钮切换白天/黑夜模式。
   工作台自带顶栏已合并进标签栏，标签标题显示当前工作台名称，刷新与关闭使用顶栏按钮。
5. 绿色版不写注册表；用户数据保存在系统用户目录下的 agent-bridge-desktop-client 文件夹，
   删除该目录即可完全重置登录态与标签记录。
`;

function writePortableReadme(targetDir, options = {}) {
  const targetPath = path.join(targetDir, '使用说明.txt');
  // 带 BOM 方便 Windows 记事本识别 UTF-8。
  const content = `\uFEFF${PORTABLE_README}`;
  if (options.dryRun) return { path: targetPath, content };
  fs.writeFileSync(targetPath, content, 'utf8');
  return { path: targetPath, content };
}


module.exports = {
  PLACEHOLDER_SERVER_URL,
  DEFAULT_TOML_HOST,
  DEFAULT_TOML_PORT,
  parseServerToml,
  serverUrlFromToml,
  readTomlFile,
  formatConfigJson,
  writePortableConfig,
  PORTABLE_README,
  writePortableReadme,
};
