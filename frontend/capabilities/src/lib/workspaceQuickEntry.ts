/**
 * Agent 工作台「进入」动作的共用实现。
 *
 * 选择页的「进入 …」按钮与侧栏「Agent 工作台」右侧的快捷按钮必须用同一套参数拼接与
 * 打开方式（新标签页、``noopener``），避免两处各自维护 query 字段。历史选择只从浏览器
 * 记忆读取；没有记忆时快捷入口保持禁用，不跳到选择页、也不启动 Runtime。
 */

import type { Router } from 'vue-router'
import type { WorkspaceAgent, WorkspaceScope } from '../api/types'
import {
  workspaceScopeForMode,
  type WorkspaceMode,
} from './workspaceModes'
import { hasPreferredSelection, readPreferredSelection } from './dshWorkspacePreference'

export interface WorkspaceEntrySelection {
  agent: WorkspaceAgent
  scope: WorkspaceScope
  profileKey: string
  /** 省略时由 ``/workspace/live`` 读取目录可用性后决定默认界面。 */
  mode?: WorkspaceMode
}

/** 打开新标签页的注入点；默认使用浏览器 ``window.open``。 */
export type WorkspaceTabOpener = (url: string, target: string, features: string) => Window | null

/** ``/workspace/live`` 的查询参数；进入页与侧栏快捷入口共用。
 *  已确定终端模式时范围收敛为 personal（网页终端仅支持个人范围）；未确定 mode
 *  时保留记忆的 scope，由直达页按实际可用性解析模式后再收敛。 */
export function workspaceLiveQuery(selection: WorkspaceEntrySelection): Record<string, string> {
  return {
    agent: selection.agent,
    scope: selection.mode ? workspaceScopeForMode(selection.scope, selection.mode) : selection.scope,
    ...(selection.mode ? { mode: selection.mode } : {}),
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
 * 未显式指定界面时由直达页结合 Agent、范围和客户端决定界面，
 * 因此快捷按钮仍可同步打开新标签页。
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
    { ...selection, ...(options.mode ? { mode: options.mode } : {}) },
    options.open ?? window.open,
  )
  return true
}
