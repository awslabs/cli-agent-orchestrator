import type { ShelfApi } from 'shelf-core-ui/api'
import type { ShelfError } from './shared/api'
import { MACHINE_TEXT } from './shared/machines'
// used at call time only (rpc.ts imports this module): the stop budgets by session count
import { rpcTimeoutMs } from './rpc'
import type {
  AnswerRequest,
  AnswerResponse,
  AllHistory,
  AskRequest,
  AskResponse,
  Config,
  ConfigPatch,
  HistoryResponse,
  HistoryRows,
  Profiles,
  PromptResponse,
  RelayCreateRequest,
  RelayEndRequest,
  RelayEndResponse,
  RelayList,
  RelaySummary,
  RelayTakeoverRequest,
  ShelfResponse,
  StartRequest,
  StartResponse,
  StopExecuteRequest,
  StopExecuteResponse,
  StopPlan,
  StopPlanRequest,
  Unchanged,
  ApiError,
} from 'shelf-core-ui/types'

export type { ShelfError } from './shared/api'

/** `ctx.rest`. The Hermes host gives up on a request after its default 30 s unless `timeoutMs` says otherwise. */
export interface PluginRest {
  (path: string, options?: RestOptions): Promise<unknown>
}

export interface RestOptions {
  method?: string
  body?: unknown
  timeoutMs?: number
}

/** How much longer than the backend the page waits for a Start, so the backend's own answer arrives first. */
export const START_TIMEOUT_MARGIN_SECONDS = 15

/** What the Start dialog shows when the backend's answer to the wait lookup has no usable number. */
export const START_WAIT_UNKNOWN_MESSAGE = 'The CAO Shelf backend did not say how long a Start may take, so the Start was not sent. Try again.'

function isSeconds(seconds: unknown): seconds is number {
  return typeof seconds === 'number' && Number.isFinite(seconds) && seconds > 0
}

/** The Start wait (s) in the backend's answer to the wait lookup (`start_timeout_seconds`), or the
 *  not-sent failure `START_WAIT_UNKNOWN_MESSAGE` when it has no usable number: no Start is sent. */
export function startWaitOf(reply: { start_timeout_seconds?: unknown } | null | undefined): number {
  const seconds = reply?.start_timeout_seconds
  if (!isSeconds(seconds)) throw { error: { code: 'internal', message: START_WAIT_UNKNOWN_MESSAGE, retryable: true } }
  return seconds
}

/** The Start wait (s) of a backend from before the wait lookup: its create call reads CAO for a
 *  fixed 30 s (shelf-core `START_READ_TIMEOUT`, rpc.ts `CAO_START_READ_S`). A REST lookup that such a
 *  backend does not serve (a 404 without the backend's envelope) sends the Start with it. */
export const OLDER_BACKEND_START_WAIT_SECONDS = 30

/** True for a REST failure Hermes answered with a 404 of its own (no backend envelope): the route
 *  does not exist there. A 404 of the backend itself carries its envelope (`restEnvelope`). */
function routeMissing(e: unknown): boolean {
  const env = e as { error?: { code?: unknown } } | null
  return !(env?.error && typeof env.error.code === 'string') && /^404: /.test(bareMessage(e))
}

/** The `timeoutMs` for a Start that the backend waits `seconds` for: always longer than the backend. */
export function startTimeoutMs(seconds: number): number {
  return Math.round((seconds + START_TIMEOUT_MARGIN_SECONDS) * 1000)
}

export function toShelfError(e: unknown): ShelfError {
  const err = e as { error?: ApiError; message?: string; status?: number }
  if (err?.error && typeof err.error.code === 'string') {
    return {
      status: err.status ?? null,
      code: err.error.code,
      message: String(err.error.message ?? ''),
      retryable: !!err.error.retryable,
      detail: err.error.detail,
    }
  }
  return {
    status: null,
    code: 'backend_unreachable',
    message: err?.message ? String(err.message) : 'Cannot reach the CAO Shelf backend.',
    retryable: true,
  }
}

function messageOf(err: unknown): string {
  const e = err as { error?: { message?: string }; message?: string }
  if (e?.error?.message) return e.error.message
  if (e?.message) return String(e.message)
  return String(err)
}

const enc = encodeURIComponent

/** An error's text without the prefix Electron IPC puts on an error from the main process
 *  ("Error invoking remote method '<name>': Error: ") or an error's own class name. */
export function bareMessage(e: unknown): string {
  const message = String((e && typeof e === 'object' ? (e as { message?: unknown }).message : undefined) ?? '')
  return message.replace(/^Error invoking remote method '[^']+': (?:\w*Error: )?/, '').replace(/^\w*Error: /, '').trim()
}

const isObject = (v: unknown): v is Record<string, unknown> => Boolean(v) && typeof v === 'object' && !Array.isArray(v)

const SERVED_AT = new WeakMap<object, number>()

/** The backend's wall clock (ms) as it answered `answer` (`served_at`): every RPC answer names it,
 *  and so does this branch's REST shelf route; null for any other answer (`main`'s backend). The
 *  page reads it for its Start anyway mark only (`starts.ts`). The RPC door's write clock is read
 *  from its own answers (`makeRpcApi`), so a REST answer's clock never times a write: REST writes
 *  take no `expires_at`, as on `main`. */
export function servedAt(answer: unknown): number | null {
  return answer && typeof answer === 'object' ? (SERVED_AT.get(answer) ?? null) : null
}

/** `answer` without `served_at`, the backend's word and not the route's data; it stays readable
 *  (`servedAt`) when it is a time. An answer without it is passed on as it came. */
export function apartFromClock<T>(answer: T): T {
  if (!isObject(answer) || !('served_at' in answer)) return answer
  const { served_at: at, ...data } = answer
  if (typeof at === 'number' && Number.isFinite(at)) SERVED_AT.set(data, at)
  return data as T
}

/** The backend's error envelope that a REST failure carries, or null (Copilot 5064862672). Hermes
 *  Desktop throws an HTTP answer of 400 or more as an `Error` whose message is `"<status>: <body>"`
 *  (desktop `electron/api-transport.ts` `httpStatusError`). The backend's body is shelf-core's
 *  envelope, so a body that is one (a string `code` and `message`, a boolean `retryable`, an object
 *  `detail` if any) is read back with its status: `result_unknown` and every other code mean on REST
 *  what they mean on RPC. Any other failure stays the error it was (a plain failure). */
export function restEnvelope(e: unknown): { status: number; error: ApiError } | null {
  const m = /^(\d{3}): (\{[\s\S]*\})$/.exec(bareMessage(e))
  if (!m) return null
  let body: { error?: unknown } // a JSON text in braces is an object
  try {
    body = JSON.parse(m[2])
  } catch {
    return null
  }
  const error = body.error
  if (!isObject(error) || typeof error.code !== 'string' || typeof error.message !== 'string'
    || typeof error.retryable !== 'boolean' || (error.detail !== undefined && !isObject(error.detail))) return null
  return { status: Number(m[1]), error: error as unknown as ApiError }
}

/** Asked right before each request of an adapter pinned to one route (Copilot on f4a3beec):
 *  null while it still goes there, else why nothing is sent. A Start makes two requests (its wait,
 *  then the Start), and the focus can move between them. */
export type RestGate = () => string | null

/** A request its gate refused: nothing was sent, so it is a known failure (never `result_unknown`). */
class GateRefused extends Error {}

/** The page's deadline (ms, `performance.now`) of each Start body sent over REST whose answer did
 *  not come: when its POST was sent, plus the wait it was sent with (Copilot on f4a3beec). Its
 *  backend is done with that Start by then, so it holds its machine to it (`starts.ts`). Once its
 *  backend answers (its own `result_unknown` too), the backend is done: no deadline. */
const REST_DEADLINES = new WeakMap<object, number>()

/** The page's deadline of the Start sent over REST with `body`, else undefined (not sent over REST). */
export function restDeadline(body: unknown): number | undefined {
  return body && typeof body === 'object' ? REST_DEADLINES.get(body) : undefined
}

async function call<T>(rest: PluginRest, path: string, options?: RestOptions, gate?: RestGate, sending?: () => void): Promise<T> {
  const refused = gate?.() ?? null
  if (refused !== null) throw new GateRefused(refused)
  sending?.()
  let result: unknown
  try {
    result = await rest(path, options)
  } catch (e) {
    throw restEnvelope(e) ?? e
  }
  const r = result as { error?: ApiError }
  if (r?.error && typeof r.error.code === 'string') throw r
  return result as T
}

/** A REST Start's failure as the page reads it (pr-review F2): one with the backend's envelope is
 *  its answer (a known failure, or its own `result_unknown`). An HTTP 4xx without the envelope is
 *  a known failure too: Hermes refused the request before the plugin ran (its auth middleware's
 *  plain 401, a 404; Copilot 5070891777). Any other failure is not known: Hermes Desktop ends a
 *  REST call after 30 s with a plain error (desktop `electron/api-transport.ts`
 *  `withRequestDeadline`; a Start's own deadline is its wait plus 15 s), a transport failure is
 *  the socket's own error, and a proxy's 5xx says nothing of the backend, while the backend may
 *  still make that session (its create call takes up to its Start wait). A failed wait lookup
 *  before it is not this: no Start was sent, so it keeps its own error. */
function startFailure(e: unknown): unknown {
  if (e instanceof GateRefused) return e // nothing was sent
  const env = e as { error?: { code?: unknown } } | null
  if (env?.error && typeof env.error.code === 'string') return e
  if (/^4\d\d: /.test(bareMessage(e))) return e
  const text = MACHINE_TEXT.startUnknown
  return Object.assign(new Error(text), { error: { code: 'result_unknown', message: text, retryable: false } })
}

/** A REST stop's failure as the page reads it (Copilot 5109518054), as a Start's
 *  (`startFailure`): an answer of its backend or a 4xx is known; any other failure (the host's
 *  deadline, a transport failure) may have stopped sessions, so it is `result_unknown` and the
 *  dialog offers no second press. */
function stopFailure(e: unknown): unknown {
  if (e instanceof GateRefused) return e // nothing was sent
  const env = e as { error?: { code?: unknown } } | null
  if (env?.error && typeof env.error.code === 'string') return e
  if (/^4\d\d: /.test(bareMessage(e))) return e
  const text = MACHINE_TEXT.stopUnknown
  return Object.assign(new Error(text), { error: { code: 'result_unknown', message: text, retryable: false } })
}

/** The REST adapter. `gate`: asked right before each request (`RestGate`); none: every request goes. */
export function makeApi(rest: PluginRest, gate?: RestGate): ShelfApi {
  const req = <T,>(path: string, options?: RestOptions) => call<T>(rest, path, options, gate)
  return {
    // the shelf route names the backend's clock (`served_at`): for the Start anyway mark only
    shelf: (since: number | null) => req<ShelfResponse | Unchanged>(since === null ? '/shelf' : `/shelf?since=${since}`).then(apartFromClock),
    history: (name: string) => req<HistoryResponse>(`/sessions/${enc(name)}/history`),
    historyRows: (name: string, terminalId: string) => req<HistoryRows>(`/sessions/${enc(name)}/history/${enc(terminalId)}/rows`),
    allHistory: () => req<AllHistory>('/history'),
    prompt: (id: string) => req<PromptResponse>(`/terminals/${enc(id)}/prompt`),
    ask: (name: string, body: AskRequest) => req<AskResponse>(`/sessions/${enc(name)}/ask`, { method: 'POST', body }),
    answer: (id: string, body: AnswerRequest) => req<AnswerResponse>(`/terminals/${enc(id)}/answer`, { method: 'POST', body }),
    profiles: () => req<Profiles>('/profiles'),
    // Only the Start waits past the host's default: CAO answers it after the CLI is ready. Its wait
    // is asked for right before each Start, with the dialog's idempotency key, and the backend's
    // Start with that key waits exactly that many seconds (Actions._start_wait), so the page, which
    // waits START_TIMEOUT_MARGIN_SECONDS longer, never gives up first. When the wait cannot be read,
    // the Start is not sent: the lookup's error shows in the Start dialog, where it can be retried.
    // A backend from before the lookup has no such route (pr-review F1 on c2aa71df): its Start is
    // sent with that backend's fixed wait.
    start: async (body: StartRequest) => {
      const path = `/profiles/${enc(body.agent_profile)}/start-timeout?idempotency_key=${enc(body.idempotency_key)}`
      let told = true
      const seconds = await req<{ start_timeout_seconds?: unknown }>(path).then(startWaitOf, (e: unknown) => {
        if (!routeMissing(e)) throw e
        told = false
        return OLDER_BACKEND_START_WAIT_SECONDS
      })
      const timeoutMs = startTimeoutMs(seconds)
      // The wait it was told goes with the Start, so the backend waits exactly that even when it
      // lost the lookup (a restart, say) or CAO's allowance changed since (Copilot 5097499269)
      const startPath = told ? `/sessions?start_timeout_seconds=${seconds}` : '/sessions'
      // its deadline counts from the POST's own send, with the wait it is sent with
      const send = () => { REST_DEADLINES.set(body, performance.now() + timeoutMs) }
      // An answer of its backend (a success, its envelope, a 4xx) means it is done with the Start:
      // the deadline is kept only for a failure with no answer
      return call<StartResponse>(rest, startPath, { method: 'POST', body, timeoutMs }, gate, send).then(
        r => { REST_DEADLINES.delete(body); return r },
        (e: unknown) => {
          const failure = startFailure(e)
          if (failure === e) REST_DEADLINES.delete(body)
          throw failure
        },
      )
    },
    // a plan reads each session, a stop reads and stops each: the host's 30 s default is shorter
    // than 16 two-second reads, so each gets the RPC door's budget for its sessions (Copilot
    // 5109518054)
    stopPlan: (body: StopPlanRequest) =>
      req<StopPlan>('/stop/plan', { method: 'POST', body, timeoutMs: rpcTimeoutMs('stop.plan', { body }) }),
    stopExecute: (body: StopExecuteRequest) =>
      req<StopExecuteResponse>('/stop/execute', { method: 'POST', body, timeoutMs: rpcTimeoutMs('stop.execute', { body }) }).catch(
        (e: unknown) => { throw stopFailure(e) },
      ),
    getConfig: () => req<Config>('/config'),
    putConfig: (body: ConfigPatch) => req<Config>('/config', { method: 'PUT', body }),
    relays: () => req<RelayList>('/relays'),
    relayCreate: (body: RelayCreateRequest) => req<RelaySummary>('/relays', { method: 'POST', body }),
    relayEnd: (id: string, body: RelayEndRequest) => req<RelayEndResponse>(`/relays/${enc(id)}/end`, { method: 'POST', body }),
    relayTakeover: (id: string, body: RelayTakeoverRequest) => req<RelaySummary>(`/relays/${enc(id)}/takeover`, { method: 'POST', body }),
  }
}

export { messageOf }
