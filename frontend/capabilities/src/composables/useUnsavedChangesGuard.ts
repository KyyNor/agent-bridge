import { onBeforeUnmount, onMounted } from 'vue'
import { registerRouteLeaveGuard } from '../router/guards'
import { confirm } from './useConfirm'

export interface UnsavedChangesGuardOptions {
  /** 离开确认弹窗的说明文案。 */
  message?: string
}

/** 同模块内切换 Tab / 锚点不视为离开页面。 */
export function shouldBlockNavigation(
  isDirty: boolean,
  fromModule: unknown,
  toModule: unknown,
  fromPath: string,
  toPath: string,
): boolean {
  if (!isDirty) return false
  if (fromPath === toPath) return false
  if (typeof fromModule === 'string' && fromModule && fromModule === toModule) return false
  return true
}

/**
 * 统一未保存变更保护：路由离开前确认，关闭标签页前触发浏览器原生提示。
 */
export function useUnsavedChangesGuard(isDirty: () => boolean, options: UnsavedChangesGuardOptions = {}) {
  let unregister: (() => void) | null = null

  function onBeforeUnload(event: BeforeUnloadEvent) {
    if (!isDirty()) return
    event.preventDefault()
    event.returnValue = ''
  }

  onMounted(() => {
    unregister = registerRouteLeaveGuard(async (to, from) => {
      if (!shouldBlockNavigation(
        isDirty(),
        from.meta.settingsModule,
        to.meta.settingsModule,
        from.path,
        to.path,
      )) return true
      return confirm({
        title: '离开当前页面？',
        description: options.message ?? '当前页面有未保存的修改，离开后这些修改会丢失。',
        confirmText: '离开并放弃修改',
        cancelText: '继续编辑',
        destructive: true,
      })
    })
    window.addEventListener('beforeunload', onBeforeUnload)
  })

  onBeforeUnmount(() => {
    unregister?.()
    unregister = null
    window.removeEventListener('beforeunload', onBeforeUnload)
  })
}
