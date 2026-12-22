<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { api } from '@/api/client'
import type { TopLevelMcpTool } from '@/api/types'
import { GATEWAY_SYNC_FIELDS } from '@/lib/syncConfigFields'
import { isPositiveInteger, validateGatewayConfig } from '@/lib/syncConfigValidation'
import { useSettingsAnchorScroll } from '@/composables/useSettingsAnchorScroll'
import { useSyncConfigSection } from '@/composables/useSyncConfigSection'
import { useUnsavedChangesGuard } from '@/composables/useUnsavedChangesGuard'
import { confirm } from '@/composables/useConfirm'
import { useToast } from '@/composables/useToast'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { LoadingState, EmptyState } from '@/components/ui/feedback'
import SettingsCard from '@/components/settings/SettingsCard.vue'
import SettingsField from '@/components/settings/SettingsField.vue'
import SettingsSaveBar from '@/components/settings/SettingsSaveBar.vue'
import StatusBadge from '@/components/StatusBadge.vue'

const { toast } = useToast()

const {
  loading: syncLoading,
  saving: syncSaving,
  loadError: syncLoadError,
  saveError: syncSaveError,
  saveMessage: syncSaveMessage,
  form: syncForm,
  dirty: syncDirty,
  dirtyCount: syncDirtyCount,
  load: loadSyncConfig,
  save: saveSyncConfig,
} = useSyncConfigSection(GATEWAY_SYNC_FIELDS, {
  successMessage: 'MCP 超时已保存，后续 MCP 调用立即使用新超时',
})

const mcpTimeoutValid = computed(() => isPositiveInteger(syncForm.value.mcp_timeout_seconds))
const validationError = computed(() => validateGatewayConfig(syncForm.value))

const topLevelMcpTools = ref<TopLevelMcpTool[]>([])
const toolsLoading = ref(true)
const topLevelMcpToolsError = ref('')
const topLevelMcpToolsMessage = ref('')
const topLevelMcpToolsUpdating = ref<string | null>(null)

useUnsavedChangesGuard(() => syncDirty.value, {
  message: 'MCP 超时还有未保存的修改，离开后修改会丢失。',
})
useSettingsAnchorScroll(() => !syncLoading.value && !toolsLoading.value)

async function loadTopLevelMcpTools() {
  toolsLoading.value = true
  try {
    topLevelMcpTools.value = await api.listTopLevelMcpTools()
    topLevelMcpToolsError.value = ''
  } catch (error: any) {
    topLevelMcpToolsError.value = error?.message || '无法加载顶层 MCP 工具'
  } finally {
    toolsLoading.value = false
  }
}

async function toggleTopLevelMcpTool(tool: TopLevelMcpTool) {
  topLevelMcpToolsMessage.value = ''
  const nextStatus = tool.status === 'enabled' ? 'disabled' : 'enabled'
  if (nextStatus === 'disabled') {
    const accepted = await confirm({
      title: '关闭顶层 MCP 工具',
      description: `关闭「${tool.name}」后，该工具会立即从 /mcp tools/list 与能力目录消失，通过通用 execute 调用其对应内置能力也会被拒绝。重新启用即可恢复。`,
      destructive: true,
      confirmText: '确认关闭',
    })
    if (!accepted) return
  }
  topLevelMcpToolsUpdating.value = tool.name
  try {
    const saved = await api.updateTopLevelMcpToolStatus(tool.name, nextStatus)
    const index = topLevelMcpTools.value.findIndex(item => item.name === tool.name)
    if (index >= 0) topLevelMcpTools.value[index] = saved
    topLevelMcpToolsError.value = ''
    topLevelMcpToolsMessage.value = `工具「${tool.name}」已${nextStatus === 'enabled' ? '重新启用' : '临时关闭'}`
    toast({
      title: nextStatus === 'enabled' ? '顶层 MCP 工具已启用' : '顶层 MCP 工具已关闭',
      description: tool.name,
      variant: 'success',
    })
  } catch (error: any) {
    topLevelMcpToolsError.value = error?.message || '更新顶层 MCP 工具状态失败'
  } finally {
    topLevelMcpToolsUpdating.value = null
  }
}

async function saveMcpTimeout() {
  await saveSyncConfig(validationError.value)
}

onMounted(() => {
  void Promise.all([loadTopLevelMcpTools(), loadSyncConfig()])
})
</script>

<template>
  <div class="space-y-5">
    <div class="space-y-1.5">
      <div class="flex flex-wrap items-center gap-1.5">
        <Badge variant="secondary" class="bg-warning-soft text-warning-soft-fg">变更立即生效</Badge>
      </div>
      <p class="max-w-3xl text-xs leading-relaxed text-muted-foreground">
        开关 /mcp 对外暴露的顶层工具，并设置 MCP 与 CodeGraph MCP 的统一超时。服务连接列表在「能力接入」维护，参数调试在「工具调试」。
      </p>
    </div>

    <SettingsCard
      anchor="top-level-tools"
      title="顶层 MCP 工具"
      description="管理 /mcp 对外直接提供的工具。固定入口 search 和 execute 始终保留；关闭后工具不会出现在 tools/list 或能力目录中，也无法通过通用 execute 调用其对应内置能力。"
    >
      <template #actions>
        <Button variant="outline" size="sm" :disabled="toolsLoading || topLevelMcpToolsUpdating !== null" @click="loadTopLevelMcpTools">刷新</Button>
      </template>

      <div v-if="topLevelMcpToolsError" role="alert" class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg">
        <span>{{ topLevelMcpToolsError }}</span>
        <Button variant="outline" size="sm" @click="loadTopLevelMcpTools">重试</Button>
      </div>
      <div v-if="topLevelMcpToolsMessage" role="status" class="text-xs text-success">{{ topLevelMcpToolsMessage }}</div>

      <LoadingState v-if="toolsLoading" compact label="加载顶层 MCP 工具…" />
      <div v-else-if="topLevelMcpToolsError && topLevelMcpTools.length === 0" class="text-xs text-muted-foreground">请重试加载顶层 MCP 工具。</div>
      <EmptyState
        v-else-if="topLevelMcpTools.length === 0"
        compact
        title="暂无可配置的顶层 MCP 工具"
        description="固定入口 search / execute 不在此列表中。"
      />
      <div v-else class="overflow-x-auto rounded-md border border-border">
        <table class="w-full min-w-[720px]">
          <thead>
            <tr class="border-b border-border bg-muted/30">
              <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">工具</th>
              <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">说明</th>
              <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">状态</th>
              <th class="px-3 py-2 text-right text-xs font-medium text-muted-foreground">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="tool in topLevelMcpTools" :key="tool.name" class="border-b border-border/60 last:border-b-0">
              <td class="px-3 py-2 align-top">
                <div class="font-mono text-sm">{{ tool.name }}</div>
                <div class="mt-0.5 text-xs text-muted-foreground">{{ tool.title }}</div>
              </td>
              <td class="max-w-xl px-3 py-2 text-xs leading-relaxed text-muted-foreground">{{ tool.description }}</td>
              <td class="px-3 py-2">
                <StatusBadge :status="tool.status" :label="tool.status === 'enabled' ? '已启用' : '已关闭'" />
              </td>
              <td class="px-3 py-2 text-right">
                <Button
                  :variant="tool.status === 'enabled' ? 'outline' : 'default'"
                  size="sm"
                  :disabled="topLevelMcpToolsUpdating === tool.name"
                  @click="toggleTopLevelMcpTool(tool)"
                >{{ topLevelMcpToolsUpdating === tool.name ? '更新中...' : tool.status === 'enabled' ? '临时关闭' : '重新启用' }}</Button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </SettingsCard>

    <SettingsCard
      anchor="mcp-timeout"
      title="MCP 超时"
      description="HTTP MCP 与 CodeGraph MCP 共享的统一超时上限。"
    >
      <LoadingState v-if="syncLoading" compact label="加载同步配置…" />
      <div
        v-else-if="syncLoadError"
        role="alert"
        class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
      >
        <span>{{ syncLoadError }}</span>
        <Button variant="outline" size="sm" @click="loadSyncConfig">重试</Button>
      </div>
      <template v-else>
        <SettingsField
          label="MCP 超时（秒）"
          for-id="gateway-mcp-timeout"
          :error="mcpTimeoutValid ? '' : '请输入正整数'"
          hint="HTTP MCP 与 CodeGraph MCP 的统一超时上限（默认 150 秒）；保存后用于后续 MCP 调用。"
        >
          <Input
            id="gateway-mcp-timeout"
            v-model.number="syncForm.mcp_timeout_seconds"
            type="number"
            min="1"
            placeholder="150"
            class="w-32 font-mono text-sm"
          />
        </SettingsField>
        <p class="text-[11px] leading-relaxed text-muted-foreground">
          该字段与调度、数据保留、产物检索缓存同属 knowledge_sync_config 单行配置；Phase 1 保存仍整行提交并保留其他页面字段原值，Phase 2 将支持按模块独立保存。
        </p>
      </template>

      <div class="flex flex-wrap items-center gap-2 border-t border-border pt-3">
        <Button as-child variant="outline" size="sm">
          <RouterLink to="/services">能力接入 →</RouterLink>
        </Button>
        <Button as-child variant="outline" size="sm">
          <RouterLink to="/tool-debug">工具调试 →</RouterLink>
        </Button>
      </div>
    </SettingsCard>

    <SettingsSaveBar
      :actions="[{
        key: 'mcp-timeout',
        label: '保存 MCP 超时',
        dirty: syncDirty,
        saving: syncSaving,
        disabled: !mcpTimeoutValid,
        error: syncSaveError,
        success: syncSaveMessage,
        onSave: saveMcpTimeout,
      }]"
      :dirty-count="syncDirtyCount"
      hint="Phase 1 仍以整份 knowledge_sync_config 提交，保存时会保留其他页面字段的原值。"
    />
  </div>
</template>
