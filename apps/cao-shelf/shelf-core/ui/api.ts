import type {
  AllHistory,
  AnswerRequest,
  AnswerResponse,
  ApiError,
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
} from './types'

/** A failure from the app backend. Each host normalises its SDK errors into this shape.
 *  `backend_missing`: the machine answered, but it has no CAO Shelf backend to call. */
export interface ShelfError {
  status: number | null
  code: ApiError['code'] | 'backend_unreachable' | 'backend_missing'
  message: string
  retryable: boolean
  detail?: Record<string, unknown>
}

export interface ShelfApi {
  shelf: (since: number | null, signal?: AbortSignal) => Promise<ShelfResponse | Unchanged>
  history: (name: string) => Promise<HistoryResponse>
  historyRows: (name: string, terminalId: string) => Promise<HistoryRows>
  allHistory: () => Promise<AllHistory>
  prompt: (id: string) => Promise<PromptResponse>
  ask: (name: string, body: AskRequest) => Promise<AskResponse>
  answer: (id: string, body: AnswerRequest) => Promise<AnswerResponse>
  profiles: () => Promise<Profiles>
  start: (body: StartRequest) => Promise<StartResponse>
  stopPlan: (body: StopPlanRequest) => Promise<StopPlan>
  stopExecute: (body: StopExecuteRequest) => Promise<StopExecuteResponse>
  getConfig: () => Promise<Config>
  putConfig: (body: ConfigPatch) => Promise<Config>
  relays: () => Promise<RelayList>
  relayCreate: (body: RelayCreateRequest) => Promise<RelaySummary>
  relayEnd: (id: string, body: RelayEndRequest) => Promise<RelayEndResponse>
  relayTakeover: (id: string, body: RelayTakeoverRequest) => Promise<RelaySummary>
}
