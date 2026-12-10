import type {
  KeysChallengeResult,
  KeysListResult,
  KeySlot,
  KeysMoveResult,
  KeysRemoveResult,
  KeysSignInResult,
  KeysTestResult,
  KeysWriteResult
} from '@hermes/shared/gateway-types'
import { useStore } from '@nanostores/react'
import { useMemo } from 'react'

import { $activeConnectionId } from '@/store/connections'
import { requestGatewayForAgent } from '@/store/gateway'
import { $settingsScopeProfile } from '@/store/settings-scope'

export interface KeysApi {
  challenge: (id: string) => Promise<string>
  get: (id: string) => Promise<KeySlot>
  list: () => Promise<KeySlot[]>
  move: (id: string, nonce: string) => Promise<KeysMoveResult>
  remove: (id: string) => Promise<KeySlot>
  restorePrevious: (id: string, nonce: string) => Promise<KeysWriteResult>
  /** `value` goes into this one request and nowhere else. */
  set: (id: string, value: string, nonce: string) => Promise<KeysWriteResult>
  signIn: (id: string) => Promise<KeysSignInResult>
  test: (id: string) => Promise<KeysTestResult>
}

export const keysOwnerKey = (connectionId: null | string, profile: string) => `${connectionId ?? ''}::${profile}`

/** The `keys.*` RPCs on the (connection, profile) owner this Settings page shows, like the Vault page. */
export function useKeysApi(): { api: KeysApi; owner: string } {
  const profile = useStore($settingsScopeProfile)
  const connectionId = useStore($activeConnectionId)

  return useMemo(() => {
    const call = <T>(method: string, params: Record<string, unknown> = {}) =>
      requestGatewayForAgent<T>(connectionId, profile, method, params, undefined, undefined, {
        spawnPriority: 'foreground'
      })

    const api: KeysApi = {
      challenge: async id => (await call<KeysChallengeResult>('keys.challenge', { id })).nonce,
      get: async id => (await call<{ slot: KeySlot }>('keys.get', { id })).slot,
      list: async () => (await call<KeysListResult>('keys.list')).slots,
      move: (id, nonce) => call<KeysMoveResult>('keys.move_to_1password', { id, nonce }),
      remove: async id => (await call<KeysRemoveResult>('keys.remove', { id })).slot,
      restorePrevious: (id, nonce) => call<KeysWriteResult>('keys.restore_previous', { id, nonce }),
      set: (id, value, nonce) => call<KeysWriteResult>('keys.set', { id, nonce, value }),
      signIn: id => call<KeysSignInResult>('keys.sign_in', { id }),
      test: id => call<KeysTestResult>('keys.test', { id })
    }

    return { api, owner: keysOwnerKey(connectionId, profile) }
  }, [connectionId, profile])
}
