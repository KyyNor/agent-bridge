'use strict';

/**
 * 隔离客户端配置读取与严格目标校验。
 *
 * 只允许单个 http://<规范 IPv4/IPv6 字面量>:<端口> 目标；任何域名（含 localhost）、
 * https、凭据、查询串、非根路径、十进制/十六进制/八进制/简写 IPv4、未指定地址、
 * 广播/组播/保留地址一律拒绝，从源头避免 DNS 解析、多目标越界与 URL 归一化漂移。
 */

const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');

const CONFIG_FILENAME = 'config.json';
const DEFAULT_PLACEHOLDER_URL = 'http://<SERVER_IP>:8765';
const CONFIG_EXAMPLE = JSON.stringify({ serverUrl: 'http://192.168.0.118:8765' }, null, 2);

const CANONICAL_IPV4_RE = /^(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})$/;
const RAW_HTTP_AUTHORITY_RE = /^http:\/\/([^/?#\\]*)([/?#\\]?)([\s\S]*)$/i;

class ConfigValidationError extends Error {
  constructor(message) {
    super(message);
    this.name = 'ConfigValidationError';
  }
}

function unwrapHostname(hostname) {
  const value = String(hostname || '');
  if (value.startsWith('[') && value.endsWith(']')) return value.slice(1, -1);
  return value;
}

function formatHostForUrl(host) {
  return net.isIP(host) === 6 ? `[${host}]` : host;
}

function isCanonicalIPv4(host) {
  if (typeof host !== 'string') return false;
  const match = CANONICAL_IPV4_RE.exec(host);
  if (!match) return false;
  for (let i = 1; i <= 4; i += 1) {
    const octet = Number(match[i]);
    if (!Number.isInteger(octet) || octet < 0 || octet > 255) return false;
  }
  return true;
}

/** 拒绝未指定、广播、组播与保留段等非单播 IPv4 目标（保留 127.0.0.0/8 供本地测试）。 */
function isUsableUnicastIPv4(host) {
  if (!isCanonicalIPv4(host)) return false;
  const parts = host.split('.').map(Number);
  const [a, b, c] = parts;
  if (a === 0) return false; // 0.0.0.0/8 未指定/本网络
  if (a === 127) return true; // 回环（本地测试）
  if (a >= 224) return false; // 224/4 组播 + 240/4 保留 + 255.255.255.255 广播
  if (a === 169 && b === 254) return false; // 链路本地保留段，不作为服务器目标
  if (a === 192 && b === 0 && c === 0) return false; // 192.0.0.0/24 IETF 协议保留
  if (a === 192 && b === 0 && c === 2) return false; // 192.0.2.0/24 TEST-NET-1
  if (a === 198 && (b === 18 || b === 19)) return false; // 198.18.0.0/15 基准测试保留
  if (a === 198 && b === 51 && c === 100) return false; // 198.51.100.0/24 TEST-NET-2
  if (a === 203 && b === 0 && c === 113) return false; // 203.0.113.0/24 TEST-NET-3
  return true;
}

/** 拒绝未指定、组播与 IPv4 映射/兼容等特殊 IPv6 字面量；要求规范小写压缩表示。 */
function isUsableUnicastIPv6(host) {
  if (typeof host !== 'string' || !host) return false;
  if (host.includes('%')) return false; // 禁止 zone id
  if (net.isIP(host) !== 6) return false;
  if (host !== host.toLowerCase()) return false;
  if (host === '::') return false; // 未指定
  if (host === '::1') return true; // 回环
  if (host.startsWith('::')) return false; // IPv4 兼容/映射及其它保留前缀
  if (host.startsWith('ff')) return false; // 组播 ff00::/8
  if (host.startsWith('fe8') || host.startsWith('fe9') || host.startsWith('fea') || host.startsWith('feb')) {
    return false; // 链路本地 fe80::/10 需要 scope id，裸字面量不可用
  }
  if (host === '2001:db8' || host.startsWith('2001:db8:')) return false; // 2001:db8::/32 文档保留
  return true;
}

/** 从原始 serverUrl 文本解析 authority 中的 host 字面量与端口，不经过 URL 归一化。 */
function parseRawAuthority(text) {
  if (typeof text !== 'string') return null;
  if (/[\s\\]/.test(text)) return null;
  if (/[\u0000-\u001f\u007f]/.test(text)) return null;
  const match = RAW_HTTP_AUTHORITY_RE.exec(text);
  if (!match) return null;
  const authority = match[1];
  const delimiter = match[2] || '';
  const tail = match[3] || '';
  if (!authority || authority.includes('@')) return null;
  if (delimiter === '?') return null;
  if (delimiter === '#') return null;
  if (delimiter === '\\') return null;
  // 只允许根路径：允许空 /，或单个 "/" 作为结尾。
  if (tail && !(delimiter === '/' && tail === '')) {
    if (delimiter === '/' || tail) return null;
  }
  if (delimiter === '/' && tail !== '') return null;

  let hostLiteral;
  let portText = '';
  if (authority.startsWith('[')) {
    const end = authority.indexOf(']');
    if (end < 0) return null;
    hostLiteral = authority.slice(1, end);
    const rest = authority.slice(end + 1);
    if (rest) {
      if (!rest.startsWith(':')) return null;
      portText = rest.slice(1);
    }
    if (!hostLiteral) return null;
    if (!isUsableUnicastIPv6(hostLiteral)) return null;
    return { host: hostLiteral, hostIsIPv6: true, portText, hasPort: rest.length > 0 };
  }
  const colon = authority.lastIndexOf(':');
  if (colon >= 0) {
    hostLiteral = authority.slice(0, colon);
    portText = authority.slice(colon + 1);
    if (portText.includes(':')) return null;
    if (!portText) return null;
    if (!isUsableUnicastIPv4(hostLiteral)) return null;
    return { host: hostLiteral, hostIsIPv6: false, portText, hasPort: true };
  }
  hostLiteral = authority;
  if (!isUsableUnicastIPv4(hostLiteral)) return null;
  return { host: hostLiteral, hostIsIPv6: false, portText: '', hasPort: false };
}

function parseStrictPort(hostInfo) {
  if (!hostInfo.hasPort) return 80;
  const text = hostInfo.portText;
  if (!/^\d{1,5}$/.test(text)) return null;
  if (text.length > 1 && text.startsWith('0')) return null;
  const port = Number(text);
  if (!Number.isInteger(port) || port < 1 || port > 65535) return null;
  return port;
}

function validateServerUrl(raw) {
  if (typeof raw !== 'string') {
    throw new ConfigValidationError('serverUrl 必须是字符串');
  }
  const text = raw.trim();
  if (!text) {
    throw new ConfigValidationError('serverUrl 不能为空');
  }
  if (text.includes('<') || text.includes('>')) {
    throw new ConfigValidationError('serverUrl 仍是占位符，请填写形如 http://<服务器IP>:8765 的真实地址');
  }
  const hostInfo = parseRawAuthority(text);
  if (!hostInfo) {
    throw new ConfigValidationError(
      'serverUrl 必须形如 http://<规范 IPv4 或 IPv6 字面量>:<端口>，禁止域名、凭据、路径、查询参数、十进制/十六进制/八进制/简写 IPv4 与未指定/广播/组播/保留地址',
    );
  }
  const host = hostInfo.host;
  const port = parseStrictPort(hostInfo);
  if (port === null) {
    throw new ConfigValidationError('serverUrl 端口必须是 1..65535 的规范十进制整数（禁止前导零）');
  }
  let url;
  try {
    url = new URL(text);
  } catch {
    throw new ConfigValidationError('serverUrl 不是合法的 URL');
  }
  if (url.protocol !== 'http:') {
    throw new ConfigValidationError('仅允许 http:// 协议（禁止 https 或其它协议）');
  }
  if (url.username || url.password) {
    throw new ConfigValidationError('serverUrl 不允许包含用户名或密码');
  }
  if (url.search || text.includes('?')) {
    throw new ConfigValidationError('serverUrl 不允许包含查询参数');
  }
  if (url.hash || text.includes('#')) {
    throw new ConfigValidationError('serverUrl 不允许包含片段（#）');
  }
  if (url.pathname !== '/' && url.pathname !== '') {
    throw new ConfigValidationError('serverUrl 只允许根路径，不允许附加路径');
  }
  const normalizedHost = unwrapHostname(url.hostname);
  if (normalizedHost !== host) {
    throw new ConfigValidationError('serverUrl 主机在 URL 归一化后发生漂移，请填写规范 IP 字面量');
  }
  const formattedHost = formatHostForUrl(host);
  const expectedOrigin = port === 80 ? `http://${formattedHost}` : `http://${formattedHost}:${port}`;
  if (url.origin !== expectedOrigin) {
    throw new ConfigValidationError('serverUrl 在 URL 归一化后与规范目标不一致，请填写规范 IP 字面量');
  }
  const proxyBypassRule = hostInfo.hostIsIPv6 ? `[${host}]:${port}` : `${host}:${port}`;
  return { origin: expectedOrigin, host, port, proxyBypassRule };
}

/** 显式测试模式：仅未打包开发运行且显式设置 AGENT_BRIDGE_CLIENT_TEST_MODE=1 时启用。 */
function isTestMode(options = {}) {
  const env = options.env || process.env;
  const isPackaged = options.isPackaged === true;
  return !isPackaged && String(env.AGENT_BRIDGE_CLIENT_TEST_MODE || '') === '1';
}

function resolveConfigPath(options = {}) {
  const env = options.env || process.env;
  const isPackaged = options.isPackaged === true;
  const moduleDir = options.moduleDir || __dirname;
  const execPath = options.execPath || process.execPath;
  const testMode = options.testMode === true || isTestMode({ env, isPackaged });
  // 生产（已打包）与普通启动忽略环境变量覆盖，只读固定配置路径，避免任意本地文件注入。
  if (testMode && !isPackaged) {
    const override = env.AGENT_BRIDGE_CLIENT_CONFIG;
    if (override && String(override).trim()) {
      return path.resolve(String(override).trim());
    }
  }
  if (isPackaged) {
    return path.join(path.dirname(execPath), CONFIG_FILENAME);
  }
  return path.join(moduleDir, '..', CONFIG_FILENAME);
}

function loadConfigFromText(text, configPath) {
  let raw;
  try {
    // Windows 记事本与 PowerShell 5.1 写 UTF-8 时常带 BOM，解析前统一剥离。
    const normalizedText = String(text ?? '').replace(/^\uFEFF/, '');
    raw = JSON.parse(normalizedText);
  } catch (exc) {
    return {
      ok: false,
      configPath,
      error: `config.json 不是合法 JSON：${exc.message}`,
      example: CONFIG_EXAMPLE,
    };
  }
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return {
      ok: false,
      configPath,
      error: 'config.json 顶层必须是对象，例如 {"serverUrl": "http://192.168.0.118:8765"}',
      example: CONFIG_EXAMPLE,
    };
  }
  try {
    const config = validateServerUrl(raw.serverUrl);
    return {
      ok: true,
      configPath,
      config,
      rawServerUrl: raw.serverUrl,
      example: CONFIG_EXAMPLE,
    };
  } catch (exc) {
    const isPlaceholder = String(raw.serverUrl || '').includes('<');
    const prefix = isPlaceholder
      ? `serverUrl 仍是占位符（${raw.serverUrl}），请填写真实服务器 IP 与端口。`
      : `serverUrl 无效：${exc.message}`;
    return {
      ok: false,
      configPath,
      error: prefix,
      example: CONFIG_EXAMPLE,
      rawServerUrl: raw.serverUrl,
    };
  }
}

function loadConfig(configPath) {
  let text;
  try {
    text = fs.readFileSync(configPath, 'utf8');
  } catch (exc) {
    if (exc && exc.code === 'ENOENT') {
      return {
        ok: false,
        configPath,
        error: '未找到配置文件，请在同目录创建 config.json。',
        example: CONFIG_EXAMPLE,
      };
    }
    return {
      ok: false,
      configPath,
      error: `读取 config.json 失败：${exc.message}`,
      example: CONFIG_EXAMPLE,
    };
  }
  return loadConfigFromText(text, configPath);
}

module.exports = {
  CONFIG_FILENAME,
  CONFIG_EXAMPLE,
  DEFAULT_PLACEHOLDER_URL,
  ConfigValidationError,
  isCanonicalIPv4,
  isUsableUnicastIPv4,
  isUsableUnicastIPv6,
  unwrapHostname,
  formatHostForUrl,
  validateServerUrl,
  isTestMode,
  resolveConfigPath,
  loadConfigFromText,
  loadConfig,
};
