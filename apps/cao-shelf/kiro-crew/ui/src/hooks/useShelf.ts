import { useAppInfo } from '@kirocrew/app-sdk'
import { useCallback, useMemo } from 'react'
import { toShelfError, useShelfApi } from '../api'
import { useShelfCore, type ShelfState } from 'shelf-core-ui/hooks/useShelf'

export { POLL_MS, pollMs, type ShelfState } from 'shelf-core-ui/hooks/useShelf'

export function useShelf(): ShelfState {
  const api = useShelfApi()
  const { active } = useAppInfo()
  const enabled = active !== false
  const apiFn = useCallback(
    (since: number | null, signal?: AbortSignal) => api.shelf(since, signal),
    [api],
  )
  const toError = useMemo(() => toShelfError, [])
  return useShelfCore({ apiFn, toError, enabled })
}
