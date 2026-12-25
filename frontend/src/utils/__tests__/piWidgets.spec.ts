import { describe, expect, it } from 'vitest'
import type { LogEntry } from '../../types'
import { collectPiWidgets, parsePiSubagentSnapshot, piWidgetEvent } from '../piWidgets'

function widget(widgetKey: string, widgetLines?: unknown): LogEntry {
  return {
    line: 'Widget updated',
    timestamp: '2026-01-01T00:00:00Z',
    detail: {
      toolType: 'pi_json',
      event: { type: 'extension_ui_request', method: 'setWidget', widgetKey, widgetLines },
    },
  }
}

function snapshot() {
  return {
    kind: 'pi-subagents.async-status-snapshot',
    version: 1,
    generatedAt: 123,
    caps: {
      maxRuns: 20,
      maxChildrenPerNode: 8,
      maxDepth: 3,
      maxStringLength: 160,
      maxSerializedBytes: 32768,
    },
    omitted: { runs: 0, children: 0, byteLimitExceeded: false },
    runs: [
      {
        id: 'run-a',
        kind: 'workflow',
        label: 'Review',
        state: 'running',
        children: [
          {
            id: 'child-a',
            kind: 'step',
            label: 'Issue fit',
            state: 'running',
            activity: { state: 'needs_attention', currentTool: 'contact_supervisor' },
            progressText: 'Waiting for a decision',
          },
        ],
      },
    ],
  }
}

const lines = (value: unknown) => [`PI_SUBAGENT_ASYNC_JSON:${JSON.stringify(value)}`]

describe('collectPiWidgets', () => {
  it('replaces by raw key, keeps independent keys, and sanitizes text', () => {
    const widgets = collectPiWidgets([
      widget('fleet', ['old']),
      widget('other', ['other']),
      widget('fleet', ['\x1b[32m<img src=x> latest\x1b[0m']),
    ])
    expect([...widgets.keys()]).toEqual(['fleet', 'other'])
    expect(widgets.get('fleet')?.lines).toEqual(['<img src=x> latest'])
    expect(widgets.get('other')?.lines).toEqual(['other'])
  })

  it.each([{ clear: undefined }, { clear: [] }])(
    'removes only the cleared widget (%j)',
    ({ clear }) => {
      expect([
        ...collectPiWidgets([widget('a', ['a']), widget('b', ['b']), widget('a', clear)]).keys(),
      ]).toEqual(['b'])
    },
  )

  it('clears all widgets on a Pi subprocess start, not agent_start', () => {
    const first = widget('old', ['old'])
    const agentStart: LogEntry = {
      ...first,
      detail: { toolType: 'pi_json', event: { type: 'agent_start' } },
    }
    expect(collectPiWidgets([first, agentStart]).size).toBe(1)
    expect([
      ...collectPiWidgets([
        first,
        { line: '[pi] Starting: pi --mode rpc', timestamp: first.timestamp },
        widget('new', ['new']),
      ]).keys(),
    ]).toEqual(['new'])
  })

  it('ignores malformed widget events rather than clearing existing state', () => {
    const first = widget('a', ['keep'])
    expect(collectPiWidgets([first, widget('a', [12])]).get('a')?.lines).toEqual(['keep'])
    expect(piWidgetEvent(widget('', ['bad']).detail)).toBeUndefined()
    expect(piWidgetEvent({ ...first.detail, toolType: 'claude_json' })).toBeUndefined()
    expect(
      piWidgetEvent({ ...first.detail, event: { method: 'setWidget', widgetKey: 'a' } }),
    ).toBeUndefined()
  })

  it('bounds fallback text and visibly marks truncation', () => {
    const result = collectPiWidgets([
      widget(
        'big',
        Array.from({ length: 100 }, () => 'x'.repeat(4096)),
      ),
    ])
    const big = result.get('big')!
    expect(big.truncated).toBe(true)
    expect(big.lines.join('\n').length).toBeLessThanOrEqual(32768)
    expect(big.lines.length).toBeLessThanOrEqual(64)
  })
})

describe('parsePiSubagentSnapshot', () => {
  it('adapts v1 nodes and child activity without copying unrelated content', () => {
    const value = snapshot()
    const adapted = parsePiSubagentSnapshot(['Human readable heading', ...lines(value)])!
    expect(adapted.runs[0]?.children[0]).toMatchObject({
      label: 'Issue fit',
      state: 'running',
      activity: { state: 'needs_attention', currentTool: 'contact_supervisor' },
      progressText: 'Waiting for a decision',
    })
    expect(adapted.omitted).toEqual(value.omitted)
    expect(adapted.runs[0]).not.toHaveProperty('kind')
  })

  it.each([
    ['invalid JSON', ['PI_SUBAGENT_ASYNC_JSON:{']],
    ['unsupported version', lines({ ...snapshot(), version: 2 })],
    ['wrong kind', lines({ ...snapshot(), kind: 'unrecognized' })],
    ['missing omission metadata', lines({ ...snapshot(), omitted: undefined })],
    [
      'negative omitted count',
      lines({ ...snapshot(), omitted: { runs: -1, children: 0, byteLimitExceeded: false } }),
    ],
    ['invalid runs', lines({ ...snapshot(), runs: {} })],
    ['null node', lines({ ...snapshot(), runs: [null] })],
    [
      'invalid node kind',
      lines({ ...snapshot(), runs: [{ ...snapshot().runs[0], kind: ['workflow'] }] }),
    ],
    [
      'invalid lifecycle state',
      lines({ ...snapshot(), runs: [{ ...snapshot().runs[0], state: 'mystery' }] }),
    ],
    [
      'invalid activity',
      lines({ ...snapshot(), runs: [{ ...snapshot().runs[0], activity: { currentTool: [] } }] }),
    ],
    ['duplicate payload lines', [...lines(snapshot()), ...lines(snapshot())]],
  ])('rejects %s to safe text fallback', (_name, input) => {
    expect(parsePiSubagentSnapshot(input)).toBeUndefined()
    const fallback = collectPiWidgets([widget('subagent-async', input)]).get('subagent-async')!
    expect(fallback.snapshot).toBeUndefined()
    expect(fallback.lines.length).toBeGreaterThan(0)
  })

  it('accepts nested child progress through the supported depth', () => {
    const leaf = { id: 'nested', kind: 'step', label: 'Nested check', state: 'complete' }
    let node = { ...leaf, children: [] as unknown[] }
    for (let i = 0; i < 3; i++) node = { ...leaf, children: [node] }
    const adapted = parsePiSubagentSnapshot(lines({ ...snapshot(), runs: [node] }))!
    expect(adapted.runs[0]?.children[0]?.children[0]?.children[0]?.label).toBe('Nested check')
  })

  it('rejects excessive serialized bytes before parsing, including multibyte text', () => {
    expect(parsePiSubagentSnapshot([`PI_SUBAGENT_ASYNC_JSON:${' '.repeat(65537)}`])).toBeUndefined()
    const value = { ...snapshot(), padding: Array.from({ length: 40 }, () => '界'.repeat(1000)) }
    expect(JSON.stringify(value).length).toBeLessThan(65536)
    expect(parsePiSubagentSnapshot(lines(value))).toBeUndefined()
  })

  it('rejects excessive strings, arrays, properties, and nested unknown metadata', () => {
    expect(
      parsePiSubagentSnapshot(lines({ ...snapshot(), extra: 'x'.repeat(2049) })),
    ).toBeUndefined()
    expect(
      parsePiSubagentSnapshot(lines({ ...snapshot(), extra: Array(65).fill(0) })),
    ).toBeUndefined()
    expect(
      parsePiSubagentSnapshot(
        lines({
          ...snapshot(),
          extra: Object.fromEntries(Array.from({ length: 65 }, (_, i) => [i, 0])),
        }),
      ),
    ).toBeUndefined()
    let nested: unknown = 0
    for (let i = 0; i < 20; i++) nested = { nested }
    expect(parsePiSubagentSnapshot(lines({ ...snapshot(), extra: nested }))).toBeUndefined()
    expect(
      parsePiSubagentSnapshot(
        lines({ ...snapshot(), extra: Array.from({ length: 64 }, () => Array(64).fill(0)) }),
      ),
    ).toBeUndefined()
  })

  it('enforces independent run, child, node count, and node depth caps', () => {
    const node = snapshot().runs[0]!
    expect(
      parsePiSubagentSnapshot(lines({ ...snapshot(), runs: Array(21).fill(node) })),
    ).toBeUndefined()
    expect(
      parsePiSubagentSnapshot(
        lines({ ...snapshot(), runs: [{ ...node, children: Array(9).fill(node.children[0]) }] }),
      ),
    ).toBeUndefined()
    let deep = { ...node, children: [] as unknown[] }
    for (let i = 0; i < 4; i++) deep = { ...node, children: [deep] }
    expect(parsePiSubagentSnapshot(lines({ ...snapshot(), runs: [deep] }))).toBeUndefined()
    const leaf = { id: 'n', kind: 'step', label: 'n', state: 'running' }
    const wide = { ...leaf, children: Array(8).fill({ ...leaf, children: Array(8).fill(leaf) }) }
    expect(
      parsePiSubagentSnapshot(lines({ ...snapshot(), runs: Array(4).fill(wide) })),
    ).toBeUndefined()
  })

  it('validates metadata and optional node counts instead of trusting advertised caps', () => {
    const value = snapshot()
    expect(
      parsePiSubagentSnapshot(lines({ ...value, caps: { ...value.caps, maxDepth: '3' } })),
    ).toBeUndefined()
    expect(parsePiSubagentSnapshot(lines({ ...value, generatedAt: null }))).toBeUndefined()
    expect(
      parsePiSubagentSnapshot(lines({ ...value, runs: [{ ...value.runs[0], startedAt: -1 }] })),
    ).toBeUndefined()
    expect(
      parsePiSubagentSnapshot(
        lines({ ...value, runs: [{ ...value.runs[0], activity: { turnCount: 1.5 } }] }),
      ),
    ).toBeUndefined()
  })
})
