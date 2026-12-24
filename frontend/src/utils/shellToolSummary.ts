import type { LogDetail } from '../types'

export function shellToolSummary(detail?: LogDetail | null): string | undefined {
  if (detail?.toolType !== 'tool_use' || detail.name?.toLowerCase() !== 'bash') return undefined
  const input = detail.input
  if (!input || typeof input !== 'object' || typeof input.command !== 'string') return undefined
  const lines = input.command.trim().split(/\r?\n/)
  const first = lines[0] ?? ''
  const truncated = lines.length > 1 || first.length > 120
  return `▶ bash: ${first.slice(0, 120)}${truncated ? ' …' : ''}${lines.length > 1 ? ` (${lines.length} lines)` : ''}`
}
