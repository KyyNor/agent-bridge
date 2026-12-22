<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { api } from '@/api/client'
import type { SchedulerStatus } from '@/api/types'
import {
  SCHEDULE_CRON_FALLBACKS,
  formatNextCronRuns,
  isNonNegativeInteger,
  isPositiveInteger,
  isWorkflowTimeValid,
  validateSchedulesConfig,
} from '@/lib/syncConfigValidation'
import { SCHEDULES_SYNC_FIELDS } from '@/lib/syncConfigFields'
import { useSettingsAnchorScroll } from '@/composables/useSettingsAnchorScroll'
import { useSettingsTabs } from '@/composables/useSettingsTabs'
import { useSyncConfigSection } from '@/composables/useSyncConfigSection'
import { useUnsavedChangesGuard } from '@/composables/useUnsavedChangesGuard'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { LoadingState } from '@/components/ui/feedback'
import SettingsCard from '@/components/settings/SettingsCard.vue'
import SettingsField from '@/components/settings/SettingsField.vue'
import SettingsSaveBar from '@/components/settings/SettingsSaveBar.vue'
import SettingsTabs from '@/components/settings/SettingsTabs.vue'
import SchedulerStatusPanel from '@/components/settings/SchedulerStatusPanel.vue'

const tabKeys = ['knowledge-schedules', 'plugin-updates', 'workflow-schedule', 'scheduler-status'] as const
type ScheduleTab = typeof tabKeys[number]

const tabs: { key: ScheduleTab; label: string }[] = [
  { key: 'knowledge-schedules', label: '知识调度' },
  { key: 'plugin-updates', label: '插件更新' },
  { key: 'workflow-schedule', label: '工作流调度' },
  { key: 'scheduler-status', label: '调度状态' },
]

const { activeTab, setTab } = useSettingsTabs<ScheduleTab>(tabKeys, 'knowledge-schedules')
const activeTabModel = computed({
  get: () => activeTab.value,
  set: (value: string) => setTab(value as ScheduleTab),
})

const {
  loading,
  saving,
  loadError,
  saveError,
  saveMessage,
  form,
  dirty,
  dirtyCount,
  load: loadSyncConfig,
  save: saveSyncConfig,
} = useSyncConfigSection(SCHEDULES_SYNC_FIELDS, {
  successMessage: '调度配置已保存，调度器与数据生命周期任务已刷新',
})

const schedulerStatus = ref<SchedulerStatus | null>(null)
const schedulerLoading = ref(true)
const schedulerError = ref('')

const codeSyncNextRuns = computed(() => formatNextCronRuns(form.value.code_sync_cron))
const understandNextRuns = computed(() => formatNextCronRuns(form.value.understand_cron))
const uaPluginUpdateNextRuns = computed(() => formatNextCronRuns(
  form.value.ua_plugin_update_cron || SCHEDULE_CRON_FALLBACKS.ua_plugin_update_cron,
))
const claudeMemPluginUpdateNextRuns = computed(() => formatNextCronRuns(
  form.value.claude_mem_plugin_update_cron || SCHEDULE_CRON_FALLBACKS.claude_mem_plugin_update_cron,
))
const docSyncNextRuns = computed(() => formatNextCronRuns(
  form.value.doc_sync_cron || SCHEDULE_CRON_FALLBACKS.doc_sync_cron,
))

const workflowTimesValid = computed(() =>
  isWorkflowTimeValid(form.value.workflow_start_time) && isWorkflowTimeValid(form.value.workflow_stop_time))
const maxRunsValid = computed(() => isNonNegativeInteger(form.value.workflow_max_runs))
const maxConcurrentRunsValid = computed(() => isPositiveInteger(form.value.workflow_max_concurrent_runs))
const maxConcurrentRunsPerWorkflowValid = computed(
  () => isPositiveInteger(form.value.workflow_max_concurrent_runs_per_workflow))
const taskRerunDaysValid = computed(() => isNonNegativeInteger(form.value.workflow_task_rerun_days))
const workflowRuntimeValid = computed(() => isNonNegativeInteger(form.value.workflow_max_runtime_minutes))
const understandTimeoutValid = computed(() => isPositiveInteger(form.value.understand_timeout_minutes))
const validationError = computed(() => validateSchedulesConfig(form.value))
const schedulesValid = computed(() => validationError.value === '')

useUnsavedChangesGuard(() => dirty.value, {
  message: '调度与任务页面有未保存的修改，离开后这些修改会丢失。',
})
useSettingsAnchorScroll(() => !loading.value)

async function loadSchedulerStatus() {
  schedulerLoading.value = true
  schedulerError.value = ''
  try {
    schedulerStatus.value = await api.getSchedulerStatus()
  } catch (error: any) {
    schedulerStatus.value = null
    schedulerError.value = error?.message || '无法获取调度状态'
  } finally {
    schedulerLoading.value = false
  }
}

async function saveSchedules() {
  const saved = await saveSyncConfig(validationError.value)
  if (saved) void loadSchedulerStatus()
}

onMounted(() => {
  void Promise.all([loadSyncConfig(), loadSchedulerStatus()])
})
</script>

<template>
  <div class="space-y-5">
    <div class="flex flex-wrap items-start justify-between gap-3">
      <div class="space-y-1.5">
        <div class="flex flex-wrap items-center gap-1.5">
          <Badge variant="secondary" class="bg-info-soft text-info-soft-fg">保存后刷新调度器</Badge>
          <Badge variant="outline">整行兼容提交</Badge>
        </div>
        <p class="max-w-3xl text-xs leading-relaxed text-muted-foreground">
          集中管理代码同步、代码理解、插件更新、文档知识同步与工作流自动调度；只读查看实时调度状态。
        </p>
      </div>
    </div>

    <div v-if="loading">
      <SettingsCard><LoadingState compact label="加载调度配置…" /></SettingsCard>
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
      <SettingsTabs v-model="activeTabModel" :tabs="tabs" aria-label="调度配置分区" />

      <div v-show="activeTab === 'knowledge-schedules'" class="space-y-5">
        <SettingsCard
          anchor="knowledge-schedules"
          title="知识调度"
          description="代码同步、代码理解与文档知识同步的调度表达式；保存后刷新对应调度器。"
        >
          <SettingsField
            label="代码同步（CodeGraph）"
            for-id="schedule-code-sync-cron"
            :error="codeSyncNextRuns ? '' : '表达式无效'"
          >
            <Input
              id="schedule-code-sync-cron"
              v-model="form.code_sync_cron"
              placeholder="0 * * * *"
              class="w-44 font-mono text-xs"
            />
            <template #hint>
              <span v-if="codeSyncNextRuns" class="font-mono">{{ codeSyncNextRuns }}</span>
              <span v-else>Cron 5 段表达式</span>
            </template>
          </SettingsField>
          <SettingsField
            label="代码理解（Understand Anything）"
            for-id="schedule-understand-cron"
            :error="understandNextRuns ? '' : '表达式无效'"
          >
            <Input
              id="schedule-understand-cron"
              v-model="form.understand_cron"
              placeholder="0 2 * * *"
              class="w-44 font-mono text-xs"
            />
            <template #hint>
              <span v-if="understandNextRuns" class="font-mono">{{ understandNextRuns }}</span>
              <span v-else>Cron 5 段表达式</span>
            </template>
          </SettingsField>
          <SettingsField
            label="代码理解超时（分钟）"
            for-id="schedule-understand-timeout"
            :error="understandTimeoutValid ? '' : '请输入正整数'"
          >
            <Input
              id="schedule-understand-timeout"
              v-model.number="form.understand_timeout_minutes"
              type="number"
              min="1"
              placeholder="120"
              class="w-32 font-mono text-sm"
            />
            <template #hint>
              单次 Understand Anything 分析的墙钟上限，超时即终止（默认 120）。
            </template>
          </SettingsField>
          <SettingsField
            label="知识同步（文档知识同步）"
            for-id="schedule-doc-sync-cron"
            :error="docSyncNextRuns ? '' : '表达式无效'"
          >
            <Input
              id="schedule-doc-sync-cron"
              v-model="form.doc_sync_cron"
              placeholder="*/30 * * * *"
              class="w-44 font-mono text-xs"
            />
            <template #hint>
              <span v-if="docSyncNextRuns" class="font-mono">{{ docSyncNextRuns }}</span>
              <span v-else>Cron 5 段表达式</span>
            </template>
          </SettingsField>
        </SettingsCard>
      </div>

      <div v-show="activeTab === 'plugin-updates'" class="space-y-5">
        <SettingsCard
          anchor="plugin-updates"
          title="插件更新"
          description="Understand Anything 与 claude-mem 的插件 Git 源与定时更新；留空 Git URL 时不生成任务。"
        >
          <SettingsField
            label="UA Git URL"
            for-id="schedule-ua-git-url"
            hint="Understand Anything 插件源；原位于代码仓库管理卡片。"
          >
            <Input
              id="schedule-ua-git-url"
              v-model="form.ua_git_url"
              placeholder="https://github.com/Lum1104/Understand-Anything.git"
              class="font-mono text-xs"
            />
          </SettingsField>
          <SettingsField
            label="UA 插件更新 Cron（每周默认）"
            for-id="schedule-ua-plugin-cron"
            :error="uaPluginUpdateNextRuns ? '' : '表达式无效'"
          >
            <Input
              id="schedule-ua-plugin-cron"
              v-model="form.ua_plugin_update_cron"
              placeholder="0 3 * * 0"
              class="w-44 font-mono text-xs"
            />
            <template #hint>
              <span v-if="uaPluginUpdateNextRuns" class="font-mono">{{ uaPluginUpdateNextRuns }}</span>
              <span v-else>Cron 5 段表达式</span>
            </template>
          </SettingsField>
          <SettingsField
            label="Memory Git URL（claude-mem）"
            for-id="schedule-claude-mem-git-url"
            hint="claude-mem 插件源；原位于代码仓库管理卡片。"
          >
            <Input
              id="schedule-claude-mem-git-url"
              v-model="form.claude_mem_git_url"
              placeholder="https://github.com/thedotmack/claude-mem.git"
              class="font-mono text-xs"
            />
          </SettingsField>
          <SettingsField
            label="Memory 插件更新 Cron（claude-mem）"
            for-id="schedule-claude-mem-plugin-cron"
            :error="claudeMemPluginUpdateNextRuns ? '' : '表达式无效'"
          >
            <Input
              id="schedule-claude-mem-plugin-cron"
              v-model="form.claude_mem_plugin_update_cron"
              placeholder="30 3 * * 0"
              class="w-44 font-mono text-xs"
            />
            <template #hint>
              <span v-if="claudeMemPluginUpdateNextRuns" class="font-mono">{{ claudeMemPluginUpdateNextRuns }}</span>
              <span v-else>Cron 5 段表达式</span>
            </template>
          </SettingsField>
        </SettingsCard>
      </div>

      <div v-show="activeTab === 'workflow-schedule'" class="space-y-5">
        <SettingsCard
          anchor="workflow-schedule"
          title="工作流自动调度"
          description="控制自动调度的运行窗口、并发与运行时长上限；手动测试运行不计入单工作流运行上限。"
        >
          <SettingsField
            label="工作流调度窗口（Workflow）"
            :error="workflowTimesValid ? '' : '请输入 HH:MM 时间'"
            hint="每日窗口内持续轮转，跨夜自动续跑；24 小时制 HH:MM。"
          >
            <div class="flex flex-wrap items-center gap-2">
              <Input
                v-model="form.workflow_start_time"
                placeholder="22:00"
                aria-label="工作流调度开始时间"
                class="w-32 font-mono text-sm"
              />
              <span class="text-muted-foreground">→</span>
              <Input
                v-model="form.workflow_stop_time"
                placeholder="07:00"
                aria-label="工作流调度结束时间"
                class="w-32 font-mono text-sm"
              />
            </div>
          </SettingsField>
          <SettingsField
            label="单工作流运行上限（次/窗口）"
            for-id="schedule-workflow-max-runs"
            :error="maxRunsValid ? '' : '请输入非负整数'"
          >
            <Input
              id="schedule-workflow-max-runs"
              v-model.number="form.workflow_max_runs"
              type="number"
              min="0"
              placeholder="0"
              class="w-32 font-mono text-sm"
            />
            <template #hint>
              <template v-if="maxRunsValid">
                {{ form.workflow_max_runs > 0 ? `每个工作流每窗口最多自动运行 ${form.workflow_max_runs} 次（手动测试运行不计入）` : '不限（0）' }}
              </template>
            </template>
          </SettingsField>
          <SettingsField
            label="工作流全局并发（运行数）"
            for-id="schedule-workflow-max-concurrent"
            :error="maxConcurrentRunsValid ? '' : '请输入正整数'"
          >
            <Input
              id="schedule-workflow-max-concurrent"
              v-model.number="form.workflow_max_concurrent_runs"
              type="number"
              min="1"
              placeholder="4"
              class="w-32 font-mono text-sm"
            />
            <template #hint>
              <template v-if="maxConcurrentRunsValid">
                自动调度中，所有工作流合计最多同时运行 {{ form.workflow_max_concurrent_runs }} 个。
              </template>
            </template>
          </SettingsField>
          <SettingsField
            label="单工作流并发（运行数）"
            for-id="schedule-workflow-max-concurrent-per"
            :error="maxConcurrentRunsPerWorkflowValid ? '' : '请输入正整数'"
          >
            <Input
              id="schedule-workflow-max-concurrent-per"
              v-model.number="form.workflow_max_concurrent_runs_per_workflow"
              type="number"
              min="1"
              placeholder="2"
              class="w-32 font-mono text-sm"
            />
            <template #hint>
              <template v-if="maxConcurrentRunsPerWorkflowValid">
                自动调度中，同一工作流最多同时运行 {{ form.workflow_max_concurrent_runs_per_workflow }} 个。
              </template>
            </template>
          </SettingsField>
          <SettingsField
            label="工作流运行时长上限（分钟）"
            for-id="schedule-workflow-max-runtime"
            :error="workflowRuntimeValid ? '' : '请输入非负整数'"
          >
            <Input
              id="schedule-workflow-max-runtime"
              v-model.number="form.workflow_max_runtime_minutes"
              type="number"
              min="0"
              placeholder="30"
              class="w-32 font-mono text-sm"
            />
            <template #hint>
              <template v-if="workflowRuntimeValid">
                {{ form.workflow_max_runtime_minutes > 0 ? `单次工作流运行超过 ${form.workflow_max_runtime_minutes} 分钟即强制终止` : '不限（0，回退默认上限）' }}
              </template>
            </template>
          </SettingsField>
          <SettingsField
            label="任务重开期限（天）"
            for-id="schedule-workflow-rerun-days"
            :error="taskRerunDaysValid ? '' : '请输入非负整数'"
          >
            <Input
              id="schedule-workflow-rerun-days"
              v-model.number="form.workflow_task_rerun_days"
              type="number"
              min="0"
              placeholder="30"
              class="w-32 font-mono text-sm"
            />
            <template #hint>
              <template v-if="taskRerunDaysValid">
                同 workflow/task/version 完成后超过 {{ form.workflow_task_rerun_days }} 天，set task 会重新置为待处理。
              </template>
            </template>
          </SettingsField>
          <div class="flex flex-wrap items-center gap-2 border-t border-border pt-3">
            <Button as-child variant="outline" size="sm">
              <RouterLink to="/workflow">前往工作流管理</RouterLink>
            </Button>
            <span class="text-xs text-muted-foreground">工作流管理页也会保留回到本区的说明。</span>
          </div>
        </SettingsCard>
      </div>

      <div v-show="activeTab === 'scheduler-status'" class="space-y-5">
        <SettingsCard
          anchor="scheduler-status"
          title="调度状态"
          description="实时展示各调度器与任务进度；与配置表单分离，刷新按钮只重新拉取状态。"
        >
          <template v-slot:badge>
            <Badge variant="outline">只读</Badge>
          </template>
          <template #actions>
            <Button variant="outline" size="sm" :disabled="schedulerLoading" @click="loadSchedulerStatus">
              {{ schedulerLoading ? '刷新中…' : '刷新状态' }}
            </Button>
          </template>

          <LoadingState v-if="schedulerLoading" compact label="加载调度状态…" />
          <div
            v-else-if="schedulerError"
            role="alert"
            class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
          >
            <span>{{ schedulerError }}</span>
            <Button variant="outline" size="sm" @click="loadSchedulerStatus">重试</Button>
          </div>
          <SchedulerStatusPanel v-else :status="schedulerStatus" mode="full" />
        </SettingsCard>
      </div>
    </template>

    <SettingsSaveBar
      :actions="[{
        key: 'schedules',
        label: '保存调度配置',
        dirty: dirty,
        saving: saving,
        disabled: !schedulesValid,
        error: saveError,
        success: saveMessage,
        onSave: saveSchedules,
      }]"
      :dirty-count="dirtyCount"
      hint="Phase 1 仍整行提交 knowledge_sync_config（自动保留其他页面字段原值）；调度器会刷新，数据清理副作用将在 Phase 2 解耦。"
    />
  </div>
</template>
