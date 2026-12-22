<script setup lang="ts">
import { Button } from '@/components/ui/button'
import { LoadingState } from '@/components/ui/feedback'
import SettingsCard from '@/components/settings/SettingsCard.vue'
import PiVersionsList from '@/components/dsh/PiVersionsList.vue'
import { useWorkspaceRuntimeContext } from './workspaceRuntimeContext'

const ctx = useWorkspaceRuntimeContext()
</script>

<template>
  <div class="space-y-5">
    <SettingsCard
      anchor="pi-versions"
      title="依赖版本"
      description="Pi 工作台由社区实现 @agegr/pi-web 提供；版本清单随 Agent Bridge 发布，钉死精确版本，不在界面编辑。"
    >
      <template v-slot:badge>
        <span class="inline-flex items-center rounded-sm bg-secondary px-2 py-0.5 text-[11px] font-medium text-muted-foreground">只读 · 托管</span>
      </template>
      <template #actions>
        <Button variant="outline" size="sm" :disabled="ctx.state.piVersionsLoading" @click="ctx.loadPiVersions()">刷新</Button>
      </template>

      <LoadingState v-if="ctx.state.piVersionsLoading" compact label="加载 Pi 依赖版本…" />
      <div
        v-else-if="ctx.state.piVersionsError"
        role="alert"
        class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
      >
        <span>{{ ctx.state.piVersionsError }}</span>
        <Button variant="outline" size="sm" @click="ctx.loadPiVersions()">重试</Button>
      </div>
      <div v-else-if="ctx.state.piVersions" class="space-y-3">
        <div class="grid gap-2 text-xs sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-4">
          <span class="text-muted-foreground">默认启动命令</span>
          <code class="block break-all rounded-md border border-border bg-muted/20 px-2 py-1 font-mono">
            {{ ctx.state.piVersions.default_web_command || '—' }}
          </code>
        </div>
        <PiVersionsList :versions="ctx.state.piVersions" />
      </div>
    </SettingsCard>
  </div>
</template>
