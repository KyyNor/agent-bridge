import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import test from 'node:test'
import {
  workspaceModelFetchMessage,
  workspaceModelFetchPayload,
  workspaceModelListError,
  workspaceRuntimeFormFromConfig,
} from '../src/lib/workspaceModelConfig'
import type { DshGroupConfig, DshRuntimeConfig, WorkspaceModelConfig } from '../src/api/types'

const root = resolve(import.meta.dirname, '..')

function readSrc(rel: string): string {
  return readFileSync(resolve(root, rel), 'utf-8')
}

const model: WorkspaceModelConfig = {
  id: 'saved-model', context_window: 128_000, max_tokens: 8_192, supports_vision: true,
}

function runtimeConfig(): DshRuntimeConfig {
  return {
    web_command: 'dsh web {patch} --host 127.0.0.1 --port {port} --no-open',
    pi_web_command: 'pi-web --no-open --port {port} --hostname 127.0.0.1',
    orca_command: 'orca-ide serve --port {port} --bind 127.0.0.1 --json',
    idle_timeout_minutes: 60,
    base_url: 'http://saved.example/v1',
    resolved_base_url: 'http://saved.example/v1',
    base_url_source: 'global',
    model_configs: [model],
    default_model: 'saved-model',
    ai_vision_enabled: true,
    ai_vision_url: 'https://vision.example',
    ai_vision_email: 'admin@example.com',
    ai_vision_password_set: true,
    ai_vision_space_id: 'space-1',
    ai_vision_collection_mode: 'privacy',
    browser_enabled: true,
    browser_image: 'lscr.io/linuxserver/chromium:version-4e17f678',
    browser_idle_timeout_minutes: 30,
    browser_max_containers: 10,
    browser_memory_mb: 2048,
    browser_cpus: 2,
    browser_internal_base_url: '',
    browser_gpu_mode: 'nvidia',
    browser_gpu_device: '0',
    browser_gpu_method: 'cdi',
    browser_remote_ssh_target: 'root@remote.example',
    browser_remote_ssh_port: 2222,
    browser_remote_ssh_key_path_set: true,
    browser_remote_proxy_host: '10.0.0.10',
    browser_remote_data_root: '/var/lib/ab-remote',
    browser_remote_home_root: '/mnt/nfs/home',
    browser_remote_port_pool: '58900-58949',
    browser_remote_cpus: 6,
    browser_remote_memory_mb: 10240,
    browser_remote_internal_base_url: 'http://10.0.0.1:8765',
    browser_remote_configured: true,
    model_sync_enabled: true,
    model_sync_interval_minutes: 15,
    model_sync_api_key_set: true,
    model_sync_last_run_at: '2026-01-01T00:00:00+00:00',
    model_sync_last_success_at: '2026-01-01T00:00:00+00:00',
    model_sync_last_error: '',
    model_sync_last_summary: { added: 2, removed: 1, total: 3, changed: true },
    updated_at: null,
    edit_token: 'edit-1',
  }
}

test('工作台运行配置表单回显已保存的 Base URL、模型目录与默认模型', () => {
  const config = runtimeConfig()
  const form = workspaceRuntimeFormFromConfig(config)
  assert.equal(form.base_url, 'http://saved.example/v1')
  assert.equal(form.default_model, 'saved-model')
  assert.deepEqual(form.models, [model])
  assert.notEqual(form.models[0], config.model_configs[0])
  assert.equal(form.ai_vision_enabled, true)
  assert.equal(form.ai_vision_url, 'https://vision.example')
  assert.equal(form.ai_vision_email, 'admin@example.com')
  assert.equal(form.ai_vision_space_id, 'space-1')
  assert.equal(form.ai_vision_collection_mode, 'privacy')
  assert.equal(form.browser_gpu_mode, 'nvidia')
  assert.equal(form.browser_gpu_device, '0')
  assert.equal(form.browser_gpu_method, 'cdi')
  assert.equal(form.browser_remote_ssh_target, 'root@remote.example')
  assert.equal(form.browser_remote_ssh_port, 2222)
  assert.equal(form.browser_remote_ssh_key_path, '')
  assert.equal(form.clear_browser_remote_ssh_key_path, false)
  assert.equal(form.browser_remote_proxy_host, '10.0.0.10')
  assert.equal(form.browser_remote_data_root, '/var/lib/ab-remote')
  assert.equal(form.browser_remote_home_root, '/mnt/nfs/home')
  assert.equal(form.browser_remote_port_pool, '58900-58949')
  assert.equal(form.browser_remote_cpus, 6)
  assert.equal(form.browser_remote_memory_mb, 10240)
  assert.equal(form.browser_remote_internal_base_url, 'http://10.0.0.1:8765')
  assert.equal(form.model_sync_enabled, true)
  assert.equal(form.model_sync_interval_minutes, 15)
  assert.deepEqual(workspaceRuntimeFormFromConfig(), {
    web_command: '',
    pi_web_command: '',
    orca_command: '',
    idle_timeout_minutes: 120,
    base_url: '',
    default_model: '',
    ai_vision_enabled: false,
    ai_vision_url: '',
    ai_vision_email: '',
    ai_vision_space_id: '',
    ai_vision_collection_mode: 'full',
    browser_enabled: true,
    browser_image: '',
    browser_idle_timeout_minutes: 30,
    browser_max_containers: 10,
    browser_memory_mb: 2048,
    browser_cpus: 2,
    browser_internal_base_url: '',
    browser_gpu_mode: 'auto',
    browser_gpu_device: '',
    browser_gpu_method: 'auto',
    browser_remote_ssh_target: '',
    browser_remote_ssh_port: 22,
    browser_remote_ssh_key_path: '',
    clear_browser_remote_ssh_key_path: false,
    browser_remote_proxy_host: '',
    browser_remote_data_root: '/var/lib/agent-bridge/browser',
    browser_remote_home_root: '',
    browser_remote_port_pool: '58900-58949',
    browser_remote_cpus: 4,
    browser_remote_memory_mb: 8192,
    browser_remote_internal_base_url: '',
    model_sync_enabled: false,
    model_sync_interval_minutes: 10,
    models: [],
  })
})

test('默认模型失效与小组引用拦截使用当前表单模型目录', () => {
  const other: WorkspaceModelConfig = { id: 'other', context_window: 64_000, max_tokens: 0, supports_vision: false }
  const group: Pick<DshGroupConfig, 'group_key' | 'default_model'> = {
    group_key: 'groupa', default_model: 'saved-model',
  }
  assert.match(workspaceModelListError([model], 'removed', ['saved-model'], []), /全局默认/)
  assert.match(
    workspaceModelListError([other], '', ['saved-model'], [group]),
    /请先更改这些小组的默认模型：groupa（saved-model）/,
  )
  assert.equal(workspaceModelListError([model, other], 'other', ['saved-model'], [group]), '')
  assert.equal(workspaceModelListError([model], 'saved-model', ['saved-model'], [group]), '')
})

test('拉取请求始终发送当前表单 Base URL，清空时显式传空串', () => {
  assert.deepEqual(workspaceModelFetchPayload(' http://form.example/v1 ', ' secret '), {
    base_url: 'http://form.example/v1',
    api_key: 'secret',
  })
  assert.deepEqual(workspaceModelFetchPayload('  ', ''), { base_url: '' })
  assert.equal('api_key' in workspaceModelFetchPayload('', ' '), false)
})

test('拉取结果提示回显实际 Base URL 与来源', () => {
  const models = [{ id: 'm1', context_window: 128_000, context_source: 'models' }]
  assert.equal(
    workspaceModelFetchMessage({ base_url: 'http://public.example/v1', base_url_source: 'public_model_config', models }),
    '已从 http://public.example/v1 获取 1 个模型（公共模型连接 Base URL）',
  )
  assert.equal(
    workspaceModelFetchMessage({ base_url: 'http://saved.example/v1', base_url_source: 'saved', models }),
    '已从 http://saved.example/v1 获取 1 个模型（已保存的 Base URL）',
  )
  assert.equal(
    workspaceModelFetchMessage({ base_url: 'http://form.example/v1', base_url_source: 'form', models }),
    '已从 http://form.example/v1 获取 1 个模型（当前表单 Base URL）',
  )
})

test('配置页接入自动获取接口与共享表单/校验逻辑', () => {
  const types = readSrc('src/api/types.ts')
  assert.match(types, /WorkspaceModelBaseUrlSource = 'form' \| 'saved' \| 'public_model_config'/)
  const client = readSrc('src/api/client.ts')
  assert.match(client, /fetchDshRuntimeModels:[\s\S]*?\/agent-workspace\/runtime-config\/models/)
  const component = [
    readSrc('src/views/settings/workspace/useWorkspaceRuntimeSettings.ts'),
    readSrc('src/views/settings/workspace/WorkspaceRuntimePanel.vue'),
    readSrc('src/views/settings/workspace/WorkspaceAiVisionPanel.vue'),
    readSrc('src/views/settings/workspace/WorkspaceBrowserPanel.vue'),
  ].join('\n')
  assert.match(component, /api\.fetchDshRuntimeModels\(/)
  assert.match(component, /ai_vision_enabled/)
  assert.match(component, /ai_vision_password/)
  assert.match(component, /ai_vision_space_id/)
  assert.match(component, /ai_vision_collection_mode/)
  assert.match(component, /browser_enabled/)
  assert.match(component, /browser_image/)
  assert.match(component, /browser_idle_timeout_minutes/)
  assert.match(component, /browser_internal_base_url/)
  assert.match(component, /留空按用户自动创建\/复用空间/)
  assert.match(component, /可选覆盖/)
  assert.match(client, /saveDshRuntimeConfig/)
  assert.match(component, /workspaceModelFetchPayload\(/)
  assert.match(component, /workspaceModelListError\(/)
  assert.doesNotMatch(component, /添加模型/)
  assert.doesNotMatch(component, /runtimeForm\.rows\[index\]\.id/)
})
