<script setup lang="ts">
import { computed } from 'vue'
import { Trash2 } from '@lucide/vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { LoadingState } from '@/components/ui/feedback'
import StatusBadge from '@/components/StatusBadge.vue'
import SettingsCard from '@/components/settings/SettingsCard.vue'
import SettingsField from '@/components/settings/SettingsField.vue'
import { formatLocalDatetime } from '@/lib/time'
import { modelSyncSummaryText } from '@/lib/workspaceModelConfig'
import { useWorkspaceRuntimeContext } from './workspaceRuntimeContext'

const ctx = useWorkspaceRuntimeContext()
const syncSummaryText = computed(() => modelSyncSummaryText(ctx.state.runtimeConfig?.model_sync_last_summary))
const kettuStatusText = computed(() => {
  const status = ctx.state.kettuVersion
  if (!status) return ''
  if (!status.enabled) return `已停用（预期版本 v${status.expected_version}）`
  if (!status.installed) return `未检测到可执行文件「${status.binary || 'kettu'}」（预期版本 v${status.expected_version}）`
  if (status.probe_ok === false) return `无法执行版本探测：${status.binary_path}（预期版本 v${status.expected_version}）`
  if (status.version_matched === false) return `版本不匹配：${status.binary_path}${status.version ? `（${status.version}）` : ''}；预期 v${status.expected_version}`
  return `已检测到：${status.binary_path}${status.version ? `（${status.version}）` : ''}；预期 v${status.expected_version}`
})
</script>

<template>
  <div class="space-y-5">
    <LoadingState v-if="ctx.state.runtimeLoading" compact label="加载工作台运行配置…" />
    <div
      v-else-if="ctx.state.runtimeLoadError"
      role="alert"
      class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
    >
      <span>{{ ctx.state.runtimeLoadError }}</span>
      <Button variant="outline" size="sm" @click="ctx.loadRuntimeConfig()">重试</Button>
    </div>
    <template v-else-if="ctx.state.runtimeConfig">
      <SettingsCard
        anchor="workspace-commands"
        title="启动命令模板"
        description="DSH Bots 与 DSH 共用 DSH 模板；Pi、Orca 与 Kettu 只支持 {port} 占位符（Kettu 可省略）。自定义模板错误会在启动时明确报错并回收进程。"
      >
        <SettingsField label="DSH 启动命令模板" for-id="workspace-dsh-command">
          <Input
            id="workspace-dsh-command"
            v-model="ctx.state.form.web_command"
            placeholder="dsh web {patch} --host 127.0.0.1 --port {port} --no-open"
            class="font-mono text-xs"
          />
          <template #hint>
            占位符 <code class="font-mono">{port}</code>（动态端口）与 <code class="font-mono">{patch}</code>（进入工作台时注入模型与能力平面配置）；命令含 <code class="font-mono">--no-open</code> 可避免 DSH 自启浏览器。
          </template>
        </SettingsField>
        <SettingsField label="Pi 启动命令模板" for-id="workspace-pi-command">
          <Input
            id="workspace-pi-command"
            v-model="ctx.state.form.pi_web_command"
            :placeholder="ctx.state.piVersions?.default_web_command || 'pi-web --no-open --port {port} --hostname 127.0.0.1'"
            class="font-mono text-xs"
          />
          <template #hint>
            Pi Agent 工作台的启动命令，只支持 <code class="font-mono">{port}</code> 占位符（动态端口）；默认
            <code class="font-mono">{{ ctx.state.piVersions?.default_web_command || 'pi-web --no-open --port {port} --hostname 127.0.0.1' }}</code>
          </template>
        </SettingsField>
        <SettingsField label="Orca 启动命令模板" for-id="workspace-orca-command">
          <Input
            id="workspace-orca-command"
            v-model="ctx.state.form.orca_command"
            placeholder="orca-ide serve --port {port} --bind 127.0.0.1 --json"
            class="font-mono text-xs"
          />
          <template #hint>
            Orca 工作台的启动命令，只支持 <code class="font-mono">{port}</code> 占位符（动态端口）；默认
            <code class="font-mono">orca-ide serve --port {port} --bind 127.0.0.1 --json</code>。使用 AppImage 时可填
            <code class="font-mono">/path/orca-linux.AppImage serve --port {port} --bind 127.0.0.1 --json</code>，需使用包含静态 Web 客户端的发行包。
          </template>
        </SettingsField>
        <SettingsField label="Kettu 工作台" for-id="workspace-kettu-command">
          <div class="space-y-2">
            <label class="flex items-center gap-2 text-xs text-foreground">
              <input
                type="checkbox"
                class="h-4 w-4 rounded"
                :checked="ctx.state.form.kettu_enabled"
                aria-label="启用 Kettu 工作台"
                @change="ctx.state.form.kettu_enabled = !ctx.state.form.kettu_enabled"
              >
              启用 Kettu 工作台
            </label>
            <Input
              id="workspace-kettu-command"
              v-model="ctx.state.form.kettu_command"
              placeholder="kettu run"
              class="font-mono text-xs"
            />
            <div class="flex flex-wrap items-center gap-2 text-xs">
              <Button
                variant="outline"
                size="sm"
                :disabled="ctx.state.kettuVersionLoading"
                @click="ctx.loadKettuVersion()"
              >
                {{ ctx.state.kettuVersionLoading ? '检查中…' : '检查已保存的 Kettu 命令' }}
              </Button>
              <span
                v-if="ctx.state.kettuVersionError"
                role="alert"
                class="text-destructive"
              >{{ ctx.state.kettuVersionError }}</span>
              <span
                v-else-if="kettuStatusText"
                role="status"
                :class="ctx.state.kettuVersion?.available ? 'text-success' : 'text-warning-soft-fg'"
              >{{ kettuStatusText }}</span>
            </div>
          </div>
          <template #hint>
            Kettu 工作台基于官方原版 Kettu v0.2.4 离线包（<code class="font-mono">kettu-daemon-linux-x64.tar.gz</code>），
            安装检查只核对已保存命令的版本，未校验发行包 SHA-256。命令默认 <code class="font-mono">kettu run</code>，可填绝对路径，端口经环境变量注入（模板也可使用可选的 <code class="font-mono">{port}</code> 占位符）。
          </template>
        </SettingsField>
      </SettingsCard>

      <SettingsCard
        anchor="workspace-models"
        title="模型接入"
        description="Base URL 留空继承「公共模型连接」；可用模型从 OpenAI 兼容 /models 接口自动获取，上下文长度由端点元数据解析，不再手工填写。"
      >
        <SettingsField label="Base URL（公共）" for-id="workspace-base-url">
          <Input
            id="workspace-base-url"
            v-model="ctx.state.form.base_url"
            placeholder="留空继承「公共模型连接」的 Base URL"
            class="font-mono text-xs"
          />
          <template #hint>
            <span v-if="ctx.state.runtimeConfig.resolved_base_url">
              当前生效：<span class="font-mono">{{ ctx.state.runtimeConfig.resolved_base_url }}</span>
              <span v-if="ctx.state.runtimeConfig.base_url_source === 'public_model_config'">（继承自公共模型连接）</span>
            </span>
            <span v-else class="text-destructive">尚未配置 Base URL，DSH 将使用自身默认供应商</span>
          </template>
        </SettingsField>

        <div class="space-y-2">
          <div class="flex flex-wrap items-end justify-between gap-3">
            <div>
              <div class="text-sm font-medium text-foreground">可用模型</div>
              <div class="mt-1 text-xs text-muted-foreground">
                从当前 Base URL 的 OpenAI 兼容 <code class="font-mono">/models</code> 接口自动获取。
              </div>
            </div>
            <div class="flex flex-wrap items-center gap-2">
              <Input
                v-model="ctx.state.modelFetchApiKey"
                type="password"
                autocomplete="off"
                placeholder="本次拉取用 API Key（可选，不保存）"
                class="h-8 w-full font-mono text-xs sm:w-60"
                aria-label="本次拉取模型列表用 API Key"
              />
              <Button
                variant="outline"
                size="sm"
                :disabled="ctx.state.modelFetching || !ctx.state.runtimeConfig"
                @click="ctx.fetchModelsFromEndpoint()"
              >
                {{ ctx.state.modelFetching ? '获取中...' : '从端点获取模型列表' }}
              </Button>
            </div>
          </div>
          <p class="text-xs leading-relaxed text-muted-foreground">
            拉取使用上方表单的 Base URL；留空时使用公共模型连接的 Base URL，结果会显示实际使用的地址与来源。拉取用 API Key 仅用于本次请求，不保存、不写入日志；留空时不携带 Authorization。上下文长度仅展示，每个模型只可编辑单次输出上限与图片输入。
          </p>
          <div v-if="ctx.state.modelFetchError" role="alert" class="text-xs text-destructive">{{ ctx.state.modelFetchError }}</div>
          <div v-else-if="ctx.state.modelFetchMessage" role="status" class="text-xs text-success">{{ ctx.state.modelFetchMessage }}</div>

          <div v-if="!ctx.modelRows.length" class="rounded-md border border-dashed border-border p-4 text-center text-xs text-muted-foreground">
            暂无可用模型，请点击「从端点获取模型列表」
          </div>
          <template v-else>
            <div class="hidden gap-2 px-2 text-xs text-muted-foreground lg:grid lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)_minmax(0,1fr)_8rem_2rem]" aria-hidden="true">
              <span>模型 ID</span><span>上下文长度（自动）</span><span>单次输出上限</span><span>图片输入</span><span />
            </div>
            <div
              v-for="(row, index) in ctx.modelRows"
              :key="row.key"
              class="grid grid-cols-2 items-center gap-2 rounded-md border border-border p-2 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)_minmax(0,1fr)_8rem_2rem]"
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
                  type="number"
                  min="0"
                  max="10000000"
                  step="1"
                  placeholder="沿用上游"
                  :aria-label="`${row.config.id || '当前模型'}单次输出上限`"
                  @update:model-value="ctx.updateModel(row.config, { max_tokens: Number($event) })"
                />
              </label>
              <label class="flex items-center gap-1.5 text-xs">
                <input
                  type="checkbox"
                  class="h-4 w-4 rounded"
                  :checked="row.config.supports_vision === true"
                  :indeterminate.prop="row.config.supports_vision === null"
                  :aria-label="`${row.config.id || '当前模型'}支持图片`"
                  @change="ctx.updateModel(row.config, { supports_vision: !row.config.supports_vision })"
                >
                {{ row.config.supports_vision === null ? '沿用上游' : '支持图片' }}
              </label>
              <Button
                variant="outline"
                size="icon"
                class="size-8 justify-self-end"
                :aria-label="`删除模型 ${row.config.id || index + 1}`"
                @click="ctx.removeModelRow(row.key)"
              >
                <Trash2 :size="14" />
              </Button>
            </div>
          </template>
          <p class="text-xs text-muted-foreground">上下文长度来自端点，不再手工配置；单次输出上限以 token 为单位，留空或填 0 沿用上游。</p>
        </div>

        <SettingsField
          label="全局默认模型"
          for-id="workspace-default-model"
          hint="小组默认模型优先。保存后在下次启动 DSH 或 Pi 的 Web 和终端时应用。"
        >
          <select
            id="workspace-default-model"
            v-model="ctx.state.form.default_model"
            class="h-9 w-full min-w-0 rounded-md border border-input bg-background px-3 text-sm sm:max-w-md"
          >
            <option value="">由 Agent 决定</option>
            <option v-if="ctx.state.form.default_model && !ctx.modelIds.includes(ctx.state.form.default_model)" :value="ctx.state.form.default_model" disabled>
              {{ ctx.state.form.default_model }}（已移除）
            </option>
            <option v-for="id in ctx.modelIds" :key="id" :value="id">{{ id }}</option>
          </select>
        </SettingsField>
        <p v-if="ctx.modelListError" role="alert" class="text-xs text-destructive">{{ ctx.modelListError }}</p>
      </SettingsCard>

      <SettingsCard
        anchor="workspace-model-sync"
        title="自动同步 LiteLLM 模型"
        description="按固定间隔调用 LiteLLM /v1/models 与 /model/info，自动刷新工作台模型目录；只影响下次启动的工作台与终端，不会重启运行中的实例。已有模型的人工配置保持不变。"
      >
        <label class="flex items-center gap-2 text-sm">
          <input v-model="ctx.state.form.model_sync_enabled" type="checkbox" class="h-4 w-4">
          启用自动同步
        </label>

        <SettingsField
          label="同步间隔（分钟）"
          for-id="workspace-model-sync-interval"
          :error="ctx.modelSyncIntervalValid ? '' : '请输入 1–1440 的整数'"
        >
          <Input
            id="workspace-model-sync-interval"
            v-model.number="ctx.state.form.model_sync_interval_minutes"
            type="number"
            min="1"
            max="1440"
            step="1"
            class="w-32 font-mono text-sm"
          />
          <template #hint>
            Base URL 沿用当前生效地址（上方 Base URL 留空时继承公共模型连接）；未配置 Base URL 时跳过同步并记录错误。
          </template>
        </SettingsField>

        <SettingsField label="专用 API Key" for-id="workspace-model-sync-key">
          <div class="flex flex-wrap items-center gap-2">
            <Input
              id="workspace-model-sync-key"
              v-model="ctx.state.modelSyncApiKey"
              type="password"
              autocomplete="new-password"
              placeholder="留空保持不变"
              class="font-mono text-xs sm:max-w-sm"
              :disabled="ctx.state.modelSyncClearApiKey"
            />
            <StatusBadge
              :status="ctx.state.runtimeConfig.model_sync_api_key_set ? 'enabled' : 'disabled'"
              :label="ctx.state.runtimeConfig.model_sync_api_key_set ? '已配置' : '未配置'"
            />
            <label
              v-if="ctx.state.runtimeConfig.model_sync_api_key_set"
              class="flex items-center gap-1.5 text-xs text-muted-foreground"
            >
              <input v-model="ctx.state.modelSyncClearApiKey" type="checkbox" class="h-4 w-4">清除
            </label>
          </div>
          <template #hint>
            该 Key 同时用于 <code class="font-mono">/v1/models</code> 与 <code class="font-mono">/model/info</code>；只保存服务端且不回显。手动「从端点获取模型列表」未填 Key 时也会复用已保存的 Key；刚填写的 Key 保存运行配置后生效，点「立即同步」会自动先保存再同步。
          </template>
        </SettingsField>

        <div class="flex flex-wrap items-center gap-3">
          <Button
            variant="outline"
            size="sm"
            :disabled="ctx.state.modelSyncing || !ctx.state.runtimeConfig"
            @click="ctx.syncModelsNow()"
          >
            {{ ctx.state.modelSyncing ? '同步中...' : '立即同步' }}
          </Button>
          <span class="text-xs text-muted-foreground">
            立即同步使用已保存配置；若有未保存修改会先自动保存运行配置，保存失败则中止同步。同步只刷新模型去留与新增模型元数据；已有模型的上下文、输出上限与图片设置不会覆盖。
          </span>
        </div>

        <div class="space-y-1 rounded-md border border-border bg-muted/30 p-3 text-xs text-muted-foreground">
          <div class="flex flex-wrap items-center gap-2">
            <span>同步状态</span>
            <StatusBadge
              v-if="ctx.state.runtimeConfig.model_sync_last_run_at"
              :status="ctx.state.runtimeConfig.model_sync_last_error ? 'error' : 'success'"
              :label="ctx.state.runtimeConfig.model_sync_last_error ? '上次失败' : '上次成功'"
            />
            <StatusBadge v-else status="disabled" label="尚未运行" />
          </div>
          <div>上次同步：{{ formatLocalDatetime(ctx.state.runtimeConfig.model_sync_last_run_at) }}</div>
          <div>上次成功：{{ formatLocalDatetime(ctx.state.runtimeConfig.model_sync_last_success_at) }}</div>
          <div v-if="ctx.state.runtimeConfig.model_sync_last_error" role="alert" class="text-destructive">
            错误：{{ ctx.state.runtimeConfig.model_sync_last_error }}
          </div>
          <div v-if="syncSummaryText">上次变更：{{ syncSummaryText }}</div>
          <div v-if="ctx.state.modelSyncError" role="alert" class="text-destructive">{{ ctx.state.modelSyncError }}</div>
          <div v-else-if="ctx.state.modelSyncMessage" role="status" class="text-success">{{ ctx.state.modelSyncMessage }}</div>
        </div>
      </SettingsCard>

      <SettingsCard anchor="workspace-client-session" title="隔离客户端登录">
        <SettingsField
          label="隔离客户端登录有效期（分钟）"
          for-id="workspace-client-session-ttl"
          hint="默认 720 分钟（12 小时）。保存后对新兑换的直达链接生效，个人工作台 MCP 授权将随当前登录态自动过期。"
          :error="ctx.clientSessionTtlValid ? '' : '请输入 15 至 43200 之间的整数'"
        >
          <Input
            id="workspace-client-session-ttl"
            v-model.number="ctx.state.form.client_session_ttl_minutes"
            type="number"
            min="15"
            max="43200"
            step="1"
            class="w-32 font-mono text-sm"
          />
        </SettingsField>
      </SettingsCard>

      <SettingsCard anchor="workspace-idle" title="空闲回收">
        <SettingsField
          label="空闲回收阈值（分钟）"
          for-id="workspace-idle-timeout"
          :error="ctx.idleTimeoutValid ? '' : '请输入 ≥1 的整数'"
        >
          <div class="flex flex-wrap items-center gap-3">
            <Input
              id="workspace-idle-timeout"
              v-model.number="ctx.state.form.idle_timeout_minutes"
              type="number"
              min="1"
              class="w-32 font-mono text-sm"
            />
            <span v-if="ctx.idleTimeoutValid" class="text-xs text-muted-foreground">
              长期无访问的实例会被自动停止，用户 DSH 配置与 session 数据保留；默认 720 分钟（12 小时）。
            </span>
          </div>
        </SettingsField>
      </SettingsCard>

      <p class="text-xs text-muted-foreground">
        公共模型接入对两种工作台同时生效；组级 API Key 只经进程环境变量传递，不落盘。整份运行配置共用同一编辑令牌，跨 Tab 的改动在底部保存栏统一提交。
      </p>
    </template>
  </div>
</template>
