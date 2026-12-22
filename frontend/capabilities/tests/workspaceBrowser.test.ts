import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  REMOTE_BROWSER_INSECURE_CONTEXT_REASON,
  WEB_WORKSPACE_DISABLED_REASON,
  WEB_WORKSPACE_ENABLED,
  currentWebWorkspaceUnavailableReason,
  normalizeWorkspaceMode,
  remoteBrowserSecurityReason,
  webWorkspaceUnavailableReason,
} from '../src/lib/workspaceBrowser'
const features = { hasOwn: true, clone: true, colorMix: true }
test('Chrome 90 即使有垫片也不能进入第三方 Web，111 才放行', () => {
  const outdated = '浏览器内核版本低于 Chrome 111，无法使用 Web 模式。'
  assert.equal(webWorkspaceUnavailableReason('Chrome/90.0.4430.212', features), outdated)
  assert.equal(webWorkspaceUnavailableReason('Chromium/110.0.0.0', features), outdated)
  assert.equal(webWorkspaceUnavailableReason('Chrome/111.0.0.0', features), null)
  assert.equal(webWorkspaceUnavailableReason('Chrome/154.0.0.0', { ...features, colorMix: false }), '浏览器缺少所需功能，无法使用 Web 模式。')
})
test('未知内核按特性检测；Web 工作台临时停用时默认改为网页终端', () => {
  assert.equal(webWorkspaceUnavailableReason('Firefox/142', features), null)
  assert.equal(webWorkspaceUnavailableReason('CustomBrowser', { ...features, clone: false }), '浏览器缺少所需功能，无法使用 Web 模式。')
  assert.equal(WEB_WORKSPACE_ENABLED, false)
  assert.equal(currentWebWorkspaceUnavailableReason(), WEB_WORKSPACE_DISABLED_REASON)
  assert.match(WEB_WORKSPACE_DISABLED_REASON, /Web 工作台.*禁用/)
  assert.match(WEB_WORKSPACE_DISABLED_REASON, /网页终端/)
  assert.match(WEB_WORKSPACE_DISABLED_REASON, /远程浏览器/)
  assert.equal(normalizeWorkspaceMode('terminal'), 'terminal')
  assert.equal(normalizeWorkspaceMode('browser'), 'browser')
  // 显式 mode=web 保留原值，直达页据此展示停用原因。
  assert.equal(normalizeWorkspaceMode('web'), 'web')
  // 缺省或未知值不再默认选中 Web。
  assert.equal(normalizeWorkspaceMode('bad'), 'terminal')
  assert.equal(normalizeWorkspaceMode(undefined), 'terminal')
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
