import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import LogPane from '../LogPane.vue'
import { useAgentsStore } from '../../stores/agents'
import { useTasksStore } from '../../stores/tasks'
import { useGuildStore } from '../../stores/guild'
import { api } from '../../utils/api'

vi.mock('../../utils/api', () => ({ api: vi.fn().mockResolvedValue({ status: 'queued' }) }))

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  useGuildStore().currentGuild = { id: 'g-ui' }
  useTasksStore().tasks = [{ id: 't-ui', state: 'working' }]
  useTasksStore().taskLogs['t-ui'] = [
    {
      line: '[pi-json] extension_ui_request',
      timestamp: new Date().toISOString(),
      detail: {
        toolType: 'pi_json',
        event: {
          type: 'extension_ui_request',
          method: 'confirm',
          id: 'req',
          title: 'Allow?',
        },
      },
    },
  ]
  useAgentsStore().registerAgent({
    agentId: 'a-ui',
    workerId: 'w-ui',
    state: 'working',
    taskId: 't-ui',
  })
})

function pane() {
  return mount(LogPane, {
    props: { kind: 'task', id: 't-ui' },
    global: {
      stubs: { PaneHeader: true, TaskHeader: true, UsagePanel: true, EntityActions: true },
    },
  })
}

describe('LogPane stream isolation', () => {
  it('keeps live slot output in its agent/task panes and worker output in its worker pane', async () => {
    const agents = useAgentsStore()
    const tasks = useTasksStore()
    vi.spyOn(agents, 'fetchWorkerLogs').mockResolvedValue()
    vi.spyOn(agents, 'fetchAgentLogs').mockResolvedValue()
    tasks.taskLogs['t-ui'] = []
    const panes = (['worker', 'agent', 'task'] as const).map((kind) =>
      mount(LogPane, {
        props: { kind, id: { worker: 'w-ui', agent: 'a-ui', task: 't-ui' }[kind] },
        global: {
          stubs: { PaneHeader: true, TaskHeader: true, UsagePanel: true, EntityActions: true },
        },
      }),
    )

    const slotOutput = {
      type: 'terminal-output' as const,
      workerId: 'w-ui',
      agentId: 'a-ui',
      taskId: 't-ui',
      line: 'Active slot output',
    }
    agents.handleWebSocketMessage(slotOutput)
    tasks.handleWebSocketMessage(slotOutput)
    agents.handleWebSocketMessage({
      type: 'terminal-output',
      workerId: 'w-ui',
      line: 'Worker maintenance output',
    })
    agents.handleWebSocketMessage({
      type: 'terminal-output',
      workerId: 'w-other',
      line: 'Unrelated worker output',
    })
    await nextTick()

    expect(agents.fetchWorkerLogs).toHaveBeenCalledWith('g-ui', 'w-ui')
    expect(panes[0]!.text()).toContain('Worker maintenance output')
    expect(panes[0]!.text()).not.toContain('Active slot output')
    for (const pane of panes.slice(1)) {
      expect(pane.text()).toContain('Active slot output')
      expect(pane.text()).not.toContain('Worker maintenance output')
    }
    for (const pane of panes) {
      expect(pane.text()).not.toContain('Unrelated worker output')
      pane.unmount()
    }
  })
})

describe('LogPane Pi dialog routing', () => {
  it('posts an explicit answer to the displayed running task', async () => {
    const wrapper = pane()
    await wrapper.find('.pi-dialog button').trigger('click')
    await flushPromises()
    expect(api).toHaveBeenCalledWith('/guilds/g-ui/tasks/t-ui/pi-ui-response', {
      method: 'POST',
      json: { id: 'req', confirmed: true },
    })
  })

  it.each(['completion', 'disconnect'])('removes controls after %s', async (reason) => {
    const wrapper = pane()
    expect(wrapper.find('.pi-dialog').exists()).toBe(true)
    if (reason === 'completion') useTasksStore().tasks[0]!.state = 'done'
    else useAgentsStore().updateAgentState('a-ui', 'offline')
    await nextTick()
    expect(wrapper.find('.pi-dialog').exists()).toBe(false)
    expect(api).not.toHaveBeenCalled()
  })

  it('never enables old task requests based on an unrelated running agent', () => {
    useAgentsStore().updateAgentState('a-ui', 'working', undefined, 't-other')
    expect(pane().find('.pi-dialog').exists()).toBe(false)
  })
})
