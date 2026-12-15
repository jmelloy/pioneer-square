export interface GitHubAuthorizationProblem {
  code: 'github_reconnect_required' | 'github_sso_required'
  message: string
  authorizationUrl: string | null
}

export function githubAuthorizationProblem(
  status: number,
  sso: string | null,
): GitHubAuthorizationProblem | null {
  if (status === 401) {
    return {
      code: 'github_reconnect_required',
      message: 'GitHub authorization is no longer valid. Reconnect GitHub.',
      authorizationUrl: null,
    }
  }
  if (status !== 403 || !sso?.startsWith('required;')) return null
  const rawUrl = sso
    .split(';')
    .map((part) => part.trim())
    .find((part) => part.startsWith('url='))
  return {
    code: 'github_sso_required',
    message: 'GitHub requires organization SSO authorization.',
    authorizationUrl: safeGitHubAuthorizationUrl(rawUrl?.slice(4)),
  }
}

export function safeGitHubAuthorizationUrl(value: unknown): string | null {
  if (typeof value !== 'string') return null
  try {
    const url = new URL(value)
    return url.protocol === 'https:' &&
      url.hostname === 'github.com' &&
      !url.username &&
      !url.password
      ? url.href
      : null
  } catch {
    return null
  }
}
