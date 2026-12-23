import { describe, expect, it, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import ConversationListRow from '../ConversationListRow.vue'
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

  it('shows live work first and folds finished trees behind a count', async () => {
    const tasks = [
      task('live', 'awaiting-review', { phase: 'execute' }, [task('live-review', 'done')]),
      task('m1', 'done', { completion_reason: 'pr_merged' }),
      task('m2', 'done', { completion_reason: 'pr_merged' }),
      task('c1', 'done', { completion_reason: 'pr_closed_unmerged' }),
    ]
    const wrapper = mount(ConversationListRow, { props: { conversation, tasks } })

    expect(wrapper.get('.task-summary').text()).toBe('1 review')
    expect(wrapper.text()).toContain('Task live')
    expect(wrapper.text()).toContain('Task live-review')
    expect(wrapper.text()).not.toContain('Task m1')
    const fold = wrapper.get('.finished-fold')
    expect(fold.text()).toContain('3 done, waiting on open issues')
    expect(fold.get('.fold-merged').text()).toBe('2 merged')

    await fold.trigger('click')
    expect(wrapper.text()).toContain('Task m1')
    expect(wrapper.findAll('.outcome-merged')).toHaveLength(2)
    expect(wrapper.get('.outcome-closed').text()).toBe('PR closed')
  })

  it('summarizes an all-done conversation and starts collapsed', () => {
    const wrapper = mount(ConversationListRow, {
      props: { conversation, tasks: [task('d1', 'done'), task('d2', 'done')] },
    })
    expect(wrapper.get('.task-summary').text()).toBe('2 done')
    expect(wrapper.find('.conversation-tasks').exists()).toBe(false)
  })
})
