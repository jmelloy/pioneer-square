<template>
  <div class="workers-section" :class="{ 'workers-section--empty': onlineWorkers.length === 0 }">
    <div class="section-header">
      <button
        class="collapse-btn"
        :aria-expanded="!sectionCollapsed"
        :title="sectionCollapsed ? 'Expand workers' : 'Collapse workers'"
        @click="sectionCollapsed = !sectionCollapsed"
      >
        <span class="collapse-icon">{{ sectionCollapsed ? '▸' : '▾' }}</span>
        <span class="section-label">Workers</span>
      </button>
      <span class="section-count" v-if="onlineWorkers.length > 0">{{ onlineWorkers.length }}</span>
      <span v-if="sectionCollapsed" class="status-dots section-dots">
        <span
          v-for="agent in onlineAgents"
          :key="agent.id"
          class="agent-dot"
          :class="'wdot-' + agent.state"
          :title="`${agent.name}: ${agent.state}`"
        ></span>
      </span>
      <button
        class="spawn-btn"
        @click="showSpawnForm = !showSpawnForm"
        :title="showSpawnForm ? 'Cancel' : 'Launch a new worker container'"
      >
        {{ showSpawnForm ? '✕' : '+' }}
      </button>
    </div>

    <SpawnWorkerForm
      v-if="showSpawnForm"
      @launched="showSpawnForm = false"
      @close="showSpawnForm = false"
    />

    <template v-for="worker in sectionCollapsed ? [] : onlineWorkers" :key="worker.id">
      <div class="worker-row" :class="worker.state" @click="uiStore.selectWorker(worker.id)">
        <button
          class="collapse-btn"
          :aria-expanded="!collapsedWorkers.has(worker.id)"
          :title="collapsedWorkers.has(worker.id) ? 'Show agents' : 'Hide agents'"
          @click.stop="toggleWorker(worker.id)"
        >
          <span class="collapse-icon">{{ collapsedWorkers.has(worker.id) ? '▸' : '▾' }}</span>
        </button>
        <WorkerAvatar :avatar-id="worker.avatarId" :name="worker.name" />
        <span class="worker-dot" :class="'wdot-' + worker.state"></span>
        <span class="worker-row-name">{{ worker.name }}</span>
        <span v-if="collapsedWorkers.has(worker.id)" class="status-dots">
          <span
            v-for="agent in agentsForWorker(worker.id)"
            :key="agent.id"
            class="agent-dot"
            :class="'wdot-' + agent.state"
            :title="`${agent.name}: ${agent.state}`"
          ></span>
        </span>
        <span class="worker-row-state">{{ worker.state }}</span>
      </div>
      <div
        v-for="agent in collapsedWorkers.has(worker.id) ? [] : agentsForWorker(worker.id)"
        :key="agent.id"
        class="agent-row"
        :class="{ selected: uiStore.selectedAgentId === agent.id }"
        title="Open agent tab"
        @click.stop="uiStore.selectAgent(agent.id)"
      >
        <span class="agent-dot" :class="'wdot-' + agent.state"></span>
        <div class="agent-row-details">
          <span class="agent-row-name">{{ agent.name }}</span>
          <div v-if="agent.taskId" class="agent-task-info">
            <span class="agent-task-id">{{ agent.taskId }}</span>
            <span
              v-if="taskById.get(agent.taskId)"
              class="agent-task-preview"
              :title="taskById.get(agent.taskId)?.name || taskById.get(agent.taskId)?.description"
              >{{ taskPreview(agent.taskId) }}</span
            >
          </div>
        </div>
        <div class="agent-actions">
          <button
            class="agent-icon-btn"
            :disabled="!agent.taskId || !taskById.has(agent.taskId)"
            :title="
              agent.taskId && taskById.has(agent.taskId) ? 'Open current task' : 'No active task'
            "
            :aria-label="`Open current task for ${agent.name}`"
            @click.stop="openAgentTask(agent.taskId)"
          >
            📋
          </button>
        </div>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { ref, computed } from 'vue'
import { useAgentsStore } from '../../stores/agents'
import { useTasksStore } from '../../stores/tasks'
import { useUiStore } from '../../stores/ui'
import SpawnWorkerForm from './SpawnWorkerForm.vue'
import WorkerAvatar from '../WorkerAvatar.vue'

const agentsStore = useAgentsStore()
const tasksStore = useTasksStore()
const uiStore = useUiStore()

const showSpawnForm = ref(false)
// ponytail: collapse state is per-session; persist to localStorage if users ask
const sectionCollapsed = ref(true)
const collapsedWorkers = ref(new Set<string>())

function toggleWorker(workerId: string) {
  const next = new Set(collapsedWorkers.value)
  if (!next.delete(workerId)) next.add(workerId)
  collapsedWorkers.value = next
}

const onlineWorkers = computed(() => agentsStore.workers.filter((w) => w.state !== 'offline'))

const onlineAgents = computed(() => {
  const ids = new Set(onlineWorkers.value.map((w) => w.id))
  return agentsStore.agents.filter((a) => a.workerId && ids.has(a.workerId))
})

function agentsForWorker(workerId: string) {
  return agentsStore.agents.filter((a) => a.workerId === workerId)
}

const taskById = computed(() => new Map(tasksStore.tasks.map((task) => [task.id, task])))

function taskPreview(taskId: string) {
  const task = taskById.value.get(taskId)
  const words = (task?.name?.trim() || task?.description?.trim() || '').split(/\s+/)
  return words.slice(0, 6).join(' ') + (words.length > 6 ? '…' : '')
}

function openAgentTask(taskId?: string | null) {
  const task = taskId ? taskById.value.get(taskId) : undefined
  if (task) {
    uiStore.selectTask(task.id)
    uiStore.openTaskTab(task.id)
  }
}
</script>

<style scoped>
.workers-section {
  border-top: 2px solid var(--color-brass-dark);
  flex-shrink: 0;
  max-height: 300px;
  overflow-y: auto;
}

.workers-section--empty {
  max-height: none;
}

.section-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 5px 12px 4px;
  background: var(--color-bg-secondary);
  border-bottom: 1px solid var(--color-brass-dark);
  position: sticky;
  top: 0;
}

.section-label {
  /* matches .sidebar-heading h2 (Conversations) and .chat-title (FOREMAN) */
  font: 400 var(--text-section-title) / var(--leading-heading) var(--font-display);
  color: var(--color-brass-light);
}

.collapse-btn {
  display: flex;
  align-items: center;
  gap: 5px;
  background: none;
  border: none;
  padding: 0;
  cursor: pointer;
}

.collapse-icon {
  font-size: 10px;
  color: var(--color-text-dim);
}

.status-dots {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 3px;
}

.section-dots {
  flex: 1;
  margin: 0 8px;
}

.section-count {
  font-size: var(--text-caption);
  font-variant-numeric: tabular-nums;
  color: var(--color-text-dim);
  background: var(--color-bg);
  padding: 1px 5px;
  border-radius: 2px;
}

.spawn-btn {
  background: none;
  border: 1px solid var(--color-teal);
  color: var(--color-teal);
  cursor: pointer;
  font-size: 13px;
  line-height: 1;
  width: 44px;
  height: 44px;
  border-radius: 2px;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 0;
  opacity: 0.7;
  transition:
    opacity 0.12s,
    background 0.12s;
}

.spawn-btn:hover {
  opacity: 1;
  background: rgba(0, 187, 170, 0.12);
}

.worker-row {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 5px 12px;
  background: var(--color-bg-secondary);
  border-bottom: 1px solid rgba(255, 255, 255, 0.04);
  cursor: pointer;
  transition: background 0.12s;
}

.worker-row:hover {
  background: rgba(0, 187, 170, 0.08);
}

.worker-row-name {
  font: 600 var(--text-small) / var(--leading-heading) var(--font-ui);
  color: var(--color-teal);
  flex: 1;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.worker-row-state {
  font: 600 var(--text-caption) / 1.4 var(--font-ui);
  color: var(--color-text-dim);
  text-transform: uppercase;
  letter-spacing: 0.03em;
}

.agent-row {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 12px 5px 22px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.02);
  transition: background 0.12s;
  cursor: pointer;
}

.agent-row:hover {
  background: rgba(0, 187, 170, 0.06);
}

.agent-row.selected {
  background: rgba(0, 187, 170, 0.12);
  border-left: 3px solid var(--color-teal);
  padding-left: 19px;
}

.agent-dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  flex-shrink: 0;
}

.agent-row-details {
  flex: 1;
  min-width: 0;
}

.agent-row-name {
  display: block;
  font-size: var(--text-small);
  color: var(--color-text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.agent-task-info {
  display: flex;
  gap: 6px;
  font-size: var(--text-caption);
  color: var(--color-text-dim);
}

.agent-task-id {
  flex-shrink: 0;
}

.agent-task-preview {
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.agent-actions {
  display: flex;
  gap: 2px;
  flex-shrink: 0;
}

.agent-icon-btn {
  background: none;
  border: none;
  cursor: pointer;
  font-size: 12px;
  padding: 1px 3px;
  border-radius: 2px;
  opacity: 0.6;
  transition:
    opacity 0.12s,
    background 0.12s;
  line-height: 1;
}

.agent-icon-btn:hover:not(:disabled) {
  opacity: 1;
  background: rgba(255, 255, 255, 0.08);
}

.agent-icon-btn:disabled {
  opacity: 0.2;
  cursor: not-allowed;
}

.worker-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
}
.wdot-idle {
  background: var(--color-text-dim);
}
.wdot-working {
  background: var(--color-green);
  animation: pulse 0.5s infinite;
}
.wdot-thinking {
  background: var(--color-blue);
  animation: pulse 1s infinite;
}
.wdot-busy {
  background: var(--color-orange);
  animation: pulse 0.8s infinite;
}
.wdot-error {
  background: var(--color-red);
}
.wdot-offline {
  background: #333;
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
