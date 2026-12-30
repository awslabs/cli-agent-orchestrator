import { Badge, Button, EmptyState } from '@hermes/plugin-sdk'
import { useCallback, useMemo, useRef, useState } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import type { PollTimer } from 'shelf-core-ui/hooks/useShelf'
import { MACHINE_TEXT, defaultMachine } from '../shared/machines'
import { makeApi } from '../api'
import { getCtx } from '../ctx'
import { FOCUS_UNKNOWN, type HostMachine, getHost, preferredMachines, readFocus, restTargets, routeCurrent, routeKey, routeRequest } from '../machines'
import { useOwner } from '../owner'
import { makeRpcApi, restOnly, withRestFallback } from '../rpc'
import { onMachine, startHeld, useStarts } from '../starts'
import { MachineSection, type SectionSummary } from './MachineSection'
import { type StartMachine, StartDialog } from './StartDialog'
import { HERMES_CSS } from '../styles'

const PAGE = 'cs-root flex h-full flex-col gap-3 overflow-auto p-4 text-sm text-(--ui-text-primary)'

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
 *  read from that machine's own backend, and a Start dialog with a Machine field. `readAgain` reads
 *  the machines now. */
export function MachinesPage({ machines, timer, readAgain }: { machines: HostMachine[]; timer: PollTimer; readAgain: () => void }) {
  const [start, setStart] = useState<{ default: string } | null>(null)
  // the page owner holds the notice and why each route's actions are off (null: on; a route that
  // has not reported yet is not startable): both outlive this page and its sections
  const { notice, announce, reasons, report, onRoster } = useOwner()
  useStarts()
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

  // One adapter per machine and route, kept across reads of the machines: a change on one machine
  // (its label, its reach, its route) does not give another machine a new adapter, so that
  // machine's poll is not restarted. A new route gets a new adapter. Only the machines of the
  // current roster have one: a machine that left has no section, no poll and no Start choice.
  // A REST fallback goes there only while the page owner's roster has that route ready
  // (`onRoster`, asked at each call: also for a Stop kept after a switch of page kind) and the
  // focus is on it (`restTargets`), asked again right before each request (Copilot on f4a3beec: a
  // Start asks its wait first, and the focus can move before its POST). Its Starts and reads are the
  // machine's (`onMachine`).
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
      const refusal = m.door === 'rest' ? MACHINE_TEXT.otherProfile : MACHINE_TEXT.routeMoved
      const make = () => {
        const rest = makeApi(getCtx().rest, () => (reaches() ? null : refusal))
        return onMachine(m.door === 'rest'
          ? restOnly(rest, reaches)
          : withRestFallback(makeRpcApi(routeRequest(host, route), route.targetProfile), rest, reaches), route.connectionId)
      }
      next.set(door, kept.get(door) ?? make())
      byKey.set(key, next.get(door)!)
    }
    kept.clear()
    next.forEach((api, door) => kept.set(door, api))
    return byKey
  }, [machines, kept, onRoster])

  const choices: StartMachine[] = machines.flatMap(m => {
    const key = routeKey(m)
    const api = apis.get(key)
    const refresh = () => refreshers.current.get(key)?.()
    // a Start on that machine (any profile), not resolved yet, holds its Start (`startHeld`)
    const ready = reasons[key] === null && !startHeld(m.route?.connectionId ?? m.id)
    return api ? [{ id: m.id, key, label: m.label, api, ready, refresh }] : []
  })
  const startable = choices.filter(m => m.ready).map(m => m.id)
  const noStart = startable.length === 0
  // The Start form takes a machine's adapter only while that adapter's route is the machine's route
  // now (Copilot 5070708131): after the focus moved to another profile on it, the last read's
  // adapter is the old profile's. Such a machine stays the default, but its Start is off in the
  // form, and no call goes to its old route. Its route is read again when the dialog opens; the
  // new route's adapter then reads its own profiles before Start is on (`StartDialog`, `listed`).
  // The press of Start asks again (Copilot 5071389505): the focus can move with no render here.
  // While the focus cannot be read, no machine's route is current, so Start is off on each.
  const formChoices = choices.map(c => {
    const m = machines.find(x => x.id === c.id)
    const current = () => !m || routeCurrent(getHost(), m)
    return { ...c, ready: c.ready && current(), current }
  })

  const openStart = () => {
    if (machines.some(m => !routeCurrent(getHost(), m))) readAgain()
    // the focused agent's machine, read when the dialog opens, or none when it cannot start (no
    // other machine in its place); the page never changes the focus
    setStart({ default: defaultMachine(startable, preferredMachines(getHost())) })
  }

  return (
    <div className={PAGE}>
      <style data-cao-shelf="">{HERMES_CSS}</style>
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
          machines={formChoices}
          defaultMachine={start.default}
          onClose={() => setStart(null)}
          onNotice={announce}
          onRouteMoved={readAgain}
          focusUnknown={() => readFocus(getHost()) === FOCUS_UNKNOWN}
        />
      ) : null}
    </div>
  )
}
