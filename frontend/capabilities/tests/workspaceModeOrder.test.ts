import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import test from 'node:test'

import {
  WORKSPACE_MODE_ORDER,
  defaultWorkspaceModeForAvailability,
  hasAvailableWorkspaceMode,
  workspaceAgentModeAvailability,
} from '../src/lib/workspaceBrowser.ts'
import { defaultWorkspaceModeForAgent } from '../src/lib/workspaceQuickEntry.ts'

const root = resolve(import.meta.dirname, '..')

function readSrc(rel: string): string {
  return readFileSync(resolve(root, rel), 'utf-8')
}

function descriptor(agent: 'dsh' | 'pi' | 'dshbot' | 'orca', overrides: Record<string, unknown> = {}) {
  return {
    agent,
    display_name: agent,
    workspace_url: '/',
    shared_workspace_url: '/',
    supports_shared: true,
    supports_terminal: agent === 'dsh' || agent === 'pi',
    supports_browser: true,
    browser_available: true,
    browser_unavailable_reason: '',
    ...overrides,
  }
}

test('界面模式按钮顺序为远程浏览器 → Web 工作台 → 网页终端，Web 工作台禁用并展示原因', () => {
  const view = readSrc('src/views/workspace/WorkspaceView.vue')
  assert.deepEqual(WORKSPACE_MODE_ORDER, ['browser', 'web', 'terminal'])
  // 按钮由共享顺序常量生成，模板统一渲染禁用状态与提示。
  assert.match(view, /WORKSPACE_MODE_ORDER\.map\(value => \(\{ value, \.\.\.byMode\[value\] \}\)\)/)
  assert.match(view, /v-for="option in modeButtons"/)
  assert.match(view, /v-for="option in modeHints"/)
  // Web 工作台位于中间且禁用原因来自 currentWebWorkspaceUnavailableReason，下载按钮为独立链接。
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
  assert.match(view, /defaultWorkspaceModeForAvailability\(modeAvailability\.value/)
  assert.match(view, /workspaceAgentModeAvailability|browserAvailable: browserAvailable\.value/)
  assert.match(view, /resolvedMode === 'terminal' \? 'personal' : preferred\.scope/)
  // 纯函数矩阵：普通浏览器远程浏览器优先，不可用回退终端，不默认直开 Web。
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
    webAvailable: true,
  }, true), 'web')
  assert.equal(defaultWorkspaceModeForAvailability({
    browserAvailable: false,
    terminalSupported: false,
    webAvailable: false,
  }), 'terminal')
})

test('各 Agent 的默认与回退模式保持兼容：DSH/Pi 支持终端，DSH Bots/Orca 无浏览器回落 Web 卡片', () => {
  for (const agent of ['dsh', 'pi'] as const) {
    assert.equal(defaultWorkspaceModeForAgent(agent, descriptor(agent)), 'browser', agent)
    assert.equal(
      defaultWorkspaceModeForAgent(agent, descriptor(agent), {
        browserSecurityReason: '远程浏览器不可用',
      }),
      'terminal',
      agent,
    )
    assert.equal(
      defaultWorkspaceModeForAgent(agent, descriptor(agent, { browser_available: false })),
      'terminal',
      agent,
    )
  }
  for (const agent of ['dshbot', 'orca'] as const) {
    assert.equal(defaultWorkspaceModeForAgent(agent, descriptor(agent)), 'browser', agent)
    assert.equal(
      defaultWorkspaceModeForAgent(agent, descriptor(agent), {
        browserSecurityReason: '远程浏览器不可用',
      }),
      'web',
      agent,
    )
    const availability = workspaceAgentModeAvailability(agent, descriptor(agent, {
      browser_available: false,
      browser_unavailable_reason: 'Docker 不可用',
    }), { webUnavailableReason: 'Web 工作台已临时禁用' })
    assert.deepEqual(availability, {
      browserAvailable: false,
      terminalSupported: false,
      webAvailable: false,
    })
    assert.equal(hasAvailableWorkspaceMode(availability), false)
  }
})

test('缺省 mode 的直达页读取 /agents 可用性后再决定默认/回退模式', () => {
  const live = readSrc('src/views/workspace/WorkspaceLiveView.vue')
  assert.match(live, /parseWorkspaceMode\(route\.query\.mode\)/)
  assert.match(live, /api\.listWorkspaceAgents\(\)/)
  assert.match(live, /workspaceAgentModeAvailability\(effectiveAgent\.value, effectiveDescriptor, options\)/)
  assert.match(live, /normalizeWorkspaceMode\(route\.query\.mode, availability\)/)
  assert.match(live, /!hasAvailableWorkspaceMode\(availability\)/)
  assert.match(live, /workspaceNoAvailableModeReason\(effectiveAgent\.value, effectiveDescriptor, options\)/)
  assert.match(live, /convergeScopeForMode\(mode\.value\)/)
  assert.match(live, /workspaceScopeForMode\(scope\.value, nextMode\)/)
  assert.match(live, /返回工作台入口/)
  assert.match(live, /改用网页终端/)
  // 默认/回落必须同时考虑安全上下文、browser_available 与终端支持。
  const dshAvailability = workspaceAgentModeAvailability('dsh', descriptor('dsh', {
    browser_available: false,
  }), { browserSecurityReason: null, webUnavailableReason: 'Web 工作台已临时禁用' })
  assert.deepEqual(dshAvailability, {
    browserAvailable: false,
    terminalSupported: true,
    webAvailable: false,
  })
  assert.equal(defaultWorkspaceModeForAvailability(dshAvailability), 'terminal')
})
