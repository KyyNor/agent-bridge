<script setup lang="ts">
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { LoadingState } from '@/components/ui/feedback'
import SettingsCard from '@/components/settings/SettingsCard.vue'
import SettingsField from '@/components/settings/SettingsField.vue'
import StatusBadge from '@/components/StatusBadge.vue'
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
    <SettingsCard
      v-else-if="ctx.state.runtimeConfig"
      anchor="ai-vision"
      title="AI Vision 接入"
      description="启用后，新启动或重启的 Pi / DSH（Web 工作台、终端与工作流 ACP）会按需执行 aiv connect 接入 AI Vision 可观测平台；已接入且配置未变化时不会重复安装。宿主机需为目标 Linux 用户预装 aiv CLI（PATH 或 ~/.local/bin）。"
    >
      <label class="flex items-center gap-2 text-sm">
        <input v-model="ctx.state.form.ai_vision_enabled" type="checkbox" class="h-4 w-4">
        启用 AI Vision 自动接入
      </label>

      <SettingsField label="平台 URL" for-id="workspace-ai-vision-url" hint="AI Vision 平台 Web 地址；清空 URL 或关闭启用后，下次启动会移除托管的采集登记。">
        <Input
          id="workspace-ai-vision-url"
          v-model="ctx.state.form.ai_vision_url"
          placeholder="https://vision.example.com"
          class="font-mono text-xs"
        />
      </SettingsField>

      <SettingsField label="登录邮箱" for-id="workspace-ai-vision-email">
        <Input
          id="workspace-ai-vision-email"
          v-model="ctx.state.form.ai_vision_email"
          placeholder="you@example.com"
          autocomplete="off"
          class="font-mono text-xs"
        />
        <template #hint>
          用于在目标 Linux 用户下执行 <code class="font-mono">aiv auth login</code>（账号会话保存在该用户 HOME 的 <code class="font-mono">~/.aivision</code>）。
        </template>
      </SettingsField>

      <SettingsField label="登录密码" for-id="workspace-ai-vision-password">
        <div class="flex flex-wrap items-center gap-2">
          <Input
            id="workspace-ai-vision-password"
            v-model="ctx.state.aiVisionPassword"
            type="password"
            autocomplete="new-password"
            placeholder="留空保持不变"
            class="font-mono text-xs sm:max-w-sm"
            :disabled="ctx.state.aiVisionClearPassword"
          />
          <StatusBadge
            :status="ctx.state.runtimeConfig.ai_vision_password_set ? 'enabled' : 'disabled'"
            :label="ctx.state.runtimeConfig.ai_vision_password_set ? '已配置' : '未配置'"
          />
          <label v-if="ctx.state.runtimeConfig.ai_vision_password_set" class="flex items-center gap-1.5 text-xs text-muted-foreground">
            <input v-model="ctx.state.aiVisionClearPassword" type="checkbox" class="h-4 w-4">清除
          </label>
        </div>
        <template #hint>
          密码只保存服务端且不回显；仅通过 stdin 传给 <code class="font-mono">aiv auth login --password-stdin</code>。
        </template>
      </SettingsField>

      <SettingsField
        label="空间 ID"
        for-id="workspace-ai-vision-space-id"
        hint="通常无需填写：留空时按当前工作台归属用户自动查找同名 AI Vision 空间并复用，不存在则自动新建（个人工作台按业务用户，共享工作台按 Linux 用户）。仅需强制指定已有空间时填写 Space UUID。"
      >
        <template v-slot:suffix>（可选覆盖）</template>
        <Input
          id="workspace-ai-vision-space-id"
          v-model="ctx.state.form.ai_vision_space_id"
          placeholder="留空按用户自动创建/复用空间"
          class="font-mono text-xs"
        />
      </SettingsField>

      <SettingsField label="采集模式" for-id="workspace-ai-vision-collection-mode" hint="切换模式后会按新配置重新接入；历史数据不受影响。">
        <select
          id="workspace-ai-vision-collection-mode"
          v-model="ctx.state.form.ai_vision_collection_mode"
          class="h-9 w-full min-w-0 rounded-md border border-input bg-background px-3 text-sm sm:max-w-md"
        >
          <option value="full">Full（采集输入输出与工具内容）</option>
          <option value="privacy">Privacy（本地脱敏内容，保留结构与用量）</option>
        </select>
      </SettingsField>

      <p v-if="ctx.state.form.ai_vision_enabled && !ctx.aiVisionValid" role="alert" class="text-xs text-destructive">
        启用 AI Vision 需要填写平台 URL、登录邮箱，并设置或保留登录密码。
      </p>
    </SettingsCard>
  </div>
</template>
