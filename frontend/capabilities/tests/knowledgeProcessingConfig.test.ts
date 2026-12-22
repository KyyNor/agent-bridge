import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

const root = resolve(import.meta.dirname, '..')
const source = (path: string) => readFileSync(resolve(root, path), 'utf-8')

test('knowledge processing config no longer offers the removed PageIndex backend', () => {
  const view = source('src/views/knowledge/KnowledgeProcessingConfigView.vue')
  assert.ok(!/pageindex/i.test(view))
  assert.match(view, /value:\s*'ragflow'/)
  assert.match(view, /value:\s*'weknora'/)
  assert.match(view, /value:\s*'mock'/)
  assert.match(view, /needsBackendConnection = computed\(\(\) => \['ragflow', 'weknora'\]/)
})
