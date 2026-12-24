<template>
  <MessageAvatar class="foreman-avatar" :src="src || '/assets/foreman.jpg'" name="Foreman" />
</template>

<script setup lang="ts">
import MessageAvatar from './MessageAvatar.vue'

defineProps<{ src?: string | null }>()
</script>

<style scoped>
.foreman-avatar {
  width: 22px;
  height: 22px;
  vertical-align: middle;
}
</style>
