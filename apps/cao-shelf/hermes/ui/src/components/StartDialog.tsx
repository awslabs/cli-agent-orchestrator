import { Button, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, Input, Textarea } from '@hermes/plugin-sdk'
import { useContext, useEffect, useId, useState } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { MACHINE_TEXT, directoryOn, machineNotice } from '../shared/machines'
import { modelNotApplied, modelProblem, newStartKey, startModel } from 'shelf-core-ui/logic/shelf'
import type { Profiles, StartRequest } from 'shelf-core-ui/types'
import { messageOf } from '../api'
import { ShelfContext } from '../context'
import { useHoldPage } from '../owner'
import { resultUnknown } from '../rpc'

/** A machine of the page, with the route its calls go to (`key`) and that route's adapter. `ready`
 *  is false while the route cannot start a session (its CAO is not read yet, or not answering).
 *  `refresh` reads that route's shelf again now. `current` says, when Start is pressed, whether
 *  `key` is still the machine's route (the focus may have moved since the page last rendered). */
export interface StartMachine {
  id: string
  key: string
  label: string
  api: ShelfApi
  ready: boolean
  refresh?: () => void
  current?: () => boolean
}

/** A start in flight: its request, and the route it went to (its adapter and refresh). */
interface SentStart {
  body: StartRequest
  api: ShelfApi
  refresh?: () => void
}

/** With `machines` (two or more connected machines), the dialog has a Machine field: the profiles,
 *  the working directory and the start are those of the chosen machine's route. When that route
 *  changes (another machine, or another Hermes profile on it), the form starts again: the profile
 *  list is read from the new route, and Start is off until it is. Without `machines`, it starts on
 *  the page's own backend, as on the one-machine page.
 *
 *  A start in flight keeps its request: the fields and the machine are off, and a change of the
 *  machine's route does not reset the form. A start whose outcome is not known (`result_unknown`)
 *  is not sent again: CAO's request key does not outlive a first session that was deleted since
 *  (`terminal_service.py`), so a retry could start the session, and its first message, twice. The
 *  dialog closes with the text that says to check the shelf, that route's shelf is read again, and
 *  the next Start is a new dialog with a new key. The page's record of its Starts (`starts.ts`,
 *  through the route's adapter) keeps Start off on that machine while a start there is in flight
 *  or not known; no read ends it. Once the start's time ran out and the machine read CAO after
 *  that, on its own clock, the user who checked the shelf can choose Start anyway. After a known
 *  failure the form stays, with its key and what was typed, and the page notice says it too (if the
 *  route changed meanwhile, the form starts again for the new route, so only the notice keeps it);
 *  an edit after a known outcome gets a new key. */
export function StartDialog({ onClose, onNotice, machines, defaultMachine, onRouteMoved, focusUnknown }: {
  onClose: () => void
  onNotice: (msg: string) => void
  machines?: StartMachine[]
  defaultMachine?: string
  onRouteMoved?: () => void
  /** True while the focus cannot be read: no machine's route is current then, and the dialog says why. */
  focusUnknown?: () => boolean
}) {
  useHoldPage()
  const ctx = useContext(ShelfContext)
  // none ('') when the focused agent's machine cannot start: the user chooses one
  const [machineId, setMachineId] = useState(defaultMachine ?? '')
  // never another machine in its place: a chosen machine that can no longer start turns Start off
  const chosen = machines ? (machines.find(m => m.id === machineId) ?? null) : null
  const machine = chosen?.ready ? chosen : null
  // Start was pressed after the chosen machine's route moved (Copilot 5071389505): this dialog
  // sends and reads nothing more; the user opens Start again. Its line says why.
  const [moved, setMoved] = useState<string | null>(null)
  // only a ready choice is called: a route that cannot start now (not read yet, refused, another
  // profile than its own, or gone) gets no profile request either
  const api = moved ? undefined : machines ? machine?.api : ctx?.api
  // the route the form was filled for: the profiles, the profile and the path belong to it
  const routeKey = chosen?.key ?? ''
  const [formFor, setFormFor] = useState(routeKey)
  const [profiles, setProfiles] = useState<Profiles['profiles']>([])
  const [profile, setProfile] = useState('')
  const [directory, setDirectory] = useState('')
  const [name, setName] = useState('')
  const [message, setMessage] = useState('')
  const [model, setModel] = useState('')
  const [idem, setIdem] = useState(newStartKey)
  // the request in flight; `spent`: the key had a known outcome
  const [sent, setSent] = useState<SentStart | null>(null)
  const [spent, setSpent] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notApplied, setNotApplied] = useState<string | null>(null)
  const id = useId()

  // Another route (the user chose another machine, or the chosen machine's route changed): its
  // profiles and paths are its own, so the last route's do not carry over. Done while rendering, so
  // no render shows the old form with the new route. A machine that is gone for a while keeps the
  // form: no route replaced it.
  if (chosen && routeKey !== formFor && !sent) {
    setFormFor(routeKey)
    setProfiles([])
    setProfile('')
    setError('')
    setDirectory('')
  }

  // the profiles of the route the form belongs to: while a start is held, the route it was sent on
  const formApi = sent ? sent.api : api
  // Start waits for a profile list read on this adapter since it last changed (Copilot 5066536935):
  // a machine that went away and came back on the same route keeps the form, but not its list's
  // say, while the new read is pending or after it failed
  const [listed, setListed] = useState(false)
  const [listFor, setListFor] = useState(formApi)
  if (formApi !== listFor) {
    setListFor(formApi)
    setListed(false)
  }
  useEffect(() => {
    if (!formApi) return
    let current = true
    formApi.profiles()
      .then(data => {
        if (!current) return
        const rows = data.profiles || []
        setProfiles(rows)
        setListed(true)
        // a profile the list no longer has is not kept
        setProfile(prev => (rows.some(r => r.name === prev) ? prev : rows[0]?.name ?? ''))
      })
      .catch(err => { if (current) setError(messageOf(err)) })
    return () => { current = false }
  }, [formApi])

  const locked = busy || sent !== null
  // a change after a known outcome is another request: it gets a new key
  const edit = <T,>(set: (v: T) => void) => (v: T) => {
    if (locked) return
    if (spent) {
      setIdem(newStartKey())
      setSpent(false)
    }
    set(v)
  }
  const chooseMachine = edit((id: string) => {
    if (id !== machineId) setMachineId(id)
  })
  const notify = (text: string) => onNotice(machine ? machineNotice(machine.label, text) : text)

  const modelBad = modelProblem(model)

  const start = () => {
    const chosenModel = startModel(model)
    // keys that are not set are left out: an empty model lets CAO use the profile's or provider's
    const request: SentStart | null = api ? {
      api,
      refresh: machines ? machine?.refresh : ctx?.refresh,
      body: {
        idempotency_key: idem,
        agent_profile: profile,
        working_directory: directory.trim(),
        ...(name.trim() ? { name: name.trim() } : {}),
        ...(message.trim() ? { message: message.trim() } : {}),
        ...(chosenModel !== undefined ? { model: chosenModel } : {}),
      },
    } : null
    if (!request || sent || !listed) return
    // the route is checked again at the press: the focus can move to another profile on the
    // machine with no read of the machines since this dialog's adapter was given (no render of
    // the page). Nothing is sent on either route; the machines are read again.
    if (machine?.current && !machine.current()) {
      setMoved(focusUnknown?.() ? MACHINE_TEXT.startFocusUnknown : MACHINE_TEXT.startProfileMoved)
      onRouteMoved?.()
      return
    }
    setBusy(true)
    setError('')
    setSent(request)
    const asked = request.body.model
    request.api.start(request.body)
      .then(res => {
        setSent(null)
        setSpent(true)
        if (asked && res.model_honored === false) {
          const text = modelNotApplied(res.session || 'session', asked)
          setNotApplied(text)
          notify(text)
          setBusy(false)
          return
        }
        notify(`Started ${res.session || 'session'}`)
        onClose()
      })
      .catch(err => {
        setSent(null)
        if (resultUnknown(err)) {
          // not known whether it started: no retry is offered, and Start on its machine is off
          // until the user chooses Start anyway, offered once the start's time ran out and the
          // machine read CAO after it, on its own clock (`starts.ts`)
          notify(messageOf(err))
          request.refresh?.()
          onClose()
          return
        }
        // the page notice says it too: a change of the route meanwhile resets the form, and its error
        setError(messageOf(err))
        notify(messageOf(err))
        setSpent(true)
      })
      .finally(() => setBusy(false))
  }
  const canStart = !moved && !sent && listed && Boolean(api && profile && directory.trim() && !modelBad)

  if (notApplied) {
    return (
      <Dialog
        open={true}
        onOpenChange={(open: boolean) => { if (!open) onClose() }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Start session</DialogTitle>
            <DialogDescription>{notApplied}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={onClose}>Close</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    )
  }

  return (
    <Dialog
      open={true}
      onOpenChange={(open: boolean) => {
        if (!open && !busy) onClose()
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Start session</DialogTitle>
          <DialogDescription>Launches one CAO session. Nothing is sent until you press Start.</DialogDescription>
        </DialogHeader>
        {machines ? (
          <label className="flex flex-col gap-1">
            Machine
            <select
              className="bg-transparent p-1 text-(--ui-text-primary)"
              value={machineId}
              disabled={locked}
              onChange={(e: React.ChangeEvent<HTMLSelectElement>) => chooseMachine(e.target.value)}
            >
              {machine ? null : (
                <option value={machineId} disabled>{machineId ? MACHINE_TEXT.cannotStart : MACHINE_TEXT.chooseMachine}</option>
              )}
              {machines.filter(m => m.ready).map(m => <option key={m.id} value={m.id}>{m.label}</option>)}
            </select>
          </label>
        ) : null}
        <label className="flex flex-col gap-1">
          Profile
          <select
            className="bg-transparent p-1 text-(--ui-text-primary)"
            value={profile}
            disabled={locked}
            onChange={(e: React.ChangeEvent<HTMLSelectElement>) => edit(setProfile)(e.target.value)}
          >
            {profiles.map(p => <option key={p.name} value={p.name}>{p.name}</option>)}
          </select>
        </label>
        <Input
          value={directory}
          placeholder={machine ? directoryOn(machine.label) : 'Working directory'}
          disabled={locked}
          onChange={(e: React.ChangeEvent<HTMLInputElement>) => edit(setDirectory)(e.target.value)}
        />
        <Input
          value={name}
          placeholder="Name (optional)"
          disabled={locked}
          onChange={(e: React.ChangeEvent<HTMLInputElement>) => edit(setName)(e.target.value)}
        />
        <Textarea
          value={message}
          placeholder="First message (optional)"
          disabled={locked}
          onChange={(e: React.ChangeEvent<HTMLTextAreaElement>) => edit(setMessage)(e.target.value)}
        />
        <label htmlFor={`${id}-model`}>Model (optional)</label>
        <Input
          id={`${id}-model`}
          value={model}
          placeholder="Model (optional)"
          disabled={locked}
          onChange={(e: React.ChangeEvent<HTMLInputElement>) => edit(setModel)(e.target.value)}
          aria-invalid={!!modelBad}
          aria-describedby={modelBad ? `${id}-model-err` : undefined}
        />
        {modelBad ? (
          <div id={`${id}-model-err`} className="text-destructive" role="alert">{modelBad}</div>
        ) : null}
        {error ? <div className="text-destructive">{error}</div> : null}
        {moved ? <div className="text-destructive" role="alert">{moved}</div> : null}
        {!moved && focusUnknown?.() ? <div className="text-destructive" role="alert">{MACHINE_TEXT.startFocusUnknown}</div> : null}
        <DialogFooter>
          <Button variant="outline" disabled={busy} onClick={onClose}>Cancel</Button>
          <Button disabled={busy || !canStart} onClick={start}>
            Start
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
