import type { WorkspaceModelConfig, WorkspaceModelFetchItem } from '../api/types'

export function modelConfigFor(id: string, configs: ReadonlyMap<string, WorkspaceModelConfig>): WorkspaceModelConfig {
  const key = id.trim()
  return configs.get(key) ?? { id: key, context_window: 0, max_tokens: 0, supports_vision: false }
}

function isTokenLimit(value: number) {
  return Number.isInteger(value) && value >= 0 && value <= 10_000_000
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
