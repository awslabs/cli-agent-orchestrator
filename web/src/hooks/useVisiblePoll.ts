import { useEffect, useRef } from 'react'

/**
 * Runs `callback` now and every `intervalMs` while the page is visible.
 *
 * A hidden page makes no calls: on a phone, a background tab that keeps
 * polling spends data and battery for nothing, and iOS Safari may suspend it
 * anyway. When the page becomes visible again, or comes back from the
 * back-forward cache (`pageshow`) or from offline (`online`), it refreshes at
 * once and the interval restarts.
 *
 * The latest `callback` is always the one called, so callers need not memoise it.
 */
export function useVisiblePoll(callback: () => void, intervalMs: number): void {
  const latest = useRef(callback)
  latest.current = callback

  useEffect(() => {
    let timer: ReturnType<typeof setInterval> | undefined
    const visible = () => document.visibilityState !== 'hidden'
    const stop = () => {
      if (timer !== undefined) clearInterval(timer)
      timer = undefined
    }
    const start = () => {
      stop()
      latest.current()
      timer = setInterval(() => latest.current(), intervalMs)
    }
    const onVisibility = () => (visible() ? start() : stop())
    const onResume = () => { if (visible()) start() }

    if (visible()) start()
    document.addEventListener('visibilitychange', onVisibility)
    window.addEventListener('pageshow', onResume)
    window.addEventListener('online', onResume)
    return () => {
      stop()
      document.removeEventListener('visibilitychange', onVisibility)
      window.removeEventListener('pageshow', onResume)
      window.removeEventListener('online', onResume)
    }
  }, [intervalMs])
}
