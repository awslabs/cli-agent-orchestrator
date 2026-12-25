import type { ShelfApi, ShelfError } from 'shelf-core-ui/api'
import { MACHINE_TEXT } from 'shelf-core-ui/logic/machines'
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
import { toShelfError } from './api'

/** One gateway call to one machine: `host.requestProfile` bound to that machine's route.
 *  `foreground` marks a user action, so a backend that must be started first starts sooner. */
export type RpcRequest = (method: string, params: Record<string, unknown>, foreground: boolean) => Promise<unknown>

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

/** Thrown when the machine has no CAO Shelf backend: its message is the page's own text. */
class BackendMissing extends Error {
  readonly code = METHOD_NOT_FOUND
  constructor() {
    super(MACHINE_TEXT.noBackend)
  }
}

/** `toShelfError` for the RPC door: also tells "no backend on that machine" from "not answering". */
export function toRpcShelfError(e: unknown): ShelfError {
  const env = e as { error?: ApiError }
  if (!(env?.error && typeof env.error.code === 'string') && isMissingMethod(e)) {
    return { status: null, code: 'backend_missing', message: MACHINE_TEXT.noBackend, retryable: false }
  }
  return toShelfError(e)
}

/** A `ShelfApi` over one machine's plugin RPC methods. Each call goes to that machine only. */
export function makeRpcApi(request: RpcRequest): ShelfApi {
  async function call<T>(name: string, params: Record<string, unknown>, foreground = true): Promise<T> {
    let result: unknown
    try {
      result = await request(RPC_PREFIX + name, params, foreground)
    } catch (e) {
      throw isMissingMethod(e) ? new BackendMissing() : e
    }
    const r = result as { error?: ApiError }
    if (r?.error && typeof r.error.code === 'string') throw r
    return result as T
  }
  const notOnMachine = <T>(): Promise<T> => Promise.reject(new Error(MACHINE_TEXT.notOnMachine))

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
    start: (body: StartRequest) => call<StartResponse>('start', { body }),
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
