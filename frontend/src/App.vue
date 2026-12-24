<template>
  <router-view />
  <ImageLightbox />
  <GitHubAuthorizationBanner />
</template>

<script setup lang="ts">
import ImageLightbox from './components/ImageLightbox.vue'
import GitHubAuthorizationBanner from './components/GitHubAuthorizationBanner.vue'
</script>
