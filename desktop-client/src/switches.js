'use strict';

/**
 * L1 内核参数（must run before app.whenReady()）。
 *
 * 经核对 Electron 45.8.2（Chromium 156）Windows 发行 exe 二进制，仅保留以下实际
 * 嵌入可执行文件并生效的开关；其它 Electron/Chromium 版本不存在或未编译的 Chrome
 * 专属开关（disable-background-networking、disable-component-update、force-webrtc-ip-handling-policy、
 * dns-over-https-mode、dns-prefetch-disable、disable-preconnect 等）一律移除，不再依赖它们：
 *   - host-resolver-rules：Chromium HostResolver 在所有系统 DNS/DoH 之前直接判死非目标主机；
 *   - disable-quic：同时关闭 QUIC 以减少旁路；
 *   - unsafely-treat-insecure-origin-as-secure：工作台纯 HTTP 来源保持安全上下文。
 *
 * 其余防护改由可运行时校验的 Electron 原生策略承担，且任一校验失败即 fail-closed：
 *   - session.setProxy 固定代理 + resolveProxy 自检（非目标永远不建立连接）；
 *   - webRequest.onBeforeRequest 白名单；
 *   - webContents.setWebRTCIPHandlingPolicy + CDP 注入脚本封堵 WebRTC；
 *   - host-resolver-rules 运行时自检（localhost 解析必须返回 ERR_NAME_NOT_RESOLVED）。
 */

const net = require('node:net');

const HOST_RESOLVER_RULE_PREFIX = 'MAP * ~NOTFOUND';

// 允许目标 IP 必须显式 EXCLUDE：Chromium 的 MAP * 会匹配 IP 字面量并返回
// ERR_NAME_NOT_RESOLVED（真实 Electron E2E 实测），EXCLUDE 不产生任何 DNS 查询。
function hostResolverRulesFor(config) {
  const host = config && config.host ? String(config.host).trim() : '';
  if (!host) return HOST_RESOLVER_RULE_PREFIX;
  if (net.isIP(host) === 6) {
    return `${HOST_RESOLVER_RULE_PREFIX}, EXCLUDE ${host}, EXCLUDE [${host}]`;
  }
  return `${HOST_RESOLVER_RULE_PREFIX}, EXCLUDE ${host}`;
}

// Windows Electron 45.8.2 exe 中可检出的开关字符串常量（打包脚本会再次核对）。
const VERIFIED_BOOLEAN_SWITCHES = ['disable-quic'];
const VERIFIED_STRING_SWITCHES = ['host-resolver-rules'];

function buildSwitches(config) {
  const switches = [
    ['host-resolver-rules', hostResolverRulesFor(config)],
    ...VERIFIED_BOOLEAN_SWITCHES.map((name) => [name, null]),
  ];
  if (config && config.origin) {
    switches.push(['unsafely-treat-insecure-origin-as-secure', config.origin]);
  }
  return switches;
}

function applySwitches(app, config) {
  for (const [name, value] of buildSwitches(config)) {
    if (value === null) app.commandLine.appendSwitch(name);
    else app.commandLine.appendSwitch(name, value);
  }
}

/** 运行时确认关键开关已写入当前进程；不满足即抛错，由入口 fail-closed 退出。 */
function verifyRuntimeSwitches(app, config) {
  const expectedRules = hostResolverRulesFor(config);
  const rules = app.commandLine.getSwitchValue('host-resolver-rules');
  if (rules !== expectedRules) {
    throw new Error(`host-resolver-rules 未生效（期望 ${expectedRules}，实际 ${rules || '(空)'}）`);
  }
  for (const name of VERIFIED_STRING_SWITCHES) {
    if (!app.commandLine.getSwitchValue(name)) {
      throw new Error(`必要启动开关未生效：${name}`);
    }
  }
  for (const name of VERIFIED_BOOLEAN_SWITCHES) {
    if (!app.commandLine.hasSwitch(name)) {
      throw new Error(`必要启动开关未生效：${name}`);
    }
  }
}

module.exports = {
  HOST_RESOLVER_RULE_PREFIX,
  HOST_RESOLVER_RULES: HOST_RESOLVER_RULE_PREFIX,
  hostResolverRulesFor,
  VERIFIED_BOOLEAN_SWITCHES,
  VERIFIED_STRING_SWITCHES,
  buildSwitches,
  applySwitches,
  verifyRuntimeSwitches,
};
