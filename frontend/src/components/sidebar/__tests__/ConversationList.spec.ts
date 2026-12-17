import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import ConversationList from '../ConversationList.vue'
import { useGuildStore } from '../../../stores/guild'
import { useConversationsStore } from '../../../stores/conversations'
import { taskTabId, useUiStore } from '../../../stores/ui'
import { useTasksStore } from '../../../stores/tasks'
import { api } from '../../../utils/api'
import type { Conversation, TaskTreeData, TaskTreeNode } from '../../../types'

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
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
}))

const task = (id: string, state: string, children: TaskTreeNode[] = []): TaskTreeNode =>
  ({ id, name: `Task ${id}`, state, children }) as TaskTreeNode

const tree: TaskTreeData = {
  conversations: [
    { ...conversations[0], tasks: [task('t-parent', 'running', [task('t-child', 'done')])] },
  ],
  ungrouped: [task('t-loose', 'done')],
}

async function mountList() {
  useGuildStore().currentGuild = { id: 'g1', name: 'Guild 1' }
  vi.mocked(api).mockImplementation(async (path: string) =>
    path.endsWith('/tasks/tree')
      ? tree
      : conversations.map((conversation) => ({ ...conversation })),
  )
  const wrapper = mount(ConversationList)
  await flushPromises()
  return wrapper
}

describe('ConversationList', () => {
  beforeEach(() => setActivePinia(createPinia()))
  afterEach(() => {
    vi.restoreAllMocks()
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
        created_at: '2026-01-02T00:00:00Z',
      },
      { id: 't-standard', name: 'Ordinary task', state: 'working', task_type: 'standard' },
      {
        id: 't-finished',
        name: 'Finished chat',
        state: 'done',
        task_type: 'interactive',
        finished_at: '2026-01-02T00:00:00Z',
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

  it('keeps linked sessions recognizable without duplicating them in the task tree', async () => {
    const wrapper = await mountList()
    useTasksStore().tasks = [
      {
        id: 't-parent',
        name: 'Linked chat',
        state: 'working',
        task_type: 'interactive',
        conversation_id: 1,
        conversation_ids: [1, 2],
        created_at: '2026-01-02T00:00:00Z',
      },
    ]
    await flushPromises()
    expect(wrapper.findAll('.conversation-entry')).toHaveLength(1)
    expect(wrapper.get('.interaction-context').text()).toContain('Deploy pipeline, Fix login')
    expect(wrapper.text()).not.toContain('Task t-parent')
    expect(wrapper.text()).toContain('Task t-child')
    await wrapper.get('.conversation-entry').trigger('click')
    expect(useUiStore().selectedTaskId).toBe('t-parent')
    await wrapper.get('.open-btn').trigger('click')
    expect(useUiStore().selectedConversationId).toBe(1)
    expect(useUiStore().activeTab).toBe('conversation-1')
    wrapper.unmount()
  })

  it('keeps nested task navigation when only the conversation message body matches search', async () => {
    const wrapper = await mountList()
    useTasksStore().tasks = [
      {
        id: 't-parent',
        name: 'Linked chat',
        state: 'working',
        task_type: 'interactive',
        conversation_id: 1,
        created_at: '2026-01-02T00:00:00Z',
      },
    ]
    await flushPromises()
    expect(wrapper.find('.conversation-entry').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('Task t-parent')

    vi.useFakeTimers()
    vi.mocked(api).mockResolvedValueOnce([conversations[0]])
    await wrapper.get('input[type="search"]').setValue('message-body-only match')
    await vi.advanceTimersByTimeAsync(250)
    expect(wrapper.find('.conversation-entry').exists()).toBe(false)
    const conversation = wrapper.get('.conversation-item')
    expect(conversation.text()).toContain('Deploy pipeline')
    const nestedTask = conversation
      .findAll('.task-row')
      .find((row) => row.text().includes('Task t-parent'))
    expect(nestedTask).toBeDefined()
    await nestedTask!.trigger('click')
    expect(useUiStore().selectedTaskId).toBe('t-parent')
    expect(useUiStore().activeTab).toBe(taskTabId('t-parent'))
    wrapper.unmount()
  })

  it('prioritizes an older interactive entry before applying the combined limit (#1683)', async () => {
    const wrapper = await mountList()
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
    useConversationsStore().conversations = Array.from({ length: 25 }, (_, index) => ({
      ...conversations[0],
      id: index + 1,
    }))
    await wrapper.findAll('select')[1].setValue('25')
    expect(wrapper.findAll('.conversation-row')).toHaveLength(24)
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
    let wrapper = await mountList()
    const store = useConversationsStore()
    const orderedConversations = [
      { ...conversations[0], id: 10, name: 'Ten', updated_at: '2026-02-01T00:00:00Z' },
      { ...conversations[0], id: 2, name: 'Two', updated_at: '2026-02-01T00:00:00Z' },
      { ...conversations[0], id: 3, name: 'Three', updated_at: '2026-01-01T00:00:00Z' },
    ]
    store.conversations = orderedConversations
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

    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-03-01T00:00:00Z'))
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

  it('applies sidebar search, status, time and count filters to interactive entries', async () => {
    const wrapper = await mountList()
    useTasksStore().tasks = [
      {
        id: 't-chat',
        name: 'Build chat',
        description: 'Investigate the compiler',
        state: 'working',
        task_type: 'interactive',
        created_at: '2026-01-02T00:00:00Z',
      },
    ]
    await flushPromises()
    await wrapper.findAll('.filter-btn')[2].trigger('click')
    expect(wrapper.find('.conversation-entry').exists()).toBe(false)
    await wrapper.findAll('.filter-btn')[0].trigger('click')
    expect(wrapper.find('.conversation-entry').exists()).toBe(true)
    await wrapper.findAll('select')[0].setValue('24')
    expect(wrapper.find('.conversation-entry').exists()).toBe(false)
    await wrapper.findAll('select')[0].setValue('0')
    vi.useFakeTimers()
    vi.mocked(api).mockResolvedValueOnce([])
    await wrapper.get('input[type="search"]').setValue('compiler')
    await vi.advanceTimersByTimeAsync(250)
    expect(wrapper.findAll('.conversation-entry')).toHaveLength(1)
    expect(wrapper.text()).not.toContain('No matching conversations.')
    await wrapper.get('input[type="search"]').setValue('')
    useTasksStore().tasks = Array.from({ length: 30 }, (_, index) => ({
      id: `t-chat-${index}`,
      name: `Chat ${index}`,
      state: 'working',
      task_type: 'interactive',
      created_at: '2026-01-02T00:00:00Z',
    }))
    await wrapper.findAll('select')[1].setValue('25')
    expect(wrapper.findAll('.conversation-entry')).toHaveLength(25)
    wrapper.unmount()
  })

  it('defaults to active conversations while retaining other statuses in the store', async () => {
    const wrapper = await mountList()
    expect(wrapper.find('.filter-btn.active').text()).toBe('Active')
    expect(wrapper.findAll('.conversation-row')).toHaveLength(1)
    expect(wrapper.text()).toContain('Deploy pipeline')
    expect(wrapper.text()).not.toContain('Fix login')
    expect(wrapper.text()).not.toContain('Old deployment')
    expect(useConversationsStore().conversations).toEqual(conversations)
    wrapper.unmount()
  })

  it('filters only the sidebar without replacing tab data or changing selection', async () => {
    const wrapper = await mountList()
    const ui = useUiStore()
    const store = useConversationsStore()
    ui.selectConversation(1)
    ui.openConversationTab(2)
    const openedIds = [...ui.openedConversationIds]
    const selectedId = ui.selectedConversationId
    const activeTab = ui.activeTab

    for (const [index, count] of [
      [1, 1],
      [2, 1],
      [3, 1],
      [0, 3],
    ]) {
      await wrapper.findAll('.filter-btn')[index].trigger('click')
      expect(wrapper.findAll('.conversation-row')).toHaveLength(count)
      expect(store.conversations).toEqual(conversations)
      expect(ui.openedConversationIds).toEqual(openedIds)
      expect(ui.selectedConversationId).toBe(selectedId)
      expect(ui.activeTab).toBe(activeTab)
    }
    expect(api).toHaveBeenCalledTimes(2)
    expect(api).toHaveBeenCalledWith('/api/guilds/g1/conversations')
    expect(api).toHaveBeenCalledWith('/guilds/g1/tasks/tree')
    wrapper.unmount()
  })

  it('combines server search with status and live updates without replacing tab data', async () => {
    const wrapper = await mountList()
    await wrapper.findAll('.filter-btn')[0].trigger('click')
    vi.useFakeTimers()
    vi.mocked(api).mockResolvedValueOnce([conversations[0], conversations[2]])
    const search = wrapper.get('input[type="search"]')
    await search.setValue('  DEPLOY  ')
    await vi.advanceTimersByTimeAsync(250)
    expect(api).toHaveBeenLastCalledWith('/api/guilds/g1/conversations?q=DEPLOY')
    expect(useConversationsStore().conversations).toEqual(conversations)
    expect(wrapper.findAll('.conversation-row')).toHaveLength(2)
    await wrapper.findAll('.filter-btn')[1].trigger('click')
    expect(wrapper.findAll('.conversation-row')).toHaveLength(1)

    useConversationsStore().handleWebSocketMessage({
      type: 'conversation-updated',
      conversationId: 1,
      status: 'archived',
    })
    await flushPromises()
    expect(wrapper.findAll('.conversation-row')).toHaveLength(0)
    expect(wrapper.text()).toContain('No matching conversations.')
    await wrapper.findAll('.filter-btn')[2].trigger('click')
    expect(wrapper.findAll('.conversation-row')).toHaveLength(1)
    await search.setValue('')
    expect(wrapper.findAll('.conversation-row')).toHaveLength(2)
    wrapper.unmount()
  })

  it('shows message-only matches from older conversations without dropping open tabs', async () => {
    const wrapper = await mountList()
    vi.useFakeTimers()
    const ui = useUiStore()
    ui.selectConversation(1)
    ui.openConversationTab(1)
    const older = { ...conversations[0], id: 999, name: 'Unrelated title' }
    vi.mocked(api).mockResolvedValueOnce([older])
    await wrapper.get('input[type="search"]').setValue('message text')
    await vi.advanceTimersByTimeAsync(250)
    expect(wrapper.findAll('.conversation-row')).toHaveLength(1)
    expect(wrapper.text()).toContain('Unrelated title')
    expect(useConversationsStore().conversations).toEqual(conversations)
    expect(ui.openedConversationIds).toEqual([1])
    expect(ui.activeTab).toBe('conversation-1')
    wrapper.unmount()
  })

  it('ignores outdated search responses after clearing the search', async () => {
    const wrapper = await mountList()
    vi.useFakeTimers()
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
    resolve([])
    await vi.advanceTimersByTimeAsync(0)
    expect(wrapper.findAll('.conversation-row')).toHaveLength(1)
    wrapper.unmount()
  })

  it('reports search failures rather than claiming there are no matches', async () => {
    const wrapper = await mountList()
    vi.useFakeTimers()
    vi.spyOn(console, 'error').mockImplementation(() => {})
    vi.mocked(api).mockRejectedValueOnce(new Error('unavailable'))
    await wrapper.get('input[type="search"]').setValue('needle')
    await vi.advanceTimersByTimeAsync(250)
    expect(wrapper.get('[role="alert"]').text()).toContain('Search failed')
    wrapper.unmount()
  })

  it('nests the task hierarchy under its conversation with expand/collapse and open', async () => {
    const wrapper = await mountList()
    await wrapper.findAll('.filter-btn')[0].trigger('click')
    const row = wrapper
      .findAll('.conversation-row')
      .find((row) => row.text().includes('Deploy pipeline'))!
    // Live work → expanded by default; parent task's own toggle reveals the child.
    expect(wrapper.text()).toContain('Task t-parent')
    expect(wrapper.text()).toContain('Task t-loose')
    await row.trigger('click')
    expect(wrapper.text()).not.toContain('Task t-parent')
    expect(useUiStore().selectedConversationId).toBeNull()

    await row.get('.open-btn').trigger('click')
    expect(useUiStore().selectedConversationId).toBe(1)
    wrapper.unmount()
  })

  it('activates the existing conversation tab when Open is clicked again', async () => {
    const wrapper = await mountList()
    const ui = useUiStore()
    const open = wrapper.get('.open-btn')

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
    const wrapper = await mountList()
    const store = useConversationsStore()
    store.conversations = [
      { ...conversations[0], id: 1, name: 'Newer creation', updated_at: '2026-01-02T00:00:00Z' },
      { ...conversations[0], id: 2, name: 'Older but active', updated_at: '2026-01-03T00:00:00Z' },
    ]
    await flushPromises()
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

  it('filters by time range and defaults to 100 visible conversations', async () => {
    const recent = new Date().toISOString()
    conversations[0].updated_at = recent
    const wrapper = await mountList()
    conversations[0].updated_at = '2026-01-01T00:00:00Z'
    const [range, limit] = wrapper.findAll('select')
    await range.setValue('24')
    expect(wrapper.findAll('.conversation-row')).toHaveLength(1)
    await range.setValue('0')
    await wrapper.findAll('.filter-btn')[0].trigger('click')
    useConversationsStore().conversations = Array.from({ length: 110 }, (_, i) => ({
      ...conversations[1],
      id: 100 + i,
    }))
    await flushPromises()
    expect(limit.element.value).toBe('100')
    expect(wrapper.findAll('.conversation-row')).toHaveLength(100)
    await limit.setValue('0')
    expect(wrapper.findAll('.conversation-row')).toHaveLength(110)
    wrapper.unmount()
  })
})
