<template>
  <div class="conversation-context">
    <template v-if="conversation">
      <section class="ctx-section">
        <h3 class="ctx-label">Context</h3>
        <div v-if="usage" class="meter-row">
          <span>{{ percent }}% full</span>
          <span class="mono">{{ formatK(usage.tokens) }} / {{ formatK(usage.budget) }}</span>
        </div>
        <div
          v-if="usage"
          class="meter"
          role="meter"
          :aria-valuenow="usage.tokens"
          aria-valuemin="0"
          :aria-valuemax="usage.budget"
          aria-label="Foreman context used"
        >
          <div class="meter-fill" :class="meterLevel" :style="{ width: percent + '%' }"></div>
        </div>
        <p v-else class="ctx-empty">{{ usageError || 'Loading…' }}</p>
        <p v-if="meterLevel === 'full'" class="ctx-warn">
          The Foreman stops when history passes the budget. Start a new conversation to continue.
        </p>
      </section>

      <section v-if="!isGuild" class="ctx-section">
        <h3 class="ctx-label">Tasks · {{ tasks.length }}</h3>
        <p v-if="!tasks.length" class="ctx-empty">No open tasks.</p>
        <ul v-else class="ctx-list">
          <li v-for="task in tasks" :key="task.id" class="task-row">
            <button type="button" class="task-link" @click="uiStore.openTaskTab(task.id)">
              {{ task.name || task.id }}
            </button>
            <span class="state-pill" :class="'state-' + task.state">{{ task.state }}</span>
          </li>
        </ul>
      </section>

      <section v-if="conversation.linked_issues?.length" class="ctx-section">
        <h3 class="ctx-label">Linked</h3>
        <ul class="ctx-list">
          <li v-for="issue in conversation.linked_issues" :key="issue.repo + issue.issue_number">
            <a
              class="mono"
              :href="`https://github.com/${issue.repo}/issues/${issue.issue_number}`"
              target="_blank"
              rel="noopener"
              >{{ issue.repo }}#{{ issue.issue_number }} ↗</a
            >
          </li>
        </ul>
      </section>
    </template>

    <template v-if="!conversation || isGuild">
      <section class="ctx-section">
        <h3 class="ctx-label">Guild</h3>
        <ul class="ctx-list">
          <li v-for="row in queue" :key="row.state" class="task-row">
            <span>{{ row.state }}</span>
            <span class="mono">{{ row.count }}</span>
          </li>
        </ul>
        <p v-if="!queue.length" class="ctx-empty">No open tasks.</p>
        <button
          v-if="conversationsStore.guildConversation && !conversation"
          type="button"
          class="guild-link"
          @click="openGuild"
        >
          Open Guild conversation →
        </button>
      </section>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useConversationsStore } from '../../stores/conversations'
import { useGuildStore } from '../../stores/guild'
import { useTasksStore } from '../../stores/tasks'
import { useUiStore } from '../../stores/ui'
import { api } from '../../utils/api'

interface ContextUsage {
  tokens: number
  budget: number
}

const uiStore = useUiStore()
const guildStore = useGuildStore()
const tasksStore = useTasksStore()
const conversationsStore = useConversationsStore()

const conversationId = computed(() => {
  const match = /^conversation-(\d+)$/.exec(uiStore.activeTab)
  return match ? Number(match[1]) : null
})
const conversation = computed(() =>
  conversationsStore.conversations.find((c) => c.id === conversationId.value),
)

const isGuild = computed(() => conversation.value?.kind === 'guild')

const tasks = computed(() =>
  tasksStore.liveTasks.filter((task) => {
    const id = conversationId.value
    return id != null && (task.conversation_ids ?? [task.conversation_id]).includes(id)
  }),
)

const queue = computed(() => {
  const counts = new Map<string, number>()
  for (const task of tasksStore.liveTasks) counts.set(task.state, (counts.get(task.state) ?? 0) + 1)
  return [...counts].map(([state, count]) => ({ state, count }))
})

const usage = ref<ContextUsage | null>(null)
const usageError = ref('')
const percent = computed(() =>
  usage.value ? Math.min(100, Math.round((usage.value.tokens / usage.value.budget) * 100)) : 0,
)
const meterLevel = computed(() =>
  percent.value >= 100 ? 'full' : percent.value >= 75 ? 'high' : 'ok',
)

// Refetch after each Foreman reply in this conversation, when its history grows.
const foremanReplies = computed(
  () =>
    guildStore.messages.filter(
      (msg) => msg.conversationId === conversationId.value && msg.from === 'foreman',
    ).length,
)

let request = 0
async function loadUsage() {
  const guildId = guildStore.currentGuild?.id
  const id = conversationId.value
  if (!guildId || id == null) return
  const mine = ++request
  try {
    const result = await api<ContextUsage>(`/api/guilds/${guildId}/conversations/${id}/context`)
    if (mine === request) {
      usage.value = result
      usageError.value = ''
    }
  } catch {
    if (mine === request) usageError.value = 'Context size unavailable.'
  }
}

watch(
  [conversationId, () => guildStore.currentGuild?.id],
  () => {
    usage.value = null
    void loadUsage()
  },
  { immediate: true },
)
watch(foremanReplies, () => void loadUsage())

function openGuild() {
  const id = conversationsStore.guildConversation?.id
  if (id != null) uiStore.selectConversation(id)
}

function formatK(tokens: number): string {
  return tokens >= 1000 ? `${Math.round(tokens / 1000)}k` : String(tokens)
}
</script>

<style scoped>
.conversation-context {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
}

.ctx-section {
  padding: 12px 14px;
  border-bottom: 1px solid #49301480;
}

.ctx-label {
  margin: 0 0 8px;
  font-size: var(--text-caption);
  font-weight: 600;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  color: var(--color-text-dim);
}

.ctx-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: var(--text-small);
}

.task-row,
.meter-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  font-size: var(--text-small);
}

.task-link,
.guild-link {
  background: none;
  border: none;
  padding: 0;
  color: var(--color-text);
  font: inherit;
  text-align: left;
  cursor: pointer;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.task-link:hover,
.guild-link:hover {
  color: var(--color-brass-light);
}

.guild-link {
  margin-top: 10px;
  color: var(--color-teal);
}

.state-pill {
  flex-shrink: 0;
  font-size: 11px;
  font-weight: 600;
  text-transform: uppercase;
  padding: 1px 6px;
  border: 1px solid currentColor;
  border-radius: 2px;
  color: var(--color-text-dim);
}
.state-working,
.state-planning {
  color: var(--color-blue);
}
.state-awaiting-review,
.state-needs-input {
  color: var(--color-amber);
}
.state-failed,
.state-error {
  color: var(--color-red);
}

.meter {
  height: 6px;
  margin-top: 6px;
  background: var(--color-bg-tertiary);
  border-radius: 2px;
  overflow: hidden;
}
.meter-fill {
  height: 100%;
  background: var(--color-green);
}
.meter-fill.high {
  background: var(--color-amber);
}
.meter-fill.full {
  background: var(--color-red);
}

.ctx-empty,
.ctx-warn {
  margin: 0;
  font-size: var(--text-small);
  color: var(--color-text-dim);
}
.ctx-warn {
  margin-top: 6px;
  color: var(--color-orange);
}

.mono {
  font-family: var(--font-mono);
  color: var(--color-text-dim);
}
a.mono:hover {
  color: var(--color-brass-light);
}
</style>
