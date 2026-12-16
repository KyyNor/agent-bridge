import assert from 'node:assert/strict'
import { test } from 'node:test'
import { modelConfigFor, validateWorkspaceModels } from '../src/lib/workspaceModelConfig'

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

test('拒绝重复模型、不合法的上限以及已移除的默认项', () => {
  const entry = modelConfigFor('model', new Map())
  assert.match(validateWorkspaceModels([entry, entry], ''), /重复/)
  assert.match(validateWorkspaceModels([entry], 'deleted'), /全局默认/)
  assert.match(validateWorkspaceModels([{ ...entry, context_window: 35_000 }], ''), /上下文/)
  assert.match(validateWorkspaceModels([{ ...entry, max_tokens: 0.5 }], ''), /输出上限/)
  assert.equal(validateWorkspaceModels([entry], ''), '')
})
