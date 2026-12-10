import { jsonRpcErrorReason } from '@hermes/shared'
import type { KeySlot, KeysWriteResult } from '@hermes/shared/gateway-types'
import { useEffect, useRef, useState } from 'react'

import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle
} from '@/components/ui/dialog'
import { Field, FieldHint } from '@/components/ui/field'
import { Input } from '@/components/ui/input'
import { useI18n } from '@/i18n'
import { Fingerprint, KeyRound, Loader2 } from '@/lib/icons'

import {
  type ConfirmKeyChange,
  restoreWindows as defaultRestoreWindows,
  digestText,
  keysErrorMessage,
  type RestoreWindows,
  slotHasValue,
  slotOwner,
  writeWithConfirmation
} from './keys-model'
import type { KeysApi } from './use-keys-api'

type Step = 'confirm' | 'entry' | 'rejected' | 'restored' | 'saved' | 'saving'

/**
 * Add or replace a key (keys-settings 3.3 on the desktop, artboard 3): paste, Touch ID, save, see
 * the result. The key lives only in the uncontrolled password field and, once Save is pressed, in
 * that one `keys.set` call: the field is emptied the moment Save is pressed, and React state only
 * ever holds its last four characters. It is never logged or shown (no reveal toggle). A pasted
 * key is cleared from the clipboard after the save or when the dialog closes, if the clipboard
 * still holds it (D5).
 */
export function KeySheet({
  api,
  confirm,
  onClose,
  onWritten,
  restoreWindows = defaultRestoreWindows,
  slot: initialSlot
}: {
  api: KeysApi
  confirm: ConfirmKeyChange
  onClose: () => void
  /** The slot as the gateway last reported it after a write. */
  onWritten: (slot: KeySlot) => void
  restoreWindows?: RestoreWindows
  slot: KeySlot
}) {
  const { t } = useI18n()
  const k = t.gatewayKeys
  const field = useRef<HTMLInputElement | null>(null)
  const pastedDigest = useRef<null | string>(null)
  const replacing = useRef(slotHasValue(initialSlot)).current
  const [slot, setSlot] = useState(initialSlot)
  const [step, setStep] = useState<Step>('entry')
  const [restoring, setRestoring] = useState(false)
  const [outcome, setOutcome] = useState<KeysWriteResult['outcome'] | null>(null)
  const [typedLast4, setTypedLast4] = useState<null | string>(null)
  const [error, setError] = useState<null | string>(null)
  const [restoreOffered, setRestoreOffered] = useState(false)
  const owner = slotOwner(slot)
  const last4 = slot.last4 ?? '••••'
  const busy = step === 'confirm' || step === 'saving'
  // The gateway allows a restore for 10 minutes; past that the offer quietly goes.
  const canRestore = restoreOffered && restoreWindows.remaining(slot.id) !== null

  const clearPastedClipboard = async () => {
    const pasted = pastedDigest.current
    pastedDigest.current = null
    const desktop = window.hermesDesktop

    if (!pasted || !desktop?.readClipboard) {
      return
    }

    try {
      const current = (await desktop.readClipboard()).trim()

      if (current && (await digestText(current)) === pasted) {
        await desktop.writeClipboard('')
      }
    } catch {
      // No clipboard access: nothing to clear.
    }
  }

  // Closing the dialog clears a pasted key from the clipboard too.
  useEffect(() => () => void clearPastedClipboard(), [])

  const syncTyped = () => {
    const value = field.current?.value.trim() ?? ''
    setTypedLast4(value ? value.slice(-4) : null)
  }

  const paste = async () => {
    const text = (await window.hermesDesktop?.readClipboard?.())?.trim()

    if (!text || !field.current) {
      return
    }

    pastedDigest.current = await digestText(text)
    field.current.value = text
    syncTyped()
  }

  const fail = (err: unknown, back: Step) => {
    setStep(back)
    setRestoring(false)
    setError(keysErrorMessage(k, err))
  }

  const save = async () => {
    const value = field.current?.value.trim() ?? ''

    if (!value || busy) {
      return
    }

    // The value leaves the field now and lives only in this call until keys.set returns.
    if (field.current) {
      field.current.value = ''
    }

    setTypedLast4(null)
    setError(null)
    setStep('confirm')

    try {
      const written = await writeWithConfirmation({
        challenge: () => api.challenge(slot.id),
        confirm,
        reason: k.confirmReason,
        write: nonce => {
          setStep('saving')

          return api.set(slot.id, value, nonce)
        }
      })

      if ('refused' in written) {
        setStep('entry')
        setError(written.refused === 'unavailable' ? k.confirmUnavailable : null)

        return
      }

      const result = written.result
      void clearPastedClipboard()

      if (result.outcome === 'failing' && replacing) {
        restoreWindows.open(slot.id)
      } else {
        restoreWindows.close(slot.id)
      }

      setSlot(result.slot)
      setOutcome(result.outcome)
      onWritten(result.slot)

      if (result.outcome === 'failing') {
        setRestoreOffered(replacing)
        setStep('rejected')
      } else {
        setStep('saved')
      }
    } catch (err) {
      fail(err, 'entry')
    }
  }

  const restore = async () => {
    setError(null)
    setRestoring(true)
    setStep('confirm')

    try {
      const written = await writeWithConfirmation({
        challenge: () => api.challenge(slot.id),
        confirm,
        reason: k.confirmReason,
        write: nonce => {
          setStep('saving')

          return api.restorePrevious(slot.id, nonce)
        }
      })

      if ('refused' in written) {
        setStep('rejected')
        setRestoring(false)
        setError(written.refused === 'unavailable' ? k.confirmUnavailable : null)

        return
      }

      restoreWindows.close(slot.id)
      setSlot(written.result.slot)
      setOutcome(written.result.outcome)
      setRestoreOffered(false)
      onWritten(written.result.slot)
      setStep('restored')
    } catch (err) {
      if (jsonRpcErrorReason(err) === 'nothing_to_restore') {
        restoreWindows.close(slot.id)
        setRestoreOffered(false)
      }

      fail(err, 'rejected')
    }
  }

  const savedBody = () => {
    if (step === 'restored') {
      return k.sheetRestoredBody(last4)
    }

    const base = outcome === 'working' ? k.sheetAccepted(owner, last4) : k.sheetUntested(owner, last4)

    return replacing ? `${base} ${k.sheetRevokeOld(owner)}` : base
  }

  const title = replacing ? k.sheetReplaceTitle(slot.display_name) : k.sheetAddTitle(slot.display_name)

  return (
    <Dialog onOpenChange={open => !open && !busy && onClose()} open>
      <DialogContent className="max-w-md" showCloseButton={!busy}>
        {step === 'entry' && (
          <form
            className="grid gap-4"
            onSubmit={event => {
              event.preventDefault()
              void save()
            }}
          >
            <DialogHeader>
              <DialogTitle icon={KeyRound}>{title}</DialogTitle>
              <DialogDescription>{k.sheetBody(owner)}</DialogDescription>
            </DialogHeader>
            <Field htmlFor="gateway-key-field" label={k.sheetFieldLabel}>
              <div className="flex gap-2">
                <Input
                  autoFocus
                  id="gateway-key-field"
                  onChange={syncTyped}
                  placeholder={k.sheetFieldHint}
                  ref={field}
                  type="password"
                />
                <Button onClick={() => void paste()} type="button" variant="secondary">
                  {k.sheetPaste}
                </Button>
              </div>
              {error ? (
                <FieldHint error>{error}</FieldHint>
              ) : (
                <FieldHint>{typedLast4 ? k.sheetPastedEndsIn(typedLast4) : k.sheetNothingPasted}</FieldHint>
              )}
            </Field>
            <DialogFooter>
              <Button onClick={onClose} type="button" variant="ghost">
                {k.cancel}
              </Button>
              <Button disabled={!typedLast4} type="submit">
                {k.save}
              </Button>
            </DialogFooter>
          </form>
        )}

        {step === 'confirm' && (
          <div className="grid justify-items-center gap-3 py-2 text-center">
            <DialogTitle>{k.confirmTitle}</DialogTitle>
            <DialogDescription>{k.confirmBody}</DialogDescription>
            <Fingerprint aria-hidden className="size-12 text-primary" />
            <p className="text-xs text-muted-foreground">{k.confirmTouch}</p>
          </div>
        )}

        {step === 'saving' && (
          <div className="grid justify-items-center gap-3 py-4 text-center" role="status">
            <Loader2 aria-hidden className="size-6 animate-spin text-muted-foreground" />
            <DialogTitle className="text-sm font-normal">
              {restoring ? k.sheetRestoring : k.sheetSaving(owner)}
            </DialogTitle>
          </div>
        )}

        {(step === 'saved' || step === 'restored') && (
          <>
            <DialogHeader>
              <DialogTitle>{step === 'restored' ? k.sheetRestored : k.sheetSaved}</DialogTitle>
              <DialogDescription>{savedBody()}</DialogDescription>
            </DialogHeader>
            <DialogFooter>
              <Button onClick={onClose} type="button">
                {k.done}
              </Button>
            </DialogFooter>
          </>
        )}

        {step === 'rejected' && (
          <>
            <DialogHeader>
              <DialogTitle>{k.sheetRejectedTitle(owner)}</DialogTitle>
              <DialogDescription>
                {canRestore ? k.sheetRejectedRestore(last4) : k.sheetRejectedBody(last4)}
              </DialogDescription>
            </DialogHeader>
            {error && <p className="text-xs text-destructive">{error}</p>}
            <DialogFooter>
              <Button
                onClick={() => {
                  setError(null)
                  setStep('entry')
                }}
                type="button"
                variant="ghost"
              >
                {k.sheetTryAnother}
              </Button>
              {canRestore ? (
                <Button onClick={() => void restore()} type="button">
                  {k.sheetRestore}
                </Button>
              ) : (
                <Button onClick={onClose} type="button">
                  {k.done}
                </Button>
              )}
            </DialogFooter>
          </>
        )}
      </DialogContent>
    </Dialog>
  )
}
