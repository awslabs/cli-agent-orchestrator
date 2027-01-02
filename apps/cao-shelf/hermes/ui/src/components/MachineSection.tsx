import { Button, EmptyState } from '@hermes/plugin-sdk'
import { type ReactNode, useCallback, useEffect, useMemo, useState } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import type { PollTimer } from 'shelf-core-ui/hooks/useShelf'
import { useShelfCore } from '../shared/useShelf'
import { MACHINE_TEXT, machineNotice, machineView } from '../shared/machines'
import { groupByTier, tierItems } from 'shelf-core-ui/logic/shelf'
import type { ShelfResponse } from 'shelf-core-ui/types'
import { ShelfContext } from '../context'
import { type HostMachine, getHost, placeKey, retainRoute } from '../machines'
import { useShelfNow } from '../clock'
import { useNeedsNotice } from '../needs'
import { CaoScope, PanelScopeContext, SectionContext, StopScopeContext, useKeepDrafts, useOwner, usePageOwner, usePanel } from '../owner'
import { toRpcShelfError } from '../rpc'
import { StartHold } from './StartHold'
import { AllHistory } from './AllHistory'
import { SessionCard } from './SessionCard'
import { HonestLine, TierToggles } from './TierToggles'

const never = () => Promise.reject(new Error(MACHINE_TEXT.notConnected))

/** What a section tells the page for its header and its live region: how many of its sessions
 *  need you, and the sentence for the ones that just started to ("" when none did). */
export interface SectionSummary {
  needs: number
  said: string
}

/** The section's Clean up stale (Copilot 5097499118): the page owner's Stop operation, as a card's
 *  Stop here, pinned to this section's adapter and route key, so the dialog outlives the section,
 *  a read that removes the stopped sessions and a switch of page kind. */
function SectionCleanup({ data, routeKey, label, api, off, refresh }: {
  data: ShelfResponse
  routeKey: string
  label: string
  api: ShelfApi
  off: string | null
  refresh: () => void
}) {
  const owner = usePageOwner()
  const stale = (data.counts && data.counts.by_tier.stale) || 0
  if (!owner || data.sessions.length === 0) return null
  const busy = owner.stopping === 'planning' ? MACHINE_TEXT.stopPlanning : owner.stopping ? MACHINE_TEXT.stopBusy : null
  const why = off ?? busy
  return (
    <Button
      variant="destructiveOutline"
      size="sm"
      aria-haspopup="dialog"
      onClick={() => owner.beginStop({ key: routeKey, label, api, session: null, refresh })}
      disabled={Boolean(why) || stale === 0}
      title={why ?? undefined}
    >
      {`Clean up stale (${stale})...`}
    </Button>
  )
}

/** The section's All history button and panel, read through the section's own adapter. */
function SectionHistory({ data, children }: { data: ShelfResponse; children?: ReactNode }) {
  const [open, toggle] = usePanel('all-history')
  return (
    <>
      <div className="flex items-center gap-2">
        {children}
        <Button variant="outline" size="sm" aria-expanded={open} onClick={toggle}>
          {`All history${data.history_total == null ? '' : ` (${data.history_total} closed helpers)`}`}
        </Button>
      </div>
      {/* keyed by the CAO address, as on the one-machine page */}
      {open ? <AllHistory key={data.cao.base_url} /> : null}
    </>
  )
}

/** One machine's part of the page: its name, its status line and its sessions. It has its own
 *  poll and its own `ShelfContext`, so Ask, Answer, Stop and the reads of its cards call this
 *  machine's backend only. The page mounts one per route (`routeKey`) of the current roster, and
 *  only while the route is on it: what must outlive the section (the notice, an open Stop dialog)
 *  is the page owner's (`owner.tsx`). */
export function MachineSection({ routeKey, machine, api, timer, onReason, onNotice, onSummary, onRefresh }: {
  routeKey: string
  machine: HostMachine
  api: ShelfApi | null
  timer: PollTimer
  /** Told why this route's actions are off (null: on; undefined: gone), so Start offers, and an
   *  open Stop dialog of this route stops, only while its view is available. */
  onReason: (key: string, reason: string | null | undefined) => void
  onNotice: (msg: string) => void
  /** Told this section's summary for the page (undefined: the section is gone). */
  onSummary: (key: string, summary: SectionSummary | undefined) => void
  /** Told how to read this section's shelf again now (undefined: the section is gone). */
  onRefresh?: (key: string, refresh: (() => void) | undefined) => void
}) {
  // one tier choice for the page: the one-machine page's, kept by the page owner
  const { tiers, toggleTier } = useOwner()
  const enabled = machine.reach === 'ready' && api !== null
  const apiFn = useMemo(() => (api ? () => api.shelf(null) : never), [api])
  const { data, receivedAt, error, refresh } = useShelfCore({ apiFn, toError: toRpcShelfError, enabled, timer })
  // What the poll held while this machine could not be read is not shown again when it can: the
  // poll keeps its last answer, and a machine that comes back shows a read (and actions) only once
  // a fresh one answers. Kept while rendering, so no render shows the old read.
  const [held, setHeld] = useState<{ data: unknown; error: unknown }>({ data: null, error: null })
  if (!enabled && (held.data !== data || held.error !== error)) setHeld({ data, error })
  const shelf = enabled && data !== held.data ? (data as ShelfResponse | null) : null
  const view = machineView(machine, shelf, enabled && error !== held.error ? error : null)
  const { id, label } = machine

  useEffect(() => onReason(routeKey, view.disabledReason), [routeKey, view.disabledReason, onReason])
  // Where the page owner holds what this route's cards hold (drafts, drawers) and the one-machine
  // page's Stop of this machine and profile (`placeKey`): the one-machine page uses the same key
  // from its first read, so nothing moves at a switch. Its reason is told there too, so a Stop
  // opened on the one-machine page stays on here. A Stop opened here keeps the route key: its
  // adapter is this route's, so it goes off once the route is not on the page.
  const place = machine.route ? placeKey(machine.route.connectionId, machine.route.profile) : ''
  useEffect(() => { if (place) onReason(place, view.disabledReason) }, [place, view.disabledReason, onReason])
  useEffect(() => () => { if (place) onReason(place, undefined) }, [place, onReason])
  useEffect(() => {
    onRefresh?.(routeKey, refresh)
    return () => onRefresh?.(routeKey, undefined)
  }, [routeKey, refresh, onRefresh])
  useEffect(() => () => onReason(routeKey, undefined), [routeKey, onReason])

  // the route's socket stays open while it can be read, so each poll does not dial it again; a
  // machine that is not connected is never retained (that would open it). The route is this
  // section's for its whole life: the page mounts another section for another route.
  const [route] = useState(machine.route)
  // a route read over REST only has no gateway socket of its own to keep
  const retained = enabled && machine.door !== 'rest' ? route : null
  useEffect(() => retainRoute(getHost(), retained), [retained])

  const cards = shelf && view.showSessions ? shelf : null
  const now = useShelfNow(cards ? cards.generated_at : undefined, receivedAt)
  // the drafts of this route's cards (`useDraft`) end with their session in a read that shows them
  useKeepDrafts(place || null, cards)
  const announce = useCallback((msg: string) => onNotice(machineNotice(label, msg)), [label, onNotice])
  const ctx = useMemo(() => (api ? {
    api,
    disabledReason: view.disabledReason,
    reasonId: undefined,
    announce,
    refresh,
    now,
  } : null), [api, view.disabledReason, announce, refresh, now])

  const sectionValue = useMemo(() => ({ key: routeKey, label }), [routeKey, label])

  // the page's NEEDS YOU count and live region count only what this section shows
  const said = useNeedsNotice(cards)
  const needs = (cards && cards.counts && cards.counts.by_tier.needs_you) || 0
  const summaryText = said ? machineNotice(label, said) : ''
  useEffect(() => onSummary(routeKey, { needs, said: summaryText }), [routeKey, needs, summaryText, onSummary])
  useEffect(() => () => onSummary(routeKey, undefined), [routeKey, onSummary])

  const sessions = (cards && cards.sessions) || []
  const visible = sessions.filter(s => tiers[s.tier])
  const groups = visible.length > 0 ? groupByTier(visible) : null

  return (
    <section className="flex flex-col gap-2" aria-label={label} data-machine={id}>
      <div>
        <div className="font-medium">{label}</div>
        <div className="text-(--ui-text-tertiary)" data-machine-status={id}>{view.line}</div>
        {cards && cards.counts ? (
          // this machine's counts; the choice is the page's, so a toggle here applies everywhere
          <>
            <TierToggles data={cards} visible={tiers} onToggle={toggleTier} />
            <HonestLine data={cards} />
          </>
        ) : null}
      </div>
      {/* a Start on this machine (any profile) that is not resolved yet holds its Start
          (`starts.ts`; this section's reads, through its adapter, count for it), and says why */}
      <StartHold connection={machine.route?.connectionId ?? id} id={id} />
      {shelf && shelf.stale_snapshot && shelf.last_good_at && view.showSessions ? (
        <div className="text-(--ui-text-secondary)">{MACHINE_TEXT.lastRead}</div>
      ) : null}
      {ctx && cards ? (
        <SectionContext.Provider value={sectionValue}>
        <StopScopeContext.Provider value={sectionValue}>
        <PanelScopeContext.Provider value={place}>
        <ShelfContext.Provider value={ctx}>
          <CaoScope base={cards.cao.base_url}>
          {groups ? (
            tierItems(cards).filter(([tier]) => tiers[tier]).map(([tier, tierLabel]) => {
              const rows = groups[tier]
              if (!rows.length) return null
              return (
                <div key={tier} className="flex flex-col gap-2">
                  <div className="text-xs font-medium text-(--ui-text-tertiary)">
                    {tier === 'stale' ? `${tierLabel}, dimmed` : tierLabel}
                  </div>
                  {rows.map(session => (
                    // keyed by the CAO address too, as on the one-machine page
                    <SessionCard key={`${cards.cao.base_url}/${session.name}`} session={session} />
                  ))}
                </div>
              )
            })
          ) : (
            <EmptyState
              title={MACHINE_TEXT.noSessions}
              description={sessions.length > 0 ? MACHINE_TEXT.tiersHidden : undefined}
            />
          )}
          </CaoScope>
          <SectionHistory data={cards}>
            <SectionCleanup data={cards} routeKey={routeKey} label={label} api={api!} off={view.disabledReason} refresh={refresh} />
          </SectionHistory>
        </ShelfContext.Provider>
        </PanelScopeContext.Provider>
        </StopScopeContext.Provider>
        </SectionContext.Provider>
      ) : null}
    </section>
  )
}
