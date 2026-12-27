import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { useGuildStore } from './guild'
import { useUiStore } from './ui'
import { api } from '../utils/api'
import type { ChatMessage, Conversation, ConversationStatus, WSInbound } from '../types'

const STATUS_LABELS: Record<ConversationStatus, string> = {
  active: 'active',
  archived: 'archived',
  closed: 'closed',
}

const STATUS_COLORS: Record<ConversationStatus, string> = {
  active: 'green',
  archived: 'amber',
  closed: 'dim',
}

// Conversations UI/API surface (#1298, epic #1271). Wraps the routes in
// backend/routes/conversations.py and handles live WebSocket push events
// (conversation-created, conversation-updated) matching the pattern used by
// agents/tasks/usage stores.
export interface ConversationListOptions {
  status?: ConversationStatus
  q?: string
  updatedSince?: string
  limit?: number
  offset?: number
  signal?: AbortSignal
}

export interface ConversationHistoryOptions {
  since?: string
  before?: string
  beforeId?: string
  limit?: number
}

export interface ConversationHistoryPage {
  messages: ChatMessage[]
  has_previous: boolean
}

export const useConversationsStore = defineStore('conversations', () => {
  const uiStore = useUiStore()
  const conversations = ref<Conversation[]>([])
  let guildGeneration = 0
  const guildConversation = computed(() => conversations.value.find((c) => c.kind === 'guild'))
  // Set after sending a new top-level message: open the conversation it creates.
  let openNextCreated = false
  function expectNewConversation() {
    openNextCreated = true
  }

  function _upsertConversation(conversation: Conversation) {
    const idx = conversations.value.findIndex((c) => c.id === conversation.id)
    if (idx >= 0) {
      conversations.value[idx] = conversation
    } else {
      conversations.value.unshift(conversation)
    }
  }

  // Explicit options retain API semantics for archived browsing and cross-status search.
  async function fetchConversations(
    guildId: string,
    options: ConversationListOptions = { status: 'active' },
  ) {
    if (!guildId) return []
    const generation = guildGeneration
    const params = new URLSearchParams()
    if (options.status) params.set('status', options.status)
    if (options.q) params.set('q', options.q)
    if (options.updatedSince) params.set('updated_since', options.updatedSince)
    if (options.limit != null) params.set('limit', String(options.limit))
    if (options.offset != null) params.set('offset', String(options.offset))
    const query = params.size ? `?${params}` : ''
    const path = `/api/guilds/${guildId}/conversations${query}`
    const result = await api<Conversation[]>(
      path,
      options.signal ? { signal: options.signal } : undefined,
    )
    if (generation !== guildGeneration || options.signal?.aborted) return []
    // Filtered pages must not discard open tabs or overwrite newer live updates.
    const cached = new Map(conversations.value.map((c) => [c.id, c]))
    const accepted = result.map((c) => {
      const current = cached.get(c.id)
      return current && Date.parse(current.updated_at) > Date.parse(c.updated_at) ? current : c
    })
    const listedIds = new Set(result.map((c) => c.id))
    conversations.value = [...accepted, ...conversations.value.filter((c) => !listedIds.has(c.id))]
    return accepted
  }

  async function ensureIssueConversations(guildId: string, repo: string, issueNumber: number) {
    return api<Conversation[]>(`/api/guilds/${guildId}/issue-conversations`, {
      method: 'POST',
      json: { repo, issue_number: issueNumber },
    })
  }

  async function fetchConversation(guildId: string, conversationId: number) {
    const generation = guildGeneration
    const conversation = await api<Conversation>(
      `/api/guilds/${guildId}/conversations/${conversationId}`,
    )
    if (generation === guildGeneration) _upsertConversation(conversation)
    return conversation
  }

  // Preserve exact timestamp strings for PostgreSQL microsecond cursors.
  async function fetchConversationMessages(
    guildId: string,
    conversationId: number,
    options: ConversationHistoryOptions = {},
  ): Promise<ConversationHistoryPage> {
    const params = new URLSearchParams()
    if (options.since != null) params.set('since', options.since)
    if (options.before != null) params.set('before', options.before)
    if (options.beforeId != null) params.set('before_id', options.beforeId)
    if (options.limit != null) params.set('limit', String(options.limit))
    return api<ConversationHistoryPage>(
      `/api/guilds/${guildId}/conversations/${conversationId}/messages` +
        (params.size ? `?${params}` : ''),
    )
  }

  async function renameConversation(guildId: string, conversationId: number, name: string) {
    const generation = guildGeneration
    const conversation = await api<Conversation>(
      `/api/guilds/${guildId}/conversations/${conversationId}`,
      { method: 'PATCH', json: { name } },
    )
    if (generation === guildGeneration) _upsertConversation(conversation)
    return conversation
  }

  async function closeConversation(guildId: string, conversationId: number) {
    const generation = guildGeneration
    const conversation = await api<Conversation>(
      `/api/guilds/${guildId}/conversations/${conversationId}/close`,
      { method: 'PATCH' },
    )
    if (generation === guildGeneration) _upsertConversation(conversation)
    return conversation
  }

  // Post a reply into a conversation (#1311). Wraps
  // POST /conversations/{id}/messages (#1297) — the server also broadcasts
  // the new message over the guild WS, so ConversationDetailPanel's live
  // feed picks it up without this action touching any message list itself.
  async function postConversationMessage(
    guildId: string,
    conversationId: number,
    content: string,
  ): Promise<ChatMessage> {
    const created = await api<{
      id: string
      conversationId: number
      content: string
      createdAt: string
      authorName?: string | null
      authorAvatar?: string | null
    }>(`/api/guilds/${guildId}/conversations/${conversationId}/messages`, {
      method: 'POST',
      json: { content },
    })
    return {
      id: created.id,
      type: 'chat',
      from: 'user',
      to: 'foreman',
      content: created.content,
      createdAt: created.createdAt,
      conversationId: created.conversationId,
      authorName: created.authorName,
      authorAvatar: created.authorAvatar,
    }
  }

  /**
   * Handle incoming WebSocket messages for conversation lifecycle events.
   * Mirrors the pattern used by agents.ts and tasks.ts stores.
   */

  function handleWebSocketMessage(data: WSInbound) {
    switch (data.type) {
      case 'conversation-created': {
        const conversation: Conversation = {
          id: data.conversationId,
          user_id: data.userId ?? null,
          discord_thread_id: null,
          name: data.name || null,
          status: data.status || 'active',
          created_at: data.createdAt || new Date().toISOString(),
          updated_at: data.createdAt || new Date().toISOString(),
          kind: data.kind ?? 'user',
        }
        _upsertConversation(conversation)
        if (openNextCreated && conversation.kind !== 'guild') {
          openNextCreated = false
          uiStore.selectConversation(conversation.id)
        }
        break
      }
      case 'conversation-updated': {
        const idx = conversations.value.findIndex((c) => c.id === data.conversationId)
        if (idx >= 0) {
          const existing = conversations.value[idx]
          conversations.value[idx] = {
            ...existing,
            ...(data.name != null && { name: data.name }),
            ...(data.status != null && { status: data.status }),
            ...(data.discordThreadId != null && { discord_thread_id: data.discordThreadId }),
            updated_at: new Date().toISOString(),
          }
        }
        break
      }
    }
  }

  // Declare interest in every inbound WS frame — see subscribeWS in guild.ts,
  // which owns parsing/validation/routing and dispatches here.
  useGuildStore().subscribeWS(handleWebSocketMessage)

  function clearConversations() {
    // Discard pending responses from the guild we just left, even on a switch back.
    guildGeneration++
    conversations.value = []
    uiStore.resetConversationSelection()
  }

  function statusLabel(status: ConversationStatus | string) {
    return STATUS_LABELS[status as ConversationStatus] || status
  }
  function statusColor(status: ConversationStatus | string) {
    return STATUS_COLORS[status as ConversationStatus] || 'dim'
  }

  return {
    conversations,
    guildConversation,
    expectNewConversation,
    fetchConversations,
    ensureIssueConversations,
    fetchConversation,
    fetchConversationMessages,
    closeConversation,
    renameConversation,
    postConversationMessage,
    clearConversations,
    handleWebSocketMessage,
    statusLabel,
    statusColor,
  }
})
