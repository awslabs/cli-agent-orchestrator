import { Badge, Button, EmptyState } from '@hermes/plugin-sdk'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import type { PollTimer } from 'shelf-core-ui/hooks/useShelf'
import { MACHINE_TEXT, defaultMachine } from 'shelf-core-ui/logic/machines'
import { makeApi } from '../api'
import { getCtx } from '../ctx'
import { type HostMachine, getHost, preferredMachines, restTargets, routeKey, routeRequest } from '../machines'
import { useOwner } from '../owner'
import { makeRpcApi, restOnly, withRestFallback } from '../rpc'
import { onMachine, startHeld, useStarts } from '../starts'
import { MachineSection, type SectionSummary } from './MachineSection'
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
  const [start, setStart] = useState<{ default: string } | null>(null)
  // the page owner holds the notice and why each route's actions are off (null: on; a route that
  // has not reported yet is not startable): both outlive this page and its sections
  const { notice, announce, reasons, report } = useOwner()
  useStarts()
  const rest = useMemo(() => makeApi(getCtx().rest), [])
  // the adapters of the last render, by machine, route and door
  const [kept] = useState(() => new Map<string, ShelfApi>())
  // each section's NEEDS YOU count and its "needs you" sentence, by route
  const [summaries, setSummaries] = useState<Readonly<Record<string, SectionSummary>>>({})
  const onSummary = useCallback((key: string, summary: SectionSummary | undefined) => {
    setSummaries(prev => {
      if (summary === undefined) {
        if (!(key in prev)) return prev
        const next = { ...prev }
        delete next[key]
        return next
      }
      const was = prev[key]
      return was && was.needs === summary.needs && was.said === summary.said ? prev : { ...prev, [key]: summary }
    })
  }, [])
  // each section's refresh, by route: an unknown Start reads its machine again
  const refreshers = useRef(new Map<string, () => void>())
  const onRefresh = useCallback((key: string, refresh: (() => void) | undefined) => {
    if (refresh) refreshers.current.set(key, refresh)
    else refreshers.current.delete(key)
  }, [])
  const shown = machines.map(m => summaries[routeKey(m)]).filter((x): x is SectionSummary => Boolean(x))
  const needsYou = shown.reduce((n, x) => n + x.needs, 0)
  const said = shown.map(x => x.said).filter(Boolean)

  // Where a REST fallback may go (Copilot 5064422070): asked at each call, with the roster of the
  // last render and while the page is mounted. A route that left the roster, or whose machine is
  // not connected or not ready now, gets no REST call, nor any once the page is gone; the focus
  // check (`restTargets`) is the other half.
  const roster = useRef(machines)
  useLayoutEffect(() => { roster.current = machines })
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const onRoster = useCallback((key: string) =>
    mounted.current && roster.current.some(m => routeKey(m) === key && m.reach === 'ready'), [])

  // One adapter per machine and route, kept across reads of the machines: a change on one machine
  // (its label, its reach, its route) does not give another machine a new adapter, so that
  // machine's poll is not restarted. A new route gets a new adapter. Only the machines of the
  // current roster have one: a machine that left has no section, no poll and no Start choice.
  // Its Starts and reads are the machine's (`onMachine`).
  const apis = useMemo(() => {
    const host = getHost()
    const next = new Map<string, ShelfApi>()
    const byKey = new Map<string, ShelfApi>()
    for (const m of machines) {
      if (!m.route || !host?.requestProfile) continue
      const key = routeKey(m)
      const route = m.route
      const door = `${key}\n${m.door ?? 'gateway'}`
      const reaches = () => onRoster(key) && restTargets(getHost(), route)
      next.set(door, kept.get(door) ?? onMachine(m.door === 'rest'
        ? restOnly(rest, reaches)
        : withRestFallback(makeRpcApi(routeRequest(host, route), route.targetProfile), rest, reaches), route.connectionId))
      byKey.set(key, next.get(door)!)
    }
    kept.clear()
    next.forEach((api, door) => kept.set(door, api))
    return byKey
  }, [machines, kept, rest, onRoster])

  const choices: StartMachine[] = machines.flatMap(m => {
    const key = routeKey(m)
    const api = apis.get(key)
    const refresh = () => refreshers.current.get(key)?.()
    // a Start on that machine not resolved yet holds its Start (`startHeld`)
    const ready = reasons[key] === null && !startHeld(m.route?.connectionId ?? m.id)
    return api ? [{ id: m.id, key, label: m.label, api, ready, refresh }] : []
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
        <div className="flex items-center gap-2 text-base font-medium">
          CAO Shelf
          {/* one count for the page: the sessions that need you on every machine shown */}
          {needsYou > 0 ? (
            <Badge variant="warn" data-testid="needs-you-count">{`NEEDS YOU: ${needsYou}`}</Badge>
          ) : null}
        </div>
        <div className="flex items-center gap-2">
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
      {/* one live region for the page, as on the one-machine page; each sentence names its machine */}
      <div className="text-(--ui-text-secondary)" role="status" aria-live="polite" data-testid="live-region">
        {notice ? <div>{notice}</div> : null}
        {said.length > 0 ? <div data-testid="needs-notice">{said.join(' ')}</div> : null}
      </div>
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
            onReason={report}
            onNotice={announce}
            onSummary={onSummary}
            onRefresh={onRefresh}
          />
        )
      })}
      {/* Settings are read and saved over REST, which reaches only the focused agent's route */}
      <div className="text-(--ui-text-tertiary)" data-testid="settings-note">{MACHINE_TEXT.settingsOneMachine}</div>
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
