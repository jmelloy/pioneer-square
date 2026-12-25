<template>
  <div class="event-group pi-tool-card" :class="{ 'pi-tool-card--failed': group.priority === 3 }">
    <button
      type="button"
      class="turn-summary event-summary"
      :aria-expanded="expanded"
      @click="$emit('toggle')"
    >
      <span aria-hidden="true">{{ expanded ? '▾' : '▸' }}</span>
      <span>{{ piUiText(group.summary) }}</span>
      <span v-if="duration !== undefined" class="pi-tool-duration">{{ duration }}s</span>
    </button>
    <div v-if="expanded" class="turn-body">
      <LogLine
        v-if="group.call"
        :log="group.call.log"
        :expanded="inputExpanded"
        @toggle="inputExpanded = !inputExpanded"
      />
      <div class="pi-tool-output-label">
        {{ group.priority >= 2 ? 'OUTPUT' : isBash ? 'LIVE OUTPUT' : 'LATEST UPDATE' }}
      </div>
      <pre v-if="output" ref="outputEl" class="pi-tool-output">{{ visibleOutput }}</pre>
      <div v-else class="pi-tool-empty">
        {{ group.priority >= 2 ? 'No text output.' : 'Waiting for output…' }}
      </div>
      <button
        v-if="isTruncated"
        type="button"
        class="pi-tool-show-output"
        @click="showFullOutput = !showFullOutput"
      >
        {{ showFullOutput ? 'Show output tail' : 'Show full output' }}
      </button>
      <details class="pi-tool-raw" @toggle="rawOpen = ($event.target as HTMLDetailsElement).open">
        <summary>Raw events ({{ group.entries.length }})</summary>
        <pre v-if="rawOpen" class="log-detail-raw">{{ rawEvents }}</pre>
      </details>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import LogLine from './LogLine.vue'
import { piUiText } from '../../utils/piExtensionUi'
import type { PiToolGroup } from '../../utils/compactPiToolUpdates'

const props = defineProps<{ group: PiToolGroup; expanded: boolean }>()
defineEmits<{ toggle: [] }>()
const inputExpanded = ref(false)
const showFullOutput = ref(false)
const rawOpen = ref(false)
const outputEl = ref<HTMLElement | null>(null)
const isBash = computed(() => {
  const detail = props.group.call?.log.detail ?? props.group.output?.log.detail
  const event = detail?.event as Record<string, unknown> | undefined
  return detail?.name === 'bash' || event?.toolName === 'bash'
})
const output = computed(() =>
  piUiText(props.group.output?.log.detail?.output)
    .replace(/\r\n/g, '\n')
    .split('\n')
    .map((line) => line.split('\r').at(-1) ?? '')
    .join('\n'),
)
const tail = computed(() => output.value.split('\n').slice(-40).join('\n').slice(-8000))
const isTruncated = computed(() => tail.value.length < output.value.length)
const visibleOutput = computed(() => (showFullOutput.value ? output.value : tail.value))
watch(
  [output, () => props.expanded, showFullOutput],
  async ([, , full], previous) => {
    const el = outputEl.value
    const follow =
      !full && (!el || previous?.[2] || el.scrollHeight - el.scrollTop - el.clientHeight <= 48)
    await nextTick()
    if (follow && outputEl.value) outputEl.value.scrollTop = outputEl.value.scrollHeight
  },
  { immediate: true },
)
const rawEvents = computed(() =>
  JSON.stringify(
    props.group.entries.map((entry) => entry.log),
    null,
    2,
  ),
)
const duration = computed(() => {
  if (props.group.priority < 2 || !props.group.call || !props.group.output) return undefined
  const start = Date.parse(props.group.call.log.timestamp)
  const end = Date.parse(props.group.output.log.timestamp)
  return Number.isFinite(end - start) && end >= start
    ? ((end - start) / 1000).toFixed(1)
    : undefined
})
</script>

<style scoped>
.pi-tool-card {
  min-width: 0;
}
.event-summary {
  display: flex;
  align-items: baseline;
  gap: 8px;
  width: 100%;
  border: 0;
  border-radius: 2px;
  padding: 3px 0;
  background: none;
  color: var(--color-text-dim);
  text-align: left;
  overflow-wrap: anywhere;
  font: var(--text-small) / var(--leading-body) var(--font-ui);
  cursor: pointer;
}
.event-summary:hover {
  background: rgba(255, 255, 255, 0.04);
}
.pi-tool-card--failed .event-summary {
  color: var(--color-red);
}
.pi-tool-duration {
  flex-shrink: 0;
  color: var(--color-text-dim);
}
.turn-body {
  min-width: 0;
  margin-left: 10px;
  padding: 4px 8px;
  border-left: 2px solid var(--color-brass-dark);
}
.pi-tool-output-label,
.pi-tool-empty,
.pi-tool-raw,
.pi-tool-show-output {
  color: var(--color-text-dim);
  font: var(--text-small) / var(--leading-body) var(--font-ui);
}
.pi-tool-output-label {
  margin-top: 6px;
}
.pi-tool-output,
.log-detail-raw {
  max-height: 28rem;
  overflow: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  color: var(--color-text);
  font: var(--text-small) / var(--leading-body) var(--font-mono);
}
.pi-tool-show-output {
  border: 1px solid var(--color-brass-dark);
  background: transparent;
  cursor: pointer;
}
.pi-tool-raw summary {
  cursor: pointer;
}
</style>
