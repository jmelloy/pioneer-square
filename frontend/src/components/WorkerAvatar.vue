<template>
  <MessageAvatar :src="workerAvatarSrc(avatarId)" :name="name" class="worker-avatar" />
</template>

<script setup lang="ts">
import MessageAvatar from './MessageAvatar.vue'
import { workerAvatarSrc } from '../utils/workerAvatars'

defineProps<{ avatarId?: string | null; name?: string | null }>()
</script>

<style scoped>
.worker-avatar {
  width: 24px;
  height: 24px;
  border-radius: 3px;
  object-fit: cover;
}
</style>
