import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import { workerAvatarSrc } from '../workerAvatars'

describe('workerAvatarSrc', () => {
  it('resolves every portrait in the matching public and backend catalogs', () => {
    const manifest = JSON.parse(
      readFileSync('public/avatars/workers/manifest.json', 'utf8'),
    ) as Array<{ id: string }>
    const backendCatalog = JSON.parse(
      readFileSync('../backend/worker_avatars.json', 'utf8'),
    ) as Array<{ id: string }>
    expect(manifest.map((row) => row.id).sort()).toEqual(backendCatalog.map((row) => row.id).sort())
    expect(manifest).toHaveLength(21)
    for (const { id } of manifest) {
      expect(workerAvatarSrc(id)).toBe(`/avatars/workers/${id}.webp`)
    }
  })
})
