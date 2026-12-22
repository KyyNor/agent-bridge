<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { api } from '@/api/client'
import type { SchedulerStatus } from '@/api/types'
import { RETENTION_SYNC_FIELDS } from '@/lib/syncConfigFields'
import { isPositiveInteger, isRetentionTimeValid, validateRetentionConfig } from '@/lib/syncConfigValidation'
import { isRetentionShortened, retentionWindowPreview } from '@/lib/retentionPreview'
import { useSettingsAnchorScroll } from '@/composables/useSettingsAnchorScroll'
import { useSyncConfigSection } from '@/composables/useSyncConfigSection'
import { useUnsavedChangesGuard } from '@/composables/useUnsavedChangesGuard'
import { confirm } from '@/composables/useConfirm'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { LoadingState } from '@/components/ui/feedback'
import SettingsCard from '@/components/settings/SettingsCard.vue'
import SettingsField from '@/components/settings/SettingsField.vue'
import SettingsSaveBar from '@/components/settings/SettingsSaveBar.vue'
import SchedulerStatusPanel from '@/components/settings/SchedulerStatusPanel.vue'

const {
  loading,
  saving,
  loadError,
  saveError,
  saveMessage,
  baseline,
  form,
  dirty,
  dirtyCount,
  load: loadSyncConfig,
  save: saveSyncConfig,
} = useSyncConfigSection(RETENTION_SYNC_FIELDS, {
  successMessage: '保留策略已保存，数据生命周期清理已按新窗口执行',
})

const schedulerStatus = ref<SchedulerStatus | null>(null)
const schedulerLoading = ref(true)
const schedulerError = ref('')
const acknowledged = ref(false)

const detailValid = computed(() => isPositiveInteger(form.value.retention_detail_days))
const historyValid = computed(() => isPositiveInteger(form.value.retention_history_days))
const orderValid = computed(() => detailValid.value && historyValid.value
  && form.value.retention_detail_days <= form.value.retention_history_days)
const timeValid = computed(() => isRetentionTimeValid(form.value.retention_cleanup_time))
const validationError = computed(() => validateRetentionConfig(form.value))
const retentionValid = computed(() => validationError.value === '')
const preview = computed(() => retentionWindowPreview(
  Number(form.value.retention_detail_days),
  Number(form.value.retention_history_days),
))
const shortened = computed(() => {
  if (!baseline.value || !orderValid.value) return false
  return isRetentionShortened(
    {
      detailDays: form.value.retention_detail_days,
      historyDays: form.value.retention_history_days,
    },
    {
      detailDays: baseline.value.retention_detail_days,
      historyDays: baseline.value.retention_history_days,
    },
  )
})
const saveBlocked = computed(() => !retentionValid.value || (shortened.value && !acknowledged.value))

watch(shortened, (value) => {
  if (!value) acknowledged.value = false
})

useUnsavedChangesGuard(() => dirty.value, {
  message: '数据保留设置还有未保存的修改，离开后这些修改会丢失。',
})
useSettingsAnchorScroll(() => !loading.value)

async function loadSchedulerStatus() {
  schedulerLoading.value = true
  schedulerError.value = ''
  try {
    schedulerStatus.value = await api.getSchedulerStatus()
  } catch (error: any) {
    schedulerStatus.value = null
    schedulerError.value = error?.message || '无法获取数据生命周期调度状态'
  } finally {
    schedulerLoading.value = false
  }
}

async function saveRetention() {
  if (!retentionValid.value) {
    await saveSyncConfig(validationError.value)
    return
  }
  if (shortened.value && !acknowledged.value) return
  if (shortened.value) {
    const accepted = await confirm({
      title: '缩短数据保留窗口',
      description: '保存后会立即按新的保留窗口执行一轮数据生命周期清理，超出新窗口的历史数据将被删除且不可恢复。',
      destructive: true,
      confirmText: '确认保存并清理',
    })
    if (!accepted) return
  }
  const saved = await saveSyncConfig(validationError.value)
  if (saved) {
    acknowledged.value = false
    void loadSchedulerStatus()
  }
}

onMounted(() => {
  void Promise.all([loadSyncConfig(), loadSchedulerStatus()])
})
</script>

<template>
  <div class="space-y-5">
    <div class="space-y-1.5">
      <div class="flex flex-wrap items-center gap-1.5">
        <Badge variant="secondary" class="bg-warning-soft text-warning-soft-fg">缩短窗口需确认</Badge>
        <Badge variant="outline">保存后立即清理</Badge>
      </div>
      <p class="max-w-3xl text-xs leading-relaxed text-muted-foreground">
        统一管理运行详情与历史数据的保留窗口、每日清理时间和清理副作用。运行中 / 待处理任务与 is_current 工作流产物永不清理；
        业务台账、知识库与文档、权限、Script / Skill / Workflow 定义与 workflow_tasks 不进 TTL。
      </p>
    </div>

    <div v-if="loading">
      <SettingsCard><LoadingState compact label="加载保留策略…" /></SettingsCard>
    </div>
    <div
      v-else-if="loadError"
      role="alert"
      class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
    >
      <span>{{ loadError }}</span>
      <Button variant="outline" size="sm" @click="loadSyncConfig">重试</Button>
    </div>
    <template v-else>
      <SettingsCard
        anchor="retention"
        title="保留窗口"
        description="每天在清理时间执行一次数据生命周期清理。缩短任一窗口会立即按新窗口清理，超出部分的历史数据不可恢复。"
      >
        <SettingsField
          label="详情保留天数（天）"
          for-id="retention-detail-days"
          :error="detailValid ? '' : '请输入正整数'"
        >
          <Input
            id="retention-detail-days"
            v-model.number="form.retention_detail_days"
            type="number"
            min="1"
            placeholder="20"
            class="w-32 font-mono text-sm"
          />
          <template #hint>
            Agent 运行详情、工具调用请求/响应与运行目录完整保留最近 {{ form.retention_detail_days || '—' }} 天（默认 20）。
          </template>
        </SettingsField>
        <SettingsField
          label="历史保留天数（天）"
          for-id="retention-history-days"
          :error="!historyValid ? '请输入正整数' : (!orderValid ? '不能小于详情保留天数' : '')"
        >
          <Input
            id="retention-history-days"
            v-model.number="form.retention_history_days"
            type="number"
            min="1"
            placeholder="60"
            class="w-32 font-mono text-sm"
          />
          <template #hint>
            <template v-if="orderValid">
              超过详情窗口后清理大字段仅留轻量摘要，超过 {{ form.retention_history_days }} 天的历史记录删除（默认 60）。
            </template>
          </template>
        </SettingsField>
        <SettingsField
          label="每日清理时间"
          for-id="retention-cleanup-time"
          :error="timeValid ? '' : '请输入 HH:MM 时间（24 小时制）'"
        >
          <Input
            id="retention-cleanup-time"
            v-model="form.retention_cleanup_time"
            type="text"
            placeholder="22:00"
            class="w-32 font-mono text-sm"
          />
          <template #hint>
            <template v-if="timeValid">
              每天 {{ form.retention_cleanup_time }} 执行一次数据生命周期清理（运行日志、工作流历史与运行目录），按部署机器本地时间执行。
            </template>
          </template>
        </SettingsField>

        <div class="rounded-md border border-border bg-muted/20 p-3">
          <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
            <span class="font-medium text-foreground">保留窗口预览</span>
            <span class="text-muted-foreground">{{ preview.summary }}</span>
          </div>
          <div
            class="mt-2 flex h-2.5 w-full overflow-hidden rounded-sm bg-secondary"
            role="img"
            :aria-label="`保留窗口预览：${preview.summary}`"
          >
            <div v-if="preview.keepWidthPct > 0" class="h-full bg-primary" :style="{ width: `${preview.keepWidthPct}%` }" />
            <div v-if="preview.slimWidthPct > 0" class="h-full bg-warning" :style="{ width: `${preview.slimWidthPct}%` }" />
            <div v-if="preview.dropWidthPct > 0" class="h-full bg-destructive" :style="{ width: `${preview.dropWidthPct}%` }" />
          </div>
          <div class="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-muted-foreground">
            <span class="inline-flex items-center gap-1.5">
              <span class="h-2 w-2 rounded-full bg-primary" aria-hidden="true" />{{ preview.keepLabel }}
            </span>
            <span class="inline-flex items-center gap-1.5">
              <span class="h-2 w-2 rounded-full bg-warning" aria-hidden="true" />{{ preview.slimLabel }}
            </span>
            <span class="inline-flex items-center gap-1.5">
              <span class="h-2 w-2 rounded-full bg-destructive" aria-hidden="true" />{{ preview.dropLabel }}
            </span>
          </div>
        </div>

        <div
          v-if="shortened"
          class="space-y-2 rounded-md border border-warning/30 bg-warning-soft p-3 text-xs text-warning-soft-fg"
        >
          <p>
            <strong>缩短保留窗口：</strong>保存后会立即按新窗口执行一轮清理，超出新窗口的历史数据将不可恢复。请勾选确认后保存。
          </p>
          <label class="flex items-start gap-2">
            <input v-model="acknowledged" type="checkbox" class="mt-0.5 h-4 w-4">
            我已了解影响，确认缩短保留窗口并立即清理
          </label>
        </div>

        <div class="rounded-md border border-border bg-muted/20 p-3 text-xs leading-relaxed text-muted-foreground">
          保存会立即触发一轮数据生命周期清理并刷新调度器。Phase 2 将把清理副作用与保留字段变化绑定，避免在其他配置页保存时误触发清理。
        </div>
      </SettingsCard>

      <SettingsCard
        anchor="retention-status"
        title="生命周期调度状态"
        description="只读展示数据生命周期调度器状态；刷新按钮只重新拉取状态。"
      >
        <template v-slot:badge>
          <Badge variant="outline">只读</Badge>
        </template>
        <template #actions>
          <Button variant="outline" size="sm" :disabled="schedulerLoading" @click="loadSchedulerStatus">
            {{ schedulerLoading ? '刷新中…' : '刷新状态' }}
          </Button>
        </template>
        <LoadingState v-if="schedulerLoading" compact label="加载生命周期状态…" />
        <div
          v-else-if="schedulerError"
          role="alert"
          class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
        >
          <span>{{ schedulerError }}</span>
          <Button variant="outline" size="sm" @click="loadSchedulerStatus">重试</Button>
        </div>
        <SchedulerStatusPanel v-else :status="schedulerStatus" mode="retention" />
      </SettingsCard>
    </template>

    <SettingsSaveBar
      :actions="[{
        key: 'retention',
        label: '保存保留策略',
        dirty: dirty,
        saving: saving,
        disabled: saveBlocked,
        error: saveError,
        success: saveMessage,
        onSave: saveRetention,
      }]"
      :dirty-count="dirtyCount"
      :hint="shortened && !acknowledged ? '缩短保留窗口需要先勾选确认，保存时会再次确认并立即清理。' : '保存后后端会立即执行一轮数据生命周期清理并刷新调度器。'"
    />
  </div>
</template>
