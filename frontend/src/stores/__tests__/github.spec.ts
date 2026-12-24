import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useGitHubStore } from '../github'
import { useGuildStore } from '../guild'
import { useAuthStore } from '../auth'

describe('useGitHubStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    useGuildStore().currentGuild = { id: 'g1' }
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('excludes archived repos from fetched choices without removing existing selections', async () => {
    const active = { full_name: 'dnsid-ai/server', archived: false }
    const archived = { full_name: 'dnsid-ai/old-server', archived: true }
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json([active, archived])))
    const store = useGitHubStore()
    store.token = 'test-token'
    useGuildStore().currentGuild = { id: 'g1', browse_repos: [archived.full_name] }

    expect(await store.fetchRepos()).toEqual([active])
    expect(store.repos).toEqual([active])
    expect(store.selectedRepos).toEqual([archived.full_name])
  })

  it('reports direct GitHub SSO failures in persistent authorization state', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response('', {
          status: 403,
          headers: { 'X-GitHub-SSO': 'required; url=https://github.com/orgs/example/sso' },
        }),
      ),
    )
    const store = useGitHubStore()
    store.token = 'token'

    await expect(store.fetchSubIssues('example/repo', 1)).rejects.toThrow('SSO')
    expect(useAuthStore().githubAuthorization?.authorizationUrl).toBe(
      'https://github.com/orgs/example/sso',
    )
  })

  it('reports backend GitHub authorization failures without invalidating the app session', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        Response.json(
          {
            detail: { code: 'github_reconnect_required', message: 'Reconnect GitHub.' },
          },
          { status: 401 },
        ),
      ),
    )
    const auth = useAuthStore()
    auth.loginToken = 'app-session'

    await expect(useGitHubStore().fetchIssueDetail('example', 'repo', 1)).rejects.toThrow(
      'Reconnect GitHub.',
    )
    expect(auth.githubAuthorization?.code).toBe('github_reconnect_required')
    expect(auth.loginToken).toBe('app-session')
  })

  it('does not mistake an app-session 401 for a GitHub authorization failure', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        Response.json(
          {
            detail: 'Invalid session',
          },
          { status: 401 },
        ),
      ),
    )
    await expect(useGitHubStore().fetchIssueDetail('example', 'repo', 1)).rejects.toThrow(
      'Invalid session',
    )
    expect(useAuthStore().githubAuthorization).toBeNull()
  })

  it.each([
    ['g1', '/api/issues/example/repo/1?guild_id=g1'],
    ['guild/with space', '/api/issues/example/repo/1?guild_id=guild%2Fwith%20space'],
    [null, '/api/issues/example/repo/1'],
  ])('fetches issue details with current guild %s', async (guildId, url) => {
    const data = { issue: { number: 1 }, comments: [] }
    const fetchMock = vi.fn().mockResolvedValue(Response.json(data))
    vi.stubGlobal('fetch', fetchMock)
    const store = useGitHubStore()
    useGuildStore().currentGuild = guildId ? { id: guildId } : null

    expect(await store.fetchIssueDetail('example', 'repo', 1)).toEqual(data)
    expect(fetchMock).toHaveBeenCalledOnce()
    expect(fetchMock.mock.calls[0]![0]).toBe(url)
  })

  describe('fetchIssues', () => {
    const gh = (id: number) => ({
      id,
      number: id,
      title: `#${id}`,
      labels: [],
      created_at: '2026-01-01',
    })
    const page = (id: number, has_more = false, offset = 0) => ({
      issues: [gh(id)],
      has_more,
      offset,
      limit: 50,
    })
    function deferred() {
      let resolve!: (r: Response) => void
      return { promise: new Promise<Response>((r) => (resolve = r)), resolve }
    }

    it('ignores a slower, older request that resolves after a newer one', async () => {
      const slow = deferred()
      const fetchMock = vi
        .fn()
        .mockReturnValueOnce(slow.promise)
        .mockResolvedValueOnce(Response.json(page(2)))
      vi.stubGlobal('fetch', fetchMock)
      const store = useGitHubStore()
      store.token = 't'
      const old = store.fetchIssues(['team/old'])
      await store.fetchIssues(['team/new'])
      slow.resolve(Response.json(page(1)))
      expect(await old).toEqual([])
      expect(store.issues.map((i) => i.repo)).toEqual(['team/new'])
      expect(store.loading).toBe(false)
    })

    it('clears issues for an empty list and drops in-flight results', async () => {
      const slow = deferred()
      vi.stubGlobal('fetch', vi.fn().mockReturnValue(slow.promise))
      const store = useGitHubStore()
      store.token = 't'
      store.issues = [{ ...gh(9), repo: 'team/x' } as never]
      const pending = store.fetchIssues(['team/x'])
      await store.fetchIssues([])
      expect(store.issues).toEqual([])
      slow.resolve(Response.json(page(1)))
      await pending
      expect(store.issues).toEqual([])
    })

    it('uses the backend list endpoint instead of calling GitHub', async () => {
      const fetchMock = vi.fn().mockResolvedValue(Response.json(page(1)))
      vi.stubGlobal('fetch', fetchMock)
      const store = useGitHubStore()
      store.token = 't'
      useAuthStore().loginToken = 'backend-session'
      await store.fetchIssues(['team/a'], false, 'closed')
      expect(fetchMock).toHaveBeenCalledOnce()
      expect(fetchMock).toHaveBeenCalledWith(
        '/api/issues/team/a?guild_id=g1&kind=issues&state=closed&limit=100&offset=0',
        {
          headers: { Authorization: 'Bearer backend-session' },
        },
      )
      expect(store.issues[0]?.repo).toBe('team/a')
    })

    it('defaults to open and loads another bounded page only when asked', async () => {
      const fetchMock = vi
        .fn()
        .mockResolvedValueOnce(Response.json(page(1, true)))
        .mockResolvedValueOnce(Response.json(page(2, false, 1)))
      vi.stubGlobal('fetch', fetchMock)
      const store = useGitHubStore()
      store.token = 't'
      await store.fetchIssues(['team/a'])
      expect(fetchMock).toHaveBeenCalledOnce()
      expect(fetchMock.mock.calls[0]![0]).toBe(
        '/api/issues/team/a?guild_id=g1&kind=issues&state=open&limit=100&offset=0',
      )
      expect(store.issuePages['team/a']).toEqual({ offset: 1, has_more: true })
      await store.fetchIssues(['team/a'], false, 'open', true)
      expect(fetchMock.mock.calls[1]![0]).toBe(
        '/api/issues/team/a?guild_id=g1&kind=issues&state=open&limit=100&offset=1',
      )
      expect(store.issues.map((issue) => issue.id)).toEqual([1, 2])
      expect(store.issuePages['team/a']?.has_more).toBe(false)
    })

    it('requests pull requests separately and ignores an older issue response', async () => {
      const slow = deferred()
      const fetchMock = vi
        .fn()
        .mockReturnValueOnce(slow.promise)
        .mockResolvedValueOnce(
          Response.json({
            ...page(2),
            issues: [{ ...gh(2), pull_request: {} }],
          }),
        )
      vi.stubGlobal('fetch', fetchMock)
      const store = useGitHubStore()
      store.token = 't'
      const pending = store.fetchIssues(['team/a'])
      await store.fetchIssues(['team/a'], false, 'open', false, 'pulls')
      expect(fetchMock.mock.calls[1]![0]).toContain('kind=pulls')
      slow.resolve(Response.json(page(1)))
      await pending
      expect(store.issues.map((issue) => issue.number)).toEqual([2])
    })

    it('loads counts without fetching full lists', async () => {
      const counts = {
        open: 4,
        closed: 6,
        all: 10,
        issues: { open: 3, closed: 5, all: 8 },
        pulls: { open: 1, closed: 1, all: 2 },
      }
      const fetchMock = vi.fn().mockResolvedValue(Response.json(counts))
      vi.stubGlobal('fetch', fetchMock)
      const store = useGitHubStore()
      store.token = 't'
      await store.fetchIssueCounts(['team/a'])
      expect(fetchMock).toHaveBeenCalledOnce()
      expect(fetchMock.mock.calls[0]![0]).toBe('/api/issues/team/a/counts?guild_id=g1')
      expect(store.issueCounts['team/a']).toEqual(counts)
      expect(store.issues).toEqual([])
    })

    it.each([
      [403, 'GitHub denied access to team/a (403).'],
      [404, 'team/a was not found or is not accessible (404).'],
      [429, 'GitHub rate limit reached for team/a; retry in a few minutes.'],
    ])('surfaces %i failures while keeping other repos', async (status, message) => {
      vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string) =>
          url.includes('team/a')
            ? Response.json({ detail: message }, { status })
            : Response.json(page(1)),
        ),
      )
      const store = useGitHubStore()
      store.token = 't'
      await store.fetchIssues(['team/a', 'team/b'])
      expect(store.error).toContain(message)
      expect(store.issues.map((i) => i.repo)).toEqual(['team/b'])
      // A later successful refresh clears the error.
      await store.fetchIssues(['team/b'])
      expect(store.error).toBe('')
    })
  })

  it('lists repositories through the backend using only the login token', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(Response.json([{ full_name: 'o/last', installation_id: '99' }]))
    vi.stubGlobal('fetch', fetchMock)
    useGuildStore().currentGuild = { id: 'g1' }
    useAuthStore().loginToken = 'backend-session'
    const store = useGitHubStore()
    store.token = ''
    expect(await store.fetchRepos()).toEqual([{ full_name: 'o/last', installation_id: '99' }])
    expect(fetchMock).toHaveBeenCalledWith('/api/guilds/g1/repositories', {
      headers: { Authorization: 'Bearer backend-session' },
    })
  })

  it('clears the catalog on guild changes and ignores old responses', async () => {
    let finish!: (r: Response) => void
    vi.stubGlobal(
      'fetch',
      vi.fn(
        () =>
          new Promise<Response>((resolve) => {
            finish = resolve
          }),
      ),
    )
    const guild = useGuildStore()
    guild.currentGuild = { id: 'a' }
    const store = useGitHubStore()
    const pending = store.fetchRepos()
    guild.currentGuild = { id: 'b' }
    finish(Response.json([{ full_name: 'private/old-guild' }]))
    expect(await pending).toEqual([])
    expect(store.repos).toEqual([])
  })

  it('reports repository listing failures instead of an empty list', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('{}', { status: 403 })))
    const store = useGitHubStore()
    useGuildStore().currentGuild = { id: 'g1' }
    expect(await store.fetchRepos()).toEqual([])
    expect(store.repositoryError).toBeTruthy()
    expect(store.error).toBe('')
  })

  it('discovers projects through the guild backend endpoint', async () => {
    const projects = [{ id: 'p1', name: 'Roadmap', owner: 'team', kind: 'v2', url: 'https://x/1' }]
    const fetchMock = vi.fn().mockResolvedValue(Response.json(projects))
    vi.stubGlobal('fetch', fetchMock)
    useGuildStore().currentGuild = { id: 'g1' }
    useAuthStore().loginToken = 'session'
    expect(await useGitHubStore().fetchAvailableProjects()).toEqual(projects)
    expect(fetchMock).toHaveBeenCalledWith('/api/guilds/g1/github-projects', {
      headers: { Authorization: 'Bearer session' },
    })
  })

  it('scopes the browsing list to the current guild', () => {
    const store = useGitHubStore()
    const guildStore = useGuildStore()
    localStorage.setItem('gh_repos', JSON.stringify(['legacy/repo']))
    expect(store.selectedRepos).toEqual([]) // legacy browser-global list is not the scope
    guildStore.currentGuild = { id: 'a', browse_repos: ['a/one'] }
    expect(store.selectedRepos).toEqual(['a/one'])
    guildStore.currentGuild = { id: 'b', browse_repos: null }
    expect(store.selectedRepos).toEqual([])
    localStorage.clear()
  })
})
