<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { api } from '@/api/client'
import type { AgentRuntimeConfig, RetrievalProbeLlmConfig } from '@/api/types'
import {
  agentRuntimeEditableSnapshot,
  agentRuntimeSavePayload,
  normalizeFixedAgentRuntimeConfig,
  supportedEffortsFor,
} from '@/lib/agentRuntimeConfig'
import { confirm } from '@/composables/useConfirm'
import { useSettingsAnchorScroll } from '@/composables/useSettingsAnchorScroll'
import { useUnsavedChangesGuard } from '@/composables/useUnsavedChangesGuard'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { LoadingState } from '@/components/ui/feedback'
import SettingsCard from '@/components/settings/SettingsCard.vue'
import SettingsField from '@/components/settings/SettingsField.vue'
import SettingsSaveBar from '@/components/settings/SettingsSaveBar.vue'
import StatusBadge from '@/components/StatusBadge.vue'

// ── 公共模型连接（原公共模型配置 / retrieval_probe_llm_config） ──
const retrievalProbeLlmConfig = ref<RetrievalProbeLlmConfig | null>(null)
const retrievalProbeLlmForm = ref({ base_url: '', model: '', api_key: '', clear_api_key: false })
const retrievalProbeLlmBaseline = ref({ base_url: '', model: '' })
const retrievalProbeLlmLoading = ref(true)
const retrievalProbeLlmSaving = ref(false)
const retrievalProbeLlmLoadError = ref('')
const retrievalProbeLlmError = ref('')
const retrievalProbeLlmMessage = ref('')

const retrievalProbeLlmDirty = computed(() => Boolean(
  retrievalProbeLlmConfig.value
  && (
    retrievalProbeLlmForm.value.base_url !== retrievalProbeLlmBaseline.value.base_url
    || retrievalProbeLlmForm.value.model !== retrievalProbeLlmBaseline.value.model
    || retrievalProbeLlmForm.value.api_key !== ''
    || retrievalProbeLlmForm.value.clear_api_key
  ),
))

// ── Coding Agent 运行配置（server.toml [agents]） ──
const agentRuntimeConfig = ref<AgentRuntimeConfig>({ default_backend: 'dsh', backends: [] })
const agentRuntimeBaseline = ref('')
const agentRuntimeLoaded = ref(false)
const agentRuntimeLoading = ref(true)
const agentRuntimeSaving = ref(false)
const agentRuntimeLoadError = ref('')
const agentRuntimeError = ref('')
const agentRuntimeMessage = ref('')

const agentRuntimeDirty = computed(() => Boolean(
  agentRuntimeLoaded.value
  && agentRuntimeEditableSnapshot(agentRuntimeConfig.value) !== agentRuntimeBaseline.value,
))
const anyDirty = computed(() => retrievalProbeLlmDirty.value || agentRuntimeDirty.value)
const dirtyCount = computed(() => Number(retrievalProbeLlmDirty.value) + Number(agentRuntimeDirty.value))

useUnsavedChangesGuard(() => anyDirty.value, {
  message: '模型与接入页面有未保存的修改，离开后这些修改会丢失。',
})
useSettingsAnchorScroll(() => !retrievalProbeLlmLoading.value && !agentRuntimeLoading.value)

async function loadRetrievalProbeLlmConfig() {
  retrievalProbeLlmLoading.value = true
  retrievalProbeLlmLoadError.value = ''
  try {
    const config = await api.getRetrievalProbeLlmConfig()
    retrievalProbeLlmConfig.value = config
    retrievalProbeLlmBaseline.value = { base_url: config.base_url, model: config.model }
    retrievalProbeLlmForm.value = {
      base_url: config.base_url,
      model: config.model,
      api_key: '',
      clear_api_key: false,
    }
    retrievalProbeLlmError.value = ''
    retrievalProbeLlmMessage.value = ''
  } catch (error: any) {
    retrievalProbeLlmConfig.value = null
    retrievalProbeLlmLoadError.value = error?.message || '无法加载公共模型连接配置'
  } finally {
    retrievalProbeLlmLoading.value = false
  }
}

const retrievalProbeLlmConfigured = computed(() => Boolean(
  retrievalProbeLlmConfig.value
  && (
    retrievalProbeLlmConfig.value.base_url
    || retrievalProbeLlmConfig.value.model
    || retrievalProbeLlmConfig.value.api_key_set
  ),
))

async function clearRetrievalProbeLlmConfig() {
  if (!retrievalProbeLlmConfig.value) return
  const accepted = await confirm({
    title: '清空公共模型连接',
    description: '清空后全量检索探测、Agent 工作台默认 Base URL 与模型评估默认回退都会回到未配置状态，需要重新填写才能使用。API Key 也会一并清除。',
    destructive: true,
    confirmText: '确认清空',
  })
  if (!accepted) return
  retrievalProbeLlmSaving.value = true
  retrievalProbeLlmError.value = ''
  retrievalProbeLlmMessage.value = ''
  try {
    const saved = await api.saveRetrievalProbeLlmConfig({
      base_url: '',
      model: '',
      api_key: null,
      clear_api_key: true,
      expected_edit_token: retrievalProbeLlmConfig.value.edit_token,
    })
    retrievalProbeLlmConfig.value = saved
    retrievalProbeLlmBaseline.value = { base_url: saved.base_url, model: saved.model }
    retrievalProbeLlmForm.value = {
      base_url: saved.base_url,
      model: saved.model,
      api_key: '',
      clear_api_key: false,
    }
    retrievalProbeLlmMessage.value = '公共模型连接已清空，后续调用回到未配置状态'
  } catch (error: any) {
    retrievalProbeLlmError.value = error?.message || '清空公共模型连接失败'
  } finally {
    retrievalProbeLlmSaving.value = false
  }
}

async function saveRetrievalProbeLlmConfig() {
  if (!retrievalProbeLlmConfig.value) return
  retrievalProbeLlmSaving.value = true
  retrievalProbeLlmError.value = ''
  retrievalProbeLlmMessage.value = ''
  try {
    const saved = await api.saveRetrievalProbeLlmConfig({
      base_url: retrievalProbeLlmForm.value.base_url,
      model: retrievalProbeLlmForm.value.model,
      api_key: retrievalProbeLlmForm.value.api_key || null,
      clear_api_key: retrievalProbeLlmForm.value.clear_api_key,
      expected_edit_token: retrievalProbeLlmConfig.value.edit_token,
    })
    retrievalProbeLlmConfig.value = saved
    retrievalProbeLlmBaseline.value = { base_url: saved.base_url, model: saved.model }
    retrievalProbeLlmForm.value = {
      base_url: saved.base_url,
      model: saved.model,
      api_key: '',
      clear_api_key: false,
    }
    retrievalProbeLlmMessage.value = '公共模型连接已保存，后续调用与默认继承立即使用新配置'
  } catch (error: any) {
    retrievalProbeLlmError.value = error?.message || '保存失败'
  } finally {
    retrievalProbeLlmSaving.value = false
  }
}

async function loadAgentRuntimeConfig() {
  agentRuntimeLoading.value = true
  agentRuntimeLoadError.value = ''
  try {
    const config = normalizeFixedAgentRuntimeConfig(await api.getAgentRuntimeConfig())
    agentRuntimeConfig.value = config
    agentRuntimeBaseline.value = agentRuntimeEditableSnapshot(config)
    agentRuntimeLoaded.value = true
    agentRuntimeError.value = ''
    agentRuntimeMessage.value = ''
  } catch (error: any) {
    agentRuntimeLoaded.value = false
    agentRuntimeLoadError.value = error?.message || '无法加载 Coding Agent 配置'
  } finally {
    agentRuntimeLoading.value = false
  }
}

function effortsFor(slug: string): string[] | null {
  return supportedEffortsFor(agentRuntimeConfig.value, slug)
}

function handleEffortChange(backend: { effort: string | null }, event: Event) {
  const value = (event.target as HTMLSelectElement).value
  backend.effort = value || null
}

async function saveAgentRuntimeConfig() {
  agentRuntimeSaving.value = true
  agentRuntimeError.value = ''
  agentRuntimeMessage.value = ''
  try {
    const payload = agentRuntimeSavePayload(agentRuntimeConfig.value)
    const saved = await api.saveAgentRuntimeConfig({
      default_backend: payload.default_backend,
      edit_token: payload.edit_token,
      backends: payload.backends,
    })
    const normalized = normalizeFixedAgentRuntimeConfig(saved)
    agentRuntimeConfig.value = normalized
    agentRuntimeBaseline.value = agentRuntimeEditableSnapshot(normalized)
    agentRuntimeMessage.value = '已保存并刷新运行时配置'
  } catch (error: any) {
    agentRuntimeError.value = error?.message || '保存失败'
  } finally {
    agentRuntimeSaving.value = false
  }
}

onMounted(() => {
  void Promise.all([loadRetrievalProbeLlmConfig(), loadAgentRuntimeConfig()])
})
</script>

<template>
  <div class="space-y-5">
    <SettingsCard
      anchor="public-model"
      title="公共模型连接"
      description="全局共用的小模型连接：用于全量检索探测（把问题提炼为检索短句），并作为 Agent 工作台与模型评估未单独配置时的默认 Base URL。"
    >
      <template v-slot:badge>
        <Badge variant="outline">原：公共模型配置</Badge>
      </template>
      <template #actions>
        <Button
          variant="outline"
          size="sm"
          :disabled="retrievalProbeLlmLoading || retrievalProbeLlmSaving || !retrievalProbeLlmConfigured"
          @click="clearRetrievalProbeLlmConfig"
        >
          清空配置
        </Button>
        <Button variant="outline" size="sm" :disabled="retrievalProbeLlmLoading" @click="loadRetrievalProbeLlmConfig">刷新</Button>
      </template>

      <div class="flex flex-wrap gap-1.5">
        <Badge variant="secondary">全量检索探测</Badge>
        <Badge variant="secondary">Agent 工作台继承 Base URL</Badge>
        <Badge variant="secondary">模型评估默认回退</Badge>
      </div>

      <LoadingState v-if="retrievalProbeLlmLoading" compact label="加载公共模型连接…" />
      <div
        v-else-if="retrievalProbeLlmLoadError"
        role="alert"
        class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
      >
        <span>{{ retrievalProbeLlmLoadError }}</span>
        <Button variant="outline" size="sm" @click="loadRetrievalProbeLlmConfig">重试</Button>
      </div>
      <div v-else-if="!retrievalProbeLlmConfig" class="py-4 text-center text-sm text-muted-foreground">无法获取配置</div>
      <div v-else class="space-y-4">
        <SettingsField
          label="Base URL"
          for-id="public-model-base-url"
          hint="须为 http / https 完整地址；保存后立即用于后续调用，并作为工作台与模型评估未单独配置时的默认连接。"
        >
          <Input
            id="public-model-base-url"
            v-model="retrievalProbeLlmForm.base_url"
            placeholder="http://127.0.0.1:8000/v1"
            class="font-mono text-xs"
          />
        </SettingsField>
        <SettingsField
          label="全量探测关键词模型"
          for-id="public-model-name"
          hint="模型抽取最多 10 秒，完整探测最多 20 秒；当前仅搜索工作流产物。"
        >
          <Input
            id="public-model-name"
            v-model="retrievalProbeLlmForm.model"
            placeholder="qwen2.5-3b-instruct"
            class="font-mono text-xs"
          />
        </SettingsField>
        <SettingsField label="API Key" for-id="public-model-api-key" hint="只保存服务端且不回显；留空保持不变。">
          <div class="flex flex-wrap items-center gap-2">
            <Input
              id="public-model-api-key"
              v-model="retrievalProbeLlmForm.api_key"
              type="password"
              placeholder="留空保持不变"
              class="font-mono text-xs sm:max-w-sm"
              :disabled="retrievalProbeLlmForm.clear_api_key"
            />
            <StatusBadge
              :status="retrievalProbeLlmConfig.api_key_set ? 'enabled' : 'disabled'"
              :label="retrievalProbeLlmConfig.api_key_set ? '已配置' : '未配置'"
            />
            <label class="flex items-center gap-1.5 text-xs text-muted-foreground">
              <input v-model="retrievalProbeLlmForm.clear_api_key" type="checkbox" class="h-4 w-4">清除
            </label>
          </div>
        </SettingsField>
        <p class="text-xs text-muted-foreground">
          相关入口：
          <RouterLink to="/settings/workspace?tab=runtime" class="font-medium text-primary hover:underline">Agent 工作台模型接入</RouterLink>
          ·
          <RouterLink to="/model-evaluations" class="font-medium text-primary hover:underline">模型评估</RouterLink>
        </p>
      </div>
    </SettingsCard>

    <SettingsCard
      anchor="coding-agent"
      title="Coding Agent 运行配置"
      description="普通 Agent 与 Understand Anything 使用默认后端；工作流按节点选择后端。配置写入 config/server.toml 的 [agents] 区块，保存后立即刷新运行时。"
    >
      <template #actions>
        <Button variant="outline" size="sm" :disabled="agentRuntimeLoading" @click="loadAgentRuntimeConfig">刷新</Button>
      </template>

      <LoadingState v-if="agentRuntimeLoading" compact label="加载 Coding Agent 配置…" />
      <div
        v-else-if="agentRuntimeLoadError"
        role="alert"
        class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
      >
        <span>{{ agentRuntimeLoadError }}</span>
        <Button variant="outline" size="sm" @click="loadAgentRuntimeConfig">重试</Button>
      </div>
      <div v-else-if="agentRuntimeLoaded" class="space-y-4">
        <div
          v-for="warning in agentRuntimeConfig.migration_warnings"
          :key="warning"
          role="alert"
          class="rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
        >
          {{ warning }}
        </div>

        <SettingsField label="默认后端" for-id="coding-agent-default-backend" hint="全新安装默认 dsh；旧 claude 配置只读隔离并显示迁移提示。">
          <select
            id="coding-agent-default-backend"
            v-model="agentRuntimeConfig.default_backend"
            class="h-9 w-full min-w-0 rounded-md border border-input bg-background px-3 text-sm sm:max-w-xs"
          >
            <option value="" disabled>请选择支持的后端</option>
            <option v-for="backend in agentRuntimeConfig.backends" :key="backend.slug" :value="backend.slug">
              {{ backend.slug }}
            </option>
          </select>
        </SettingsField>

        <div class="overflow-x-auto rounded-md border border-border">
          <table class="w-full min-w-[640px]">
            <thead>
              <tr class="border-b border-border bg-muted/30">
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">标识</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">类型</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">命令</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">模型</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">思考力度</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="backend in agentRuntimeConfig.backends" :key="backend.slug" class="border-b border-border/60 last:border-b-0">
                <td class="px-3 py-2 font-mono text-sm">{{ backend.slug }}</td>
                <td class="px-3 py-2 text-sm">{{ backend.type }}</td>
                <td class="px-3 py-2">
                  <Input
                    :model-value="backend.command || ''"
                    :placeholder="backend.type"
                    :aria-label="`${backend.slug} 命令`"
                    class="h-8 min-w-[140px] font-mono text-xs"
                    @update:model-value="backend.command = String($event || '')"
                  />
                </td>
                <td class="px-3 py-2">
                  <Input
                    :model-value="backend.model || ''"
                    placeholder="默认模型"
                    :aria-label="`${backend.slug} 模型`"
                    class="h-8 min-w-[140px] font-mono text-xs"
                    @update:model-value="backend.model = String($event || '')"
                  />
                </td>
                <td class="px-3 py-2">
                  <select
                    v-if="effortsFor(backend.slug)"
                    :value="backend.effort || ''"
                    :aria-label="`${backend.slug} 思考力度`"
                    class="h-8 min-w-[110px] rounded-md border border-input bg-background px-2 text-xs"
                    @change="handleEffortChange(backend, $event)"
                  >
                    <option value="">默认</option>
                    <option v-for="item in effortsFor(backend.slug)" :key="item" :value="item">{{ item }}</option>
                  </select>
                  <Input
                    v-else
                    :model-value="backend.effort || ''"
                    placeholder="variant 名，如 high"
                    :aria-label="`${backend.slug} 思考力度`"
                    class="h-8 min-w-[140px] font-mono text-xs"
                    @update:model-value="backend.effort = String($event || '')"
                  />
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="text-xs leading-relaxed text-muted-foreground">
          标识必须与类型一致；命令 / 模型留空使用各 CLI 默认；思考力度留空不传参。DSH 托管供应商路由不暴露 reasoning effort，配置会被拒绝。
          保存后立即影响普通 Agent 运行，并写入 server.toml 的 [agents] 区块。
        </p>
      </div>
    </SettingsCard>

    <SettingsSaveBar
      :actions="[
        {
          key: 'public-model',
          label: '保存公共模型连接',
          dirty: retrievalProbeLlmDirty,
          saving: retrievalProbeLlmSaving,
          disabled: !retrievalProbeLlmConfig,
          error: retrievalProbeLlmError,
          success: retrievalProbeLlmMessage,
          onSave: saveRetrievalProbeLlmConfig,
        },
        {
          key: 'coding-agent',
          label: '保存 Coding Agent 配置',
          dirty: agentRuntimeDirty,
          saving: agentRuntimeSaving,
          error: agentRuntimeError,
          success: agentRuntimeMessage,
          onSave: saveAgentRuntimeConfig,
        },
      ]"
      :dirty-count="dirtyCount"
      hint="公共模型连接与 Coding Agent 配置各自使用独立的编辑令牌；仅提交对应卡片当前修改。"
    />
  </div>
</template>
