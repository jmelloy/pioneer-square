#!/usr/bin/env node
import assert from 'node:assert/strict'
import { mkdir, readdir, readFile, realpath, writeFile, chmod } from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'
import vue from '@vitejs/plugin-vue'
import { chromium } from 'playwright'

const frontend = await realpath(fileURLToPath(new URL('..', import.meta.url)))
const checkout = path.dirname(frontend)
let output

async function main() {
  const [inputArg, outputArg] = process.argv.slice(2)
  assert(
    inputArg && outputArg && process.argv.length === 4,
    'Usage: node frontend/scripts/replay-task-logs.js <fixtures> <new-output-directory>',
  )
  const input = await realpath(inputArg)
  const requested = path.resolve(outputArg)
  assert(!isInCheckout(requested), 'Replay output must be outside the checkout')
  await mkdir(requested, { recursive: true, mode: 0o700 })
  const resolved = await realpath(requested)
  assert(!isInCheckout(resolved), 'Replay output must be outside the checkout')
  assert((await readdir(resolved)).length === 0, 'Use a new or empty output directory')
  await chmod(resolved, 0o700)
  output = resolved
  const manifest = JSON.parse(await readFile(path.join(input, 'manifest.json'), 'utf8'))
  assert(Array.isArray(manifest) && manifest.length > 0, 'Fixture manifest is empty or invalid')
  const files = new Map([['manifest.json', path.join(input, 'manifest.json')]])
  for (const task of manifest) {
    assert(typeof task.id === 'string' && /^t-[a-z0-9-]+$/.test(task.id), 'Invalid fixture task ID')
    assert(!files.has(`${task.id}.json`), 'Duplicate fixture task ID')
    files.set(`${task.id}.json`, path.join(input, `${task.id}.json`))
  }

  const serveFixture = async (request, response, next) => {
    const pathname = new URL(request.url, 'http://localhost').pathname
    if (!pathname.startsWith('/fixtures/')) return next()
    const file = files.get(pathname.slice('/fixtures/'.length))
    if (!file) {
      response.writeHead(404).end()
      return
    }
    try {
      response.setHeader('Content-Type', 'application/json')
      response.setHeader('Cache-Control', 'no-store')
      response.end(await readFile(file))
    } catch {
      response.writeHead(500).end('Unable to read fixture')
    }
  }
  const server = await createServer({
    configFile: false,
    root: path.join(frontend, 'tests/log-replay'),
    publicDir: path.join(frontend, 'public'),
    plugins: [
      vue(),
      {
        name: 'private-fixtures',
        configureServer(server) {
          server.middlewares.use(serveFixture)
        },
      },
    ],
    logLevel: 'error',
    server: {
      host: '127.0.0.1',
      port: 0,
      fs: { allow: [frontend, await realpath(path.join(frontend, 'node_modules'))] },
    },
  })
  let browser
  let page
  const pageErrors = []
  try {
    await server.listen()
    const origin = `http://127.0.0.1:${server.httpServer.address().port}`
    browser = await chromium.launch()
    const context = await browser.newContext({
      viewport: { width: 760, height: 1080 },
      timezoneId: 'UTC',
    })
    await context.route('**/*', (route) =>
      new URL(route.request().url()).origin === origin ? route.continue() : route.abort(),
    )
    page = await context.newPage()
    page.on('pageerror', (error) => pageErrors.push(error.message))
    await page.goto(origin)
    await page.waitForFunction(() => typeof window.logReplay?.load === 'function')
    const results = []
    for (const task of manifest) {
      const fixture = JSON.parse(await readFile(files.get(`${task.id}.json`), 'utf8'))
      await page.evaluate((id) => window.logReplay.load(id), task.id)
      await page.locator('.pane-body').evaluate((element) => {
        element.scrollTop = 0
      })
      await page.screenshot({ path: path.join(output, `${task.id}-top.png`) })
      await page.locator('.pane-body').evaluate((element) => {
        element.scrollTop = element.scrollHeight
      })
      await page.screenshot({ path: path.join(output, `${task.id}-tail.png`) })
      await page
        .locator('.turn-summary')
        .evaluateAll((elements) => elements.forEach((element) => element.click()))
      const calls = fixture.logs
        .map((row) => (row.data ? JSON.parse(row.data) : null))
        .filter(
          (detail) => detail?.toolType === 'tool_use' && detail.name?.toLowerCase() === 'bash',
        )
      const indices = await page
        .locator('.log-line')
        .evaluateAll((elements) =>
          elements.flatMap((element, index) =>
            element.querySelector('.log-text')?.textContent?.startsWith('▶ bash:') ? [index] : [],
          ),
        )
      assert(indices.length === calls.length, `${task.id}: rendered shell call count changed`)
      let screenshotTaken = false
      for (let index = 0; index < calls.length; index++) {
        const command = calls[index].input?.command
        if (typeof command !== 'string') continue
        const line = page.locator('.log-line').nth(indices[index])
        const preview = await line.locator('.log-text').textContent()
        assert(!/[\r\n]/.test(preview), `${task.id}: raw script newlines in a shell preview`)
        assert(
          preview.includes(command.trim()) || preview.includes('…'),
          `${task.id}: missing truncation marker`,
        )
        await line.evaluate((element) => element.click())
        const full = await line.locator('..').locator('.log-detail-body').textContent()
        assert(full === command, `${task.id}: expanded shell command changed`)
        if (!screenshotTaken && command.includes('\n')) {
          await line.scrollIntoViewIfNeeded()
          await line.locator('..').screenshot({ path: path.join(output, `${task.id}-script.png`) })
          screenshotTaken = true
        }
        await line.evaluate((element) => element.click())
      }
      for (const width of [760, 430]) {
        await page.setViewportSize({ width, height: 1080 })
        const overflow = await page.evaluate(() => {
          const pane = document.querySelector('.pane-body')
          return (
            document.documentElement.scrollWidth > document.documentElement.clientWidth ||
            pane.scrollWidth > pane.clientWidth
          )
        })
        assert(!overflow, `${task.id}: horizontal overflow at ${width}px`)
      }
      await page.setViewportSize({ width: 760, height: 1080 })
      results.push({
        id: task.id,
        tool: task.tool,
        rows: fixture.logs.length,
        shellCalls: calls.length,
      })
    }
    assert(
      pageErrors.length === 0,
      'Browser errors occurred; inspect the private browser-errors.json file',
    )
    await writePrivate('results.json', results)
    console.log(
      `Replayed ${results.length} tasks / ${results.reduce((sum, task) => sum + task.rows, 0)} rows; checked ${results.reduce((sum, task) => sum + task.shellCalls, 0)} shell calls.`,
    )
    console.log(`Checks passed. Private screenshots and results: ${output}`)
  } catch (error) {
    if (page) await page.screenshot({ path: path.join(output, 'failure.png') }).catch(() => {})
    throw error
  } finally {
    try {
      if (pageErrors.length) await writePrivate('browser-errors.json', pageErrors)
    } finally {
      try {
        await browser?.close()
      } finally {
        await server.close()
      }
    }
  }
}

function isInCheckout(directory) {
  const relative = path.relative(checkout, directory)
  return !relative.startsWith(`..${path.sep}`) && relative !== '..' && !path.isAbsolute(relative)
}

async function writePrivate(name, value) {
  await writeFile(path.join(output, name), JSON.stringify(value, null, 2), {
    mode: 0o600,
    flag: 'wx',
  })
}

process.umask(0o077)
try {
  await main()
} catch (error) {
  if (output) {
    await writePrivate('error.json', { message: String(error), stack: error.stack })
    console.error(
      `Replay failed. Details may contain production data: ${path.join(output, 'error.json')}`,
    )
  } else {
    console.error(error.message)
  }
  process.exitCode = 1
}
