import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ConversationContext from '../chat-pane/ConversationContext.vue'
import { useConversationsStore } from '../../stores/conversations'
import { useGuildStore } from '../../stores/guild'
import { useTasksStore } from '../../stores/tasks'
import { useUiStore } from '../../stores/ui'
import { useGitHubStore } from '../../stores/github'
import { api } from '../../utils/api'
import type { ChatMessage, Task } from '../../types'

enableAutoUnmount(afterEach)

vi.mock('../../utils/api', async () => {
  const actual = await vi.importActual<typeof import('../../utils/api')>('../../utils/api')
  return { ...actual, api: vi.fn() }
})

let messages: unknown[] = []
let messagePages: { messages: unknown[]; has_previous: boolean }[] = []
let finishedTasks: unknown[] = []

describe('ConversationContext', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    messages = []
    messagePages = []
    finishedTasks = []
    vi.mocked(api).mockReset()
    vi.mocked(api).mockImplementation(async (url: string) =>
      url.includes('/messages')
        ? (messagePages.shift() ?? { messages, has_previous: false })
        : url.includes('/tasks?')
          ? finishedTasks
          : { tokens: 90_000, budget: 120_000 },
    )
    useGuildStore().currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [
      {
        id: 7,
        user_id: 'u-1',
        discord_thread_id: null,
        name: 'Table cleanup',
        status: 'active',
        created_at: '2026-03-01T00:00:00Z',
        updated_at: '2026-03-01T00:00:00Z',
      },
    ]
    useTasksStore().tasks = [
      { id: 't-1', name: 'users table', state: 'working', conversation_ids: [7] },
      { id: 't-2', name: 'other', state: 'pending', conversation_ids: [8] },
    ] as Task[]
  })

  afterEach(() => vi.restoreAllMocks())

  it('shows the guild queue on the Factory Floor', () => {
    const wrapper = mount(ConversationContext)
    expect(wrapper.text()).toContain('Guild')
    expect(wrapper.text()).toContain('working')
    expect(api).not.toHaveBeenCalled()
  })

  it('follows the open conversation tab with its tasks and context use', async () => {
    const wrapper = mount(ConversationContext)
    useUiStore().openConversationTab(7)
    await flushPromises()
    expect(api).toHaveBeenCalledWith('/api/guilds/g1/conversations/7/context')
    expect(wrapper.text()).toContain('75% full')
    expect(wrapper.text()).toContain('users table')
    expect(wrapper.text()).not.toContain('other')
  })

  it('shows the guild queue, not a task list, on the Guild conversation', async () => {
    const conversations = useConversationsStore()
    conversations.conversations.push({
      ...conversations.conversations[0],
      id: 9,
      kind: 'guild',
      user_id: null,
      name: 'Guild',
    })
    const wrapper = mount(ConversationContext)
    useUiStore().openConversationTab(9)
    await flushPromises()
    expect(api).toHaveBeenCalledWith('/api/guilds/g1/conversations/9/context')
    expect(wrapper.text()).not.toContain('Tasks ·')
    expect(wrapper.text()).toContain('pending')
    expect(wrapper.text()).not.toContain('Open Guild conversation')
  })

  it('loads context use once the guild arrives after a direct link', async () => {
    const guild = useGuildStore()
    guild.currentGuild = null
    useUiStore().openConversationTab(7)
    const wrapper = mount(ConversationContext)
    await flushPromises()
    expect(api).not.toHaveBeenCalled()
    guild.currentGuild = { id: 'g1', name: 'Guild 1' }
    await flushPromises()
    expect(wrapper.text()).toContain('75% full')
  })

  it('nests subtasks under their parent and hides finished trees', async () => {
    useTasksStore().tasks = [
      { id: 'parent', name: 'Parent task', state: 'working', conversation_ids: [7] },
      { id: 'child', name: 'Child task', state: 'pending', parent_task_id: 'parent' },
      {
        id: 'old',
        name: 'Finished task',
        state: 'done',
        conversation_ids: [7],
        finished_at: '2026-03-01T00:00:00Z',
      },
    ] as Task[]
    const wrapper = mount(ConversationContext)
    useUiStore().openConversationTab(7)
    await flushPromises()
    expect(wrapper.text()).toContain('Tasks · 2')
    expect(wrapper.text()).toContain('Child task')
    expect(wrapper.text()).not.toContain('Finished task')
  })

  it('opens the Foreman history for the open conversation', async () => {
    const wrapper = mount(ConversationContext, { attachTo: document.body })
    useUiStore().openConversationTab(7)
    await flushPromises()
    vi.mocked(api).mockResolvedValueOnce({ messages: [], system: null, total: 0 })
    await wrapper.get('.ctx-action').trigger('click')
    await flushPromises()
    expect(api).toHaveBeenCalledWith('/api/guilds/g1/conversations/7/foreman-history')
    expect(document.body.querySelector('.debug-sidebar')).not.toBeNull()
    wrapper.unmount()
  })

  it('lists files attached in the conversation', async () => {
    messages = [
      { content: 'see [plan.pdf](https://x.test/api/artifacts/a1/public?type=pdf)' },
      {
        content:
          '![shot.png](https://x.test/api/artifacts/a2/public) and an [ordinary link](https://example.com)',
      },
    ]
    const wrapper = mount(ConversationContext)
    useUiStore().openConversationTab(7)
    await flushPromises()
    expect(wrapper.text()).toContain('Files · 2')
    expect(wrapper.findAll('.file-link').map((a) => a.text())).toEqual(['plan.pdf', 'shot.png'])
    expect(api).toHaveBeenCalledWith('/api/guilds/g1/conversations/7/messages?limit=50')
  })

  it('loads only the latest 50 initially and discovers older files on demand', async () => {
    const timestamp = '2026-03-01T00:00:00.123456Z'
    messagePages = [
      {
        messages: [
          {
            id: 'm-2',
            created_at: timestamp,
            content: '[new.pdf](https://x.test/api/artifacts/new/public)',
          },
        ],
        has_previous: true,
      },
      {
        messages: [
          {
            id: 'm-1',
            created_at: timestamp,
            content: '[old.pdf](https://x.test/api/artifacts/old/public)',
          },
        ],
        has_previous: false,
      },
    ]
    const wrapper = mount(ConversationContext)
    useUiStore().openConversationTab(7)
    await flushPromises()
    expect(wrapper.findAll('.file-link').map((a) => a.text())).toEqual(['new.pdf'])
    expect(vi.mocked(api).mock.calls.filter(([url]) => url.includes('/messages'))).toHaveLength(1)
    expect(wrapper.get('.earlier-files').text()).toBe('Load earlier files')
    await wrapper.get('.earlier-files').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.file-link').map((a) => a.text())).toEqual(['old.pdf', 'new.pdf'])
    expect(wrapper.find('.earlier-files').exists()).toBe(false)
    const requests = vi.mocked(api).mock.calls.filter(([url]) => url.includes('/messages'))
    expect(requests).toHaveLength(2)
    expect(requests[0]![0]).toBe('/api/guilds/g1/conversations/7/messages?limit=50')
    expect(Object.fromEntries(new URL(requests[1]![0], 'https://x.test').searchParams)).toEqual({
      before: timestamp,
      before_id: 'm-2',
      limit: '100',
    })
  })

  it('offers earlier files even when the latest page has no attachments', async () => {
    messagePages = [
      {
        messages: [{ id: 'm-2', created_at: '2026-03-01T00:00:00Z', content: 'No files here' }],
        has_previous: true,
      },
      {
        messages: [{ content: '[old.pdf](https://x.test/api/artifacts/old/public)' }],
        has_previous: false,
      },
    ]
    const wrapper = mount(ConversationContext)
    useUiStore().openConversationTab(7)
    await flushPromises()
    expect(wrapper.text()).toContain('Files · 0')
    await wrapper.get('.earlier-files').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.file-link').map((a) => a.text())).toEqual(['old.pdf'])
  })

  it('retains discovered files and retries the same cursor after an older page fails', async () => {
    const history = vi.spyOn(useConversationsStore(), 'fetchConversationMessages')
    history.mockResolvedValueOnce({
      messages: [
        {
          type: 'chat',
          from: 'user',
          id: 'm-2',
          created_at: '2026-03-01T00:00:00Z',
          content: '[new.pdf](https://x.test/api/artifacts/new/public)',
        },
      ],
      has_previous: true,
    })
    history.mockRejectedValueOnce(new Error('Offline'))
    history.mockResolvedValueOnce({ messages: [], has_previous: false })
    const wrapper = mount(ConversationContext)
    useUiStore().openConversationTab(7)
    await flushPromises()
    await wrapper.get('.earlier-files').trigger('click')
    await flushPromises()
    expect(history).toHaveBeenCalledTimes(2)
    expect(wrapper.findAll('.file-link').map((a) => a.text())).toEqual(['new.pdf'])
    expect(wrapper.get('[role="alert"]').text()).toBe('Could not load files. Try again.')
    expect(wrapper.get('.earlier-files').attributes('disabled')).toBeUndefined()
    await wrapper.get('.earlier-files').trigger('click')
    await flushPromises()
    expect(history).toHaveBeenCalledTimes(3)
    expect(history.mock.calls[2]).toEqual(history.mock.calls[1])
    expect(history.mock.calls[2]).toEqual([
      'g1',
      7,
      { before: '2026-03-01T00:00:00Z', beforeId: 'm-2', limit: 100 },
    ])
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.findAll('.file-link').map((a) => a.text())).toEqual(['new.pdf'])
  })

  it('discards a stale initial history page when the conversation changes', async () => {
    let resolve!: (page: { messages: ChatMessage[]; has_previous: boolean }) => void
    const history = vi.spyOn(useConversationsStore(), 'fetchConversationMessages')
    history.mockReturnValueOnce(new Promise((done) => (resolve = done)))
    const wrapper = mount(ConversationContext)
    const ui = useUiStore()
    ui.openConversationTab(7)
    await flushPromises()
    ui.activeTab = 'factory'
    await flushPromises()
    resolve({
      messages: [
        {
          type: 'chat',
          from: 'user',
          id: 'm-1',
          created_at: '2026-03-01T00:00:00Z',
          content: '[stale.pdf](https://x.test/api/artifacts/stale/public)',
        },
      ],
      has_previous: true,
    })
    await flushPromises()
    expect(history).toHaveBeenCalledTimes(1)
    expect(wrapper.findAll('.file-link')).toHaveLength(0)
  })

  it.each(['conversation', 'guild'])(
    'discards stale earlier-file requests after changing %s',
    async (scope) => {
      let resolve!: (page: { messages: ChatMessage[]; has_previous: boolean }) => void
      const history = vi.spyOn(useConversationsStore(), 'fetchConversationMessages')
      history.mockResolvedValueOnce({
        messages: [
          {
            type: 'chat',
            from: 'user',
            id: 'm-2',
            created_at: '2026-03-01T00:00:00Z',
            content: 'No files',
          },
        ],
        has_previous: true,
      })
      history.mockReturnValueOnce(new Promise((done) => (resolve = done)))
      history.mockResolvedValueOnce({ messages: [], has_previous: false })
      const wrapper = mount(ConversationContext)
      const ui = useUiStore()
      ui.openConversationTab(7)
      await flushPromises()
      await wrapper.get('.earlier-files').trigger('click')
      expect(wrapper.get('.earlier-files').attributes('disabled')).toBeDefined()
      await wrapper.get('.earlier-files').trigger('click')
      expect(history).toHaveBeenCalledTimes(2)
      if (scope === 'guild') useGuildStore().currentGuild = { id: 'g2' }
      else {
        useConversationsStore().conversations.push({
          ...useConversationsStore().conversations[0]!,
          id: 8,
        })
        ui.openConversationTab(8)
      }
      await flushPromises()
      expect(history).toHaveBeenLastCalledWith(
        scope === 'guild' ? 'g2' : 'g1',
        scope === 'guild' ? 7 : 8,
        { limit: 50 },
      )
      resolve({
        messages: [
          {
            type: 'chat',
            from: 'user',
            content: '[stale.pdf](https://x.test/api/artifacts/stale/public)',
          },
        ],
        has_previous: true,
      })
      await flushPromises()
      expect(history).toHaveBeenCalledTimes(3)
      expect(wrapper.findAll('.file-link')).toHaveLength(0)
      expect(wrapper.find('.earlier-files').exists()).toBe(false)
      expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    },
  )

  it('links issues with title and state, and PRs including finished tasks', async () => {
    useConversationsStore().conversations[0]!.linked_issues = [
      { repo: 'acme/app', issue_number: 5 },
    ]
    useGitHubStore().issues = [
      { id: 1, number: 5, title: 'Clean up tables', state: 'open', repo: 'acme/app' },
    ] as never
    useTasksStore().tasks = [
      {
        id: 't-1',
        name: 'users table',
        state: 'awaiting-review',
        conversation_ids: [7],
        pr_url: 'https://github.com/acme/app/pull/12',
        issue_repo: 'acme/app',
        issue_number: 9,
        issue_state: 'closed',
      },
    ] as Task[]
    finishedTasks = [
      { id: 't-1', conversation_id: 7, issue_title: 'Index the orders table' },
      {
        id: 't-2',
        name: 'orders table',
        state: 'done',
        conversation_id: 7,
        finished_at: '2026-03-01T00:00:00Z',
        pr_url: 'https://github.com/acme/app/pull/11',
        completion_reason: 'pr_merged',
      },
    ]
    const wrapper = mount(ConversationContext)
    useUiStore().openConversationTab(7)
    await flushPromises()
    expect(api).toHaveBeenCalledWith('/guilds/g1/tasks?conversation_id=7')
    const rows = wrapper.findAll('.link-row').map((row) =>
      row
        .findAll('span, a')
        .map((el) => el.text())
        .join(' '),
    )
    expect(rows).toEqual([
      '○ app#5 Clean up tables',
      '✓ app#9 Index the orders table',
      '⇄ PR #12 open · users table',
      '⇄ PR #11 merged · orders table',
    ])
  })

  it('asks before clearing the Foreman history', async () => {
    const wrapper = mount(ConversationContext, { attachTo: document.body })
    useUiStore().openConversationTab(7)
    await flushPromises()
    await wrapper.get('.ctx-action').trigger('click')
    await flushPromises()
    const confirm = vi.fn(() => false)
    vi.stubGlobal('confirm', confirm)
    document.body.querySelector<HTMLButtonElement>('.debug-sidebar .clear-btn')!.click()
    await flushPromises()
    expect(confirm).toHaveBeenCalled()
    expect(api).not.toHaveBeenCalledWith(
      '/api/guilds/g1/conversations/7/clear-history',
      expect.anything(),
    )
    confirm.mockReturnValue(true)
    document.body.querySelector<HTMLButtonElement>('.debug-sidebar .clear-btn')!.click()
    await flushPromises()
    expect(api).toHaveBeenCalledWith('/api/guilds/g1/conversations/7/clear-history', {
      method: 'POST',
    })
    wrapper.unmount()
    vi.unstubAllGlobals()
  })
})
