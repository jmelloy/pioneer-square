import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import PiDialog from '../PiDialog.vue'
import type { PiDialogRequest } from '../../../utils/piExtensionUi'

afterEach(() => vi.useRealTimers())

function dialog(
  request: Partial<PiDialogRequest> = {},
  respond = vi.fn().mockResolvedValue(undefined),
) {
  return {
    respond,
    wrapper: mount(PiDialog, {
      props: {
        request: { id: 'req', method: 'input', title: 'Question', ...request },
        timestamp: new Date().toISOString(),
        respond,
      },
    }),
  }
}

describe('PiDialog', () => {
  it('submits exact input, including empty strings, once', async () => {
    const { wrapper, respond } = dialog()
    await wrapper.find('input').setValue('')
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    expect(respond).toHaveBeenCalledWith({ id: 'req', value: '' })
    expect(wrapper.find('fieldset').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('waiting for worker')
    await wrapper.find('form').trigger('submit')
    expect(respond).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('preserves editor prefill and multiline text', async () => {
    const { wrapper, respond } = dialog({ method: 'editor', prefill: 'first\nsecond' })
    expect(wrapper.find('textarea').element.value).toBe('first\nsecond')
    await wrapper.find('textarea').setValue('  first\nsecond  ')
    await wrapper.find('form').trigger('submit')
    expect(respond).toHaveBeenCalledWith({ id: 'req', value: '  first\nsecond  ' })
  })

  it('renders option labels safely but sends the original value', async () => {
    const option = '\x1b[32m<img src=x> Allow\x1b[0m'
    const { wrapper, respond } = dialog({ method: 'select', options: [option, 'Block'] })
    expect(wrapper.find('button').text()).toBe('<img src=x> Allow')
    expect(wrapper.find('img').exists()).toBe(false)
    await wrapper.find('button').trigger('click')
    expect(respond).toHaveBeenCalledWith({ id: 'req', value: option })
  })

  it.each([
    ['Yes', true],
    ['No', false],
  ])('sends explicit confirmation %s', async (label, confirmed) => {
    const { wrapper, respond } = dialog({ method: 'confirm' })
    await wrapper
      .findAll('button')
      .find((button) => button.text() === label)!
      .trigger('click')
    expect(respond).toHaveBeenCalledWith({ id: 'req', confirmed })
  })

  it('cancels without choosing a default answer', async () => {
    const { wrapper, respond } = dialog({ method: 'confirm' })
    await wrapper
      .findAll('button')
      .find((button) => button.text() === 'Cancel')!
      .trigger('click')
    expect(respond).toHaveBeenCalledWith({ id: 'req', cancelled: true })
  })

  it('expires without submitting or auto-approving', async () => {
    vi.useFakeTimers()
    const { wrapper, respond } = dialog({ method: 'confirm', timeout: 1000 })
    await vi.advanceTimersByTimeAsync(1000)
    expect(wrapper.text()).toContain('Dialog expired')
    expect(wrapper.find('fieldset').attributes('disabled')).toBeDefined()
    expect(respond).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('allows retry after a disconnected-worker error', async () => {
    const respond = vi
      .fn()
      .mockRejectedValueOnce(new Error('Pi worker is disconnected'))
      .mockResolvedValue(undefined)
    const { wrapper } = dialog({}, respond)
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').text()).toContain('disconnected')
    expect(wrapper.find('fieldset').attributes('disabled')).toBeUndefined()
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    expect(respond).toHaveBeenCalledTimes(2)
  })
})
