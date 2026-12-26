import { Badge, Button, EmptyState, ROUTES_AREA, SIDEBAR_NAV_AREA } from '@hermes/plugin-sdk'
import { useEffect, useMemo, useRef, useState } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { type PollTimer, useShelfCore } from 'shelf-core-ui/hooks/useShelf'
import { groupByTier, loadTiers, TIER_KEY, type TierKey, type TierVisibility, tierItems } from 'shelf-core-ui/logic/shelf'
import type { ShelfResponse } from 'shelf-core-ui/types'
import { MachinesPage, ReadingMachines } from './components/MachinesPage'
import { usePageKind, useMachines } from './useMachines'
import { PageOwner, useOwner } from './owner'
import { makeApi, toShelfError } from './api'
import { AllHistory } from './components/AllHistory'
import { SessionCard } from './components/SessionCard'
import { Settings } from './components/Settings'
import { StartDialog } from './components/StartDialog'
import { HonestLine, TierToggles } from './components/TierToggles'
import { ShelfContext } from './context'
import { type HermesPluginCtx, ctxSetInterval, getCtx, setCtx } from './ctx'

/** The poll runs on the host's interval timer, as a one-shot: the Hermes desktop clears a
 *  plugin's intervals when it unloads the page. */
const hostTimer: PollTimer = {
  set(fn, ms) {
    let done = false
    const stop = ctxSetInterval(() => {
      if (done) return
      done = true
      stop()
      fn()
    }, ms)
    return () => {
      done = true
      stop()
    }
  },
}

const CLOCK_MS = 15000

/** `Date.now()`, refreshed every `ms` on the host's interval timer (stopped when the page unloads). */
function useClock(ms: number): number {
  const [t, setT] = useState(() => Date.now())
  useEffect(() => ctxSetInterval(() => setT(Date.now()), ms), [ms])
  return t
}

function ShelfPage() {
  const [tiers, setTiers] = useState<TierVisibility>(loadTiers)
  // the page owner's notice: a result that comes after the page switched kind is still shown
  const { notice, announce: setNotice } = useOwner()
  const [needsNotice, setNeedsNotice] = useState('')
  const [startOpen, setStartOpen] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [historyOpen, setHistoryOpen] = useState(false)
  const prevNeeds = useRef<Set<string> | null>(null)

  const toggle = (k: TierKey) =>
    setTiers(t => {
      const next = { ...t, [k]: !t[k] }
      try {
        localStorage.setItem(TIER_KEY, JSON.stringify(next))
      } catch {
        /* storage unavailable: the choice lasts for this page view */
      }
      return next
    })

  const api: ShelfApi = useMemo(() => makeApi(getCtx().rest), [])
  // a full read every time, as the page did before it used the shared poll
  const apiFn = useMemo(() => () => api.shelf(null), [api])
  const { data, receivedAt, error, refresh } = useShelfCore({ apiFn, toError: toShelfError, enabled: true, timer: hostTimer })
  const shelf = data as ShelfResponse | null
  const loadError = error ? error.message : ''

  const sessions = useMemo(() => (shelf && shelf.sessions) || [], [shelf])
  const visible = sessions.filter(s => tiers[s.tier])
  const needsYou = (shelf && shelf.counts && shelf.counts.by_tier.needs_you) || 0

  // A session that moves into "needs you" is said once in the live region. The sentence is its own
  // text, apart from the action notices, and is cleared on the next read without a new one, so a
  // session that leaves the tier and comes back changes the region again and is said again.
  useEffect(() => {
    if (!shelf) return
    const now = new Set(sessions.filter(s => s.tier === 'needs_you').map(s => s.name))
    const fresh = prevNeeds.current ? [...now].filter(n => !prevNeeds.current!.has(n)) : []
    setNeedsNotice(fresh.length > 0 ? `${fresh.join(', ')} needs you` : '')
    prevNeeds.current = now
  }, [shelf, sessions])

  // The page's clock, on the host's interval timer: the backend's time as of the last read, moved
  // on by this page's own elapsed time, so history ages keep moving while the page stays open.
  const tickMs = useClock(CLOCK_MS)
  const generatedAt = shelf ? shelf.generated_at : undefined
  const now = useMemo(() => {
    if (!generatedAt) return new Date(tickMs).toISOString()
    const base = Date.parse(generatedAt)
    if (Number.isNaN(base)) return new Date(tickMs).toISOString()
    return new Date(Math.max(base, tickMs - (receivedAt - base))).toISOString()
  }, [generatedAt, receivedAt, tickMs])
  const cao = (shelf && shelf.cao) || ({} as ShelfResponse['cao'])
  const everRead = Boolean(shelf && shelf.last_good_at)
  const noSnapshot = Boolean(shelf) && !cao.reachable && !everRead
  const disabledReason = loadError
    ? 'The CAO Shelf API is not answering.'
    : shelf && !cao.reachable
      ? 'CAO is not reachable.'
      : null

  const groups = visible.length > 0 ? groupByTier(visible) : null
  const ctx = useMemo(() => ({
    api,
    disabledReason,
    reasonId: undefined,
    announce: setNotice,
    refresh,
    now,
  }), [api, disabledReason, refresh, now, setNotice])

  return (
    <ShelfContext.Provider value={ctx}>
      <div className="flex h-full flex-col gap-3 overflow-auto p-4 text-sm text-(--ui-text-primary)">
        <div className="flex items-center justify-between gap-2">
          <div>
            <div className="flex items-center gap-2 text-base font-medium">
              CAO Shelf
              {/* the Hermes sidebar has no badge for a plugin item, so the count is shown here */}
              {needsYou > 0 ? (
                <Badge variant="warn" data-testid="needs-you-count">{`NEEDS YOU: ${needsYou}`}</Badge>
              ) : null}
            </div>
            <div className="text-(--ui-text-tertiary)">
              {cao.reachable
                ? `${cao.base_url} · ${cao.version || 'CAO'}`
                : `CAO unreachable${cao.error ? `: ${cao.error.message}` : ''}`}
            </div>
          </div>
          <div className="flex items-center gap-2">
            <Button
              size="sm"
              disabled={!shelf || Boolean(disabledReason)}
              title={disabledReason || undefined}
              onClick={() => setStartOpen(true)}
            >
              Start session
            </Button>
          </div>
        </div>
        {shelf && shelf.stale_snapshot && everRead ? (
          <div className="text-(--ui-text-secondary)">
            Showing the last read. CAO is not answering, so actions are off.
          </div>
        ) : null}
        {loadError ? <div className="text-destructive">{loadError}</div> : null}
        <div className="text-(--ui-text-secondary)" role="status" aria-live="polite" data-testid="live-region">
          {notice ? <div>{notice}</div> : null}
          {needsNotice ? <div data-testid="needs-notice">{needsNotice}</div> : null}
        </div>
        {shelf && shelf.counts ? (
          <>
            <TierToggles data={shelf} visible={tiers} onToggle={toggle} />
            <HonestLine data={shelf} />
          </>
        ) : null}
        {!shelf ? (
          <EmptyState title="Reading CAO…" />
        ) : noSnapshot ? (
          <EmptyState
            title="CAO is not reachable"
            description={`Sessions cannot be read${cao.base_url ? ` from ${cao.base_url}` : ''}. Check that cao-server is running. Actions are off until it answers.`}
          />
        ) : visible.length === 0 ? (
          <EmptyState
            title="No sessions"
            description={`Start one here, or launch one with cao.${sessions.length > 0 ? ' The tiers that hold sessions are hidden.' : ''}`}
          />
        ) : (
          tierItems(shelf).filter(([id]) => tiers[id]).map(([id, label]) => {
            const rows = groups![id]
            if (!rows.length) return null
            return (
              <section key={id} className="flex flex-col gap-2" aria-label={label}>
                <div className="text-xs font-medium text-(--ui-text-tertiary)">
                  {id === 'stale' ? `${label}, dimmed` : label}
                </div>
                {rows.map(session => (
                  // keyed by the CAO address too: a session of the same name on another CAO is a new card,
                  // so an open history drawer does not keep the old server's rows
                  <SessionCard key={`${cao.base_url}/${session.name}`} session={session} onNotice={setNotice} />
                ))}
              </section>
            )
          })
        )}
        {shelf ? (
          // history and settings are the backend's own data, so they stay on while CAO is down
          <div className="flex items-center gap-2">
            <Button variant="outline" size="sm" aria-expanded={historyOpen} onClick={() => setHistoryOpen(v => !v)}>
              {`All history${shelf.history_total == null ? '' : ` (${shelf.history_total} closed helpers)`}`}
            </Button>
            <Button variant="outline" size="sm" aria-expanded={settingsOpen} onClick={() => setSettingsOpen(v => !v)}>
              Settings
            </Button>
          </div>
        ) : null}
        {/* keyed by the CAO address: after Settings changes it, the panel reads the new CAO's history */}
        {historyOpen && shelf ? <AllHistory key={cao.base_url} /> : null}
        {/* below its button, as All history is */}
        {settingsOpen ? <Settings onClose={() => setSettingsOpen(false)} /> : null}
        {startOpen ? <StartDialog onClose={() => setStartOpen(false)} onNotice={setNotice} /> : null}
      </div>
    </ShelfContext.Provider>
  )
}

/** One machine (or a Desktop without the multi-machine door): the page as it always was. Two or
 *  more connected machines: a section for each, each read from that machine's own backend. Until
 *  the first read of the machines answers, a placeholder that reads nothing. The page owner
 *  (`owner.tsx`) is around it, so what is in flight outlives a change of kind. */
function Page() {
  const machines = useMachines()
  const kind = usePageKind(machines)
  if (kind === undefined) return <ReadingMachines />
  return kind === 'several' ? <MachinesPage machines={machines || []} timer={hostTimer} /> : <ShelfPage />
}

export default {
  id: 'cao-shelf',
  name: 'CAO Shelf',
  register(ctx: HermesPluginCtx) {
    setCtx(ctx)
    ctx.register({
      id: 'page',
      area: ROUTES_AREA,
      data: { path: '/cao-shelf' },
      render: () => <PageOwner><Page /></PageOwner>,
    })
    ctx.register({
      id: 'nav',
      area: SIDEBAR_NAV_AREA,
      data: { path: '/cao-shelf', label: 'CAO Shelf', codicon: 'layers' },
    })
  },
}
