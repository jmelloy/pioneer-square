import { afterEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import type { LogEntry } from '../../../types'
import PiWidgets from '../PiWidgets.vue'

afterEach(() => vi.restoreAllMocks())

function widget(widgetKey: string, widgetLines?: string[]): LogEntry {
  return {
    line: 'Widget updated',
    timestamp: '2026-01-01T00:00:00Z',
    detail: {
      toolType: 'pi_json',
      event: { type: 'extension_ui_request', method: 'setWidget', widgetKey, widgetLines },
    },
  }
}

function snapshotLog(omitted = { runs: 0, children: 0, byteLimitExceeded: false }): LogEntry {
  return widget('subagent-async', [
    `PI_SUBAGENT_ASYNC_JSON:${JSON.stringify({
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
      omitted,
      runs: [
        {
          id: 'run-a',
          kind: 'workflow',
          label: 'Review fleet',
          state: 'running',
          children: [
            {
              id: 'child-a',
              kind: 'step',
              label: 'Issue fit',
              state: 'running',
              agent: 'reviewer',
              activity: {
                state: 'needs_attention',
                currentTool: 'contact_supervisor',
                toolCount: 2,
                turnCount: 1,
              },
              progressText: 'Waiting for a decision',
            },
            { id: 'child-b', kind: 'step', label: 'Tests', state: 'complete' },
          ],
        },
      ],
    })}`,
  ])
}

describe('PiWidgets', () => {
  it('renders the latest keyed widget as safe text in native accessible details', async () => {
    const wrapper = mount(PiWidgets, {
      props: {
        logs: [
          widget('custom', ['old']),
          widget('custom', ['\x1b[32m<img src=x onerror=alert(1)>latest\x1b[0m']),
        ],
      },
    })
    expect(wrapper.findAll('.pi-widgets > details')).toHaveLength(1)
    expect(wrapper.find('details > summary').text()).toContain('custom')
    expect(wrapper.find('pre').text()).toBe('<img src=x onerror=alert(1)>latest')
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.find('button').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('old')
    await wrapper.setProps({ logs: [widget('custom', ['new']), widget('custom')] })
    expect(wrapper.find('details').exists()).toBe(false)
    expect(wrapper.find('.pi-widgets').exists()).toBe(false)
  })

  it('removes all panels at subprocess reset', async () => {
    const logs = [widget('a', ['a']), widget('b', ['b'])]
    const wrapper = mount(PiWidgets, { props: { logs } })
    await wrapper.setProps({ logs: [...logs, { line: '[pi] Starting: pi', timestamp: '' }] })
    expect(wrapper.find('details').exists()).toBe(false)
  })

  it('shows native fleet labels, lifecycle, child progress, activity, and attention even in summary', () => {
    const wrapper = mount(PiWidgets, { props: { logs: [snapshotLog()] } })
    expect(wrapper.find('details').attributes('open')).toBeDefined()
    expect(wrapper.find('summary').text()).toContain('Needs attention')
    for (const text of [
      'Review fleet',
      'running',
      'Issue fit',
      'reviewer',
      'Tests',
      'complete',
      '1/2 children complete',
      'contact_supervisor',
      'Waiting for a decision',
    ]) {
      expect(wrapper.text()).toContain(text)
    }
    expect(wrapper.find('.needs-attention').exists()).toBe(true)
    expect(wrapper.find('pre').exists()).toBe(false)
    expect(wrapper.find('button, a, input, iframe, script').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('PI_SUBAGENT_ASYNC_JSON:')
  })

  it('sanitizes labels and activity in native snapshots', () => {
    const log = snapshotLog()
    const event = log.detail!.event as { widgetLines: string[] }
    event.widgetLines[0] = event.widgetLines[0]!.replace(
      'Issue fit',
      '\\u001b[32m<img src=x>\\u001b[0m',
    )
    const wrapper = mount(PiWidgets, { props: { logs: [log] } })
    expect(wrapper.text()).toContain('<img src=x>')
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('\x1b')
  })

  it('warns about omitted runs, children, and byte-limit truncation', () => {
    const wrapper = mount(PiWidgets, {
      props: { logs: [snapshotLog({ runs: 2, children: 3, byteLimitExceeded: true })] },
    })
    expect(wrapper.find('summary').text()).toContain('Incomplete snapshot')
    expect(wrapper.find('p.omission-warning').text()).toContain('2 runs and 3 children omitted')
    expect(wrapper.find('p.omission-warning').text()).toContain('byte limit exceeded')
  })

  it('shows safe fallback for malformed or unsupported structured widgets', () => {
    const wrapper = mount(PiWidgets, {
      props: {
        logs: [
          widget('malformed', ['PI_SUBAGENT_ASYNC_JSON:{<script>']),
          widget('future', [
            'PI_SUBAGENT_ASYNC_JSON:{"kind":"pi-subagents.async-status-snapshot","version":2}',
          ]),
        ],
      },
    })
    expect(wrapper.findAll('pre')).toHaveLength(2)
    expect(wrapper.text()).toContain('version":2')
    expect(wrapper.find('script').exists()).toBe(false)
  })

  it('lazily discloses only the latest full raw widget event as safe text', async () => {
    const first = widget('custom', ['old'])
    const latest = widget('custom', ['new'])
    const event = latest.detail!.event as Record<string, unknown>
    event.placement = 'belowEditor'
    event.futureField = '<img src=x>'
    const stringify = vi.spyOn(JSON, 'stringify')
    const wrapper = mount(PiWidgets, { props: { logs: [first, latest] } })
    expect(wrapper.find('.widget-raw > summary').text()).toBe('Latest widget event')
    expect(wrapper.find('.widget-raw pre').exists()).toBe(false)
    expect(stringify).not.toHaveBeenCalledWith(event, null, 2)
    const disclosure = wrapper.find<HTMLDetailsElement>('.widget-raw')
    disclosure.element.open = true
    await disclosure.trigger('toggle')
    expect(stringify).toHaveBeenCalledWith(event, null, 2)
    expect(wrapper.find('.widget-raw pre').text()).toContain('belowEditor')
    expect(wrapper.find('.widget-raw pre').text()).toContain('<img src=x>')
    expect(wrapper.find('.widget-raw pre').text()).not.toContain('old')
    expect(wrapper.find('img').exists()).toBe(false)
    disclosure.element.open = false
    await disclosure.trigger('toggle')
    expect(wrapper.find('.widget-raw pre').exists()).toBe(false)
  })

  it('makes bounded text truncation visible', () => {
    const wrapper = mount(PiWidgets, { props: { logs: [widget('large', ['x'.repeat(40000)])] } })
    expect(wrapper.text()).toContain('Widget text truncated')
    expect(wrapper.text().length).toBeLessThan(33000)
  })
})
