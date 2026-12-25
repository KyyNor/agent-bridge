import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  ISOLATED_CLIENT_UA_PREFIX,
  ISOLATED_CLIENT_UA_TOKEN,
  WEB_WORKSPACE_CLIENT_REQUIRED_REASON,
  WEB_WORKSPACE_DISABLED_REASON,
  WEB_WORKSPACE_ENABLED,
  WORKSPACE_MODE_ORDER,
  currentRemoteBrowserUnavailableReason,
  currentWebWorkspaceClientRequirementReason,
  currentWebWorkspaceUnavailableReason,
  defaultWorkspaceMode,
  defaultWorkspaceModeForAvailability,
  hasAvailableWorkspaceMode,
  isIsolatedClientUserAgent,
  normalizeWorkspaceMode,
  parseWorkspaceMode,
  remoteBrowserSecurityReason,
  webWorkspaceUnavailableReason,
  workspaceAgentModeAvailability,
  workspaceNoAvailableModeReason,
  workspaceScopeForMode,
} from '../src/lib/workspaceBrowser'
const features = { hasOwn: true, clone: true, colorMix: true }
const isolatedUa = (chrome = '156') =>
  `Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${chrome}.0.0.0 Safari/537.36 AgentBridgeClient/1.0`
const normalUa = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36'

test('Chrome 90 即使有垫片也不能进入第三方 Web，111 才放行', () => {
  const outdated = '浏览器内核版本低于 Chrome 111，无法使用 Web 模式。'
  assert.equal(webWorkspaceUnavailableReason('Chrome/90.0.4430.212', features), outdated)
  assert.equal(webWorkspaceUnavailableReason('Chromium/110.0.0.0', features), outdated)
  assert.equal(webWorkspaceUnavailableReason('Chrome/111.0.0.0', features), null)
  assert.equal(webWorkspaceUnavailableReason('Chrome/154.0.0.0', { ...features, colorMix: false }), '浏览器缺少所需功能，无法使用 Web 模式。')
})

test('隔离客户端 UA 识别与 Web 工作台硬不可用判定', () => {
  assert.equal(ISOLATED_CLIENT_UA_PREFIX, 'AgentBridgeClient/')
  assert.equal(ISOLATED_CLIENT_UA_TOKEN, 'AgentBridgeClient/1.0')
  assert.equal(isIsolatedClientUserAgent(isolatedUa()), true)
  assert.equal(isIsolatedClientUserAgent(normalUa), false)
  for (const bad of ['', 'AgentBridgeClient/', 'XAgentBridgeClient/1.0', 'agentbridgeclient/1.0', 'AgentBridgeClient/1.0-beta']) {
    assert.equal(isIsolatedClientUserAgent(bad), false, bad)
  }
  assert.equal(WEB_WORKSPACE_ENABLED, true)
  // 普通浏览器可选中 Web 卡片（改为复制直达链接），不因本地内核直接判定不可用。
  assert.equal(currentWebWorkspaceUnavailableReason(normalUa, features), null)
  assert.match(currentWebWorkspaceClientRequirementReason(normalUa) || '', /隔离客户端/)
  assert.equal(currentWebWorkspaceClientRequirementReason(isolatedUa()), null)
  assert.equal(WEB_WORKSPACE_CLIENT_REQUIRED_REASON, currentWebWorkspaceClientRequirementReason(normalUa))
  // 隔离客户端内保留 Chrome 111 与特性检测。
  assert.equal(currentWebWorkspaceUnavailableReason(isolatedUa('90'), features), '浏览器内核版本低于 Chrome 111，无法使用 Web 模式。')
  assert.equal(currentWebWorkspaceUnavailableReason(isolatedUa('156'), features), null)
  assert.equal(
    currentWebWorkspaceUnavailableReason(isolatedUa('156'), { ...features, colorMix: false }),
    '浏览器缺少所需功能，无法使用 Web 模式。',
  )
  assert.match(WEB_WORKSPACE_DISABLED_REASON, /Web 工作台.*禁用/)
  assert.match(WEB_WORKSPACE_DISABLED_REASON, /网页终端/)
  assert.match(WEB_WORKSPACE_DISABLED_REASON, /远程浏览器/)
  assert.deepEqual(WORKSPACE_MODE_ORDER, ['browser', 'web', 'terminal'])
  assert.equal(normalizeWorkspaceMode('terminal'), 'terminal')
  assert.equal(normalizeWorkspaceMode('browser'), 'browser')
  assert.equal(normalizeWorkspaceMode('web'), 'web')
  assert.equal(normalizeWorkspaceMode('bad'), 'browser')
  assert.equal(normalizeWorkspaceMode(undefined), 'browser')
})

test('默认模式：普通浏览器远程浏览器优先，隔离客户端原生 Web 优先', () => {
  assert.equal(defaultWorkspaceMode(null), 'browser')
  assert.equal(defaultWorkspaceMode('远程浏览器不可用'), 'terminal')
  assert.equal(defaultWorkspaceMode(null, false), 'browser')
  assert.equal(defaultWorkspaceMode('远程浏览器不可用', false), 'terminal')
  assert.equal(defaultWorkspaceMode(null, true), 'web')
  assert.equal(defaultWorkspaceMode('远程浏览器不可用', true), 'web')
  assert.equal(defaultWorkspaceModeForAvailability({
    browserAvailable: true,
    terminalSupported: true,
    webAvailable: true,
  }), 'browser')
  assert.equal(defaultWorkspaceModeForAvailability({
    browserAvailable: false,
    terminalSupported: true,
    webAvailable: true,
  }), 'terminal')
  // 普通浏览器在远程浏览器与网页终端均不可用且 Web 卡片可用时，回落到 Web（入口展示复制直达链接）。
  assert.equal(defaultWorkspaceModeForAvailability({
    browserAvailable: false,
    terminalSupported: false,
    webAvailable: true,
  }), 'web')
  // 三者均不可用时保守落回 terminal。
  assert.equal(defaultWorkspaceModeForAvailability({
    browserAvailable: false,
    terminalSupported: false,
    webAvailable: false,
  }), 'terminal')
  // 隔离客户端内 Web 优先。
  assert.equal(defaultWorkspaceModeForAvailability({
    browserAvailable: true,
    terminalSupported: true,
    webAvailable: true,
  }, true), 'web')
  assert.equal(defaultWorkspaceModeForAvailability({
    browserAvailable: false,
    terminalSupported: true,
    webAvailable: true,
  }, true), 'web')
  assert.equal(defaultWorkspaceModeForAvailability({
    browserAvailable: true,
    terminalSupported: true,
    webAvailable: false,
  }, true), 'browser')
  assert.equal(defaultWorkspaceModeForAvailability({
    browserAvailable: false,
    terminalSupported: false,
    webAvailable: true,
  }, false), 'web')
  assert.equal(parseWorkspaceMode('browser'), 'browser')
  assert.equal(parseWorkspaceMode('terminal'), 'terminal')
  assert.equal(parseWorkspaceMode('web'), 'web')
  assert.equal(parseWorkspaceMode('bad'), null)
  assert.equal(parseWorkspaceMode(undefined), null)
  assert.equal(normalizeWorkspaceMode(undefined, {
    browserAvailable: false,
    terminalSupported: true,
    webAvailable: false,
  }), 'terminal')
  assert.equal(normalizeWorkspaceMode('bad', {
    browserAvailable: true,
    terminalSupported: true,
    webAvailable: false,
  }), 'browser')
  assert.equal(normalizeWorkspaceMode('browser', {
    browserAvailable: false,
    terminalSupported: true,
    webAvailable: false,
  }), 'browser')
})

test('Agent 目录可用性组合：安全上下文、browser_available、终端支持与目录缺失', () => {
  const descriptor = (overrides: Record<string, unknown> = {}) => ({
    supports_terminal: true,
    supports_browser: true,
    browser_available: true,
    browser_unavailable_reason: '',
    ...overrides,
  })
  assert.deepEqual(workspaceAgentModeAvailability('dsh', descriptor(), {
    browserSecurityReason: null,
    webUnavailableReason: WEB_WORKSPACE_DISABLED_REASON,
  }), {
    browserAvailable: true,
    terminalSupported: true,
    webAvailable: false,
  })
  assert.deepEqual(workspaceAgentModeAvailability('dsh', descriptor({ browser_available: false }), {
    browserSecurityReason: null,
    webUnavailableReason: WEB_WORKSPACE_DISABLED_REASON,
  }), {
    browserAvailable: false,
    terminalSupported: true,
    webAvailable: false,
  })
  assert.deepEqual(workspaceAgentModeAvailability('dsh', descriptor(), {
    browserSecurityReason: '远程浏览器不可用',
    webUnavailableReason: WEB_WORKSPACE_DISABLED_REASON,
  }), {
    browserAvailable: false,
    terminalSupported: true,
    webAvailable: false,
  })
  assert.deepEqual(workspaceAgentModeAvailability('orca', descriptor({ supports_terminal: false, browser_available: false }), {
    browserSecurityReason: null,
    webUnavailableReason: WEB_WORKSPACE_DISABLED_REASON,
  }), {
    browserAvailable: false,
    terminalSupported: false,
    webAvailable: false,
  })
  assert.deepEqual(workspaceAgentModeAvailability('pi', null, {
    browserSecurityReason: null,
    webUnavailableReason: WEB_WORKSPACE_DISABLED_REASON,
  }), {
    browserAvailable: false,
    terminalSupported: true,
    webAvailable: false,
  })
  assert.deepEqual(workspaceAgentModeAvailability('orca', undefined, {
    browserSecurityReason: null,
    webUnavailableReason: WEB_WORKSPACE_DISABLED_REASON,
  }), {
    browserAvailable: false,
    terminalSupported: false,
    webAvailable: false,
  })
  assert.equal(hasAvailableWorkspaceMode({
    browserAvailable: false,
    terminalSupported: false,
    webAvailable: false,
  }), false)
  assert.equal(hasAvailableWorkspaceMode({
    browserAvailable: false,
    terminalSupported: true,
    webAvailable: false,
  }), true)
  assert.equal(hasAvailableWorkspaceMode({
    browserAvailable: false,
    terminalSupported: false,
    webAvailable: true,
  }), true)
  const reason = workspaceNoAvailableModeReason('orca', {
    browser_unavailable_reason: 'Docker 不可用',
  }, {
    browserSecurityReason: null,
    webUnavailableReason: WEB_WORKSPACE_DISABLED_REASON,
  })
  assert.match(reason, /当前没有可用的工作台界面/)
  assert.match(reason, /Docker 不可用/)
  assert.match(reason, /Orca 暂不支持网页终端/)
  assert.match(reason, /Web 工作台已临时禁用/)
  assert.equal(workspaceScopeForMode('shared', 'terminal'), 'personal')
  assert.equal(workspaceScopeForMode('personal', 'terminal'), 'personal')
  assert.equal(workspaceScopeForMode('shared', 'browser'), 'shared')
  assert.equal(workspaceScopeForMode('shared', 'web'), 'shared')
})

test('远程浏览器不再要求客户端安全上下文：非本机 HTTP 也可用', () => {
  const context = (isSecureContext: boolean, protocol: string, hostname: string) => ({
    isSecureContext, protocol, hostname,
  })
  assert.equal(remoteBrowserSecurityReason(context(true, 'https:', '10.0.0.222')), null)
  assert.equal(remoteBrowserSecurityReason(context(false, 'http:', 'localhost')), null)
  assert.equal(remoteBrowserSecurityReason(context(false, 'http:', '10.0.0.222')), null)
  assert.equal(currentRemoteBrowserUnavailableReason(), null)
})
