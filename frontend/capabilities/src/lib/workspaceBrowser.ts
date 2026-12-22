/** Web 工作台采用 Chrome 111 基线；未知内核保守检测必要特性。 */
const MIN_WEB_CHROMIUM_VERSION = 111

/** Web 工作台临时停用开关：保留完整代码路径，恢复时改为 true 即可。
 *  后端对应开关在 `agent_bridge/agent_workspace/web_mode.py`。
 *  仅禁用入口模式；网页终端与远程浏览器（内部复用工作台页面）保持可用。 */
export const WEB_WORKSPACE_ENABLED = false
export const WEB_WORKSPACE_DISABLED_REASON = 'Web 工作台已临时禁用，请使用网页终端或远程浏览器。'

export type WorkspaceMode = 'web' | 'terminal' | 'browser'
export function normalizeWorkspaceMode(value: unknown): WorkspaceMode {
  if (value === 'terminal') return 'terminal'
  if (value === 'browser') return 'browser'
  // 显式 mode=web 仍原样返回，直达页会展示明确的停用原因。
  if (value === 'web') return 'web'
  return WEB_WORKSPACE_ENABLED ? 'web' : 'terminal'
}
export function webWorkspaceUnavailableReason(ua: string, features: { hasOwn: boolean; clone: boolean; colorMix: boolean }): string | null {
  const chrome = /(?:Chrome|Chromium)\/(\d+)/.exec(ua)
  if (chrome && Number(chrome[1]) < MIN_WEB_CHROMIUM_VERSION) {
    return `浏览器内核版本低于 Chrome ${MIN_WEB_CHROMIUM_VERSION}，无法使用 Web 模式。`
  }
  if (!features.hasOwn || !features.clone || !features.colorMix) {
    return '浏览器缺少所需功能，无法使用 Web 模式。'
  }
  return null
}
export function currentWebWorkspaceUnavailableReason(): string | null {
  if (!WEB_WORKSPACE_ENABLED) return WEB_WORKSPACE_DISABLED_REASON
  return webWorkspaceUnavailableReason(navigator.userAgent, {
    hasOwn: 'hasOwn' in Object,
    clone: typeof structuredClone === 'function',
    colorMix: typeof CSS !== 'undefined' && CSS.supports('color', 'color-mix' + '(in srgb, red, blue)'),
  })
}
