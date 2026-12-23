import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import test from 'node:test'

const root = resolve(import.meta.dirname, '..')

function readSrc(rel: string): string {
  return readFileSync(resolve(root, rel), 'utf-8')
}

test('Web 工作台模式入口停用但保留终端与远程浏览器，按钮置末并默认远程浏览器', () => {
  const view = readSrc('src/views/workspace/WorkspaceView.vue')
  const browser = readSrc('src/lib/workspaceBrowser.ts')
  const quick = readSrc('src/lib/workspaceQuickEntry.ts')
  assert.match(browser, /export const WEB_WORKSPACE_ENABLED = false/)
  assert.match(browser, /Web 工作台已临时禁用，请使用网页终端或远程浏览器/)
  // 入口仍渲染三个模式按钮，Web 按钮被禁用并展示原因。
  assert.match(view, /Web 工作台/)
  assert.match(view, /网页终端/)
  assert.match(view, /远程浏览器/)
  assert.match(view, /disabled: !!webUnavailableReason/)
  assert.match(view, /workspace-web-unavailable/)
  assert.match(view, /WORKSPACE_MODE_ORDER/)
  assert.match(view, /defaultWorkspaceMode\(browserSecurityReason\.value\)/)
  assert.match(view, /defaultWorkspaceModeForAvailability/)
  assert.match(quick, /defaultWorkspaceModeForAgent/)
  assert.match(quick, /workspaceAgentModeAvailability/)
  assert.match(browser, /defaultWorkspaceModeForAvailability/)
})

test('Web 直达页在请求授权前明确拒绝 mode=web', () => {
  const live = readSrc('src/views/workspace/WorkspaceLiveView.vue')
  assert.match(live, /mode\.value === 'web' && !WEB_WORKSPACE_ENABLED/)
  assert.match(live, /throw new Error\(WEB_WORKSPACE_DISABLED_REASON\)/)
  const disabledCheck = live.indexOf('WEB_WORKSPACE_DISABLED_REASON')
  const authorizeCall = live.indexOf('authorizeDshWorkspace')
  assert.ok(disabledCheck >= 0 && authorizeCall > disabledCheck)
})
