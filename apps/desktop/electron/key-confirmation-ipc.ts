// Touch ID before a Keys change (openspec keys-settings D6, task 4.1). The renderer asks this one
// narrow channel for a fresh local confirmation and gets back only an outcome; it asks the gateway
// for a `keys.challenge` nonce only after 'confirmed'.
//
// `systemPreferences.promptTouchID` evaluates the biometrics-only LocalAuthentication policy, so
// there is no password fallback: when Touch ID is missing, not enrolled or locked out,
// `canPromptTouchID()` is false or the prompt rejects, and both fail closed.

import type { IpcMain, SystemPreferences } from 'electron'

export type KeyConfirmation = 'cancelled' | 'confirmed' | 'unavailable'

export const KEY_CONFIRM_CHANNEL = 'hermes:keys:confirm'

type TouchIdPreferences = Pick<SystemPreferences, 'canPromptTouchID' | 'promptTouchID'>

const MAX_REASON_LENGTH = 120
const DEFAULT_REASON = 'change a Hermes key'

export async function confirmKeyChange(prefs: null | TouchIdPreferences, reason: unknown): Promise<KeyConfirmation> {
  if (typeof prefs?.canPromptTouchID !== 'function' || typeof prefs.promptTouchID !== 'function') {
    return 'unavailable'
  }

  try {
    if (!prefs.canPromptTouchID()) {
      return 'unavailable'
    }
  } catch {
    return 'unavailable'
  }

  const text = typeof reason === 'string' && reason.trim() ? reason.trim().slice(0, MAX_REASON_LENGTH) : DEFAULT_REASON

  try {
    await prefs.promptTouchID(text)

    return 'confirmed'
  } catch {
    return 'cancelled'
  }
}

/** `prefs` is null off macOS: every request answers 'unavailable'. */
export function registerKeyConfirmationIpc(ipcMain: Pick<IpcMain, 'handle'>, prefs: null | TouchIdPreferences): void {
  // One prompt at a time: a second request while one is up is refused, never queued behind it.
  let inFlight = false

  ipcMain.handle(KEY_CONFIRM_CHANNEL, async (_event, reason: unknown): Promise<KeyConfirmation> => {
    if (inFlight) {
      return 'cancelled'
    }

    inFlight = true

    try {
      return await confirmKeyChange(prefs, reason)
    } finally {
      inFlight = false
    }
  })
}
