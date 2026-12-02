import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import GuildProjectsSettings from '../GuildProjectsSettings.vue'
import { useGitHubStore } from '../../stores/github'
import { useGuildStore } from '../../stores/guild'

enableAutoUnmount(afterEach)

describe('GuildProjectsSettings', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    localStorage.clear()
  })
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.setItem('gh_token', 'tok')
    useGuildStore().currentGuild = { id: 'g1', browse_repos: ['team/factory', 'team/engine'] }
    const store = useGitHubStore()
    store.token = 'tok'
    vi.spyOn(store, 'fetchRepos').mockImplementation(async () => {
      store.repositoryError = ''
      store.repos = ['team/factory', 'team/engine', 'acme/site'].map(
        (full_name) => ({ full_name }) as never,
      )
      return store.repos
    })
  })

  it('edits and saves the repository list', async () => {
    const fetchMock = vi.fn(async (_u: string, init: RequestInit) =>
      Response.json({ browse_repos: JSON.parse(init.body as string).repos }),
    )
    vi.stubGlobal('fetch', fetchMock)
    const w = mount(GuildProjectsSettings)
    await flushPromises()
    await w.find('[aria-label="Add acme/site"]').trigger('click')
    await w.find('[aria-label="Remove team/engine"]').trigger('click')
    await w
      .findAll('button')
      .find((b) => b.text() === 'Save repositories')!
      .trigger('click')
    await flushPromises()
    expect(fetchMock.mock.calls[0]![0]).toContain('/api/guilds/g1/browse-repos')
    expect(useGitHubStore().selectedRepos).toEqual(['team/factory', 'acme/site'])
  })

  it('shows repository installation mappings without a browser GitHub token', async () => {
    const store = useGitHubStore()
    store.token = ''
    store.repos = [
      { full_name: 'acme/site', installation_id: '99' },
      { full_name: 'team/engine', installation_id: '42' },
      { full_name: 'team/other', installation_id: '42' },
    ]
    const w = mount(GuildProjectsSettings)
    const catalog = w.find('[aria-label="Available repositories"]')
    expect(catalog.findAll('summary').map((summary) => summary.text())).toEqual([
      'App installation 99 (1)',
      'acme (1)',
      'App installation 42 (1)',
      'team (1)',
    ])
    expect(catalog.text()).toContain('Available to add (2)')
    expect(catalog.text()).toContain('GitHub grants access to 3 non-archived repositories')
    expect(catalog.find('[aria-label="Add team/engine"]').exists()).toBe(false)
    expect(catalog.find('details').attributes('open')).toBeUndefined()
    expect(w.find('[aria-label="Repository selection"]').exists()).toBe(true)
  })

  it('cancels additions and removals without persisting', async () => {
    const save = vi.spyOn(useGitHubStore(), 'setSelectedRepos')
    const w = mount(GuildProjectsSettings)
    await flushPromises()
    await w.find('[aria-label="Add acme/site"]').trigger('click')
    await w.find('[aria-label="Remove team/engine"]').trigger('click')
    await w
      .findAll('button')
      .find((b) => b.text() === 'Cancel')!
      .trigger('click')
    expect(w.find('[aria-label="Selected repositories"]').text()).toContain('team/engine')
    expect(w.find('[aria-label="Selected repositories"]').text()).not.toContain('acme/site')
    expect(save).not.toHaveBeenCalled()
    expect(
      w
        .findAll('button')
        .find((b) => b.text() === 'Save repositories')!
        .attributes('disabled'),
    ).toBeDefined()
  })

  it('searches the entire catalog and adds a result with the keyboard', async () => {
    const store = useGitHubStore()
    store.repos = Array.from({ length: 160 }, (_, i) => ({ full_name: `team/repo-${i}` }) as never)
    const w = mount(GuildProjectsSettings)
    expect(w.findAll('[aria-label="Available repositories"] li')).toHaveLength(160)
    expect(w.text()).toContain('Available to add (160)')
    const search = w.find('[aria-label="Search GitHub repositories"]')
    await search.setValue('REPO-159')
    expect(w.findAll('[aria-label="Available repositories"] li')).toHaveLength(1)
    expect(
      w
        .findAll('[aria-label="Available repositories"] details')
        .every((branch) => branch.attributes('open') !== undefined),
    ).toBe(true)
    await search.trigger('keydown.enter')
    expect(w.find('[aria-label="Remove team/repo-159"]').exists()).toBe(true)
    expect(store.selectedRepos).not.toContain('team/repo-159')
  })

  it('shows loading and catalog errors with retry', async () => {
    const store = useGitHubStore()
    let finish!: () => void
    vi.mocked(store.fetchRepos).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = () => {
            store.repositoryError = 'GitHub rate limit exceeded'
            resolve([])
          }
        }),
    )
    const w = mount(GuildProjectsSettings)
    await flushPromises()
    expect(w.find('[role="status"]').text()).toBe('Loading repositories…')
    finish()
    await flushPromises()
    expect(w.find('[role="alert"]').text()).toContain('GitHub rate limit exceeded')
    await w
      .findAll('button')
      .find((b) => b.text() === 'Retry')!
      .trigger('click')
    await flushPromises()
    expect(w.find('[role="alert"]').exists()).toBe(false)
    expect(w.find('[aria-label="Add acme/site"]').exists()).toBe(true)
  })

  it('disables edits during persistence and confirms success', async () => {
    let finish!: () => void
    vi.stubGlobal(
      'fetch',
      vi.fn(
        () =>
          new Promise((resolve) => {
            finish = () => resolve(Response.json({ browse_repos: ['team/factory'] }))
          }),
      ),
    )
    const w = mount(GuildProjectsSettings)
    await flushPromises()
    await w.find('[aria-label="Remove team/engine"]').trigger('click')
    await w
      .findAll('button')
      .find((b) => b.text() === 'Save repositories')!
      .trigger('click')
    expect(w.find('fieldset').attributes('disabled')).toBeDefined()
    expect(w.text()).toContain('Saving…')
    finish()
    await flushPromises()
    expect(w.find('fieldset').attributes('disabled')).toBeUndefined()
    expect(w.find('[role="status"]').text()).toBe('Repositories saved.')
  })

  it('saves an empty browsing list without changing the primary repo', async () => {
    useGuildStore().currentGuild!.primary_repo = 'team/factory'
    const fetchMock = vi.fn(async () => Response.json({ browse_repos: [] }))
    vi.stubGlobal('fetch', fetchMock)
    const w = mount(GuildProjectsSettings)
    await flushPromises()
    await w.find('[aria-label="Remove team/factory"]').trigger('click')
    await w.find('[aria-label="Remove team/engine"]').trigger('click')
    expect(w.find('[aria-label="Selected repositories"]').text()).toContain('search below')
    expect(w.find('.primary-override').text()).toContain('always listed')
    await w
      .findAll('button')
      .find((b) => b.text() === 'Save repositories')!
      .trigger('click')
    await flushPromises()
    expect(useGitHubStore().selectedRepos).toEqual([])
    expect(useGuildStore().currentGuild!.primary_repo).toBe('team/factory')
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining('/api/guilds/g1/browse-repos'),
      expect.objectContaining({ body: JSON.stringify({ repos: [] }) }),
    )
  })

  it('shows a save error and keeps the stored list', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => Response.json({ detail: 'requires owner, member' }, { status: 403 })),
    )
    const w = mount(GuildProjectsSettings)
    await flushPromises()
    await w.find('[aria-label="Remove team/engine"]').trigger('click')
    await w
      .findAll('button')
      .find((b) => b.text() === 'Save repositories')!
      .trigger('click')
    await flushPromises()
    expect(w.find('[role="alert"]').text()).toContain('owner, member')
    expect(useGitHubStore().selectedRepos).toEqual(['team/factory', 'team/engine'])
  })

  it('fetches projects via the backend and links one', async () => {
    const urls: string[] = []
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      const url = String(input)
      urls.push(url)
      if (url.endsWith('/github-projects'))
        return Response.json([
          { id: '7', name: 'Roadmap', url: 'https://x/7', kind: 'v2', owner: 'team' },
        ])
      if (init?.method === 'PUT')
        return Response.json({ browse_projects: JSON.parse(init.body as string).projects })
      return Response.json([])
    })
    vi.stubGlobal('fetch', fetchMock)
    const w = mount(GuildProjectsSettings)
    await flushPromises()
    await w
      .findAll('button')
      .find((b) => b.text() === 'Find GitHub projects')!
      .trigger('click')
    await flushPromises()
    expect(urls).toContain('/api/guilds/g1/github-projects')
    expect(urls.every((url) => !url.includes('api.github.com'))).toBe(true)
    await w.find('[aria-label="Link Roadmap"]').trigger('click')
    await w
      .findAll('button')
      .find((b) => b.text() === 'Save projects')!
      .trigger('click')
    await flushPromises()
    expect(useGitHubStore().linkedProjects.map((p) => p.name)).toEqual(['Roadmap'])
  })
})
