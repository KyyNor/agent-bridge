import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  REMOTE_BROWSER_INSECURE_CONTEXT_REASON,
  WEB_WORKSPACE_DISABLED_REASON,
  WEB_WORKSPACE_ENABLED,
  WORKSPACE_MODE_ORDER,
  currentWebWorkspaceUnavailableReason,
  defaultWorkspaceMode,
  defaultWorkspaceModeForAvailability,
  hasAvailableWorkspaceMode,
  normalizeWorkspaceMode,
  parseWorkspaceMode,
  remoteBrowserSecurityReason,
  webWorkspaceUnavailableReason,
  workspaceAgentModeAvailability,
  workspaceNoAvailableModeReason,
  workspaceScopeForMode,
} from '../src/lib/workspaceBrowser'
const features = { hasOwn: true, clone: true, colorMix: true }
test('Chrome 90 即使有垫片也不能进入第三方 Web，111 才放行', () => {
  const outdated = '浏览器内核版本低于 Chrome 111，无法使用 Web 模式。'
  assert.equal(webWorkspaceUnavailableReason('Chrome/90.0.4430.212', features), outdated)
  assert.equal(webWorkspaceUnavailableReason('Chromium/110.0.0.0', features), outdated)
  assert.equal(webWorkspaceUnavailableReason('Chrome/111.0.0.0', features), null)
  assert.equal(webWorkspaceUnavailableReason('Chrome/154.0.0.0', { ...features, colorMix: false }), '浏览器缺少所需功能，无法使用 Web 模式。')
})
test('未知内核按特性检测；Web 工作台临时停用时按钮顺序与默认模式以远程浏览器优先', () => {
  assert.equal(webWorkspaceUnavailableReason('Firefox/142', features), null)
  assert.equal(webWorkspaceUnavailableReason('CustomBrowser', { ...features, clone: false }), '浏览器缺少所需功能，无法使用 Web 模式。')
  assert.equal(WEB_WORKSPACE_ENABLED, false)
  assert.equal(currentWebWorkspaceUnavailableReason(), WEB_WORKSPACE_DISABLED_REASON)
  assert.match(WEB_WORKSPACE_DISABLED_REASON, /Web 工作台.*禁用/)
  assert.match(WEB_WORKSPACE_DISABLED_REASON, /网页终端/)
  assert.match(WEB_WORKSPACE_DISABLED_REASON, /远程浏览器/)
  assert.deepEqual(WORKSPACE_MODE_ORDER, ['browser', 'terminal', 'web'])
  assert.equal(normalizeWorkspaceMode('terminal'), 'terminal')
  assert.equal(normalizeWorkspaceMode('browser'), 'browser')
  // 显式 mode=web 保留原值，直达页据此展示停用原因。
  assert.equal(normalizeWorkspaceMode('web'), 'web')
  // 缺省或未知值默认远程浏览器（非安全上下文时回退网页终端）。
  assert.equal(normalizeWorkspaceMode('bad'), 'browser')
  assert.equal(normalizeWorkspaceMode(undefined), 'browser')
})

test('默认模式按可用性回落：远程浏览器 → 网页终端 → Web 工作台', () => {
  assert.equal(defaultWorkspaceMode(null), 'browser')
  assert.equal(defaultWorkspaceMode(REMOTE_BROWSER_INSECURE_CONTEXT_REASON), 'terminal')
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
  assert.equal(defaultWorkspaceModeForAvailability({
    browserAvailable: false,
    terminalSupported: false,
    webAvailable: true,
  }), 'web')
  // Web 工作台禁用时终端不可用仍保留原有降级（停在终端并展示禁用原因）。
  assert.equal(defaultWorkspaceModeForAvailability({
    browserAvailable: false,
    terminalSupported: false,
    webAvailable: false,
  }), 'terminal')
  assert.equal(parseWorkspaceMode('browser'), 'browser')
  assert.equal(parseWorkspaceMode('terminal'), 'terminal')
  assert.equal(parseWorkspaceMode('web'), 'web')
  assert.equal(parseWorkspaceMode('bad'), null)
  assert.equal(parseWorkspaceMode(undefined), null)
  // 缺省 mode 传入实际可用性时按可用性回退，而不是只看安全上下文。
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
  // 显式 mode 优先于可用性回落。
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
    browserSecurityReason: REMOTE_BROWSER_INSECURE_CONTEXT_REASON,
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
  // 目录缺失时保守认为远程浏览器不可用，但保留静态终端能力判断。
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
  // 网页终端仅支持个人范围。
  assert.equal(workspaceScopeForMode('shared', 'terminal'), 'personal')
  assert.equal(workspaceScopeForMode('personal', 'terminal'), 'personal')
  assert.equal(workspaceScopeForMode('shared', 'browser'), 'shared')
  assert.equal(workspaceScopeForMode('shared', 'web'), 'shared')
})

test('远程浏览器要求安全上下文：HTTPS、localhost 与回环地址允许，外部 HTTP 禁用并说明原因', () => {
  const context = (isSecureContext: boolean, protocol: string, hostname: string) => ({
    isSecureContext, protocol, hostname,
  })
  assert.equal(remoteBrowserSecurityReason(context(true, 'https:', '10.0.0.222')), null)
  // 反向代理终止 TLS 时浏览器看到 HTTPS（isSecureContext=true），不受影响。
  assert.equal(remoteBrowserSecurityReason(context(true, 'https:', 'bridge.internal')), null)
  assert.equal(remoteBrowserSecurityReason(context(true, 'http:', 'localhost')), null)
  assert.equal(remoteBrowserSecurityReason(context(false, 'http:', 'localhost')), null)
  assert.equal(remoteBrowserSecurityReason(context(false, 'http:', '127.0.0.1')), null)
  assert.equal(remoteBrowserSecurityReason(context(false, 'http:', '[::1]')), null)
  assert.equal(
    remoteBrowserSecurityReason(context(false, 'http:', '10.0.0.222')),
    REMOTE_BROWSER_INSECURE_CONTEXT_REASON,
  )
  assert.match(REMOTE_BROWSER_INSECURE_CONTEXT_REASON, /HTTPS/)
  assert.match(REMOTE_BROWSER_INSECURE_CONTEXT_REASON, /localhost/)
})
