import * as Sentry from '@sentry/vue'
import type { App } from 'vue'
import type { Router } from 'vue-router'

function withoutQueryOrFragment(url: string): string {
  return url.split(/[?#]/, 1)[0]
}

export function initSentry(app: App, router: Router): void {
  const dsn = import.meta.env.VITE_SENTRY_DSN
  if (!dsn) return

  Sentry.init({
    app,
    dsn,
    environment: import.meta.env.VITE_SENTRY_ENVIRONMENT || import.meta.env.MODE,
    release: import.meta.env.VITE_SENTRY_RELEASE || undefined,
    attachProps: false,
    dataCollection: {
      userInfo: false,
      cookies: false,
      httpHeaders: false,
      httpBodies: [],
      urlQueryParams: false,
      stackFrameVariables: false,
      genAI: { inputs: false, outputs: false },
    },
    tracesSampleRate: import.meta.env.PROD ? 0.1 : 1,
    // The browser SDK matches pathnames only for same-origin requests.
    tracePropagationTargets: [/^\/(?!\/)/],
    replaysSessionSampleRate: 0.1,
    replaysOnErrorSampleRate: 1,
    integrations(defaults) {
      const integrations = [
        ...defaults.filter((integration) => integration.name !== 'Console'),
        Sentry.browserTracingIntegration({ router }),
      ]
      // Replay's initial DOM metadata URL cannot be scrubbed; skip OAuth landing pages.
      if (!window.location.search && !window.location.hash) {
        integrations.push(
          Sentry.replayIntegration({
            maskAllText: true,
            maskAllInputs: true,
            blockAllMedia: true,
            maskAttributes: ['title', 'placeholder', 'aria-label', 'href', 'src'],
            networkDetailAllowUrls: [],
            networkCaptureBodies: false,
            networkRequestHeaders: [],
            networkResponseHeaders: [],
            // Keep masked DOM replay, not custom breadcrumbs/performance containing raw URLs.
            beforeAddRecordingEvent: (event) => (event.data.tag === 'options' ? event : null),
          }),
        )
      }
      return integrations
    },
    beforeBreadcrumb(breadcrumb) {
      return ['console', 'navigation', 'fetch', 'xhr'].includes(breadcrumb.category ?? '')
        ? null
        : breadcrumb
    },
    beforeSendSpan(span) {
      // Vue's router adds query.* attributes independently of dataCollection.
      for (const key of Object.keys(span.attributes)) {
        if (key.startsWith('query.') || key === 'url.query' || key === 'url.fragment') {
          delete span.attributes[key]
        }
      }
      if (typeof span.attributes['url.full'] === 'string') {
        span.attributes['url.full'] = withoutQueryOrFragment(span.attributes['url.full'])
      }
      return span
    },
  })
  Sentry.addEventProcessor((event) => {
    if (event.request?.url) event.request.url = withoutQueryOrFragment(event.request.url)
    if (event.type === 'replay_event' && 'urls' in event && Array.isArray(event.urls)) {
      event.urls = event.urls.map(withoutQueryOrFragment)
    }
    return event
  })
  Sentry.logger.info('Frontend monitoring initialized')
}
