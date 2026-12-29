import type { ShelfApi } from 'shelf-core-ui/api'
import type { ShelfError } from './shared/api'
import { MACHINE_TEXT } from './shared/machines'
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

async function call<T>(rest: PluginRest, path: string, options?: RestOptions): Promise<T> {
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
  const env = e as { error?: { code?: unknown } } | null
  if (env?.error && typeof env.error.code === 'string') return e
  if (/^4\d\d: /.test(bareMessage(e))) return e
  const text = MACHINE_TEXT.startUnknown
  return Object.assign(new Error(text), { error: { code: 'result_unknown', message: text, retryable: false } })
}

export function makeApi(rest: PluginRest): ShelfApi {
  return {
    // the shelf route names the backend's clock (`served_at`): for the Start anyway mark only
    shelf: (since: number | null) => call<ShelfResponse | Unchanged>(rest, since === null ? '/shelf' : `/shelf?since=${since}`).then(apartFromClock),
    history: (name: string) => call<HistoryResponse>(rest, `/sessions/${enc(name)}/history`),
    historyRows: (name: string, terminalId: string) => call<HistoryRows>(rest, `/sessions/${enc(name)}/history/${enc(terminalId)}/rows`),
    allHistory: () => call<AllHistory>(rest, '/history'),
    prompt: (id: string) => call<PromptResponse>(rest, `/terminals/${enc(id)}/prompt`),
    ask: (name: string, body: AskRequest) => call<AskResponse>(rest, `/sessions/${enc(name)}/ask`, { method: 'POST', body }),
    answer: (id: string, body: AnswerRequest) => call<AnswerResponse>(rest, `/terminals/${enc(id)}/answer`, { method: 'POST', body }),
    profiles: () => call<Profiles>(rest, '/profiles'),
    // Only the Start waits past the host's default: CAO answers it after the CLI is ready. Its wait
    // is asked for right before each Start, with the dialog's idempotency key, and the backend's
    // Start with that key waits exactly that many seconds (Actions._start_wait), so the page, which
    // waits START_TIMEOUT_MARGIN_SECONDS longer, never gives up first. When the wait cannot be read,
    // the Start is not sent: the lookup's error shows in the Start dialog, where it can be retried.
    start: async (body: StartRequest) => {
      const path = `/profiles/${enc(body.agent_profile)}/start-timeout?idempotency_key=${enc(body.idempotency_key)}`
      const seconds = startWaitOf(await call<{ start_timeout_seconds?: unknown }>(rest, path))
      return call<StartResponse>(rest, '/sessions', { method: 'POST', body, timeoutMs: startTimeoutMs(seconds) }).catch((e: unknown) => {
        throw startFailure(e)
      })
    },
    stopPlan: (body: StopPlanRequest) => call<StopPlan>(rest, '/stop/plan', { method: 'POST', body }),
    stopExecute: (body: StopExecuteRequest) => call<StopExecuteResponse>(rest, '/stop/execute', { method: 'POST', body }),
    getConfig: () => call<Config>(rest, '/config'),
    putConfig: (body: ConfigPatch) => call<Config>(rest, '/config', { method: 'PUT', body }),
    relays: () => call<RelayList>(rest, '/relays'),
    relayCreate: (body: RelayCreateRequest) => call<RelaySummary>(rest, '/relays', { method: 'POST', body }),
    relayEnd: (id: string, body: RelayEndRequest) => call<RelayEndResponse>(rest, `/relays/${enc(id)}/end`, { method: 'POST', body }),
    relayTakeover: (id: string, body: RelayTakeoverRequest) => call<RelaySummary>(rest, `/relays/${enc(id)}/takeover`, { method: 'POST', body }),
  }
}

export { messageOf }
