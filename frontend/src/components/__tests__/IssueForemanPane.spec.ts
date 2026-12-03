import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import IssueForemanPane from '../IssueForemanPane.vue'
import { useConversationsStore } from '../../stores/conversations'
import { useGuildStore } from '../../stores/guild'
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
    vi.spyOn(convs, 'fetchConversationMessages').mockResolvedValue([])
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

    expect(ensure).toHaveBeenCalledWith('g1', 'o/r', 15)
    expect(w.find('.ifp-convs').exists()).toBe(false) // collapsed by default
    await w.find('.ifp-head').trigger('click')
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
