import { Button, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, Input, Textarea } from '@hermes/plugin-sdk'
import { useContext, useEffect, useId, useRef, useState } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { MACHINE_TEXT, directoryOn, machineNotice } from '../shared/machines'
import { modelNotApplied, modelProblem, NAME_RE, newStartKey, startModel } from 'shelf-core-ui/logic/shelf'
import type { Profiles, StartRequest } from 'shelf-core-ui/types'
import { toShelfError } from '../api'
import { ShelfContext } from '../context'
import { useHoldPage } from '../owner'
import { resultUnknown } from '../rpc'
import { ErrorNotice } from './kit'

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

/** The Kiro Crew Start dialog without "and remote control it" (its fields, its checks and its
 *  layout), with the Hermes page's Machine field and its rules for a start.
 *
 *  With `machines` (two or more connected machines), the dialog has a Machine field: the profiles,
 *  the working directory and the start are those of the chosen machine's route. When that route
 *  changes (another machine, or another Hermes profile on it), the form starts again: the profile
 *  list is read from the new route, and Start is off until it is. Without `machines`, it starts on
 *  the page's own backend, as on the one-machine page.
 *
 *  Each Start first asks the chosen machine's backend how long it waits for its CAO (the adapter's
 *  `start`: the wait lookup, then the Start, on the same route), so the page waits longer than
 *  that machine's backend; a lookup that fails sends no Start, and its error shows here.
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
 *  an edit after a known outcome gets a new key. A part-filled form ignores Escape and a click
 *  outside; Cancel still closes it. While a Start is pending nothing closes the dialog. */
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
  const id = useId()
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
  const [profiles, setProfiles] = useState<Profiles['profiles'] | null>(null)
  const [profile, setProfile] = useState('')
  const [provider, setProvider] = useState('')
  const [cwd, setCwd] = useState('')
  const [name, setName] = useState('')
  const [message, setMessage] = useState('')
  const [model, setModel] = useState('')
  const [idem, setIdem] = useState(newStartKey)
  // the request in flight; `spent`: the key had a known outcome
  const [sent, setSent] = useState<SentStart | null>(null)
  const [spent, setSpent] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // set when the session started but CAO did not apply the chosen model: the dialog stays open to say so
  const [notApplied, setNotApplied] = useState<string | null>(null)

  // Another route (the user chose another machine, or the chosen machine's route changed): its
  // profiles and paths are its own, so the last route's do not carry over. Done while rendering, so
  // no render shows the old form with the new route. A machine that is gone for a while keeps the
  // form: no route replaced it.
  if (chosen && routeKey !== formFor && !sent) {
    setFormFor(routeKey)
    setProfiles(null)
    setProfile('')
    setError(null)
    setCwd('')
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
      .catch(err => { if (current) setError(toShelfError(err).message || 'Profiles could not be read.') })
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
  const chooseMachine = edit((next: string) => {
    if (next !== machineId) setMachineId(next)
  })
  const notify = (text: string) => onNotice(machine ? machineNotice(machine.label, text) : text)

  const nameBad = name !== '' && !NAME_RE.test(name)
  const modelBad = modelProblem(model)
  const complete = profile !== '' && cwd.trim() !== '' && !nameBad && !modelBad
  const canStart = !moved && !sent && listed && Boolean(api) && complete
  // a part-filled form ignores Escape and a click outside; Cancel still closes it
  const dirty = provider !== '' || cwd !== '' || message !== '' || name !== '' || model !== ''
  const chosenProfile = profiles ? profiles.find(p => p.name === profile) : undefined

  // set at once, where `busy` waits for the next render: a second submit in the same tick (a
  // click and Enter) sends nothing
  const pending = useRef(false)
  const start = (e?: React.FormEvent) => {
    e?.preventDefault()
    if (busy || pending.current || !canStart) return
    const chosenModel = startModel(model)
    // keys that are not set are left out: an empty provider or model lets CAO use the profile's
    const request: SentStart | null = api ? {
      api,
      refresh: machines ? machine?.refresh : ctx?.refresh,
      body: {
        idempotency_key: idem,
        agent_profile: profile,
        working_directory: cwd.trim(),
        ...(provider.trim() ? { provider: provider.trim() } : {}),
        ...(name ? { name } : {}),
        ...(message.trim() ? { message: message.trim() } : {}),
        ...(chosenModel !== undefined ? { model: chosenModel } : {}),
      },
    } : null
    if (!request) return
    // the route is checked again at the press: the focus can move to another profile on the
    // machine with no read of the machines since this dialog's adapter was given (no render of
    // the page). Nothing is sent on either route; the machines are read again.
    if (machine?.current && !machine.current()) {
      setMoved(focusUnknown?.() ? MACHINE_TEXT.startFocusUnknown : MACHINE_TEXT.startProfileMoved)
      onRouteMoved?.()
      return
    }
    pending.current = true
    setBusy(true)
    setError(null)
    setSent(request)
    const asked = request.body.model
    request.api.start(request.body)
      .then(res => {
        setSent(null)
        setSpent(true)
        const warning = asked && res.model_honored === false ? modelNotApplied(res.session || 'session', asked) : null
        notify(warning ?? `Session ${res.session || 'session'} started`)
        request.refresh?.()
        if (warning) {
          setNotApplied(warning)
          setBusy(false)
          return
        }
        onClose()
      })
      .catch(err => {
        setSent(null)
        const text = toShelfError(err).message || 'The session was not started.'
        if (resultUnknown(err)) {
          // not known whether it started: no retry is offered, and Start on its machine is off
          // until the user chooses Start anyway, offered once the start's time ran out and the
          // machine read CAO after it, on its own clock (`starts.ts`)
          notify(text)
          request.refresh?.()
          onClose()
          return
        }
        // the page notice says it too: a change of the route meanwhile resets the form, and its error
        setError(text)
        notify(text)
        setSpent(true)
      })
      .finally(() => {
        pending.current = false
        setBusy(false)
      })
  }

  if (notApplied) {
    // the session has started: nothing here can start it a second time
    return (
      <Dialog open={true} onOpenChange={(open: boolean) => { if (!open) onClose() }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Start a session</DialogTitle>
          </DialogHeader>
          {/* a caution, not an error: the session started; CAO did not apply the model */}
          <div className="cs-dlg">
            <div className="cs-notice" data-tone="warn" role="status">
              {notApplied}
            </div>
          </div>
          <DialogFooter>
            <Button onClick={onClose}>Close</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    )
  }

  return (
    <Dialog
      open={true}
      onOpenChange={(open: boolean) => {
        if (!open && !busy && !sent && !dirty) onClose()
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Start a session</DialogTitle>
          <DialogDescription>Nothing is sent until you press Start.</DialogDescription>
        </DialogHeader>
        <form className="cs-dlg" id={`${id}-f`} onSubmit={start}>
          {machines ? (
            <>
              <label className="cs-field" htmlFor={`${id}-h`}>
                Machine
              </label>
              <select
                id={`${id}-h`}
                className="cs-select"
                value={machineId}
                disabled={locked}
                onChange={(e: React.ChangeEvent<HTMLSelectElement>) => chooseMachine(e.target.value)}
              >
                {machine ? null : (
                  <option value={machineId} disabled>{machineId ? MACHINE_TEXT.cannotStart : MACHINE_TEXT.chooseMachine}</option>
                )}
                {machines.filter(m => m.ready).map(m => <option key={m.id} value={m.id}>{m.label}</option>)}
              </select>
            </>
          ) : null}
          <label className="cs-field" htmlFor={`${id}-p`}>
            Profile
          </label>
          <select
            id={`${id}-p`}
            className="cs-select"
            value={profile}
            disabled={locked || !profiles || profiles.length === 0}
            onChange={(e: React.ChangeEvent<HTMLSelectElement>) => { if (e.target.value) edit(setProfile)(e.target.value) }}
          >
            {/* no machine chosen: no profiles are read, so none are offered */}
            {profiles === null && formApi ? <option value="">Loading profiles...</option> : null}
            {profiles && profiles.length === 0 ? <option value="">No profiles found</option> : null}
            {(profiles || []).map(p => (
              <option key={p.name} value={p.name}>
                {p.name}
              </option>
            ))}
          </select>
          {chosenProfile && chosenProfile.description ? <small className="cs-help">{chosenProfile.description}</small> : null}
          <label className="cs-field" htmlFor={`${id}-v`}>
            Provider (optional)
          </label>
          <Input
            id={`${id}-v`}
            className="cs-input"
            value={provider}
            disabled={locked}
            placeholder={(chosenProfile && chosenProfile.provider) || 'profile default'}
            onChange={(e: React.ChangeEvent<HTMLInputElement>) => edit(setProvider)(e.target.value)}
          />
          <label className="cs-field" htmlFor={`${id}-d`}>
            Working directory (required)
          </label>
          <Input
            id={`${id}-d`}
            className="cs-input"
            value={cwd}
            required
            disabled={locked}
            placeholder={machine ? directoryOn(machine.label) : 'Working directory'}
            onChange={(e: React.ChangeEvent<HTMLInputElement>) => edit(setCwd)(e.target.value)}
          />
          <label className="cs-field" htmlFor={`${id}-m`}>
            First message (optional)
          </label>
          <Textarea
            id={`${id}-m`}
            className="cs-textarea"
            rows={3}
            maxLength={8000}
            value={message}
            disabled={locked}
            onChange={(e: React.ChangeEvent<HTMLTextAreaElement>) => edit(setMessage)(e.target.value)}
          />
          <label className="cs-field" htmlFor={`${id}-n`}>
            Session name (optional)
          </label>
          <Input
            id={`${id}-n`}
            className="cs-input"
            value={name}
            disabled={locked}
            onChange={(e: React.ChangeEvent<HTMLInputElement>) => edit(setName)(e.target.value)}
            aria-invalid={nameBad}
            aria-describedby={nameBad ? `${id}-ne` : undefined}
          />
          {nameBad ? (
            <small id={`${id}-ne`} className="cs-bad" role="alert">
              Letters, digits, dash and underscore only, starting with a letter or digit, up to 59 characters.
            </small>
          ) : null}
          <label className="cs-field" htmlFor={`${id}-o`}>
            Model (optional)
          </label>
          <Input
            id={`${id}-o`}
            className="cs-input"
            value={model}
            disabled={locked}
            onChange={(e: React.ChangeEvent<HTMLInputElement>) => edit(setModel)(e.target.value)}
            aria-invalid={!!modelBad}
            aria-describedby={modelBad ? `${id}-oe` : undefined}
          />
          <small className="cs-help">Leave empty to use the profile&apos;s model, or the provider&apos;s default.</small>
          {modelBad ? (
            <small id={`${id}-oe`} className="cs-bad" role="alert">
              {modelBad}
            </small>
          ) : null}
          <ErrorNotice className="cs-gap" message={error} />
          {moved ? <ErrorNotice message={moved} /> : null}
          {!moved && focusUnknown?.() ? <ErrorNotice message={MACHINE_TEXT.startFocusUnknown} /> : null}
        </form>
        <DialogFooter>
          <Button type="button" variant="outline" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          {/* the form's submit button (Copilot 5116296635): its one path is the form's onSubmit, so
              a click sends one wait lookup and one Start, as Enter in a field does */}
          <Button type="submit" form={`${id}-f`} disabled={busy || !canStart}>
            {busy ? 'Starting...' : 'Start'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
