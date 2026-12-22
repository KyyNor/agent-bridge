import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import test from 'node:test'

const root = resolve(import.meta.dirname, '..')

function readSrc(rel: string): string {
  return readFileSync(resolve(root, rel), 'utf-8')
}

test('Orca 不支持能力平面：入口页隐藏选择并说明由 Orca 自行管理 MCP', () => {
  const view = readSrc('src/views/workspace/WorkspaceView.vue')
  const types = readSrc('src/api/types.ts')
  assert.match(types, /supports_profile\?: boolean/)
  assert.match(view, /workspaceAgentSupportsProfile/)
  assert.match(view, /profileSupported/)
  assert.match(view, /supports_profile/)
  assert.match(view, /在工作台内自行管理 MCP/)
  assert.match(view, /profileKey: profileSupported\.value \? selectedProfile\.value : ''/)
})

test('直达页不为不支持能力平面的 Agent 发送或展示虚假能力平面标签', () => {
  const live = readSrc('src/views/workspace/WorkspaceLiveView.vue')
  assert.match(live, /workspaceAgentSupportsProfile/)
  assert.match(live, /const effectiveProfile = profileSupported\.value \? requestedProfile \|\| null : null/)
  assert.match(live, /profileSupported && activeProfile/)
  assert.match(live, /profileSupported && phase === 'active'/)
  assert.match(live, /activeProfile\.value = profileSupported\.value \? result\.profile_key : null/)
})
