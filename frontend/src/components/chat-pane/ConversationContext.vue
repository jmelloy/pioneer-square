<template>
  <div class="conversation-context">
    <template v-if="conversation">
      <section class="ctx-section">
        <h3 class="ctx-label">Context</h3>
        <div v-if="usage" class="meter-row">
          <span>{{ percent }}% full</span>
          <span class="mono">{{ formatK(usage.tokens) }} / {{ formatK(usage.budget) }}</span>
        </div>
        <div
          v-if="usage"
          class="meter"
          role="meter"
          :aria-valuenow="usage.tokens"
          aria-valuemin="0"
          :aria-valuemax="usage.budget"
          aria-label="Foreman context used"
        >
          <div class="meter-fill" :class="meterLevel" :style="{ width: percent + '%' }"></div>
        </div>
        <p v-else class="ctx-empty">{{ usageError || 'Loading…' }}</p>
        <p v-if="meterLevel === 'full'" class="ctx-warn">
          The Foreman stops when history passes the budget. Start a new conversation to continue.
        </p>
        <button type="button" class="ctx-action" @click="showHistory = true">
          Inspect history →
        </button>
      </section>
      <Teleport to="body">
        <DebugSidebar v-if="showHistory" :conversation-id="conversation.id" @close="closeHistory" />
      </Teleport>

      <section v-if="!isGuild" class="ctx-section">
        <h3 class="ctx-label">Tasks · {{ tasks.length }}</h3>
        <p v-if="!tasks.length" class="ctx-empty">No open tasks.</p>
        <div v-else class="ctx-tree">
          <TaskTreeRow v-for="task in taskTree" :key="task.id" :task="task" :depth="0" />
        </div>
      </section>

      <section v-if="issues.length || pulls.length" class="ctx-section">
        <h3 class="ctx-label">Linked</h3>
        <ul class="ctx-list">
          <li v-for="issue in issues" :key="issue.url" class="link-row">
            <span
              class="link-state"
              :class="'link-' + issue.state"
              role="img"
              :aria-label="`Issue ${issue.state}`"
              >{{ issue.state === 'closed' ? '✓' : '○' }}</span
            >
            <a class="mono" :href="issue.url" :title="issue.ref" target="_blank" rel="noopener">{{
              issue.label
            }}</a>
            <span v-if="issue.title" class="link-title" :title="issue.title">{{
              issue.title
            }}</span>
          </li>
          <li v-for="pr in pulls" :key="pr.url" class="link-row">
            <span
              class="link-state"
              :class="'link-' + pr.state"
              role="img"
              :aria-label="`Pull request ${pr.state}`"
              >⇄</span
            >
            <a class="mono" :href="pr.url" target="_blank" rel="noopener">{{ pr.label }}</a>
            <span class="link-title" :title="pr.taskName">{{ pr.state }} · {{ pr.taskName }}</span>
          </li>
        </ul>
      </section>

      <section v-if="files.length || hasPrevious" class="ctx-section">
        <h3 class="ctx-label">Files · {{ files.length }}</h3>
        <ul v-artifacts class="ctx-list">
          <li v-for="file in files" :key="file.url">
            <a class="file-link" :href="file.url" target="_blank" rel="noopener">{{ file.name }}</a>
          </li>
        </ul>
        <p v-if="files.length" class="ctx-empty">
          The Foreman sees these as links, not their contents.
        </p>
        <button
          v-if="hasPrevious"
          type="button"
          class="ctx-action earlier-files"
          :disabled="historyLoading"
          @click="loadHistory(true)"
        >
          {{ historyLoading ? 'Loading…' : 'Load earlier files' }}
        </button>
      </section>
      <p v-if="historyError" class="ctx-empty" role="alert">{{ historyError }}</p>
    </template>

    <template v-if="!conversation || isGuild">
      <section class="ctx-section">
        <h3 class="ctx-label">Guild</h3>
        <ul class="ctx-list">
          <li v-for="row in queue" :key="row.state" class="task-row">
            <span>{{ row.state }}</span>
            <span class="mono">{{ row.count }}</span>
          </li>
        </ul>
        <p v-if="!queue.length" class="ctx-empty">No open tasks.</p>
        <button
          v-if="conversationsStore.guildConversation && !conversation"
          type="button"
          class="guild-link"
          @click="openGuild"
        >
          Open Guild conversation →
        </button>
      </section>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useConversationsStore } from '../../stores/conversations'
import { useGuildStore } from '../../stores/guild'
import { useTasksStore } from '../../stores/tasks'
import { useUiStore } from '../../stores/ui'
import { useGitHubStore } from '../../stores/github'
import { api } from '../../utils/api'
import { mergeConversationMessages, previousMessagePage } from '../../utils/conversationHistory'
import DebugSidebar from '../DebugSidebar.vue'
import TaskTreeRow from '../sidebar/TaskTreeRow.vue'
import { vArtifacts } from '../../utils/artifacts'
import type { ChatMessage, Task, TaskTreeNode } from '../../types'

interface ContextUsage {
  tokens: number
  budget: number
}

const uiStore = useUiStore()
const guildStore = useGuildStore()
const tasksStore = useTasksStore()
const conversationsStore = useConversationsStore()
const githubStore = useGitHubStore()

const conversationId = computed(() => {
  const match = /^conversation-(\d+)$/.exec(uiStore.activeTab)
  return match ? Number(match[1]) : null
})
const conversation = computed(() =>
  conversationsStore.conversations.find((c) => c.id === conversationId.value),
)

const isGuild = computed(() => conversation.value?.kind === 'guild')

function inConversation(task: Task, id: number): boolean {
  return (task.conversation_ids ?? [task.conversation_id]).includes(id)
}

// Same shape as the old sidebar drawer: the conversation's root tasks with their subtasks,
// kept only while some task in the tree is unfinished.
const taskTree = computed<TaskTreeNode[]>(() => {
  const id = conversationId.value
  if (id == null) return []
  const all = tasksStore.tasks
  const children = new Map<string, Task[]>()
  for (const task of all)
    if (task.parent_task_id)
      children.set(task.parent_task_id, [...(children.get(task.parent_task_id) ?? []), task])
  const build = (task: Task): TaskTreeNode => ({
    ...task,
    children: (children.get(task.id) ?? []).map(build),
  })
  const live = (node: TaskTreeNode): boolean => !node.finished_at || node.children.some(live)
  const ids = new Set(all.filter((t) => inConversation(t, id)).map((t) => t.id))
  return all
    .filter((t) => ids.has(t.id) && !(t.parent_task_id && ids.has(t.parent_task_id)))
    .map(build)
    .filter(live)
})

const tasks = computed(() => {
  const flat = (nodes: TaskTreeNode[]): TaskTreeNode[] =>
    nodes.flatMap((n) => [n, ...flat(n.children)])
  return flat(taskTree.value).filter((t) => !t.finished_at)
})

const queue = computed(() => {
  const counts = new Map<string, number>()
  for (const task of tasksStore.liveTasks) counts.set(task.state, (counts.get(task.state) ?? 0) + 1)
  return [...counts].map(([state, count]) => ({ state, count }))
})

const usage = ref<ContextUsage | null>(null)
const usageError = ref('')
const percent = computed(() =>
  usage.value ? Math.min(100, Math.round((usage.value.tokens / usage.value.budget) * 100)) : 0,
)
const meterLevel = computed(() =>
  percent.value >= 100 ? 'full' : percent.value >= 75 ? 'high' : 'ok',
)

// Refetch after each Foreman reply in this conversation, when its history grows.
const foremanReplies = computed(
  () =>
    guildStore.messages.filter(
      (msg) => msg.conversationId === conversationId.value && msg.from === 'foreman',
    ).length,
)

// Finished tasks (often the ones with merged PRs) leave the live store, so fetch them too.
const conversationTasks = ref<Task[]>([])
const linkedTasks = computed(() => {
  const id = conversationId.value
  if (id == null) return []
  const byId = new Map(conversationTasks.value.map((task) => [task.id, task]))
  // Live rows win, but they lack issue_title, which only the fetched rows carry.
  for (const task of tasksStore.tasks)
    if (inConversation(task, id))
      byId.set(task.id, {
        ...task,
        issue_title: task.issue_title ?? byId.get(task.id)?.issue_title,
      })
  return [...byId.values()]
})

const issues = computed(() => {
  const refs = new Map<string, { repo: string; number: number }>()
  for (const i of conversation.value?.linked_issues ?? [])
    refs.set(`${i.repo}#${i.issue_number}`, { repo: i.repo, number: i.issue_number })
  for (const t of linkedTasks.value)
    if (t.issue_repo && t.issue_number != null)
      refs.set(`${t.issue_repo}#${t.issue_number}`, { repo: t.issue_repo, number: t.issue_number })
  return [...refs].map(([ref, { repo, number }]) => {
    const cached = githubStore.issues.find((c) => c.repo === repo && c.number === number)
    // The GitHub cache can be empty; tasks carry webhook-fed issue state and title.
    const task = linkedTasks.value.find((t) => t.issue_repo === repo && t.issue_number === number)
    const known = cached?.state ?? task?.issue_state
    return {
      ref,
      url: `https://github.com/${repo}/issues/${number}`,
      // ponytail: short repo name; the full name is in the tooltip.
      label: `${repo.split('/').pop()}#${number}`,
      title: cached?.title ?? task?.issue_title ?? undefined,
      state: known === 'open' || known === 'closed' ? known : 'unknown',
    }
  })
})

const pulls = computed(() => {
  const seen = new Map<string, { url: string; label: string; state: string; taskName: string }>()
  for (const task of linkedTasks.value) {
    if (!task.pr_url || seen.has(task.pr_url)) continue
    const state =
      task.pr_state === 'merged' || task.completion_reason === 'pr_merged'
        ? 'merged'
        : task.completion_reason === 'pr_closed_unmerged'
          ? 'closed'
          : (task.pr_state ?? 'open')
    const number = task.pr_url.match(/\/pull\/(\d+)/)?.[1]
    seen.set(task.pr_url, {
      url: task.pr_url,
      label: number ? `PR #${number}` : 'PR',
      state,
      taskName: task.name || task.id,
    })
  }
  return [...seen.values()]
})

async function loadTasks() {
  const guildId = guildStore.currentGuild?.id
  const id = conversationId.value
  conversationTasks.value = []
  if (!guildId || id == null) return
  try {
    const tasks = await api<Task[]>(`/guilds/${guildId}/tasks?conversation_id=${id}`)
    if (id === conversationId.value) conversationTasks.value = tasks
  } catch {
    // Live tasks still show; finished ones are extra.
  }
}

// Uploads are posted as markdown links to /api/artifacts/…; images use ![name](url).
const ARTIFACT_LINK = /!?\[([^\]]*)\]\(([^)\s]*\/api\/artifacts\/[^)\s]*)\)/g
const history = ref<ChatMessage[]>([])
const hasPrevious = ref(false)
const historyLoading = ref(false)
const historyError = ref('')
let historyRequest = 0
const files = computed(() => {
  const live = guildStore.messages.filter(
    (msg) => (msg as ChatMessage).conversationId === conversationId.value,
  )
  const found = new Map<string, string>()
  for (const msg of [...history.value, ...live])
    for (const [, name, url] of String(msg.content ?? '').matchAll(ARTIFACT_LINK))
      if (!found.has(url)) found.set(url, name || 'file')
  return [...found].map(([url, name]) => ({ url, name }))
})

async function loadHistory(earlier = false) {
  const guildId = guildStore.currentGuild?.id
  const id = conversationId.value
  if (!guildId || id == null || historyLoading.value) return
  const mine = historyRequest
  const cursor = earlier ? previousMessagePage(history.value) : {}
  historyLoading.value = true
  historyError.value = ''
  try {
    const page = await conversationsStore.fetchConversationMessages(guildId, id, {
      ...cursor,
      limit: cursor.before ? 100 : 50,
    })
    if (mine !== historyRequest) return
    history.value = mergeConversationMessages(history.value, page.messages)
    hasPrevious.value = page.has_previous
  } catch {
    if (mine === historyRequest) historyError.value = 'Could not load files. Try again.'
  } finally {
    if (mine === historyRequest) historyLoading.value = false
  }
}

let request = 0
async function loadUsage() {
  const guildId = guildStore.currentGuild?.id
  const id = conversationId.value
  if (!guildId || id == null) return
  const mine = ++request
  try {
    const result = await api<ContextUsage>(`/api/guilds/${guildId}/conversations/${id}/context`)
    if (mine === request) {
      usage.value = result
      usageError.value = ''
    }
  } catch {
    if (mine === request) usageError.value = 'Context size unavailable.'
  }
}

watch(
  [conversationId, () => guildStore.currentGuild?.id],
  (_, __, onCleanup) => {
    onCleanup(() => historyRequest++)
    history.value = []
    hasPrevious.value = false
    historyLoading.value = false
    historyError.value = ''
    usage.value = null
    void loadUsage()
    void loadHistory()
    void loadTasks()
  },
  { immediate: true },
)
watch(foremanReplies, () => void loadUsage())

const showHistory = ref(false)
function closeHistory() {
  showHistory.value = false
  void loadUsage()
}
watch(conversationId, () => (showHistory.value = false))

function openGuild() {
  const id = conversationsStore.guildConversation?.id
  if (id != null) uiStore.selectConversation(id)
}

function formatK(tokens: number): string {
  return tokens >= 1000 ? `${Math.round(tokens / 1000)}k` : String(tokens)
}
</script>

<style scoped>
.conversation-context {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
}

.ctx-section {
  padding: 12px 14px;
  border-bottom: 1px solid #49301480;
}

.ctx-label {
  margin: 0 0 8px;
  font-size: var(--text-caption);
  font-weight: 600;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  color: var(--color-text-dim);
}

.link-row {
  display: flex;
  align-items: baseline;
  gap: 6px;
  min-width: 0;
}
.link-state {
  flex-shrink: 0;
  width: 1em;
  color: var(--color-text-dim);
}
.link-open {
  color: var(--color-green);
}
.link-merged {
  color: var(--color-gem);
}
.link-title {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--color-text-dim);
}

.file-link {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--color-teal);
}

.ctx-tree {
  margin: 0 -14px;
}

.ctx-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: var(--text-small);
}

.task-row,
.meter-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  font-size: var(--text-small);
}

.guild-link,
.ctx-action {
  background: none;
  border: none;
  padding: 0;
  color: var(--color-text);
  font: inherit;
  text-align: left;
  cursor: pointer;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.guild-link:hover,
.ctx-action:hover {
  color: var(--color-brass-light);
}

.guild-link,
.ctx-action {
  margin-top: 10px;
  color: var(--color-teal);
}

.meter {
  height: 6px;
  margin-top: 6px;
  background: var(--color-bg-tertiary);
  border-radius: 2px;
  overflow: hidden;
}
.meter-fill {
  height: 100%;
  background: var(--color-green);
}
.meter-fill.high {
  background: var(--color-amber);
}
.meter-fill.full {
  background: var(--color-red);
}

.ctx-empty,
.ctx-warn {
  margin: 0;
  font-size: var(--text-small);
  color: var(--color-text-dim);
}
.ctx-warn {
  margin-top: 6px;
  color: var(--color-orange);
}

.mono {
  font-family: var(--font-mono);
  color: var(--color-text-dim);
}
a.mono:hover {
  color: var(--color-brass-light);
}

@media (max-width: 1024px) {
  .link-row a,
  .file-link,
  .ctx-action,
  .guild-link {
    display: inline-flex;
    align-items: center;
    min-height: 44px;
  }
  .ctx-action,
  .guild-link {
    margin-top: 0;
  }
}
</style>
