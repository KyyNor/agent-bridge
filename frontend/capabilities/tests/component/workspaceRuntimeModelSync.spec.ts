import { mount } from '@vue/test-utils'
import WorkspaceRuntimePanel from '../../src/views/settings/workspace/WorkspaceRuntimePanel.vue'
import { WORKSPACE_RUNTIME_KEY } from '../../src/views/settings/workspace/workspaceRuntimeContext'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { DshRuntimeConfig, WorkspaceModelSyncResult } from '../../src/api/types'

const mockApi = vi.hoisted(() => ({
  getDshRuntimeConfig: vi.fn(),
  getKettuVersion: vi.fn(),
  saveDshRuntimeConfig: vi.fn(),
  fetchDshRuntimeModels: vi.fn(),
  syncDshRuntimeModels: vi.fn(),
}))

vi.mock('../../src/api/client', () => ({ api: mockApi }))

import { useWorkspaceRuntimeSettings } from '../../src/views/settings/workspace/useWorkspaceRuntimeSettings'

function makeConfig(overrides: Partial<DshRuntimeConfig> = {}): DshRuntimeConfig {
  return {
    web_command: 'dsh web {patch} --port {port}',
    pi_web_command: 'pi-web --port {port}',
    orca_command: 'orca-ide serve --port {port}',
    kettu_command: 'kettu run',
    kettu_enabled: true,
    idle_timeout_minutes: 720,
    client_session_ttl_minutes: 720,
    base_url: 'https://litellm.example/v1',
    resolved_base_url: 'https://litellm.example/v1',
    base_url_source: 'global',
    model_configs: [{ id: 'model-a', context_window: 128000, max_tokens: 8192, supports_vision: false }],
    default_model: 'model-a',
    ai_vision_enabled: false,
    ai_vision_url: '',
    ai_vision_email: '',
    ai_vision_password_set: false,
    ai_vision_space_id: '',
    ai_vision_collection_mode: 'full',
    model_sync_enabled: true,
    model_sync_interval_minutes: 10,
    model_sync_api_key_set: false,
    model_sync_last_run_at: '',
    model_sync_last_success_at: '',
    model_sync_last_error: '',
    model_sync_last_summary: { added: 0, removed: 0, total: 1, changed: false },
    updated_at: null,
    edit_token: 'token-1',
    ...overrides,
  }
}

function makeSyncResult(config: DshRuntimeConfig, overrides: Partial<WorkspaceModelSyncResult> = {}): WorkspaceModelSyncResult {
  return {
    status: 'succeeded',
    changed: false,
    added: 0,
    removed: 0,
    total: 1,
    last_run_at: '2026-12-25T00:00:00Z',
    last_success_at: '2026-12-25T00:00:00Z',
    last_error: '',
    last_summary: { added: 0, removed: 0, total: 1, changed: false },
    config,
    ...overrides,
  }
}

async function mountContext(initial: DshRuntimeConfig = makeConfig()) {
  mockApi.getDshRuntimeConfig.mockResolvedValue(initial)
  const ctx = useWorkspaceRuntimeSettings()
  await ctx.loadRuntimeConfig()
  return ctx
}

beforeEach(() => {
  vi.clearAllMocks()
})

it('回显隔离客户端登录有效期，拒绝越界和小数，保存有效分钟数', async () => {
  const ctx = await mountContext(makeConfig({ client_session_ttl_minutes: 90 }))
  const wrapper = mount(WorkspaceRuntimePanel, { global: { provide: { [WORKSPACE_RUNTIME_KEY]: ctx } } })
  const input = wrapper.get<HTMLInputElement>('#workspace-client-session-ttl')
  expect(input.element.value).toBe('90')
  expect(wrapper.text()).toContain('新兑换的直达链接')
  for (const value of ['14', '15.5', '43201', '']) {
    await input.setValue(value)
    expect(wrapper.text()).toContain('请输入 15 至 43200 之间的整数')
    expect(ctx.clientSessionTtlValid).toBe(false)
    expect(await ctx.saveRuntimeConfig()).toBe(false)
  }
  expect(mockApi.saveDshRuntimeConfig).not.toHaveBeenCalled()
  for (const minutes of [15, 43200]) {
    await input.setValue(String(minutes))
    expect(ctx.runtimeDirty).toBe(true)
    mockApi.saveDshRuntimeConfig.mockResolvedValue(makeConfig({ client_session_ttl_minutes: minutes }))
    expect(await ctx.saveRuntimeConfig()).toBe(true)
    expect(mockApi.saveDshRuntimeConfig).toHaveBeenLastCalledWith(expect.objectContaining({
      client_session_ttl_minutes: minutes,
    }))
    expect(ctx.runtimeDirty).toBe(false)
  }
  wrapper.unmount()
})

describe('工作台运行配置立即同步', () => {
  it('表单有未保存的专用 Key 时先保存再同步，并刷新编辑令牌与 Key 状态', async () => {
    const ctx = await mountContext()
    const saved = makeConfig({ edit_token: 'token-2', model_sync_api_key_set: true })
    const order: string[] = []
    mockApi.saveDshRuntimeConfig.mockImplementation(async () => {
      order.push('save')
      return saved
    })
    mockApi.syncDshRuntimeModels.mockImplementation(async () => {
      order.push('sync')
      return makeSyncResult(saved)
    })

    ctx.state.modelSyncApiKey = 'sync-secret'
    expect(ctx.runtimeDirty).toBe(true)

    await ctx.syncModelsNow()

    expect(order).toEqual(['save', 'sync'])
    expect(mockApi.saveDshRuntimeConfig).toHaveBeenCalledTimes(1)
    const payload = mockApi.saveDshRuntimeConfig.mock.calls[0][0]
    expect(payload.model_sync_api_key).toBe('sync-secret')
    expect(payload.expected_edit_token).toBe('token-1')
    expect(ctx.state.runtimeConfig?.edit_token).toBe('token-2')
    expect(ctx.state.runtimeConfig?.model_sync_api_key_set).toBe(true)
    expect(ctx.state.modelSyncApiKey).toBe('')
    expect(ctx.runtimeDirty).toBe(false)
    expect(ctx.state.modelSyncMessage).toBe('同步完成，模型目录无变化')
    expect(ctx.state.modelSyncError).toBe('')
  })

  it('表单有未保存的 Base URL 时先保存再同步', async () => {
    const ctx = await mountContext()
    const saved = makeConfig({ base_url: 'https://new.example/v1', edit_token: 'token-2' })
    mockApi.saveDshRuntimeConfig.mockResolvedValue(saved)
    mockApi.syncDshRuntimeModels.mockResolvedValue(makeSyncResult(saved))

    ctx.state.form.base_url = 'https://new.example/v1'
    await ctx.syncModelsNow()

    expect(mockApi.saveDshRuntimeConfig).toHaveBeenCalledTimes(1)
    expect(mockApi.saveDshRuntimeConfig.mock.calls[0][0].base_url).toBe('https://new.example/v1')
    expect(mockApi.syncDshRuntimeModels).toHaveBeenCalledTimes(1)
  })

  it('保存失败时中止同步并保留用户输入和保存错误', async () => {
    const ctx = await mountContext()
    mockApi.saveDshRuntimeConfig.mockRejectedValue(new Error('编辑令牌已失效，请刷新后重试'))

    ctx.state.modelSyncApiKey = 'sync-secret'
    await ctx.syncModelsNow()

    expect(mockApi.saveDshRuntimeConfig).toHaveBeenCalledTimes(1)
    expect(mockApi.syncDshRuntimeModels).not.toHaveBeenCalled()
    expect(ctx.state.modelSyncError).toContain('编辑令牌已失效')
    expect(ctx.state.modelSyncApiKey).toBe('sync-secret')
    expect(ctx.runtimeDirty).toBe(true)
    expect(ctx.state.modelSyncing).toBe(false)
    expect(ctx.state.runtimeSaving).toBe(false)
  })

  it('保存校验不通过时中止同步且不发保存请求', async () => {
    const ctx = await mountContext()
    ctx.state.form.model_sync_interval_minutes = 0
    await ctx.syncModelsNow()

    expect(mockApi.saveDshRuntimeConfig).not.toHaveBeenCalled()
    expect(mockApi.syncDshRuntimeModels).not.toHaveBeenCalled()
    expect(ctx.state.modelSyncError).toContain('校验未通过')
  })

  it('无未保存修改时直接同步，不触发保存', async () => {
    const config = makeConfig({ model_sync_api_key_set: true })
    const ctx = await mountContext(config)
    mockApi.syncDshRuntimeModels.mockResolvedValue(makeSyncResult(config))

    await ctx.syncModelsNow()

    expect(mockApi.saveDshRuntimeConfig).not.toHaveBeenCalled()
    expect(mockApi.syncDshRuntimeModels).toHaveBeenCalledTimes(1)
  })

  it('清除专用 Key 的未保存状态会先保存再同步，保存后清除标记复位', async () => {
    const config = makeConfig({ model_sync_api_key_set: true })
    const ctx = await mountContext(config)
    const saved = makeConfig({ model_sync_api_key_set: false, edit_token: 'token-2' })
    mockApi.saveDshRuntimeConfig.mockResolvedValue(saved)
    mockApi.syncDshRuntimeModels.mockResolvedValue(makeSyncResult(saved))

    ctx.state.modelSyncClearApiKey = true
    await ctx.syncModelsNow()

    expect(mockApi.saveDshRuntimeConfig).toHaveBeenCalledTimes(1)
    const payload = mockApi.saveDshRuntimeConfig.mock.calls[0][0]
    expect(payload.clear_model_sync_api_key).toBe(true)
    expect(payload.model_sync_api_key).toBeNull()
    expect(ctx.state.modelSyncClearApiKey).toBe(false)
    expect(ctx.state.runtimeConfig?.model_sync_api_key_set).toBe(false)
    expect(mockApi.syncDshRuntimeModels).toHaveBeenCalledTimes(1)
  })

  it('同步触发的自动保存与并发保存共用同一请求，重复点击同步也只执行一次', async () => {
    const ctx = await mountContext()
    let resolveSave!: (value: DshRuntimeConfig) => void
    const saveDeferred = new Promise<DshRuntimeConfig>(resolve => { resolveSave = resolve })
    const saved = makeConfig({ edit_token: 'token-2', model_sync_api_key_set: true })
    mockApi.saveDshRuntimeConfig.mockReturnValue(saveDeferred)
    mockApi.syncDshRuntimeModels.mockResolvedValue(makeSyncResult(saved))

    ctx.state.modelSyncApiKey = 'sync-secret'
    const firstSync = ctx.syncModelsNow()
    const secondSync = ctx.syncModelsNow()
    const concurrentSave = ctx.saveRuntimeConfig()
    await Promise.resolve()
    expect(mockApi.saveDshRuntimeConfig).toHaveBeenCalledTimes(1)
    expect(ctx.state.runtimeSaving).toBe(true)

    resolveSave(saved)
    await Promise.all([firstSync, secondSync, concurrentSave])

    expect(mockApi.saveDshRuntimeConfig).toHaveBeenCalledTimes(1)
    expect(mockApi.syncDshRuntimeModels).toHaveBeenCalledTimes(1)
    expect(ctx.state.modelSyncing).toBe(false)
    expect(ctx.state.runtimeSaving).toBe(false)
  })
})

it('保存 Kettu 命令后重新探测，迟到的旧命令结果不能覆盖新状态', async () => {
  const ctx = await mountContext()
  let finishOld!: (status: object) => void
  mockApi.getKettuVersion.mockReturnValueOnce(new Promise(resolve => { finishOld = resolve }))
  const pending = ctx.loadKettuVersion()
  ctx.state.form.kettu_command = '/opt/kettu run'
  mockApi.saveDshRuntimeConfig.mockResolvedValue(makeConfig({ kettu_command: '/opt/kettu run' }))
  mockApi.getKettuVersion.mockResolvedValue({ command: '/opt/kettu run', available: true, archive_verified: false })
  expect(await ctx.saveRuntimeConfig()).toBe(true)
  finishOld({ command: 'kettu run', available: false })
  await pending
  expect(ctx.state.kettuVersion?.command).toBe('/opt/kettu run')
  expect(ctx.state.kettuVersion?.archive_verified).toBe(false)
})
