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
 *  One rule: a Start that is not resolved (in flight, or its outcome is not known) holds Start on
 *  its whole machine, every profile of it. A known outcome (it started, or a known failure)
 *  resolves it at once. No read ends it: CAO cannot say that a Start is over, and the page cannot
 *  tell which CAO a route's backend sent it to (Copilot 5065350369, 5065350396, 5065350435,
 *  5065814993). Once its time ran out (its expiry), a read of its machine that reached CAO and
 *  finished after the expiry, of any route, lets the user end it after checking the shelf
 *  (`startAnyway`; pr-review F2). Times are the page's monotonic clock. */
interface Start {
  connection: string
  sent: number
  /** Null while in flight; once its outcome is not known, the time after which it does nothing. */
  expiry: number | null
  /** A read of its machine that reached CAO finished after its expiry: the user can end the hold
   *  after checking the shelf (`startAnyway`). */
  read: boolean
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

/** Sends `start` as a Start on machine `connection`, recorded until its outcome is known. While
 *  that machine is held (`heldReason`), it is refused with that text: nothing is sent or recorded
 *  (Copilot 5065981838: the focus can move to a held machine after the page last rendered its
 *  Start button). Start anyway ends the hold before the user starts again. */
export function startOn<T>(connection: string, start: () => Promise<T>): Promise<T> {
  const held = heldReason(connection)
  if (held !== null) return Promise.reject(new Error(held))
  const entry: Start = { connection, sent: clock(), expiry: null, read: false }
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

/** A read of machine `connection` that finished at `at` (any route): when its answer says it
 *  reached CAO, it marks each not-known Start of that machine whose expiry is not after `at`, so
 *  the user can end it. It ends none. */
export function readOn(connection: string, at: number, shelf: unknown): void {
  const s = (shelf && typeof shelf === 'object' ? shelf : {}) as { cao?: { reachable?: unknown } }
  if (s.cao?.reachable !== true) return
  const marked = starts.filter(x => x.connection === connection && !x.read && x.expiry !== null && at >= x.expiry)
  if (marked.length === 0) return
  marked.forEach(x => { x.read = true })
  changed()
}

/** `api`, whose Starts are recorded for machine `connection`, and whose full reads count for them.
 *  No connection (the page cannot tell it): `api`. A Desktop without the multi-machine door gives
 *  the one-machine page's own key (`App.tsx` `LOCAL`). */
export function onMachine(api: ShelfApi, connection: string | null): ShelfApi {
  if (connection === null) return api
  return {
    ...api,
    start: body => startOn(connection, () => api.start(body)),
    shelf: since => api.shelf(since).then(r => {
      readOn(connection, clock(), r)
      return r
    }),
  }
}

/** The Starts that hold machine `connection`: all of its own. A connection the page cannot tell is
 *  held by every Start. */
const holding = (connection: string | null): Start[] =>
  (connection === null ? starts : starts.filter(x => x.connection === connection))

/** Why Start on that machine is off (see above), or null when it is on: it waits for its Start's
 *  time to run out and a read after it (`startHeld`), or the user can check the shelf, then
 *  `startAnyway` (`startCheck`). */
export function heldReason(connection: string | null): string | null {
  const held = holding(connection)
  if (held.length === 0) return null
  return held.every(x => x.read) ? MACHINE_TEXT.startCheck : MACHINE_TEXT.startHeld
}

/** True while Start on that machine is off. */
export function startHeld(connection: string | null): boolean {
  return heldReason(connection) !== null
}

/** The user checked the shelf and starts anyway (pr-review F2): the holds of that machine that a
 *  read after their expiry marked end. A Start in flight, or one not read since its time ran out,
 *  still holds. */
export function startAnyway(connection: string): void {
  const ended = new Set(holding(connection).filter(x => x.read))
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
