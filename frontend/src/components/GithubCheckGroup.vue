<template>
  <details class="github-check-group">
    <summary>
      {{ checks.length }} CI update{{ checks.length === 1 ? '' : 's' }} · {{ outcomes }}
    </summary>
    <details v-for="(check, index) in checks" :key="index" class="github-check-result">
      <summary>
        <MessageAvatar :src="check.authorAvatar" :name="check.authorName" />
        <span
          >{{ check.authorName || 'GitHub' }} ·
          {{ check.detail?.githubCheckName || 'Check suite' }}:
          {{ check.detail?.githubConclusion || 'completed' }}</span
        >
      </summary>
      <div class="markdown-prose" v-artifacts v-html="renderMarkdown(check.content)"></div>
    </details>
  </details>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { ChatMessage } from '../types'
import { renderMarkdown } from '../utils/markdown'
import { vArtifacts } from '../utils/artifacts'
import MessageAvatar from './MessageAvatar.vue'

const props = defineProps<{ checks: ChatMessage[] }>()
const outcomes = computed(() => {
  const counts = new Map<string, number>()
  for (const check of props.checks) {
    const outcome = String(check.detail?.githubConclusion || 'completed').replaceAll('_', ' ')
    counts.set(outcome, (counts.get(outcome) || 0) + 1)
  }
  return [...counts].map(([outcome, count]) => `${count} ${outcome}`).join(' · ')
})
</script>

<style scoped>
summary {
  cursor: pointer;
}
.github-check-result {
  margin: 8px 0 0 12px;
}
</style>
