import { beforeEach, describe, expect, it } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { mount } from '@vue/test-utils'
import LogLine from '../LogLine.vue'
import type { LogEntry } from '../../../types'
import shellCalls from './fixtures/shell-calls.json'

// LogLine hydrates artifact:// links via the guild store.
beforeEach(() => setActivePinia(createPinia()))

function makeLog(overrides: Partial<LogEntry> = {}): LogEntry {
  return {
    line: 'test line',
    timestamp: '2026-01-01T00:00:00Z',
    ...overrides,
  }
}

describe('shell command previews', () => {
  it.each(shellCalls)(
    'shows a compact $runner preview without losing the full command',
    (fixture) => {
      const wrapper = mount(LogLine, {
        props: {
          expanded: true,
          log: makeLog({
            line: fixture.legacyPreview,
            detail: {
              toolType: 'tool_use',
              name: fixture.name,
              input: { command: fixture.command },
            },
          }),
        },
      })
      const preview = wrapper.find('.log-text').text()
      expect(preview).not.toContain('\n')
      expect(preview).toContain('…')
      expect(preview).toContain(`${fixture.command.split('\n').length} lines`)
      expect(wrapper.find('.log-detail-body').element.textContent).toBe(fixture.command)
    },
  )

  it('marks truncated single-line commands', () => {
    const wrapper = mount(LogLine, {
      props: {
        expanded: false,
        log: makeLog({
          line: '▶ bash: truncated',
          detail: {
            toolType: 'tool_use',
            name: 'bash',
            input: { command: 'echo ' + 'word '.repeat(80) },
          },
        }),
      },
    })
    expect(wrapper.find('.log-text').text()).toMatch(/…$/)
    expect(wrapper.find('.log-text').text().length).toBeLessThan(150)
  })
})

describe('Pi widget events', () => {
  it.each([false, true])(
    'keeps the complete widget event available (populated=%s)',
    (populated) => {
      const event = {
        type: 'extension_ui_request',
        id: 'widget-1',
        method: 'setWidget',
        widgetKey: 'subagent-async',
        ...(populated
          ? {
              widgetLines: ['First', '  indented'],
              widgetPlacement: 'belowEditor',
              futureField: { preserve: true },
            }
          : {}),
      }
      const wrapper = mount(LogLine, {
        props: {
          expanded: true,
          log: makeLog({
            line: '[pi-json] extension_ui_request',
            detail: { toolType: 'pi_json', event },
          }),
        },
      })
      expect(wrapper.find('.log-text').text()).toContain(populated ? 'updated' : 'cleared')
      expect(JSON.parse(wrapper.find('.log-detail-raw').text())).toEqual(event)
    },
  )
})

describe('LogLine fallback JSON viewer', () => {
  it('is expandable for unknown toolTypes', () => {
    const log = makeLog({
      line: '[claude-json] error:rate_limited',
      detail: {
        toolType: 'claude_json',
        event: { type: 'error', error: { type: 'rate_limit_error', message: 'Rate limited' } },
      },
    })
    const wrapper = mount(LogLine, { props: { log, expanded: false } })

    // Should show expand icon indicator
    expect(wrapper.find('.log-expand-icon').exists()).toBe(true)
    // Should be clickable (has expandable class)
    expect(wrapper.find('.log-line--expandable').exists()).toBe(true)
  })

  it('shows RAW JSON label when expanded for unknown toolType', async () => {
    const log = makeLog({
      line: '[claude-json] error:rate_limited',
      detail: {
        toolType: 'claude_json',
        event: { type: 'error', error: { type: 'rate_limit_error', message: 'Rate limited' } },
      },
    })
    const wrapper = mount(LogLine, { props: { log, expanded: true } })

    // Should show the raw JSON detail section
    expect(wrapper.find('.log-detail').exists()).toBe(true)
    expect(wrapper.find('.log-detail-label').text()).toBe('RAW JSON')
    // Should have the specialized raw styling
    expect(wrapper.find('.log-detail-raw').exists()).toBe(true)
  })

  it('formats claude_json event payload as prettified JSON when expanded', async () => {
    const log = makeLog({
      line: '[claude-json] error:rate_limited',
      detail: {
        toolType: 'claude_json',
        event: { type: 'error', error: { type: 'rate_limit_error', message: 'Rate limited' } },
      },
    })
    const wrapper = mount(LogLine, { props: { log, expanded: true } })

    const detailBody = wrapper.find('.log-detail-body')
    const text = detailBody.text()
    // Should be prettified JSON with proper indentation
    expect(text).toContain('"type": "error"')
    expect(text).toContain('"error"')
    expect(text).toContain('"rate_limit_error"')
    // Should be formatted with newlines (prettified)
    expect(text).toContain('\n')
  })

  it('shows full detail object when no event property', async () => {
    const log = makeLog({
      line: '[unknown-type] something weird',
      detail: {
        toolType: 'unknown_type' as LogEntry['detail'] extends { toolType?: infer T } ? T : never,
        customField: 'custom value',
        anotherField: 42,
      },
    })
    const wrapper = mount(LogLine, { props: { log, expanded: true } })

    const detailBody = wrapper.find('.log-detail-body')
    const text = detailBody.text()
    // Should show the full detail object
    expect(text).toContain('"toolType"')
    expect(text).toContain('"customField"')
    expect(text).toContain('custom value')
    expect(text).toContain('42')
  })

  it('handles log entry without detail property', async () => {
    const log = makeLog({
      line: 'plain message',
      detail: null,
    })
    const wrapper = mount(LogLine, { props: { log, expanded: false } })

    // Should NOT be expandable when there's no detail
    expect(wrapper.find('.log-line--expandable').exists()).toBe(false)
    expect(wrapper.find('.log-expand-icon').exists()).toBe(false)
  })

  it('renders known tool types normally without fallback', async () => {
    const toolUseLog = makeLog({
      line: '▶ Write',
      detail: {
        toolType: 'tool_use',
        name: 'Write',
        input: { file_path: '/src/test.ts', content: 'file content' },
      },
    })
    const wrapper = mount(LogLine, { props: { log: toolUseLog, expanded: true } })

    // Should show normal tool_use detail (file path for Write tool)
    expect(wrapper.find('.log-detail-label').text()).toBe('/src/test.ts')
    // Should NOT show RAW JSON label
    expect(wrapper.text()).not.toContain('RAW JSON')
  })
})

describe('LogLine Claude event summaries', () => {
  it('shows progress inline and preserves the full payload on expansion', async () => {
    const event = { type: 'tool_progress', tool_name: 'Bash', elapsed_time_seconds: 42 }
    const log = makeLog({
      line: '[claude-json] tool_progress',
      detail: { toolType: 'claude_json', event },
    })
    const wrapper = mount(LogLine, { props: { log, expanded: false } })
    expect(wrapper.find('.log-text').text()).toBe('Bash running · 42s')
    await wrapper.find('.log-line').trigger('click')
    expect(wrapper.emitted('toggle')).toHaveLength(1)
    await wrapper.setProps({ expanded: true })
    expect(JSON.parse(wrapper.find('.log-detail-body').text())).toEqual(event)
  })

  it('escapes event content instead of interpreting HTML or markdown', () => {
    const log = makeLog({
      detail: {
        toolType: 'claude_json',
        event: {
          type: 'system',
          subtype: 'informational',
          content: '<img src=x onerror=alert(1)> **text**',
        },
      },
    })
    const wrapper = mount(LogLine, { props: { log, expanded: false } })
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.find('strong').exists()).toBe(false)
    expect(wrapper.find('.log-text').text()).toContain('<img src=x onerror=alert(1)> **text**')
  })
})

describe('LogLine Claude bash results', () => {
  it('shows the result preview and expands the complete multiline output as plain text', () => {
    const output = 'first line\n  second line\n<img src=x onerror=alert(1)>'
    const log = makeLog({
      line: '  → first line (+2 lines)',
      detail: { toolType: 'tool_result', output, is_error: false },
    })
    const wrapper = mount(LogLine, { props: { log, expanded: true } })
    expect(wrapper.find('.log-text').text()).toContain('first line')
    expect(wrapper.find('.log-detail-label').text()).toBe('OUTPUT')
    expect(wrapper.find('.log-detail-body').element.textContent).toBe(output)
    expect(wrapper.find('img').exists()).toBe(false)
  })
})

describe('LogLine Pi tools', () => {
  it.each([
    ['bash', { command: 'echo hello' }, ['COMMAND', 'echo hello']],
    [
      'edit',
      { path: 'a.ts', oldText: 'old code', newText: 'new code' },
      ['OLD', 'old code', 'NEW', 'new code'],
    ],
    ['write', { path: 'a.ts', content: 'file contents' }, ['a.ts', 'file contents']],
    ['read', { path: 'a.ts', offset: 10, limit: 20 }, ['FILE', 'a.ts', 'offset', 'limit']],
    ['subagent', { task: 'Run tests' }, ['subagent', 'Run tests']],
  ])('renders %s input without losing fields', (name, input, expected) => {
    const log = makeLog({ detail: { toolType: 'tool_use', name, input } })
    const wrapper = mount(LogLine, { props: { log, expanded: true } })
    for (const value of expected) expect(wrapper.find('.log-detail').text()).toContain(value)
  })

  it.each([
    ['  → first (+1 lines)', 'first\nsecond'],
    ['  → ' + 'x'.repeat(120), 'x'.repeat(160)],
  ])('allows expansion of truncated output: %s', (line, output) => {
    const log = makeLog({ line, detail: { toolType: 'tool_result', output } })
    const wrapper = mount(LogLine, { props: { log, expanded: true } })
    expect(wrapper.find('.log-expand-icon').exists()).toBe(true)
    expect(wrapper.find('.log-detail-body').text()).toBe(output)
  })

  it('does not expand output already displayed in full', () => {
    const log = makeLog({ line: '  → done', detail: { toolType: 'tool_result', output: 'done' } })
    expect(
      mount(LogLine, { props: { log, expanded: false } })
        .find('.log-expand-icon')
        .exists(),
    ).toBe(false)
  })

  it('shows actual Pi bash progress and preserves full output alongside raw JSON', () => {
    const event = { type: 'tool_execution_update', toolName: 'bash', toolCallId: 'call-1' }
    const output = 'Running tests\n' + 'x'.repeat(200) + '\n<img src=x onerror=alert(1)>'
    const log = makeLog({ detail: { toolType: 'pi_json', event, output } })
    const wrapper = mount(LogLine, { props: { log, expanded: true } })
    expect(wrapper.find('.log-text').text()).toContain('Running tests')
    expect(wrapper.find('.log-text').text()).not.toContain('onerror')
    expect(wrapper.find('.log-detail-body').element.textContent).toBe(output)
    expect(wrapper.find('img').exists()).toBe(false)
    expect(JSON.parse(wrapper.find('.log-detail-raw').text())).toEqual(event)
  })
})

describe('LogLine Pi extension notifications', () => {
  it.each([
    ['info', 'log-meta'],
    ['warning', 'log-warning'],
    ['error', 'log-error'],
  ])('renders %s notifications safely and keeps the raw payload', (notifyType, className) => {
    const event = {
      type: 'extension_ui_request',
      method: 'notify',
      notifyType,
      message: '\x1b[32m<img src=x> **notice**\x1b[0m',
    }
    const log = makeLog({ detail: { toolType: 'pi_json', event } })
    const wrapper = mount(LogLine, { props: { log, expanded: true } })
    expect(wrapper.find('.log-text').text()).toBe(
      `Notification (${notifyType}) · <img src=x> **notice**`,
    )
    expect(wrapper.find('.log-text').classes()).toContain(className)
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.find('strong').exists()).toBe(false)
    expect(JSON.parse(wrapper.find('.log-detail-body').text())).toEqual(event)
  })
})

describe('LogLine prose and raw output', () => {
  it('uses shared prose styles for assistant markdown', () => {
    const log = makeLog({ level: 'claude', line: '# Summary\n\nReadable text.' })
    const wrapper = mount(LogLine, { props: { log, expanded: false } })
    expect(wrapper.find('.log-text').classes()).toContain('markdown-prose')
  })

  it('keeps raw output outside prose styles and preserves whitespace', () => {
    const log = makeLog({ level: 'worker', line: '[worker]    first\n    second' })
    const wrapper = mount(LogLine, { props: { log, expanded: false } })
    expect(wrapper.find('.markdown-prose').exists()).toBe(false)
    expect(wrapper.find('.log-text').element.textContent).toBe(log.line)
  })
})

describe('LogLine expansion toggle', () => {
  it('emits toggle event when clicked on expandable line', async () => {
    const log = makeLog({
      line: '▶ Bash',
      detail: { toolType: 'tool_use', name: 'Bash', input: { command: 'echo test' } },
    })
    const wrapper = mount(LogLine, { props: { log, expanded: false } })

    await wrapper.find('.log-line').trigger('click')

    expect(wrapper.emitted('toggle')).toHaveLength(1)
  })

  it('does not emit toggle when clicking non-expandable line', async () => {
    const log = makeLog({
      line: 'plain text',
      detail: null,
    })
    const wrapper = mount(LogLine, { props: { log, expanded: false } })

    await wrapper.find('.log-line').trigger('click')

    expect(wrapper.emitted('toggle')).toBeUndefined()
  })
})

describe('LogLine artifact uploads', () => {
  it('renders a worker artifact-upload line as an inline image (#1519)', () => {
    const log = makeLog({ line: '📎 [shot.png](artifact://abc-123)' })
    const wrapper = mount(LogLine, { props: { log, expanded: false } })
    const img = wrapper.find('img.artifact-image')
    expect(img.exists()).toBe(true)
    expect(img.attributes('src')).toContain('/api/artifacts/abc-123/public')
  })
})
