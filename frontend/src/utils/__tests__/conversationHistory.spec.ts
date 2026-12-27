import { describe, expect, it } from 'vitest'
import type { ChatMessage } from '../../types'
import { mergeConversationMessages, previousMessagePage } from '../conversationHistory'

function message(id: string, createdAt: string, content = id): ChatMessage {
  return { id, type: 'chat', from: 'user', content, createdAt }
}

const date = '2026-01-02T00:00:00.123456Z'

describe('conversation history', () => {
  it('sorts by exact instant, logs before messages, then native ID', () => {
    const rows = [
      message('b', date),
      message('log:b', date),
      message('a', date),
      message('log:a', date),
      message('earlier', '2026-01-02T01:00:00.123455+01:00'),
      message('later', '2026-01-02T00:00:00.123457Z'),
    ]
    expect(mergeConversationMessages(rows).map((row) => row.id)).toEqual([
      'earlier',
      'log:a',
      'log:b',
      'a',
      'b',
      'later',
    ])
  })

  it('deduplicates overlapping pages and id-less live mirrors without dropping distinct IDs', () => {
    const first = message('a', date, 'Same text')
    const second = message('b', date, 'Same text')
    const live: ChatMessage = { type: 'chat', from: 'user', content: 'Same text', createdAt: date }
    expect(mergeConversationMessages([first], [first, second], [live])).toEqual([first, second])
  })

  it('uses the oldest message, not a task log, for the next date and ID bound', () => {
    const rows = [message('log:a', '2026-01-01T00:00:00Z'), message('a', date)]
    expect(previousMessagePage(rows)).toEqual({ before: date, beforeId: 'a' })
    expect(previousMessagePage([rows[0]!])).toEqual({})
  })
})
