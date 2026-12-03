import { piEventSummary } from './piEventSummary'
import type { ClaudeLogGroup, IndexedLog } from './compactClaudeLogs'

// Collapses pi `tool_execution_update` entries into one group per toolCallId, showing the latest
// output in the summary while keeping every update available on expand. Groups stay at the
// position of their first update, so interleaved concurrent executions each get their own group.
// The worker emits start/end as tool_use/tool_result lines without a toolCallId, so only the
// updates can be correlated. A "[pi] Starting:" line begins a new subprocess and resets ids.
export function compactPiToolUpdates(
  items: (IndexedLog | ClaudeLogGroup)[],
): (IndexedLog | ClaudeLogGroup)[] {
  const result: (IndexedLog | ClaudeLogGroup)[] = []
  let groups = new Map<string, ClaudeLogGroup>()
  let run = 0

  for (const item of items) {
    if (!('log' in item)) {
      result.push(item)
      continue
    }
    const { log } = item
    if (!log.detail && log.line.startsWith('[pi] Starting:')) {
      groups = new Map()
      run += 1
    }
    const event =
      log.detail?.toolType === 'pi_json' ? (log.detail.event as Record<string, unknown>) : undefined
    const id = event?.type === 'tool_execution_update' ? event.toolCallId : undefined
    const summary = typeof id === 'string' && id ? piEventSummary(log.detail) : undefined
    if (typeof id !== 'string' || summary === undefined) {
      result.push(item)
      continue
    }
    const group = groups.get(id)
    if (group) {
      group.entries.push(item)
      group.summary = summary
    } else {
      const created: ClaudeLogGroup = {
        type: 'event',
        key: JSON.stringify(['pi-tool', run, id]),
        summary,
        entries: [item],
        priority: 0,
      }
      groups.set(id, created)
      result.push(created)
    }
  }
  return result
}
