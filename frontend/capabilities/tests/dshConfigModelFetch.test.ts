import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import test from 'node:test'

const root = resolve(import.meta.dirname, '..')

function readSrc(rel: string): string {
  return readFileSync(resolve(root, rel), 'utf-8')
}

test('工作台模型配置契约暴露自动获取模型接口', () => {
  const types = readSrc('src/api/types.ts')
  assert.match(types, /export interface WorkspaceModelFetchRequest \{[\s\S]*?base_url\?: string[\s\S]*?api_key\?: string/)
  assert.match(types, /export interface WorkspaceModelFetchItem \{[\s\S]*?context_window: number[\s\S]*?context_source: string/)
  const client = readSrc('src/api/client.ts')
  assert.match(client, /fetchDshRuntimeModels:[\s\S]*?post<WorkspaceModelFetchResult>\('\/agent-workspace\/runtime-config\/models'/)
})

test('工作台配置页从端点拉取模型，仅保留输出上限与图片输入编辑', () => {
  const component = readSrc('src/components/dsh/DshConfigSection.vue')
  assert.match(component, /从端点获取模型列表/)
  assert.match(component, /api\.fetchDshRuntimeModels\(/)
  assert.match(component, /configsFromFetchedModels\(result\.models/)
  assert.match(component, /不保存/)
  assert.match(component, /api\.saveDshRuntimeConfig\(/)
  assert.match(component, /model_configs: modelRows\.value\.map/)
  assert.doesNotMatch(component, /添加模型/)
  assert.doesNotMatch(component, /runtimeForm\.rows\[index\]\.id/)
  assert.doesNotMatch(component, /context_window: Number/)
  assert.doesNotMatch(component, /function addModelRow/)
})
