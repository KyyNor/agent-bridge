<script setup lang="ts">
import { Download } from '@lucide/vue'

defineProps<{
  label: string
  active: boolean
  disabled: boolean
  describedBy?: string
  downloadHref: string
}>()

const emit = defineEmits<{ select: [] }>()
</script>

<template>
  <div class="inline-flex h-8 items-stretch overflow-hidden rounded-full border border-border bg-background">
    <button
      type="button"
      :aria-pressed="active"
      :disabled="disabled"
      :aria-describedby="disabled ? describedBy : undefined"
      class="inline-flex items-center px-3 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50"
      :class="active
        ? 'bg-primary/5 text-primary'
        : 'text-foreground hover:bg-muted'"
      @click="emit('select')"
    >{{ label }}</button>
    <a
      :href="downloadHref"
      download="AgentBridgeClient-win32-x64.zip"
      class="inline-flex w-8 items-center justify-center border-l border-border text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
      aria-label="下载 智能中枢 Agent 客户端（Windows x64 绿色版 ZIP）"
      title="下载 Windows x64 绿色版 ZIP，完整解压后运行"
    >
      <Download :size="14" aria-hidden="true" />
    </a>
  </div>
</template>
