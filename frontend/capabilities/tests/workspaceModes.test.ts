import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  ISOLATED_CLIENT_UA_PREFIX,
  ISOLATED_CLIENT_UA_TOKEN,
  WEB_WORKSPACE_CLIENT_REQUIRED_REASON,
  WEB_WORKSPACE_DISABLED_REASON,
  WEB_WORKSPACE_ENABLED,
  WORKSPACE_MODE_ORDER,
  currentWebWorkspaceClientRequirementReason,
  currentWebWorkspaceUnavailableReason,
  defaultWorkspaceModeForAvailability,
  hasAvailableWorkspaceMode,
  isIsolatedClientUserAgent,
  parseWorkspaceMode,
  webWorkspaceUnavailableReason,
  workspaceNoAvailableModeReason,
} from '../src/lib/workspaceModes'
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
  assert.deepEqual(WORKSPACE_MODE_ORDER, ['web', 'terminal'])
})

test('个人浏览器入口优先终端，小组范围与隔离客户端优先 Web', () => {
  const both = { webAvailable: true, terminalSupported: true }
  assert.equal(defaultWorkspaceModeForAvailability(both, false, 'personal'), 'terminal')
  assert.equal(defaultWorkspaceModeForAvailability(both, false, 'shared'), 'web')
  assert.equal(defaultWorkspaceModeForAvailability(both, true, 'personal'), 'web')
  assert.equal(defaultWorkspaceModeForAvailability({ ...both, terminalSupported: false }, false, 'personal'), 'web')
  assert.equal(hasAvailableWorkspaceMode({ ...both, webAvailable: false }, 'shared'), false)
  assert.equal(parseWorkspaceMode('browser'), null)
  assert.equal(parseWorkspaceMode('web'), 'web')
  assert.equal(parseWorkspaceMode('terminal'), 'terminal')
})
