<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Settings } from '@lucide/vue'
import { api } from '@/api/client'
import type { WorkspaceBrowserResolution, WorkspaceBrowserRuntimeLocation } from '@/api/types'
import {
  BROWSER_RESOLUTION_OPTIONS,
  DEFAULT_BROWSER_RESOLUTION,
  browserResolutionLabel,
  normalizeBrowserResolution,
} from '@/lib/workspaceBrowserResolution'
import {
  BROWSER_RUNTIME_LOCATION_OPTIONS,
  DEFAULT_BROWSER_RUNTIME_LOCATION,
  browserRuntimeLocationLabel,
  normalizeBrowserRuntimeLocation,
} from '@/lib/workspaceBrowserLocation'

const props = defineProps<{
  label: string
  active: boolean
  disabled: boolean
  describedBy?: string
}>()

const emit = defineEmits<{ select: [] }>()

const root = ref<HTMLElement | null>(null)
const open = ref(false)
const dialogPosition = ref({ top: 0, left: 0 })
const resolution = ref<WorkspaceBrowserResolution>(DEFAULT_BROWSER_RESOLUTION)
const runtimeLocation = ref<WorkspaceBrowserRuntimeLocation>(DEFAULT_BROWSER_RUNTIME_LOCATION)
const remoteConfigured = ref(false)
const remoteUnavailableReason = ref('')
const saving = ref(false)
const message = ref('')
const error = ref('')

const currentLabel = computed(() => browserResolutionLabel(resolution.value))
const currentLocationLabel = computed(() => browserRuntimeLocationLabel(runtimeLocation.value))
const remoteReasonText = computed(
  () => remoteUnavailableReason.value || '管理员尚未配置远程容器运行时',
)

async function loadPreferences() {
  try {
    const preferences = await api.getBrowserPreferences()
    resolution.value = normalizeBrowserResolution(preferences.resolution)
    runtimeLocation.value = normalizeBrowserRuntimeLocation(preferences.runtime_location)
    remoteConfigured.value = Boolean(preferences.remote_configured)
    remoteUnavailableReason.value = preferences.remote_unavailable_reason || ''
  } catch {
    resolution.value = DEFAULT_BROWSER_RESOLUTION
    runtimeLocation.value = DEFAULT_BROWSER_RUNTIME_LOCATION
    remoteConfigured.value = false
    remoteUnavailableReason.value = ''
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
    const saved = await api.saveBrowserPreferences({ resolution: value })
    resolution.value = normalizeBrowserResolution(saved.resolution)
    message.value = '已保存，下次启动远程浏览器时生效（将重建该用户的浏览器容器）'
  } catch (e: any) {
    resolution.value = previous
    error.value = e?.message || '保存分辨率偏好失败'
  } finally {
    saving.value = false
  }
}

async function selectRuntimeLocation(value: WorkspaceBrowserRuntimeLocation) {
  if (saving.value || value === runtimeLocation.value) return
  if (value === 'remote' && !remoteConfigured.value) return
  const previous = runtimeLocation.value
  runtimeLocation.value = value
  saving.value = true
  message.value = ''
  error.value = ''
  try {
    const saved = await api.saveBrowserPreferences({ runtime_location: value })
    runtimeLocation.value = normalizeBrowserRuntimeLocation(saved.runtime_location)
    remoteConfigured.value = Boolean(saved.remote_configured)
    remoteUnavailableReason.value = saved.remote_unavailable_reason || ''
    message.value = '已保存，下次启动远程浏览器时生效（将停止旧容器并按新运行位置重建，不迁移容器数据）'
  } catch (e: any) {
    runtimeLocation.value = previous
    error.value = e?.message || '保存运行位置偏好失败'
  } finally {
    saving.value = false
  }
}

function updateDialogPosition() {
  if (!root.value) return
  const rect = root.value.getBoundingClientRect()
  const width = Math.min(384, Math.max(280, window.innerWidth - 32))
  const left = Math.min(Math.max(8, rect.left), Math.max(8, window.innerWidth - width - 8))
  dialogPosition.value = { top: rect.bottom + 8, left }
}

function toggleOpen() {
  if (!open.value) updateDialogPosition()
  open.value = !open.value
}

function onPointerDown(event: MouseEvent) {
  if (!open.value) return
  if (root.value && !root.value.contains(event.target as Node)) open.value = false
}

function onKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && open.value) open.value = false
}

function onViewportChange() {
  if (open.value) updateDialogPosition()
}

onMounted(() => {
  document.addEventListener('mousedown', onPointerDown)
  document.addEventListener('keydown', onKeydown)
  window.addEventListener('resize', onViewportChange)
  window.addEventListener('scroll', onViewportChange, true)
  void loadPreferences()
})

onBeforeUnmount(() => {
  document.removeEventListener('mousedown', onPointerDown)
  document.removeEventListener('keydown', onKeydown)
  window.removeEventListener('resize', onViewportChange)
  window.removeEventListener('scroll', onViewportChange, true)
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
        :title="`远程浏览器设置 · 当前运行位置：${currentLocationLabel} · 分辨率：${currentLabel}`"
        @click="toggleOpen"
      >
        <Settings :size="14" aria-hidden="true" />
      </button>
    </div>

    <div
      v-if="open"
      role="dialog"
      aria-label="远程浏览器设置"
      class="fixed z-50 max-h-[calc(100vh-1rem)] w-96 max-w-[calc(100vw-2rem)] overflow-y-auto rounded-lg border border-border bg-popover p-3 text-popover-foreground shadow-lg"
      :style="{ top: `${dialogPosition.top}px`, left: `${dialogPosition.left}px` }"
    >
      <div class="flex items-center justify-between gap-2">
        <p class="text-sm font-medium">运行位置</p>
        <span class="rounded-full bg-muted px-2 py-px text-[11px] text-muted-foreground">{{ currentLocationLabel }}</span>
      </div>
      <p class="mt-0.5 text-xs text-muted-foreground">按当前账号保存，跨设备生效；只影响你自己的浏览器容器。</p>

      <div role="radiogroup" aria-label="运行位置" class="mt-2 space-y-1.5">
        <label
          v-for="option in BROWSER_RUNTIME_LOCATION_OPTIONS"
          :key="option.value"
          class="flex items-start gap-2 rounded-md border px-2.5 py-2 transition-colors"
          :class="[
            runtimeLocation === option.value
              ? 'border-primary/40 bg-primary/5'
              : 'border-border hover:bg-muted/50',
            option.value === 'remote' && !remoteConfigured ? 'cursor-not-allowed opacity-60' : 'cursor-pointer',
          ]"
        >
          <input
            type="radio"
            name="workspace-browser-runtime-location"
            class="mt-0.5 h-4 w-4 accent-primary"
            :value="option.value"
            :checked="runtimeLocation === option.value"
            :disabled="saving || (option.value === 'remote' && !remoteConfigured)"
            @change="selectRuntimeLocation(option.value)"
          >
          <span class="min-w-0">
            <span class="flex items-center gap-1.5 text-sm font-medium">
              {{ option.label }}
              <span v-if="option.isDefault" class="rounded-full bg-muted px-1.5 py-px text-[10px] font-normal text-muted-foreground">默认</span>
            </span>
            <span class="mt-0.5 block text-xs text-muted-foreground">{{ option.description }}</span>
            <span
              v-if="option.value === 'remote' && !remoteConfigured"
              class="mt-1 block text-xs text-warning-soft-fg"
            >{{ remoteReasonText }}</span>
          </span>
        </label>
      </div>

      <div class="mt-3 flex items-center justify-between gap-2 border-t border-border pt-3">
        <p class="text-sm font-medium">分辨率</p>
        <span class="rounded-full bg-muted px-2 py-px text-[11px] text-muted-foreground">{{ currentLabel }}</span>
      </div>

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

      <p v-if="runtimeLocation === 'remote' && !remoteConfigured" class="mt-2 text-xs text-warning-soft-fg">
        远程容器运行时配置不完整，当前保持本地运行；请让管理员补全远程配置或改回本地。
      </p>
      <p class="mt-2 text-xs leading-relaxed text-muted-foreground">
        运行位置与分辨率均在下次启动远程浏览器时生效；若容器正在运行，会先停止旧容器并按新配置重建，不迁移容器数据（/config 按运行位置独立保存）。远程运行时阶段 A 仅支持 CPU 软件编码。
      </p>
      <p v-if="saving" class="mt-1 text-xs text-muted-foreground" role="status">保存中...</p>
      <p v-else-if="message" class="mt-1 text-xs text-success" role="status">{{ message }}</p>
      <p v-if="error" class="mt-1 text-xs text-destructive" role="alert">{{ error }}</p>
    </div>
  </div>
</template>
