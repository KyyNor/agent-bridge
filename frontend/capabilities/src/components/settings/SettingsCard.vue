<script setup lang="ts">
import { Card, CardContent } from '@/components/ui/card'

withDefaults(defineProps<{
  title?: string
  description?: string
  anchor?: string
  tone?: 'default' | 'danger' | 'warning'
}>(), {
  title: '',
  description: '',
  anchor: '',
  tone: 'default',
})
</script>

<template>
  <Card
    :id="anchor || undefined"
    class="scroll-mt-4"
    :class="{
      'ring-destructive/20': tone === 'danger',
      'ring-warning/30': tone === 'warning',
    }"
  >
    <CardContent class="space-y-4 p-5">
      <div
        v-if="title || $slots.actions || $slots.badge"
        class="flex flex-wrap items-start justify-between gap-3"
      >
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2">
            <h2 class="text-sm font-semibold text-foreground">{{ title }}</h2>
            <slot name="badge" />
          </div>
          <p v-if="description" class="mt-1 max-w-3xl text-xs leading-relaxed text-muted-foreground">
            {{ description }}
          </p>
        </div>
        <div v-if="$slots.actions" class="ml-auto flex shrink-0 flex-wrap items-center gap-2">
          <slot name="actions" />
        </div>
      </div>
      <slot />
    </CardContent>
  </Card>
</template>
