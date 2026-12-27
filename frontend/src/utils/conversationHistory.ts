import type { ChatMessage } from '../types'

export function messageDate(message: ChatMessage): string {
  return message.createdAt || message.created_at || ''
}

function messageKey(message: ChatMessage): string {
  return `${messageDate(message).replace(/\+00:00$/, 'Z')}|${message.from || message.from_agent}|${message.taskId || ''}|${message.content}`
}

function compareMessages(a: ChatMessage, b: ChatMessage): number {
  const dateA = messageDate(a)
  const dateB = messageDate(b)
  // JavaScript dates truncate PostgreSQL's microseconds, so compare those separately.
  const fraction = (date: string) => Number((date.match(/\.(\d+)/)?.[1] || '').padEnd(6, '0'))
  const time = Date.parse(dateA) - Date.parse(dateB) || fraction(dateA) - fraction(dateB)
  if (time) return time
  const logA = String(a.id || '').startsWith('log:')
  const logB = String(b.id || '').startsWith('log:')
  if (logA !== logB) return logA ? -1 : 1
  const idA = String(a.id || '')
  const idB = String(b.id || '')
  return idA < idB ? -1 : idA > idB ? 1 : 0
}

export function mergeConversationMessages(...pages: ChatMessage[][]): ChatMessage[] {
  const result: ChatMessage[] = []
  const ids = new Set<unknown>()
  const keys = new Set<string>()
  for (const message of pages.flat()) {
    const key = messageKey(message)
    if (message.id != null ? ids.has(message.id) : keys.has(key)) continue
    // Live messages may not yet carry the REST id.
    if (message.id != null) ids.add(message.id)
    keys.add(key)
    result.push(message)
  }
  return result.sort(compareMessages)
}

export function previousMessagePage(messages: ChatMessage[]): {
  before?: string
  beforeId?: string
} {
  const oldest = messages.find(
    (message) => message.id != null && !String(message.id).startsWith('log:'),
  )
  return oldest ? { before: messageDate(oldest), beforeId: String(oldest.id) } : {}
}
