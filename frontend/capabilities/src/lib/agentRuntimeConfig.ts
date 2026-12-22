import type { AgentRuntimeConfig } from '../api/types'

export interface FixedAgentBackendDef {
  slug: string
  type: string
  command: string
  model: string | null
  effort: string | null
}

export const FIXED_AGENT_BACKEND_DEFS: FixedAgentBackendDef[] = [
  { slug: 'opencode', type: 'opencode', command: 'opencode', model: null, effort: null },
  { slug: 'codex', type: 'codex', command: 'codex', model: null, effort: null },
  { slug: 'pi', type: 'pi', command: 'pi', model: null, effort: null },
  { slug: 'dsh', type: 'dsh', command: 'dsh', model: null, effort: null },
]

/** 固定投影四个内置 Coding Agent 后端，忽略服务端未知后端。 */
export function normalizeFixedAgentRuntimeConfig(config: AgentRuntimeConfig): AgentRuntimeConfig {
  const bySlug = new Map(config.backends.map(item => [item.slug, item]))
  const backends = FIXED_AGENT_BACKEND_DEFS.map((def) => {
    const current = bySlug.get(def.slug)
    return {
      slug: def.slug,
      type: def.type,
      command: current?.command ?? def.command,
      model: current?.model ?? def.model,
      effort: current?.effort ?? null,
    }
  })
  const allowed = new Set(FIXED_AGENT_BACKEND_DEFS.map(item => item.slug))
  return {
    default_backend: allowed.has(config.default_backend) ? config.default_backend : '',
    migration_warnings: config.migration_warnings,
    backends,
    available_backends: config.available_backends,
    edit_token: config.edit_token,
  }
}

export function agentRuntimeSavePayload(config: AgentRuntimeConfig) {
  const normalized = normalizeFixedAgentRuntimeConfig(config)
  return {
    default_backend: normalized.default_backend,
    edit_token: normalized.edit_token,
    backends: normalized.backends.map(item => ({
      slug: item.slug.trim(),
      type: item.type,
      command: item.command?.trim() || null,
      model: item.model?.trim() || null,
      effort: item.effort?.trim() || null,
    })),
  }
}

/** 用于未保存变化比较：与服务端提交字段保持一致，忽略编辑令牌。 */
export function agentRuntimeEditableSnapshot(config: AgentRuntimeConfig): string {
  const { edit_token: _editToken, ...payload } = agentRuntimeSavePayload(config)
  return JSON.stringify(payload)
}

export function supportedEffortsFor(config: AgentRuntimeConfig, slug: string): string[] | null {
  const found = config.available_backends?.find(item => item.slug === slug)
  return found?.supported_efforts ?? null
}
