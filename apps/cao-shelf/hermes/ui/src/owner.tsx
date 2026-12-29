import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { MACHINE_TEXT, machineNotice } from './shared/machines'
import { loadTiers, TIER_KEY, type TierKey, type TierVisibility } from 'shelf-core-ui/logic/shelf'
import type { Session, ShelfResponse } from 'shelf-core-ui/types'
import { messageOf } from './api'
import { ShelfContext } from './context'
import { routeKey } from './machines'
import type { Machines } from './useMachines'
import { StopDialog, StopPlanning } from './components/StopDialog'

/** A Stop pressed on a card: the route it was pressed on (`key`; `label` names its machine, '' on
 *  the one-machine page), that route's adapter and the session as they were then. */
export interface StopRequest {
  key: string
  label: string
  api: ShelfApi
  session: Session
  /** Why its Stop is off once its route is not on the page (default: not reachable). */
  gone?: string
}

/** The page's one Stop operation, from the moment Stop is pressed: its plan is null while it is
 *  read (the pending operation shows, with a Cancel that ends it), then the dialog shows. Nothing in
 *  it follows the card, the section, the page kind or the roster afterwards, and no other Stop
 *  replaces it before it ends. */
export interface StopOperation extends StopRequest {
  id: number
  plan: Record<string, unknown> | null
}

/** What the page owner holds. It is mounted around the page and never unmounts while the page is
 *  open, so what it holds outlives any card, machine section or page kind. */
export interface PageOwnerValue {
  /** The page's notice line, and the one way to set it. */
  notice: string
  announce: (msg: string) => void
  /** Why each machine route's actions are off now (null: on), by route key. A route that is not on
   *  the page (it left the roster, or the focus moved to another route) has no entry: off. */
  reasons: Readonly<Record<string, string | null>>
  /** A machine section tells its view's reason (undefined: the section is gone). */
  report: (key: string, reason: string | null | undefined) => void
  /** True while a dialog is open: the page keeps its kind (one machine or several). */
  holding: boolean
  /** Taken by a dialog while it is open; gives back the release. */
  hold: () => () => void
  /** Starts the page's Stop operation: reads its plan, then shows its dialog, owned here. False
   *  (and nothing is read) while another is planned or open: one Stop at a time. */
  beginStop: (req: StopRequest) => boolean
  /** While a Stop operation is planned (`planning`) or open (`open`), the other Stop buttons are
   *  off and say which; null when there is none. */
  stopping: 'planning' | 'open' | null
  /** The tiers the page shows (#2036's tier toggles): one choice, stored as before, for the
   *  one-machine page and every machine section. */
  tiers: TierVisibility
  toggleTier: (k: TierKey) => void
  /** The open drawers and panels (a session's History, All history), by route and name: see
   *  `usePanel`. */
  panels: ReadonlySet<string>
  setPanel: (key: string, open: boolean) => void
  /** The machines as last read (set by the page on each render; null: none read). Asked at each
   *  call, so a call kept by an operation sees the roster of now, whatever the page kind. */
  roster: () => Machines
  setRoster: (machines: Machines) => void
  /** Where a kept call of a route may still go (Copilot 5064422070, 5064659278): the page is still
   *  open and the current roster has that route, ready. An operation that outlives its page kind
   *  (a Stop whose plan comes after a switch) keeps working on an unchanged route, and nothing is
   *  called once the whole page is closed. */
  onRoster: (key: string) => boolean
  /** What is typed in the cards (an Ask, an Answer and the prompt it was written for), by route,
   *  CAO address, session and slot: see `useDraft`. */
  drafts: ReadonlyMap<string, Draft>
  /** `update` gets the draft now and the drafts now (to compare with another of the same card). */
  setDraft: (key: string, at: Omit<Draft, 'value'>, update: (prev: string, all: ReadonlyMap<string, Draft>) => string) => void
  /** A read of route `route` at CAO address `base` shows the session slots `live`: the drafts of
   *  that route it does not show, or of another address, end (`useKeepDrafts`). */
  keepDrafts: (route: string, base: string, live: ReadonlySet<string>) => void
  /** The Asks on their way, by machine, session and conductor (`askKey`): a card that mounts again
   *  while one is (the other page kind) offers no second Ask. Each ends when its call settles. */
  asking: ReadonlySet<string>
  setAsking: (key: string, on: boolean) => void
  /** The drafts, the open drawers and panels and the Stop operation held under route `from` are
   *  held under `to` now, once (the one-machine page learns the key of the route its cards were read
   *  from: `restScope`; it reports its reason under `to` itself). */
  moveScope: (from: string, to: string) => void
}

/** A value typed in a card that the page owner holds (`useDraft`): the route and CAO address of
 *  its card, its session, and what in the card it is for (`askSlot`, `answerSlot`). */
interface Draft {
  route: string
  base: string
  session: string
  slot: string
  value: string
}

const PageOwnerContext = createContext<PageOwnerValue | null>(null)

/** The page owner, or null outside it (a component rendered alone). */
export function usePageOwner(): PageOwnerValue | null {
  return useContext(PageOwnerContext)
}

/** The page owner; the machines page is always rendered inside it. */
export function useOwner(): PageOwnerValue {
  const owner = useContext(PageOwnerContext)
  if (!owner) throw new Error('PageOwner missing')
  return owner
}

/** Call in a dialog: while it is open, the page does not switch between one machine and several. */
export function useHoldPage(): void {
  const hold = useContext(PageOwnerContext)?.hold
  useEffect(() => (hold ? hold() : undefined), [hold])
}

/** The machine section a component is in (none on the one-machine page): its route key and label. */
export interface SectionValue {
  key: string
  label: string
}

export const SectionContext = createContext<SectionValue | null>(null)

/** Where a card's Stop is held by the page owner: the route key and label of its Stop operation.
 *  The Stop uses the card's own adapter, as every call of the card does: a machine section's, or on
 *  the one-machine page the adapter pinned to the route the cards were read from. None (a Desktop
 *  without the multi-machine door): the card keeps its own Stop dialog, as on main. */
export interface StopScope {
  key: string
  label: string
  gone?: string
}

export const StopScopeContext = createContext<StopScope | null>(null)

/** The route the drawers and panels below it read from: a machine section's route key, or, on the
 *  one-machine page, the key of the route its shelf read went to (`readKey`; Copilot 5065031496),
 *  as its Stop and its cards' calls are; until the roster names that route, the read's own
 *  connection and profile (`restScope` in App.tsx), moved to the key when it is known ('' when the
 *  page does not know where the read went). */
export const PanelScopeContext = createContext('')

/** The scope of the cards of one CAO address below the current one: a session's History drawer is
 *  the drawer of that CAO's session, so after the address changes (Settings) the old one is closed
 *  with the old card, as it was before the owner held it. Under no known route it stays ''. */
export function CaoScope({ base, children }: { base: string; children: ReactNode }) {
  const outer = useContext(PanelScopeContext)
  // and of what is typed in them (`useDraft`): the drafts of another address are not shown here
  const drafts = useMemo(() => (outer ? { route: outer, base } : null), [outer, base])
  return (
    <PanelScopeContext.Provider value={outer ? `${outer}\n${base}` : ''}>
      <DraftScopeContext.Provider value={drafts}>{children}</DraftScopeContext.Provider>
    </PanelScopeContext.Provider>
  )
}

/** Whether a drawer or panel (`id`, for example `history\npay`) is open, and its toggle. Under a
 *  known route it is held by the page owner, so a poll that moves its card to another tier, a change
 *  of the roster, or a switch between one machine and several on the same route does not close it.
 *  Under no known route (a Desktop without the multi-machine door, or no focused agent) it is the
 *  component's own state, as before the owner. `at`: the route, for a component that provides it
 *  (the one-machine page), in place of the one around it. */
export function usePanel(id: string, at?: string): [boolean, () => void] {
  const owner = useContext(PageOwnerContext)
  const around = useContext(PanelScopeContext)
  const scope = at ?? around
  const held = owner !== null && scope !== ''
  const key = `${scope}\n${id}`
  const [own, setOwn] = useState(false)
  const open = held ? owner.panels.has(key) : own
  const setPanel = held ? owner.setPanel : null
  const toggle = useCallback(() => {
    if (setPanel) setPanel(key, !open)
    else setOwn(v => !v)
  }, [setPanel, key, open])
  return [open, toggle]
}

/** Where the cards below keep what is typed in them: the route and CAO address of `CaoScope`; null
 *  under no known route. */
const DraftScopeContext = createContext<{ route: string; base: string } | null>(null)

/** The slot of a card's Ask box (its conductor) and of an Answer box (its waiting terminal). */
export const askSlot = (conductor: string) => JSON.stringify(['ask', conductor])
export const answerSlot = (terminal: string) => JSON.stringify(['answer', terminal])
const liveKey = (session: string, slot: string) => JSON.stringify([session, slot])

/** An update of a draft: from the draft now; `peer` reads another draft (`name`) of the same card
 *  as it is now, under a known route (undefined: the card's own state, which only it knows). */
export type DraftUpdate = (prev: string, peer?: (name: string) => string) => string

/** A text typed in a card (`name`) for `slot` of `session`, and its setter (a text or an update).
 *  Under a known route it is held by the page owner, as a drawer is (`usePanel`): the card of the
 *  same route, CAO address and session shows it after a switch between one machine and several. It
 *  ends when it is set back to '', or when a read of its route no longer shows its session
 *  with that slot (`useKeepDrafts`): a session that went away, an Answer box whose terminal no
 *  longer waits. Under no known route (a Desktop without the multi-machine door, or no focused
 *  agent): the component's own state, as before the owner. */
export function useDraft(session: string, slot: string, name: string): [string, (update: string | DraftUpdate) => void] {
  const owner = useContext(PageOwnerContext)
  const scope = useContext(DraftScopeContext)
  const [own, setOwn] = useState('')
  const setDraft = scope ? owner?.setDraft : undefined
  const route = scope?.route ?? ''
  const base = scope?.base ?? ''
  const key = JSON.stringify([route, base, session, slot, name])
  const set = useCallback((update: string | DraftUpdate) => {
    if (!setDraft) {
      setOwn(prev => (typeof update === 'function' ? update(prev) : update))
      return
    }
    // a call that comes after its box went away (a reply after a switch) still sees the drafts now
    const peer = (all: ReadonlyMap<string, Draft>) => (other: string) =>
      all.get(JSON.stringify([route, base, session, slot, other]))?.value ?? ''
    setDraft(key, { route, base, session, slot }, (prev, all) => (typeof update === 'function' ? update(prev, peer(all)) : update))
  }, [setDraft, key, route, base, session, slot])
  return [setDraft ? (owner!.drafts.get(key)?.value ?? '') : own, set]
}

/** Call where a read of route `route` shows its cards (`shelf`; null: it shows none now, and nothing
 *  ends): the drafts of that route the read does not show end, as a card's own state did when the
 *  card went away. A session in a hidden tier is still shown by the read. */
export function useKeepDrafts(route: string | null, shelf: ShelfResponse | null): void {
  const keep = useContext(PageOwnerContext)?.keepDrafts
  useEffect(() => {
    if (!keep || !route || !shelf) return
    const live = new Set<string>()
    for (const s of shelf.sessions || []) {
      if (s.conductor) live.add(liveKey(s.name, askSlot(s.conductor.id)))
      for (const t of [s.conductor, ...(s.helpers || [])]) {
        if (t && t.status === 'waiting_user_answer') live.add(liveKey(s.name, answerSlot(t.id)))
      }
    }
    keep(route, shelf.cao?.base_url ?? '', live)
  }, [keep, route, shelf])
}

/** The key of an Ask on its way: the machine of the card's adapter (`machineOf`), its session and
 *  conductor. */
export const askKey = (machine: string, session: string, conductor: string) => JSON.stringify([machine, session, conductor])

/** Why a route's actions are off now, from the owner's reasons; a route not on the page is off
 *  (`gone`, by default: not reachable). */
export function reasonOf(reasons: Readonly<Record<string, string | null>>, key: string, gone?: string): string | null {
  return key in reasons ? reasons[key] : (gone ?? `${MACHINE_TEXT.unreachable}.`)
}

export function PageOwner({ children }: { children: ReactNode }) {
  const [notice, setNotice] = useState('')
  const [reasons, setReasons] = useState<Record<string, string | null>>({})
  const [holds, setHolds] = useState(0)
  const [stop, setStop] = useState<StopOperation | null>(null)
  // the operation now, read by `beginStop` and the plan's answer (a state update is not seen yet)
  const current = useRef<StopOperation | null>(null)
  const ops = useRef(0)
  const [tiers, setTiers] = useState<TierVisibility>(loadTiers)
  const [panels, setPanels] = useState<ReadonlySet<string>>(() => new Set())
  const [drafts, setDrafts] = useState<ReadonlyMap<string, Draft>>(() => new Map())
  const [pendingAsks, setPendingAsks] = useState<ReadonlySet<string>>(() => new Set())
  const machines = useRef<Machines>(undefined)
  const roster = useCallback(() => machines.current, [])
  const setRoster = useCallback((m: Machines) => { machines.current = m }, [])
  const open = useRef(true)
  useEffect(() => {
    open.current = true
    return () => { open.current = false }
  }, [])
  const onRoster = useCallback((key: string) =>
    open.current && (machines.current ?? []).some(m => routeKey(m) === key && m.reach === 'ready'), [])

  const toggleTier = useCallback((k: TierKey) =>
    setTiers(t => {
      const next = { ...t, [k]: !t[k] }
      try {
        localStorage.setItem(TIER_KEY, JSON.stringify(next))
      } catch {
        /* storage unavailable: the choice lasts for this page view */
      }
      return next
    }), [])

  const setPanel = useCallback((key: string, open: boolean) =>
    setPanels(prev => {
      if (prev.has(key) === open) return prev
      const next = new Set(prev)
      if (open) next.add(key)
      else next.delete(key)
      return next
    }), [])

  const setDraft = useCallback((key: string, at: Omit<Draft, 'value'>, update: (prev: string, all: ReadonlyMap<string, Draft>) => string) =>
    setDrafts(prev => {
      const was = prev.get(key)?.value ?? ''
      const value = update(was, prev)
      if (value === was) return prev
      const next = new Map(prev)
      if (value === '') next.delete(key)
      else next.set(key, { ...at, value })
      return next
    }), [])

  const keepDrafts = useCallback((route: string, base: string, live: ReadonlySet<string>) =>
    setDrafts(prev => {
      let next: Map<string, Draft> | null = null
      for (const [key, d] of prev) {
        if (d.route !== route || (d.base === base && live.has(liveKey(d.session, d.slot)))) continue
        next ??= new Map(prev)
        next.delete(key)
      }
      return next ?? prev
    }), [])

  const setAsking = useCallback((key: string, on: boolean) =>
    setPendingAsks(prev => {
      if (prev.has(key) === on) return prev
      const next = new Set(prev)
      if (on) next.add(key)
      else next.delete(key)
      return next
    }), [])

  const report = useCallback((key: string, reason: string | null | undefined) => {
    setReasons(prev => {
      if (reason === undefined) {
        if (!(key in prev)) return prev
        const next = { ...prev }
        delete next[key]
        return next
      }
      return key in prev && prev[key] === reason ? prev : { ...prev, [key]: reason }
    })
  }, [])

  const hold = useCallback(() => {
    setHolds(n => n + 1)
    let done = false
    return () => {
      if (done) return
      done = true
      setHolds(n => n - 1)
    }
  }, [])

  const setOp = useCallback((op: StopOperation | null) => {
    current.current = op
    setStop(op)
  }, [])

  const beginStop = useCallback((req: StopRequest) => {
    if (current.current) return false
    const op: StopOperation = { ...req, id: ++ops.current, plan: null }
    setOp(op)
    req.api.stopPlan({ scope: 'named', sessions: [req.session.name] })
      .then(res => {
        if (current.current?.id === op.id) setOp({ ...op, plan: res as unknown as Record<string, unknown> })
      })
      .catch(err => {
        if (current.current?.id !== op.id) return
        setOp(null)
        const msg = messageOf(err)
        setNotice(req.label ? machineNotice(req.label, msg) : msg)
      })
    return true
  }, [setOp])
  const closeStop = useCallback(() => setOp(null), [setOp])

  const moveScope = useCallback((from: string, to: string) => {
    // the Stop operation of that route stays open and on (the same operation: its dialog stays)
    if (current.current?.key === from) setOp({ ...current.current, key: to })
    setPanels(prev => {
      const held = [...prev].filter(k => k.startsWith(`${from}\n`))
      if (!held.length) return prev
      const next = new Set(prev)
      for (const k of held) {
        next.delete(k)
        next.add(`${to}${k.slice(from.length)}`)
      }
      return next
    })
    setDrafts(prev => {
      if (![...prev.values()].some(d => d.route === from)) return prev
      // what is already held under `to` stays: a move never writes over a newer text
      const next = new Map<string, Draft>([...prev].filter(([, d]) => d.route !== from))
      for (const [key, d] of prev) {
        if (d.route !== from) continue
        const [, ...rest] = JSON.parse(key) as unknown[]
        const moved = JSON.stringify([to, ...rest])
        if (!next.has(moved)) next.set(moved, { ...d, route: to })
      }
      return next
    })
  }, [setOp])

  const value = useMemo<PageOwnerValue>(() => ({
    notice,
    announce: setNotice,
    reasons,
    report,
    holding: holds > 0,
    hold,
    beginStop,
    stopping: stop === null ? null : stop.plan === null ? 'planning' : 'open',
    tiers,
    toggleTier,
    panels,
    setPanel,
    roster,
    setRoster,
    onRoster,
    drafts,
    setDraft,
    keepDrafts,
    asking: pendingAsks,
    setAsking,
    moveScope,
  }), [notice, reasons, report, holds, hold, beginStop, stop, tiers, toggleTier, panels, setPanel, roster, setRoster, onRoster, drafts, setDraft, keepDrafts, pendingAsks, setAsking, moveScope])

  // the Stop dialog's own context: the route's adapter it opened with, and nothing that follows
  // the section (the dialog reads only `api`; its Stop button follows `reasons` below)
  const stopApi = stop?.api ?? null
  const stopCtx = useMemo(() => (stopApi ? {
    api: stopApi,
    disabledReason: null,
    reasonId: undefined,
    announce: setNotice,
    refresh: () => {},
    now: new Date().toISOString(),
  } : null), [stopApi])
  const stopLabel = stop?.label ?? ''
  const stopNotice = useCallback((msg: string) => setNotice(stopLabel ? machineNotice(stopLabel, msg) : msg), [stopLabel])

  return (
    <PageOwnerContext.Provider value={value}>
      {children}
      {/* a plan still being read: the operation shows, and Cancel ends it (its late answer is
          dropped by the operation id). It does not hold the page kind: the plan comes to the owner. */}
      {stop && !stop.plan ? <StopPlanning key={stop.id} session={stop.session} onCancel={closeStop} /> : null}
      {stop && stop.plan && stopCtx ? (
        <ShelfContext.Provider value={stopCtx}>
          <StopDialog
            key={stop.id}
            session={stop.session}
            plan={stop.plan}
            off={reasonOf(reasons, stop.key, stop.gone)}
            onClose={closeStop}
            onNotice={stopNotice}
          />
        </ShelfContext.Provider>
      ) : null}
    </PageOwnerContext.Provider>
  )
}
