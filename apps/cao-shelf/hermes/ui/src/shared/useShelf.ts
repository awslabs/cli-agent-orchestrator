import { useEffect } from 'react'
import { type ShelfState, type UseShelfOpts, useShelfCore as useSharedShelf } from 'shelf-core-ui/hooks/useShelf'
import { shelfShown } from '../starts'
import type { ShelfError } from './api'

type Opts = Omit<UseShelfOpts, 'toError'> & { toError: (e: unknown) => ShelfError }
type State = Omit<ShelfState, 'error'> & { error: ShelfError | null }

/** shelf-core's poll hook, typed with this page's errors: the shared hook only keeps the error its
 *  `toError` made and hands it back, so the Hermes backend's own codes (`./api`) come through as
 *  they were made. Nothing of the shared hook changes. Each shelf answer the hook took (its `data`)
 *  counts for the Starts of its machine (`shelfShown`): a poll that a newer one replaced is dropped
 *  by the hook, so it counts for nothing (Copilot 5066347222). */
export function useShelfCore(opts: Opts): State {
  const state = (useSharedShelf as unknown as (opts: Opts) => State)(opts)
  const { data } = state
  useEffect(() => { shelfShown(data) }, [data])
  return state
}
