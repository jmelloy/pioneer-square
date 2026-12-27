<template>
  <div class="conversation-item">
    <div
      class="conversation-row"
      :class="{ selected: isSelected, pinned }"
      role="button"
      tabindex="0"
      :aria-current="isSelected || undefined"
      @click="open()"
      @keydown.enter.self="open()"
      @keydown.space.self.prevent="open()"
    >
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
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useUiStore } from '../../stores/ui'
import { useConversationsStore } from '../../stores/conversations'
import { formatRelative } from '../../utils/format'
import type { Conversation, TaskTreeNode } from '../../types'

const props = withDefaults(
  defineProps<{
    conversation: Conversation
    tasks?: TaskTreeNode[]
    pinned?: boolean
  }>(),
  { tasks: () => [], pinned: false },
)

const uiStore = useUiStore()
const conversationsStore = useConversationsStore()

function hasWorking(tasks: TaskTreeNode[]): boolean {
  return tasks.some((t) => t.state === 'working' || hasWorking(t.children))
}
const hasWorkingTask = computed(() => hasWorking(props.tasks))

function flatten(tasks: TaskTreeNode[]): TaskTreeNode[] {
  return tasks.flatMap((t) => [t, ...flatten(t.children)])
}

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

.conversation-row:focus-visible {
  outline: 2px solid var(--color-brass);
  outline-offset: -2px;
}

.conversation-row:hover {
  background: rgba(232, 170, 0, 0.06);
}

.conversation-row.selected {
  background: rgba(232, 170, 0, 0.12);
  border-left: 3px solid var(--color-brass);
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

@media (max-width: 1024px) {
  .conversation-row {
    min-height: 44px;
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

.conversation-row.pinned {
  box-shadow: inset 0 0 0 1px var(--color-teal);
  background: linear-gradient(90deg, rgba(33, 213, 238, 0.1), transparent);
}
</style>
