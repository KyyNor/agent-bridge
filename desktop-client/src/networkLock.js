'use strict';

/**
 * 隔离网络锁：UA 注入、URL 白名单、死胡同固定代理与 Electron Session 配置。
 *
 * 四层死锁：
 *  L1 switches.js（host-resolver-rules + WebRTC policy + 后台联网/预取/DoH 关闭）
 *  L2 无本地监听的死胡同固定代理（127.0.0.1:1，连接必拒绝）+ webRequest 白名单
 *  L3 主帧/子帧/重定向/弹窗/权限/下载链锁（clientApp.js / tabManager.js）
 *  L4 仅允许 config.origin 单 IP 单端口；blob/data/about:blank 按白名单放行
 *
 * 死胡同代理不启动任何本地监听端口：任何绕过 webRequest 的请求都会在连接一个不存在
 * 的本机端口时立即失败（fail-closed），不会产生出站 socket 或 DNS 查询。
 */

const crypto = require('node:crypto');
const net = require('node:net');
const path = require('node:path');
const { fileURLToPath } = require('node:url');

const LEADING_USER_AGENT_TOKEN = 'AgentBridgeClient/1.0';
const ISOLATED_CLIENT_UA_TOKEN = LEADING_USER_AGENT_TOKEN;

// 非目标的 HTTP/WS 请求被固定代理灰度到本机 1 号端口；本应用不监听该端口，
// 连接会立即被拒绝（fail-closed），因此不存在额外本地监听端口。
const DEAD_PROXY_HOST = '127.0.0.1';
const DEAD_PROXY_PORT = 1;
const DEAD_PROXY_URL = `http://${DEAD_PROXY_HOST}:${DEAD_PROXY_PORT}`;

function buildUserAgent(defaultUserAgent) {
  const base = String(defaultUserAgent || '').trim();
  if (!base) throw new Error('缺少 Chromium 默认 User-Agent');
  let cleaned = base
    .replace(/\s+Electron\/[^\s]+/gi, '')
    .replace(/\s+AgentBridgeClient\/[^\s]+/gi, '')
    .trim();
  if (!/\bChrome\//.test(cleaned)) {
    throw new Error('默认 User-Agent 缺少 Chrome/ 内核标识');
  }
  return `${cleaned} ${ISOLATED_CLIENT_UA_TOKEN}`;
}

function unwrapHostname(hostname) {
  const value = String(hostname || '');
  if (value.startsWith('[') && value.endsWith(']')) return value.slice(1, -1);
  return value;
}

function formatHostPort(host, port) {
  return net.isIP(host) === 6 ? `[${host}]:${port}` : `${host}:${port}`;
}

function effectivePort(url) {
  if (url.port) return Number(url.port);
  if (url.protocol === 'http:' || url.protocol === 'ws:') return 80;
  if (url.protocol === 'https:' || url.protocol === 'wss:') return 443;
  return NaN;
}

/**
 * 提取原始 URL 文本中的 host/port 字面量（不经过 URL 归一化），用于拒绝十进制 IP、
 * 前导零端口、凭据与反斜杠等会导致解析漂移的写法。
 */
function extractRawHostPort(rawText) {
  const text = String(rawText || '').trim();
  if (!text || /[\s\\]/.test(text)) return null;
  const match = /^([a-z][a-z0-9+.-]*):\/\/([^/?#\\]*)/i.exec(text);
  if (!match) return null;
  const scheme = `${match[1].toLowerCase()}:`;
  const authority = match[2];
  if (!authority || authority.includes('@')) return null;
  if (authority.startsWith('[')) {
    const end = authority.indexOf(']');
    if (end < 0) return null;
    const host = authority.slice(1, end);
    const rest = authority.slice(end + 1);
    let portText = '';
    if (rest) {
      if (!rest.startsWith(':')) return null;
      portText = rest.slice(1);
      if (!portText || !/^\d{1,5}$/.test(portText) || (portText.length > 1 && portText.startsWith('0'))) {
        return null;
      }
    }
    return { scheme, host, portText };
  }
  const colon = authority.lastIndexOf(':');
  if (colon >= 0) {
    const host = authority.slice(0, colon);
    const portText = authority.slice(colon + 1);
    if (!host || host.includes(':')) return null;
    if (!portText || !/^\d{1,5}$/.test(portText) || (portText.length > 1 && portText.startsWith('0'))) {
      return null;
    }
    return { scheme, host, portText };
  }
  return { scheme, host: authority, portText: '' };
}

function rawTargetMatchesConfig(raw, config, allowedSchemes) {
  if (!raw || !allowedSchemes.includes(raw.scheme)) return false;
  if (raw.host !== config.host) return false;
  if (raw.portText) {
    if (Number(raw.portText) !== config.port) return false;
  } else if (config.port !== 80) {
    return false;
  }
  return true;
}

function isSameHttpOrigin(url, rawText, config) {
  if (!config || url.protocol !== 'http:') return false;
  if (url.username || url.password) return false;
  const raw = extractRawHostPort(rawText);
  if (!rawTargetMatchesConfig(raw, config, ['http:'])) return false;
  return (
    url.origin === config.origin &&
    unwrapHostname(url.hostname) === config.host &&
    effectivePort(url) === config.port
  );
}

function isAllowedBlobUrl(rawUrl, config) {
  if (!config) return false;
  if (!rawUrl.startsWith('blob:')) return false;
  const innerText = rawUrl.slice('blob:'.length);
  try {
    const inner = new URL(innerText);
    return isSameHttpOrigin(inner, innerText, config);
  } catch {
    return false;
  }
}

function isUrlAllowed(rawUrl, config) {
  if (!config) return false;
  const text = String(rawUrl || '').trim();
  if (!text) return false;
  if (text === 'about:blank') return true;
  let url;
  try {
    url = new URL(text);
  } catch {
    return false;
  }
  const protocol = url.protocol.toLowerCase();
  if (protocol === 'data:') return true;
  if (protocol === 'http:') return isSameHttpOrigin(url, text, config);
  if (protocol === 'ws:') {
    if (url.username || url.password) return false;
    const raw = extractRawHostPort(text);
    if (!rawTargetMatchesConfig(raw, config, ['ws:'])) return false;
    return unwrapHostname(url.hostname) === config.host && effectivePort(url) === config.port;
  }
  if (protocol === 'blob:') return isAllowedBlobUrl(text, config);
  return false;
}

function isShellLocalUrlAllowed(rawUrl, shellDir) {
  const text = String(rawUrl || '').trim();
  if (!text) return false;
  if (text === 'about:blank') return true;
  let url;
  try {
    url = new URL(text);
  } catch {
    return false;
  }
  if (url.protocol === 'data:') return true;
  if (url.protocol !== 'file:') return false;
  if (url.hostname && url.hostname !== 'localhost') return false;
  try {
    const target = path.resolve(fileURLToPath(url));
    const root = path.resolve(shellDir);
    if (target === root) return false;
    return target.startsWith(root + path.sep);
  } catch {
    return false;
  }
}

/** 校验下载项完整 URL 链（含所有重定向与当前 URL）；任一读取失败或非白名单即 fail-closed。 */
function evaluateDownloadItem(item, config) {
  const result = { ok: false, urls: [], current: '' };
  if (!config || !item) return result;
  let current;
  let chain;
  try {
    if (typeof item.getURL !== 'function' || typeof item.getURLChain !== 'function') return result;
    current = item.getURL();
    chain = item.getURLChain();
  } catch {
    return result;
  }
  if (typeof current !== 'string' || !current) return result;
  if (!Array.isArray(chain) || chain.length === 0) return result;
  const urls = [];
  for (const entry of chain) {
    if (typeof entry !== 'string' || !entry) return { ok: false, urls, current };
    urls.push(entry);
  }
  result.current = current;
  result.urls = [...urls, current];
  result.ok = isUrlAllowed(current, config) && urls.every((url) => isUrlAllowed(url, config));
  return result;
}

/** Electron will-download 处理器：校验失败时阻止下载并记录拦截信息。 */
function guardDownloadEvent(event, item, config, onBlock = () => {}) {
  const result = evaluateDownloadItem(item, config);
  if (result.ok) return true;
  if (event && typeof event.preventDefault === 'function') event.preventDefault();
  const offending =
    result.urls.find((url) => !isUrlAllowed(url, config)) || result.urls[0] || result.current || '';
  try {
    onBlock({
      layer: 'download',
      url: redactUrlForLog(offending),
      target: describeTarget(offending),
    });
  } catch {
    /* 拦截日志失败不影响取消下载 */
  }
  return false;
}

function describeTarget(rawUrl) {
  const text = String(rawUrl || '').trim();
  let url;
  try {
    url = new URL(text);
  } catch {
    return redactSensitiveText(text).slice(0, 160) || '(invalid-url)';
  }
  if (['http:', 'https:', 'ws:', 'wss:'].includes(url.protocol)) {
    const host = unwrapHostname(url.hostname);
    if (host) return `${formatHostPort(host, effectivePort(url))}${url.pathname === '/' ? '' : url.pathname}`.slice(0, 160);
  }
  return redactSensitiveText(text).slice(0, 160);
}

function redactSensitiveText(value) {
  return String(value || '').replace(/(ticket=)[^&\s'"<>]+/gi, '$1***');
}

function redactUrlForLog(rawUrl) {
  const text = redactSensitiveText(rawUrl);
  return text.length > 300 ? `${text.slice(0, 300)}…` : text;
}

/** 取 URL 字符串对应的安全展示地址（不暴露 ticket 明文）。 */
function sanitizeUrlForDisplay(rawUrl) {
  try {
    const url = new URL(String(rawUrl || ''));
    if (url.searchParams.has('ticket')) url.searchParams.set('ticket', '***');
    return url.toString();
  } catch {
    return redactUrlForLog(rawUrl);
  }
}

function proxySettingsFor(config) {
  const bypassRules = ['<-loopback>'];
  if (config && config.proxyBypassRule) bypassRules.push(config.proxyBypassRule);
  return {
    mode: 'fixed_servers',
    proxyRules: DEAD_PROXY_URL,
    proxyBypassRules: bypassRules.join(';'),
  };
}

function setUserAgentHeader(headers, userAgent) {
  const next = {};
  for (const [name, value] of Object.entries(headers || {})) {
    if (String(name).toLowerCase() === 'user-agent') continue;
    next[name] = value;
  }
  next['User-Agent'] = userAgent;
  return next;
}

async function configureProxyLock(session, config) {
  await session.setProxy(proxySettingsFor(config));
}

function configureUserAgent(session, userAgent) {
  session.setUserAgent(userAgent);
  session.webRequest.onBeforeSendHeaders({ urls: ['<all_urls>'] }, (details, callback) => {
    callback({
      requestHeaders: setUserAgentHeader(details.requestHeaders, userAgent),
    });
  });
}

/**
 * 为 Session 安装 L2 网络锁（死胡同固定代理 + webRequest 白名单 + UA 头覆盖）。
 * config 为空时按“全部拒绝”处理（配置缺失时的默认拒网）。
 */
async function configureSessionNetworkLock(options) {
  const {
    session,
    config,
    userAgent,
    onBlock = () => {},
    allowedPredicate = null,
  } = options;
  const record = (entry) => {
    try {
      onBlock(entry);
    } catch {
      /* ignore */
    }
  };
  await configureProxyLock(session, config);
  if (userAgent) configureUserAgent(session, userAgent);
  const predicate = allowedPredicate || ((url) => isUrlAllowed(url, config));
  session.webRequest.onBeforeRequest({ urls: ['<all_urls>'] }, (details, callback) => {
    const rawUrl = String(details.url || '');
    let allowed = false;
    try {
      allowed = predicate(rawUrl);
    } catch {
      allowed = false;
    }
    if (!allowed) {
      record({
        layer: 'webRequest',
        method: String(details.method || 'GET'),
        url: redactUrlForLog(rawUrl),
        target: describeTarget(rawUrl),
        resourceType: details.resourceType || 'other',
      });
    }
    callback({ cancel: !allowed });
  });
}

async function configureDenyAllNetworkLock(options) {
  const { session, userAgent, onBlock = () => {} } = options;
  await configureProxyLock(session, null);
  if (userAgent) configureUserAgent(session, userAgent);
  session.webRequest.onBeforeRequest({ urls: ['<all_urls>'] }, (details, callback) => {
    const rawUrl = String(details.url || '');
    if (rawUrl === 'about:blank' || rawUrl.startsWith('data:')) {
      callback({ cancel: false });
      return;
    }
    try {
      onBlock({
        layer: 'webRequest',
        method: String(details.method || 'GET'),
        url: redactUrlForLog(rawUrl),
        target: describeTarget(rawUrl),
        resourceType: details.resourceType || 'other',
      });
    } catch {
      /* ignore */
    }
    callback({ cancel: true });
  });
}

function sha256Hex(value) {
  return crypto.createHash('sha256').update(String(value)).digest('hex');
}

module.exports = {
  ISOLATED_CLIENT_UA_TOKEN,
  LEADING_USER_AGENT_TOKEN,
  DEAD_PROXY_HOST,
  DEAD_PROXY_PORT,
  DEAD_PROXY_URL,
  buildUserAgent,
  unwrapHostname,
  formatHostPort,
  effectivePort,
  extractRawHostPort,
  isUrlAllowed,
  isShellLocalUrlAllowed,
  evaluateDownloadItem,
  guardDownloadEvent,
  describeTarget,
  redactSensitiveText,
  redactUrlForLog,
  sanitizeUrlForDisplay,
  proxySettingsFor,
  setUserAgentHeader,
  configureProxyLock,
  configureUserAgent,
  configureSessionNetworkLock,
  configureDenyAllNetworkLock,
  sha256Hex,
};
