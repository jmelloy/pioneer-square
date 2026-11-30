<template>
  <form class="pi-dialog" @submit.prevent="submitValue">
    <fieldset :disabled="sending || sent || expired">
      <legend>{{ piUiText(request.title) || `Pi: ${request.method}` }}</legend>
      <p v-if="request.message">{{ piUiText(request.message) }}</p>
      <template v-if="request.method === 'select'">
        <button
          v-for="(option, index) in request.options"
          :key="index"
          type="button"
          @click="send({ id: request.id, value: option })"
        >
          {{ piUiText(option) }}
        </button>
      </template>
      <template v-else-if="request.method === 'confirm'">
        <button type="button" @click="send({ id: request.id, confirmed: true })">Yes</button>
        <button type="button" @click="send({ id: request.id, confirmed: false })">No</button>
      </template>
      <template v-else>
        <label :for="inputId">{{ piUiText(request.title) || 'Response' }}</label>
        <textarea v-if="request.method === 'editor'" :id="inputId" v-model="value" rows="5" />
        <input v-else :id="inputId" v-model="value" :placeholder="piUiText(request.placeholder)" />
        <button type="submit">Submit</button>
      </template>
      <button type="button" @click="send({ id: request.id, cancelled: true })">Cancel</button>
    </fieldset>
    <p v-if="expired" role="status">Dialog expired</p>
    <p v-else-if="sent" role="status">Response queued; waiting for worker</p>
    <p v-if="error" role="alert">{{ error }}</p>
  </form>
</template>

<script setup lang="ts">
import { onMounted, onUnmounted, ref, useId } from 'vue'
import { piUiText, type PiDialogRequest, type PiUiReply } from '../../utils/piExtensionUi'

const props = defineProps<{
  request: PiDialogRequest
  timestamp: string
  respond: (reply: PiUiReply) => Promise<void>
}>()
const inputId = useId()
const value = ref(typeof props.request.prefill === 'string' ? props.request.prefill : '')
const sending = ref(false)
const sent = ref(false)
const expired = ref(false)
const error = ref('')
let timer: ReturnType<typeof setTimeout> | undefined

onMounted(() => {
  if (props.request.timeout === undefined) return
  const remaining = Date.parse(props.timestamp) + props.request.timeout - Date.now()
  if (!Number.isFinite(remaining) || remaining <= 0) expired.value = true
  else
    timer = setTimeout(() => {
      expired.value = true
    }, remaining)
})
onUnmounted(() => clearTimeout(timer))

async function send(reply: PiUiReply) {
  if (sending.value || sent.value || expired.value) return
  sending.value = true
  error.value = ''
  try {
    await props.respond(reply)
    sent.value = true
  } catch (e) {
    error.value = e instanceof Error ? e.message : 'Could not send response'
  } finally {
    sending.value = false
  }
}

function submitValue() {
  if (props.request.method === 'input' || props.request.method === 'editor')
    return send({ id: props.request.id, value: value.value })
}
</script>

<style scoped>
.pi-dialog {
  padding: 8px 16px;
  color: var(--color-text);
  font: var(--text-small) / var(--leading-body) var(--font-ui);
}
fieldset {
  border: 1px solid var(--color-amber);
  min-width: 0;
}
legend,
label {
  color: var(--color-amber);
  overflow-wrap: anywhere;
}
label,
input,
textarea {
  display: block;
  width: 100%;
  box-sizing: border-box;
}
input,
textarea {
  background: var(--color-bg-secondary);
  color: var(--color-text);
  border: 1px solid var(--color-brass-dark);
  padding: 6px;
  font: inherit;
}
button {
  cursor: pointer;
  margin: 6px 6px 0 0;
  padding: 4px 8px;
  font: inherit;
  background: var(--color-bg-secondary);
  color: var(--color-amber);
  border: 1px solid var(--color-brass-dark);
  overflow-wrap: anywhere;
}
button:disabled {
  cursor: default;
  opacity: 0.5;
}
</style>
