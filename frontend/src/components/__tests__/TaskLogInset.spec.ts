import { mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'
import { describe, expect, it } from 'vitest'
import TaskLogInset from '../TaskLogInset.vue'

function mountInset() {
  return mount(TaskLogInset, {
    props: { taskId: 't1', activity: ['first log'] },
    slots: { default: '<div>Log content</div>' },
    global: { plugins: [createPinia()] },
  })
}

describe('TaskLogInset', () => {
  it('provides a keyboard-focusable log region labelled by task', () => {
    const wrapper = mountInset()
    const region = wrapper.get('[role="region"]')
    expect(region.attributes('tabindex')).toBe('0')
    expect(region.attributes('aria-label')).toBe('Task t1 log output')
    expect(region.text()).toBe('Log content')
    wrapper.unmount()
  })

  it('follows new output only near the bottom, including updates without a new row', async () => {
    const wrapper = mountInset()
    const el = wrapper.get('.task-log-scroll').element as HTMLElement
    Object.defineProperties(el, {
      scrollHeight: { configurable: true, value: 1000 },
      clientHeight: { configurable: true, value: 200 },
    })
    el.scrollTop = 780
    await wrapper.setProps({ activity: ['first log', 'second log'] })
    await nextTick()
    expect(el.scrollTop).toBe(1000)

    el.scrollTop = 100
    await wrapper.setProps({ activity: ['first log', 'updated second log'] })
    await nextTick()
    expect(el.scrollTop).toBe(100)

    el.scrollTop = 800
    await wrapper.setProps({ activity: ['first log', 'final second log'] })
    await nextTick()
    expect(el.scrollTop).toBe(1000)
    wrapper.unmount()
  })
})
