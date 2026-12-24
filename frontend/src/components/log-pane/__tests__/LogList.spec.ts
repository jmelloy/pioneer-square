import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import LogList from '../LogList.vue'
import type { LogEntry } from '../../../types'

// LogLine hydrates artifact:// links via the guild store.
beforeEach(() => setActivePinia(createPinia()))

function toolLog(name: string, toolType: 'tool_use' | 'tool_result' = 'tool_use'): LogEntry {
  return {
    line: `▶ ${name}`,
    timestamp: '2026-01-01T00:00:00Z',
    detail: toolType === 'tool_result' ? { toolType } : { toolType, name },
  }
}

function textLog(line: string): LogEntry {
  return { line, timestamp: '2026-01-01T00:00:00Z' }
}

function thinkingLog(text: string): LogEntry {
  return {
    line: `[thinking] ${text}`,
    timestamp: '2026-01-01T00:00:00Z',
    detail: { toolType: 'thinking', input: text, summary: text, fullText: text },
  }
}

describe('assistant response messages', () => {
  function chunk(text: string, messageId = 'message-1', second = 0): LogEntry {
    return {
      line: text.trim() || '\n',
      timestamp: `2026-01-01T00:00:0${second}Z`,
      detail: { toolType: 'assistant_message', messageId, text },
    }
  }

  it('streams one Markdown response with one timestamp and a real table', async () => {
    const logs = [chunk('**Yes—all three.**\n')]
    const wrapper = mount(LogList, { props: { logs } })
    expect(wrapper.findAll('.log-time')).toHaveLength(1)
    await wrapper.setProps({
      logs: [
        ...logs,
        chunk('\n', 'message-1', 1),
        chunk('| Environment | Count |\n', 'message-1', 2),
        chunk('|---|---:|\n', 'message-1', 3),
        chunk('| Development | 6106 |\n', 'message-1', 4),
        chunk('\nZero backlog.', 'message-1', 5),
      ],
    })
    expect(wrapper.findAll('.log-time')).toHaveLength(1)
    expect(wrapper.find('table').exists()).toBe(true)
    expect(wrapper.find('td').text()).toBe('Development')
    expect(wrapper.find('strong').text()).toBe('Yes—all three.')
    expect(wrapper.find('.log-text p').text()).toBe('Zero backlog.')
    expect(wrapper.find('.log-expand-icon').exists()).toBe(false)
    expect(logs[0]!.line).toBe('**Yes—all three.**')
  })

  it('keeps separate responses and worker status entries separate', () => {
    const wrapper = mount(LogList, {
      props: {
        logs: [
          chunk('First'),
          { ...textLog('[pi] Waiting for your next message…'), level: 'worker' },
          chunk('Second', 'message-2'),
        ],
      },
    })
    expect(wrapper.findAll('.log-time')).toHaveLength(3)
    expect(wrapper.text()).toContain('Waiting for your next message')
  })

  it('leaves historical logs without message IDs unchanged', () => {
    const wrapper = mount(LogList, { props: { logs: [textLog('First'), textLog('Second')] } })
    expect(wrapper.findAll('.log-time')).toHaveLength(2)
  })
})

describe('LogList turn grouping', () => {
  it('renders plain lines normally when there are no tool calls', () => {
    const logs = [textLog('hello'), textLog('world')]
    const wrapper = mount(LogList, { props: { logs } })

    expect(wrapper.text()).toContain('hello')
    expect(wrapper.text()).toContain('world')
    expect(wrapper.find('.turn-summary').exists()).toBe(false)
  })

  it('groups a run of consecutive tool_use/tool_result entries into one collapsed turn', () => {
    const logs = [
      textLog('starting up'),
      toolLog('Edit', 'tool_use'),
      toolLog('Edit', 'tool_result'),
      toolLog('Bash', 'tool_use'),
      toolLog('Bash', 'tool_result'),
      textLog('all done'),
    ]
    const wrapper = mount(LogList, { props: { logs } })

    const summary = wrapper.find('.turn-summary')
    expect(summary.exists()).toBe(true)
    expect(summary.text()).toContain('Turn 1')
    expect(summary.text()).toContain('edit × 1')
    expect(summary.text()).toContain('bash × 1')
    expect(summary.text()).toContain('2 tool calls')

    // Collapsed by default: no full log lines for the grouped tool entries.
    expect(wrapper.find('.turn-body').exists()).toBe(false)
  })

  it('expands a turn to reveal its full log lines on click', async () => {
    const logs = [
      toolLog('Read', 'tool_use'),
      toolLog('Read', 'tool_result'),
      toolLog('Bash', 'tool_use'),
      toolLog('Bash', 'tool_result'),
    ]
    const wrapper = mount(LogList, { props: { logs } })

    expect(wrapper.find('.turn-body').exists()).toBe(false)
    await wrapper.find('.turn-summary').trigger('click')
    expect(wrapper.find('.turn-body').exists()).toBe(true)
  })

  it('renders a single tool call directly instead of collapsing it into a turn', () => {
    const logs = [toolLog('Read', 'tool_use'), toolLog('Read', 'tool_result')]
    const wrapper = mount(LogList, { props: { logs } })

    expect(wrapper.find('.turn-summary').exists()).toBe(false)
    expect(wrapper.text()).toContain('▶ Read')
    // Both entries (tool_use + tool_result) should render inline, not be
    // swallowed by an accidental turn summary rendering alongside them.
    expect(wrapper.findAll('.log-line')).toHaveLength(2)
  })

  it('groups tool calls interleaved with thinking blocks into a single turn', () => {
    // Mirrors real Claude transcripts: each tool call is preceded by its own
    // thinking block, so a 5-bash-call turn looks like
    // thinking, tool_use, tool_result, thinking, tool_use, tool_result, ...
    const logs: LogEntry[] = []
    for (let i = 0; i < 5; i++) {
      logs.push(
        thinkingLog(`step ${i}`),
        toolLog('Bash', 'tool_use'),
        toolLog('Bash', 'tool_result'),
      )
    }
    const wrapper = mount(LogList, { props: { logs } })

    const summaries = wrapper.findAll('.turn-summary')
    expect(summaries).toHaveLength(1)
    expect(summaries[0].text()).toContain('Turn 1')
    expect(summaries[0].text()).toContain('bash × 5')
    expect(summaries[0].text()).toContain('5 tool calls')

    // Collapsed by default: none of the individual tool calls are visible.
    expect(wrapper.find('.turn-body').exists()).toBe(false)
  })

  it('numbers multiple turns sequentially, separated by non-tool lines', () => {
    const logs = [
      toolLog('Edit', 'tool_use'),
      toolLog('Edit', 'tool_result'),
      toolLog('Write', 'tool_use'),
      toolLog('Write', 'tool_result'),
      textLog('thinking about next step'),
      toolLog('Bash', 'tool_use'),
      toolLog('Bash', 'tool_result'),
      toolLog('Read', 'tool_use'),
      toolLog('Read', 'tool_result'),
    ]
    const wrapper = mount(LogList, { props: { logs } })

    const summaries = wrapper.findAll('.turn-summary')
    expect(summaries).toHaveLength(2)
    expect(summaries[0].text()).toContain('Turn 1')
    expect(summaries[1].text()).toContain('Turn 2')
  })

  it('hides content-free system thinking token bookkeeping rows', () => {
    const logs: LogEntry[] = [
      textLog('before'),
      {
        line: '[claude-json] system:thinking_tokens',
        timestamp: '2026-01-01T00:00:00Z',
        detail: {
          toolType: 'claude_json',
          event: { type: 'system', subtype: 'thinking_tokens', tokens: 123 },
        },
      },
      textLog('after'),
    ]
    const wrapper = mount(LogList, { props: { logs } })

    expect(wrapper.text()).toContain('before')
    expect(wrapper.text()).toContain('after')
    expect(wrapper.text()).not.toContain('system:thinking_tokens')
    expect(wrapper.findAll('.log-line')).toHaveLength(2)
  })
})

function piUiLog(event: Record<string, unknown>): LogEntry {
  return {
    line: '[pi-json] extension_ui_request',
    timestamp: '2026-01-01T00:00:00Z',
    detail: { toolType: 'pi_json', event: { type: 'extension_ui_request', ...event } },
  }
}

describe('LogList Pi extension status', () => {
  it('replaces statuses by key, strips ANSI, and retains the latest raw payload', async () => {
    const first = piUiLog({ method: 'setStatus', statusKey: 'ponytail', statusText: 'idle' })
    const wrapper = mount(LogList, { props: { logs: [first] } })
    const latest = piUiLog({
      method: 'setStatus',
      statusKey: 'ponytail',
      statusText: '\x1b[32mworking\x1b[39m',
    })
    await wrapper.setProps({
      logs: [
        first,
        latest,
        piUiLog({
          method: 'setStatus',
          statusKey: 'other',
          statusText: '<img src=x> ready',
        }),
      ],
    })
    expect(wrapper.findAll('.pi-status')).toHaveLength(2)
    expect(wrapper.find('.pi-status summary').text()).toBe('working')
    expect(wrapper.find('.pi-status pre').text()).toContain('\\u001b[32m')
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.findAll('.log-line')).toHaveLength(0)
    expect(wrapper.find('.logs-empty').exists()).toBe(true)
  })

  it('clears omitted and empty statuses without affecting other keys', async () => {
    const logs = [
      piUiLog({ method: 'setStatus', statusKey: 'a', statusText: 'A' }),
      piUiLog({ method: 'setStatus', statusKey: 'b', statusText: 'B' }),
    ]
    const wrapper = mount(LogList, { props: { logs } })
    await wrapper.setProps({ logs: [...logs, piUiLog({ method: 'setStatus', statusKey: 'a' })] })
    expect(wrapper.findAll('.pi-status')).toHaveLength(1)
    expect(wrapper.find('.pi-status summary').text()).toBe('B')
    await wrapper.setProps({
      logs: [
        ...logs,
        piUiLog({ method: 'setStatus', statusKey: 'a', statusText: '' }),
        piUiLog({ method: 'setStatus', statusKey: 'b', statusText: '' }),
      ],
    })
    expect(wrapper.find('.pi-status-bar').exists()).toBe(false)
  })

  it('resets on a new subprocess before processing startup extension status', () => {
    const wrapper = mount(LogList, {
      props: {
        logs: [
          piUiLog({ method: 'setStatus', statusKey: 'old', statusText: 'old status' }),
          textLog('[pi] Starting: next task'),
          piUiLog({ method: 'setStatus', statusKey: 'new', statusText: 'new status' }),
          textLog('[pi] agent started'),
        ],
      },
    })
    expect(wrapper.find('.pi-status-bar').text()).not.toContain('old status')
    expect(wrapper.find('.pi-status summary').text()).toBe('new status')
  })

  it('keeps worker-wide status events inline instead of merging different agents', () => {
    const wrapper = mount(LogList, {
      props: {
        groupPiStatuses: false,
        logs: [
          piUiLog({ method: 'setStatus', statusKey: 'same', statusText: 'agent one' }),
          piUiLog({ method: 'setStatus', statusKey: 'same', statusText: 'agent two' }),
        ],
      },
    })
    expect(wrapper.find('.pi-status-bar').exists()).toBe(false)
    expect(wrapper.findAll('.log-line')).toHaveLength(2)
    expect(wrapper.text()).toContain('agent one')
    expect(wrapper.text()).toContain('agent two')
  })

  it('leaves unknown and malformed requests inspectable', () => {
    const wrapper = mount(LogList, {
      props: {
        logs: [
          piUiLog({ method: 'future_method' }),
          piUiLog({ method: 'setStatus', statusKey: 'bad', statusText: 42 }),
        ],
      },
    })
    expect(wrapper.find('.pi-status-bar').exists()).toBe(false)
    expect(wrapper.findAll('.log-line--expandable')).toHaveLength(2)
  })

  it('does not carry badges across log scopes', async () => {
    const wrapper = mount(LogList, {
      props: { logs: [piUiLog({ method: 'setStatus', statusKey: 'a', statusText: 'old task' })] },
    })
    await wrapper.setProps({ logs: [textLog('new task')] })
    expect(wrapper.find('.pi-status-bar').exists()).toBe(false)
  })
})

describe('LogList Pi dialogs', () => {
  it('keeps historical views read-only and removes resolved requests for all viewers', async () => {
    const request = piUiLog({ id: 'req', method: 'confirm', title: 'Allow?' })
    const wrapper = mount(LogList, { props: { logs: [request] } })
    expect(wrapper.find('.pi-dialog').exists()).toBe(false)
    const respondToPiUi = vi.fn().mockResolvedValue(undefined)
    await wrapper.setProps({ respondToPiUi })
    expect(wrapper.find('.pi-dialog').exists()).toBe(true)
    const resolved: LogEntry = {
      line: '[pi] Dialog answered',
      timestamp: '',
      detail: {
        toolType: 'pi_json',
        event: { type: 'extension_ui_resolved', id: 'req', status: 'answered' },
      },
    }
    await wrapper.setProps({ logs: [request, resolved] })
    expect(wrapper.find('.pi-dialog').exists()).toBe(false)
    expect(respondToPiUi).not.toHaveBeenCalled()
  })

  it('discards requests from previous processes and disables interaction when the run stops', async () => {
    const wrapper = mount(LogList, {
      props: {
        respondToPiUi: vi.fn().mockResolvedValue(undefined),
        logs: [
          piUiLog({ id: 'old', method: 'input', title: 'Old?' }),
          textLog('[pi] Starting: next run'),
          piUiLog({ id: 'new', method: 'confirm', title: 'New?' }),
        ],
      },
    })
    expect(wrapper.findAll('.pi-dialog')).toHaveLength(1)
    expect(wrapper.find('.pi-dialog').text()).toContain('New?')
    await wrapper.setProps({ respondToPiUi: undefined })
    expect(wrapper.find('.pi-dialog').exists()).toBe(false)
  })
})

function toolUpdate(id: string, output: string): LogEntry {
  return {
    line: '[pi] bash running',
    timestamp: '2026-01-01T00:00:00Z',
    detail: {
      toolType: 'pi_json',
      event: { type: 'tool_execution_update', toolName: 'bash', toolCallId: id },
      output,
    },
  }
}

describe('LogList Pi tool execution updates', () => {
  it('shows one current output per call and keeps full history behind raw events', async () => {
    const wrapper = mount(LogList, {
      props: {
        logs: [
          toolUpdate('a', 'a1'),
          toolUpdate('b', 'b1'),
          toolUpdate('a', 'a2'),
          toolUpdate('a', 'a3'),
        ],
      },
    })
    const groups = wrapper.findAll('.event-group')
    expect(groups).toHaveLength(2)
    expect(groups[0].text()).toContain('bash · running')
    expect(groups[0].text()).not.toContain('a1')
    expect(wrapper.findAll('.log-line')).toHaveLength(0)
    await groups[0].find('button').trigger('click')
    expect(groups[0].findAll('.pi-tool-output')).toHaveLength(1)
    expect(groups[0].find('.pi-tool-output').text()).toBe('a3')
    expect(groups[0].text()).not.toContain('a1')
    const raw = groups[0].find<HTMLDetailsElement>('.pi-tool-raw')
    raw.element.open = true
    await raw.trigger('toggle')
    expect(raw.find('pre').text()).toContain('a1')
    expect(raw.find('pre').text()).toContain('a3')
  })

  it('combines call, progress and result into one completed tool summary', async () => {
    const start: LogEntry = {
      ...toolLog('bash'),
      detail: {
        toolType: 'tool_use',
        name: 'bash',
        toolCallId: 'a',
        input: { command: 'echo done' },
      },
    }
    const end: LogEntry = {
      ...toolLog('bash', 'tool_result'),
      detail: {
        toolType: 'tool_result',
        name: 'bash',
        toolCallId: 'a',
        output: 'done',
        is_error: false,
      },
    }
    const wrapper = mount(LogList, { props: { logs: [start, toolUpdate('a', 'done'), end] } })
    expect(wrapper.findAll('.event-group')).toHaveLength(1)
    expect(wrapper.findAll('.log-line')).toHaveLength(0)
    expect(wrapper.find('.event-summary').text()).toContain('echo done · completed')
    expect(wrapper.find('.event-summary').text()).not.toContain('running')
    await wrapper.find('.event-summary').trigger('click')
    expect(wrapper.findAll('.log-line')).toHaveLength(1)
    expect(wrapper.find('.pi-tool-output').text()).toBe('done')
    await wrapper.find('.log-line').trigger('click')
    expect(wrapper.find('.log-detail-body').text()).toBe('echo done')
    await wrapper.setProps({ logs: [start, toolUpdate('a', 'done'), end, toolUpdate('a', 'late')] })
    expect(wrapper.find('.event-summary').text()).toContain('completed')
    expect(wrapper.find('.pi-tool-output').text()).toBe('done')
  })

  it('retains failure status and keeps concurrent calls separate', () => {
    const wrapper = mount(LogList, {
      props: {
        logs: [
          {
            ...toolLog('bash'),
            detail: {
              toolType: 'tool_use',
              name: 'bash',
              toolCallId: 'a',
              input: { command: 'false' },
            },
          },
          {
            ...toolLog('bash'),
            detail: {
              toolType: 'tool_use',
              name: 'bash',
              toolCallId: 'b',
              input: { command: 'echo ok' },
            },
          },
          {
            ...toolLog('bash', 'tool_result'),
            detail: {
              toolType: 'tool_result',
              name: 'bash',
              toolCallId: 'a',
              is_error: true,
              output: 'failed',
            },
          },
          toolUpdate('a', 'late'),
          {
            ...toolLog('bash', 'tool_result'),
            detail: {
              toolType: 'tool_result',
              name: 'bash',
              toolCallId: 'a',
              is_error: false,
              output: 'late success',
            },
          },
        ],
      },
    })
    const summaries = wrapper.findAll('.event-summary')
    expect(summaries).toHaveLength(2)
    expect(summaries[0]!.text()).toContain('false · failed')
    expect(summaries[1]!.text()).toContain('echo ok · running')
  })

  it('shows cumulative output once and preserves expansion as updates arrive', async () => {
    const wrapper = mount(LogList, { props: { logs: [toolUpdate('a', 'first')] } })
    await wrapper.find('.event-summary').trigger('click')
    await wrapper.setProps({
      logs: [toolUpdate('a', 'first'), toolUpdate('a', 'first\nsecond')],
    })
    expect(wrapper.find('.event-summary').attributes('aria-expanded')).toBe('true')
    expect(wrapper.find('.pi-tool-output').text()).toBe('first\nsecond')
    expect(wrapper.findAll('.pi-tool-output')).toHaveLength(1)
  })

  it('keeps widgets out of the timeline and displays their latest keyed state', async () => {
    const first = piUiLog({ method: 'setWidget', widgetKey: 'example', widgetLines: ['first'] })
    const latest = piUiLog({ method: 'setWidget', widgetKey: 'example', widgetLines: ['latest'] })
    const wrapper = mount(LogList, { props: { logs: [first, latest] } })
    expect(wrapper.findAll('.log-line')).toHaveLength(0)
    expect(wrapper.find('.pi-widgets').text()).toContain('latest')
    expect(wrapper.find('.pi-widgets').text()).not.toContain('first')
    await wrapper.setProps({ logs: [first, latest], groupPiStatuses: false })
    expect(wrapper.findAll('.log-line')).toHaveLength(2)
    expect(wrapper.find('.pi-widgets').exists()).toBe(false)
  })

  it('keeps lazy raw widget history after replacement, clear and subprocess reset', async () => {
    const first = piUiLog({
      method: 'setWidget',
      widgetKey: 'fleet',
      widgetLines: ['needs attention'],
    })
    const latest = piUiLog({ method: 'setWidget', widgetKey: 'fleet', widgetLines: ['complete'] })
    const clear = piUiLog({ method: 'setWidget', widgetKey: 'fleet' })
    const wrapper = mount(LogList, {
      props: { logs: [first, latest, clear, textLog('[pi] Starting: next')] },
    })
    expect(wrapper.find('.pi-widgets').exists()).toBe(false)
    expect(wrapper.find('.pi-widget-history summary').text()).toContain('3')
    expect(wrapper.find('.pi-widget-history pre').exists()).toBe(false)
    const history = wrapper.find<HTMLDetailsElement>('.pi-widget-history')
    history.element.open = true
    await history.trigger('toggle')
    expect(history.find('pre').text()).toContain('needs attention')
    expect(history.find('pre').text()).toContain('complete')
    expect(wrapper.findAll('.log-line')).toHaveLength(1)
    wrapper.vm.reset()
    await nextTick()
    expect(history.element.open).toBe(false)
    expect(history.find('pre').exists()).toBe(false)
    history.element.open = true
    await history.trigger('toggle')
    expect(history.find('pre').text()).toContain('needs attention')
    await wrapper.setProps({ groupPiStatuses: false })
    expect(wrapper.find('.pi-widget-history').exists()).toBe(false)
    expect(wrapper.findAll('.log-line')).toHaveLength(4)
  })

  it('does not merge the same toolCallId across subprocesses', () => {
    const wrapper = mount(LogList, {
      props: {
        logs: [toolUpdate('a', 'old'), textLog('[pi] Starting: next'), toolUpdate('a', 'new')],
      },
    })
    expect(wrapper.findAll('.event-group')).toHaveLength(2)
  })
})

function setScrollMetrics(
  el: HTMLElement,
  {
    scrollTop,
    scrollHeight,
    clientHeight,
  }: { scrollTop: number; scrollHeight: number; clientHeight: number },
) {
  Object.defineProperty(el, 'scrollHeight', { value: scrollHeight, configurable: true })
  Object.defineProperty(el, 'clientHeight', { value: clientHeight, configurable: true })
  el.scrollTop = scrollTop
}

describe('LogList Claude event groups', () => {
  function eventLog(event: Record<string, unknown>): LogEntry {
    return {
      line: '[claude-json]',
      timestamp: '2026-01-01T00:00:00Z',
      detail: { toolType: 'claude_json', event: { session_id: 's-1', ...event } },
    }
  }

  it('updates an expanded lifecycle group in place and exposes the original JSON', async () => {
    const start = eventLog({
      type: 'system',
      subtype: 'task_started',
      task_id: 'bg-1',
      description: 'command '.repeat(100),
    })
    const wrapper = mount(LogList, { props: { logs: [start] } })
    expect(wrapper.text().length).toBeLessThan(220)
    await wrapper.find('.event-summary').trigger('click')
    await wrapper.find('.log-line').trigger('click')
    expect(wrapper.find('.log-detail-raw').text()).toContain('command '.repeat(100).trim())

    const completion = eventLog({
      type: 'system',
      subtype: 'task_notification',
      task_id: 'bg-1',
      status: 'completed',
      summary: 'Passed',
    })
    await wrapper.setProps({ logs: [start, completion] })
    expect(wrapper.findAll('.event-summary')).toHaveLength(1)
    expect(wrapper.find('.event-summary').text()).toContain('completed · Passed')
    expect(wrapper.find('.event-summary').attributes('aria-expanded')).toBe('true')
    expect(wrapper.findAll('.log-line')).toHaveLength(2)
  })

  it('keeps tool failures outside collapsed turns', () => {
    const failure: LogEntry = {
      line: '  → permission denied',
      timestamp: '',
      detail: { toolType: 'tool_result', output: 'permission denied', is_error: true },
    }
    const wrapper = mount(LogList, { props: { logs: [toolLog('Bash'), toolLog('Read'), failure] } })
    expect(wrapper.find('.turn-summary').exists()).toBe(true)
    expect(wrapper.find('.log-error').text()).toContain('Tool failed ·')
    expect(wrapper.find('.log-error').text()).toContain('permission denied')
  })
})

describe('LogList auto-scroll', () => {
  it('scrolls to the bottom when new logs arrive while already near the bottom', async () => {
    const logs = [textLog('one')]
    const wrapper = mount(LogList, { props: { logs } })
    const el = wrapper.vm.bodyEl as HTMLElement
    setScrollMetrics(el, { scrollTop: 40, scrollHeight: 100, clientHeight: 50 })

    await wrapper.setProps({ logs: [...logs, textLog('two')] })
    await nextTick()

    expect(el.scrollTop).toBe(el.scrollHeight)
  })

  it('does not scroll when new logs arrive while the user has scrolled away from the bottom', async () => {
    const logs = [textLog('one')]
    const wrapper = mount(LogList, { props: { logs } })
    const el = wrapper.vm.bodyEl as HTMLElement
    setScrollMetrics(el, { scrollTop: 0, scrollHeight: 1000, clientHeight: 100 })

    await wrapper.setProps({ logs: [...logs, textLog('two')] })
    await nextTick()

    expect(el.scrollTop).toBe(0)
  })
})
