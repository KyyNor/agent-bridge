import type { DshRuntimeConfigUpdate, WorkspaceModelConfig } from '../api/types'

export interface WorkspaceRuntimeDraft {
  web_command: string
  pi_web_command: string
  orca_command: string
  idle_timeout_minutes: number
  base_url: string
  default_model: string
  ai_vision_enabled: boolean
  ai_vision_url: string
  ai_vision_email: string
  ai_vision_space_id: string
  ai_vision_collection_mode: 'full' | 'privacy'
  browser_enabled: boolean
  browser_image: string
  browser_idle_timeout_minutes: number
  browser_max_containers: number
  browser_memory_mb: number
  browser_cpus: number
  browser_internal_base_url: string
  browser_gpu_mode: 'off' | 'auto' | 'nvidia' | 'vaapi'
  browser_gpu_device: string
  browser_gpu_method: 'auto' | 'gpus' | 'cdi'
  browser_remote_ssh_target: string
  browser_remote_ssh_port: number
  browser_remote_ssh_key_path: string
  clear_browser_remote_ssh_key_path: boolean
  browser_remote_proxy_host: string
  browser_remote_data_root: string
  browser_remote_home_root: string
  browser_remote_port_pool: string
  browser_remote_cpus: number
  browser_remote_memory_mb: number
  browser_remote_internal_base_url: string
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
    idle_timeout_minutes: draft.idle_timeout_minutes,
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
    browser_enabled: draft.browser_enabled,
    browser_image: draft.browser_image.trim(),
    browser_idle_timeout_minutes: draft.browser_idle_timeout_minutes,
    browser_max_containers: draft.browser_max_containers,
    browser_memory_mb: draft.browser_memory_mb,
    browser_cpus: draft.browser_cpus,
    browser_internal_base_url: draft.browser_internal_base_url.trim(),
    browser_gpu_mode: draft.browser_gpu_mode,
    browser_gpu_device: draft.browser_gpu_device.trim(),
    browser_gpu_method: draft.browser_gpu_method,
    browser_remote_ssh_target: draft.browser_remote_ssh_target.trim(),
    browser_remote_ssh_port: draft.browser_remote_ssh_port,
    browser_remote_ssh_key_path: draft.browser_remote_ssh_key_path.trim() || null,
    clear_browser_remote_ssh_key_path: draft.clear_browser_remote_ssh_key_path,
    browser_remote_proxy_host: draft.browser_remote_proxy_host.trim(),
    browser_remote_data_root: draft.browser_remote_data_root.trim(),
    browser_remote_home_root: draft.browser_remote_home_root.trim(),
    browser_remote_port_pool: draft.browser_remote_port_pool.trim(),
    browser_remote_cpus: draft.browser_remote_cpus,
    browser_remote_memory_mb: draft.browser_remote_memory_mb,
    browser_remote_internal_base_url: draft.browser_remote_internal_base_url.trim(),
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
