import type { ShelfApi } from 'shelf-core-ui/api'
import { type ShelfError, resultUnknown as isResultUnknown } from './shared/api'
import { MACHINE_TEXT, notSent, ownedElsewhere, refusedBeforeRun, sameProfile } from './shared/machines'
import type {
  AllHistory,
  AnswerRequest,
  AnswerResponse,
  ApiError,
  AskRequest,
  AskResponse,
  HistoryResponse,
  HistoryRows,
  Profiles,
  PromptResponse,
  ShelfResponse,
  StartRequest,
  StartResponse,
  StopExecuteRequest,
  StopExecuteResponse,
  StopPlan,
  StopPlanRequest,
  Unchanged,
} from 'shelf-core-ui/types'
import { apartFromClock, bareMessage, startWaitOf, toShelfError } from './api'

/** One gateway call to one machine: `host.requestProfile` bound to that machine's route.
 *  `foreground` marks a user action, so a backend that must be started first starts sooner.
 *  `timeoutMs` replaces Hermes's default deadline (30 s) for this call. */
export type RpcRequest = (
  method: string,
  params: Record<string, unknown>,
  foreground: boolean,
  timeoutMs?: number,
) => Promise<unknown>

// The backend's own limits, from shelf-core (test_hermes_rpc.py checks that they still match):
// every CAO call connects in at most CAO_CONNECT_S and reads for at most CAO_READ_S (cao.py
// CONNECT_TIMEOUT, READ_TIMEOUT); the create call reads for CAO_START_READ_S (actions.py
// START_READ_TIMEOUT) on a host without start_wait_from_cao, and on this one for the Start wait the
// machine's backend gives right before it (`startRpcTimeoutMs`); a stop plan or a stop has at most MAX_STOP_TARGETS sessions; an ask's
// checks before its inbox post end within CAO_ASK_CHECK_S, or nothing is sent (ASK_CHECK_SECONDS); an
// answer's wait for another answer to that terminal and its checks before the input end within
// CAO_ANSWER_CHECK_S, or nothing is typed (ANSWER_CHECK_SECONDS); a stop waits at most
// STOP_LOCK_WAIT_S for another stop of that backend, or stops nothing (STOP_LOCK_WAIT_SECONDS).
export const CAO_CONNECT_S = 2
export const CAO_READ_S = 10
export const CAO_START_READ_S = 30
export const MAX_STOP_TARGETS = 25
export const CAO_ASK_CHECK_S = 24
export const CAO_ANSWER_CHECK_S = 24
export const STOP_LOCK_WAIT_S = 30
const CALL_MS = (CAO_CONNECT_S + CAO_READ_S) * 1000
/** Time for the dial and the gateway's own work around the handler. */
const MARGIN_MS = 15000
/** Hermes's default deadline of a call (a read): a read of a running Start's result gets at most it. */
const RPC_READ_MS = 30000

/** A stop plan's time for `n` sessions: one read per session. */
const stopPlanMs = (n: number) => n * CALL_MS + MARGIN_MS
/** A stop's time for `n` sessions: the wait for another stop, then a read and a stop per session. */
const stopExecuteMs = (n: number) => STOP_LOCK_WAIT_S * 1000 + n * 2 * CALL_MS + MARGIN_MS

/** The deadline of each call that changes CAO, at its largest (a stop of MAX_STOP_TARGETS
 *  sessions; `rpcTimeoutMs` gives a call its own). With Hermes's 30 s default the page could report
 *  a failure while the backend still starts, answers or stops. Each is above the backend's longest
 *  time, counted in CAO calls (each CAO socket wait is bounded, not each call, so a CAO that
 *  trickles its answer can still pass it). For ask: its checks before the inbox post (the session,
 *  and each helper the poll has not read, up to 200) end within CAO_ASK_CHECK_S, each read by its
 *  end, or nothing is sent, so the post ends before this deadline. Still, a write that passes its
 *  deadline may have been done (the gateway does not stop the handler): it is "result unknown" on
 *  the page, never a plain failure (`makeRpcApi`). The Hermes gateway puts no limit of its own on a
 *  plugin method's time (gateway/session_plugin_rpc.py `call_plugin_rpc`): this deadline is the
 *  page's only one. The reads keep the default: they are short, and the poll reads again anyway. */
export const RPC_TIMEOUT_MS: Readonly<Record<string, number>> = {
  // one create call with the fixed read; the page's Start is longer: `startRpcTimeoutMs`
  start: (CAO_CONNECT_S + CAO_START_READ_S) * 1000 + MARGIN_MS,
  // the wait for another answer and the checks (the terminal, its output: bounded), the input
  answer: CAO_ANSWER_CHECK_S * 1000 + CALL_MS + MARGIN_MS,
  // the checks (bounded), the inbox post and the delivery read
  ask: CAO_ASK_CHECK_S * 1000 + 2 * CALL_MS + MARGIN_MS,
  'stop.plan': stopPlanMs(MAX_STOP_TARGETS),
  'stop.execute': stopExecuteMs(MAX_STOP_TARGETS),
}

/** The deadline (ms) of an RPC Start whose backend waits `seconds` for CAO (the Start wait that
 *  machine's backend gave for it, `profiles.start_timeout`: its CAO's allowance plus 15 s): its
 *  create call, the connect and that read, and MARGIN_MS. The backend makes the create call only
 *  when that whole call can end by the Start's `expires_at` (`Actions._room`), which this deadline
 *  leaves room for. Never shorter than `RPC_TIMEOUT_MS.start`. */
export function startRpcTimeoutMs(seconds: number): number {
  return Math.max(RPC_TIMEOUT_MS.start, Math.round((CAO_CONNECT_S + seconds) * 1000) + MARGIN_MS)
}

/** How long the page waits before each read of a running RPC Start's result (ms): quick at first,
 *  for a Start CAO answers at once, then every 2 s until the Start's deadline. */
export const START_POLL_MS: readonly number[] = [250, 500, 1000, 2000]

/** A backend's answer about an RPC Start it runs off the gateway's lane (`plugin_rpc.py`, shelf-core
 *  `start_jobs.py`): `running`, `done` with the Start's answer, or `failed` with its refusal (the
 *  status and the error envelope). Any other answer is a Start's own (a backend before #2048). */
interface StartJob { state?: unknown; result?: unknown; failure?: unknown }
const RUNNING: StartJob = { state: 'running' }

/** How many sessions a stop call is for: the sessions it sends (a named plan's names, a stop's
 *  items), at most MAX_STOP_TARGETS; a stale plan, or one that sends none, counts as the most. */
function stopSessions(name: string, params: Record<string, unknown>): number {
  const body = (params.body && typeof params.body === 'object' ? params.body : {}) as { scope?: unknown; sessions?: unknown }
  if (name === 'stop.plan' && body.scope !== 'named') return MAX_STOP_TARGETS
  const n = Array.isArray(body.sessions) ? body.sessions.length : 0
  return n > 0 && n <= MAX_STOP_TARGETS ? n : MAX_STOP_TARGETS
}

/** The deadline of one call (ms), or undefined for a read (Hermes's default). A stop plan or a
 *  stop gets the time for the sessions it sends, so the page's one-session Stop does not hold every
 *  Stop button for the time of 25 sessions when its gateway stops answering. */
export function rpcTimeoutMs(name: string, params: Record<string, unknown>): number | undefined {
  if (name === 'stop.plan') return stopPlanMs(stopSessions(name, params))
  if (name === 'stop.execute') return stopExecuteMs(stopSessions(name, params))
  return RPC_TIMEOUT_MS[name]
}

/** The methods the plugin's Python half serves (`dashboard/plugin_rpc.py`). */
export const RPC_PREFIX = 'plugin.cao-shelf.'

/** The JSON-RPC "method not found" code: the gateway answers it when the plugin is not enabled there. */
export const METHOD_NOT_FOUND = -32601

/** True when the machine's gateway does not serve the method: the plugin is not on that machine
 *  (or is too old). The message match covers an error that lost its code on the way, as Hermes
 *  itself does (`isMissingRpcMethod`). */
export function isMissingMethod(e: unknown): boolean {
  const code = e && typeof e === 'object' ? (e as { code?: unknown }).code : undefined
  if (typeof code === 'number') return code === METHOD_NOT_FOUND
  const message = e && typeof e === 'object' ? (e as { message?: unknown }).message : e
  return /method not found|-32601|unknown method|no such method/i.test(String(message ?? ''))
}

/** Hermes's refusals of a plugin call before its handler runs, by `error.data.reason` (the same
 *  lines at Hermes 5abc6e4a31 and 1d72dad): `gateway/session_controls.py` `_dispatch_checked`
 *  (`invalid_params` 481, `runtime_draining` 492, `runtime_retired` 512 and 561, and in
 *  `_sibling_for` `profile_mismatch` 337 and 357, `runtime_draining` 356), and
 *  `gateway/session_plugin_rpc.py` `call_plugin_rpc` (`invalid_params` 39, `runtime_retired` from
 *  `require_serving` 45, `permission_denied` 47). Each is answered before line 50 calls the handler.
 *  A handler that ran and raised is `plugin_rpc_failed` (line 55): it may have written, so it is not
 *  here. An unknown method is -32601 (session_controls.py 570-572): `isMissingMethod`. */
export const REFUSED_BEFORE_RUN: ReadonlySet<string> = new Set([
  'invalid_params', 'runtime_draining', 'runtime_retired', 'profile_mismatch', 'permission_denied',
])

/** Desktop's transport failures where the request never left: `kind` `not_connected` ("no open
 *  connection to send on") and `unreachable` ("the connection never opened") of
 *  `GatewayTransportError` (apps/shared/src/gateway-failure.ts). An error that crossed Electron IPC
 *  keeps only its text, so the text rows of those two kinds are matched too (`TEXT_KINDS` there),
 *  but for two: the browser socket's own "connection failed" row (the bundle guard refuses that
 *  API's name in the bundle), and "Timed out connecting to Hermes backend" (pr-review F1). Desktop
 *  throws that text as a request's deadline, which may come after the request was sent
 *  (electron/api-transport.ts 251-257 `withRequestDeadline`, electron/main.ts 6826, the download
 *  transports), though gateway-failure.ts 50 maps it to `unreachable`. So a write that fails with
 *  only one of those two texts is "result unknown" (the safe side); with `kind` `unreachable` it is
 *  not sent. A reply deadline, a dropped socket or a changed connection may come after the send:
 *  not here. */
const NOT_SENT_KINDS: ReadonlySet<string> = new Set(['not_connected', 'unreachable'])
const NOT_SENT_TEXT = [
  /\bCould not connect to Hermes gateway\b/,
  /\bconnection closed before protocol readiness\b/, /\bprotocol readiness timed out\b/,
  /^gateway websocket (?:unavailable|connection failed|startup failed)\b/,
  /^gateway websocket closed \(\d+\) during connect\b/,
  /^gateway not (?:connected|running)\b/, /\bHermes gateway is not connected\b/, /^socket is not open$/,
]

/** The page's text for a write that proves its handler did not run (a refusal Hermes answers before
 *  it, or a call that never left), else null: then it may have run. */
export function notRunText(e: unknown): string | null {
  const err = (e && typeof e === 'object' ? e : {}) as { code?: unknown; data?: { reason?: unknown }; kind?: unknown }
  const reason = err.data && typeof err.data === 'object' ? err.data.reason : undefined
  if (typeof err.code === 'number' && typeof reason === 'string' && REFUSED_BEFORE_RUN.has(reason)) {
    return refusedBeforeRun(reason)
  }
  const bare = bareMessage(e)
  if ((typeof err.kind === 'string' && NOT_SENT_KINDS.has(err.kind)) || NOT_SENT_TEXT.some(re => re.test(bare))) {
    return notSent(bare)
  }
  return null
}

/** Thrown when the machine has no CAO Shelf backend: its message is the page's own text. */
class BackendMissing extends Error {
  readonly code = METHOD_NOT_FOUND
  constructor() {
    super(MACHINE_TEXT.noBackend)
  }
}

/** What the page says when a write's call got no answer (a deadline, a dropped socket, or any
 *  failure that does not prove its handler did not run): the backend may have done it. */
const UNKNOWN_TEXT: Readonly<Record<string, string>> = {
  ask: MACHINE_TEXT.askUnknown,
  answer: MACHINE_TEXT.answerUnknown,
  start: MACHINE_TEXT.startUnknown,
  'stop.execute': MACHINE_TEXT.stopUnknown,
}

/** Thrown when a write got no answer: it carries the shared `result_unknown` code, as the backend's
 *  own envelope does when CAO's answer did not come, so both read the same way on the page. Ask has
 *  no idempotency key, so the page must not offer to send it again blindly; an answer's token is
 *  kept as answered by the backend; a stop's plan is used; a start keeps its key. */
class ResultUnknown extends Error {
  readonly error: { code: 'result_unknown'; message: string; retryable: false }
  constructor(text: string) {
    super(text)
    this.error = { code: 'result_unknown', message: text, retryable: false }
  }
}

/** True when a write's call got no reply (`ResultUnknown` above), so the call may still wait in
 *  the gateway's queue and run before its `expires_at`; not the backend's own `result_unknown`,
 *  which comes once its handler is done. */
export function noReply(e: unknown): boolean {
  return e instanceof ResultUnknown
}

/** Thrown, with no call, for a write before the adapter has read its backend's clock: nothing was
 *  sent. On REST's own route the write goes there instead (`withRestFallback`). */
class NoClock extends Error {
  constructor() {
    super(notSent(MACHINE_TEXT.noClock))
  }
}

/** What the page takes off a write's time in the backend's clock, besides half the round trip of
 *  the answer the clock was read from (ms): so the write expires before the page stops waiting. */
export const CLOCK_MARGIN_MS = 1000

/** True when it is not known whether the write was done: no answer to the call, or the backend's
 *  `result_unknown` (from either door). */
export function resultUnknown(e: unknown): boolean {
  return e != null && isResultUnknown(toShelfError(e))
}

/** `toShelfError` for the RPC door: also tells "no backend on that machine" from "not answering". */
export function toRpcShelfError(e: unknown): ShelfError {
  const env = e as { error?: ApiError }
  if (!(env?.error && typeof env.error.code === 'string') && isMissingMethod(e)) {
    return { status: null, code: 'backend_missing', message: MACHINE_TEXT.noBackend, retryable: false }
  }
  return toShelfError(e)
}

/** Thrown when a read was served in another profile than the route's, or its backend cannot tell
 *  which (`served_profile` not a name: pr-review F1, its own text): its answer may be another
 *  profile's, so none of it is shown, and no action is offered. */
class ServedOther extends Error {
  readonly error: { code: 'wrong_profile'; message: string; retryable: false }
  constructor(served: unknown) {
    const text = typeof served === 'string' && served.trim() !== '' ? MACHINE_TEXT.servedOther : MACHINE_TEXT.servedUnknown
    super(text)
    this.error = { code: 'wrong_profile', message: text, retryable: false }
  }
}

/** The page's deadline (ms, `clock`: the adapter's clock) of each write body an RPC adapter sent
 *  with an `expires_at`: its backend does nothing of that write after it (Copilot 5066704942). A
 *  body sent over REST then has none (`withRestFallback`): a REST write carries no expiry. */
const DEADLINES = new WeakMap<object, { at: number; clock: () => number }>()

/** The page's deadline of the write sent with `body` when it went out over RPC with an
 *  `expires_at`, else undefined (not sent yet, or sent over REST). */
export function rpcDeadline(body: unknown): number | undefined {
  return body && typeof body === 'object' ? DEADLINES.get(body)?.at : undefined
}

/** True when a write body went out over RPC and its deadline has passed, on that RPC adapter's
 *  clock. */
function pastDeadline(body: unknown): boolean {
  const d = body && typeof body === 'object' ? DEADLINES.get(body) : undefined
  return d !== undefined && d.clock() >= d.at
}

/** The calls that change CAO (or plan to): the backend refuses each whose `expect_profile` is not
 *  the profile it serves, before any CAO call (`wrong_profile`). */
const WRITES: ReadonlySet<string> = new Set(['ask', 'answer', 'start', 'stop.plan', 'stop.execute'])

/** A `ShelfApi` over one machine's plugin RPC methods, for the route of Hermes profile `profile`
 *  (the route's `targetProfile`). Each call goes to that machine only and names that profile
 *  (`expect_profile`). Each answer names the profile it was served in (`served_profile`): a gateway
 *  launched as a named profile serves a secondary connection's `default` route in that profile
 *  (Desktop sends the call without the route's profile). The backend refuses a write for another
 *  profile before it runs; a read served in another profile, or one that does not say, is
 *  `wrong_profile` here (`ServedOther`): the section shows nothing of it, and offers no action.
 *
 *  The time a write expires (Copilot 5064422085). The gateway runs one connection's calls one after
 *  another, so a write can wait there and run after the page stopped waiting for it. Each answer
 *  names the backend's wall clock (`served_at`, ms); the adapter keeps, from the latest one, the
 *  backend's clock against `clock` (the page's monotonic clock: `served_at` less the midpoint of the
 *  send and the receive) and the round trip. Each write names the time the page stops waiting for
 *  it, in the backend's clock (`expires_at`): the backend's time now as estimated, plus the call's
 *  deadline, less half that round trip (the estimate is off by at most that much) and
 *  `CLOCK_MARGIN_MS`. So it expires before the page gives up. The backend refuses a write that
 *  comes later, and ends each CAO call of it by then (`served.expiry_of`, `Actions._room`): nothing
 *  of it is sent after its `expires_at` (CAO may still finish a request it got in time). Only a
 *  jump of the backend's clock can move that. Before the first answer the adapter has no clock, so
 *  a write is refused with no call (`NoClock`: not sent); the page writes only after a read. */
export function makeRpcApi(
  request: RpcRequest,
  profile: string,
  clock: () => number = () => performance.now(),
  sleep: (ms: number) => Promise<void> = ms => new Promise(resolve => setTimeout(resolve, ms)),
): ShelfApi {
  // the backend's clock less the page's (ms), and the round trip it was read in
  let backend: { offset: number; rtt: number } | null = null
  async function call<T>(name: string, given: Record<string, unknown>, foreground = true, ms?: number): Promise<T> {
    const params: Record<string, unknown> = { expect_profile: profile, ...given }
    const timeoutMs = ms ?? rpcTimeoutMs(name, params)
    const sent = clock()
    if (WRITES.has(name)) {
      if (backend === null) throw new NoClock()
      // every write has its own deadline (RPC_TIMEOUT_MS)
      params.expires_at = Math.floor(sent + backend.offset + (timeoutMs as number) - backend.rtt / 2 - CLOCK_MARGIN_MS)
      if (given.body && typeof given.body === 'object') DEADLINES.set(given.body, { at: sent + (timeoutMs as number), clock })
    }
    let result: unknown
    try {
      result = await request(RPC_PREFIX + name, params, foreground, timeoutMs)
    } catch (e) {
      if (isMissingMethod(e)) throw new BackendMissing() // the gateway has no such method: nothing ran
      const text = UNKNOWN_TEXT[name]
      if (!text) throw e // a read: the poll reads again
      // proven not run: its own reason, and the form keeps what was typed
      const why = notRunText(e)
      throw why === null ? new ResultUnknown(text) : new Error(why)
    }
    const received = clock()
    const r = (result && typeof result === 'object' ? result : {}) as { error?: ApiError; served_profile?: unknown; served_at?: unknown }
    if (typeof r.served_at === 'number' && Number.isFinite(r.served_at)) {
      backend = { offset: r.served_at - (sent + received) / 2, rtt: received - sent }
    }
    // a write was refused by the backend if it was for another profile (nothing ran); a read
    // answered by another profile is not this route's
    if (!WRITES.has(name) && !sameProfile(profile, r.served_profile)) throw new ServedOther(r.served_profile)
    if (r.error && typeof r.error.code === 'string') throw result
    if (result && typeof result === 'object') {
      const answer = { ...(result as Record<string, unknown>) }
      // the backend's words for the checks above, not the route's data; its clock stays readable
      // for the Start anyway mark (`servedAt`)
      delete answer.served_profile
      return apartFromClock(answer) as T
    }
    return result as T
  }
  const notOnMachine = <T>(): Promise<T> => Promise.reject(new Error(MACHINE_TEXT.notOnMachine))

  /** The outcome of the RPC Start sent with `body`, from its first answer (pr-review F1 on
   *  24d821ff). The backend runs it off the gateway's serial lane and answers `running` at once, so
   *  the machine's other calls do not wait minutes behind it; the page then reads `start.result` by
   *  the Start's key until it is final, up to the Start's own deadline (`rpcDeadline`). A read that
   *  fails, or answers anything else, is asked again. At the deadline the outcome is not known, as
   *  for a Start with no reply (`ResultUnknown`): the Start hold and its recovery are unchanged. */
  async function startOutcome(first: unknown, body: StartRequest): Promise<StartResponse> {
    // the deadline `call` gave this body as it sent the Start
    const deadline = rpcDeadline(body) as number
    const key = { idempotency_key: body.idempotency_key }
    let job = first as StartJob | null
    for (let n = 0; job?.state === 'running'; n += 1) {
      const left = deadline - clock()
      if (left <= 0) throw new ResultUnknown(MACHINE_TEXT.startUnknown)
      await sleep(Math.min(START_POLL_MS[Math.min(n, START_POLL_MS.length - 1)], left))
      job = await call<StartJob>('start.result', key, true, Math.min(RPC_READ_MS, Math.max(1, deadline - clock())))
        .then(r => (r.state === 'done' || r.state === 'failed' ? r : RUNNING))
        .catch(() => RUNNING) // no answer, or not one of a Start: ask again until the deadline
    }
    if (job?.state === 'done') return job.result as StartResponse
    if (job?.state === 'failed') throw job.failure
    return job as StartResponse
  }

  return {
    // the poll is not a user action
    shelf: (since: number | null) => call<ShelfResponse | Unchanged>('shelf', since === null ? {} : { since }, false),
    history: (name: string) => call<HistoryResponse>('history', { name }),
    historyRows: (name: string, terminalId: string) => call<HistoryRows>('history.rows', { name, terminal_id: terminalId }),
    allHistory: () => call<AllHistory>('history.all', {}),
    prompt: (id: string) => call<PromptResponse>('prompt', { terminal_id: id }),
    ask: (name: string, body: AskRequest) => call<AskResponse>('ask', { name, body }),
    answer: (id: string, body: AnswerRequest) => call<AnswerResponse>('answer', { terminal_id: id, body }),
    profiles: () => call<Profiles>('profiles', {}),
    // The Start wait is asked of the machine the Start goes to, right before it, with the dialog's
    // key (#2048): that machine's backend then waits exactly that for its own CAO, and this call
    // waits longer (`startRpcTimeoutMs`). A lookup that fails sends no Start, but for one the
    // gateway does not serve (pr-review F1 on c2aa71df, Copilot 5097499200): a backend from before
    // the lookup reads CAO for its fixed CAO_START_READ_S, so its Start gets the fixed
    // `RPC_TIMEOUT_MS.start`, and the machine is not taken for one without the plugin (a Start
    // that also finds no method is still that: `withRestFallback`). Before the first answer a Start
    // is refused with no call at all, the lookup included (`NoClock`), as each write is.
    start: async (body: StartRequest) => {
      if (backend === null) throw new NoClock()
      const ms = await call<{ start_timeout_seconds?: unknown }>('profiles.start_timeout', {
        name: body.agent_profile,
        idempotency_key: body.idempotency_key,
      }).then(wait => startRpcTimeoutMs(startWaitOf(wait)), (e: unknown) => {
        if (e instanceof BackendMissing) return RPC_TIMEOUT_MS.start // an older backend: no lookup to ask
        throw e
      })
      // `background`: the backend answers at once and runs the Start off the lane (an older one
      // ignores it and answers when the Start ends); its deadline stays the Start's own
      const first = await call<unknown>('start', { body, background: true }, true, ms)
      return startOutcome(first, body)
    },
    stopPlan: (body: StopPlanRequest) => call<StopPlan>('stop.plan', { body }),
    stopExecute: (body: StopExecuteRequest) => call<StopExecuteResponse>('stop.execute', { body }),
    getConfig: notOnMachine,
    putConfig: notOnMachine,
    relays: notOnMachine,
    relayCreate: notOnMachine,
    relayEnd: notOnMachine,
    relayTakeover: notOnMachine,
  }
}

/** `rest` for a route read over `pluginCtx.rest()` only: each call goes there while `reaches()`
 *  (asked at each call: the focus can move at any time), else it is refused with no call and
 *  `refusal` (by default: the route is another profile than the gateway's own; a function is asked
 *  when it refuses). */
export function restOnly(rest: ShelfApi, reaches: () => boolean, refusal: string | (() => string) = MACHINE_TEXT.otherProfile): ShelfApi {
  const out = {} as Record<string, (...args: unknown[]) => Promise<unknown>>
  const says = typeof refusal === 'function' ? refusal : () => refusal
  for (const key of Object.keys(rest) as Array<keyof ShelfApi>) {
    const viaRest = rest[key] as (...args: unknown[]) => Promise<unknown>
    out[key] = (...args: unknown[]) => (reaches() ? viaRest(...args) : Promise.reject(new Error(says())))
  }
  return out as unknown as ShelfApi
}

/** How long a gateway's refusal (-32601, `runtime_elsewhere` or `wrong_profile`) holds before that gateway is asked
 *  again (ms): about one read of the machines. A gateway that is restarted, or whose profile is set
 *  to `plugins.isolation: host`, is then used without reopening the page. The ask is the section's
 *  next poll after that, and a poll that keeps failing backs off to at most 60 s (shelf-core's
 *  `useShelfCore`, shared with Kiro Crew), so a refusing gateway is asked again within about a
 *  minute. */
export const RETRY_RPC_MS = 30000

/** `rpc`, but on the route `pluginCtx.rest()` goes to (`reaches()`, asked at each call) a gateway
 *  without the plugin's RPC methods (an older Hermes, or one that has not loaded its plugins since the
 *  install) is read over `rest`, as the one-machine page reads it. So is a gateway that refuses with
 *  `runtime_elsewhere`: it does not own this profile's shelf, and the REST routes are its only owner;
 *  and a gateway that serves another profile (`wrong_profile`): REST goes to this route's profile.
 *  On another route the refusal is the answer, with no call (it keeps its text).
 *
 *  A refusal holds for `RETRY_RPC_MS` (`now` is the clock); then a shelf read asks the gateway
 *  again, and only a shelf read that it answers ends the refusal. Until then every other call stays
 *  on REST (pr-review F1, Copilot 5064659309): a write needs the clock a read of the gateway gives.
 *  A write the RPC adapter does not send for want of that clock (`NoClock`) goes to REST the same
 *  way, and leaves a refusal as it was. One door at a time: no call goes to the gateway while a
 *  REST call runs, and none to REST while a gateway call runs (Copilot 5064862737). A call that
 *  can go to neither is not sent: it gets the refusal, or, with none (a write without the clock is
 *  on REST), the not-sent `restBusy`; the poll reads again. */
export function withRestFallback(rpc: ShelfApi, rest: ShelfApi, reaches: () => boolean, now: () => number = () => Date.now()): ShelfApi {
  let refused: unknown = null
  let refusedAt = 0
  let onRpc = 0
  let onRest = 0
  const out = {} as Record<string, (...args: unknown[]) => Promise<unknown>>
  for (const key of Object.keys(rpc) as Array<keyof ShelfApi>) {
    const viaRpc = rpc[key] as (...args: unknown[]) => Promise<unknown>
    const viaRest = rest[key] as (...args: unknown[]) => Promise<unknown>
    out[key] = async (...args: unknown[]) => {
      let notSentHere: unknown = null
      if (refused === null && onRest > 0) throw new Error(notSent(MACHINE_TEXT.restBusy))
      if (refused === null || (key === 'shelf' && onRest === 0 && now() - refusedAt >= RETRY_RPC_MS)) {
        onRpc += 1
        try {
          const answer = await viaRpc(...args)
          if (key === 'shelf') refused = null // the gateway reads again: the refusal ends
          return answer
        } catch (e) {
          if (e instanceof NoClock) {
            notSentHere = e // not sent: REST below, the refusal (if any) stays as it was
          } else {
            // the gateway has no plugin RPC, does not own the profile's shelf, or serves another
            // profile: on REST's own route, REST reads the right profile (nothing ran here)
            const refusal = toRpcShelfError(e)
            if (!(e instanceof BackendMissing) && !ownedElsewhere(refusal) && refusal.code !== 'wrong_profile') throw e
            refused = e
            refusedAt = now()
          }
        } finally {
          onRpc -= 1
        }
      }
      if (onRpc > 0 || !reaches()) throw refused ?? notSentHere
      // A refusal that came after the write's deadline (Hermes starts a call's deadline once its
      // socket is open): the page has stopped holding that write, so another may have gone out
      // since. It is not sent over REST (Copilot 5070708167), and ends as a write with no reply
      // does; a stop plan, which changes nothing, gets the refusal.
      if (args.some(pastDeadline)) {
        const text = UNKNOWN_TEXT[key === 'stopExecute' ? 'stop.execute' : key]
        throw text ? new ResultUnknown(text) : refused
      }
      // a write refused over RPC (nothing ran) goes to REST with no expiry: its deadline is gone
      for (const a of args) if (a && typeof a === 'object') DEADLINES.delete(a)
      onRest += 1
      try {
        return await viaRest(...args)
      } finally {
        onRest -= 1
      }
    }
  }
  return out as unknown as ShelfApi
}
