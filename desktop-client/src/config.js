'use strict';

/**
 * 隔离客户端配置读取与严格目标校验。
 *
 * 只允许单个 http://<IP 字面量>:<端口> 目标；任何域名（含 localhost）、https、
 * 凭据、查询串与非根路径一律拒绝，从源头避免 DNS 解析与多目标越界。
 */

const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');

const CONFIG_FILENAME = 'config.json';
const DEFAULT_PLACEHOLDER_URL = 'http://<SERVER_IP>:8765';
const CONFIG_EXAMPLE = JSON.stringify({ serverUrl: 'http://192.168.0.118:8765' }, null, 2);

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
  const host = unwrapHostname(url.hostname);
  const ipType = net.isIP(host);
  if (ipType === 0) {
    throw new ConfigValidationError(
      'serverUrl 主机必须是裸 IPv4 或 IPv6 地址，禁止一切域名（包括 localhost、*.local、公网域名）',
    );
  }
  const port = url.port ? Number(url.port) : 80;
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new ConfigValidationError('serverUrl 端口必须在 1..65535 范围内');
  }
  const origin = url.origin;
  const proxyBypassRule = ipType === 6 ? `[${host}]:${port}` : `${host}:${port}`;
  return { origin, host, port, proxyBypassRule };
}

function resolveConfigPath(options = {}) {
  const env = options.env || process.env;
  const isPackaged = options.isPackaged === true;
  const moduleDir = options.moduleDir || __dirname;
  const execPath = options.execPath || process.execPath;
  const override = env.AGENT_BRIDGE_CLIENT_CONFIG;
  if (override && String(override).trim()) {
    return path.resolve(String(override).trim());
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
  unwrapHostname,
  formatHostForUrl,
  validateServerUrl,
  resolveConfigPath,
  loadConfigFromText,
  loadConfig,
};
