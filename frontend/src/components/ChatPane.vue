<template>
  <div class="chat-pane panel-bg" :class="{ minimized }">
    <div class="chat-header" @click="toggleMinimize">
      <span class="chat-title" :title="paneTitle"><ForemanAvatar /> {{ paneTitle }}</span>
      <div class="header-controls">
        <span class="agent-status" v-if="foreman">
          <span class="status-dot" :class="foreman.state"></span>
          {{ foreman.state }}
        </span>
        <span v-if="pollLabel" class="poll-indicator">⏱ {{ pollLabel }}</span>
        <span class="minimize-btn">{{ minimized ? '▶' : '◀' }}</span>
      </div>
    </div>

    <div v-if="!minimized" class="chat-body">
      <div class="foreman-feed">
        <ConversationContext />
      </div>
      <WorkerList />
    </div>

    <button
      v-else
      type="button"
      class="collapsed-handle"
      title="Expand context pane"
      aria-label="Expand context pane"
      @click="toggleMinimize"
    >
      <span class="grip" aria-hidden="true">⋮</span>
      <span class="collapsed-label">CONTEXT</span>
      <span class="grip" aria-hidden="true">⋮</span>
    </button>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useGuildStore } from '../stores/guild'
import { useAgentsStore } from '../stores/agents'
import { useConversationsStore } from '../stores/conversations'
import { useUiStore } from '../stores/ui'
import ConversationContext from './chat-pane/ConversationContext.vue'
import ForemanAvatar from './ForemanAvatar.vue'
import WorkerList from './sidebar/WorkerList.vue'

const guildStore = useGuildStore()
const agentsStore = useAgentsStore()

const minimized = ref(false)
const uiStore = useUiStore()
const conversationsStore = useConversationsStore()

// The pane describes whatever the main view shows.
const paneTitle = computed(() => {
  const match = /^conversation-(\d+)$/.exec(uiStore.activeTab)
  if (!match) return 'FACTORY FLOOR'
  const conversation = conversationsStore.conversations.find((c) => c.id === Number(match[1]))
  return (conversation?.name || 'Conversation').toUpperCase()
})

const foreman = computed(() => agentsStore.agents.find((a) => a.type === 'foreman'))

// The guild maintenance timer is separate from Foreman's conversation check-ins.
const pollTick = ref(0)
let pollCountdownTimer: ReturnType<typeof setInterval> | null = null

const pollLabel = computed(() => {
  void pollTick.value // subscribe so re-render fires on each tick
  if (guildStore.nextPollAt === null) return ''
  const remaining = Math.max(0, Math.ceil((guildStore.nextPollAt - Date.now()) / 1000))
  if (remaining <= 0) return 'maintenance due'
  const mins = Math.ceil(remaining / 60)
  return `guild maintenance in ${mins}m`
})

// On phones the pane is a full-screen tab; minimizing would just blank it.
function toggleMinimize() {
  if (window.matchMedia?.('(max-width: 1024px)').matches) return
  minimized.value = !minimized.value
}

onMounted(() => {
  pollCountdownTimer = setInterval(() => {
    pollTick.value++
  }, 30_000)
})

onUnmounted(() => {
  if (pollCountdownTimer !== null) {
    clearInterval(pollCountdownTimer)
    pollCountdownTimer = null
  }
})
</script>

<style scoped>
.chat-pane {
  width: 360px;
  min-width: 360px;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  border-left: 2px solid var(--color-brass-dark);
  transition:
    width 0.2s ease,
    min-width 0.2s ease;
}

.chat-pane.minimized {
  width: 44px;
  min-width: 44px;
}

.chat-pane.minimized {
  box-shadow: inset 2px 0 0 transparent;
  transition:
    width 0.2s ease,
    min-width 0.2s ease,
    box-shadow 0.15s ease;
}

.chat-pane.minimized:hover {
  box-shadow: inset 3px 0 0 var(--color-brass-light);
}

.collapsed-handle {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 14px;
  padding: 0;
  border: none;
  background: transparent;
  color: var(--color-brass);
  cursor: col-resize;
  transition:
    background-color 0.15s ease,
    color 0.15s ease,
    box-shadow 0.15s ease;
}

.collapsed-handle:hover,
.collapsed-handle:focus-visible {
  background: rgba(232, 170, 0, 0.15);
  color: var(--color-brass-light);
  box-shadow: inset 0 0 12px rgba(255, 214, 68, 0.25);
  outline: none;
}

.grip {
  font-size: 18px;
  line-height: 1;
}

.collapsed-label {
  writing-mode: vertical-rl;
  font: 400 var(--text-section-title) / var(--leading-heading) var(--font-display);
  letter-spacing: 0.02em;
}

.chat-pane.minimized .chat-title,
.chat-pane.minimized .agent-status,
.chat-pane.minimized .poll-indicator {
  display: none;
}

.chat-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 14px;
  background: var(--color-bg-tertiary);
  border-bottom: 2px solid var(--color-brass-dark);
  cursor: pointer;
  flex-shrink: 0;
}

.chat-header:hover {
  background: rgba(232, 170, 0, 0.08);
}

.chat-title {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font: 400 var(--text-section-title) / var(--leading-heading) var(--font-display);
  color: var(--color-brass-light);
  letter-spacing: 0.02em;
  text-shadow: 0 0 6px rgba(255, 214, 68, 0.4);
}

.header-controls {
  display: flex;
  align-items: center;
  gap: 8px;
}

.agent-status {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: var(--text-caption);
  color: var(--color-text-dim);
}

.status-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  display: inline-block;
}

.status-dot.idle {
  background: var(--color-text-dim);
}
.status-dot.thinking {
  background: var(--color-blue);
}
.status-dot.working {
  background: var(--color-green);
}
.status-dot.busy {
  background: var(--color-orange);
}
.status-dot.error {
  background: var(--color-red);
}

.poll-indicator {
  font-size: var(--text-caption);
  color: var(--color-text-dim);
  opacity: 0.7;
  white-space: nowrap;
}

.minimize-btn {
  font-size: 10px;
  color: var(--color-brass);
}

.chat-body {
  flex: 1;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  min-height: 0;
}

.foreman-feed {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}

.chat-body :deep(.workers-section) {
  flex: 0 1 auto;
  max-height: 28%;
  min-height: 44px;
  overflow-y: auto;
}

@media (max-width: 1024px) {
  .chat-pane {
    border-left: none;
    border-radius: 0;
  }
  .chat-header {
    cursor: default;
  }
  .minimize-btn {
    display: none;
  }
}
</style>
