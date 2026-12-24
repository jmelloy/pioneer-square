import { beforeEach, describe, expect, it } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { mount } from '@vue/test-utils'
import ChatTab from '../chat-pane/ChatTab.vue'
import { useGuildStore } from '../../stores/guild'
import { useUiStore } from '../../stores/ui'

describe('ChatTab conversation isolation', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it('renders unscoped messages and only the top-level comment of each conversation', async () => {
    const guild = useGuildStore()
    guild.messages = [
      { type: 'chat', from: 'system', content: 'Guild announcement' },
      { type: 'chat', from: 'user', content: 'Conversation question', conversationId: 42 },
      { type: 'chat', from: 'foreman', content: 'Conversation answer', conversationId: 42 },
      { type: 'chat', from: 'foreman', content: 'Another conversation', conversationId: 43 },
    ]
    const wrapper = mount(ChatTab)
    expect(wrapper.text()).toContain('Guild announcement')
    expect(wrapper.text()).toContain('Conversation question')
    expect(wrapper.text()).toContain('Another conversation')
    expect(wrapper.text()).not.toContain('Conversation answer')
    expect(guild.messages).toHaveLength(4)
    expect(wrapper.findAll('.conversation-link')).toHaveLength(2)

    await wrapper.find('.conversation-link').trigger('click')
    expect(useUiStore().activeTab).toBe('conversation-42')

    guild.messages.push({
      type: 'chat',
      from: 'foreman',
      content: 'Live reply',
      conversationId: 42,
    })
    await wrapper.vm.$nextTick()
    expect(wrapper.text()).not.toContain('Live reply')
    wrapper.unmount()
  })

  it('uses the local portrait for Foreman replies and grouped tool calls only', () => {
    useGuildStore().messages = [
      { type: 'chat', from: 'foreman', content: 'Checking now' },
      { type: 'chat', from: 'foreman', role: 'tool_use', toolName: 'list_tasks', content: '' },
      { type: 'chat', from: 'user', authorName: 'Foreman', content: 'Hello' },
    ]
    const wrapper = mount(ChatTab)
    expect(wrapper.findAll('img.foreman-avatar')).toHaveLength(2)
    expect(wrapper.get('.msg-tool img').attributes('src')).toContain('foreman.jpg')
    expect(wrapper.get('.from-user .msg-avatar--placeholder').text()).toBe('F')
  })

  it('uses backend author fields for Foreman messages', () => {
    useGuildStore().messages = [
      {
        type: 'chat',
        from: 'foreman',
        content: 'Checking now',
        authorName: 'Backend Foreman',
        authorAvatar: 'https://pioneer.example/assets/foreman.jpg',
      },
    ]
    const wrapper = mount(ChatTab)
    expect(wrapper.get('.msg-from').text()).toBe('Backend Foreman')
    expect(wrapper.get('img.foreman-avatar').attributes('src')).toBe(
      'https://pioneer.example/assets/foreman.jpg',
    )
    wrapper.unmount()
  })

  it('shows the GitHub activity producer and avatar instead of the generic sender', () => {
    useGuildStore().messages = [
      {
        type: 'chat',
        from: 'github',
        source: 'github',
        content: 'pytest: success',
        authorName: 'GitHub Actions',
        authorAvatar: 'https://avatars.githubusercontent.com/in/15368?v=4',
      },
    ]
    const wrapper = mount(ChatTab)
    expect(wrapper.get('.msg-from').text()).toBe('GitHub Actions')
    expect(wrapper.get('img.msg-avatar').attributes('src')).toBe(
      'https://avatars.githubusercontent.com/in/15368?v=4',
    )
    wrapper.unmount()
  })

  it('shows the author name and avatar, falling back to an initial', async () => {
    useGuildStore().messages = [
      {
        type: 'chat',
        from: 'user',
        content: 'hi',
        authorName: 'octocat',
        authorAvatar: 'https://avatars.githubusercontent.com/u/1?v=4',
      },
      { type: 'chat', from: 'user', content: 'yo', source: 'discord', authorName: 'wumpus' },
    ]
    const wrapper = mount(ChatTab)
    expect(wrapper.text()).toContain('octocat')
    expect(wrapper.text()).toContain('wumpus')
    const img = wrapper.find('img.msg-avatar')
    expect(img.attributes('src')).toBe('https://avatars.githubusercontent.com/u/1?v=4')
    expect(wrapper.find('.msg-avatar--placeholder').text()).toBe('W')

    await img.trigger('error')
    expect(wrapper.findAll('.msg-avatar--placeholder').map((el) => el.text())).toEqual(['O', 'W'])
    wrapper.unmount()
  })
})
