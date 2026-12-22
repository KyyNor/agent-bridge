/**
 * Agent 工作台「进入」动作的共用实现。
 *
 * 选择页的「进入 …」按钮与侧栏「Agent 工作台」右侧的快捷按钮必须用同一套参数拼接与
 * 打开方式（新标签页、``noopener``），避免两处各自维护 query 字段。历史选择只从浏览器
 * 记忆读取；没有记忆时快捷入口保持禁用，不跳到选择页、也不启动 Runtime。
 */

import type { Router } from 'vue-router'
import type { WorkspaceAgent, WorkspaceScope } from '../api/types'
import { currentWebWorkspaceUnavailableReason, type WorkspaceMode } from './workspaceBrowser'
import { hasPreferredSelection, readPreferredSelection } from './dshWorkspacePreference'
import { workspaceAgentSupportsTerminal } from './workspaceAgents'

export interface WorkspaceEntrySelection {
  agent: WorkspaceAgent
  scope: WorkspaceScope
  profileKey: string
  mode: WorkspaceMode
}

/** 打开新标签页的注入点；默认使用浏览器 ``window.open``。 */
export type WorkspaceTabOpener = (url: string, target: string, features: string) => Window | null

/** 默认界面：Web 不可用时回落到网页终端（与选择页初始值一致）。
 *  ``reason`` 允许调用方复用已计算好的不可用原因，避免重复检测。 */
export function defaultWorkspaceMode(reason: string | null = currentWebWorkspaceUnavailableReason()): WorkspaceMode {
  return reason ? 'terminal' : 'web'
}

/** 按 Agent 能力选择默认界面：终端不可用的 Agent（DSH Bots / Orca）改用远程浏览器。 */
export function defaultWorkspaceModeForAgent(
  agent: WorkspaceAgent,
  reason: string | null = currentWebWorkspaceUnavailableReason(),
): WorkspaceMode {
  const mode = defaultWorkspaceMode(reason)
  if (mode === 'terminal' && !workspaceAgentSupportsTerminal(agent)) return 'browser'
  return mode
}

/** ``/workspace/live`` 的查询参数；进入页与侧栏快捷入口共用。 */
export function workspaceLiveQuery(selection: WorkspaceEntrySelection): Record<string, string> {
  return {
    agent: selection.agent,
    mode: selection.mode,
    scope: selection.scope,
    ...(selection.profileKey ? { profile: selection.profileKey } : {}),
  }
}

/** 在新标签页打开伪全屏工作台；授权、能力平面校验与失败展示仍由 ``/workspace/live`` 负责。 */
export function openWorkspaceLive(
  router: Router,
  selection: WorkspaceEntrySelection,
  open: WorkspaceTabOpener = window.open,
): void {
  const target = router.resolve({ name: 'workspace-live', query: workspaceLiveQuery(selection) })
  open(target.href, '_blank', 'noopener')
}

export interface OpenLastWorkspaceOptions {
  /** 覆盖默认界面；测试与特殊入口使用。 */
  mode?: WorkspaceMode
  open?: WorkspaceTabOpener
}

/**
 * 直接进入浏览器记住的上次工作台。
 *
 * 返回 ``false`` 表示没有历史选择，调用方应保持快捷按钮禁用；此函数不会跳选择页，
 * 也不会主动启动 Runtime。记忆中的 Agent 失效时交由 ``/workspace/live`` 按现有逻辑报错。
 */
export function openLastWorkspace(
  router: Router,
  options: OpenLastWorkspaceOptions = {},
): boolean {
  if (!hasPreferredSelection()) return false
  const selection = readPreferredSelection()
  openWorkspaceLive(
    router,
    { ...selection, mode: options.mode ?? defaultWorkspaceModeForAgent(selection.agent) },
    options.open ?? window.open,
  )
  return true
}
