<script lang="ts">
export interface SettingsSaveBarAction {
  key: string
  /** 保存按钮文案，例如「保存运行配置」。 */
  label: string
  dirty?: boolean
  saving?: boolean
  disabled?: boolean
  error?: string
  success?: string
  onSave: () => void | Promise<unknown>
}
</script>

<script setup lang="ts">
import { computed } from 'vue'
import { Button } from '@/components/ui/button'

const props = withDefaults(defineProps<{
  actions: SettingsSaveBarAction[]
  /** 当前模块未保存字段数；省略时按未保存的表单数统计。 */
  dirtyCount?: number
  hint?: string
}>(), {
  dirtyCount: undefined,
  hint: '',
})

const visible = computed(() => props.actions.some(action =>
  action.dirty || action.saving || Boolean(action.error) || Boolean(action.success),
))
const pendingActions = computed(() => props.actions.filter(action => action.dirty || action.saving))
const saving = computed(() => props.actions.some(action => action.saving))
const dirtyCountLabel = computed(() => props.dirtyCount ?? pendingActions.value.filter(action => action.dirty).length)
const errors = computed(() => [...new Set(props.actions.map(action => action.error).filter(Boolean))].join('；'))
const successes = computed(() => [...new Set(
  props.actions
    .filter(action => !action.dirty && !action.saving)
    .map(action => action.success)
    .filter(Boolean),
)].join('；'))
</script>

<template>
  <div v-if="visible" class="sticky bottom-0 z-20 -mx-1">
    <div class="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-card/95 px-4 py-3 shadow-pop backdrop-blur-xs">
      <div class="min-w-0 flex-1 space-y-1" aria-live="polite">
        <div class="flex flex-wrap items-center gap-2 text-xs">
          <span v-if="saving" class="font-medium text-muted-foreground" role="status">保存中…</span>
          <span v-else-if="dirtyCountLabel > 0" class="inline-flex items-center gap-1.5 font-medium text-foreground">
            <span class="h-1.5 w-1.5 rounded-full bg-warning" aria-hidden="true" />
            {{ dirtyCountLabel }} 项未保存修改
          </span>
          <span v-if="errors" class="text-destructive" role="alert">{{ errors }}</span>
          <span v-else-if="successes" class="text-success" role="status">{{ successes }}</span>
        </div>
        <p v-if="hint" class="text-[11px] text-muted-foreground">{{ hint }}</p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <Button
          v-for="action in pendingActions"
          :key="action.key"
          :disabled="action.saving || action.disabled"
          @click="action.onSave()"
        >
          {{ action.saving ? '保存中...' : action.label }}
        </Button>
      </div>
    </div>
  </div>
</template>
