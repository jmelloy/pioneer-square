import { defineStore } from 'pinia'
import { ref, watch } from 'vue'
import { useAuthStore } from './auth'
import { useAgentsStore } from './agents'
import { api, ApiError } from '../utils/api'
import type { ChatMessage, Guild, WSFrame, WSInbound, WSOutbound } from '../types'
import { WS_INBOUND_FIELDS } from '../types'

type WSHandler = (data: WSInbound) => void

// See WSFrame/UnknownWS in types.ts: everything else in this store — and
// every consumer registered via subscribeWS — works with the closed
// WSInbound union, narrowed here once per frame.
function isKnownWSInbound(frame: WSFrame): frame is WSInbound {
  return Object.prototype.hasOwnProperty.call(WS_INBOUND_FIELDS, frame.type)
}

export const useGuildStore = defineStore('guild', () => {
  const currentGuild = ref<Guild | null>(null)
  let guildGeneration = 0
  const guilds = ref<Guild[]>([])
  const isConnected = ref(false)
  const messages = ref<ChatMessage[]>([])
  const reconnectAttempt = ref(0)
  // Epoch ms when the next foreman poll check fires, from foreman-poll-status frames.
  const nextPollAt = ref<number | null>(null)
  let ws: WebSocket | null = null
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null
  let manualClose = false

  // Stores that want every inbound frame register here once (see agents.ts /
  // tasks.ts / conversations.ts / usage.ts). Persists across reconnects — unlike
  // the old per-call `onMessage` callback, it isn't reconnect-scoped state
  // that has to be re-threaded through connectWebSocket → _scheduleReconnect
  // → connectWebSocket on every retry.
  const consumers: WSHandler[] = []

  function subscribeWS(handler: WSHandler): () => void {
    consumers.push(handler)
    return () => {
      const idx = consumers.indexOf(handler)
      if (idx !== -1) consumers.splice(idx, 1)
    }
  }

  const MAX_RETRIES = 10
  const BASE_DELAY_MS = 1000
  const MAX_DELAY_MS = 30000

  function _backoffDelay(attempt: number): number {
    const exp = Math.min(MAX_DELAY_MS, BASE_DELAY_MS * 2 ** attempt)
    // Full jitter: random value in [0, exp]
    return Math.floor(Math.random() * exp)
  }

  async function loadGuilds() {
    try {
      guilds.value = await api<Guild[]>('/guilds')
    } catch (e) {
      console.error('Failed to load guilds', e)
      guilds.value = []
    }
  }

  async function renameGuild(guildId: string, name: string) {
    return updateGuild(guildId, { name })
  }

  async function updateGuild(
    guildId: string,
    updates: { name?: string; primary_repo?: string | null },
  ) {
    const result = await api<Guild>(`/guilds/${guildId}`, { method: 'PATCH', json: updates })
    if (currentGuild.value && currentGuild.value.id === guildId) {
      currentGuild.value = { ...currentGuild.value, ...updates }
    }
    const idx = guilds.value.findIndex((g) => g.id === guildId)
    if (idx !== -1) guilds.value[idx] = { ...guilds.value[idx], ...updates }
    return result
  }

  async function createGuild(name?: string) {
    const guild = await api<Guild>('/guilds', { method: 'POST', json: { name } })
    guilds.value.unshift(guild)
    return guild
  }

  async function joinGuild(guildId: string): Promise<Guild | null> {
    const generation = ++guildGeneration
    try {
      const guild = await api<Guild>(`/guilds/${guildId}`)
      if (generation !== guildGeneration) return null
      currentGuild.value = guild
      messages.value = (guild.messages || []).filter(
        (m: ChatMessage) => (m.from || m.from_agent) !== 'github' || m.conversationId != null,
      )
      return guild
    } catch (e) {
      console.error('Failed to join guild', e)
      return null
    }
  }

  watch(
    () => useAuthStore().loginToken,
    () => disconnectWebSocket(),
    { flush: 'sync' },
  )

  function connectWebSocket(guildId: string): WebSocket | null {
    if (!useAuthStore().loginToken) {
      disconnectWebSocket()
      return null
    }
    manualClose = false
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
    if (ws) {
      try {
        ws.onopen = ws.onmessage = ws.onclose = ws.onerror = null
        ws.close()
      } catch {
        /* ignore */
      }
    }

    let socket: WebSocket
    try {
      const wsProto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
      const authStore = useAuthStore()
      const tokenParam = `?token=${encodeURIComponent(authStore.loginToken)}`
      socket = new WebSocket(`${wsProto}//${window.location.host}/ws/${guildId}${tokenParam}`)
    } catch {
      console.error('Failed to construct WebSocket')
      _scheduleReconnect(guildId)
      // Return a dummy that callers won't use; the real one will be wired up on retry.
      return ws as WebSocket
    }
    ws = socket

    socket.onopen = () => {
      if (socket !== ws) return
      isConnected.value = true
      reconnectAttempt.value = 0
    }
    socket.onmessage = (event) => {
      if (socket !== ws) return
      let frame: WSFrame
      try {
        frame = JSON.parse(event.data) as WSFrame
      } catch (e) {
        console.warn('Dropping non-JSON WS frame', e)
        return
      }
      if (!isKnownWSInbound(frame)) return
      try {
        handleWebSocketMessage(frame)
        for (const consumer of consumers) consumer(frame)
      } catch (e) {
        console.error('Error processing WS message', e)
      }
    }
    socket.onclose = async (event) => {
      if (socket !== ws) return
      isConnected.value = false
      if (manualClose || !useAuthStore().loginToken || event.code === 4403) return
      // Browsers hide pre-upgrade denial codes; use REST to distinguish revoked access.
      try {
        await api<Guild>(`/guilds/${guildId}`)
      } catch (error) {
        if (error instanceof ApiError && [401, 403, 404].includes(error.status)) return
      }
      if (socket !== ws || manualClose) return
      if (!event.wasClean) {
        console.warn(`WebSocket closed (code=${event.code} reason=${event.reason || 'n/a'})`)
      }
      _scheduleReconnect(guildId)
    }
    socket.onerror = () => {
      if (socket !== ws) return
      isConnected.value = false
      console.error('WebSocket transport error')
    }
    return socket
  }

  function _scheduleReconnect(guildId: string) {
    if (manualClose || !useAuthStore().loginToken) return
    if (reconnectAttempt.value >= MAX_RETRIES) {
      console.error(`WebSocket reconnect gave up after ${MAX_RETRIES} attempts`)
      return
    }
    const delay = _backoffDelay(reconnectAttempt.value)
    reconnectAttempt.value += 1
    console.info(
      `WebSocket reconnect attempt ${reconnectAttempt.value}/${MAX_RETRIES} in ${delay}ms`,
    )
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null
      connectWebSocket(guildId)
    }, delay)
  }

  function disconnectWebSocket() {
    manualClose = true
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
    if (ws) {
      try {
        ws.close()
      } catch {
        /* ignore */
      }
      ws = null
    }
    isConnected.value = false
    reconnectAttempt.value = 0
  }

  function clearGuild() {
    guildGeneration++
    disconnectWebSocket()
    currentGuild.value = null
    messages.value = []
    nextPollAt.value = null
  }

  function sendMessage(data: WSOutbound): boolean {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      console.warn('sendMessage: socket not open, dropping', data.type)
      return false
    }
    try {
      ws.send(JSON.stringify(data))
      return true
    } catch (e) {
      console.error('sendMessage failed', e)
      return false
    }
  }

  function handleWebSocketMessage(data: WSInbound) {
    if (data.type === 'chat') {
      if (data.from !== 'github' || data.conversationId != null) {
        // Replace any matching optimistic local entry instead of duplicating
        const localIdx = messages.value.findIndex(
          (m) => m._local && m.from === data.from && m.content === data.content,
        )
        if (localIdx !== -1) {
          messages.value.splice(localIdx, 1, data)
        } else {
          messages.value.push(data)
        }
      }
    } else if (data.type === 'guild-updated') {
      if (currentGuild.value && currentGuild.value.id === data.id) {
        currentGuild.value = { ...currentGuild.value, name: data.name }
      }
      const idx = guilds.value.findIndex((g) => g.id === data.id)
      if (idx !== -1) guilds.value[idx] = { ...guilds.value[idx], name: data.name }
    } else if (data.type === 'task-complete') {
      const agentsStore = useAgentsStore()
      messages.value.push({
        type: 'chat',
        from: 'system',
        to: 'user',
        content: data.prUrl
          ? `✓ ${agentsStore.workerDisplayName(data.workerId)} done — PR: ${data.prUrl}`
          : `✓ ${agentsStore.workerDisplayName(data.workerId)} finished (no PR)`,
        prUrl: data.prUrl || null,
        createdAt: new Date().toISOString(),
      })
    } else if (data.type === 'needs-input') {
      const agentsStore = useAgentsStore()
      messages.value.push({
        type: 'chat',
        from: 'system',
        to: 'user',
        content: `⚠ ${agentsStore.workerDisplayName(data.workerId)} needs attention on: "${data.description}"`,
        createdAt: new Date().toISOString(),
      })
    } else if (data.type === 'task-assigned') {
      const agentsStore = useAgentsStore()
      const taskName = (data.name || data.description || '').slice(0, 60)
      messages.value.push({
        type: 'chat',
        from: 'system',
        to: 'user',
        content: `→ ${agentsStore.workerDisplayName(data.workerId)} assigned: ${taskName}`,
        createdAt: new Date().toISOString(),
      })
    } else if (data.type === 'foreman-poll-status') {
      const secs = typeof data.nextCheckIn === 'number' ? data.nextCheckIn : null
      nextPollAt.value = secs !== null ? Date.now() + secs * 1000 : null
    }
  }

  return {
    currentGuild,
    guilds,
    isConnected,
    reconnectAttempt,
    messages,
    nextPollAt,
    loadGuilds,
    createGuild,
    renameGuild,
    updateGuild,
    joinGuild,
    connectWebSocket,
    disconnectWebSocket,
    clearGuild,
    sendMessage,
    handleWebSocketMessage,
    subscribeWS,
  }
})
