import { computed, ref, watch } from 'vue'
import { api } from '../api/client'
import type { KnowledgeSyncConfig } from '../api/types'
import {
  SYNC_CONFIG_DEFAULTS,
  changedSyncConfigFields,
  mergeSyncConfigForFields,
  type SyncConfigField,
} from '../lib/syncConfigFields'

/**
 * `knowledge_sync_config` 单行表在设置中心跨多个页面展示。
 *
 * Phase 1 后端仍只支持整行 PUT：每个页面加载完整行作为基准，保存时只覆盖本页字段，
 * 其余字段沿用已加载的完整行，避免不同页面互相清空配置。
 */
export function useSyncConfigSection(
  fields: readonly SyncConfigField[],
  options: { successMessage?: string } = {},
) {
  const loading = ref(true)
  const saving = ref(false)
  const loadError = ref('')
  const saveError = ref('')
  const saveMessage = ref('')
  const baseline = ref<KnowledgeSyncConfig | null>(null)
  const form = ref<KnowledgeSyncConfig>({ ...SYNC_CONFIG_DEFAULTS })

  const dirtyFields = computed<SyncConfigField[]>(() => {
    if (!baseline.value) return []
    return changedSyncConfigFields(form.value, baseline.value, fields)
  })
  const dirty = computed(() => dirtyFields.value.length > 0)
  const dirtyCount = computed(() => dirtyFields.value.length)

  watch(dirty, (isDirty, wasDirty) => {
    if (isDirty !== wasDirty) {
      saveError.value = ''
      if (isDirty) saveMessage.value = ''
    }
  })

  async function load() {
    loading.value = true
    loadError.value = ''
    try {
      const config = await api.getSyncConfig()
      baseline.value = { ...config }
      form.value = { ...config }
      saveError.value = ''
      saveMessage.value = ''
    } catch (error: any) {
      loadError.value = error?.message || '加载同步配置失败'
    } finally {
      loading.value = false
    }
  }

  async function save(validationError = ''): Promise<boolean> {
    saveError.value = ''
    saveMessage.value = ''
    if (validationError) {
      saveError.value = validationError
      return false
    }
    if (!baseline.value) {
      saveError.value = '配置尚未加载完成'
      return false
    }
    saving.value = true
    try {
      const payload = mergeSyncConfigForFields(baseline.value, form.value, fields)
      const saved = await api.saveSyncConfig(payload)
      const next = { ...form.value, ...saved }
      baseline.value = { ...next }
      form.value = { ...next }
      saveMessage.value = options.successMessage ?? '配置已保存'
      return true
    } catch (error: any) {
      saveError.value = error?.message || '保存配置失败'
      return false
    } finally {
      saving.value = false
    }
  }

  function reset() {
    if (!baseline.value) return
    form.value = { ...baseline.value }
    saveError.value = ''
    saveMessage.value = ''
  }

  return {
    loading,
    saving,
    loadError,
    saveError,
    saveMessage,
    baseline,
    form,
    dirty,
    dirtyCount,
    dirtyFields,
    load,
    save,
    reset,
  }
}
