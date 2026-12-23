import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import MessageAvatar from '../MessageAvatar.vue'

describe('MessageAvatar', () => {
  it.each([
    { name: ' Alice ', initial: 'A' },
    { name: '', initial: '?' },
    { name: '   ', initial: '?' },
    { name: null, initial: '?' },
  ])('uses a decorative initial for a missing avatar: $name', ({ name, initial }) => {
    const wrapper = mount(MessageAvatar, { props: { name } })
    expect(wrapper.get('.msg-avatar--placeholder').text()).toBe(initial)
    expect(wrapper.get('.msg-avatar').attributes('aria-hidden')).toBe('true')
    wrapper.unmount()
  })

  it('falls back on image error and retries when the author avatar changes', async () => {
    const wrapper = mount(MessageAvatar, {
      props: { src: 'https://example.com/alice.png', name: 'Alice' },
    })
    expect(wrapper.get('img').attributes('alt')).toBe('')
    expect(wrapper.get('img').attributes('referrerpolicy')).toBe('no-referrer')
    await wrapper.get('img').trigger('error')
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.get('.msg-avatar--placeholder').text()).toBe('A')

    await wrapper.setProps({ src: 'https://example.com/bob.png', name: 'Bob' })
    expect(wrapper.get('img').attributes('src')).toBe('https://example.com/bob.png')
    await wrapper.get('img').trigger('error')
    expect(wrapper.get('.msg-avatar--placeholder').text()).toBe('B')
    wrapper.unmount()
  })
})
