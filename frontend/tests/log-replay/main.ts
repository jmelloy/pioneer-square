import { createApp, defineComponent, h, ref } from 'vue'
import { createPinia } from 'pinia'
import LogList from '../../src/components/log-pane/LogList.vue'
import type { LogEntry } from '../../src/types'
import '../../src/style.css'
import '../../src/markdown.css'

declare global {
  interface Window {
    logReplay: { load: (id: string) => Promise<void> }
  }
}

const manifest: { id: string; tool: string; rows: number }[] = await fetch(
  '/fixtures/manifest.json',
).then((response) => response.json())
const selected = ref('')
const logs = ref<LogEntry[]>([])

async function load(id: string) {
  const fixture = await fetch(`/fixtures/${encodeURIComponent(id)}.json`).then((response) =>
    response.json(),
  )
  logs.value = fixture.logs.map((row) => ({
    line: row.line,
    timestamp: row.timestamp,
    level: row.level,
    detail: row.data ? JSON.parse(row.data) : null,
  }))
  selected.value = id
}
window.logReplay = { load }
await load(manifest[0]!.id)

createApp(
  defineComponent({
    setup: () => () =>
      h('main', { style: 'padding:16px;max-width:1100px;margin:auto' }, [
        h('h1', { style: 'font-size:20px' }, 'Private task log replay'),
        h('label', [
          'Task ',
          h(
            'select',
            {
              value: selected.value,
              onChange: (event: Event) => load((event.target as HTMLSelectElement).value),
              style: 'margin:12px 0;width:100%;padding:10px',
            },
            manifest.map((task) =>
              h('option', { value: task.id }, `${task.tool} ${task.id} (${task.rows} logs)`),
            ),
          ),
        ]),
        h('section', { style: 'height:800px;display:flex;flex-direction:column;min-width:0' }, [
          h(LogList, { key: selected.value, logs: logs.value }),
        ]),
      ]),
  }),
)
  .use(createPinia())
  .mount('#app')
