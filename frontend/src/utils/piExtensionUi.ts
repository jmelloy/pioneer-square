import type { LogDetail } from '../types'

export type PiUiReply = { id: string } & (
  { value: string } | { confirmed: boolean } | { cancelled: true }
)

export interface PiDialogRequest extends Record<string, unknown> {
  id: string
  method: 'select' | 'confirm' | 'input' | 'editor'
  options?: string[]
  timeout?: number
}

export function piDialogEvent(detail?: LogDetail | null): PiDialogRequest | undefined {
  const event = piExtensionUi(detail)
  if (
    !event ||
    typeof event.id !== 'string' ||
    !['select', 'confirm', 'input', 'editor'].includes(String(event.method))
  )
    return undefined
  if (
    event.method === 'select' &&
    (!Array.isArray(event.options) || !event.options.every((option) => typeof option === 'string'))
  )
    return undefined
  if (
    event.timeout !== undefined &&
    (typeof event.timeout !== 'number' || !Number.isFinite(event.timeout))
  )
    return undefined
  return event as PiDialogRequest
}

export function piExtensionUi(detail?: LogDetail | null): Record<string, unknown> | undefined {
  if (detail?.toolType !== 'pi_json' || !detail.event || typeof detail.event !== 'object')
    return undefined
  const event = detail.event as Record<string, unknown>
  return event.type === 'extension_ui_request' ? event : undefined
}

export function piUiText(value: unknown): string {
  if (typeof value !== 'string') return ''
  // Strip terminal CSI styling and OSC commands; render the remaining text, never HTML.
  // eslint-disable-next-line no-control-regex
  return value.replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]/g, '')
}

export function piStatusEvent(detail?: LogDetail | null): Record<string, unknown> | undefined {
  const event = piExtensionUi(detail)
  return event?.method === 'setStatus' &&
    typeof event.statusKey === 'string' &&
    event.statusKey.length > 0 &&
    (event.statusText === undefined || typeof event.statusText === 'string')
    ? event
    : undefined
}
