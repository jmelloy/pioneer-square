import { beforeEach, describe, expect, it } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { mount } from '@vue/test-utils'
import MainView from '../MainView.vue'
import { useTasksStore } from '../../stores/tasks'
import { useUiStore } from '../../stores/ui'

describe('MainView task viewer', () => {
  beforeEach(() => setActivePinia(createPinia()))

  // Issue #1686: finishing a task updates its state but must not force-close
  // the viewer the user is reading.
  it('keeps an open task tab and its log viewer when the task finishes', async () => {
    const tasks = useTasksStore()
    const ui = useUiStore()
    tasks.tasks.push({ id: 't-1', name: 'Interactive', state: 'working', task_type: 'interactive' })
    ui.selectTask('t-1')
    ui.openTaskTab('t-1')

    const wrapper = mount(MainView, {
      global: {
        stubs: {
          FactoryFloor: true,
          IssueViewer: true,
          ConversationDetailPanel: true,
          LogPane: { props: ['kind', 'id'], template: '<div class="log-pane-stub">{{ id }}</div>' },
        },
      },
    })
    expect(wrapper.find('.task-tab').exists()).toBe(true)

    tasks.handleWebSocketMessage({
      type: 'task-update',
      taskId: 't-1',
      state: 'done',
      finishedAt: new Date().toISOString(),
    })
    await wrapper.vm.$nextTick()

    expect(wrapper.find('.task-tab').exists()).toBe(true)
    expect(wrapper.find('.task-tab .task-dot').classes()).toContain('task-dot-done')
    expect(ui.activeTab).toBe('task-t-1')
    expect(wrapper.find('.log-pane-stub').text()).toBe('t-1')

    // An explicit close still closes it.
    await wrapper.find('.task-tab .tab-close').trigger('click')
    expect(wrapper.find('.task-tab').exists()).toBe(false)
    expect(ui.activeTab).toBe('factory')
    wrapper.unmount()
  })
})
