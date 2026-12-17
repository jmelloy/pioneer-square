<template>
  <div class="conversation-list">
    <div
      id="conversation-filters"
      class="toolbar-collapse"
      :class="{ collapsed: filtersCollapsed }"
      :inert="filtersCollapsed"
    >
      <div class="list-toolbar">
        <div class="status-filter">
          <button
            v-for="opt in FILTER_OPTIONS"
            :key="opt.value"
            class="filter-btn"
            :class="{ active: statusFilter === opt.value }"
            @click="setFilter(opt.value)"
          >
            {{ opt.label }}
          </button>
        </div>
        <div class="range-filter">
          <select v-model="timeRange" class="filter-select" aria-label="Time range">
            <option v-for="opt in TIME_RANGES" :key="opt.label" :value="opt.hours">
              {{ opt.label }}
            </option>
          </select>
          <select v-model="limit" class="filter-select" aria-label="Number of conversations">
            <option v-for="n in LIMITS" :key="n" :value="n">{{ n ? `Last ${n}` : 'All' }}</option>
          </select>
        </div>
        <input
          v-model="search"
          class="conversation-search"
          type="search"
          aria-label="Search conversation names and messages"
          placeholder="Search names and messages…"
        />
      </div>
    </div>

    <div class="rows">
      <div v-if="loading || searching" class="empty-state">Loading…</div>
      <div v-else-if="searchError" class="empty-state" role="alert">{{ searchError }}</div>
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
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useGuildStore } from '../../stores/guild'
import { useConversationsStore } from '../../stores/conversations'
import { useTasksStore } from '../../stores/tasks'
import { api } from '../../utils/api'
import type {
  Conversation,
  ConversationStatus,
  Task,
  TaskTreeData,
  TaskTreeNode,
} from '../../types'
import ConversationListRow from './ConversationListRow.vue'
import TaskTreeRow from './TaskTreeRow.vue'

defineProps<{ filtersCollapsed?: boolean }>()

const TIME_RANGES: Array<{ hours: number; label: string }> = [
  { hours: 0, label: 'Any time' },
  { hours: 24, label: 'Last 24h' },
  { hours: 24 * 7, label: 'Last 7 days' },
  { hours: 24 * 30, label: 'Last 30 days' },
]
const LIMITS = [25, 50, 100, 0]

const FILTER_OPTIONS: Array<{ value: ConversationStatus | undefined; label: string }> = [
  { value: undefined, label: 'All' },
  { value: 'active', label: 'Active' },
  { value: 'archived', label: 'Archived' },
  { value: 'closed', label: 'Closed' },
]

const guildStore = useGuildStore()
const conversationsStore = useConversationsStore()
const loading = ref(false)
const statusFilter = ref<ConversationStatus | undefined>('active')
const search = ref('')
const timeRange = ref(0)
const limit = ref(100)
const tasksStore = useTasksStore()
const tree = ref<TaskTreeData | null>(null)
const ungroupedOpen = ref(true)

const searchResults = ref<Conversation[] | null>(null)
const searching = ref(false)
const searchError = ref('')

const filteredConversations = computed(() =>
  (searchResults.value ?? conversationsStore.conversations)
    .map((result) => conversationsStore.conversations.find((c) => c.id === result.id) ?? result)
    .filter((conversation) => !statusFilter.value || conversation.status === statusFilter.value)
    .filter(
      (conversation) =>
        !timeRange.value ||
        Date.now() - new Date(conversation.updated_at).getTime() <= timeRange.value * 3_600_000,
    ),
)

const interactiveTasks = computed(() =>
  tasksStore.liveTasks.filter((task) => task.task_type === 'interactive'),
)

const sidebarEntries = computed(() => {
  const query = search.value.trim().toLowerCase()
  const tasks = interactiveTasks.value.filter(
    (task) =>
      (!statusFilter.value || statusFilter.value === 'active') &&
      (!query ||
        [task.name, task.description, task.id, conversationContext(task)].some((text) =>
          text?.toLowerCase().includes(query),
        )) &&
      (!timeRange.value ||
        (task.created_at &&
          Date.now() - Date.parse(task.created_at) <= timeRange.value * 3_600_000)),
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
  ]
    .sort(
      (a, b) =>
        Number(!!b.task) - Number(!!a.task) ||
        Date.parse(b.date) - Date.parse(a.date) ||
        b.key.localeCompare(a.key, undefined, { numeric: true }),
    )
    .slice(0, limit.value || undefined)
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
      tree.value?.conversations.map((c) => [c.id, withoutPromotedTasks(c.tasks)]) ?? [],
    ),
)
const ungroupedTasks = computed(() => withoutPromotedTasks(tree.value?.ungrouped ?? []))
const showUngrouped = computed(
  () => !!ungroupedTasks.value.length && !statusFilter.value && !search.value.trim(),
)

async function fetchTree() {
  const guildId = guildStore.currentGuild?.id
  if (!guildId) return
  try {
    tree.value = await api<TaskTreeData>(`/guilds/${guildId}/tasks/tree`)
  } catch (e) {
    console.error('Failed to fetch task tree', e)
  }
}

// Refetch the task tree (debounced) when any task appears or changes state.
let treeTimer: ReturnType<typeof setTimeout> | undefined
watch(
  () => tasksStore.tasks.map((t) => t.state).join(','),
  () => {
    clearTimeout(treeTimer)
    treeTimer = setTimeout(fetchTree, 1500)
  },
)
onUnmounted(() => clearTimeout(treeTimer))

watch([search, () => guildStore.currentGuild?.id], ([value, guildId], _, onCleanup) => {
  searchResults.value = null
  searching.value = false
  searchError.value = ''
  const query = value.trim()
  if (!query || !guildId) return

  searching.value = true
  searchResults.value = []
  let cancelled = false
  const timer = setTimeout(async () => {
    try {
      const results = await conversationsStore.searchConversations(guildId, query)
      if (!cancelled) searchResults.value = results
    } catch (error) {
      if (!cancelled) {
        searchError.value = 'Search failed. Please try again.'
        console.error('Failed to search conversations', error)
      }
    } finally {
      if (!cancelled) searching.value = false
    }
  }, 250)
  onCleanup(() => {
    cancelled = true
    clearTimeout(timer)
  })
})

async function load() {
  const guildId = guildStore.currentGuild?.id
  if (!guildId) return
  loading.value = true
  tree.value = null
  try {
    await Promise.all([conversationsStore.fetchConversations(guildId), fetchTree()])
  } finally {
    loading.value = false
  }
}

function setFilter(value: ConversationStatus | undefined) {
  statusFilter.value = value
}

onMounted(load)

watch(() => guildStore.currentGuild?.id, load)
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

.status-filter {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.filter-btn {
  font: 600 var(--text-small) / var(--leading-heading) var(--font-ui);
  letter-spacing: normal;
  text-transform: uppercase;
  padding: 4px 6px;
  background: var(--color-bg);
  border: 1px solid var(--color-brass-dark);
  color: var(--color-text-dim);
  cursor: pointer;
  transition: all 0.12s;
}

.filter-btn:hover {
  color: var(--color-brass);
}

.filter-btn.active {
  color: var(--color-brass-light);
  border-color: var(--color-brass);
  background: rgba(232, 170, 0, 0.1);
}

.rows {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior-y: contain;
}

@media (max-width: 1024px) {
  .filter-btn,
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
</style>
