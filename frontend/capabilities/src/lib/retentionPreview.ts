export interface RetentionWindowPreview {
  keepWidthPct: number
  slimWidthPct: number
  dropWidthPct: number
  summary: string
  keepLabel: string
  slimLabel: string
  dropLabel: string
}

function normalizeDays(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? Math.floor(value) : 0
}

/** 把详情/历史保留天数换算成时间条三段宽度（完整保留 / 仅轻量摘要 / 删除）。 */
export function retentionWindowPreview(detailDays: number, historyDays: number): RetentionWindowPreview {
  const detail = normalizeDays(detailDays)
  const history = Math.max(normalizeDays(historyDays), detail)
  if (!detail || !history) {
    return {
      keepWidthPct: 0,
      slimWidthPct: 0,
      dropWidthPct: 0,
      summary: '—',
      keepLabel: '完整保留',
      slimLabel: '仅轻量摘要',
      dropLabel: '删除',
    }
  }
  // 末尾留出 20% 展示删除段，避免历史天数占满整条时间条。
  const total = history * 1.25
  const keepWidthPct = (detail / total) * 100
  const slimWidthPct = ((history - detail) / total) * 100
  const dropWidthPct = ((total - history) / total) * 100
  return {
    keepWidthPct,
    slimWidthPct,
    dropWidthPct,
    summary: `${detail} 天完整保留 · ${history} 天后删除`,
    keepLabel: `0–${detail} 天 · 完整保留`,
    slimLabel: `${detail}–${history} 天 · 仅轻量摘要`,
    dropLabel: `${history} 天+ · 删除`,
  }
}

/** 任一保留窗口变短都需要额外确认（保存会立即触发清理）。 */
export function isRetentionShortened(
  next: { detailDays: number; historyDays: number },
  baseline: { detailDays: number; historyDays: number } | null,
): boolean {
  if (!baseline) return false
  return next.detailDays < baseline.detailDays || next.historyDays < baseline.historyDays
}
