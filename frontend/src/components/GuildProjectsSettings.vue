<template>
  <div class="projects-settings">
    <h3 class="ps-heading">Repositories</h3>
    <p class="repo-editor-hint">
      One shared repository list for this guild, inherited by the Projects screen. The primary repo
      is always included; worker access grants remain separate.
    </p>
    <template v-if="guildStore.currentGuild">
      <p v-if="primaryRepo" class="primary-override">
        The guild's primary repo <strong>{{ primaryRepo }}</strong> is always listed and is the
        default project.
      </p>
      <fieldset class="repo-controls" aria-label="Repository selection" :disabled="reposSaving">
        <h4 class="ps-sub">Selected for this guild ({{ draft.length }})</h4>
        <ul class="repo-editor-list" aria-label="Selected repositories">
          <li v-for="repo in draft" :key="repo">
            <span :title="repo"
              >{{ repo }} <small>{{ repositoryAccess(repo) }}</small></span
            >
            <button class="pixel-btn" :aria-label="`Remove ${repo}`" @click="removeRepo(repo)">
              ✕
            </button>
          </li>
          <li v-if="!draft.length" class="workspace-empty">
            Nothing selected yet — search below to add repositories.
          </li>
        </ul>
        <input
          v-model="repoQuery"
          class="settings-input"
          type="search"
          placeholder="Search your GitHub repositories…"
          aria-label="Search GitHub repositories"
          @keydown.enter.prevent="matchingRepos[0] && addRepo(matchingRepos[0])"
        />
        <p v-if="reposLoading" class="workspace-empty" role="status">Loading repositories…</p>
        <div v-else-if="repoError" class="workspace-empty" role="alert">
          {{ repoError }}
          <button class="pixel-btn" @click="loadRepos">Retry</button>
        </div>
        <section v-else aria-label="Available repositories">
          <h4 class="ps-sub">Available to add ({{ matchingRepos.length }})</h4>
          <p class="repo-editor-hint">
            GitHub grants access to {{ ghStore.repos.length }} non-archived repositories. Only the
            selected guild list above (plus the primary repo) is shown in Projects.
          </p>
          <details
            v-for="installation in repositoryTree"
            :key="installation.id"
            class="repo-branch"
            :open="!!repoQuery"
          >
            <summary>{{ installation.label }} ({{ installation.count }})</summary>
            <details
              v-for="group in installation.owners"
              :key="group.owner"
              class="repo-branch"
              :open="!!repoQuery"
            >
              <summary>{{ group.owner }} ({{ group.repos.length }})</summary>
              <ul class="repo-editor-list">
                <li v-for="repo in group.repos" :key="repo.full_name">
                  <span :title="repo.full_name">{{ repo.full_name.split('/')[1] }}</span>
                  <button
                    class="pixel-btn"
                    :aria-label="`Add ${repo.full_name}`"
                    @click="addRepo(repo.full_name)"
                  >
                    +
                  </button>
                </li>
              </ul>
            </details>
          </details>
          <p v-if="!matchingRepos.length" class="workspace-empty">No matching repositories.</p>
        </section>
        <p v-if="repoSaveError" class="workspace-empty" role="alert">{{ repoSaveError }}</p>
        <p v-if="reposSaved && !repoDirty" class="repo-editor-hint" role="status">
          Repositories saved.
        </p>
        <div class="ps-footer">
          <button class="pixel-btn" :disabled="!repoDirty" @click="cancelRepos">Cancel</button>
          <button class="pixel-btn" :disabled="!repoDirty" @click="saveRepos">
            {{ reposSaving ? 'Saving…' : 'Save repositories' }}
          </button>
        </div>
      </fieldset>

      <h3 class="ps-heading">GitHub Projects</h3>
      <p class="repo-editor-hint">
        Link GitHub Projects (user, organization, and repository projects, including Projects v2) to
        show them in the Projects screen alongside repositories.
      </p>
      <h4 class="ps-sub">Linked ({{ projectDraft.length }})</h4>
      <ul class="repo-editor-list" aria-label="Linked projects">
        <li v-for="project in projectDraft" :key="project.id">
          <span :title="project.url">{{ project.owner }} / {{ project.name }}</span>
          <button
            class="pixel-btn"
            :aria-label="`Unlink ${project.name}`"
            @click="unlinkProject(project.id)"
          >
            ✕
          </button>
        </li>
        <li v-if="!projectDraft.length" class="workspace-empty">No projects linked.</li>
      </ul>
      <p v-if="projectsLoading" class="workspace-empty" role="status">Loading projects…</p>
      <div v-else-if="!projectsLoaded" class="ps-footer">
        <button class="pixel-btn" @click="loadProjects">Find GitHub projects</button>
      </div>
      <ul v-else class="repo-editor-list" aria-label="Available projects">
        <li v-for="project in projectMatches" :key="project.id">
          <span :title="project.url"
            >{{ project.owner }} / {{ project.name }} ({{ project.kind }})</span
          >
          <button
            class="pixel-btn"
            :aria-label="`Link ${project.name}`"
            @click="projectDraft.push(project)"
          >
            +
          </button>
        </li>
        <li v-if="!projectMatches.length" class="workspace-empty">No more projects found.</li>
      </ul>
      <p v-if="projectLoadError" class="workspace-empty" role="alert">{{ projectLoadError }}</p>
      <p v-if="projectSaveError" class="workspace-empty" role="alert">{{ projectSaveError }}</p>
      <div class="ps-footer">
        <button class="pixel-btn" :disabled="!projectsDirty" @click="saveProjects">
          Save projects
        </button>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useGitHubStore } from '../stores/github'
import { useGuildStore } from '../stores/guild'
import type { GitHubProject } from '../types'
import { groupAndSortRepos } from '../utils/repoGroups'

const ghStore = useGitHubStore()
const guildStore = useGuildStore()
const primaryRepo = computed(() => guildStore.currentGuild?.primary_repo ?? '')

const draft = ref<string[]>([...ghStore.selectedRepos])
const repoQuery = ref('')
const reposLoading = ref(false)
const repoError = ref('')
const repoSaveError = ref('')
const reposSaving = ref(false)
const reposSaved = ref(false)
const repoDirty = computed(
  () => JSON.stringify(draft.value) !== JSON.stringify(ghStore.selectedRepos),
)
const matchingRepos = computed(() =>
  ghStore.repos
    .map((repo) => repo.full_name)
    .filter(
      (name) =>
        !draft.value.includes(name) && name.toLowerCase().includes(repoQuery.value.toLowerCase()),
    ),
)
const repositoryTree = computed(() => {
  const matches = new Set(matchingRepos.value)
  const available = ghStore.repos.filter((repo) => matches.has(repo.full_name))
  const ids = [...new Set(available.map((repo) => repo.installation_id ?? ''))]
  return ids.map((id) => {
    const repos = available.filter((repo) => (repo.installation_id ?? '') === id)
    return {
      id,
      label: id ? `App installation ${id}` : 'Your GitHub OAuth access',
      count: repos.length,
      owners: groupAndSortRepos(repos),
    }
  })
})

async function loadRepos() {
  const guildId = guildStore.currentGuild?.id
  reposLoading.value = true
  repoError.value = ''
  await ghStore.fetchRepos()
  if (guildStore.currentGuild?.id === guildId) repoError.value = ghStore.repositoryError
  reposLoading.value = false
}

function repositoryAccess(name: string) {
  const repo = ghStore.repos.find((r) => r.full_name === name)
  if (!repo) return '(not in available catalog)'
  return repo.installation_id ? `(App installation ${repo.installation_id})` : '(OAuth access)'
}

function addRepo(repo: string) {
  draft.value.push(repo)
  repoQuery.value = ''
}

function removeRepo(repo: string) {
  draft.value = draft.value.filter((name) => name !== repo)
}

function cancelRepos() {
  draft.value = [...ghStore.selectedRepos]
  repoQuery.value = ''
  repoSaveError.value = ''
  reposSaved.value = false
}

async function saveRepos() {
  if (reposSaving.value) return
  const guildId = guildStore.currentGuild?.id
  repoSaveError.value = ''
  reposSaved.value = false
  reposSaving.value = true
  try {
    await ghStore.setSelectedRepos([...draft.value])
    if (guildStore.currentGuild?.id === guildId) reposSaved.value = true
  } catch (e: unknown) {
    if (guildStore.currentGuild?.id === guildId)
      repoSaveError.value = e instanceof Error ? e.message : String(e)
  } finally {
    reposSaving.value = false
  }
}

const projectDraft = ref<GitHubProject[]>([...ghStore.linkedProjects])
const available = ref<GitHubProject[]>([])
const projectsLoading = ref(false)
const projectsLoaded = ref(false)
const projectLoadError = ref('')
const projectSaveError = ref('')
const projectsDirty = computed(
  () =>
    JSON.stringify(projectDraft.value.map((p) => p.id)) !==
    JSON.stringify(ghStore.linkedProjects.map((p) => p.id)),
)
const projectMatches = computed(() =>
  available.value.filter((p) => !projectDraft.value.some((d) => d.id === p.id)),
)

async function loadProjects() {
  const guildId = guildStore.currentGuild?.id
  projectsLoading.value = true
  projectLoadError.value = ''
  try {
    const projects = await ghStore.fetchAvailableProjects()
    if (guildStore.currentGuild?.id === guildId) {
      available.value = projects
      projectsLoaded.value = true
    }
  } catch (e: unknown) {
    if (guildStore.currentGuild?.id === guildId)
      projectLoadError.value = e instanceof Error ? e.message : String(e)
  } finally {
    projectsLoading.value = false
  }
}

function unlinkProject(id: string) {
  projectDraft.value = projectDraft.value.filter((p) => p.id !== id)
}

async function saveProjects() {
  projectSaveError.value = ''
  try {
    await ghStore.setLinkedProjects(projectDraft.value)
  } catch (e: unknown) {
    projectSaveError.value = e instanceof Error ? e.message : String(e)
  }
}

// Keep drafts in sync if the guild changes underneath the panel.
watch(
  () => guildStore.currentGuild?.id,
  () => {
    cancelRepos()
    projectDraft.value = [...ghStore.linkedProjects]
    available.value = []
    projectsLoaded.value = false
    projectLoadError.value = ''
    loadRepos()
  },
)

onMounted(() => {
  if (!ghStore.repos.length) loadRepos()
})
</script>

<style scoped>
.projects-settings {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.repo-controls {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
  margin: 0;
  padding: 0;
  border: 0;
}
.repo-branch {
  margin: 8px 0 0 12px;
}
.repo-branch summary {
  cursor: pointer;
  color: var(--color-text-dim);
}
.ps-heading,
.ps-sub {
  margin: 0;
  color: var(--color-brass-light);
}
.ps-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
</style>
