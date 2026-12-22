<script setup lang="ts">
import { computed, onMounted, provide } from 'vue'
import { formatLocalDatetime } from '@/lib/time'
import { useSettingsAnchorScroll } from '@/composables/useSettingsAnchorScroll'
import { useSettingsTabs } from '@/composables/useSettingsTabs'
import { useUnsavedChangesGuard } from '@/composables/useUnsavedChangesGuard'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import SettingsSaveBar from '@/components/settings/SettingsSaveBar.vue'
import SettingsTabs from '@/components/settings/SettingsTabs.vue'
import { WORKSPACE_RUNTIME_KEY } from './workspace/workspaceRuntimeContext'
import { useWorkspaceRuntimeSettings } from './workspace/useWorkspaceRuntimeSettings'
import WorkspaceAiVisionPanel from './workspace/WorkspaceAiVisionPanel.vue'
import WorkspaceBrowserPanel from './workspace/WorkspaceBrowserPanel.vue'
import WorkspaceGroupConfigsPanel from './workspace/WorkspaceGroupConfigsPanel.vue'
import WorkspaceRuntimePanel from './workspace/WorkspaceRuntimePanel.vue'
import WorkspaceVersionsPanel from './workspace/WorkspaceVersionsPanel.vue'

const tabKeys = ['runtime', 'ai-vision', 'browser', 'groups', 'versions'] as const
type WorkspaceTab = typeof tabKeys[number]

const tabs: { key: WorkspaceTab; label: string }[] = [
  { key: 'runtime', label: '运行与模型' },
  { key: 'ai-vision', label: 'AI Vision 接入' },
  { key: 'browser', label: '远程浏览器' },
  { key: 'groups', label: '组级配置' },
  { key: 'versions', label: '依赖版本' },
]

const ctx = useWorkspaceRuntimeSettings()
provide(WORKSPACE_RUNTIME_KEY, ctx)

const { activeTab, setTab } = useSettingsTabs<WorkspaceTab>(tabKeys, 'runtime')
const activeTabModel = computed({
  get: () => activeTab.value,
  set: (value: string) => setTab(value as WorkspaceTab),
})

useUnsavedChangesGuard(() => ctx.runtimeDirty, {
  message: 'Agent 工作台运行配置有未保存的修改，离开后这些修改会丢失。',
})
useSettingsAnchorScroll(() => !ctx.state.runtimeLoading)

onMounted(() => {
  void ctx.loadAll()
})
</script>

<template>
  <div class="space-y-5">
    <div class="flex flex-wrap items-start justify-between gap-3">
      <div class="space-y-1.5">
        <div class="flex flex-wrap items-center gap-1.5">
          <Badge variant="secondary">DSH</Badge>
          <Badge variant="secondary">DSH Bots</Badge>
          <Badge variant="secondary">Pi Agent</Badge>
          <Badge variant="secondary">Orca</Badge>
          <Badge variant="outline">下次启动生效</Badge>
        </div>
        <p class="max-w-3xl text-xs leading-relaxed text-muted-foreground">
          管理 DSH、DSH Bots、Pi Agent 与 Orca 的进程托管、公共模型接入、AI Vision、远程浏览器与组级配置。
          整份运行配置共用同一编辑令牌，跨 Tab 的改动在底部保存栏统一提交，保存后在下次启动工作台时生效。
        </p>
        <p v-if="ctx.state.runtimeConfig?.updated_at" class="text-[11px] text-muted-foreground">
          当前配置更新于 {{ formatLocalDatetime(ctx.state.runtimeConfig.updated_at) }}
        </p>
      </div>
      <Button variant="outline" size="sm" :disabled="ctx.state.runtimeLoading" @click="ctx.loadAll()">刷新</Button>
    </div>

    <SettingsTabs v-model="activeTabModel" :tabs="tabs" aria-label="Agent 工作台配置分区" />

    <WorkspaceRuntimePanel v-show="activeTab === 'runtime'" />
    <WorkspaceAiVisionPanel v-show="activeTab === 'ai-vision'" />
    <WorkspaceBrowserPanel v-show="activeTab === 'browser'" />
    <WorkspaceGroupConfigsPanel v-show="activeTab === 'groups'" />
    <WorkspaceVersionsPanel v-show="activeTab === 'versions'" />

    <SettingsSaveBar
      :actions="[{
        key: 'workspace-runtime',
        label: '保存运行配置',
        dirty: ctx.runtimeDirty,
        saving: ctx.state.runtimeSaving,
        disabled: !ctx.runtimeValid,
        error: ctx.state.runtimeSaveError,
        success: ctx.state.runtimeMessage,
        onSave: ctx.saveRuntimeConfig,
      }]"
      hint="整份运行配置共用同一编辑令牌，跨 Tab 的改动统一提交；保存后下次启动工作台时生效。"
    />
  </div>
</template>
