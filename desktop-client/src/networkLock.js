'use strict';

/**
 * 隔离网络锁：UA 注入、URL 白名单、403 死胡同阻断代理与 Electron Session 配置。
 *
 * 四层死锁：
 *  L1 switches.js（host-resolver-rules + WebRTC policy + 后台联网关闭）
 *  L2 本机 127.0.0.1 403 阻断代理 + fixed_servers 代理 + webRequest 白名单
 *  L3 导航/重定向/弹窗/权限/下载锁（clientApp.js）
 *  L4 仅允许 config.origin 单 IP 单端口；blob/data/about:blank 按白名单放行
 */

const crypto = require('node:crypto');
const http = require('node:http');
const net = require('node:net');
const path = require('node:path');
const { fileURLToPath } = require('node:url');

const LEADING_USER_AGENT_TOKEN = 'AgentBridgeClient/1.0';
const ISOLATED_CLIENT_UA_TOKEN = LEADING_USER_AGENT_TOKEN;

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

function isSameHttpOrigin(url, config) {
  if (!config || url.protocol !== 'http:') return false;
  if (url.username || url.password) return false;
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
    return isSameHttpOrigin(inner, config);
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
  if (protocol === 'http:') return isSameHttpOrigin(url, config);
  if (protocol === 'ws:') {
    return (
      !url.username &&
      !url.password &&
      unwrapHostname(url.hostname) === config.host &&
      effectivePort(url) === config.port
    );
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
  try {
    const target = path.resolve(fileURLToPath(url));
    const root = path.resolve(shellDir);
    if (target === root) return false;
    return target.startsWith(root + path.sep);
  } catch {
    return false;
  }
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

function parseProxyTarget(reqUrl, headers = {}) {
  const raw = String(reqUrl || '');
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(raw)) {
    try {
      const url = new URL(raw);
      const host = unwrapHostname(url.hostname);
      if (host) return formatHostPort(host, effectivePort(url));
    } catch {
      /* fall through */
    }
  }
  const hostHeader = String(headers.host || '').trim();
  if (hostHeader) return redactSensitiveText(hostHeader);
  return redactSensitiveText(raw).slice(0, 160) || '(unknown-target)';
}

function parseConnectTarget(reqUrl) {
  const raw = String(reqUrl || '').trim();
  if (!raw) return '(unknown-target)';
  const bracketed = /^\[([^\]]+)\]:(\d+)$/.exec(raw);
  if (bracketed) return `[${bracketed[1]}]:${bracketed[2]}`;
  const lastColon = raw.lastIndexOf(':');
  if (lastColon > 0 && /^\d+$/.test(raw.slice(lastColon + 1))) {
    const host = unwrapHostname(raw.slice(0, lastColon));
    return formatHostPort(host, Number(raw.slice(lastColon + 1)));
  }
  return redactSensitiveText(raw);
}

function proxySettingsFor(config, blockerPort) {
  const bypassRules = ['<-loopback>'];
  if (config && config.proxyBypassRule) bypassRules.push(config.proxyBypassRule);
  return {
    mode: 'fixed_servers',
    proxyRules: `http://127.0.0.1:${blockerPort}`,
    proxyBypassRules: bypassRules.join(';'),
  };
}

/**
 * 启动 127.0.0.1 随机端口的 403 死胡同代理：不发任何出站 socket 或 DNS 查询。
 */
async function startBlockerProxy(options = {}) {
  const onBlock = typeof options.onBlock === 'function' ? options.onBlock : () => {};
  const record = (entry) => {
    try {
      onBlock(entry);
    } catch {
      /* 拦截日志失败不影响拒绝响应 */
    }
  };
  const server = http.createServer((req, res) => {
    const target = parseProxyTarget(req.url, req.headers);
    record({
      layer: 'proxy',
      method: String(req.method || 'GET'),
      url: redactUrlForLog(req.url),
      target,
    });
    const body = Buffer.from(
      '403 Forbidden: 此请求已被 Agent Bridge 隔离客户端拦截（禁止访问允许目标以外的任何网络地址）。\n',
      'utf8',
    );
    res.writeHead(403, {
      'Content-Type': 'text/plain; charset=utf-8',
      'Content-Length': body.length,
      Connection: 'close',
      'Cache-Control': 'no-store',
    });
    res.end(body);
  });
  server.on('connect', (req, socket) => {
    const target = parseConnectTarget(req.url);
    record({
      layer: 'proxy',
      method: 'CONNECT',
      url: redactUrlForLog(req.url),
      target,
    });
    socket.write(
      'HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: 0\r\nConnection: close\r\n\r\n',
    );
    socket.end();
    socket.destroy();
  });
  server.on('upgrade', (req, socket) => {
    const target = parseProxyTarget(req.url, req.headers);
    record({
      layer: 'proxy',
      method: 'UPGRADE',
      url: redactUrlForLog(req.url),
      target,
    });
    socket.write(
      'HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: 0\r\nConnection: close\r\n\r\n',
    );
    socket.end();
    socket.destroy();
  });
  server.on('clientError', (_err, socket) => {
    if (socket.writable) {
      socket.end('HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n');
    }
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      server.removeListener('error', reject);
      resolve();
    });
  });
  const address = server.address();
  const port = typeof address === 'object' && address ? address.port : 0;
  return {
    server,
    port,
    url: `http://127.0.0.1:${port}`,
    close: () =>
      new Promise((resolve) => {
        try {
          server.close(() => resolve());
        } catch {
          resolve();
        }
      }),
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

async function configureProxyLock(session, config, blockerPort) {
  await session.setProxy(proxySettingsFor(config, blockerPort));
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
 * 为 Session 安装 L2 网络锁（代理 + webRequest 白名单 + UA 头覆盖）。
 * config 为空时按“全部拒绝”处理（配置缺失时的默认拒网）。
 */
async function configureSessionNetworkLock(options) {
  const {
    session,
    config,
    blockerPort,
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
  await configureProxyLock(session, config, blockerPort);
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
  const { session, blockerPort, userAgent, onBlock = () => {} } = options;
  await configureProxyLock(session, null, blockerPort);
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
  buildUserAgent,
  unwrapHostname,
  formatHostPort,
  effectivePort,
  isUrlAllowed,
  isShellLocalUrlAllowed,
  describeTarget,
  redactSensitiveText,
  redactUrlForLog,
  sanitizeUrlForDisplay,
  parseProxyTarget,
  parseConnectTarget,
  proxySettingsFor,
  startBlockerProxy,
  setUserAgentHeader,
  configureProxyLock,
  configureUserAgent,
  configureSessionNetworkLock,
  configureDenyAllNetworkLock,
  sha256Hex,
};
