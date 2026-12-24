import type { LogDetail, LogEntry } from '../types'
import { piExtensionUi, piUiText } from './piExtensionUi'

export interface PiWidgetEvent extends Record<string, unknown> {
  widgetKey: string
  widgetLines?: string[]
}

export interface PiSubagentNode {
  id: string
  label: string
  state: string
  agent?: string
  progressText?: string
  activity?: { state?: string; currentTool?: string }
  children: PiSubagentNode[]
}

export interface PiSubagentSnapshot {
  runs: PiSubagentNode[]
  omitted: { runs: number; children: number; byteLimitExceeded: boolean }
}

export interface PiWidget {
  event: PiWidgetEvent
  lines: string[]
  truncated: boolean
  snapshot?: PiSubagentSnapshot
}

const SNAPSHOT_PREFIX = 'PI_SUBAGENT_ASYNC_JSON:'
const MAX_SNAPSHOT_BYTES = 64 * 1024
const MAX_TEXT_LENGTH = 32768
const MAX_TEXT_LINES = 64
const MAX_STRING_LENGTH = 2048

export function piWidgetEvent(detail?: LogDetail | null): PiWidgetEvent | undefined {
  const event = piExtensionUi(detail)
  const lines = event?.widgetLines
  if (
    event?.method !== 'setWidget' ||
    typeof event.widgetKey !== 'string' ||
    !event.widgetKey ||
    event.widgetKey.length > MAX_STRING_LENGTH
  )
    return undefined
  if (
    lines !== undefined &&
    (!Array.isArray(lines) || !lines.every((line) => typeof line === 'string'))
  )
    return undefined
  return event as PiWidgetEvent
}

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function count(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
}

// Validate unknown metadata too; advertised producer caps are not trusted limits.
function boundedJson(value: unknown, depth = 0, budget = { remaining: 4096 }): boolean {
  if (depth > 16 || --budget.remaining < 0) return false
  if (typeof value === 'string') return value.length <= MAX_STRING_LENGTH
  if (typeof value === 'number') return Number.isFinite(value)
  if (Array.isArray(value))
    return value.length <= 64 && value.every((item) => boundedJson(item, depth + 1, budget))
  if (record(value)) {
    const entries = Object.entries(value)
    return (
      entries.length <= 64 &&
      entries.every(
        ([key, item]) => key.length <= MAX_STRING_LENGTH && boundedJson(item, depth + 1, budget),
      )
    )
  }
  return value === null || typeof value === 'boolean'
}

function readNode(
  value: unknown,
  depth: number,
  budget: { remaining: number },
): PiSubagentNode | undefined {
  if (
    depth > 3 ||
    --budget.remaining < 0 ||
    !record(value) ||
    typeof value.id !== 'string' ||
    !value.id ||
    typeof value.label !== 'string' ||
    typeof value.kind !== 'string' ||
    !['subagent', 'workflow', 'step', 'host-step'].includes(value.kind) ||
    typeof value.state !== 'string' ||
    ![
      'queued',
      'running',
      'complete',
      'failed',
      'partial',
      'paused',
      'stopped',
      'rejected',
    ].includes(value.state)
  )
    return undefined
  for (const key of ['agent', 'model', 'thinking', 'runId', 'progressText']) {
    if (value[key] !== undefined && typeof value[key] !== 'string') return undefined
  }
  for (const key of ['startedAt', 'updatedAt', 'endedAt', 'progressUpdatedAt']) {
    if (value[key] !== undefined && !count(value[key])) return undefined
  }
  let activity: PiSubagentNode['activity']
  if (value.activity !== undefined) {
    if (!record(value.activity)) return undefined
    for (const key of ['state', 'currentTool']) {
      if (value.activity[key] !== undefined && typeof value.activity[key] !== 'string')
        return undefined
    }
    for (const key of ['lastActivityAt', 'currentToolStartedAt', 'turnCount', 'toolCount']) {
      if (value.activity[key] !== undefined && !count(value.activity[key])) return undefined
    }
    activity = {
      state: typeof value.activity.state === 'string' ? piUiText(value.activity.state) : undefined,
      currentTool:
        typeof value.activity.currentTool === 'string'
          ? piUiText(value.activity.currentTool)
          : undefined,
    }
  }
  const children: PiSubagentNode[] = []
  if (value.children !== undefined) {
    if (!Array.isArray(value.children) || value.children.length > 8) return undefined
    for (const child of value.children) {
      const node = readNode(child, depth + 1, budget)
      if (!node) return undefined
      children.push(node)
    }
  }
  return {
    id: value.id,
    label: piUiText(value.label),
    state: value.state,
    agent: typeof value.agent === 'string' ? piUiText(value.agent) : undefined,
    progressText: typeof value.progressText === 'string' ? piUiText(value.progressText) : undefined,
    activity,
    children,
  }
}

export function parsePiSubagentSnapshot(lines: readonly string[]): PiSubagentSnapshot | undefined {
  if (lines.length > MAX_TEXT_LINES) return undefined
  const candidates = lines.filter((line) => line.startsWith(SNAPSHOT_PREFIX))
  if (candidates.length !== 1) return undefined
  const json = candidates[0]!.slice(SNAPSHOT_PREFIX.length)
  if (
    json.length > MAX_SNAPSHOT_BYTES ||
    new TextEncoder().encode(json).length > MAX_SNAPSHOT_BYTES
  )
    return undefined
  let value: unknown
  try {
    value = JSON.parse(json)
  } catch {
    return undefined
  }
  if (!boundedJson(value) || !record(value)) return undefined
  const { caps, omitted } = value
  if (
    value.kind !== 'pi-subagents.async-status-snapshot' ||
    value.version !== 1 ||
    !count(value.generatedAt) ||
    !record(caps) ||
    !['maxRuns', 'maxChildrenPerNode', 'maxDepth', 'maxStringLength', 'maxSerializedBytes'].every(
      (key) => count(caps[key]),
    ) ||
    !record(omitted) ||
    !count(omitted.runs) ||
    !count(omitted.children) ||
    typeof omitted.byteLimitExceeded !== 'boolean' ||
    !Array.isArray(value.runs) ||
    value.runs.length > 20
  )
    return undefined
  const runs: PiSubagentNode[] = []
  const budget = { remaining: 256 }
  for (const run of value.runs) {
    const node = readNode(run, 0, budget)
    if (!node) return undefined
    runs.push(node)
  }
  return {
    runs,
    omitted: {
      runs: omitted.runs,
      children: omitted.children,
      byteLimitExceeded: omitted.byteLimitExceeded,
    },
  }
}

// shortcut: only loaded logs establish state; persist snapshots if log truncation needs recovery.
export function collectPiWidgets(logs: readonly LogEntry[]): Map<string, PiWidget> {
  const latest = new Map<string, PiWidgetEvent>()
  for (const log of logs) {
    if (!log.detail && log.line.startsWith('[pi] Starting:')) latest.clear()
    const event = piWidgetEvent(log.detail)
    if (!event) continue
    if (event.widgetLines?.length) latest.set(event.widgetKey, event)
    else latest.delete(event.widgetKey)
  }
  const widgets = new Map<string, PiWidget>()
  for (const [key, event] of latest) {
    const widgetLines = event.widgetLines!
    const lines: string[] = []
    let remaining = MAX_TEXT_LENGTH
    let truncated = widgetLines.length > MAX_TEXT_LINES
    for (const line of widgetLines.slice(0, MAX_TEXT_LINES)) {
      const limit = Math.min(MAX_STRING_LENGTH, remaining)
      truncated ||= line.length > limit
      if (limit === 0) break
      const text = piUiText(line.slice(0, limit))
      lines.push(text)
      remaining = Math.max(0, remaining - text.length - 1)
    }
    widgets.set(key, {
      event,
      lines,
      truncated,
      snapshot: parsePiSubagentSnapshot(widgetLines),
    })
  }
  return widgets
}
