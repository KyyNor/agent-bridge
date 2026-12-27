import { readFileSync } from 'node:fs'

export const name = 'agent-bridge-relocated-attachments'
export const inject = ['sessions']

const eventType = 'agent-bridge/relocated-attachments'

export const attachmentProjection = {
  type: eventType,
  project(event, context) {
    const messages = new Map()
    for (const change of event.data.changes) {
      const source = context.events[change.seq - context.baseSeq]
      const original = context.messages.get(change.seq) ?? source?.data
      const block = original?.content?.[change.index]
      if (!context.nodes.includes(change.seq) || source?.type !== 'user/message'
          || original.id !== change.messageId || block?.type !== 'text'
          || block.text !== change.before || messages.has(change.seq)) {
        throw new Error('relocated attachments: invalid message provenance')
      }
      const content = original.content.map((item, index) =>
        index === change.index ? { ...item, text: change.after } : item)
      messages.set(change.seq, { ...original, content })
    }
    return messages
  },
}

function matchChanges(session, records) {
  const changes = []
  for (const seq of session.surface.nodes) {
    const event = session.eventAt(seq)
    if (event?.type !== 'user/message') continue
    const message = session.deriveEventMessage(event)
    const entry = message.id.startsWith('bots:chat:') ? records.anchors.get(seq) : records.panel.get(message.id)
    if (!entry) continue
    const candidates = message.content.flatMap((block, index) => {
      if (block.type !== 'text' || ![entry.oldNote, entry.oldNote + '\n'].includes(block.text)) return []
      const preceding = entry.messageId ? message.content.slice(Math.max(0, index - 1), index)
        : message.content.slice(0, index)
      return !entry.body || preceding.some(item => item.text === entry.body + '\n') ? [index] : []
    })
    if (candidates.length !== 1) continue
    const [index] = candidates
    const before = message.content[index].text
    const after = entry.newNote + (before.endsWith('\n') ? '\n' : '')
    if (before !== after) changes.push({ seq, index, messageId: message.id, before, after })
  }
  return changes
}

export function apply(ctx, config) {
  ctx.sessions.registerMessageProjection(attachmentProjection)
  const sessions = new Map()
  if (config?.manifest) {
    for (const [id, records] of Object.entries(JSON.parse(readFileSync(config.manifest, 'utf8')))) {
      const panel = new Map()
      const anchors = new Map()
      for (const record of records) {
        const index = record.messageId ? panel : anchors
        const key = record.messageId ?? record.seq
        index.set(key, index.has(key) ? null : record)
      }
      sessions.set(id, { panel, anchors })
    }
  }
  ctx.on('agent/request', ({ agent }, next) => {
    const records = sessions.get(agent.session.id)
    if (records) {
      const changes = matchChanges(agent.session, records)
      if (changes.length) agent.session.append(eventType, { changes })
    }
    return next()
  })
}
