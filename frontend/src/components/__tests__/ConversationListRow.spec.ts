import { beforeEach, describe, expect, it } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { mount } from '@vue/test-utils'
import ConversationListRow from '../sidebar/ConversationListRow.vue'
import type { Conversation, TaskState } from '../../types'

const CONVERSATION: Conversation = {
  id: 1,
  user_id: null,
  discord_thread_id: null,
  name: 'Fix CI pipeline',
  status: 'active',
  created_at: '2025-07-01T00:00:00Z',
  updated_at: '2025-07-01T00:00:00Z',
}

describe('ConversationListRow', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  it.each<TaskState>([
    'pending',
    'planning',
    'working',
    'awaiting-review',
    'done',
    'failed',
    'followup',
    'cancelled',
  ])('pulses only for working tasks: %s', (state) => {
    const wrapper = mount(ConversationListRow, {
      props: {
        conversation: CONVERSATION,
        tasks: [{ id: 't-1', state, children: [] }],
      },
    })
    expect(wrapper.find('.conversation-dot').classes().includes('dot-working')).toBe(
      state === 'working',
    )
  })

  it('does not pulse without tasks', () => {
    const wrapper = mount(ConversationListRow, { props: { conversation: CONVERSATION } })
    expect(wrapper.find('.conversation-dot').classes()).not.toContain('dot-working')
  })

  it('updates the pulse when nested work starts and stops', async () => {
    const wrapper = mount(ConversationListRow, {
      props: {
        conversation: CONVERSATION,
        tasks: [{ id: 'parent', state: 'pending', children: [] }],
      },
    })
    await wrapper.setProps({
      tasks: [
        {
          id: 'parent',
          state: 'pending',
          children: [{ id: 'child', state: 'working', children: [] }],
        },
      ],
    })
    expect(wrapper.find('.conversation-dot').classes()).toContain('dot-working')

    await wrapper.setProps({
      tasks: [
        {
          id: 'parent',
          state: 'pending',
          children: [{ id: 'child', state: 'awaiting-review', children: [] }],
        },
      ],
    })
    expect(wrapper.find('.conversation-dot').classes()).not.toContain('dot-working')
  })

  it('renders conversation name', () => {
    const wrapper = mount(ConversationListRow, { props: { conversation: CONVERSATION } })
    expect(wrapper.text()).toContain('Fix CI pipeline')
  })

  it('renders conversation id when name is null', () => {
    const noNameConversation = { ...CONVERSATION, name: null }
    const wrapper = mount(ConversationListRow, { props: { conversation: noNameConversation } })
    expect(wrapper.text()).toContain('1')
  })

  it('shows active state with only an accessible dot', () => {
    const wrapper = mount(ConversationListRow, { props: { conversation: CONVERSATION } })
    expect(wrapper.find('.status-pill').exists()).toBe(false)
    const dot = wrapper.find('.conversation-dot')
    expect(dot.classes()).toContain('dot-active')
    expect(dot.attributes('role')).toBe('img')
    expect(dot.attributes('aria-label')).toBe('active')
  })

  it('keeps the full conversation title in a hover tooltip', () => {
    const name = 'A long conversation title that should stay on one line in the sidebar'
    const wrapper = mount(ConversationListRow, {
      props: { conversation: { ...CONVERSATION, name } },
    })
    expect(wrapper.find('.conversation-name').attributes('title')).toBe(name)
  })

  it('renders archived status', () => {
    const archivedConversation = { ...CONVERSATION, status: 'archived' as const }
    const wrapper = mount(ConversationListRow, { props: { conversation: archivedConversation } })
    const pill = wrapper.find('.status-pill')
    expect(pill.classes()).toContain('status-archived')
  })

  it('applies selected class when conversation is selected in UI store', async () => {
    const { useUiStore } = await import('../../stores/ui')
    const uiStore = useUiStore()
    uiStore.selectConversation(1)

    const wrapper = mount(ConversationListRow, { props: { conversation: CONVERSATION } })
    expect(wrapper.find('.conversation-row').classes()).toContain('selected')
  })
})
