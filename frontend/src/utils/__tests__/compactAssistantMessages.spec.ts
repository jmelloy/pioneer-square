import { describe, expect, it } from 'vitest'
import { compactAssistantMessages } from '../compactAssistantMessages'
import type { IndexedLog } from '../compactClaudeLogs'

function chunk(index: number, text: string, messageId = 'm-1'): IndexedLog {
  return {
    index,
    log: {
      line: text.trim() || '\n',
      timestamp: `2026-12-15T17:14:5${index}Z`,
      detail: { toolType: 'assistant_message', messageId, text },
    },
  }
}

describe('compactAssistantMessages', () => {
  it('preserves exact whitespace, first timestamp, and original log entries', () => {
    const parts = ['Hello ', 'world.\n', '\n', '```python\n', '  print(1)\n', '```']
    const logs = parts.map((text, index) => chunk(index, text))
    const result = compactAssistantMessages(logs)
    expect(result).toHaveLength(1)
    expect(result[0]!.log.line).toBe(parts.join(''))
    expect(result[0]!.log.timestamp).toBe(logs[0]!.log.timestamp)
    expect(result[0]!.index).toBe(0)
    expect(logs[0]!.log.line).toBe('Hello')
    expect(compactAssistantMessages(logs)).toEqual(result)
  })

  it('groups by ID, not timing, and retains interleaved status entries', () => {
    const status = { index: 1, log: { line: '[pi] status', timestamp: '' } }
    const result = compactAssistantMessages([
      chunk(0, 'First'),
      status,
      chunk(2, ' response'),
      chunk(3, 'Second', 'm-2'),
    ])
    expect(result.map((item) => item.log.line)).toEqual(['First response', '[pi] status', 'Second'])
    expect(result[1]).toBe(status)
  })

  it('passes legacy and malformed metadata through unchanged', () => {
    const legacy = { index: 0, log: { line: 'Legacy', timestamp: '' } }
    const malformed = chunk(1, 'Bad')
    malformed.log.detail!.messageId = null
    const logs = [legacy, malformed]
    expect(compactAssistantMessages(logs)).toEqual(logs)
  })
})
