/** 远程浏览器管理员资源限制的 GB 换算与校验。 */

export const BROWSER_MEMORY_MIN_MB = 256
export const BROWSER_MEMORY_MAX_MB = 65536
export const BROWSER_MEMORY_MIN_GB = BROWSER_MEMORY_MIN_MB / 1024
export const BROWSER_MEMORY_MAX_GB = BROWSER_MEMORY_MAX_MB / 1024
export const BROWSER_CPU_MIN = 1
export const BROWSER_CPU_MAX = 64

/** MB 展示为 GB，保留最多 4 位小数以覆盖任意整数 MB 且让 1.5/4.5 等值简洁。 */
export function browserMemoryGb(mb: number): number {
  if (!Number.isFinite(mb)) return 0
  return Math.round((mb / 1024) * 10000) / 10000
}

/** GB（允许小数，例如 1.5、2、4.5）换算为整数 MB。 */
export function browserMemoryMbFromGb(gb: number): number {
  if (!Number.isFinite(gb)) return 0
  return Math.round(gb * 1024)
}

export function browserMemoryError(mb: number): string {
  if (!Number.isFinite(mb) || mb < BROWSER_MEMORY_MIN_MB || mb > BROWSER_MEMORY_MAX_MB) {
    return `内存上限必须在 ${BROWSER_MEMORY_MIN_GB}–${BROWSER_MEMORY_MAX_GB} GB 之间（允许小数，例如 1.5、4.5）`
  }
  if (!Number.isInteger(mb)) {
    return '内存上限换算后必须是整数 MB'
  }
  return ''
}

export function browserCpusError(cpus: number): string {
  if (!Number.isFinite(cpus) || !Number.isInteger(cpus)) {
    return 'CPU 上限必须是整数，不支持小数'
  }
  if (cpus < BROWSER_CPU_MIN || cpus > BROWSER_CPU_MAX) {
    return `CPU 上限必须在 ${BROWSER_CPU_MIN}–${BROWSER_CPU_MAX} 之间`
  }
  return ''
}

export function browserResourcesError(memoryMb: number, cpus: number): string {
  return browserMemoryError(memoryMb) || browserCpusError(cpus)
}
