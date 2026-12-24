export type WorkspaceBrowserResolution = 'auto' | '1280x720' | '1600x900' | '1920x1080'

export interface WorkspaceBrowserResolutionOption {
  value: WorkspaceBrowserResolution
  label: string
  description: string
  isDefault?: boolean
}

export const DEFAULT_BROWSER_RESOLUTION: WorkspaceBrowserResolution = '1600x900'

export const BROWSER_RESOLUTION_OPTIONS: readonly WorkspaceBrowserResolutionOption[] = [
  {
    value: 'auto',
    label: '自适应',
    description: '跟随本机窗口尺寸动态调整',
  },
  {
    value: '1280x720',
    label: '1280×720',
    description: '较轻量，适合小屏幕或低带宽',
  },
  {
    value: '1600x900',
    label: '1600×900',
    description: '默认分辨率',
    isDefault: true,
  },
  {
    value: '1920x1080',
    label: '1920×1080',
    description: '全高清，适合大屏幕',
  },
]

export function normalizeBrowserResolution(value: unknown): WorkspaceBrowserResolution {
  if (typeof value === 'string') {
    const cleaned = value.trim().toLowerCase()
    const match = BROWSER_RESOLUTION_OPTIONS.find(option => option.value === cleaned)
    if (match) return match.value
  }
  return DEFAULT_BROWSER_RESOLUTION
}

export function browserResolutionLabel(value: WorkspaceBrowserResolution | string): string {
  const normalized = normalizeBrowserResolution(value)
  return BROWSER_RESOLUTION_OPTIONS.find(option => option.value === normalized)?.label || normalized
}
