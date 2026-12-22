<template>
  <section class="projects-workspace" aria-label="Projects and issues">
    <div class="project-main" :class="{ 'show-detail': showDetail }">
      <header class="projects-heading">
        <nav class="project-crumbs" aria-label="Breadcrumb">
          <span class="crumb-root">Projects</span>
          <span class="crumb-sep" aria-hidden="true">▸</span>
          <div
            class="project-switcher"
            @focusout="onSwitcherFocusOut"
            @keydown.esc="switcherOpen = false"
          >
            <h1>
              <button
                class="project-switcher-btn"
                aria-haspopup="true"
                :aria-expanded="switcherOpen"
                @click="switcherOpen = !switcherOpen"
              >
                <span class="project-gem" aria-hidden="true">{{
                  selectedBoard ? '▦' : selectedRepo ? '◆' : '◈'
                }}</span>{{ heading }}<span class="crumb-caret" aria-hidden="true">▾</span>
              </button>
            </h1>
            <!-- v-show, not v-if: the list stays mounted so counts keep loading. -->
            <div v-show="switcherOpen" class="project-switcher-menu">
              <input
                v-model="projectSearch"
                class="project-search"
                type="search"
                placeholder="Search projects…"
                aria-label="Search projects"
              />
              <div class="project-list">
                <button
                  class="project-choice"
                  :class="{ selected: !selectedRepo && !selectedBoard }"
                  @click="selectRepo('')"
                >
                  <span aria-hidden="true">◈</span><span>All projects</span
                  ><span class="count">{{ openIssueCount(repoNames) }}</span>
                </button>
                <button
                  v-for="repo in filteredRepos"
                  :key="repo"
                  class="project-choice"
                  :class="{ selected: !selectedBoard && selectedRepo === repo }"
                  @click="selectRepo(repo)"
                >
                  <span class="project-gem" aria-hidden="true">◆</span
                  ><span :title="repo">{{ repo.split('/').pop() }}</span
                  ><span class="count">{{ openIssueCount([repo]) }}</span>
                </button>
                <button
                  v-for="project in boardProjects"
                  :key="project.id"
                  class="project-choice"
                  :class="{ selected: selectedBoard?.id === project.id }"
                  :title="`${project.owner} / ${project.name} (GitHub project)`"
                  @click="selectBoard(project.id)"
                >
                  <span aria-hidden="true">▦</span><span>{{ project.name }}</span
                  ><span class="count">{{
                    selectedBoard?.id === project.id
                      ? boardIssues.filter((issue) => issue.state === 'open' && !isPr(issue)).length
                      : ''
                  }}</span>
                </button>
                <!-- Classic projects have no item API left; they still link out. -->
                <a
                  v-for="project in classicProjects"
                  :key="project.id"
                  class="project-choice"
                  :href="project.url"
                  target="_blank"
                  rel="noopener noreferrer"
                  :title="`${project.owner} / ${project.name} (GitHub project)`"
                >
                  <span aria-hidden="true">▦</span><span>{{ project.name }}</span
                  ><span class="count">↗</span>
                </a>
              </div>
              <button class="manage-repositories" @click="openSettings">
                Manage repositories…
              </button>
            </div>
          </div>
        </nav>
        <span
          class="project-connection"
          :class="{ connected: guildStore.isConnected }"
          :title="guildStore.isConnected ? 'Connected' : 'Disconnected'"
          >●<span class="project-connection-label">{{
            guildStore.isConnected ? ' Connected' : ' Disconnected'
          }}</span></span
        >
        <a
          v-if="selectedBoard || selectedRepo"
          class="projects-heading-link"
          :href="selectedBoard ? selectedBoard.url : `https://github.com/${selectedRepo}`"
          target="_blank"
          rel="noopener noreferrer"
          >{{ selectedBoard ? 'Open in GitHub' : selectedRepo }} ↗</a
        >
      </header>
      <div v-if="legacyRepos.length" class="workspace-empty" role="region" aria-label="Import">
        <p>
          This browser has {{ legacyRepos.length }} saved
          {{ legacyRepos.length === 1 ? 'repository' : 'repositories' }}. Import into this guild's
          shared list?
        </p>
        <button class="pixel-btn" @click="importLegacy">Import</button>
        <button class="pixel-btn" @click="legacyDismissed = true">Not now</button>
      </div>
      <div v-if="!repoNames.length" class="workspace-empty">
        <p>No repositories selected for browsing.</p>
        <button class="pixel-btn" @click="openSettings">+ Add repositories</button>
      </div>
      <div class="projects-toolbar">
        <div class="project-kind-tabs" role="tablist" aria-label="Item type">
          <button
            v-for="option in kindOptions"
            :key="option.value"
            role="tab"
            class="project-kind-tab"
            :class="{ active: kind === option.value }"
            :aria-selected="kind === option.value"
            @click="kind = option.value"
          >
            {{ option.label }}
            <span class="project-kind-count">{{ tabCount(option.value, 'open') }}</span>
          </button>
        </div>
        <select v-model="state" class="issue-state-select" aria-label="State">
          <option v-for="option in stateOptions" :key="option.value" :value="option.value">
            {{ option.label }} · {{ tabCount(kind, option.value) }}
          </option>
        </select>
        <select v-model="sort" aria-label="Sort">
          <option value="id">ID</option>
          <option value="created">Date created</option>
          <option value="updated">Date updated</option>
          <option value="priority">Priority</option>
          <option value="assignee">Assignee</option>
          <option value="title">Title</option>
        </select>
        <button
          class="pixel-btn"
          aria-label="Reverse sort direction"
          @click="sortDescending = !sortDescending"
        >
          {{ sortDescending ? 'Descending ↓' : 'Ascending ↑' }}
        </button>
        <input
          v-model="search"
          type="search"
          :placeholder="kind === 'pulls' ? 'Search pull requests…' : 'Search issues…'"
          :aria-label="kind === 'pulls' ? 'Search pull requests' : 'Search issues'"
        />
        <button
          class="pixel-btn"
          :disabled="listLoading || !ghStore.isConfigured"
          :aria-label="selectedBoard ? 'Sync' : 'Refresh'"
          @click="refresh"
        >
          {{ listLoading ? '…' : '↻' }}
        </button>
      </div>
      <div v-if="!ghStore.isConfigured" class="workspace-empty">
        Connect GitHub in your preferences to browse project issues.
      </div>
      <div v-else-if="listError" class="workspace-empty" role="alert">
        {{ listError }}
        <button class="pixel-btn" :disabled="listLoading" @click="refresh">Retry</button>
      </div>
      <div class="project-split">
        <div class="project-table-pane">
          <div class="project-table-scroll">
            <ul class="issue-list">
              <li
                v-for="row in pageRows"
                :key="row.issue.id"
                class="issue-row"
                :class="{ selected: selectedIssue?.id === row.issue.id, child: row.depth > 0 }"
                :style="{ '--depth': row.depth }"
              >
                <button
                  v-if="row.hasChildren"
                  class="issue-tree issue-tree-toggle"
                  :aria-expanded="!collapsed.has(row.issue.id)"
                  :aria-label="`${collapsed.has(row.issue.id) ? 'Expand' : 'Collapse'} #${row.issue.number}`"
                  @click="toggleBranch(row.issue.id)"
                >
                  {{ collapsed.has(row.issue.id) ? '▸' : '▾' }}
                </button>
                <span v-else-if="row.depth" class="issue-tree" aria-hidden="true">└</span>
                <button
                  class="issue-select"
                  :aria-pressed="selectedIssue?.id === row.issue.id"
                  @click="selectIssue(row.issue.id)"
                >
                  <span class="issue-line">
                    <span class="issue-num">{{ row.issue.number }}</span>
                    <span class="issue-title" :class="{ closed: row.issue.state !== 'open' }">{{
                      row.issue.title
                    }}</span>
                  </span>
                  <span class="issue-meta">
                    <span class="project-state" :class="itemState(row.issue)">{{
                      itemState(row.issue)
                    }}</span>
                    <span
                      v-if="taskFor(row.issue)"
                      class="task-state"
                      :class="tasksStore.stateColor(taskFor(row.issue)!.state)"
                      >● {{ taskFor(row.issue)!.worker_id ?? 'unassigned' }} ·
                      {{
                        tasksStore.stateLabel(
                          taskFor(row.issue)!.state,
                          taskFor(row.issue)!.completion_reason,
                        )
                      }}</span
                    >
                    <span v-if="statusName(row.issue)" class="board-status">{{
                      statusName(row.issue)
                    }}</span>
                    <span v-if="row.issue.sub_issues_summary?.total" class="sub-progress">
                      <span class="sub-bar" aria-hidden="true"
                        ><span
                          :style="{ width: `${row.issue.sub_issues_summary.percent_completed}%` }"
                        ></span></span
                      >{{ row.issue.sub_issues_summary.completed }}/{{
                        row.issue.sub_issues_summary.total
                      }}
                      sub-issues
                    </span>
                    <span
                      v-if="state === 'open' && row.issue.sub_issues_summary?.completed"
                      class="sub-hidden"
                      >{{ row.issue.sub_issues_summary.completed }} closed hidden</span
                    >
                    <span v-if="!selectedRepo || selectedBoard" class="issue-repo"
                      >◆ {{ row.issue.repo.split('/').pop() }}</span
                    >
                    <span class="issue-created">{{ formatAge(row.issue.created_at) }}</span>
                  </span>
                </button>
                <span v-if="row.issue.depends_on?.length" class="issue-dependencies">
                  Depends on
                  <a
                    v-for="dependency in row.issue.depends_on"
                    :key="dependency.html_url"
                    :href="dependency.html_url"
                    target="_blank"
                    rel="noopener noreferrer"
                    >{{ dependency.repo === row.issue.repo ? '' : `${dependency.repo}` }}#{{
                      dependency.number
                    }}</a
                  >
                </span>
              </li>
            </ul>
            <p v-if="!filteredIssues.length" class="workspace-empty">
              {{
                listLoading
                  ? 'Loading…'
                  : kind === 'pulls'
                    ? 'No matching pull requests.'
                    : 'No matching issues.'
              }}
            </p>
          </div>
          <footer class="project-pagination">
            <span
              >{{
                filteredIssues.length
                  ? `${pageStart + 1}–${pageStart + pageRows.length} of ${listTotal}`
                  : '0'
              }}
              {{ kind === 'pulls' ? 'pull requests' : 'issues' }}</span
            >
            <button
              v-if="hasMore"
              class="pixel-btn"
              title="Search and sort cover loaded items."
              :disabled="listLoading"
              @click="loadMore"
            >
              Load more
            </button>
            <button
              class="pixel-btn"
              :disabled="page === 1"
              aria-label="Previous page"
              @click="page--"
            >
              ‹
            </button>
            <span>{{ page }} / {{ pageCount }}</span>
            <button
              class="pixel-btn"
              :disabled="page >= pageCount"
              aria-label="Next page"
              @click="page++"
            >
              ›
            </button>
          </footer>
        </div>
        <div class="project-detail">
          <button class="project-back pixel-btn" @click="showDetail = false">
            ← {{ kind === 'pulls' ? 'Pull requests' : 'Issues' }}
          </button>
          <IssueViewer
            v-if="selectedIssue"
            :key="selectedIssue.id"
            :owner="selectedIssue.repo.split('/')[0]!"
            :repo="selectedIssue.repo.split('/')[1]!"
            :issue-number="selectedIssue.number"
          />
          <div v-else class="workspace-empty">
            Select an item to see its details, comments, and linked tasks.
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { readLegacyRepos, useGitHubStore, type IssueKind, type IssueState } from '../stores/github'
import { useGuildStore } from '../stores/guild'
import { useUiStore } from '../stores/ui'
import { useTasksStore } from '../stores/tasks'
import { formatAge } from '../utils/format'
import IssueViewer from './IssueViewer.vue'
import { useQueryRef } from '../composables/useQueryRef'
import type { GitHubIssue, Task } from '../types'

const ghStore = useGitHubStore()
const guildStore = useGuildStore()
const tasksStore = useTasksStore()
// Newest task per issue, from the guild's task list (kept live over the WebSocket).
const issueTasks = computed(() => {
  const latest = new Map<string, Task>()
  for (const task of tasksStore.tasks) {
    if (!task.issue_number || !task.issue_repo) continue
    const key = `${task.issue_repo}#${task.issue_number}`
    const seen = latest.get(key)
    if (!seen || (task.created_at ?? '') > (seen.created_at ?? '')) latest.set(key, task)
  }
  return latest
})
const taskFor = (issue: GitHubIssue) => issueTasks.value.get(`${issue.repo}#${issue.number}`)
const projectSearch = ref('')
const search = ref('')
// URL value of ?project=: '' (absent) = default, 'all' = All projects, else owner/repo.
const projectParam = ref('')
const selectedId = ref<number | null>(null)
const showDetail = ref(false)
const state = ref<IssueState>('open')
const sort = ref('id')
const sortDescending = ref(false)
const collapsed = ref(new Set<number>())
function toggleBranch(id: number) {
  if (collapsed.value.has(id)) collapsed.value.delete(id)
  else collapsed.value.add(id)
}
const page = ref(1)
const PAGE_SIZE = 100
const kind = ref<IssueKind>('issues')
const kindOptions: Array<{ value: IssueKind; label: string }> = [
  { value: 'issues', label: 'Issues' },
  { value: 'pulls', label: 'Pull requests' },
]
useQueryRef(
  'kind',
  kind,
  'issues',
  kindOptions.map((o) => o.value),
)
const isPr = (issue: GitHubIssue) => !!issue.pull_request
function itemState(issue: GitHubIssue) {
  if (issue.pull_request?.merged_at) return 'merged'
  if (issue.draft && issue.state === 'open') return 'draft'
  return issue.state
}
// Projects v2 "status" arrives as {id, name, category}; the board cache sends a name.
function statusName(issue: GitHubIssue) {
  return typeof issue.status === 'string' ? issue.status : (issue.status?.name ?? '')
}
const stateOptions: Array<{ value: IssueState; label: string }> = [
  { value: 'open', label: 'Open' },
  { value: 'closed', label: 'Closed' },
  { value: 'all', label: 'All' },
]
useQueryRef('project', projectParam, '')
// ?board=<Projects v2 id> shows that linked board's cached issues instead of a repo.
const boardParam = ref('')
useQueryRef('board', boardParam, '')
const boardProjects = computed(() => ghStore.linkedProjects.filter((p) => p.kind === 'v2'))
const classicProjects = computed(() => ghStore.linkedProjects.filter((p) => p.kind !== 'v2'))
const selectedBoard = computed(() => boardProjects.value.find((p) => p.id === boardParam.value))
const boardIssues = ref<GitHubIssue[]>([])
const boardLoading = ref(false)
const boardError = ref('')
const listLoading = computed(() => (selectedBoard.value ? boardLoading.value : ghStore.loading))
const listError = computed(() =>
  selectedBoard.value ? boardError.value : ghStore.error || ghStore.countsError,
)
let boardGeneration = 0
async function loadBoard(sync = false) {
  const board = selectedBoard.value
  const generation = ++boardGeneration
  boardError.value = ''
  if (!board) {
    boardIssues.value = []
    boardLoading.value = false
    return
  }
  boardLoading.value = true
  try {
    const issues = await ghStore.fetchProjectIssues(board.id, sync)
    if (generation === boardGeneration) boardIssues.value = issues
  } catch (e: unknown) {
    if (generation === boardGeneration)
      boardError.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (generation === boardGeneration) boardLoading.value = false
  }
}
watch(
  () => selectedBoard.value?.id,
  () => loadBoard(),
  { immediate: true },
)
useQueryRef(
  'state',
  state,
  'open',
  stateOptions.map((o) => o.value),
)
const primaryRepo = computed(() => guildStore.currentGuild?.primary_repo ?? '')
// The primary repo is a default, never an override: URL param > guild primary repo.
// '' means All projects.
const selectedRepo = computed({
  get: () => (projectParam.value === 'all' ? '' : projectParam.value || primaryRepo.value),
  set: (repo: string) => {
    projectParam.value = repo === primaryRepo.value ? '' : repo || 'all'
  },
})
const repoNames = computed(() => ghStore.guildRepos)
const filteredRepos = computed(() =>
  repoNames.value.filter((repo) => repo.toLowerCase().includes(projectSearch.value.toLowerCase())),
)
const scopedIssues = computed(() =>
  ghStore.issues.filter((issue) => repoNames.value.includes(issue.repo)),
)
function openIssueCount(repos: string[]) {
  return repos.every((repo) => ghStore.issueCounts[repo])
    ? repos.reduce((sum, repo) => sum + ghStore.issueCounts[repo]!.issues.open, 0)
    : '…'
}
function tabCount(itemKind: string, itemState: IssueState) {
  if (selectedBoard.value)
    return projectIssues.value.filter(
      (issue) =>
        isPr(issue) === (itemKind === 'pulls') &&
        (itemState === 'all' || issue.state === itemState),
    ).length
  const repos = selectedRepo.value ? [selectedRepo.value] : repoNames.value
  return repos.every((repo) => ghStore.issueCounts[repo])
    ? repos.reduce(
        (sum, repo) =>
          sum + ghStore.issueCounts[repo]![itemKind === 'pulls' ? 'pulls' : 'issues'][itemState],
        0,
      )
    : '…'
}
const listRepos = computed(() => (selectedRepo.value ? [selectedRepo.value] : repoNames.value))
const hasMore = computed(
  () => !selectedBoard.value && listRepos.value.some((repo) => ghStore.issuePages[repo]?.has_more),
)
function loadMore() {
  return ghStore.fetchIssues(listRepos.value, false, state.value, true, kind.value)
}
const projectIssues = computed(() =>
  selectedBoard.value
    ? boardIssues.value
    : scopedIssues.value.filter(
        (issue) => !selectedRepo.value || issue.repo === selectedRepo.value,
      ),
)
const switcherOpen = ref(false)
function selectRepo(repo: string) {
  boardParam.value = ''
  selectedRepo.value = repo
  switcherOpen.value = false
}
function selectBoard(id: string) {
  boardParam.value = id
  switcherOpen.value = false
}
// Close the project switcher when focus leaves it (outside click, Tab away).
function onSwitcherFocusOut(e: FocusEvent) {
  const box = e.currentTarget as HTMLElement
  if (!box.contains(e.relatedTarget as Node | null)) switcherOpen.value = false
}
const heading = computed(() =>
  selectedBoard.value
    ? selectedBoard.value.name
    : selectedRepo.value
      ? selectedRepo.value.split('/').pop()!
      : 'All projects',
)
const kindIssues = computed(() =>
  projectIssues.value.filter((issue) => isPr(issue) === (kind.value === 'pulls')),
)
const filteredIssues = computed(() =>
  kindIssues.value
    .filter(
      (issue) =>
        (state.value === 'all' || issue.state === state.value) &&
        `${issue.number} ${issue.title}`.toLowerCase().includes(search.value.toLowerCase()),
    )
    .sort((a, b) => {
      let result = 0
      switch (sort.value) {
        case 'created':
          result = a.created_at.localeCompare(b.created_at)
          break
        case 'updated':
          result = (a.updated_at ?? a.created_at).localeCompare(b.updated_at ?? b.created_at)
          break
        case 'priority':
          result = priorityRank(a) - priorityRank(b)
          break
        case 'assignee':
          result = assigneeName(a).localeCompare(assigneeName(b))
          break
        case 'title':
          result = a.title.localeCompare(b.title, undefined, { numeric: true })
          break
      }
      return (
        (sortDescending.value ? -1 : 1) *
        (result || a.number - b.number || a.repo.localeCompare(b.repo))
      )
    }),
)
// Footer total: the cached count for this kind/state when it's known and the list
// isn't searched, since only the loaded summaries are in filteredIssues.
const listTotal = computed(() => {
  const remote = tabCount(kind.value, state.value)
  return !search.value && typeof remote === 'number' && remote > filteredIssues.value.length
    ? remote
    : filteredIssues.value.length
})
function priorityRank(issue: GitHubIssue) {
  const names = [issue.priority, ...issue.labels.map((label) => label.name)]
  const ranks: Record<string, number> = {
    p0: 0,
    urgent: 0,
    critical: 0,
    p1: 1,
    high: 1,
    'high priority': 1,
    p2: 2,
    medium: 2,
    normal: 2,
    p3: 3,
    low: 3,
    p4: 4,
  }
  return Math.min(
    5,
    ...names.map((name) => ranks[(name ?? '').toLowerCase().replace(/^priority:\s*/, '')] ?? 5),
  )
}
function assigneeName(issue: GitHubIssue) {
  return (
    issue.assignees
      ?.map((assignee) => assignee.login)
      .sort()
      .join(', ') ?? ''
  )
}
// Page whole branches so a child never loses its parent at a page boundary.
const rowGroups = computed(() => {
  const listed = new Map<string, GitHubIssue>()
  for (const issue of filteredIssues.value) {
    for (const url of [issue.url, issue.html_url]) if (url) listed.set(url, issue)
  }
  const children = new Map<number, GitHubIssue[]>()
  const roots: GitHubIssue[] = []
  for (const issue of filteredIssues.value) {
    const parent = listed.get(issue.parent_issue_url ?? '')
    if (parent && parent.id !== issue.id) {
      const siblings = children.get(parent.id) ?? []
      siblings.push(issue)
      children.set(parent.id, siblings)
    } else roots.push(issue)
  }
  const visited = new Set<number>()
  type Row = { issue: GitHubIssue; depth: number; hasChildren: boolean }
  const groups: Row[][] = []
  const walk = (issue: GitHubIssue, depth: number, out: Row[], hidden = false) => {
    if (visited.has(issue.id)) return
    visited.add(issue.id)
    const descendants = children.get(issue.id) ?? []
    if (!hidden) out.push({ issue, depth, hasChildren: descendants.length > 0 })
    for (const child of descendants) {
      walk(child, depth + 1, out, hidden || collapsed.value.has(issue.id))
    }
  }
  // The second pass keeps malformed cycles visible without traversing them forever.
  for (const issue of [...roots, ...filteredIssues.value]) {
    if (visited.has(issue.id)) continue
    const group: Row[] = []
    walk(issue, 0, group)
    groups.push(group)
  }
  return groups
})
const pageCount = computed(() => Math.max(1, Math.ceil(rowGroups.value.length / PAGE_SIZE)))
const pageStart = computed(
  () => rowGroups.value.slice(0, (page.value - 1) * PAGE_SIZE).flat().length,
)
const pageRows = computed(() =>
  rowGroups.value.slice((page.value - 1) * PAGE_SIZE, page.value * PAGE_SIZE).flat(),
)
const pageIssues = computed(() => pageRows.value.map((row) => row.issue))
const selectedIssue = computed(
  () => filteredIssues.value.find((issue) => issue.id === selectedId.value) ?? pageIssues.value[0],
)

const scopeKey = computed(() => repoNames.value.join('\n'))
watch([scopeKey, selectedRepo, selectedBoard, kind, state, search, sort, sortDescending], () => {
  page.value = 1
  showDetail.value = false
  selectedId.value = null
})
watch(pageCount, (count) => {
  page.value = Math.min(page.value, count)
})
watch(page, () => {
  selectedId.value = null
})

function selectIssue(id: number) {
  selectedId.value = id
  showDetail.value = true
}

function loadIssues(silent = false) {
  return ghStore.fetchIssues(listRepos.value, silent, state.value, false, kind.value)
}
function refresh() {
  if (selectedBoard.value) return loadBoard(true)
  void ghStore.fetchIssueCounts(repoNames.value)
  return loadIssues()
}
function openSettings() {
  useUiStore().settingsRequest = 'projects'
}

// Any scope change (edit, guild primary repo loading) refetches immediately.
watch(scopeKey, () => ghStore.fetchIssueCounts(repoNames.value), { immediate: true })
watch(
  [scopeKey, selectedRepo, kind, state],
  () => {
    if (!selectedBoard.value) void loadIssues()
  },
  { immediate: true },
)
watch(selectedBoard, (board) => {
  if (!board) void loadIssues()
})

// One-time, confirmed import of the pre-#1453 browser-global list into a guild
// that has never saved a shared list (browse_repos null).
const legacyDismissed = ref(false)
const legacyRepos = computed(() =>
  !legacyDismissed.value && guildStore.currentGuild?.browse_repos == null ? readLegacyRepos() : [],
)
async function importLegacy() {
  try {
    await ghStore.setSelectedRepos(legacyRepos.value)
    localStorage.removeItem('gh_repos')
    projectParam.value = ''
  } catch {
    openSettings()
  }
}

let refreshTimer: ReturnType<typeof setInterval> | undefined
onMounted(() => {
  refreshTimer = setInterval(() => {
    if (!selectedBoard.value) {
      void loadIssues(true)
      void ghStore.fetchIssueCounts(repoNames.value)
    }
  }, 180_000)
})
onUnmounted(() => clearInterval(refreshTimer))
</script>
