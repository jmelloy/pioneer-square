import { createApp } from 'vue'
import { createPinia } from 'pinia'
import router from './router'
import App from './App.vue'
import { initSentry } from './utils/sentry'
import './style.css'
import './markdown.css'
import './settings.css'

const app = createApp(App)
initSentry(app, router)
app.use(createPinia())
app.use(router)
app.mount('#app')
