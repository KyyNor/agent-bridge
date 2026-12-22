import { CronExpressionParser } from 'cron-parser'
import type { KnowledgeSyncConfig } from '../api/types'

export const SCHEDULE_CRON_FALLBACKS = {
  ua_plugin_update_cron: '0 3 * * 0',
  claude_mem_plugin_update_cron: '30 3 * * 0',
  doc_sync_cron: '*/30 * * * *',
} as const

export const RETENTION_TIME_PATTERN = /^([01]\d|2[0-3]):[0-5]\d$/
export const WORKFLOW_TIME_PATTERN = /^([01]?\d|2[0-3]):[0-5]\d$/

/** 解析 Cron 并返回后两次执行时间；表达式非法时返回 null。 */
export function parseCronNextRuns(expression: string, count = 2): Date[] | null {
  try {
    const interval = CronExpressionParser.parse(String(expression ?? '').trim())
    return Array.from({ length: count }, () => interval.next().toDate())
  } catch {
    return null
  }
}

function formatCronDate(date: Date): string {
  const mm = String(date.getMonth() + 1).padStart(2, '0')
  const dd = String(date.getDate()).padStart(2, '0')
  const hh = String(date.getHours()).padStart(2, '0')
  const min = String(date.getMinutes()).padStart(2, '0')
  return `${mm}/${dd} ${hh}:${min}`
}

export function formatNextCronRuns(expression: string): string | null {
  const runs = parseCronNextRuns(expression)
  if (!runs) return null
  return runs.map(formatCronDate).join('  →  ')
}

export function isPositiveInteger(value: unknown): value is number {
  return Number.isInteger(value) && (value as number) > 0
}

export function isNonNegativeInteger(value: unknown): value is number {
  return Number.isInteger(value) && (value as number) >= 0
}

export function isIntegerInRange(value: unknown, min: number, max: number): value is number {
  return Number.isInteger(value) && (value as number) >= min && (value as number) <= max
}

export function isWorkflowTimeValid(value: string): boolean {
  return WORKFLOW_TIME_PATTERN.test(String(value ?? '').trim())
}

export function isRetentionTimeValid(value: string): boolean {
  return RETENTION_TIME_PATTERN.test(String(value ?? '').trim())
}

export function validateSchedulesConfig(config: KnowledgeSyncConfig): string {
  if (!parseCronNextRuns(config.code_sync_cron)) return '代码同步 Cron 表达式无效'
  if (!parseCronNextRuns(config.understand_cron)) return '代码理解 Cron 表达式无效'
  if (!parseCronNextRuns(config.ua_plugin_update_cron || SCHEDULE_CRON_FALLBACKS.ua_plugin_update_cron)) {
    return 'UA 插件更新 Cron 表达式无效'
  }
  if (!parseCronNextRuns(config.claude_mem_plugin_update_cron || SCHEDULE_CRON_FALLBACKS.claude_mem_plugin_update_cron)) {
    return 'Memory 插件更新 Cron 表达式无效'
  }
  if (!parseCronNextRuns(config.doc_sync_cron || SCHEDULE_CRON_FALLBACKS.doc_sync_cron)) {
    return '知识同步 Cron 表达式无效'
  }
  if (!isPositiveInteger(config.understand_timeout_minutes)) return '代码理解超时必须为正整数'
  if (!isWorkflowTimeValid(config.workflow_start_time) || !isWorkflowTimeValid(config.workflow_stop_time)) {
    return '工作流调度窗口时间需为 HH:MM'
  }
  if (!isNonNegativeInteger(config.workflow_max_runs)) return '单工作流运行上限须为非负整数'
  if (!isPositiveInteger(config.workflow_max_concurrent_runs)) return '工作流全局并发须为正整数'
  if (!isPositiveInteger(config.workflow_max_concurrent_runs_per_workflow)) return '单工作流并发须为正整数'
  if (!isNonNegativeInteger(config.workflow_max_runtime_minutes)) return '工作流运行时长上限须为非负整数'
  if (!isNonNegativeInteger(config.workflow_task_rerun_days)) return '任务重开期限须为非负整数'
  return ''
}

export function validateRetentionConfig(config: KnowledgeSyncConfig): string {
  if (!isPositiveInteger(config.retention_detail_days)) return '详情保留天数须为正整数'
  if (!isPositiveInteger(config.retention_history_days)) return '历史保留天数须为正整数'
  if (config.retention_detail_days > config.retention_history_days) return '历史保留天数不能小于详情保留天数'
  if (!isRetentionTimeValid(config.retention_cleanup_time)) return '每日清理时间需为 HH:MM（24 小时制）'
  return ''
}

export function validateGatewayConfig(config: KnowledgeSyncConfig): string {
  if (!isPositiveInteger(config.mcp_timeout_seconds)) return 'MCP 超时须为正整数'
  return ''
}

export function validateKnowledgeSyncConfig(config: KnowledgeSyncConfig): string {
  if (!isIntegerInRange(config.artifact_search_cache_ttl_hours, 1, 168)) {
    return '产物检索缓存须为 1～168 之间的整数'
  }
  return ''
}
