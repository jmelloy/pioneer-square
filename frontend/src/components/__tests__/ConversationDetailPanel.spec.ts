import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ConversationDetailPanel from '../ConversationDetailPanel.vue'
import { useGuildStore } from '../../stores/guild'
import { useConversationsStore } from '../../stores/conversations'
import { useUiStore } from '../../stores/ui'
import { api, ApiError } from '../../utils/api'

vi.mock('../../utils/api', async () => {
  const actual = await vi.importActual<typeof import('../../utils/api')>('../../utils/api')
  return { ...actual, api: vi.fn() }
})

enableAutoUnmount(afterEach)

const apiMock = vi.mocked(api)

function resetApiMock() {
  apiMock.mockReset()
  apiMock.mockImplementation(async (path) => {
    await Promise.resolve()
    return useConversationsStore().conversations.find(
      (conversation) => path === `/api/guilds/g1/conversations/${conversation.id}`,
    )
  })
}

const CONVERSATION = {
  id: 42,
  user_id: 'u-1',
  discord_thread_id: null,
  name: 'Deploy pipeline',
  status: 'active' as const,
  linked_issues: [],
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
}

function subagentWidget(label: string, state = 'running') {
  return {
    toolType: 'pi_json',
    event: {
      type: 'extension_ui_request',
      method: 'setWidget',
      widgetKey: 'subagent-async',
      widgetLines: [
        `PI_SUBAGENT_ASYNC_JSON:${JSON.stringify({
          kind: 'pi-subagents.async-status-snapshot',
          version: 1,
          generatedAt: 123,
          caps: {
            maxRuns: 20,
            maxChildrenPerNode: 8,
            maxDepth: 3,
            maxStringLength: 160,
            maxSerializedBytes: 32768,
          },
          omitted: { runs: 0, children: 0, byteLimitExceeded: false },
          runs: [
            {
              id: 'run-a',
              kind: 'subagent',
              label,
              state,
              children: [
                {
                  id: 'child-a',
                  kind: 'step',
                  label: 'Tests',
                  state,
                  agent: 'reviewer',
                  progressText: 'Reviewing test results',
                  activity: { state: 'needs_attention', currentTool: 'contact_supervisor' },
                },
              ],
            },
          ],
        })}`,
      ],
    },
  }
}

function mountPanel() {
  const guildStore = useGuildStore()
  guildStore.currentGuild = { id: 'g1', name: 'Guild 1' }
  const conversationsStore = useConversationsStore()
  conversationsStore.conversations = [{ ...CONVERSATION }]

  apiMock.mockResolvedValueOnce({ messages: [], has_previous: false }) // fetchConversationMessages on mount

  const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
  return { wrapper, guildStore, conversationsStore }
}

describe('ConversationDetailPanel reply', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    resetApiMock()
  })
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it.each([{ linked_issues: undefined }, { linked_issues: [] }])(
    'refreshes cached issue bindings $linked_issues on opening',
    async ({ linked_issues }) => {
      const guild = useGuildStore()
      guild.currentGuild = { id: 'g1', name: 'Guild 1' }
      useConversationsStore().conversations = [{ ...CONVERSATION, linked_issues }]
      apiMock.mockResolvedValueOnce({ messages: [], has_previous: false })
      apiMock.mockResolvedValueOnce({
        ...CONVERSATION,
        linked_issues: [{ repo: 'test/repo', issue_number: 188 }],
      })
      const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
      await flushPromises()
      expect(apiMock).toHaveBeenCalledWith('/api/guilds/g1/conversations/42')
      expect(useConversationsStore().conversations[0]?.linked_issues).toEqual([
        { repo: 'test/repo', issue_number: 188 },
      ])
      wrapper.unmount()
    },
  )

  it.each([true, false])(
    'loads an uncached open conversation when guild readiness is %s on mount',
    async (readyOnMount) => {
      const guild = useGuildStore()
      if (readyOnMount) guild.currentGuild = { id: 'g1', name: 'Guild 1' }
      apiMock.mockImplementation(async (path) =>
        path === '/api/guilds/g1/conversations/42'
          ? { ...CONVERSATION }
          : { messages: [], has_previous: false },
      )
      const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
      await flushPromises()
      if (!readyOnMount) {
        expect(apiMock).not.toHaveBeenCalled()
        guild.currentGuild = { id: 'g1', name: 'Guild 1' }
        await flushPromises()
      }
      expect(apiMock).toHaveBeenCalledWith('/api/guilds/g1/conversations/42')
      expect(apiMock).toHaveBeenCalledWith('/api/guilds/g1/conversations/42/messages')
      expect(apiMock).not.toHaveBeenCalledWith('/api/guilds/g1/conversations')
      expect(wrapper.get('.title-text').text()).toBe(CONVERSATION.name)
      expect(useConversationsStore().conversations).toEqual([CONVERSATION])
      wrapper.unmount()
    },
  )

  it('does not show the discord thread in the conversation view', async () => {
    const { wrapper, conversationsStore } = mountPanel()
    conversationsStore.conversations = [{ ...CONVERSATION, discord_thread_id: '123456789' }]
    await flushPromises()
    expect(wrapper.text().toLowerCase()).not.toContain('discord thread')
    expect(wrapper.text()).not.toContain('123456789')
  })

  it('shows the full title without an expand button and updates it when switching conversations', async () => {
    const { wrapper, conversationsStore } = mountPanel()
    const name = 'A long conversation title that needs more than one line to display in full'
    conversationsStore.conversations = [
      { ...CONVERSATION, name },
      { ...CONVERSATION, id: 43 },
    ]
    await flushPromises()

    const title = wrapper.get('.title-text')
    expect(title.text()).toBe(name)
    expect(title.element.tagName).toBe('SPAN')
    expect(title.attributes('aria-expanded')).toBeUndefined()

    apiMock.mockResolvedValueOnce({ messages: [], has_previous: false })
    await wrapper.setProps({ id: 43 })
    await flushPromises()
    expect(wrapper.get('.title-text').text()).toBe(CONVERSATION.name)
    wrapper.unmount()
  })

  it('edits a title and updates the shared conversation on save', async () => {
    const { wrapper, conversationsStore } = mountPanel()
    await flushPromises()
    await wrapper.get('[aria-label="Edit conversation title"]').trigger('click')
    const input = wrapper.get<HTMLInputElement>('[aria-label="Conversation title"]')
    expect(input.element.value).toBe(CONVERSATION.name)
    expect(input.attributes('maxlength')).toBe('48')
    await input.setValue('  Release   planning  ')
    apiMock.mockResolvedValueOnce({ ...CONVERSATION, name: 'Release planning' })
    await wrapper.get('.title-editor').trigger('submit')
    await flushPromises()

    expect(apiMock).toHaveBeenLastCalledWith('/api/guilds/g1/conversations/42', {
      method: 'PATCH',
      json: { name: 'Release planning' },
    })
    expect(wrapper.get('.title-text').text()).toBe('Release planning')
    expect(conversationsStore.conversations[0]?.name).toBe('Release planning')
    wrapper.unmount()
  })

  it.each(['', '   ', 'x'.repeat(49)])('rejects an invalid title %j', async (name) => {
    const { wrapper } = mountPanel()
    await flushPromises()
    await wrapper.get('[aria-label="Edit conversation title"]').trigger('click')
    await wrapper.get('[aria-label="Conversation title"]').setValue(name)
    const calls = apiMock.mock.calls.length
    await wrapper.get('.title-editor').trigger('submit')
    expect(apiMock.mock.calls).toHaveLength(calls)
    expect(wrapper.get('.title-editor [type="submit"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('#conversation-title-error').text()).toContain('1–48')
    wrapper.unmount()
  })

  it('accepts a 48-character title and blocks duplicate submissions', async () => {
    const { wrapper } = mountPanel()
    await flushPromises()
    await wrapper.get('[aria-label="Edit conversation title"]').trigger('click')
    await wrapper.get('[aria-label="Conversation title"]').setValue('x'.repeat(48))
    let resolveRename!: (value: unknown) => void
    apiMock.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveRename = resolve
      }),
    )
    const calls = apiMock.mock.calls.length
    await wrapper.get('.title-editor').trigger('submit')
    await wrapper.get('.title-editor').trigger('submit')
    expect(apiMock.mock.calls).toHaveLength(calls + 1)
    expect(wrapper.get('.title-editor input').attributes('disabled')).toBeDefined()
    resolveRename({ ...CONVERSATION, name: 'x'.repeat(48) })
    await flushPromises()
    expect(wrapper.get('.title-text').text()).toBe('x'.repeat(48))
    wrapper.unmount()
  })

  it('keeps the draft and shows an error when renaming fails', async () => {
    const { wrapper, conversationsStore } = mountPanel()
    await flushPromises()
    await wrapper.get('[aria-label="Edit conversation title"]').trigger('click')
    await wrapper.get('[aria-label="Conversation title"]').setValue('New title')
    apiMock.mockRejectedValueOnce(new Error('Network error'))
    await wrapper.get('.title-editor').trigger('submit')
    await flushPromises()
    expect(wrapper.get('#conversation-title-error').text()).toBe('Failed to rename conversation')
    expect(wrapper.get<HTMLInputElement>('.title-editor input').element.value).toBe('New title')
    expect(conversationsStore.conversations[0]?.name).toBe(CONVERSATION.name)
    await wrapper.get('.title-editor [type="button"]').trigger('click')
    expect(wrapper.find('.title-editor').exists()).toBe(false)
    expect(wrapper.get('.title-text').text()).toBe(CONVERSATION.name)
    wrapper.unmount()
  })

  it('cancels title editing with Escape and when switching conversations', async () => {
    const { wrapper, conversationsStore } = mountPanel()
    await flushPromises()
    await wrapper.get('[aria-label="Edit conversation title"]').trigger('click')
    await wrapper.get('.title-editor input').trigger('keydown', { key: 'Escape' })
    expect(wrapper.find('.title-editor').exists()).toBe(false)
    await wrapper.get('[aria-label="Edit conversation title"]').trigger('click')
    conversationsStore.conversations.push({ ...CONVERSATION, id: 43 })
    apiMock.mockResolvedValueOnce({ messages: [], has_previous: false })
    await wrapper.setProps({ id: 43 })
    expect(wrapper.find('.title-editor').exists()).toBe(false)
    wrapper.unmount()
  })

  it('disables send while input is empty', async () => {
    const { wrapper } = mountPanel()
    await flushPromises()
    const button = wrapper.find('.send-btn')
    expect((button.element as HTMLButtonElement).disabled).toBe(true)
  })

  it('posts the reply and appends it to the thread on success', async () => {
    const { wrapper } = mountPanel()
    await flushPromises()

    apiMock.mockResolvedValueOnce({
      id: 7,
      conversationId: 42,
      content: 'sounds good',
      createdAt: '2026-01-02T00:00:00Z',
    })

    await wrapper.find('.reply-input').setValue('sounds good')
    await wrapper.find('.send-btn').trigger('click')
    await flushPromises()

    expect(apiMock).toHaveBeenLastCalledWith(
      '/api/guilds/g1/conversations/42/messages',
      expect.objectContaining({ method: 'POST', json: { content: 'sounds good' } }),
    )
    expect(wrapper.text()).toContain('sounds good')
    expect((wrapper.find('.reply-input').element as HTMLTextAreaElement).value).toBe('')
  })

  it('shows a posted reply only once when reconnect refresh returns the same message ID', async () => {
    const { wrapper, guildStore } = mountPanel()
    await flushPromises()
    const reply = {
      id: '00000000000000000000000001',
      conversationId: 42,
      content: 'sounds good',
      createdAt: '2026-01-02T00:00:00.123456Z',
    }
    apiMock.mockResolvedValueOnce(reply)
    await wrapper.get('.reply-input').setValue(reply.content)
    await wrapper.get('.send-btn').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.chat-message')).toHaveLength(1)

    apiMock.mockResolvedValueOnce({
      messages: [
        {
          id: reply.id,
          from_agent: 'user',
          content: reply.content,
          created_at: '2026-01-02T00:00:00.123456+00:00',
        },
      ],
      has_previous: false,
    })
    guildStore.isConnected = true
    await flushPromises()

    expect(apiMock).toHaveBeenLastCalledWith('/api/guilds/g1/conversations/42/messages')
    expect(wrapper.findAll('.chat-message').map((cell) => cell.get('.msg-content').text())).toEqual(
      [reply.content],
    )
  })

  it('drains a multi-page reconnect gap after posting into initially empty history without a since cursor', async () => {
    const { wrapper, guildStore } = mountPanel()
    await flushPromises()
    expect(wrapper.findAll('.chat-message')).toHaveLength(0)
    expect(guildStore.isConnected).toBe(false)
    const messages = Array.from({ length: 152 }, (_, index) => ({
      id: String(index + 1).padStart(26, '0'),
      from_agent: 'user',
      content: `M${index + 1}`,
      created_at: `2026-01-02T00:00:00.${String(123456 + index)}+00:00`,
    }))
    apiMock.mockResolvedValueOnce({
      id: messages[0]!.id,
      conversationId: 42,
      content: messages[0]!.content,
      createdAt: messages[0]!.created_at,
    })
    await wrapper.get('.reply-input').setValue(messages[0]!.content)
    await wrapper.get('.send-btn').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.chat-message')).toHaveLength(1)

    apiMock.mockResolvedValueOnce({ messages: messages.slice(102), has_previous: true })
    apiMock.mockResolvedValueOnce({ messages: messages.slice(2, 102), has_previous: true })
    apiMock.mockResolvedValueOnce({ messages: messages.slice(0, 2), has_previous: false })
    guildStore.isConnected = true
    await flushPromises()

    expect(
      apiMock.mock.calls.filter(
        ([path, options]) => path.includes('/messages') && options?.method !== 'POST',
      ),
    ).toEqual([
      ['/api/guilds/g1/conversations/42/messages'],
      ['/api/guilds/g1/conversations/42/messages'],
      [
        `/api/guilds/g1/conversations/42/messages?${new URLSearchParams({
          before: messages[102]!.created_at,
          before_id: messages[102]!.id,
          limit: '100',
        })}`,
      ],
      [
        `/api/guilds/g1/conversations/42/messages?${new URLSearchParams({
          before: messages[2]!.created_at,
          before_id: messages[2]!.id,
          limit: '100',
        })}`,
      ],
    ])
    expect(wrapper.findAll('.chat-message').map((cell) => cell.get('.msg-content').text())).toEqual(
      messages.map((message) => message.content),
    )
    expect(wrapper.find('.body > button').exists()).toBe(false)
  })

  it.each(['live', 'history'])('preserves human attribution across %s cells', async (delivery) => {
    useGuildStore().currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    const messages = [
      {
        from: 'user',
        source: 'web',
        content: 'Web reply',
        authorName: 'Alice',
        authorAvatar: 'https://example.com/alice.png',
      },
      {
        from: 'user',
        source: 'discord',
        content: 'Discord reply',
        authorName: 'Bob',
        authorAvatar: 'https://example.com/bob.png',
      },
      { from: 'user', source: 'api', content: 'API reply', authorName: 'Carol' },
      { from: 'user', content: 'Unknown author' },
      { from: 'system', content: 'System event' },
    ].map((message) => ({ type: 'chat' as const, conversationId: 42, ...message }))
    apiMock.mockResolvedValueOnce({
      messages:
        delivery === 'history'
          ? messages.map(({ from, ...message }) => ({ ...message, from_agent: from }))
          : [],
      has_previous: false,
    })
    apiMock.mockResolvedValueOnce({ ...CONVERSATION })
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    if (delivery === 'live') {
      for (const message of messages) useGuildStore().handleWebSocketMessage(message)
      await flushPromises()
    }
    const cells = wrapper.findAll('.chat-message')
    expect(cells.map((cell) => cell.get('.msg-from').text())).toEqual([
      'Alice',
      'Bob',
      'Carol',
      'USER',
      'SYS',
    ])
    expect(cells[0]!.get('img.msg-avatar').attributes('src')).toBe(messages[0]!.authorAvatar)
    expect(cells[1]!.get('img.msg-avatar').attributes('src')).toBe(messages[1]!.authorAvatar)
    expect(cells[1]!.get('.msg-source').text()).toBe('via Discord')
    expect(cells[2]!.get('.msg-avatar--placeholder').text()).toBe('C')
    expect(cells[3]!.get('.msg-avatar--placeholder').text()).toBe('?')
    expect(cells[4]!.find('.msg-avatar').exists()).toBe(false)
    wrapper.unmount()
  })

  it('uses backend author fields for Foreman and worker history', async () => {
    useGuildStore().currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    apiMock.mockResolvedValueOnce({
      messages: [
        {
          from_agent: 'foreman',
          content: 'Checking now',
          authorName: 'Backend Foreman',
          authorAvatar: 'https://pioneer.example/assets/foreman.jpg',
        },
        {
          from_agent: 'a-worker',
          source: 'worker',
          content: 'Working now',
          authorName: 'Backend worker',
          authorAvatar: null,
        },
      ],
      has_previous: false,
    })
    apiMock.mockResolvedValueOnce({ ...CONVERSATION })
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    expect(wrapper.findAll('.msg-from').map((label) => label.text())).toEqual([
      'Backend Foreman',
      'Backend worker',
    ])
    expect(wrapper.get('img.foreman-avatar').attributes('src')).toBe(
      'https://pioneer.example/assets/foreman.jpg',
    )
    wrapper.unmount()
  })

  it('keeps tool-cell sender and task attribution separate', async () => {
    const { wrapper, guildStore } = mountPanel()
    await flushPromises()
    guildStore.messages.push(
      {
        type: 'chat',
        from: 'foreman',
        role: 'tool_use',
        toolName: 'first',
        toolId: 'tu-1',
        content: '',
        conversationId: 42,
        taskId: 't-1',
      },
      {
        type: 'chat',
        from: 'a-2',
        role: 'tool_use',
        toolName: 'second',
        toolId: 'tu-2',
        content: '',
        conversationId: 42,
        taskId: 't-2',
      },
    )
    await flushPromises()
    const cells = wrapper.findAll('.chat-message')
    expect(cells).toHaveLength(2)
    expect(cells.map((cell) => cell.get('.msg-from').text())).toEqual(['FOREMAN', 'A-2'])
    expect(cells.map((cell) => cell.get('.msg-task-badge').text())).toEqual(['⛬ t-1', '⛬ t-2'])
    expect(cells[0]!.find('.foreman-avatar').exists()).toBe(true)
    expect(cells[1]!.classes()).not.toContain('from-foreman')
    expect(cells[1]!.find('.foreman-avatar').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows the Foreman portrait for a live conversation reply', async () => {
    const { wrapper, guildStore } = mountPanel()
    await flushPromises()
    guildStore.messages.push({
      type: 'chat',
      from: 'foreman',
      conversationId: 42,
      content: 'Ready',
    })
    await flushPromises()
    expect(wrapper.get('.from-foreman img.msg-avatar').attributes('src')).toContain('foreman.jpg')
    expect(wrapper.get('.msg-from--foreman').text()).toBe('FOREMAN')
    wrapper.unmount()
  })

  it.each(['before', 'after'])(
    'keeps the GitHub avatar when the broadcast arrives %s the reply response',
    async (order) => {
      const { wrapper, guildStore } = mountPanel()
      await flushPromises()
      const message = {
        type: 'chat' as const,
        from: 'user',
        to: 'foreman',
        content: 'sounds good',
        createdAt: '2026-01-02T00:00:00Z',
        conversationId: 42,
        userId: 'u-1',
        authorName: 'Octocat',
        authorAvatar: 'https://avatars.githubusercontent.com/u/1?v=4',
      }
      let resolveReply!: (value: unknown) => void
      apiMock.mockReturnValueOnce(
        new Promise((resolve) => {
          resolveReply = resolve
        }),
      )
      await wrapper.find('.reply-input').setValue(message.content)
      await wrapper.find('.send-btn').trigger('click')

      if (order === 'before') {
        guildStore.messages.push(message)
        await flushPromises()
        expect(wrapper.get('img.msg-avatar').attributes('src')).toBe(message.authorAvatar)
      }
      resolveReply({ id: 7, ...message })
      await flushPromises()
      expect(wrapper.get('img.msg-avatar').attributes('src')).toBe(message.authorAvatar)

      if (order === 'after') {
        guildStore.messages.push(message)
        await flushPromises()
      }
      expect(wrapper.findAll('img.msg-avatar')).toHaveLength(1)
      expect(wrapper.get('img.msg-avatar').attributes('src')).toBe(message.authorAvatar)
      expect(wrapper.find('.msg-avatar--placeholder').exists()).toBe(false)
      wrapper.unmount()
    },
  )

  it.each(['live', 'history'])(
    'shows the GitHub comment author and avatar from %s messages',
    async (source) => {
      const message = {
        type: 'chat' as const,
        from: 'github',
        source: 'github',
        content: 'Review comment',
        conversationId: 42,
        authorName: 'reviewer[bot]',
        authorAvatar: 'https://avatars.githubusercontent.com/in/42?v=4',
      }
      useGuildStore().currentGuild = { id: 'g1', name: 'Guild 1' }
      useConversationsStore().conversations = [{ ...CONVERSATION }]
      apiMock.mockResolvedValueOnce({
        messages: source === 'history' ? [message] : [],
        has_previous: false,
      })
      apiMock.mockResolvedValueOnce({ ...CONVERSATION })
      const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
      await flushPromises()
      if (source === 'live') useGuildStore().messages.push(message)
      await flushPromises()
      expect(wrapper.get('.msg-from').text()).toBe('reviewer[bot]')
      expect(wrapper.get('img.msg-avatar').attributes('src')).toBe(message.authorAvatar)
      wrapper.unmount()
    },
  )

  it.each(['live', 'history'])(
    'groups CI updates from %s into an expandable report',
    async (source) => {
      const check = {
        type: 'chat',
        from: 'github',
        source: 'github',
        content: '**pytest: success**',
        conversationId: 42,
        createdAt: '2026-12-03T21:00:00Z',
        authorName: 'GitHub Actions',
        authorAvatar: 'https://avatars.githubusercontent.com/in/15368?v=4',
        detail: {
          githubEventType: 'check_run',
          githubRepo: 'org/repo',
          githubPrNumber: 41,
          githubHeadSha: 'commit-one',
          githubCheckName: 'pytest',
          githubConclusion: 'success',
        },
      }
      const failed = {
        ...check,
        authorName: 'Security bot',
        authorAvatar: 'https://avatars.githubusercontent.com/in/42?v=4',
        content: '**lint: failure**',
        createdAt: '2026-12-03T21:01:00Z',
        detail: { ...check.detail, githubCheckName: 'lint', githubConclusion: 'failure' },
      }
      useGuildStore().currentGuild = { id: 'g1', name: 'Guild 1' }
      useConversationsStore().conversations = [{ ...CONVERSATION }]
      apiMock.mockResolvedValueOnce({
        messages: source === 'history' ? [check, failed] : [],
        has_previous: false,
      })
      apiMock.mockResolvedValueOnce({ ...CONVERSATION })
      const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
      await flushPromises()
      if (source === 'live') useGuildStore().messages.push(check, failed)
      await flushPromises()
      expect(wrapper.findAll('.chat-message')).toHaveLength(1)
      expect(wrapper.get('.msg-header img.msg-avatar').attributes('src')).toBe(failed.authorAvatar)
      const group = wrapper.get<HTMLDetailsElement>('.github-check-group')
      expect(group.get('summary').text()).toBe('2 CI updates · 1 success · 1 failure')
      expect(group.element.open).toBe(false)
      await group.get('summary').trigger('click')
      expect(group.element.open).toBe(true)
      expect(group.findAll('.github-check-result')).toHaveLength(2)
      expect(group.get('img.msg-avatar').attributes('src')).toBe(check.authorAvatar)
      expect(group.text()).toContain('Security bot · lint: failure')

      useGuildStore().messages.push({
        ...check,
        content: '**security: success**',
        createdAt: '2026-12-03T21:02:00Z',
      })
      await flushPromises()
      expect(wrapper.findAll('.chat-message')).toHaveLength(1)
      expect(wrapper.get('.msg-header img.msg-avatar').attributes('src')).toBe(check.authorAvatar)
      expect(group.element.open).toBe(true)
      expect(group.get('summary').text()).toBe('3 CI updates · 2 success · 1 failure')
      wrapper.unmount()
    },
  )

  it('shows an error message when posting fails', async () => {
    const { wrapper } = mountPanel()
    await flushPromises()

    apiMock.mockRejectedValueOnce(new ApiError('Too many messages — please slow down', 429))

    await wrapper.find('.reply-input').setValue('spam')
    await wrapper.find('.send-btn').trigger('click')
    await flushPromises()

    expect(wrapper.find('.reply-error').text()).toBe('Too many messages — please slow down')
  })

  it('does not show the reply input for closed conversations', async () => {
    const guildStore = useGuildStore()
    guildStore.currentGuild = { id: 'g1', name: 'Guild 1' }
    const conversationsStore = useConversationsStore()
    conversationsStore.conversations = [{ ...CONVERSATION, status: 'closed' }]
    apiMock.mockResolvedValueOnce({ messages: [], has_previous: false })

    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()

    expect(wrapper.find('.reply-row').exists()).toBe(false)
  })

  it('offers no Close button on the shared Guild conversation', async () => {
    useGuildStore().currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION, kind: 'guild', user_id: null }]
    apiMock.mockResolvedValueOnce({ messages: [], has_previous: false })
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    expect(wrapper.find('.close-btn').exists()).toBe(false)
    expect(wrapper.find('.reply-row').exists()).toBe(true)
  })
})

describe('ConversationDetailPanel worker activity', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    resetApiMock()
  })

  it('insets task output alongside PR checks and replies without crossing conversations', async () => {
    const { wrapper, guildStore } = mountPanel()
    await flushPromises()
    const ui = useUiStore()
    const openTask = vi.spyOn(ui, 'openTaskTab')
    for (const message of [
      { from: 'a-1', source: 'worker', taskId: 't1', content: '▶ Running <tests>\nnext line' },
      {
        from: 'github',
        source: 'github',
        taskId: 't2',
        content: '**pytest: success**\n\n42 passed',
      },
      { from: 'user', source: 'web', content: 'Please focus on lint next' },
    ]) {
      guildStore.handleWebSocketMessage({
        type: 'chat',
        conversationId: 42,
        createdAt: '2026-01-02T00:00:00Z',
        ...message,
      })
    }
    guildStore.handleWebSocketMessage({
      type: 'chat',
      from: 'a-2',
      conversationId: 99,
      content: 'Unrelated work',
    })
    await flushPromises()
    expect(wrapper.findAll('.chat-message')).toHaveLength(3)
    expect(wrapper.find('.from-worker .log-text').text()).toBe('▶ Running <tests>\nnext line')
    expect(wrapper.find('.from-github').exists()).toBe(true)
    expect(wrapper.find('.msg-content--markdown strong').text()).toBe('pytest: success')
    expect(wrapper.text()).not.toContain('Unrelated work')
    await wrapper.findAll('.msg-task-badge')[1].trigger('click')
    expect(openTask).toHaveBeenCalledWith('t2')
  })

  it('keeps one inset per task across interleaved replies and preserves conversation scrolling', async () => {
    const { wrapper, guildStore } = mountPanel()
    await flushPromises()
    const send = (content: string, taskId?: string) =>
      guildStore.handleWebSocketMessage({
        type: 'chat',
        from: taskId ? 'a-1' : 'user',
        source: taskId ? 'worker' : 'web',
        taskId,
        conversationId: 42,
        createdAt: '2026-01-02T00:00:00Z',
        content,
      })
    send('Task one starts', 't1')
    send('Human reply')
    send('Task two starts', 't2')
    await flushPromises()
    const firstInset = wrapper.get('[aria-label="Task t1 log"]')
    const firstElement = firstInset.element
    const outer = wrapper.get('.chat-messages').element as HTMLElement
    Object.defineProperties(outer, {
      scrollHeight: { configurable: true, value: 1000 },
      clientHeight: { configurable: true, value: 200 },
    })
    outer.scrollTop = 100
    send('Task one continues', 't1')
    send('Task two continues', 't2')
    await flushPromises()
    expect(wrapper.findAll('.task-log-inset')).toHaveLength(2)
    expect(wrapper.get('[aria-label="Task t1 log"]').element).toBe(firstElement)
    expect(firstInset.text()).toContain('Task one starts')
    expect(firstInset.text()).toContain('Task one continues')
    expect(firstInset.text()).not.toContain('Human reply')
    expect(firstInset.text()).not.toContain('Task two')
    expect(wrapper.findAll('.chat-messages > .chat-message')).toHaveLength(0)
    expect(wrapper.get('.timeline-message .msg-content').text()).toBe('Human reply')
    expect(outer.scrollTop).toBe(100)
    outer.scrollTop = 800
    send('Another human reply')
    await flushPromises()
    expect(outer.scrollTop).toBe(1000)
    await firstInset.get('.msg-task-badge').trigger('click')
    expect(useUiStore().selectedTaskId).toBe('t1')
    wrapper.unmount()
  })

  it('keeps continuation headers and spacing for adjacent taskless worker output', async () => {
    const { wrapper, guildStore } = mountPanel()
    await flushPromises()
    for (const [from, source, content] of [
      ['a-1', 'worker', 'First legacy line'],
      ['a-1', 'worker', 'Second legacy line'],
      ['user', 'web', 'Human interruption'],
      ['a-1', 'worker', 'Worker resumes'],
      ['a-2', 'worker', 'Different worker'],
    ]) {
      guildStore.handleWebSocketMessage({
        type: 'chat',
        from,
        source,
        content,
        conversationId: 42,
        createdAt: '2026-01-02T00:00:00Z',
      })
    }
    await flushPromises()
    expect(wrapper.findAll('.task-log-inset')).toHaveLength(0)
    expect(wrapper.findAll('.from-worker .msg-header')).toHaveLength(3)
    expect(wrapper.findAll('.worker-continuation')).toHaveLength(1)
    expect(wrapper.get('.worker-continuation .log-text').text()).toBe('Second legacy line')
    wrapper.unmount()
  })

  it('renders worker tool details and links like the task pane without repeated headers', async () => {
    const { wrapper, guildStore } = mountPanel()
    await flushPromises()
    for (const message of [
      {
        content: '▶ bash: run tests',
        detail: { toolType: 'tool_use' as const, name: 'bash', input: { command: 'npm test' } },
      },
      { content: 'PR: https://github.com/org/repo/pull/1', level: 'worker' as const },
    ]) {
      guildStore.handleWebSocketMessage({
        type: 'chat',
        from: 'a-1',
        source: 'worker',
        taskId: 't1',
        conversationId: 42,
        createdAt: '2026-01-02T00:00:00Z',
        ...message,
      })
    }
    await flushPromises()
    expect(wrapper.findAll('.from-worker .msg-header')).toHaveLength(1)
    expect(wrapper.get('.from-worker .msg-from').text()).toBe('WORKER · a-1')
    expect(wrapper.find('.from-worker .msg-avatar').exists()).toBe(false)
    expect(wrapper.findAll('.worker-continuation')).toHaveLength(1)
    await wrapper.find('.log-line--expandable').trigger('click')
    expect(wrapper.find('.log-detail-body').text()).toBe('npm test')
    expect(wrapper.find('a.terminal-link').attributes('href')).toBe(
      'https://github.com/org/repo/pull/1',
    )
    await wrapper.find('.log-line--expandable').trigger('click')
    expect(wrapper.find('.log-detail').exists()).toBe(false)
    guildStore.handleWebSocketMessage({
      type: 'chat',
      from: 'a-1',
      source: 'worker',
      taskId: 't2',
      conversationId: 42,
      content: 'Other task',
    })
    await flushPromises()
    expect(wrapper.findAll('.from-worker .msg-header')).toHaveLength(2)
    guildStore.handleWebSocketMessage({
      type: 'chat',
      from: 'a-2',
      source: 'worker',
      taskId: 't2',
      conversationId: 42,
      content: 'Other worker',
    })
    await flushPromises()
    expect(wrapper.findAll('.from-worker .msg-from').map((label) => label.text())).toEqual([
      'WORKER · a-1',
      'WORKER · a-1',
      'WORKER · a-2',
    ])
  })

  it('updates one worker tool panel in place and retains raw history across interleaved replies', async () => {
    const { wrapper, guildStore } = mountPanel()
    await flushPromises()
    let tick = 0
    const send = (content: string, detail?: Record<string, unknown>) =>
      guildStore.handleWebSocketMessage({
        type: 'chat',
        from: 'a-1',
        source: 'worker',
        taskId: 't1',
        conversationId: 42,
        createdAt: `2026-01-02T00:00:0${tick++}Z`,
        content,
        detail,
      })
    send('▶ bash: npm test', {
      toolType: 'tool_use',
      name: 'bash',
      toolCallId: 'call-1',
      input: { command: 'npm test' },
    })
    send('[pi] bash running', {
      toolType: 'pi_json',
      event: { type: 'tool_execution_update', toolName: 'bash', toolCallId: 'call-1' },
      output: 'old snapshot',
    })
    guildStore.handleWebSocketMessage({
      type: 'chat',
      from: 'user',
      conversationId: 42,
      createdAt: '2026-01-02T00:00:01.500Z',
      content: 'Keep going',
    })
    await flushPromises()
    expect(wrapper.findAll('.pi-tool-card')).toHaveLength(1)
    expect(wrapper.findAll('.chat-message')).toHaveLength(2)
    await wrapper.get('.pi-tool-card .event-summary').trigger('click')
    expect(wrapper.get('.pi-tool-output').text()).toBe('old snapshot')
    send('[pi] bash running', {
      toolType: 'pi_json',
      event: { type: 'tool_execution_update', toolName: 'bash', toolCallId: 'call-1' },
      output: 'latest snapshot',
    })
    await flushPromises()
    expect(wrapper.get('.pi-tool-output').text()).toBe('latest snapshot')
    send('✓ bash', {
      toolType: 'tool_result',
      name: 'bash',
      toolCallId: 'call-1',
      output: 'tests passed',
    })
    send('[pi] bash running (late)', {
      toolType: 'pi_json',
      event: { type: 'tool_execution_update', toolName: 'bash', toolCallId: 'call-1' },
      output: 'stale progress',
    })
    await flushPromises()
    expect(wrapper.get('.pi-tool-output').text()).toBe('tests passed')
    expect(wrapper.get('.pi-tool-card .event-summary').text()).toContain('completed')
    expect(wrapper.get('.pi-tool-raw summary').text()).toBe('Raw events (5)')
    const raw = wrapper.get<HTMLDetailsElement>('.pi-tool-raw')
    raw.element.open = true
    await raw.trigger('toggle')
    expect(wrapper.get('.pi-tool-raw pre').text()).toContain('old snapshot')
    expect(wrapper.get('.pi-tool-raw pre').text()).toContain('stale progress')
    expect(wrapper.findAll('.chat-message')).toHaveLength(2)
    expect(wrapper.findAll('.chat-message')[1]!.text()).toContain('Keep going')
    expect(wrapper.get('.msg-task-badge').text()).toContain('t1')
    wrapper.unmount()
  })

  it('combines fetched worker history with live results in the same tool panel', async () => {
    const guildStore = useGuildStore()
    guildStore.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    apiMock.mockResolvedValueOnce({
      messages: [
        {
          from_agent: 'a-1',
          source: 'worker',
          taskId: 't1',
          created_at: '2026-01-02T00:00:00Z',
          content: '▶ bash: npm test',
          detail: {
            toolType: 'tool_use',
            name: 'bash',
            toolCallId: 'call-1',
            input: { command: 'npm test' },
          },
        },
        {
          from_agent: 'a-1',
          source: 'worker',
          taskId: 't1',
          created_at: '2026-01-02T00:00:01Z',
          content: '[pi] bash running',
          detail: {
            toolType: 'pi_json',
            event: { type: 'tool_execution_update', toolName: 'bash', toolCallId: 'call-1' },
            output: 'working',
          },
        },
      ],
      has_previous: false,
    })
    apiMock.mockResolvedValueOnce({ ...CONVERSATION })
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    await wrapper.get('.pi-tool-card .event-summary').trigger('click')
    expect(wrapper.get('.pi-tool-output').text()).toBe('working')
    guildStore.handleWebSocketMessage({
      type: 'chat',
      from: 'a-1',
      source: 'worker',
      taskId: 't1',
      conversationId: 42,
      createdAt: '2026-01-02T00:00:02Z',
      content: 'bash failed',
      detail: {
        toolType: 'tool_result',
        name: 'bash',
        toolCallId: 'call-1',
        output: 'permission denied',
        is_error: true,
      },
    })
    await flushPromises()
    expect(wrapper.findAll('.pi-tool-card')).toHaveLength(1)
    expect(wrapper.get('.pi-tool-output').text()).toBe('permission denied')
    expect(wrapper.get('.pi-tool-card .event-summary').text()).toContain('failed')
    wrapper.unmount()
  })

  it('keeps the same call expanded when loading an older run with a reused call ID', async () => {
    const guildStore = useGuildStore()
    guildStore.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    const run = (date: string, output: string) => [
      {
        from_agent: 'a-1',
        source: 'worker',
        taskId: 't1',
        created_at: `${date}T00:00:00Z`,
        content: '▶ bash: npm test',
        detail: {
          toolType: 'tool_use',
          name: 'bash',
          toolCallId: 'reused',
          input: { command: 'npm test' },
        },
      },
      {
        from_agent: 'a-1',
        source: 'worker',
        taskId: 't1',
        created_at: `${date}T00:00:01Z`,
        content: 'bash finished',
        detail: { toolType: 'tool_result', name: 'bash', toolCallId: 'reused', output },
      },
    ]
    const recent = run('2026-01-02', 'recent output').map((message, index) => ({
      ...message,
      id: String(index + 3).padStart(26, '0'),
    }))
    apiMock.mockResolvedValueOnce({ messages: recent, has_previous: true })
    apiMock.mockResolvedValueOnce({ ...CONVERSATION })
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    await wrapper.get('.pi-tool-card .event-summary').trigger('click')
    expect(wrapper.get('.pi-tool-output').text()).toBe('recent output')
    apiMock.mockResolvedValueOnce({
      messages: [
        ...run('2026-01-01', 'older output'),
        {
          from_agent: 'a-1',
          source: 'worker',
          taskId: 't1',
          created_at: '2026-01-01T23:59:59Z',
          content: '[pi] Starting: new run',
        },
        ...recent,
      ],
      has_previous: false,
    })
    await wrapper.get('.body > button').trigger('click')
    await flushPromises()
    const cards = wrapper.findAll('.pi-tool-card')
    expect(cards).toHaveLength(2)
    expect(cards[0]!.get('.event-summary').attributes('aria-expanded')).toBe('false')
    expect(cards[1]!.get('.event-summary').attributes('aria-expanded')).toBe('true')
    expect(wrapper.get('.pi-tool-output').text()).toBe('recent output')
    wrapper.unmount()
  })

  it('keeps calls separate across tasks, worker restarts and unidentified legacy events', async () => {
    const { wrapper, guildStore } = mountPanel()
    await flushPromises()
    for (const [taskId, content, detail] of [
      [
        't1',
        '▶ bash: first',
        { toolType: 'tool_use', name: 'bash', toolCallId: 'same', input: { command: 'first' } },
      ],
      [
        't2',
        '▶ bash: second',
        { toolType: 'tool_use', name: 'bash', toolCallId: 'same', input: { command: 'second' } },
      ],
      ['t1', '[pi] Starting: new run', undefined],
      [
        't1',
        '▶ bash: restarted',
        { toolType: 'tool_use', name: 'bash', toolCallId: 'same', input: { command: 'restarted' } },
      ],
      ['t1', 'Legacy output', { toolType: 'tool_result', name: 'bash', output: 'legacy' }],
    ] as const) {
      guildStore.handleWebSocketMessage({
        type: 'chat',
        from: 'a-1',
        source: 'worker',
        taskId,
        conversationId: 42,
        createdAt: '2026-01-02T00:00:00Z',
        content,
        detail,
      })
    }
    await flushPromises()
    expect(wrapper.findAll('.pi-tool-card')).toHaveLength(3)
    expect(wrapper.findAll('.pi-tool-card .event-summary').map((card) => card.text())).toEqual([
      expect.stringContaining('first'),
      expect.stringContaining('restarted'),
      expect.stringContaining('second'),
    ])
    expect(wrapper.text()).toContain('Legacy output')
    expect(wrapper.text()).toContain('[pi] Starting: new run')
    wrapper.unmount()
  })

  it('renders subagent snapshots as one updating fleet with child activity and raw history', async () => {
    const { wrapper, guildStore } = mountPanel()
    await flushPromises()
    let tick = 0
    const send = (detail: Record<string, unknown>) =>
      guildStore.handleWebSocketMessage({
        type: 'chat',
        from: 'a-1',
        source: 'worker',
        taskId: 't1',
        conversationId: 42,
        createdAt: `2026-01-02T00:00:0${tick++}Z`,
        content: '[pi-json] extension_ui_request',
        detail,
      })
    send(subagentWidget('Old fleet'))
    await flushPromises()
    expect(wrapper.get('.pi-widgets').text()).toContain('Old fleet')
    guildStore.handleWebSocketMessage({
      type: 'chat',
      from: 'user',
      conversationId: 42,
      createdAt: '2026-01-02T00:00:00.500Z',
      content: 'Please continue',
    })
    send(subagentWidget('Current fleet', 'complete'))
    await flushPromises()
    expect(wrapper.findAll('.pi-widgets')).toHaveLength(1)
    for (const text of [
      'Current fleet',
      'Tests',
      'complete',
      'reviewer',
      'Needs attention',
      'contact_supervisor',
      'Reviewing test results',
    ]) {
      expect(wrapper.get('.pi-widgets').text()).toContain(text)
    }
    expect(wrapper.get('.pi-widgets').text()).not.toContain('Old fleet')
    expect(wrapper.findAll('.chat-message')).toHaveLength(2)
    expect(wrapper.text()).toContain('Please continue')
    expect(wrapper.get('.pi-widget-history summary').text()).toBe('Raw widget history (2)')
    expect(wrapper.find('.pi-widget-history pre').exists()).toBe(false)
    const raw = wrapper.get<HTMLDetailsElement>('.pi-widget-history')
    raw.element.open = true
    await raw.trigger('toggle')
    expect(wrapper.get('.pi-widget-history pre').text()).toContain('Old fleet')
    send({
      toolType: 'pi_json',
      event: { type: 'extension_ui_request', method: 'setWidget', widgetKey: 'subagent-async' },
    })
    await flushPromises()
    expect(wrapper.find('.pi-widgets').exists()).toBe(false)
    expect(wrapper.get('.pi-widget-history summary').text()).toBe('Raw widget history (3)')
    wrapper.unmount()
  })

  it('isolates fetched subagent widgets by task and resets only the restarted stream', async () => {
    const guildStore = useGuildStore()
    guildStore.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    apiMock.mockResolvedValueOnce({
      messages: ['t1', 't2'].map((taskId) => ({
        from_agent: 'a-1',
        source: 'worker',
        taskId,
        created_at: '2026-01-02T00:00:00Z',
        content: '[pi-json] extension_ui_request',
        detail: subagentWidget(`Fleet ${taskId}`),
      })),
      has_previous: false,
    })
    apiMock.mockResolvedValueOnce({ ...CONVERSATION })
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    expect(wrapper.findAll('.pi-widgets')).toHaveLength(2)
    guildStore.handleWebSocketMessage({
      type: 'chat',
      from: 'a-1',
      source: 'worker',
      taskId: 't1',
      conversationId: 42,
      createdAt: '2026-01-02T00:00:01Z',
      content: '[pi] Starting: new run',
    })
    await flushPromises()
    expect(wrapper.findAll('.pi-widgets')).toHaveLength(1)
    expect(wrapper.get('.pi-widgets').text()).toContain('Fleet t2')
    expect(wrapper.get('.pi-widgets').text()).not.toContain('Fleet t1')
    expect(wrapper.findAll('.pi-widget-history')).toHaveLength(2)
    wrapper.unmount()
  })

  it('hides Load earlier activity when the initial page has no previous messages', async () => {
    const guild = useGuildStore()
    guild.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    apiMock.mockResolvedValueOnce({
      messages: [{ id: '1', content: 'Complete history', from_agent: 'user' }],
      has_previous: false,
    })
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()

    expect(wrapper.text()).toContain('Complete history')
    expect(wrapper.find('.body > button').exists()).toBe(false)
    expect(apiMock.mock.calls.filter(([path]) => path.includes('/messages'))).toEqual([
      ['/api/guilds/g1/conversations/42/messages'],
    ])
  })

  it('merges repeated earlier pages with stable timestamp ties, deduplication and worker logs', async () => {
    const guild = useGuildStore()
    guild.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    const timestamp = '2026-01-02T00:00:00.123456+00:00'
    const id = (number: number) => String(number).padStart(26, '0')
    const message = (number: number) => ({
      id: id(number),
      from_agent: 'user',
      content: `Reply ${number}`,
      created_at: timestamp,
    })
    const log = (number: number) => ({
      id: `log:${id(number)}`,
      from_agent: 'a-1',
      source: 'worker',
      taskId: 't1',
      content: `Output ${number}`,
      created_at: timestamp,
    })
    apiMock.mockResolvedValueOnce({
      messages: [log(3), message(4), message(5)],
      has_previous: true,
    })
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    guild.handleWebSocketMessage({
      type: 'chat',
      from: 'user',
      content: 'Reply 5',
      conversationId: 42,
      createdAt: timestamp,
    })
    await flushPromises()
    expect(wrapper.findAll('.chat-message')).toHaveLength(3)

    apiMock.mockResolvedValueOnce({
      messages: [log(1), message(2), message(3), log(3), message(4)],
      has_previous: true,
    })
    await wrapper.get('.body > button').trigger('click')
    await flushPromises()
    expect(apiMock).toHaveBeenLastCalledWith(
      `/api/guilds/g1/conversations/42/messages?${new URLSearchParams({
        before: timestamp,
        before_id: id(4),
        limit: '100',
      })}`,
    )
    expect(wrapper.get('.body > button').text()).toBe('Load earlier activity')
    expect(wrapper.findAll('.chat-message')).toHaveLength(6)

    apiMock.mockResolvedValueOnce({
      messages: [{ ...message(1), created_at: '2026-01-01T00:00:00Z' }, log(1), message(2)],
      has_previous: false,
    })
    await wrapper.get('.body > button').trigger('click')
    await flushPromises()
    expect(apiMock).toHaveBeenLastCalledWith(
      `/api/guilds/g1/conversations/42/messages?${new URLSearchParams({
        before: timestamp,
        before_id: id(2),
        limit: '100',
      })}`,
    )
    expect(
      wrapper.findAll('.chat-message').map((cell) => cell.get('.log-text, .msg-content').text()),
    ).toEqual(['Reply 1', 'Output 1', 'Output 3', 'Reply 2', 'Reply 3', 'Reply 4', 'Reply 5'])
    expect(wrapper.find('.body > button').exists()).toBe(false)
  })

  it('anchors a visible reply when older logs move an existing capped inset above it', async () => {
    const guild = useGuildStore()
    guild.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    const reply = {
      id: '00000000000000000000000001',
      from_agent: 'user',
      content: 'Reply being read',
      created_at: '2026-01-02T00:00:00Z',
    }
    apiMock.mockResolvedValueOnce({
      messages: [
        reply,
        ...Array.from({ length: 30 }, (_, index) => ({
          id: `log:${String(index + 2).padStart(26, '0')}`,
          from_agent: 'a-1',
          source: 'worker',
          taskId: 't1',
          content: `Task output ${index}`,
          created_at: '2026-01-03T00:00:00Z',
        })),
      ],
      has_previous: true,
    })
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    const outer = wrapper.get('.chat-messages').element as HTMLElement
    const replyEl = wrapper.get('.timeline-message .chat-message').element as HTMLElement
    const inset = wrapper.get('.task-log-inset').element
    const hasEarlier = () => wrapper.text().includes('Earlier task log')
    const rect = (top: number, height: number) => ({
      top,
      bottom: top + height,
      height,
      left: 0,
      right: 500,
      width: 500,
      x: 0,
      y: top,
      toJSON() {},
    })
    Object.defineProperties(outer, {
      scrollHeight: { configurable: true, get: () => (hasEarlier() ? 1040 : 1000) },
      clientHeight: { configurable: true, value: 500 },
    })
    vi.spyOn(outer, 'getBoundingClientRect').mockImplementation(() => rect(0, 500))
    // The inset remains capped at 320px: moving it above the reply changes the
    // reply's position by 320px plus 40px of new content, not just total growth.
    vi.spyOn(replyEl, 'getBoundingClientRect').mockImplementation(() =>
      rect((hasEarlier() ? 560 : 200) - outer.scrollTop, 40),
    )
    outer.scrollTop = 180
    const offset = replyEl.getBoundingClientRect().top
    apiMock.mockResolvedValueOnce({
      messages: [
        {
          ...reply,
          id: '00000000000000000000000000',
          content: 'Earlier reply',
          created_at: '2026-01-01T00:00:00Z',
        },
        {
          id: 'log:00000000000000000000000000',
          from_agent: 'a-1',
          source: 'worker',
          taskId: 't1',
          content: 'Earlier task log',
          created_at: '2026-01-01T01:00:00Z',
        },
      ],
      has_previous: true,
    })
    await wrapper.get('.body > button').trigger('click')
    await flushPromises()
    expect(wrapper.get('.task-log-inset').element).toBe(inset)
    expect(
      wrapper
        .findAll('.timeline-message, .task-log-inset')
        .map((entry) =>
          entry.classes().includes('task-log-inset') ? 'task' : entry.get('.msg-content').text(),
        ),
    ).toEqual(['Earlier reply', 'task', 'Reply being read'])
    expect(replyEl.getBoundingClientRect().top).toBe(offset)
    expect(outer.scrollTop).toBe(540)
    wrapper.unmount()
  })

  it('loads earlier activity without using synthetic log IDs as message cursors', async () => {
    const guild = useGuildStore()
    guild.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    apiMock.mockResolvedValueOnce({
      messages: [
        {
          id: 'log:00000000000000000000000002',
          from_agent: 'a-1',
          source: 'worker',
          content: 'Worker output',
          created_at: '2026-01-02T00:00:00Z',
        },
      ],
      has_previous: true,
    })
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    apiMock.mockResolvedValueOnce({
      messages: [
        {
          id: '00000000000000000000000001',
          from_agent: 'user',
          content: 'Original request',
          created_at: '2026-01-01T00:00:00Z',
        },
      ],
      has_previous: false,
    })
    await wrapper.get('.body > button').trigger('click')
    await flushPromises()

    expect(apiMock).toHaveBeenLastCalledWith('/api/guilds/g1/conversations/42/messages?limit=100')
    expect(
      wrapper.findAll('.chat-message').map((cell) => cell.get('.log-text, .msg-content').text()),
    ).toEqual(['Original request', 'Worker output'])
    expect(wrapper.find('.body > button').exists()).toBe(false)
  })

  it('loads a bounded initial page and reconnects from the exact fetched timestamp, not live messages', async () => {
    const guild = useGuildStore()
    guild.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    const timestamp = '2026-01-02T00:00:00.123456+00:00'
    apiMock.mockResolvedValueOnce({
      messages: [{ id: '1', content: 'Cached', created_at: timestamp, from_agent: 'user' }],
      has_previous: false,
    })
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    expect(apiMock.mock.calls.filter(([path]) => path.includes('/messages'))).toEqual([
      ['/api/guilds/g1/conversations/42/messages'],
    ])
    guild.messages.push({
      type: 'chat',
      content: 'Live',
      from: 'foreman',
      conversationId: 42,
      createdAt: '2026-01-02T01:00:00Z',
    })
    apiMock.mockResolvedValueOnce({
      messages: [{ id: '2', content: 'Missed while offline', created_at: '2026-01-02T00:30:00Z' }],
      has_previous: false,
    })
    guild.isConnected = true
    await flushPromises()
    expect(apiMock).toHaveBeenLastCalledWith(
      `/api/guilds/g1/conversations/42/messages?${new URLSearchParams({ since: timestamp })}`,
    )
    expect(wrapper.text()).toContain('Cached')
    expect(wrapper.text()).toContain('Missed while offline')
    expect(wrapper.text()).toContain('Live')
  })

  it('drains a reconnect gap larger than one page before advancing the resume timestamp', async () => {
    const guild = useGuildStore()
    guild.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    const since = '2026-01-02T00:00:00.123456+00:00'
    const missed = Array.from({ length: 151 }, (_, index) => ({
      id: String(index + 1).padStart(26, '0'),
      from_agent: 'user',
      content: `Missed ${index + 1}`,
      created_at: `2026-01-02T00:00:00.${String(123457 + index)}+00:00`,
    }))
    apiMock.mockResolvedValueOnce({
      messages: [{ id: 'cached', from_agent: 'user', content: 'Cached', created_at: since }],
      has_previous: true,
    })
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    guild.handleWebSocketMessage({
      type: 'chat',
      from: 'user',
      content: missed[150]!.content,
      conversationId: 42,
      createdAt: missed[150]!.created_at,
    })
    apiMock.mockResolvedValueOnce({ messages: missed.slice(101), has_previous: true })
    apiMock.mockResolvedValueOnce({ messages: missed.slice(1, 101), has_previous: true })
    apiMock.mockResolvedValueOnce({ messages: missed.slice(0, 1), has_previous: false })
    guild.isConnected = true
    await flushPromises()

    expect(apiMock.mock.calls.filter(([path]) => path.includes('/messages')).slice(1)).toEqual([
      [`/api/guilds/g1/conversations/42/messages?${new URLSearchParams({ since })}`],
      [
        `/api/guilds/g1/conversations/42/messages?${new URLSearchParams({
          since,
          before: missed[101]!.created_at,
          before_id: missed[101]!.id,
          limit: '100',
        })}`,
      ],
      [
        `/api/guilds/g1/conversations/42/messages?${new URLSearchParams({
          since,
          before: missed[1]!.created_at,
          before_id: missed[1]!.id,
          limit: '100',
        })}`,
      ],
    ])
    expect(wrapper.findAll('.chat-message').map((cell) => cell.get('.msg-content').text())).toEqual(
      ['Cached', ...missed.map((message) => message.content)],
    )
    expect(wrapper.get('.body > button').text()).toBe('Load earlier activity')

    guild.isConnected = false
    await flushPromises()
    apiMock.mockResolvedValueOnce({ messages: [], has_previous: false })
    guild.isConnected = true
    await flushPromises()
    expect(apiMock).toHaveBeenLastCalledWith(
      `/api/guilds/g1/conversations/42/messages?${new URLSearchParams({ since: missed[150]!.created_at })}`,
    )
    expect(wrapper.findAll('.chat-message')).toHaveLength(152)
    expect(wrapper.find('.body > button').exists()).toBe(true)
  })

  it('resumes from recovered history and drains a multi-page reconnect gap after initial loading fails', async () => {
    const guild = useGuildStore()
    guild.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    const messages = Array.from({ length: 251 }, (_, index) => ({
      id: String(index + 1).padStart(26, '0'),
      from_agent: 'user',
      content: `M${index + 1}`,
      created_at: `2026-01-02T00:00:00.${String(123456 + index)}+00:00`,
    }))
    apiMock.mockRejectedValueOnce(new Error('offline'))
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    expect(guild.isConnected).toBe(false)
    expect(wrapper.text()).toContain('Could not load messages')

    apiMock.mockResolvedValueOnce({ messages: messages.slice(0, 100), has_previous: false })
    await wrapper.get('.body > button').trigger('click')
    await flushPromises()
    expect(apiMock).toHaveBeenLastCalledWith('/api/guilds/g1/conversations/42/messages?limit=100')
    expect(wrapper.findAll('.chat-message')).toHaveLength(100)
    expect(wrapper.text()).not.toContain('Could not load messages')
    expect(wrapper.find('.body > button').exists()).toBe(false)

    apiMock.mockResolvedValueOnce({ messages: messages.slice(201), has_previous: true })
    apiMock.mockResolvedValueOnce({ messages: messages.slice(101, 201), has_previous: true })
    apiMock.mockResolvedValueOnce({ messages: messages.slice(100, 101), has_previous: false })
    guild.isConnected = true
    await flushPromises()

    const since = messages[99]!.created_at
    expect(apiMock.mock.calls.filter(([path]) => path.includes('/messages')).slice(2)).toEqual([
      [`/api/guilds/g1/conversations/42/messages?${new URLSearchParams({ since })}`],
      [
        `/api/guilds/g1/conversations/42/messages?${new URLSearchParams({
          since,
          before: messages[201]!.created_at,
          before_id: messages[201]!.id,
          limit: '100',
        })}`,
      ],
      [
        `/api/guilds/g1/conversations/42/messages?${new URLSearchParams({
          since,
          before: messages[101]!.created_at,
          before_id: messages[101]!.id,
          limit: '100',
        })}`,
      ],
    ])
    expect(wrapper.findAll('.chat-message').map((cell) => cell.get('.msg-content').text())).toEqual(
      messages.map((message) => message.content),
    )
    expect(wrapper.find('.body > button').exists()).toBe(false)

    guild.isConnected = false
    await flushPromises()
    apiMock.mockResolvedValueOnce({ messages: [], has_previous: false })
    guild.isConnected = true
    await flushPromises()
    expect(apiMock).toHaveBeenLastCalledWith(
      `/api/guilds/g1/conversations/42/messages?${new URLSearchParams({ since: messages[250]!.created_at })}`,
    )
    expect(wrapper.findAll('.chat-message')).toHaveLength(251)
  })

  it('queues reconnect during initial loading and disables earlier loading until it settles', async () => {
    const guild = useGuildStore()
    guild.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    let resolveHistory!: (value: unknown) => void
    apiMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveHistory = resolve
        }),
    )
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    const button = wrapper.get('.body > button')
    expect(button.attributes('disabled')).toBeDefined()
    guild.isConnected = true
    await flushPromises()
    expect(apiMock.mock.calls.filter(([path]) => path.includes('/messages'))).toHaveLength(1)
    apiMock.mockResolvedValueOnce({
      messages: [{ id: '2', content: 'Missed', created_at: '2026-01-02T00:30:00Z' }],
      has_previous: false,
    })
    resolveHistory({
      messages: [{ id: '1', content: 'Cached', created_at: '2026-01-02T00:00:00.123456Z' }],
      has_previous: true,
    })
    await flushPromises()
    expect(apiMock).toHaveBeenLastCalledWith(
      '/api/guilds/g1/conversations/42/messages?since=2026-01-02T00%3A00%3A00.123456Z',
    )
    expect(wrapper.text()).toContain('Cached')
    expect(wrapper.text()).toContain('Missed')
    expect(button.attributes('disabled')).toBeUndefined()
  })

  it('preserves cached history and offers retry when loading earlier activity fails', async () => {
    const guild = useGuildStore()
    guild.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    apiMock.mockResolvedValueOnce({
      messages: [{ id: '1', content: 'Cached', created_at: '2026-01-02T00:00:00Z' }],
      has_previous: true,
    })
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    apiMock.mockRejectedValueOnce(new Error('offline'))
    await wrapper.get('.body > button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Cached')
    expect(wrapper.text()).toContain('Could not load earlier activity')
    expect(wrapper.get('.body > button').attributes('disabled')).toBeUndefined()
    apiMock.mockResolvedValueOnce({
      messages: [{ id: '0', content: 'Older', created_at: '2026-01-01T00:00:00Z' }],
      has_previous: false,
    })
    await wrapper.get('.body > button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Older')
    expect(wrapper.text()).toContain('Cached')
    expect(wrapper.text()).not.toContain('Could not load earlier activity')
    expect(wrapper.find('.body > button').exists()).toBe(false)
  })
})
