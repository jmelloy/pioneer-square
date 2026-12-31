<template>
  <!-- Workers and agent slots share the interactive task flow. -->
  <div
    v-if="canStartInteractive && (kind === 'worker' || (kind === 'agent' && !taskId))"
    class="actions-panel"
    :class="{ 'quick-start': quickStart }"
  >
    <div class="actions-header">{{ quickStart ? 'QUICK START' : 'INTERACTIVE SESSION' }}</div>
    <button
      v-if="quickStart"
      class="expand-toggle"
      :aria-expanded="showRunOptions"
      @click="showRunOptions = !showRunOptions"
    >
      <span class="expand-chevron">{{ showRunOptions ? '▼' : '▶' }}</span>
      <span class="expand-label">Advanced options</span>
    </button>
    <div v-if="kind === 'worker' && !quickStart" class="slot-status">
      {{
        freeWorkerAgents.length
          ? `${freeWorkerAgents.length} free agent slots`
          : 'No free agent slots'
      }}
    </div>
    <div class="run-bar">
      <select
        v-if="!quickStart || showRunOptions"
        v-model="runTool"
        class="tool-select"
        aria-label="Tool"
        :disabled="isRunning || loadingCapabilities"
        @change="resetRunModel"
      >
        <option v-for="tool in availableTools" :key="tool" :value="tool">{{ tool }}</option>
      </select>
      <select
        v-if="(!quickStart || showRunOptions) && toolModels.length"
        v-model="modelSelection"
        class="model-input"
        :disabled="isRunning"
        title="Model (optional)"
      >
        <option value="">{{ modelPlaceholder }}</option>
        <option v-for="m in toolModels" :key="modelKey(m)" :value="modelKey(m)">
          {{ m.provider ? `${m.provider} / ${m.name}` : m.name }}
        </option>
      </select>
      <input
        v-else-if="!quickStart || showRunOptions"
        v-model="runModel"
        class="model-input"
        :placeholder="modelPlaceholder"
        :disabled="isRunning"
        title="Model (optional)"
      />
      <input
        v-if="runTool === 'pi' && (!quickStart || showRunOptions)"
        v-model="runProvider"
        class="provider-input"
        placeholder="provider"
        :disabled="isRunning"
        title="Provider (anthropic, openai, google…)"
        @input="toolModels.length && (runModel = '')"
      />
      <input
        v-model="runPrompt"
        class="prompt-input"
        :placeholder="promptPlaceholder"
        :disabled="runDisabled"
        @keydown.enter.exact="handleRun"
      />
      <button
        v-if="!isRunning"
        class="pixel-btn run-btn"
        :disabled="(!quickStart && !runPrompt.trim()) || runDisabled"
        @click="handleRun"
        title="Start interactive task"
      >
        {{ startingRun ? '…' : quickStart ? '▶ Start session' : '▶ RUN' }}
      </button>
      <button v-else class="pixel-btn stop-btn" @click="handleStop" title="Stop agent">
        ■ STOP
      </button>
    </div>
    <div
      v-if="quickStart && capabilities && !capabilities.tools.length"
      class="slot-status"
      role="status"
    >
      Waiting for the worker to report available tools…
    </div>
    <div v-if="runError" class="action-error" role="alert">
      {{ runError }}
      <button v-if="quickStart && !capabilities" class="pixel-btn" @click="capabilitiesRefresh++">
        Retry
      </button>
    </div>
  </div>

  <!-- Worker task management and shutdown. -->
  <div v-if="kind === 'worker' && !quickStart" class="actions-panel">
    <button class="expand-toggle" :aria-expanded="expanded" @click="expanded = !expanded">
      <span class="expand-chevron">{{ expanded ? '▼' : '▶' }}</span>
      <span class="expand-label">WORKER ACTIONS</span>
    </button>

    <div v-if="expanded" class="expanded-actions">
      <div class="action-section">
        <div class="section-header">ASSIGN TASK</div>
        <input
          v-model="assignName"
          class="prompt-input section-input"
          placeholder="Task name (optional)"
        />
        <textarea
          v-model="assignDesc"
          class="prompt-textarea"
          placeholder="Task description…"
          rows="2"
        />
        <div class="section-row">
          <select v-model="assignPhase" class="phase-select">
            <option value="execute">execute</option>
            <option value="plan">plan</option>
            <option value="review">review</option>
            <option value="followup">followup</option>
          </select>
          <button
            class="pixel-btn assign-btn"
            :disabled="!assignDesc.trim() || assigning"
            @click="handleAssignTask"
          >
            {{ assigning ? '…' : '+ Assign' }}
          </button>
        </div>
        <div v-if="assignError" class="action-error">{{ assignError }}</div>
      </div>

      <div v-if="workerTasks.length" class="action-section">
        <div class="section-header">SEND FOLLOWUP</div>
        <select v-model="followupTaskId" class="task-select">
          <option value="">— select task —</option>
          <option v-for="t in workerTasks" :key="t.id" :value="t.id">
            {{ t.id }}: {{ (t.name || t.description || '').slice(0, 40) }}
          </option>
        </select>
        <textarea
          v-model="followupInstructions"
          class="prompt-textarea"
          placeholder="Follow-up instructions…"
          rows="2"
        />
        <button
          class="pixel-btn worker-followup-btn"
          :disabled="!followupTaskId || !followupInstructions.trim() || sendingFollowup"
          @click="handleSendFollowup"
        >
          {{ sendingFollowup ? '…' : '↺ Send Followup' }}
        </button>
        <div v-if="followupError" class="action-error">{{ followupError }}</div>
      </div>

      <div v-if="activeWorkerTasks.length" class="action-section">
        <div class="section-header">REDIRECT TASK</div>
        <select v-model="redirectTaskId" class="task-select">
          <option value="">— select task —</option>
          <option v-for="t in activeWorkerTasks" :key="t.id" :value="t.id">
            {{ t.id }}: {{ (t.name || t.description || '').slice(0, 40) }}
          </option>
        </select>
        <textarea
          v-model="redirectInstructions"
          class="prompt-textarea"
          placeholder="New instructions — agent will be interrupted and resumed…"
          rows="2"
        />
        <button
          class="pixel-btn worker-redirect-btn"
          :disabled="!redirectTaskId || !redirectInstructions.trim() || workerRedirecting"
          @click="handleRedirectTask"
        >
          {{ workerRedirecting ? '…' : '→ Redirect' }}
        </button>
        <div v-if="workerRedirectError" class="action-error">{{ workerRedirectError }}</div>
      </div>

      <div v-if="cancellableTasks.length" class="action-section">
        <div class="section-header">CANCEL TASK</div>
        <select v-model="cancelTaskId" class="task-select">
          <option value="">— select task —</option>
          <option v-for="t in cancellableTasks" :key="t.id" :value="t.id">
            {{ t.id }}: {{ (t.name || t.description || '').slice(0, 40) }}
          </option>
        </select>
        <button
          class="pixel-btn cancel-btn"
          :disabled="!cancelTaskId || workerCancelling"
          @click="handleCancelTask"
        >
          {{ workerCancelling ? '…' : '✕ Cancel Task' }}
        </button>
        <div v-if="workerCancelError" class="action-error">{{ workerCancelError }}</div>
      </div>
      <button
        class="pixel-btn shutdown-btn"
        :disabled="workerState === 'offline' || shuttingDown"
        @click="handleShutdown"
      >
        {{ shuttingDown ? '…' : '⏻ Shut down worker' }}
      </button>
      <div v-if="actionError" class="action-error">{{ actionError }}</div>
    </div>
  </div>

  <!-- Only the selected task (or the selected agent's task) loads controls. -->
  <div
    v-if="taskActionsPath && (controls.length || draft || loadError || submitError || notice)"
    class="actions-panel"
  >
    <div class="actions-header">
      {{ interactiveSession ? 'INTERACTIVE AGENT' : 'TASK ACTIONS' }}
      <span v-if="policy && policy.state !== taskState"> · {{ policy.state }}</span>
    </div>
    <textarea
      v-if="inputHint || draft"
      v-model="draft"
      class="prompt-textarea"
      :class="allowed('message') || allowed('redirect') ? 'redirect-input' : 'followup-input'"
      :aria-label="inputHint || 'Unsent instructions'"
      :placeholder="inputHint"
      :readonly="busy || !inputHint"
      rows="2"
      @keydown.enter="handleTaskEnter"
    />
    <div class="section-row">
      <button
        v-for="control in controls"
        :key="control.id"
        class="pixel-btn"
        :class="control.style"
        :disabled="busy || (control.required && !draft.trim())"
        @click="submitTaskAction(control)"
      >
        {{ taskControlLabel(control) }}
      </button>
      <button v-if="loadError" class="pixel-btn" :disabled="busy" @click="refresh++">
        Refresh actions
      </button>
    </div>
    <div v-if="submitError" role="alert" class="action-error">{{ submitError }}</div>
    <div v-if="loadError" role="alert" class="action-error">{{ loadError }}</div>
    <div v-if="notice" role="status">{{ notice }}</div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted } from 'vue'
import { useAgentsStore } from '../../stores/agents'
import { useGuildStore } from '../../stores/guild'
import { useTasksStore } from '../../stores/tasks'
import { useUiStore } from '../../stores/ui'
import { useModels, type ModelEntry } from '../../composables/useModels'
import { api } from '../../utils/api'

type EntityKind = 'agent' | 'worker' | 'task'

const props = defineProps<{
  kind: EntityKind
  id: string
  entityState?: string
  quickStart?: boolean
  // Task info: the task itself when kind === 'task', or the active task
  // belonging to the agent when kind === 'agent'.
  taskId?: string
  taskState?: string
  taskType?: string
  taskWorkerId?: string
}>()

const agentsStore = useAgentsStore()
const modelsStore = useModels()
const guildStore = useGuildStore()
const tasksStore = useTasksStore()
const uiStore = useUiStore()

/* ------------------------------------------------------------------ */
/* Agent: run bar                                                      */
/* ------------------------------------------------------------------ */

const runTool = ref('claude')
const runPrompt = ref('')
const runModel = ref('')
const runProvider = ref('')
const runError = ref('')
const startingRun = ref(false)
const showRunOptions = ref(false)
const loadingCapabilities = ref(false)
const capabilitiesRefresh = ref(0)
type WorkerModel = ModelEntry & { provider?: string }
const capabilities = ref<{
  tool: string | null
  tools: string[]
  models: Record<string, WorkerModel[]>
}>()
const availableTools = computed(() =>
  capabilities.value?.tools.length ? capabilities.value.tools : ['claude', 'codex', 'pi'],
)
const canStartInteractive = computed(() => guildStore.currentGuild?.can_start_interactive !== false)
const launchWorkerId = computed(() => {
  if (props.taskId || !canStartInteractive.value) return undefined
  return props.kind === 'worker'
    ? props.id
    : agentsStore.agents.find((a) => a.id === props.id)?.workerId
})
watch(
  () =>
    [
      guildStore.currentGuild?.id,
      launchWorkerId.value,
      capabilitiesRefresh.value,
      agentsStore.workerStateVersions[launchWorkerId.value ?? ''],
    ] as const,
  async ([guildId, workerId], previous, onCleanup) => {
    let stale = false
    onCleanup(() => {
      stale = true
    })
    const workerChanged = guildId !== previous?.[0] || workerId !== previous?.[1]
    if (workerChanged) {
      capabilities.value = undefined
      runTool.value = 'claude'
      resetRunModel()
    }
    runError.value = ''
    loadingCapabilities.value = false
    if (!guildId || !workerId) return
    loadingCapabilities.value = true
    try {
      const result = await api<{
        tool: string | null
        tools: string[]
        models: Record<string, WorkerModel[]>
      }>(`/guilds/${guildId}/workers/${workerId}/capabilities`)
      if (stale) return
      if (!capabilities.value?.tools.length || !result.tools.includes(runTool.value)) {
        runTool.value =
          result.tool && result.tools.includes(result.tool)
            ? result.tool
            : result.tools[0] || 'claude'
        resetRunModel()
      }
      capabilities.value = result
    } catch (e) {
      if (!stale) {
        capabilities.value = undefined
        runError.value = e instanceof Error ? e.message : String(e)
      }
    } finally {
      if (!stale) loadingCapabilities.value = false
    }
  },
  { immediate: true },
)

const freeWorkerAgents = computed(() =>
  agentsStore.agents.filter(
    (agent) =>
      agent.workerId === props.id && ['idle', 'error'].includes(agent.state) && !agent.taskId,
  ),
)
const isRunning = computed(
  () => props.kind === 'agent' && ['working', 'thinking', 'busy'].includes(props.entityState ?? ''),
)
const runDisabled = computed(
  () =>
    !canStartInteractive.value ||
    startingRun.value ||
    loadingCapabilities.value ||
    (props.quickStart && !capabilities.value?.tools.length) ||
    isRunning.value ||
    (props.kind === 'worker' &&
      (props.entityState === 'offline' || !freeWorkerAgents.value.length)),
)

const promptPlaceholder = computed(() =>
  props.quickStart ? 'Instructions (optional)…' : `Start an interactive ${runTool.value} task…`,
)

const modelPlaceholder = computed(() => {
  if (runTool.value === 'claude') return 'model (default)'
  if (runTool.value === 'codex') return 'model (default)'
  return 'model (optional)'
})

const TOOL_PROVIDER: Record<string, string> = {
  claude: 'anthropic',
  codex: 'openai',
}

const toolModels = computed<WorkerModel[]>(() => {
  if (runTool.value === 'pi') return capabilities.value?.models.pi ?? []
  const providerId = TOOL_PROVIDER[runTool.value]
  if (!providerId) return []
  return modelsStore.modelsForProvider(providerId)
})

function resetRunModel() {
  runModel.value = ''
  runProvider.value = ''
}

function modelKey(model: WorkerModel) {
  return model.provider ? `${model.provider}/${model.id}` : model.id
}
const modelSelection = computed({
  get: () =>
    runModel.value
      ? runTool.value === 'pi' && runProvider.value
        ? `${runProvider.value}/${runModel.value}`
        : runModel.value
      : '',
  set: (value: string) => {
    const model = toolModels.value.find((m) => modelKey(m) === value)
    runModel.value = model?.id ?? ''
    if (runTool.value === 'pi') runProvider.value = model?.provider ?? ''
  },
})

onMounted(() => {
  if (props.kind === 'agent' || props.kind === 'worker') modelsStore.loadModels()
})

let launch: { key: string; requestId: string } | undefined

async function handleRun() {
  if ((!props.quickStart && !runPrompt.value.trim()) || runDisabled.value) return
  const agentId = props.kind === 'worker' ? freeWorkerAgents.value[0]?.id : props.id
  if (!agentId) return
  if (!crypto.randomUUID) {
    runError.value = 'Interactive tasks require a secure connection (HTTPS or localhost).'
    return
  }
  const options = {
    tool: runTool.value,
    prompt: runPrompt.value.trim() || 'Start an interactive session and wait for my instructions.',
    model: runModel.value.trim(),
    provider: runProvider.value.trim(),
  }
  const key = JSON.stringify([guildStore.currentGuild?.id, agentId, options])
  if (launch?.key !== key) launch = { key, requestId: crypto.randomUUID() }
  startingRun.value = true
  runError.value = ''
  try {
    const result = await agentsStore.runAgent(agentId, { ...options, requestId: launch.requestId })
    launch = undefined
    runPrompt.value = ''
    if (result && typeof result === 'object' && 'taskId' in result) {
      uiStore.selectTask(String(result.taskId))
      uiStore.openTaskTab(String(result.taskId))
    }
  } catch (e: unknown) {
    runError.value = e instanceof Error ? e.message : String(e)
  } finally {
    startingRun.value = false
  }
}

async function handleStop() {
  runError.value = ''
  try {
    await agentsStore.stopAgent(props.id)
  } catch (e: unknown) {
    runError.value = e instanceof Error ? e.message : String(e)
  }
}

/* ------------------------------------------------------------------ */
/* Worker: task management and shutdown                                */
/* ------------------------------------------------------------------ */

const workerState = computed(() => props.entityState)

const shuttingDown = ref(false)
const actionError = ref('')

const expanded = ref(false)

const assignName = ref('')
const assignDesc = ref('')
const assignPhase = ref('execute')
const assigning = ref(false)
const assignError = ref('')

const followupTaskId = ref('')
const followupInstructions = ref('')
const sendingFollowup = ref(false)
const followupError = ref('')

const redirectTaskId = ref('')
const redirectInstructions = ref('')
const workerRedirecting = ref(false)
const workerRedirectError = ref('')

const cancelTaskId = ref('')
const workerCancelling = ref(false)
const workerCancelError = ref('')

const workerTasks = computed(() => tasksStore.liveTasks.filter((t) => t.worker_id === props.id))

const activeWorkerTasks = computed(() => workerTasks.value.filter((t) => t.state === 'working'))

const cancellableTasks = computed(() =>
  workerTasks.value.filter(
    (t) => t.state === 'pending' || t.state === 'working' || t.state === 'awaiting-review',
  ),
)

function _injectChat(content: string) {
  const guildId = guildStore.currentGuild?.id
  if (!guildId) return
  api(`/guilds/${guildId}/messages`, {
    method: 'POST',
    json: { from_agent: 'system', to_agent: 'user', content },
  }).catch((e) => console.warn('[EntityActions] failed to inject chat:', e))
}

function _workerLabel() {
  return agentsStore.workerDisplayName(props.id)
}

async function handleShutdown() {
  if (shuttingDown.value) return
  if (!window.confirm(`Send shutdown signal to ${_workerLabel()}? This cannot be undone.`)) return
  shuttingDown.value = true
  actionError.value = ''
  try {
    await agentsStore.shutdownWorker(props.id)
    _injectChat(`[Foreman] Sent shutdown signal to ${props.id} (operator-initiated).`)
  } catch (e: unknown) {
    actionError.value = e instanceof Error ? e.message : String(e)
  } finally {
    shuttingDown.value = false
  }
}

async function handleAssignTask() {
  const desc = assignDesc.value.trim()
  if (!desc || assigning.value) return
  assigning.value = true
  assignError.value = ''
  try {
    await agentsStore.assignTask(props.id, {
      description: desc,
      name: assignName.value.trim() || null,
      phase: assignPhase.value,
    })
    const label = (assignName.value.trim() || desc).slice(0, 60)
    _injectChat(`[Foreman] Assigned task to ${_workerLabel()}: '${label}'`)
    assignName.value = ''
    assignDesc.value = ''
    assignPhase.value = 'execute'
  } catch (e: unknown) {
    assignError.value = e instanceof Error ? e.message : String(e)
  } finally {
    assigning.value = false
  }
}

async function handleSendFollowup() {
  const taskId = followupTaskId.value
  const instructions = followupInstructions.value.trim()
  if (!taskId || !instructions || sendingFollowup.value) return
  const guildId = guildStore.currentGuild?.id
  if (!guildId) return
  sendingFollowup.value = true
  followupError.value = ''
  try {
    await tasksStore.sendFollowup(guildId, taskId, instructions)
    _injectChat(
      `[Foreman] Sent followup to ${_workerLabel()} on task ${taskId}: '${instructions.slice(0, 80)}'`,
    )
    followupInstructions.value = ''
    followupTaskId.value = ''
  } catch (e: unknown) {
    followupError.value = e instanceof Error ? e.message : String(e)
  } finally {
    sendingFollowup.value = false
  }
}

async function handleRedirectTask() {
  const taskId = redirectTaskId.value
  const instructions = redirectInstructions.value.trim()
  if (!taskId || !instructions || workerRedirecting.value) return
  const guildId = guildStore.currentGuild?.id
  if (!guildId) return
  workerRedirecting.value = true
  workerRedirectError.value = ''
  try {
    await tasksStore.redirectTask(guildId, taskId, instructions)
    _injectChat(
      `[Foreman] Redirected task ${taskId} on ${_workerLabel()}: '${instructions.slice(0, 80)}'`,
    )
    redirectInstructions.value = ''
    redirectTaskId.value = ''
  } catch (e: unknown) {
    workerRedirectError.value = e instanceof Error ? e.message : String(e)
  } finally {
    workerRedirecting.value = false
  }
}

function confirmCancellation(taskId: string) {
  const task = tasksStore.tasks.find((task) => task.id === taskId)
  const name = task?.name || task?.description?.slice(0, 60)
  return window.confirm(
    `Cancel task ${name ? `${name} (${taskId})` : taskId}? This will stop running work or remove queued work and mark the task cancelled. Existing changes and pull requests will not be undone.`,
  )
}

async function handleCancelTask() {
  const taskId = cancelTaskId.value
  if (!taskId || workerCancelling.value) return
  const guildId = guildStore.currentGuild?.id
  if (!guildId || !confirmCancellation(taskId)) return
  workerCancelling.value = true
  workerCancelError.value = ''
  try {
    await tasksStore.cancelTask(guildId, taskId)
    _injectChat(`[Foreman] Cancelled task ${taskId} on ${_workerLabel()} (operator-initiated).`)
    cancelTaskId.value = ''
  } catch (e: unknown) {
    workerCancelError.value = e instanceof Error ? e.message : String(e)
  } finally {
    workerCancelling.value = false
  }
}

watch(
  () => props.id,
  () => {
    if (props.kind !== 'worker') return
    expanded.value = false
    actionError.value = ''
    followupTaskId.value = ''
    followupInstructions.value = ''
    redirectTaskId.value = ''
    redirectInstructions.value = ''
    cancelTaskId.value = ''
  },
)

/* ------------------------------------------------------------------ */
/* Task and agent task controls                                        */
/* ------------------------------------------------------------------ */

const effectiveTaskId = computed(() =>
  props.kind === 'task' ? props.id : props.kind === 'agent' ? props.taskId : undefined,
)
const taskActionsPath = computed(() => {
  const guild = guildStore.currentGuild?.id
  const task = effectiveTaskId.value
  return guild && task
    ? `/guilds/${encodeURIComponent(guild)}/tasks/${encodeURIComponent(task)}/actions`
    : ''
})

// Only action IDs come from the server; labels, behavior and styles are local.
const taskControls = [
  { id: 'message', label: '➤ Send', style: 'redirect-btn', required: true },
  { id: 'redirect', label: '↩ Redirect', style: 'redirect-btn', required: true },
  { id: 'retry', label: '↺ Retry via Foreman', style: 'followup-btn', required: false },
  { id: 'followup', label: '↺ Follow-up', style: 'followup-btn', required: true },
  { id: 'finalize', label: '✓ Finalize', style: 'finalize-btn', required: false },
  { id: 'cancel', label: '✕ Cancel Task', style: 'cancel-task-btn', required: false },
] as const
type TaskControl = (typeof taskControls)[number]
type TaskActions = { state: string; actions: string[] }
const policy = ref<TaskActions>()
const draft = ref('')
const loading = ref(false)
let unconfirmed:
  | { action: TaskControl['id']; state: string; instructions?: string; request_id: string }
  | undefined
const pending = ref('')
const busy = computed(() => loading.value || !!pending.value)
const loadError = ref('')
const submitError = ref('')
const notice = ref('')
const refresh = ref(0)

function allowed(id: TaskControl['id']) {
  return policy.value?.actions.includes(id)
}
const controls = computed(() => taskControls.filter(({ id }) => allowed(id)))
const interactiveSession = computed(() => props.taskType === 'interactive' || allowed('message'))

function taskControlLabel(control: TaskControl) {
  if (interactiveSession.value && control.id === 'redirect') return '↩ Resume session'
  if (interactiveSession.value && control.id === 'cancel') return '✕ Close session'
  return control.label
}

const inputHint = computed(() => {
  if (allowed('message')) return 'Send a message to this interactive session…'
  if (allowed('redirect') && interactiveSession.value) return 'Instructions to resume this session…'
  if (allowed('redirect')) return 'New instructions — agent will be interrupted and resumed…'
  if (allowed('retry')) return 'Instructions for Foreman (optional for retry)…'
  if (allowed('followup')) return 'Follow-up instructions for Foreman…'
  return ''
})

watch(taskActionsPath, () => {
  policy.value = undefined
  unconfirmed = undefined
  pending.value = ''
  draft.value = ''
  submitError.value = ''
  notice.value = ''
})

// A slot can attach or reconnect after the task-state event arrives.
const taskWorkerOnline = computed(() =>
  agentsStore.agents.some((a) => a.workerId === props.taskWorkerId && a.state !== 'offline'),
)
const taskAgentId = computed(
  () => agentsStore.agents.find((a) => a.taskId === effectiveTaskId.value)?.id,
)

watch(
  [
    taskActionsPath,
    taskWorkerOnline,
    taskAgentId,
    () => tasksStore.tasks.find((t) => t.id === effectiveTaskId.value)?.branch,
    canStartInteractive,
    () => props.taskState,
    () => props.taskType,
    () => props.taskWorkerId,
    pending,
    refresh,
  ],
  async ([path], _, onCleanup) => {
    if (!path || pending.value) return
    let stale = false
    onCleanup(() => {
      stale = true
    })
    loading.value = true
    loadError.value = ''
    try {
      const result = await api<TaskActions>(path)
      if (!result?.state || typeof result.state !== 'string' || !Array.isArray(result.actions)) {
        throw new Error('Invalid task actions response')
      }
      if (!stale) policy.value = result
    } catch (error) {
      if (stale) return
      policy.value = undefined
      loadError.value = error instanceof Error ? error.message : 'Could not load task actions'
    } finally {
      if (!stale) loading.value = false
    }
  },
  { immediate: true },
)

function handleTaskEnter(event: KeyboardEvent) {
  if (event.shiftKey || event.isComposing) return
  const control = controls.value.find(
    ({ id }) => id === 'message' || (event.ctrlKey && (id === 'followup' || id === 'redirect')),
  )
  if (!control) return
  event.preventDefault()
  void submitTaskAction(control)
}

async function submitTaskAction(control: TaskControl) {
  const action = control.id
  const path = taskActionsPath.value
  const state = policy.value?.state
  if (!path || !state || busy.value || !allowed(action)) return
  const instructions =
    control.required || action === 'retry' ? draft.value.trim() || undefined : undefined
  if (control.required && !instructions) return
  if (action === 'cancel' && !confirmCancellation(effectiveTaskId.value)) return
  if (!crypto.randomUUID) {
    submitError.value = 'Task actions require a secure connection (HTTPS or localhost).'
    return
  }
  // A lost response doesn't mean the server didn't dispatch this action.
  if (
    unconfirmed?.action !== action ||
    unconfirmed.state !== state ||
    unconfirmed.instructions !== instructions
  ) {
    unconfirmed = { action, state, instructions, request_id: crypto.randomUUID() }
  }
  const requestId = unconfirmed.request_id
  pending.value = requestId
  submitError.value = ''
  notice.value = ''
  try {
    const result = await api<{ status: string; taskId: string }>(path, {
      method: 'POST',
      json: unconfirmed,
    })
    if (pending.value !== requestId) return
    if (!result?.status || result.taskId !== effectiveTaskId.value) {
      throw new Error('Could not confirm task action. Check task output before trying again.')
    }
    unconfirmed = undefined
    if (instructions) draft.value = ''
    if (action === 'retry') notice.value = 'Retry requested through Foreman.'
    if (action === 'followup') notice.value = 'Follow-up requested through Foreman.'
  } catch (error) {
    if (pending.value === requestId) {
      submitError.value = error instanceof Error ? error.message : 'Task action failed'
    }
  } finally {
    // Refresh even on conflicts or ambiguous failures; never replay the POST.
    if (pending.value === requestId) pending.value = ''
  }
}
</script>

<style scoped>
.actions-header,
.expand-label,
.section-header {
  font: 600 var(--text-small) / var(--leading-heading) var(--font-ui);
}

.tool-select,
.model-input,
.provider-input,
.prompt-input,
.prompt-textarea,
.task-select,
.phase-select {
  font: var(--text-input) / 1.5 var(--font-ui);
  min-width: 0;
  min-height: 44px;
}

.actions-panel {
  max-height: 50%;
  overflow-y: auto;
  min-width: 0;
  min-height: 0;
  flex-shrink: 0;
  padding: 8px 12px;
  background: #0c0700;
  border-top: 2px solid #2a1a05;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.actions-header {
  color: var(--color-amber);
}

.run-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.tool-select {
  background: var(--color-bg);
  border: 2px solid var(--color-brass-dark);
  color: var(--color-amber);
  padding: 5px 6px;
  cursor: pointer;
  flex-shrink: 0;
}
.tool-select:focus {
  border-color: var(--color-brass);
}

.model-input,
.provider-input {
  background: var(--color-bg);
  border: 2px solid var(--color-brass-dark);
  color: var(--color-text);
  padding: 5px 8px;
  flex: 1 1 8rem;
}
.model-input:focus,
.provider-input:focus {
  border-color: var(--color-brass);
}
.model-input::placeholder,
.provider-input::placeholder {
  color: var(--color-text-dim);
  font-style: italic;
}

.prompt-input {
  flex: 1 1 12rem;
  background: var(--color-bg);
  border: 2px solid var(--color-brass-dark);
  color: var(--color-text);
  padding: 5px 10px;
}
.prompt-input:focus {
  border-color: var(--color-brass);
  box-shadow: 0 0 8px rgba(232, 170, 0, 0.25);
}
.prompt-input::placeholder {
  color: var(--color-text-dim);
  font-style: italic;
}
.prompt-input:disabled,
.model-input:disabled,
.provider-input:disabled,
.tool-select:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.run-btn {
  padding: 5px 12px;
  color: var(--color-green);
  border-color: var(--color-green);
  flex-shrink: 0;
}
.quick-start .run-btn {
  background: var(--color-bg);
}
.run-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}
.run-btn:not(:disabled):hover {
  background: rgba(0, 255, 136, 0.12);
  box-shadow: 0 0 8px rgba(0, 255, 136, 0.3);
}

.stop-btn {
  padding: 5px 12px;
  color: var(--color-red);
  border-color: var(--color-red);
  flex-shrink: 0;
  animation: stopPulse 1.2s infinite;
}
.stop-btn:hover {
  background: rgba(255, 51, 51, 0.12);
}
@keyframes stopPulse {
  0%,
  100% {
    box-shadow: 0 0 0 rgba(255, 51, 51, 0);
  }
  50% {
    box-shadow: 0 0 8px rgba(255, 51, 51, 0.4);
  }
}

.action-error {
  padding: 4px 0 0;
  font-size: var(--text-small);
  color: var(--color-red);
  overflow-wrap: anywhere;
}

.section-input {
  width: 100%;
  flex: unset;
  box-sizing: border-box;
}

.prompt-textarea {
  width: 100%;
  background: var(--color-bg);
  border: 2px solid var(--color-brass-dark);
  color: var(--color-text);
  padding: 5px 10px;
  resize: vertical;
  box-sizing: border-box;
}
.prompt-textarea:focus {
  border-color: var(--color-brass);
  box-shadow: 0 0 8px rgba(232, 170, 0, 0.2);
}
.prompt-textarea::placeholder {
  color: var(--color-text-dim);
  font-style: italic;
}

.slot-status {
  color: var(--color-text-dim);
}

.shutdown-btn {
  color: var(--color-red);
  border-color: var(--color-red);
}
.shutdown-btn:not(:disabled):hover {
  background: rgba(255, 51, 51, 0.12);
  box-shadow: 0 0 8px rgba(255, 51, 51, 0.3);
}
.shutdown-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}

/* Expand toggle */
.expand-toggle {
  background: none;
  border: 0;
  font: inherit;
  display: flex;
  min-height: 44px;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  padding: 3px 0;
  user-select: none;
  opacity: 0.6;
  transition: opacity 0.15s;
}
.expand-toggle:hover {
  opacity: 1;
}
.expand-chevron {
  font-size: var(--text-caption);
  color: var(--color-teal);
}
.expand-label {
  color: var(--color-teal);
}

/* Expanded action sections */
.expanded-actions {
  display: flex;
  flex-direction: column;
  gap: 8px;
  border-top: 1px solid #1a0f02;
  padding-top: 8px;
}

.action-section {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 8px 10px;
  background: rgba(255, 255, 255, 0.02);
  border: 1px solid #1e1205;
}

.section-header {
  color: var(--color-text-dim);
  margin-bottom: 2px;
}

.section-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.task-select,
.phase-select {
  width: 100%;
  background: var(--color-bg);
  border: 2px solid var(--color-brass-dark);
  color: var(--color-text);
  padding: 4px 8px;
  box-sizing: border-box;
}
.phase-select {
  flex: 1;
}
.task-select:focus,
.phase-select:focus {
  border-color: var(--color-brass);
}

.assign-btn {
  color: var(--color-teal);
  border-color: var(--color-teal);
  padding: 4px 10px;
  flex-shrink: 0;
}
.assign-btn:not(:disabled):hover {
  background: rgba(0, 187, 170, 0.12);
  box-shadow: 0 0 8px rgba(0, 187, 170, 0.3);
}
.assign-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}

.worker-followup-btn {
  color: var(--color-amber);
  border-color: var(--color-amber);
  padding: 4px 10px;
  align-self: flex-start;
}
.worker-followup-btn:not(:disabled):hover {
  background: rgba(255, 204, 0, 0.12);
  box-shadow: 0 0 8px rgba(255, 204, 0, 0.3);
}
.worker-followup-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}

.worker-redirect-btn {
  color: var(--color-blue);
  border-color: var(--color-blue);
  padding: 4px 10px;
  align-self: flex-start;
}
.worker-redirect-btn:not(:disabled):hover {
  background: rgba(80, 120, 255, 0.12);
  box-shadow: 0 0 8px rgba(80, 120, 255, 0.3);
}
.worker-redirect-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}

.cancel-btn {
  color: var(--color-red);
  border-color: var(--color-red);
  padding: 4px 10px;
  align-self: flex-start;
}
.cancel-btn:not(:disabled):hover {
  background: rgba(255, 51, 51, 0.12);
  box-shadow: 0 0 8px rgba(255, 51, 51, 0.3);
}
.cancel-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}

.redirect-btn {
  background: linear-gradient(180deg, rgba(80, 120, 255, 0.2) 0%, rgba(50, 80, 200, 0.3) 100%);
  border-color: var(--color-blue);
  color: var(--color-blue);
  padding: 5px 12px;
}
.redirect-btn:hover:not(:disabled) {
  background: linear-gradient(180deg, rgba(80, 120, 255, 0.4) 0%, rgba(60, 100, 220, 0.5) 100%);
  box-shadow: 0 0 8px rgba(80, 120, 255, 0.3);
}
.redirect-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}

.cancel-task-btn {
  background: linear-gradient(180deg, rgba(220, 50, 50, 0.15) 0%, rgba(160, 30, 30, 0.25) 100%);
  border-color: var(--color-red);
  color: var(--color-red);
  padding: 4px 10px;
}
.cancel-task-btn:hover:not(:disabled) {
  background: linear-gradient(180deg, rgba(220, 50, 50, 0.35) 0%, rgba(180, 40, 40, 0.45) 100%);
  box-shadow: 0 0 8px rgba(220, 50, 50, 0.3);
}
.cancel-task-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}

.followup-btn {
  background: linear-gradient(180deg, rgba(255, 204, 0, 0.2) 0%, rgba(180, 140, 0, 0.3) 100%);
  border-color: var(--color-amber);
  color: var(--color-amber);
  padding: 5px 12px;
}
.followup-btn:hover:not(:disabled) {
  background: linear-gradient(180deg, rgba(255, 204, 0, 0.4) 0%, rgba(200, 160, 0, 0.5) 100%);
  box-shadow: 0 0 8px rgba(255, 204, 0, 0.3);
}
.followup-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}

.finalize-btn {
  background: linear-gradient(180deg, rgba(0, 187, 170, 0.2) 0%, rgba(0, 120, 110, 0.3) 100%);
  border-color: var(--color-teal);
  color: var(--color-teal);
  padding: 5px 12px;
}
.finalize-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}
.finalize-btn:hover:not(:disabled) {
  background: linear-gradient(180deg, rgba(0, 187, 170, 0.4) 0%, rgba(0, 150, 140, 0.5) 100%);
  box-shadow: 0 0 8px rgba(0, 187, 170, 0.3);
}
</style>
