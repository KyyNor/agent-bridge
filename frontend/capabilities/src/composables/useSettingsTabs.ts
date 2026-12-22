import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'

/** 设置子页的 Tab 状态与 `?tab=` 查询参数同步，支持搜索直达指定分区。 */
export function useSettingsTabs<T extends string>(tabs: readonly T[], fallback: T) {
  const route = useRoute()
  const router = useRouter()
  const activeTab = computed<T>(() => {
    const value = typeof route.query.tab === 'string' ? route.query.tab : ''
    return (tabs as readonly string[]).includes(value) ? value as T : fallback
  })

  function setTab(tab: T) {
    const query = { ...route.query }
    if (tab === fallback) delete query.tab
    else query.tab = tab
    void router.replace({ query, hash: '' })
  }

  return { activeTab, setTab }
}
