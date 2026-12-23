import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import * as Sentry from '@sentry/vue'
import { initSentry } from '../sentry'

vi.mock('@sentry/vue', () => ({
  init: vi.fn(),
  addEventProcessor: vi.fn(),
  browserTracingIntegration: vi.fn(() => ({ name: 'BrowserTracing' })),
  replayIntegration: vi.fn(() => ({ name: 'Replay' })),
  logger: { info: vi.fn() },
}))

const app = createApp({})
const router = createRouter({ history: createMemoryHistory(), routes: [] })

function initialize() {
  initSentry(app, router)
  const options = vi.mocked(Sentry.init).mock.calls[0][0]
  const integrations = options.integrations as (defaults: { name: string }[]) => { name: string }[]
  return { options, integrations }
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.stubEnv('VITE_SENTRY_DSN', 'https://public@example.invalid/1')
  vi.stubEnv('VITE_SENTRY_ENVIRONMENT', '')
  vi.stubEnv('VITE_SENTRY_RELEASE', '')
  vi.stubEnv('MODE', 'development')
  vi.stubEnv('PROD', false)
  window.history.replaceState({}, '', '/')
})

afterEach(() => {
  vi.unstubAllEnvs()
  window.history.replaceState({}, '', '/')
})

describe('initSentry', () => {
  it('does nothing without a DSN', () => {
    vi.stubEnv('VITE_SENTRY_DSN', '')
    initSentry(app, router)
    expect(Sentry.init).not.toHaveBeenCalled()
    expect(Sentry.addEventProcessor).not.toHaveBeenCalled()
    expect(Sentry.browserTracingIntegration).not.toHaveBeenCalled()
    expect(Sentry.replayIntegration).not.toHaveBeenCalled()
    expect(Sentry.logger.info).not.toHaveBeenCalled()
  })

  it('defaults to Vite mode, optional release, and full development tracing', () => {
    const { options, integrations } = initialize()
    expect(options).toMatchObject({
      app,
      dsn: 'https://public@example.invalid/1',
      environment: 'development',
      tracesSampleRate: 1,
    })
    expect(options.release).toBeUndefined()
    expect(
      integrations([{ name: 'Vue' }, { name: 'Console' }, { name: 'GlobalHandlers' }]),
    ).toEqual([
      { name: 'Vue' },
      { name: 'GlobalHandlers' },
      { name: 'BrowserTracing' },
      { name: 'Replay' },
    ])
    expect(Sentry.browserTracingIntegration).toHaveBeenCalledWith({ router })
    expect(Sentry.logger.info).toHaveBeenCalledExactlyOnceWith('Frontend monitoring initialized')
  })

  it('uses configured environment/release and samples production traces at 10%', () => {
    vi.stubEnv('PROD', true)
    vi.stubEnv('VITE_SENTRY_ENVIRONMENT', 'staging')
    vi.stubEnv('VITE_SENTRY_RELEASE', 'git-sha')
    expect(initialize().options).toMatchObject({
      environment: 'staging',
      release: 'git-sha',
      tracesSampleRate: 0.1,
    })
  })

  it('disables sensitive collection without capturing Pinia state or Vue props', () => {
    const { options } = initialize()
    expect(options.attachProps).toBe(false)
    expect(options.dataCollection).toEqual({
      userInfo: false,
      cookies: false,
      httpHeaders: false,
      httpBodies: [],
      urlQueryParams: false,
      stackFrameVariables: false,
      genAI: { inputs: false, outputs: false },
    })
    for (const category of ['console', 'navigation', 'fetch', 'xhr']) {
      expect(options.beforeBreadcrumb({ category, message: 'login_token=secret' }, {})).toBeNull()
    }
    expect(options.beforeBreadcrumb({ category: 'sentry.event' }, {})).toEqual({
      category: 'sentry.event',
    })
  })

  it('keeps fully masked Replay without network details or raw custom events', () => {
    const { options, integrations } = initialize()
    integrations([])
    expect(options.replaysSessionSampleRate).toBe(0.1)
    expect(options.replaysOnErrorSampleRate).toBe(1)
    const replay = vi.mocked(Sentry.replayIntegration).mock.calls[0][0]
    expect(replay).toMatchObject({
      maskAllText: true,
      maskAllInputs: true,
      blockAllMedia: true,
      maskAttributes: ['title', 'placeholder', 'aria-label', 'href', 'src'],
      networkDetailAllowUrls: [],
      networkCaptureBodies: false,
      networkRequestHeaders: [],
      networkResponseHeaders: [],
    })
    for (const tag of ['breadcrumb', 'performanceSpan']) {
      const event = { type: 5, timestamp: 0, data: { tag, payload: { url: '/?code=secret' } } }
      expect(replay.beforeAddRecordingEvent(event as unknown as Sentry.ReplayFrameEvent)).toBeNull()
    }
    const optionsEvent = { type: 5, timestamp: 0, data: { tag: 'options', payload: {} } }
    expect(replay.beforeAddRecordingEvent(optionsEvent as Sentry.ReplayFrameEvent)).toBe(
      optionsEvent,
    )
  })

  it.each(['/?code=secret&state=secret', '/?login_token=secret', '/#login_token=secret'])(
    'omits Replay for initial query/fragment URLs: %s',
    (url) => {
      window.history.replaceState({}, '', url)
      const { integrations } = initialize()
      expect(integrations([])).toEqual([{ name: 'BrowserTracing' }])
      expect(Sentry.replayIntegration).not.toHaveBeenCalled()
    },
  )

  it('removes OAuth values from error/Replay URLs and Vue router span attributes', () => {
    const { options } = initialize()
    const url = 'https://app.example/?code=secret&state=secret&login_token=secret#secret'
    const processor = vi.mocked(Sentry.addEventProcessor).mock.calls[0][0]
    expect(processor({ request: { url } }, {})).toEqual({
      request: { url: 'https://app.example/' },
    })
    expect(processor({ type: 'replay_event', urls: [url] } as Sentry.Event, {})).toEqual({
      type: 'replay_event',
      urls: ['https://app.example/'],
    })
    const span = {
      name: 'pageload',
      trace_id: 'trace',
      span_id: 'span',
      start_timestamp: 0,
      status: 'ok' as const,
      is_segment: true,
      attributes: {
        'url.full': url,
        'url.query': 'code=secret',
        'url.fragment': 'secret',
        'query.code': 'secret',
        'query.state': 'secret',
        'query.login_token': 'secret',
        'sentry.op': 'pageload',
      },
    }
    options.beforeSendSpan(span as Parameters<typeof options.beforeSendSpan>[0])
    expect(span.attributes).toEqual({
      'url.full': 'https://app.example/',
      'sentry.op': 'pageload',
    })
  })

  it('only matches same-origin pathnames for trace propagation, never external URLs', () => {
    const { options } = initialize()
    const [target] = options.tracePropagationTargets as RegExp[]
    expect(target.test('/api/guilds')).toBe(true)
    expect(target.test('/auth/github/exchange')).toBe(true)
    for (const url of ['//evil.example/api', 'https://evil.example/api', 'https://github.com/']) {
      expect(target.test(url)).toBe(false)
    }
  })
})
