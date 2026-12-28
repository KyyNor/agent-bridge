'use strict';

/**
 * Windows 绿色便携包配置解析：读取 server.toml 并生成 config.json。
 */

const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');

const { DEFAULT_PLACEHOLDER_URL, unwrapHostname, validateServerUrl } = require('../src/config');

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
      serverUrl: DEFAULT_PLACEHOLDER_URL,
      placeholder: true,
      host,
      port,
      mode,
      reason: 'server.toml 配置了 mode = "https"，但隔离客户端仅支持纯 HTTP 单点目标，已回落占位符，请确认接入地址后手动配置 config.json',
    };
  }
  if (isWildcardHost(host) || net.isIP(host) === 0) {
    return {
      serverUrl: DEFAULT_PLACEHOLDER_URL,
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
      serverUrl: DEFAULT_PLACEHOLDER_URL,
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
      serverUrl: DEFAULT_PLACEHOLDER_URL,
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

function writePortableConfig(targetDir, serverUrl) {
  fs.writeFileSync(path.join(targetDir, 'config.json'), formatConfigJson(serverUrl), 'utf8');
}

module.exports = { parseServerToml, serverUrlFromToml, writePortableConfig };
