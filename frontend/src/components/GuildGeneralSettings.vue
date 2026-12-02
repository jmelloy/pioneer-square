<template>
  <div class="settings-field">
    <label class="settings-label">Name</label>
    <div class="settings-row">
      <input v-model="renameValue" class="settings-input" @keydown.enter="commitRename" />
      <button
        class="pixel-btn settings-save-btn"
        :disabled="renameValue.trim() === (currentGuild?.name || '') || !renameValue.trim()"
        @click="commitRename"
      >
        Save
      </button>
    </div>
    <span v-if="renameStatus" class="save-status" :class="'save-status-' + renameStatus">
      {{ renameStatus === 'saved' ? 'Saved' : 'Error' }}
    </span>
  </div>

  <div class="settings-field">
    <label class="settings-label">Primary Repo</label>
    <p class="settings-hint">
      The Foreman's default repo and the default project. Choose any accessible repository; the
      primary repo is automatically included alongside the shared guild list in Projects.
    </p>
    <div class="settings-row">
      <select
        v-model="primaryRepoValue"
        class="settings-input"
        :disabled="reposLoading"
        @change="savePrimaryRepo"
      >
        <option value="">— select primary repo —</option>
        <option v-for="repo in primaryRepoOptions" :key="repo" :value="repo">
          {{ repo }}
        </option>
      </select>
      <span v-if="repoStatus" class="save-status" :class="'save-status-' + repoStatus">
        {{ repoStatus === 'saved' ? 'Saved' : 'Error' }}
      </span>
    </div>
  </div>

  <p v-if="reposLoading" class="settings-hint" role="status">Loading repositories…</p>
  <p v-if="ghStore.repositoryError" class="settings-hint" role="alert">
    {{ ghStore.repositoryError }}
    <button class="pixel-btn" @click="loadRepos">Retry</button>
  </p>

  <div class="settings-field">
    <label class="settings-label">GitHub App Installation IDs</label>
    <p class="settings-hint">
      <a
        href="https://github.com/apps/pioneer-square/installations/new"
        target="_blank"
        rel="noopener noreferrer"
        >Install Pioneer Square</a
      >, then copy IDs from github.com/settings/installations/&lt;id&gt;, separated by commas. The
      repository picker in Repositories &amp; Projects shows which installation grants access to
      each repository. The first ID is the default for requests without a repository. If App signing
      is unavailable, agents log a warning and publish unsigned commits.
    </p>
    <div class="settings-row">
      <input
        v-model="githubAppInstallationId"
        type="text"
        placeholder="Installation IDs, separated by commas"
        class="settings-input"
        @keydown.enter="saveGithubAppInstallation"
      />
      <button
        class="pixel-btn settings-save-btn"
        :disabled="appInstallSaving || githubAppInstallationId.trim() === savedInstallId"
        @click="saveGithubAppInstallation"
      >
        {{ appInstallSaving ? 'Saving…' : 'Save' }}
      </button>
      <span v-if="appInstallStatus" class="save-status" :class="'save-status-' + appInstallStatus">
        {{ appInstallStatus === 'saved' ? 'Saved' : 'Error' }}
      </span>
    </div>
  </div>

  <div class="settings-field settings-meta">
    <span class="settings-meta-label">Guild ID</span>
    <code class="settings-meta-value">{{ currentGuild?.id }}</code>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import { useGuildStore } from '../stores/guild'
import { useGitHubStore } from '../stores/github'
import { useAuthStore } from '../stores/auth'

const API_BASE = (import.meta.env.VITE_API_BASE as string) ?? ''

const guildStore = useGuildStore()
const ghStore = useGitHubStore()
const authStore = useAuthStore()

const currentGuild = computed(() => guildStore.currentGuild)

const renameValue = ref('')
const primaryRepoValue = ref('')
const primaryRepoOptions = computed(() => [
  ...new Set([...ghStore.guildRepos, ...ghStore.repos.map((repo) => repo.full_name)]),
])
const reposLoading = ref(false)

async function loadRepos() {
  reposLoading.value = true
  try {
    await ghStore.fetchRepos()
  } finally {
    reposLoading.value = false
  }
}
const renameStatus = ref<'' | 'saved' | 'error'>('')
const repoStatus = ref<'' | 'saved' | 'error'>('')
let renameStatusTimer: ReturnType<typeof setTimeout> | null = null
let repoStatusTimer: ReturnType<typeof setTimeout> | null = null

const githubAppInstallationId = ref('')
const savedInstallId = ref('') // baseline for the "unchanged" disabled check
const appInstallStatus = ref<'' | 'saved' | 'error'>('')
const appInstallSaving = ref(false)
let appInstallStatusTimer: ReturnType<typeof setTimeout> | null = null

async function commitRename() {
  if (!currentGuild.value) return
  const trimmed = renameValue.value.trim()
  if (!trimmed || trimmed === currentGuild.value.name) return
  try {
    await guildStore.renameGuild(currentGuild.value.id, trimmed)
    renameStatus.value = 'saved'
  } catch (e) {
    console.error('Failed to rename guild', e)
    renameStatus.value = 'error'
  } finally {
    if (renameStatusTimer) clearTimeout(renameStatusTimer)
    renameStatusTimer = setTimeout(() => {
      renameStatus.value = ''
    }, 2000)
  }
}

async function savePrimaryRepo() {
  if (!currentGuild.value) return
  try {
    await guildStore.updateGuild(currentGuild.value.id, {
      primary_repo: primaryRepoValue.value || null,
    })
    repoStatus.value = 'saved'
  } catch (e) {
    console.error('Failed to save primary repo', e)
    repoStatus.value = 'error'
  } finally {
    if (repoStatusTimer) clearTimeout(repoStatusTimer)
    repoStatusTimer = setTimeout(() => {
      repoStatus.value = ''
    }, 2000)
  }
}

async function saveGithubAppInstallation() {
  if (!currentGuild.value) return
  appInstallSaving.value = true
  appInstallStatus.value = ''
  try {
    const res = await fetch(
      `${API_BASE}/guilds/${encodeURIComponent(currentGuild.value.id)}/github-app-installations`,
      {
        method: 'PUT',
        headers: { ...authStore.authHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({
          installation_ids: githubAppInstallationId.value
            .split(',')
            .map((id) => id.trim())
            .filter(Boolean),
        }),
      },
    )
    if (res.ok) {
      const saved = await res.json()
      currentGuild.value.github_app_installation_id = saved.github_app_installation_id
      currentGuild.value.github_app_installation_ids = saved.github_app_installation_ids
      githubAppInstallationId.value = saved.github_app_installation_ids.join(', ')
      savedInstallId.value = githubAppInstallationId.value
      appInstallStatus.value = 'saved'
      await loadRepos()
    } else {
      appInstallStatus.value = 'error'
    }
  } catch {
    appInstallStatus.value = 'error'
  } finally {
    appInstallSaving.value = false
    if (appInstallStatusTimer) clearTimeout(appInstallStatusTimer)
    appInstallStatusTimer = setTimeout(() => {
      appInstallStatus.value = ''
    }, 2000)
  }
}

onMounted(() => {
  renameValue.value = currentGuild.value?.name ?? ''
  primaryRepoValue.value = currentGuild.value?.primary_repo ?? ''
  githubAppInstallationId.value = (
    currentGuild.value?.github_app_installation_ids ??
    (currentGuild.value?.github_app_installation_id
      ? [currentGuild.value.github_app_installation_id]
      : [])
  ).join(', ')
  savedInstallId.value = githubAppInstallationId.value
  if (!ghStore.repos.length) loadRepos()
})

onBeforeUnmount(() => {
  if (renameStatusTimer) clearTimeout(renameStatusTimer)
  if (repoStatusTimer) clearTimeout(repoStatusTimer)
  if (appInstallStatusTimer) clearTimeout(appInstallStatusTimer)
})
</script>

<style scoped>
.settings-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.settings-label {
  font: 600 var(--text-small) / var(--leading-heading) var(--font-ui);
  color: var(--color-text-dim);
  text-transform: uppercase;
}

.settings-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.settings-hint {
  font-size: var(--text-small);
  color: var(--color-text-dim);
  font-style: italic;
  margin: 0 0 3px;
  line-height: var(--leading-body);
  overflow-wrap: anywhere;
}

.settings-meta {
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  border-top: 1px solid var(--color-brass-dark);
  padding-top: 12px;
  margin-top: 4px;
}

.settings-meta-label {
  font: 600 var(--text-caption) / 1.4 var(--font-ui);
  color: var(--color-text-dim);
  text-transform: uppercase;
}

.settings-meta-value {
  font-family: var(--font-mono, monospace);
  font-size: var(--text-small);
  color: var(--color-brass);
  background: var(--color-bg);
  border: 1px solid var(--color-brass-dark);
  padding: 2px 6px;
  border-radius: 2px;
}
</style>
