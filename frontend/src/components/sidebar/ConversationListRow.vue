<template>
  <div class="conversation-item">
    <div
      class="conversation-row"
      :class="{ selected: isSelected }"
      :aria-expanded="tasks.length ? expanded : undefined"
      @click="tasks.length ? (expanded = !expanded) : open()"
    >
      <span class="collapse-icon">{{ tasks.length ? (expanded ? '▾' : '▸') : '' }}</span>
      <div class="conversation-body">
        <div class="conversation-line">
          <span
            class="conversation-dot"
            :class="['dot-' + conversation.status, { 'dot-working': hasWorkingTask }]"
            role="img"
            :aria-label="conversationsStore.statusLabel(conversation.status)"
          ></span>
          <span class="conversation-name" :title="String(conversation.name || conversation.id)">{{
            conversation.name || conversation.id
          }}</span>
          <span v-if="summary" class="task-summary" :class="'summary-' + summary.kind">
            {{ summary.label }}
          </span>
          <span
            v-if="conversation.status !== 'active'"
            class="status-pill"
            :class="'status-' + conversation.status"
          >
            {{ conversationsStore.statusLabel(conversation.status) }}
          </span>
          <button
            class="open-btn"
            :title="'Open conversation ' + conversation.id"
            @click.stop="open()"
          >
            Open ↗
          </button>
        </div>
        <div v-if="conversation.preview" class="conversation-preview">
          {{ conversation.preview }}
        </div>
        <div class="conversation-meta">
          <span class="conversation-time">{{ formatRelative(conversation.updated_at) }}</span>
          <span v-if="conversation.participants?.length" class="conversation-participants">
            · {{ conversation.participants.join(', ') }}
          </span>
        </div>
      </div>
    </div>
    <div v-if="expanded && tasks.length" class="conversation-tasks">
      <TaskTreeRow v-for="task in liveTasks" :key="task.id" :task="task" :depth="0" />
      <button
        v-if="finishedCount"
        class="finished-fold"
        :aria-expanded="showFinished"
        @click="showFinished = !showFinished"
      >
        <span aria-hidden="true">{{ showFinished ? '▾' : '▸' }}</span>
        <span class="fold-label">{{ finishedCount }} done, waiting on open issues</span>
        <span v-if="mergedCount" class="fold-merged">{{ mergedCount }} merged</span>
      </button>
      <template v-if="showFinished">
        <TaskTreeRow v-for="task in finishedTasks" :key="task.id" :task="task" :depth="0" />
      </template>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useUiStore } from '../../stores/ui'
import { useConversationsStore } from '../../stores/conversations'
import { formatRelative } from '../../utils/format'
import type { Conversation, TaskTreeNode } from '../../types'
import TaskTreeRow from './TaskTreeRow.vue'

const props = withDefaults(
  defineProps<{
    conversation: Conversation
    tasks?: TaskTreeNode[]
  }>(),
  { tasks: () => [] },
)

const uiStore = useUiStore()
const conversationsStore = useConversationsStore()

const TERMINAL_STATES = new Set(['done', 'failed', 'cancelled', 'error'])
function hasActive(tasks: TaskTreeNode[]): boolean {
  return tasks.some((t) => !TERMINAL_STATES.has(t.state) || hasActive(t.children))
}
function hasWorking(tasks: TaskTreeNode[]): boolean {
  return tasks.some((t) => t.state === 'working' || hasWorking(t.children))
}
const hasWorkingTask = computed(() => hasWorking(props.tasks))

function flatten(tasks: TaskTreeNode[]): TaskTreeNode[] {
  return tasks.flatMap((t) => [t, ...flatten(t.children)])
}

// Live work first; finished trees (kept unfinished only because their issue is open) fold away.
const liveTasks = computed(() => props.tasks.filter((t) => hasActive([t])))
const finishedTasks = computed(() => props.tasks.filter((t) => !hasActive([t])))
const finished = computed(() => flatten(finishedTasks.value).filter((t) => t.phase !== 'issue'))
const finishedCount = computed(() => finished.value.length)
const mergedCount = computed(
  () => finished.value.filter((t) => t.completion_reason === 'pr_merged').length,
)

const SUMMARY_STATES: Array<[string, string]> = [
  ['awaiting-review', 'review'],
  ['followup', 'follow-up'],
  ['working', 'working'],
  ['planning', 'planning'],
  ['pending', 'pending'],
]
// The most urgent live state, e.g. "1 review"; otherwise how many are done.
const summary = computed(() => {
  const all = flatten(props.tasks).filter((t) => t.phase !== 'issue')
  for (const [state, label] of SUMMARY_STATES) {
    const n = all.filter((t) => t.state === state).length
    if (n) return { kind: state, label: `${n} ${label}` }
  }
  return all.length ? { kind: 'done', label: `${all.length} done` } : null
})

// ponytail: expansion is per-mount, not persisted; conversations with live work start open.
const expanded = ref(hasActive(props.tasks))
const showFinished = ref(false)
const isSelected = computed(() => uiStore.selectedConversationId === props.conversation.id)

function open() {
  uiStore.selectConversation(props.conversation.id)
}
</script>

<style scoped>
.conversation-item {
  border-bottom: 1px solid rgba(255, 255, 255, 0.03);
}

.conversation-row {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  padding: 7px 10px;
  cursor: pointer;
  transition: background 0.12s;
  min-width: 0;
}

.conversation-row:hover {
  background: rgba(232, 170, 0, 0.06);
}

.conversation-row.selected {
  background: rgba(232, 170, 0, 0.12);
  border-left: 3px solid var(--color-brass);
}

.collapse-icon {
  font-size: 9px;
  color: var(--color-text-dim);
  flex-shrink: 0;
  width: 10px;
  user-select: none;
  line-height: 14px;
}

.conversation-body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.conversation-line {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.conversation-dot {
  width: 6px;
  height: 6px;
  border-radius: 2px;
  flex-shrink: 0;
}

.dot-active {
  background: var(--color-green);
}
.dot-working {
  animation: pulse 1.5s infinite;
}
.dot-archived {
  background: var(--color-amber);
}
.dot-closed {
  background: var(--color-text-dim);
}

.conversation-name {
  font: 600 var(--text-card-title) / var(--leading-heading) var(--font-ui);
  color: var(--color-text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  flex: 1;
  min-width: 0;
}

.conversation-preview,
.conversation-meta {
  font-size: var(--text-small);
  line-height: 1.5;
  color: var(--color-text-dim);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.conversation-meta {
  font-size: var(--text-caption);
}

.task-summary {
  font: 600 var(--text-caption) / 1.4 var(--font-ui);
  font-variant-numeric: tabular-nums;
  color: var(--color-text-dim);
  flex-shrink: 0;
}

.summary-awaiting-review {
  color: var(--color-amber);
}
.summary-followup {
  color: var(--color-orange);
}
.summary-working,
.summary-planning {
  color: var(--color-green);
}

.finished-fold {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  min-height: 36px;
  padding: 0 10px 0 25px;
  background: none;
  border: none;
  border-bottom: 1px solid rgba(255, 255, 255, 0.03);
  color: var(--color-text-dim);
  font: var(--text-small) / 1.4 var(--font-ui);
  text-align: left;
  cursor: pointer;
}

.finished-fold:hover {
  color: var(--color-text);
}

.fold-label {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.fold-merged {
  font-weight: 600;
  color: var(--color-gem, #b97ce7);
  flex-shrink: 0;
}

.status-pill {
  font: 600 var(--text-caption) / 1.4 var(--font-ui);
  letter-spacing: 0.03em;
  text-transform: uppercase;
  padding: 1px 4px;
  border-radius: 2px;
  flex-shrink: 0;
}

.status-archived {
  background: rgba(232, 170, 0, 0.2);
  color: var(--color-amber);
}
.status-closed {
  background: rgba(255, 255, 255, 0.08);
  color: var(--color-text-dim);
}

.open-btn {
  font: 600 var(--text-caption) / 1.4 var(--font-ui);
  padding: 1px 4px;
  background: none;
  border: 1px solid var(--color-brass-dark);
  color: var(--color-brass);
  cursor: pointer;
  flex-shrink: 0;
}

.open-btn:hover {
  color: var(--color-brass-light);
  border-color: var(--color-brass);
}

@media (max-width: 1024px) {
  .conversation-row {
    min-height: 44px;
  }

  .open-btn {
    min-height: 44px;
    min-width: 44px;
    padding: 4px 8px;
  }
}

@keyframes pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.4;
  }
}
</style>
