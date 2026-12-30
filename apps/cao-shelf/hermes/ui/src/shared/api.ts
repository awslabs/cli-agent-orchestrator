import type { ShelfError as SharedError } from 'shelf-core-ui/api'
import type { ApiError } from 'shelf-core-ui/types'

/** The error codes only the Hermes host's backend answers (api-contract.md, "Hermes only"):
 *  shelf-core's host options, its Hermes-only `served.py` and the host's `dashboard/runtimes.py`.
 *  The shared schemas, and so `shelf-core-ui/types`, are Kiro Crew's and do not have them. */
export type HermesApiCode = 'runtime_elsewhere' | 'result_unknown' | 'wrong_profile' | 'request_expired' | 'answer_in_terminal'

/** The error envelope's `error` as the Hermes backend sends it: the shared codes and its own. */
export type HermesApiError = Omit<ApiError, 'code'> & { code: ApiError['code'] | HermesApiCode }

/** A failure from the app backend, as this page normalises it: the shared shape, with the Hermes
 *  backend's codes and `backend_missing` (the machine answered, but it has no CAO Shelf backend to
 *  call). */
export type ShelfError = Omit<SharedError, 'code'> & {
  code: SharedError['code'] | HermesApiCode | 'backend_missing'
}

/** True when a write went to CAO and its answer did not come (`result_unknown`): CAO may have
 *  done it, so the page must not offer the same write again as if nothing happened. The page's own
 *  "no answer in time" for a write is turned into this code too. */
export function resultUnknown(e: Pick<ShelfError, 'code'> | null | undefined): boolean {
  return e?.code === 'result_unknown'
}
