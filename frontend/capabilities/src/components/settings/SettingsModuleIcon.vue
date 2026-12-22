<script setup lang="ts">
import { computed } from 'vue'
import {
  AppWindow,
  Archive,
  BookOpen,
  Brain,
  Clock,
  LayoutGrid,
  Server,
  Shield,
  SlidersHorizontal,
  Users,
} from '@lucide/vue'
import type { SettingsModuleIconName } from '@/lib/settingsCatalog'

const props = withDefaults(defineProps<{
  name: SettingsModuleIconName
  size?: number
}>(), { size: 16 })

const icons: Record<SettingsModuleIconName, unknown> = {
  grid: LayoutGrid,
  shield: Shield,
  sliders: SlidersHorizontal,
  app: AppWindow,
  book: BookOpen,
  brain: Brain,
  clock: Clock,
  archive: Archive,
  gateway: Server,
  users: Users,
}

const icon = computed(() => icons[props.name])
</script>

<template>
  <component :is="icon" :size="size" :stroke-width="1.75" aria-hidden="true" class="shrink-0" />
</template>
