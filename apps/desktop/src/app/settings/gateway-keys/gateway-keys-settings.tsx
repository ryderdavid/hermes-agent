import type { KeySlot } from '@hermes/shared/gateway-types'
import { useStore } from '@nanostores/react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useCallback, useEffect, useMemo, useState } from 'react'

import { Button } from '@/components/ui/button'
import { EmptyState } from '@/components/ui/empty-state'
import { useI18n } from '@/i18n'
import { openExternalLink } from '@/lib/external-link'
import { AlertTriangle, Check, ChevronRight, KeyRound, Lock, Plug, Zap } from '@/lib/icons'
import { notify } from '@/store/notifications'
import { $gatewayState } from '@/store/session'

import { ListRow, SectionHeading, SettingsContent } from '../primitives'
import { SettingsProfileScope } from '../profile-scope'

import { KeyDetail } from './key-detail'
import { KeySheet } from './key-sheet'
import {
  type ConfirmKeyChange,
  restoreWindows as defaultRestoreWindows,
  groupSlots,
  isHttpUrl,
  isUnsupported,
  platformConfirmKeyChange,
  type RestoreWindows,
  rowStatus
} from './keys-model'
import { useKeysApi } from './use-keys-api'

const keysQueryKey = (owner: string) => ['gateway-keys', owner] as const

/**
 * Settings › Keys (openspec keys-settings 4.1): the gateway's credential slots, grouped as on the
 * phone ("Needs attention", "Plugins and MCP servers", "Model and voice providers"), a detail view
 * per slot and the add/replace dialog. Only the last four characters of a key are ever shown.
 */
export function GatewayKeysSettings({
  confirm = platformConfirmKeyChange,
  restoreWindows = defaultRestoreWindows
}: {
  /** Touch ID through the preload bridge; tests pass a fake. */
  confirm?: ConfirmKeyChange
  restoreWindows?: RestoreWindows
}) {
  const { t } = useI18n()
  const k = t.gatewayKeys
  const gatewayState = useStore($gatewayState)
  const queryClient = useQueryClient()
  const { api, owner } = useKeysApi()
  const queryKey = useMemo(() => keysQueryKey(owner), [owner])
  const [openId, setOpenId] = useState<null | string>(null)
  const [sheetSlot, setSheetSlot] = useState<KeySlot | null>(null)

  // A profile or connection switch shows another gateway's slots: drop the open view and dialog.
  useEffect(() => {
    setOpenId(null)
    setSheetSlot(null)
  }, [owner])

  const { data, error, isPending } = useQuery({
    enabled: gatewayState === 'open',
    queryFn: api.list,
    queryKey,
    retry: false,
    staleTime: 0
  })

  const slots = useMemo(() => data ?? [], [data])
  const openSlot = openId ? slots.find(slot => slot.id === openId) : undefined

  const applySlot = useCallback(
    (slot: KeySlot) => {
      queryClient.setQueryData<KeySlot[]>(queryKey, prev =>
        prev ? prev.map(item => (item.id === slot.id ? slot : item)) : prev
      )
    },
    [queryClient, queryKey]
  )

  const signIn = useCallback(
    async (slot: KeySlot) => {
      try {
        const result = await api.signIn(slot.id)

        if (isHttpUrl(result.url)) {
          openExternalLink(result.url)
          notify({ kind: 'info', message: k.signInInBrowser })
        } else {
          notify({ kind: 'info', message: k.signInStarted })
        }

        if (result.slot) {
          applySlot(result.slot)
        }
      } catch (err) {
        notify(
          isUnsupported(err) ? { kind: 'info', message: k.signInUnavailable } : { kind: 'error', message: k.actionFailed }
        )
      }
    },
    [api, applySlot, k]
  )

  const sheet = sheetSlot && (
    <KeySheet
      api={api}
      confirm={confirm}
      onClose={() => setSheetSlot(null)}
      onWritten={applySlot}
      restoreWindows={restoreWindows}
      slot={sheetSlot}
    />
  )

  if (openSlot) {
    return (
      <SettingsContent>
        <KeyDetail
          api={api}
          confirm={confirm}
          onBack={() => setOpenId(null)}
          onChanged={applySlot}
          onReplace={() => setSheetSlot(openSlot)}
          onSignIn={() => void signIn(openSlot)}
          restoreWindows={restoreWindows}
          slot={openSlot}
        />
        {sheet}
      </SettingsContent>
    )
  }

  const groups = groupSlots(slots)

  const row = (slot: KeySlot, attention = false) => {
    const checked = slot.status === 'working' || slot.status === 'set_untested'

    const action =
      slot.status === 'needs_sign_in' ? (
        <Button onClick={() => void signIn(slot)} size="sm" type="button" variant="outline">
          {k.signIn}
        </Button>
      ) : slot.status === 'missing' ? (
        <Button onClick={() => setSheetSlot(slot)} size="sm" type="button" variant="textStrong">
          {k.add}
        </Button>
      ) : attention ? (
        <Button onClick={() => setOpenId(slot.id)} size="sm" type="button" variant="textStrong">
          {k.fix}
        </Button>
      ) : (
        <Button aria-label={slot.display_name} onClick={() => setOpenId(slot.id)} size="sm" type="button" variant="ghost">
          <ChevronRight className="size-4" />
        </Button>
      )

    return (
      <ListRow
        action={action}
        className={attention ? 'rounded-xl bg-destructive/10 px-3 text-destructive' : undefined}
        description={
          <span className="inline-flex items-center gap-1">
            {checked && <Check aria-hidden className="size-3.5 text-primary" />}
            {rowStatus(k, slot)}
          </span>
        }
        id={`gateway-key-${slot.id}`}
        key={slot.id}
        title={slot.display_name}
      />
    )
  }

  const unsupported = error ? isUnsupported(error) : false

  return (
    <SettingsContent>
      <SettingsProfileScope className="mb-5" />
      <SectionHeading icon={KeyRound} page title={k.title} />
      <p className="mb-4 text-[length:var(--conversation-caption-font-size)] leading-(--conversation-caption-line-height) text-(--ui-text-tertiary)">
        {k.intro}
      </p>

      {unsupported ? (
        <EmptyState description={k.unsupported} title={k.title} />
      ) : error ? (
        <EmptyState title={k.loadFailed} />
      ) : !isPending && slots.length === 0 ? (
        <EmptyState title={k.empty} />
      ) : (
        <>
          {groups.attention.length > 0 && (
            <section className="mb-5">
              <SectionHeading icon={AlertTriangle} title={k.groupAttention} />
              <div className="grid gap-1">{groups.attention.map(slot => row(slot, true))}</div>
            </section>
          )}
          {groups.plugins.length > 0 && (
            <section className="mb-5">
              <SectionHeading icon={Plug} title={k.groupPlugins} />
              {groups.plugins.map(slot => row(slot))}
            </section>
          )}
          {groups.providers.length > 0 && (
            <section className="mb-5">
              <SectionHeading icon={Zap} title={k.groupProviders} />
              {groups.providers.map(slot => row(slot))}
            </section>
          )}
          {slots.length > 0 && (
            <p className="flex items-center gap-1.5 text-xs text-(--ui-text-tertiary)">
              <Lock aria-hidden className="size-3.5" />
              {k.storedIn1Password}
            </p>
          )}
        </>
      )}
      {sheet}
    </SettingsContent>
  )
}
