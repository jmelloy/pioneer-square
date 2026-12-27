import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { mount } from '@vue/test-utils'
import ChatPane from '../ChatPane.vue'

function mockWidth(narrow: boolean) {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: narrow, media: query }))
}

describe('ChatPane', () => {
  beforeEach(() => setActivePinia(createPinia()))
  afterEach(() => vi.unstubAllGlobals())

  it('minimizes from the header on wide screens', async () => {
    mockWidth(false)
    const wrapper = mount(ChatPane, { shallow: true })
    await wrapper.get('.chat-header').trigger('click')
    expect(wrapper.classes()).toContain('minimized')
  })

  it('stays open on phones, where the pane is a full-screen tab', async () => {
    mockWidth(true)
    const wrapper = mount(ChatPane, { shallow: true })
    await wrapper.get('.chat-header').trigger('click')
    expect(wrapper.classes()).not.toContain('minimized')
  })
})
