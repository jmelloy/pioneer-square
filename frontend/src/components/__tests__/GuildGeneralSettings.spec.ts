import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import GuildGeneralSettings from '../GuildGeneralSettings.vue'
import { useGuildStore } from '../../stores/guild'
import { useGitHubStore } from '../../stores/github'

describe('guild installation settings', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.spyOn(useGitHubStore(), 'fetchRepos').mockResolvedValue([])
  })
  afterEach(() => vi.restoreAllMocks())

  it('includes accessible repositories alongside saved guild repositories', () => {
    useGuildStore().currentGuild = {
      id: 'g1',
      primary_repo: 'team/primary',
      browse_repos: ['team/shared'],
    }
    useGitHubStore().repos = [{ full_name: 'other/not-selected' }]
    const wrapper = mount(GuildGeneralSettings)
    expect(wrapper.findAll('select option').map((option) => option.attributes('value'))).toEqual([
      '',
      'team/primary',
      'team/shared',
      'other/not-selected',
    ])
    wrapper.unmount()
  })

  it('loads choices and saves a primary repo when the guild has no selected repositories', async () => {
    useGuildStore().currentGuild = { id: 'g1', browse_repos: [] }
    const fetchRepos = vi.spyOn(useGitHubStore(), 'fetchRepos').mockImplementation(async () => {
      useGitHubStore().repos = [{ full_name: 'team/first', installation_id: '42' }]
      return useGitHubStore().repos
    })
    const updateGuild = vi.spyOn(useGuildStore(), 'updateGuild').mockResolvedValue({ id: 'g1' })
    const wrapper = mount(GuildGeneralSettings)
    await flushPromises()
    expect(fetchRepos).toHaveBeenCalledOnce()
    expect(wrapper.findAll('select option').map((option) => option.attributes('value'))).toContain(
      'team/first',
    )
    await wrapper.get('select').setValue('team/first')
    await flushPromises()
    expect(updateGuild).toHaveBeenCalledWith('g1', { primary_repo: 'team/first' })
    wrapper.unmount()
  })

  it('shows repository discovery errors and allows retry', async () => {
    useGuildStore().currentGuild = { id: 'g1' }
    const store = useGitHubStore()
    vi.mocked(store.fetchRepos)
      .mockImplementationOnce(async () => {
        store.repositoryError = 'Repository discovery failed'
        return []
      })
      .mockImplementationOnce(async () => {
        store.repositoryError = ''
        store.repos = [{ full_name: 'team/retry' }]
        return store.repos
      })
    const wrapper = mount(GuildGeneralSettings)
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('Repository discovery failed')
    await wrapper
      .findAll('button')
      .find((button) => button.text() === 'Retry')!
      .trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.findAll('select option').map((option) => option.attributes('value'))).toContain(
      'team/retry',
    )
    wrapper.unmount()
  })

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
