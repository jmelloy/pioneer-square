import { describe, expect, it } from 'vitest'
import { githubAuthorizationProblem, safeGitHubAuthorizationUrl } from '../githubAuthorization'

describe('GitHub authorization failures', () => {
  it('asks to reconnect only for invalid GitHub credentials', () => {
    expect(githubAuthorizationProblem(401, null)?.code).toBe('github_reconnect_required')
    expect(githubAuthorizationProblem(403, null)).toBeNull()
    expect(githubAuthorizationProblem(429, null)).toBeNull()
    expect(githubAuthorizationProblem(404, null)).toBeNull()
    expect(githubAuthorizationProblem(403, 'partial-results; organizations=123')).toBeNull()
  })

  it('extracts the organization authorization URL from an SSO failure', () => {
    expect(
      githubAuthorizationProblem(
        403,
        'required; url=https://github.com/orgs/example/sso?request=abc',
      ),
    ).toMatchObject({
      code: 'github_sso_required',
      authorizationUrl: 'https://github.com/orgs/example/sso?request=abc',
    })
  })

  it.each([
    'javascript:alert(1)',
    'https://github.com.evil.example/sso',
    'http://github.com/sso',
    'https://user:pass@github.com/sso',
    'not a URL',
    undefined,
  ])('does not offer an unsafe authorization URL: %s', (url) => {
    expect(safeGitHubAuthorizationUrl(url)).toBeNull()
  })
})
