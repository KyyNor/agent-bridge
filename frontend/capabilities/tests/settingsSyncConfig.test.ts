import assert from 'node:assert/strict'
import test from 'node:test'
import type { KnowledgeSyncConfig } from '../src/api/types.ts'
import {
  ALL_SYNC_CONFIG_FIELDS,
  GATEWAY_SYNC_FIELDS,
  KNOWLEDGE_SYNC_FIELDS,
  RETENTION_SYNC_FIELDS,
  SCHEDULES_SYNC_FIELDS,
  SYNC_CONFIG_DEFAULTS,
  changedSyncConfigFields,
  mergeSyncConfigForFields,
  pickSyncConfigFields,
} from '../src/lib/syncConfigFields.ts'
import {
  formatNextCronRuns,
  isRetentionTimeValid,
  isWorkflowTimeValid,
  validateGatewayConfig,
  validateKnowledgeSyncConfig,
  validateRetentionConfig,
  validateSchedulesConfig,
} from '../src/lib/syncConfigValidation.ts'

function fullConfig(overrides: Partial<KnowledgeSyncConfig> = {}): KnowledgeSyncConfig {
  return {
    ...SYNC_CONFIG_DEFAULTS,
    code_sync_cron: '0 * * * *',
    retention_detail_days: 20,
    retention_history_days: 60,
    retention_cleanup_time: '22:00',
    mcp_timeout_seconds: 150,
    artifact_search_cache_ttl_hours: 8,
    edit_token: 'token-1',
    ...overrides,
  }
}

test('sync-config 字段分组覆盖单行表全部可编辑字段且互不重叠', () => {
  assert.equal(new Set(ALL_SYNC_CONFIG_FIELDS).size, ALL_SYNC_CONFIG_FIELDS.length)
  const expected = Object.keys(SYNC_CONFIG_DEFAULTS).sort()
  assert.deepEqual([...ALL_SYNC_CONFIG_FIELDS].sort(), expected)
  assert.ok(SCHEDULES_SYNC_FIELDS.includes('code_sync_cron'))
  assert.ok(SCHEDULES_SYNC_FIELDS.includes('understand_timeout_minutes'))
  assert.ok(SCHEDULES_SYNC_FIELDS.includes('workflow_task_rerun_days'))
  assert.ok(SCHEDULES_SYNC_FIELDS.includes('ua_git_url'))
  assert.deepEqual([...RETENTION_SYNC_FIELDS], ['retention_detail_days', 'retention_history_days', 'retention_cleanup_time'])
  assert.deepEqual([...GATEWAY_SYNC_FIELDS], ['mcp_timeout_seconds'])
  assert.deepEqual([...KNOWLEDGE_SYNC_FIELDS], ['artifact_search_cache_ttl_hours'])
  assert.equal(pickSyncConfigFields(fullConfig(), GATEWAY_SYNC_FIELDS).mcp_timeout_seconds, 150)
})

test('跨页保存合并只覆盖当前页面字段，保留其他页面原值与编辑令牌', () => {
  const base = fullConfig({
    retention_detail_days: 15,
    retention_history_days: 45,
    mcp_timeout_seconds: 120,
    artifact_search_cache_ttl_hours: 12,
    workflow_max_runs: 9,
  })
  const schedulesEdits = {
    ...base,
    code_sync_cron: '*/10 * * * *',
    ua_git_url: 'https://example.com/ua.git',
    // 模拟页面表单里带着旧的/用户乱改的隐藏字段，合并时也不应生效
    retention_detail_days: 1,
    mcp_timeout_seconds: 999,
    artifact_search_cache_ttl_hours: 1,
    edit_token: 'forged-token',
  }
  const schedulesPayload = mergeSyncConfigForFields(base, schedulesEdits, SCHEDULES_SYNC_FIELDS)
  assert.equal(schedulesPayload.code_sync_cron, '*/10 * * * *')
  assert.equal(schedulesPayload.ua_git_url, 'https://example.com/ua.git')
  assert.equal(schedulesPayload.retention_detail_days, 15)
  assert.equal(schedulesPayload.retention_history_days, 45)
  assert.equal(schedulesPayload.mcp_timeout_seconds, 120)
  assert.equal(schedulesPayload.artifact_search_cache_ttl_hours, 12)
  assert.equal(schedulesPayload.workflow_max_runs, 9)
  assert.equal(schedulesPayload.edit_token, 'token-1')

  const retentionPayload = mergeSyncConfigForFields(
    base,
    { ...base, retention_detail_days: 10, retention_history_days: 30, retention_cleanup_time: '03:00' },
    RETENTION_SYNC_FIELDS,
  )
  assert.equal(retentionPayload.retention_detail_days, 10)
  assert.equal(retentionPayload.retention_history_days, 30)
  assert.equal(retentionPayload.retention_cleanup_time, '03:00')
  assert.equal(retentionPayload.code_sync_cron, base.code_sync_cron)
  assert.equal(retentionPayload.mcp_timeout_seconds, 120)
  assert.equal(retentionPayload.artifact_search_cache_ttl_hours, 12)

  const gatewayPayload = mergeSyncConfigForFields(base, { ...base, mcp_timeout_seconds: 90 }, GATEWAY_SYNC_FIELDS)
  assert.equal(gatewayPayload.mcp_timeout_seconds, 90)
  assert.equal(gatewayPayload.code_sync_cron, base.code_sync_cron)
  assert.equal(gatewayPayload.retention_detail_days, 15)

  const knowledgePayload = mergeSyncConfigForFields(
    base,
    { ...base, artifact_search_cache_ttl_hours: 24 },
    KNOWLEDGE_SYNC_FIELDS,
  )
  assert.equal(knowledgePayload.artifact_search_cache_ttl_hours, 24)
  assert.equal(knowledgePayload.mcp_timeout_seconds, 120)
  assert.equal(knowledgePayload.code_sync_cron, base.code_sync_cron)
})

test('未保存字段比较只统计当前模块负责的字段', () => {
  const baseline = fullConfig()
  const current = fullConfig({ code_sync_cron: '*/5 * * * *', retention_detail_days: 5 })
  assert.deepEqual(changedSyncConfigFields(current, baseline, SCHEDULES_SYNC_FIELDS), ['code_sync_cron'])
  assert.deepEqual(changedSyncConfigFields(current, baseline, RETENTION_SYNC_FIELDS), ['retention_detail_days'])
  assert.deepEqual(changedSyncConfigFields(current, baseline, GATEWAY_SYNC_FIELDS), [])
})

test('同步配置校验保持原字段语义并给出可定位错误', () => {
  assert.equal(validateSchedulesConfig(fullConfig()), '')
  assert.match(validateSchedulesConfig(fullConfig({ code_sync_cron: 'bad' })), /代码同步 Cron/)
  assert.match(validateSchedulesConfig(fullConfig({ workflow_start_time: '25:00' })), /HH:MM/)
  assert.match(validateSchedulesConfig(fullConfig({ workflow_max_concurrent_runs: 0 })), /全局并发/)
  assert.match(validateSchedulesConfig(fullConfig({ workflow_task_rerun_days: -1 })), /重开期限/)
  assert.match(validateSchedulesConfig(fullConfig({ understand_timeout_minutes: 0 })), /代码理解超时/)

  assert.equal(validateRetentionConfig(fullConfig()), '')
  assert.match(validateRetentionConfig(fullConfig({ retention_detail_days: 0 })), /详情保留天数/)
  assert.match(
    validateRetentionConfig(fullConfig({ retention_detail_days: 70, retention_history_days: 60 })),
    /不能小于详情保留天数/,
  )
  assert.match(validateRetentionConfig(fullConfig({ retention_cleanup_time: '7:00' })), /HH:MM/)

  assert.equal(validateGatewayConfig(fullConfig()), '')
  assert.match(validateGatewayConfig(fullConfig({ mcp_timeout_seconds: 0 })), /MCP 超时/)

  assert.equal(validateKnowledgeSyncConfig(fullConfig()), '')
  assert.match(validateKnowledgeSyncConfig(fullConfig({ artifact_search_cache_ttl_hours: 169 })), /1～168/)
  assert.equal(isWorkflowTimeValid('7:05'), true)
  assert.equal(isRetentionTimeValid('7:05'), false)
  assert.ok(formatNextCronRuns('0 * * * *'))
  assert.equal(formatNextCronRuns('bad'), null)
})
