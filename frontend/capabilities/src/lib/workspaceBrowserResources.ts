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


/** 远程 SSH 端口校验（1–65535 的整数）。 */
export function browserSshPortError(port: number): string {
  if (!Number.isFinite(port) || !Number.isInteger(port)) {
    return 'SSH 端口必须是整数'
  }
  if (port < 1 || port > 65535) {
    return 'SSH 端口必须在 1–65535 之间'
  }
  return ''
}

/** 远端端口池校验（start-end，1024–65535，最多 50 个端口）。 */
export function browserPortPoolError(pool: string): string {
  const cleaned = String(pool || '').trim()
  const match = /^(\d{1,5})\s*-\s*(\d{1,5})$/.exec(cleaned)
  if (!match) return '端口池格式应为 start-end（例如 58900-58949）'
  const start = Number(match[1])
  const end = Number(match[2])
  if (start < 1024 || end > 65535 || start > end) {
    return '端口池必须以 1024 起始、不超过 65535，且起始不大于结束'
  }
  if (end - start + 1 > 50) return '端口池最多包含 50 个端口'
  return ''
}

export function browserRemoteResourcesError(
  memoryMb: number,
  cpus: number,
  sshPort: number,
  portPool: string,
): string {
  return browserMemoryError(memoryMb)
    || browserCpusError(cpus)
    || browserSshPortError(sshPort)
    || browserPortPoolError(portPool)
}
