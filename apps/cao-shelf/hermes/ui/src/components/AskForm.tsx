import { Button, Input } from '@hermes/plugin-sdk'
import { useEffect, useId, useRef, useState } from 'react'
import { deliveryText } from 'shelf-core-ui/logic/answers'
import type { Session } from 'shelf-core-ui/types'
import { toShelfError } from '../api'
import { useShelfCtx } from '../context'
import { askKey, askSlot, useDraft, usePageOwner } from '../owner'
import { resultUnknown } from '../rpc'
import { machineOf } from '../starts'
import { ErrorNotice } from './kit'

const CHANGED_TEXT = 'This session changed, reload. Nothing was sent.'

/** The Ask form under a card, opened by its Ask button: focus goes to the field, Escape closes it.
 *
 *  The draft is held by the page owner under a known route (`useDraft`), so a switch between one
 *  machine and several keeps it; an Ask on its way is held by the owner for the card's machine
 *  (`askKey`), so the card of the other page kind offers no second Ask until it settles. Without
 *  either: the form's own state. Only the text that was sent is cleared, never a newer draft typed
 *  meanwhile; an Ask whose answer did not come (`result_unknown`) may have been sent, so it is
 *  cleared too (no blind resend). */
export function AskForm({ session, onClose }: { session: Session; onClose: () => void }) {
  const { api, disabledReason, announce, refresh } = useShelfCtx()
  const id = useId()
  const inputId = `${id}-q`
  const conductor = session.conductor
  const [text, setText] = useDraft(session.name, askSlot(conductor?.id ?? ''), 'ask')
  const owner = usePageOwner()
  const machine = machineOf(api)
  const setAsking = owner?.setAsking
  const pendingKey = setAsking && machine !== undefined && conductor ? askKey(machine, session.name, conductor.id) : null
  const asking = pendingKey !== null && owner!.asking.has(pendingKey)
  const [ownBusy, setOwnBusy] = useState(false)
  const busy = ownBusy || asking
  const [sent, setSent] = useState(false)
  const [outcome, setOutcome] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [changed, setChanged] = useState(false)
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)

  useEffect(() => {
    // by id: the host Input need not pass a ref through
    document.getElementById(inputId)?.focus()
    return () => {
      if (timer.current) clearTimeout(timer.current)
    }
  }, [inputId])

  const submit = async (e?: React.FormEvent) => {
    e?.preventDefault()
    const message = text.trim()
    if (!message || busy || disabledReason || !conductor) return
    const sentText = text
    const clearSent = () => setText(now => (now === sentText ? '' : now))
    const key = pendingKey
    const pending = (on: boolean) => (key && setAsking ? setAsking(key, on) : setOwnBusy(on))
    pending(true)
    setError(null)
    setChanged(false)
    setOutcome(null)
    try {
      const r = await api.ask(session.name, { message, conductor_id: conductor.id })
      clearSent()
      // say what CAO reported, not what was hoped for
      const said = deliveryText(r.delivery ?? '', session.name)
      setSent(r.delivery === 'delivered')
      setOutcome(said)
      announce(said)
      timer.current = setTimeout(() => setSent(false), 2000)
      refresh()
    } catch (err) {
      const se = toShelfError(err)
      // each outcome is said in the page notice too: closing the form while the Ask is on its way
      // unmounts it, and its own state goes with it (Copilot 5109518107)
      if (se.code === 'conflict_changed') {
        setChanged(true)
        announce(`${session.name}: ${CHANGED_TEXT}`)
      } else {
        const said = se.message || 'The message was not sent.'
        setError(said)
        if (resultUnknown(err)) clearSent() // it may have been sent: no blind resend
        announce(resultUnknown(err) ? said : `${session.name}: ${said}`)
      }
    } finally {
      pending(false)
    }
  }

  return (
    <>
      <form
        className="cs-form"
        onSubmit={submit}
        onKeyDown={e => {
          if (e.key === 'Escape') {
            e.stopPropagation()
            onClose()
          }
        }}
      >
        <label className="cs-sr" htmlFor={inputId}>
          Message to the conductor of {session.name}
        </label>
        <Input
          id={inputId}
          className="cs-input"
          placeholder="Ask the conductor..."
          value={text}
          onChange={(e: React.ChangeEvent<HTMLInputElement>) => setText(e.target.value)}
          maxLength={8000}
          disabled={!!disabledReason}
        />
        <Button type="submit" size="sm" disabled={busy || !!disabledReason || !text.trim()} title={disabledReason ?? undefined}>
          {sent ? 'Sent' : 'Send'}
        </Button>
      </form>
      {outcome ? (
        <p className="cs-note" role="status">
          {outcome}
        </p>
      ) : null}
      {changed ? (
        <ErrorNotice
          message={CHANGED_TEXT}
          footer={
            <Button variant="outline" size="sm" onClick={refresh}>
              Reload
            </Button>
          }
        />
      ) : null}
      <ErrorNotice message={error} />
    </>
  )
}
