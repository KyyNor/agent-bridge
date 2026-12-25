import type { WorkspaceAgent, WorkspaceAgentDescriptor, WorkspaceScope } from '../api/types'
import { workspaceAgentLabel, workspaceAgentSupportsTerminal } from './workspaceAgents'

/** Web 工作台采用 Chrome 111 基线；未知内核保守检测必要特性。 */
const MIN_WEB_CHROMIUM_VERSION = 111

/** Web 工作台总开关：UA 守门由后端与前端一致执行；显式改为 false 仍可一键禁用。 */
export const WEB_WORKSPACE_ENABLED = true
export const WEB_WORKSPACE_DISABLED_REASON = 'Web 工作台已临时禁用，请使用网页终端或远程浏览器。'

/** 隔离客户端专属 User-Agent 标识；远程浏览器容器内 Chromium 也注入同一标识。 */
export const ISOLATED_CLIENT_UA_PREFIX = 'AgentBridgeClient/'
export const ISOLATED_CLIENT_UA_TOKEN = 'AgentBridgeClient/1.0'
export const WEB_WORKSPACE_CLIENT_REQUIRED_REASON =
  'Web 工作台需在专用隔离客户端中打开；点击下方按钮复制一次性直达链接，切换到隔离客户端即可自动打开（也可在客户端内按 Ctrl+V 粘贴）。'

const ISOLATED_CLIENT_UA_PATTERN = /(?:^|[^A-Za-z0-9._/-])AgentBridgeClient\/\d+(?:\.\d+)*(?![A-Za-z0-9._-])/

export type WorkspaceMode = 'web' | 'terminal' | 'browser'

/** 选择页界面模式按钮的展示顺序：远程浏览器第一，网页终端第二，Web 工作台最后。 */
export const WORKSPACE_MODE_ORDER: readonly WorkspaceMode[] = ['browser', 'terminal', 'web']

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

/** 远程浏览器已支持纯 HTTP：代理层会改写 Selkies 预检脚本回落到 jpeg 编码器，
 *  容器内 Chromium 也显式放行内部访问 origin，因此客户端不再要求安全上下文。
 *  保留 helper 形状供入口与直达页统一判定（当前恒返回 null）。 */
export interface RemoteBrowserContext {
  isSecureContext: boolean
  protocol: string
  hostname: string
}
export function remoteBrowserSecurityReason(_context: RemoteBrowserContext): string | null {
  return null
}
export function currentRemoteBrowserUnavailableReason(): string | null {
  return null
}

/** 默认界面：隔离客户端内原生 Web 优先；普通浏览器保持远程浏览器优先，不可用回落网页终端。 */
export function defaultWorkspaceMode(
  browserUnavailableReason: string | null = currentRemoteBrowserUnavailableReason(),
  isolatedClient: boolean = isRunningInIsolatedClient(),
): WorkspaceMode {
  if (isolatedClient && currentWebWorkspaceUnavailableReason() === null) return 'web'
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

/** 按当前可用性选择默认或回落界面。
 *  隔离客户端内原生 Web 优先；普通浏览器优先远程浏览器 → 网页终端，两者均不可用且
 *  Web 卡片可用时回落到 Web（入口页展示「复制隔离客户端链接」，避免落到不可用的终端）。 */
export function defaultWorkspaceModeForAvailability(
  availability: WorkspaceModeAvailability,
  isolatedClient: boolean = isRunningInIsolatedClient(),
): WorkspaceMode {
  if (isolatedClient && availability.webAvailable) return 'web'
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
 *  普通浏览器不直开 Web，返回 null 让入口可选中并改为复制直达链接；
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
