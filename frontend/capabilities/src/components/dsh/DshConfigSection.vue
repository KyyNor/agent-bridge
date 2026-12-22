<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { Trash2 } from '@lucide/vue'
import { api } from '../../api/client'
import type { AccessGroup, DshGroupConfig, DshRuntimeConfig, PiVersions, WorkspaceModelConfig } from '../../api/types'
import { formatLocalDatetime } from '../../lib/time'
import {
  configsFromFetchedModels,
  modelConfigFor,
  workspaceModelFetchMessage,
  workspaceModelFetchPayload,
  workspaceModelListError,
  workspaceRuntimeFormFromConfig,
} from '../../lib/workspaceModelConfig'
import { Card, CardContent } from '../ui/card'
import { Button } from '../ui/button'
import { Input } from '../ui/input'
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogFooter, DialogClose } from '../ui/dialog'
import StatusBadge from '../StatusBadge.vue'
import PiVersionsList from './PiVersionsList.vue'

const runtimeConfig = ref<DshRuntimeConfig | null>(null)

let nextRowKey = 0

function newRow(id = '') {
  return { key: nextRowKey++, id }
}

function runtimeConfigForm(config?: DshRuntimeConfig) {
  const { models, ...fields } = workspaceRuntimeFormFromConfig(config)
  return {
    ...fields,
    rows: models.map(({ id }) => newRow(id)),
    settings: new Map(models.map(model => [model.id, model])),
  }
}

const runtimeForm = ref(runtimeConfigForm())
const runtimeSaving = ref(false)
const runtimeError = ref('')
const runtimeMessage = ref('')
const aiVisionPassword = ref('')
const aiVisionClearPassword = ref(false)
const modelFetching = ref(false)
const modelFetchError = ref('')
const modelFetchMessage = ref('')
const modelFetchApiKey = ref('')
const piVersions = ref<PiVersions | null>(null)

const groupConfigs = ref<DshGroupConfig[]>([])
const groups = ref<AccessGroup[]>([])
const groupError = ref('')
const showGroupDialog = ref(false)
const groupSaving = ref(false)
const groupDialogError = ref('')
const editingGroupKey = ref<string | null>(null)
const groupExpectedEditToken = ref<string | null>('')
const groupForm = ref({
  group_key: '',
  linux_user: '',
  default_model: '',
  api_key: '',
  clear_api_key: false,
})

const configuredGroupKeys = computed(() => new Set(groupConfigs.value.map(item => item.group_key)))
const availableGroupOptions = computed(() =>
  groups.value.filter(group => group.status === 'active' && !configuredGroupKeys.value.has(group.group_key)),
)
const modelOptions = computed(() => runtimeConfig.value?.model_configs.map(model => model.id) ?? [])
const idleTimeoutValid = computed(
  () => Number.isInteger(runtimeForm.value.idle_timeout_minutes) && runtimeForm.value.idle_timeout_minutes >= 1,
)
const modelRows = computed(() =>
  runtimeForm.value.rows.map(row => ({ ...row, config: modelConfigFor(row.id, runtimeForm.value.settings) })),
)
const modelIds = computed(() => [...new Set(modelRows.value.map(row => row.config.id).filter(Boolean))])
const modelListError = computed(() => workspaceModelListError(
  modelRows.value.map(row => row.config),
  runtimeForm.value.default_model,
  modelOptions.value,
  groupConfigs.value,
))
const defaultModelValid = computed(
  () => !groupForm.value.default_model || modelOptions.value.includes(groupForm.value.default_model),
)
const aiVisionValid = computed(() => {
  const form = runtimeForm.value
  if (!form.ai_vision_enabled) return true
  const passwordReady = Boolean(aiVisionPassword.value)
    || (Boolean(runtimeConfig.value?.ai_vision_password_set) && !aiVisionClearPassword.value)
  return Boolean(form.ai_vision_url.trim() && form.ai_vision_email.trim() && passwordReady)
})

onMounted(async () => {
  await Promise.all([loadRuntimeConfig(), loadGroupConfigs(), loadGroups(), loadPiVersions()])
})

async function loadRuntimeConfig() {
  try {
    const config = await api.getDshRuntimeConfig()
    runtimeConfig.value = config
    runtimeForm.value = runtimeConfigForm(config)
    aiVisionPassword.value = ''
    aiVisionClearPassword.value = false
    runtimeError.value = ''
    modelFetchError.value = ''
    modelFetchMessage.value = ''
  } catch (e: any) {
    runtimeConfig.value = null
    runtimeError.value = e.message || '无法加载工作台运行配置'
  }
}

async function loadPiVersions() {
  try {
    piVersions.value = await api.getPiVersions()
  } catch {
    piVersions.value = null
  }
}

async function loadGroupConfigs() {
  try {
    groupConfigs.value = await api.listDshGroupConfigs()
    groupError.value = ''
  } catch (e: any) {
    groupConfigs.value = []
    groupError.value = e.message || '无法加载工作台组配置'
  }
}

async function loadGroups() {
  try {
    groups.value = await api.listAccessGroups()
  } catch {
    groups.value = []
  }
}

function removeModelRow(key: number) {
  runtimeForm.value.rows = runtimeForm.value.rows.filter(row => row.key !== key)
}

async function fetchModelsFromEndpoint() {
  if (modelFetching.value) return
  modelFetching.value = true
  modelFetchError.value = ''
  modelFetchMessage.value = ''
  try {
    const result = await api.fetchDshRuntimeModels(
      workspaceModelFetchPayload(runtimeForm.value.base_url, modelFetchApiKey.value),
    )
    runtimeForm.value.settings = configsFromFetchedModels(result.models, runtimeForm.value.settings)
    runtimeForm.value.rows = result.models.map(model => newRow(model.id))
    modelFetchApiKey.value = ''
    modelFetchMessage.value = workspaceModelFetchMessage(result)
  } catch (e: any) {
    modelFetchError.value = e.message || '获取模型列表失败'
  } finally {
    modelFetching.value = false
  }
}

function updateModel(model: WorkspaceModelConfig, updates: Partial<Omit<WorkspaceModelConfig, 'id'>>) {
  runtimeForm.value.settings.set(model.id, { ...model, ...updates })
}

async function saveRuntimeConfig() {
  if (!runtimeConfig.value || !idleTimeoutValid.value || modelListError.value || !aiVisionValid.value) return
  runtimeSaving.value = true
  runtimeError.value = ''
  runtimeMessage.value = ''
  try {
    const saved = await api.saveDshRuntimeConfig({
      web_command: runtimeForm.value.web_command,
      pi_web_command: runtimeForm.value.pi_web_command,
      orca_command: runtimeForm.value.orca_command,
      idle_timeout_minutes: runtimeForm.value.idle_timeout_minutes,
      base_url: runtimeForm.value.base_url.trim(),
      model_configs: modelRows.value.map(row => row.config).filter(model => model.id),
      default_model: runtimeForm.value.default_model,
      ai_vision_enabled: runtimeForm.value.ai_vision_enabled,
      ai_vision_url: runtimeForm.value.ai_vision_url.trim(),
      ai_vision_email: runtimeForm.value.ai_vision_email.trim(),
      ai_vision_password: aiVisionPassword.value || null,
      clear_ai_vision_password: aiVisionClearPassword.value,
      ai_vision_space_id: runtimeForm.value.ai_vision_space_id.trim(),
      ai_vision_collection_mode: runtimeForm.value.ai_vision_collection_mode,
      browser_enabled: runtimeForm.value.browser_enabled,
      browser_image: runtimeForm.value.browser_image.trim(),
      browser_idle_timeout_minutes: runtimeForm.value.browser_idle_timeout_minutes,
      browser_max_containers: runtimeForm.value.browser_max_containers,
      browser_memory_mb: runtimeForm.value.browser_memory_mb,
      browser_cpus: runtimeForm.value.browser_cpus,
      browser_internal_base_url: runtimeForm.value.browser_internal_base_url.trim(),
      expected_edit_token: runtimeConfig.value.edit_token,
    })
    runtimeConfig.value = saved
    runtimeForm.value = runtimeConfigForm(saved)
    aiVisionPassword.value = ''
    aiVisionClearPassword.value = false
    runtimeMessage.value = '运行配置已保存，下次启动工作台时生效'
  } catch (e: any) {
    runtimeError.value = e.message || '保存失败'
  } finally {
    runtimeSaving.value = false
  }
}

function openCreateDialog() {
  editingGroupKey.value = null
  groupExpectedEditToken.value = ''
  groupDialogError.value = ''
  groupForm.value = {
    group_key: availableGroupOptions.value[0]?.group_key || '',
    linux_user: '',
    default_model: '',
    api_key: '',
    clear_api_key: false,
  }
  showGroupDialog.value = true
}

function openEditDialog(config: DshGroupConfig) {
  editingGroupKey.value = config.group_key
  groupExpectedEditToken.value = config.edit_token
  groupDialogError.value = ''
  groupForm.value = {
    group_key: config.group_key,
    linux_user: config.linux_user,
    default_model: config.default_model,
    api_key: '',
    clear_api_key: false,
  }
  showGroupDialog.value = true
}

async function saveGroupConfig() {
  if (!defaultModelValid.value) {
    groupDialogError.value = '默认模型必须在全局可用模型列表中'
    return
  }
  groupSaving.value = true
  groupDialogError.value = ''
  try {
    const groupKey = editingGroupKey.value || groupForm.value.group_key
    const saved = await api.saveDshGroupConfig(groupKey, {
      linux_user: groupForm.value.linux_user.trim() || groupKey,
      default_model: groupForm.value.default_model.trim(),
      api_key: groupForm.value.api_key || null,
      clear_api_key: groupForm.value.clear_api_key,
      expected_edit_token: groupExpectedEditToken.value,
    })
    const index = groupConfigs.value.findIndex(item => item.group_key === saved.group_key)
    if (index >= 0) groupConfigs.value[index] = saved
    else groupConfigs.value.push(saved)
    showGroupDialog.value = false
  } catch (e: any) {
    groupDialogError.value = e.message || '保存失败'
  } finally {
    groupSaving.value = false
  }
}
</script>

<template>
  <!-- 工作台 Runtime 运行配置：DSH 与 Pi Agent 共用全局与组级配置 -->
  <Card>
    <CardContent class="space-y-4 p-5">
      <div class="flex items-center justify-between gap-4">
        <div>
          <div class="text-sm font-medium">Agent 工作台 Runtime</div>
          <div class="mt-1 text-xs text-muted-foreground">
            用户级 Coding Agent 工作台的进程托管：动态端口、空闲回收与按组注入模型配置；组级配置由 DeepSeek Harness、DSH Bots、Pi Agent 与 Orca 共享
          </div>
        </div>
        <Button variant="outline" size="sm" @click="loadRuntimeConfig(); loadGroupConfigs(); loadPiVersions()">刷新</Button>
      </div>

      <div v-if="runtimeConfig" class="space-y-4">
        <div class="grid grid-cols-[12rem_1fr] items-center gap-4">
          <div class="text-sm">DSH 启动命令模板</div>
          <div class="space-y-1">
            <Input v-model="runtimeForm.web_command" placeholder="dsh web {patch} --host 127.0.0.1 --port {port} --no-open" class="font-mono text-xs" />
            <div class="text-xs text-muted-foreground">
              DSH 与 DSH Bots 共用该启动命令模板。占位符 <code class="font-mono">{port}</code>（动态端口）与 <code class="font-mono">{patch}</code>（进入工作台时注入模型与能力平面配置）；命令含 <code class="font-mono">--no-open</code> 可避免 DSH 自启浏览器
            </div>
          </div>
        </div>
        <div class="grid grid-cols-[12rem_1fr] items-center gap-4">
          <div class="text-sm">Pi 启动命令模板</div>
          <div class="space-y-1">
            <Input
              v-model="runtimeForm.pi_web_command"
              :placeholder="piVersions?.default_web_command || 'pi-web --no-open --port {port} --hostname 127.0.0.1'"
              class="font-mono text-xs"
            />
            <div class="text-xs text-muted-foreground">
              Pi Agent 工作台的启动命令，只支持 <code class="font-mono">{port}</code> 占位符（动态端口）；默认
              <code class="font-mono">{{ piVersions?.default_web_command || 'pi-web --no-open --port {port} --hostname 127.0.0.1' }}</code>
            </div>
          </div>
        </div>
        <div class="grid grid-cols-[12rem_1fr] items-center gap-4">
          <div class="text-sm">Orca 启动命令模板</div>
          <div class="space-y-1">
            <Input
              v-model="runtimeForm.orca_command"
              placeholder="orca-ide serve --port {port} --bind 127.0.0.1 --json"
              class="font-mono text-xs"
            />
            <div class="text-xs text-muted-foreground">
              Orca 工作台的启动命令，只支持 <code class="font-mono">{port}</code> 占位符（动态端口）；默认
              <code class="font-mono">orca-ide serve --port {port} --bind 127.0.0.1 --json</code>。使用 AppImage 时可填
              <code class="font-mono">/path/orca-linux.AppImage serve --port {port} --bind 127.0.0.1 --json</code>，需使用包含静态 Web 客户端的发行包
            </div>
          </div>
        </div>
        <div class="grid grid-cols-[12rem_1fr] items-center gap-4">
          <div class="text-sm">Base URL <span class="text-xs text-muted-foreground">(公共)</span></div>
          <div class="space-y-1">
            <Input v-model="runtimeForm.base_url" placeholder="留空继承「公共模型配置」的 Base URL" class="font-mono text-xs" />
            <div v-if="runtimeConfig.resolved_base_url" class="text-xs text-muted-foreground">
              当前生效：<span class="font-mono">{{ runtimeConfig.resolved_base_url }}</span>
              <span v-if="runtimeConfig.base_url_source === 'public_model_config'">（继承自公共模型配置）</span>
            </div>
            <div v-else class="text-xs text-destructive">尚未配置 Base URL，DSH 将使用自身默认供应商</div>
          </div>
        </div>
        <div class="space-y-2">
          <div class="flex flex-wrap items-end justify-between gap-3">
            <div>
              <div class="text-sm font-medium">可用模型</div>
              <div class="mt-1 text-xs text-muted-foreground">
                从当前 Base URL 的 OpenAI 兼容 <code class="font-mono">/models</code> 接口自动获取；上下文长度由端点元数据解析，不再手工填写
              </div>
            </div>
            <div class="flex flex-wrap items-center gap-2">
              <Input
                v-model="modelFetchApiKey" type="password" autocomplete="off"
                placeholder="本次拉取用 API Key（可选，不保存）"
                class="h-8 w-60 font-mono text-xs"
                aria-label="本次拉取模型列表用 API Key"
              />
              <Button variant="outline" size="sm" :disabled="modelFetching || !runtimeConfig" @click="fetchModelsFromEndpoint()">
                {{ modelFetching ? '获取中...' : '从端点获取模型列表' }}
              </Button>
            </div>
          </div>
          <p class="text-xs text-muted-foreground">
            拉取使用上方表单的 Base URL；留空时使用公共模型配置的 Base URL，结果会显示实际使用的地址与来源。拉取用 API Key 仅用于本次请求，不保存、不写入日志；留空时不携带 Authorization。上下文长度仅展示，每个模型只可编辑单次输出上限与图片输入。
          </p>
          <div v-if="modelFetchError" role="alert" class="text-xs text-destructive">{{ modelFetchError }}</div>
          <div v-else-if="modelFetchMessage" class="text-xs text-success">{{ modelFetchMessage }}</div>
          <div v-if="!modelRows.length" class="rounded-md border border-dashed p-4 text-center text-xs text-muted-foreground">
            暂无可用模型，请点击「从端点获取模型列表」
          </div>
          <template v-else>
            <div class="hidden gap-2 px-2 text-xs text-muted-foreground lg:grid lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)_minmax(0,1fr)_8rem_2rem]" aria-hidden="true">
              <span>模型 ID</span><span>上下文长度（自动）</span><span>单次输出上限</span><span>图片输入</span>
            </div>
            <div
              v-for="(row, index) in modelRows" :key="row.key"
              class="grid grid-cols-2 items-center gap-2 rounded-md border p-2 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)_minmax(0,1fr)_8rem_2rem]"
            >
              <div class="col-span-2 min-w-0 font-mono text-xs lg:col-span-1" :title="row.config.id">
                <span class="block truncate">{{ row.config.id }}</span>
                <span class="sr-only">{{ `第 ${index + 1} 行模型 ID` }}</span>
              </div>
              <div class="min-w-0 text-xs text-muted-foreground lg:text-foreground">
                <span class="lg:sr-only">上下文长度：</span>
                {{ row.config.context_window > 0 ? row.config.context_window.toLocaleString() : '由上游决定' }}
              </div>
              <label class="min-w-0 space-y-1 text-xs">
                <span class="lg:sr-only">单次输出上限</span>
                <Input
                  :model-value="row.config.max_tokens === 0 ? '' : row.config.max_tokens"
                  type="number" min="0" max="10000000" step="1" placeholder="沿用上游"
                  :aria-label="`${row.config.id || '当前模型'}单次输出上限`"
                  @update:model-value="updateModel(row.config, { max_tokens: Number($event) })"
                />
              </label>
              <label class="flex items-center gap-1.5 text-xs">
                <input
                  type="checkbox" class="size-4 rounded"
                  :checked="row.config.supports_vision === true"
                  :indeterminate.prop="row.config.supports_vision === null"
                  :aria-label="`${row.config.id || '当前模型'}支持图片`"
                  @change="updateModel(row.config, { supports_vision: !row.config.supports_vision })"
                />
                {{ row.config.supports_vision === null ? '沿用上游' : '支持图片' }}
              </label>
              <Button
                variant="outline" size="icon" class="size-8 justify-self-end"
                :aria-label="`删除模型 ${row.config.id || index + 1}`" @click="removeModelRow(row.key)"
              >
                <Trash2 :size="14" />
              </Button>
            </div>
          </template>
          <p class="text-xs text-muted-foreground">上下文长度来自端点，不再手工配置；单次输出上限以 token 为单位，留空或填 0 沿用上游。</p>
        </div>
        <label class="grid items-center gap-2 text-sm sm:grid-cols-[12rem_1fr]">
          <span>全局默认模型</span>
          <select v-model="runtimeForm.default_model" class="h-9 min-w-0 rounded-md border border-input bg-background px-3 text-sm">
            <option value="">由 Agent 决定</option>
            <option v-if="runtimeForm.default_model && !modelIds.includes(runtimeForm.default_model)" :value="runtimeForm.default_model" disabled>
              {{ runtimeForm.default_model }}（已移除）
            </option>
            <option v-for="id in modelIds" :key="id" :value="id">{{ id }}</option>
          </select>
        </label>
        <p class="text-xs text-muted-foreground">小组默认模型优先。保存后在下次启动 DSH 或 Pi 的 Web 和终端时应用。</p>
        <p v-if="modelListError" role="alert" class="text-xs text-destructive">{{ modelListError }}</p>
        <div class="border-t border-border pt-4">
          <div class="mb-3">
            <div class="text-sm font-medium">AI Vision 接入</div>
            <div class="mt-1 text-xs text-muted-foreground">
              启用后，新启动或重启的 Pi / DSH（Web 工作台、终端与工作流 ACP）会按需执行 <code class="font-mono">aiv connect</code> 接入 AI Vision 可观测平台；已接入且配置未变化时不会重复安装。宿主机需为目标 Linux 用户预装 <code class="font-mono">aiv</code> CLI（PATH 或 <code class="font-mono">~/.local/bin</code>）。
            </div>
          </div>
          <div class="space-y-3">
            <label class="flex items-center gap-2 text-sm">
              <input v-model="runtimeForm.ai_vision_enabled" type="checkbox" class="h-4 w-4" />
              启用 AI Vision 自动接入
            </label>
            <div class="grid grid-cols-[12rem_1fr] items-center gap-4">
              <div class="text-sm">平台 URL</div>
              <div class="space-y-1">
                <Input v-model="runtimeForm.ai_vision_url" placeholder="https://vision.example.com" class="font-mono text-xs" />
                <div class="text-xs text-muted-foreground">AI Vision 平台 Web 地址；清空 URL 或关闭启用后，下次启动会移除托管的采集登记。</div>
              </div>
            </div>
            <div class="grid grid-cols-[12rem_1fr] items-center gap-4">
              <div class="text-sm">登录邮箱</div>
              <div class="space-y-1">
                <Input v-model="runtimeForm.ai_vision_email" placeholder="you@example.com" autocomplete="off" class="font-mono text-xs" />
                <div class="text-xs text-muted-foreground">用于在目标 Linux 用户下执行 <code class="font-mono">aiv auth login</code>（账号会话保存在该用户 HOME 的 <code class="font-mono">~/.aivision</code>）。</div>
              </div>
            </div>
            <div class="grid grid-cols-[12rem_1fr] items-center gap-4">
              <div class="text-sm">登录密码</div>
              <div class="space-y-1">
                <div class="flex items-center gap-3">
                  <Input
                    v-model="aiVisionPassword"
                    type="password"
                    autocomplete="new-password"
                    placeholder="留空保持不变"
                    class="font-mono text-xs"
                    :disabled="aiVisionClearPassword"
                  />
                  <StatusBadge :status="runtimeConfig.ai_vision_password_set ? 'enabled' : 'disabled'" :label="runtimeConfig.ai_vision_password_set ? '已配置' : '未配置'" />
                  <label v-if="runtimeConfig.ai_vision_password_set" class="flex items-center gap-2 text-xs text-muted-foreground">
                    <input v-model="aiVisionClearPassword" type="checkbox" class="h-4 w-4" />清除
                  </label>
                </div>
                <div class="text-xs text-muted-foreground">密码只保存服务端且不回显；仅通过 stdin 传给 <code class="font-mono">aiv auth login --password-stdin</code>。</div>
              </div>
            </div>
            <div class="grid grid-cols-[12rem_1fr] items-center gap-4">
              <div class="text-sm">空间 ID <span class="text-xs text-muted-foreground">(可选覆盖)</span></div>
              <div class="space-y-1">
                <Input v-model="runtimeForm.ai_vision_space_id" placeholder="留空按用户自动创建/复用空间" class="font-mono text-xs" />
                <div class="text-xs text-muted-foreground">通常无需填写：留空时按当前工作台归属用户自动查找同名 AI Vision 空间并复用，不存在则自动新建（个人工作台按业务用户，共享工作台按 Linux 用户）。仅需强制指定已有空间时填写 Space UUID。</div>
              </div>
            </div>
            <div class="grid grid-cols-[12rem_1fr] items-center gap-4">
              <div class="text-sm">采集模式</div>
              <div class="space-y-1">
                <select v-model="runtimeForm.ai_vision_collection_mode" class="h-9 min-w-0 rounded-md border border-input bg-background px-3 text-sm">
                  <option value="full">Full（采集输入输出与工具内容）</option>
                  <option value="privacy">Privacy（本地脱敏内容，保留结构与用量）</option>
                </select>
                <div class="text-xs text-muted-foreground">切换模式后会按新配置重新接入；历史数据不受影响。</div>
              </div>
            </div>
            <p v-if="runtimeConfig.ai_vision_enabled && !aiVisionValid" role="alert" class="text-xs text-destructive">
              启用 AI Vision 需要填写平台 URL、登录邮箱，并设置或保留登录密码。
            </p>
          </div>
        </div>
        <div class="border-t border-border pt-4">
          <div class="mb-3">
            <div class="text-sm font-medium">远程浏览器</div>
            <div class="mt-1 text-xs text-muted-foreground">
              每业务用户按需启动一个 LinuxServer Chromium 容器，经 <code class="font-mono">/agent-browser/</code> 代理 Selkies 流并自动登录打开工作台页面。需要部署机 Docker 可用并预拉取镜像；容器只发布 Selkies 端口到回环地址，不映射 Docker socket。
            </div>
          </div>
          <div class="space-y-3">
            <label class="flex items-center gap-2 text-sm">
              <input v-model="runtimeForm.browser_enabled" type="checkbox" class="h-4 w-4" />
              启用远程浏览器入口
            </label>
            <div class="grid grid-cols-[12rem_1fr] items-center gap-4">
              <div class="text-sm">容器镜像</div>
              <div class="space-y-1">
                <Input v-model="runtimeForm.browser_image" placeholder="lscr.io/linuxserver/chromium:version-4e17f678" class="font-mono text-xs" />
                <div class="text-xs text-muted-foreground">固定 tag 或 digest；修改后需在部署机 <code class="font-mono">docker pull</code> 或 <code class="font-mono">podman pull</code> 对应镜像。</div>
              </div>
            </div>
            <div class="grid grid-cols-[12rem_1fr] items-center gap-4">
              <div class="text-sm">容器内访问地址</div>
              <div class="space-y-1">
                <Input v-model="runtimeForm.browser_internal_base_url" placeholder="留空自动使用 http://host.docker.internal:<服务端口>" class="font-mono text-xs" />
                <div class="text-xs text-muted-foreground">容器内 Chromium 访问 Agent Bridge 的基址。留空按服务监听主机推导（回环地址替换为 host.docker.internal）；Linux 宿主机需让该地址可到达服务端口。</div>
              </div>
            </div>
            <div class="grid gap-3 sm:grid-cols-2">
              <label class="space-y-1 text-xs">
                <span class="text-sm text-foreground">空闲回收（分钟）</span>
                <Input v-model.number="runtimeForm.browser_idle_timeout_minutes" type="number" min="1" max="1440" class="font-mono text-sm" />
              </label>
              <label class="space-y-1 text-xs">
                <span class="text-sm text-foreground">最大并发容器数</span>
                <Input v-model.number="runtimeForm.browser_max_containers" type="number" min="1" max="50" class="font-mono text-sm" />
              </label>
              <label class="space-y-1 text-xs">
                <span class="text-sm text-foreground">单容器内存上限（MB）</span>
                <Input v-model.number="runtimeForm.browser_memory_mb" type="number" min="256" max="65536" class="font-mono text-sm" />
              </label>
              <label class="space-y-1 text-xs">
                <span class="text-sm text-foreground">单容器 CPU 上限</span>
                <Input v-model.number="runtimeForm.browser_cpus" type="number" min="0.1" max="64" step="0.1" class="font-mono text-sm" />
              </label>
            </div>
            <p class="text-xs text-muted-foreground">容器固定使用 <code class="font-mono">--shm-size=1gb</code>、pids 上限与 kiosk 加固（禁用终端/sudo/命令通道）；每个容器挂载所属 Linux 用户 home 目录与独立 <code class="font-mono">/config</code> 卷。</p>
          </div>
        </div>
        <div class="grid grid-cols-[12rem_1fr] items-center gap-4">
          <div class="text-sm">空闲回收阈值 <span class="text-xs text-muted-foreground">(分钟)</span></div>
          <div class="flex items-center gap-3">
            <Input v-model.number="runtimeForm.idle_timeout_minutes" type="number" min="1" class="w-32 font-mono text-sm" />
            <span v-if="idleTimeoutValid" class="text-xs text-muted-foreground">长期无访问的实例会被自动停止，用户 DSH 配置与 session 数据保留</span>
            <span v-else class="text-xs text-destructive">请输入 ≥1 的整数</span>
          </div>
        </div>
        <div class="flex items-center gap-3">
          <Button size="sm" :disabled="runtimeSaving || !idleTimeoutValid || !!modelListError || !aiVisionValid" @click="saveRuntimeConfig()">
            {{ runtimeSaving ? '保存中...' : '保存运行配置' }}
          </Button>
          <span v-if="runtimeError" class="text-xs text-destructive">{{ runtimeError }}</span>
          <span v-else-if="runtimeMessage" class="text-xs text-success">{{ runtimeMessage }}</span>
          <span v-else-if="runtimeConfig.updated_at" class="text-xs text-muted-foreground">更新于 {{ formatLocalDatetime(runtimeConfig.updated_at) }}</span>
        </div>
        <div class="text-xs text-muted-foreground">
          公共模型接入对两种工作台同时生效；组级 API Key 只经进程环境变量传递，不落盘。
        </div>

        <div class="border-t border-border pt-4">
          <div class="mb-2 text-xs font-medium text-muted-foreground">Pi 依赖版本（托管）</div>
          <PiVersionsList :versions="piVersions" />
        </div>
      </div>
      <div v-else class="py-4 text-center text-sm text-muted-foreground">{{ runtimeError || '无法获取工作台运行配置' }}</div>

      <!-- 组级配置 -->
      <div class="border-t border-border pt-4">
        <div class="mb-3 flex items-center justify-between">
          <div class="text-xs font-medium text-muted-foreground">组级配置（Linux 用户 / 默认模型 / API Key，DeepSeek Harness 与 Pi Agent 共用）</div>
          <Button size="sm" variant="outline" :disabled="availableGroupOptions.length === 0" @click="openCreateDialog()">新增组配置</Button>
        </div>
        <div v-if="groupError" class="py-2 text-xs text-destructive">{{ groupError }}</div>
        <div v-if="groupConfigs.length === 0" class="py-4 text-center text-xs text-muted-foreground">
          尚无组级工作台配置；配置后该组成员即可启动自己的工作台
        </div>
        <div v-else class="rounded-md border border-border">
          <table class="w-full">
            <thead>
              <tr class="border-b border-border bg-muted/30">
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">小组</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">Linux 用户</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">默认模型</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">API Key</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">更新时间</th>
                <th class="px-3 py-2" />
              </tr>
            </thead>
            <tbody>
              <tr v-for="config in groupConfigs" :key="config.group_key" class="border-b border-border/60">
                <td class="px-3 py-2 font-mono text-sm">{{ config.group_key }}</td>
                <td class="px-3 py-2 font-mono text-xs">{{ config.linux_user }}</td>
                <td class="px-3 py-2 font-mono text-xs">{{ config.default_model || '沿用全局默认' }}</td>
                <td class="px-3 py-2">
                  <StatusBadge :status="config.api_key_set ? 'enabled' : 'disabled'" :label="config.api_key_set ? '已配置' : '未配置'" />
                </td>
                <td class="px-3 py-2 text-xs text-muted-foreground">{{ formatLocalDatetime(config.updated_at) }}</td>
                <td class="px-3 py-2 text-right">
                  <Button size="sm" variant="outline" @click="openEditDialog(config)">编辑</Button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- 组配置编辑弹窗 -->
      <Dialog v-model:open="showGroupDialog">
        <DialogContent class="max-w-3xl">
          <DialogHeader>
            <DialogTitle>{{ editingGroupKey ? '编辑组级工作台配置' : '新增组级工作台配置' }}</DialogTitle>
          </DialogHeader>
          <div class="space-y-4">
            <div v-if="!editingGroupKey" class="grid grid-cols-[8rem_1fr] items-center gap-3">
              <div class="text-sm">小组</div>
              <select v-model="groupForm.group_key" class="h-9 rounded-md border border-input bg-background px-3 text-sm">
                <option v-for="group in availableGroupOptions" :key="group.group_key" :value="group.group_key">
                  {{ group.group_key }}（{{ group.name }}）
                </option>
              </select>
            </div>
            <div class="grid grid-cols-[8rem_1fr] items-center gap-3">
              <div class="text-sm">Linux 用户</div>
              <div class="flex items-center gap-2">
                <Input v-model="groupForm.linux_user" :placeholder="groupForm.group_key" class="font-mono text-xs" />
                <span class="text-xs text-muted-foreground">留空使用小组标识；工作台进程以该用户身份运行</span>
              </div>
            </div>
            <div class="grid grid-cols-[8rem_1fr] items-center gap-3">
              <div class="text-sm">默认模型</div>
              <div class="flex items-center gap-2">
                <select
                  v-if="modelOptions.length"
                  v-model="groupForm.default_model"
                  class="h-9 rounded-md border border-input bg-background px-3 font-mono text-xs"
                >
                  <option value="">沿用全局默认</option>
                  <option v-for="model in modelOptions" :key="model" :value="model">{{ model }}</option>
                </select>
                <Input v-else v-model="groupForm.default_model" placeholder="请先在运行配置中获取可用模型" class="font-mono text-xs" />
                <span v-if="!defaultModelValid" class="text-xs text-destructive">不在全局可用模型列表中</span>
              </div>
            </div>
            <div class="grid grid-cols-[8rem_1fr] items-center gap-3">
              <div class="text-sm">API Key</div>
              <div class="flex items-center gap-3">
                <Input v-model="groupForm.api_key" type="password" placeholder="留空保持不变" class="font-mono text-xs" :disabled="groupForm.clear_api_key" />
                <label class="flex items-center gap-2 text-xs text-muted-foreground"><input v-model="groupForm.clear_api_key" type="checkbox" class="h-4 w-4" />清除</label>
              </div>
            </div>
            <div v-if="groupDialogError" class="text-xs text-destructive">{{ groupDialogError }}</div>
          </div>
          <DialogFooter>
            <DialogClose as-child>
              <Button variant="outline" size="sm">取消</Button>
            </DialogClose>
            <Button size="sm" :disabled="groupSaving || !defaultModelValid" @click="saveGroupConfig()">
              {{ groupSaving ? '保存中...' : '保存' }}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </CardContent>
  </Card>
</template>
