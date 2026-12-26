import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises } from '@vue/test-utils'
import { api } from '../../utils/api'
import { useTasksStore } from '../tasks'
import { useAgentsStore } from '../agents'

vi.mock('../../utils/api', () => ({ api: vi.fn() }))
const apiMock = vi.mocked(api)
const first = { line: 'first', timestamp: '2026-01-01T00:00:00Z' }
const last = { line: 'last', timestamp: '2026-01-01T00:00:00Z' }

function consumer(kind: string) {
  if (kind === 'task') {
    const store = useTasksStore()
    return {
      url: '/guilds/g/tasks/t/logs',
      start: () => store.fetchTaskLogs('g', 't'),
      read: () => store.taskLogs.t,
      clear: () => store.clearTasks(),
    }
  }
  const store = useAgentsStore()
  store.registerAgent({ agentId: 'a', workerId: 'w' })
  return {
    url: `/guilds/g/logs?${kind}_id=${kind === 'worker' ? 'w' : 'a'}`,
    start: () =>
      kind === 'worker' ? store.fetchWorkerLogs('g', 'w') : store.fetchAgentLogs('g', 'a'),
    read: () => (kind === 'worker' ? store.workerLogs.w : store.agents[0]?.logs),
    clear: () => store.clearAgents(),
  }
}

describe.each(['task', 'worker', 'agent'])('%s log pagination', (kind) => {
  beforeEach(() => {
    setActivePinia(createPinia())
    apiMock.mockReset()
  })

  it('shows the first page before loading the rest and preserves order', async () => {
    const target = consumer(kind)
    let finish!: (value: unknown) => void
    apiMock.mockResolvedValueOnce({ logs: [first], next_cursor: '00000000000000000000000042' })
    apiMock.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    const request = target.start()
    await flushPromises()
    expect(target.read()?.map((log) => log.line)).toEqual(['first'])
    expect(apiMock).toHaveBeenNthCalledWith(1, target.url)
    expect(apiMock).toHaveBeenNthCalledWith(
      2,
      `${target.url}${kind === 'task' ? '?' : '&'}cursor=00000000000000000000000042`,
    )
    finish({ logs: [last], next_cursor: null })
    await request
    expect(target.read()?.map((log) => log.line)).toEqual(['first', 'last'])
    expect(apiMock).toHaveBeenCalledTimes(2)
  })

  it('stops fetching after switching guilds during a later page', async () => {
    const target = consumer(kind)
    let finish!: (value: unknown) => void
    apiMock.mockResolvedValueOnce({ logs: [first], next_cursor: '00000000000000000000000042' })
    apiMock.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve
      }),
    )
    const request = target.start()
    await flushPromises()
    target.clear()
    finish({ logs: [last], next_cursor: '00000000000000000000000099' })
    await request
    expect(target.read()).toBeUndefined()
    expect(apiMock).toHaveBeenCalledTimes(2)
  })

  it('terminates on an empty history', async () => {
    const target = consumer(kind)
    apiMock.mockResolvedValueOnce({ logs: [], next_cursor: null })
    await target.start()
    expect(target.read()).toEqual([])
    expect(apiMock).toHaveBeenCalledTimes(1)
  })
})
