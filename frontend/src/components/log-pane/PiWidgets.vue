<template>
  <section v-if="widgets.size" class="pi-widgets" aria-label="Pi extension widgets">
    <details v-for="[key, widget] in widgets" :key="key" :open="Boolean(widget.snapshot)">
      <summary>
        {{ piUiText(key) }}
        <template v-if="widget.snapshot">
          — Subagents · {{ widget.snapshot.runs.length }} runs
          <span v-if="hasAttention(widget.snapshot)" class="needs-attention">
            · Needs attention</span
          >
          <span v-if="isIncomplete(widget.snapshot)" class="omission-warning">
            · Incomplete snapshot</span
          >
        </template>
      </summary>
      <template v-if="widget.snapshot">
        <p v-if="isIncomplete(widget.snapshot)" class="omission-warning">
          Snapshot incomplete: {{ widget.snapshot.omitted.runs }} runs and
          {{ widget.snapshot.omitted.children }} children omitted<span
            v-if="widget.snapshot.omitted.byteLimitExceeded"
            >; byte limit exceeded</span
          >.
        </p>
        <article
          v-for="(run, runIndex) in widget.snapshot.runs"
          :key="runIndex"
          class="subagent-run"
        >
          <ul>
            <li
              v-for="(row, rowIndex) in nodeRows(run)"
              :key="rowIndex"
              :style="{ marginInlineStart: `${row.depth}rem` }"
            >
              <strong>{{ row.node.label }}</strong> · {{ row.node.state }}
              <span v-if="row.node.agent && row.node.agent !== row.node.label">
                · {{ row.node.agent }}</span
              >
              <span v-if="row.node.activity?.state === 'needs_attention'" class="needs-attention">
                · Needs attention</span
              >
              <span v-else-if="row.node.activity?.state"> · {{ row.node.activity.state }}</span>
              <span v-if="row.node.activity?.currentTool">
                · Tool: {{ row.node.activity.currentTool }}</span
              >
              <span v-if="row.node.children.length">
                · {{ row.node.children.filter((child) => child.state === 'complete').length }}/{{
                  row.node.children.length
                }}
                children complete</span
              >
              <p v-if="row.node.progressText">{{ row.node.progressText }}</p>
            </li>
          </ul>
        </article>
      </template>
      <pre v-else>{{ widget.lines.join('\n') }}</pre>
      <p v-if="!widget.snapshot && widget.truncated" class="omission-warning">
        Widget text truncated
      </p>
      <details class="widget-raw" :open="expandedRaw.has(key)" @toggle="toggleRaw(key, $event)">
        <summary>Latest widget event</summary>
        <pre v-if="expandedRaw.has(key)">{{ JSON.stringify(widget.event, null, 2) }}</pre>
      </details>
    </details>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { LogEntry } from '../../types'
import { piUiText } from '../../utils/piExtensionUi'
import {
  collectPiWidgets,
  type PiSubagentNode,
  type PiSubagentSnapshot,
} from '../../utils/piWidgets'

const props = defineProps<{ logs: LogEntry[] }>()
const widgets = computed(() => collectPiWidgets(props.logs))
const expandedRaw = ref(new Set<string>())

function toggleRaw(key: string, event: Event) {
  if ((event.target as HTMLDetailsElement).open) expandedRaw.value.add(key)
  else expandedRaw.value.delete(key)
}

function nodeRows(node: PiSubagentNode, depth = 0): { node: PiSubagentNode; depth: number }[] {
  return [{ node, depth }, ...node.children.flatMap((child) => nodeRows(child, depth + 1))]
}

function hasAttention(snapshot: PiSubagentSnapshot): boolean {
  return snapshot.runs.some((run) =>
    nodeRows(run).some(({ node }) => node.activity?.state === 'needs_attention'),
  )
}

function isIncomplete(snapshot: PiSubagentSnapshot): boolean {
  return Boolean(
    snapshot.omitted.runs || snapshot.omitted.children || snapshot.omitted.byteLimitExceeded,
  )
}
</script>

<style scoped>
.pi-widgets {
  padding-block: 8px;
  border-bottom: 1px solid var(--color-brass-dark);
  color: var(--color-text);
  font: var(--text-small) / var(--leading-body) var(--font-ui);
}

summary {
  cursor: pointer;
  overflow-wrap: anywhere;
}

.subagent-run ul {
  padding: 0;
  list-style: none;
}

.subagent-run li {
  margin-block: 6px;
  overflow-wrap: anywhere;
}

p {
  margin-block: 4px;
}

.needs-attention,
.omission-warning {
  color: var(--color-amber);
  font-weight: bold;
}

pre {
  font-family: var(--font-mono);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
</style>
