import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { sentryVitePlugin } from '@sentry/bundler-plugins/vite'

vi.mock('@sentry/bundler-plugins/vite', () => ({
  sentryVitePlugin: vi.fn(() => ({ name: 'sentry-test-plugin' })),
}))

describe('Sentry build configuration', () => {
  beforeEach(() => {
    vi.resetModules()
    vi.clearAllMocks()
    vi.stubEnv('SENTRY_AUTH_TOKEN', '')
    vi.stubEnv('VITE_SENTRY_RELEASE', '')
  })

  afterEach(() => vi.unstubAllEnvs())

  it('does not upload or use an unrelated SENTRY_TOKEN without an upload token', async () => {
    vi.stubEnv('SENTRY_TOKEN', 'unrelated-platform-token')
    await import('../../vite.config')
    expect(sentryVitePlugin).not.toHaveBeenCalled()
  })

  it('uploads to the personal project and removes source maps from public output', async () => {
    vi.stubEnv('SENTRY_AUTH_TOKEN', 'test-upload-token')
    vi.stubEnv('VITE_SENTRY_RELEASE', 'test-commit')
    await import('../../vite.config')
    expect(sentryVitePlugin).toHaveBeenCalledExactlyOnceWith({
      org: 'jeffrey-melloy',
      project: 'pioneer-square-frontend',
      authToken: 'test-upload-token',
      telemetry: false,
      sourcemaps: { delete: true },
      release: {
        name: 'test-commit',
        create: false,
        finalize: false,
        setCommits: false,
      },
    })
  })
})
