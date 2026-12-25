import { computed, reactive } from 'vue'
import { api } from '../../../api/client'
import type {
  AccessGroup,
  DshGroupConfig,
  DshRuntimeConfig,
  PiVersions,
  WorkspaceModelConfig,
} from '../../../api/types'
import {
  configsFromFetchedModels,
  modelConfigFor,
  modelSyncSummaryText,
  workspaceModelFetchMessage,
  workspaceModelFetchPayload,
  workspaceModelListError,
  workspaceRuntimeFormFromConfig,
} from '../../../lib/workspaceModelConfig'
import {
  buildWorkspaceRuntimeUpdate,
  workspaceRuntimeDirtyKey,
  type WorkspaceRuntimeDraft,
} from '../../../lib/workspaceRuntimeSave'
import { browserRemoteResourcesError, browserResourcesError } from '../../../lib/workspaceBrowserResources'

export interface WorkspaceModelRow {
  key: number
  id: string
  config: WorkspaceModelConfig
}

export interface WorkspaceRuntimeFormState {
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
  model_sync_enabled: boolean
  model_sync_interval_minutes: number
  rows: { key: number; id: string }[]
  settings: Map<string, WorkspaceModelConfig>
}

export interface WorkspaceRuntimeState {
  runtimeConfig: DshRuntimeConfig | null
  form: WorkspaceRuntimeFormState
  runtimeLoading: boolean
  runtimeSaving: boolean
  runtimeLoadError: string
  runtimeSaveError: string
  runtimeMessage: string
  aiVisionPassword: string
  aiVisionClearPassword: boolean
  modelFetching: boolean
  modelFetchError: string
  modelFetchMessage: string
  modelFetchApiKey: string
  modelSyncApiKey: string
  modelSyncClearApiKey: boolean
  modelSyncing: boolean
  modelSyncError: string
  modelSyncMessage: string
  piVersions: PiVersions | null
  piVersionsLoading: boolean
  piVersionsError: string
  groupConfigs: DshGroupConfig[]
  groups: AccessGroup[]
  groupLoading: boolean
  groupError: string
  groupsError: string
  groupMessage: string
  showGroupDialog: boolean
  groupSaving: boolean
  groupDialogError: string
  editingGroupKey: string | null
  groupExpectedEditToken: string | null
  groupForm: {
    group_key: string
    linux_user: string
    default_model: string
    api_key: string
    clear_api_key: boolean
  }
  baselineKey: string
}

export interface WorkspaceRuntimeContext {
  state: WorkspaceRuntimeState
  readonly idleTimeoutValid: boolean
  readonly modelRows: WorkspaceModelRow[]
  readonly modelIds: string[]
  readonly modelOptions: string[]
  readonly modelListError: string
  readonly defaultModelValid: boolean
  readonly aiVisionValid: boolean
  readonly modelSyncIntervalValid: boolean
  readonly runtimeValid: boolean
  readonly runtimeDirty: boolean
  readonly availableGroupOptions: AccessGroup[]
  readonly configuredGroupKeys: Set<string>
  loadAll(): Promise<void>
  loadRuntimeConfig(): Promise<void>
  loadPiVersions(): Promise<void>
  loadGroupConfigs(): Promise<void>
  loadGroups(): Promise<void>
  removeModelRow(key: number): void
  fetchModelsFromEndpoint(): Promise<void>
  syncModelsNow(): Promise<void>
  updateModel(model: WorkspaceModelConfig, updates: Partial<Omit<WorkspaceModelConfig, 'id'>>): void
  saveRuntimeConfig(): Promise<boolean>
  openCreateDialog(): void
  openEditDialog(config: DshGroupConfig): void
  saveGroupConfig(): Promise<void>
}

let nextRowKey = 0

function createRuntimeForm(config?: DshRuntimeConfig): WorkspaceRuntimeFormState {
  const { models, ...fields } = workspaceRuntimeFormFromConfig(config)
  const uniqueModels = models.map(model => ({ ...model }))
  return {
    web_command: fields.web_command,
    pi_web_command: fields.pi_web_command,
    orca_command: fields.orca_command,
    idle_timeout_minutes: fields.idle_timeout_minutes,
    base_url: fields.base_url,
    default_model: fields.default_model,
    ai_vision_enabled: fields.ai_vision_enabled,
    ai_vision_url: fields.ai_vision_url,
    ai_vision_email: fields.ai_vision_email,
    ai_vision_space_id: fields.ai_vision_space_id,
    ai_vision_collection_mode: fields.ai_vision_collection_mode as 'full' | 'privacy',
    browser_enabled: fields.browser_enabled,
    browser_image: fields.browser_image,
    browser_idle_timeout_minutes: fields.browser_idle_timeout_minutes,
    browser_max_containers: fields.browser_max_containers,
    browser_memory_mb: fields.browser_memory_mb,
    browser_cpus: fields.browser_cpus,
    browser_internal_base_url: fields.browser_internal_base_url,
    browser_gpu_mode: fields.browser_gpu_mode,
    browser_gpu_device: fields.browser_gpu_device,
    browser_gpu_method: fields.browser_gpu_method,
    browser_remote_ssh_target: fields.browser_remote_ssh_target,
    browser_remote_ssh_port: fields.browser_remote_ssh_port,
    browser_remote_ssh_key_path: fields.browser_remote_ssh_key_path,
    clear_browser_remote_ssh_key_path: fields.clear_browser_remote_ssh_key_path,
    browser_remote_proxy_host: fields.browser_remote_proxy_host,
    browser_remote_data_root: fields.browser_remote_data_root,
    browser_remote_home_root: fields.browser_remote_home_root,
    browser_remote_port_pool: fields.browser_remote_port_pool,
    browser_remote_cpus: fields.browser_remote_cpus,
    browser_remote_memory_mb: fields.browser_remote_memory_mb,
    browser_remote_internal_base_url: fields.browser_remote_internal_base_url,
    model_sync_enabled: fields.model_sync_enabled,
    model_sync_interval_minutes: fields.model_sync_interval_minutes,
    rows: uniqueModels.map(model => ({ key: nextRowKey++, id: model.id })),
    settings: new Map(uniqueModels.map(model => [model.id, model])),
  }
}

export function useWorkspaceRuntimeSettings(): WorkspaceRuntimeContext {
  const state = reactive<WorkspaceRuntimeState>({
    runtimeConfig: null,
    form: createRuntimeForm(),
    runtimeLoading: true,
    runtimeSaving: false,
    runtimeLoadError: '',
    runtimeSaveError: '',
    runtimeMessage: '',
    aiVisionPassword: '',
    aiVisionClearPassword: false,
    modelFetching: false,
    modelFetchError: '',
    modelFetchMessage: '',
    modelFetchApiKey: '',
    modelSyncApiKey: '',
    modelSyncClearApiKey: false,
    modelSyncing: false,
    modelSyncError: '',
    modelSyncMessage: '',
    piVersions: null,
    piVersionsLoading: true,
    piVersionsError: '',
    groupConfigs: [],
    groups: [],
    groupLoading: true,
    groupError: '',
    groupsError: '',
    groupMessage: '',
    showGroupDialog: false,
    groupSaving: false,
    groupDialogError: '',
    editingGroupKey: null,
    groupExpectedEditToken: null,
    groupForm: {
      group_key: '',
      linux_user: '',
      default_model: '',
      api_key: '',
      clear_api_key: false,
    },
    baselineKey: '',
  })

  const modelRows = computed<WorkspaceModelRow[]>(() => state.form.rows.map(row => ({
    ...row,
    config: modelConfigFor(row.id, state.form.settings),
  })))
  const modelOptions = computed(() => state.runtimeConfig?.model_configs.map(model => model.id) ?? [])
  const modelIds = computed(() => [...new Set(modelRows.value.map(row => row.config.id).filter(Boolean))])
  const idleTimeoutValid = computed(
    () => Number.isInteger(state.form.idle_timeout_minutes) && state.form.idle_timeout_minutes >= 1,
  )
  const modelListError = computed(() => workspaceModelListError(
    modelRows.value.map(row => row.config),
    state.form.default_model,
    modelOptions.value,
    state.groupConfigs,
  ))
  const defaultModelValid = computed(
    () => !state.groupForm.default_model || modelOptions.value.includes(state.groupForm.default_model),
  )
  const aiVisionValid = computed(() => {
    const form = state.form
    if (!form.ai_vision_enabled) return true
    const passwordReady = Boolean(state.aiVisionPassword)
      || (Boolean(state.runtimeConfig?.ai_vision_password_set) && !state.aiVisionClearPassword)
    return Boolean(form.ai_vision_url.trim() && form.ai_vision_email.trim() && passwordReady)
  })
  const modelSyncIntervalValid = computed(
    () => Number.isInteger(state.form.model_sync_interval_minutes)
      && state.form.model_sync_interval_minutes >= 1
      && state.form.model_sync_interval_minutes <= 1440,
  )
  const browserResourcesValid = computed(
    () => !browserResourcesError(state.form.browser_memory_mb, state.form.browser_cpus),
  )
  const browserRemoteValid = computed(
    () => !browserRemoteResourcesError(
      state.form.browser_remote_memory_mb,
      state.form.browser_remote_cpus,
      state.form.browser_remote_ssh_port,
      state.form.browser_remote_port_pool,
    ),
  )
  const runtimeValid = computed(
    () => Boolean(state.runtimeConfig) && idleTimeoutValid.value && !modelListError.value
      && aiVisionValid.value && modelSyncIntervalValid.value && browserResourcesValid.value
      && browserRemoteValid.value,
  )
  const configuredGroupKeys = computed(() => new Set(state.groupConfigs.map(item => item.group_key)))
  const availableGroupOptions = computed(() =>
    state.groups.filter(group => group.status === 'active' && !configuredGroupKeys.value.has(group.group_key)),
  )

  function currentDraft(): WorkspaceRuntimeDraft {
    return {
      web_command: state.form.web_command,
      pi_web_command: state.form.pi_web_command,
      orca_command: state.form.orca_command,
      idle_timeout_minutes: state.form.idle_timeout_minutes,
      base_url: state.form.base_url,
      default_model: state.form.default_model,
      ai_vision_enabled: state.form.ai_vision_enabled,
      ai_vision_url: state.form.ai_vision_url,
      ai_vision_email: state.form.ai_vision_email,
      ai_vision_space_id: state.form.ai_vision_space_id,
      ai_vision_collection_mode: state.form.ai_vision_collection_mode,
      browser_enabled: state.form.browser_enabled,
      browser_image: state.form.browser_image,
      browser_idle_timeout_minutes: state.form.browser_idle_timeout_minutes,
      browser_max_containers: state.form.browser_max_containers,
      browser_memory_mb: state.form.browser_memory_mb,
      browser_cpus: state.form.browser_cpus,
      browser_internal_base_url: state.form.browser_internal_base_url,
      browser_gpu_mode: state.form.browser_gpu_mode,
      browser_gpu_device: state.form.browser_gpu_device,
      browser_gpu_method: state.form.browser_gpu_method,
      browser_remote_ssh_target: state.form.browser_remote_ssh_target,
      browser_remote_ssh_port: state.form.browser_remote_ssh_port,
      browser_remote_ssh_key_path: state.form.browser_remote_ssh_key_path,
      clear_browser_remote_ssh_key_path: state.form.clear_browser_remote_ssh_key_path,
      browser_remote_proxy_host: state.form.browser_remote_proxy_host,
      browser_remote_data_root: state.form.browser_remote_data_root,
      browser_remote_home_root: state.form.browser_remote_home_root,
      browser_remote_port_pool: state.form.browser_remote_port_pool,
      browser_remote_cpus: state.form.browser_remote_cpus,
      browser_remote_memory_mb: state.form.browser_remote_memory_mb,
      browser_remote_internal_base_url: state.form.browser_remote_internal_base_url,
      model_sync_enabled: state.form.model_sync_enabled,
      model_sync_interval_minutes: state.form.model_sync_interval_minutes,
      models: modelRows.value.map(row => ({ ...row.config })).filter(model => model.id),
      aiVisionPassword: state.aiVisionPassword,
      clearAiVisionPassword: state.aiVisionClearPassword,
      modelSyncApiKey: state.modelSyncApiKey,
      clearModelSyncApiKey: state.modelSyncClearApiKey,
    }
  }

  const runtimeDirty = computed(() => Boolean(state.runtimeConfig)
    && workspaceRuntimeDirtyKey(currentDraft()) !== state.baselineKey)

  function applyConfig(config: DshRuntimeConfig) {
    state.runtimeConfig = config
    state.form = createRuntimeForm(config)
    state.aiVisionPassword = ''
    state.aiVisionClearPassword = false
    state.modelFetchApiKey = ''
    state.modelFetchError = ''
    state.modelFetchMessage = ''
    state.modelSyncApiKey = ''
    state.modelSyncClearApiKey = false
    state.modelSyncError = ''
    state.modelSyncMessage = ''
    state.runtimeSaveError = ''
    state.runtimeMessage = ''
    state.baselineKey = workspaceRuntimeDirtyKey(currentDraft())
  }

  async function loadRuntimeConfig() {
    state.runtimeLoading = true
    state.runtimeLoadError = ''
    try {
      applyConfig(await api.getDshRuntimeConfig())
    } catch (error: any) {
      state.runtimeConfig = null
      state.baselineKey = ''
      state.runtimeLoadError = error?.message || '无法加载工作台运行配置'
    } finally {
      state.runtimeLoading = false
    }
  }

  async function loadPiVersions() {
    state.piVersionsLoading = true
    state.piVersionsError = ''
    try {
      state.piVersions = await api.getPiVersions()
    } catch (error: any) {
      state.piVersions = null
      state.piVersionsError = error?.message || '无法加载 Pi 依赖版本'
    } finally {
      state.piVersionsLoading = false
    }
  }

  async function loadGroupConfigs() {
    state.groupLoading = true
    state.groupError = ''
    try {
      state.groupConfigs = await api.listDshGroupConfigs()
    } catch (error: any) {
      state.groupConfigs = []
      state.groupError = error?.message || '无法加载工作台组配置'
    } finally {
      state.groupLoading = false
    }
  }

  async function loadGroups() {
    state.groupsError = ''
    try {
      state.groups = await api.listAccessGroups()
    } catch (error: any) {
      state.groups = []
      state.groupsError = error?.message || '无法加载小组列表'
    }
  }

  async function loadAll() {
    await Promise.all([loadRuntimeConfig(), loadGroupConfigs(), loadGroups(), loadPiVersions()])
  }

  function removeModelRow(key: number) {
    state.form.rows = state.form.rows.filter(row => row.key !== key)
  }

  async function fetchModelsFromEndpoint() {
    if (state.modelFetching) return
    state.modelFetching = true
    state.modelFetchError = ''
    state.modelFetchMessage = ''
    try {
      const result = await api.fetchDshRuntimeModels(
        workspaceModelFetchPayload(state.form.base_url, state.modelFetchApiKey),
      )
      state.form.settings = configsFromFetchedModels(result.models, state.form.settings)
      state.form.rows = result.models.map(model => ({ key: nextRowKey++, id: model.id }))
      state.modelFetchApiKey = ''
      state.modelFetchMessage = workspaceModelFetchMessage(result)
    } catch (error: any) {
      state.modelFetchError = error?.message || '获取模型列表失败'
    } finally {
      state.modelFetching = false
    }
  }

  function updateModel(model: WorkspaceModelConfig, updates: Partial<Omit<WorkspaceModelConfig, 'id'>>) {
    state.form.settings.set(model.id, { ...model, ...updates })
  }

  async function syncModelsNow() {
    if (state.modelSyncing) return
    state.modelSyncing = true
    state.modelSyncError = ''
    state.modelSyncMessage = ''
    try {
      // 同步接口读取已保存配置；若表单有未保存修改（如刚填写的专用 Key 或 Base URL），
      // 必须先保存再同步，否则会拿旧配置发起请求导致 401 或同步到错误端点。
      if (runtimeDirty.value) {
        const saved = await saveRuntimeConfig()
        if (!saved) {
          state.modelSyncError = !runtimeValid.value
            ? '运行配置校验未通过，已中止同步，请先修正表单'
            : state.runtimeSaveError || '保存运行配置失败，已中止同步'
          return
        }
      }
      const result = await api.syncDshRuntimeModels()
      if (result.changed) {
        applyConfig(result.config)
      } else if (state.runtimeConfig) {
        state.runtimeConfig = { ...state.runtimeConfig, ...syncStatusFromConfig(result.config) }
      }
      if (result.status === 'succeeded') {
        state.modelSyncMessage = result.changed
          ? `同步完成：${modelSyncSummaryText(result.last_summary)}`
          : '同步完成，模型目录无变化'
      } else {
        state.modelSyncError = result.last_error || (result.status === 'skipped' ? '同步已跳过' : '同步失败')
      }
    } catch (error: any) {
      state.modelSyncError = error?.message || '立即同步失败'
    } finally {
      state.modelSyncing = false
    }
  }

  function syncStatusFromConfig(config: DshRuntimeConfig) {
    return {
      model_sync_last_run_at: config.model_sync_last_run_at,
      model_sync_last_success_at: config.model_sync_last_success_at,
      model_sync_last_error: config.model_sync_last_error,
      model_sync_last_summary: config.model_sync_last_summary,
      model_sync_api_key_set: config.model_sync_api_key_set,
      edit_token: config.edit_token,
    }
  }

  let saveInFlight: Promise<boolean> | null = null

  async function performSaveRuntimeConfig(): Promise<boolean> {
    state.runtimeSaving = true
    state.runtimeSaveError = ''
    state.runtimeMessage = ''
    try {
      const saved = await api.saveDshRuntimeConfig(
        buildWorkspaceRuntimeUpdate(currentDraft(), state.runtimeConfig?.edit_token),
      )
      // applyConfig 用服务端响应刷新 edit_token、基线快照与 model_sync_api_key_set 等状态。
      applyConfig(saved)
      state.runtimeMessage = '运行配置已保存，下次启动工作台时生效'
      return true
    } catch (error: any) {
      state.runtimeSaveError = error?.message || '保存失败'
      return false
    } finally {
      state.runtimeSaving = false
    }
  }

  async function saveRuntimeConfig(): Promise<boolean> {
    if (!state.runtimeConfig || !runtimeValid.value) return false
    // 并发点击（例如保存进行中又点「立即同步」）共用同一保存请求，避免携带旧编辑令牌重复提交。
    if (saveInFlight) return saveInFlight
    saveInFlight = performSaveRuntimeConfig().finally(() => {
      saveInFlight = null
    })
    return saveInFlight
  }

  function openCreateDialog() {
    state.editingGroupKey = null
    state.groupExpectedEditToken = ''
    state.groupDialogError = ''
    state.groupMessage = ''
    state.groupForm = {
      group_key: availableGroupOptions.value[0]?.group_key || '',
      linux_user: '',
      default_model: '',
      api_key: '',
      clear_api_key: false,
    }
    state.showGroupDialog = true
  }

  function openEditDialog(config: DshGroupConfig) {
    state.editingGroupKey = config.group_key
    state.groupExpectedEditToken = config.edit_token
    state.groupDialogError = ''
    state.groupMessage = ''
    state.groupForm = {
      group_key: config.group_key,
      linux_user: config.linux_user,
      default_model: config.default_model,
      api_key: '',
      clear_api_key: false,
    }
    state.showGroupDialog = true
  }

  async function saveGroupConfig() {
    if (!defaultModelValid.value) {
      state.groupDialogError = '默认模型必须在全局可用模型列表中'
      return
    }
    const groupKey = state.editingGroupKey || state.groupForm.group_key
    if (!groupKey) {
      state.groupDialogError = '请先在用户与权限中创建小组并选择'
      return
    }
    state.groupSaving = true
    state.groupDialogError = ''
    try {
      const saved = await api.saveDshGroupConfig(groupKey, {
        linux_user: state.groupForm.linux_user.trim() || groupKey,
        default_model: state.groupForm.default_model.trim(),
        api_key: state.groupForm.api_key || null,
        clear_api_key: state.groupForm.clear_api_key,
        expected_edit_token: state.groupExpectedEditToken,
      })
      const index = state.groupConfigs.findIndex(item => item.group_key === saved.group_key)
      if (index >= 0) state.groupConfigs[index] = saved
      else state.groupConfigs.push(saved)
      state.showGroupDialog = false
      state.groupMessage = '组级配置已保存'
    } catch (error: any) {
      state.groupDialogError = error?.message || '保存失败'
    } finally {
      state.groupSaving = false
    }
  }

  return {
    state,
    get idleTimeoutValid() { return idleTimeoutValid.value },
    get modelRows() { return modelRows.value },
    get modelIds() { return modelIds.value },
    get modelOptions() { return modelOptions.value },
    get modelListError() { return modelListError.value },
    get defaultModelValid() { return defaultModelValid.value },
    get aiVisionValid() { return aiVisionValid.value },
    get modelSyncIntervalValid() { return modelSyncIntervalValid.value },
    get runtimeValid() { return runtimeValid.value },
    get runtimeDirty() { return runtimeDirty.value },
    get availableGroupOptions() { return availableGroupOptions.value },
    get configuredGroupKeys() { return configuredGroupKeys.value },
    loadAll,
    loadRuntimeConfig,
    loadPiVersions,
    loadGroupConfigs,
    loadGroups,
    removeModelRow,
    fetchModelsFromEndpoint,
    syncModelsNow,
    updateModel,
    saveRuntimeConfig,
    openCreateDialog,
    openEditDialog,
    saveGroupConfig,
  }
}
