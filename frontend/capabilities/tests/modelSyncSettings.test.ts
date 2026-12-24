import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import test from 'node:test'
import { modelSyncSummaryText } from '../src/lib/workspaceModelConfig'

const root = resolve(import.meta.dirname, '..')

function readSrc(rel: string): string {
  return readFileSync(resolve(root, rel), 'utf-8')
}

test('模型同步摘要文案展示新增、删除与当前总数', () => {
  assert.equal(modelSyncSummaryText(undefined), '')
  assert.equal(modelSyncSummaryText({}), '')
  assert.equal(
    modelSyncSummaryText({ added: 2, removed: 1, total: 5, changed: true }),
    '新增 2，删除 1，当前 5 个模型',
  )
  assert.equal(
    modelSyncSummaryText({ added: 0, removed: 0, total: 5, changed: false }),
    '无变化（新增 0，删除 0，当前 5 个模型）',
  )
})

test('设置页包含模型同步开关、间隔、专用 Key、立即同步与状态展示', () => {
  const types = readSrc('src/api/types.ts')
  assert.match(types, /model_sync_enabled: boolean/)
  assert.match(types, /model_sync_interval_minutes: number/)
  assert.match(types, /model_sync_api_key_set: boolean/)
  assert.match(types, /model_sync_last_summary: ModelSyncSummary/)
  assert.match(types, /WorkspaceModelSyncResult/)
  const client = readSrc('src/api/client.ts')
  assert.match(client, /syncDshRuntimeModels:[\s\S]*?\/agent-workspace\/runtime-config\/models\/sync/)
  const panel = readSrc('src/views/settings/workspace/WorkspaceRuntimePanel.vue')
  assert.match(panel, /自动同步 LiteLLM 模型/)
  assert.match(panel, /model_sync_enabled/)
  assert.match(panel, /model_sync_interval_minutes/)
  assert.match(panel, /modelSyncApiKey/)
  assert.match(panel, /modelSyncClearApiKey/)
  assert.match(panel, /立即同步/)
  assert.match(panel, /model_sync_last_run_at/)
  assert.match(panel, /model_sync_last_success_at/)
  assert.match(panel, /model_sync_last_error/)
  assert.match(panel, /modelSyncSummaryText/)
  const composable = readSrc('src/views/settings/workspace/useWorkspaceRuntimeSettings.ts')
  assert.match(composable, /syncModelsNow/)
  assert.match(composable, /api\.syncDshRuntimeModels\(\)/)
  assert.match(composable, /modelSyncIntervalValid/)
})
