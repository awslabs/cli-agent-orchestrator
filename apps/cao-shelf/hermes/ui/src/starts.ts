import { useSyncExternalStore } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { MACHINE_TEXT } from './shared/machines'
import { RPC_TIMEOUT_MS, resultUnknown } from './rpc'

/** The page's record of its Starts, by machine (Copilot 5064659182, 5064659197). It is module
 *  state of the page bundle, so it lives while the plugin is loaded: navigation, reopening the
 *  page and a change of page kind keep it. Hermes evaluates each load of the plugin as a new
 *  module and calls `register` once on it (desktop `contrib/runtime-loader.ts`), so `clearStarts`
 *  there starts a load with none.
 *
 *  One rule (Copilot 5065350369, 5065350396, 5065350435): a Start that is not resolved (in flight,
 *  or its outcome is not known) holds Start on its whole machine, every profile of it: the page
 *  cannot tell which CAO a route's backend sends a Start to (its settings can change before a read
 *  says, and two addresses can be one CAO), so it does not try. A Start is recorded with the route
 *  it went to: its machine (connection) and its profile, null when the page did not know it. A
 *  known outcome (it started, or a known failure) resolves it. A complete read of that same route
 *  whose snapshot was taken after the Start's expiry resolves it; no other read does (a Start whose
 *  profile was not known has no such route). After its expiry, a read that cannot resolve it (one
 *  of its route that is not complete, or a complete one of its machine through another route) lets
 *  the user end it (`startAnyway`). Times are the page's monotonic clock. */
interface Start {
  connection: string
  /** The profile of the route it was sent on; null when the page did not know it. */
  profile: string | null
  sent: number
  /** Null while in flight; once its outcome is not known, the time after which it does nothing. */
  expiry: number | null
  /** A read came after its expiry that could not end it (its route's read was not complete, or a
   *  complete read of its machine came through another route): the user can end the hold after
   *  checking the shelf (`startAnyway`; pr-review F2). */
  unread: boolean
}

let starts: Start[] = []
let version = 0
const listeners = new Set<() => void>()
const clock = () => performance.now()

function changed(): void {
  version += 1
  listeners.forEach(fn => fn())
}

/** The time a Start sent at `sent` and settled now does nothing after: the page's deadline of an
 *  RPC Start (its backend refuses it after its `expires_at`, which comes before that), or now when
 *  its answer came later (a REST Start answers once its backend is done). */
const expiryOf = (sent: number) => Math.max(clock(), sent + RPC_TIMEOUT_MS.start)

/** Sends `start` as a Start on the route of `profile` on machine `connection`, recorded until its
 *  outcome is known. */
export function startOn<T>(connection: string, start: () => Promise<T>, profile: string | null = null): Promise<T> {
  const entry: Start = { connection, profile, sent: clock(), expiry: null, unread: false }
  starts = [...starts, entry]
  changed()
  const settle = (unknown: boolean) => {
    if (unknown) entry.expiry = expiryOf(entry.sent)
    else starts = starts.filter(s => s !== entry)
    changed()
  }
  let sent: Promise<T>
  try {
    sent = start()
  } catch (e) {
    settle(false)
    throw e
  }
  return sent.then(
    res => { settle(false); return res },
    err => { settle(resultUnknown(err)); throw err },
  )
}

/** A full read through the route of `profile` on machine `connection`, sent at `sent`: its answer
 *  shows that route's CAO as it was at least at `sent` less the age of the backend's snapshot
 *  (`snapshot_age_seconds`, whole seconds, so one more). A read that does not show CAO (stale,
 *  unreachable, no age) shows nothing; nor does one that may leave a session out (`complete` not
 *  true; Copilot 5064862690, 5065031433). A complete one resolves each not-known Start of that
 *  route whose expiry is before then, and marks unread each other such Start of that machine (another
 *  profile's, or one whose profile was not known; a read with no profile is of no Start's route).
 *  One that is not complete marks unread each not-known Start of that route whose expiry it was sent
 *  after. */
export function readOn(connection: string, sent: number, shelf: unknown, profile: string | null = null): void {
  const s = (shelf && typeof shelf === 'object' ? shelf : {}) as {
    stale_snapshot?: unknown
    cao?: { reachable?: unknown }
    snapshot_age_seconds?: unknown
    complete?: unknown
  }
  const settled = (x: Start) => x.connection === connection && x.expiry !== null
  const mine = (x: Start) => settled(x) && profile !== null && x.profile === profile
  const age = s.snapshot_age_seconds
  if (s.stale_snapshot !== false || s.cao?.reachable !== true || s.complete !== true
    || typeof age !== 'number' || !Number.isFinite(age)) {
    const late = starts.filter(x => mine(x) && !x.unread && sent >= x.expiry!)
    if (late.length === 0) return
    late.forEach(x => { x.unread = true })
    changed()
    return
  }
  const shows = sent - (Math.max(age, 0) + 1) * 1000
  const left = starts.filter(x => !(mine(x) && x.expiry! <= shows))
  const others = left.filter(x => settled(x) && !x.unread && x.expiry! <= shows)
  if (left.length === starts.length && others.length === 0) return
  starts = left
  others.forEach(x => { x.unread = true })
  changed()
}

/** `api`, whose Starts are recorded for the route of `profile` on machine `connection`, and whose
 *  full reads count for them. No connection (the page cannot tell it): `api`. A Desktop without
 *  the multi-machine door gives the one-machine page's own key (`App.tsx` `LOCAL`). */
export function onMachine(api: ShelfApi, connection: string | null, profile: string | null = null): ShelfApi {
  if (connection === null) return api
  return {
    ...api,
    start: body => startOn(connection, () => api.start(body), profile),
    shelf: since => {
      const sent = clock()
      return api.shelf(since).then(r => {
        readOn(connection, sent, r, profile)
        return r
      })
    },
  }
}

/** The Starts that hold machine `connection`: all of its own. A connection the page cannot tell is
 *  held by every Start. */
const holding = (connection: string | null): Start[] =>
  (connection === null ? starts : starts.filter(x => x.connection === connection))

/** Why Start on that machine is off (see above), or null when it is on: it waits for its Start's
 *  time to run out and a read after it (`startHeld`), or no read can end it (`startIncomplete`: the
 *  user can check the shelf, then `startAnyway`). */
export function heldReason(connection: string | null): string | null {
  const held = holding(connection)
  if (held.length === 0) return null
  return held.every(x => x.unread) ? MACHINE_TEXT.startIncomplete : MACHINE_TEXT.startHeld
}

/** True while Start on that machine is off. */
export function startHeld(connection: string | null): boolean {
  return heldReason(connection) !== null
}

/** The user checked the shelf and starts anyway (pr-review F2): the holds of that machine that no
 *  read can end (`unread`) end. A Start in flight, or one whose time has not run out, still holds. */
export function startAnyway(connection: string): void {
  const ended = new Set(holding(connection).filter(x => x.unread))
  if (ended.size === 0) return
  starts = starts.filter(x => !ended.has(x))
  changed()
}

/** Calls `fn` on each change of the record; gives back the end of that. */
export function subscribeStarts(fn: () => void): () => void {
  listeners.add(fn)
  return () => { listeners.delete(fn) }
}

const current = () => version

/** Renders again when the record changes; the caller then asks `startHeld`. */
export function useStarts(): number {
  return useSyncExternalStore(subscribeStarts, current)
}

/** A new load of the plugin starts with no Starts (`register`). */
export function clearStarts(): void {
  starts = []
  changed()
}
