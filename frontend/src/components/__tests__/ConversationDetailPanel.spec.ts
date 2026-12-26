import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import ConversationDetailPanel from '../ConversationDetailPanel.vue'
import { useGuildStore } from '../../stores/guild'
import { useConversationsStore } from '../../stores/conversations'
import { useUiStore } from '../../stores/ui'
import { useTasksStore } from '../../stores/tasks'
import { useGitHubStore } from '../../stores/github'
import { api, ApiError } from '../../utils/api'

vi.mock('../../utils/api', async () => {
  const actual = await vi.importActual<typeof import('../../utils/api')>('../../utils/api')
  return { ...actual, api: vi.fn() }
})

const apiMock = vi.mocked(api)

function resetApiMock() {
  apiMock.mockReset()
  apiMock.mockImplementation(async (path) => {
    await Promise.resolve()
    if (path.includes('/messages') || path.includes('/tasks?')) return []
    return useConversationsStore().conversations.find((conversation) =>
      path.endsWith(`/conversations/${conversation.id}`),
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

  apiMock.mockResolvedValueOnce([]) // fetchConversationMessages on mount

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

  it('shows explicit issue bindings as GitHub links even without tasks', async () => {
    const { wrapper, conversationsStore } = mountPanel()
    conversationsStore.conversations = [
      {
        ...CONVERSATION,
        linked_issues: [
          { repo: 'Identity-Digital/dnsid', issue_number: 4164 },
          { repo: 'Identity-Digital/dnsid-infra', issue_number: 3182 },
        ],
      },
    ]
    await flushPromises()

    const links = wrapper.findAll('.issue-link')
    expect(links.map((link) => link.attributes('href'))).toEqual([
      'https://github.com/Identity-Digital/dnsid/issues/4164',
      'https://github.com/Identity-Digital/dnsid-infra/issues/3182',
    ])
    expect(links.map((link) => link.text())).toEqual(['dnsid#4164 ↗', 'dnsid-infra#3182 ↗'])
    for (const link of links) {
      expect(link.attributes('target')).toBe('_blank')
      expect(link.attributes('rel')).toBe('noopener noreferrer')
    }
    expect(wrapper.find('.linked-task').exists()).toBe(false)
    wrapper.unmount()
  })

  it.each([
    {
      repos: ['alice/app', 'bob/app', 'alice/tools'],
      labels: ['alice/app#1 ↗', 'bob/app#2 ↗', 'tools#3 ↗'],
    },
    {
      repos: ['alice/app', 'alice/app'],
      labels: ['app#1 ↗', 'app#2 ↗'],
    },
    {
      repos: ['alice/app', 'alice/app', 'bob/app'],
      labels: ['alice/app#1 ↗', 'alice/app#2 ↗', 'bob/app#3 ↗'],
    },
  ])('disambiguates distinct repositories in $repos', async ({ repos, labels }) => {
    const { wrapper, conversationsStore } = mountPanel()
    conversationsStore.conversations[0]!.linked_issues = repos.map((repo, index) => ({
      repo,
      issue_number: index + 1,
    }))
    await flushPromises()

    const links = wrapper.findAll('.issue-link')
    expect(links.map((link) => link.text())).toEqual(labels)
    expect(links.map((link) => link.attributes('href'))).toEqual(
      repos.map((repo, index) => `https://github.com/${repo}/issues/${index + 1}`),
    )
    wrapper.unmount()
  })

  it('updates ambiguity as bindings change and ignores other conversations', async () => {
    const { wrapper, conversationsStore } = mountPanel()
    const current = conversationsStore.conversations[0]!
    current.linked_issues = [{ repo: 'alice/app', issue_number: 7 }]
    conversationsStore.conversations.push({
      ...CONVERSATION,
      id: 43,
      linked_issues: [{ repo: 'bob/app', issue_number: 7 }],
    })
    await flushPromises()
    expect(wrapper.get('.issue-link').text()).toBe('app#7 ↗')

    current.linked_issues.push({ repo: 'bob/app', issue_number: 7 })
    await flushPromises()
    expect(wrapper.findAll('.issue-link').map((link) => link.text())).toEqual([
      'alice/app#7 ↗',
      'bob/app#7 ↗',
    ])
    expect(wrapper.findAll('.issue-link').map((link) => link.attributes('href'))).toEqual([
      'https://github.com/alice/app/issues/7',
      'https://github.com/bob/app/issues/7',
    ])

    current.linked_issues.pop()
    await flushPromises()
    expect(wrapper.get('.issue-link').text()).toBe('app#7 ↗')
    wrapper.unmount()
  })

  it.each([
    { state: 'open', icon: '○' },
    { state: 'closed', icon: '✓' },
  ])('shows an accessible $state indicator from cached issue data', async ({ state, icon }) => {
    const { wrapper, conversationsStore } = mountPanel()
    conversationsStore.conversations[0]!.linked_issues = [
      { repo: 'alice/app', issue_number: 7 },
      { repo: 'bob/app', issue_number: 7 },
      { repo: 'alice/app', issue_number: 8 },
    ]
    await flushPromises()
    expect(wrapper.find('.issue-head .chip').exists()).toBe(false)
    const callsBeforeStatus = apiMock.mock.calls.length

    useGitHubStore().issues = [
      {
        id: 1,
        repo: 'alice/app',
        number: 7,
        title: 'Linked issue',
        state,
        labels: [],
        created_at: '2026-01-01T00:00:00Z',
      },
    ]
    await flushPromises()

    const links = wrapper.findAll('.conversation-issues .issue-link')
    const link = links[0]!
    expect(link.attributes('title')).toBe(`Linked issue · ${state}`)
    expect(link.text()).toBe(`alice/app#7 ↗ · ${icon} ${state}`)
    expect(link.attributes('href')).toBe('https://github.com/alice/app/issues/7')
    expect(link.attributes('target')).toBe('_blank')
    expect(link.attributes('rel')).toBe('noopener noreferrer')
    expect(links[1]!.attributes('title')).toBe('')
    expect(links[2]!.attributes('title')).toBe('')
    expect(apiMock.mock.calls).toHaveLength(callsBeforeStatus)

    useGitHubStore().issues[0]!.state = state === 'open' ? 'closed' : 'open'
    await flushPromises()
    expect(link.attributes('title')).toBe(`Linked issue · ${state === 'open' ? 'closed' : 'open'}`)
    useGitHubStore().issues[0]!.state = 'unknown'
    await flushPromises()
    expect(link.attributes('title')).toBe('Linked issue')
    expect(link.text()).toBe('alice/app#7 ↗')
    wrapper.unmount()
  })

  it.each([{ linked_issues: undefined }, { linked_issues: [] }])(
    'refreshes cached issue bindings $linked_issues on opening',
    async ({ linked_issues }) => {
      const guild = useGuildStore()
      guild.currentGuild = { id: 'g1', name: 'Guild 1' }
      useConversationsStore().conversations = [{ ...CONVERSATION, linked_issues }]
      apiMock.mockResolvedValueOnce([])
      apiMock.mockResolvedValueOnce({
        ...CONVERSATION,
        linked_issues: [{ repo: 'test/repo', issue_number: 188 }],
      })
      const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
      await flushPromises()
      expect(apiMock).toHaveBeenCalledWith('/api/guilds/g1/conversations/42')
      expect(wrapper.get('.issue-link').attributes('href')).toBe(
        'https://github.com/test/repo/issues/188',
      )
      wrapper.unmount()
    },
  )

  it.each([true, false])(
    'loads an uncached open conversation when guild readiness is %s on mount',
    async (readyOnMount) => {
      const guild = useGuildStore()
      if (readyOnMount) guild.currentGuild = { id: 'g1', name: 'Guild 1' }
      apiMock.mockImplementation(async (path) =>
        path === '/api/guilds/g1/conversations/42' ? { ...CONVERSATION } : [],
      )
      const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
      await flushPromises()
      if (!readyOnMount) {
        expect(apiMock).not.toHaveBeenCalled()
        guild.currentGuild = { id: 'g1', name: 'Guild 1' }
        await flushPromises()
      }
      expect(apiMock).toHaveBeenCalledWith('/api/guilds/g1/conversations/42')
      expect(apiMock).toHaveBeenCalledWith(
        expect.stringMatching(/^\/api\/guilds\/g1\/conversations\/42\/messages\?since=/),
      )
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

    apiMock.mockResolvedValue([])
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
    apiMock.mockResolvedValue([])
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
    apiMock.mockResolvedValueOnce(
      delivery === 'history'
        ? messages.map(({ from, ...message }) => ({ ...message, from_agent: from }))
        : [],
    )
    apiMock.mockResolvedValueOnce([])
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
    apiMock.mockResolvedValueOnce([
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
    ])
    apiMock.mockResolvedValueOnce([])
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
      apiMock.mockResolvedValueOnce(source === 'history' ? [message] : [])
      apiMock.mockResolvedValueOnce([])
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
      apiMock.mockResolvedValueOnce(source === 'history' ? [check, failed] : [])
      apiMock.mockResolvedValueOnce([])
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
    apiMock.mockResolvedValueOnce([])
    apiMock.mockResolvedValueOnce([])

    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()

    expect(wrapper.find('.reply-row').exists()).toBe(false)
  })
})

describe('ConversationDetailPanel linked task', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    resetApiMock()
  })

  it('loads history only on disclosure and reuses it without blocking conversation browsing', async () => {
    const { wrapper } = mountPanel()
    await flushPromises()
    const toggle = wrapper.get('.tasks-toggle')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(wrapper.find('.pane-links').exists()).toBe(false)
    expect(apiMock.mock.calls.some(([path]) => path.includes('/tasks?'))).toBe(false)

    let resolveTasks!: (tasks: unknown) => void
    apiMock.mockImplementationOnce(() => new Promise((resolve) => (resolveTasks = resolve)))
    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('true')
    expect(wrapper.get('.pane-links').attributes('id')).toBe(toggle.attributes('aria-controls'))
    expect(wrapper.get('.pane-links').attributes('aria-busy')).toBe('true')
    expect(wrapper.get('.pane-links').attributes('tabindex')).toBe('0')
    expect(wrapper.text()).toContain('Loading tasks…')
    expect(wrapper.get('.chat-messages').text()).toContain('No messages')
    expect(wrapper.find('.reply-row').exists()).toBe(true)
    await toggle.trigger('click')
    await toggle.trigger('click')
    expect(apiMock.mock.calls.filter(([path]) => path.includes('/tasks?'))).toHaveLength(1)

    resolveTasks([{ id: 'done', name: 'Past work', state: 'done', conversation_id: 42 }])
    await flushPromises()
    expect(wrapper.get('.pane-links').attributes('aria-busy')).toBe('false')
    expect(wrapper.get('.pane-links').text()).toContain('Past work')
    await toggle.trigger('click')
    expect(wrapper.find('.linked-task').exists()).toBe(false)
    expect(toggle.text()).toContain('1 task')
    await toggle.trigger('click')
    expect(wrapper.get('.pane-links').text()).toContain('Past work')
    expect(apiMock.mock.calls.filter(([path]) => path.includes('/tasks?'))).toHaveLength(1)
    wrapper.unmount()
  })

  it('offers an empty state and retry without losing cached live tasks', async () => {
    const { wrapper } = mountPanel()
    await flushPromises()
    apiMock.mockResolvedValueOnce([])
    await wrapper.get('.tasks-toggle').trigger('click')
    await flushPromises()
    expect(wrapper.get('.pane-links').text()).toContain('No tasks in this conversation yet.')
    useTasksStore().tasks = [
      { id: 'live', name: 'Live work', state: 'working', conversation_id: 42 },
    ]
    await flushPromises()
    expect(wrapper.get('.pane-links').text()).not.toContain('No tasks')
    apiMock.mockRejectedValueOnce(new Error('offline'))
    useTasksStore().tasks = []
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('Task details unavailable')
    apiMock.mockResolvedValueOnce([
      { id: 'live', name: 'Final work', state: 'done', conversation_id: 42 },
    ])
    await wrapper.get('.pane-tasks-error button').trigger('click')
    await flushPromises()
    expect(wrapper.find('.pane-tasks-error').exists()).toBe(false)
    expect(wrapper.get('.pane-links').text()).toContain('Final work')
    wrapper.unmount()
  })

  it('defers finalization refresh while collapsed until the next expansion', async () => {
    const { wrapper } = mountPanel()
    await flushPromises()
    const tasks = useTasksStore()
    tasks.tasks = [{ id: 'live', state: 'working', conversation_id: 42 }]
    apiMock.mockResolvedValueOnce([])
    await wrapper.get('.tasks-toggle').trigger('click')
    await flushPromises()
    await wrapper.get('.tasks-toggle').trigger('click')
    const calls = apiMock.mock.calls.length
    tasks.tasks = []
    await flushPromises()
    expect(apiMock.mock.calls).toHaveLength(calls)
    apiMock.mockResolvedValueOnce([
      { id: 'live', name: 'Finished', state: 'done', conversation_id: 42 },
    ])
    await wrapper.get('.tasks-toggle').trigger('click')
    await flushPromises()
    expect(wrapper.get('.pane-links').text()).toContain('Finished')
    expect(apiMock.mock.calls.filter(([path]) => path.includes('/tasks?'))).toHaveLength(2)
    wrapper.unmount()
  })

  it('discards pending history when a task is finalized while collapsed', async () => {
    const { wrapper } = mountPanel()
    await flushPromises()
    const tasks = useTasksStore()
    const liveTask = { id: 'live', state: 'working' as const, conversation_id: 42 }
    tasks.tasks = [liveTask]
    let resolveOld!: (tasks: unknown) => void
    apiMock.mockImplementationOnce(() => new Promise((resolve) => (resolveOld = resolve)))
    await wrapper.get('.tasks-toggle').trigger('click')
    await wrapper.get('.tasks-toggle').trigger('click')
    tasks.tasks = []
    await flushPromises()
    resolveOld([liveTask])
    await flushPromises()
    apiMock.mockResolvedValueOnce([{ ...liveTask, state: 'done' }])
    await wrapper.get('.tasks-toggle').trigger('click')
    await flushPromises()
    expect(apiMock.mock.calls.filter(([path]) => path.includes('/tasks?'))).toHaveLength(2)
    expect(wrapper.get('.linked-task-state').text()).toBe('done')
    wrapper.unmount()
  })

  it.each(['conversation', 'guild'])(
    'resets disclosure and ignores old requests on a %s switch',
    async (scope) => {
      const { wrapper, guildStore, conversationsStore } = mountPanel()
      await flushPromises()
      let resolveOld!: (tasks: unknown) => void
      apiMock.mockImplementationOnce(() => new Promise((resolve) => (resolveOld = resolve)))
      await wrapper.get('.tasks-toggle').trigger('click')
      if (scope === 'conversation') {
        conversationsStore.conversations.push({ ...CONVERSATION, id: 43 })
        await wrapper.setProps({ id: 43 })
      } else {
        guildStore.currentGuild = { id: 'g2', name: 'Guild 2' }
      }
      await flushPromises()
      expect(wrapper.get('.tasks-toggle').attributes('aria-expanded')).toBe('false')
      expect(apiMock.mock.calls.filter(([path]) => path.includes('/tasks?'))).toHaveLength(1)
      apiMock.mockResolvedValueOnce([
        {
          id: 'new',
          name: 'New scope',
          state: 'working',
          conversation_id: scope === 'conversation' ? 43 : 42,
        },
      ])
      await wrapper.get('.tasks-toggle').trigger('click')
      await flushPromises()
      resolveOld([{ id: 'old', name: 'Old scope', state: 'done', conversation_id: 42 }])
      await flushPromises()
      expect(wrapper.get('.pane-links').text()).toContain('New scope')
      expect(wrapper.get('.pane-links').text()).not.toContain('Old scope')
      wrapper.unmount()
    },
  )

  it('shows name, status and PR link for tasks linked to the conversation', async () => {
    const guildStore = useGuildStore()
    guildStore.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    apiMock.mockResolvedValueOnce([])
    apiMock.mockResolvedValueOnce({ ...CONVERSATION })
    apiMock.mockResolvedValueOnce([
      {
        id: 't1',
        name: 'Fix bug',
        state: 'working',
        pr_url: 'https://x/pr/1',
        conversation_id: 42,
      },
      { id: 't2', name: 'Other', state: 'done', conversation_id: 7 },
    ])
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    await wrapper.get('.tasks-toggle').trigger('click')
    await flushPromises()
    const text = wrapper.find('.pane-links').text()
    expect(text).toContain('Fix bug')
    expect(text).toContain('working')
    expect(text).not.toContain('Other')
    const pr = wrapper.get('.linked-task-pr')
    expect(pr.attributes('href')).toBe('https://x/pr/1')
    expect(pr.text()).toBe('PR ↗')
  })

  it('groups tasks under their issue and labels PR outcomes', async () => {
    const guildStore = useGuildStore()
    guildStore.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [
      { ...CONVERSATION, linked_issues: [{ repo: 'o/app', issue_number: 1 }] },
    ]
    const mergedTask = {
      id: 'merged',
      state: 'done' as const,
      pr_url: 'https://github.com/o/app/pull/11',
      issue_repo: 'o/app',
      issue_number: 1,
      conversation_id: 42,
    }
    useTasksStore().tasks = [mergedTask]
    apiMock.mockResolvedValueOnce([])
    apiMock.mockResolvedValueOnce(useConversationsStore().conversations[0])
    apiMock.mockResolvedValueOnce([
      { ...mergedTask, pr_state: 'merged' },
      {
        id: 'open',
        state: 'done',
        pr_state: 'open',
        pr_url: 'https://github.com/o/app/pull/12',
        issue_repo: 'o/app',
        issue_number: 2,
        conversation_id: 42,
      },
      {
        id: 'closed',
        state: 'done',
        completion_reason: 'pr_closed_unmerged',
        pr_url: 'https://github.com/o/app/pull/13',
        conversation_id: 42,
      },
    ])
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()

    await wrapper.get('.tasks-toggle').trigger('click')
    await flushPromises()
    const groups = wrapper.findAll('.issue-group')
    const summary = groups.map((g) => [
      g.find('.issue-link').exists() ? g.get('.issue-link').text() : g.get('.issue-head').text(),
      g.findAll('.linked-task-pr').map((pr) => pr.text()),
    ])
    expect(summary).toEqual([
      ['app#1 ↗', ['PR #11 merged ↗']],
      ['app#2 ↗', ['PR #12 open ↗']],
      ['No linked issue', ['PR #13 closed ↗']],
    ])
    wrapper.unmount()
  })

  it('summarizes issue states in the collapsed header using task issue_state', async () => {
    localStorage.setItem('conversationHeaderCollapsed', 'true')
    useGuildStore().currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [
      {
        ...CONVERSATION,
        linked_issues: [1, 2, 3].map((n) => ({ repo: 'o/app', issue_number: n })),
      },
    ]
    const issueTask = (n: number, issue_state: 'open' | 'closed') => ({
      id: `t${n}`,
      state: 'done' as const,
      issue_repo: 'o/app',
      issue_number: n,
      issue_state,
      conversation_id: 42,
    })
    useTasksStore().tasks = [issueTask(1, 'open'), issueTask(2, 'open'), issueTask(3, 'closed')]
    apiMock.mockResolvedValueOnce([])
    apiMock.mockResolvedValueOnce(useConversationsStore().conversations[0])
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()

    expect(wrapper.find('.issue-chip').exists()).toBe(false)
    const summary = wrapper.get('.issue-summary')
    expect(summary.findAll('span').map((s) => s.text())).toEqual(['○ 2 open', '✓ 1 closed'])
    expect(summary.attributes('title')).toContain('app#3 closed')
    await summary.trigger('click')
    expect(wrapper.find('.conversation-issues').exists()).toBe(true)
    expect(wrapper.find('.pane-links').exists()).toBe(false)
    localStorage.removeItem('conversationHeaderCollapsed')
    wrapper.unmount()
  })

  it('loads finalized tasks even when the active task store is populated', async () => {
    const guildStore = useGuildStore()
    guildStore.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    const tasks = useTasksStore()
    tasks.tasks = [{ id: 'active', name: 'Active work', state: 'working', conversation_id: 42 }]
    apiMock.mockResolvedValueOnce([])
    apiMock.mockResolvedValueOnce({ ...CONVERSATION })
    apiMock.mockResolvedValueOnce([
      {
        id: 'finished',
        name: 'Finalized work',
        state: 'done',
        finished_at: '2026-01-02T00:00:00Z',
        conversation_id: 7,
        conversation_ids: [7, 42],
      },
    ])
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    await wrapper.get('.tasks-toggle').trigger('click')
    await flushPromises()
    expect(apiMock).toHaveBeenCalledWith('/guilds/g1/tasks?conversation_id=42')
    expect(wrapper.find('.pane-links').text()).toContain('Finalized work')
    expect(wrapper.find('.linked-task-name').attributes('href')).toBe('/task/finished/log')
    expect(wrapper.find('.pane-links').text()).toContain('done')
    expect(wrapper.find('.pane-links').text()).toContain('Active work')
    expect(tasks.tasks).toHaveLength(1)
  })

  it('keeps a task visible when finalization removes it from active work', async () => {
    const { wrapper } = mountPanel()
    await flushPromises()
    apiMock.mockResolvedValueOnce([])
    await wrapper.get('.tasks-toggle').trigger('click')
    await flushPromises()
    const tasks = useTasksStore()
    tasks.tasks = [{ id: 't-live', name: 'Live task', state: 'working', conversation_id: 42 }]
    await flushPromises()
    expect(wrapper.find('.pane-links').text()).toContain('Live task')
    apiMock.mockResolvedValueOnce([
      {
        id: 't-live',
        name: 'Live task',
        state: 'done',
        finished_at: '2026-01-02T00:00:00Z',
        conversation_id: 42,
      },
    ])
    tasks.handleWebSocketMessage({
      type: 'task-update',
      taskId: 't-live',
      state: 'done',
      finishedAt: '2026-01-02T00:00:00Z',
    })
    await flushPromises()
    expect(tasks.tasks).toHaveLength(0)
    expect(wrapper.find('.pane-links').text()).toContain('Live task')
    expect(wrapper.find('.pane-links').text()).toContain('done')
  })

  it('interleaves task output, PR checks and replies without crossing conversations', async () => {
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
    apiMock.mockResolvedValueOnce([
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
    ])
    apiMock.mockResolvedValueOnce([])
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
    const recent = run('2026-01-02', 'recent output')
    apiMock.mockResolvedValueOnce(recent)
    apiMock.mockResolvedValueOnce([])
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    await wrapper.get('.pi-tool-card .event-summary').trigger('click')
    expect(wrapper.get('.pi-tool-output').text()).toBe('recent output')
    apiMock.mockResolvedValueOnce([
      ...run('2026-01-01', 'older output'),
      {
        from_agent: 'a-1',
        source: 'worker',
        taskId: 't1',
        created_at: '2026-01-01T23:59:59Z',
        content: '[pi] Starting: new run',
      },
      ...recent,
    ])
    const loadAll = wrapper
      .findAll('button')
      .find((button) => button.text() === 'Load all activity')!
    await loadAll.trigger('click')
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
      expect.stringContaining('second'),
      expect.stringContaining('restarted'),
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
    apiMock.mockResolvedValueOnce(
      ['t1', 't2'].map((taskId) => ({
        from_agent: 'a-1',
        source: 'worker',
        taskId,
        created_at: '2026-01-02T00:00:00Z',
        content: '[pi-json] extension_ui_request',
        detail: subagentWidget(`Fleet ${taskId}`),
      })),
    )
    apiMock.mockResolvedValueOnce([])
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

  it('loads all activity without an ID cursor', async () => {
    const guildStore = useGuildStore()
    guildStore.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    apiMock.mockResolvedValueOnce(
      Array.from({ length: 100 }, (_, i) => ({
        id: `log:${String(i + 2).padStart(26, '0')}`,
        from_agent: 'worker',
        content: `Output ${i}`,
        conversationId: 42,
        created_at: '2026-01-02T00:00:00Z',
        source: 'worker',
      })),
    )
    apiMock.mockResolvedValueOnce([])
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    apiMock.mockResolvedValueOnce([
      {
        id: '00000000000000000000000001',
        from_agent: 'user',
        content: 'Original request',
        created_at: '2026-01-01T00:00:00Z',
      },
    ])
    const button = wrapper.find('.body button')
    expect(button.text()).toBe('Load all activity')
    await button.trigger('click')
    await flushPromises()
    expect(apiMock).toHaveBeenLastCalledWith('/api/guilds/g1/conversations/42/messages')
    expect(wrapper.findAll('.chat-message')[0].text()).toContain('Original request')
    expect(wrapper.find('.body button').exists()).toBe(false)
  })

  it('loads the last hour and reconnects using the exact fetched timestamp, not live messages', async () => {
    vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-01-02T01:00:00Z'))
    const guild = useGuildStore()
    guild.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    const timestamp = '2026-01-02T00:00:00.123456+00:00'
    apiMock.mockResolvedValueOnce([
      { id: 1, content: 'Cached', created_at: timestamp, from_agent: 'user' },
    ])
    apiMock.mockResolvedValueOnce({ ...CONVERSATION })
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    expect(apiMock).toHaveBeenCalledWith(
      '/api/guilds/g1/conversations/42/messages?since=2026-01-02T00%3A00%3A00.000Z',
    )
    guild.messages.push({
      type: 'chat',
      content: 'Live',
      from: 'foreman',
      conversationId: 42,
      createdAt: '2026-01-02T01:00:00Z',
    })
    apiMock.mockResolvedValueOnce([
      { id: 2, content: 'Missed while offline', created_at: '2026-01-02T00:30:00Z' },
    ])
    guild.isConnected = true
    await flushPromises()
    expect(apiMock).toHaveBeenLastCalledWith(
      `/api/guilds/g1/conversations/42/messages?${new URLSearchParams({ since: timestamp })}`,
    )
    expect(wrapper.text()).toContain('Cached')
    expect(wrapper.text()).toContain('Missed while offline')
    expect(wrapper.text()).toContain('Live')
    wrapper.unmount()
    vi.restoreAllMocks()
  })

  it('queues reconnect during initial loading and disables full-history loading until it settles', async () => {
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
    apiMock.mockResolvedValueOnce([])
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    const button = wrapper.get('.body button')
    expect(button.attributes('disabled')).toBeDefined()
    guild.isConnected = true
    await flushPromises()
    expect(apiMock.mock.calls.filter(([path]) => path.includes('/messages'))).toHaveLength(1)
    apiMock.mockResolvedValueOnce([
      { id: 2, content: 'Missed', created_at: '2026-01-02T00:30:00Z' },
    ])
    resolveHistory([{ id: 1, content: 'Cached', created_at: '2026-01-02T00:00:00.123456Z' }])
    await flushPromises()
    expect(apiMock).toHaveBeenLastCalledWith(
      '/api/guilds/g1/conversations/42/messages?since=2026-01-02T00%3A00%3A00.123456Z',
    )
    expect(wrapper.text()).toContain('Cached')
    expect(wrapper.text()).toContain('Missed')
    expect(button.attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('preserves cached history and offers retry when full-history loading fails', async () => {
    const guild = useGuildStore()
    guild.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    apiMock.mockResolvedValueOnce([
      { id: 1, content: 'Cached', created_at: '2026-01-02T00:00:00Z' },
    ])
    apiMock.mockResolvedValueOnce([])
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    apiMock.mockRejectedValueOnce(new Error('offline'))
    await wrapper.get('.body button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Cached')
    expect(wrapper.text()).toContain('Could not load full history')
    expect(wrapper.get('.body button').attributes('disabled')).toBeUndefined()
    apiMock.mockResolvedValueOnce([
      { id: 0, content: 'Older', created_at: '2026-01-01T00:00:00Z' },
      { id: 1, content: 'Cached', created_at: '2026-01-02T00:00:00Z' },
    ])
    await wrapper.get('.body button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Older')
    expect(wrapper.text()).toContain('Cached')
    expect(wrapper.find('.body button').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows an error note when tasks fail to load', async () => {
    const guildStore = useGuildStore()
    guildStore.currentGuild = { id: 'g1', name: 'Guild 1' }
    useConversationsStore().conversations = [{ ...CONVERSATION }]
    apiMock.mockResolvedValueOnce([])
    apiMock.mockResolvedValueOnce({ ...CONVERSATION })
    apiMock.mockRejectedValueOnce(new Error('boom'))
    const wrapper = mount(ConversationDetailPanel, { props: { id: 42 } })
    await flushPromises()
    await wrapper.get('.tasks-toggle').trigger('click')
    await flushPromises()
    expect(wrapper.find('.pane-tasks-error').exists()).toBe(true)
  })
})
