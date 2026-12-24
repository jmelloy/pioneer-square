import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter, type Router } from 'vue-router'
import ProjectsView from '../ProjectsView.vue'
import { useGitHubStore } from '../../stores/github'
import { useGuildStore } from '../../stores/guild'
import { useTasksStore } from '../../stores/tasks'
import { useUiStore } from '../../stores/ui'
import type { GitHubIssue } from '../../types'

enableAutoUnmount(afterEach)

function issue(id: number, repo = 'team/factory', state = 'open'): GitHubIssue {
  return {
    id,
    number: id,
    title: `Issue ${id}`,
    repo,
    state,
    labels: [],
    created_at: new Date(2026, 0, id).toISOString(),
  }
}
let router: Router
function render() {
  return mount(ProjectsView, {
    global: {
      plugins: [router],
      stubs: {
        IssueViewer: {
          props: ['issueNumber', 'repo'],
          template: '<div class="viewer-stub">{{ repo }} #{{ issueNumber }}</div>',
        },
      },
    },
  })
}

describe('ProjectsView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
    })
    const store = useGitHubStore()
    store.token = 'test-token'
    useGuildStore().currentGuild = { id: 'g1', browse_repos: ['team/factory', 'team/engine'] }
    store.issues = [
      issue(1),
      issue(2, 'team/engine', 'closed'),
      issue(3),
      issue(4, 'other/private'),
    ]
    vi.spyOn(store, 'fetchIssues').mockResolvedValue([])
    vi.spyOn(store, 'fetchIssueCounts').mockResolvedValue()
    store.issueCounts = {
      'team/factory': {
        open: 2,
        closed: 0,
        all: 2,
        issues: { open: 2, closed: 0, all: 2 },
        pulls: { open: 0, closed: 0, all: 0 },
      },
      'team/engine': {
        open: 0,
        closed: 1,
        all: 1,
        issues: { open: 0, closed: 1, all: 1 },
        pulls: { open: 0, closed: 0, all: 0 },
      },
    }
  })
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    localStorage.clear()
  })

  it('switches projects from the breadcrumb and closes the switcher', async () => {
    const wrapper = render()
    const open = () => !wrapper.find('.project-switcher-menu').attributes('style')?.includes('none')
    expect(open()).toBe(false)
    await wrapper.find('.project-switcher-btn').trigger('click')
    expect(open()).toBe(true)
    await wrapper.findAll('.project-list .project-choice')[2]!.trigger('click')
    expect(open()).toBe(false)
    expect(wrapper.find('.project-switcher-btn').text()).toContain('engine')
  })

  it('opens repository management even when repositories are already selected', async () => {
    const wrapper = render()
    await wrapper.find('.manage-repositories').trigger('click')
    expect(useUiStore().settingsRequest).toBe('projects')
  })

  it('defaults to open issues in configured repositories, ID ascending', () => {
    const wrapper = render()
    expect(wrapper.findAll('.issue-row').map((row) => row.find('.issue-num').text())).toEqual([
      '1',
      '3',
    ])
    expect(wrapper.find('[aria-label="Sort"]').element).toHaveProperty('value', 'id')
    expect(wrapper.find('.viewer-stub').text()).toBe('factory #1')
    expect(useGitHubStore().fetchIssues).toHaveBeenCalledWith(
      ['team/factory', 'team/engine'],
      false,
      'open',
      false,
      'issues',
    )
  })

  it.each([
    ['id', ['1', '2', '3']],
    ['created', ['3', '2', '1']],
    ['updated', ['2', '1', '3']],
    ['priority', ['3', '1', '2']],
    ['assignee', ['2', '3', '1']],
    ['title', ['2', '1', '3']],
  ])('sorts by %s in both directions', async (sort, expected) => {
    useGitHubStore().issues = [
      {
        ...issue(1),
        title: 'Beta',
        created_at: '2026-03-01',
        updated_at: '2026-02-01',
        assignees: [{ login: 'zoe' }],
        labels: [{ id: 1, name: 'priority: high', color: '' }],
      },
      {
        ...issue(2),
        title: 'Alpha',
        created_at: '2026-02-01',
        updated_at: '2026-01-01',
        assignees: [{ login: 'amy' }],
      },
      {
        ...issue(3),
        title: 'Gamma',
        created_at: '2026-01-01',
        updated_at: '2026-03-01',
        assignees: [{ login: 'bob' }],
        priority: 'P0',
      },
    ]
    const wrapper = render()
    const rows = () => wrapper.findAll('.issue-num').map((row) => row.text())
    await wrapper.find('[aria-label="Sort"]').setValue(sort)
    expect(rows()).toEqual(expected)
    await wrapper.find('[aria-label="Reverse sort direction"]').trigger('click')
    expect(rows()).toEqual([...expected].reverse())
  })

  it('collapses nested branches and keeps dependency links visible', async () => {
    const base = 'https://github.com/team/factory/issues/'
    useGitHubStore().issues = [
      { ...issue(3), html_url: base + 3, parent_issue_url: base + 2 },
      {
        ...issue(2),
        html_url: base + 2,
        parent_issue_url: base + 1,
        depends_on: [
          { number: 8, repo: 'team/engine', html_url: 'https://github.com/team/engine/issues/8' },
        ],
      },
      { ...issue(1), html_url: base + 1 },
    ]
    const wrapper = render()
    expect(wrapper.findAll('.issue-num').map((row) => row.text())).toEqual(['1', '2', '3'])
    expect(wrapper.findAll('.issue-row')[2]!.attributes('style')).toContain('--depth: 2')
    expect(wrapper.find('.issue-dependencies').text()).toContain('Depends on')
    expect(wrapper.find('.issue-dependencies a').attributes('href')).toBe(
      'https://github.com/team/engine/issues/8',
    )
    await wrapper.find('[aria-label="Collapse #2"]').trigger('click')
    expect(wrapper.findAll('.issue-row')).toHaveLength(2)
    await wrapper.find('[aria-label="Collapse #1"]').trigger('click')
    expect(wrapper.findAll('.issue-row')).toHaveLength(1)
    await wrapper.find('[aria-label="Expand #1"]').trigger('click')
    expect(wrapper.findAll('.issue-row')).toHaveLength(2)
    await wrapper.find('[aria-label="Expand #2"]').trigger('click')
    expect(wrapper.findAll('.issue-row')).toHaveLength(3)
  })

  it('keeps whole branches on a page and shows orphans and cycles once', async () => {
    const base = 'https://github.com/team/factory/issues/'
    useGitHubStore().issues = [
      ...Array.from({ length: 100 }, (_, i) => ({ ...issue(i + 1), html_url: base + (i + 1) })),
      { ...issue(101), parent_issue_url: base + 100 },
      { ...issue(102), parent_issue_url: base + 999 },
      { ...issue(103), html_url: base + 103, parent_issue_url: base + 104 },
      { ...issue(104), html_url: base + 104, parent_issue_url: base + 103 },
    ]
    const wrapper = render()
    expect(wrapper.findAll('.issue-row')).toHaveLength(101)
    expect(
      wrapper
        .findAll('.issue-num')
        .slice(-2)
        .map((row) => row.text()),
    ).toEqual(['100', '101'])
    await wrapper.find('[aria-label="Next page"]').trigger('click')
    expect(wrapper.findAll('.issue-num').map((row) => row.text())).toEqual(['102', '103', '104'])
    await wrapper.find('[aria-label="Search issues"]').setValue('Issue 101')
    expect(wrapper.findAll('.issue-row')).toHaveLength(1)
    expect(wrapper.find('.issue-row').classes()).not.toContain('child')
  })

  it('counts only open issues in project badges regardless of list filters', async () => {
    const wrapper = render()
    const counts = () => wrapper.findAll('.project-list .count').map((badge) => badge.text())
    expect(counts()).toEqual(['2', '2', '0'])
    await wrapper.find('[aria-label="State"]').setValue('all')
    expect(wrapper.findAll('.issue-row')).toHaveLength(3)
    expect(counts()).toEqual(['2', '2', '0'])
    await wrapper.findAll('.project-list .project-choice')[2]!.trigger('click')
    await wrapper.find('[aria-label="State"]').setValue('closed')
    expect(wrapper.findAll('.issue-row')).toHaveLength(1)
    expect(counts()).toEqual(['2', '2', '0'])
    await wrapper.find('[aria-label="Search issues"]').setValue('missing')
    expect(counts()).toEqual(['2', '2', '0'])
  })

  it('filters by project, state, and search and clears stale selection', async () => {
    const wrapper = render()
    await wrapper.find('[aria-label="State"]').setValue('all')
    expect(wrapper.findAll('.issue-row')).toHaveLength(3)
    await wrapper.findAll('.issue-select')[1]!.trigger('click')
    expect(wrapper.find('.viewer-stub').text()).toBe('engine #2')
    await wrapper.findAll('.project-list .project-choice')[1]!.trigger('click')
    expect(wrapper.findAll('.issue-row')).toHaveLength(2)
    expect(wrapper.find('.viewer-stub').text()).toBe('factory #1')
    await wrapper.find('[aria-label="Search issues"]').setValue('Issue 1')
    expect(wrapper.findAll('.issue-row')).toHaveLength(1)
    await wrapper.find('[aria-label="State"]').setValue('closed')
    expect(wrapper.findAll('.issue-row')).toHaveLength(0)
    expect(wrapper.find('.viewer-stub').exists()).toBe(false)
  })

  it('syncs project and status with the URL and follows back/forward', async () => {
    const rows = (w: ReturnType<typeof render>) =>
      w.findAll('.issue-row').map((row) => row.find('.issue-num').text())
    const path = () => router.currentRoute.value.fullPath
    await router.push('/g?project=team/engine&state=closed')
    const wrapper = render()
    expect(rows(wrapper)).toEqual(['2'])
    await wrapper.findAll('.project-list .project-choice')[0]!.trigger('click')
    await flushPromises()
    expect(path()).toBe('/g?state=closed')
    await wrapper.find('[aria-label="State"]').setValue('open')
    await flushPromises()
    expect(path()).toBe('/g') // defaults are dropped from the URL
    expect(rows(wrapper)).toEqual(['1', '3'])
    router.back()
    await flushPromises()
    expect(rows(wrapper)).toEqual(['2'])
    router.back()
    await flushPromises()
    expect(path()).toBe('/g?project=team/engine&state=closed')
    router.forward()
    router.forward()
    await flushPromises()
    expect(rows(wrapper)).toEqual(['1', '3'])
  })

  describe('guild primary repo', () => {
    const rows = (w: ReturnType<typeof render>) =>
      w.findAll('.issue-row').map((row) => row.find('.issue-num').text())
    beforeEach(() => {
      useGuildStore().currentGuild!.primary_repo = 'team/engine'
      useGitHubStore().issues.push(issue(5, 'team/engine'))
    })

    it('is the default project, alongside the browsing list', () => {
      const wrapper = render()
      expect(rows(wrapper)).toEqual(['5'])
      expect(wrapper.find('.project-choice.selected').text()).toContain('engine')
      expect(useGitHubStore().fetchIssues).toHaveBeenCalledWith(
        ['team/engine'],
        false,
        'open',
        false,
        'issues',
      )
    })

    it('is listed even when not in the browsing list', () => {
      useGuildStore().currentGuild!.primary_repo = 'team/main'
      render()
      expect(useGitHubStore().fetchIssues).toHaveBeenCalledWith(
        ['team/main'],
        false,
        'open',
        false,
        'issues',
      )
    })

    it('does not override the URL or a manual selection', async () => {
      await router.push('/g?project=team/factory')
      const wrapper = render()
      expect(rows(wrapper)).toEqual(['1', '3'])
      await wrapper.findAll('.project-list .project-choice')[0]!.trigger('click')
      await flushPromises()
      expect(router.currentRoute.value.query).toEqual({ project: 'all' })
      expect(rows(wrapper)).toEqual(['1', '3', '5'])
      await wrapper.findAll('.project-list .project-choice')[2]!.trigger('click')
      await flushPromises()
      expect(router.currentRoute.value.query).toEqual({}) // the default needs no param
      expect(rows(wrapper)).toEqual(['5'])
    })

    it('applies when the guild loads after the page', async () => {
      useGuildStore().currentGuild = null
      const wrapper = render()
      expect(rows(wrapper)).toEqual([])
      useGuildStore().currentGuild = {
        id: 'g1',
        browse_repos: ['team/factory', 'team/engine'],
        primary_repo: 'team/engine',
      }
      await flushPromises()
      expect(rows(wrapper)).toEqual(['5'])
    })
  })

  it('ignores unknown status values in the URL', async () => {
    await router.push('/g?state=bogus')
    const wrapper = render()
    expect(wrapper.findAll('.issue-row').map((row) => row.find('.issue-num').text())).toEqual([
      '1',
      '3',
    ])
  })

  it('paginates and resets the page when filters change', async () => {
    useGitHubStore().issues = Array.from({ length: 103 }, (_, i) => issue(i + 1))
    const wrapper = render()
    expect(wrapper.findAll('.issue-row')).toHaveLength(100)
    await wrapper.find('[aria-label="Next page"]').trigger('click')
    expect(wrapper.findAll('.issue-row')).toHaveLength(3)
    expect(wrapper.find('.viewer-stub').text()).toBe('factory #101')
    await wrapper.find('[aria-label="Search issues"]').setValue('Issue 103')
    expect(wrapper.findAll('.issue-row')).toHaveLength(1)
    expect(wrapper.find('[aria-label="Previous page"]').attributes('disabled')).toBeDefined()
  })

  it('requests the selected state and uses remote counts, not loaded rows', async () => {
    const store = useGitHubStore()
    store.issueCounts['team/factory']!.issues = { open: 500, closed: 200, all: 700 }
    const wrapper = render()
    expect(store.fetchIssueCounts).toHaveBeenCalledWith(['team/factory', 'team/engine'])
    expect(wrapper.findAll('[aria-label="State"] option').map((option) => option.text())).toEqual([
      'Open · 500',
      'Closed · 201',
      'All · 701',
    ])
    await wrapper.find('[aria-label="State"]').setValue('closed')
    expect(store.fetchIssues).toHaveBeenLastCalledWith(
      ['team/factory', 'team/engine'],
      false,
      'closed',
      false,
      'issues',
    )
  })

  it('fetches only the selected repository and type, including load more', async () => {
    const store = useGitHubStore()
    const wrapper = render()
    await wrapper.findAll('.project-list .project-choice')[2]!.trigger('click')
    await wrapper.findAll('.project-kind-tab')[1]!.trigger('click')
    expect(store.fetchIssues).toHaveBeenLastCalledWith(
      ['team/engine'],
      false,
      'open',
      false,
      'pulls',
    )
    store.issuePages = { 'team/engine': { offset: 50, has_more: true } }
    await flushPromises()
    await wrapper
      .findAll('button')
      .find((button) => button.text() === 'Load more')!
      .trigger('click')
    expect(store.fetchIssues).toHaveBeenLastCalledWith(
      ['team/engine'],
      false,
      'open',
      true,
      'pulls',
    )
  })

  it('shows the remote total in the footer while only part of the list is loaded', async () => {
    useGitHubStore().issueCounts['team/factory']!.issues = { open: 500, closed: 0, all: 500 }
    const wrapper = render()
    const footer = () => wrapper.find('.project-pagination span').text()
    expect(footer()).toBe('1–2 of 500 issues')
    await wrapper.find('[aria-label="Search issues"]').setValue('Issue 1')
    expect(footer()).toBe('1–1 of 1 issues') // search only covers loaded items
  })

  it('loads further summaries only on demand', async () => {
    const store = useGitHubStore()
    store.issuePages = { 'team/factory': { offset: 50, has_more: true } }
    const wrapper = render()
    expect(wrapper.find('[title="Search and sort cover loaded items."]').exists()).toBe(true)
    await wrapper
      .findAll('button')
      .find((button) => button.text() === 'Load more')!
      .trigger('click')
    expect(store.fetchIssues).toHaveBeenLastCalledWith(
      ['team/factory', 'team/engine'],
      false,
      'open',
      true,
      'issues',
    )
  })

  it('offers a list/detail back action for narrow screens', async () => {
    const wrapper = render()
    await wrapper.find('.issue-select').trigger('click')
    expect(wrapper.find('.project-main').classes()).toContain('show-detail')
    await wrapper.find('.project-back').trigger('click')
    expect(wrapper.find('.project-main').classes()).not.toContain('show-detail')
  })

  it('explains missing GitHub credentials and surfaces errors', async () => {
    const store = useGitHubStore()
    store.token = ''
    const wrapper = render()
    expect(wrapper.text()).toContain('Connect GitHub')
    store.token = 'test-token'
    store.error = 'GitHub unavailable'
    await wrapper.vm.$nextTick()
    expect(wrapper.find('[role="alert"]').text()).toContain('GitHub unavailable')
    vi.mocked(store.fetchIssues).mockClear()
    await wrapper.find('[role="alert"] button').trigger('click')
    expect(store.fetchIssues).toHaveBeenCalledWith(
      ['team/factory', 'team/engine'],
      false,
      'open',
      false,
      'issues',
    )
  })

  it('refetches immediately when the browsing scope changes, and clears stale detail', async () => {
    const store = useGitHubStore()
    const guild = useGuildStore().currentGuild!
    const wrapper = render()
    await wrapper.findAll('.issue-select')[1]!.trigger('click')
    expect(wrapper.find('.viewer-stub').text()).toBe('factory #3')
    guild.browse_repos = ['team/engine']
    await flushPromises()
    expect(store.fetchIssues).toHaveBeenLastCalledWith(
      ['team/engine'],
      false,
      'open',
      false,
      'issues',
    )
    expect(wrapper.find('.viewer-stub').exists()).toBe(false)
    guild.browse_repos = []
    await flushPromises()
    expect(store.fetchIssues).toHaveBeenLastCalledWith([], false, 'open', false, 'issues')
    expect(wrapper.findAll('.issue-row')).toHaveLength(0)
  })

  describe('settings handoff', () => {
    function mockPut() {
      const fetchMock = vi.fn(async (_url: string, init: RequestInit) =>
        Response.json({ browse_repos: JSON.parse(init.body as string).repos }),
      )
      vi.stubGlobal('fetch', fetchMock)
      return fetchMock
    }

    it('has no Manage in settings button in the heading', () => {
      expect(render().find('.projects-heading').text()).not.toContain('Manage in settings')
    })

    it('imports a legacy browser list only after confirmation, and only if never saved', async () => {
      localStorage.setItem('gh_repos', JSON.stringify(['team/docs']))
      const fetchMock = mockPut()
      expect(render().text()).not.toContain('Import into') // guild already has a saved list
      useGuildStore().currentGuild!.browse_repos = null
      const wrapper = render()
      expect(fetchMock).not.toHaveBeenCalled()
      await wrapper
        .findAll('button')
        .find((b) => b.text() === 'Import')!
        .trigger('click')
      await flushPromises()
      expect(useGitHubStore().selectedRepos).toEqual(['team/docs'])
      expect(localStorage.getItem('gh_repos')).toBeNull()
      expect(wrapper.text()).not.toContain('Import into')
    })

    it('lists linked GitHub projects in the project switcher', () => {
      useGuildStore().currentGuild!.browse_projects = [
        {
          id: 'p1',
          name: 'Roadmap',
          url: 'https://github.com/orgs/team/projects/1',
          owner: 'team',
          kind: 'org',
        },
      ]
      const link = render().find('a.project-choice')
      expect(link.text()).toContain('Roadmap')
      expect(link.attributes('href')).toContain('/projects/1')
    })

    it('shows a linked Projects v2 board inline from the backend cache', async () => {
      const store = useGitHubStore()
      useGuildStore().currentGuild!.browse_projects = [
        {
          id: 'PVT_1',
          name: 'Board',
          url: 'https://github.com/orgs/team/projects/2',
          owner: 'team',
          kind: 'v2',
        },
      ]
      const fetchBoard = vi
        .spyOn(store, 'fetchProjectIssues')
        .mockResolvedValue([
          { ...issue(9, 'team/engine'), status: 'In Progress' },
          issue(10, 'team/engine', 'closed'),
        ])
      const wrapper = render()
      expect(wrapper.find('a.project-choice').exists()).toBe(false) // v2 no longer links out
      const board = wrapper
        .findAll('.project-list .project-choice')
        .find((b) => b.text().includes('Board'))!
      await board.trigger('click')
      await flushPromises()
      expect(board.find('.count').text()).toBe('1')
      await wrapper.find('[aria-label="State"]').setValue('all')
      expect(wrapper.findAll('.issue-row')).toHaveLength(2)
      expect(board.find('.count').text()).toBe('1')
      await wrapper.find('[aria-label="State"]').setValue('open')
      expect(fetchBoard).toHaveBeenCalledWith('PVT_1', false)
      expect(router.currentRoute.value.query.board).toBe('PVT_1')
      expect(wrapper.findAll('.issue-row').map((r) => r.find('.issue-num').text())).toEqual(['9'])
      expect(wrapper.find('.board-status').text()).toBe('In Progress')
      expect(wrapper.find('.viewer-stub').text()).toBe('engine #9')
      expect(wrapper.find('.projects-heading-link').attributes('href')).toContain('/projects/2')
      await wrapper.find('[aria-label="Sync"]').trigger('click')
      expect(fetchBoard).toHaveBeenLastCalledWith('PVT_1', true)
      await wrapper.findAll('.project-list .project-choice')[0]!.trigger('click')
      await flushPromises()
      expect(router.currentRoute.value.query.board).toBeUndefined()
      expect(wrapper.findAll('.issue-row')).toHaveLength(2)
    })
  })

  it('splits pull requests into their own tab and nests sub-issues under parents', async () => {
    const base = 'https://api.github.com/repos/team/factory/issues/'
    useGitHubStore().issues = [
      { ...issue(1), url: base + 1, status: { name: 'Todo' } as never },
      { ...issue(5), url: base + 5, parent_issue_url: base + 1 },
      { ...issue(6), pull_request: { merged_at: null } },
    ]
    const wrapper = render()
    const rows = () => wrapper.findAll('.issue-row').map((r) => r.find('.issue-num').text())
    expect(rows()).toEqual(['1', '5']) // child follows its parent
    expect(wrapper.findAll('.issue-row')[1]!.classes()).toContain('child')
    expect(wrapper.find('.board-status').text()).toBe('Todo')
    await wrapper.findAll('.project-kind-tab')[1]!.trigger('click')
    expect(rows()).toEqual(['6'])
  })

  it.each([
    ['pr_merged', 'done · PR merged'],
    ['pr_closed_unmerged', 'done · PR closed unmerged'],
  ] as const)('shows the %s outcome for a completed issue task', (reason, label) => {
    useGitHubStore().issues = [issue(1)]
    useTasksStore().tasks = [
      {
        id: 't-closed',
        state: 'done',
        completion_reason: reason,
        issue_repo: 'team/factory',
        issue_number: 1,
      },
    ]
    expect(render().find('.task-state').text()).toContain(label)
  })

  it("shows each issue's newest task and counts closed sub-issues the Open filter hides", () => {
    useGitHubStore().issues = [
      { ...issue(1), sub_issues_summary: { total: 3, completed: 2, percent_completed: 67 } },
    ]
    useTasksStore().tasks = [
      {
        id: 't-old',
        state: 'done',
        issue_repo: 'team/factory',
        issue_number: 1,
        created_at: '2026-01-01',
      },
      {
        id: 't-new',
        state: 'awaiting-review',
        worker_id: 'w-3f2a',
        issue_repo: 'team/factory',
        issue_number: 1,
        created_at: '2026-02-01',
      },
    ]
    const wrapper = render()
    expect(wrapper.find('.task-state').text()).toBe('● w-3f2a · review')
    expect(wrapper.find('.task-state').classes()).toContain('amber')
    expect(wrapper.find('.sub-hidden').text()).toBe('2 closed hidden')
  })
})
