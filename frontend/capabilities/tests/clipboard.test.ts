import assert from 'node:assert/strict'
import { test } from 'node:test'

import { copyTextToClipboard } from '../src/lib/clipboard'

function restoreGlobal(name: 'navigator' | 'document', descriptor?: PropertyDescriptor) {
  if (descriptor) Object.defineProperty(globalThis, name, descriptor)
  else delete (globalThis as any)[name]
}

test('复制文本优先使用 navigator.clipboard.writeText', async () => {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
  let copied = ''
  Object.defineProperty(globalThis, 'navigator', {
    configurable: true,
    value: { clipboard: { writeText: async (text: string) => { copied = text } } },
  })
  try {
    assert.equal(await copyTextToClipboard('直达链接'), true)
    assert.equal(copied, '直达链接')
  } finally {
    restoreGlobal('navigator', original)
  }
})

test('Clipboard API 不可用时回落 textarea + execCommand（兼容纯 HTTP）', async () => {
  const originalNav = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
  const originalDoc = Object.getOwnPropertyDescriptor(globalThis, 'document')
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: {} })
  let appended: any = null
  let selected = false
  let removed = false
  const textarea = {
    value: '',
    style: {} as Record<string, string>,
    setAttribute() {},
    focus() {},
    select() { selected = true },
    setSelectionRange() {},
    remove() { removed = true },
  }
  Object.defineProperty(globalThis, 'document', {
    configurable: true,
    value: {
      body: { appendChild(element: unknown) { appended = element } },
      createElement() { return textarea },
      execCommand(command: string) { return command === 'copy' },
    },
  })
  try {
    assert.equal(await copyTextToClipboard('handoff-url'), true)
    assert.equal(appended, textarea)
    assert.equal(textarea.value, 'handoff-url')
    assert.equal(selected, true)
    assert.equal(removed, true)
  } finally {
    restoreGlobal('document', originalDoc)
    restoreGlobal('navigator', originalNav)
  }
})
