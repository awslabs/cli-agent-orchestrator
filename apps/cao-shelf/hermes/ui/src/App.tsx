import { Badge, Button, EmptyState, ROUTES_AREA, SIDEBAR_NAV_AREA } from '@hermes/plugin-sdk'
import { useMemo, useState } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { type PollTimer, useShelfCore } from 'shelf-core-ui/hooks/useShelf'
import { groupByTier, tierItems } from 'shelf-core-ui/logic/shelf'
import type { ShelfResponse } from 'shelf-core-ui/types'
import { MachinesPage, ReadingMachines } from './components/MachinesPage'
import { usePageKind, useMachines } from './useMachines'
import { CaoScope, PageOwner, PanelScopeContext, useOwner, usePanel } from './owner'
import { useShelfNow } from './clock'
import { getHost, restTargets, routeKey } from './machines'
import { useNeedsNotice } from './needs'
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

function ShelfPage() {
  // the page owner's notice and tier choice: a result that comes after the page switched kind is
  // still shown, and the machines page shows the same tiers
  const { notice, announce: setNotice, tiers, toggleTier: toggle } = useOwner()
  const [startOpen, setStartOpen] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [historyOpen, toggleHistory] = usePanel('all-history')

  const api: ShelfApi = useMemo(() => makeApi(getCtx().rest), [])
  // a full read every time, as the page did before it used the shared poll
  const apiFn = useMemo(() => () => api.shelf(null), [api])
  const { data, receivedAt, error, refresh } = useShelfCore({ apiFn, toError: toShelfError, enabled: true, timer: hostTimer })
  const shelf = data as ShelfResponse | null
  const loadError = error ? error.message : ''

  const sessions = useMemo(() => (shelf && shelf.sessions) || [], [shelf])
  const visible = sessions.filter(s => tiers[s.tier])
  const needsYou = (shelf && shelf.counts && shelf.counts.by_tier.needs_you) || 0

  const needsNotice = useNeedsNotice(shelf)
  const now = useShelfNow(shelf ? shelf.generated_at : undefined, receivedAt)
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
                  // (and its drawer, held by the page owner, is that CAO's)
                  <CaoScope key={`${cao.base_url}/${session.name}`} base={cao.base_url}>
                    <SessionCard session={session} onNotice={setNotice} />
                  </CaoScope>
                ))}
              </section>
            )
          })
        )}
        {shelf ? (
          // history and settings are the backend's own data, so they stay on while CAO is down
          <div className="flex items-center gap-2">
            <Button variant="outline" size="sm" aria-expanded={historyOpen} onClick={toggleHistory}>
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
  if (kind === 'several') return <MachinesPage machines={machines || []} timer={hostTimer} />
  // the drawers of the one-machine page are held under the route pluginCtx.rest() goes to, when
  // the page knows it: the same route's section shows them open after a switch to several machines
  const one = machines && machines.length === 1 ? machines[0] : null
  const scope = one && restTargets(getHost(), one.route) ? routeKey(one) : ''
  return (
    <PanelScopeContext.Provider value={scope}>
      <ShelfPage />
    </PanelScopeContext.Provider>
  )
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
