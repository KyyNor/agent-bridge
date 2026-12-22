<script setup lang="ts">
import { Trash2 } from '@lucide/vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { LoadingState } from '@/components/ui/feedback'
import SettingsCard from '@/components/settings/SettingsCard.vue'
import SettingsField from '@/components/settings/SettingsField.vue'
import { useWorkspaceRuntimeContext } from './workspaceRuntimeContext'

const ctx = useWorkspaceRuntimeContext()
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
        description="DSH Bots 与 DSH 共用 DSH 模板；Pi 与 Orca 只支持 {port} 占位符。自定义模板错误会在启动时明确报错并回收进程。"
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
