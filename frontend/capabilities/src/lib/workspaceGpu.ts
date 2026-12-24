import type {
  WorkspaceBrowserGpuPlan,
  WorkspaceBrowserGpuRuntime,
} from '../api/types'

const GPU_SELECTOR_RE = /^[A-Za-z0-9_.-]+(?:,[A-Za-z0-9_.-]+)*$/
const VAAPI_DEVICE_RE = /^\/dev\/dri(?:\/renderD[0-9]+)?$/

const MODE_LABELS: Record<string, string> = {
  off: '关闭',
  auto: '自动',
  nvidia: 'NVIDIA NVENC',
  vaapi: 'VAAPI',
}

const EFFECTIVE_LABELS: Record<string, string> = {
  cpu: 'CPU 编码',
  nvidia: 'NVIDIA NVENC',
  vaapi: 'VAAPI',
}

const METHOD_LABELS: Record<string, string> = {
  gpus: '--gpus',
  cdi: 'CDI',
  device: '设备透传',
}

function modeLabel(value: string): string {
  return MODE_LABELS[value] ?? (value || '自动')
}

function effectiveLabel(value: string): string {
  return EFFECTIVE_LABELS[value] ?? (value || 'CPU 编码')
}

function methodLabel(value: string): string {
  return METHOD_LABELS[value] ?? value
}

export function isNvidiaGpuSelector(value: string): boolean {
  const selector = value.trim()
  if (!selector || selector.length > 256 || selector.startsWith('-')) return false
  if (!GPU_SELECTOR_RE.test(selector)) return false
  return selector.split(',').every(part => part !== '.' && part !== '..')
}

export function isVaapiGpuDevice(value: string): boolean {
  const device = value.trim()
  if (!device || device.length > 256 || device.includes('..') || device.includes('//')) return false
  return VAAPI_DEVICE_RE.test(device)
}

/** GPU 设备值是否与模式匹配（与后端 normalize_browser_gpu_device 规则保持一致）。 */
export function gpuDeviceCompatible(mode: string, device: string): boolean {
  const value = device.trim()
  if (!value) return true
  if (mode === 'vaapi') return isVaapiGpuDevice(value)
  if (mode === 'auto' || mode === 'nvidia') return isNvidiaGpuSelector(value)
  return false
}

/** 模式切换或回显时清空不兼容的设备值，避免后端保存 400 或 auto 静默回退 CPU。 */
export function normalizeBrowserGpuDevice(mode: string, device: string): string {
  const value = device.trim()
  return gpuDeviceCompatible(mode, value) ? value : ''
}

export function browserGpuDevicePlaceholder(mode: string): string {
  if (mode === 'off') return '已关闭（无需设备）'
  if (mode === 'vaapi') return '/dev/dri 或 /dev/dri/renderD128'
  return '留空 = all；可填 0、0,1 或 all'
}

export function browserGpuPlanText(plan: WorkspaceBrowserGpuPlan): string {
  const request = `请求 ${modeLabel(plan.mode)}`
  if (!plan.hardware) {
    const reason = plan.reason ? `：${plan.reason}` : ''
    return `${request}；下次启动计划使用 CPU 编码${reason}`
  }
  const details = [
    methodLabel(plan.effective_method),
    plan.effective_device ? `设备 ${plan.effective_device}` : '',
  ].filter(Boolean).join('，')
  return `${request}；下次启动计划启用 ${effectiveLabel(plan.effective)}${details ? `（${details}）` : ''}`
}

export function browserGpuRuntimeText(runtime: WorkspaceBrowserGpuRuntime | null): string {
  if (!runtime) return '当前账号最新运行实例：暂无记录'
  const device = runtime.effective_device ? `，设备 ${runtime.effective_device}` : ''
  const fallback = runtime.fallback ? '（GPU 启动失败，已回退 CPU）' : ''
  const reason = runtime.reason ? `；原因：${runtime.reason}` : ''
  return `当前账号最新运行实例：实际 ${effectiveLabel(runtime.effective)}${device}${fallback}${reason}`
}
