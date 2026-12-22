<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink, type RouteLocationRaw } from 'vue-router'
import { api } from '@/api/client'
import type {
  AdminAccessStatus,
  AgentRuntimeConfig,
  BackendInfo,
  DshRuntimeConfig,
  KnowledgeSyncConfig,
  MemoryBackendConfig,
  RetrievalProbeLlmConfig,
  TopLevelMcpTool,
} from '@/api/types'
import {
  SETTINGS_MODULES,
  settingsModuleLocation,
  type SettingsModuleIconName,
} from '@/lib/settingsCatalog'
import { Badge } from '@/components/ui/badge'
import { LoadingState } from '@/components/ui/feedback'
import SettingsModuleIcon from '@/components/settings/SettingsModuleIcon.vue'
import SettingsCard from '@/components/settings/SettingsCard.vue'

interface StatusCard {
  key: string
  label: string
  value: string
  meta: string
  icon: SettingsModuleIconName
  to: RouteLocationRaw
}

const loading = ref(true)
const loadWarnings = ref<string[]>([])
const adminStatus = ref<AdminAccessStatus | null>(null)
const syncConfig = ref<KnowledgeSyncConfig | null>(null)
const llmConfig = ref<RetrievalProbeLlmConfig | null>(null)
const agentConfig = ref<AgentRuntimeConfig | null>(null)
const runtimeConfig = ref<DshRuntimeConfig | null>(null)
const memoryConfig = ref<MemoryBackendConfig | null>(null)
const backends = ref<BackendInfo[] | null>(null)
const tools = ref<TopLevelMcpTool[] | null>(null)

const moduleCards = computed(() => SETTINGS_MODULES.filter(module => module.id !== 'overview'))
const activeBackendCount = computed(() => backends.value?.filter(backend => backend.runtime_status === 'active').length ?? 0)
const enabledToolCount = computed(() => tools.value?.filter(tool => tool.status === 'enabled').length ?? 0)

const statusCards = computed<StatusCard[]>(() => [
  {
    key: 'admin',
    label: '管理员访问密码',
    value: adminStatus.value ? (adminStatus.value.configured ? '已设置' : '未设置') : '—',
    meta: adminStatus.value?.active ? '当前浏览器处于管理员模式' : '可通过管理员密码进入维护模式',
    icon: 'shield',
    to: settingsModuleLocation('general', { anchor: 'admin-password' }),
  },
  {
    key: 'public-model',
    label: '公共模型连接',
    value: llmConfig.value?.model || '未配置',
    meta: llmConfig.value?.base_url || '尚未配置 Base URL',
    icon: 'sliders',
    to: settingsModuleLocation('models', { anchor: 'public-model' }),
  },
  {
    key: 'coding-agent',
    label: 'Coding Agent 默认后端',
    value: agentConfig.value?.default_backend || '—',
    meta: '写入 server.toml [agents] 区块',
    icon: 'sliders',
    to: settingsModuleLocation('models', { anchor: 'coding-agent' }),
  },
  {
    key: 'workspace',
    label: 'Agent 工作台 Runtime',
    value: runtimeConfig.value ? `${runtimeConfig.value.model_configs.length} 个可用模型` : '—',
    meta: runtimeConfig.value
      ? `默认模型：${runtimeConfig.value.default_model || '由 Agent 决定'}`
      : '未加载',
    icon: 'app',
    to: settingsModuleLocation('workspace', { anchor: 'workspace-models', tab: 'runtime' }),
  },
  {
    key: 'memory',
    label: '记忆后端',
    value: memoryConfig.value?.backend || '—',
    meta: memoryConfig.value?.backend === 'hindsight'
      ? (memoryConfig.value.url || 'Hindsight 未配置 URL')
      : 'Claude Mem 运行配置',
    icon: 'brain',
    to: settingsModuleLocation('memory', { anchor: 'memory-backend' }),
  },
  {
    key: 'knowledge',
    label: '文档知识后端',
    value: backends.value ? `${backends.value.length} 个后端` : '—',
    meta: backends.value ? `${activeBackendCount.value} 个运行中` : '未加载',
    icon: 'book',
    to: settingsModuleLocation('knowledge', { anchor: 'knowledge-backends' }),
  },
  {
    key: 'browser',
    label: '远程浏览器',
    value: runtimeConfig.value ? (runtimeConfig.value.browser_enabled ? '已启用' : '已关闭') : '—',
    meta: runtimeConfig.value
      ? `Chromium · 空闲 ${runtimeConfig.value.browser_idle_timeout_minutes} 分钟回收`
      : '未加载',
    icon: 'app',
    to: settingsModuleLocation('workspace', { anchor: 'remote-browser', tab: 'browser' }),
  },
  {
    key: 'retention',
    label: '数据保留',
    value: syncConfig.value
      ? `${syncConfig.value.retention_detail_days} 天 / ${syncConfig.value.retention_history_days} 天`
      : '—',
    meta: syncConfig.value ? `每日 ${syncConfig.value.retention_cleanup_time} 清理` : '未加载',
    icon: 'archive',
    to: settingsModuleLocation('retention', { anchor: 'retention' }),
  },
  {
    key: 'gateway',
    label: '能力网关',
    value: tools.value ? `${enabledToolCount.value}/${tools.value.length} 个顶层工具启用` : '未加载',
    meta: syncConfig.value ? `MCP 超时 ${syncConfig.value.mcp_timeout_seconds} 秒` : '—',
    icon: 'gateway',
    to: settingsModuleLocation('gateway', { anchor: 'top-level-tools' }),
  },
])

async function loadOverview() {
  loading.value = true
  loadWarnings.value = []
  const tasks: { label: string; load: () => Promise<unknown>; apply: (value: any) => void }[] = [
    { label: '管理员访问状态', load: () => api.getAdminAccessStatus(), apply: value => { adminStatus.value = value } },
    { label: '同步配置', load: () => api.getSyncConfig(), apply: value => { syncConfig.value = value } },
    { label: '公共模型连接', load: () => api.getRetrievalProbeLlmConfig(), apply: value => { llmConfig.value = value } },
    { label: 'Coding Agent 配置', load: () => api.getAgentRuntimeConfig(), apply: value => { agentConfig.value = value } },
    { label: '工作台运行配置', load: () => api.getDshRuntimeConfig(), apply: value => { runtimeConfig.value = value } },
    { label: '记忆后端', load: () => api.getMemoryBackendConfig(), apply: value => { memoryConfig.value = value } },
    { label: '知识后端', load: () => api.listBackends(), apply: value => { backends.value = value } },
    { label: '顶层 MCP 工具', load: () => api.listTopLevelMcpTools(), apply: value => { tools.value = value } },
  ]
  const results = await Promise.allSettled(tasks.map(task => task.load()))
  results.forEach((result, index) => {
    if (result.status === 'fulfilled') tasks[index].apply(result.value)
    else loadWarnings.value.push(tasks[index].label)
  })
  loading.value = false
}

onMounted(loadOverview)
</script>

<template>
  <div class="space-y-5">
    <div class="space-y-1.5">
      <div class="flex flex-wrap items-center gap-1.5">
        <Badge variant="outline">系统设置</Badge>
        <Badge variant="secondary">支持搜索与深链</Badge>
      </div>
      <p class="max-w-3xl text-xs leading-relaxed text-muted-foreground">
        集中管理平台运行、模型接入、知识后端、调度与权限。配置按模块拆分；在侧栏搜索框按 <kbd class="rounded-sm border border-border px-1 font-mono text-[10px]">/</kbd> 聚焦搜索，结果可直达模块、Tab 与配置锚点。
      </p>
    </div>

    <div
      v-if="loadWarnings.length"
      role="alert"
      class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-warning/30 bg-warning-soft px-3 py-2 text-xs text-warning-soft-fg"
    >
      <span>部分状态加载失败：{{ loadWarnings.join('、') }}。可进入对应模块重试。</span>
      <button type="button" class="font-medium underline underline-offset-2" @click="loadOverview">重新加载</button>
    </div>

    <section class="space-y-3" aria-label="状态摘要">
      <h2 class="text-sm font-semibold text-foreground">状态摘要</h2>
      <LoadingState v-if="loading" compact label="加载系统状态…" />
      <div v-else class="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
        <RouterLink
          v-for="card in statusCards"
          :key="card.key"
          :to="card.to"
          class="flex flex-col gap-1.5 rounded-lg border border-border bg-card p-4 text-left transition-colors hover:border-primary/40 hover:bg-muted/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <span class="flex items-center gap-2 text-xs text-muted-foreground">
            <SettingsModuleIcon :name="card.icon" :size="15" />
            {{ card.label }}
          </span>
          <span class="break-words text-base font-semibold text-foreground">{{ card.value }}</span>
          <span class="break-words text-xs text-muted-foreground">{{ card.meta }}</span>
        </RouterLink>
      </div>
    </section>

    <SettingsCard title="配置模块" description="按职责划分的设置模块；点击进入后可继续使用侧栏在模块间切换。">
      <div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
        <RouterLink
          v-for="module in moduleCards"
          :key="module.id"
          :to="{ name: module.routeName }"
          class="flex items-start gap-3 rounded-lg border border-border p-3 transition-colors hover:border-primary/40 hover:bg-muted/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <span class="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-md bg-secondary text-muted-foreground">
            <SettingsModuleIcon :name="module.icon" :size="17" />
          </span>
          <span class="min-w-0 space-y-1">
            <span class="block text-sm font-semibold text-foreground">{{ module.title }}</span>
            <span class="block text-xs leading-relaxed text-muted-foreground">{{ module.description }}</span>
            <span class="flex flex-wrap gap-1 pt-0.5">
              <span
                v-for="tag in module.tags"
                :key="tag"
                class="inline-flex items-center rounded-sm bg-secondary px-1.5 py-0.5 text-[10px] text-muted-foreground"
              >{{ tag }}</span>
            </span>
          </span>
        </RouterLink>
      </div>
    </SettingsCard>
  </div>
</template>
