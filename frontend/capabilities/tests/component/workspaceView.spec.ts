import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

import { api } from '../../src/api/client'
import type { WorkspaceAgent, WorkspaceAgentDescriptor, WorkspaceScope } from '../../src/api/types'
import WorkspaceView from '../../src/views/workspace/WorkspaceView.vue'

const SELECTION_KEY = 'agent-bridge:dsh-workspace:selection'
const MODE_LABELS = ['远程浏览器', 'Web 工作台', '网页终端']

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
    supports_browser: true,
    browser_available: true,
    browser_unavailable_reason: '',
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
    vi.spyOn(api, 'getBrowserPreferences').mockResolvedValue({
      resolution: '1600x900',
      options: ['auto', '1280x720', '1600x900', '1920x1080'],
      default_resolution: '1600x900',
      runtime_location: 'local',
      runtime_options: ['local', 'remote'],
      default_runtime_location: 'local',
      remote_configured: false,
      remote_unavailable_reason: '管理员尚未配置远程容器运行时：SSH 目标',
    })
    vi.spyOn(api, 'saveBrowserPreferences').mockImplementation(async updates => ({
      resolution: updates.resolution ?? '1600x900',
      options: ['auto', '1280x720', '1600x900', '1920x1080'],
      default_resolution: '1600x900',
      runtime_location: updates.runtime_location ?? 'local',
      runtime_options: ['local', 'remote'],
      default_runtime_location: 'local',
      remote_configured: updates.runtime_location === 'remote',
      remote_unavailable_reason: '',
    }))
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

  it('按远程浏览器 → Web 工作台 → 网页终端渲染，默认选中远程浏览器；普通浏览器选中 Web 改为复制直达链接', async () => {
    const writeText = mockClipboard()
    vi.spyOn(api, 'createWorkspaceClientHandoff').mockResolvedValue({
      handoff_path: '/agent-client/bootstrap?ticket=t1',
      handoff_url: 'https://bridge.example/agent-client/bootstrap?ticket=t1',
      expires_in_seconds: 300,
    })
    const wrapper = await mountView()

    expect(modeButtonLabels(wrapper)).toEqual(['远程浏览器', 'Web 工作台', '网页终端'])
    expect(modeButton(wrapper, '远程浏览器').attributes('aria-pressed')).toBe('true')
    expect(modeButton(wrapper, '网页终端').attributes('aria-pressed')).toBe('false')
    expect(modeButton(wrapper, 'Web 工作台').attributes('aria-pressed')).toBe('false')
    expect(modeButton(wrapper, 'Web 工作台').attributes('disabled')).toBeUndefined()
    expect(modeButton(wrapper, '远程浏览器').attributes('disabled')).toBeUndefined()
    expect(wrapper.find('#workspace-web-unavailable').exists()).toBe(false)
    const downloadLink = wrapper.find('a[href="/api/v1/agent-workspace/client/download"]')
    expect(downloadLink.exists()).toBe(true)
    expect(downloadLink.attributes('download')).toBe('AgentBridgeClient-win32-x64.zip')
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
    expect(modeButton(wrapper, '远程浏览器').attributes('aria-pressed')).toBe('false')
    expect(modeButton(wrapper, '网页终端').attributes('aria-pressed')).toBe('false')
    expect(modeButton(wrapper, 'Web 工作台').attributes('disabled')).toBeUndefined()
    const enter = wrapper.findAll('button').find(item => item.text().includes('进入 DeepSeek Harness'))
    expect(enter).toBeDefined()
    expect(enter!.attributes('disabled')).toBeUndefined()
    expect(wrapper.text()).not.toContain('复制隔离客户端链接')
  })

  it('远程浏览器按钮右侧设置段打开运行位置与分辨率面板并按账号保存偏好', async () => {
    const wrapper = await mountView()
    const browserButton = modeButton(wrapper, '远程浏览器')
    const settingsButton = wrapper.find('button[aria-label="远程浏览器设置"]')
    expect(settingsButton.exists()).toBe(true)
    expect(settingsButton.attributes('aria-haspopup')).toBe('dialog')
    expect(browserButton.attributes('aria-pressed')).toBe('true')
    // 设置段紧贴浏览器按钮，位于同一分段胶囊容器内。
    expect(browserButton.element.parentElement?.contains(settingsButton.element)).toBe(true)

    await settingsButton.trigger('click')
    const dialog = wrapper.find('[role="dialog"][aria-label="远程浏览器设置"]')
    expect(dialog.exists()).toBe(true)

    const locationRadios = dialog.findAll('input[name="workspace-browser-runtime-location"]')
    expect(locationRadios.map(item => item.attributes('value'))).toEqual(['local', 'remote'])
    expect((locationRadios[0].element as HTMLInputElement).checked).toBe(true)
    // 管理员尚未配置远程参数时，远程选项禁用并显示原因。
    expect(locationRadios[1].attributes('disabled')).toBeDefined()
    expect(dialog.text()).toContain('管理员尚未配置远程容器运行时')

    const resolutionRadios = dialog.findAll('input[name="workspace-browser-resolution"]')
    expect(resolutionRadios.map(item => item.attributes('value'))).toEqual(['auto', '1280x720', '1600x900', '1920x1080'])
    expect((resolutionRadios[2].element as HTMLInputElement).checked).toBe(true)
    expect(dialog.text()).toContain('自适应')
    expect(dialog.text()).toContain('下次启动')
    expect(dialog.text()).toContain('重建')
    expect(dialog.text()).toContain('不迁移容器数据')

    await resolutionRadios[0].setValue(true)
    await flushPromises()
    expect(api.saveBrowserPreferences).toHaveBeenCalledWith({ resolution: 'auto' })
    expect(dialog.text()).toContain('已保存')
    expect((resolutionRadios[0].element as HTMLInputElement).checked).toBe(true)
  })

  it('管理员配置远程运行时后可在设置面板切换运行位置并提示下次启动重建', async () => {
    vi.mocked(api.getBrowserPreferences).mockResolvedValue({
      resolution: '1600x900',
      options: ['auto', '1280x720', '1600x900', '1920x1080'],
      default_resolution: '1600x900',
      runtime_location: 'local',
      runtime_options: ['local', 'remote'],
      default_runtime_location: 'local',
      remote_configured: true,
      remote_unavailable_reason: '',
    })
    vi.mocked(api.saveBrowserPreferences).mockImplementation(async updates => ({
      resolution: updates.resolution ?? '1600x900',
      options: ['auto', '1280x720', '1600x900', '1920x1080'],
      default_resolution: '1600x900',
      runtime_location: updates.runtime_location ?? 'local',
      runtime_options: ['local', 'remote'],
      default_runtime_location: 'local',
      remote_configured: true,
      remote_unavailable_reason: '',
    }))
    const wrapper = await mountView()
    await wrapper.find('button[aria-label="远程浏览器设置"]').trigger('click')
    const dialog = wrapper.find('[role="dialog"][aria-label="远程浏览器设置"]')
    const locationRadios = dialog.findAll('input[name="workspace-browser-runtime-location"]')
    expect(locationRadios[1].attributes('disabled')).toBeUndefined()
    expect(dialog.text()).toContain('远程')

    await locationRadios[1].setValue(true)
    await flushPromises()
    expect(api.saveBrowserPreferences).toHaveBeenCalledWith({ runtime_location: 'remote' })
    expect(dialog.text()).toContain('已保存')
    expect(dialog.text()).toContain('按新运行位置重建')
    expect((locationRadios[1].element as HTMLInputElement).checked).toBe(true)
  })

  it('远程浏览器后端不可用时默认回退网页终端并展示远程浏览器原因', async () => {
    vi.mocked(api.listWorkspaceAgents).mockResolvedValue(
      defaultAgents().map(item => ({
        ...item,
        browser_available: false,
        browser_unavailable_reason: 'Docker 不可用',
      })),
    )
    const wrapper = await mountView()

    expect(modeButtonLabels(wrapper)).toEqual(['远程浏览器', 'Web 工作台', '网页终端'])
    expect(modeButton(wrapper, '网页终端').attributes('aria-pressed')).toBe('true')
    expect(modeButton(wrapper, '远程浏览器').attributes('aria-pressed')).toBe('false')
    expect(modeButton(wrapper, '远程浏览器').attributes('disabled')).toBeDefined()
    expect(wrapper.find('#workspace-browser-unavailable').text()).toContain('Docker 不可用')
    // 普通浏览器下 Web 卡片仍可选中（复制直达链接）。
    expect(modeButton(wrapper, 'Web 工作台').attributes('disabled')).toBeUndefined()
  })

  it('HTTP 非本机访问不再因客户端安全上下文禁用远程浏览器，默认仍选中远程浏览器', async () => {
    setBrowserContext('http://10.0.0.222/workspace', false)
    const wrapper = await mountView()

    expect(modeButton(wrapper, '远程浏览器').attributes('aria-pressed')).toBe('true')
    expect(modeButton(wrapper, '远程浏览器').attributes('disabled')).toBeUndefined()
  })

  it('不支持终端的 Agent 在远程浏览器可用时默认选中远程浏览器并禁用网页终端', async () => {
    rememberSelection('orca')
    const wrapper = await mountView()

    expect(modeButton(wrapper, '远程浏览器').attributes('aria-pressed')).toBe('true')
    expect(modeButton(wrapper, '网页终端').attributes('disabled')).toBeDefined()
    expect(wrapper.find('#workspace-terminal-unavailable').text()).toContain('Orca 暂不支持网页终端')
  })

  it('远程浏览器与终端均不可用时普通浏览器默认回落选中 Web 卡片并展示复制直达链接按钮', async () => {
    rememberSelection('dshbot')
    setBrowserContext('http://10.0.0.222/workspace', false)
    vi.mocked(api.listWorkspaceAgents).mockResolvedValue(
      defaultAgents().map(item => item.agent === 'dshbot'
        ? { ...item, browser_available: false, browser_unavailable_reason: 'Docker 不可用' }
        : item),
    )
    const wrapper = await mountView()

    expect(modeButtonLabels(wrapper)).toEqual(['远程浏览器', 'Web 工作台', '网页终端'])
    expect(modeButton(wrapper, '远程浏览器').attributes('disabled')).toBeDefined()
    expect(modeButton(wrapper, '网页终端').attributes('disabled')).toBeDefined()
    expect(modeButton(wrapper, 'Web 工作台').attributes('disabled')).toBeUndefined()
    // 无远程浏览器且不支持终端时直接落到 Web 卡片，主按钮为「复制隔离客户端链接」。
    expect(modeButton(wrapper, '远程浏览器').attributes('aria-pressed')).toBe('false')
    expect(modeButton(wrapper, '网页终端').attributes('aria-pressed')).toBe('false')
    expect(modeButton(wrapper, 'Web 工作台').attributes('aria-pressed')).toBe('true')
    const copyButton = wrapper.findAll('button').find(item => item.text().includes('复制隔离客户端链接'))
    expect(copyButton).toBeDefined()
    expect(copyButton!.attributes('disabled')).toBeUndefined()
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
