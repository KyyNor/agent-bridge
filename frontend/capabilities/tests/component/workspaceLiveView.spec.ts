import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

import { api } from '../../src/api/client'
import type { WorkspaceAgent, WorkspaceAgentDescriptor } from '../../src/api/types'
import WorkspaceLiveView from '../../src/views/workspace/WorkspaceLiveView.vue'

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

describe('WorkspaceLiveView 缺省模式解析', () => {
  beforeEach(() => {
    localStorage.clear()
    setBrowserContext('https://bridge.example/workspace', true)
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
})
