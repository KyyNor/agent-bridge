<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Settings } from '@lucide/vue'
import { api } from '@/api/client'
import type { WorkspaceBrowserResolution } from '@/api/types'
import {
  BROWSER_RESOLUTION_OPTIONS,
  DEFAULT_BROWSER_RESOLUTION,
  browserResolutionLabel,
  normalizeBrowserResolution,
} from '@/lib/workspaceBrowserResolution'

const props = defineProps<{
  label: string
  active: boolean
  disabled: boolean
  describedBy?: string
}>()

const emit = defineEmits<{ select: [] }>()

const root = ref<HTMLElement | null>(null)
const open = ref(false)
const resolution = ref<WorkspaceBrowserResolution>(DEFAULT_BROWSER_RESOLUTION)
const saving = ref(false)
const message = ref('')
const error = ref('')

const currentLabel = computed(() => browserResolutionLabel(resolution.value))

async function loadPreferences() {
  try {
    const preferences = await api.getBrowserPreferences()
    resolution.value = normalizeBrowserResolution(preferences.resolution)
  } catch {
    resolution.value = DEFAULT_BROWSER_RESOLUTION
  }
}

async function selectResolution(value: WorkspaceBrowserResolution) {
  if (saving.value || value === resolution.value) return
  const previous = resolution.value
  resolution.value = value
  saving.value = true
  message.value = ''
  error.value = ''
  try {
    const saved = await api.saveBrowserPreferences(value)
    resolution.value = normalizeBrowserResolution(saved.resolution)
    message.value = '已保存，下次启动远程浏览器时生效（将重建该用户的浏览器容器）'
  } catch (e: any) {
    resolution.value = previous
    error.value = e?.message || '保存分辨率偏好失败'
  } finally {
    saving.value = false
  }
}

function onPointerDown(event: MouseEvent) {
  if (!open.value) return
  if (root.value && !root.value.contains(event.target as Node)) open.value = false
}

function onKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && open.value) open.value = false
}

onMounted(() => {
  document.addEventListener('mousedown', onPointerDown)
  document.addEventListener('keydown', onKeydown)
  void loadPreferences()
})

onBeforeUnmount(() => {
  document.removeEventListener('mousedown', onPointerDown)
  document.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <div ref="root" class="relative inline-flex">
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
      >{{ props.label }}</button>
      <button
        type="button"
        class="inline-flex w-8 items-center justify-center border-l border-border text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
        aria-label="远程浏览器设置"
        aria-haspopup="dialog"
        :aria-expanded="open"
        :title="`远程浏览器设置 · 当前分辨率：${currentLabel}`"
        @click="open = !open"
      >
        <Settings :size="14" aria-hidden="true" />
      </button>
    </div>

    <div
      v-if="open"
      role="dialog"
      aria-label="远程浏览器分辨率设置"
      class="absolute left-0 top-full z-30 mt-2 w-80 max-w-[calc(100vw-2rem)] rounded-lg border border-border bg-popover p-3 text-popover-foreground shadow-lg"
    >
      <div class="flex items-center justify-between gap-2">
        <p class="text-sm font-medium">远程浏览器分辨率</p>
        <span class="rounded-full bg-muted px-2 py-px text-[11px] text-muted-foreground">{{ currentLabel }}</span>
      </div>
      <p class="mt-0.5 text-xs text-muted-foreground">按当前账号保存，跨设备生效；只影响你自己的浏览器容器。</p>

      <div role="radiogroup" aria-label="分辨率" class="mt-2 space-y-1.5">
        <label
          v-for="option in BROWSER_RESOLUTION_OPTIONS"
          :key="option.value"
          class="flex cursor-pointer items-start gap-2 rounded-md border px-2.5 py-2 transition-colors"
          :class="resolution === option.value
            ? 'border-primary/40 bg-primary/5'
            : 'border-border hover:bg-muted/50'"
        >
          <input
            type="radio"
            name="workspace-browser-resolution"
            class="mt-0.5 h-4 w-4 accent-primary"
            :value="option.value"
            :checked="resolution === option.value"
            :disabled="saving"
            @change="selectResolution(option.value)"
          >
          <span class="min-w-0">
            <span class="flex items-center gap-1.5 text-sm font-medium">
              {{ option.label }}
              <span v-if="option.isDefault" class="rounded-full bg-muted px-1.5 py-px text-[10px] font-normal text-muted-foreground">默认</span>
            </span>
            <span class="mt-0.5 block text-xs text-muted-foreground">{{ option.description }}</span>
          </span>
        </label>
      </div>

      <p class="mt-2 text-xs leading-relaxed text-muted-foreground">
        分辨率在下次启动远程浏览器时生效；若容器正在运行，会先停止旧容器并按新分辨率重建。已挂载的 home 与 /config 数据不会丢失。
      </p>
      <p v-if="saving" class="mt-1 text-xs text-muted-foreground" role="status">保存中...</p>
      <p v-else-if="message" class="mt-1 text-xs text-success" role="status">{{ message }}</p>
      <p v-if="error" class="mt-1 text-xs text-destructive" role="alert">{{ error }}</p>
    </div>
  </div>
</template>
