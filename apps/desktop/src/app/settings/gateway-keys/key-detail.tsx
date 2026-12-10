import type { KeySlot } from '@hermes/shared/gateway-types'
import { useState } from 'react'

import { Button } from '@/components/ui/button'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { useI18n } from '@/i18n'
import { AlertTriangle, Check, ChevronLeft, KeyRound, LogIn } from '@/lib/icons'
import { relativeTime } from '@/lib/time'
import { cn } from '@/lib/utils'
import { notify } from '@/store/notifications'

import { ListRow, SectionHeading } from '../primitives'

import {
  type ConfirmKeyChange,
  restoreWindows as defaultRestoreWindows,
  isUnsupported,
  keysErrorMessage,
  rejectedLabel,
  type RestoreWindows,
  slotHasValue,
  slotOwner,
  writeWithConfirmation
} from './keys-model'
import type { KeysApi } from './use-keys-api'

/**
 * One slot (keys-settings 3.2 on the desktop, artboard 2): status in words, the last four
 * characters, where the key is stored, and the actions. Restore and Move need Touch ID before
 * their nonce; Remove needs only the dialog (Resolved Q2).
 */
export function KeyDetail({
  api,
  confirm,
  nowMs = Date.now(),
  onBack,
  onChanged,
  onReplace,
  onSignIn,
  restoreWindows = defaultRestoreWindows,
  slot
}: {
  api: KeysApi
  confirm: ConfirmKeyChange
  nowMs?: number
  onBack: () => void
  onChanged: (slot: KeySlot) => void
  onReplace: () => void
  onSignIn: () => void
  restoreWindows?: RestoreWindows
  slot: KeySlot
}) {
  const { t } = useI18n()
  const k = t.gatewayKeys
  const [busy, setBusy] = useState<'move' | 'restore' | 'test' | null>(null)
  const [moveUndone, setMoveUndone] = useState<null | string>(null)
  const [removeOpen, setRemoveOpen] = useState(false)
  const owner = slotOwner(slot)
  const isKey = slot.kind === 'key'
  const hasValue = slotHasValue(slot)

  const failed = (err: unknown) => notify({ kind: 'error', message: keysErrorMessage(k, err) })

  const test = async () => {
    setBusy('test')

    try {
      onChanged((await api.test(slot.id)).slot)
    } catch (err) {
      failed(err)
    } finally {
      setBusy(null)
    }
  }

  const restore = async () => {
    setBusy('restore')

    try {
      const written = await writeWithConfirmation({
        challenge: () => api.challenge(slot.id),
        confirm,
        reason: k.confirmReason,
        write: nonce => api.restorePrevious(slot.id, nonce)
      })

      if ('refused' in written) {
        if (written.refused === 'unavailable') {
          notify({ kind: 'error', message: k.confirmUnavailable })
        }

        return
      }

      restoreWindows.close(slot.id)
      onChanged(written.result.slot)
      notify({ kind: 'success', message: k.sheetRestored })
    } catch (err) {
      if (keysErrorMessage(k, err) === k.errorNothingToRestore) {
        restoreWindows.close(slot.id)
      }

      failed(err)
    } finally {
      setBusy(null)
    }
  }

  // D8: Touch ID, nonce, then the gateway copies, maps, checks the owner and only then drops .env.
  const move = async () => {
    setBusy('move')
    setMoveUndone(null)

    try {
      const written = await writeWithConfirmation({
        challenge: () => api.challenge(slot.id),
        confirm,
        reason: k.confirmReason,
        write: nonce => api.move(slot.id, nonce)
      })

      if ('refused' in written) {
        if (written.refused === 'unavailable') {
          notify({ kind: 'error', message: k.confirmUnavailable })
        }

        return
      }

      onChanged(written.result.slot)

      if (written.result.outcome === 'moved') {
        notify({ kind: 'success', message: k.moved })
      } else {
        setMoveUndone(written.result.message)
      }
    } catch (err) {
      failed(err)
    } finally {
      setBusy(null)
    }
  }

  const ownerKind =
    slot.owner_kind === 'mcp_server' ? k.ownerMcp : slot.owner_kind === 'plugin' ? k.ownerPlugin : k.ownerProvider

  const statusLines = [
    slot.last_used ? k.lastUsed(relativeTime(slot.last_used * 1000, nowMs)) : null,
    slot.last_checked
      ? k.lastCheckedAt(new Date(slot.last_checked * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }))
      : null
  ].filter(Boolean)

  const failing = slot.status === 'failing'
  const positive = slot.status === 'working' || slot.status === 'set_untested'

  const statusTitle =
    slot.status === 'working'
      ? slot.kind === 'sign_in'
        ? k.signedIn
        : k.working
      : slot.status === 'set_untested'
        ? k.setUntested
        : failing
          ? rejectedLabel(k, slot)
          : slot.status === 'missing'
            ? k.noKey
            : slot.status === 'needs_sign_in'
              ? k.needsSignIn
              : k.statusUnknown

  const StatusIcon = failing ? AlertTriangle : positive ? Check : slot.kind === 'sign_in' ? LogIn : KeyRound

  return (
    <div data-testid="gateway-key-detail">
      <Button className="mb-3 -ml-2 gap-1" onClick={onBack} size="sm" type="button" variant="ghost">
        <ChevronLeft className="size-3.5" />
        {k.back}
      </Button>
      <SectionHeading icon={slot.kind === 'sign_in' ? LogIn : KeyRound} meta={ownerKind} page title={slot.display_name} />

      <div
        className={cn(
          'mb-4 flex items-start gap-2.5 rounded-xl border px-3 py-2.5',
          failing ? 'border-destructive/30 bg-destructive/10 text-destructive' : 'border-(--ui-stroke-secondary)'
        )}
        role="status"
      >
        <StatusIcon aria-hidden className={cn('mt-0.5 size-4 shrink-0', positive && 'text-primary')} />
        <div className="min-w-0">
          <div className="text-sm font-medium">{statusTitle}</div>
          {statusLines.length > 0 && <div className="mt-0.5 text-xs opacity-80">{statusLines.join(' ')}</div>}
        </div>
      </div>

      {moveUndone !== null && (
        <div className="mb-4 rounded-xl border border-destructive/30 bg-destructive/10 px-3 py-2.5 text-destructive">
          <div className="text-sm font-medium">{k.moveUndone}</div>
          <div className="mt-0.5 text-xs">{[k.moveUndoneBody(owner), moveUndone].filter(Boolean).join(' ')}</div>
        </div>
      )}

      {isKey && restoreWindows.remaining(slot.id) !== null && (
        <Button className="mb-4" disabled={busy !== null} onClick={() => void restore()} type="button" variant="outline">
          {k.sheetRestore}
        </Button>
      )}

      {isKey && hasValue && (
        <>
          <SectionHeading icon={KeyRound} title={k.sectionKey} />
          <ListRow
            description={k.hiddenForGood}
            title={<span className="font-mono">{slot.last4 ? `•••• •••• •••• ${slot.last4}` : k.maskedUnknown}</span>}
          />
          {slot.source === 'dotenv' ? (
            <>
              <ListRow description={k.dotenvDetail} title={k.setInDotenv} />
              <ListRow
                action={
                  <Button disabled={busy !== null} onClick={() => void move()} size="sm" type="button" variant="outline">
                    {busy === 'move' ? k.moving : k.move}
                  </Button>
                }
                description={k.moveDetail(owner)}
                title={k.move}
              />
            </>
          ) : (
            <ListRow title={k.inOnePassword} />
          )}
        </>
      )}

      <div className="mt-4 flex flex-wrap gap-2">
        <Button disabled={busy !== null} onClick={isKey ? onReplace : onSignIn} size="sm" type="button">
          {isKey ? (hasValue ? k.replace : k.addKey) : k.signIn}
        </Button>
        {hasValue && (
          <Button disabled={busy !== null} onClick={() => void test()} size="sm" type="button" variant="outline">
            {busy === 'test' ? k.testing : k.testNow}
          </Button>
        )}
        {isKey && slot.source === '1password' && (
          <Button
            className="text-destructive"
            disabled={busy !== null}
            onClick={() => setRemoveOpen(true)}
            size="sm"
            type="button"
            variant="ghost"
          >
            {k.remove}
          </Button>
        )}
      </div>

      <ConfirmDialog
        cancelLabel={k.cancel}
        confirmLabel={k.removeConfirm}
        description={k.removeBody(owner)}
        destructive
        onClose={() => setRemoveOpen(false)}
        onConfirm={async () => {
          let removed: KeySlot

          try {
            removed = await api.remove(slot.id)
          } catch (err) {
            if (isUnsupported(err)) {
              throw new Error(k.errorUnsupported)
            }

            throw new Error(k.actionFailed)
          }

          onChanged(removed)
          onBack()
        }}
        open={removeOpen}
        title={k.removeTitle(slot.display_name)}
      />
    </div>
  )
}
