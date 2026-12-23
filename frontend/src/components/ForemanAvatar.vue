<template>
  <MessageAvatar class="foreman-avatar" :src="portrait" name="Foreman" />
</template>

<script setup lang="ts">
import portrait from '../assets/foreman.jpg'
import MessageAvatar from './MessageAvatar.vue'
</script>

<style scoped>
.foreman-avatar {
  width: 22px;
  height: 22px;
  vertical-align: middle;
}
</style>
