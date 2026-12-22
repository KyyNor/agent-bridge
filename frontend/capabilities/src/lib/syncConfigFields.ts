import type { KnowledgeSyncConfig } from '../api/types'

/** `knowledge_sync_config` 全量行中可由界面编辑的字段（不含并发令牌与兼容字段）。 */
export type SyncConfigField = Exclude<keyof KnowledgeSyncConfig, 'edit_token' | 'backends'>

export const SYNC_CONFIG_DEFAULTS: KnowledgeSyncConfig = {
  code_sync_cron: '0 * * * *',
  ua_git_url: '',
  ua_plugin_update_cron: '0 3 * * 0',
  claude_mem_git_url: '',
  claude_mem_plugin_update_cron: '30 3 * * 0',
  understand_cron: '0 2 * * *',
  doc_sync_cron: '*/30 * * * *',
  workflow_start_time: '22:00',
  workflow_stop_time: '07:00',
  workflow_max_runs: 0,
  workflow_max_concurrent_runs: 4,
  workflow_max_concurrent_runs_per_workflow: 2,
  workflow_max_runtime_minutes: 30,
  workflow_task_rerun_days: 30,
  retention_detail_days: 20,
  retention_history_days: 60,
  retention_cleanup_time: '22:00',
  mcp_timeout_seconds: 150,
  understand_timeout_minutes: 120,
  artifact_search_cache_ttl_hours: 8,
}

/** 调度与任务页负责的字段（知识调度 / 插件更新 / 工作流调度）。 */
export const SCHEDULES_SYNC_FIELDS = [
  'code_sync_cron',
  'understand_cron',
  'understand_timeout_minutes',
  'doc_sync_cron',
  'ua_git_url',
  'ua_plugin_update_cron',
  'claude_mem_git_url',
  'claude_mem_plugin_update_cron',
  'workflow_start_time',
  'workflow_stop_time',
  'workflow_max_runs',
  'workflow_max_concurrent_runs',
  'workflow_max_concurrent_runs_per_workflow',
  'workflow_max_runtime_minutes',
  'workflow_task_rerun_days',
] as const satisfies readonly SyncConfigField[]

/** 数据保留页负责的字段。 */
export const RETENTION_SYNC_FIELDS = [
  'retention_detail_days',
  'retention_history_days',
  'retention_cleanup_time',
] as const satisfies readonly SyncConfigField[]

/** 能力网关页负责的字段。 */
export const GATEWAY_SYNC_FIELDS = [
  'mcp_timeout_seconds',
] as const satisfies readonly SyncConfigField[]

/** 知识与检索页负责的字段。 */
export const KNOWLEDGE_SYNC_FIELDS = [
  'artifact_search_cache_ttl_hours',
] as const satisfies readonly SyncConfigField[]

export const ALL_SYNC_CONFIG_FIELDS: readonly SyncConfigField[] = [
  ...SCHEDULES_SYNC_FIELDS,
  ...RETENTION_SYNC_FIELDS,
  ...GATEWAY_SYNC_FIELDS,
  ...KNOWLEDGE_SYNC_FIELDS,
]

export function cloneSyncConfig(config: KnowledgeSyncConfig): KnowledgeSyncConfig {
  return { ...config }
}

/**
 * Phase 1 仍向 `POST /sync-config` 整行提交；保存某个模块时，只把当前模块表单的
 * 字段覆盖到已加载的完整行上，未在当前页展示的字段保留原值，避免跨页互相清空。
 */
export function mergeSyncConfigForFields(
  base: KnowledgeSyncConfig,
  edits: Partial<KnowledgeSyncConfig>,
  fields: readonly SyncConfigField[],
): KnowledgeSyncConfig {
  const merged: KnowledgeSyncConfig = { ...base }
  const target = merged as unknown as Record<string, unknown>
  for (const field of fields) {
    const value = edits[field]
    if (value !== undefined) target[field] = value
  }
  // 令牌必须来自服务端最新加载的整行基准，不接受表单字段覆盖。
  if (base.edit_token !== undefined) merged.edit_token = base.edit_token
  else delete merged.edit_token
  return merged
}

export function changedSyncConfigFields(
  current: KnowledgeSyncConfig,
  baseline: KnowledgeSyncConfig,
  fields: readonly SyncConfigField[],
): SyncConfigField[] {
  return fields.filter(field => current[field] !== baseline[field])
}

export function pickSyncConfigFields(
  config: KnowledgeSyncConfig,
  fields: readonly SyncConfigField[],
): Partial<KnowledgeSyncConfig> {
  const picked: Partial<KnowledgeSyncConfig> = {}
  const target = picked as unknown as Record<string, unknown>
  for (const field of fields) target[field] = config[field]
  return picked
}
