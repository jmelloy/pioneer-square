<template>
  <div class="conversation-detail">
    <div v-if="!conversation" class="empty-state">Loading conversation…</div>
    <template v-else>
      <div class="conversation-heading">
        <div class="conversation-header">
          <div class="pane-title">
            <form
              v-if="editingTitle"
              class="title-editor"
              @submit.prevent="saveTitle"
              @keydown.esc.prevent="cancelTitleEdit"
            >
              <input
                ref="titleInput"
                v-model="titleDraft"
                aria-label="Conversation title"
                :aria-invalid="!!titleValidationError"
                aria-describedby="conversation-title-error"
                maxlength="48"
                :disabled="savingTitle"
              />
              <button
                class="pixel-btn"
                type="submit"
                :disabled="savingTitle || !!titleValidationError"
              >
                Save
              </button>
              <button
                class="pixel-btn"
                type="button"
                :disabled="savingTitle"
                @click="cancelTitleEdit"
              >
                Cancel
              </button>
              <span id="conversation-title-error" role="alert">{{
                titleError || titleValidationError
              }}</span>
            </form>
            <template v-else>
              <span class="title-text">{{ conversation.name || conversation.id }}</span>
              <button
                class="header-btn icon-btn"
                aria-label="Edit conversation title"
                title="Edit title"
                :disabled="savingTitle"
                @click="editTitle"
              >
                ✎
              </button>
            </template>
          </div>
          <div class="conversation-meta">
            <span
              class="status-dot"
              :class="'status-' + conversation.status"
              role="img"
              :aria-label="conversationsStore.statusLabel(conversation.status)"
              >●</span
            >
            <span v-if="conversation.status !== 'active'" class="meta-status">{{
              conversationsStore.statusLabel(conversation.status)
            }}</span>
            <span
              class="meta-text"
              :title="`#${conversation.id} · created ${formatRelative(conversation.created_at)}`"
              >updated {{ formatRelative(conversation.updated_at) }}</span
            >
            <button
              v-if="conversation.status !== 'closed' && conversation.kind !== 'guild'"
              class="header-btn close-btn"
              :disabled="acting"
              @click="onClose"
            >
              Close
            </button>
          </div>
        </div>
      </div>

      <div class="body chat-messages" ref="messagesEl">
        <button
          v-if="hasOlder"
          class="pixel-btn"
          :disabled="loadingOlder || loadingMessages || syncingMessages"
          @click="loadOlder"
        >
          {{ loadingOlder ? 'Loading…' : 'Load earlier activity' }}
        </button>
        <div v-if="messagesError" class="chat-empty">{{ messagesError }}</div>
        <div v-if="loadingMessages" class="chat-empty">Loading messages…</div>
        <div v-else-if="groupedMessages.length === 0" class="chat-empty">
          No messages in this conversation yet.
        </div>
        <component
          :is="entry.taskId ? TaskLogInset : 'div'"
          v-for="entry in timelineEntries"
          :key="entry.key"
          :class="{ 'timeline-message': !entry.taskId }"
          v-bind="entry.taskId ? { taskId: entry.taskId, activity: entry.messages } : {}"
        >
          <div
            v-for="(msg, i) in entry.messages"
            :key="isToolUseGroup(msg) ? i : workerMessageKey(msg)"
            class="chat-message"
            :data-conversation-entry="!entry.taskId ? entry.key : undefined"
            :class="[
              messageClasses(msg),
              { 'msg-tool': isToolUseGroup(msg) },
              {
                'worker-continuation': isWorkerContinuation(
                  msg,
                  i ? entry.messages[i - 1] : entry.previous,
                ),
              },
            ]"
          >
            <div
              v-if="!isWorkerContinuation(msg, i ? entry.messages[i - 1] : entry.previous)"
              class="msg-header"
            >
              <ForemanAvatar
                v-if="msgSender(msg) === 'foreman'"
                :src="(msg as ChatMessage).authorAvatar"
              />
              <MessageAvatar
                v-else-if="!isToolUseGroup(msg) && ['user', 'github'].includes(msgSender(msg))"
                :src="(msg as ChatMessage).authorAvatar"
                :name="(msg as ChatMessage).authorName"
              />
              <span class="msg-from" :class="'msg-from--' + msgSender(msg)">{{
                isToolUseGroup(msg) ? msg.from.toUpperCase() : senderLabel(msg)
              }}</span>
              <button
                v-if="!entry.taskId && taskBadge(msg)"
                class="msg-task-badge"
                :title="'Open task ' + taskBadge(msg)"
                @click="openTask(taskBadge(msg)!)"
              >
                ⛬ {{ taskBadge(msg) }}
              </button>
              <span
                v-if="!isToolUseGroup(msg) && sourceLabel(msg as ChatMessage)"
                class="msg-source"
              >
                via {{ sourceLabel(msg as ChatMessage) }}
              </span>
              <span v-if="(msg as ChatMessage).source !== 'worker'" class="msg-time">{{
                formatTime(
                  isToolUseGroup(msg)
                    ? msg.createdAt || msg.created_at
                    : (msg as ChatMessage).createdAt || (msg as ChatMessage).created_at,
                )
              }}</span>
            </div>

            <template v-if="isToolUseGroup(msg)">
              <span class="tool-use-summary">
                <span class="tool-use-label">{{ msg.tools.join(', ') }}</span>
                <span
                  v-if="msg.pending"
                  class="typing-indicator"
                  aria-label="Tool call in progress"
                >
                  <span class="typing-dot"></span>
                  <span class="typing-dot"></span>
                  <span class="typing-dot"></span>
                </span>
                <span v-else class="tool-use-done" aria-label="Tool call complete">✓</span>
              </span>
            </template>

            <GithubCheckGroup v-else-if="isGithubCheckGroup(msg)" :checks="msg.checks" />

            <div v-else-if="msg.piWidgets" class="pi-widget-stream">
              <PiWidgets :logs="msg.piWidgets.logs" />
              <details
                class="pi-widget-history"
                :open="expandedWidgetHistory.has(workerMessageKey(msg as ChatMessage))"
                @toggle="toggleWidgetHistory(workerMessageKey(msg as ChatMessage), $event)"
              >
                <summary>Raw widget history ({{ msg.piWidgets.history.length }})</summary>
                <pre v-if="expandedWidgetHistory.has(workerMessageKey(msg as ChatMessage))">{{
                  JSON.stringify(msg.piWidgets.history, null, 2)
                }}</pre>
              </details>
            </div>

            <PiToolCard
              v-else-if="msg.piToolGroup"
              :group="msg.piToolGroup"
              :expanded="expandedWorkerMessage === workerMessageKey(msg as ChatMessage)"
              @toggle="toggleWorkerMessage(msg as ChatMessage)"
            />

            <LogLine
              v-else-if="(msg as ChatMessage).source === 'worker'"
              :log="workerLog(msg as ChatMessage)"
              :expanded="expandedWorkerMessage === _msgKey(msg as ChatMessage)"
              @toggle="toggleWorkerMessage(msg as ChatMessage)"
            />

            <template v-else>
              <span
                v-if="
                  msgSender(msg as ChatMessage) !== 'user' &&
                  msgSender(msg as ChatMessage) !== 'system'
                "
                class="msg-content msg-content--markdown markdown-prose"
                v-artifacts
                v-html="renderMarkdown((msg as ChatMessage).content)"
              ></span>
              <span v-else class="msg-content">{{ (msg as ChatMessage).content }}</span>
            </template>
          </div>
        </component>
      </div>

      <div v-if="conversation.status !== 'closed'" class="reply-row">
        <AttachmentTray
          :attachments="attach.attachments.value"
          :notice="attach.notice.value"
          @remove="attach.remove"
          @retry="attach.retry"
        />
        <div
          class="reply-input-group"
          :class="{ dragging: attach.dragging.value }"
          @dragover="attach.onDragOver"
          @dragleave="attach.onDragLeave"
          @drop="attach.onDrop"
        >
          <AttachButton @files="attach.addFiles" />
          <textarea
            v-model="replyText"
            class="reply-input"
            placeholder="Reply..."
            rows="3"
            :disabled="sending"
            @keydown.enter.exact.prevent="onReply"
            @paste="attach.onPaste"
          ></textarea>
          <button
            class="pixel-btn send-btn"
            :disabled="
              sending || attach.uploading.value || (!replyText.trim() && !attach.ready.value.length)
            "
            @click="onReply"
          >
            {{ sending ? '…' : '▶' }}
          </button>
        </div>
        <div v-if="replyError" class="reply-error">{{ replyError }}</div>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import AttachmentTray from './AttachmentTray.vue'
import AttachButton from './AttachButton.vue'
import ForemanAvatar from './ForemanAvatar.vue'
import MessageAvatar from './MessageAvatar.vue'
import GithubCheckGroup from './GithubCheckGroup.vue'
import { groupGithubChecks, isGithubCheckGroup } from '../utils/githubChecks'
import { useAttachments } from '../composables/useAttachments'
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { useGuildStore } from '../stores/guild'
import { useConversationsStore } from '../stores/conversations'
import { useUiStore } from '../stores/ui'
import { formatClock, formatRelative } from '../utils/format'
import { renderMarkdown } from '../utils/markdown'
import { vArtifacts } from '../utils/artifacts'
import { ApiError } from '../utils/api'
import {
  mergeConversationMessages,
  messageDate,
  previousMessagePage,
} from '../utils/conversationHistory'
import { useChatGrouping, isToolUseGroup, msgSender } from '../composables/useChatGrouping'
import type { GroupedMessage } from '../composables/useChatGrouping'
import TaskLogInset from './TaskLogInset.vue'
import LogLine from './log-pane/LogLine.vue'
import PiToolCard from './log-pane/PiToolCard.vue'
import PiWidgets from './log-pane/PiWidgets.vue'
import { piWidgetEvent } from '../utils/piWidgets'
import { compactPiToolUpdates, type PiToolGroup } from '../utils/compactPiToolUpdates'
import type { IndexedLog } from '../utils/compactClaudeLogs'
import type { ChatMessage, LogEntry } from '../types'

const props = defineProps<{
  id: number
}>()

const guildStore = useGuildStore()
const conversationsStore = useConversationsStore()
const uiStore = useUiStore()

const acting = ref(false)
const loadingMessages = ref(false)
const messagesEl = ref<HTMLElement | null>(null)
const replyText = ref('')
const attach = useAttachments(() => guildStore.currentGuild?.id)
const sending = ref(false)
const replyError = ref<string | null>(null)

const conversation = computed(() => conversationsStore.conversations.find((c) => c.id === props.id))
const editingTitle = ref(false)
const titleDraft = ref('')
const titleInput = ref<HTMLInputElement | null>(null)
const savingTitle = ref(false)
const titleError = ref<string | null>(null)
const normalizedTitle = computed(() => titleDraft.value.replace(/\s+/gu, ' ').trim())
const titleValidationError = computed(() =>
  !normalizedTitle.value || normalizedTitle.value.length > 48
    ? 'Use 1–48 characters for the title.'
    : null,
)

async function editTitle() {
  titleDraft.value = conversation.value?.name || ''
  titleError.value = null
  editingTitle.value = true
  await nextTick()
  titleInput.value?.focus()
  titleInput.value?.select()
}

function cancelTitleEdit() {
  if (savingTitle.value) return
  editingTitle.value = false
  titleError.value = null
}

async function saveTitle() {
  const guildId = guildStore.currentGuild?.id
  if (!guildId || savingTitle.value || titleValidationError.value) return
  const conversationId = props.id
  savingTitle.value = true
  titleError.value = null
  try {
    await conversationsStore.renameConversation(guildId, conversationId, normalizedTitle.value)
    if (props.id === conversationId && guildStore.currentGuild?.id === guildId)
      editingTitle.value = false
  } catch (e) {
    if (props.id === conversationId && guildStore.currentGuild?.id === guildId)
      titleError.value = e instanceof ApiError ? e.message : 'Failed to rename conversation'
  } finally {
    savingTitle.value = false
  }
}

watch([() => props.id, () => guildStore.currentGuild?.id], () => {
  editingTitle.value = false
  titleError.value = null
})

function openTask(taskId: string) {
  uiStore.selectTask(taskId)
  uiStore.openTaskTab(taskId)
}

// History fetched once per conversation (#1298) — separate from the live WS
// feed below since the guild-wide `guildStore.messages` window is capped and
// may have already scrolled this conversation's older messages out.
const history = ref<ChatMessage[]>([])
const resumeSince = ref<string>()
const hasOlder = ref(false)
const loadingOlder = ref(false)
const syncingMessages = ref(false)
const messagesError = ref<string | null>(null)
let refreshPending = false

async function loadOlder() {
  const guildId = guildStore.currentGuild?.id
  if (!guildId || loadingOlder.value || loadingMessages.value || syncingMessages.value) return
  const conversationId = props.id
  loadingOlder.value = true
  const el = messagesEl.value
  try {
    const page = await conversationsStore.fetchConversationMessages(guildId, conversationId, {
      ...previousMessagePage(history.value),
      limit: 100,
    })
    if (props.id !== conversationId || guildStore.currentGuild?.id !== guildId) return
    const height = el?.scrollHeight || 0
    const viewport = el?.getBoundingClientRect()
    // An existing capped inset can move above a reply without growing the timeline.
    const anchor = Array.from(
      el?.querySelectorAll<HTMLElement>('[data-conversation-entry]') || [],
    ).find((entry) => {
      const rect = entry.getBoundingClientRect()
      return viewport && rect.bottom > viewport.top && rect.top < viewport.bottom
    })
    const offset = anchor && viewport ? anchor.getBoundingClientRect().top - viewport.top : 0
    history.value = mergeConversationMessages(page.messages, history.value)
    if (!resumeSince.value) {
      const latest = history.value.at(-1)
      resumeSince.value = latest ? messageDate(latest) : undefined
    }
    hasOlder.value = page.has_previous
    messagesError.value = null
    await nextTick()
    if (el) {
      el.scrollTop +=
        anchor && el.contains(anchor)
          ? anchor.getBoundingClientRect().top - el.getBoundingClientRect().top - offset
          : el.scrollHeight - height
    }
  } catch {
    messagesError.value = 'Could not load earlier activity. Try again.'
  } finally {
    loadingOlder.value = false
  }
}

// Live messages arrive on the shared guild WS connection (see stores/guild.ts)
// tagged with `conversationId` (backend/foreman/journal.py, routes/conversations.py);
// filter down to this conversation so in-progress/streaming replies show up
// immediately.
const liveMessages = computed(() =>
  guildStore.messages.filter((m) => (m as ChatMessage).conversationId === props.id),
)

function _msgKey(m: ChatMessage): string {
  const timestamp = (m.createdAt || m.created_at || '').replace(/\+00:00$/, 'Z')
  return `${timestamp}|${m.from || m.from_agent}|${m.taskId || ''}|${m.content}`
}

// Merge fetched history with the live feed, deduping messages the live feed
// already delivered before/after the REST fetch landed.
const messages = computed<ChatMessage[]>(() =>
  mergeConversationMessages(history.value, liveMessages.value),
)

const toolGroupedMessages = useChatGrouping(messages)
const groupedMessages = computed(() => {
  const messages = groupGithubChecks(toolGroupedMessages.value)
  const workers = new Map<string, IndexedLog[]>()
  messages.forEach((msg, index) => {
    if (isToolUseGroup(msg) || msg.source !== 'worker' || !msg.taskId) return
    const key = JSON.stringify([msg.taskId, msgSender(msg)])
    if (!workers.has(key)) workers.set(key, [])
    workers.get(key)!.push({ log: workerLog(msg), index })
  })
  const groups = new Map<number, PiToolGroup>()
  const widgets = new Map<number, { logs: LogEntry[]; history: LogEntry[] }>()
  const hidden = new Set<number>()
  for (const logs of workers.values()) {
    const widgetEntries = logs.filter(({ log }) => piWidgetEvent(log.detail))
    if (widgetEntries.length) {
      widgets.set(widgetEntries[0]!.index, {
        logs: logs.map(({ log }) => log),
        history: widgetEntries.map(({ log }) => log),
      })
      for (const entry of widgetEntries.slice(1)) hidden.add(entry.index)
    }
    for (const item of compactPiToolUpdates(logs)) {
      if (!('type' in item) || item.type !== 'pi-tool') continue
      groups.set(item.entries[0]!.index, item)
      for (const entry of item.entries.slice(1)) hidden.add(entry.index)
    }
  }
  return messages.flatMap((msg, index) =>
    hidden.has(index)
      ? []
      : [{ ...msg, piToolGroup: groups.get(index), piWidgets: widgets.get(index) }],
  )
})
// Keep one inset at the task's first loaded log; later output stays inside it.
const timelineEntries = computed(() => {
  type Entry = {
    key: string
    taskId?: string
    messages: typeof groupedMessages.value
    previous?: GroupedMessage
  }
  const entries: Entry[] = []
  const tasks = new Map<string, Entry>()
  groupedMessages.value.forEach((msg, index) => {
    const taskId = !isToolUseGroup(msg) && msg.source === 'worker' ? msg.taskId : null
    if (taskId) {
      let entry = tasks.get(taskId)
      if (!entry) {
        entry = {
          key: JSON.stringify([guildStore.currentGuild?.id, props.id, 'task', taskId]),
          taskId,
          messages: [],
        }
        tasks.set(taskId, entry)
        entries.push(entry)
      }
      entry.messages.push(msg)
    } else {
      entries.push({
        key: isToolUseGroup(msg) ? `tool-${index}` : workerMessageKey(msg),
        messages: [msg],
        previous: groupedMessages.value[index - 1],
      })
    }
  })
  return entries
})
const expandedWorkerMessage = ref<string | null>(null)
const expandedWidgetHistory = ref(new Set<string>())

function toggleWidgetHistory(key: string, event: Event) {
  if ((event.target as HTMLDetailsElement).open) expandedWidgetHistory.value.add(key)
  else expandedWidgetHistory.value.delete(key)
}

function workerLog(msg: ChatMessage): LogEntry {
  return {
    line: msg.content,
    timestamp: msg.createdAt || msg.created_at || '',
    detail: msg.detail,
    level: msg.level,
  }
}

function workerMessageKey(msg: ChatMessage & { piToolGroup?: PiToolGroup }): string {
  return msg.piToolGroup || msg.piWidgets
    ? JSON.stringify([guildStore.currentGuild?.id, props.id, 'pi-stream', _msgKey(msg)])
    : _msgKey(msg)
}

function toggleWorkerMessage(msg: ChatMessage & { piToolGroup?: PiToolGroup }) {
  const key = workerMessageKey(msg)
  expandedWorkerMessage.value = expandedWorkerMessage.value === key ? null : key
}

function isWorkerContinuation(msg: GroupedMessage, previous?: GroupedMessage): boolean {
  if (isToolUseGroup(msg) || !previous || isToolUseGroup(previous)) return false
  return (
    msg.source === 'worker' &&
    previous.source === 'worker' &&
    msgSender(msg) === msgSender(previous) &&
    msg.taskId === previous.taskId
  )
}

function messageClasses(msg: GroupedMessage) {
  const sender = msgSender(msg)
  return {
    'from-user': sender === 'user',
    'from-system': sender === 'system',
    'from-worker': !isToolUseGroup(msg) && msg.source === 'worker',
    'from-github': sender === 'github',
    'from-foreman': sender === 'foreman',
    'from-agent': sender !== 'user' && sender !== 'system',
  }
}

function senderLabel(msg: ChatMessage): string {
  if (msg.authorName) return msg.authorName
  const sender = msgSender(msg)
  if (sender === 'user') return 'USER'
  if (sender === 'github') return 'GITHUB'
  if (sender === 'system') return 'SYS'
  if (sender === 'foreman') return 'FOREMAN'
  if (msg.source === 'worker') return `WORKER · ${sender}`
  return sender.toUpperCase()
}

const SOURCE_LABELS: Record<string, string> = {
  discord: 'Discord',
  api: 'API',
  web: 'Web',
  worker: 'Worker',
  github: 'GitHub',
}

function sourceLabel(msg: ChatMessage): string | null {
  const source = msg.source
  if (!source || source === 'web') return null
  return SOURCE_LABELS[source] ?? source
}

const formatTime = (iso?: string) => formatClock(iso)

function taskBadge(msg: GroupedMessage): string | null {
  const taskId = (msg as { taskId?: string | null }).taskId
  return taskId ? taskId : null
}

async function load() {
  const guildId = guildStore.currentGuild?.id
  if (!guildId) return
  const conversationId = props.id
  history.value = []
  messagesError.value = null
  hasOlder.value = true
  loadingMessages.value = true
  resumeSince.value = undefined
  const messagesLoad = conversationsStore.fetchConversationMessages(guildId, conversationId)
  // Bindings can change after the list was fetched, without a conversation update event.
  const metadataLoad = conversationsStore.fetchConversation(guildId, conversationId).catch((e) => {
    console.error('Failed to fetch conversation', e)
  })
  try {
    const page = await messagesLoad
    if (props.id !== conversationId || guildStore.currentGuild?.id !== guildId) return
    history.value = page.messages
    hasOlder.value = page.has_previous
    const latest = page.messages.at(-1)
    resumeSince.value = latest ? messageDate(latest) : undefined
  } catch {
    messagesError.value = 'Could not load messages. Try loading earlier activity.'
  } finally {
    loadingMessages.value = false
    await metadataLoad
  }
}

async function onReply() {
  const guildId = guildStore.currentGuild?.id
  const content = attach.compose(replyText.value)
  if (!guildId || !content || sending.value || attach.uploading.value || attach.hasErrors.value)
    return
  sending.value = true
  replyError.value = null
  try {
    // Append immediately; the server's WS broadcast (deduped via _msgKey)
    // will land on top of this once it arrives.
    const posted = await conversationsStore.postConversationMessage(guildId, props.id, content)
    history.value = [...history.value, posted]
    replyText.value = ''
    attach.clear()
  } catch (e) {
    replyError.value = e instanceof ApiError ? e.message : 'Failed to send reply'
  } finally {
    sending.value = false
  }
}

async function onClose() {
  const guildId = guildStore.currentGuild?.id
  if (!guildId || acting.value) return
  acting.value = true
  try {
    await conversationsStore.closeConversation(guildId, props.id)
  } finally {
    acting.value = false
  }
}

onMounted(load)

watch([() => props.id, () => guildStore.currentGuild?.id], load)

async function refreshMessages() {
  const guildId = guildStore.currentGuild?.id
  if (
    !refreshPending ||
    !guildStore.isConnected ||
    !guildId ||
    loadingMessages.value ||
    loadingOlder.value ||
    syncingMessages.value
  )
    return
  refreshPending = false
  syncingMessages.value = true
  const conversationId = props.id
  // Resume from REST history, not live events that can arrive during reconnect.
  const since = resumeSince.value
  try {
    let page = await conversationsStore.fetchConversationMessages(guildId, conversationId, {
      since,
    })
    const fillGap = since != null || history.value.length > 0
    let fetched = page.messages
    let previousId: string | undefined
    // Drain a reconnect gap before advancing the cursor, even if it spans multiple pages.
    while (fillGap && page.has_previous) {
      if (props.id !== conversationId || guildStore.currentGuild?.id !== guildId) return
      const cursor = previousMessagePage(page.messages)
      if (!cursor.beforeId || cursor.beforeId === previousId)
        throw new Error('Invalid history cursor')
      previousId = cursor.beforeId
      page = await conversationsStore.fetchConversationMessages(guildId, conversationId, {
        since,
        ...cursor,
        limit: 100,
      })
      fetched = mergeConversationMessages(page.messages, fetched)
      if (props.id !== conversationId || guildStore.currentGuild?.id !== guildId) return
    }
    if (props.id !== conversationId || guildStore.currentGuild?.id !== guildId) return
    history.value = mergeConversationMessages(history.value, fetched)
    if (!since) hasOlder.value = page.has_previous
    const latest = fetched.at(-1)
    resumeSince.value = latest ? messageDate(latest) : since
    messagesError.value = null
  } catch {
    messagesError.value = 'Could not refresh messages. Reconnect or load earlier activity to retry.'
  } finally {
    syncingMessages.value = false
    if (refreshPending) void refreshMessages()
  }
}

watch([() => guildStore.isConnected, loadingMessages, loadingOlder], ([connected]) => {
  if (!connected) return
  refreshPending = true
  void refreshMessages()
})

// Distance (px) from the bottom still counted as "at the bottom".
const BOTTOM_THRESHOLD = 48

function isNearBottom(): boolean {
  const el = messagesEl.value
  if (!el) return true
  return el.scrollHeight - el.scrollTop - el.clientHeight <= BOTTOM_THRESHOLD
}

watch(
  messages,
  async () => {
    // Capture position before the DOM updates so we only follow new content
    // when the user was already at/near the bottom.
    const stick = !loadingOlder.value && isNearBottom()
    await nextTick()
    if (stick && messagesEl.value) {
      messagesEl.value.scrollTop = messagesEl.value.scrollHeight
    }
  },
  { deep: true },
)
</script>

<style scoped>
.conversation-detail {
  width: 100%;
  height: 100%;
  min-width: 0;
  min-height: 0;
  max-width: 100%;
  max-height: 100%;
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  background: #080500;
  container: conversation / inline-size;
}

.conversation-heading {
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
  min-height: 0;
  max-height: 40%;
  overflow-y: auto;
  overscroll-behavior-y: contain;
}

.empty-state {
  padding: 24px;
  text-align: center;
  color: var(--color-text-dim);
  font-size: var(--text-body);
  line-height: var(--leading-body);
  font-style: italic;
}

.conversation-header {
  display: grid;
  grid-template-columns: minmax(min(10rem, 100%), 1fr) auto;
  grid-template-areas: 'title meta';
  align-items: center;
  gap: 4px 8px;
  padding: 12px 16px 10px;
  background: #0f0a02;
  border-bottom: 1px solid var(--color-brass-dark);
  flex-shrink: 0;
}

.pane-title {
  grid-area: title;
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 4px;
}

.conversation-meta {
  grid-area: meta;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 6px 8px;
  font-size: var(--text-caption);
  color: var(--color-text-dim);
}

/* ponytail: the pane, not the viewport, decides when meta drops under the title */
@container conversation (max-width: 560px) {
  .conversation-header {
    grid-template-columns: minmax(0, 1fr);
    grid-template-areas: 'title' 'meta';
  }

  .conversation-meta {
    justify-content: flex-start;
  }

  .conversation-meta .close-btn {
    margin-left: auto;
  }
}

.header-btn {
  height: 28px;
  min-width: 28px;
  padding: 0 10px;
  background: none;
  border: 1px solid var(--color-brass-dark);
  border-radius: 3px;
  color: var(--color-text);
  font: 500 var(--text-small) / 1 var(--font-ui);
  cursor: pointer;
  flex-shrink: 0;
}

.header-btn:hover:not(:disabled) {
  background: rgba(232, 170, 0, 0.06);
  border-color: var(--color-brass);
}

.header-btn:disabled {
  opacity: 0.45;
  cursor: default;
}

.icon-btn {
  padding: 0;
  border-color: transparent;
  color: var(--color-text-dim);
}

.status-dot {
  font-size: 10px;
}
.status-active {
  color: var(--color-green);
}
.status-archived {
  color: var(--color-amber);
}
.status-closed {
  color: var(--color-text-dim);
}

.meta-text,
.meta-status {
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.title-editor {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.title-editor input {
  min-width: 0;
  max-width: 100%;
  background: var(--color-bg);
  border: 2px solid var(--color-brass-dark);
  color: var(--color-text);
  font-family: var(--font-ui);
  padding: 8px 10px;
}

.title-editor input:focus {
  border-color: var(--color-brass);
}

.title-editor [role='alert'] {
  flex-basis: 100%;
  color: var(--color-red);
}

.title-text {
  font: 400 var(--text-page-title) / var(--leading-heading) var(--font-display);
  overflow-wrap: anywhere;
  min-width: 0;
  flex: 0 1 auto;
  color: var(--color-brass-light);
}

.body.chat-messages {
  flex: 1;
  overflow-y: auto;
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-height: 0;
}

.timeline-message {
  display: contents;
}

.chat-empty {
  color: var(--color-text-dim);
  font-size: var(--text-body);
  line-height: var(--leading-body);
  text-align: center;
  margin-top: 20px;
  font-style: italic;
}

.chat-message {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 6px 10px;
  border-radius: 2px;
  max-width: 90%;
}

.pi-widget-stream {
  min-width: 0;
}

.pi-widget-history {
  color: var(--color-text-dim);
  font: var(--text-small) / var(--leading-body) var(--font-ui);
}

.pi-widget-history summary {
  cursor: pointer;
}

.pi-widget-history pre {
  max-height: 28rem;
  overflow: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-family: var(--font-mono);
}

.chat-message.from-user {
  align-self: flex-end;
  background: rgba(232, 170, 0, 0.15);
  border: 1px solid var(--color-brass-dark);
  border-right: 3px solid var(--color-brass);
}

.chat-message.from-agent {
  align-self: flex-start;
  background: rgba(0, 187, 170, 0.08);
  border: 1px solid rgba(0, 187, 170, 0.25);
  border-left: 3px solid var(--color-teal);
}

.chat-message.from-foreman {
  align-self: flex-start;
  background: rgba(0, 187, 170, 0.1);
  border: 1px solid rgba(0, 187, 170, 0.35);
  border-left: 3px solid var(--color-teal);
  max-width: 95%;
}

.chat-message.msg-tool {
  align-self: flex-start;
  background: rgba(0, 0, 0, 0.25);
  border: 1px solid rgba(232, 170, 0, 0.15);
  border-left: 3px solid var(--color-brass-dark);
  max-width: 95%;
  padding: 5px 8px;
}

.chat-message.from-system {
  align-self: center;
  background: rgba(80, 80, 80, 0.08);
  border: 1px solid rgba(120, 120, 120, 0.2);
  max-width: 95%;
}

.msg-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.msg-from {
  font: 600 var(--text-small) / var(--leading-heading) var(--font-ui);
  color: var(--color-brass);
}

.msg-from--user {
  color: var(--color-brass-light);
}

.msg-from--foreman {
  color: var(--color-teal);
  background: rgba(0, 187, 170, 0.15);
  border: 1px solid rgba(0, 187, 170, 0.4);
  padding: 1px 5px;
  letter-spacing: normal;
}

.msg-from--system {
  color: var(--color-text-dim);
}

.from-system .msg-content {
  font-size: var(--text-small);
  color: var(--color-text-dim);
  font-style: italic;
}

.msg-content {
  font: var(--text-body) / var(--leading-body) var(--font-ui);
  color: var(--color-text);
  min-width: 0;
  overflow-wrap: anywhere;
}

.chat-message.from-worker {
  flex-shrink: 0;
  align-self: stretch;
  max-width: 100%;
  border: none;
  border-left: 2px solid var(--color-teal);
  border-radius: 0;
  background: none;
  padding: 2px 10px;
}

.worker-continuation {
  margin-top: -6px;
}

.chat-message.from-github {
  border-left-color: var(--color-blue);
  border-top-color: rgba(68, 170, 238, 0.2);
  border-right-color: rgba(68, 170, 238, 0.2);
  border-bottom-color: rgba(68, 170, 238, 0.2);
  background: rgba(68, 170, 238, 0.06);
}

.msg-from--github {
  color: var(--color-blue);
}

.msg-source {
  font-size: var(--text-caption);
  color: var(--color-text-dim);
  font-style: italic;
  flex-shrink: 0;
}

.msg-task-badge {
  font: 600 var(--text-caption) / 1.4 var(--font-ui);
  letter-spacing: 0.03em;
  color: var(--color-amber);
  background: rgba(232, 170, 0, 0.12);
  border: 1px solid rgba(232, 170, 0, 0.4);
  border-radius: 2px;
  padding: 1px 4px;
  flex-shrink: 0;
  white-space: nowrap;
  cursor: pointer;
}

.msg-time {
  font-size: var(--text-caption);
  font-variant-numeric: tabular-nums;
  color: var(--color-text-dim);
  flex-shrink: 0;
  margin-left: auto;
}

.tool-use-summary {
  display: flex;
  align-items: center;
  gap: 8px;
  font-family: var(--font-mono);
  font-size: var(--text-caption);
  color: var(--color-text-dim);
  opacity: 0.75;
  font-style: italic;
}

.tool-use-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}

.tool-use-done {
  color: var(--color-teal);
  font-style: normal;
  flex-shrink: 0;
}

.typing-indicator {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  flex-shrink: 0;
}

.typing-dot {
  width: 4px;
  height: 4px;
  border-radius: 50%;
  background: var(--color-brass);
  animation: typing-bounce 1.2s infinite ease-in-out;
}

.typing-dot:nth-child(2) {
  animation-delay: 0.2s;
}

.typing-dot:nth-child(3) {
  animation-delay: 0.4s;
}

@keyframes typing-bounce {
  0%,
  60%,
  100% {
    opacity: 0.3;
    transform: translateY(0);
  }
  30% {
    opacity: 1;
    transform: translateY(-2px);
  }
}

.reply-row {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  border-top: 2px solid var(--color-brass-dark);
  flex-shrink: 0;
}

.reply-input-group.dragging {
  outline: 2px dashed var(--color-brass);
  outline-offset: 2px;
}

.reply-input-group {
  display: flex;
  gap: 8px;
}

.reply-input {
  flex: 1;
  background: var(--color-bg);
  border: 2px solid var(--color-brass-dark);
  color: var(--color-text);
  font: var(--text-input) / 1.5 var(--font-ui);
  min-width: 0;
  padding: 10px;
  outline: none;
  resize: none;
  transition: border-color 0.15s;
}

.reply-input:disabled {
  opacity: 0.6;
}

.reply-input:focus {
  border-color: var(--color-brass);
  box-shadow: 0 0 8px rgba(232, 170, 0, 0.35);
}

.reply-input::placeholder {
  color: var(--color-text-dim);
  font-style: italic;
}

.reply-error {
  font-size: var(--text-small);
  overflow-wrap: anywhere;
  color: var(--color-red);
}

@media (max-width: 1024px) {
  .conversation-detail {
    padding-left: env(safe-area-inset-left);
    padding-right: env(safe-area-inset-right);
  }

  /* Bound the header and composer so flex leaves room for scrollback at any viewport height. */
  .conversation-heading {
    display: flex;
    flex-direction: column;
    flex-shrink: 0;
    max-height: 55%;
    overflow: auto;
  }

  .conversation-heading .conversation-header {
    padding: 8px 4px 8px 12px;
  }

  .header-btn {
    min-width: 44px;
    min-height: 44px;
  }

  .conversation-detail .reply-row {
    box-sizing: border-box;
    max-height: 40%;
    overflow-y: auto;
    padding: 8px;
  }

  .reply-input-group {
    flex-shrink: 0;
    align-items: center;
    min-width: 0;
  }

  .reply-input {
    box-sizing: border-box;
    height: 44px;
    min-height: 44px;
    padding: 8px;
    font-size: max(16px, var(--text-input));
  }

  .send-btn {
    min-width: 44px;
    min-height: 44px;
  }

  .body.chat-messages {
    max-width: 100%;
    box-sizing: border-box;
    overscroll-behavior-y: contain;
    padding: 8px 10px;
  }
}
</style>
