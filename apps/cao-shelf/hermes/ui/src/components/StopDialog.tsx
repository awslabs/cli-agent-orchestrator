import { Button, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@hermes/plugin-sdk'
import { useId, useState } from 'react'
import { MACHINE_TEXT } from 'shelf-core-ui/logic/machines'
import { OUTCOME } from 'shelf-core-ui/logic/stops'
import type { Session } from 'shelf-core-ui/types'
import { messageOf } from '../api'
import { useShelfCtx } from '../context'
import { useHoldPage } from '../owner'
import { resultUnknown } from '../rpc'

interface PlanSession {
  name: string
  last_active: string
  working: boolean
  terminals: Array<{ role: string; label?: string; id: string; status: string }>
}

/** A Stop whose plan is still being read: says so, and Cancel ends the operation (nothing was
 *  stopped: a plan only reads). */
export function StopPlanning({ session, onCancel }: { session: Session; onCancel: () => void }) {
  return (
    <Dialog open={true} onOpenChange={(open: boolean) => { if (!open) onCancel() }}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Stop {session.name}?</DialogTitle>
          <DialogDescription>{MACHINE_TEXT.planning}</DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button variant="outline" onClick={onCancel}>Cancel</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

/** `off`: why its machine takes no stop now (the page owner's view of the route it opened on; null:
 *  it does). The one-machine page passes none, as before. */
export function StopDialog({ session, plan, onClose, onNotice, off = null }: {
  session: Session
  plan: Record<string, unknown>
  onClose: () => void
  onNotice: (msg: string) => void
  off?: string | null
}) {
  useHoldPage()
  const { api } = useShelfCtx()
  const row = ((plan.sessions as PlanSession[] | undefined) || []).find(s => s.name === session.name)
  const [busy, setBusy] = useState(false)
  const needAck = Boolean(row && row.working)
  const [ack, setAck] = useState(false)
  const offId = useId()
  const confirm = () => {
    if (!row || (needAck && !ack) || off) return
    setBusy(true)
    api.stopExecute({
      plan_id: plan.plan_id as string,
      sessions: [
        needAck
          ? { name: row.name, last_active: row.last_active, acknowledge_working: true }
          : { name: row.name, last_active: row.last_active },
      ],
    })
      .then(res => {
        const one = (res.results || [])[0]
        const said = one ? OUTCOME[one.outcome as keyof typeof OUTCOME] || one.outcome : 'not confirmed'
        onNotice(`${session.name}: ${said}${one?.message ? ` (${one.message})` : ''}`)
        onClose()
      })
      .catch(err => {
        onNotice(messageOf(err))
        if (resultUnknown(err)) onClose() // it may have stopped: no blind second press
      })
      .finally(() => setBusy(false))
  }
  const terminals = (row && row.terminals) || []
  return (
    <Dialog
      open={true}
      onOpenChange={(open: boolean) => {
        if (!open && !busy) onClose()
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Stop {session.name}?</DialogTitle>
          <DialogDescription>
            {row && row.working
              ? 'This session is working or waiting for an answer. Stopping ends it in CAO.'
              : 'Stopping ends this session and its terminals in CAO.'}
          </DialogDescription>
        </DialogHeader>
        <div className="text-(--ui-text-secondary)">
          {terminals.map(t => `${t.role} ${t.label || t.id} (${t.status})`).join(', ') || 'No terminals listed.'}
        </div>
        {needAck ? (
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={ack}
              disabled={busy}
              onChange={(e: React.ChangeEvent<HTMLInputElement>) => setAck(e.target.checked)}
            />
            <span>I understand this throws away work in progress.</span>
          </label>
        ) : null}
        {/* why Stop is off, as text: a disabled button cannot take the focus, so its title alone is
            not read to a keyboard user, and the section that said it may be gone (Copilot 5064862723) */}
        {off ? <div id={offId} className="text-(--ui-text-secondary)" data-testid="stop-off">{off}</div> : null}
        <DialogFooter>
          <Button variant="outline" disabled={busy} onClick={onClose}>Cancel</Button>
          <Button
            variant="destructive"
            disabled={busy || !row || (needAck && !ack) || Boolean(off)}
            title={off || undefined}
            aria-describedby={off ? offId : undefined}
            onClick={confirm}
          >
            Stop session
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
