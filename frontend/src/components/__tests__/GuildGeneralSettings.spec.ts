import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import GuildGeneralSettings from '../GuildGeneralSettings.vue'
import { useGuildStore } from '../../stores/guild'

describe('guild installation settings', () => {
  beforeEach(() => setActivePinia(createPinia()))
  afterEach(() => vi.restoreAllMocks())

  it('loads legacy IDs and saves multiple IDs or clears them', async () => {
    useGuildStore().currentGuild = { id: 'g1', github_app_installation_id: '42' }
    const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(
      async (_url, init) =>
        new Response(
          JSON.stringify({
            github_app_installation_ids: JSON.parse(String(init?.body)).installation_ids,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
    )
    const wrapper = mount(GuildGeneralSettings)
    await flushPromises()
    const input = wrapper.get('input[placeholder="Installation IDs, separated by commas"]')
    expect(input.element).toHaveProperty('value', '42')
    await input.setValue('42, 99')
    await input.trigger('keydown.enter')
    await flushPromises()
    expect(fetch).toHaveBeenLastCalledWith(
      expect.stringContaining('/guilds/g1/github-app-installations'),
      expect.objectContaining({ body: JSON.stringify({ installation_ids: ['42', '99'] }) }),
    )
    expect(input.element).toHaveProperty('value', '42, 99')
    await input.setValue('')
    await input.trigger('keydown.enter')
    await flushPromises()
    expect(fetch).toHaveBeenLastCalledWith(
      expect.anything(),
      expect.objectContaining({ body: JSON.stringify({ installation_ids: [] }) }),
    )
    wrapper.unmount()
  })
})
