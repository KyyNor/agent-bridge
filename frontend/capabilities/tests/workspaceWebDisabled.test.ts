import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import test from 'node:test'

const root = resolve(import.meta.dirname, '..')

function readSrc(rel: string): string {
  return readFileSync(resolve(root, rel), 'utf-8')
}

test('Web 工作台由隔离客户端 UA 守门接管，普通浏览器改为复制一次性直达链接', () => {
  const view = readSrc('src/views/workspace/WorkspaceView.vue')
  const browser = readSrc('src/lib/workspaceBrowser.ts')
  const clipboard = readSrc('src/lib/clipboard.ts')
  const quick = readSrc('src/lib/workspaceQuickEntry.ts')
  assert.match(browser, /export const WEB_WORKSPACE_ENABLED = true/)
  assert.match(browser, /ISOLATED_CLIENT_UA_PREFIX = 'AgentBridgeClient\/'/)
  assert.match(browser, /isIsolatedClientUserAgent/)
  assert.match(browser, /isRunningInIsolatedClient/)
  assert.match(browser, /WEB_WORKSPACE_CLIENT_REQUIRED_REASON/)
  // 普通浏览器 Web 卡片可选，选中后提示并复制直达链接。
  assert.match(view, /Web 工作台/)
  assert.match(view, /网页终端/)
  assert.match(view, /远程浏览器/)
  assert.match(view, /disabled: !!webUnavailableReason/)
  assert.match(view, /workspace-web-unavailable/)
  assert.match(view, /WORKSPACE_MODE_ORDER/)
  assert.match(view, /defaultWorkspaceMode\(browserSecurityReason\.value\)/)
  assert.match(view, /defaultWorkspaceModeForAvailability/)
  assert.match(view, /copyClientHandoffLink/)
  assert.match(view, /createWorkspaceClientHandoff/)
  assert.match(view, /复制隔离客户端链接/)
  assert.match(view, /已复制直达链接（5 分钟内有效）/)
  assert.match(view, /copyTextToClipboard/)
  assert.match(view, /WEB_WORKSPACE_CLIENT_REQUIRED_REASON/)
  assert.match(clipboard, /navigator\.clipboard/)
  assert.match(clipboard, /execCommand\('copy'\)/)
  assert.match(quick, /defaultWorkspaceModeForAgent/)
  assert.match(quick, /workspaceAgentModeAvailability/)
  assert.match(browser, /defaultWorkspaceModeForAvailability/)
})

test('Web 直达页在普通浏览器进入 mode=web 前明确拒绝授权', () => {
  const live = readSrc('src/views/workspace/WorkspaceLiveView.vue')
  assert.match(live, /mode\.value === 'web' && !WEB_WORKSPACE_ENABLED/)
  assert.match(live, /throw new Error\(WEB_WORKSPACE_DISABLED_REASON\)/)
  assert.match(live, /mode\.value === 'web' && !isolatedClient/)
  assert.match(live, /WEB_WORKSPACE_CLIENT_REQUIRED_REASON/)
  const requirementCheck = live.indexOf('WEB_WORKSPACE_CLIENT_REQUIRED_REASON')
  const authorizeCall = live.indexOf('authorizeDshWorkspace')
  assert.ok(requirementCheck >= 0 && authorizeCall > requirementCheck)
})
