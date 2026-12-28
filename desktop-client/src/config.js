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
  if (a === 100 && b >= 64 && b <= 127) return false; // 100.64.0.0/10 共享地址空间（非全局单播）
  if (a === 169 && b === 254) return false; // 169.254.0.0/16 链路本地保留段
  if (a === 192 && b === 0 && c === 0) return false; // 192.0.0.0/24 IETF 协议保留
  if (a === 192 && b === 0 && c === 2) return false; // 192.0.2.0/24 TEST-NET-1
  if (a === 192 && b === 88 && c === 99) return false; // 192.88.99.0/24 已弃用 6to4 中继保留
  if (a === 198 && (b === 18 || b === 19)) return false; // 198.18.0.0/15 基准测试保留
  if (a === 198 && b === 51 && c === 100) return false; // 198.51.100.0/24 TEST-NET-2
  if (a === 203 && b === 0 && c === 113) return false; // 203.0.113.0/24 TEST-NET-3
  return true;
}

function parseIPv6ToBytes(host) {
  if (typeof host !== 'string' || !host) return null;
  if (host.includes('%') || host.includes('.')) return null;
  const halves = host.split('::');
  if (halves.length > 2) return null;
  const parseGroups = (text) => (text ? text.split(':') : []);
  const left = parseGroups(halves[0]);
  const right = halves.length === 2 ? parseGroups(halves[1]) : [];
  const all = [...left, ...right];
  if (all.some((group) => !/^[0-9a-f]{1,4}$/.test(group))) return null;
  let groups;
  if (halves.length === 1) {
    if (left.length !== 8) return null;
    groups = left;
  } else {
    if (left.length + right.length >= 8) return null;
    const zeros = new Array(8 - left.length - right.length).fill('0');
    groups = [...left, ...zeros, ...right];
  }
  const bytes = new Uint8Array(16);
  for (let i = 0; i < 8; i += 1) {
    const value = parseInt(groups[i], 16);
    bytes[i * 2] = value >> 8;
    bytes[i * 2 + 1] = value & 0xff;
  }
  return bytes;
}

/**
 * 严格按 CIDR 校验 IPv6：仅允许回环 ::1、ULA fc00::/7 与 2000::/3 全局单播，
 * 并排除其中保留/文档/专用段（2001::/23、2001:db8::/32、2002::/16、3fff::/20）。
 * 100::/64（丢弃专用）、::/128、::/96、IPv4 映射/兼容、组播、链路本地、站点本地等一律拒绝。
 */
function isUsableUnicastIPv6(host) {
  if (typeof host !== 'string' || !host) return false;
  if (host.includes('%')) return false;
  if (net.isIP(host) !== 6) return false;
  if (host !== host.toLowerCase()) return false;
  const bytes = parseIPv6ToBytes(host);
  if (!bytes) return false;
  if (host === '::1') return true;
  if (host === '::') return false;
  if ((bytes[0] & 0xfe) === 0xfc) return true; // ULA fc00::/7
  if ((bytes[0] & 0xe0) !== 0x20) return false; // 仅 2000::/3 为全球单播，其余保留/特殊
  // 2001::/23 IETF 协议分配（Teredo、基准测试、ORCHID 等）
  if (bytes[0] === 0x20 && bytes[1] === 0x01 && (bytes[2] & 0xfe) === 0) return false;
  // 2001:db8::/32 文档保留
  if (bytes[0] === 0x20 && bytes[1] === 0x01 && bytes[2] === 0x0d && bytes[3] === 0xb8) return false;
  // 2002::/16 6to4（已弃用过渡机制）
  if (bytes[0] === 0x20 && bytes[1] === 0x02) return false;
  // 3fff::/20 文档保留
  if (bytes[0] === 0x3f && bytes[1] === 0xff && (bytes[2] & 0xf0) === 0) return false;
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

function loadClientConfig({ isPackaged, appDir, userDataDir }) {
  const bundledPath = path.join(appDir, CONFIG_FILENAME);
  if (!isPackaged) return loadConfig(bundledPath);
  return loadConfig(path.join(userDataDir, CONFIG_FILENAME), bundledPath);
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

function loadConfig(configPath, fallbackPath) {
  let text;
  try {
    text = fs.readFileSync(configPath, 'utf8');
  } catch (exc) {
    if (exc && exc.code === 'ENOENT') {
      if (fallbackPath) {
        const bundled = loadConfig(fallbackPath);
        // 配置指引显示持久路径，用户创建覆盖文件后重启即可生效。
        return { ...bundled, configPath };
      }
      return {
        ok: false,
        configPath,
        error: '未找到配置文件，请按下方路径创建 config.json。',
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
  parseIPv6ToBytes,
  unwrapHostname,
  formatHostForUrl,
  validateServerUrl,
  loadClientConfig,
  loadConfigFromText,
  loadConfig,
};
