import { useEffect, useMemo, useState } from 'react'
import { ctxSetInterval } from './ctx'

const CLOCK_MS = 15000

/** `Date.now()`, refreshed every `ms` on the host's interval timer (stopped when the page unloads). */
function useClock(ms: number): number {
  const [t, setT] = useState(() => Date.now())
  useEffect(() => ctxSetInterval(() => setT(Date.now()), ms), [ms])
  return t
}

/** The page's clock, on the host's interval timer: the backend's time as of the last read
 *  (`generatedAt`, received at `receivedAt`), moved on by this page's own elapsed time, so history
 *  ages keep moving while the page stays open. The one-machine page and each machine section use it
 *  with their own read. */
export function useShelfNow(generatedAt: string | undefined, receivedAt: number): string {
  const tickMs = useClock(CLOCK_MS)
  return useMemo(() => {
    if (!generatedAt) return new Date(tickMs).toISOString()
    const base = Date.parse(generatedAt)
    if (Number.isNaN(base)) return new Date(tickMs).toISOString()
    return new Date(Math.max(base, tickMs - (receivedAt - base))).toISOString()
  }, [generatedAt, receivedAt, tickMs])
}
