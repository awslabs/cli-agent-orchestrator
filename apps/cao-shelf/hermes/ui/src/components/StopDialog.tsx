import { Button, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@hermes/plugin-sdk'
import { useEffect, useId, useState } from 'react'
import { ageWords } from 'shelf-core-ui/format'
import { type StopTarget } from 'shelf-core-ui/logic/stops'
import type { Session, StopExecuteResponse, StopPlan } from 'shelf-core-ui/types'
import { toShelfError } from '../api'
import { useShelfCtx } from '../context'
import { useHoldPage } from '../owner'
import { resultUnknown } from '../rpc'
import { MACHINE_TEXT } from '../shared/machines'
import { OUTCOME } from '../shared/stops'
import { ErrorNotice } from './kit'

export type { StopTarget } from 'shelf-core-ui/logic/stops'

type Result = StopExecuteResponse['results'][number]

/** A Stop whose plan is still being read (the page owner reads it, `owner.tsx`): says so, and
 *  Cancel ends the operation (nothing was stopped: a plan only reads). */
export function StopPlanning({ session, onCancel }: { session: Session | null; onCancel: () => void }) {
  return (
    <Dialog open={true} onOpenChange={(open: boolean) => { if (!open) onCancel() }}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{session ? `Stop session ${session.name}?` : 'Clean up stale sessions'}</DialogTitle>
          <DialogDescription>{MACHINE_TEXT.planning}</DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button variant="outline" onClick={onCancel}>Cancel</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

/** The Kiro Crew stop dialog: one dialog, two entry points (a card's Stop... and Clean up stale).
 *  Nothing is ticked at first; only ticked, listed sessions are sent. Closing it stops nothing, so
 *  Escape and a click outside close it, except while a stop is in flight.
 *
 *  `plan`: a plan the page owner already read for a card's Stop (where the page has the
 *  multi-machine door, the owner holds the Stop from the press); without it the dialog reads its
 *  own. `off`: why its machine takes no stop now (the page owner's view of the route it opened on;
 *  null: it does). `onNotice`: where the outcome is said (default: the context's `announce`). A
 *  stop whose answer did not come (`result_unknown`) may have stopped: the dialog says so and
 *  offers no second press.
 *
 *  It keeps the adapter it opened with (Copilot on f4a3beec): its plan and its stop go to the route
 *  it was opened on, whatever the context gives later. Its own plan is read once, for the scope and
 *  name of `target` (not the object: a parent that renders again passes a new one), so a poll or a
 *  clock tick does not read it again, and the ticks always belong to the list shown. */
export function StopDialog({ target, onClose, plan: given, off = null, onNotice }: {
  target: StopTarget
  onClose: () => void
  plan?: StopPlan
  off?: string | null
  onNotice?: (msg: string) => void
}) {
  useHoldPage()
  const { api: ctxApi, now, announce, refresh } = useShelfCtx()
  const [api] = useState(() => ctxApi)
  const scope = target.scope
  const name = target.scope === 'named' ? target.name : null
  const say = onNotice ?? announce
  const id = useId()
  const doneId = `${id}-done`
  const offId = `${id}-off`
  const stale = target.scope === 'stale'
  const [plan, setPlan] = useState<StopPlan | null>(given ?? null)
  const [error, setError] = useState<string | null>(null)
  const [ticked, setTicked] = useState<Record<string, boolean>>({})
  const [ack, setAck] = useState(false)
  const [busy, setBusy] = useState(false)
  const [results, setResults] = useState<Array<Result | { name: string; outcome: null; message?: string }> | null>(null)

  useEffect(() => {
    // by id: the host Button need not pass a ref through
    if (results) document.getElementById(doneId)?.focus()
  }, [results, doneId])

  useEffect(() => {
    if (given) return
    let dead = false
    api
      .stopPlan(name === null || scope === 'stale' ? { scope: 'stale' } : { scope: 'named', sessions: [name] })
      .then(p => { if (!dead) setPlan(p) })
      .catch(e => { if (!dead) setError(toShelfError(e).message || 'The list could not be made.') })
    return () => { dead = true }
  }, [api, scope, name, given])

  const sessions = (plan && plan.sessions) || []
  const picked = sessions.filter(s => ticked[s.name])
  const terminals = picked.reduce((n, s) => n + s.terminals.length, 0)
  const workingListed = sessions.filter(s => s.working)
  const workingPicked = picked.filter(s => s.working)
  const needAck = !stale && workingPicked.length > 0
  const stoppable = !!plan && picked.length > 0 && (!needAck || ack) && !results && !off
  const canStop = stoppable && !busy

  const execute = async () => {
    if (!plan || !canStop) return
    setBusy(true)
    setError(null)
    try {
      const r = await api.stopExecute({
        plan_id: plan.plan_id,
        sessions: picked.map(s => (needAck && s.working ? { name: s.name, last_active: s.last_active, acknowledge_working: true } : { name: s.name, last_active: s.last_active })),
      })
      const got = r.results || []
      // a ticked session the answer leaves out is said as not confirmed, never as stopped
      const missing = picked.filter(s => !got.some(x => x.name === s.name)).map(s => ({ name: s.name, outcome: null }))
      setResults([...got, ...missing])
      const n = got.filter(x => x.outcome === 'stopped').length
      say(`Stopped ${n} of ${picked.length} sessions`)
      refresh()
    } catch (e) {
      const se = toShelfError(e)
      if (resultUnknown(e)) {
        // it may have stopped: no blind second press, and the shelf is read again
        const text = se.message || MACHINE_TEXT.stopUnknown
        setResults(picked.map(s => ({ name: s.name, outcome: null, message: 'not known' })))
        setError(text)
        say(text)
        refresh()
      } else {
        setError(se.code === 'plan_expired' ? 'This list expired. Close the dialog and open it again.' : se.message || 'Stopping failed.')
      }
    } finally {
      setBusy(false)
    }
  }

  const title = stale ? 'Clean up stale sessions' : `Stop session ${target.name}?`

  return (
    <Dialog
      open={true}
      onOpenChange={(open: boolean) => {
        if (!open && !busy) onClose()
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>Nothing is stopped until you press the red button. A stopped session does not come back.</DialogDescription>
        </DialogHeader>
        <div className="cs-dlg cs-stack">
          {results ? (
            <>
              <ul className="cs-list" aria-label="Results">
                {results.map(r => (
                  <li key={r.name}>
                    <b>{r.name}</b>: {r.outcome ? OUTCOME[r.outcome as keyof typeof OUTCOME] || r.outcome : 'not confirmed'}
                    {r.message ? <small> ({r.message})</small> : null}
                  </li>
                ))}
              </ul>
              <ErrorNotice message={error} />
            </>
          ) : (
            <>
              <ErrorNotice message={error} />
              {!plan && !error ? <p role="status">Making the list...</p> : null}
              {plan && sessions.length === 0 ? <p>{stale ? 'Nothing is stale right now.' : 'This session is not in the list: it may be gone already.'}</p> : null}
              {plan && plan.truncated ? (
                <p className="cs-note">Only the first {sessions.length} stale sessions (oldest idle first) are listed. Run clean-up again for the rest.</p>
              ) : null}
              {sessions.length > 0 ? (
                <ul className="cs-list">
                  {sessions.map(s => (
                    <li key={s.name}>
                      <label className="cs-checkrow">
                        <input
                          type="checkbox"
                          className="cs-check"
                          checked={!!ticked[s.name]}
                          disabled={busy}
                          onChange={(e: React.ChangeEvent<HTMLInputElement>) => setTicked(t => ({ ...t, [s.name]: e.target.checked }))}
                        />
                        <span>
                          <b>{s.name}</b>, {s.last_active ? 'idle ' : ''}
                          {ageWords(s.last_active, now)}
                          {s.working ? ' (working or waiting)' : ''}
                          <small className="cs-small">
                            stops {s.terminals.length} terminal{s.terminals.length === 1 ? '' : 's'}: {s.terminals.map(t => (t.role === 'conductor' ? 'conductor' : t.label)).join(', ')}
                          </small>
                        </span>
                      </label>
                    </li>
                  ))}
                </ul>
              ) : null}
              {workingListed.length > 0 ? (
                <ErrorNotice
                  title="Heads up:"
                  message={`${workingListed.map(s => s.name).join(', ')} ${workingListed.length === 1 ? 'is' : 'are'} working or waiting for you right now. Stopping it throws that work away.`}
                />
              ) : null}
              {needAck ? (
                <label className="cs-checkrow">
                  <input type="checkbox" className="cs-check" data-testid="ack" checked={ack} disabled={busy} onChange={(e: React.ChangeEvent<HTMLInputElement>) => setAck(e.target.checked)} />
                  <span>I understand this throws away work in progress.</span>
                </label>
              ) : null}
              {/* why Stop is off, as text: a disabled button cannot take the focus, so its title alone
                  is not read to a keyboard user, and the section that said it may be gone (Copilot
                  5064862723) */}
              {off ? <p id={offId} className="cs-note" data-testid="stop-off">{off}</p> : null}
            </>
          )}
        </div>
        <DialogFooter>
          {results ? (
            <Button id={doneId} onClick={onClose}>
              Done
            </Button>
          ) : (
            <>
              {stale && sessions.length > 0 ? (
                <Button variant="ghost" onClick={() => setTicked(Object.fromEntries(sessions.map(s => [s.name, true])))}>
                  Select all
                </Button>
              ) : null}
              <Button variant="outline" onClick={onClose} disabled={busy} title={busy ? 'Stopping is in progress; the result shows here.' : undefined}>
                Cancel
              </Button>
              <Button
                variant="destructive"
                disabled={!canStop}
                title={off || undefined}
                aria-describedby={off ? offId : undefined}
                onClick={execute}
              >
                Stop {picked.length} session{picked.length === 1 ? '' : 's'} ({terminals} terminal{terminals === 1 ? '' : 's'})
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
