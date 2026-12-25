import { Button } from '@hermes/plugin-sdk'
import { useEffect, useState } from 'react'
import { ageWords, helperName } from 'shelf-core-ui/format'
import type { HistoryResponse, HistoryRows } from 'shelf-core-ui/types'
import { messageOf } from '../api'
import { useShelfCtx } from '../context'

/** `GET .../history/{id}/rows` answers at most this many rows, newest first. */
export const MAX_ROWS = 3

/** The backend cuts each row's text at this many characters (`ROW_TEXT_CAP`). */
export const ROW_TEXT_CAP = 2000

/** "12 min ago", or "time unknown" when the backend sent no readable time (it sends "" then). */
export const when = (iso: string, now: string) => {
  const age = ageWords(iso, now)
  return age === 'age unknown' ? 'time unknown' : `${age} ago`
}

const rowsWord = (n: number) => `${n} ${n === 1 ? 'row' : 'rows'}`

/** The inbox rows of one closed helper, read when the user opens them. */
function Rows({ session, terminalId }: { session: string; terminalId: string }) {
  const { api, now } = useShelfCtx()
  const [rows, setRows] = useState<HistoryRows['rows'] | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    let dead = false
    api
      .historyRows(session, terminalId)
      .then(r => { if (!dead) setRows(r.rows) })
      .catch(e => { if (!dead) setError(messageOf(e)) })
    return () => { dead = true }
  }, [api, session, terminalId])
  if (error) return <div className="text-destructive">{error}</div>
  if (!rows) return <div className="text-(--ui-text-tertiary)">Loading rows…</div>
  return (
    <div className="flex flex-col gap-1 pl-3 text-xs" data-testid="history-rows">
      {/* the backend sends at most the 3 newest rows, each cut at 2000 characters without a mark
          (api-contract.md, cao_shelf/history.py row_text), so the list says both */}
      <div className="text-(--ui-text-tertiary)">
        The newest rows, up to {MAX_ROWS}, each cut at {ROW_TEXT_CAP.toLocaleString('en-US')} characters:
      </div>
      {rows.length === 0 ? <div>No rows.</div> : null}
      {rows.map(r => (
        // pre-wrap: a reply's own line breaks stay
        <div key={String(r.id)} className="whitespace-pre-wrap">
          {when(r.created_at, now)} [{r.status}] {r.text}
        </div>
      ))}
    </div>
  )
}

/** The closed helpers of one session, rebuilt by the backend from the conductor's inbox. */
export function HistoryDrawer({ session }: { session: string }) {
  const { api, now } = useShelfCtx()
  const [h, setH] = useState<HistoryResponse | null>(null)
  const [error, setError] = useState('')
  const [open, setOpen] = useState<Record<string, boolean>>({})

  useEffect(() => {
    let dead = false
    api
      .history(session)
      .then(r => { if (!dead) setH(r) })
      .catch(e => { if (!dead) setError(messageOf(e) || 'History could not be read.') })
    return () => { dead = true }
  }, [api, session])

  return (
    <div className="flex flex-col gap-1 text-xs" role="region" aria-label={`History of ${session}`}>
      <div>
        <span className="font-medium">Closed helpers</span>{' '}
        <span className="text-(--ui-text-tertiary)">rebuilt from inbox rows; their terminals no longer exist</span>
      </div>
      {error ? <div className="text-destructive">{error}</div> : null}
      {!h && !error ? <div className="text-(--ui-text-tertiary)">Loading…</div> : null}
      {h ? (
        <>
          {h.closed.length === 0 ? <div className="text-(--ui-text-tertiary)">none recorded</div> : null}
          <ul className="flex flex-col gap-1">
            {h.closed.map(c => (
              <li key={c.terminal_id}>
                <span className="font-medium">{helperName(c.label, c.terminal_id)}</span>, {rowsWord(c.rows)}, last message{' '}
                {when(c.last_at, now)}, last status: {c.last_status}{' '}
                <Button
                  variant="ghost"
                  size="xs"
                  aria-expanded={!!open[c.terminal_id]}
                  onClick={() => setOpen(o => ({ ...o, [c.terminal_id]: !o[c.terminal_id] }))}
                >
                  inbox rows
                </Button>
                {open[c.terminal_id] ? <Rows session={session} terminalId={c.terminal_id} /> : null}
              </li>
            ))}
          </ul>
          {h.external_senders.length > 0 ? (
            <div className="text-(--ui-text-tertiary)">
              Other senders (still sending, not helpers):{' '}
              {h.external_senders.map(s => `${s.sender_id} (${rowsWord(s.rows)})`).join(', ')}
            </div>
          ) : null}
          {!h.complete ? (
            <div className="text-(--ui-text-tertiary)">
              Only the newest {h.window_rows} inbox rows were read, so older closed helpers may be missing.
            </div>
          ) : null}
        </>
      ) : null}
    </div>
  )
}
