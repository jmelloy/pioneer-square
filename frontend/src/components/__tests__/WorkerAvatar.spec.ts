import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import WorkerAvatar from '../WorkerAvatar.vue'

describe('WorkerAvatar', () => {
  it('uses a decorative local portrait and retries a new ID after image failure', async () => {
    const wrapper = mount(WorkerAvatar, { props: { avatarId: 'alchemist', name: 'Rivet' } })
    expect(wrapper.get('img').attributes('src')).toBe('/avatars/workers/alchemist.webp')
    expect(wrapper.get('img').attributes('alt')).toBe('')
    await wrapper.get('img').trigger('error')
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.get('.worker-avatar').text()).toBe('R')
    expect(wrapper.get('.worker-avatar').attributes('aria-hidden')).toBe('true')

    await wrapper.setProps({ avatarId: 'courier' })
    expect(wrapper.get('img').attributes('src')).toBe('/avatars/workers/courier.webp')
    await wrapper.setProps({ avatarId: null })
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.text()).toBe('R')
  })

  it.each([undefined, null, '', 'unknown', '../alchemist', 'https://example.com/portrait.png'])(
    'falls back without requesting a missing or invalid ID: %s',
    (avatarId) => {
      const wrapper = mount(WorkerAvatar, { props: { avatarId, name: 'Rivet' } })
      expect(wrapper.find('img').exists()).toBe(false)
      expect(wrapper.text()).toBe('R')
    },
  )
})
