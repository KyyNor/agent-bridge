import type { SchedulerRunProgress, SchedulerStatus } from '../api/types'

export type SchedulerBadgeStatus = 'success' | 'error' | 'running' | 'disabled'

export function schedulerRunBadgeStatus(status?: string | null): SchedulerBadgeStatus {
  if (status === 'succeeded') return 'success'
  if (status === 'failed') return 'error'
  if (status === 'running') return 'running'
  return 'disabled'
}

export function schedulerRunLabel(status?: string | null): string {
  if (status === 'succeeded') return '成功'
  if (status === 'failed') return '失败'
  if (status === 'running') return '执行中'
  return '未执行'
}

export function documentSyncRunText(run: SchedulerRunProgress | null | undefined): string {
  if (!run) return '暂无执行记录'
  const total = run.total ?? 0
  const processed = run.processed ?? 0
  const succeeded = run.succeeded ?? 0
  const failed = run.failed ?? 0
  const current = run.current_job?.doc_title || run.current_job?.doc_slug
  const base = total ? `${processed}/${total}，成功 ${succeeded}，失败 ${failed}` : `成功 ${succeeded}，失败 ${failed}`
  return current ? `${base}，当前：${current}` : base
}

export function workflowRunCountText(status: SchedulerStatus | null | undefined): string {
  const wf = status?.workflow
  if (!wf) return '—'
  const cap = wf.max_runs ?? 0
  if (cap <= 0) return '不限'
  const entries = Object.entries(wf.run_counts ?? {})
  if (!entries.length) return `0/${cap}（暂无运行）`
  return entries.map(([key, value]) => `${key} ${value}/${cap}`).join('、')
}

export function runningWorkflowText(status: SchedulerStatus | null | undefined): string {
  const workflow = status?.workflow
  if (!workflow?.running_workflows?.length) return '无'
  return workflow.running_workflows
    .map(key => `${key} ×${workflow.running_run_counts?.[key] || 1}`)
    .join(', ')
}
