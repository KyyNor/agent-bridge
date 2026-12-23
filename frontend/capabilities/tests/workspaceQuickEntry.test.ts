import assert from 'node:assert/strict'
import test from 'node:test'
import type { Router } from 'vue-router'

import {
  hasPreferredSelection,
  subscribePreferredSelection,
  writePreferredSelection,
} from '../src/lib/dshWorkspacePreference.ts'
import {
  defaultWorkspaceMode,
  defaultWorkspaceModeForAgent,
  openLastWorkspace,
  openWorkspaceLive,
  workspaceLiveQuery,
  type WorkspaceTabOpener,
} from '../src/lib/workspaceQuickEntry.ts'
import { REMOTE_BROWSER_INSECURE_CONTEXT_REASON } from '../src/lib/workspaceBrowser.ts'

const SELECTION_KEY = 'agent-bridge:dsh-workspace:selection'
const LEGACY_KEY = 'agent-bridge:dsh-workspace:profile'

/** 带事件总线的 window 桩：覆盖 localStorage 与同标签页变更事件。 */
function installWindowStub(
  initial: Record<string, string> = {},
  options: {
    throws?: boolean
    isSecureContext?: boolean
    protocol?: string
    hostname?: string
  } = {},
) {
  const data = new Map(Object.entries(initial))
  const listeners = new Map<string, Set<() => void>>()
  const store: Storage = {
    get length() { return data.size },
    clear: () => data.clear(),
    getItem: (key: string) => (options.throws ? (() => { throw new Error('denied') })() : (data.get(key) ?? null)),
    key: (index: number) => [...data.keys()][index] ?? null,
    removeItem: (key: string) => { data.delete(key) },
    setItem: (key: string, value: string) => { data.set(key, value) },
  } as Storage
  const win = {
    localStorage: store,
    isSecureContext: options.isSecureContext ?? true,
    location: {
      protocol: options.protocol ?? 'https:',
      hostname: options.hostname ?? 'bridge.example',
    },
    addEventListener(type: string, listener: () => void) {
      if (!listeners.has(type)) listeners.set(type, new Set())
      listeners.get(type)!.add(listener)
    },
    removeEventListener(type: string, listener: () => void) {
      listeners.get(type)?.delete(listener)
    },
    dispatchEvent(event: Event) {
      listeners.get(event.type)?.forEach(listener => listener())
      return true
    },
  }
  const previous = (globalThis as any).window
  ;(globalThis as any).window = win
  return {
    restore: () => {
      if (previous === undefined) delete (globalThis as any).window
      else (globalThis as any).window = previous
    },
    dump: () => Object.fromEntries(data),
  }
}

/** 只记录 resolve 结果的 router 桩；href 直接由 query 生成，便于断言跳转参数。 */
function installRouterStub() {
  const calls: Array<{ name: string; query: Record<string, string> }> = []
  const router = {
    resolve: (location: { name: string; query: Record<string, string> }) => {
      calls.push(location)
      return { href: `/agent-bridge/workspace/live?${new URLSearchParams(location.query).toString()}` }
    },
  } as unknown as Router
  return { router, calls }
}

function recordOpener() {
  const opened: Array<{ url: string; target: string; features: string }> = []
  const open: WorkspaceTabOpener = (url, target, features) => {
    opened.push({ url, target, features })
    return null
  }
  return { opened, open }
}

test('没有历史选择时快捷入口不可用且不会打开工作台', () => {
  const stub = installWindowStub()
  try {
    assert.equal(hasPreferredSelection(), false)
    const { router, calls } = installRouterStub()
    const { opened, open } = recordOpener()
    assert.equal(openLastWorkspace(router, { mode: 'web', open }), false)
    assert.equal(calls.length, 0)
    assert.equal(opened.length, 0)
  } finally {
    stub.restore()
  }
})

test('有历史选择时点击按记忆跳到 live 页', () => {
  const stub = installWindowStub()
  try {
    writePreferredSelection({ agent: 'pi', scope: 'shared', profileKey: 'profile-a' })
    assert.equal(hasPreferredSelection(), true)
    const { router, calls } = installRouterStub()
    const { opened, open } = recordOpener()

    assert.equal(openLastWorkspace(router, { mode: 'web', open }), true)
    assert.equal(calls.length, 1)
    assert.equal(calls[0].name, 'workspace-live')
    assert.deepEqual(calls[0].query, {
      agent: 'pi',
      mode: 'web',
      scope: 'shared',
      profile: 'profile-a',
    })
    assert.equal(opened.length, 1)
    assert.equal(opened[0].target, '_blank')
    assert.equal(opened[0].features, 'noopener')
    const url = new URL(opened[0].url, 'http://example.test')
    assert.equal(url.pathname, '/agent-bridge/workspace/live')
    assert.equal(url.searchParams.get('agent'), 'pi')
    assert.equal(url.searchParams.get('scope'), 'shared')
    assert.equal(url.searchParams.get('profile'), 'profile-a')
  } finally {
    stub.restore()
  }
})

test('没有能力平面时查询串省略 profile', () => {
  assert.deepEqual(workspaceLiveQuery({ agent: 'dsh', scope: 'personal', profileKey: '', mode: 'web' }), {
    agent: 'dsh',
    mode: 'web',
    scope: 'personal',
  })
})

test('旧版记忆键也算历史选择', () => {
  const stub = installWindowStub({ [LEGACY_KEY]: 'profile-a' })
  try {
    assert.equal(hasPreferredSelection(), true)
  } finally {
    stub.restore()
  }
})

test('损坏的记忆不算历史选择，存储不可用也不可用', () => {
  const corrupted = installWindowStub({ [SELECTION_KEY]: '{not json' })
  try {
    assert.equal(hasPreferredSelection(), false)
  } finally {
    corrupted.restore()
  }
  const throwing = installWindowStub({}, { throws: true })
  try {
    assert.equal(hasPreferredSelection(), false)
  } finally {
    throwing.restore()
  }
})

test('缺少 agent 或字段类型错误的记忆不算历史选择', () => {
  for (const raw of [
    '{}',
    '[]',
    'null',
    '{"scope":"personal","profileKey":""}',
    '{"agent":""}',
    '{"agent":"   "}',
    '{"agent":"dsh","scope":"everyone"}',
    '{"agent":"dsh","scope":null}',
    '{"agent":"dsh","profileKey":42}',
  ]) {
    const stub = installWindowStub({ [SELECTION_KEY]: raw })
    try {
      assert.equal(hasPreferredSelection(), false, raw)
    } finally {
      stub.restore()
    }
  }
})

test('最小有效选择只要求非空 agent，scope 与 profileKey 可选', () => {
  for (const raw of [
    '{"agent":"dsh"}',
    '{"agent":"pi","scope":"shared"}',
    '{"agent":"dsh","scope":"personal","profileKey":""}',
  ]) {
    const stub = installWindowStub({ [SELECTION_KEY]: raw })
    try {
      assert.equal(hasPreferredSelection(), true, raw)
    } finally {
      stub.restore()
    }
  }
})

test('同一标签页写入记忆会通知订阅者，取消订阅后不再通知', () => {
  const stub = installWindowStub()
  try {
    let calls = 0
    const unsubscribe = subscribePreferredSelection(() => { calls += 1 })
    writePreferredSelection({ agent: 'dsh', scope: 'personal', profileKey: '' })
    assert.equal(calls, 1)
    assert.equal(hasPreferredSelection(), true)
    unsubscribe()
    writePreferredSelection({ agent: 'dsh', scope: 'personal', profileKey: 'profile-b' })
    assert.equal(calls, 1)
    assert.deepEqual(JSON.parse(stub.dump()[SELECTION_KEY]), {
      agent: 'dsh',
      scope: 'personal',
      profileKey: 'profile-b',
    })
  } finally {
    stub.restore()
  }
})

test('默认界面优先远程浏览器，远程浏览器不可用时回退网页终端', () => {
  assert.equal(defaultWorkspaceMode(null), 'browser')
  assert.equal(defaultWorkspaceMode(REMOTE_BROWSER_INSECURE_CONTEXT_REASON), 'terminal')
  // 无 window（Node/SSR）时无法判定为非安全上下文，默认远程浏览器。
  assert.equal(defaultWorkspaceMode(), 'browser')
})

test('默认界面按浏览器安全上下文选择远程浏览器或网页终端', () => {
  const secure = installWindowStub()
  try {
    assert.equal(defaultWorkspaceMode(), 'browser')
  } finally {
    secure.restore()
  }
  const insecure = installWindowStub({}, {
    isSecureContext: false,
    protocol: 'http:',
    hostname: '10.0.0.222',
  })
  try {
    assert.equal(defaultWorkspaceMode(), 'terminal')
  } finally {
    insecure.restore()
  }
  const localhost = installWindowStub({}, {
    isSecureContext: false,
    protocol: 'http:',
    hostname: 'localhost',
  })
  try {
    assert.equal(defaultWorkspaceMode(), 'browser')
  } finally {
    localhost.restore()
  }
})

test('快捷入口默认远程浏览器，远程浏览器不可用时按 Agent 能力回退', () => {
  for (const agent of ['dsh', 'pi', 'dshbot', 'orca'] as const) {
    assert.equal(defaultWorkspaceModeForAgent(agent, null), 'browser', agent)
    assert.equal(defaultWorkspaceModeForAgent(agent), 'browser', agent)
  }
  assert.equal(defaultWorkspaceModeForAgent('dsh', REMOTE_BROWSER_INSECURE_CONTEXT_REASON), 'terminal')
  assert.equal(defaultWorkspaceModeForAgent('pi', REMOTE_BROWSER_INSECURE_CONTEXT_REASON), 'terminal')
  // 终端不可用的 Agent 即使远程浏览器因安全上下文不可用，也仍回落远程浏览器。
  assert.equal(defaultWorkspaceModeForAgent('dshbot', REMOTE_BROWSER_INSECURE_CONTEXT_REASON), 'browser')
  assert.equal(defaultWorkspaceModeForAgent('orca', REMOTE_BROWSER_INSECURE_CONTEXT_REASON), 'browser')
})

test('快捷入口未显式指定 mode 时按记忆的 Agent 选择可用默认模式', () => {
  const stub = installWindowStub()
  try {
    writePreferredSelection({ agent: 'pi', scope: 'shared', profileKey: '' })
    const { router, calls } = installRouterStub()
    const { open } = recordOpener()
    assert.equal(openLastWorkspace(router, { open }), true)
    assert.equal(calls[0].query.mode, 'browser')
  } finally {
    stub.restore()
  }
})

test('非安全上下文下快捷入口按 Agent 能力回退网页终端或远程浏览器', () => {
  const stub = installWindowStub({}, {
    isSecureContext: false,
    protocol: 'http:',
    hostname: '10.0.0.222',
  })
  try {
    writePreferredSelection({ agent: 'dsh', scope: 'personal', profileKey: '' })
    const { router, calls } = installRouterStub()
    const { open } = recordOpener()
    assert.equal(openLastWorkspace(router, { open }), true)
    assert.equal(calls[0].query.mode, 'terminal')

    writePreferredSelection({ agent: 'orca', scope: 'personal', profileKey: '' })
    assert.equal(openLastWorkspace(router, { open }), true)
    assert.equal(calls[1].query.mode, 'browser')
  } finally {
    stub.restore()
  }
})

test('显式打开工作台复用同一套参数拼接', () => {
  const { router, calls } = installRouterStub()
  const { opened, open } = recordOpener()
  openWorkspaceLive(router, { agent: 'dsh', scope: 'personal', profileKey: '', mode: 'terminal' }, open)
  assert.deepEqual(calls[0], {
    name: 'workspace-live',
    query: { agent: 'dsh', mode: 'terminal', scope: 'personal' },
  })
  assert.equal(opened[0].features, 'noopener')
})
