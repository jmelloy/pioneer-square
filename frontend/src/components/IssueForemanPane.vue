<template>
  <div class="ifp">
    <button type="button" class="ifp-head" :aria-expanded="expanded" @click="toggleExpanded">
      <span class="ifp-title"><ForemanAvatar /> Foreman</span>
      <span v-if="target" class="ifp-status">● {{ target.status }}</span>
      <span class="ifp-last">{{ expanded ? '' : (recent.at(-1)?.content ?? '') }}</span>
      <span class="ifp-caret">{{ expanded ? '▾ hide' : `▸ ${recent.length || ''}` }}</span>
    </button>

    <ul v-if="expanded && linked.length" class="ifp-convs">
      <li
        v-for="c in linked"
        :key="c.id"
        class="ifp-conv"
        :class="{ active: c.id === target?.id }"
        @click="targetId = c.id"
      >
        <span class="ifp-conv-name">{{ c.name || `Conversation #${c.id}` }}</span>
        <span class="ifp-conv-status">{{ c.status }}</span>
        <button class="ifp-open" title="Open conversation" @click.stop="open(c.id)">↗</button>
      </li>
    </ul>

    <div v-if="expanded && recent.length" class="ifp-activity">
      <div v-for="(m, i) in recent" :key="i" class="ifp-msg" :class="'from-' + sender(m)">
        <ForemanAvatar v-if="sender(m) === 'foreman'" />
        <span class="ifp-msg-from">{{ sender(m) === 'user' ? 'You' : sender(m) }}</span>
        <span class="ifp-msg-text">{{ m.content }}</span>
      </div>
    </div>

    <form class="ifp-compose" @submit.prevent="send">
      <textarea
        v-model="text"
        class="ifp-input"
        rows="1"
        placeholder="Ask the foreman…"
        @input="ensureConversation"
        @keydown.enter.exact.prevent="send"
      ></textarea>
      <button class="pixel-btn ifp-send" type="submit" :disabled="!text.trim() || sending">
        {{ sending ? '…' : 'Ask Foreman' }}
      </button>
    </form>
    <div v-if="error" class="ifp-error">{{ error }}</div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import ForemanAvatar from './ForemanAvatar.vue'
import { useConversationsStore } from '../stores/conversations'
import { useGuildStore } from '../stores/guild'
import { useUiStore } from '../stores/ui'
import type { ChatMessage, Conversation } from '../types'

const props = defineProps<{ owner: string; repo: string; issueNumber: number }>()

const DEFAULT_TEXT = 'Ask Foreman'

const guildStore = useGuildStore()
const conversationsStore = useConversationsStore()
const uiStore = useUiStore()

const issueRef = computed(() => `[${props.owner}/${props.repo}#${props.issueNumber}]`)

const text = ref(DEFAULT_TEXT)
// Collapsed to one line by default so the issue body keeps the room.
const expanded = ref(false)
const sending = ref(false)
const error = ref('')
const bound = ref<Conversation[]>([])
const targetId = ref<number | null>(null)
const history = ref<ChatMessage[]>([])
let pending: Promise<Conversation | null> | null = null

const linked = computed(() =>
  bound.value
    .map((c) => conversationsStore.conversations.find((live) => live.id === c.id) ?? c)
    .sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at)),
)

const target = computed(
  () =>
    linked.value.find((c) => c.id === targetId.value) ??
    linked.value.find((c) => c.status === 'active') ??
    linked.value[0] ??
    null,
)

function sender(m: ChatMessage): string {
  return String(m.from || m.from_agent || 'unknown')
}

// Last few plain chat lines of the target conversation: fetched history + live WS feed.
const recent = computed(() => {
  const id = target.value?.id
  if (id == null) return []
  const key = (m: ChatMessage) => `${sender(m)}|${m.content}`
  const seen = new Set(history.value.map(key))
  const live = guildStore.messages.filter(
    (m) => (m as ChatMessage).conversationId === id && !seen.has(key(m as ChatMessage)),
  ) as ChatMessage[]
  return [...history.value, ...live].filter((m) => !m.role && m.content).slice(-3)
})

watch(
  () => target.value?.id,
  async (id) => {
    history.value = []
    const guildId = guildStore.currentGuild?.id
    if (id == null || !guildId) return
    const since = new Date(Date.now() - 60 * 60 * 1000).toISOString()
    try {
      const page = await conversationsStore.fetchConversationMessages(guildId, id, since)
      if (target.value?.id === id && guildStore.currentGuild?.id === guildId) history.value = page
    } catch {
      if (target.value?.id === id) error.value = 'Could not load conversation history.'
    }
  },
  { immediate: true },
)

watch(
  () => [guildStore.currentGuild?.id, props.owner, props.repo, props.issueNumber] as const,
  (_, __, onCleanup) => {
    onCleanup(() => {
      pending = null
    })
    bound.value = []
    targetId.value = null
    expanded.value = false
    error.value = ''
  },
  { immediate: true },
)

function ensureConversation(): Promise<Conversation | null> {
  if (target.value) return Promise.resolve(target.value)
  if (pending) return pending
  const guildId = guildStore.currentGuild?.id
  if (!guildId) return Promise.resolve(null)
  error.value = ''
  const request: Promise<Conversation | null> = conversationsStore
    .ensureIssueConversations(guildId, `${props.owner}/${props.repo}`, props.issueNumber)
    .then((conversations) => {
      if (pending !== request) return null
      bound.value = conversations
      return target.value
    })
    .catch((e) => {
      if (pending === request) error.value = e instanceof Error ? e.message : String(e)
      return null
    })
    .finally(() => {
      if (pending === request) pending = null
    })
  pending = request
  return request
}

function toggleExpanded() {
  expanded.value = !expanded.value
  if (expanded.value) void ensureConversation()
}

function open(id: number) {
  uiStore.selectConversation(id)
  uiStore.openConversationTab(id)
}

async function send() {
  const body = text.value.trim()
  const guildId = guildStore.currentGuild?.id
  if (!body || !guildId || sending.value) return
  const content = `${issueRef.value} ${body}`
  error.value = ''
  sending.value = true
  try {
    const conversation = await ensureConversation()
    if (!conversation) return
    await conversationsStore.postConversationMessage(guildId, conversation.id, content)
    text.value = ''
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    sending.value = false
  }
}
</script>

<style scoped>
.ifp {
  border-top: 3px double var(--color-brass-dark);
  background: var(--color-bg-secondary);
  padding: 8px 12px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  flex-shrink: 0;
}
.ifp-head {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 2px 0;
  border: none;
  background: none;
  color: var(--color-text);
  font: var(--text-small) / var(--leading-heading) var(--font-ui);
  text-align: left;
  cursor: pointer;
}
.ifp-title {
  font-weight: 600;
  color: var(--color-teal);
  flex-shrink: 0;
}
.ifp-status {
  color: var(--color-green);
  font-size: var(--text-caption);
  white-space: nowrap;
}
.ifp-last {
  flex: 1;
  min-width: 0;
  color: var(--color-text-dim);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ifp-caret {
  color: var(--color-brass);
  white-space: nowrap;
}
.ifp-convs {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.ifp-conv {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  padding: 2px 6px;
  cursor: pointer;
  border-left: 2px solid transparent;
}
.ifp-conv.active {
  border-left-color: var(--color-brass);
  background: rgba(255, 255, 255, 0.04);
}
.ifp-conv-name {
  flex: 1;
  min-width: 0;
  overflow-wrap: anywhere;
}
.ifp-conv-status {
  color: var(--color-text-dim);
  font-size: 10px;
}
.ifp-open {
  background: none;
  border: none;
  color: var(--color-brass-light);
  cursor: pointer;
}
.ifp-activity {
  max-height: 96px;
  overflow-y: auto;
  font-size: 12px;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.ifp-msg {
  display: flex;
  gap: 6px;
}
.ifp-msg-from {
  color: var(--color-brass-light);
  flex-shrink: 0;
}
.ifp-msg-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ifp-compose {
  display: flex;
  gap: 6px;
}
.ifp-input {
  flex: 1;
  min-width: 0;
  background: var(--color-bg);
  border: 2px solid var(--color-brass-dark);
  color: var(--color-text);
  font-family: var(--font-mono);
  font-size: 12px;
  padding: 4px 8px;
  resize: vertical;
}
.ifp-input:focus {
  outline: none;
  border-color: var(--color-brass);
}
.ifp-error {
  color: var(--color-red, #e55);
  font-size: 11px;
  overflow-wrap: anywhere;
}

@media (max-width: 768px) {
  /* IssueViewer scrolls as one surface here; keep the Foreman docked at its bottom. */
  .ifp {
    position: sticky;
    bottom: 0;
    z-index: 1;
  }

  .ifp-input {
    font-size: 16px;
  }

  .ifp-open,
  .ifp-send {
    min-width: 44px;
    min-height: 44px;
  }

  .ifp-conv-name,
  .ifp-msg-text {
    min-width: 0;
    white-space: normal;
    overflow-wrap: anywhere;
  }
}
</style>
