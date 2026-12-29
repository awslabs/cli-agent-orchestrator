import { OUTCOME as SHARED_OUTCOME } from 'shelf-core-ui/logic/stops'
import type { StopExecuteResponse } from 'shelf-core-ui/types'

/** A stop's outcome from the Hermes backend: the shared ones, and `unknown` (CAO got the stop and
 *  did not answer: the `result_unknown` host option; api-contract.md, "Hermes only"). The shared
 *  schemas, and so `shelf-core-ui/types`, are Kiro Crew's and do not have it. */
export type StopOutcome = StopExecuteResponse['results'][number]['outcome'] | 'unknown'

/** A stop outcome's text: the shared ones, and the Hermes backend's `unknown`. */
export const OUTCOME: Record<StopOutcome, string> = {
  ...SHARED_OUTCOME,
  unknown: 'not known whether it stopped',
}
