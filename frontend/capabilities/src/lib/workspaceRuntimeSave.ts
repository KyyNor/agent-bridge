import type { DshRuntimeConfigUpdate, WorkspaceModelConfig } from '../api/types'

export interface WorkspaceRuntimeDraft {
  web_command: string
  pi_web_command: string
  orca_command: string
  kettu_command: string
  kettu_enabled: boolean
  idle_timeout_minutes: number
  client_session_ttl_minutes: number
  base_url: string
  default_model: string
  ai_vision_enabled: boolean
  ai_vision_url: string
  ai_vision_email: string
  ai_vision_space_id: string
  ai_vision_collection_mode: 'full' | 'privacy'
  model_sync_enabled?: boolean
  model_sync_interval_minutes?: number
  models: WorkspaceModelConfig[]
  aiVisionPassword: string
  clearAiVisionPassword: boolean
  modelSyncApiKey?: string
  clearModelSyncApiKey?: boolean
}

/** 构造工作台运行配置的整份 PUT 载荷，字段与历史行为保持一致。 */
export function buildWorkspaceRuntimeUpdate(
  draft: WorkspaceRuntimeDraft,
  editToken: string | null | undefined,
): DshRuntimeConfigUpdate {
  return {
    web_command: draft.web_command,
    pi_web_command: draft.pi_web_command,
    orca_command: draft.orca_command,
    kettu_command: draft.kettu_command,
    kettu_enabled: draft.kettu_enabled,
    idle_timeout_minutes: draft.idle_timeout_minutes,
    client_session_ttl_minutes: draft.client_session_ttl_minutes,
    base_url: draft.base_url.trim(),
    model_configs: draft.models.filter(model => model.id),
    default_model: draft.default_model,
    ai_vision_enabled: draft.ai_vision_enabled,
    ai_vision_url: draft.ai_vision_url.trim(),
    ai_vision_email: draft.ai_vision_email.trim(),
    ai_vision_password: draft.aiVisionPassword || null,
    clear_ai_vision_password: draft.clearAiVisionPassword,
    ai_vision_space_id: draft.ai_vision_space_id.trim(),
    ai_vision_collection_mode: draft.ai_vision_collection_mode,
    model_sync_enabled: draft.model_sync_enabled ?? false,
    model_sync_interval_minutes: draft.model_sync_interval_minutes ?? 10,
    model_sync_api_key: draft.modelSyncApiKey || null,
    clear_model_sync_api_key: draft.clearModelSyncApiKey ?? false,
    expected_edit_token: editToken ?? null,
  }
}

/** 比较运行时表单是否修改：不包含编辑令牌，但包含本次密码输入与清除开关。 */
export function workspaceRuntimeDirtyKey(draft: WorkspaceRuntimeDraft): string {
  return JSON.stringify(buildWorkspaceRuntimeUpdate(draft, null))
}
