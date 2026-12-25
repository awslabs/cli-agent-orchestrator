import { Badge, Button, EmptyState, ROUTES_AREA, SIDEBAR_NAV_AREA } from '@hermes/plugin-sdk'
import { useEffect, useMemo, useRef, useState } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { type PollTimer, useShelfCore } from 'shelf-core-ui/hooks/useShelf'
import { groupByTier, loadTiers, TIER_KEY, type TierKey, type TierVisibility, tierItems } from 'shelf-core-ui/logic/shelf'
import type { ShelfResponse } from 'shelf-core-ui/types'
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
  const [tiers, setTiers] = useState<TierVisibility>(loadTiers)
  const [notice, setNotice] = useState('')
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
  const { data, error, refresh } = useShelfCore({ apiFn, toError: toShelfError, enabled: true, timer: hostTimer })
  const shelf = data as ShelfResponse | null
  const loadError = error ? error.message : ''

  const sessions = useMemo(() => (shelf && shelf.sessions) || [], [shelf])
  const visible = sessions.filter(s => tiers[s.tier])
  const needsYou = (shelf && shelf.counts && shelf.counts.by_tier.needs_you) || 0

  // a session that moves into "needs you" is said once in the live region
  useEffect(() => {
    if (!shelf) return
    const now = new Set(sessions.filter(s => s.tier === 'needs_you').map(s => s.name))
    if (prevNeeds.current) {
      const fresh = [...now].filter(n => !prevNeeds.current!.has(n))
      if (fresh.length > 0) setNotice(`${fresh.join(', ')} needs you`)
    }
    prevNeeds.current = now
  }, [shelf, sessions])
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
    now: new Date().toISOString(),
  }), [api, disabledReason, refresh])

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
          {notice}
        </div>
        {shelf && shelf.counts ? (
          <>
            <TierToggles data={shelf} visible={tiers} onToggle={toggle} />
            <HonestLine data={shelf} />
          </>
        ) : null}
        {settingsOpen ? <Settings onClose={() => setSettingsOpen(false)} /> : null}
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
                  <SessionCard key={session.name} session={session} onNotice={setNotice} />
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
        {historyOpen && shelf ? <AllHistory /> : null}
        {startOpen ? <StartDialog onClose={() => setStartOpen(false)} onNotice={setNotice} /> : null}
      </div>
    </ShelfContext.Provider>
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
      render: () => <ShelfPage />,
    })
    ctx.register({
      id: 'nav',
      area: SIDEBAR_NAV_AREA,
      data: { path: '/cao-shelf', label: 'CAO Shelf', codicon: 'layers' },
    })
  },
}
