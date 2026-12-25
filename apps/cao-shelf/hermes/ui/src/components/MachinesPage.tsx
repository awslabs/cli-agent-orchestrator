import { Button } from '@hermes/plugin-sdk'
import { useCallback, useMemo, useState } from 'react'
import type { PollTimer } from 'shelf-core-ui/hooks/useShelf'
import { MACHINE_TEXT, defaultMachine } from 'shelf-core-ui/logic/machines'
import { type HostMachine, getHost, preferredMachines, routeRequest } from '../machines'
import { makeRpcApi } from '../rpc'
import { MachineSection } from './MachineSection'
import { type StartMachine, StartDialog } from './StartDialog'

/** The page when Hermes Desktop has two or more machines connected: one section per machine, each
 *  read from that machine's own backend, and a Start dialog with a Machine field. */
export function MachinesPage({ machines, timer }: { machines: HostMachine[]; timer: PollTimer }) {
  const [showStale, setShowStale] = useState(false)
  const [notice, setNotice] = useState('')
  const [start, setStart] = useState<{ default: string } | null>(null)
  const [reasons, setReasons] = useState<Record<string, string | null>>({})

  // one adapter per machine, kept while its route is the same, so its poll is not restarted
  const apis = useMemo(() => {
    const host = getHost()
    return new Map(machines.map(m => [
      m.id,
      m.route && host?.requestProfile ? makeRpcApi(routeRequest(host, m.route)) : null,
    ]))
  }, [machines])

  const onReason = useCallback((id: string, reason: string | null) => {
    setReasons(prev => (prev[id] === reason && id in prev ? prev : { ...prev, [id]: reason }))
  }, [])

  const startable: StartMachine[] = machines.flatMap(m => {
    const api = apis.get(m.id)
    return api && reasons[m.id] === null ? [{ id: m.id, label: m.label, api }] : []
  })
  const noStart = startable.length === 0

  const openStart = () => {
    // the focused agent's machine, read when the dialog opens; the page never changes the focus
    setStart({ default: defaultMachine(startable.map(m => m.id), preferredMachines(getHost())) })
  }

  return (
    <div className="flex h-full flex-col gap-3 overflow-auto p-4 text-sm text-(--ui-text-primary)">
      <div className="flex items-center justify-between gap-2">
        <div className="text-base font-medium">CAO Shelf</div>
        <div className="flex items-center gap-2">
          <Button variant="outline" size="sm" onClick={() => setShowStale(v => !v)}>
            {showStale ? 'Hide stale' : 'Show stale'}
          </Button>
          <Button
            size="sm"
            disabled={noStart}
            title={noStart ? MACHINE_TEXT.noStart : undefined}
            onClick={openStart}
          >
            Start session
          </Button>
        </div>
      </div>
      {notice ? <div className="text-(--ui-text-secondary)">{notice}</div> : null}
      {machines.map(m => (
        <MachineSection
          key={m.id}
          machine={m}
          api={apis.get(m.id) ?? null}
          timer={timer}
          showStale={showStale}
          onReason={onReason}
          onNotice={setNotice}
        />
      ))}
      {start ? (
        <StartDialog
          machines={startable}
          defaultMachine={start.default}
          onClose={() => setStart(null)}
          onNotice={setNotice}
        />
      ) : null}
    </div>
  )
}
