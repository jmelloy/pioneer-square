<template>
  <div class="log-pane" :class="'kind-' + kind">
    <PaneHeader
      :icon="icon"
      :title-text="titleText"
      :entity-state="entityState"
      :entity-id="entityIdBadge"
    >
      <template v-if="kind === 'task'" #meta>
        <span v-if="taskPhase" class="phase-badge" :class="taskPhase">{{ taskPhase }}</span>
        <span v-if="taskStateLabel" class="state-badge" :class="stateBadgeClass">
          {{ taskStateLabel }}
        </span>
      </template>
    </PaneHeader>

    <template v-if="kind === 'task'">
      <div class="info-pane-toggle" @click="toggleInfoPane">
        <span class="info-toggle-label">INFO</span>
        <span class="info-toggle-chevron" :class="{ 'chevron-expanded': !infoCollapsed }">▼</span>
      </div>
      <div v-show="!infoCollapsed" class="info-pane-content">
        <TaskHeader
          :task-id="task.id"
          :task-branch="task.branch"
          :task-pr-url="task.pr_url"
          :task-created-at="task.created_at"
          :task-description="task.description"
        />
        <UsagePanel :task-id="id" />
      </div>
    </template>

    <LogList
      ref="logListRef"
      :logs="logs"
      :group-pi-statuses="kind !== 'worker'"
      :respond-to-pi-ui="piDialogTaskId ? replyPiUi : undefined"
    />

    <EntityActions
      :kind="kind"
      :id="id"
      :entity-state="entityState"
      :task-id="kind === 'task' ? id : agentTask?.id"
      :task-state="kind === 'task' ? task.state : agentTask?.state"
      :task-type="kind === 'task' ? task.task_type : agentTask?.task_type"
      :task-worker-id="kind === 'task' ? task.worker_id : agentTask?.worker_id"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted } from 'vue'
import { useAgentsStore } from '../stores/agents'
import { useTasksStore } from '../stores/tasks'
import { useGuildStore } from '../stores/guild'
import type { LogEntry, Task } from '../types'
import type { PiUiReply } from '../utils/piExtensionUi'
import { api } from '../utils/api'
import PaneHeader from './log-pane/PaneHeader.vue'
import LogList from './log-pane/LogList.vue'
import EntityActions from './log-pane/EntityActions.vue'
import TaskHeader from './log-pane/TaskHeader.vue'
import UsagePanel from './log-pane/UsagePanel.vue'

const TASK_INFO_STORAGE_KEY = 'taskInfoPaneCollapsed'
const infoCollapsed = ref(localStorage.getItem(TASK_INFO_STORAGE_KEY) === 'true')

function toggleInfoPane() {
  infoCollapsed.value = !infoCollapsed.value
  localStorage.setItem(TASK_INFO_STORAGE_KEY, String(infoCollapsed.value))
}

type PaneKind = 'agent' | 'worker' | 'task'

const props = defineProps<{
  kind: PaneKind
  id: string
}>()

const agentsStore = useAgentsStore()
const tasksStore = useTasksStore()
const guildStore = useGuildStore()

const logListRef = ref<InstanceType<typeof LogList> | null>(null)

const agent = computed(() =>
  props.kind === 'agent' ? agentsStore.agents.find((a) => a.id === props.id) : null,
)
const worker = computed(() =>
  props.kind === 'worker' ? agentsStore.workers.find((w) => w.id === props.id) : null,
)
const task = computed<Partial<Task>>(() =>
  props.kind === 'task'
    ? tasksStore.tasks.find((t) => t.id === props.id) || ({} as Partial<Task>)
    : ({} as Partial<Task>),
)

const logs = computed<LogEntry[]>(() => {
  if (props.kind === 'agent') return agent.value?.logs || []
  if (props.kind === 'worker') return agentsStore.workerLogs[props.id] || []
  return tasksStore.taskLogs[props.id] || []
})

const icon = computed(() => {
  if (props.kind === 'agent') return '▶'
  if (props.kind === 'worker') return '⚙'
  return '◆'
})

const titleText = computed(() => {
  if (props.kind === 'agent') return agent.value?.name || 'Unknown Agent'
  if (props.kind === 'worker') return worker.value?.name || worker.value?.id || props.id
  return task.value.name || task.value.description?.slice(0, 60) || props.id
})

const entityState = computed(() => {
  if (props.kind === 'agent') return agent.value?.state
  if (props.kind === 'worker') return worker.value?.state
  return undefined
})

const agentTask = computed(() => {
  if (props.kind !== 'agent' || !agent.value?.taskId) return null
  return tasksStore.tasks.find((t) => t.id === agent.value!.taskId) ?? null
})

const piDialogTaskId = computed(() => {
  if (props.kind === 'worker') return undefined
  const current = props.kind === 'task' ? task.value : agentTask.value
  if (current?.state !== 'working') return undefined
  const running = agentsStore.agents.find(
    (a) => a.taskId === current.id && ['working', 'thinking', 'busy'].includes(a.state),
  )
  return running ? current.id : undefined
})

async function replyPiUi(reply: PiUiReply) {
  const guildId = guildStore.currentGuild?.id
  const taskId = piDialogTaskId.value
  if (!guildId || !taskId) throw new Error('Pi task is no longer running')
  await api(`/guilds/${guildId}/tasks/${taskId}/pi-ui-response`, { method: 'POST', json: reply })
}

const entityIdBadge = computed(() => {
  if (props.kind !== 'worker') return undefined
  const w = worker.value
  if (!w) return undefined
  return w.name && w.name !== w.id ? w.id : undefined
})

const taskPhase = computed(() =>
  props.kind === 'task' ? task.value.phase || 'execute' : undefined,
)
const taskStateLabel = computed(() =>
  task.value.state ? tasksStore.stateLabel(task.value.state, task.value.completion_reason) : '',
)
const stateBadgeClass = computed(
  () => `state-${(task.value.state || 'pending').replace(/[^a-z]/g, '-')}`,
)

async function loadLogs() {
  const guildId = guildStore.currentGuild?.id
  if (!guildId) return
  if (props.kind === 'agent') {
    await agentsStore.fetchAgentLogs(guildId, props.id)
  } else if (props.kind === 'worker') {
    await agentsStore.fetchWorkerLogs(guildId, props.id)
  } else if (props.kind === 'task' && !tasksStore.taskLogs[props.id]) {
    await tasksStore.fetchTaskLogs(guildId, props.id)
  }
}

onMounted(loadLogs)

watch(
  () => [props.kind, props.id],
  async () => {
    logListRef.value?.reset()
    await loadLogs()
  },
)
</script>

<style scoped>
.log-pane {
  width: 100%;
  height: 100%;
  display: flex;
  flex-direction: column;
  background: #080500;
  font: var(--text-body) / var(--leading-body) var(--font-ui);
  overflow: hidden;
}

.kind-agent :deep(.pane-title) {
  color: var(--color-amber);
}
.kind-worker :deep(.pane-title) {
  color: var(--color-teal);
}
.kind-task :deep(.pane-title) {
  color: var(--color-text);
}

.kind-worker :deep(.title-icon) {
  color: var(--color-teal);
}
.kind-task :deep(.title-icon) {
  color: var(--color-brass);
}

.kind-agent :deep(.live-indicator.active) {
  color: var(--color-green);
  animation: livePulse 1.5s infinite;
}
.kind-worker :deep(.live-indicator.active) {
  color: var(--color-teal);
  animation: livePulse 1.5s infinite;
}

@keyframes livePulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.4;
  }
}

.info-pane-toggle {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 4px 16px;
  background: var(--color-bg-secondary);
  border-bottom: 1px solid var(--color-brass-dark);
  cursor: pointer;
  flex-shrink: 0;
  user-select: none;
}

.info-pane-toggle:hover {
  background: rgba(232, 170, 0, 0.08);
}

.info-toggle-label {
  font: 600 var(--text-caption) / 1.4 var(--font-ui);
  color: var(--color-text-dim);
}

.info-toggle-chevron {
  font-size: var(--text-caption);
  color: var(--color-text-dim);
  transition: transform 0.2s ease;
  display: inline-block;
  transform: rotate(-90deg);
}

.info-toggle-chevron.chevron-expanded {
  transform: rotate(0deg);
}

.info-pane-content {
  flex: 0 1 auto;
  min-height: 0;
  max-height: 35%;
  overflow-y: auto;
}

/* Task header badges */
.phase-badge {
  font: 600 var(--text-caption) / 1.4 var(--font-ui);
  padding: 2px 5px;
  border: 1px solid;
  text-transform: uppercase;
  flex-shrink: 0;
}
.phase-badge.plan {
  color: var(--color-blue);
  border-color: var(--color-blue);
}
.phase-badge.execute {
  color: var(--color-teal);
  border-color: var(--color-teal);
}
.phase-badge.review {
  color: var(--color-amber);
  border-color: var(--color-amber);
}
.phase-badge.followup {
  color: var(--color-orange);
  border-color: var(--color-orange);
}

.state-badge {
  font: 600 var(--text-caption) / 1.4 var(--font-ui);
  padding: 2px 6px;
  background: none;
  border: 1px solid;

  text-transform: uppercase;
}
.state-pending {
  color: var(--color-text-dim);
  border-color: var(--color-text-dim);
}
.state-planning {
  color: var(--color-blue);
  border-color: var(--color-blue);
}
.state-working {
  color: var(--color-green);
  border-color: var(--color-green);
  animation: statePulse 1s infinite;
}
.state-awaiting-review {
  color: var(--color-amber);
  border-color: var(--color-amber);
}
.state-done {
  color: var(--color-teal);
  border-color: var(--color-teal);
}
.state-failed {
  color: var(--color-red);
  border-color: var(--color-red);
}
.state-cancelled {
  color: var(--color-red);
  border-color: var(--color-red);
  opacity: 0.7;
}
.state-follow-up {
  color: var(--color-orange);
  border-color: var(--color-orange);
}

@keyframes statePulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.4;
  }
}
</style>
