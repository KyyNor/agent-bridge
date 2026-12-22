<script setup lang="ts">
export interface SettingsTabItem {
  key: string
  label: string
}

const props = withDefaults(defineProps<{
  modelValue: string
  tabs: SettingsTabItem[]
  ariaLabel?: string
}>(), {
  ariaLabel: '分区切换',
})

const emit = defineEmits<{
  'update:modelValue': [value: string]
}>()

function select(key: string) {
  if (key !== props.modelValue) emit('update:modelValue', key)
}
</script>

<template>
  <div class="max-w-full overflow-x-auto pb-0.5">
    <div
      role="tablist"
      :aria-label="ariaLabel"
      class="inline-flex h-9 items-center gap-0.5 rounded-md bg-secondary p-1"
    >
      <button
        v-for="tab in tabs"
        :key="tab.key"
        type="button"
        role="tab"
        :aria-selected="modelValue === tab.key"
        :class="[
          'inline-flex h-7 items-center whitespace-nowrap rounded-sm px-3 text-[13px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
          modelValue === tab.key
            ? 'bg-card text-foreground shadow-card'
            : 'text-muted-foreground hover:text-foreground',
        ]"
        @click="select(tab.key)"
      >
        {{ tab.label }}
      </button>
    </div>
  </div>
</template>
