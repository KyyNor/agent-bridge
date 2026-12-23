import type { WorkspaceAgent, WorkspaceAgentDescriptor, WorkspaceScope } from '../api/types'
import { workspaceAgentLabel, workspaceAgentSupportsTerminal } from './workspaceAgents'

/** Web 工作台采用 Chrome 111 基线；未知内核保守检测必要特性。 */
const MIN_WEB_CHROMIUM_VERSION = 111

/** Web 工作台临时停用开关：保留完整代码路径，恢复时改为 true 即可。
 *  后端对应开关在 `agent_bridge/agent_workspace/web_mode.py`。
 *  仅禁用入口模式；网页终端与远程浏览器（内部复用工作台页面）保持可用。 */
export const WEB_WORKSPACE_ENABLED = false
export const WEB_WORKSPACE_DISABLED_REASON = 'Web 工作台已临时禁用，请使用网页终端或远程浏览器。'

export type WorkspaceMode = 'web' | 'terminal' | 'browser'

/** 选择页界面模式按钮的展示顺序：远程浏览器第一，网页终端第二，Web 工作台最后。 */
export const WORKSPACE_MODE_ORDER: readonly WorkspaceMode[] = ['browser', 'terminal', 'web']

/** 远程浏览器依赖 Selkies 视频流，要求浏览器处于安全上下文（HTTPS 或 localhost）。 */
export const REMOTE_BROWSER_INSECURE_CONTEXT_REASON =
  '远程浏览器通过 Selkies 视频流传输，需要 HTTPS 或 localhost 访问 Agent Bridge；当前为普通 HTTP 地址，请改用 HTTPS 地址打开。'
const LOCAL_SECURE_HOSTNAMES = new Set(['localhost', '127.0.0.1', '::1', '[::1]'])
export interface RemoteBrowserContext {
  isSecureContext: boolean
  protocol: string
  hostname: string
}
export function remoteBrowserSecurityReason(context: RemoteBrowserContext): string | null {
  if (context.isSecureContext) return null
  if (context.protocol === 'https:') return null
  if (LOCAL_SECURE_HOSTNAMES.has(context.hostname.toLowerCase())) return null
  return REMOTE_BROWSER_INSECURE_CONTEXT_REASON
}
export function currentRemoteBrowserUnavailableReason(): string | null {
  if (typeof window === 'undefined') return null
  const location = window.location
  const secure = typeof window.isSecureContext === 'boolean'
    ? window.isSecureContext
    : location?.protocol === 'https:'
  return remoteBrowserSecurityReason({
    isSecureContext: secure,
    protocol: location?.protocol || '',
    hostname: location?.hostname || '',
  })
}

/** 默认界面：远程浏览器可用时优先，安全上下文不可用时回退网页终端。
 *  Web 工作台禁用不参与默认选择；`reason` 允许调用方复用已计算好的不可用原因。 */
export function defaultWorkspaceMode(
  browserUnavailableReason: string | null = currentRemoteBrowserUnavailableReason(),
): WorkspaceMode {
  return browserUnavailableReason ? 'terminal' : 'browser'
}

export interface WorkspaceModeAvailability {
  browserAvailable: boolean
  terminalSupported: boolean
  webAvailable: boolean
}

export interface WorkspaceModeAvailabilityOptions {
  browserSecurityReason?: string | null
  webUnavailableReason?: string | null
}

type WorkspaceAgentModeDescriptor = Pick<
  WorkspaceAgentDescriptor,
  'supports_terminal' | 'supports_browser' | 'browser_available'
> & Pick<Partial<WorkspaceAgentDescriptor>, 'browser_unavailable_reason'>

/** 结合 Agent 目录项与运行环境计算各模式可用性；目录缺失时保守认为远程浏览器不可用。 */
export function workspaceAgentModeAvailability(
  agent: WorkspaceAgent,
  descriptor?: WorkspaceAgentModeDescriptor | null,
  options: WorkspaceModeAvailabilityOptions = {},
): WorkspaceModeAvailability {
  const terminalSupported = descriptor
    ? descriptor.supports_terminal !== false
    : workspaceAgentSupportsTerminal(agent)
  const browserSupported = descriptor ? descriptor.supports_browser !== false : false
  const browserSecurityReason = options.browserSecurityReason === undefined
    ? currentRemoteBrowserUnavailableReason()
    : options.browserSecurityReason
  const webUnavailableReason = options.webUnavailableReason === undefined
    ? currentWebWorkspaceUnavailableReason()
    : options.webUnavailableReason
  return {
    browserAvailable: browserSupported
      && descriptor?.browser_available !== false
      && !browserSecurityReason,
    terminalSupported,
    webAvailable: !webUnavailableReason,
  }
}

export function hasAvailableWorkspaceMode(availability: WorkspaceModeAvailability): boolean {
  return availability.browserAvailable || availability.terminalSupported || availability.webAvailable
}

/** 按当前可用性选择默认或回落界面：远程浏览器 → 网页终端 → Web 工作台 → 网页终端。 */
export function defaultWorkspaceModeForAvailability(availability: WorkspaceModeAvailability): WorkspaceMode {
  if (availability.browserAvailable) return 'browser'
  if (availability.terminalSupported) return 'terminal'
  if (availability.webAvailable) return 'web'
  return 'terminal'
}

/** 全部模式都不可用时的明确提示，避免空白或让用户进入必然报错的界面。 */
export function workspaceNoAvailableModeReason(
  agent: WorkspaceAgent,
  descriptor?: Pick<Partial<WorkspaceAgentDescriptor>, 'browser_unavailable_reason'> | null,
  options: WorkspaceModeAvailabilityOptions = {},
): string {
  const browserReason = options.browserSecurityReason
    || descriptor?.browser_unavailable_reason
    || '无法获取远程浏览器状态。'
  const webReason = options.webUnavailableReason || 'Web 工作台不可用。'
  return `当前没有可用的工作台界面：${browserReason}；${workspaceAgentLabel(agent)} 暂不支持网页终端；${webReason}`
}

/** 网页终端仅支持个人范围：终端模式下的有效范围统一收敛为 personal。 */
export function workspaceScopeForMode(scope: WorkspaceScope, mode: WorkspaceMode): WorkspaceScope {
  return mode === 'terminal' ? 'personal' : scope
}

export function parseWorkspaceMode(value: unknown): WorkspaceMode | null {
  if (value === 'terminal') return 'terminal'
  if (value === 'browser') return 'browser'
  // 显式 mode=web 仍原样返回，直达页会展示明确的停用原因。
  if (value === 'web') return 'web'
  return null
}

export function normalizeWorkspaceMode(
  value: unknown,
  availability?: WorkspaceModeAvailability,
): WorkspaceMode {
  const explicit = parseWorkspaceMode(value)
  if (explicit) return explicit
  if (availability) return defaultWorkspaceModeForAvailability(availability)
  return defaultWorkspaceMode()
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
