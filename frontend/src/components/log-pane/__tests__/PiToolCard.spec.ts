import { beforeEach, describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'
import PiToolCard from '../PiToolCard.vue'
import { compactPiToolUpdates, type PiToolGroup } from '../../../utils/compactPiToolUpdates'
import type { LogEntry } from '../../../types'

beforeEach(() => setActivePinia(createPinia()))

function group(logs: LogEntry[]): PiToolGroup {
  const result = compactPiToolUpdates(logs.map((log, index) => ({ log, index })))[0]
  if (!result || !('type' in result) || result.type !== 'pi-tool') throw new Error('Missing group')
  return result
}

function progress(output: string, toolName = 'bash'): LogEntry {
  return {
    line: '[pi] Tool running',
    timestamp: '2026-01-01T00:00:01Z',
    detail: {
      toolType: 'pi_json',
      event: { type: 'tool_execution_update', toolName, toolCallId: 'call-a' },
      output,
    },
  }
}

function result(output: string, is_error = false): LogEntry {
  return {
    line: 'result',
    timestamp: '2026-01-01T00:00:02Z',
    detail: { toolType: 'tool_result', name: 'bash', toolCallId: 'call-a', output, is_error },
  }
}

describe('PiToolCard', () => {
  it('bounds live output by lines and characters and offers the full captured output', async () => {
    const output = Array.from({ length: 100 }, (_, i) => `line-${i}`).join('\n')
    const wrapper = mount(PiToolCard, {
      props: { group: group([progress(output)]), expanded: true },
    })
    expect(wrapper.find('.pi-tool-output').text()).not.toContain('line-0\n')
    expect(wrapper.find('.pi-tool-output').text()).toContain('line-99')
    await wrapper.find('.pi-tool-show-output').trigger('click')
    expect(wrapper.find('.pi-tool-output').text()).toBe(output)
    await wrapper.find('.pi-tool-show-output').trigger('click')
    expect(wrapper.find('.pi-tool-output').text()).not.toContain('line-0\n')
    await wrapper.setProps({ group: group([progress('x'.repeat(20000))]) })
    expect(wrapper.find('.pi-tool-output').text()).toHaveLength(8000)
  })

  it('follows live output only while the reader is near the bottom', async () => {
    const wrapper = mount(PiToolCard, {
      props: { group: group([progress('first')]), expanded: true },
    })
    await nextTick()
    const el = wrapper.find<HTMLElement>('.pi-tool-output').element
    Object.defineProperty(el, 'scrollHeight', { value: 1000, configurable: true })
    Object.defineProperty(el, 'clientHeight', { value: 100, configurable: true })
    el.scrollTop = 900
    await wrapper.setProps({ group: group([progress('first\nsecond')]) })
    await nextTick()
    expect(el.scrollTop).toBe(1000)
    el.scrollTop = 100
    await wrapper.setProps({ group: group([progress('first\nsecond\nthird')]) })
    await nextTick()
    expect(el.scrollTop).toBe(100)
  })

  it('renders terminal progress as safe readable text', () => {
    const wrapper = mount(PiToolCard, {
      props: {
        group: group([progress('\u001b[31m10%\r100%\u001b[0m\r\n<script>alert(1)</script>')]),
        expanded: true,
      },
    })
    expect(wrapper.find('.pi-tool-output').text()).toBe('100%\n<script>alert(1)</script>')
    expect(wrapper.find('script').exists()).toBe(false)
    expect(wrapper.text()).toContain('LIVE OUTPUT')
  })

  it('labels unknown-tool progress as the latest update without concatenating snapshots', () => {
    const wrapper = mount(PiToolCard, {
      props: {
        group: group([progress('first', 'custom'), progress('second', 'custom')]),
        expanded: true,
      },
    })
    expect(wrapper.text()).toContain('LATEST UPDATE')
    expect(wrapper.find('.pi-tool-output').text()).toBe('second')
  })

  it('shows final errors despite late progress or success', () => {
    const wrapper = mount(PiToolCard, {
      props: {
        group: group([progress('working'), result('denied', true), progress('late'), result('ok')]),
        expanded: true,
      },
    })
    expect(wrapper.find('.event-summary').text()).toContain('failed')
    expect(wrapper.classes()).toContain('pi-tool-card--failed')
    expect(wrapper.find('.pi-tool-output').text()).toBe('denied')
  })

  it('keeps structured final results available in raw events without rendering them as HTML', async () => {
    const end = result('')
    end.detail!.result = {
      content: [{ type: 'image', data: 'example' }],
      details: { kind: 'custom-v1' },
    }
    const wrapper = mount(PiToolCard, { props: { group: group([end]), expanded: true } })
    expect(wrapper.text()).toContain('No text output.')
    expect(wrapper.find('.log-detail-raw').exists()).toBe(false)
    const raw = wrapper.find<HTMLDetailsElement>('.pi-tool-raw')
    raw.element.open = true
    await raw.trigger('toggle')
    expect(wrapper.find('.log-detail-raw').text()).toContain('custom-v1')
    expect(wrapper.find('.log-detail-raw').text()).toContain('example')
  })

  it('does not infer completion from an empty update and shows elapsed time only when known', async () => {
    const start: LogEntry = {
      line: '▶ bash: test',
      timestamp: '2026-01-01T00:00:00Z',
      detail: {
        toolType: 'tool_use',
        name: 'bash',
        input: { command: 'test' },
        toolCallId: 'call-a',
      },
    }
    const wrapper = mount(PiToolCard, {
      props: { group: group([start, progress('')]), expanded: true },
    })
    expect(wrapper.text()).toContain('Waiting for output…')
    expect(wrapper.find('.event-summary').text()).toContain('running')
    expect(wrapper.find('.pi-tool-duration').exists()).toBe(false)
    await wrapper.setProps({ group: group([start, progress(''), result('done')]) })
    expect(wrapper.find('.pi-tool-duration').text()).toBe('2.0s')
  })
})
