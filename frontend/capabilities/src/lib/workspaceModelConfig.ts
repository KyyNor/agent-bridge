import type {
  DshGroupConfig,
  DshRuntimeConfig,
  ModelSyncSummary,
  WorkspaceModelConfig,
  WorkspaceModelFetchItem,
  WorkspaceModelFetchRequest,
  WorkspaceModelFetchResult,
} from '../api/types'
import { normalizeBrowserGpuDevice } from './workspaceGpu'

export function modelConfigFor(id: string, configs: ReadonlyMap<string, WorkspaceModelConfig>): WorkspaceModelConfig {
  const key = id.trim()
  return configs.get(key) ?? { id: key, context_window: 0, max_tokens: 0, supports_vision: false }
}

function isTokenLimit(value: number) {
  return Number.isInteger(value) && value >= 0 && value <= 10_000_000
}

/** 回显已保存的运行配置到编辑表单；模型配置做浅拷贝避免直接修改接口响应对象。 */
export function workspaceRuntimeFormFromConfig(config?: DshRuntimeConfig) {
  const models = (config?.model_configs ?? []).map(model => ({ ...model }))
  const gpuMode = config?.browser_gpu_mode ?? 'auto'
  return {
    web_command: config?.web_command ?? '',
    pi_web_command: config?.pi_web_command ?? '',
    orca_command: config?.orca_command ?? '',
    idle_timeout_minutes: config?.idle_timeout_minutes ?? 120,
    base_url: config?.base_url ?? '',
    default_model: config?.default_model ?? '',
    ai_vision_enabled: config?.ai_vision_enabled ?? false,
    ai_vision_url: config?.ai_vision_url ?? '',
    ai_vision_email: config?.ai_vision_email ?? '',
    ai_vision_space_id: config?.ai_vision_space_id ?? '',
    ai_vision_collection_mode: config?.ai_vision_collection_mode ?? 'full',
    browser_enabled: config?.browser_enabled ?? true,
    browser_image: config?.browser_image ?? '',
    browser_idle_timeout_minutes: config?.browser_idle_timeout_minutes ?? 30,
    browser_max_containers: config?.browser_max_containers ?? 10,
    browser_memory_mb: config?.browser_memory_mb ?? 2048,
    browser_cpus: config?.browser_cpus ?? 2,
    browser_internal_base_url: config?.browser_internal_base_url ?? '',
    browser_gpu_mode: gpuMode,
    browser_gpu_device: normalizeBrowserGpuDevice(gpuMode, config?.browser_gpu_device ?? ''),
    browser_gpu_method: config?.browser_gpu_method ?? 'auto',
    browser_remote_ssh_target: config?.browser_remote_ssh_target ?? '',
    browser_remote_ssh_port: config?.browser_remote_ssh_port ?? 22,
    browser_remote_ssh_key_path: '',
    clear_browser_remote_ssh_key_path: false,
    browser_remote_proxy_host: config?.browser_remote_proxy_host ?? '',
    browser_remote_data_root: config?.browser_remote_data_root ?? '/var/lib/agent-bridge/browser',
    browser_remote_home_root: config?.browser_remote_home_root ?? '',
    browser_remote_port_pool: config?.browser_remote_port_pool ?? '58900-58949',
    browser_remote_cpus: config?.browser_remote_cpus ?? 4,
    browser_remote_memory_mb: config?.browser_remote_memory_mb ?? 8192,
    browser_remote_internal_base_url: config?.browser_remote_internal_base_url ?? '',
    model_sync_enabled: config?.model_sync_enabled ?? false,
    model_sync_interval_minutes: config?.model_sync_interval_minutes ?? 10,
    models,
  }
}

/** 上次模型目录同步的变更摘要文案；从未同步时返回空串。 */
export function modelSyncSummaryText(summary?: ModelSyncSummary | null): string {
  if (!summary || typeof summary.added !== 'number' || typeof summary.removed !== 'number') return ''
  const added = summary.added
  const removed = summary.removed
  const total = typeof summary.total === 'number' ? summary.total : null
  const parts = [`新增 ${added}`, `删除 ${removed}`]
  if (total !== null) parts.push(`当前 ${total} 个模型`)
  return summary.changed === false && added === 0 && removed === 0
    ? `无变化（${parts.join('，')}）`
    : parts.join('，')
}

/** 用端点返回的模型清单替换行，保留同 ID 已配置的输出上限与图片设置。 */
export function configsFromFetchedModels(
  fetched: WorkspaceModelFetchItem[],
  previous: ReadonlyMap<string, WorkspaceModelConfig>,
): Map<string, WorkspaceModelConfig> {
  const configs = new Map<string, WorkspaceModelConfig>()
  for (const model of fetched) {
    if (!model.id || configs.has(model.id)) continue
    const prior = previous.get(model.id)
    configs.set(model.id, {
      id: model.id,
      context_window: model.context_window,
      max_tokens: prior?.max_tokens ?? 0,
      supports_vision: typeof model.supports_vision === 'boolean'
        ? model.supports_vision
        : prior ? prior.supports_vision : false,
    })
  }
  return configs
}

export function validateWorkspaceModels(rows: WorkspaceModelConfig[], defaultModel: string): string {
  const ids = new Set<string>()
  if (rows.length > 200) return '最多可配置 200 个工作台模型'
  for (const row of rows) {
    if (!row.id && rows.length > 1) return '模型 ID 不能为空'
    if (row.id.length > 256) return '模型 ID 不能超过 256 字符'
    if (ids.has(row.id)) return '模型 ID 不能重复'
    ids.add(row.id)
    if (!isTokenLimit(row.context_window)) return `${row.id} 的上下文长度须为 0–10000000 的整数`
    if (!isTokenLimit(row.max_tokens)) return `${row.id} 的单次输出上限须留空或填 0–10000000 的整数`
  }
  if (defaultModel && !ids.has(defaultModel)) return '请先更改或清除已移除模型的全局默认设置'
  return ''
}

/** 校验模型目录，并阻止删除仍被小组默认模型引用的模型。 */
export function workspaceModelListError(
  rows: WorkspaceModelConfig[],
  defaultModel: string,
  savedModelIds: readonly string[],
  groupConfigs: ReadonlyArray<Pick<DshGroupConfig, 'group_key' | 'default_model'>>,
): string {
  const validation = validateWorkspaceModels(rows, defaultModel)
  if (validation) return validation
  const currentIds = new Set(rows.map(row => row.id.trim()).filter(Boolean))
  const removed = new Set(savedModelIds.filter(id => !currentIds.has(id)))
  const affected = groupConfigs.filter(group => removed.has(group.default_model))
  if (!affected.length) return ''
  return '请先更改这些小组的默认模型：' +
    affected.map(group => `${group.group_key}（${group.default_model}）`).join('、')
}

/** 始终携带当前表单值；显式空串让服务端回落到公共模型配置，而不是旧保存值。 */
export function workspaceModelFetchPayload(formBaseUrl: string, apiKey: string): WorkspaceModelFetchRequest {
  const payload: WorkspaceModelFetchRequest = { base_url: formBaseUrl.trim() }
  const cleanedKey = apiKey.trim()
  if (cleanedKey) payload.api_key = cleanedKey
  return payload
}

export function workspaceModelFetchMessage(result: WorkspaceModelFetchResult): string {
  const labels: Record<string, string> = {
    form: '当前表单 Base URL',
    saved: '已保存的 Base URL',
    public_model_config: '公共模型连接 Base URL',
  }
  const source = labels[result.base_url_source] ?? '当前 Base URL'
  return `已从 ${result.base_url} 获取 ${result.models.length} 个模型（${source}）`
}
