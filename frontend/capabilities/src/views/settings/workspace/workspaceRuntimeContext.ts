import { inject, type InjectionKey } from 'vue'
import type { WorkspaceRuntimeContext } from './useWorkspaceRuntimeSettings'

export const WORKSPACE_RUNTIME_KEY: InjectionKey<WorkspaceRuntimeContext> = Symbol('workspace-runtime-settings')

export function useWorkspaceRuntimeContext(): WorkspaceRuntimeContext {
  const context = inject(WORKSPACE_RUNTIME_KEY)
  if (!context) throw new Error('WorkspaceRuntimeContext 未提供')
  return context
}
