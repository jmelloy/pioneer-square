import { defineStore } from 'pinia'
import { ref, computed, watch } from 'vue'
import { api } from '../utils/api'
import { useUiStore } from './ui'
import { useGuildStore } from './guild'
import { useAuthStore } from './auth'
import { githubAuthorizationProblem } from '../utils/githubAuthorization'
import type { GitHubIssue, GitHubProject, GitHubRepo } from '../types'

const GH_API = 'https://api.github.com'

function ghHeaders(token: string): Record<string, string> {
  return {
    Authorization: `Bearer ${token}`,
    Accept: 'application/vnd.github.v3+json',
  }
}

// Turns a failed GitHub response into a message the user can act on.
async function ghError(res: Response, what: string): Promise<Error> {
  const authorization = githubAuthorizationProblem(res.status, res.headers.get('x-github-sso'))
  if (authorization) {
    useAuthStore().githubAuthorization = authorization
    return new Error(authorization.message)
  }
  const limited =
    res.status === 429 || (res.status === 403 && res.headers.get('x-ratelimit-remaining') === '0')
  if (limited) {
    const retryAfter = Number(res.headers.get('retry-after'))
    const reset = Number(res.headers.get('x-ratelimit-reset'))
    const at = retryAfter
      ? new Date(Date.now() + retryAfter * 1000)
      : reset
        ? new Date(reset * 1000)
        : null
    return new Error(
      `GitHub rate limit reached for ${what}; ` +
        (at ? `retry after ${at.toLocaleTimeString()}.` : 'retry in a few minutes.'),
    )
  }
  if (res.status === 403) return new Error(`GitHub denied access to ${what} (403).`)
  if (res.status === 404) return new Error(`${what} was not found or is not accessible (404).`)
  return new Error(`GitHub error ${res.status} for ${what}.`)
}

export type IssueState = 'open' | 'closed' | 'all'
export type IssueKind = 'issues' | 'pulls'
type StateCounts = Record<IssueState, number>
export interface IssueCounts extends StateCounts {
  issues: StateCounts
  pulls: StateCounts
}
interface IssuePage {
  issues: GitHubIssue[]
  has_more: boolean
  limit: number
  offset: number
}

export interface GitHubComment {
  id: number
  body: string
  user: { login: string; avatar_url: string }
  created_at: string
  updated_at: string
  html_url: string
}

export interface GitHubIssueDetail {
  id: number
  number: number
  title: string
  body: string | null
  state: string
  user: { login: string; avatar_url: string }
  labels: Array<{ id: number; name: string; color: string }>
  created_at: string
  updated_at: string
  html_url: string
  comments: number
}

// Legacy browser-global browsing list (pre-#1453). Only read to offer a one-time
// import into a guild that has never saved its own list.
export function readLegacyRepos(): string[] {
  try {
    const parsed = JSON.parse(localStorage.getItem('gh_repos') || '[]')
    return Array.isArray(parsed) ? parsed : []
  } catch {
    localStorage.removeItem('gh_repos')
    return []
  }
}

export function issueTabId(owner: string, repo: string, number: number): string {
  return `issue-${owner}/${repo}/${number}`
}

export const useGitHubStore = defineStore('github', () => {
  const token = ref<string>(localStorage.getItem('gh_token') || '')
  const guildStore = useGuildStore()
  // Browsing scope is per guild and server-backed, so switching guilds swaps it.
  const selectedRepos = computed(() => guildStore.currentGuild?.browse_repos ?? [])
  const linkedProjects = computed(() => guildStore.currentGuild?.browse_projects ?? [])
  const repos = ref<GitHubRepo[]>([])
  const issues = ref<GitHubIssue[]>([])
  const loading = ref(false)
  const error = ref('')
  const openedIssueKeys = ref<string[]>([])
  let issuesGeneration = 0
  let countsGeneration = 0
  const issueCounts = ref<Record<string, IssueCounts>>({})
  const issuePages = ref<Record<string, { offset: number; has_more: boolean }>>({})
  const countsError = ref('')

  const isConfigured = computed(() => !!useAuthStore().loginToken || !!token.value)
  const guildRepos = computed(() => {
    const primary = guildStore.currentGuild?.primary_repo
    return primary && !selectedRepos.value.includes(primary)
      ? [primary, ...selectedRepos.value]
      : selectedRepos.value
  })
  const repositoryError = ref('')
  let reposGeneration = 0
  watch(
    () => [
      guildStore.currentGuild?.id,
      guildStore.currentGuild?.github_app_installation_ids,
      guildStore.currentGuild?.github_app_installation_id,
    ],
    () => {
      ++reposGeneration
      repos.value = []
      repositoryError.value = ''
    },
    { flush: 'sync' },
  )

  function openIssueTab(owner: string, repo: string, number: number) {
    const key = issueTabId(owner, repo, number)
    if (!openedIssueKeys.value.includes(key)) openedIssueKeys.value.push(key)
    useUiStore().activeTab = key
  }

  function closeIssueTab(key: string) {
    const idx = openedIssueKeys.value.indexOf(key)
    if (idx !== -1) openedIssueKeys.value.splice(idx, 1)
    const uiStore = useUiStore()
    if (uiStore.activeTab === key) uiStore.activeTab = 'factory'
  }

  // Called after the OAuth callback redirects back with query params.
  function restoreGitHubToken(params: URLSearchParams) {
    const ghToken = params.get('gh_token')
    if (!ghToken) return false
    token.value = ghToken
    localStorage.setItem('gh_token', ghToken)
    return true
  }

  async function fetchRepos() {
    const guildId = guildStore.currentGuild?.id
    if (!guildId) return []
    const generation = ++reposGeneration
    repositoryError.value = ''
    try {
      const fetchedRepos = await api<GitHubRepo[]>(
        `/api/guilds/${encodeURIComponent(guildId)}/repositories`,
      )
      if (generation !== reposGeneration) return []
      repos.value = fetchedRepos.filter((repo) => !repo.archived)
      return repos.value
    } catch (e: unknown) {
      if (generation === reposGeneration)
        repositoryError.value = e instanceof Error ? e.message : String(e)
      return []
    }
  }

  async function setSelectedRepos(repoFullNames: string[]) {
    const guild = guildStore.currentGuild
    if (!guild) return
    const { browse_repos } = await api<{ browse_repos: string[] }>(
      `/api/guilds/${guild.id}/browse-repos`,
      { method: 'PUT', json: { repos: repoFullNames } },
    )
    if (guildStore.currentGuild?.id === guild.id)
      guildStore.currentGuild.browse_repos = browse_repos
  }

  async function setLinkedProjects(projects: GitHubProject[]) {
    const guild = guildStore.currentGuild
    if (!guild) return
    const { browse_projects } = await api<{ browse_projects: GitHubProject[] }>(
      `/api/guilds/${guild.id}/browse-projects`,
      { method: 'PUT', json: { projects } },
    )
    if (guildStore.currentGuild?.id === guild.id)
      guildStore.currentGuild.browse_projects = browse_projects
  }

  async function fetchAvailableProjects(): Promise<GitHubProject[]> {
    const guildId = guildStore.currentGuild?.id
    if (!guildId) return []
    return api<GitHubProject[]>(`/api/guilds/${encodeURIComponent(guildId)}/github-projects`)
  }

  async function fetchAllPages(url: string, what: string): Promise<Array<Record<string, unknown>>> {
    const results: Array<Record<string, unknown>> = []
    let nextUrl: string | null = url
    while (nextUrl) {
      const res = await fetch(nextUrl, { headers: ghHeaders(token.value) })
      if (!res.ok) throw await ghError(res, what)
      const data: Array<Record<string, unknown>> = await res.json()
      results.push(...data)
      const link = res.headers.get('Link') || ''
      const m = link.match(/<([^>]+)>;\s*rel="next"/)
      nextUrl = m ? m[1] : null
    }
    return results
  }

  async function fetchIssues(
    repos?: string[],
    silent = false,
    state: IssueState = 'open',
    append = false,
    kind: IssueKind = 'issues',
  ) {
    const reposToFetch = repos ?? guildRepos.value
    const guildId = guildStore.currentGuild?.id
    if (!guildId || !isConfigured.value) return []
    // Latest request wins: anything still in flight is now stale.
    const generation = ++issuesGeneration
    if (reposToFetch.length === 0) {
      issues.value = []
      issuePages.value = {}
      loading.value = false
      error.value = ''
      return []
    }
    if (!silent) loading.value = true
    if (!append) issuePages.value = {}
    try {
      const results = await Promise.allSettled(
        reposToFetch
          .filter((repo) => !append || issuePages.value[repo]?.has_more)
          .map(async (repoName) => {
            const offset = append ? (issuePages.value[repoName]?.offset ?? 0) : 0
            const data = await api<IssuePage>(
              `/api/issues/${repoName}?guild_id=${encodeURIComponent(guildId)}&kind=${kind}&state=${state}&limit=100&offset=${offset}`,
            )
            return { repoName, data }
          }),
      )
      if (generation !== issuesGeneration) return []
      // Failed repos are reported, not shown as empty; successful repos still load.
      error.value = results
        .flatMap((r) => (r.status === 'rejected' ? [String(r.reason?.message ?? r.reason)] : []))
        .join(' ')
      const fetched: GitHubIssue[] = []
      for (const result of results) {
        if (result.status !== 'fulfilled') continue
        const { repoName, data } = result.value
        issuePages.value[repoName] = {
          offset: data.offset + data.issues.length,
          has_more: data.has_more,
        }
        fetched.push(...data.issues.map((issue) => ({ ...issue, repo: repoName })))
      }
      const combined = new Map(
        [...(append ? issues.value : []), ...fetched].map((issue) => [issue.id, issue]),
      )
      issues.value = [...combined.values()].sort((a, b) => {
        const priorityLabels = [
          'priority: high',
          'high priority',
          'priority:high',
          'p0',
          'p1',
          'urgent',
          'critical',
        ]
        const aPriority = a.labels.some((l) => priorityLabels.includes(l.name.toLowerCase()))
          ? 0
          : 1
        const bPriority = b.labels.some((l) => priorityLabels.includes(l.name.toLowerCase()))
          ? 0
          : 1
        return (
          aPriority - bPriority ||
          new Date(b.created_at).getTime() - new Date(a.created_at).getTime()
        )
      })
      return issues.value
    } catch (e: unknown) {
      if (generation === issuesGeneration) error.value = e instanceof Error ? e.message : String(e)
      return []
    } finally {
      if (generation === issuesGeneration) loading.value = false
    }
  }

  async function fetchIssueCounts(repos: string[]) {
    const generation = ++countsGeneration
    issueCounts.value = {}
    countsError.value = ''
    const guildId = guildStore.currentGuild?.id
    if (!guildId || !isConfigured.value) return
    const results = await Promise.allSettled(
      repos.map(async (repo) => {
        const counts = await api<IssueCounts>(
          `/api/issues/${repo}/counts?guild_id=${encodeURIComponent(guildId)}`,
        )
        return { repo, counts }
      }),
    )
    if (generation !== countsGeneration) return
    for (const result of results) {
      if (result.status === 'fulfilled') issueCounts.value[result.value.repo] = result.value.counts
      else countsError.value += `${String(result.reason?.message ?? result.reason)} `
    }
  }

  function clearIssues() {
    issuesGeneration++
    countsGeneration++
    issueCounts.value = {}
    issuePages.value = {}
    countsError.value = ''
    issues.value = []
    openedIssueKeys.value = []
    loading.value = false
    error.value = ''
  }

  async function fetchIssueDetail(
    owner: string,
    repo: string,
    issueNumber: number,
  ): Promise<{ issue: GitHubIssueDetail; comments: GitHubComment[] }> {
    const guildId = guildStore.currentGuild?.id
    const query = guildId ? `?guild_id=${encodeURIComponent(guildId)}` : ''
    const data = await api<{ issue: GitHubIssueDetail; comments: GitHubComment[] }>(
      `/api/issues/${owner}/${repo}/${issueNumber}${query}`,
    )
    return data
  }

  async function postComment(
    owner: string,
    repo: string,
    issueNumber: number,
    body: string,
  ): Promise<GitHubComment> {
    return api<GitHubComment>(`/api/issues/${owner}/${repo}/${issueNumber}/comments`, {
      method: 'POST',
      json: { body },
    })
  }

  async function updateIssue(
    owner: string,
    repo: string,
    issueNumber: number,
    patch: { title?: string; body?: string },
  ): Promise<GitHubIssueDetail> {
    return api<GitHubIssueDetail>(`/api/issues/${owner}/${repo}/${issueNumber}`, {
      method: 'PATCH',
      json: patch,
    })
  }

  // Issues on a linked Projects v2 board, served from the backend cache (#1513).
  // `sync` asks the backend to refresh from GitHub first.
  async function fetchProjectIssues(projectId: string, sync = false): Promise<GitHubIssue[]> {
    const guild = guildStore.currentGuild
    if (!guild) return []
    const url = `/api/guilds/${guild.id}/projects/${encodeURIComponent(projectId)}/issues`
    const { issues } = await api<{ issues: GitHubIssue[] }>(
      sync ? `${url}/sync` : url,
      sync ? { method: 'POST' } : {},
    )
    return issues
  }

  // Direct children of an issue (GitHub sub-issues), with the user's token.
  async function fetchSubIssues(repo: string, issueNumber: number): Promise<GitHubIssue[]> {
    if (!token.value) return []
    const data = await fetchAllPages(
      `${GH_API}/repos/${repo}/issues/${issueNumber}/sub_issues?per_page=100`,
      `sub-issues of ${repo}#${issueNumber}`,
    )
    return data.map((i) => ({ ...i, repo })) as GitHubIssue[]
  }

  function logout() {
    token.value = ''
    repos.value = []
    clearIssues()
    localStorage.removeItem('gh_token')
    localStorage.removeItem('gh_repos')
  }

  return {
    token,
    repos,
    selectedRepos,
    linkedProjects,
    issues,
    loading,
    error,
    openedIssueKeys,
    isConfigured,
    restoreGitHubToken,
    fetchRepos,
    repositoryError,
    guildRepos,
    setSelectedRepos,
    setLinkedProjects,
    fetchAvailableProjects,
    fetchIssues,
    fetchIssueCounts,
    issueCounts,
    issuePages,
    countsError,
    clearIssues,
    fetchIssueDetail,
    fetchProjectIssues,
    fetchSubIssues,
    postComment,
    updateIssue,
    openIssueTab,
    closeIssueTab,
    logout,
  }
})
