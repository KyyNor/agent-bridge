'use strict';

/**
 * L1 内核参数：必须在 app.whenReady() 之前调用 applySwitches。
 *
 * host-resolver-rules 在 Chromium 内部把除唯一目标 IP 外的所有主机名/字面量直接判死
 * （MAP * ~NOTFOUND），不触发系统 DNS；目标 IP 通过 EXCLUDE 放行且同样不查询 DNS。
 * 其余开关关闭后台联网、组件/扩展更新、DNS 预取、预连接、QUIC、DoH、OCSP/CRL 更新、
 * mDNS 候选与 WebRTC 非代理 UDP 等所有可能绕过单端口目标的旁路。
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

const WEBRTC_IP_HANDLING = 'disable_non_proxied_udp';
const DNS_OVER_HTTPS_MODE = 'off';

// 关闭所有可能触发后台/旁路网络或 DNS 的 Chromium 特性。
const DISABLED_FEATURES = [
  // 媒体路由 / 投屏 / 自动填充上传
  'MediaRouter',
  'CastMediaRouteProvider',
  'DialMediaRouteProvider',
  'AutofillServerCommunication',
  // 翻译、优化提示、内容建议、隐私沙盒与 SafeBrowsing
  'Translate',
  'OptimizationHints',
  'InterestFeedContentSuggestions',
  'PrivacySandboxSettings4',
  'SafeBrowsing',
  'SafeBrowsingEnhancedProtection',
  // 安全 DNS / DoH / SVCB 查询：强制系统解析器并由 host-resolver-rules 拦截
  'DnsOverHttps',
  'AsyncDns',
  'UseDnsHttpsSvcb',
  'UseDnsHttpsSvcbAlpn',
  'UseDnsHttpsSvcbHttp3',
  // 预连接 / 预渲染 / 预取 / 导航预测
  'NetworkPrediction',
  'PreconnectToSearch',
  'Prerender2',
  'SpeculationRulesPrefetch',
  'LoadingPredictorUseOptimizationGuide',
  // 证书透明度/OCSP/CRL 与网络时间
  'CertificateTransparencyComponentUpdater',
  'NetworkTimeServiceQuerying',
  // WebRTC 本地候选 mDNS 解析（避免 .local 查询）
  'WebRtcHideLocalIpsWithMdns',
].join(',');

const DISABLE_BOOLEAN_SWITCHES = [
  'disable-background-networking',
  'disable-component-update',
  'disable-component-extensions-with-background-pages',
  'disable-domain-reliability',
  'disable-sync',
  'no-pings',
  'disable-client-side-phishing-detection',
  'disable-default-apps',
  'disable-extensions',
  'dns-prefetch-disable',
  'disable-preconnect',
  'disable-quic',
];

function buildSwitches(config) {
  const switches = [
    ['host-resolver-rules', hostResolverRulesFor(config)],
    ['force-webrtc-ip-handling-policy', WEBRTC_IP_HANDLING],
    ['dns-over-https-mode', DNS_OVER_HTTPS_MODE],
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
  DNS_OVER_HTTPS_MODE,
  DISABLED_FEATURES,
  DISABLE_BOOLEAN_SWITCHES,
  buildSwitches,
  applySwitches,
};
