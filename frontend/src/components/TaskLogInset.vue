<template>
  <section class="task-log-inset" :aria-label="`Task ${taskId} log`">
    <div class="task-log-heading">
      <button class="msg-task-badge" @click="openTask">⛬ {{ taskId }}</button>
      <span>Task log</span>
    </div>
    <div
      ref="logsEl"
      class="task-log-scroll"
      role="region"
      :aria-label="`Task ${taskId} log output`"
      tabindex="0"
    >
      <slot />
    </div>
  </section>
</template>

<script setup lang="ts">
import { nextTick, onMounted, ref, watch } from 'vue'
import { useUiStore } from '../stores/ui'

const props = defineProps<{ taskId: string; activity: unknown }>()
const uiStore = useUiStore()
const logsEl = ref<HTMLElement | null>(null)

function openTask() {
  uiStore.selectTask(props.taskId)
  uiStore.openTaskTab(props.taskId)
}

function scrollToBottom() {
  if (logsEl.value) logsEl.value.scrollTop = logsEl.value.scrollHeight
}

onMounted(scrollToBottom)
watch(
  () => props.activity,
  async () => {
    const el = logsEl.value
    const follow = el && el.scrollHeight - el.scrollTop - el.clientHeight <= 48
    await nextTick()
    if (follow) scrollToBottom()
  },
  { deep: true },
)
</script>

<style scoped>
.task-log-inset {
  flex-shrink: 0;
  min-width: 0;
  margin: 8px 0 8px 16px;
  border: 1px solid var(--color-brass-dark);
  border-left: 3px solid var(--color-brass);
  border-radius: 4px;
  background: #100d08;
  overflow: hidden;
}

.task-log-heading {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--color-brass-dark);
  color: var(--color-text-dim);
  font-size: var(--text-small);
}

.msg-task-badge {
  padding: 2px 6px;
  border: 1px solid var(--color-brass-dark);
  border-radius: 3px;
  background: none;
  color: var(--color-brass-light);
  font: inherit;
  cursor: pointer;
}

.task-log-scroll {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 320px;
  overflow-y: auto;
  overscroll-behavior-y: contain;
  overflow-wrap: anywhere;
}

.task-log-scroll:focus-visible {
  outline: 2px solid var(--color-brass);
  outline-offset: -2px;
}
</style>
