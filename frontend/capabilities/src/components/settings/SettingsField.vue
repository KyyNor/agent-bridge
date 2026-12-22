<script setup lang="ts">
withDefaults(defineProps<{
  label: string
  hint?: string
  error?: string
  forId?: string
  optional?: boolean
}>(), {
  hint: '',
  error: '',
  forId: '',
  optional: false,
})
</script>

<template>
  <div class="grid gap-1.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:items-start sm:gap-4">
    <label
      v-if="forId"
      :for="forId"
      class="text-sm text-foreground sm:pt-1.5"
    >
      {{ label }}
      <span v-if="optional" class="text-xs text-muted-foreground">(可选)</span>
      <slot name="suffix" />
    </label>
    <div v-else class="text-sm text-foreground sm:pt-1.5">
      {{ label }}
      <span v-if="optional" class="text-xs text-muted-foreground">(可选)</span>
      <slot name="suffix" />
    </div>
    <div class="min-w-0">
      <slot />
      <p v-if="error" role="alert" class="mt-1 text-xs text-destructive">{{ error }}</p>
      <div v-if="hint || $slots.hint" class="mt-1 text-xs leading-relaxed text-muted-foreground">
        <slot name="hint">{{ hint }}</slot>
      </div>
    </div>
  </div>
</template>
