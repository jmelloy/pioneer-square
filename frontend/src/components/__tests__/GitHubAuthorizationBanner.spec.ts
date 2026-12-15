import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { mount } from '@vue/test-utils'
import GitHubAuthorizationBanner from '../GitHubAuthorizationBanner.vue'
import { useAuthStore } from '../../stores/auth'

describe('GitHubAuthorizationBanner', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it('stays visible with an SSO link until dismissed', async () => {
    const auth = useAuthStore()
    auth.githubAuthorization = {
      code: 'github_sso_required',
      message: 'Authorize your organization.',
      authorizationUrl: 'https://github.com/orgs/example/sso',
    }
    const wrapper = mount(GitHubAuthorizationBanner)
    expect(wrapper.get('[role="alert"]').text()).toContain('Authorize your organization.')
    expect(wrapper.get('a').attributes('href')).toBe('https://github.com/orgs/example/sso')
    await wrapper.get('button').trigger('click')
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it('starts the existing OAuth flow when reconnecting', async () => {
    const auth = useAuthStore()
    auth.githubAuthorization = {
      code: 'github_reconnect_required',
      message: 'Reconnect GitHub.',
      authorizationUrl: null,
    }
    const login = vi.spyOn(auth, 'loginWithGitHub').mockResolvedValue()
    const wrapper = mount(GitHubAuthorizationBanner)
    await wrapper.get('button').trigger('click')
    expect(login).toHaveBeenCalledWith(window.location.origin)
  })
})
