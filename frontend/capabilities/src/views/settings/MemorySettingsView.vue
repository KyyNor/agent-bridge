<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { api } from '@/api/client'
import type { ClaudeMemConfig, MemoryBackendConfig } from '@/api/types'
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

// ── 记忆后端 ──
const memoryConfig = ref<MemoryBackendConfig | null>(null)
const memoryForm = ref({ backend: 'claude-mem', url: '' })
const memoryBaseline = ref({ backend: 'claude-mem', url: '' })
const memoryApiToken = ref('')
const memoryClearToken = ref(false)
const memoryLoading = ref(true)
const memorySaving = ref(false)
const memoryTesting = ref(false)
const memoryLoadError = ref('')
const memorySaveError = ref('')
const memoryMessage = ref('')
const memoryTestError = ref('')
const memoryTestMessage = ref('')

const memoryDirty = computed(() => Boolean(
  memoryConfig.value
  && (
    memoryForm.value.backend !== memoryBaseline.value.backend
    || memoryForm.value.url !== memoryBaseline.value.url
    || memoryApiToken.value !== ''
    || memoryClearToken.value
  ),
))

// ── Claude Mem 运行配置 ──
const claudeMemConfig = ref<ClaudeMemConfig | null>(null)
const claudeMemForm = ref({
  base_url: '',
  model: '',
  auth_token: '',
  api_key: '',
  clear_auth_token: false,
  clear_api_key: false,
})
const claudeMemBaseline = ref({ base_url: '', model: '' })
const claudeMemLoading = ref(true)
const claudeMemSaving = ref(false)
const claudeMemLoadError = ref('')
const claudeMemError = ref('')
const claudeMemMessage = ref('')

const claudeMemDirty = computed(() => Boolean(
  claudeMemConfig.value
  && (
    claudeMemForm.value.base_url !== claudeMemBaseline.value.base_url
    || claudeMemForm.value.model !== claudeMemBaseline.value.model
    || claudeMemForm.value.auth_token !== ''
    || claudeMemForm.value.api_key !== ''
    || claudeMemForm.value.clear_auth_token
    || claudeMemForm.value.clear_api_key
  ),
))
const anyDirty = computed(() => memoryDirty.value || claudeMemDirty.value)
const dirtyCount = computed(() => Number(memoryDirty.value) + Number(claudeMemDirty.value))

useUnsavedChangesGuard(() => anyDirty.value, {
  message: '记忆配置还有未保存的修改，离开后这些修改会丢失。',
})
useSettingsAnchorScroll(() => !memoryLoading.value && !claudeMemLoading.value)

async function loadMemoryBackend() {
  memoryLoading.value = true
  memoryLoadError.value = ''
  try {
    const config = await api.getMemoryBackendConfig()
    memoryConfig.value = config
    memoryBaseline.value = { backend: config.backend, url: config.url }
    memoryForm.value = { backend: config.backend, url: config.url }
    memoryApiToken.value = ''
    memoryClearToken.value = false
    memorySaveError.value = ''
    memoryMessage.value = ''
    memoryTestError.value = ''
    memoryTestMessage.value = ''
  } catch (error: any) {
    memoryConfig.value = null
    memoryLoadError.value = error?.message || '读取记忆后端配置失败'
  } finally {
    memoryLoading.value = false
  }
}

async function saveMemoryBackend() {
  if (!memoryConfig.value) return
  memorySaving.value = true
  memorySaveError.value = ''
  memoryMessage.value = ''
  try {
    const saved = await api.saveMemoryBackendConfig({
      backend: memoryForm.value.backend,
      url: memoryForm.value.url,
      api_token: memoryApiToken.value || null,
      clear_api_token: memoryClearToken.value,
      expected_edit_token: memoryConfig.value.edit_token,
    })
    memoryConfig.value = saved
    memoryBaseline.value = { backend: saved.backend, url: saved.url }
    memoryForm.value = { backend: saved.backend, url: saved.url }
    memoryApiToken.value = ''
    memoryClearToken.value = false
    memoryTestError.value = ''
    memoryTestMessage.value = ''
    memoryMessage.value = '已保存。工作台与终端下次启动生效。'
  } catch (error: any) {
    memorySaveError.value = error?.message || '保存失败'
  } finally {
    memorySaving.value = false
  }
}

async function testMemoryBackend() {
  memoryTesting.value = true
  memoryTestError.value = ''
  memoryTestMessage.value = ''
  try {
    await api.testMemoryBackend()
    memoryTestMessage.value = '已保存的 Hindsight 配置连接成功'
  } catch (error: any) {
    memoryTestError.value = error?.message || '连接失败'
  } finally {
    memoryTesting.value = false
  }
}

async function loadClaudeMemConfig() {
  claudeMemLoading.value = true
  claudeMemLoadError.value = ''
  try {
    const config = await api.getClaudeMemConfig()
    claudeMemConfig.value = config
    claudeMemBaseline.value = { base_url: config.base_url || '', model: config.model || '' }
    claudeMemForm.value = {
      base_url: config.base_url || '',
      model: config.model || '',
      auth_token: '',
      api_key: '',
      clear_auth_token: false,
      clear_api_key: false,
    }
    claudeMemError.value = ''
    claudeMemMessage.value = ''
  } catch (error: any) {
    claudeMemConfig.value = null
    claudeMemLoadError.value = error?.message || '无法获取 Claude Mem 配置'
  } finally {
    claudeMemLoading.value = false
  }
}

async function saveClaudeMemConfig() {
  if (!claudeMemConfig.value) return
  claudeMemSaving.value = true
  claudeMemError.value = ''
  claudeMemMessage.value = ''
  try {
    const saved = await api.saveClaudeMemConfig({
      base_url: claudeMemForm.value.base_url,
      model: claudeMemForm.value.model,
      auth_token: claudeMemForm.value.auth_token || null,
      api_key: claudeMemForm.value.api_key || null,
      clear_auth_token: claudeMemForm.value.clear_auth_token,
      clear_api_key: claudeMemForm.value.clear_api_key,
      expected_edit_token: claudeMemConfig.value.edit_token,
    })
    claudeMemConfig.value = saved
    claudeMemBaseline.value = { base_url: saved.base_url || '', model: saved.model || '' }
    claudeMemForm.value = {
      base_url: saved.base_url || '',
      model: saved.model || '',
      auth_token: '',
      api_key: '',
      clear_auth_token: false,
      clear_api_key: false,
    }
    claudeMemMessage.value = 'Claude Mem 配置已保存；新配置会在下一次 worker 启动或 hook 调用时生效'
  } catch (error: any) {
    claudeMemError.value = error?.message || '保存失败'
  } finally {
    claudeMemSaving.value = false
  }
}

onMounted(() => {
  void Promise.all([loadMemoryBackend(), loadClaudeMemConfig()])
})
</script>

<template>
  <div class="space-y-5">
    <p class="text-xs leading-relaxed text-muted-foreground">
      记忆配置分布在三处：本页维护后端与 Claude Mem 运行配置；
      <RouterLink to="/memory" class="font-medium text-primary hover:underline">记忆区块</RouterLink>
      维护区块与 worker；
      <RouterLink to="/profiles" class="font-medium text-primary hover:underline">能力平面</RouterLink>
      维护 Profile 记忆绑定。
    </p>

    <SettingsCard
      anchor="memory-backend"
      title="记忆后端"
      description="沿用记忆区块和 Profile 绑定。Hindsight 需独立部署，每个区块使用固定 bank。运行中的实例保持启动时配置，重新启动后生效；旧 claude-mem 数据保留，切换后端不会自动迁移。"
    >
      <template #actions>
        <Button variant="outline" size="sm" :disabled="memoryLoading || memoryTesting" @click="loadMemoryBackend">刷新</Button>
      </template>

      <LoadingState v-if="memoryLoading" compact label="加载记忆后端配置…" />
      <div
        v-else-if="memoryLoadError"
        role="alert"
        class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
      >
        <span>{{ memoryLoadError }}</span>
        <Button variant="outline" size="sm" @click="loadMemoryBackend">重试</Button>
      </div>
      <div v-else-if="!memoryConfig" class="py-4 text-center text-sm text-muted-foreground">无法获取记忆后端配置</div>
      <template v-else>
        <fieldset>
          <legend class="mb-2 text-sm text-foreground">后端</legend>
          <div class="grid gap-2 sm:grid-cols-2">
            <label
              :class="[
                'flex cursor-pointer items-start gap-2.5 rounded-md border p-3 transition-colors',
                memoryForm.backend === 'claude-mem' ? 'border-primary bg-secondary' : 'border-border hover:bg-muted/40',
              ]"
            >
              <input v-model="memoryForm.backend" type="radio" value="claude-mem" class="mt-0.5 h-4 w-4" name="memory-backend">
              <span class="min-w-0 space-y-0.5">
                <span class="block font-mono text-sm font-medium text-foreground">claude-mem</span>
                <span class="block text-xs leading-relaxed text-muted-foreground">本地 worker 池；连接与模型配置在下方 Claude Mem 运行配置中维护。</span>
              </span>
            </label>
            <label
              :class="[
                'flex cursor-pointer items-start gap-2.5 rounded-md border p-3 transition-colors',
                memoryForm.backend === 'hindsight' ? 'border-primary bg-secondary' : 'border-border hover:bg-muted/40',
              ]"
            >
              <input v-model="memoryForm.backend" type="radio" value="hindsight" class="mt-0.5 h-4 w-4" name="memory-backend">
              <span class="min-w-0 space-y-0.5">
                <span class="block font-mono text-sm font-medium text-foreground">Hindsight</span>
                <span class="block text-xs leading-relaxed text-muted-foreground">独立部署服务；每个记忆区块绑定持久化的专属 bank。</span>
              </span>
            </label>
          </div>
        </fieldset>

        <template v-if="memoryForm.backend === 'hindsight'">
          <SettingsField
            label="Hindsight URL"
            for-id="memory-hindsight-url"
            hint="必须为不含凭据、查询串或片段的 HTTP / HTTPS 地址；无鉴权服务请确保部署网络隔离。"
          >
            <Input
              id="memory-hindsight-url"
              v-model="memoryForm.url"
              placeholder="http://hindsight:8888"
              class="font-mono text-xs"
            />
          </SettingsField>
          <SettingsField label="上游 API Token" for-id="memory-hindsight-token">
            <div class="flex flex-wrap items-center gap-2">
              <Input
                id="memory-hindsight-token"
                v-model="memoryApiToken"
                type="password"
                autocomplete="new-password"
                placeholder="留空保持不变"
                class="font-mono text-xs sm:max-w-sm"
                :disabled="memoryClearToken"
              />
              <StatusBadge
                :status="memoryConfig.api_token_set ? 'enabled' : 'disabled'"
                :label="memoryConfig.api_token_set ? '已配置' : '未配置'"
              />
              <label class="flex items-center gap-1.5 text-xs text-muted-foreground">
                <input v-model="memoryClearToken" type="checkbox" class="h-4 w-4">清空上游 API Token
              </label>
            </div>
            <template #hint>
              只保存服务端且不回显；留空保持不变。Pi 与 DSH 的 Web / 终端使用官方原生插件 0.8.7，自动保存会话、默认轻量召回；不自动扫描代码或 Git 历史。
            </template>
          </SettingsField>

          <div class="flex flex-wrap items-center gap-3">
            <Button
              variant="outline"
              size="sm"
              :disabled="memoryTesting || memorySaving || !memoryConfig"
              @click="testMemoryBackend"
            >
              {{ memoryTesting ? '测试中...' : '测试已保存连接' }}
            </Button>
            <span class="text-xs text-muted-foreground">仅测试已保存的 Hindsight 配置（GET /v1/version）。</span>
          </div>
          <p v-if="memoryTestError" role="alert" class="text-xs text-destructive">{{ memoryTestError }}</p>
          <p v-else-if="memoryTestMessage" role="status" class="text-xs text-success">{{ memoryTestMessage }}</p>
        </template>
      </template>
    </SettingsCard>

    <SettingsCard
      anchor="claude-mem"
      title="Claude Mem 运行配置"
      description="所有 Memory Block 共享这份配置，首次缺省会从 ~/.claude/settings.json 生成。保存后会停止所有 claude-mem worker；新配置会在下一次 worker 启动或 hook 调用时生效。"
    >
      <template #actions>
        <Button variant="outline" size="sm" :disabled="claudeMemLoading || claudeMemSaving" @click="loadClaudeMemConfig">刷新</Button>
      </template>

      <div
        v-if="memoryConfig?.backend === 'hindsight'"
        class="rounded-md border border-warning/30 bg-warning-soft px-3 py-2 text-xs text-warning-soft-fg"
      >
        当前记忆后端为 <strong>Hindsight</strong>；此配置只会在切回 claude-mem 后生效。
      </div>

      <LoadingState v-if="claudeMemLoading" compact label="加载 Claude Mem 配置…" />
      <div
        v-else-if="claudeMemLoadError"
        role="alert"
        class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
      >
        <span>{{ claudeMemLoadError }}</span>
        <Button variant="outline" size="sm" @click="loadClaudeMemConfig">重试</Button>
      </div>
      <div v-else-if="!claudeMemConfig" class="py-4 text-center text-sm text-muted-foreground">无法获取 Claude Mem 配置</div>
      <div v-else class="space-y-4">
        <div class="grid gap-1.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-4">
          <div class="text-sm text-foreground sm:pt-1.5">共享 .env</div>
          <div class="flex min-w-0 items-center gap-2">
            <span class="truncate font-mono text-xs text-muted-foreground" :title="claudeMemConfig.env_file_path">{{ claudeMemConfig.env_file_path }}</span>
            <StatusBadge
              :status="claudeMemConfig.env_file_exists ? 'enabled' : 'disabled'"
              :label="claudeMemConfig.env_file_exists ? '已生成' : '未生成'"
            />
          </div>
        </div>
        <div class="grid gap-1.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-4">
          <div class="text-sm text-foreground sm:pt-1.5">Provider</div>
          <div class="flex flex-wrap items-center gap-2 text-sm">
            <Badge variant="outline" class="font-mono text-[11px]">{{ claudeMemConfig.provider }}</Badge>
            <span class="text-xs text-muted-foreground">auth: {{ claudeMemConfig.auth_method }}</span>
            <span class="text-xs text-muted-foreground">mode: {{ claudeMemConfig.mode }}</span>
          </div>
        </div>
        <SettingsField label="Base URL" for-id="claude-mem-base-url">
          <Input
            id="claude-mem-base-url"
            v-model="claudeMemForm.base_url"
            placeholder="https://open.bigmodel.cn/api/anthropic"
            class="font-mono text-xs"
          />
        </SettingsField>
        <SettingsField label="Model" for-id="claude-mem-model">
          <Input
            id="claude-mem-model"
            v-model="claudeMemForm.model"
            placeholder="glm-5.2"
            class="font-mono text-xs"
          />
        </SettingsField>
        <SettingsField label="Auth Token" for-id="claude-mem-auth-token" hint="留空保持不变；勾选“清除”会在保存时移除。">
          <div class="flex flex-wrap items-center gap-2">
            <Input
              id="claude-mem-auth-token"
              v-model="claudeMemForm.auth_token"
              type="password"
              placeholder="留空保持不变"
              class="font-mono text-xs sm:max-w-sm"
              :disabled="claudeMemForm.clear_auth_token"
            />
            <StatusBadge
              :status="claudeMemConfig.has_auth_token ? 'enabled' : 'disabled'"
              :label="claudeMemConfig.has_auth_token ? '已配置' : '未配置'"
            />
            <label class="flex items-center gap-1.5 text-xs text-muted-foreground">
              <input v-model="claudeMemForm.clear_auth_token" type="checkbox" class="h-4 w-4">清除
            </label>
          </div>
        </SettingsField>
        <SettingsField label="API Key" for-id="claude-mem-api-key" hint="留空保持不变；勾选“清除”会在保存时移除。">
          <div class="flex flex-wrap items-center gap-2">
            <Input
              id="claude-mem-api-key"
              v-model="claudeMemForm.api_key"
              type="password"
              placeholder="留空保持不变"
              class="font-mono text-xs sm:max-w-sm"
              :disabled="claudeMemForm.clear_api_key"
            />
            <StatusBadge
              :status="claudeMemConfig.has_api_key ? 'enabled' : 'disabled'"
              :label="claudeMemConfig.has_api_key ? '已配置' : '未配置'"
            />
            <label class="flex items-center gap-1.5 text-xs text-muted-foreground">
              <input v-model="claudeMemForm.clear_api_key" type="checkbox" class="h-4 w-4">清除
            </label>
          </div>
        </SettingsField>
      </div>
    </SettingsCard>

    <SettingsSaveBar
      :actions="[
        {
          key: 'memory-backend',
          label: '保存记忆后端',
          dirty: memoryDirty,
          saving: memorySaving,
          disabled: !memoryConfig,
          error: memorySaveError,
          success: memoryMessage,
          onSave: saveMemoryBackend,
        },
        {
          key: 'claude-mem',
          label: '保存 Claude Mem 配置',
          dirty: claudeMemDirty,
          saving: claudeMemSaving,
          disabled: !claudeMemConfig,
          error: claudeMemError,
          success: claudeMemMessage,
          onSave: saveClaudeMemConfig,
        },
      ]"
      :dirty-count="dirtyCount"
      hint="记忆后端与 Claude Mem 运行配置独立保存，各自使用独立编辑令牌。"
    />
  </div>
</template>
