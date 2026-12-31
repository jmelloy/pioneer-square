import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { useAuthStore } from '../../../stores/auth'
import { useAgentsStore } from '../../../stores/agents'
import { useUiStore } from '../../../stores/ui'
import { useTasksStore } from '../../../stores/tasks'
import { useGuildStore } from '../../../stores/guild'
import EntityActions from '../EntityActions.vue'

vi.mock('../../../composables/useModels', () => ({
  useModels: () => ({ loadModels: vi.fn(), modelsForProvider: () => [] }),
}))

const request = vi.fn<typeof fetch>()
const path = '/guilds/guild-1/tasks/t-1/actions'
const uuid = expect.stringMatching(/^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i)

beforeEach(() => {
  setActivePinia(createPinia())
  vi.stubGlobal(
    'fetch',
    request
      .mockReset()
      .mockResolvedValue(Response.json({ tool: 'claude', tools: ['claude'], models: {} })),
  )
  useGuildStore().currentGuild = { id: 'guild-1' }
  useAuthStore().loginToken = 'test-token'
})
afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

async function workerPanel() {
  const agents = useAgentsStore()
  agents.registerAgent({ agentId: 'a-busy', workerId: 'w-1', state: 'working' })
  agents.registerAgent({ agentId: 'a-other', workerId: 'w-2', state: 'idle' })
  agents.registerAgent({ agentId: 'a-free', workerId: 'w-1', state: 'idle' })
  const run = vi.spyOn(agents, 'runAgent').mockResolvedValue({ taskId: 't-new' })
  const open = vi.spyOn(useUiStore(), 'openTaskTab')
  const wrapper = mount(EntityActions, {
    props: { kind: 'worker', id: 'w-1', entityState: 'working' },
  })
  await flushPromises()
  return { wrapper, agents, run, open }
}

async function taskPanel(actions: string[], kind: 'agent' | 'task' = 'task', state = 'working') {
  request.mockImplementation(async (_, init) =>
    Response.json(init?.method === 'POST' ? { status: 'sent', taskId: 't-1' } : { state, actions }),
  )
  const wrapper = mount(EntityActions, {
    props: {
      kind,
      id: kind === 'agent' ? 'a-1' : 't-1',
      entityState: 'working',
      taskId: 't-1',
      taskState: 'working',
      taskType: actions.includes('message') ? 'interactive' : 'standard',
      taskWorkerId: 'w-1',
    },
  })
  await flushPromises()
  return wrapper
}

function posts() {
  return request.mock.calls.filter(([, init]) => init?.method === 'POST')
}

function body(index = 0) {
  return JSON.parse(posts()[index]![1]!.body as string)
}

describe('interactive session controls', () => {
  it('hides launch controls while keeping message and close controls', async () => {
    const wrapper = await taskPanel(['message', 'cancel'], 'agent')
    expect(wrapper.find('.run-bar').exists()).toBe(false)
    expect(wrapper.find('textarea').exists()).toBe(true)
    expect(wrapper.text()).toContain('Close')
  })

  it('does not bypass a task policy through the legacy agent stop button', async () => {
    const wrapper = await taskPanel([], 'agent')
    expect(wrapper.find('button').exists()).toBe(false)
  })

  it('labels redirect as Resume session for a paused interactive task', async () => {
    const wrapper = await taskPanel(['redirect', 'cancel'], 'task', 'awaiting-review')
    await wrapper.setProps({ taskType: 'interactive', taskState: 'awaiting-review' })
    await flushPromises()
    expect(wrapper.get('.redirect-btn').text()).toContain('Resume session')
    await wrapper.get('textarea').setValue('Continue')
    await wrapper.get('.redirect-btn').trigger('click')
    await flushPromises()
    expect(body()).toEqual({
      action: 'redirect',
      state: 'awaiting-review',
      instructions: 'Continue',
      request_id: uuid,
    })
  })

  it.each(['agent', 'task'] as const)('sends with Return in the %s pane', async (kind) => {
    const wrapper = await taskPanel(['message'], kind)
    await wrapper.find('textarea').setValue('  Next question  ')
    await wrapper.find('textarea').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(request).toHaveBeenCalledTimes(3)
    for (const [url, init] of request.mock.calls) {
      expect(url).toBe(path)
      expect(init.headers).toMatchObject({ Authorization: 'Bearer test-token' })
    }
    expect(body()).toEqual({
      action: 'message',
      state: 'working',
      instructions: 'Next question',
      request_id: uuid,
    })
    expect(wrapper.find('textarea').element.value).toBe('')
  })

  it.each([{ shiftKey: true }, { isComposing: true }])(
    'does not send with newline or composition input: %j',
    async (modifiers) => {
      const wrapper = await taskPanel(['message'], 'agent')
      await wrapper.find('textarea').setValue('Next question')
      const event = new KeyboardEvent('keydown', {
        key: 'Enter',
        bubbles: true,
        cancelable: true,
        ...modifiers,
      })
      wrapper.find('textarea').element.dispatchEvent(event)
      await flushPromises()
      expect(posts()).toHaveLength(0)
      expect(event.defaultPrevented).toBe(false)
    },
  )
})

describe('task actions', () => {
  it('only renders known controls allowed by the selected task, not local state or other rows', async () => {
    useTasksStore().tasks = Array.from({ length: 40 }, (_, i) => ({
      id: `t-${i}`,
      state: 'working',
    }))
    const wrapper = await taskPanel([
      'finalize',
      'finalize',
      '<img src=x>',
      '/other',
      'constructor',
    ])
    expect(request).toHaveBeenCalledTimes(1)
    expect(wrapper.findAll('button').map((b) => b.text())).toEqual(['✓ Finalize'])
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('/other')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(body()).toEqual({ action: 'finalize', state: 'working', request_id: uuid })
  })

  it.each([
    ['failed', ''],
    ['error', 'Please fix the tests'],
  ])('requests retry via Foreman with optional instructions (%s)', async (state, text) => {
    const wrapper = await taskPanel(['retry', 'followup'], 'task', state)
    expect(wrapper.text()).toContain('Retry via Foreman')
    const [retry, followup] = wrapper.findAll('button')
    expect(followup.attributes('disabled')).toBeDefined()
    await wrapper.get('textarea').setValue(`  ${text}  `)
    await retry.trigger('click')
    await flushPromises()
    expect(body()).toEqual({
      action: 'retry',
      state,
      request_id: uuid,
      ...(text && { instructions: text }),
    })
    expect(wrapper.get('[role=status]').text()).toContain('Foreman')
  })

  it('confirms the task name, id and consequences before cancel, without sending the draft', async () => {
    useTasksStore().tasks = [{ id: 't-1', name: 'Fix parser', state: 'working' }]
    const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true)
    vi.stubGlobal('confirm', confirm)
    const wrapper = await taskPanel(['redirect', 'cancel'])
    await wrapper.get('textarea').setValue('not for cancellation')
    await wrapper.get('.cancel-task-btn').trigger('click')
    expect(confirm).toHaveBeenCalledWith(
      expect.stringMatching(/Fix parser.*t-1.*stop.*cancelled.*will not be undone/),
    )
    expect(posts()).toHaveLength(0)
    await wrapper.get('.cancel-task-btn').trigger('click')
    await flushPromises()
    expect(body()).toEqual({ action: 'cancel', state: 'working', request_id: uuid })
  })

  it('blocks duplicate keyboard and button submissions until refresh, including live state changes', async () => {
    const wrapper = await taskPanel(['redirect', 'cancel'])
    let finish!: (response: Response) => void
    request.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    const input = wrapper.get('textarea')
    await input.trigger('keydown', { key: 'Enter', ctrlKey: true })
    expect(posts()).toHaveLength(0)
    await input.setValue('  Change direction  ')
    await input.trigger('keydown', { key: 'Enter', ctrlKey: true })
    await wrapper.setProps({ taskState: 'awaiting-review' })
    await input.trigger('keydown', { key: 'Enter', ctrlKey: true })
    expect(wrapper.findAll('button').every((b) => b.element.disabled)).toBe(true)
    expect(posts()).toHaveLength(1)
    expect(body()).toEqual({
      action: 'redirect',
      state: 'working',
      instructions: 'Change direction',
      request_id: uuid,
    })
    request.mockResolvedValueOnce(
      Response.json({ state: 'awaiting-review', actions: ['followup'] }),
    )
    finish(Response.json({ status: 'sent', taskId: 't-1' }))
    await flushPromises()
    expect(request).toHaveBeenCalledTimes(3)
    expect(wrapper.get('button').text()).toContain('Follow-up')
  })

  it('keeps stale drafts, refreshes allowed actions and state, and never replays a failed POST', async () => {
    const wrapper = await taskPanel(['redirect'])
    request
      .mockResolvedValueOnce(Response.json({ detail: 'Task changed' }, { status: 409 }))
      .mockResolvedValueOnce(Response.json({ state: 'awaiting-review', actions: ['followup'] }))
    await wrapper.get('textarea').setValue('Keep this')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(posts()).toHaveLength(1)
    expect(wrapper.get('[role=alert]').text()).toContain('Task changed')
    expect(wrapper.get('textarea').element.value).toBe('Keep this')
    expect(wrapper.get('button').text()).toContain('Follow-up')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    const next = body(1)
    expect(next).toEqual({
      action: 'followup',
      state: 'awaiting-review',
      instructions: 'Keep this',
      request_id: uuid,
    })
    expect(next.request_id).not.toBe(body().request_id)
  })

  it('fails closed on a refresh error and allows a manual GET without resending', async () => {
    const wrapper = await taskPanel(['message'])
    request
      .mockRejectedValueOnce(new Error('Network lost'))
      .mockResolvedValueOnce(Response.json({ detail: 'Not authorized' }, { status: 403 }))
    await wrapper.get('textarea').setValue('Keep me')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Network lost')
    expect(wrapper.text()).toContain('Not authorized')
    expect(wrapper.get('button').text()).toBe('Refresh actions')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.get('textarea').element.value).toBe('Keep me')
    expect(wrapper.get('button').text()).toContain('Send')
    expect(posts()).toHaveLength(1)
  })

  it('reuses the request id only for an explicit resubmission of an unconfirmed payload', async () => {
    const wrapper = await taskPanel(['message'])
    request.mockRejectedValueOnce(new Error('Response lost'))
    await wrapper.get('textarea').setValue('Hello')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(posts()).toHaveLength(1)
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(body(1)).toEqual(body())
    await wrapper.get('textarea').setValue('Hello')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(body(2).request_id).not.toBe(body().request_id)
  })

  it('refreshes when a slot takes this task, not on activity from unrelated agents', async () => {
    const wrapper = await taskPanel(['cancel'])
    const agents = useAgentsStore()
    agents.registerAgent({
      agentId: 'a-other',
      workerId: 'w-other',
      state: 'working',
      taskId: 't-other',
    })
    await flushPromises()
    expect(request).toHaveBeenCalledTimes(1)
    request.mockResolvedValueOnce(
      Response.json({ state: 'working', actions: ['redirect', 'cancel'] }),
    )
    agents.registerAgent({ agentId: 'a-1', workerId: 'w-1', state: 'working', taskId: 't-1' })
    await flushPromises()
    expect(request).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('Redirect')
  })

  it('ignores late policy reads and clears a previous task draft on agent reassignment', async () => {
    const wrapper = await taskPanel(['message'], 'agent')
    await wrapper.get('textarea').setValue('old draft')
    let finish!: (response: Response) => void
    request
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finish = resolve
        }),
      )
      .mockResolvedValueOnce(Response.json({ state: 'error', actions: ['retry'] }))
    await wrapper.setProps({ taskState: 'awaiting-review' })
    await wrapper.setProps({ taskId: 't-2' })
    await flushPromises()
    expect(request.mock.calls.at(-1)[0]).toBe('/guilds/guild-1/tasks/t-2/actions')
    finish(Response.json({ state: 'awaiting-review', actions: ['finalize'] }))
    await flushPromises()
    expect(wrapper.text()).toContain('Retry')
    expect(wrapper.text()).not.toContain('Finalize')
    expect(wrapper.get('textarea').element.value).toBe('')
    await wrapper.setProps({ taskId: undefined })
    expect(wrapper.find('textarea').exists()).toBe(false)
    expect(request).toHaveBeenCalledTimes(3)
  })

  it('does not let a late POST clear a new task draft or refresh the wrong task', async () => {
    const wrapper = await taskPanel(['message'])
    let finish!: (response: Response) => void
    request.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    await wrapper.get('textarea').setValue('first')
    await wrapper.get('button').trigger('click')
    await wrapper.setProps({ id: 't-2' })
    await flushPromises()
    await wrapper.get('textarea').setValue('second')
    finish(Response.json({ status: 'sent', taskId: 't-1' }))
    await flushPromises()
    expect(wrapper.get('textarea').element.value).toBe('second')
    expect(request).toHaveBeenCalledTimes(3)
  })
})

describe('worker actions', () => {
  it('quick-starts with the worker default tool and no advanced configuration', async () => {
    request.mockResolvedValueOnce(Response.json({ tool: 'pi', tools: ['pi'], models: {} }))
    const { wrapper, run, open } = await workerPanel()
    await wrapper.setProps({ quickStart: true })
    expect(wrapper.find('.tool-select').exists()).toBe(false)
    expect(wrapper.find('.model-input').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('WORKER ACTIONS')
    await wrapper.get('.run-btn').trigger('click')
    await flushPromises()
    expect(run).toHaveBeenCalledWith('a-free', {
      requestId: uuid,
      tool: 'pi',
      prompt: 'Start an interactive session and wait for my instructions.',
      model: '',
      provider: '',
    })
    expect(open).toHaveBeenCalledWith('t-new')
    expect(useUiStore().selectedTaskId).toBe('t-new')
  })

  it('uses worker Pi models and submits the selected provider/model pair', async () => {
    request.mockResolvedValueOnce(
      Response.json({
        tool: 'pi',
        tools: ['pi', 'claude'],
        models: {
          pi: [
            { provider: 'amazon-bedrock', id: 'shared-model', name: 'Bedrock model' },
            { provider: 'openai', id: 'shared-model', name: 'OpenAI model' },
          ],
        },
      }),
    )
    const { wrapper, run } = await workerPanel()
    const options = wrapper.get('select.model-input').findAll('option')
    expect(options.map((option) => option.text())).toEqual([
      'model (optional)',
      'amazon-bedrock / Bedrock model',
      'openai / OpenAI model',
    ])
    await wrapper.get('select.model-input').setValue('openai/shared-model')
    expect(wrapper.get<HTMLInputElement>('.provider-input').element.value).toBe('openai')
    await wrapper.get('input.prompt-input').setValue('Help me')
    await wrapper.get('.run-btn').trigger('click')
    await flushPromises()
    expect(run).toHaveBeenCalledWith(
      'a-free',
      expect.objectContaining({ model: 'shared-model', provider: 'openai' }),
    )
    await wrapper.get('.tool-select').setValue('claude')
    await wrapper.get('.tool-select').setValue('pi')
    expect(wrapper.get<HTMLSelectElement>('select.model-input').element.value).toBe('')
    expect(wrapper.get<HTMLInputElement>('.provider-input').element.value).toBe('')
  })

  it('refreshes capabilities when a newly connected worker finishes registration', async () => {
    request.mockResolvedValueOnce(Response.json({ tool: null, tools: [], models: {} }))
    const { wrapper, agents, run } = await workerPanel()
    await wrapper.setProps({ quickStart: true })
    expect(wrapper.get('.run-btn').attributes('disabled')).toBeDefined()
    request.mockResolvedValueOnce(
      Response.json({
        tool: 'pi',
        tools: ['pi'],
        models: { pi: [{ provider: 'openai', id: 'new-model', name: 'New model' }] },
      }),
    )
    agents.handleWebSocketMessage({ type: 'worker-state', workerId: 'w-1', state: 'online' })
    await flushPromises()
    expect(wrapper.get('.run-btn').attributes('disabled')).toBeUndefined()
    await wrapper.get('.expand-toggle').trigger('click')
    expect(wrapper.get('select.model-input').text()).toContain('openai / New model')
    await wrapper.get('.run-btn').trigger('click')
    await flushPromises()
    expect(run).toHaveBeenCalledWith('a-free', expect.objectContaining({ tool: 'pi' }))
  })

  it('uses an available tool instead of an unavailable configured primary', async () => {
    request.mockResolvedValueOnce(Response.json({ tool: 'claude', tools: ['pi'], models: {} }))
    const { wrapper, run } = await workerPanel()
    await wrapper.setProps({ quickStart: true })
    await wrapper.get('.run-btn').trigger('click')
    await flushPromises()
    expect(run).toHaveBeenCalledWith('a-free', expect.objectContaining({ tool: 'pi' }))
  })

  it('uses the first supported tool when the worker has no primary tool', async () => {
    request.mockResolvedValueOnce(Response.json({ tool: null, tools: ['codex'], models: {} }))
    const { wrapper, run } = await workerPanel()
    await wrapper.setProps({ quickStart: true })
    await wrapper.get('.run-btn').trigger('click')
    await flushPromises()
    expect(run).toHaveBeenCalledWith(
      'a-free',
      expect.objectContaining({ tool: 'codex', model: '', provider: '' }),
    )
  })

  it('does not apply late capabilities from a previously selected worker', async () => {
    let finish!: (response: Response) => void
    request.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    const { wrapper, run } = await workerPanel()
    await wrapper.setProps({ quickStart: true })
    expect(wrapper.get('.run-btn').attributes('disabled')).toBeDefined()
    request.mockResolvedValueOnce(Response.json({ tool: 'pi', tools: ['pi'], models: {} }))
    await wrapper.setProps({ id: 'w-2' })
    await flushPromises()
    finish(Response.json({ tool: 'codex', tools: ['codex'], models: {} }))
    await flushPromises()
    await wrapper.get('.run-btn').trigger('click')
    await flushPromises()
    expect(run).toHaveBeenCalledWith('a-other', expect.objectContaining({ tool: 'pi' }))
  })

  it('keeps manual Pi model entry when a legacy worker has no catalog', async () => {
    request.mockResolvedValueOnce(Response.json({ tool: 'pi', tools: ['pi'], models: {} }))
    const { wrapper, run } = await workerPanel()
    await wrapper.get('.tool-select').setValue('pi')
    expect(wrapper.find('input.model-input').exists()).toBe(true)
    expect(wrapper.find('.provider-input').exists()).toBe(true)
    await wrapper.get('input.model-input').setValue('manual-model')
    await wrapper.get('.provider-input').setValue('custom-provider')
    await wrapper.get('.provider-input').trigger('input')
    await wrapper.get('input.prompt-input').setValue('Help me')
    await wrapper.get('.run-btn').trigger('click')
    await flushPromises()
    expect(run).toHaveBeenCalledWith(
      'a-free',
      expect.objectContaining({ model: 'manual-model', provider: 'custom-provider' }),
    )
  })

  it('blocks quick start until defaults load and allows retry after a load error', async () => {
    request.mockResolvedValueOnce(Response.json({ detail: 'Unavailable' }, { status: 503 }))
    const { wrapper, run } = await workerPanel()
    await wrapper.setProps({ quickStart: true })
    expect(wrapper.get('.run-btn').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[role="alert"]').text()).toContain('Unavailable')
    await wrapper.get('[role="alert"] button').trigger('click')
    await flushPromises()
    expect(wrapper.get('.run-btn').attributes('disabled')).toBeUndefined()
    expect(run).not.toHaveBeenCalled()
    await wrapper.get('.expand-toggle').trigger('click')
    expect(wrapper.find('.tool-select').exists()).toBe(true)
  })

  it.each(['agent', 'worker'] as const)('hides the %s launcher for viewers', async (kind) => {
    const guild = useGuildStore().currentGuild
    guild.can_start_interactive = false
    const wrapper = mount(EntityActions, { props: { kind, id: 'a-1', entityState: 'idle' } })
    expect(wrapper.find('.run-bar').exists()).toBe(false)
    guild.can_start_interactive = true
    await flushPromises()
    expect(wrapper.find('.run-bar').exists()).toBe(true)
  })

  it('starts an interactive session on a free slot and opens its task', async () => {
    const { wrapper, run, open } = await workerPanel()
    await wrapper.find('input.prompt-input').setValue('  Help me explore this repo  ')
    await wrapper.find('input.prompt-input').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(run).toHaveBeenCalledWith('a-free', {
      requestId: uuid,
      tool: 'claude',
      prompt: 'Help me explore this repo',
      model: '',
      provider: '',
    })
    expect(open).toHaveBeenCalledWith('t-new')
    expect(wrapper.find<HTMLInputElement>('input.prompt-input').element.value).toBe('')
  })

  it('disables starting when all slots are occupied and reacts when one becomes free', async () => {
    const { wrapper, agents, run } = await workerPanel()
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
    const { wrapper, run, open } = await workerPanel()
    run.mockRejectedValue(new Error('Agent is already running'))
    await wrapper.find('input.prompt-input').setValue('Help me')
    await wrapper.find('.run-btn').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Agent is already running')
    expect(wrapper.find<HTMLInputElement>('input.prompt-input').element.value).toBe('Help me')
    expect(open).not.toHaveBeenCalled()
    expect(wrapper.find('.run-btn').attributes('disabled')).toBeUndefined()
    await wrapper.find('.run-btn').trigger('click')
    await flushPromises()
    expect(run.mock.calls[1]![1].requestId).toBe(run.mock.calls[0]![1].requestId)
  })

  it('blocks duplicate starts while the first request is pending', async () => {
    const { wrapper, run } = await workerPanel()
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
    const { wrapper, run } = await workerPanel()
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
      requestId: uuid,
      tool: 'pi',
      prompt: 'Help me',
      model: '',
      provider: '',
    })
    await wrapper.setProps({ entityState: 'working' })
    await wrapper.find('.stop-btn').trigger('click')
    expect(stop).toHaveBeenCalledWith('a-1')
  })

  it('asks for confirmation on worker cancellation without fetching per-row controls', async () => {
    const { wrapper } = await workerPanel()
    const tasks = useTasksStore()
    tasks.tasks = [{ id: 't-1', name: 'Review', state: 'working', worker_id: 'w-1' }]
    const confirm = vi.fn().mockReturnValue(false)
    vi.stubGlobal('confirm', confirm)
    await wrapper.get('.expand-toggle').trigger('click')
    await wrapper.findAll('.task-select').at(-1).setValue('t-1')
    await wrapper.get('.cancel-btn').trigger('click')
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('Review (t-1)'))
    expect(request).toHaveBeenCalledTimes(1)
    expect(request.mock.calls[0]![0]).toBe('/guilds/guild-1/workers/w-1/capabilities')
  })

  it('only shows task actions when relevant tasks exist', async () => {
    const { wrapper } = await workerPanel()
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
