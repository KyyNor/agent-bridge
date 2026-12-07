<script setup lang="ts">
import NavIcon from './NavIcon.vue'
import { useRouter } from 'vue-router'
import { ArrowUpRight } from '@lucide/vue'

/** 导航项右侧的快捷动作（正方形图标按钮），用于从侧栏直接触发一次动作。 */
export interface NavItemAction {
  /** 辅助技术朗读名称；禁用时应包含原因。 */
  label: string
  /** 悬停提示；禁用时应说明原因。 */
  title: string
  /** 状态/禁用原因；存在时经 aria-describedby 关联到按钮，供读屏读取。 */
  hint?: string
  disabled?: boolean
  onActivate: () => void
}

export interface NavItem {
  key: string
  label: string
  description?: string
  badge?: string | number
  disabled?: boolean
  action?: NavItemAction
}

export interface NavGroup {
  label?: string
  items: NavItem[]
}

defineProps<{
  navGroups: NavGroup[]
  active: string
  footer?: string
}>()

const router = useRouter()

function navigate(key: string) {
  void router.push({ name: key })
}

/** 快捷动作的读屏说明锚点：禁用按钮不可聚焦，原因经 aria-describedby 关联。 */
function navActionHintId(key: string): string {
  return `nav-action-hint-${key}`
}
</script>

<template>
  <div class="flex h-screen min-h-0 overflow-hidden">
    <!-- Sidebar -->
    <aside class="fixed top-0 left-0 bottom-0 z-50 flex w-[210px] flex-col bg-card">
      <!-- Logo -->
      <div class="px-5 pb-5 pt-6">
        <div class="flex items-center gap-2.5">
          <div class="flex h-7 w-7 items-center justify-center rounded-md bg-primary text-xs font-bold text-primary-foreground">
            智
          </div>
          <span class="text-sm font-semibold text-foreground tracking-tight">智能中枢</span>
        </div>
      </div>

      <!-- Navigation -->
      <nav class="flex-1 overflow-y-auto px-3">
        <div v-for="group in navGroups" :key="group.label" class="mb-4">
          <div v-if="group.label" class="px-2 pb-1 text-[11px] font-medium text-muted-foreground/50">
            {{ group.label }}
          </div>
          <div class="space-y-0.5">
            <div
              v-for="item in group.items"
              :key="item.key"
              class="flex items-center gap-1"
            >
              <button
                :disabled="item.disabled"
                :class="[
                  'flex min-w-0 flex-1 items-center gap-2.5 rounded-lg px-3 py-[7px] text-[13px] transition-colors',
                  item.disabled
                    ? 'cursor-default text-muted-foreground/30'
                    : active === item.key
                      ? 'bg-primary/8 text-primary font-medium'
                      : 'text-muted-foreground hover:bg-muted hover:text-foreground'
                ]"
                @click="!item.disabled && navigate(item.key)"
              >
                <NavIcon :name="item.key" />
                <span class="truncate">{{ item.label }}</span>
                <span
                  v-if="item.badge"
                  :class="[
                    'ml-auto rounded-full px-1.5 py-px text-[10px] font-semibold',
                    active === item.key
                      ? 'bg-primary/10 text-primary'
                      : 'bg-muted text-muted-foreground'
                  ]"
                >{{ item.badge }}</span>
              </button>
              <span v-if="item.action" class="inline-flex shrink-0" :title="item.action.title">
                <button
                  type="button"
                  class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-border/70 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:border-border/40 disabled:text-muted-foreground/30 disabled:hover:bg-transparent disabled:hover:text-muted-foreground/30"
                  :disabled="item.action.disabled"
                  :aria-label="item.action.label"
                  :aria-describedby="item.action.hint ? navActionHintId(item.key) : undefined"
                  @click="item.action.onActivate()"
                >
                  <ArrowUpRight :size="15" aria-hidden="true" />
                </button>
              </span>
              <span
                v-if="item.action?.hint"
                :id="navActionHintId(item.key)"
                class="sr-only"
              >{{ item.action.hint }}</span>
            </div>
          </div>
        </div>
      </nav>

      <!-- Footer -->
      <div class="space-y-3 px-5 py-4">
        <slot name="footer" />
        <div class="text-[11px] text-muted-foreground/40">{{ footer || 'v0.1.0' }}</div>
      </div>
    </aside>

    <!-- Main Content -->
    <div class="ml-[210px] flex h-screen min-h-0 min-w-0 flex-1 flex-col">
      <slot />
    </div>
  </div>
</template>
