import { piEventSummary } from './piEventSummary'
import { shellToolSummary } from './shellToolSummary'
import type { ClaudeLogGroup, IndexedLog } from './compactClaudeLogs'

// Keep every raw entry, but show one command/state summary per tool call. Legacy logs
// only carry IDs on progress events; never guess which old call/result they belong to.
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
        type: 'event',
        key: JSON.stringify(['pi-tool', run, id]),
        summary: '',
        entries: [],
        priority: -1,
      }
      groups.set(id, group)
      result.push(group)
    }
    group.entries.push(item)
    const priority = isResult ? (detail?.is_error === true ? 3 : 2) : isCall ? 1 : 0
    if (priority < group.priority) continue
    const call = group.entries.find((entry) => entry.log.detail?.toolType === 'tool_use')
    const title = call
      ? (shellToolSummary(call.log.detail) ?? call.log.line)
      : typeof detail?.name === 'string'
        ? detail.name
        : 'Tool'
    if (isResult) group.summary = `${title} · ${detail?.is_error === true ? 'failed' : 'completed'}`
    else if (isCall) group.summary = `${title} · running`
    else group.summary = piEventSummary(detail) ?? 'Tool output'
    group.priority = priority
  }
  return result
}
