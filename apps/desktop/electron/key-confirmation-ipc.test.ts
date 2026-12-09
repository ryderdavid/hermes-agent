import { describe, expect, it, vi } from 'vitest'

import { confirmKeyChange, KEY_CONFIRM_CHANNEL, registerKeyConfirmationIpc } from './key-confirmation-ipc'

const prefs = (can: boolean, prompt: () => Promise<void>) => ({
  canPromptTouchID: vi.fn(() => can),
  promptTouchID: vi.fn((_reason: string) => prompt())
})

describe('confirmKeyChange', () => {
  it('confirms only when Touch ID resolves', async () => {
    const p = prefs(true, () => Promise.resolve())

    await expect(confirmKeyChange(p, 'change a Hermes key')).resolves.toBe('confirmed')
    expect(p.promptTouchID).toHaveBeenCalledWith('change a Hermes key')
  })

  it('fails closed when the prompt is cancelled or fails', async () => {
    await expect(confirmKeyChange(prefs(true, () => Promise.reject(new Error('cancel'))), 'x')).resolves.toBe(
      'cancelled'
    )
  })

  it('is unavailable without Touch ID, and never prompts', async () => {
    const p = prefs(false, () => Promise.resolve())

    await expect(confirmKeyChange(p, 'x')).resolves.toBe('unavailable')
    expect(p.promptTouchID).not.toHaveBeenCalled()
    await expect(confirmKeyChange(null, 'x')).resolves.toBe('unavailable')
  })

  it('bounds the reason and falls back to a default', async () => {
    const p = prefs(true, () => Promise.resolve())

    await confirmKeyChange(p, 'a'.repeat(500))
    expect(p.promptTouchID.mock.calls[0][0]).toHaveLength(120)
    await confirmKeyChange(p, 42)
    expect(p.promptTouchID.mock.calls[1][0]).toBe('change a Hermes key')
  })
})

describe('registerKeyConfirmationIpc', () => {
  it('refuses a second prompt while one is up', async () => {
    let release: () => void = () => {}
    const p = prefs(true, () => new Promise<void>(resolve => (release = resolve)))
    const handlers = new Map<string, (...args: unknown[]) => Promise<string>>()
    registerKeyConfirmationIpc({ handle: (channel, fn) => void handlers.set(channel, fn as never) }, p)
    const handler = handlers.get(KEY_CONFIRM_CHANNEL)!

    const first = handler({}, 'r')
    await expect(handler({}, 'r')).resolves.toBe('cancelled')
    release()
    await expect(first).resolves.toBe('confirmed')
  })
})
