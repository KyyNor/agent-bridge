import assert from 'node:assert/strict'
import { test } from 'node:test'
import { configsFromFetchedModels, modelConfigFor, validateWorkspaceModels } from '../src/lib/workspaceModelConfig'

test('逐模型参数绑定到规范化 ID，换名再改回不会丢失旧值', () => {
  const text = { id: 'text', context_window: 128_000, max_tokens: 16_384, supports_vision: false }
  const vision = { id: 'vision', context_window: 400_000, max_tokens: 32_768, supports_vision: true }
  const configs = new Map([[text.id, text], [vision.id, vision]])
  assert.deepEqual(modelConfigFor(' vision ', configs), vision)
  assert.deepEqual(modelConfigFor('new', configs), {
    id: 'new', context_window: 0, max_tokens: 0, supports_vision: false,
  })
  assert.deepEqual(modelConfigFor('vision', configs), vision)
  assert.deepEqual(modelConfigFor('text', configs), text)
  assert.equal(validateWorkspaceModels([text, vision], 'vision'), '')
})

test('允许小上下文窗口，拒绝重复模型、不合法的上限以及已移除的默认项', () => {
  const entry = modelConfigFor('model', new Map())
  assert.match(validateWorkspaceModels([entry, entry], ''), /重复/)
  assert.match(validateWorkspaceModels([entry], 'deleted'), /全局默认/)
  assert.equal(validateWorkspaceModels([{ ...entry, context_window: 35_000 }], ''), '')
  assert.equal(validateWorkspaceModels([{ ...entry, context_window: 8_000 }], ''), '')
  assert.match(validateWorkspaceModels([{ ...entry, context_window: -1 }], ''), /上下文/)
  assert.match(validateWorkspaceModels([{ ...entry, context_window: 1.5 }], ''), /上下文/)
  assert.match(validateWorkspaceModels([{ ...entry, max_tokens: 0.5 }], ''), /输出上限/)
  assert.equal(validateWorkspaceModels([entry], ''), '')
})

test('拉取模型列表替换目录并保留同 ID 的输出上限与图片设置', () => {
  const previous = new Map([
    ['kept', { id: 'kept', context_window: 128_000, max_tokens: 8_192, supports_vision: true }],
    ['legacy', { id: 'legacy', context_window: 64_000, max_tokens: 4_096, supports_vision: null }],
  ])
  const configs = configsFromFetchedModels([
    { id: 'kept', context_window: 262_144, context_source: 'models', supports_vision: false },
    { id: 'legacy', context_window: 0, context_source: 'none' },
    { id: 'fresh', context_window: 32_000, context_source: 'details', supports_vision: true },
  ], previous)
  assert.deepEqual(configs.get('kept'), {
    id: 'kept', context_window: 262_144, max_tokens: 8_192, supports_vision: false,
  })
  assert.deepEqual(configs.get('legacy'), {
    id: 'legacy', context_window: 0, max_tokens: 4_096, supports_vision: null,
  })
  assert.deepEqual(configs.get('fresh'), {
    id: 'fresh', context_window: 32_000, max_tokens: 0, supports_vision: true,
  })
  const freshText = configsFromFetchedModels([
    { id: 'text-only', context_window: 100_000, context_source: 'models' },
  ], new Map())
  assert.deepEqual(freshText.get('text-only'), {
    id: 'text-only', context_window: 100_000, max_tokens: 0, supports_vision: false,
  })
})
