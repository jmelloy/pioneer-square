import { describe, expect, it } from 'vitest'
import type { ChatMessage } from '../../types'
import { groupGithubChecks, isGithubCheckGroup } from '../githubChecks'

function check(overrides: Partial<ChatMessage> = {}): ChatMessage {
  return {
    type: 'chat',
    from: 'github',
    source: 'github',
    content: '**pytest: success**',
    createdAt: '2026-12-03T21:00:00Z',
    authorName: 'GitHub Actions',
    authorAvatar: 'https://avatars.githubusercontent.com/in/15368?v=4',
    taskId: 't-checks',
    detail: {
      githubEventType: 'check_run',
      githubRepo: 'org/repo',
      githubPrNumber: 41,
      githubHeadSha: 'commit-one',
      githubCheckName: 'pytest',
      githubConclusion: 'success',
    },
    ...overrides,
  }
}

describe('groupGithubChecks', () => {
  it('groups consecutive results across apps without changing the original messages', () => {
    const first = check()
    const second = check({
      authorName: 'GitHub Advanced Security',
      authorAvatar: 'https://avatars.githubusercontent.com/in/42?v=4',
      createdAt: '2026-12-03T21:02:00Z',
      detail: { ...first.detail, githubEventType: 'check_suite' },
    })
    const result = groupGithubChecks([first, second])
    expect(result).toHaveLength(1)
    expect(isGithubCheckGroup(result[0])).toBe(true)
    if (!isGithubCheckGroup(result[0])) throw new Error('Expected CI group')
    expect(result[0].checks).toEqual([first, second])
    expect(result[0].authorName).toBe('CI checks')
    expect(result[0].authorAvatar).toBe(second.authorAvatar)
    expect(first).not.toHaveProperty('checks')
    expect(groupGithubChecks([first, second])).toEqual(result)
  })

  it('keeps the avatar for a single check', () => {
    const message = check()
    expect(groupGithubChecks([message])[0]).toMatchObject({ authorAvatar: message.authorAvatar })
  })

  it.each([
    { githubRepo: 'another/repo' },
    { githubPrNumber: 42 },
    { githubHeadSha: 'commit-two' },
  ])('keeps different PRs and commits separate: %o', (detail) => {
    const first = check()
    const second = check({ detail: { ...first.detail, ...detail } })
    expect(groupGithubChecks([first, second])).toHaveLength(2)
  })

  it('keeps separate task badges and gaps longer than three minutes separate', () => {
    const result = groupGithubChecks([
      check(),
      check({ taskId: 't-other' }),
      check({ taskId: 't-other', createdAt: '2026-12-03T21:03:01Z' }),
    ])
    expect(result).toHaveLength(3)
  })

  it('does not group comments, reviews, workers, or historical messages without metadata', () => {
    const comment = check({ detail: { githubEventType: 'issue_comment' } })
    const review = check({ detail: { githubEventType: 'pull_request_review' } })
    const worker = check({ from: 'worker', source: 'worker' })
    const legacy = check({ detail: null })
    const result = groupGithubChecks([check(), comment, check(), review, worker, legacy])
    expect(result).toHaveLength(6)
    expect(result[1]).toBe(comment)
    expect(result[3]).toBe(review)
    expect(result[4]).toBe(worker)
    expect(result[5]).toBe(legacy)
  })

  it('preserves tool groups as boundaries', () => {
    const toolGroup = {
      _isToolUseGroup: true as const,
      tools: ['bash'],
      pending: false,
      from: 'foreman',
    }
    expect(groupGithubChecks([check(), toolGroup, check()])).toHaveLength(3)
  })

  it('does not group missing commit identities or invalid timestamps', () => {
    const incomplete = check({ detail: { ...check().detail, githubHeadSha: null } })
    expect(groupGithubChecks([incomplete, incomplete])).toEqual([incomplete, incomplete])
    const undated = check({ createdAt: undefined })
    expect(groupGithubChecks([undated, undated])).toEqual([undated, undated])
  })
})
