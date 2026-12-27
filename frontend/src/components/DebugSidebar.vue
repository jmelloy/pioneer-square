<template>
  <div class="debug-sidebar-overlay ui-surface" @click.self="emit('close')">
    <div class="debug-sidebar">
      <div class="debug-sidebar-header">
        <span class="debug-sidebar-title">⚙ FOREMAN DEBUG</span>
        <div class="debug-sidebar-actions">
          <span class="debug-count">
            <template v-if="totalMessages > debugContext.length">
              Showing {{ debugContext.length }} of {{ totalMessages.toLocaleString() }} messages
            </template>
            <template v-else>
              {{ debugContext.length }} msg{{ debugContext.length !== 1 ? 's' : '' }} in context
            </template>
          </span>
          <button class="pixel-btn refresh-btn" @click="refreshDebug" :disabled="debugLoading">
            {{ debugLoading ? '...' : '↻' }}
          </button>
          <button
            class="pixel-btn clear-btn"
            @click="clearContext"
            :disabled="debugClearing"
            title="Delete the Foreman's history for this conversation. Chat messages stay."
          >
            {{ debugClearing ? '...' : 'CLR CTX' }}
          </button>
          <button class="close-btn" @click="emit('close')" title="Close">✕</button>
        </div>
      </div>

      <div class="debug-messages" ref="debugEl">
        <div v-if="debugContext.length === 0 && !debugLoading && !systemPrompt" class="debug-empty">
          No context — foreman hasn't run yet.
        </div>
        <div v-if="debugLoading" class="debug-empty">Loading...</div>

        <!-- System prompt rendered once at top -->
        <div v-if="systemPrompt" class="debug-msg debug-system">
          <span class="debug-role">SYSTEM</span>
          <span class="debug-text">{{ systemPrompt }}</span>
        </div>

        <div
          v-for="(msg, i) in debugContext"
          :key="i"
          class="debug-msg"
          :class="
            msg.role === 'assistant'
              ? 'debug-assistant'
              : isToolResponseMsg(msg)
                ? 'debug-tool-response'
                : 'debug-user'
          "
        >
          <div class="debug-msg-header">
            <span class="debug-role">{{
              isToolResponseMsg(msg) ? 'TOOL RESPONSE' : msg.role.toUpperCase()
            }}</span>
            <span
              v-if="msg.role === 'assistant' && (msg.input_tokens || msg.output_tokens)"
              class="debug-tokens"
              title="input / output tokens for this API call"
            >
              ↑ {{ (msg.input_tokens ?? 0).toLocaleString() }} / ↓
              {{ (msg.output_tokens ?? 0).toLocaleString() }} tokens
            </span>
          </div>
          <template v-if="typeof msg.content === 'string'">
            <span class="debug-text">{{ msg.content }}</span>
          </template>
          <template v-else>
            <div
              v-for="(block, bi) in msg.content"
              :key="bi"
              class="debug-block"
              :class="`debug-block-${block.type}`"
            >
              <span class="debug-block-type">{{ block.type }}</span>
              <template v-if="block.type === 'text'">
                <span class="debug-text">{{ block.text }}</span>
              </template>
              <template v-else-if="block.type === 'tool_use'">
                <span class="debug-tool-name">{{ block.name }}</span>
                <pre class="debug-pre">{{ JSON.stringify(block.input, null, 2) }}</pre>
              </template>
              <template v-else-if="block.type === 'tool_result'">
                <span class="debug-tool-id">id:{{ block.tool_use_id?.slice(-6) }}</span>
                <pre class="debug-pre">{{
                  typeof block.content === 'string' ? block.content : JSON.stringify(block.content)
                }}</pre>
              </template>
              <template v-else>
                <pre class="debug-pre">{{ JSON.stringify(block) }}</pre>
              </template>
            </div>
          </template>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, nextTick, onMounted } from 'vue'
import { useGuildStore } from '../stores/guild'
import { api } from '../utils/api'

const props = defineProps<{ conversationId: number }>()
const emit = defineEmits<{ close: [] }>()

const guildStore = useGuildStore()

interface DebugBlock {
  type: string
  text?: string
  name?: string
  input?: unknown
  tool_use_id?: string
  content?: unknown
}

interface DebugMessage {
  id?: number
  role: string
  content: string | DebugBlock[]
  is_tool_response?: boolean
  input_tokens?: number | null
  output_tokens?: number | null
}

const debugContext = ref<DebugMessage[]>([])
const systemPrompt = ref<string | null>(null)
const totalMessages = ref(0)
const debugLoading = ref(false)
const debugClearing = ref(false)
const debugEl = ref<HTMLElement | null>(null)

function isToolResponseMsg(msg: { role: string; content: unknown }) {
  return (
    msg.role === 'user' &&
    Array.isArray(msg.content) &&
    (msg.content as { type: string }[]).every((b) => b.type === 'tool_result')
  )
}

async function refreshDebug() {
  const guildId = guildStore.currentGuild?.id
  if (!guildId) return
  debugLoading.value = true
  try {
    const data = await api<{ messages?: DebugMessage[]; system?: string | null; total?: number }>(
      `/api/guilds/${guildId}/conversations/${props.conversationId}/foreman-history`,
    )
    debugContext.value = data?.messages ?? []
    systemPrompt.value = data?.system ?? null
    totalMessages.value = data?.total ?? data?.messages?.length ?? 0
  } catch (e) {
    console.error('Failed to load foreman context', e)
  } finally {
    debugLoading.value = false
    await nextTick()
    if (debugEl.value) debugEl.value.scrollTop = debugEl.value.scrollHeight
  }
}

async function clearContext() {
  const guildId = guildStore.currentGuild?.id
  if (!guildId) return
  if (
    !window.confirm(
      "Delete the Foreman's history for this conversation? Chat messages stay. This cannot be undone.",
    )
  )
    return
  debugClearing.value = true
  try {
    await api(`/api/guilds/${guildId}/conversations/${props.conversationId}/clear-history`, {
      method: 'POST',
    })
    debugContext.value = []
    systemPrompt.value = null
    totalMessages.value = 0
  } catch (e) {
    console.error('Failed to clear foreman context', e)
  } finally {
    debugClearing.value = false
  }
}

onMounted(() => refreshDebug())
</script>

<style scoped>
.debug-sidebar-overlay {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.4);
  z-index: 300;
  display: flex;
  justify-content: flex-end;
}

.debug-sidebar {
  width: 520px;
  max-width: 90vw;
  height: 100%;
  background: var(--color-bg-secondary);
  border-left: 2px solid var(--color-brass-dark);
  display: flex;
  flex-direction: column;
  box-shadow: -4px 0 24px rgba(0, 0, 0, 0.5);
}

.debug-sidebar-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 14px;
  background: var(--color-bg-tertiary);
  border-bottom: 2px solid var(--color-brass-dark);
  flex-shrink: 0;
  gap: 10px;
  flex-wrap: wrap;
}

.debug-sidebar-title {
  font: 400 var(--text-section-title) / var(--leading-heading) var(--font-display);
  color: var(--color-brass-light);
  text-shadow: 0 0 6px rgba(255, 214, 68, 0.4);
  min-width: 0;
  overflow-wrap: anywhere;
}

.debug-sidebar-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  min-width: 0;
}

.debug-count {
  font-size: var(--text-caption);
  color: var(--color-text-dim);
}

.refresh-btn {
  padding: 3px 7px;
}

.refresh-btn:disabled {
  opacity: 0.4;
  pointer-events: none;
}

.clear-btn {
  padding: 3px 6px;
  border-color: var(--color-red, #c0392b);
  color: var(--color-red, #c0392b);
}

.clear-btn:hover {
  background: rgba(192, 57, 43, 0.15);
}

.clear-btn:disabled {
  opacity: 0.4;
  pointer-events: none;
}

.close-btn {
  background: none;
  border: 1px solid var(--color-brass-dark);
  color: var(--color-text-dim);
  cursor: pointer;
  width: 44px;
  height: 44px;
  border-radius: 2px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: var(--text-card-title);
  transition:
    border-color 0.12s,
    color 0.12s;
}

.close-btn:hover {
  border-color: var(--color-brass);
  color: var(--color-text);
}

.debug-messages {
  flex: 1;
  overflow-y: auto;
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-height: 0;
}

.debug-empty {
  color: var(--color-text-dim);
  font-size: var(--text-small);
  text-align: center;
  margin-top: 20px;
  font-style: italic;
}

.debug-msg {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 6px 10px;
  border-radius: 2px;
}

.debug-msg-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  margin-bottom: 2px;
}

.debug-system {
  background: rgba(120, 80, 200, 0.07);
  border-left: 3px solid #8b5cf6;
}

.debug-assistant {
  background: rgba(0, 187, 170, 0.06);
  border-left: 3px solid var(--color-teal);
}

.debug-user {
  background: rgba(232, 170, 0, 0.06);
  border-left: 3px solid var(--color-brass-dark);
}

.debug-tool-response {
  background: rgba(80, 200, 120, 0.06);
  border-left: 3px solid #50c878;
}

.debug-role {
  font: 600 var(--text-caption) / 1.4 var(--font-ui);
  color: var(--color-text-dim);
}

.debug-system .debug-role {
  color: #8b5cf6;
}
.debug-assistant .debug-role {
  color: var(--color-teal);
}
.debug-user .debug-role {
  color: var(--color-brass);
}
.debug-tool-response .debug-role {
  color: #50c878;
}

.debug-tokens {
  font-size: var(--text-caption);
  font-variant-numeric: tabular-nums;
  color: var(--color-teal);
  opacity: 0.8;
  white-space: nowrap;
}

.debug-text {
  color: var(--color-text);
  font: var(--text-body) / var(--leading-body) var(--font-ui);
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.debug-block {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 3px 5px;
  border-radius: 2px;
  margin-top: 2px;
}

.debug-block-tool_use {
  background: rgba(255, 140, 0, 0.1);
  border: 1px solid rgba(255, 140, 0, 0.25);
}

.debug-block-tool_result {
  background: rgba(80, 200, 120, 0.07);
  border: 1px solid rgba(80, 200, 120, 0.2);
}

.debug-block-type {
  font: 600 var(--text-caption) / 1.4 var(--font-ui);
  color: var(--color-text-dim);
  text-transform: uppercase;
}

.debug-block-tool_use .debug-block-type {
  color: #ff8c00;
}
.debug-block-tool_result .debug-block-type {
  color: #50c878;
}

.debug-tool-name {
  font-weight: bold;
  color: #ff8c00;
  font-size: var(--text-small);
}

.debug-tool-id {
  font: var(--text-caption) / 1.4 var(--font-mono);
  overflow-wrap: anywhere;
  color: #50c878;
}

.debug-pre {
  margin: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  color: var(--color-text-dim);
  font: var(--text-small) / var(--leading-body) var(--font-mono);
  max-height: 120px;
  overflow-y: auto;
}
</style>
