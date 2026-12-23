<template>
  <div class="tree-row-group">
    <div
      class="task-row"
      :class="{
        selected: isSelected,
        'has-indent': depth > 0,
        'issue-root-row': isIssueRoot,
        'conversation-entry': conversationEntry,
      }"
      :style="{ paddingLeft: `min(${10 + depth * 14}px, 20%)` }"
      role="button"
      tabindex="0"
      @click="open"
      @keydown.enter.self="open"
      @keydown.space.self.prevent="open"
    >
      <span
        v-if="task.children.length && !isIssueRoot"
        class="row-toggle"
        @click.stop="expanded = !expanded"
      >
        {{ expanded ? '▾' : '▸' }}
      </span>
      <span v-else-if="!isIssueRoot" class="row-toggle-spacer"></span>

      <template v-if="isIssueRoot">
        <span class="issue-icon" aria-hidden="true">
          <svg viewBox="0 0 16 16" width="10" height="10" fill="currentColor">
            <path
              d="M8 1.5a6.5 6.5 0 1 0 0 13 6.5 6.5 0 0 0 0-13ZM0 8a8 8 0 1 1 16 0A8 8 0 0 1 0 8Zm9 3a1 1 0 1 1-2 0 1 1 0 0 1 2 0Zm-.25-6.25a.75.75 0 0 0-1.5 0v3.5a.75.75 0 0 0 1.5 0v-3.5Z"
            />
          </svg>
        </span>

        <span class="task-name issue-root-name">{{ task.name || task.id }}</span>

        <a
          v-if="task.issue_repo && task.issue_number"
          class="issue-link"
          :href="`https://github.com/${task.issue_repo}/issues/${task.issue_number}`"
          target="_blank"
          rel="noopener noreferrer"
          @click.stop
        >
          {{ task.issue_repo }}#{{ task.issue_number }}
        </a>
      </template>

      <template v-else>
        <span class="task-glyph" :class="'state-' + dotClass(task.state)" aria-hidden="true">{{
          glyph
        }}</span>

        <span
          class="task-name"
          :class="{ finished: !isActiveState(task.state) }"
          :title="tooltip"
          >{{ task.name || task.id }}</span
        >

        <span v-if="conversationEntry" class="phase-pill">interactive</span>
        <span v-if="outcome" class="outcome" :class="'outcome-' + outcome.kind">
          {{ outcome.label }}
        </span>
      </template>
      <div v-if="conversationEntry" class="interaction-context">
        <span v-if="context">{{ context }} · </span>{{ task.description || task.id }}
      </div>
    </div>

    <template v-if="(isIssueRoot || expanded) && task.children.length">
      <TaskTreeRow
        v-for="child in task.children"
        :key="child.id"
        :task="child"
        :depth="depth + 1"
      />
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useUiStore } from '../../stores/ui'
import { useTasksStore } from '../../stores/tasks'
import type { TaskTreeNode } from '../../types'

const props = defineProps<{
  task: TaskTreeNode
  depth: number
  conversationEntry?: boolean
  context?: string
}>()

const uiStore = useUiStore()
const tasksStore = useTasksStore()

function open() {
  uiStore.selectTask(props.task.id)
  uiStore.openTaskTab(props.task.id)
}

const ACTIVE_STATES = new Set(['pending', 'planning', 'working', 'followup'])
const expanded = ref(true)
const isSelected = computed(() => uiStore.selectedTaskId === props.task.id)

// Root task of an issue-rooted subtree — never assigned to a worker, has no
// branch/PR, so it gets a dedicated GH-issue-link treatment instead of the
// usual phase/state pills, and is always shown expanded.
const isIssueRoot = computed(() => props.task.phase === 'issue')

function dotClass(state: string): string {
  return (state || 'pending').replace(/[^a-z]/g, '-')
}

function isActiveState(state: string): boolean {
  return ACTIVE_STATES.has(state) || state === 'awaiting-review'
}

const GLYPHS: Record<string, string> = { pending: '○', done: '✓', failed: '✕', cancelled: '✕' }
const glyph = computed(() => GLYPHS[props.task.state] ?? '◐')

// One word on the right: the live state, or how a finished task ended.
const outcome = computed(() => {
  const { state, completion_reason: reason } = props.task
  if (reason === 'pr_merged') return { kind: 'merged', label: 'merged' }
  if (reason === 'pr_closed_unmerged') return { kind: 'closed', label: 'PR closed' }
  if (state === 'done') return null
  return { kind: dotClass(state), label: tasksStore.stateLabel(state) }
})

const tooltip = computed(() =>
  [
    props.task.name || props.task.id,
    props.task.phase,
    tasksStore.stateLabel(props.task.state, props.task.completion_reason),
    props.task.worker_id,
  ]
    .filter(Boolean)
    .join(' · '),
)
</script>

<style scoped>
.tree-row-group {
  display: flex;
  flex-direction: column;
}

.task-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  min-height: 44px;
  gap: 5px;
  padding-top: 5px;
  padding-bottom: 5px;
  padding-right: 8px;
  cursor: pointer;
  border-bottom: 1px solid rgba(255, 255, 255, 0.03);
  transition: background 0.12s;
  min-width: 0;
}

.conversation-entry {
  padding-block: 7px;
}

.interaction-context {
  flex-basis: 100%;
  padding-left: 15px;
  font-size: var(--text-small);
  color: var(--color-text-dim);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.task-row:hover {
  background: rgba(232, 170, 0, 0.06);
}

.task-row.selected {
  background: rgba(232, 170, 0, 0.12);
  border-left: 3px solid var(--color-brass);
}

.issue-root-row {
  background: rgba(232, 170, 0, 0.05);
  border-bottom: 1px solid var(--color-brass-dark);
}

.issue-icon {
  display: flex;
  align-items: center;
  color: var(--color-brass);
  flex-shrink: 0;
}

.issue-link {
  font: var(--text-caption) / 1.4 var(--font-mono);
  color: var(--color-brass);
  background: rgba(232, 170, 0, 0.15);
  padding: 2px 5px;
  border-radius: 2px;
  min-width: 0;
  text-decoration: none;
  overflow-wrap: anywhere;
}

.issue-link:hover {
  text-decoration: underline;
}

.row-toggle {
  font-size: var(--text-caption);
  color: var(--color-text-dim);
  flex-shrink: 0;
  width: 12px;
  text-align: center;
  cursor: pointer;
  user-select: none;
}

.row-toggle:hover {
  color: var(--color-brass);
}

.row-toggle-spacer {
  width: 12px;
  flex-shrink: 0;
}

.task-glyph {
  width: 12px;
  flex-shrink: 0;
  text-align: center;
  font-size: var(--text-caption);
  color: var(--color-text-dim);
}

.task-glyph.state-working,
.task-glyph.state-planning {
  color: var(--color-green);
  animation: pulse 1.5s infinite;
}

.task-glyph.state-awaiting-review {
  color: var(--color-amber);
}

.task-glyph.state-followup {
  color: var(--color-orange);
}

.task-glyph.state-failed,
.task-glyph.state-cancelled {
  color: var(--color-red);
}

.task-name {
  font: 600 var(--text-small) / var(--leading-heading) var(--font-ui);
  color: var(--color-text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  flex: 1 1 0;
  min-width: 0;
}

.task-name.finished {
  font-weight: 400;
  color: var(--color-text-dim);
}

.outcome {
  font: 600 var(--text-caption) / 1.4 var(--font-ui);
  flex-shrink: 0;
  color: var(--color-text-dim);
}

.outcome-working,
.outcome-planning {
  color: var(--color-green);
}
.outcome-awaiting-review {
  color: var(--color-amber);
}
.outcome-followup {
  color: var(--color-orange);
}
.outcome-merged {
  color: var(--color-gem, #b97ce7);
}
.outcome-closed,
.outcome-failed,
.outcome-cancelled {
  color: var(--color-red);
}

.phase-pill {
  font: 600 var(--text-caption) / 1.4 var(--font-ui);
  text-transform: uppercase;
  padding: 1px 3px;
  border-radius: 2px;
  flex-shrink: 0;
}

@keyframes pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.3;
  }
}
</style>
