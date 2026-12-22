import assert from 'node:assert/strict'
import test from 'node:test'
import { isRetentionShortened, retentionWindowPreview } from '../src/lib/retentionPreview.ts'
import { shouldBlockNavigation } from '../src/composables/useUnsavedChangesGuard.ts'

test('保留窗口预览按详情与历史天数生成三段宽度与标签', () => {
  const preview = retentionWindowPreview(20, 60)
  assert.match(preview.summary, /20 天完整保留 · 60 天后删除/)
  assert.match(preview.keepLabel, /0–20 天 · 完整保留/)
  assert.match(preview.slimLabel, /20–60 天 · 仅轻量摘要/)
  assert.match(preview.dropLabel, /60 天\+ · 删除/)
  assert.ok(preview.keepWidthPct > 0)
  assert.ok(preview.slimWidthPct > 0)
  assert.ok(preview.dropWidthPct > 0)
  assert.ok(Math.abs(preview.keepWidthPct + preview.slimWidthPct + preview.dropWidthPct - 100) < 0.001)

  const equal = retentionWindowPreview(30, 30)
  assert.equal(equal.slimWidthPct, 0)
  assert.ok(equal.keepWidthPct > 0)
  assert.ok(equal.dropWidthPct > 0)

  const invalid = retentionWindowPreview(0, 60)
  assert.equal(invalid.summary, '—')
  assert.equal(invalid.keepWidthPct, 0)
})

test('缩短保留天数检测与未保存离开拦截', () => {
  assert.equal(isRetentionShortened({ detailDays: 20, historyDays: 60 }, { detailDays: 20, historyDays: 60 }), false)
  assert.equal(isRetentionShortened({ detailDays: 20, historyDays: 90 }, { detailDays: 20, historyDays: 60 }), false)
  assert.equal(isRetentionShortened({ detailDays: 10, historyDays: 60 }, { detailDays: 20, historyDays: 60 }), true)
  assert.equal(isRetentionShortened({ detailDays: 20, historyDays: 45 }, { detailDays: 20, historyDays: 60 }), true)
  assert.equal(isRetentionShortened({ detailDays: 10, historyDays: 30 }, null), false)

  assert.equal(shouldBlockNavigation(false, 'retention', 'general', '/settings/retention', '/settings/general'), false)
  assert.equal(shouldBlockNavigation(true, 'retention', 'general', '/settings/retention', '/settings/general'), true)
  assert.equal(shouldBlockNavigation(true, 'workspace', 'workspace', '/settings/workspace', '/settings/workspace'), false)
  assert.equal(shouldBlockNavigation(true, 'schedules', 'schedules', '/settings/schedules', '/settings/schedules'), false)
})
