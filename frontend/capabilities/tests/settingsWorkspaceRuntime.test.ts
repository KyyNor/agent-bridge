import assert from 'node:assert/strict'
import test from 'node:test'
import type { WorkspaceModelConfig } from '../src/api/types.ts'
import {
  buildWorkspaceRuntimeUpdate,
  workspaceRuntimeDirtyKey,
  type WorkspaceRuntimeDraft,
} from '../src/lib/workspaceRuntimeSave.ts'
import {
  agentRuntimeEditableSnapshot,
  agentRuntimeSavePayload,
  normalizeFixedAgentRuntimeConfig,
  supportedEffortsFor,
} from '../src/lib/agentRuntimeConfig.ts'
import {
  documentSyncRunText,
  runningWorkflowText,
  schedulerRunBadgeStatus,
  schedulerRunLabel,
  workflowRunCountText,
} from '../src/lib/schedulerStatus.ts'
import type { AgentRuntimeConfig, SchedulerStatus } from '../src/api/types.ts'
import {
  browserCpusError,
  browserMemoryError,
  browserMemoryGb,
  browserMemoryMbFromGb,
  browserPortPoolError,
  browserRemoteResourcesError,
  browserSshPortError,
} from '../src/lib/workspaceBrowserResources.ts'

const model: WorkspaceModelConfig = {
  id: 'deepseek-v4',
  context_window: 128_000,
  max_tokens: 8_192,
  supports_vision: true,
}

function draft(overrides: Partial<WorkspaceRuntimeDraft> = {}): WorkspaceRuntimeDraft {
  return {
    web_command: 'dsh web {patch} --port {port}',
    pi_web_command: 'pi-web --port {port}',
    orca_command: 'orca-ide serve --port {port}',
    idle_timeout_minutes: 720,
    base_url: '  http://model.example/v1  ',
    default_model: 'deepseek-v4',
    ai_vision_enabled: false,
    ai_vision_url: ' https://vision.example ',
    ai_vision_email: 'ops@example.com ',
    ai_vision_space_id: ' space-1 ',
    ai_vision_collection_mode: 'privacy',
    browser_enabled: true,
    browser_image: ' lscr.io/linuxserver/chromium:tag ',
    browser_idle_timeout_minutes: 30,
    browser_max_containers: 10,
    browser_memory_mb: 2048,
    browser_cpus: 2,
    browser_internal_base_url: ' http://host.docker.internal:8765 ',
    browser_gpu_mode: 'nvidia',
    browser_gpu_device: ' 0,1 ',
    browser_gpu_method: 'cdi',
    browser_remote_ssh_target: ' root@remote.example ',
    browser_remote_ssh_port: 2222,
    browser_remote_ssh_key_path: ' /root/.ssh/key ',
    clear_browser_remote_ssh_key_path: false,
    browser_remote_proxy_host: ' 10.0.0.2 ',
    browser_remote_data_root: ' /var/lib/ab-remote ',
    browser_remote_home_root: ' /mnt/nfs/home ',
    browser_remote_port_pool: ' 58900-58949 ',
    browser_remote_cpus: 6,
    browser_remote_memory_mb: 10240,
    browser_remote_internal_base_url: ' http://10.0.0.1:8765 ',
    model_sync_enabled: true,
    model_sync_interval_minutes: 15,
    models: [model, { id: '', context_window: 0, max_tokens: 0, supports_vision: false }],
    aiVisionPassword: '',
    clearAiVisionPassword: false,
    modelSyncApiKey: '',
    clearModelSyncApiKey: false,
    ...overrides,
  }
}

test('工作台运行配置保存载荷保留全部字段、裁剪文本并过滤空模型', () => {
  const payload = buildWorkspaceRuntimeUpdate(draft(), 'edit-token-1')
  assert.equal(payload.expected_edit_token, 'edit-token-1')
  assert.equal(payload.base_url, 'http://model.example/v1')
  assert.equal(payload.ai_vision_url, 'https://vision.example')
  assert.equal(payload.browser_image, 'lscr.io/linuxserver/chromium:tag')
  assert.equal(payload.browser_internal_base_url, 'http://host.docker.internal:8765')
  assert.equal(payload.browser_gpu_mode, 'nvidia')
  assert.equal(payload.browser_gpu_device, '0,1')
  assert.equal(payload.browser_gpu_method, 'cdi')
  assert.equal(payload.browser_remote_ssh_target, 'root@remote.example')
  assert.equal(payload.browser_remote_ssh_port, 2222)
  assert.equal(payload.browser_remote_ssh_key_path, '/root/.ssh/key')
  assert.equal(payload.clear_browser_remote_ssh_key_path, false)
  assert.equal(payload.browser_remote_proxy_host, '10.0.0.2')
  assert.equal(payload.browser_remote_data_root, '/var/lib/ab-remote')
  assert.equal(payload.browser_remote_home_root, '/mnt/nfs/home')
  assert.equal(payload.browser_remote_port_pool, '58900-58949')
  assert.equal(payload.browser_remote_cpus, 6)
  assert.equal(payload.browser_remote_memory_mb, 10240)
  assert.equal(payload.browser_remote_internal_base_url, 'http://10.0.0.1:8765')
  assert.equal(payload.ai_vision_password, null)
  assert.equal(payload.clear_ai_vision_password, false)
  assert.equal(payload.model_sync_enabled, true)
  assert.equal(payload.model_sync_interval_minutes, 15)
  assert.equal(payload.model_sync_api_key, null)
  assert.equal(payload.clear_model_sync_api_key, false)
  assert.deepEqual(payload.model_configs, [model])
  assert.equal(payload.web_command, 'dsh web {patch} --port {port}')
})

test('工作台运行配置脏检查包含本次密码与清除开关、忽略编辑令牌', () => {
  assert.equal(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ models: [{ ...model }] })))
  assert.equal(workspaceRuntimeDirtyKey(draft({ aiVisionPassword: 'secret' })), JSON.stringify(buildWorkspaceRuntimeUpdate(draft({ aiVisionPassword: 'secret' }), null)))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ aiVisionPassword: 'secret' })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ clearAiVisionPassword: true })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ browser_memory_mb: 4096 })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ browser_remote_proxy_host: '10.0.0.3' })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ browser_gpu_mode: 'off' })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ browser_gpu_device: '0' })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ browser_gpu_method: 'gpus' })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ browser_remote_ssh_target: 'root@other' })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ browser_remote_ssh_port: 2200 })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ browser_remote_ssh_key_path: '/other/key' })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ clear_browser_remote_ssh_key_path: true })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ browser_remote_data_root: '/var/lib/other' })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ browser_remote_home_root: '/mnt/other' })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ browser_remote_port_pool: '58910-58919' })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ browser_remote_cpus: 8 })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ browser_remote_memory_mb: 12288 })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ browser_remote_internal_base_url: 'http://10.0.0.2:8765' })))
  // 空白私钥输入发送 null（保留已保存路径），显式清除才发 true。
  const emptyKey = buildWorkspaceRuntimeUpdate(draft({ browser_remote_ssh_key_path: '   ' }), null)
  assert.equal(emptyKey.browser_remote_ssh_key_path, null)
  assert.equal(emptyKey.clear_browser_remote_ssh_key_path, false)
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ model_sync_enabled: false })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ model_sync_interval_minutes: 30 })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ modelSyncApiKey: 'sync-secret' })))
  assert.notEqual(workspaceRuntimeDirtyKey(draft()), workspaceRuntimeDirtyKey(draft({ clearModelSyncApiKey: true })))
})

test('Coding Agent 配置投影固定四后端并生成稳定快照', () => {
  const config: AgentRuntimeConfig = {
    default_backend: 'dsh',
    migration_warnings: ['旧 claude 配置已隔离'],
    available_backends: [{ slug: 'pi', type: 'pi', display_name: 'Pi', supported_efforts: ['off', 'high'] } as any],
    edit_token: 'agent-token',
    backends: [
      { slug: 'dsh', type: 'dsh', command: 'dsh', model: 'deepseek-v4', effort: null },
      { slug: 'legacy', type: 'legacy', command: 'legacy', model: null, effort: null },
    ],
  }
  const normalized = normalizeFixedAgentRuntimeConfig(config)
  assert.deepEqual(normalized.backends.map(item => item.slug), ['opencode', 'codex', 'pi', 'dsh'])
  assert.equal(normalized.default_backend, 'dsh')
  assert.deepEqual(supportedEffortsFor(normalized, 'pi'), ['off', 'high'])
  assert.equal(supportedEffortsFor(normalized, 'dsh'), null)

  const payload = agentRuntimeSavePayload(normalized)
  assert.equal(payload.edit_token, 'agent-token')
  assert.equal(payload.backends.find(item => item.slug === 'dsh')?.model, 'deepseek-v4')

  const snapshot = agentRuntimeEditableSnapshot(normalized)
  assert.equal(snapshot.includes('agent-token'), false)
  const edited = {
    ...normalized,
    backends: normalized.backends.map(item => item.slug === 'pi' ? { ...item, effort: 'high' } : item),
  }
  assert.notEqual(agentRuntimeEditableSnapshot(edited), snapshot)
})

test('调度状态展示 helper 保持运行状态与进度文案', () => {
  assert.equal(schedulerRunBadgeStatus('succeeded'), 'success')
  assert.equal(schedulerRunBadgeStatus('failed'), 'error')
  assert.equal(schedulerRunBadgeStatus('running'), 'running')
  assert.equal(schedulerRunBadgeStatus('other'), 'disabled')
  assert.equal(schedulerRunLabel('succeeded'), '成功')
  assert.equal(schedulerRunLabel(null), '未执行')
  assert.equal(documentSyncRunText(null), '暂无执行记录')
  assert.match(documentSyncRunText({
    status: 'running', started_at: null, finished_at: null,
    total: 10, processed: 4, succeeded: 3, failed: 1,
    current_job: { doc_title: '指南' },
  }), /4\/10，成功 3，失败 1，当前：指南/)
  const status = {
    workflow: {
      running: true, cron: '', jobs: [],
      start_time: '22:00', stop_time: '07:00', in_window: true,
      running_workflows: ['demo'], running_run_counts: { demo: 2 },
      finished_today: [], max_runs: 5, run_counts: { demo: 3 },
      max_concurrent_runs: 4, max_concurrent_runs_per_workflow: 2,
    },
  } as unknown as SchedulerStatus
  assert.equal(runningWorkflowText(status), 'demo ×2')
  assert.equal(workflowRunCountText(status), 'demo 3/5')
})


test('远程浏览器管理员资源：内存按 GB 小数展示换算，CPU 只允许整数', () => {
  assert.equal(browserMemoryGb(1536), 1.5)
  assert.equal(browserMemoryGb(2048), 2)
  assert.equal(browserMemoryGb(4608), 4.5)
  assert.equal(browserMemoryMbFromGb(1.5), 1536)
  assert.equal(browserMemoryMbFromGb(4.5), 4608)
  assert.equal(browserMemoryError(1536), '')
  assert.equal(browserMemoryError(256), '')
  assert.equal(browserMemoryError(65536), '')
  assert.match(browserMemoryError(128), /0\.25–64 GB/)
  assert.match(browserMemoryError(70000), /0\.25–64 GB/)
  assert.equal(browserCpusError(2), '')
  assert.equal(browserCpusError(64), '')
  assert.match(browserCpusError(1.5), /整数/)
  assert.match(browserCpusError(0), /1–64/)
  assert.match(browserCpusError(65), /1–64/)
})


test('远端资源与 SSH 端口/端口池校验', () => {
  assert.equal(browserSshPortError(22), '')
  assert.match(browserSshPortError(0), /1–65535/)
  assert.match(browserSshPortError(22.5), /整数/)
  assert.equal(browserPortPoolError('58900-58949'), '')
  assert.match(browserPortPoolError('58900'), /start-end/)
  assert.match(browserPortPoolError('50000-60000'), /50/)
  assert.match(browserPortPoolError('65535-1024'), /起始/)
  assert.match(browserPortPoolError('80-90'), /1024/)
  assert.equal(browserRemoteResourcesError(8192, 4, 22, '58900-58949'), '')
  assert.match(browserRemoteResourcesError(8192.5, 4, 22, '58900-58949'), /整数 MB/)
  assert.match(browserRemoteResourcesError(8192, 2.5, 22, '58900-58949'), /整数/)
  assert.match(browserRemoteResourcesError(8192, 4, 70000, '58900-58949'), /SSH 端口/)
})
