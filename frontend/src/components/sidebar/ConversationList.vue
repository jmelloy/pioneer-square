<template>
  <div class="conversation-list">
    <div
      id="conversation-filters"
      class="toolbar-collapse"
      :class="{ collapsed: filtersCollapsed }"
      :inert="filtersCollapsed"
    >
      <div class="list-toolbar">
        <input
          v-model="search"
          class="conversation-search"
          type="search"
          aria-label="Search conversation names and messages"
          placeholder="Search names and messages…"
        />
        <div class="range-filter">
          <label class="archive-filter">
            <input v-model="includeArchived" type="checkbox" />
            Include archived
          </label>
          <select v-model="timeRange" class="filter-select" aria-label="Time range">
            <option v-for="opt in TIME_RANGES" :key="opt.label" :value="opt.hours">
              {{ opt.label }}
            </option>
          </select>
        </div>
      </div>
    </div>

    <EntityActions
      v-if="quickStartAgent && guildStore.currentGuild?.can_start_interactive !== false"
      kind="worker"
      :id="quickStartAgent.workerId!"
      :entity-state="quickStartAgent.state"
      quick-start
    />

    <form class="ask-foreman" @submit.prevent="askForeman">
      <label for="ask-foreman-input" class="visually-hidden">Ask the Foreman</label>
      <input
        id="ask-foreman-input"
        v-model="askText"
        class="ask-input"
        type="text"
        placeholder="Ask the Foreman (starts a conversation)…"
        autocomplete="off"
      />
      <button type="submit" class="ask-send" :disabled="!askText.trim()" aria-label="Send">
        ▸
      </button>
    </form>
    <p v-if="askError" class="ask-error" role="alert">{{ askError }}</p>

    <div class="rows">
      <ConversationListRow v-if="guildConversation" :conversation="guildConversation" pinned />
      <div v-if="loading || (loadingMore && !sidebarEntries.length)" class="empty-state">
        Loading…
      </div>
      <div v-else-if="loadError" class="empty-state" role="alert">
        {{ loadError }}
        <button class="load-more" :disabled="loadingMore" @click="loadMore">Retry</button>
      </div>
      <div v-else-if="sidebarEntries.length === 0" class="empty-state">
        {{
          search.trim() || conversationsStore.conversations.length
            ? 'No matching conversations.'
            : 'No conversations yet. Send a message to the Foreman to start one.'
        }}
      </div>
      <template v-for="entry in sidebarEntries" :key="entry.key">
        <TaskTreeRow
          v-if="entry.task"
          :task="{ ...entry.task, children: [] }"
          :depth="0"
          conversation-entry
          :context="conversationContext(entry.task)"
        />
        <ConversationListRow
          v-else
          :conversation="entry.conversation!"
          :tasks="tasksByConversation.get(entry.conversation!.id)"
        />
      </template>
      <button v-if="hasMore" class="load-more" :disabled="loading || loadingMore" @click="loadMore">
        {{ loadingMore ? 'Loading…' : 'Load more' }}
      </button>
      <div v-if="showUngrouped" class="ungrouped">
        <div class="ungrouped-header" @click="ungroupedOpen = !ungroupedOpen">
          <span class="collapse-icon">{{ ungroupedOpen ? '▾' : '▸' }}</span>
          Ungrouped tasks
        </div>
        <template v-if="ungroupedOpen">
          <TaskTreeRow v-for="task in ungroupedTasks" :key="task.id" :task="task" :depth="0" />
        </template>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { useGuildStore } from '../../stores/guild'
import { useConversationsStore, type ConversationListOptions } from '../../stores/conversations'
import { useTasksStore } from '../../stores/tasks'
import { useAgentsStore } from '../../stores/agents'
import EntityActions from '../log-pane/EntityActions.vue'
import { api } from '../../utils/api'
import type { Conversation, Task, TaskTreeData, TaskTreeNode } from '../../types'
import ConversationListRow from './ConversationListRow.vue'
import TaskTreeRow from './TaskTreeRow.vue'

defineProps<{ filtersCollapsed?: boolean }>()

const TIME_RANGES: Array<{ hours: number; label: string }> = [
  { hours: 0, label: 'Any time' },
  { hours: 24, label: 'Last 24h' },
  { hours: 24 * 7, label: 'Last 7 days' },
  { hours: 24 * 30, label: 'Last 30 days' },
]
const PAGE_SIZE = 100

const guildStore = useGuildStore()
const conversationsStore = useConversationsStore()
const loading = ref(false)
const includeArchived = ref(false)
const search = ref('')
const timeRange = ref(0)
const updatedSince = ref<string>()
const loadingMore = ref(false)
const hasMore = ref(false)
const loadError = ref('')
const tasksStore = useTasksStore()
const agentsStore = useAgentsStore()
const quickStartAgent = computed(() =>
  agentsStore.agents.find(
    (agent) => agent.workerId && ['idle', 'error'].includes(agent.state) && !agent.taskId,
  ),
)
const ungrouped = ref<TaskTreeNode[]>([])
// Task trees come with each list page; kept apart from the store, whose merge keeps newer copies.
const listTasks = ref(new Map<number, TaskTreeNode[]>())
const ungroupedOpen = ref(true)

const listedConversations = ref<Conversation[]>([])
let browseFilters = { includeArchived: false, timeRange: 0 }
watch(
  () => !!search.value.trim(),
  (searching) => {
    if (searching) {
      browseFilters = { includeArchived: includeArchived.value, timeRange: timeRange.value }
      includeArchived.value = true
      timeRange.value = 24 * 7
    } else {
      includeArchived.value = browseFilters.includeArchived
      timeRange.value = browseFilters.timeRange
    }
  },
  { flush: 'sync' },
)

const guildConversation = computed(() => conversationsStore.guildConversation)

const askText = ref('')
const askError = ref('')
function askForeman() {
  const content = askText.value.trim()
  if (!content) return
  const sent = guildStore.sendMessage({ type: 'chat', from: 'user', to: 'foreman', content })
  if (!sent) {
    askError.value = 'Not connected. Message not sent.'
    return
  }
  askError.value = ''
  askText.value = ''
  conversationsStore.expectNewConversation()
}

const filteredConversations = computed(() =>
  listedConversations.value
    .map((result) => conversationsStore.conversations.find((c) => c.id === result.id) ?? result)
    .filter((conversation) => conversation.kind !== 'guild')
    .filter((conversation) => includeArchived.value || conversation.status === 'active')
    .filter(
      (conversation) =>
        !updatedSince.value ||
        Date.parse(conversation.updated_at) >= Date.parse(updatedSince.value),
    ),
)

const interactiveTasks = computed(() =>
  tasksStore.liveTasks.filter((task) => task.task_type === 'interactive'),
)

const sidebarEntries = computed(() => {
  const query = search.value.trim().toLowerCase()
  const tasks = interactiveTasks.value.filter(
    (task) =>
      (!query ||
        [task.name, task.description, task.id, conversationContext(task)].some((text) =>
          text?.toLowerCase().includes(query),
        )) &&
      (!updatedSince.value ||
        (task.created_at && Date.parse(task.created_at) >= Date.parse(updatedSince.value))),
  )
  return [
    ...filteredConversations.value.map((conversation) => ({
      key: `conversation-${conversation.id}`,
      conversation,
      task: undefined,
      date: conversation.updated_at,
    })),
    ...tasks.map((task) => ({
      key: task.id,
      task,
      conversation: undefined,
      date: task.created_at ?? '',
    })),
  ].sort(
    (a, b) =>
      Number(!!b.task) - Number(!!a.task) ||
      Date.parse(b.date) - Date.parse(a.date) ||
      b.key.localeCompare(a.key, undefined, { numeric: true }),
  )
})

function conversationContext(task: Task): string {
  const ids = task.conversation_ids ?? (task.conversation_id == null ? [] : [task.conversation_id])
  return ids
    .map(
      (id) =>
        conversationsStore.conversations.find((conversation) => conversation.id === id)?.name ||
        `Conversation ${id}`,
    )
    .join(', ')
}

// Keep nested navigation unless the interactive session is visible at the top level.
function withoutPromotedTasks(tasks: TaskTreeNode[]): TaskTreeNode[] {
  return tasks.flatMap((task) => {
    const children = withoutPromotedTasks(task.children)
    return sidebarEntries.value.some((entry) => entry.task?.id === task.id)
      ? children
      : [{ ...task, children }]
  })
}

const tasksByConversation = computed(
  () =>
    new Map<number, TaskTreeNode[]>(
      [...listTasks.value].map(([id, tasks]) => [id, withoutPromotedTasks(tasks)]),
    ),
)
const ungroupedTasks = computed(() => withoutPromotedTasks(ungrouped.value))
const wantUngrouped = computed(() => includeArchived.value && !search.value.trim())
const showUngrouped = computed(() => !!ungroupedTasks.value.length && wantUngrouped.value)

function storeTasks(results: Conversation[]) {
  const next = new Map(listTasks.value)
  for (const c of results) next.set(c.id, c.tasks ?? [])
  listTasks.value = next
}

// ponytail: /tasks/tree only feeds "Ungrouped tasks"; it still caps at its 200 oldest tasks.
async function fetchUngrouped() {
  const guildId = guildStore.currentGuild?.id
  if (!guildId || !wantUngrouped.value) return
  try {
    const result = await api<TaskTreeData>(`/guilds/${guildId}/tasks/tree`)
    if (guildId === guildStore.currentGuild?.id) ungrouped.value = result.ungrouped
  } catch (e) {
    console.error('Failed to fetch task tree', e)
  }
}

// Re-read the loaded pages' task trees when any task appears or changes state.
async function refreshTasks() {
  const guildId = guildStore.currentGuild?.id
  const generation = requestGeneration
  if (guildId && nextOffset) {
    try {
      const results = await conversationsStore.fetchConversations(guildId, {
        ...listOptions,
        offset: 0,
        limit: Math.min(nextOffset, 200),
      })
      if (generation === requestGeneration) storeTasks(results)
    } catch (e) {
      console.error('Failed to refresh conversation tasks', e)
    }
  }
  void fetchUngrouped()
}

let treeTimer: ReturnType<typeof setTimeout> | undefined
watch(
  () => tasksStore.tasks.map((t) => t.state).join(','),
  () => {
    clearTimeout(treeTimer)
    treeTimer = setTimeout(refreshTasks, 1500)
  },
)
onUnmounted(() => clearTimeout(treeTimer))

let requestGeneration = 0
let nextOffset = 0
let listOptions: ConversationListOptions = {}

async function loadPage(guildId: string, generation: number, append = false) {
  loadError.value = ''
  if (append) loadingMore.value = true
  try {
    const results = await conversationsStore.fetchConversations(guildId, {
      ...listOptions,
      offset: nextOffset,
    })
    if (generation !== requestGeneration) return
    storeTasks(results)
    listedConversations.value = [
      ...new Map([...listedConversations.value, ...results].map((c) => [c.id, c])).values(),
    ]
    nextOffset += results.length
    hasMore.value = results.length === PAGE_SIZE
  } catch (error) {
    if (generation === requestGeneration) {
      loadError.value = 'Could not load conversations. Please try again.'
      console.error('Failed to load conversations', error)
    }
  } finally {
    if (generation === requestGeneration) {
      loading.value = false
      loadingMore.value = false
    }
  }
}

function loadMore() {
  const guildId = guildStore.currentGuild?.id
  if (guildId && !loading.value && !loadingMore.value) {
    void loadPage(guildId, requestGeneration, true)
  }
}

watch(
  [() => guildStore.currentGuild?.id, () => search.value.trim(), includeArchived, timeRange],
  ([guildId, query], _, onCleanup) => {
    const generation = ++requestGeneration
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    onCleanup(() => {
      controller.abort()
      clearTimeout(timer)
    })
    nextOffset = 0
    listedConversations.value = []
    hasMore.value = false
    loadError.value = ''
    loadingMore.value = false
    loading.value = !!guildId
    updatedSince.value = timeRange.value
      ? new Date(Date.now() - timeRange.value * 3_600_000).toISOString()
      : undefined
    listOptions = {
      status: includeArchived.value ? undefined : 'active',
      q: query || undefined,
      updatedSince: updatedSince.value,
      limit: PAGE_SIZE,
      signal: controller.signal,
    }
    if (!guildId) return
    if (query) {
      timer = setTimeout(() => void loadPage(guildId, generation), 250)
    } else {
      void loadPage(guildId, generation)
    }
  },
  { immediate: true },
)

watch(
  [() => guildStore.currentGuild?.id, wantUngrouped],
  () => {
    ungrouped.value = []
    void fetchUngrouped()
  },
  { immediate: true },
)
onUnmounted(() => requestGeneration++)
onUnmounted(
  guildStore.subscribeWS((data) => {
    if (
      search.value.trim() ||
      (data.type !== 'conversation-created' && data.type !== 'conversation-updated')
    )
      return
    const conversation = conversationsStore.conversations.find((c) => c.id === data.conversationId)
    if (conversation && !listedConversations.value.some((c) => c.id === conversation.id)) {
      listedConversations.value.unshift(conversation)
    }
  }),
)
</script>

<style scoped>
.conversation-list {
  flex: 1;
  min-height: 0;
  max-height: 100%;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

/* grid 1fr→0fr animates to the content's natural height without a magic max-height */
.toolbar-collapse {
  display: grid;
  grid-template-rows: 1fr;
  flex-shrink: 0;
  transition: grid-template-rows 0.2s ease;
}

.toolbar-collapse.collapsed {
  grid-template-rows: 0fr;
}

.toolbar-collapse > .list-toolbar {
  min-height: 0;
  overflow: hidden;
}

.toolbar-collapse.collapsed > .list-toolbar {
  padding-block: 0;
  border-bottom-width: 0;
}

@media (prefers-reduced-motion: reduce) {
  .toolbar-collapse,
  .toolbar-collapse > .list-toolbar {
    transition: none;
  }
}

.list-toolbar {
  transition:
    padding 0.2s ease,
    border-bottom-width 0.2s ease;
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 8px 10px;
  border-bottom: 1px solid var(--color-brass-dark);
  flex-shrink: 0;
}

.conversation-search {
  font: var(--text-input) / var(--leading-heading) var(--font-ui);
  min-width: 0;
  width: 100%;
  box-sizing: border-box;
  padding: 6px 8px;
  background: var(--color-bg);
  border: 1px solid var(--color-brass-dark);
  color: var(--color-text);
}

.range-filter {
  display: flex;
  gap: 4px;
}

.filter-select {
  flex: 1;
  font: var(--text-input) / var(--leading-heading) var(--font-ui);
  min-width: 0;
  padding: 3px 4px;
  background: var(--color-bg);
  border: 1px solid var(--color-brass-dark);
  color: var(--color-text);
}

.ungrouped-header {
  display: flex;
  align-items: center;
  gap: 5px;
  padding: 6px 10px;
  cursor: pointer;
  min-height: 44px;
  font-size: var(--text-small);
  font-style: italic;
  color: var(--color-text-dim);
  border-bottom: 1px solid var(--color-brass-dark);
}

.collapse-icon {
  font-size: 9px;
  width: 10px;
}

.archive-filter {
  display: flex;
  align-items: center;
  gap: 4px;
  font: var(--text-small) / var(--leading-body) var(--font-ui);
  color: var(--color-text-dim);
  cursor: pointer;
}

.load-more {
  display: block;
  margin: 8px auto;
  padding: 6px 12px;
  font: var(--text-small) / var(--leading-body) var(--font-ui);
  color: var(--color-brass-light);
  background: var(--color-bg);
  border: 1px solid var(--color-brass-dark);
  cursor: pointer;
}

.load-more:disabled {
  opacity: 0.6;
  cursor: default;
}

.rows {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior-y: contain;
}

@media (max-width: 1024px) {
  .archive-filter,
  .load-more,
  .filter-select,
  .conversation-search {
    min-height: 44px;
  }

  /* Scroll filters with the rows so they cannot consume the whole phone viewport. */
  .conversation-list {
    overflow-y: auto;
    overscroll-behavior-y: contain;
  }

  .rows {
    flex: 0 0 auto;
    overflow: visible;
    padding-bottom: 8px;
  }
}

.empty-state {
  padding: 24px 12px;
  text-align: center;
  color: var(--color-text-dim);
  font-size: var(--text-body);
  line-height: var(--leading-body);
  font-style: italic;
}

.ask-foreman {
  display: flex;
  gap: 6px;
  padding: 8px 10px;
  border-bottom: 1px solid var(--color-brass-dark);
}

.ask-input {
  flex: 1;
  min-width: 0;
  padding: 8px 10px;
  background: #100a04;
  border: 1px solid var(--color-brass-dark);
  border-radius: 3px;
  color: var(--color-text);
  font: var(--text-input) / 1.5 var(--font-ui);
}

.ask-send {
  min-width: 36px;
  border: 1px solid var(--color-brass);
  border-radius: 3px;
  background: linear-gradient(var(--color-brass-light), var(--color-brass));
  color: #201400;
  cursor: pointer;
}

.ask-send:disabled {
  opacity: 0.45;
  cursor: default;
}

@media (max-width: 700px) {
  .ask-send {
    min-width: 44px;
    min-height: 44px;
  }
}

.ask-error {
  margin: 4px 10px;
  font-size: var(--text-caption);
  color: var(--color-red);
}

.visually-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
  white-space: nowrap;
}
</style>
