import type { IndexedLog } from './compactClaudeLogs'

export function compactAssistantMessages(items: IndexedLog[]): IndexedLog[] {
  const result: IndexedLog[] = []
  const messages = new Map<string, IndexedLog>()
  for (const item of items) {
    const detail = item.log.detail
    if (
      detail?.toolType !== 'assistant_message' ||
      typeof detail.messageId !== 'string' ||
      !detail.messageId ||
      typeof detail.text !== 'string'
    ) {
      result.push(item)
      continue
    }
    const message = messages.get(detail.messageId)
    if (message) {
      message.log.line += detail.text
    } else {
      const created = { ...item, log: { ...item.log, line: detail.text } }
      messages.set(detail.messageId, created)
      result.push(created)
    }
  }
  return result
}
