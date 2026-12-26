import { Button, EmptyState, ROUTES_AREA, SIDEBAR_NAV_AREA } from '@hermes/plugin-sdk'
import { useMemo, useState } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { type PollTimer, useShelfCore } from 'shelf-core-ui/hooks/useShelf'
import { groupByTier, tierItems } from 'shelf-core-ui/logic/shelf'
import type { ShelfResponse } from 'shelf-core-ui/types'
import { MachinesPage, ReadingMachines } from './components/MachinesPage'
import { useMachines } from './useMachines'
import { makeApi, toShelfError } from './api'
import { SessionCard } from './components/SessionCard'
import { StartDialog } from './components/StartDialog'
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
  const [showStale, setShowStale] = useState(false)
  const [notice, setNotice] = useState('')
  const [startOpen, setStartOpen] = useState(false)

  const api: ShelfApi = useMemo(() => makeApi(getCtx().rest), [])
  // a full read every time, as the page did before it used the shared poll
  const apiFn = useMemo(() => () => api.shelf(null), [api])
  const { data, error, refresh } = useShelfCore({ apiFn, toError: toShelfError, enabled: true, timer: hostTimer })
  const shelf = data as ShelfResponse | null
  const loadError = error ? error.message : ''

  const sessions = (shelf && shelf.sessions) || []
  const visible = sessions.filter(s => showStale || s.tier !== 'stale')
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
            <div className="text-base font-medium">CAO Shelf</div>
            <div className="text-(--ui-text-tertiary)">
              {cao.reachable
                ? `${cao.base_url} · ${cao.version || 'CAO'}`
                : `CAO unreachable${cao.error ? `: ${cao.error.message}` : ''}`}
            </div>
          </div>
          <div className="flex items-center gap-2">
            <Button variant="outline" size="sm" onClick={() => setShowStale(v => !v)}>
              {showStale ? 'Hide stale' : 'Show stale'}
            </Button>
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
        {notice ? <div className="text-(--ui-text-secondary)">{notice}</div> : null}
        {shelf && shelf.counts ? (
          <div className="text-(--ui-text-tertiary)">
            {tierItems(shelf).map(([, label, n]) => `${label}: ${n || 0}`).join(' · ')}
          </div>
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
            description="Start one here, or launch one with cao. Stale sessions are hidden."
          />
        ) : (
          tierItems(shelf).filter(([id]) => showStale || id !== 'stale').map(([id, label]) => {
            const rows = groups![id]
            if (!rows.length) return null
            return (
              <section key={id} className="flex flex-col gap-2">
                <div className="text-xs font-medium text-(--ui-text-tertiary)">{label}</div>
                {rows.map(session => (
                  <SessionCard key={session.name} session={session} onNotice={setNotice} />
                ))}
              </section>
            )
          })
        )}
        {startOpen ? <StartDialog onClose={() => setStartOpen(false)} onNotice={setNotice} /> : null}
      </div>
    </ShelfContext.Provider>
  )
}

/** One machine (or a Desktop without the multi-machine door): the page as it always was. Two or
 *  more connected machines: a section for each, each read from that machine's own backend. Until
 *  the first read of the machines answers, a placeholder that reads nothing. */
function Page() {
  const machines = useMachines()
  if (machines === undefined) return <ReadingMachines />
  return machines ? <MachinesPage machines={machines} timer={hostTimer} /> : <ShelfPage />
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
      render: () => <Page />,
    })
    ctx.register({
      id: 'nav',
      area: SIDEBAR_NAV_AREA,
      data: { path: '/cao-shelf', label: 'CAO Shelf', codicon: 'layers' },
    })
  },
}
