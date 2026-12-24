import { chromium, type Page, type WebSocketRoute } from 'playwright'
import { afterAll, beforeAll, describe, expect, it } from 'vitest'
import { createServer, type ViteDevServer } from 'vite'
import { existsSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { installTypographyFixture, task } from './typography-fixture'

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..')
const executablePath = process.env.PLAYWRIGHT_CHROMIUM_PATH || chromium.executablePath()
const describeWithBrowser =
  !process.env.SKIP_E2E && existsSync(executablePath) ? describe : describe.skip

let server: ViteDevServer
let browser: Awaited<ReturnType<typeof chromium.launch>>
let page: Page
let baseUrl: string

describeWithBrowser('worker avatar browser flow', () => {
  beforeAll(async () => {
    server = await createServer({
      configFile: path.join(frontendRoot, 'vite.config.ts'),
      root: frontendRoot,
      server: { port: 0, host: '127.0.0.1' },
      logLevel: 'error',
    })
    await server.listen()
    const address = server.httpServer?.address()
    if (!address || typeof address === 'string') throw new Error('No server address')
    baseUrl = `http://127.0.0.1:${address.port}`
    browser = await chromium.launch({ executablePath })
    page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
    page.setDefaultTimeout(5000)
  }, 60_000)

  afterAll(async () => {
    await page?.close()
    await browser?.close()
    await server?.close()
  })

  it('loads a persisted portrait and updates existing slots and tabs from worker-state', async () => {
    await installTypographyFixture(page)
    await page.route(`**/guilds/${task.guild_id}`, (route) =>
      route.fulfill({
        json: {
          id: task.guild_id,
          name: 'Avatar checks',
          agents: [1, 2].map((slot) => ({
            id: `a-avatar-${slot}`,
            name: `Slot ${slot}`,
            type: 'worker',
            state: 'idle',
            worker_id: 'w-avatar',
            worker_name: 'Tabby Wrench',
            worker_avatar_id: 'cat-mascot',
          })),
          messages: [],
        },
      }),
    )
    let socket: WebSocketRoute | undefined
    await page.routeWebSocket('**/ws/**', (route) => {
      socket = route
    })
    await page.goto(`${baseUrl}/${task.guild_id}`)
    await page.getByTitle('Expand workers', { exact: true }).click()

    const worker = page.locator('.worker-row').filter({ hasText: 'Tabby Wrench' })
    await expect.poll(() => worker.count()).toBe(1)
    const portrait = worker.locator('img.worker-avatar')
    expect(await portrait.getAttribute('src')).toBe('/avatars/workers/cat-mascot.webp')
    await expect
      .poll(() => portrait.evaluate((image: HTMLImageElement) => image.naturalWidth))
      .toBeGreaterThan(0)
    await worker.click()
    expect(await page.locator('.worker-tab img.worker-avatar').getAttribute('src')).toBe(
      '/avatars/workers/cat-mascot.webp',
    )
    await expect.poll(() => Boolean(socket)).toBe(true)
    socket!.send(
      JSON.stringify({
        type: 'worker-state',
        workerId: 'w-avatar',
        state: 'online',
        name: 'Gus Gurglefin',
        avatarId: 'frog-diver',
      }),
    )
    const renamed = page.locator('.worker-row').filter({ hasText: 'Gus Gurglefin' })
    await expect.poll(() => renamed.count()).toBe(1)
    expect(await renamed.locator('img').getAttribute('src')).toBe(
      '/avatars/workers/frog-diver.webp',
    )
    await expect
      .poll(() => page.locator('.worker-tab img.worker-avatar').getAttribute('src'))
      .toBe('/avatars/workers/frog-diver.webp')
    expect(await renamed.locator('.worker-row-state').textContent()).toBe('idle')

    await page.locator('.agent-row').filter({ hasText: 'Slot 2' }).click()
    expect(await page.locator('.worker-tab img.worker-avatar').count()).toBe(2)
    expect(
      await page
        .locator('.worker-tab img.worker-avatar')
        .evaluateAll((images) =>
          images.every(
            (image) =>
              (image as HTMLImageElement).getAttribute('src') ===
              '/avatars/workers/frog-diver.webp',
          ),
        ),
    ).toBe(true)
    await page.screenshot({ path: path.join(tmpdir(), 'pioneer-worker-avatars-browser.png') })

    socket!.send(
      JSON.stringify({
        type: 'worker-state',
        workerId: 'w-avatar',
        state: 'online',
        avatarId: null,
      }),
    )
    await expect.poll(() => renamed.locator('img').count()).toBe(0)
    expect(await renamed.locator('.msg-avatar--placeholder').textContent()).toBe('G')
  }, 30_000)
})
