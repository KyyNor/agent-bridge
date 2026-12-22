<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, RouterView, useRoute, useRouter } from 'vue-router'
import { Search, X } from '@lucide/vue'
import {
  SETTINGS_MODULES,
  SETTINGS_RAIL_GROUPS,
  searchSettingsItems,
  settingsModuleById,
  settingsSearchLocation,
  type SettingsModuleId,
  type SettingsSearchItem,
} from '@/lib/settingsCatalog'
import SettingsModuleIcon from '@/components/settings/SettingsModuleIcon.vue'

const route = useRoute()
const router = useRouter()

const activeModule = computed<SettingsModuleId>(() => {
  const fromMeta = route.meta.settingsModule
  if (typeof fromMeta === 'string' && SETTINGS_MODULES.some(module => module.id === fromMeta)) {
    return fromMeta as SettingsModuleId
  }
  const matched = SETTINGS_MODULES.find(module => module.routeName === route.name)
  return matched?.id ?? 'overview'
})

const railGroups = computed(() => SETTINGS_RAIL_GROUPS.map(group => ({
  label: group.label,
  modules: group.ids.map(settingsModuleById),
})))

const searchQuery = ref('')
const searchFocused = ref(false)
const searchContainer = ref<HTMLElement | null>(null)
const searchInput = ref<HTMLInputElement | null>(null)
const searchResults = computed(() => searchSettingsItems(searchQuery.value, 10))
const showSearchResults = computed(() => searchFocused.value && searchQuery.value.trim().length > 0)

function chooseResult(item: SettingsSearchItem) {
  searchQuery.value = ''
  searchFocused.value = false
  searchInput.value?.blur()
  void router.push(settingsSearchLocation(item))
}

function onSearchFocusOut(event: FocusEvent) {
  const next = event.relatedTarget as Node | null
  if (next && searchContainer.value?.contains(next)) return
  searchFocused.value = false
}

function clearSearch() {
  searchQuery.value = ''
  searchInput.value?.focus()
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false
  const tag = target.tagName
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable
}

function onGlobalKeydown(event: KeyboardEvent) {
  if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return
  if (event.key === '/' && !isEditableTarget(event.target)) {
    event.preventDefault()
    searchInput.value?.focus()
    searchFocused.value = true
  }
}

function scrollToRouteHash() {
  const id = route.hash.replace(/^#/, '')
  if (!id) return
  void nextTick(() => {
    const element = document.getElementById(id)
    if (element) element.scrollIntoView({ behavior: 'smooth', block: 'start' })
  })
}

watch(() => route.fullPath, scrollToRouteHash)
onMounted(() => {
  window.addEventListener('keydown', onGlobalKeydown)
  scrollToRouteHash()
})
onBeforeUnmount(() => window.removeEventListener('keydown', onGlobalKeydown))
</script>

<template>
  <div class="flex flex-col gap-5 lg:flex-row lg:items-start">
    <aside
      class="min-w-0 rounded-lg border border-border bg-card p-3 lg:sticky lg:top-0 lg:w-[238px] lg:shrink-0 lg:p-4"
      aria-label="系统设置导航"
    >
      <div class="hidden lg:block">
        <div class="text-sm font-semibold text-foreground">系统设置</div>
        <p class="mt-1 text-xs leading-relaxed text-muted-foreground">
          按模块管理运行、模型、知识与权限；支持搜索与深链。
        </p>
      </div>

      <div
        ref="searchContainer"
        class="relative lg:mt-3"
        @focusin="searchFocused = true"
        @focusout="onSearchFocusOut"
      >
        <div class="flex h-8 items-center gap-2 rounded-md border border-input bg-background px-2.5 focus-within:border-ring focus-within:ring-2 focus-within:ring-ring/50">
          <Search :size="14" class="shrink-0 text-muted-foreground" aria-hidden="true" />
          <input
            ref="searchInput"
            v-model="searchQuery"
            type="search"
            role="combobox"
            class="h-full min-w-0 flex-1 bg-transparent text-sm outline-none placeholder:text-placeholder"
            placeholder="搜索配置项…"
            aria-label="搜索配置项"
            aria-controls="settings-search-results"
            aria-haspopup="listbox"
            :aria-expanded="showSearchResults"
            aria-autocomplete="list"
            autocomplete="off"
            @keydown.esc="searchQuery = ''; searchFocused = false; searchInput?.blur()"
          >
          <button
            v-if="searchQuery"
            type="button"
            class="flex h-5 w-5 shrink-0 items-center justify-center rounded-sm text-muted-foreground hover:bg-muted hover:text-foreground"
            aria-label="清空搜索"
            @click="clearSearch"
          >
            <X :size="13" />
          </button>
          <span v-else class="hidden shrink-0 rounded-sm border border-border px-1 text-[10px] text-muted-foreground lg:inline">/</span>
        </div>

        <div
          v-if="showSearchResults"
          id="settings-search-results"
          role="listbox"
          aria-label="配置项搜索结果"
          class="absolute left-0 right-0 top-full z-30 mt-1 max-h-[60vh] overflow-y-auto rounded-lg border border-border bg-popover p-1 shadow-pop"
        >
          <button
            v-for="item in searchResults"
            :key="`${item.module}-${item.anchor || 'root'}-${item.title}`"
            type="button"
            role="option"
            class="flex w-full flex-col items-start gap-0.5 rounded-md px-2.5 py-2 text-left hover:bg-muted focus-visible:bg-muted focus-visible:outline-none"
            @click="chooseResult(item)"
          >
            <span class="flex w-full flex-wrap items-center justify-between gap-2">
              <span class="text-xs font-medium text-foreground">{{ item.title }}</span>
              <span class="text-[10px] text-muted-foreground">{{ settingsModuleById(item.module).title }}</span>
            </span>
            <span class="text-[11px] text-muted-foreground">{{ item.subtitle }}</span>
          </button>
          <p v-if="searchResults.length === 0" class="px-2.5 py-3 text-xs text-muted-foreground">
            没有匹配的配置项
          </p>
        </div>
      </div>

      <nav
        class="mt-3 flex gap-2 overflow-x-auto pb-1 lg:mt-4 lg:flex-col lg:gap-4 lg:overflow-visible lg:pb-0"
        aria-label="系统设置模块"
      >
        <div v-for="group in railGroups" :key="group.label" class="flex shrink-0 gap-1 lg:flex-col lg:gap-0.5">
          <div class="hidden px-2 pb-1 text-[11px] font-medium text-muted-foreground/70 lg:block">
            {{ group.label }}
          </div>
          <RouterLink
            v-for="module in group.modules"
            :key="module.id"
            :to="{ name: module.routeName }"
            :aria-current="activeModule === module.id ? 'page' : undefined"
            :class="[
              'flex shrink-0 items-center gap-2 whitespace-nowrap rounded-md px-2.5 py-1.5 text-[13px] transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring lg:mx-0 lg:w-full lg:shrink',
              activeModule === module.id
                ? 'bg-accent font-medium text-accent-foreground'
                : 'text-muted-foreground hover:bg-muted hover:text-foreground',
            ]"
          >
            <SettingsModuleIcon :name="module.icon" :size="15" />
            <span class="truncate">{{ module.title }}</span>
          </RouterLink>
        </div>
      </nav>
    </aside>

    <main class="min-w-0 flex-1">
      <RouterView />
    </main>
  </div>
</template>
