import { useSyncExternalStore } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { MACHINE_TEXT } from './shared/machines'
import { restDeadline, servedAt } from './api'
import { RPC_TIMEOUT_MS, noReply, resultUnknown, rpcDeadline } from './rpc'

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
 *  5065814993). Once its time ran out (its expiry), the user can end it after checking the shelf
 *  (`startAnyway`; pr-review F2), when the shelf shown was read from CAO after the expiry (Copilot
 *  5065981858: an answer after the expiry can carry a snapshot read before it). That is told on
 *  the backend's own clock, so the page's clock is never compared with it: the first answer to a
 *  read of its machine (any route, RPC or REST) sent after the expiry gives a mark, the backend's
 *  clock as it answered (`served_at`); then an answer of that machine that reached CAO, whose last
 *  good read of CAO began at or after the mark (`last_good_at`), lets the user end it. The routes
 *  of one machine share its clock. An answer without the backend's clock (`main`'s backend) gives
 *  no mark: the page says so, and the way out is a new load of the plugin. `expiry` and `sent` are
 *  the page's monotonic clock. */
interface Start {
  connection: string
  sent: number
  /** Null while in flight; once its outcome is not known, the time after which it does nothing. */
  expiry: number | null
  /** The backend's clock (ms) as it answered the first read of its machine sent after its expiry. */
  mark: number | null
  /** A read sent after its expiry was answered without the backend's clock, and none gave a mark. */
  noClock: boolean
  /** A read of CAO began at or after the mark: the user can end the hold after checking the shelf
   *  (`startAnyway`). */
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

/** The time a Start sent at `sent` with `body` and settled now does nothing after: the page's
 *  deadline of it (its backend refuses it after its `expires_at`, which comes before that), or now
 *  when its answer came later (a REST Start answers once its backend is done). The deadline is the
 *  one its RPC call was sent with (`rpcDeadline`: its machine's Start wait plus the margins, #2048),
 *  or for one whose POST went out over REST, directly or as the fallback, that POST's send plus the
 *  wait it was sent with (`restDeadline`; Copilot on f4a3beec: an early disconnect of a REST Start
 *  held only the fixed RPC deadline while its backend could still start it). A Start whose request
 *  never left gets at least the fixed RPC deadline from `sent`. */
const expiryOf = (sent: number, body: unknown) =>
  Math.max(clock(), rpcDeadline(body) ?? restDeadline(body) ?? sent + RPC_TIMEOUT_MS.start)

/** Sends `start` as a Start on machine `connection`, recorded until its outcome is known. While
 *  that machine is held (`heldReason`), it is refused with that text: nothing is sent or recorded
 *  (Copilot 5065981838: the focus can move to a held machine after the page last rendered its
 *  Start button). Start anyway ends the hold before the user starts again. */
export function startOn<T>(connection: string, start: () => Promise<T>, body?: object): Promise<T> {
  const held = heldReason(connection)
  if (held !== null) return Promise.reject(new Error(held))
  const entry: Start = { connection, sent: clock(), expiry: null, mark: null, noClock: false, read: false }
  starts = [...starts, entry]
  changed()
  const settle = (unknown: boolean) => {
    if (unknown) entry.expiry = expiryOf(entry.sent, body)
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

/** The page's record of its Answers (Copilot 5066347133, 5066536891), by machine and terminal. It
 *  is taken at the send, so a card that mounts again (a reopened page, the other page kind) sends
 *  no second answer while the first is pending. A reply of any kind ends it at once. How long a
 *  call with no reply holds depends on its door (Copilot 5066704942). One that went out over RPC
 *  carried an `expires_at` its backend enforces (`rpcDeadline`): it holds to the page's deadline
 *  of that call, after which its backend does nothing of it (the gateway runs one connection's
 *  calls one after another, so it may wait there past the backend's 30 s "already answered"
 *  guard). One sent over REST (the one-machine page, the REST fallback) carries none and its
 *  handler has no expiry: it holds until its call settles, with no deadline. Module state, as the
 *  Starts. Each hold is the body as sent: a copy for that send, the key of its RPC deadline. */
const answers = new Map<string, object>()
const answerKey = (connection: string, terminal: string) => `${connection}\n${terminal}`

/** True while an Answer to that terminal of machine `connection` is pending or may still run. */
function answerHeldOn(connection: string, terminal: string): boolean {
  const key = answerKey(connection, terminal)
  const hold = answers.get(key)
  if (hold === undefined) return false
  if (clock() < (rpcDeadline(hold) ?? Infinity)) return true
  answers.delete(key)
  return false
}

/** Sends `body` with `answer` as an Answer to `terminal` on machine `connection`, held from its
 *  send. While an earlier one holds, it is refused with no call (the box draws its buttons from the
 *  last render). */
function answerOn<B extends object, T>(connection: string, terminal: string, body: B, answer: (body: B) => Promise<T>): Promise<T> {
  if (answerHeldOn(connection, terminal)) return Promise.reject(new Error(MACHINE_TEXT.answerHeld))
  const key = answerKey(connection, terminal)
  // its own copy, so the deadline of this send is never another send's of the same object
  const hold = { ...body }
  answers.set(key, hold)
  changed()
  // only its own hold: one that ran out may have been replaced by a later answer's
  const release = () => {
    if (answers.get(key) !== hold) return
    answers.delete(key)
    changed()
  }
  return answer(hold).then(
    res => { release(); return res },
    (err: unknown) => {
      // no reply comes only from the RPC door: the hold stays to that write's deadline
      if (!noReply(err)) release()
      throw err
    },
  )
}

/** The machine of each adapter `onMachine` made. */
const MACHINE_OF = new WeakMap<ShelfApi, string>()

/** The machine of `api`, an adapter `onMachine` made; undefined for any other. */
export function machineOf(api: ShelfApi): string | undefined {
  return MACHINE_OF.get(api)
}

/** True while an Answer sent through `api` (an adapter `onMachine` made) to `terminal` may still
 *  run: no other answer is offered there (`MACHINE_TEXT.answerHeld`). */
export function answerHeld(api: ShelfApi, terminal: string): boolean {
  const connection = machineOf(api)
  return connection !== undefined && answerHeldOn(connection, terminal)
}

/** Each shelf answer of an adapter `onMachine` made: its machine, and when its read was sent. */
const READS = new WeakMap<object, { connection: string; sent: number }>()

/** The page shows `shelf`, a poll's answer it took (Copilot 5066347222): a poll that a newer one
 *  replaced is dropped by the poll hook, and is not counted. Then it is a read of its machine for
 *  the Starts (`readOn`). */
export function shelfShown(shelf: unknown): void {
  const read = shelf && typeof shelf === 'object' ? READS.get(shelf) : undefined
  if (read) readOn(read.connection, read.sent, shelf)
}

/** An answer to a read of machine `connection` (any route) sent at `sent`: for each of its
 *  not-known Starts past their expiry, the first one sent after it gives the mark, and one that
 *  reached CAO with a read begun at or after the mark lets the user end it. It ends none. */
export function readOn(connection: string, sent: number, shelf: unknown): void {
  const s = (shelf && typeof shelf === 'object' ? shelf : {}) as { cao?: { reachable?: unknown }; last_good_at?: unknown }
  const at = servedAt(shelf)
  const good = s.cao?.reachable === true && typeof s.last_good_at === 'string' ? Date.parse(s.last_good_at) : NaN
  let any = false
  for (const x of starts) {
    if (x.connection !== connection || x.read || x.expiry === null) continue
    if (x.mark === null && sent >= x.expiry) {
      if (at !== null) {
        x.mark = at
        x.noClock = false
        any = true
      } else if (!x.noClock) {
        x.noClock = true
        any = true
      }
    }
    if (x.mark !== null && good >= x.mark) {
      x.read = true
      any = true
    }
  }
  if (any) changed()
}

/** `api`, whose Starts are recorded for machine `connection`, and whose reads count for them, each
 *  from when it was sent, once the page shows it (`shelfShown`). Its Answers hold their terminal
 *  while pending (one sent over RPC to its deadline at most), and after an RPC call that got no
 *  reply (`answerHeld`; a REST call's failure never does). No connection (the page cannot tell
 *  it): `api`. A Desktop without the multi-machine door gives the one-machine page's
 *  own key (`App.tsx` `LOCAL`). */
export function onMachine(api: ShelfApi, connection: string | null): ShelfApi {
  if (connection === null) return api
  const out: ShelfApi = {
    ...api,
    start: body => startOn(connection, () => api.start(body), body),
    answer: (id, body) => answerOn(connection, id, body, b => api.answer(id, b)),
    shelf: since => {
      const sent = clock()
      return api.shelf(since).then(r => {
        if (r && typeof r === 'object') READS.set(r, { connection, sent })
        return r
      })
    },
  }
  MACHINE_OF.set(out, connection)
  return out
}

/** The Starts that hold machine `connection`: all of its own. A connection the page cannot tell is
 *  held by every Start. */
const holding = (connection: string | null): Start[] =>
  (connection === null ? starts : starts.filter(x => x.connection === connection))

/** True while machine `connection` has a Start whose outcome is not known and that no read of CAO
 *  since its mark has marked (Copilot on f4a3beec): the page reads that machine in full meanwhile,
 *  since an unchanged answer (`since`) is not shown, so on a quiet shelf it never ends the hold. */
export function awaitingRead(connection: string | null): boolean {
  return holding(connection).some(x => x.expiry !== null && !x.read)
}

/** Why Start on that machine is off (see above), or null when it is on: it waits for its Start's
 *  time to run out and a read after it (`startHeld`); its answers carry no clock, so only a new
 *  load of the plugin ends it (`startNoClock`); or the user can check the shelf, then
 *  `startAnyway` (`startCheck`). */
export function heldReason(connection: string | null): string | null {
  const held = holding(connection)
  if (held.length === 0) return null
  if (held.every(x => x.read)) return MACHINE_TEXT.startCheck
  return held.every(x => x.read || x.noClock) ? MACHINE_TEXT.startNoClock : MACHINE_TEXT.startHeld
}

/** True while Start on that machine is off. */
export function startHeld(connection: string | null): boolean {
  return heldReason(connection) !== null
}

/** The user checked the shelf and starts anyway (pr-review F2): the holds of that machine that a
 *  read of CAO after their mark marked end. A Start in flight, or one not read since its time ran out,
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

/** A new load of the plugin starts with no Starts and no held Answers (`register`). */
export function clearStarts(): void {
  starts = []
  answers.clear()
  changed()
}
