// The Start wait lookup (#2048): every Start asks its machine's backend how long it may take
// (`GET /profiles/{name}/start-timeout`, or the `profiles.start_timeout` RPC method) right before
// it is sent. These helpers answer that lookup in the tests written before it, so they still drive
// the Start itself, with the deadlines they pin.
import { CAO_START_READ_S } from '../src/rpc'

/** The wait the backend gives in these tests: the one whose RPC deadline is `RPC_TIMEOUT_MS.start`
 *  (`startRpcTimeoutMs`), so the deadlines of the tests written before the lookup hold. */
export const START_WAIT_S = CAO_START_READ_S

/** The backend's answer to the lookup. */
export const START_WAIT = { start_timeout_seconds: START_WAIT_S }

/** True for the lookup's RPC method. */
export const isWaitMethod = (method: string) => method.endsWith('.profiles.start_timeout')

/** True for the lookup's REST path. */
export const isWaitPath = (path: string) => path.includes('/start-timeout')

/** The calls of a recorded gateway or REST fake other than the lookup. */
export const withoutWait = <T extends readonly unknown[]>(calls: T[]) =>
  calls.filter(c => !(typeof c[0] === 'string' && (isWaitMethod(c[0]) || isWaitPath(c[0]))))
