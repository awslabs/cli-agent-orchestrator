import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { api } from '../../api'
import { usePoller } from '../../hooks/usePoller'
import { cleanTerminalText } from '../terminal/text'

// An agent's recent output as plain text: the rolling buffer since the last
// input, wrapped, at 16 px, so it reads on a phone without pinch-zoom
// (the xterm stays available as "Live terminal"). It refreshes every 3 s while
// the agent works and every 10 s otherwise, and never while the page is hidden.

const STEP = 200
const BUSY_MS = 3000
const IDLE_MS = 10_000

export interface Lines {
  text: string
  total: number
  shown: number
}

/** The last `n` lines of `text`, ignoring trailing blank lines. */
export function lastLines(text: string, n: number): Lines {
  const lines = text.split('\n')
  while (lines.length > 0 && lines[lines.length - 1].trim() === '') lines.pop()
  const shown = Math.min(n, lines.length)
  return { text: lines.slice(lines.length - shown).join('\n'), total: lines.length, shown }
}

interface LatestOutputProps {
  terminalId: string
  /** True while the agent is processing: refresh more often. */
  busy: boolean
  /** Change it to refetch at once, for example after a message was sent. */
  refreshToken?: number
  /** Little height to spare (the keyboard is open in landscape): output only. */
  compact?: boolean
}

export function LatestOutput({ terminalId, busy, refreshToken = 0, compact = false }: LatestOutputProps) {
  const [raw, setRaw] = useState<string | null>(null)
  const [limit, setLimit] = useState(STEP)
  const logRef = useRef<HTMLPreElement>(null)
  const atBottom = useRef(true)

  const poller = usePoller(async () => {
    const result = await api.getTerminalOutput(terminalId, 'full')
    setRaw(cleanTerminalText(result?.output ?? ''))
  }, busy ? BUSY_MS : IDLE_MS)

  useEffect(() => {
    if (refreshToken) {
      atBottom.current = true
      poller.refresh()
    }
  }, [refreshToken])

  useEffect(() => {
    setRaw(null)
    setLimit(STEP)
    atBottom.current = true
  }, [terminalId])

  const view = useMemo(() => (raw === null ? null : lastLines(raw, limit)), [raw, limit])

  // Follow new output, unless the user has scrolled up to read.
  useLayoutEffect(() => {
    const el = logRef.current
    if (el && atBottom.current) el.scrollTop = el.scrollHeight
  }, [view?.text])

  // The pane shrinks when the soft keyboard opens (the screen follows the
  // visual viewport). Stay at the end of the output then too, so the prompt
  // being answered stays in view.
  const hasLog = view !== null && view.total > 0
  useEffect(() => {
    const el = logRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(() => {
      if (atBottom.current) el.scrollTop = el.scrollHeight
    })
    observer.observe(el)
    return () => observer.disconnect()
  }, [hasLog])

  const onScroll = () => {
    const el = logRef.current
    if (el) atBottom.current = el.scrollTop + el.clientHeight >= el.scrollHeight - 24
  }

  const earlier = view ? view.total - view.shown : 0
  const updated = poller.lastUpdated ? new Date(poller.lastUpdated).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }) : null

  return (
    <section aria-label="Output" className="flex min-h-0 flex-1 flex-col">
      {!compact && <div className="flex items-center justify-between gap-3 px-3 py-1.5 text-sm text-gray-500">
        <span>
          {view && view.total > 0 && (view.shown < view.total
            ? `Showing ${view.shown} of ${view.total} recent lines since the last input`
            : `${view.total} recent line${view.total === 1 ? '' : 's'} since the last input`)}
        </span>
        {updated && <span className="shrink-0">Updated {updated}</span>}
      </div>}
      {poller.stale && (
        <p role="status" className="mx-3 mb-1 rounded-md bg-amber-900/30 px-3 py-1.5 text-sm text-amber-200">
          {raw === null ? 'Couldn’t load the output. Retrying…' : 'Couldn’t refresh; showing the last output received. Retrying…'}
        </p>
      )}
      {earlier > 0 && !compact && (
        <div className="flex flex-wrap gap-2 px-3 pb-1">
          {earlier > STEP && (
            <button type="button" onClick={() => { atBottom.current = false; setLimit(l => l + STEP) }}
              className="min-h-11 rounded-lg bg-gray-800 px-3 text-sm text-gray-200 active:bg-gray-700">
              {`Show ${STEP} earlier lines`}
            </button>
          )}
          <button type="button" onClick={() => { atBottom.current = false; setLimit(Number.MAX_SAFE_INTEGER) }}
            className="min-h-11 rounded-lg bg-gray-800 px-3 text-sm text-gray-200 active:bg-gray-700">
            {`Show ${view!.total} recent lines`}
          </button>
        </div>
      )}
      {view === null ? (
        !poller.stale && <p className="px-3 py-2 text-base text-gray-500">Loading output…</p>
      ) : view.total === 0 ? (
        <p className="px-3 py-2 text-base text-gray-500">No output yet.</p>
      ) : (
        <pre
          ref={logRef}
          role="log"
          aria-label="Latest output"
          onScroll={onScroll}
          className="min-h-0 flex-1 overflow-y-auto overscroll-contain whitespace-pre-wrap break-words px-3 py-2 font-mono text-base leading-relaxed text-gray-200"
        >
          {view.text}
        </pre>
      )}
    </section>
  )
}
