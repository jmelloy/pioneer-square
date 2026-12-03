import { isToolUseGroup, type GroupedMessage } from '../composables/useChatGrouping'
import type { ChatMessage } from '../types'

export interface GithubCheckGroup extends ChatMessage {
  _isGithubCheckGroup: true
  checks: ChatMessage[]
}

export function isGithubCheckGroup(msg: GroupedMessage): msg is GithubCheckGroup {
  return (msg as GithubCheckGroup)._isGithubCheckGroup === true
}

function timestamp(msg: ChatMessage): number {
  return Date.parse(msg.createdAt || msg.created_at || '')
}

function isCheck(msg: GroupedMessage): msg is ChatMessage {
  if (isToolUseGroup(msg) || msg.source !== 'github' || (msg.from || msg.from_agent) !== 'github') {
    return false
  }
  const detail = msg.detail
  return (
    (detail?.githubEventType === 'check_run' || detail?.githubEventType === 'check_suite') &&
    typeof detail?.githubRepo === 'string' &&
    typeof detail?.githubPrNumber === 'number' &&
    typeof detail?.githubHeadSha === 'string' &&
    detail.githubHeadSha.length > 0 &&
    Number.isFinite(timestamp(msg))
  )
}

export function groupGithubChecks(messages: GroupedMessage[]): GroupedMessage[] {
  const result: GroupedMessage[] = []
  for (const msg of messages) {
    if (!isCheck(msg)) {
      result.push(msg)
      continue
    }
    const previous = result.at(-1)
    if (previous && isGithubCheckGroup(previous)) {
      const last = previous.checks.at(-1)!
      const gap = timestamp(msg) - timestamp(last)
      if (
        msg.taskId === last.taskId &&
        msg.detail?.githubRepo === last.detail?.githubRepo &&
        msg.detail?.githubPrNumber === last.detail?.githubPrNumber &&
        msg.detail?.githubHeadSha === last.detail?.githubHeadSha &&
        gap >= 0 &&
        gap <= 180_000
      ) {
        previous.checks.push(msg)
        previous.authorAvatar = msg.authorAvatar
        continue
      }
    }
    result.push({
      ...msg,
      _isGithubCheckGroup: true,
      authorName: 'CI checks',
      checks: [msg],
    })
  }
  return result
}
