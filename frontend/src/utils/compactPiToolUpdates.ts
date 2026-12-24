import { shellToolSummary } from './shellToolSummary'
import type { ClaudeLogGroup, IndexedLog } from './compactClaudeLogs'

export interface PiToolGroup {
  type: 'pi-tool'
  key: string
  summary: string
  entries: IndexedLog[]
  priority: number
  call?: IndexedLog
  output?: IndexedLog
}

// Keep the raw history, but project each identified call into one current state.
// Legacy entries without IDs stay separate: never pair calls by adjacency.
export function compactPiToolUpdates(
  items: (IndexedLog | ClaudeLogGroup)[],
): (IndexedLog | ClaudeLogGroup | PiToolGroup)[] {
  const result: (IndexedLog | ClaudeLogGroup | PiToolGroup)[] = []
  let groups = new Map<string, PiToolGroup>()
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
    const detail = log.detail
    const event =
      detail?.toolType === 'pi_json' ? (detail.event as Record<string, unknown>) : undefined
    const isUpdate = event?.type === 'tool_execution_update'
    const isCall = detail?.toolType === 'tool_use'
    const isResult = detail?.toolType === 'tool_result'
    const id = isUpdate ? event.toolCallId : isCall || isResult ? detail.toolCallId : undefined
    if (typeof id !== 'string' || !id) {
      result.push(item)
      continue
    }
    let group = groups.get(id)
    if (!group) {
      group = {
        type: 'pi-tool',
        key: JSON.stringify(['pi-tool', run, id]),
        summary: '',
        entries: [],
        priority: -1,
      }
      groups.set(id, group)
      result.push(group)
    }
    group.entries.push(item)
    if (isCall) group.call = item
    const priority = isResult ? (detail?.is_error === true ? 3 : 2) : isCall ? 1 : 0
    if (isUpdate && group.priority < 2) group.output = item
    if (priority < group.priority) continue
    if (isResult) group.output = item
    const title = group.call
      ? (shellToolSummary(group.call.log.detail) ?? group.call.log.line)
      : typeof detail?.name === 'string'
        ? detail.name
        : typeof event?.toolName === 'string'
          ? event.toolName
          : 'Tool'
    const state = isResult ? (detail?.is_error === true ? 'failed' : 'completed') : 'running'
    group.summary = `${title} · ${state}`
    group.priority = priority
  }
  return result
}
