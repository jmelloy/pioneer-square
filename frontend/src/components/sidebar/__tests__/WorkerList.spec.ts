import { beforeEach, describe, expect, it } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { mount } from '@vue/test-utils'
import WorkerList from '../WorkerList.vue'
import { useAgentsStore } from '../../../stores/agents'
import { useTasksStore } from '../../../stores/tasks'
import { useUiStore } from '../../../stores/ui'

describe('WorkerList', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    const store = useAgentsStore()
    store.agents = [
      { id: 'a1', name: 'Agent 1', workerId: 'w1', workerName: 'Worker 1', state: 'working' },
      { id: 'a2', name: 'Agent 2', workerId: 'w1', workerName: 'Worker 1', state: 'error' },
    ] as never
  })

  it('shows one shared worker portrait, retains status dots and updates from worker-state', async () => {
    const agents = useAgentsStore()
    agents.handleWebSocketMessage({
      type: 'worker-state',
      workerId: 'w1',
      state: 'online',
      avatarId: 'alchemist',
    })
    const wrapper = mount(WorkerList)
    expect(wrapper.find('.worker-avatar').exists()).toBe(false)
    await wrapper.find('.section-header .collapse-btn').trigger('click')
    expect(wrapper.findAll('.worker-avatar')).toHaveLength(1)
    expect(wrapper.get('.worker-row img').attributes('src')).toBe('/avatars/workers/alchemist.webp')
    expect(wrapper.get('.worker-dot').classes()).toContain('wdot-working')
    expect(wrapper.findAll('.agent-row .agent-dot')).toHaveLength(2)

    agents.handleWebSocketMessage({
      type: 'worker-state',
      workerId: 'w1',
      state: 'online',
      name: 'Rivet',
      avatarId: null,
    })
    await wrapper.vm.$nextTick()
    expect(wrapper.get('.worker-row-name').text()).toBe('Rivet')
    expect(wrapper.get('.worker-avatar').text()).toBe('R')
    expect(wrapper.find('.worker-row img').exists()).toBe(false)
    await wrapper.get('.worker-row').trigger('click')
    expect(useUiStore().selectedWorkerId).toBe('w1')
  })

  it('opens each agent’s own task rather than the first task on its worker', async () => {
    const agents = useAgentsStore()
    agents.agents[0]!.taskId = 't-first'
    agents.agents[1]!.taskId = 't-second'
    useTasksStore().tasks = [
      { id: 't-first', worker_id: 'w1', state: 'working', name: 'First task' },
      { id: 't-second', worker_id: 'w1', state: 'working', name: 'Second task' },
    ]
    const wrapper = mount(WorkerList)
    await wrapper.find('.section-header .collapse-btn').trigger('click')
    await wrapper.findAll('.agent-icon-btn')[1]!.trigger('click')

    const ui = useUiStore()
    expect(ui.selectedTaskId).toBe('t-second')
    expect(ui.activeTab).toBe('task-t-second')
    expect(ui.openedTaskIds).toEqual(['t-second'])
    expect(ui.selectedAgentId).toBeNull()
  })

  it('shows the task ID and a short name or description preview', async () => {
    const agents = useAgentsStore()
    agents.agents[0]!.taskId = 't-first'
    agents.agents[1]!.taskId = 't-second'
    useTasksStore().tasks = [
      {
        id: 't-first',
        state: 'working',
        name: 'Fix the task clipboard on agent cards today',
        description: 'This description should not replace the name',
      },
      {
        id: 't-second',
        state: 'working',
        description: '  Display task\n details for each agent in sidebar  ',
      },
    ]
    const wrapper = mount(WorkerList)
    await wrapper.find('.section-header .collapse-btn').trigger('click')
    const rows = wrapper.findAll('.agent-row')
    expect(rows[0]!.find('.agent-task-id').text()).toBe('t-first')
    expect(rows[0]!.find('.agent-task-preview').text()).toBe('Fix the task clipboard on agent…')
    expect(rows[1]!.find('.agent-task-id').text()).toBe('t-second')
    expect(rows[1]!.find('.agent-task-preview').text()).toBe('Display task details for each agent…')
  })

  it('does not show another task for an idle agent or one whose task is not loaded', async () => {
    const agents = useAgentsStore()
    agents.agents[0]!.taskId = null
    agents.agents[0]!.state = 'idle'
    agents.agents[1]!.taskId = 't-missing'
    useTasksStore().tasks = [{ id: 't-old', worker_id: 'w1', state: 'done', name: 'Old task' }]
    const wrapper = mount(WorkerList)
    await wrapper.find('.section-header .collapse-btn').trigger('click')
    expect(
      wrapper.findAll('.agent-icon-btn').every((b) => b.attributes('disabled') !== undefined),
    ).toBe(true)
    expect(wrapper.text()).not.toContain('Old task')
    expect(wrapper.findAll('.agent-task-id').map((id) => id.text())).toEqual(['t-missing'])
  })

  it('updates the task details and clipboard when the agent changes tasks or goes idle', async () => {
    const agents = useAgentsStore()
    agents.agents[0]!.taskId = 't-first'
    useTasksStore().tasks = [
      { id: 't-first', state: 'working', name: 'First task' },
      { id: 't-next', state: 'working', name: 'Next task' },
    ]
    const wrapper = mount(WorkerList)
    await wrapper.find('.section-header .collapse-btn').trigger('click')
    const row = wrapper.findAll('.agent-row')[0]!
    expect(row.find('.agent-task-preview').text()).toBe('First task')

    agents.updateAgentState('a1', 'working', null, 't-next')
    await row.find('.agent-icon-btn').trigger('click')
    expect(row.find('.agent-task-id').text()).toBe('t-next')
    expect(row.find('.agent-task-preview').text()).toBe('Next task')
    expect(useUiStore().selectedTaskId).toBe('t-next')

    agents.updateAgentState('a1', 'idle')
    await row.trigger('click')
    expect(row.find('.agent-task-info').exists()).toBe(false)
    expect(row.find('.agent-icon-btn').attributes('disabled')).toBeDefined()
  })

  it('collapses a worker to status dots and the whole section to header dots', async () => {
    const wrapper = mount(WorkerList)
    // Section defaults to collapsed (#1468)
    expect(wrapper.find('.worker-row').exists()).toBe(false)
    expect(wrapper.findAll('.section-dots .agent-dot')).toHaveLength(2)

    await wrapper.find('.section-header .collapse-btn').trigger('click')
    expect(wrapper.findAll('.agent-row')).toHaveLength(2)

    await wrapper.find('.worker-row .collapse-btn').trigger('click')
    expect(wrapper.findAll('.agent-row')).toHaveLength(0)
    const workerDots = wrapper.findAll('.worker-row .status-dots .agent-dot')
    expect(workerDots.map((d) => d.classes())).toEqual([
      expect.arrayContaining(['wdot-working']),
      expect.arrayContaining(['wdot-error']),
    ])

    await wrapper.find('.section-header .collapse-btn').trigger('click')
    expect(wrapper.find('.worker-row').exists()).toBe(false)
    expect(wrapper.findAll('.section-dots .agent-dot')).toHaveLength(2)

    await wrapper.find('.section-header .collapse-btn').trigger('click')
    expect(wrapper.findAll('.worker-row')).toHaveLength(1)
  })
})
