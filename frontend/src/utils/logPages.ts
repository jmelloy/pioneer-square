import { api } from './api'

export interface LogPage<T> {
  logs: T[]
  next_cursor: number | null
}

export async function* logPages<T>(url: string) {
  let cursor: number | null = null
  do {
    const page: LogPage<T> = await api<LogPage<T>>(
      cursor === null ? url : `${url}${url.includes('?') ? '&' : '?'}cursor=${cursor}`,
    )
    yield page.logs
    cursor = page.next_cursor
  } while (cursor !== null)
}
