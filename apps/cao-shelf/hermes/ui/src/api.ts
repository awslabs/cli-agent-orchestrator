import type { ShelfApi } from 'shelf-core-ui/api'
import type { ShelfError } from './shared/api'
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

export interface PluginRest {
  (path: string, options?: { method?: string; body?: unknown }): Promise<unknown>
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

async function call<T>(rest: PluginRest, path: string, options?: { method?: string; body?: unknown }): Promise<T> {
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

export function makeApi(rest: PluginRest): ShelfApi {
  return {
    shelf: (since: number | null) => call<ShelfResponse | Unchanged>(rest, since === null ? '/shelf' : `/shelf?since=${since}`),
    history: (name: string) => call<HistoryResponse>(rest, `/sessions/${enc(name)}/history`),
    historyRows: (name: string, terminalId: string) => call<HistoryRows>(rest, `/sessions/${enc(name)}/history/${enc(terminalId)}/rows`),
    allHistory: () => call<AllHistory>(rest, '/history'),
    prompt: (id: string) => call<PromptResponse>(rest, `/terminals/${enc(id)}/prompt`),
    ask: (name: string, body: AskRequest) => call<AskResponse>(rest, `/sessions/${enc(name)}/ask`, { method: 'POST', body }),
    answer: (id: string, body: AnswerRequest) => call<AnswerResponse>(rest, `/terminals/${enc(id)}/answer`, { method: 'POST', body }),
    profiles: () => call<Profiles>(rest, '/profiles'),
    start: (body: StartRequest) => call<StartResponse>(rest, '/sessions', { method: 'POST', body }),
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
