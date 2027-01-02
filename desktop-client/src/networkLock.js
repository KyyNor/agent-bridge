'use strict';

/**
 * 隔离网络锁：UA 注入、URL 白名单、死胡同固定代理与 Electron Session 配置。
 *
 * 四层死锁：
 *  L1 switches.js（已验证的 host-resolver-rules / disable-quic）+ DNS 运行时自检
 *  L2 固定死胡同代理 http://0.0.0.0:0（端口 0 不可连接，不依赖本机监听或随机端口）
 *     + 精确目标 host:port 旁路规则 + resolveProxy 自检 + webRequest 白名单
 *  L3 主帧/子帧/重定向/弹窗/权限/下载链锁 + WebRTC 原生策略/CDP 封堵
 *  L4 仅允许 config.origin 单 IP 单端口；blob/data/about:blank 按白名单放行
 *
 * 所有非精确目标 host:port 的 URL 请求在连接前由 webRequest 取消；任何绕过
 * webRequest 的连接尝试都会经固定代理连接到不可用的 0.0.0.0:0 而失败（fail-closed）。
 */

const crypto = require('node:crypto');
const net = require('node:net');
const path = require('node:path');
const { fileURLToPath } = require('node:url');

const LEADING_USER_AGENT_TOKEN = 'AgentBridgeClient/1.0';
const ISOLATED_CLIENT_UA_TOKEN = LEADING_USER_AGENT_TOKEN;

// 非目标的请求被固定代理指向 0.0.0.0:0：端口 0 不可监听也不可连接，
// 因此无需假定某个本机端口空闲，也不启动任何本地监听端口。
const DEAD_PROXY_HOST = '0.0.0.0';
const DEAD_PROXY_PORT = 0;
const DEAD_PROXY_URL = `http://${DEAD_PROXY_HOST}:${DEAD_PROXY_PORT}`;

class NetworkLockError extends Error {
  constructor(message) {
    super(message);
    this.name = 'NetworkLockError';
  }
}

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
  return String(value || '')
    .replace(/(ticket=)[^&\s'"<>]+/gi, '$1***')
    .replace(/(kettu\.sh\/pair#)[^\s'"<>]*/gi, '$1***')
    .replace(/(\/pair#)[^\s'"<>]*/gi, '$1***');
}

function redactUrlForLog(rawUrl) {
  const text = redactSensitiveText(rawUrl);
  return text.length > 300 ? `${text.slice(0, 300)}…` : text;
}

/** 取 URL 字符串对应的安全展示地址（不暴露 ticket 明文）。 */
function sanitizeUrlForDisplay(rawUrl) {
  try {
    const text = String(rawUrl || '');
    if (/\/pair#|kettu\.sh\/pair#/.test(text)) return redactUrlForLog(text);
    const url = new URL(text);
    if (url.searchParams.has('ticket')) url.searchParams.set('ticket', '***');
    return url.toString();
  } catch {
    return redactUrlForLog(rawUrl);
  }
}

function exactBypassRule(config) {
  if (!config) return '';
  const host = String(config.host || '').trim();
  const port = Number(config.port);
  if (!host || !Number.isInteger(port) || port < 1 || port > 65535) {
    throw new NetworkLockError('无法构造精确代理旁路规则：目标主机或端口非法');
  }
  return formatHostPort(host, port);
}

function proxySettingsFor(config) {
  const bypassRules = ['<-loopback>'];
  const exactRule = exactBypassRule(config);
  if (exactRule) bypassRules.push(exactRule);
  return {
    mode: 'fixed_servers',
    proxyRules: DEAD_PROXY_URL,
    proxyBypassRules: bypassRules.join(';'),
  };
}

function proxyListFor(raw) {
  return String(raw || '')
    .split(';')
    .map((item) => item.trim())
    .filter(Boolean);
}

function isDirectProxyList(list) {
  return list.includes('DIRECT') && !list.some((item) => item.startsWith('PROXY '));
}

function isDeadProxyList(list) {
  return (
    list.includes(`PROXY ${DEAD_PROXY_HOST}:${DEAD_PROXY_PORT}`) &&
    !list.includes('DIRECT')
  );
}

/** 连接前强制白名单自检：精确目标必须 DIRECT，任何其它 IP/端口/域名必须走死胡同代理。 */
async function verifyProxyLock(session, config) {
  if (!session || typeof session.resolveProxy !== 'function') {
    throw new NetworkLockError('当前 Session 不支持 resolveProxy，无法验证代理锁定');
  }
  const deadTarget = `PROXY ${DEAD_PROXY_HOST}:${DEAD_PROXY_PORT}`;
  if (config) {
    const exactHostPort = formatHostPort(config.host, config.port);
    const otherPort = config.port === 1 ? 2 : 1;
    const otherHostPort = formatHostPort(config.host, otherPort);
    const checks = [
      { url: `${config.origin}/`, expect: 'direct' },
      { url: `ws://${exactHostPort}/`, expect: 'direct' },
      { url: `http://${otherHostPort}/`, expect: 'dead' },
      { url: `ws://${otherHostPort}/`, expect: 'dead' },
      { url: 'http://blocked-host.invalid/', expect: 'dead' },
      { url: 'https://blocked-host.invalid/', expect: 'dead' },
    ];
    for (const check of checks) {
      const list = proxyListFor(await session.resolveProxy(check.url));
      const ok =
        check.expect === 'direct' ? isDirectProxyList(list) : isDeadProxyList(list);
      if (!ok) {
        throw new NetworkLockError(
          `代理白名单自检失败（${check.url} => ${list.join(';') || '(空)'}，期望 ${check.expect === 'direct' ? 'DIRECT' : deadTarget}）`,
        );
      }
    }
    return;
  }
  for (const url of ['http://127.0.0.1/', 'http://localhost/', 'http://blocked-host.invalid/', 'https://blocked-host.invalid/']) {
    const list = proxyListFor(await session.resolveProxy(url));
    if (!isDeadProxyList(list)) {
      throw new NetworkLockError(
        `全拒网代理自检失败（${url} => ${list.join(';') || '(空)'}，期望 ${deadTarget}）`,
      );
    }
  }
}

/** 运行时 DNS 零解析自检：localhost 必须被 host-resolver-rules 判死且不触发系统解析。 */
async function verifyDnsLock(electronSessionModule, config) {
  if (!electronSessionModule || typeof electronSessionModule.fromPartition !== 'function') {
    throw new NetworkLockError('缺少 Electron Session 模块，无法验证 DNS 锁');
  }
  const probe = electronSessionModule.fromPartition(`agent-bridge-dns-probe-${process.pid}`);
  try {
    await probe.setProxy({ mode: 'direct' });
  } catch {
    /* 自检不依赖代理设置；即使设置失败也继续验证解析 */
  }
  let errorMessage = '';
  try {
    await probe.fetch('http://localhost:65535/', { bypassCustomProtocolHandlers: true });
  } catch (error) {
    errorMessage = String((error && error.message) || error);
  }
  if (!errorMessage.includes('ERR_NAME_NOT_RESOLVED')) {
    throw new NetworkLockError(
      `DNS 零解析自检失败：localhost 未被 host-resolver-rules 判死（${errorMessage || '意外解析成功'}）`,
    );
  }
  return true;
}

// Kettu 分区路由头：仅由专用分区注入，默认分区/壳层一律剥离，绝不外发。
const { WORKSPACE_ROUTE_HEADER, sendKettuHeaders } = require('./kettuPartitions');

function setUserAgentHeader(headers, userAgent, extraHeaders = null) {
  const next = {};
  for (const [name, value] of Object.entries(headers || {})) {
    const lower = String(name).toLowerCase();
    if (lower === 'user-agent' || lower === WORKSPACE_ROUTE_HEADER.toLowerCase()) continue;
    next[name] = value;
  }
  if (userAgent) next['User-Agent'] = userAgent;
  if (extraHeaders && typeof extraHeaders === 'object') {
    for (const [name, value] of Object.entries(extraHeaders)) {
      if (value === undefined || value === null) continue;
      const lower = String(name).toLowerCase();
      if (lower === 'user-agent') continue;
      for (const existing of Object.keys(next)) {
        if (existing.toLowerCase() === lower) delete next[existing];
      }
      next[name] = String(value);
    }
  }
  return next;
}

async function configureProxyLock(session, config) {
  const settings = proxySettingsFor(config);
  await session.setProxy(settings);
  await verifyProxyLock(session, config);
}

function configureUserAgent(session, userAgent, extraHeaders = null, config = null) {
  if (userAgent) session.setUserAgent(userAgent);
  session.webRequest.onBeforeSendHeaders({ urls: ['<all_urls>'] }, (details, callback) => {
    const requestHeaders = setUserAgentHeader(details.requestHeaders, userAgent || '', extraHeaders);
    if (config && /^kettu:(personal|shared)$/.test(extraHeaders?.[WORKSPACE_ROUTE_HEADER])) {
      return sendKettuHeaders(session, config, details, requestHeaders, callback);
    }
    callback({ requestHeaders });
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
    requestHeaders = null,
  } = options;
  const record = (entry) => {
    try {
      onBlock(entry);
    } catch {
      /* ignore */
    }
  };
  if (session.extensions && typeof session.extensions.getAllExtensions === 'function') {
    const loadedExtensions = session.extensions.getAllExtensions();
    if (loadedExtensions.length > 0) {
      throw new NetworkLockError(`检测到未授权扩展，拒绝启动网络会话：${loadedExtensions.length} 个`);
    }
  }
  if (typeof session.setSpellCheckerEnabled === 'function') {
    session.setSpellCheckerEnabled(false);
  }
  await configureProxyLock(session, config);
  if (userAgent || requestHeaders) configureUserAgent(session, userAgent, requestHeaders, config);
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
  if (typeof session.setSpellCheckerEnabled === 'function') {
    session.setSpellCheckerEnabled(false);
  }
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
  WORKSPACE_ROUTE_HEADER,
  DEAD_PROXY_HOST,
  DEAD_PROXY_PORT,
  DEAD_PROXY_URL,
  NetworkLockError,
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
  verifyProxyLock,
  verifyDnsLock,
  setUserAgentHeader,
  configureProxyLock,
  configureUserAgent,
  configureSessionNetworkLock,
  configureDenyAllNetworkLock,
  sha256Hex,
};
