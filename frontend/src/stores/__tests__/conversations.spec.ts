import { beforeEach, describe, expect, it, vi } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import {
  useConversationsStore,
  type ConversationHistoryOptions,
  type ConversationListOptions,
} from '../conversations'
import { useUiStore } from '../ui'
import { api } from '../../utils/api'
import type { Conversation } from '../../types'

// Mock the api utility
vi.mock('../../utils/api', () => ({
  api: vi.fn(),
}))

const apiMock = vi.mocked(api)

describe('useConversationsStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  it.each<[ConversationHistoryOptions | undefined, Record<string, string>]>([
    [undefined, {}],
    [{ since: '2026-01-02T01:00:00.123456+01:00' }, { since: '2026-01-02T01:00:00.123456+01:00' }],
    [
      { before: '2026-01-02T00:00:00.123456Z', beforeId: '01JTEST', limit: 100 },
      { before: '2026-01-02T00:00:00.123456Z', before_id: '01JTEST', limit: '100' },
    ],
  ])('requests bounded history preserving exact timestamps %j', async (options, expected) => {
    const store = useConversationsStore()
    const page = { messages: [], has_previous: true }
    apiMock.mockResolvedValueOnce(page)
    expect(await store.fetchConversationMessages('g1', 42, options)).toEqual(page)
    const [path] = apiMock.mock.lastCall!
    const url = new URL(path, 'https://example.com')
    expect(url.pathname).toBe('/api/guilds/g1/conversations/42/messages')
    expect(Object.fromEntries(url.searchParams)).toEqual(expected)
  })

  it.each<[ConversationListOptions | undefined, Record<string, string>]>([
    [undefined, { status: 'active' }],
    [{}, {}],
    [{ status: 'archived' }, { status: 'archived' }],
    [{ status: 'closed' }, { status: 'closed' }],
    [{ q: 'deployment' }, { q: 'deployment' }],
  ])('defaults to active while preserving explicit list options %j', async (options, expected) => {
    const store = useConversationsStore()
    apiMock.mockResolvedValueOnce([])
    await store.fetchConversations('g1', options)
    const [path] = apiMock.mock.lastCall!
    const url = new URL(path, 'https://example.com')
    expect(url.pathname).toBe('/api/guilds/g1/conversations')
    expect(Object.fromEntries(url.searchParams)).toEqual(expected)
  })

  it('retrieves an archived conversation by ID without a status filter', async () => {
    const store = useConversationsStore()
    const archived: Conversation = {
      id: 42,
      name: 'Archived conversation',
      user_id: null,
      discord_thread_id: null,
      status: 'archived',
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    }
    apiMock.mockResolvedValueOnce(archived)
    expect(await store.fetchConversation('g1', 42)).toEqual(archived)
    expect(apiMock).toHaveBeenLastCalledWith('/api/guilds/g1/conversations/42')
    expect(store.conversations).toEqual([archived])
  })

  it('resolves issue conversations using the explicit repo and issue number', async () => {
    const store = useConversationsStore()
    apiMock.mockResolvedValueOnce([])
    expect(await store.ensureIssueConversations('g1', 'acme/widgets', 15)).toEqual([])
    expect(apiMock).toHaveBeenLastCalledWith('/api/guilds/g1/issue-conversations', {
      method: 'POST',
      json: { repo: 'acme/widgets', issue_number: 15 },
    })
  })

  it('sends server filters and pagination without discarding cached tab metadata', async () => {
    const store = useConversationsStore()
    const cached: Conversation = {
      id: 7,
      name: 'Open tab',
      user_id: null,
      discord_thread_id: null,
      status: 'closed',
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    }
    store.conversations = [cached]
    apiMock.mockResolvedValueOnce([{ ...cached, id: 8 }])
    const page = await store.fetchConversations('g1', {
      status: 'active',
      q: 'deploy & test',
      updatedSince: '2026-12-14T00:00:00.000Z',
      limit: 100,
      offset: 100,
    })
    const [path] = apiMock.mock.lastCall!
    const url = new URL(path, 'https://example.com')
    expect(url.pathname).toBe('/api/guilds/g1/conversations')
    expect(Object.fromEntries(url.searchParams)).toEqual({
      status: 'active',
      q: 'deploy & test',
      updated_since: '2026-12-14T00:00:00.000Z',
      limit: '100',
      offset: '100',
    })
    expect(page).toEqual([{ ...cached, id: 8 }])
    expect(store.conversations).toEqual([{ ...cached, id: 8 }, cached])
  })

  describe('guild switching', () => {
    const oldConversation: Conversation = {
      id: 701,
      user_id: null,
      discord_thread_id: null,
      name: 'POOL_REFILL_SOURCE_ACCOUNT',
      status: 'active',
      created_at: '2026-11-16T18:18:05Z',
      updated_at: '2026-11-16T18:18:05Z',
    }
    const newConversation: Conversation = { ...oldConversation, id: 702, name: 'New guild' }

    it('ignores a previous guild list response arriving after the new guild list', async () => {
      const store = useConversationsStore()
      let resolveOld!: (value: Conversation[]) => void
      apiMock.mockReturnValueOnce(
        new Promise<Conversation[]>((resolve) => {
          resolveOld = resolve
        }),
      )
      const oldRequest = store.fetchConversations('dnsid')

      store.clearConversations()
      apiMock.mockResolvedValueOnce([newConversation])
      await store.fetchConversations('n2tlc7')
      resolveOld([oldConversation])
      await oldRequest

      expect(store.conversations).toEqual([newConversation])
    })

    it('keeps an open conversation outside the recent list when the list arrives late', async () => {
      const store = useConversationsStore()
      useUiStore().selectConversation(oldConversation.id)
      let resolveList!: (value: Conversation[]) => void
      apiMock.mockReturnValueOnce(
        new Promise<Conversation[]>((resolve) => {
          resolveList = resolve
        }),
      )
      const listRequest = store.fetchConversations('dnsid')
      apiMock.mockResolvedValueOnce(oldConversation)
      await store.fetchConversation('dnsid', oldConversation.id)
      resolveList([newConversation])
      await listRequest
      expect(store.conversations).toEqual([newConversation, oldConversation])
    })

    it('ignores an aborted page even when the transport still resolves', async () => {
      const store = useConversationsStore()
      const controller = new AbortController()
      let resolvePage!: (value: Conversation[]) => void
      apiMock.mockReturnValueOnce(
        new Promise<Conversation[]>((resolve) => {
          resolvePage = resolve
        }),
      )
      const request = store.fetchConversations('dnsid', { signal: controller.signal })
      controller.abort()
      store.conversations = [{ ...oldConversation, name: 'Live title' }]
      resolvePage([oldConversation])
      expect(await request).toEqual([])
      expect(store.conversations[0]?.name).toBe('Live title')
    })

    it('does not replace newer live metadata with an older page snapshot', async () => {
      const store = useConversationsStore()
      apiMock.mockResolvedValueOnce([oldConversation])
      store.conversations = [
        {
          ...oldConversation,
          name: 'Live title',
          status: 'closed',
          updated_at: '2026-12-21T00:00:00Z',
        },
      ]
      const page = await store.fetchConversations('dnsid', { limit: 100 })
      expect(page[0]).toMatchObject({ name: 'Live title', status: 'closed' })
      expect(store.conversations[0]?.name).toBe('Live title')
    })

    it('does not repopulate the list after clearing without another fetch', async () => {
      const store = useConversationsStore()
      let resolveOld!: (value: Conversation[]) => void
      apiMock.mockReturnValueOnce(
        new Promise<Conversation[]>((resolve) => {
          resolveOld = resolve
        }),
      )
      const oldRequest = store.fetchConversations('dnsid')
      store.clearConversations()
      resolveOld([oldConversation])
      await oldRequest

      expect(store.conversations).toEqual([])
    })

    it.each(['fetchConversation', 'closeConversation', 'renameConversation'] as const)(
      'ignores an old guild %s response after switching guilds',
      async (action) => {
        const store = useConversationsStore()
        let resolveOld!: (value: Conversation) => void
        apiMock.mockReturnValueOnce(
          new Promise<Conversation>((resolve) => {
            resolveOld = resolve
          }),
        )
        const oldRequest = store[action]('dnsid', oldConversation.id, 'New title')

        store.clearConversations()
        apiMock.mockResolvedValueOnce([newConversation])
        await store.fetchConversations('n2tlc7')
        resolveOld(oldConversation)
        await oldRequest

        expect(store.conversations).toEqual([newConversation])
      },
    )
  })

  describe('handleWebSocketMessage', () => {
    it('inserts a new conversation on conversation-created', () => {
      const store = useConversationsStore()
      store.handleWebSocketMessage({
        type: 'conversation-created',
        conversationId: 42,
        userId: 'user-1',
        name: 'Deploy pipeline',
        status: 'active',
        createdAt: '2025-07-01T00:00:00Z',
      })

      expect(store.conversations).toHaveLength(1)
      expect(store.conversations[0]).toMatchObject({
        id: 42,
        name: 'Deploy pipeline',
        status: 'active',
        discord_thread_id: null,
        created_at: '2025-07-01T00:00:00Z',
      })
    })

    it('does not duplicate conversation on repeated conversation-created', () => {
      const store = useConversationsStore()
      const msg = {
        type: 'conversation-created',
        conversationId: 42,
        name: 'Conversation A',
        status: 'active',
        createdAt: '2025-07-01T00:00:00Z',
      } as const

      store.handleWebSocketMessage(msg)
      store.handleWebSocketMessage(msg)

      expect(store.conversations).toHaveLength(1)
    })

    it('updates conversation status on conversation-updated', () => {
      const store = useConversationsStore()
      store.conversations.push({
        id: 42,
        user_id: null,
        discord_thread_id: null,
        name: 'Conversation A',
        status: 'active',
        created_at: '2025-07-01T00:00:00Z',
        updated_at: '2025-07-01T00:00:00Z',
      })

      store.handleWebSocketMessage({
        type: 'conversation-updated',
        conversationId: 42,
        status: 'archived',
      })

      expect(store.conversations[0].status).toBe('archived')
    })

    it('updates discord_thread_id on conversation-updated', () => {
      const store = useConversationsStore()
      store.conversations.push({
        id: 42,
        user_id: null,
        discord_thread_id: null,
        name: 'Conversation A',
        status: 'active',
        created_at: '2025-07-01T00:00:00Z',
        updated_at: '2025-07-01T00:00:00Z',
      })

      store.handleWebSocketMessage({
        type: 'conversation-updated',
        conversationId: 42,
        discordThreadId: '123456789',
      })

      expect(store.conversations[0].discord_thread_id).toBe('123456789')
    })

    it('ignores conversation-updated for unknown conversation', () => {
      const store = useConversationsStore()
      store.handleWebSocketMessage({
        type: 'conversation-updated',
        conversationId: 99,
        status: 'closed',
      })

      expect(store.conversations).toHaveLength(0)
    })

    it('ignores unrelated message types', () => {
      const store = useConversationsStore()
      store.handleWebSocketMessage({ type: 'task-created', taskId: 't-1', state: 'pending' })
      expect(store.conversations).toHaveLength(0)
    })
  })

  describe('statusLabel / statusColor', () => {
    it('returns label for known statuses', () => {
      const store = useConversationsStore()
      expect(store.statusLabel('active')).toBe('active')
      expect(store.statusLabel('archived')).toBe('archived')
      expect(store.statusLabel('closed')).toBe('closed')
    })

    it('returns color for known statuses', () => {
      const store = useConversationsStore()
      expect(store.statusColor('active')).toBe('green')
      expect(store.statusColor('archived')).toBe('amber')
      expect(store.statusColor('closed')).toBe('dim')
    })

    it('returns input for unknown status', () => {
      const store = useConversationsStore()
      expect(store.statusLabel('unknown')).toBe('unknown')
      expect(store.statusColor('unknown')).toBe('dim')
    })
  })

  describe('postConversationMessage', () => {
    it('posts to the messages endpoint and returns a ChatMessage-shaped result', async () => {
      apiMock.mockResolvedValueOnce({
        id: '00000000000000000000000005',
        conversationId: 42,
        content: 'hello there',
        createdAt: '2026-01-01T00:00:00Z',
        authorName: 'Octocat',
        authorAvatar: 'https://avatars.githubusercontent.com/u/1?v=4',
      })
      const store = useConversationsStore()

      const result = await store.postConversationMessage('g1', 42, 'hello there')

      expect(apiMock).toHaveBeenCalledWith('/api/guilds/g1/conversations/42/messages', {
        method: 'POST',
        json: { content: 'hello there' },
      })
      expect(result).toMatchObject({
        id: '00000000000000000000000005',
        from: 'user',
        to: 'foreman',
        content: 'hello there',
        createdAt: '2026-01-01T00:00:00Z',
        conversationId: 42,
        authorName: 'Octocat',
        authorAvatar: 'https://avatars.githubusercontent.com/u/1?v=4',
      })
    })

    it('propagates errors from the api call', async () => {
      apiMock.mockRejectedValueOnce(new Error('boom'))
      const store = useConversationsStore()

      await expect(store.postConversationMessage('g1', 42, 'hi')).rejects.toThrow('boom')
    })
  })

  describe('clearConversations', () => {
    it('clears the conversations array', () => {
      const store = useConversationsStore()
      store.conversations.push({
        id: 42,
        user_id: null,
        discord_thread_id: null,
        name: 'Conversation A',
        status: 'active',
        created_at: '2025-07-01T00:00:00Z',
        updated_at: '2025-07-01T00:00:00Z',
      })

      store.clearConversations()
      expect(store.conversations).toHaveLength(0)
    })
  })
})
