import type { WorkspaceBrowserRuntimeLocation } from '../api/types'

export interface WorkspaceBrowserRuntimeLocationOption {
  value: WorkspaceBrowserRuntimeLocation
  label: string
  description: string
  isDefault?: boolean
}

export const DEFAULT_BROWSER_RUNTIME_LOCATION: WorkspaceBrowserRuntimeLocation = 'local'

export const BROWSER_RUNTIME_LOCATION_OPTIONS: readonly WorkspaceBrowserRuntimeLocationOption[] = [
  {
    value: 'local',
    label: '本地',
    description: '在部署机本机 Docker / Podman 上运行容器，行为与之前一致',
    isDefault: true,
  },
  {
    value: 'remote',
    label: '远程',
    description: '通过 SSH 在远端主机运行容器（阶段 A 仅 CPU 软件编码）',
  },
]

export function normalizeBrowserRuntimeLocation(value: unknown): WorkspaceBrowserRuntimeLocation {
  if (typeof value === 'string') {
    const cleaned = value.trim().toLowerCase()
    const match = BROWSER_RUNTIME_LOCATION_OPTIONS.find(option => option.value === cleaned)
    if (match) return match.value
  }
  return DEFAULT_BROWSER_RUNTIME_LOCATION
}

export function browserRuntimeLocationLabel(value: WorkspaceBrowserRuntimeLocation | string): string {
  const normalized = normalizeBrowserRuntimeLocation(value)
  return BROWSER_RUNTIME_LOCATION_OPTIONS.find(option => option.value === normalized)?.label || normalized
}
