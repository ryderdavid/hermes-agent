// Settings › Keys (openspec keys-settings 4.1): pure helpers shared by the list, the detail view
// and the add/replace dialog. Nothing here ever sees a key value except `writeWithConfirmation`'s
// `write` callback, which receives only the nonce.

import { jsonRpcErrorReason, JsonRpcGatewayError } from '@hermes/shared'
import type { KeySlot } from '@hermes/shared/gateway-types'

import type { GatewayKeysTranslations } from '@/i18n/types_gateway_keys'
import { relativeTime } from '@/lib/time'

export type KeyConfirmation = 'cancelled' | 'confirmed' | 'unavailable'
export type ConfirmKeyChange = (reason: string) => Promise<KeyConfirmation>

/** JSON-RPC "method not found": a gateway older than the Keys RPCs. */
export const METHOD_NOT_FOUND = -32601

export const isUnsupported = (error: unknown) => error instanceof JsonRpcGatewayError && error.code === METHOD_NOT_FOUND

/** The preload's Touch ID bridge; fails closed where it is missing (not macOS, older shell). */
export const platformConfirmKeyChange: ConfirmKeyChange = async reason => {
  const confirm = window.hermesDesktop?.confirmKeyChange

  if (typeof confirm !== 'function') {
    return 'unavailable'
  }

  try {
    return await confirm(reason)
  } catch {
    return 'cancelled'
  }
}

export type ConfirmedWrite<T> = { refused: 'cancelled' | 'unavailable' } | { result: T }

/**
 * D6 ordering: a fresh local confirmation first, then a one-time `keys.challenge` nonce, then the
 * write. No nonce is requested unless the confirmation succeeded.
 */
export async function writeWithConfirmation<T>({
  challenge,
  confirm,
  reason,
  write
}: {
  challenge: () => Promise<string>
  confirm: ConfirmKeyChange
  reason: string
  write: (nonce: string) => Promise<T>
}): Promise<ConfirmedWrite<T>> {
  const confirmation = await confirm(reason)

  if (confirmation !== 'confirmed') {
    return { refused: confirmation === 'unavailable' ? 'unavailable' : 'cancelled' }
  }

  const nonce = await challenge()

  return { result: await write(nonce) }
}

/** Message for a refused write, by the contract's `data.reason`. */
export function keysErrorMessage(k: GatewayKeysTranslations, error: unknown): string {
  if (isUnsupported(error)) {
    return k.errorUnsupported
  }

  switch (jsonRpcErrorReason(error)) {
    case 'nonce_invalid':

    case 'nonce_expired':
      return k.errorNonce

    case 'write_failed':
      return k.errorWriteFailed

    case 'not_hermes_item':
      return k.errorNotHermes

    case 'nothing_to_restore':
      return k.errorNothingToRestore

    default:
      return k.actionFailed
  }
}

export const slotOwner = (slot: KeySlot) => slot.owner || slot.display_name

/** A slot that holds a value (so there is an old key to revoke, test or restore). */
export const slotHasValue = (slot: KeySlot) => slot.status !== 'missing' && slot.status !== 'needs_sign_in'

export function groupSlots(slots: readonly KeySlot[]) {
  const attention = slots.filter(slot => slot.status === 'failing')
  const rest = slots.filter(slot => slot.status !== 'failing')

  return {
    attention,
    plugins: rest.filter(slot => slot.owner_kind !== 'provider'),
    providers: rest.filter(slot => slot.owner_kind === 'provider')
  }
}

/** "401" from `http_401`; null for other error classes. */
export function slotErrorCode(slot: KeySlot): null | string {
  const match = /^http_(\d{3})$/.exec(slot.last_error_class ?? '')

  return match ? match[1] : null
}

export function rejectedLabel(k: GatewayKeysTranslations, slot: KeySlot): string {
  if (slot.kind === 'sign_in') {
    return k.signInFailed
  }

  const code = slotErrorCode(slot)

  return code ? k.rejectedCode(code) : k.rejected
}

/** The row's status line, always in words (status is never colour-only). */
export function rowStatus(k: GatewayKeysTranslations, slot: KeySlot, nowMs = Date.now()): string {
  const endsIn = slot.last4 ? k.endsIn(slot.last4) : null
  const join = (a: string, b: null | string) => (b ? `${a} · ${b}` : a)

  switch (slot.status) {
    case 'failing': {
      const when = slot.last_checked ?? slot.last_used

      return join(rejectedLabel(k, slot), when ? relativeTime(when * 1000, nowMs) : null)
    }

    case 'missing':
      return k.noKey

    case 'needs_sign_in':
      return k.needsSignIn

    case 'set_untested':
      return k.setUntested

    case 'working':
      if (slot.kind === 'sign_in') {
        return k.signedIn
      }

      return join(slot.source === 'dotenv' ? k.setInDotenv : k.working, endsIn)

    default:
      return join(k.statusUnknown, endsIn)
  }
}

export function isHttpUrl(value: unknown): value is string {
  if (typeof value !== 'string') {
    return false
  }

  try {
    const url = new URL(value)

    return url.protocol === 'https:' || url.protocol === 'http:'
  } catch {
    return false
  }
}

/**
 * Slots whose replacement failed its test, and until when "Restore previous key" is offered
 * (`keys.restore_previous` works for 10 minutes after a replacing `keys.set`). Lets the detail
 * view keep offering the restore after the dialog closes. Slot ids and times only, never a key.
 */
export class RestoreWindows {
  private readonly until = new Map<string, number>()

  constructor(
    private readonly clock: () => number = Date.now,
    readonly lengthMs = 10 * 60 * 1000
  ) {}

  open(id: string) {
    this.until.set(id, this.clock() + this.lengthMs)
  }

  close(id: string) {
    this.until.delete(id)
  }

  /** Milliseconds left to restore `id`'s previous key; null when none. */
  remaining(id: string): null | number {
    const until = this.until.get(id)

    if (until === undefined) {
      return null
    }

    const left = until - this.clock()

    if (left > 0) {
      return left
    }

    this.until.delete(id)

    return null
  }
}

export const restoreWindows = new RestoreWindows()

/** SHA-256 hex of `text`, so the clipboard can be cleared only while it still holds the pasted key. */
export async function digestText(text: string): Promise<string> {
  const bytes = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))

  return Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2, '0')).join('')
}
