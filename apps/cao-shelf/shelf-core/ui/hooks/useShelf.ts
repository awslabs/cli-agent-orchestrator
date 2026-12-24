import { useCallback, useEffect, useRef, useState } from 'react'
import type { ShelfError } from '../api'
import type { ShelfResponse, Unchanged } from '../types'

export const POLL_MS = 5000
const MIN_POLL_MS = 3000
const MAX_POLL_MS = 60000
const MAX_BACKOFF_MS = 60000

/** The poll interval the backend sent (the poll_seconds setting), bounded to 3..60 s; 5 s when absent. */
export function pollMs(intervalSeconds: number | undefined): number {
  if (typeof intervalSeconds !== 'number' || !Number.isFinite(intervalSeconds)) return POLL_MS
  return Math.min(MAX_POLL_MS, Math.max(MIN_POLL_MS, intervalSeconds * 1000))
}

export interface ShelfState {
  data: ShelfResponse | null
  /** Date.now() when `data` arrived; with `data.generated_at` it gives the browser-to-backend clock skew. */
  receivedAt: number
  /** Set when the last request to the app backend failed; `data` keeps the last good shelf. */
  error: ShelfError | null
  loading: boolean
  /** Fetch now (after an action). */
  refresh: () => void
}

const isUnchanged = (r: ShelfResponse | Unchanged): r is Unchanged => (r as Unchanged).unchanged === true

/** Runs `fn` once after `ms` and gives back a function that cancels it. A host whose own timers
 *  must be used (for example, timers that the host clears when it unloads the page) supplies one. */
export interface PollTimer {
  set(fn: () => void, ms: number): () => void
}

const browserTimer: PollTimer = {
  set(fn, ms) {
    const t = setTimeout(fn, ms)
    return () => clearTimeout(t)
  },
}

/** The host's adapter. `apiFn` and `toError` are effect dependencies: each must keep one identity
 *  across renders (module scope, `useCallback` or `useMemo`). An inline function is new on every
 *  render, so each render would restart the poll at once and skip the backoff. */
export interface UseShelfOpts {
  /** Read the shelf; `since` is the last revision seen, or null for a full read. Must be stable. */
  apiFn: (since: number | null, signal?: AbortSignal) => Promise<ShelfResponse | Unchanged>
  /** Turn a thrown value into a `ShelfError`. Must be stable. */
  toError: (e: unknown) => ShelfError
  /** False stops the poll. */
  enabled: boolean
  /** The timer for the next read; the browser's `setTimeout` when absent. Must be stable. */
  timer?: PollTimer
}

export function useShelfCore(opts: UseShelfOpts): ShelfState {
  const { apiFn, toError, enabled } = opts
  const pollTimer = opts.timer ?? browserTimer
  const [data, setData] = useState<ShelfResponse | null>(null)
  const [receivedAt, setReceivedAt] = useState(0)
  const [error, setError] = useState<ShelfError | null>(null)
  const [loading, setLoading] = useState(true)
  const revision = useRef<number | null>(null)
  const failures = useRef(0)
  const interval = useRef(POLL_MS)
  const cancel = useRef<(() => void) | null>(null)
  const ctrl = useRef<AbortController | null>(null)
  const loop = useRef<(() => void) | null>(null)

  useEffect(() => {
    if (!enabled) return
    let dead = false
    const visible = () => document.visibilityState !== 'hidden'

    const schedule = () => {
      if (dead || !visible()) return
      const every = interval.current
      const wait = failures.current === 0 ? every : Math.min(MAX_BACKOFF_MS, every * 2 ** failures.current)
      cancel.current = pollTimer.set(run, wait)
    }
    const run = async () => {
      if (dead || !visible()) return
      cancel.current?.()
      ctrl.current?.abort()
      const c = new AbortController()
      ctrl.current = c
      try {
        const r = await apiFn(revision.current, c.signal)
        if (dead || c.signal.aborted) return
        failures.current = 0
        setError(null)
        if (!isUnchanged(r)) {
          revision.current = r.revision
          interval.current = pollMs(r.interval_seconds)
          setData(r)
          setReceivedAt(Date.now())
        }
      } catch (e) {
        if (dead || c.signal.aborted) return
        failures.current += 1
        setError(toError(e))
      } finally {
        if (!dead && !c.signal.aborted) setLoading(false)
      }
      schedule()
    }
    loop.current = run
    const onVisibility = () => {
      if (visible()) run()
      else {
        cancel.current?.()
        ctrl.current?.abort()
      }
    }
    document.addEventListener('visibilitychange', onVisibility)
    if (visible()) run()
    return () => {
      dead = true
      loop.current = null
      document.removeEventListener('visibilitychange', onVisibility)
      cancel.current?.()
      ctrl.current?.abort()
    }
  }, [apiFn, toError, enabled, pollTimer])

  const refresh = useCallback(() => {
    // Force a full read: an action may have changed things without a revision bump we have seen.
    revision.current = null
    loop.current?.()
  }, [])

  return { data, receivedAt, error, loading, refresh }
}
