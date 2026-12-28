import { readFileSync, writeFileSync } from 'node:fs'
import * as zlib from 'node:zlib'

function frameEnds(bytes) {
  const ends = []
  let p = 0
  const take = (n) => {
    const start = p
    p += n
    if (p > bytes.length) throw new Error('incomplete Zstandard session frame')
    return start
  }
  while (p < bytes.length) {
    if (bytes.readUInt32LE(take(4)) !== 0xFD2FB528) throw new Error('invalid Zstandard session frame')
    const descriptor = bytes[take(1)]
    if (descriptor & 0x18) throw new Error('invalid Zstandard frame header')
    const contentSizeFlag = descriptor >> 6
    const single = Boolean(descriptor & 0x20)
    const dictFlag = descriptor & 3
    take((single ? 0 : 1) + (dictFlag === 3 ? 4 : dictFlag)
      + (contentSizeFlag ? 1 << contentSizeFlag : single ? 1 : 0))
    for (;;) {
      const header = bytes.readUIntLE(take(3), 3)
      const type = (header >>> 1) & 3
      if (type === 3) throw new Error('invalid Zstandard block')
      take(type === 1 ? 1 : header >>> 3)
      if (header & 1) break
    }
    if (descriptor & 4) take(4)
    ends.push(p)
  }
  return ends
}

let reason = 'node_runtime_failed'
try {
  const [path, sessionId, oldCwd, newCwd, source, destination] = process.argv.slice(2)
  reason = 'session_read_failed'
  const bytes = readFileSync(path)
  const compressed = path.endsWith('.zstd')
  reason = 'node_zstd_unavailable'
  const { constants, zstdCompressSync, zstdDecompressSync } = zlib
  if (typeof zstdCompressSync !== 'function' || typeof zstdDecompressSync !== 'function') {
    throw new Error(reason)
  }
  reason = 'invalid_zstd_frame'
  const ends = compressed ? frameEnds(bytes) : [bytes.length]
  let first
  let base = 0
  for (const end of ends) {
    const raw = bytes.subarray(base, end)
    reason = 'zstd_decode_failed'
    const plain = compressed ? zstdDecompressSync(raw) : raw
    first ??= plain
    base = end
  }
  reason = 'invalid_session_header'
  const lineEnd = first?.indexOf(10) ?? -1
  if (lineEnd < 0) throw new Error('invalid DSH session header')
  const header = JSON.parse(first.subarray(0, lineEnd))
  if (header.type !== 'session' || header.version !== 4 || header.id !== sessionId) {
    throw new Error('unsupported DSH session header')
  }
  if (process.argv.length === 4) {
    process.stdout.write(JSON.stringify({ cwd: header.cwd }))
  } else {
    if (header.cwd !== oldCwd) throw new Error('session cwd does not match the inventory')
    let offset = 0
    let modified = false
    const rewritten = ends.map((end, i) => {
      const original = bytes.subarray(offset, end)
      offset = end
      reason = 'zstd_decode_failed'
      const plaintext = compressed ? zstdDecompressSync(original) : original
      const lines = plaintext.toString('utf8').split('\n')
      let changed = i === 0 && oldCwd !== newCwd
      if (changed) lines[0] = JSON.stringify({ ...header, cwd: newCwd })
      for (let lineIndex = i === 0 ? 1 : 0; lineIndex < lines.length; lineIndex++) {
        const line = lines[lineIndex]
        if (!line.includes('deliverables/presented')) continue
        reason = 'invalid_session_event'
        const event = JSON.parse(line)
        if (event.type !== 'deliverables/presented' || !Array.isArray(event.data?.files)) continue
        let moved = false
        for (const file of event.data.files) {
          if (typeof file.path === 'string' && file.path.startsWith(source + '/')) {
            if (file.path.split('/').includes('..')) throw new Error('noncanonical presented file')
            file.path = destination + file.path.slice(source.length)
            moved = true
          }
        }
        if (moved) lines[lineIndex] = JSON.stringify(event)
        changed ||= moved
      }
      if (!changed) return original
      modified = true
      const payload = Buffer.from(lines.join('\n'))
      reason = 'zstd_encode_failed'
      return compressed
        ? zstdCompressSync(payload, { params: { [constants.ZSTD_c_checksumFlag]: 1 } })
        : payload
    })
    if (modified) {
      reason = 'session_write_failed'
      writeFileSync(path, Buffer.concat(rewritten))
    }
  }
} catch (error) {
  const detail = { reason, node_version: process.versions.node }
  if (reason === 'session_read_failed' || reason === 'session_write_failed') {
    const safeErrors = ['EACCES', 'EPERM', 'ENOENT', 'EISDIR', 'ENOTDIR', 'EIO', 'ENOSPC', 'EROFS']
    if (safeErrors.includes(error?.code)) detail.errno = error.code
  }
  process.stderr.write(JSON.stringify(detail) + '\n')
  process.exitCode = 1
}
