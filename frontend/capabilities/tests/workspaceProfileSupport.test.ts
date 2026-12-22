import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import test from 'node:test'

const root = resolve(import.meta.dirname, '..')

function readSrc(rel: string): string {
  return readFileSync(resolve(root, rel), 'utf-8')
}

test('入口页对所有 Agent（含 Orca）都展示能力平面选择，不隐藏或显示虚假状态', () => {
  const view = readSrc('src/views/workspace/WorkspaceView.vue')
  const types = readSrc('src/api/types.ts')
  assert.doesNotMatch(types, /supports_profile/)
  assert.doesNotMatch(view, /supports_profile/)
  assert.doesNotMatch(view, /自行管理 MCP/)
  assert.match(view, /profileKey: selectedProfile\.value/)
  assert.match(view, /v-if="runtime\?\.profile_key"/)
  assert.match(view, /v-model="selectedProfile" name="workspace-profile"/)
})

test('直达页始终发送请求的能力平面并展示后端返回的 active profile', () => {
  const live = readSrc('src/views/workspace/WorkspaceLiveView.vue')
  assert.doesNotMatch(live, /supports_profile/)
  assert.match(live, /requestedProfile \|\| null/)
  assert.match(live, /activeProfile\.value = result\.profile_key/)
  assert.match(live, /v-if="activeProfile"/)
  assert.match(live, /v-else-if="phase === 'active'"/)
})
