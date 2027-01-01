import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import { useGuildStore } from './guild'
import { useUiStore } from './ui'
import { api } from '../utils/api'
import { formatWorkerId } from '../utils/format'
import { isVisibleLogEntry } from '../utils/logs'
import { logPages } from '../utils/logPages'
import type {
  Agent,
  AgentActivity,
  AgentState,
  LogDetail,
  LogEntry,
  LogLevel,
  Worker,
  WSInbound,
} from '../types'

const STATE_RANK: Record<string, number> = {
  working: 0,
  thinking: 1,
  busy: 2,
  error: 3,
  idle: 4,
  offline: 5,
}

interface RegisterAgentData {
  agentId: string
  agentName?: string
  agentType?: string
  workerId?: string | null
  workerName?: string
  workerAvatarId?: string | null
  state?: AgentState
  taskId?: string | null
  joinedAt?: string
}

interface RunAgentOpts {
  requestId: string
  tool: string
  prompt: string
  model?: string
  provider?: string
}

interface AssignTaskOpts {
  description: string
  name?: string | null
  phase?: string | null
  issueNumber?: number | null
  issueRepo?: string | null
}

export const useAgentsStore = defineStore('agents', () => {
  const uiStore = useUiStore()
  const agents = ref<Agent[]>([])
  const workerLogs = ref<Record<string, LogEntry[]>>({})
  const workerStateVersions = ref<Record<string, number>>({})
  let guildGeneration = 0

  // Unique workers derived from agent slots
  const workers = computed<Worker[]>(() => {
    const map = new Map<string, Worker>()
    for (const agent of agents.value) {
      if (!agent.workerId) continue
      if (!map.has(agent.workerId)) {
        map.set(agent.workerId, {
          id: agent.workerId,
          // Prefer the backend-supplied workerName; older backends that omit it
          // fall back to the workerId itself as a stable label.
          name: agent.workerName || agent.workerId,
          avatarId: agent.workerAvatarId,
          state: agent.state,
        })
      } else {
        const w = map.get(agent.workerId)!
        if ((STATE_RANK[agent.state] ?? 7) < (STATE_RANK[w.state] ?? 7)) {
          w.state = agent.state
        }
      }
    }
    return Array.from(map.values())
  })

  function updateWorkerIdentity(workerId: string, name?: string | null, avatarId?: string | null) {
    for (const agent of agents.value) {
      if (agent.workerId !== workerId) continue
      if (name !== undefined) agent.workerName = name ?? undefined
      if (avatarId !== undefined) agent.workerAvatarId = avatarId
    }
  }

  function registerAgent(agentData: RegisterAgentData) {
    if (agentData.agentType === 'foreman') return
    const existing = agents.value.find((a) => a.id === agentData.agentId)
    if (existing) {
      existing.state = agentData.state || 'idle'
      existing.name = agentData.agentName || existing.name
      if (agentData.workerId) existing.workerId = agentData.workerId
      if (agentData.workerName) existing.workerName = agentData.workerName
      if (agentData.taskId !== undefined) existing.taskId = agentData.taskId
    } else {
      const peer = agentData.workerId
        ? agents.value.find((a) => a.workerId === agentData.workerId)
        : undefined
      agents.value.push({
        id: agentData.agentId,
        name: agentData.agentName || 'Unknown',
        type: agentData.agentType || 'worker',
        workerId: agentData.workerId || null,
        workerName: agentData.workerName ?? peer?.workerName,
        workerAvatarId:
          agentData.workerAvatarId !== undefined ? agentData.workerAvatarId : peer?.workerAvatarId,
        state: agentData.state || 'idle',
        taskId: agentData.taskId ?? null,
        logs: [],
        joinedAt: agentData.joinedAt || new Date().toISOString(),
      })
    }
    const workerId = agentData.workerId || existing?.workerId
    if (workerId) updateWorkerIdentity(workerId, agentData.workerName, agentData.workerAvatarId)
  }

  function updateAgentState(
    agentId: string,
    state: AgentState,
    activity?: AgentActivity | null,
    taskId?: string | null,
  ): boolean {
    const agent = agents.value.find((a) => a.id === agentId)
    if (!agent) return false
    agent.state = state
    if (activity !== undefined) agent.activity = activity
    if (taskId !== undefined) agent.taskId = taskId
    // Idle/offline agents are by definition not working a task; clear the
    // link so a stale taskId from a prior run can't latch the agent to a row.
    if (state === 'idle' || state === 'offline') agent.taskId = null
    return true
  }

  // Resets the agent responsible for a completed task back to idle.
  // Tries agentId first; falls through to taskId lookup on a miss (e.g. race
  // during deregistration where agentId is present but no longer registered).
  function resetAgentForTask(data: { agentId?: string | null; taskId?: string }) {
    if (data.agentId && updateAgentState(data.agentId, 'idle', null, null)) return
    const match = agents.value.find((a) => a.taskId === data.taskId)
    if (match) updateAgentState(match.id, 'idle', null, null)
  }

  function addLog(
    agentId: string,
    line: string,
    timestamp?: string,
    detail?: LogDetail | null,
    level?: LogLevel | null,
  ) {
    const agent = agents.value.find((a) => a.id === agentId)
    if (agent && line) {
      const ts = timestamp || new Date().toISOString()
      const entry = { line, timestamp: ts, detail: detail || null, level: level || null }
      if (!isVisibleLogEntry(entry)) return
      agent.logs.push(entry)
      if (agent.logs.length > 500) agent.logs.shift()
    }
  }

  function addWorkerLog(
    workerId: string,
    line: string,
    timestamp?: string,
    detail?: LogDetail | null,
    level?: LogLevel | null,
  ) {
    if (!line) return
    if (!workerLogs.value[workerId]) workerLogs.value[workerId] = []
    const ts = timestamp || new Date().toISOString()
    const entry = {
      line,
      timestamp: ts,
      detail: detail || null,
      level: level || null,
    }
    if (!isVisibleLogEntry(entry)) return
    workerLogs.value[workerId].push(entry)
    if (workerLogs.value[workerId].length > 500) workerLogs.value[workerId].shift()
  }

  function sendMessage(agentId: string, content: string) {
    const guildStore = useGuildStore()
    guildStore.sendMessage({
      type: 'chat',
      from: 'user',
      to: agentId,
      content,
    })
  }

  function _currentGuildId(): string {
    const guildId = useGuildStore().currentGuild?.id
    if (!guildId) throw new Error('No active guild')
    return guildId
  }

  async function runAgent(
    agentId: string,
    { tool, prompt, model, provider, requestId }: RunAgentOpts,
  ) {
    const guildId = _currentGuildId()
    return api(`/guilds/${guildId}/agents/${agentId}/run`, {
      method: 'POST',
      json: {
        tool,
        prompt,
        model: model || undefined,
        provider: provider || undefined,
        request_id: requestId,
      },
    })
  }

  async function stopAgent(agentId: string) {
    const guildId = _currentGuildId()
    return api(`/guilds/${guildId}/agents/${agentId}/run`, { method: 'DELETE', okStatuses: [404] })
  }

  async function assignTask(
    workerId: string,
    { description, name, phase, issueNumber, issueRepo }: AssignTaskOpts,
  ) {
    const guildId = _currentGuildId()
    return api(`/guilds/${guildId}/workers/${workerId}/tasks`, {
      method: 'POST',
      json: {
        description,
        name: name || null,
        phase: phase ?? null,
        issue_number: issueNumber || null,
        issue_repo: issueRepo || null,
      },
    })
  }

  async function messageWorker(workerId: string, message: string) {
    const guildId = _currentGuildId()
    return api(`/guilds/${guildId}/workers/${workerId}/message`, {
      method: 'POST',
      json: { message },
    })
  }

  async function shutdownWorker(workerId: string) {
    const guildId = _currentGuildId()
    return api(`/guilds/${guildId}/workers/${workerId}/shutdown`, {
      method: 'POST',
    })
  }

  function firstIdleWorker() {
    const workerAgents = agents.value.filter((a) => a.workerId && a.state !== 'offline')
    const pick =
      workerAgents.find((a) => a.state === 'idle') ||
      workerAgents.find((a) => !['working', 'error'].includes(a.state)) ||
      workerAgents[0]
    return pick ? { id: pick.workerId, name: pick.name, state: pick.state } : null
  }

  // Returns the stored display name (e.g. "myhost/VD-3566") for a worker,
  // falling back to the droid-style ID for workers not yet seen via WebSocket.
  function workerDisplayName(workerId: string): string {
    const worker = workers.value.find((w) => w.id === workerId)
    return worker?.name ?? formatWorkerId(workerId)
  }

  function clearAgents() {
    guildGeneration++
    agents.value = []
    workerLogs.value = {}
    workerStateVersions.value = {}
    uiStore.resetWorkerAgentSelection()
  }

  type RawLog = { line: string; timestamp: string; detail?: unknown; level?: unknown }
  const _toLogEntry = (r: RawLog): LogEntry => ({
    line: r.line,
    timestamp: r.timestamp,
    detail: (r.detail as LogEntry['detail']) || null,
    level: (r.level as LogEntry['level']) || null,
  })

  async function fetchWorkerLogs(guildId: string, workerId: string) {
    const generation = guildGeneration
    try {
      let firstPage = true
      for await (const raw of logPages<RawLog>(`/guilds/${guildId}/logs?worker_id=${workerId}`)) {
        if (generation !== guildGeneration) return
        const logs = raw.map(_toLogEntry).filter(isVisibleLogEntry)
        if (firstPage) workerLogs.value[workerId] = logs
        else workerLogs.value[workerId].push(...logs)
        firstPage = false
      }
    } catch (e) {
      console.error('Failed to fetch worker logs', e)
    }
  }

  async function fetchAgentLogs(guildId: string, agentId: string) {
    const generation = guildGeneration
    try {
      let firstPage = true
      for await (const raw of logPages<RawLog>(`/guilds/${guildId}/logs?agent_id=${agentId}`)) {
        if (generation !== guildGeneration) return
        const agent = agents.value.find((a) => a.id === agentId)
        if (!agent) return
        const historical = raw.map(_toLogEntry).filter(isVisibleLogEntry)
        if (firstPage) agent.logs = historical
        else agent.logs.push(...historical)
        agent.logs = agent.logs.slice(-2000)
        firstPage = false
      }
    } catch (e) {
      console.error('Failed to fetch agent logs', e)
    }
  }

  function handleWebSocketMessage(data: WSInbound) {
    if (data.type === 'agent-joined') {
      registerAgent(data)
    } else if (data.type === 'worker-state') {
      // Worker connectivity (e.g. online) is not an agent execution state.
      updateWorkerIdentity(data.workerId, data.name, data.avatarId)
      workerStateVersions.value[data.workerId] = (workerStateVersions.value[data.workerId] ?? 0) + 1
    } else if (data.type === 'agent-state') {
      updateAgentState(
        data.agentId,
        data.state,
        data.activity ?? undefined,
        data.taskId ?? undefined,
      )
    } else if (data.type === 'task-complete') {
      // The worker returns to its idle pool immediately after sending task-complete.
      // Reset the agent proactively so the sidebar doesn't lag behind waiting for
      // the separate agent-state:idle frame (which may be delayed for short tasks).
      resetAgentForTask(data)
    } else if (data.type === 'task-followup-done') {
      // Same as task-complete: worker returns to idle after sending this.
      resetAgentForTask(data)
    } else if (data.type === 'terminal-output') {
      // Route to per-agent log buffer (includes task logs for agent-tab view)
      if (data.agentId) addLog(data.agentId, data.line, data.timestamp, data.detail, data.level)
      // Match worker history: task-scoped output belongs to task/agent tabs only.
      const wid =
        data.workerId ||
        (data.agentId ? agents.value.find((a) => a.id === data.agentId)?.workerId : null)
      if (wid && !data.taskId) {
        addWorkerLog(wid, data.line, data.timestamp, data.detail, data.level)
      }
    }
  }

  // Declare interest in every inbound WS frame — see subscribeWS in guild.ts,
  // which owns parsing/validation/routing and dispatches here.
  useGuildStore().subscribeWS(handleWebSocketMessage)

  return {
    agents,
    workers,
    workerLogs,
    workerStateVersions,
    registerAgent,
    updateAgentState,
    addLog,
    addWorkerLog,
    fetchWorkerLogs,
    fetchAgentLogs,
    sendMessage,
    runAgent,
    stopAgent,
    assignTask,
    messageWorker,
    shutdownWorker,
    firstIdleWorker,
    workerDisplayName,
    clearAgents,
    handleWebSocketMessage,
  }
})
