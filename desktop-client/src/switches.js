'use strict';

/**
 * L1 内核参数：必须在 app.whenReady() 之前调用 applySwitches。
 *
 * host-resolver-rules 在 Chromium 内部直接让所有域名（除 127.0.0.1 用于本机 403
 * 阻断代理）在调用 OS DNS 之前失败，从而实现零 DNS 查询。
 */

const net = require('node:net');

const HOST_RESOLVER_RULE_PREFIX = 'MAP * ~NOTFOUND, EXCLUDE 127.0.0.1';

// 允许目标 IP 也必须显式 EXCLUDE：Chromium 的 MAP * 会匹配 IP 字面量并返回
// ERR_NAME_NOT_RESOLVED（真实 Electron E2E 实测），EXCLUDE 仍不产生任何 DNS 查询。
function hostResolverRulesFor(config) {
  const host = config && config.host ? String(config.host).trim() : '';
  if (!host || host === '127.0.0.1') return HOST_RESOLVER_RULE_PREFIX;
  if (net.isIP(host) === 6) {
    return `${HOST_RESOLVER_RULE_PREFIX}, EXCLUDE ${host}, EXCLUDE [${host}]`;
  }
  return `${HOST_RESOLVER_RULE_PREFIX}, EXCLUDE ${host}`;
}
const WEBRTC_IP_HANDLING = 'disable_non_proxied_udp';
const DISABLED_FEATURES = [
  'MediaRouter',
  'DialMediaRouteProvider',
  'AutofillServerCommunication',
  'OptimizationHints',
  'Translate',
].join(',');
const DISABLE_BOOLEAN_SWITCHES = [
  'disable-background-networking',
  'disable-component-update',
  'disable-domain-reliability',
  'disable-sync',
  'no-pings',
];

function buildSwitches(config) {
  const switches = [
    ['host-resolver-rules', hostResolverRulesFor(config)],
    ['force-webrtc-ip-handling-policy', WEBRTC_IP_HANDLING],
    ...DISABLE_BOOLEAN_SWITCHES.map((name) => [name, null]),
    ['disable-features', DISABLED_FEATURES],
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

module.exports = {
  HOST_RESOLVER_RULE_PREFIX,
  HOST_RESOLVER_RULES: HOST_RESOLVER_RULE_PREFIX,
  hostResolverRulesFor,
  WEBRTC_IP_HANDLING,
  DISABLED_FEATURES,
  DISABLE_BOOLEAN_SWITCHES,
  buildSwitches,
  applySwitches,
};
