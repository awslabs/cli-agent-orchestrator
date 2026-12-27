import { type ShelfState, type UseShelfOpts, useShelfCore as useSharedShelf } from 'shelf-core-ui/hooks/useShelf'
import type { ShelfError } from './api'

type Opts = Omit<UseShelfOpts, 'toError'> & { toError: (e: unknown) => ShelfError }
type State = Omit<ShelfState, 'error'> & { error: ShelfError | null }

/** shelf-core's poll hook, typed with this page's errors: the shared hook only keeps the error its
 *  `toError` made and hands it back, so the Hermes backend's own codes (`./api`) come through as
 *  they were made. The same function, so nothing of the shared hook changes. */
export const useShelfCore = useSharedShelf as unknown as (opts: Opts) => State
