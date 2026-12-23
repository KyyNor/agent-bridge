import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import test from 'node:test'

import { WORKSPACE_MODE_ORDER, defaultWorkspaceModeForAvailability } from '../src/lib/workspaceBrowser.ts'
import { defaultWorkspaceModeForAgent } from '../src/lib/workspaceQuickEntry.ts'
import { REMOTE_BROWSER_INSECURE_CONTEXT_REASON } from '../src/lib/workspaceBrowser.ts'

const root = resolve(import.meta.dirname, '..')

function readSrc(rel: string): string {
  return readFileSync(resolve(root, rel), 'utf-8')
}

test('界面模式按钮顺序为远程浏览器 → 网页终端 → Web 工作台，Web 工作台禁用并展示原因', () => {
  const view = readSrc('src/views/workspace/WorkspaceView.vue')
  assert.deepEqual(WORKSPACE_MODE_ORDER, ['browser', 'terminal', 'web'])
  // 按钮由共享顺序常量生成，模板统一渲染禁用状态与提示。
  assert.match(view, /WORKSPACE_MODE_ORDER\.map\(value => \(\{ value, \.\.\.byMode\[value\] \}\)\)/)
  assert.match(view, /v-for="option in modeButtons"/)
  assert.match(view, /v-for="option in modeHints"/)
  // Web 工作台位于末尾且禁用原因来自 currentWebWorkspaceUnavailableReason。
  assert.match(view, /web: \{[\s\S]*?label: 'Web 工作台'[\s\S]*?disabled: !!webUnavailableReason[\s\S]*?workspace-web-unavailable[\s\S]*?text-warning-soft-fg/)
  // 远程浏览器与网页终端各自根据可用性和 Agent 能力禁用并说明原因。
  assert.match(view, /browser: \{[\s\S]*?disabled: !browserAvailable\.value[\s\S]*?workspace-browser-unavailable/)
  assert.match(view, /terminal: \{[\s\S]*?disabled: !terminalSupported\.value[\s\S]*?workspace-terminal-unavailable/)
  assert.match(view, /暂不支持网页终端/)
})

test('进入 /workspace 默认选中远程浏览器，不可用时回退网页终端，Web 禁用不参与默认选择', () => {
  const view = readSrc('src/views/workspace/WorkspaceView.vue')
  // 初始值按远程浏览器安全上下文给出，Agent 目录返回后再按完整可用性落定。
  assert.match(view, /const mode = ref<WorkspaceMode>\(defaultWorkspaceMode\(browserSecurityReason\.value\)\)/)
  assert.match(view, /await loadAgents\(\)[\s\S]*?const resolvedMode = fallbackWorkspaceMode\(\)[\s\S]*?mode\.value = resolvedMode/)
  assert.match(view, /defaultWorkspaceModeForAvailability\(\{[\s\S]*?browserAvailable: browserAvailable\.value,[\s\S]*?terminalSupported: terminalSupported\.value,[\s\S]*?webAvailable: !webUnavailableReason/)
  assert.match(view, /resolvedMode === 'terminal' \? 'personal' : preferred\.scope/)
  // 纯函数矩阵：浏览器可用优先；不可用回退终端；Web 仅在终端也不可用且启用时兜底。
  assert.equal(defaultWorkspaceModeForAvailability({
    browserAvailable: true,
    terminalSupported: false,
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
  assert.equal(defaultWorkspaceModeForAvailability({
    browserAvailable: false,
    terminalSupported: false,
    webAvailable: false,
  }), 'terminal')
})

test('各 Agent 的默认与回退模式保持兼容：DSH/Pi 支持终端，DSH Bots/Orca 仅远程浏览器', () => {
  for (const agent of ['dsh', 'pi'] as const) {
    assert.equal(defaultWorkspaceModeForAgent(agent, null), 'browser', agent)
    assert.equal(defaultWorkspaceModeForAgent(agent, REMOTE_BROWSER_INSECURE_CONTEXT_REASON), 'terminal', agent)
  }
  for (const agent of ['dshbot', 'orca'] as const) {
    assert.equal(defaultWorkspaceModeForAgent(agent, null), 'browser', agent)
    assert.equal(defaultWorkspaceModeForAgent(agent, REMOTE_BROWSER_INSECURE_CONTEXT_REASON), 'browser', agent)
  }
})
