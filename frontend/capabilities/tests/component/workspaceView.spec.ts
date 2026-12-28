import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

import { api } from '../../src/api/client'
import type { WorkspaceAgent, WorkspaceAgentDescriptor, WorkspaceScope } from '../../src/api/types'
import WorkspaceView from '../../src/views/workspace/WorkspaceView.vue'

const SELECTION_KEY = 'agent-bridge:dsh-workspace:selection'
const MODE_LABELS = ['Web 工作台', '网页终端']

const NORMAL_UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36'
const ISOLATED_UA = `${NORMAL_UA} AgentBridgeClient/1.0`

function setIsolatedClient(enabled: boolean) {
  Object.defineProperty(window.navigator, 'userAgent', {
    configurable: true,
    value: enabled ? ISOLATED_UA : NORMAL_UA,
  })
}

function mockClipboard() {
  const writeText = vi.fn().mockResolvedValue(undefined)
  Object.defineProperty(window.navigator, 'clipboard', {
    configurable: true,
    value: { writeText },
  })
  return writeText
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

function defaultAgents(): WorkspaceAgentDescriptor[] {
  return [descriptor('dsh'), descriptor('pi'), descriptor('dshbot'), descriptor('orca')]
}

function setBrowserContext(url: string, secure: boolean) {
  const win = window as any
  win.happyDOM?.setURL?.(url)
  Object.defineProperty(window, 'isSecureContext', { configurable: true, value: secure })
}

function rememberSelection(agent: WorkspaceAgent, scope: WorkspaceScope = 'personal') {
  localStorage.setItem(SELECTION_KEY, JSON.stringify({ agent, scope, profileKey: '' }))
}

async function mountView() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/workspace', name: 'workspace', component: { template: '<div />' } },
      { path: '/workspace/live', name: 'workspace-live', component: { template: '<div />' } },
    ],
  })
  await router.push('/workspace')
  await router.isReady()
  const wrapper = mount(WorkspaceView, { global: { plugins: [router] } })
  await flushPromises()
  return wrapper
}

function modeButton(wrapper: Awaited<ReturnType<typeof mountView>>, label: string) {
  const button = wrapper.findAll('button').find(item => item.text() === label)
  if (!button) throw new Error(`找不到模式按钮：${label}`)
  return button
}

function modeButtonLabels(wrapper: Awaited<ReturnType<typeof mountView>>): string[] {
  return wrapper.findAll('button')
    .map(item => item.text())
    .filter(label => MODE_LABELS.includes(label))
}

describe('WorkspaceView 组件渲染', () => {
  beforeEach(() => {
    localStorage.clear()
    setBrowserContext('https://bridge.example/workspace', true)
    setIsolatedClient(false)
    Object.defineProperty(window, 'CSS', {
      configurable: true,
      value: { supports: () => true },
    })
    vi.spyOn(api, 'listWorkspaceAgents').mockResolvedValue(defaultAgents())
    vi.spyOn(api, 'getDshMergeStatus').mockResolvedValue({ state: 'unified' })
    vi.spyOn(api, 'listProfiles').mockResolvedValue([])
    vi.spyOn(api, 'getDshRuntimeStatus').mockResolvedValue({
      agent: 'dsh',
      user_id: 'user-1',
      scope: 'personal',
      group_key: null,
      linux_user: 'user-1',
      config_dir: '/tmp/config',
      status: 'stopped',
      profile_key: null,
      last_access_at: null,
      idle_minutes: 0,
    } as any)
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('普通浏览器默认使用个人终端，选中 Web 可复制直达链接', async () => {
    const writeText = mockClipboard()
    vi.spyOn(api, 'createWorkspaceClientHandoff').mockResolvedValue({
      handoff_path: '/agent-client/bootstrap?ticket=t1',
      handoff_url: 'https://bridge.example/agent-client/bootstrap?ticket=t1',
      expires_in_seconds: 300,
    })
    const wrapper = await mountView()

    expect(modeButtonLabels(wrapper)).toEqual(MODE_LABELS)
    expect(modeButton(wrapper, '网页终端').attributes('aria-pressed')).toBe('true')
    expect(modeButton(wrapper, 'Web 工作台').attributes('aria-pressed')).toBe('false')
    expect(modeButton(wrapper, 'Web 工作台').attributes('disabled')).toBeUndefined()
    expect(wrapper.find('#workspace-web-unavailable').exists()).toBe(false)
    const downloadLink = wrapper.find('a[href="/api/v1/agent-workspace/client/download"]')
    expect(downloadLink.exists()).toBe(true)
    expect(downloadLink.attributes('download')).toBe('AgentBridgeClient-win32-x64.exe')
    expect(downloadLink.attributes('aria-label')).toContain('智能中枢 Agent 客户端')

    await modeButton(wrapper, 'Web 工作台').trigger('click')
    await flushPromises()
    expect(modeButton(wrapper, 'Web 工作台').attributes('aria-pressed')).toBe('true')
    expect(wrapper.text()).toContain('Web 工作台需在专用隔离客户端中打开')
    expect(wrapper.text()).toContain('Ctrl+V')
    const copyButton = wrapper.findAll('button').find(item => item.text().includes('复制隔离客户端链接'))
    expect(copyButton).toBeDefined()
    await copyButton!.trigger('click')
    await flushPromises()
    expect(api.createWorkspaceClientHandoff).toHaveBeenCalledWith({
      agent: 'dsh',
      scope: 'personal',
      profile_key: null,
    })
    expect(writeText).toHaveBeenCalledWith('https://bridge.example/agent-client/bootstrap?ticket=t1')
    expect(wrapper.text()).toContain('已复制直达链接（5 分钟内有效），切换到隔离客户端即可自动打开')
  })

  it('隔离客户端内默认选中 Web 工作台并直接进入', async () => {
    setIsolatedClient(true)
    const wrapper = await mountView()

    expect(modeButton(wrapper, 'Web 工作台').attributes('aria-pressed')).toBe('true')
    expect(modeButton(wrapper, '网页终端').attributes('aria-pressed')).toBe('false')
    expect(modeButton(wrapper, 'Web 工作台').attributes('disabled')).toBeUndefined()
    const enter = wrapper.findAll('button').find(item => item.text().includes('进入 DeepSeek Harness'))
    expect(enter).toBeDefined()
    expect(enter!.attributes('disabled')).toBeUndefined()
    expect(wrapper.text()).not.toContain('复制隔离客户端链接')
  })


  it.each(['orca', 'dshbot'] as const)('%s 独立 Web 在普通浏览器引导至隔离客户端', async agent => {
    rememberSelection(agent)
    const wrapper = await mountView()
    expect(modeButton(wrapper, '网页终端').attributes('disabled')).toBeDefined()
    expect(modeButton(wrapper, 'Web 工作台').attributes('aria-pressed')).toBe('true')
    expect(wrapper.text()).toContain('复制隔离客户端链接')
  })

  it('切换 Agent、范围或能力平面时清空已复制直达链接提示', async () => {
    mockClipboard()
    vi.spyOn(api, 'listProfiles').mockResolvedValue([
      {
        profile_key: 'prof-a',
        name: '能力平面 A',
        description: '',
        status: 'active',
      } as any,
    ])
    vi.spyOn(api, 'createWorkspaceClientHandoff').mockResolvedValue({
      handoff_path: '/agent-client/bootstrap?ticket=t1',
      handoff_url: 'https://bridge.example/agent-client/bootstrap?ticket=t1',
      expires_in_seconds: 300,
    })
    const wrapper = await mountView()
    await modeButton(wrapper, 'Web 工作台').trigger('click')
    await flushPromises()
    const copyButton = () => wrapper.findAll('button').find(item => item.text().includes('复制隔离客户端链接'))!

    // 复制后切换 scope 清空 copyNotice
    await copyButton().trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('已复制直达链接')
    await wrapper.find('input[name="workspace-scope"][value="shared"]').setValue(true)
    await flushPromises()
    expect(wrapper.text()).not.toContain('已复制直达链接')

    // 复制后切换 selectedProfile 清空 copyNotice
    await copyButton().trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('已复制直达链接')
    await wrapper.find('input[name="workspace-profile"][value="prof-a"]').setValue(true)
    await flushPromises()
    expect(wrapper.text()).not.toContain('已复制直达链接')

    // 复制后切换 agent 清空 copyNotice
    await copyButton().trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('已复制直达链接')
    await wrapper.find('input[name="workspace-agent"][value="pi"]').setValue(true)
    await flushPromises()
    expect(wrapper.text()).not.toContain('已复制直达链接')
  })
})
