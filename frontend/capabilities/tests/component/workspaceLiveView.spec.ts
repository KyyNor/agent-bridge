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
      descriptor('dsh'),
      descriptor('orca'),
    ])
    vi.spyOn(api, 'browseTerminalDirectories').mockResolvedValue({
      root: '/home/demo',
      path: '/home/demo',
      parent: null,
      entries: [],
      truncated: false,
    } as any)
    vi.spyOn(api, 'startTerminal').mockResolvedValue({} as any)
    vi.spyOn(api, 'authorizeDshWorkspace').mockResolvedValue({} as any)
    vi.spyOn(api, 'getDshRuntimeStatus').mockResolvedValue({ status: 'stopped' } as any)
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('个人入口缺省模式进入目录选择，不预启动终端', async () => {
    const { wrapper } = await mountLive('agent=dsh&scope=personal')
    expect(api.listWorkspaceAgents).toHaveBeenCalled()
    expect(api.browseTerminalDirectories).toHaveBeenCalledWith('dsh', undefined)
    expect(wrapper.text()).toContain('选择终端启动目录')
  })

  it('小组快捷入口保留范围并引导隔离客户端', async () => {
    const { wrapper, router } = await mountLive('agent=dsh&scope=shared&profile=safe')
    expect(wrapper.text()).toContain('专用隔离客户端')
    expect(api.startTerminal).not.toHaveBeenCalled()
    expect(api.authorizeDshWorkspace).not.toHaveBeenCalled()
    await wrapper.findAll('button').find(item => item.text() === '返回工作台入口')!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ agent: 'dsh', scope: 'shared', profile: 'safe', mode: 'web' })
  })

  it('旧 mode=browser 显示退役提示且不触发运行时', async () => {
    const { wrapper } = await mountLive('agent=orca&scope=shared&mode=browser')
    expect(wrapper.text()).toContain('远程浏览器已下线')
    expect(wrapper.text()).toContain('返回工作台入口')
    expect(api.listWorkspaceAgents).not.toHaveBeenCalled()
    expect(api.authorizeDshWorkspace).not.toHaveBeenCalled()
    expect(api.startTerminal).not.toHaveBeenCalled()
  })


  it('显式 mode=terminal 且 scope=shared 也收敛为 personal', async () => {
    const { wrapper, router } = await mountLive('agent=dsh&scope=shared&mode=terminal')
    expect(router.currentRoute.value.query.scope).toBe('personal')
    expect(wrapper.text()).toContain('选择终端启动目录')
    await startChosenDirectory(wrapper)
    expect(api.startTerminal).toHaveBeenCalledWith('dsh', '/home/demo', null)
    expect(wrapper.text()).not.toContain('网页终端目前仅支持个人范围')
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
