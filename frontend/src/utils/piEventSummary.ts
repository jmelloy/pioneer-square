import type { LogDetail } from '../types'
import { piUiText } from './piExtensionUi'

export function piEventSummary(detail?: LogDetail | null): string | undefined {
  if (detail?.toolType !== 'pi_json' || !detail.event || typeof detail.event !== 'object')
    return undefined
  const event = detail.event as Record<string, unknown>
  const text = (value: unknown) => (typeof value === 'string' ? value : '')
  const join = (...parts: string[]) => parts.filter(Boolean).join(' · ')
  switch (event.type) {
    case 'extension_ui_request':
      if (event.method === 'notify' && typeof event.message === 'string') {
        const severity =
          event.notifyType === 'warning' || event.notifyType === 'error' ? event.notifyType : 'info'
        return join(`Notification (${severity})`, piUiText(event.message))
      }
      if (event.method === 'setStatus' && typeof event.statusKey === 'string')
        return join(
          `Status (${piUiText(event.statusKey)})`,
          piUiText(event.statusText) || 'cleared',
        )
      if (event.method === 'setWidget' && typeof event.widgetKey === 'string')
        return join(
          `Widget (${piUiText(event.widgetKey)})`,
          event.widgetLines === undefined ||
            (Array.isArray(event.widgetLines) && !event.widgetLines.length)
            ? 'cleared'
            : 'updated',
        )
      if (['select', 'confirm', 'input', 'editor'].includes(String(event.method)))
        return join(`Pi dialog (${event.method})`, piUiText(event.title))
      return undefined
    case 'extension_ui_resolved':
      return event.status === 'answered' ? 'Pi dialog answered' : 'Pi dialog unavailable or expired'
    case 'tool_execution_update': {
      const output = piUiText(detail.output).replace(/\s+/g, ' ').trim()
      const preview = output.length > 160 ? `${output.slice(0, 160)}…` : output
      return join(`${text(event.toolName) || 'Tool'} output`, preview)
    }
    case 'auto_retry_start':
      return join(
        'Retrying',
        `attempt ${event.attempt}/${event.maxAttempts}`,
        text(event.errorMessage),
      )
    case 'auto_retry_end':
      return join(event.success ? 'Retry succeeded' : 'Retry failed', text(event.finalError))
    case 'compaction_start':
      return join('Compacting context', text(event.reason))
    case 'compaction_end':
      return join(
        event.aborted
          ? 'Compaction aborted'
          : event.errorMessage
            ? 'Compaction failed'
            : 'Context compacted',
        text(event.errorMessage),
      )
    case 'extension_error':
      return join('Extension error', text(event.event), text(event.error))
  }
  return undefined
}
