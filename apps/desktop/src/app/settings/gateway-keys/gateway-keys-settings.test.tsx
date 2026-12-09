import { JsonRpcGatewayError } from '@hermes/shared'
import type { KeySlot } from '@hermes/shared/gateway-types'
import { QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { stubResizeObserver } from '@/test/jsdom'

const { requestGateway } = vi.hoisted(() => ({ requestGateway: vi.fn() }))

vi.mock('@/store/gateway', async importActual => ({
  ...(await importActual<Record<string, unknown>>()),
  requestGatewayForAgent: (...args: [null | string, string, string, Record<string, unknown>?, ...unknown[]]) =>
    requestGateway(args[2], args[3] ?? {})
}))

import { queryClient } from '@/lib/query-client'
import { $gatewayState } from '@/store/session'

import { GatewayKeysSettings } from './gateway-keys-settings'
import { type ConfirmKeyChange, RestoreWindows } from './keys-model'

stubResizeObserver()

const SECRET = 'fmu1-secret-value-9c1e'

const slot = (over: Partial<KeySlot>): KeySlot => ({
  display_name: 'Fastmail',
  id: 'MCP_FASTMAIL_API_KEY',
  kind: 'key',
  owner: 'Fastmail',
  owner_kind: 'mcp_server',
  status: 'working',
  last4: '4f2a',
  source: '1password',
  ...over
})

const FASTMAIL = slot({})
const YNAB = slot({ display_name: 'YNAB', id: 'YNAB_KEY', owner: 'YNAB', status: 'failing', last_error_class: 'http_401' })
const LINEAR = slot({ display_name: 'Linear', id: 'oauth:linear', kind: 'sign_in', owner: 'Linear', status: 'needs_sign_in', last4: null, source: null })
const GEMINI = slot({ display_name: 'Gemini', id: 'GEMINI_API_KEY', owner: 'Gemini', owner_kind: 'provider', status: 'set_untested', last4: null })
const ELEVEN = slot({ display_name: 'ElevenLabs', id: 'ELEVENLABS_API_KEY', owner: 'ElevenLabs', owner_kind: 'provider', status: 'missing', last4: null, source: 'missing' })
const DOTENV = slot({ display_name: 'Todoist', id: 'TODOIST_KEY', owner: 'Todoist', source: 'dotenv', last4: '7a7a' })

type Handler = (params: Record<string, unknown>) => unknown

/** Answers each RPC from `handlers` and records the order methods were called in. */
function gateway(handlers: Record<string, Handler>) {
  const calls: string[] = []

  requestGateway.mockImplementation(async (method: string, params: Record<string, unknown>) => {
    calls.push(method)
    const handler = handlers[method]

    if (!handler) {
      throw new Error(`unexpected ${method}`)
    }

    return handler(params)
  })

  return calls
}

const renderPage = (confirm: ConfirmKeyChange, restoreWindows = new RestoreWindows()) =>
  render(
    <MemoryRouter>
      <QueryClientProvider client={queryClient}>
        <GatewayKeysSettings confirm={confirm} restoreWindows={restoreWindows} />
      </QueryClientProvider>
    </MemoryRouter>
  )

/** A confirm fake that records its turn in the same call log as the RPCs. */
const confirmer = (calls: string[], answer: Awaited<ReturnType<ConfirmKeyChange>> = 'confirmed') =>
  vi.fn<ConfirmKeyChange>(async () => {
    calls.push('touch-id')

    return answer
  })

const typeKey = (value = SECRET) => {
  const field = screen.getByLabelText('New key') as HTMLInputElement
  fireEvent.change(field, { target: { value } })

  return field
}

beforeEach(() => {
  requestGateway.mockReset()
  queryClient.clear()
  $gatewayState.set('open')
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('GatewayKeysSettings list', () => {
  it('groups slots like the phone page and says every status in words', async () => {
    gateway({ 'keys.list': () => ({ slots: [FASTMAIL, YNAB, LINEAR, GEMINI, ELEVEN] }) })
    renderPage(vi.fn())

    expect(await screen.findByText('Needs attention')).toBeTruthy()
    expect(screen.getByText('Plugins and MCP servers')).toBeTruthy()
    expect(screen.getByText('Model and voice providers')).toBeTruthy()
    expect(screen.getByText('Working · ends in 4f2a')).toBeTruthy()
    expect(screen.getByText(/^Key rejected \(401\)/)).toBeTruthy()
    expect(screen.getByText('Needs a sign-in')).toBeTruthy()
    expect(screen.getByText('Set · not used yet')).toBeTruthy()
    expect(screen.getByText('No key')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Fix' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Add' })).toBeTruthy()
    expect(screen.getByText('Stored in 1Password')).toBeTruthy()
  })

  it('shows the update notice on a gateway without keys.list', async () => {
    gateway({
      'keys.list': () => {
        throw new JsonRpcGatewayError('Method not found', { code: -32601 })
      }
    })
    renderPage(vi.fn())

    expect(await screen.findByText(/doesn't list keys yet/)).toBeTruthy()
  })

  it('shows the empty and failed states', async () => {
    gateway({ 'keys.list': () => ({ slots: [] }) })
    renderPage(vi.fn())
    expect(await screen.findByText('No plugin, server or provider needs a key.')).toBeTruthy()
    cleanup()
    queryClient.clear()

    gateway({
      'keys.list': () => {
        throw new Error('boom')
      }
    })
    renderPage(vi.fn())
    expect(await screen.findByText("Couldn't read the gateway's keys")).toBeTruthy()
  })

  it('opens the sign-in URL in the default browser', async () => {
    const openExternal = vi.fn(async () => undefined)
    Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: { openExternal } })
    gateway({
      'keys.list': () => ({ slots: [LINEAR] }),
      'keys.sign_in': () => ({ url: 'https://linear.app/oauth/authorize?x=1' })
    })
    renderPage(vi.fn())

    fireEvent.click(await screen.findByRole('button', { name: 'Sign in' }))

    await waitFor(() => expect(openExternal).toHaveBeenCalledWith('https://linear.app/oauth/authorize?x=1'))
  })
})

describe('GatewayKeysSettings add / replace', () => {
  it('asks for Touch ID before the nonce, then saves once and forgets the key', async () => {
    const consoleSpies = (['log', 'info', 'warn', 'error', 'debug'] as const).map(level =>
      vi.spyOn(console, level).mockImplementation(() => {})
    )

    const calls = gateway({
      'keys.list': () => ({ slots: [FASTMAIL] }),
      'keys.challenge': () => ({ nonce: 'n-1', expires_at: 0 }),
      'keys.set': () => ({ slot: { ...FASTMAIL, last4: '9c1e' }, outcome: 'working' })
    })

    const confirm = confirmer(calls)
    const { baseElement } = renderPage(confirm)

    fireEvent.click(await screen.findByRole('button', { name: 'Fastmail' }))
    fireEvent.click(screen.getByRole('button', { name: 'Replace key' }))
    const field = typeKey()
    expect(screen.getByText('Pasted · ends in 9c1e')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect(await screen.findByText('Key saved')).toBeTruthy()
    expect(
      screen.getByText('Fastmail accepted it. Now ends in 9c1e. The old key is gone from Hermes; revoke it in Fastmail too.')
    ).toBeTruthy()
    expect(calls).toEqual(['keys.list', 'touch-id', 'keys.challenge', 'keys.set'])
    expect(confirm).toHaveBeenCalledWith('change a Hermes key')
    expect(requestGateway).toHaveBeenCalledWith('keys.set', { id: FASTMAIL.id, nonce: 'n-1', value: SECRET })
    // The field was emptied on Save and the key appears nowhere else.
    expect(field.value).toBe('')
    expect(baseElement.innerHTML).not.toContain(SECRET)

    for (const spy of consoleSpies) {
      for (const args of spy.mock.calls) {
        expect(JSON.stringify(args)).not.toContain(SECRET)
      }
    }
  })

  it('a cancelled Touch ID never requests a nonce or writes', async () => {
    const calls = gateway({ 'keys.list': () => ({ slots: [ELEVEN] }) })
    renderPage(confirmer(calls, 'cancelled'))

    fireEvent.click(await screen.findByRole('button', { name: 'Add' }))
    typeKey()
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() => expect(calls).toEqual(['keys.list', 'touch-id']))
    expect(await screen.findByText('Add ElevenLabs key')).toBeTruthy()
    expect((screen.getByLabelText('New key') as HTMLInputElement).value).toBe('')
  })

  it('fails closed without Touch ID and says how to fix it', async () => {
    const calls = gateway({ 'keys.list': () => ({ slots: [ELEVEN] }) })
    renderPage(confirmer(calls, 'unavailable'))

    fireEvent.click(await screen.findByRole('button', { name: 'Add' }))
    typeKey()
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect(await screen.findByText('Set up Touch ID on this Mac to change keys.')).toBeTruthy()
    expect(calls).toEqual(['keys.list', 'touch-id'])
  })

  it('maps an expired nonce to its message', async () => {
    const calls = gateway({
      'keys.list': () => ({ slots: [ELEVEN] }),
      'keys.challenge': () => ({ nonce: 'n-1', expires_at: 0 }),
      'keys.set': () => {
        throw new JsonRpcGatewayError('expired', { code: 4001, data: { reason: 'nonce_expired' } })
      }
    })

    renderPage(confirmer(calls))

    fireEvent.click(await screen.findByRole('button', { name: 'Add' }))
    typeKey()
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect(await screen.findByText('The confirmation expired. Save again.')).toBeTruthy()
  })

  it('offers Restore previous key after a rejected replacement, behind Touch ID', async () => {
    const calls = gateway({
      'keys.list': () => ({ slots: [FASTMAIL] }),
      'keys.challenge': () => ({ nonce: `n-${calls.length}`, expires_at: 0 }),
      'keys.set': () => ({ slot: { ...FASTMAIL, last4: '0000', status: 'failing' }, outcome: 'failing' }),
      'keys.restore_previous': () => ({ slot: FASTMAIL, outcome: 'working' })
    })

    const windows = new RestoreWindows()
    renderPage(confirmer(calls), windows)

    fireEvent.click(await screen.findByRole('button', { name: 'Fastmail' }))
    fireEvent.click(screen.getByRole('button', { name: 'Replace key' }))
    typeKey('bad-key-0000')
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect(await screen.findByText('Fastmail rejected the new key')).toBeTruthy()
    expect(windows.remaining(FASTMAIL.id)).not.toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Restore previous key' }))

    expect(await screen.findByText('Previous key restored')).toBeTruthy()
    expect(screen.getByText('It ends in 4f2a again.')).toBeTruthy()
    expect(calls.slice(-3)).toEqual(['touch-id', 'keys.challenge', 'keys.restore_previous'])
    expect(windows.remaining(FASTMAIL.id)).toBeNull()
  })
})

describe('GatewayKeysSettings detail', () => {
  it('moves a .env key to 1Password behind Touch ID and shows an undone move', async () => {
    const calls = gateway({
      'keys.list': () => ({ slots: [DOTENV] }),
      'keys.challenge': () => ({ nonce: 'n-1', expires_at: 0 }),
      'keys.move_to_1password': () => ({ slot: DOTENV, outcome: 'undone', message: 'Todoist answered 401.' })
    })

    renderPage(confirmer(calls))

    fireEvent.click(await screen.findByRole('button', { name: 'Todoist' }))
    expect(screen.getAllByText('Set in .env').length).toBeGreaterThan(0)
    fireEvent.click(screen.getByRole('button', { name: 'Move to 1Password' }))

    expect(await screen.findByText('Move undone')).toBeTruthy()
    expect(screen.getByText('Todoist failed its check, so the key stays in .env. Todoist answered 401.')).toBeTruthy()
    expect(calls).toEqual(['keys.list', 'touch-id', 'keys.challenge', 'keys.move_to_1password'])
  })

  it('removes a key with a dialog only: no Touch ID, no nonce', async () => {
    const calls = gateway({
      'keys.list': () => ({ slots: [FASTMAIL] }),
      'keys.remove': () => ({ slot: { ...FASTMAIL, status: 'missing', last4: null, source: 'missing' } })
    })

    const confirm = confirmer(calls)
    renderPage(confirm)

    fireEvent.click(await screen.findByRole('button', { name: 'Fastmail' }))
    fireEvent.click(screen.getByRole('button', { name: 'Remove key' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('Remove the Fastmail key?')).toBeTruthy()
    expect(
      within(dialog).getByText(
        'Fastmail stops using it right away. The 1Password item is kept, so you can restore the key later.'
      )
    ).toBeTruthy()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Remove' }))

    expect(await screen.findByText('No key')).toBeTruthy()
    expect(calls).toEqual(['keys.list', 'keys.remove'])
    expect(confirm).not.toHaveBeenCalled()
  })

  it('tests a key now and shows the new status', async () => {
    gateway({
      'keys.list': () => ({ slots: [FASTMAIL] }),
      'keys.test': () => ({ outcome: 'failing', message: 'rejected', slot: { ...FASTMAIL, status: 'failing', last_error_class: 'http_403' } })
    })

    renderPage(vi.fn())

    fireEvent.click(await screen.findByRole('button', { name: 'Fastmail' }))
    fireEvent.click(screen.getByRole('button', { name: 'Test now' }))

    expect(await screen.findByText('Key rejected (403)')).toBeTruthy()
  })
})
