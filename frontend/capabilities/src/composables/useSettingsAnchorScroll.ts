import { nextTick, onMounted, watch } from 'vue'
import { useRoute } from 'vue-router'

/** 按路由 hash 定位页内锚点；`ready` 变为 true（数据加载完毕/目标分区激活）后重试。 */
export function useSettingsAnchorScroll(ready: () => boolean = () => true) {
  const route = useRoute()

  async function scrollToHash() {
    if (!ready()) return
    const id = route.hash.replace(/^#/, '')
    if (!id) return
    await nextTick()
    if (!ready()) return
    const element = document.getElementById(id)
    if (element) element.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }

  onMounted(() => { void scrollToHash() })
  watch(() => route.hash, () => { void scrollToHash() })
  watch(ready, (isReady) => { if (isReady) void scrollToHash() })
}
