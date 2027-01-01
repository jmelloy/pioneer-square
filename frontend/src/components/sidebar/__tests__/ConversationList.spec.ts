import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import ConversationList from '../ConversationList.vue'
import { useGuildStore } from '../../../stores/guild'
import { useConversationsStore } from '../../../stores/conversations'
import { taskTabId, useUiStore } from '../../../stores/ui'
import { useTasksStore } from '../../../stores/tasks'
import { useAgentsStore } from '../../../stores/agents'
import EntityActions from '../../log-pane/EntityActions.vue'
import { api } from '../../../utils/api'
import type { Conversation, TaskTreeData, TaskTreeNode } from '../../../types'

vi.mock('../../../composables/useModels', () => ({
  useModels: () => ({ loadModels: vi.fn(), modelsForProvider: () => [] }),
}))

vi.mock('../../../utils/api', async () => {
  const actual = await vi.importActual<typeof import('../../../utils/api')>('../../../utils/api')
  return { ...actual, api: vi.fn() }
})

const conversations: Conversation[] = ['active', 'archived', 'closed'].map((status, index) => ({
  id: index + 1,
  user_id: 'u-1',
  discord_thread_id: null,
  name: ['Deploy pipeline', 'Fix login', 'Old deployment'][index],
  status: status as Conversation['status'],
  created_at: '2026-02-27T00:00:00Z',
  updated_at: '2026-02-27T00:00:00Z',
}))

const task = (id: string, state: string, children: TaskTreeNode[] = []): TaskTreeNode =>
  ({ id, name: `Task ${id}`, state, children }) as TaskTreeNode

conversations[0].tasks = [task('t-parent', 'running', [task('t-child', 'done')])]

// Conversation trees come with the list; /tasks/tree only feeds the ungrouped section.
const tree: TaskTreeData = { conversations: [], ungrouped: [task('t-loose', 'done')] }

const NOW = new Date('2026-03-01T00:00:00Z')
const SEARCH_CUTOFF = '2026-02-22T00:00:00.000Z'

function listRequests() {
  return vi
    .mocked(api)
    .mock.calls.map(([path]) => new URL(path, 'http://localhost'))
    .filter((url) => url.pathname === '/api/guilds/g1/conversations')
    .map((url) => Object.fromEntries(url.searchParams))
}

function page(start = 1000, length = 100): Conversation[] {
  return Array.from({ length }, (_, index) => ({
    ...conversations[0],
    id: start + index,
    name: `Conversation ${start + index}`,
    updated_at: '2026-02-28T12:00:00Z',
  }))
}

async function mountList(results = conversations) {
  useGuildStore().currentGuild = { id: 'g1', name: 'Guild 1' }
  vi.mocked(api).mockImplementation(async (path: string) =>
    path.endsWith('/tasks/tree') ? tree : results.map((conversation) => ({ ...conversation })),
  )
  const wrapper = mount(ConversationList)
  await flushPromises()
  return wrapper
}

describe('ConversationList', () => {
  it('shows quick start only for a free worker-backed slot and permitted members', async () => {
    const wrapper = await mountList()
    expect(wrapper.findComponent(EntityActions).exists()).toBe(false)
    const agents = useAgentsStore()
    agents.registerAgent({ agentId: 'a-offline', workerId: 'w-offline', state: 'offline' })
    agents.registerAgent({ agentId: 'a-busy', workerId: 'w-busy', state: 'working' })
    agents.registerAgent({ agentId: 'a-local', state: 'idle' })
    await flushPromises()
    expect(wrapper.findComponent(EntityActions).exists()).toBe(false)
    vi.mocked(api).mockResolvedValue({ tool: 'pi', tools: ['pi'], models: {} })
    agents.registerAgent({ agentId: 'a-free', workerId: 'w-free', state: 'idle' })
    await flushPromises()
    expect(wrapper.getComponent(EntityActions).props()).toMatchObject({
      kind: 'worker',
      id: 'w-free',
      quickStart: true,
    })
    expect(wrapper.get('.run-btn').text()).toBe('▶ Start session')
    useGuildStore().currentGuild!.can_start_interactive = false
    await flushPromises()
    expect(wrapper.findComponent(EntityActions).exists()).toBe(false)
    useGuildStore().currentGuild!.can_start_interactive = true
    agents.updateAgentState('a-free', 'error', null, 't-existing')
    await flushPromises()
    expect(wrapper.findComponent(EntityActions).exists()).toBe(false)
    agents.updateAgentState('a-free', 'idle')
    await flushPromises()
    expect(wrapper.findComponent(EntityActions).exists()).toBe(true)
  })

  beforeEach(() => {
    setActivePinia(createPinia())
    vi.mocked(api).mockReset()
    vi.useFakeTimers()
    vi.setSystemTime(NOW)
  })
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  it('shows interactive sessions in the default sidebar and resumes the existing task tab', async () => {
    const wrapper = await mountList()
    const tasks = useTasksStore()
    tasks.tasks = [
      {
        id: 't-chat',
        name: 'Debug deploy',
        description: 'Check the failing build',
        state: 'working',
        task_type: 'interactive',
        worker_id: 'w-1',
        created_at: '2026-02-28T00:00:00Z',
      },
      { id: 't-standard', name: 'Ordinary task', state: 'working', task_type: 'standard' },
      {
        id: 't-finished',
        name: 'Finished chat',
        state: 'done',
        task_type: 'interactive',
        finished_at: '2026-02-28T00:00:00Z',
      },
    ]
    await flushPromises()
    const entry = wrapper.get('.conversation-entry')
    expect(entry.text()).toContain('Debug deploy')
    expect(entry.text()).toContain('interactive')
    expect(entry.text()).toContain('working')
    expect(entry.text()).toContain('Check the failing build')
    expect(wrapper.text()).not.toContain('Ordinary task')
    expect(wrapper.text()).not.toContain('Finished chat')
    await entry.trigger('click')
    const ui = useUiStore()
    expect(ui.selectedTaskId).toBe('t-chat')
    expect(ui.activeTab).toBe(taskTabId('t-chat'))
    ui.activeTab = 'factory'
    await entry.trigger('keydown', { key: 'Enter' })
    expect(ui.activeTab).toBe(taskTabId('t-chat'))
    expect(ui.openedTaskIds).toEqual(['t-chat'])
    tasks.tasks[0].state = 'awaiting-review'
    await flushPromises()
    expect(entry.text()).toContain('review')
    wrapper.unmount()
  })

  it('keeps linked sessions recognizable as one entry', async () => {
    const wrapper = await mountList()
    useTasksStore().tasks = [
      {
        id: 't-parent',
        name: 'Linked chat',
        state: 'working',
        task_type: 'interactive',
        conversation_id: 1,
        conversation_ids: [1, 2],
        created_at: '2026-02-28T00:00:00Z',
      },
    ]
    await flushPromises()
    expect(wrapper.findAll('.conversation-entry')).toHaveLength(1)
    expect(wrapper.get('.interaction-context').text()).toContain('Deploy pipeline, Fix login')
    expect(wrapper.text()).not.toContain('Task t-parent')
    await wrapper.get('.conversation-entry').trigger('click')
    expect(useUiStore().selectedTaskId).toBe('t-parent')
    await wrapper.get('.conversation-row').trigger('click')
    expect(useUiStore().selectedConversationId).toBe(1)
    expect(useUiStore().activeTab).toBe('conversation-1')
    wrapper.unmount()
  })

  it('keeps the conversation reachable when only its message body matches search', async () => {
    const wrapper = await mountList()
    useTasksStore().tasks = [
      {
        id: 't-parent',
        name: 'Linked chat',
        state: 'working',
        task_type: 'interactive',
        conversation_id: 1,
        created_at: '2026-02-28T00:00:00Z',
      },
    ]
    await flushPromises()
    expect(wrapper.find('.conversation-entry').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('Task t-parent')

    vi.mocked(api).mockResolvedValueOnce([conversations[0]])
    await wrapper.get('input[type="search"]').setValue('message-body-only match')
    await vi.advanceTimersByTimeAsync(250)
    expect(wrapper.find('.conversation-entry').exists()).toBe(false)
    const conversation = wrapper.get('.conversation-item')
    expect(conversation.text()).toContain('Deploy pipeline')
    await conversation.get('.conversation-row').trigger('click')
    expect(useUiStore().activeTab).toBe('conversation-1')
    wrapper.unmount()
  })

  it('prioritizes an older interactive entry without duplicating its nested task (#1683)', async () => {
    const wrapper = await mountList(page(1, 25))
    useTasksStore().tasks = [
      {
        id: 't-parent',
        name: 'Linked chat',
        state: 'working',
        task_type: 'interactive',
        conversation_id: 1,
        created_at: '2025-01-01T00:00:00Z',
      },
    ]
    await flushPromises()
    expect(
      wrapper.get('.rows').element.firstElementChild?.querySelector('.conversation-entry'),
    ).toBe(wrapper.get('.conversation-entry').element)
    expect(wrapper.text()).not.toContain('Task t-parent')
    await wrapper.get('.conversation-entry').trigger('click')
    expect(useUiStore().activeTab).toBe(taskTabId('t-parent'))
    wrapper.unmount()
  })

  it('keeps interactive tasks first through live updates and refreshes (#1683)', async () => {
    const tasks = useTasksStore()
    tasks.tasks = [
      {
        id: 't-older',
        name: 'Older chat',
        state: 'working',
        task_type: 'interactive',
        created_at: '2025-01-01T00:00:00Z',
      },
      {
        id: 't-newer',
        name: 'Newer chat',
        state: 'working',
        task_type: 'interactive',
        created_at: '2025-02-01T00:00:00Z',
      },
    ]
    const orderedConversations = [
      { ...conversations[0], tasks: [], id: 10, name: 'Ten', updated_at: '2026-02-28T00:00:00Z' },
      { ...conversations[0], tasks: [], id: 2, name: 'Two', updated_at: '2026-02-28T00:00:00Z' },
      { ...conversations[0], tasks: [], id: 3, name: 'Three', updated_at: '2026-02-27T00:00:00Z' },
    ]
    let wrapper = await mountList(orderedConversations)
    const store = useConversationsStore()
    const names = () =>
      wrapper
        .findAll('.rows > .tree-row-group, .rows > .conversation-item')
        .map((row) =>
          row.find('.task-name').exists()
            ? row.get('.task-name').text()
            : row.get('.conversation-name').text(),
        )
    await flushPromises()
    expect(names()).toEqual(['Newer chat', 'Older chat', 'Ten', 'Two', 'Three'])

    vi.setSystemTime(new Date('2026-03-02T00:00:00Z'))
    store.handleWebSocketMessage({
      type: 'conversation-updated',
      conversationId: 3,
    })
    tasks.tasks.reverse()
    await flushPromises()
    expect(names()).toEqual(['Newer chat', 'Older chat', 'Three', 'Ten', 'Two'])

    const refreshedConversations = store.conversations.map((conversation) => ({ ...conversation }))
    wrapper.unmount()
    vi.mocked(api).mockImplementation(async (path: string) =>
      path.endsWith('/tasks/tree') ? tree : refreshedConversations,
    )
    wrapper = mount(ConversationList)
    await flushPromises()
    expect(names()).toEqual(['Newer chat', 'Older chat', 'Three', 'Ten', 'Two'])
    wrapper.unmount()
  })

  it('applies search and time filters to interactive entries independently of archived status', async () => {
    const wrapper = await mountList()
    useTasksStore().tasks = [
      {
        id: 't-chat',
        name: 'Build chat',
        description: 'Investigate the compiler',
        state: 'working',
        task_type: 'interactive',
        created_at: '2026-02-27T00:00:00Z',
      },
    ]
    await flushPromises()
    await wrapper.get<HTMLInputElement>('input[type="checkbox"]').setValue(true)
    await flushPromises()
    expect(wrapper.find('.conversation-entry').exists()).toBe(true)
    await wrapper.get('select').setValue('24')
    await flushPromises()
    expect(wrapper.find('.conversation-entry').exists()).toBe(false)
    await wrapper.get('select').setValue('0')
    await flushPromises()
    vi.mocked(api).mockResolvedValueOnce([])
    await wrapper.get('input[type="search"]').setValue('compiler')
    await vi.advanceTimersByTimeAsync(250)
    expect(wrapper.findAll('.conversation-entry')).toHaveLength(1)
    expect(wrapper.text()).not.toContain('No matching conversations.')
    wrapper.unmount()
  })

  it('defaults to active, any-time browsing with no status tabs or count selector', async () => {
    const wrapper = await mountList()
    expect(wrapper.find('.filter-btn').exists()).toBe(false)
    expect(wrapper.get<HTMLInputElement>('input[type="checkbox"]').element.checked).toBe(false)
    expect(wrapper.findAll('select')).toHaveLength(1)
    expect(wrapper.get('select').element.value).toBe('0')
    expect(wrapper.findAll('.conversation-row')).toHaveLength(1)
    expect(wrapper.text()).toContain('Deploy pipeline')
    expect(wrapper.text()).not.toContain('Fix login')
    expect(wrapper.text()).not.toContain('Old deployment')
    expect(useConversationsStore().conversations).toEqual(conversations)
    expect(api).toHaveBeenCalledTimes(1)
    expect(listRequests()).toEqual([{ status: 'active', limit: '100', offset: '0' }])
    expect(api).not.toHaveBeenCalledWith('/guilds/g1/tasks/tree')
    wrapper.unmount()
  })

  it('does not show older cached active conversations absent from the returned browse page', async () => {
    const cached = {
      ...conversations[0],
      id: 999,
      name: 'Cached older active tab',
      updated_at: '2026-01-01T00:00:00Z',
    }
    const store = useConversationsStore()
    store.conversations = [cached]
    useUiStore().selectConversation(cached.id)
    const wrapper = await mountList()
    expect(wrapper.findAll('.conversation-name').map((row) => row.text())).toEqual([
      'Deploy pipeline',
    ])
    expect(store.conversations).toContainEqual(cached)
    expect(useUiStore().activeTab).toBe('conversation-999')
    await wrapper.get<HTMLInputElement>('input[type="checkbox"]').setValue(true)
    await flushPromises()
    expect(wrapper.findAll('.conversation-row')).toHaveLength(3)
    expect(wrapper.text()).not.toContain(cached.name)
    expect(store.conversations).toContainEqual(cached)
    wrapper.unmount()
  })

  it('does not add an older active detail fetch to the browse page', async () => {
    const wrapper = await mountList()
    const older = {
      ...conversations[0],
      id: 999,
      name: 'Fetched older active tab',
      updated_at: '2026-01-01T00:00:00Z',
    }
    vi.mocked(api).mockResolvedValueOnce(older)
    await useConversationsStore().fetchConversation('g1', older.id)
    await flushPromises()
    expect(api).toHaveBeenLastCalledWith('/api/guilds/g1/conversations/999')
    expect(useConversationsStore().conversations).toContainEqual(older)
    expect(wrapper.findAll('.conversation-name').map((row) => row.text())).toEqual([
      'Deploy pipeline',
    ])
    wrapper.unmount()
  })

  it('adds active conversations through the real guild WebSocket subscription dispatch', async () => {
    const socket = {
      close: vi.fn(),
      onmessage: null as ((event: { data: string }) => void) | null,
    }
    vi.stubGlobal(
      'WebSocket',
      vi.fn(function () {
        return socket
      }),
    )
    const wrapper = await mountList()
    const guild = useGuildStore()
    guild.connectWebSocket('g1')
    socket.onmessage!({
      data: JSON.stringify({
        type: 'conversation-created',
        conversationId: 999,
        name: 'New live conversation',
        status: 'active',
        createdAt: NOW.toISOString(),
      }),
    })
    await flushPromises()
    expect(wrapper.findAll('.conversation-name').map((row) => row.text())).toEqual([
      'New live conversation',
      'Deploy pipeline',
    ])
    expect(useConversationsStore().conversations.find((c) => c.id === 999)?.name).toBe(
      'New live conversation',
    )
    wrapper.unmount()
    guild.disconnectWebSocket()
  })

  it('includes archived and closed together without replacing tab data or changing selection', async () => {
    const wrapper = await mountList()
    const ui = useUiStore()
    const store = useConversationsStore()
    ui.selectConversation(1)
    ui.openConversationTab(2)
    const openedIds = [...ui.openedConversationIds]
    const selectedId = ui.selectedConversationId
    const activeTab = ui.activeTab
    const checkbox = wrapper.get<HTMLInputElement>('input[type="checkbox"]')
    expect(wrapper.get('.archive-filter').text()).toBe('Include archived')

    await checkbox.setValue(true)
    await flushPromises()
    expect(wrapper.findAll('.conversation-row')).toHaveLength(3)
    expect(wrapper.text()).toContain('Fix login')
    expect(wrapper.text()).toContain('Old deployment')
    expect(listRequests().at(-1)).toEqual({ limit: '100', offset: '0' })
    await checkbox.setValue(false)
    await flushPromises()
    expect(wrapper.findAll('.conversation-row')).toHaveLength(1)
    expect(listRequests().at(-1)).toEqual({ status: 'active', limit: '100', offset: '0' })
    expect(store.conversations).toEqual(conversations)
    expect(ui.openedConversationIds).toEqual(openedIds)
    expect(ui.selectedConversationId).toBe(selectedId)
    expect(ui.activeTab).toBe(activeTab)
    wrapper.unmount()
  })

  it('enters search with archived included and last 7 days, then restores default browsing', async () => {
    const wrapper = await mountList()
    const search = wrapper.get('input[type="search"]')
    const checkbox = wrapper.get<HTMLInputElement>('input[type="checkbox"]')
    const range = wrapper.get('select')
    await search.setValue('   ')
    expect(checkbox.element.checked).toBe(false)
    expect(range.element.value).toBe('0')
    expect(listRequests()).toHaveLength(1)

    vi.mocked(api).mockResolvedValueOnce([conversations[0], conversations[2]])
    await search.setValue('  DEPLOY  ')
    expect(checkbox.element.checked).toBe(true)
    expect(range.element.value).toBe('168')
    await vi.advanceTimersByTimeAsync(249)
    expect(listRequests()).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(listRequests().at(-1)).toEqual({
      q: 'DEPLOY',
      updated_since: SEARCH_CUTOFF,
      limit: '100',
      offset: '0',
    })
    expect(wrapper.findAll('.conversation-row')).toHaveLength(2)
    await search.setValue('')
    await flushPromises()
    expect(checkbox.element.checked).toBe(false)
    expect(range.element.value).toBe('0')
    expect(wrapper.findAll('.conversation-row')).toHaveLength(1)
    expect(listRequests().at(-1)).toEqual({ status: 'active', limit: '100', offset: '0' })
    wrapper.unmount()
  })

  it('preserves search refinements while typing and restores custom browse settings on clearing', async () => {
    const wrapper = await mountList()
    const search = wrapper.get('input[type="search"]')
    const checkbox = wrapper.get<HTMLInputElement>('input[type="checkbox"]')
    const range = wrapper.get('select')
    await checkbox.setValue(true)
    await range.setValue('720')
    await flushPromises()
    await search.setValue('deploy')
    await vi.advanceTimersByTimeAsync(250)
    expect(range.element.value).toBe('168')

    const requestCount = listRequests().length
    const refinedCutoff = new Date(Date.now() - 24 * 3_600_000).toISOString()
    await checkbox.setValue(false)
    await range.setValue('24')
    await vi.advanceTimersByTimeAsync(249)
    expect(listRequests()).toHaveLength(requestCount)
    await vi.advanceTimersByTimeAsync(1)
    expect(listRequests().at(-1)).toEqual({
      status: 'active',
      q: 'deploy',
      updated_since: refinedCutoff,
      limit: '100',
      offset: '0',
    })
    await search.setValue('deploy pipeline')
    expect(checkbox.element.checked).toBe(false)
    expect(range.element.value).toBe('24')
    await vi.advanceTimersByTimeAsync(250)
    expect(listRequests().at(-1)?.q).toBe('deploy pipeline')
    const browseCutoff = new Date(Date.now() - 720 * 3_600_000).toISOString()
    await search.setValue('  ')
    await flushPromises()
    expect(checkbox.element.checked).toBe(true)
    expect(range.element.value).toBe('720')
    expect(listRequests().at(-1)).toEqual({
      updated_since: browseCutoff,
      limit: '100',
      offset: '0',
    })
    wrapper.unmount()
  })

  it('uses server result IDs with live cached metadata and keeps other open tabs', async () => {
    const wrapper = await mountList()
    const ui = useUiStore()
    const store = useConversationsStore()
    ui.selectConversation(1)
    ui.openConversationTab(1)
    const messageMatch = { ...conversations[0], id: 999, name: 'Unrelated title' }
    vi.mocked(api).mockResolvedValueOnce([messageMatch])
    await wrapper.get('input[type="search"]').setValue('message text')
    await vi.advanceTimersByTimeAsync(250)
    expect(wrapper.findAll('.conversation-row')).toHaveLength(1)
    expect(wrapper.text()).toContain('Unrelated title')
    expect(wrapper.text()).not.toContain('Deploy pipeline')
    expect(store.conversations).toEqual(expect.arrayContaining([...conversations, messageMatch]))
    expect(ui.openedConversationIds).toEqual([1])
    expect(ui.selectedConversationId).toBe(1)
    expect(ui.activeTab).toBe('conversation-1')

    store.handleWebSocketMessage({
      type: 'conversation-updated',
      conversationId: 999,
      name: 'Renamed live',
      status: 'archived',
    })
    await flushPromises()
    expect(wrapper.get('.conversation-row').text()).toContain('Renamed live')
    expect(wrapper.get('.conversation-row').text()).toContain('archived')
    wrapper.unmount()
  })

  it('clears an older active search match without leaking it or the old browse page', async () => {
    const wrapper = await mountList()
    const olderMatch = {
      ...conversations[0],
      id: 999,
      name: 'Older message-only match',
      updated_at: '2026-02-26T00:00:00Z',
    }
    const search = wrapper.get('input[type="search"]')
    vi.mocked(api).mockResolvedValueOnce([olderMatch])
    await search.setValue('message text')
    await vi.advanceTimersByTimeAsync(250)
    expect(wrapper.findAll('.conversation-name').map((row) => row.text())).toEqual([
      olderMatch.name,
    ])
    const currentPage = page(3000, 1)
    vi.mocked(api).mockResolvedValueOnce(currentPage)
    await search.setValue('')
    await flushPromises()
    expect(wrapper.findAll('.conversation-name').map((row) => row.text())).toEqual([
      currentPage[0].name,
    ])
    expect(useConversationsStore().conversations).toEqual(
      expect.arrayContaining([conversations[0], olderMatch, ...currentPage]),
    )
    expect(listRequests().at(-1)).toEqual({ status: 'active', limit: '100', offset: '0' })
    wrapper.unmount()
  })

  it('filters live status changes out of active-only search results', async () => {
    const wrapper = await mountList()
    await wrapper.get('input[type="search"]').setValue('message match')
    await vi.advanceTimersByTimeAsync(250)
    await wrapper.get<HTMLInputElement>('input[type="checkbox"]').setValue(false)
    await vi.advanceTimersByTimeAsync(250)
    expect(wrapper.findAll('.conversation-row')).toHaveLength(1)
    useConversationsStore().handleWebSocketMessage({
      type: 'conversation-updated',
      conversationId: 1,
      status: 'closed',
    })
    await flushPromises()
    expect(wrapper.findAll('.conversation-row')).toHaveLength(0)
    expect(wrapper.text()).toContain('No matching conversations.')
    wrapper.unmount()
  })

  it('ignores outdated search responses after clearing the search', async () => {
    const wrapper = await mountList()
    let resolve!: (results: Conversation[]) => void
    vi.mocked(api).mockReturnValueOnce(
      new Promise<Conversation[]>((done) => {
        resolve = done
      }),
    )
    const search = wrapper.get('input[type="search"]')
    await search.setValue('needle')
    await vi.advanceTimersByTimeAsync(250)
    await search.setValue('')
    await flushPromises()
    resolve([])
    await flushPromises()
    expect(wrapper.findAll('.conversation-row')).toHaveLength(1)
    expect(wrapper.text()).toContain('Deploy pipeline')
    wrapper.unmount()
  })

  it('loads the next server page in browsing without discarding cached tab metadata', async () => {
    const firstPage = page()
    const wrapper = await mountList(firstPage)
    const store = useConversationsStore()
    const cached = { ...conversations[1], id: 999, name: 'Open archived tab' }
    store.conversations.push(cached)
    useUiStore().selectConversation(cached.id)
    expect(wrapper.findAll('.conversation-row')).toHaveLength(100)
    expect(wrapper.get<HTMLButtonElement>('.load-more').text()).toBe('Load more')
    const secondPage = page(2000, 2)
    vi.mocked(api).mockResolvedValueOnce(secondPage)
    await wrapper.get<HTMLButtonElement>('.load-more').trigger('click')
    await flushPromises()
    expect(listRequests()).toEqual([
      { status: 'active', limit: '100', offset: '0' },
      { status: 'active', limit: '100', offset: '100' },
    ])
    expect(wrapper.findAll('.conversation-row')).toHaveLength(102)
    expect(wrapper.find('.load-more').exists()).toBe(false)
    expect(store.conversations).toEqual(
      expect.arrayContaining([...firstPage, ...secondPage, cached]),
    )
    expect(useUiStore().activeTab).toBe('conversation-999')
    wrapper.unmount()
  })

  it('resets browse pagination on filter changes without leaking prior pages from the cache', async () => {
    const firstPage = page()
    const previousMore = page(2000, 2)
    const wrapper = await mountList(firstPage)
    vi.mocked(api).mockResolvedValueOnce(previousMore)
    await wrapper.get<HTMLButtonElement>('.load-more').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.conversation-row')).toHaveLength(102)

    const newPage = page(3000)
    vi.mocked(api).mockResolvedValueOnce(newPage)
    await wrapper.get<HTMLInputElement>('input[type="checkbox"]').setValue(true)
    await flushPromises()
    expect(listRequests().at(-1)).toEqual({ limit: '100', offset: '0' })
    expect(wrapper.findAll('.conversation-row')).toHaveLength(100)
    expect(wrapper.text()).not.toContain('Conversation 1000')
    expect(wrapper.text()).not.toContain('Conversation 2000')
    const newMore = page(4000, 1)
    vi.mocked(api).mockResolvedValueOnce(newMore)
    await wrapper.get<HTMLButtonElement>('.load-more').trigger('click')
    await flushPromises()
    expect(listRequests().at(-1)).toEqual({ limit: '100', offset: '100' })
    expect(wrapper.findAll('.conversation-row')).toHaveLength(101)
    expect(wrapper.text()).toContain('Conversation 4000')
    expect(wrapper.text()).not.toContain('Conversation 1000')
    expect(wrapper.text()).not.toContain('Conversation 2000')
    expect(useConversationsStore().conversations).toEqual(
      expect.arrayContaining([...firstPage, ...previousMore, ...newPage, ...newMore]),
    )
    wrapper.unmount()
  })

  it('keeps the same query, status and cutoff when loading more after time passes', async () => {
    const wrapper = await mountList()
    await wrapper.get('input[type="search"]').setValue('message body')
    await vi.advanceTimersByTimeAsync(250)
    vi.mocked(api).mockResolvedValueOnce(page())
    const cutoff = new Date(Date.now() - 24 * 3_600_000).toISOString()
    await wrapper.get<HTMLInputElement>('input[type="checkbox"]').setValue(false)
    await wrapper.get('select').setValue('24')
    await vi.advanceTimersByTimeAsync(250)
    const options = {
      status: 'active',
      q: 'message body',
      updated_since: cutoff,
      limit: '100',
      offset: '0',
    }
    expect(listRequests().at(-1)).toEqual(options)
    vi.setSystemTime(new Date('2026-03-01T00:10:00Z'))
    vi.mocked(api).mockResolvedValueOnce(page(2000, 1))
    await wrapper.get<HTMLButtonElement>('.load-more').trigger('click')
    await flushPromises()
    expect(listRequests().at(-1)).toEqual({ ...options, offset: '100' })
    expect(wrapper.findAll('.conversation-row')).toHaveLength(101)
    expect(wrapper.find('.load-more').exists()).toBe(false)
    wrapper.unmount()
  })

  it('does not replace a new query with a pending load-more response', async () => {
    const wrapper = await mountList()
    vi.mocked(api).mockResolvedValueOnce(page())
    const search = wrapper.get('input[type="search"]')
    await search.setValue('first query')
    await vi.advanceTimersByTimeAsync(250)
    let resolveMore!: (results: Conversation[]) => void
    vi.mocked(api).mockReturnValueOnce(
      new Promise<Conversation[]>((done) => {
        resolveMore = done
      }),
    )
    await wrapper.get<HTMLButtonElement>('.load-more').trigger('click')
    expect(wrapper.get<HTMLButtonElement>('.load-more').element.disabled).toBe(true)
    expect(listRequests().at(-1)?.offset).toBe('100')
    const signal = vi.mocked(api).mock.calls.at(-1)?.[1]?.signal
    expect(signal).toBeInstanceOf(AbortSignal)
    expect(signal?.aborted).toBe(false)

    const current = {
      ...conversations[0],
      id: 1000,
      name: 'Current message-only match',
      updated_at: '2026-02-28T18:00:00Z',
    }
    vi.mocked(api).mockResolvedValueOnce([current])
    const cutoff = new Date(Date.now() - 168 * 3_600_000).toISOString()
    await search.setValue('second query')
    expect(signal?.aborted).toBe(true)
    await vi.advanceTimersByTimeAsync(250)
    expect(wrapper.get('.conversation-name').text()).toBe(current.name)
    resolveMore([
      { ...current, name: 'Obsolete overlapping metadata', updated_at: NOW.toISOString() },
      ...page(2000, 99),
    ])
    await flushPromises()
    expect(wrapper.findAll('.conversation-row')).toHaveLength(1)
    expect(wrapper.get('.conversation-name').text()).toBe(current.name)
    expect(useConversationsStore().conversations.find((c) => c.id === current.id)).toEqual(current)
    expect(useConversationsStore().conversations.some((c) => c.id === 2000)).toBe(false)
    expect(wrapper.find('.load-more').exists()).toBe(false)
    expect(listRequests().at(-1)).toEqual({
      q: 'second query',
      updated_since: cutoff,
      limit: '100',
      offset: '0',
    })
    wrapper.unmount()
  })

  it('reports a search failure without claiming no matches and retries the same query', async () => {
    const wrapper = await mountList()
    vi.spyOn(console, 'error').mockImplementation(() => {})
    vi.mocked(api).mockRejectedValueOnce(new Error('unavailable'))
    const search = wrapper.get('input[type="search"]')
    await search.setValue('needle')
    await vi.advanceTimersByTimeAsync(250)
    expect(wrapper.get('[role="alert"]').text()).toContain('Could not load conversations')
    expect(wrapper.text()).not.toContain('No matching conversations.')
    vi.mocked(api).mockResolvedValueOnce([conversations[0]])
    const failedRequest = listRequests().at(-1)
    await wrapper.get('[role="alert"] button').trigger('click')
    await flushPromises()
    expect(listRequests().at(-1)).toEqual(failedRequest)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.get('.conversation-name').text()).toBe('Deploy pipeline')
    expect(listRequests().at(-1)?.offset).toBe('0')
    wrapper.unmount()
  })

  it('retries a failed next page at the same offset without losing the first page', async () => {
    const wrapper = await mountList(page())
    vi.spyOn(console, 'error').mockImplementation(() => {})
    vi.mocked(api).mockRejectedValueOnce(new Error('unavailable'))
    await wrapper.get<HTMLButtonElement>('.load-more').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('Could not load conversations')
    expect(wrapper.findAll('.conversation-row')).toHaveLength(100)
    expect(wrapper.get<HTMLButtonElement>('[role="alert"] button').element.disabled).toBe(false)
    vi.mocked(api).mockResolvedValueOnce(page(2000, 1))
    await wrapper.get('[role="alert"] button').trigger('click')
    await flushPromises()
    expect(
      listRequests()
        .slice(-2)
        .map((params) => params.offset),
    ).toEqual(['100', '100'])
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.findAll('.conversation-row')).toHaveLength(101)
    expect(wrapper.find('.load-more').exists()).toBe(false)
    wrapper.unmount()
  })

  it('activates the existing conversation tab when the row is clicked again', async () => {
    const wrapper = await mountList()
    const ui = useUiStore()
    const open = wrapper.get('.conversation-row')

    await open.trigger('click')
    expect(ui.activeTab).toBe('conversation-1')
    ui.activeTab = 'factory'
    await flushPromises()

    await open.trigger('click')
    expect(ui.activeTab).toBe('conversation-1')
    expect(ui.selectedConversationId).toBe(1)
    expect(ui.openedConversationIds).toEqual([1])
    wrapper.unmount()
  })

  it('sorts by last activity and reorders on live updates', async () => {
    const wrapper = await mountList([
      { ...conversations[0], id: 1, name: 'Newer creation', updated_at: '2026-02-28T00:00:00Z' },
      { ...conversations[0], id: 2, name: 'Older but active', updated_at: '2026-02-28T12:00:00Z' },
    ])
    const store = useConversationsStore()
    expect(wrapper.findAll('.conversation-name').map((row) => row.text())).toEqual([
      'Older but active',
      'Newer creation',
    ])
    store.handleWebSocketMessage({
      type: 'conversation-updated',
      conversationId: 1,
    })
    await flushPromises()
    expect(wrapper.findAll('.conversation-name').map((row) => row.text())).toEqual([
      'Newer creation',
      'Older but active',
    ])
    wrapper.unmount()
  })

  it('filters returned conversations by time range while browsing', async () => {
    const returned = [
      { ...conversations[0], id: 10, name: 'Recent activity', updated_at: '2026-02-28T12:00:00Z' },
      { ...conversations[0], id: 11, name: 'Older activity', updated_at: '2026-01-01T00:00:00Z' },
    ]
    const wrapper = await mountList(returned)
    await wrapper.get('select').setValue('24')
    await flushPromises()
    expect(wrapper.findAll('.conversation-name').map((row) => row.text())).toEqual([
      'Recent activity',
    ])
    expect(listRequests().at(-1)).toEqual({
      status: 'active',
      updated_since: '2026-02-28T00:00:00.000Z',
      limit: '100',
      offset: '0',
    })
    await wrapper.get('select').setValue('0')
    await flushPromises()
    expect(wrapper.findAll('.conversation-name').map((row) => row.text())).toEqual([
      'Recent activity',
      'Older activity',
    ])
    wrapper.unmount()
  })

  it('pins the Guild conversation above the other rows', async () => {
    const guild: Conversation = {
      ...conversations[0],
      id: 99,
      kind: 'guild',
      user_id: null,
      name: 'Guild',
      updated_at: '2026-02-01T00:00:00Z',
    }
    const wrapper = await mountList([...conversations, guild])
    const names = wrapper.findAll('.conversation-name').map((el) => el.text())
    expect(names[0]).toBe('Guild')
    expect(names.filter((name) => name === 'Guild')).toHaveLength(1)
    expect(wrapper.find('.conversation-row.pinned').exists()).toBe(true)
    wrapper.unmount()
  })

  it('sends a new top-level message and opens the conversation it creates', async () => {
    const wrapper = await mountList()
    const guildStore = useGuildStore()
    const send = vi.spyOn(guildStore, 'sendMessage').mockReturnValue(true)
    await wrapper.find('.ask-input').setValue('Plan the release')
    await wrapper.find('.ask-foreman').trigger('submit')
    expect(send).toHaveBeenCalledWith({
      type: 'chat',
      from: 'user',
      to: 'foreman',
      content: 'Plan the release',
    })
    useConversationsStore().handleWebSocketMessage({
      type: 'conversation-created',
      conversationId: 42,
      userId: 'u-1',
      name: 'Plan the release',
      status: 'active',
      createdAt: '2026-03-01T00:00:00Z',
    })
    expect(useUiStore().activeTab).toBe('conversation-42')
    wrapper.unmount()
  })
})
