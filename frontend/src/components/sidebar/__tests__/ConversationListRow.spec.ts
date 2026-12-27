import { describe, expect, it, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import ConversationListRow from '../ConversationListRow.vue'
import { useUiStore } from '../../../stores/ui'
import type { Conversation, TaskTreeNode } from '../../../types'

const conversation = {
  id: 1,
  user_id: null,
  discord_thread_id: null,
  name: 'Pool purchase',
  status: 'active',
  created_at: '2026-02-27T00:00:00Z',
  updated_at: '2026-02-27T00:00:00Z',
} as Conversation

const task = (
  id: string,
  state: string,
  extra: Partial<TaskTreeNode> = {},
  children: TaskTreeNode[] = [],
): TaskTreeNode => ({ id, name: `Task ${id}`, state, children, ...extra }) as TaskTreeNode

describe('ConversationListRow', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it('summarizes the most urgent task and opens the conversation on click or Enter', async () => {
    const tasks = [
      task('live', 'awaiting-review', { phase: 'execute' }, [task('live-review', 'done')]),
      task('m1', 'done'),
    ]
    const wrapper = mount(ConversationListRow, { props: { conversation, tasks } })
    const ui = useUiStore()

    expect(wrapper.get('.task-summary').text()).toBe('1 review')
    expect(wrapper.text()).not.toContain('Task live')
    await wrapper.get('.conversation-row').trigger('click')
    expect(ui.activeTab).toBe('conversation-1')

    ui.activeTab = 'factory'
    await wrapper.get('.conversation-row').trigger('keydown', { key: 'Enter' })
    expect(ui.activeTab).toBe('conversation-1')
  })

  it('summarizes an all-done conversation', () => {
    const wrapper = mount(ConversationListRow, {
      props: { conversation, tasks: [task('d1', 'done'), task('d2', 'done')] },
    })
    expect(wrapper.get('.task-summary').text()).toBe('2 done')
  })
})
