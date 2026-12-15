import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { useAgentsStore } from '../../../stores/agents'
import { useUiStore } from '../../../stores/ui'
import { useTasksStore } from '../../../stores/tasks'
import { useGuildStore } from '../../../stores/guild'
import EntityActions from '../EntityActions.vue'

vi.mock('../../../composables/useModels', () => ({
  useModels: () => ({ loadModels: vi.fn(), modelsForProvider: () => [] }),
}))

beforeEach(() => setActivePinia(createPinia()))

function workerPanel() {
  const agents = useAgentsStore()
  agents.registerAgent({ agentId: 'a-busy', workerId: 'w-1', state: 'working' })
  agents.registerAgent({ agentId: 'a-other', workerId: 'w-2', state: 'idle' })
  agents.registerAgent({ agentId: 'a-free', workerId: 'w-1', state: 'idle' })
  const run = vi.spyOn(agents, 'runAgent').mockResolvedValue({ taskId: 't-new' })
  const open = vi.spyOn(useUiStore(), 'openTaskTab')
  const wrapper = mount(EntityActions, {
    props: { kind: 'worker', id: 'w-1', entityState: 'working' },
  })
  return { wrapper, agents, run, open }
}

function interactivePanel(kind: 'agent' | 'task' = 'agent') {
  useGuildStore().currentGuild = { id: 'guild-1' }
  const message = vi.spyOn(useTasksStore(), 'messageTask').mockResolvedValue({})
  const wrapper = mount(EntityActions, {
    props: {
      kind,
      id: kind === 'agent' ? 'a-1' : 't-1',
      entityState: 'working',
      taskId: 't-1',
      taskState: 'working',
      taskType: 'interactive',
      taskWorkerId: 'w-1',
    },
  })
  return { wrapper, message }
}

describe('interactive session controls', () => {
  it('hides launch controls while keeping message and close controls', () => {
    const { wrapper } = interactivePanel()
    expect(wrapper.find('.run-bar').exists()).toBe(false)
    expect(wrapper.find('textarea').exists()).toBe(true)
    expect(wrapper.text()).toContain('Close')
  })

  it.each(['agent', 'task'] as const)('sends with Return in the %s pane', async (kind) => {
    const { wrapper, message } = interactivePanel(kind)
    await wrapper.find('textarea').setValue('  Next question  ')
    await wrapper.find('textarea').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(message).toHaveBeenCalledWith('guild-1', 't-1', 'Next question')
    expect(wrapper.find('textarea').element.value).toBe('')
  })

  it.each([{ shiftKey: true }, { isComposing: true }])(
    'does not send with newline or composition input: %j',
    async (modifiers) => {
      const { wrapper, message } = interactivePanel()
      await wrapper.find('textarea').setValue('Next question')
      const event = new KeyboardEvent('keydown', {
        key: 'Enter',
        bubbles: true,
        cancelable: true,
        ...modifiers,
      })
      wrapper.find('textarea').element.dispatchEvent(event)
      await flushPromises()
      expect(message).not.toHaveBeenCalled()
      expect(event.defaultPrevented).toBe(false)
    },
  )
})

describe('worker actions', () => {
  it('starts an interactive session on a free slot and opens its task', async () => {
    const { wrapper, run, open } = workerPanel()
    await wrapper.find('input.prompt-input').setValue('  Help me explore this repo  ')
    await wrapper.find('input.prompt-input').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(run).toHaveBeenCalledWith('a-free', {
      tool: 'claude',
      prompt: 'Help me explore this repo',
      model: '',
      provider: '',
    })
    expect(open).toHaveBeenCalledWith('t-new')
    expect(wrapper.find<HTMLInputElement>('input.prompt-input').element.value).toBe('')
  })

  it('disables starting when all slots are occupied and reacts when one becomes free', async () => {
    const { wrapper, agents, run } = workerPanel()
    agents.updateAgentState('a-free', 'working')
    await flushPromises()
    expect(wrapper.text()).toContain('No free agent slots')
    expect(wrapper.find('input.prompt-input').attributes('disabled')).toBeDefined()
    expect(run).not.toHaveBeenCalled()
    agents.updateAgentState('a-free', 'idle')
    await flushPromises()
    expect(wrapper.find('input.prompt-input').attributes('disabled')).toBeUndefined()
  })

  it('keeps the prompt and reports a failed session start', async () => {
    const { wrapper, run, open } = workerPanel()
    run.mockRejectedValue(new Error('Agent is already running'))
    await wrapper.find('input.prompt-input').setValue('Help me')
    await wrapper.find('.run-btn').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Agent is already running')
    expect(wrapper.find<HTMLInputElement>('input.prompt-input').element.value).toBe('Help me')
    expect(open).not.toHaveBeenCalled()
    expect(wrapper.find('.run-btn').attributes('disabled')).toBeUndefined()
  })

  it('blocks duplicate starts while the first request is pending', async () => {
    const { wrapper, run } = workerPanel()
    let finish!: (value: unknown) => void
    run.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    await wrapper.find('input.prompt-input').setValue('Help me')
    await wrapper.find('input.prompt-input').trigger('keydown', { key: 'Enter' })
    await wrapper.find('input.prompt-input').trigger('keydown', { key: 'Enter' })
    expect(run).toHaveBeenCalledTimes(1)
    expect(wrapper.find('.run-btn').attributes('disabled')).toBeDefined()
    finish({ taskId: 't-new' })
    await flushPromises()
  })

  it('does not start sessions on offline workers', async () => {
    const { wrapper, run } = workerPanel()
    await wrapper.setProps({ entityState: 'offline' })
    expect(wrapper.find('.run-btn').attributes('disabled')).toBeDefined()
    await wrapper.find('input.prompt-input').trigger('keydown', { key: 'Enter' })
    expect(run).not.toHaveBeenCalled()
  })

  it('preserves the agent run and stop controls', async () => {
    const agents = useAgentsStore()
    const run = vi.spyOn(agents, 'runAgent').mockResolvedValue({ taskId: 't-new' })
    const stop = vi.spyOn(agents, 'stopAgent').mockResolvedValue({})
    const wrapper = mount(EntityActions, {
      props: { kind: 'agent', id: 'a-1', entityState: 'idle' },
    })
    await wrapper.find('.tool-select').setValue('pi')
    await wrapper.find('input.prompt-input').setValue('Help me')
    await wrapper.find('.run-btn').trigger('click')
    await flushPromises()
    expect(run).toHaveBeenCalledWith('a-1', {
      tool: 'pi',
      prompt: 'Help me',
      model: '',
      provider: '',
    })
    await wrapper.setProps({ entityState: 'working' })
    await wrapper.find('.stop-btn').trigger('click')
    expect(stop).toHaveBeenCalledWith('a-1')
  })

  it('only shows task actions when relevant tasks exist', async () => {
    const { wrapper } = workerPanel()
    await wrapper.find('button.expand-toggle').trigger('click')
    expect(wrapper.text()).toContain('ASSIGN TASK')
    expect(wrapper.text()).not.toContain('SEND FOLLOWUP')
    expect(wrapper.text()).not.toContain('REDIRECT TASK')
    expect(wrapper.text()).not.toContain('CANCEL TASK')
    const tasks = useTasksStore()
    tasks.tasks = [{ id: 't-1', state: 'pending', worker_id: 'w-1' }]
    await flushPromises()
    expect(wrapper.text()).toContain('SEND FOLLOWUP')
    expect(wrapper.text()).toContain('CANCEL TASK')
    expect(wrapper.text()).not.toContain('REDIRECT TASK')
    tasks.tasks[0]!.state = 'working'
    await flushPromises()
    expect(wrapper.text()).toContain('REDIRECT TASK')
    tasks.tasks[0]!.finished_at = new Date().toISOString()
    await flushPromises()
    expect(wrapper.text()).not.toContain('REDIRECT TASK')
    expect(wrapper.text()).not.toContain('CANCEL TASK')
  })
})
