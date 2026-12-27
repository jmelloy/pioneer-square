import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import IssueForemanPane from '../IssueForemanPane.vue'
import { useConversationsStore } from '../../stores/conversations'
import { useGuildStore } from '../../stores/guild'
import { useUiStore } from '../../stores/ui'
import type { Conversation } from '../../types'

enableAutoUnmount(afterEach)

function conv(id: number, name: string | null, updated: string): Conversation {
  return {
    id,
    name,
    user_id: 'u1',
    discord_thread_id: null,
    status: 'active',
    created_at: updated,
    updated_at: updated,
  }
}

describe('IssueForemanPane', () => {
  let guild: ReturnType<typeof useGuildStore>
  let convs: ReturnType<typeof useConversationsStore>

  beforeEach(() => {
    setActivePinia(createPinia())
    guild = useGuildStore()
    guild.currentGuild = { id: 'g1' }
    convs = useConversationsStore()
    vi.spyOn(convs, 'fetchConversationMessages').mockResolvedValue({
      messages: [],
      has_previous: false,
    })
  })
  afterEach(() => vi.restoreAllMocks())

  function render() {
    return mount(IssueForemanPane, {
      props: {
        owner: 'o',
        repo: 'r',
        issueNumber: 15,
      },
    })
  }

  it('does not create a conversation on mount or issue selection', async () => {
    const ensure = vi.spyOn(convs, 'ensureIssueConversations').mockResolvedValue([])
    const w = render()
    await flushPromises()
    await w.setProps({ issueNumber: 16 })
    await flushPromises()
    expect(ensure).not.toHaveBeenCalled()
  })

  it('links only bound conversations, without truncation, and asks into the newest', async () => {
    const ensure = vi
      .spyOn(convs, 'ensureIssueConversations')
      .mockResolvedValue([
        conv(3, 'old', '2026-01-01T00:00:00Z'),
        conv(4, 'older', '2025-01-01T00:00:00Z'),
        conv(5, 'oldest', '2024-01-01T00:00:00Z'),
        conv(9, 'bound conversation', '2026-01-03T00:00:00Z'),
      ])
    convs.conversations = [
      conv(7, 'task conv', '2026-01-02T00:00:00Z'),
      conv(9, '[o/r#15] fresh', '2026-01-03T00:00:00Z'),
      conv(10, '[o/r#151] other issue', '2026-01-04T00:00:00Z'),
    ]
    const post = vi.spyOn(convs, 'postConversationMessage').mockResolvedValue({} as never)
    const w = render()
    await flushPromises()

    expect(ensure).not.toHaveBeenCalled()
    expect(w.find('.ifp-convs').exists()).toBe(false) // collapsed by default
    await w.find('.ifp-head').trigger('click')
    await flushPromises()
    expect(ensure).toHaveBeenCalledWith('g1', 'o/r', 15)
    expect(w.findAll('.ifp-conv-name').map((e) => e.text())).toEqual([
      '[o/r#15] fresh',
      'old',
      'older',
      'oldest',
    ])

    await w.find('textarea').setValue('status?')
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledWith('g1', 9, '[o/r#15] status?')

    const ui = useUiStore()
    const openTab = vi.spyOn(ui, 'openConversationTab')
    await w.findAll('.ifp-open')[1]!.trigger('click')
    expect(openTab).toHaveBeenCalledWith(3)
  })

  it('shows recent history from a bounded page even when the conversation is older than an hour', async () => {
    vi.spyOn(convs, 'ensureIssueConversations').mockResolvedValue([
      conv(12, 'old conversation', '2024-01-01T00:00:00Z'),
    ])
    vi.mocked(convs.fetchConversationMessages).mockResolvedValue({
      messages: [
        {
          type: 'chat',
          from: 'foreman',
          content: 'An older reply',
          created_at: '2024-01-01T00:00:00Z',
        },
      ],
      has_previous: true,
    })
    const w = render()
    await w.find('.ifp-head').trigger('click')
    await flushPromises()
    expect(convs.fetchConversationMessages).toHaveBeenCalledExactlyOnceWith('g1', 12, {
      limit: 50,
    })
    expect(w.find('.ifp-msg-text').text()).toBe('An older reply')
  })

  it('discards a previous issue lookup that finishes after switching issues', async () => {
    let resolveOld!: (value: Conversation[]) => void
    const ensure = vi.spyOn(convs, 'ensureIssueConversations')
    ensure.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveOld = resolve
      }),
    )
    ensure.mockResolvedValueOnce([conv(16, 'issue 16', '2026-01-01T00:00:00Z')])
    const w = render()
    await w.find('.ifp-head').trigger('click')
    await w.setProps({ issueNumber: 16 })
    await flushPromises()
    expect(ensure).toHaveBeenCalledTimes(1)
    expect(w.find('.ifp-head').attributes('aria-expanded')).toBe('false')
    await w.find('.ifp-head').trigger('click')
    await flushPromises()
    resolveOld([conv(15, 'issue 15', '2026-01-01T00:00:00Z')])
    await flushPromises()
    expect(ensure).toHaveBeenLastCalledWith('g1', 'o/r', 16)
    expect(w.findAll('.ifp-conv-name').map((e) => e.text())).toEqual(['issue 16'])
  })

  it('shows lookup failures and does not send an unbound message', async () => {
    vi.spyOn(convs, 'ensureIssueConversations').mockRejectedValue(new Error('Lookup failed'))
    const post = vi.spyOn(convs, 'postConversationMessage')
    const sendWs = vi.spyOn(guild, 'sendMessage')
    const w = render()
    await w.find('.ifp-head').trigger('click')
    await flushPromises()
    expect(w.find('.ifp-error').text()).toBe('Lookup failed')
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(post).not.toHaveBeenCalled()
    expect(sendWs).not.toHaveBeenCalled()
  })

  it('creates on typing and shares the pending request with send', async () => {
    let resolve!: (value: Conversation[]) => void
    const ensure = vi.spyOn(convs, 'ensureIssueConversations').mockReturnValue(
      new Promise((done) => {
        resolve = done
      }),
    )
    const post = vi.spyOn(convs, 'postConversationMessage').mockResolvedValue({} as never)
    const w = render()
    await w.find('textarea').setValue('status?')
    expect(ensure).toHaveBeenCalledExactlyOnceWith('g1', 'o/r', 15)
    await w.find('form').trigger('submit')
    expect(post).not.toHaveBeenCalled()
    resolve([conv(12, 'issue conversation', '2026-01-01T00:00:00Z')])
    await flushPromises()
    expect(ensure).toHaveBeenCalledTimes(1)
    expect(post).toHaveBeenCalledWith('g1', 12, '[o/r#15] status?')
    expect(w.find('.ifp-head').attributes('aria-expanded')).toBe('false')
  })

  it('creates on sending the default prompt without expanding or typing', async () => {
    const ensure = vi
      .spyOn(convs, 'ensureIssueConversations')
      .mockResolvedValue([conv(12, 'issue conversation', '2026-01-01T00:00:00Z')])
    const post = vi.spyOn(convs, 'postConversationMessage').mockResolvedValue({} as never)
    const w = render()
    await flushPromises()
    expect(ensure).not.toHaveBeenCalled()
    expect(w.find('.ifp-send').attributes('disabled')).toBeUndefined()
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(ensure).toHaveBeenCalledExactlyOnceWith('g1', 'o/r', 15)
    expect(post).toHaveBeenCalledWith('g1', 12, '[o/r#15] Ask Foreman')
  })

  it('sends into the newly bound conversation instead of creating an unbound WS chat', async () => {
    vi.spyOn(convs, 'ensureIssueConversations').mockResolvedValue([
      conv(12, 'new issue conversation', '2026-01-01T00:00:00Z'),
    ])
    const post = vi.spyOn(convs, 'postConversationMessage').mockResolvedValue({} as never)
    const sendWs = vi.spyOn(guild, 'sendMessage')
    const w = render()
    await flushPromises()

    expect((w.find('textarea').element as HTMLTextAreaElement).value).toBe('Ask Foreman')
    expect(w.find('.ifp-send').text()).toBe('Ask Foreman')
    await w.find('textarea').setValue('kick off')
    await w.find('form').trigger('submit')
    await flushPromises()
    expect(post).toHaveBeenCalledWith('g1', 12, '[o/r#15] kick off')
    expect(sendWs).not.toHaveBeenCalled()
  })
})
