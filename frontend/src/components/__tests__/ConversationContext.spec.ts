import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import ConversationContext from '../chat-pane/ConversationContext.vue'
import { useConversationsStore } from '../../stores/conversations'
import { useGuildStore } from '../../stores/guild'
import { useTasksStore } from '../../stores/tasks'
import { useUiStore } from '../../stores/ui'
import { api } from '../../utils/api'
import type { Task } from '../../types'

vi.mock('../../utils/api', async () => {
  const actual = await vi.importActual<typeof import('../../utils/api')>('../../utils/api')
  return { ...actual, api: vi.fn() }
})

let messages: unknown[] = []

describe('ConversationContext', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    messages = []
    vi.mocked(api).mockReset()
    vi.mocked(api).mockImplementation(async (url: string) =>
      url.endsWith('/messages') ? messages : { tokens: 90_000, budget: 120_000 },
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
  })
})
