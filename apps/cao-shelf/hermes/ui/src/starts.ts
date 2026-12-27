import { useSyncExternalStore } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { MACHINE_TEXT } from 'shelf-core-ui/logic/machines'
import { RPC_TIMEOUT_MS, resultUnknown } from './rpc'

/** The page's record of its Starts, by machine (Copilot 5064659182, 5064659197). It is module
 *  state of the page bundle, so it lives while the plugin is loaded: navigation, reopening the
 *  page and a change of page kind keep it. Hermes evaluates each load of the plugin as a new
 *  module and calls `register` once on it (desktop `contrib/runtime-loader.ts`), so `clearStarts`
 *  there starts a load with none.
 *
 *  One rule: Start on a route is off while a Start that is not resolved (in flight, or its outcome
 *  is not known) may have gone to its CAO, and no read of that CAO shows it as it was after that
 *  Start's expiry. A known outcome (it started, or a known failure) resolves it. Profiles on one
 *  machine can each have their own CAO (`cao_url`; Copilot 5065031533), so a Start is recorded with
 *  the CAO its route's backend last said it reads (`cao.base_url`, by machine), and only a complete
 *  read of that CAO on that machine resolves it. A route is a machine (its connection) and a
 *  profile. When the page cannot know the CAO (no read of the route yet, or a route with no profile
 *  the SDK tells), the Start holds every route of its machine, and only a read through its own
 *  route resolves it. Times are the page's monotonic clock. */
interface Start {
  connection: string
  /** The route it was sent on (`routeOf`). */
  route: string
  /** The CAO it went to, as its route's backend last said; null when the page did not know it. */
  endpoint: string | null
  sent: number
  /** Null while in flight; once its outcome is not known, the time after which it does nothing. */
  expiry: number | null
  /** A read of its CAO came after its expiry and did not show it (not complete, or not fresh):
   *  the user can end the hold after checking the shelf (`startAnyway`; pr-review F2). */
  unread: boolean
}

let starts: Start[] = []
/** Each route's CAO, as its backend last said (only for a route that names its profile). */
let endpoints = new Map<string, string>()
let version = 0
const listeners = new Set<() => void>()
const clock = () => performance.now()

const routeOf = (connection: string, profile: string | null) => JSON.stringify([connection, profile])
const endpointOf = (connection: string, profile: string | null) =>
  (profile === null ? undefined : endpoints.get(routeOf(connection, profile)))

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
  const entry: Start = {
    connection,
    route: routeOf(connection, profile),
    endpoint: endpointOf(connection, profile) ?? null,
    sent: clock(),
    expiry: null,
    unread: false,
  }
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

/** A full read through the route of `profile` on machine `connection`, sent at `sent`: it names the
 *  route's CAO (`cao.base_url`), and its answer shows that CAO as it was at least at `sent` less the
 *  age of the backend's snapshot (`snapshot_age_seconds`, whole seconds, so one more). A read that
 *  does not show CAO (stale, unreachable, no age) shows nothing; nor does one that may leave a
 *  session out (`complete` not true; Copilot 5064862690, 5065031433). Resolves each not-known Start
 *  that went to that CAO (or, its CAO not known, through that route) whose expiry is before then.
 *  Such a Start that this read came after the expiry of, but could not resolve, is marked unread. */
export function readOn(connection: string, sent: number, shelf: unknown, profile: string | null = null): void {
  const s = (shelf && typeof shelf === 'object' ? shelf : {}) as {
    stale_snapshot?: unknown
    cao?: { reachable?: unknown; base_url?: unknown }
    snapshot_age_seconds?: unknown
    complete?: unknown
  }
  const base = typeof s.cao?.base_url === 'string' ? s.cao.base_url : null
  const route = routeOf(connection, profile)
  if (base !== null && profile !== null) endpoints.set(route, base)
  const of = (x: Start) => x.connection === connection && x.expiry !== null
    && (x.endpoint !== null ? x.endpoint === base : x.route === route)
  const age = s.snapshot_age_seconds
  if (s.stale_snapshot !== false || s.cao?.reachable !== true || s.complete !== true
    || typeof age !== 'number' || !Number.isFinite(age)) {
    const late = starts.filter(x => of(x) && !x.unread && sent >= x.expiry!)
    if (late.length === 0) return
    late.forEach(x => { x.unread = true })
    changed()
    return
  }
  const shows = sent - (Math.max(age, 0) + 1) * 1000
  const left = starts.filter(x => !(of(x) && x.expiry! <= shows))
  if (left.length === starts.length) return
  starts = left
  changed()
}

/** `api`, whose Starts are recorded for the route of `profile` on machine `connection`, and whose
 *  full reads resolve them. No connection (the page cannot tell it): `api`. A Desktop without the
 *  multi-machine door gives the one-machine page's own key (`App.tsx` `LOCAL`). */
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

/** The Starts that hold the route of `profile` on machine `connection`: those that may have gone to
 *  its CAO (the same CAO, or one the page does not know on either side). A connection the page
 *  cannot tell is held by every Start. */
function holding(connection: string | null, profile: string | null): Start[] {
  if (connection === null) return starts
  const mine = endpointOf(connection, profile)
  return starts.filter(x => x.connection === connection
    && (mine === undefined || x.endpoint === null || x.endpoint === mine))
}

/** Why Start on that route is off (see above), or null when it is on: it waits for its Start's
 *  time to run out and a read after it (`startHeld`), or that time ran out and the read of its CAO
 *  since was not complete (`startIncomplete`: the user can check the shelf, then `startAnyway`). */
export function heldReason(connection: string | null, profile: string | null = null): string | null {
  const held = holding(connection, profile)
  if (held.length === 0) return null
  return held.every(x => x.unread) ? MACHINE_TEXT.startIncomplete : MACHINE_TEXT.startHeld
}

/** True while Start on that route is off. */
export function startHeld(connection: string | null, profile: string | null = null): boolean {
  return heldReason(connection, profile) !== null
}

/** The user checked the shelf and starts anyway (pr-review F2): the holds of that route whose time
 *  ran out and whose read since was not complete end. A Start in flight, or one whose time has not
 *  run out, still holds. */
export function startAnyway(connection: string, profile: string | null = null): void {
  const ended = new Set(holding(connection, profile).filter(x => x.unread))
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
  endpoints = new Map()
  changed()
}
