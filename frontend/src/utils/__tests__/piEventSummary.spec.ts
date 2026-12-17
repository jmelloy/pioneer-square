import { describe, expect, it } from 'vitest'
import { piEventSummary } from '../piEventSummary'
import { piDialogEvent, piUiText } from '../piExtensionUi'

describe('Pi extension UI payloads', () => {
  it('strips terminal styles and hyperlink commands without interpreting content', () => {
    expect(piUiText('\x1b[32mgreen\x1b[0m')).toBe('green')
    expect(piUiText('\x1b]8;;https://example.com\x1b\\label\x1b]8;;\x1b\\')).toBe('label')
    expect(piUiText({ text: 'not a string' })).toBe('')
  })

  it('rejects malformed dialogs and unsupported methods', () => {
    for (const event of [
      { id: 'req', method: 'select', options: [42] },
      { id: 'req', method: 'confirm', timeout: 'soon' },
      { method: 'input' },
      { id: 'req', method: 'custom' },
    ])
      expect(
        piDialogEvent({ toolType: 'pi_json', event: { type: 'extension_ui_request', ...event } }),
      ).toBeUndefined()
  })
})

describe('piEventSummary', () => {
  it.each([
    [{ type: 'tool_execution_update', toolName: 'bash' }, 'bash output'],
    [
      { type: 'extension_ui_request', method: 'setWidget', widgetKey: 'test' },
      'Widget (test) · cleared',
    ],
    [
      { type: 'extension_ui_request', method: 'setWidget', widgetKey: 'test', widgetLines: [] },
      'Widget (test) · cleared',
    ],
    [
      {
        type: 'extension_ui_request',
        method: 'setWidget',
        widgetKey: 'test',
        widgetLines: ['line'],
      },
      'Widget (test) · updated',
    ],
    [
      { type: 'auto_retry_start', attempt: 1, maxAttempts: 3, errorMessage: 'overloaded' },
      'Retrying · attempt 1/3 · overloaded',
    ],
    [{ type: 'auto_retry_end', success: true }, 'Retry succeeded'],
    [{ type: 'auto_retry_end', success: false, finalError: 'offline' }, 'Retry failed · offline'],
    [{ type: 'compaction_start', reason: 'threshold' }, 'Compacting context · threshold'],
    [{ type: 'compaction_end' }, 'Context compacted'],
    [{ type: 'compaction_end', aborted: true }, 'Compaction aborted'],
    [{ type: 'compaction_end', errorMessage: 'offline' }, 'Compaction failed · offline'],
    [
      { type: 'extension_error', event: 'tool_call', error: 'failed' },
      'Extension error · tool_call · failed',
    ],
    [
      { type: 'extension_ui_request', method: 'notify', message: 'loaded' },
      'Notification (info) · loaded',
    ],
    [
      { type: 'extension_ui_request', method: 'setStatus', statusKey: 'test' },
      'Status (test) · cleared',
    ],
    [
      { type: 'extension_ui_request', method: 'select', title: 'Choose' },
      'Pi dialog (select) · Choose',
    ],
    [{ type: 'extension_ui_request', method: 'notify', message: 42 }, undefined],
    [{ type: 'future_event' }, undefined],
  ])('formats %j', (event, expected) => {
    expect(piEventSummary({ toolType: 'pi_json', event })).toBe(expected)
  })

  it.each([
    ['\x1b[32mfirst\x1b[0m\nsecond', 'bash output · first second'],
    ['x'.repeat(200), `bash output · ${'x'.repeat(160)}…`],
    ['   ', 'bash output'],
  ])('includes a bounded output preview for %j', (output, expected) => {
    expect(
      piEventSummary({
        toolType: 'pi_json',
        event: { type: 'tool_execution_update', toolName: 'bash' },
        output,
      }),
    ).toBe(expected)
  })

  it('leaves non-Pi entries unchanged', () => {
    expect(piEventSummary(null)).toBeUndefined()
    expect(piEventSummary({ toolType: 'claude_json', event: {} })).toBeUndefined()
  })
})
