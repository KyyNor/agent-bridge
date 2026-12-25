import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

import { api } from '../../src/api/client'
import type { WorkspaceAgent, WorkspaceAgentDescriptor } from '../../src/api/types'
import WorkspaceLiveView from '../../src/views/workspace/WorkspaceLiveView.vue'

vi.mock('../../src/components/dsh/WorkspaceTerminal.vue', () => ({
  default: { template: '<div data-testid="terminal" />' },
}))
vi.mock('../../src/components/dsh/WorkspaceFiles.vue', () => ({
  default: { template: '<div />' },
}))


const NORMAL_UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36'
const ISOLATED_UA = `${NORMAL_UA} AgentBridgeClient/1.0`

function setIsolatedClient(enabled: boolean) {
  Object.defineProperty(window.navigator, 'userAgent', {
    configurable: true,
    value: enabled ? ISOLATED_UA : NORMAL_UA,
  })
}

function descriptor(agent: WorkspaceAgent, overrides: Partial<WorkspaceAgentDescriptor> = {}): WorkspaceAgentDescriptor {
  return {
    agent,
    display_name: {
      dsh: 'DeepSeek Harness',
      pi: 'Pi Agent',
      dshbot: 'DSH Bots',
      orca: 'Orca',
    }[agent],
    workspace_url: `/agent-workspace-${agent}/`,
    shared_workspace_url: `/agent-workspace-${agent}-shared/`,
    supports_shared: true,
    supports_terminal: agent === 'dsh' || agent === 'pi',
    supports_browser: true,
    browser_available: true,
    browser_unavailable_reason: '',
    ...overrides,
  }
}

function setBrowserContext(url: string, secure: boolean) {
  const win = window as any
  win.happyDOM?.setURL?.(url)
  Object.defineProperty(window, 'isSecureContext', { configurable: true, value: secure })
}

async function mountLive(query: string) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/workspace', name: 'workspace', component: { template: '<div />' } },
      { path: '/workspace/live', name: 'workspace-live', component: WorkspaceLiveView },
    ],
  })
  await router.push(`/workspace/live?${query}`)
  await router.isReady()
  const wrapper = mount(WorkspaceLiveView, { global: { plugins: [router] } })
  await flushPromises()
  return { wrapper, router }
}

async function startChosenDirectory(wrapper: Awaited<ReturnType<typeof mountLive>>['wrapper']) {
  const start = wrapper.findAll('button').find(item => item.text() === '在此目录启动')
  expect(start).toBeDefined()
  expect(start!.attributes('disabled')).toBeUndefined()
  await start!.trigger('click')
  await flushPromises()
}

describe('WorkspaceLiveView 缺省模式解析', () => {
  beforeEach(() => {
    localStorage.clear()
    setBrowserContext('https://bridge.example/workspace', true)
    setIsolatedClient(false)
    Object.defineProperty(window, 'CSS', {
      configurable: true,
      value: { supports: () => true },
    })
    vi.spyOn(api, 'listWorkspaceAgents').mockResolvedValue([
      descriptor('dsh', { browser_available: false, browser_unavailable_reason: 'Docker 不可用' }),
      descriptor('orca', { browser_available: false, browser_unavailable_reason: 'Docker 不可用' }),
    ])
    vi.spyOn(api, 'browseTerminalDirectories').mockResolvedValue({
      root: '/home/demo',
      path: '/home/demo',
      parent: null,
      entries: [],
      truncated: false,
    } as any)
    vi.spyOn(api, 'startBrowserSession').mockResolvedValue({ browser_url: '/agent-browser/' } as any)
    vi.spyOn(api, 'startTerminal').mockResolvedValue({} as any)
    vi.spyOn(api, 'authorizeDshWorkspace').mockResolvedValue({} as any)
    vi.spyOn(api, 'getDshRuntimeStatus').mockResolvedValue({ status: 'stopped' } as any)
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('缺省 mode 且远程浏览器不可用时回退网页终端，不调用远程浏览器会话', async () => {
    const { wrapper } = await mountLive('agent=dsh&scope=personal')
    expect(api.listWorkspaceAgents).toHaveBeenCalled()
    expect(api.startBrowserSession).not.toHaveBeenCalled()
    expect(api.browseTerminalDirectories).toHaveBeenCalledWith('dsh', undefined)
    expect(wrapper.text()).toContain('选择终端启动目录')
  })

  it('记忆 scope=shared 回退网页终端时收敛为个人范围并同步 URL，选完目录可正常启动', async () => {
    const { wrapper, router } = await mountLive('agent=dsh&scope=shared')
    expect(router.currentRoute.value.query.scope).toBe('personal')
    expect(api.browseTerminalDirectories).toHaveBeenCalledWith('dsh', undefined)
    expect(wrapper.text()).toContain('选择终端启动目录')
    await startChosenDirectory(wrapper)
    expect(api.startTerminal).toHaveBeenCalledWith('dsh', '/home/demo', null)
    expect(wrapper.text()).not.toContain('网页终端目前仅支持个人范围')
    expect(wrapper.find('[data-testid="terminal"]').exists()).toBe(true)
  })

  it('浏览器启动失败后改用网页终端时也把 shared 收敛为 personal 并同步 URL', async () => {
    vi.mocked(api.listWorkspaceAgents).mockResolvedValue([descriptor('dsh')])
    vi.mocked(api.startBrowserSession).mockRejectedValue(new Error('容器启动失败'))
    const { wrapper, router } = await mountLive('agent=dsh&scope=shared')
    expect(api.startBrowserSession).toHaveBeenCalledWith('dsh', 'shared', null)
    expect(wrapper.text()).toContain('改用网页终端')
    const fallback = wrapper.findAll('button').find(item => item.text() === '改用网页终端')
    expect(fallback).toBeDefined()
    await fallback!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.scope).toBe('personal')
    expect(wrapper.text()).toContain('选择终端启动目录')
    await startChosenDirectory(wrapper)
    expect(api.startTerminal).toHaveBeenCalledWith('dsh', '/home/demo', null)
    expect(wrapper.text()).not.toContain('网页终端目前仅支持个人范围')
  })

  it('显式 mode=terminal 且 scope=shared 也收敛为 personal', async () => {
    const { wrapper, router } = await mountLive('agent=dsh&scope=shared&mode=terminal')
    expect(router.currentRoute.value.query.scope).toBe('personal')
    expect(wrapper.text()).toContain('选择终端启动目录')
    await startChosenDirectory(wrapper)
    expect(api.startTerminal).toHaveBeenCalledWith('dsh', '/home/demo', null)
    expect(wrapper.text()).not.toContain('网页终端目前仅支持个人范围')
  })

  it('缺省 mode 且远程浏览器与网页终端均不可用时展示明确错误与返回入口', async () => {
    setBrowserContext('http://10.0.0.222/workspace', false)
    const { wrapper } = await mountLive('agent=orca&scope=personal')
    expect(api.startBrowserSession).not.toHaveBeenCalled()
    expect(api.startTerminal).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('当前没有可用的工作台界面')
    expect(wrapper.text()).toContain('Orca 暂不支持网页终端')
    expect(wrapper.text()).toContain('返回工作台入口')
  })

  it('缺省 mode 且安全上下文远程浏览器可用时启动浏览器会话', async () => {
    vi.mocked(api.listWorkspaceAgents).mockResolvedValue([descriptor('dsh')])
    const replace = vi.fn()
    const originalLocation = window.location
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, replace },
    })
    try {
      await mountLive('agent=dsh&scope=personal')
      expect(api.startBrowserSession).toHaveBeenCalledWith('dsh', 'personal', null)
      expect(replace).toHaveBeenCalledWith('/agent-browser/')
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: originalLocation })
    }
  })

  it('显式 mode=web 在普通浏览器内拒绝调用 authorize 并提示使用隔离客户端', async () => {
    const { wrapper } = await mountLive('agent=dsh&scope=personal&mode=web')
    expect(api.authorizeDshWorkspace).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('专用隔离客户端')
    expect(wrapper.text()).toContain('返回工作台入口')
  })

  it('隔离客户端内显式 mode=web 直接授权并进入工作台', async () => {
    setIsolatedClient(true)
    vi.mocked(api.authorizeDshWorkspace).mockResolvedValue({
      workspace_url: '/agent-workspace/',
      profile_key: 'safe',
    } as any)
    const { wrapper } = await mountLive('agent=dsh&scope=personal&mode=web&profile=safe')
    expect(api.authorizeDshWorkspace).toHaveBeenCalledWith('safe', 'personal', 'dsh', 'web')
    expect(wrapper.find('iframe').exists()).toBe(true)
    expect(wrapper.find('iframe').attributes('src')).toBe('/agent-workspace/')
  })
})
