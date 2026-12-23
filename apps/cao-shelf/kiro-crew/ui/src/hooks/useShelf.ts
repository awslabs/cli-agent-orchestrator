import { useAppInfo } from '@kirocrew/app-sdk'
import { useCallback } from 'react'
import { toShelfError, useShelfApi } from '../api'
import { useShelfCore, type ShelfState } from 'shelf-core-ui/hooks/useShelf'

export { POLL_MS, pollMs, type ShelfState } from 'shelf-core-ui/hooks/useShelf'

export function useShelf(): ShelfState {
  const api = useShelfApi()
  const { active } = useAppInfo()
  const enabled = active !== false // undefined means true
  const apiFn = useCallback(
    (since: number | null, signal?: AbortSignal) => api.shelf(since, signal),
    [api],
  )
  return useShelfCore({ apiFn, toError: toShelfError, enabled })
}
