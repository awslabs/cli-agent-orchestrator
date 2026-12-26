import { Button, EmptyState } from '@hermes/plugin-sdk'
import { useMemo, useState } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import type { PollTimer } from 'shelf-core-ui/hooks/useShelf'
import { MACHINE_TEXT, defaultMachine } from 'shelf-core-ui/logic/machines'
import { makeApi } from '../api'
import { getCtx } from '../ctx'
import { type HostMachine, getHost, preferredMachines, restTargets, routeKey, routeRequest } from '../machines'
import { useOwner } from '../owner'
import { makeRpcApi, restOnly, withRestFallback } from '../rpc'
import { MachineSection } from './MachineSection'
import { type StartMachine, StartDialog } from './StartDialog'

const PAGE = 'flex h-full flex-col gap-3 overflow-auto p-4 text-sm text-(--ui-text-primary)'

/** The page until the first read of the machines answers. It reads nothing over
 *  `pluginCtx.rest()`, so the page does not change kind under the user. */
export function ReadingMachines() {
  return (
    <div className={PAGE}>
      <EmptyState title={MACHINE_TEXT.reading} />
    </div>
  )
}

/** The page when Hermes Desktop has two or more machines connected: one section per machine, each
 *  read from that machine's own backend, and a Start dialog with a Machine field. */
export function MachinesPage({ machines, timer }: { machines: HostMachine[]; timer: PollTimer }) {
  const [showStale, setShowStale] = useState(false)
  const [start, setStart] = useState<{ default: string } | null>(null)
  // the page owner holds the notice and why each route's actions are off (null: on; a route that
  // has not reported yet is not startable): both outlive this page and its sections
  const { notice, announce, reasons, report } = useOwner()
  const rest = useMemo(() => makeApi(getCtx().rest), [])
  // the adapters of the last render, by machine, route and door
  const [kept] = useState(() => new Map<string, ShelfApi>())

  // One adapter per machine and route, kept across reads of the machines: a change on one machine
  // (its label, its reach, its route) does not give another machine a new adapter, so that
  // machine's poll is not restarted. A new route gets a new adapter. Only the machines of the
  // current roster have one: a machine that left has no section, no poll and no Start choice.
  const apis = useMemo(() => {
    const host = getHost()
    const next = new Map<string, ShelfApi>()
    const byKey = new Map<string, ShelfApi>()
    for (const m of machines) {
      if (!m.route || !host?.requestProfile) continue
      const key = routeKey(m)
      const route = m.route
      const door = `${key}\n${m.door ?? 'gateway'}`
      const reaches = () => restTargets(getHost(), route)
      next.set(door, kept.get(door) ?? (m.door === 'rest'
        ? restOnly(rest, reaches)
        : withRestFallback(makeRpcApi(routeRequest(host, route)), rest, reaches)))
      byKey.set(key, next.get(door)!)
    }
    kept.clear()
    next.forEach((api, door) => kept.set(door, api))
    return byKey
  }, [machines, kept, rest])

  const choices: StartMachine[] = machines.flatMap(m => {
    const key = routeKey(m)
    const api = apis.get(key)
    return api ? [{ id: m.id, key, label: m.label, api, ready: reasons[key] === null }] : []
  })
  const startable = choices.filter(m => m.ready).map(m => m.id)
  const noStart = startable.length === 0

  const openStart = () => {
    // the focused agent's machine, read when the dialog opens; the page never changes the focus
    setStart({ default: defaultMachine(startable, preferredMachines(getHost())) })
  }

  return (
    <div className={PAGE}>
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
      {machines.map(m => {
        const key = routeKey(m)
        // keyed by the route: another profile on the same machine is a new section, so no card,
        // read or action state of the old route carries over
        return (
          <MachineSection
            key={key}
            routeKey={key}
            machine={m}
            api={apis.get(key) ?? null}
            timer={timer}
            showStale={showStale}
            onReason={report}
            onNotice={announce}
          />
        )
      })}
      {start ? (
        <StartDialog
          machines={choices}
          defaultMachine={start.default}
          onClose={() => setStart(null)}
          onNotice={announce}
        />
      ) : null}
    </div>
  )
}
