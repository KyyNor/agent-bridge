import type { WorkspaceAgent, WorkspaceScope } from '../api/types'
import { workspaceAgentLabel } from './workspaceAgents'

/** Web 工作台采用 Chrome 111 基线；未知内核保守检测必要特性。 */
const MIN_WEB_CHROMIUM_VERSION = 111

/** Web 工作台总开关：UA 守门由后端与前端一致执行；显式改为 false 仍可一键禁用。 */
export const WEB_WORKSPACE_ENABLED = true
export const WEB_WORKSPACE_DISABLED_REASON = 'Web 工作台已临时禁用，可用时请使用个人网页终端。'

/** 隔离客户端专属 User-Agent 标识。 */
export const ISOLATED_CLIENT_UA_PREFIX = 'AgentBridgeClient/'
export const ISOLATED_CLIENT_UA_TOKEN = 'AgentBridgeClient/1.0'
export const WEB_WORKSPACE_CLIENT_REQUIRED_REASON =
  'Web 工作台需在专用隔离客户端中打开；点击下方按钮复制一次性直达链接，切换到隔离客户端即可自动打开（也可在客户端内按 Ctrl+V 粘贴）。'

const ISOLATED_CLIENT_UA_PATTERN = /(?:^|[^A-Za-z0-9._/-])AgentBridgeClient\/\d+(?:\.\d+)*(?![A-Za-z0-9._-])/

export type WorkspaceMode = 'web' | 'terminal'

export const WORKSPACE_MODE_ORDER: readonly WorkspaceMode[] = ['web', 'terminal']

function currentUserAgent(): string {
  return typeof navigator !== 'undefined' && typeof navigator.userAgent === 'string'
    ? navigator.userAgent
    : ''
}

/** 大小写敏感，标识前后必须是边界或分隔符，避免误匹配其它 UA 文本。 */
export function isIsolatedClientUserAgent(userAgent: string | null | undefined): boolean {
  return typeof userAgent === 'string' && ISOLATED_CLIENT_UA_PATTERN.test(userAgent)
}

export function isRunningInIsolatedClient(): boolean {
  return isIsolatedClientUserAgent(currentUserAgent())
}

/** 普通浏览器需要复制直达链接到隔离客户端；隔离客户端内返回 null。 */
export function currentWebWorkspaceClientRequirementReason(
  userAgent: string = currentUserAgent(),
): string | null {
  return isIsolatedClientUserAgent(userAgent) ? null : WEB_WORKSPACE_CLIENT_REQUIRED_REASON
}

export interface WorkspaceModeAvailability {
  terminalSupported: boolean
  webAvailable: boolean
}

export function hasAvailableWorkspaceMode(availability: WorkspaceModeAvailability, scope: WorkspaceScope): boolean {
  return availability.webAvailable || (scope === 'personal' && availability.terminalSupported)
}

export function defaultWorkspaceModeForAvailability(
  availability: WorkspaceModeAvailability,
  isolatedClient: boolean,
  scope: WorkspaceScope,
): WorkspaceMode {
  if ((isolatedClient || scope === 'shared') && availability.webAvailable) return 'web'
  if (scope === 'personal' && availability.terminalSupported) return 'terminal'
  if (availability.webAvailable) return 'web'
  return 'terminal'
}

/** 全部模式都不可用时的明确提示，避免空白或让用户进入必然报错的界面。 */
export function workspaceNoAvailableModeReason(
  agent: WorkspaceAgent,
  scope: WorkspaceScope,
  webReason: string,
): string {
  const terminalReason = scope === 'shared' ? '网页终端仅支持个人范围。' : `${workspaceAgentLabel(agent)} 暂不支持网页终端。`
  return `当前没有可用的工作台界面：${terminalReason}${webReason}`
}

/** 网页终端仅支持个人范围：终端模式下的有效范围统一收敛为 personal。 */
export function workspaceScopeForMode(scope: WorkspaceScope, mode: WorkspaceMode): WorkspaceScope {
  return mode === 'terminal' ? 'personal' : scope
}

export function parseWorkspaceMode(value: unknown): WorkspaceMode | null {
  if (value === 'terminal') return 'terminal'
  if (value === 'web') return 'web'
  return null
}

export interface WebWorkspaceFeatureFlags {
  hasOwn: boolean
  clone: boolean
  colorMix: boolean
}

function currentWebWorkspaceFeatures(): WebWorkspaceFeatureFlags {
  return {
    hasOwn: typeof Object !== 'undefined' && 'hasOwn' in Object,
    clone: typeof structuredClone === 'function',
    colorMix: typeof CSS !== 'undefined' && CSS.supports('color', 'color-mix' + '(in srgb, red, blue)'),
  }
}

export function webWorkspaceUnavailableReason(
  ua: string,
  features: WebWorkspaceFeatureFlags,
): string | null {
  const chrome = /(?:Chrome|Chromium)\/(\d+)/.exec(ua)
  if (chrome && Number(chrome[1]) < MIN_WEB_CHROMIUM_VERSION) {
    return `浏览器内核版本低于 Chrome ${MIN_WEB_CHROMIUM_VERSION}，无法使用 Web 模式。`
  }
  if (!features.hasOwn || !features.clone || !features.colorMix) {
    return '浏览器缺少所需功能，无法使用 Web 模式。'
  }
  return null
}

/** Web 工作台硬不可用原因。
 *  普通浏览器可选中 Web 卡片并复制直达链接；
 *  隔离客户端内才执行内核与特性检查，不可用时返回明确原因。 */
export function currentWebWorkspaceUnavailableReason(
  userAgent: string = currentUserAgent(),
  features: WebWorkspaceFeatureFlags = currentWebWorkspaceFeatures(),
): string | null {
  if (!WEB_WORKSPACE_ENABLED) return WEB_WORKSPACE_DISABLED_REASON
  if (!isIsolatedClientUserAgent(userAgent)) return null
  return webWorkspaceUnavailableReason(userAgent, features)
}

/** 直达页自动进入 Web 工作台的可用性：普通浏览器无法直开，返回需使用隔离客户端的说明。 */
export function currentWebWorkspaceDirectUnavailableReason(
  userAgent: string = currentUserAgent(),
  features: WebWorkspaceFeatureFlags = currentWebWorkspaceFeatures(),
): string | null {
  if (!WEB_WORKSPACE_ENABLED) return WEB_WORKSPACE_DISABLED_REASON
  if (!isIsolatedClientUserAgent(userAgent)) return WEB_WORKSPACE_CLIENT_REQUIRED_REASON
  return webWorkspaceUnavailableReason(userAgent, features)
}
