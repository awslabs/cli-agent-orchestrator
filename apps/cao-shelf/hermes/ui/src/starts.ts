import { useSyncExternalStore } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { RPC_TIMEOUT_MS, resultUnknown } from './rpc'

/** The page's record of its Starts, by machine (Copilot 5064659182, 5064659197). It is module
 *  state of the page bundle, so it lives while the plugin is loaded: navigation, reopening the
 *  page and a change of page kind keep it. Hermes evaluates each load of the plugin as a new
 *  module and calls `register` once on it (desktop `contrib/runtime-loader.ts`), so `clearStarts`
 *  there starts a load with none.
 *
 *  One rule: Start on a machine is off while it has a Start that is not resolved (in flight, or its
 *  outcome is not known) and no read of that machine shows its CAO as it was after that Start's
 *  expiry. A known outcome (it started, or a known failure) resolves it. A machine is its
 *  connection: one CAO serves the machine, whatever the profile, so the profile does not count
 *  (and an ambient profile the SDK does not tell does not matter). Times are the page's monotonic
 *  clock. */
interface Start {
  connection: string
  sent: number
  /** Null while in flight; once its outcome is not known, the time after which it does nothing. */
  expiry: number | null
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

/** Sends `start` as a Start on machine `connection`, recorded until its outcome is known. */
export function startOn<T>(connection: string, start: () => Promise<T>): Promise<T> {
  const entry: Start = { connection, sent: clock(), expiry: null }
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

/** A full read of machine `connection`, sent at `sent`: its answer shows that machine's CAO as it
 *  was at least at `sent` less the age of the backend's snapshot (`snapshot_age_seconds`, whole
 *  seconds, so one more). A read that does not show CAO (stale, unreachable, no age) shows
 *  nothing; nor does one that may leave a session out (`complete` not true: a session's read
 *  failed, or CAO's list was cut at its cap; Copilot 5064862690). Resolves each not-known Start of
 *  that machine whose expiry is before then. */
export function readOn(connection: string, sent: number, shelf: unknown): void {
  const s = (shelf && typeof shelf === 'object' ? shelf : {}) as {
    stale_snapshot?: unknown
    cao?: { reachable?: unknown }
    snapshot_age_seconds?: unknown
    complete?: unknown
  }
  const age = s.snapshot_age_seconds
  if (s.stale_snapshot !== false || s.cao?.reachable !== true || s.complete !== true
    || typeof age !== 'number' || !Number.isFinite(age)) return
  const shows = sent - (Math.max(age, 0) + 1) * 1000
  const left = starts.filter(x => !(x.connection === connection && x.expiry !== null && x.expiry <= shows))
  if (left.length === starts.length) return
  starts = left
  changed()
}

/** `api`, whose Starts are recorded for machine `connection` and whose full reads resolve them.
 *  No connection (the page cannot tell it): `api`. A Desktop without the multi-machine door gives
 *  the one-machine page's own key (`App.tsx` `LOCAL`). */
export function onMachine(api: ShelfApi, connection: string | null): ShelfApi {
  if (connection === null) return api
  return {
    ...api,
    start: body => startOn(connection, () => api.start(body)),
    shelf: since => {
      const sent = clock()
      return api.shelf(since).then(r => {
        readOn(connection, sent, r)
        return r
      })
    },
  }
}

/** True while Start on machine `connection` is off (see above). A connection the page cannot
 *  tell is off while any machine has such a Start. */
export function startHeld(connection: string | null): boolean {
  return starts.some(s => connection === null || s.connection === connection)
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
