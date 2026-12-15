<template>
  <aside v-if="auth.githubAuthorization" class="github-authorization-banner" role="alert">
    <span>{{ auth.githubAuthorization.message }}</span>
    <a
      v-if="auth.githubAuthorization.authorizationUrl"
      :href="auth.githubAuthorization.authorizationUrl"
      target="_blank"
      rel="noopener noreferrer"
      >Authorize organization access</a
    >
    <button v-else type="button" @click="reconnect">Reconnect GitHub</button>
    <button type="button" @click="auth.githubAuthorization = null">Dismiss</button>
    <span v-if="error">{{ error }}</span>
  </aside>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import { useAuthStore } from '../stores/auth'

const auth = useAuthStore()
const error = ref('')

async function reconnect() {
  error.value = ''
  try {
    await auth.loginWithGitHub(window.location.origin)
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : 'Could not reconnect GitHub.'
  }
}
</script>

<style scoped>
.github-authorization-banner {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  z-index: 1000;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: center;
  gap: 0.75rem;
  padding: 0.75rem;
  background: var(--bg-panel, #292524);
  color: var(--text-primary, #fafaf9);
  border-bottom: 2px solid var(--accent, #d97706);
}

.github-authorization-banner a {
  color: inherit;
  text-decoration: underline;
}
</style>
