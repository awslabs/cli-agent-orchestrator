import { useCallback, useEffect, useRef, useState } from 'react'

export interface PollerOptions {
  /** False pauses the poller entirely. Default true. */
  enabled?: boolean
  /** The longest wait between attempts after repeated failures. Default 60 s. */
  maxBackoffMs?: number
}

export interface Poller {
  /** When the callback last succeeded (ms since the epoch), or null. */
  lastUpdated: number | null
  /** When the last successful callback began (ms since the epoch), or null. */
  lastStarted: number | null
  /** True after a failed attempt, until one succeeds. */
  stale: boolean
  /** Run now, for example right after the user acted. */
  refresh: () => void
}

/**
 * Runs `callback` now, then again `intervalMs` after each run, while the page
 * is visible.
 *
 * - A hidden page makes no calls. On a phone, a background tab that keeps
 *   polling spends data and battery for nothing, and iOS Safari may suspend it
 *   anyway.
 * - It runs at once when the page becomes visible again, comes back from the
 *   back-forward cache (`pageshow`), or comes back online.
 * - After a failure (the callback throws or rejects), it waits twice as long
 *   each time, up to `maxBackoffMs`, and reports `stale` until a run succeeds.
 * - Runs never overlap. A refresh asked for during a run happens right after it.
 *
 * The latest `callback` is always the one called, so callers need not memoise it.
 */
export function usePoller(
  callback: () => unknown,
  intervalMs: number,
  { enabled = true, maxBackoffMs = 60_000 }: PollerOptions = {},
): Poller {
  const latest = useRef(callback)
  latest.current = callback
  const active = useRef(false)
  const [state, setState] = useState<{ lastUpdated: number | null; lastStarted: number | null; failures: number }>({ lastUpdated: null, lastStarted: null, failures: 0 })
  const refreshRef = useRef<() => void>(() => {})

  useEffect(() => {
    if (!enabled) return
    let timer: ReturnType<typeof setTimeout> | undefined
    let running = false
    let again = false
    let disposed = false
    let failures = 0
    const visible = () => document.visibilityState !== 'hidden'
    const clear = () => {
      if (timer !== undefined) clearTimeout(timer)
      timer = undefined
    }
    const schedule = () => {
      clear()
      if (disposed || !visible()) return
      const delay = failures === 0 ? intervalMs : Math.min(intervalMs * 2 ** failures, maxBackoffMs)
      timer = setTimeout(() => { void run() }, delay)
    }
    const run = async () => {
      if (disposed || !visible()) return
      if (active.current) { if (running) again = true; return }
      clear()
      running = true
      active.current = true
      const startedAt = Date.now()
      try {
        await latest.current()
        failures = 0
        if (!disposed) setState({ lastUpdated: Date.now(), lastStarted: startedAt, failures: 0 })
      } catch {
        failures += 1
        if (!disposed) setState(s => ({ ...s, failures }))
      } finally {
        running = false
        active.current = false
        if (disposed) refreshRef.current()
        else if (again) { again = false; void run() } else schedule()
      }
    }
    const onVisibility = () => { if (visible()) void run(); else clear() }
    const onResume = () => { if (visible()) void run() }

    refreshRef.current = () => { void run() }
    void run()
    document.addEventListener('visibilitychange', onVisibility)
    window.addEventListener('pageshow', onResume)
    window.addEventListener('online', onResume)
    return () => {
      disposed = true
      clear()
      refreshRef.current = () => {}
      document.removeEventListener('visibilitychange', onVisibility)
      window.removeEventListener('pageshow', onResume)
      window.removeEventListener('online', onResume)
    }
  }, [enabled, intervalMs, maxBackoffMs])

  const refresh = useCallback(() => refreshRef.current(), [])
  return { lastUpdated: state.lastUpdated, lastStarted: state.lastStarted, stale: state.failures > 0, refresh }
}
