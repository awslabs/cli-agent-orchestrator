import { Badge, Button, EmptyState, ROUTES_AREA, SIDEBAR_NAV_AREA } from '@hermes/plugin-sdk'
import { useCallback, useEffect, useLayoutEffect, useMemo, useState } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import type { PollTimer } from 'shelf-core-ui/hooks/useShelf'
import { useShelfCore } from './shared/useShelf'
import { MACHINE_TEXT, machineView } from './shared/machines'
import { groupByTier, tierItems } from 'shelf-core-ui/logic/shelf'
import type { ShelfResponse } from 'shelf-core-ui/types'
import { MachinesPage, ReadingMachines } from './components/MachinesPage'
import { usePageKind, useMachines } from './useMachines'
import { CaoScope, PageOwner, PanelScopeContext, StopScopeContext, useKeepDrafts, useOwner, usePageOwner, usePanel } from './owner'
import { useShelfNow } from './clock'
import { type HostMachine, type RestTarget, getHost, readKey, restDisconnected, restStillAt, restTarget } from './machines'
import { restOnly } from './rpc'
import { clearStarts, heldReason, onMachine, useStarts } from './starts'
import { StartHold } from './components/StartHold'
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

/** The key of the one-machine page's Stop operation when the route of its read is not known (no
 *  focused agent): no machine section has it, so after a switch to several its Stop is off. */
const ONE_PAGE = '\none-machine page'

/** The machine of the one-machine page's Starts on a Desktop without the multi-machine door: the
 *  SDK names no connection there, and the page reads one machine only (Copilot 5064862657). */
const LOCAL = '\nthe page\'s machine'

/** Where each full read of the one-machine page went (`restTarget` when it was sent), by its
 *  answer: the cards of a read are that route's, so every call of theirs goes there and nowhere
 *  else. */
const READ_AT = new WeakMap<object, RestTarget>()

/** Where the page owner holds what the one-machine page's cards hold (drafts, drawers) while the
 *  roster does not name the route of their read yet (its routes are slow to read): that read's
 *  connection and profile. Once the route's key is known, it is moved there (`moveScope`). */
const restScope = (at: RestTarget) => JSON.stringify(['rest', at.connectionId, at.profile])

/** Why a call pinned to `at` is refused now: the page cannot tell where REST goes (then or now),
 *  or it goes elsewhere. */
const pinRefusal = (at: RestTarget) => () =>
  at.connectionId === null || restTarget(getHost()).connectionId === null ? MACHINE_TEXT.routeUnknown : MACHINE_TEXT.routeMoved

/** The one-machine page. `door`: the Desktop has the multi-machine door (`host.agents`), so the
 *  page kind and the route `pluginCtx.rest()` goes to can change under it, also when the machines
 *  could not be read. `machines`: the roster's machines (null: none read), which name the route of
 *  each read. `others`: the machines it does not read, each shown with its status line. */
function ShelfPage({ door, machines, others = [] }: { door: boolean; machines: HostMachine[] | null; others?: HostMachine[] }) {
  // the page owner's notice and tier choice: a result that comes after the page switched kind is
  // still shown, and the machines page shows the same tiers
  const { notice, announce: setNotice, tiers, toggleTier: toggle, report, roster, moveScope } = useOwner()
  useStarts()
  // an open Start or Settings keeps the adapter it was opened with (pinned to its route)
  const [startApi, setStartApi] = useState<ShelfApi | null>(null)
  const [settingsApi, setSettingsApi] = useState<ShelfApi | null>(null)

  const api: ShelfApi = useMemo(() => makeApi(getCtx().rest), [])
  // Where REST goes is not connected (#2035): the roster says so, and the page shows this only
  // while a form it holds is open (`Page`). The poll and every call ask at their own time, with the
  // page owner's roster (the last read: also for a call kept after a switch of page kind) and the
  // focus as it is then, so a focus that moved to such a machine since gets no call.
  const offNow = useCallback(() => door && restDisconnected(getHost(), roster()), [door, roster])
  const off = door && restDisconnected(getHost(), machines)
  // The adapter pinned to one route: `pluginCtx.rest()` only while it still goes there (asked at
  // each call: the focus can move at any time), else refused with no call. That is the focused
  // agent's connection and profile; with no focused agent, still none and the same window
  // connection (an agent focused since, or another connection made the window's own, is another
  // route); a connection the SDK does not tell is no route at all. The poll follows the focus, as
  // on main. A form (Start, Settings) is pinned to where REST goes when it opens (`pin`). On a
  // Desktop without the door: `api` itself, as on main, but for its record of Starts. Its Starts
  // are that machine's (`onMachine`); without the door, `LOCAL`'s.
  const pinTo = useCallback(
    (at: RestTarget): ShelfApi => onMachine(restOnly(
      api,
      () => !offNow() && restStillAt(getHost(), at),
      () => (offNow() ? MACHINE_TEXT.notConnected : pinRefusal(at)()),
    ), at.connectionId),
    [api, offNow],
  )
  const local = useMemo(() => onMachine(api, LOCAL), [api])
  const pin = useCallback((): ShelfApi => (door ? pinTo(restTarget(getHost())) : local), [local, door, pinTo])
  // a full read every time, as the page did before it used the shared poll; each answer keeps the
  // route it was sent to, and is a read of that machine for its Starts (`onMachine`)
  const apiFn = useMemo(() => () => {
    if (offNow()) return Promise.reject(new Error(MACHINE_TEXT.notConnected))
    const at = restTarget(getHost())
    return onMachine(api, door ? at.connectionId : LOCAL).shelf(null).then(r => {
      if (r && typeof r === 'object') READ_AT.set(r, at)
      return r
    })
  }, [api, door, offNow])
  const { data, receivedAt, error, refresh } = useShelfCore({ apiFn, toError: toShelfError, enabled: !off, timer: hostTimer })
  const shelf = data as ShelfResponse | null
  // One rule for the cards: every call of a card (Ask, Answer and its question, History, Stop) and
  // All history goes to the route of the read the cards came from, through one adapter pinned to it,
  // not to where REST goes when it is pressed: after the focus moves, a session of the same name
  // elsewhere is another session. Until a read of the new route answers, their actions are off
  // (`cardsOff`), and a call sends nothing. The Stop key and its availability come from that read
  // too (`stopKey`): before the first read, from where it goes.
  const readAt = (door && shelf && READ_AT.get(shelf)) || null
  // kept while the read's route is the same, so a poll does not read a card's question again
  const read = readAt !== null
  const readConnection = readAt?.connectionId ?? null
  const readProfile = readAt?.profile ?? null
  const cardApi = useMemo(
    () => (read ? pinTo({ connectionId: readConnection, profile: readProfile }) : api),
    [read, readConnection, readProfile, pinTo, api],
  )
  // the cards and All history are the read route's (Copilot 5066347171, 5066347195): after a read of
  // another connection or profile they mount again, so no draft, busy state or history of the old
  // route is kept, also for a session of the same name, tier and CAO address. Without a known route
  // (no door): '' and main's keys
  const readScope = read ? `${readConnection ?? ''}\n${readProfile ?? ''}\n` : ''
  const readMoved = readAt !== null && !restStillAt(getHost(), readAt)
  const cardsOff = readMoved ? (pinRefusal(readAt)() === MACHINE_TEXT.routeUnknown ? MACHINE_TEXT.routeUnknown : MACHINE_TEXT.readMoved) : null
  const readRoute = door ? readKey(machines, readAt ?? restTarget(getHost())) : null
  // the drawers and panels (a card's History, All history) are held under the same route, so they
  // belong to the route the cards were read from (Copilot 5065031496): the same route's section
  // shows them open after a switch to several machines. Until
  // the roster names that route (its routes are slow to read), under the read's own connection and
  // profile, moved to the route's key when it is known: from the same read target only, so nothing
  // typed for one connection or profile shows on another's cards
  const pendingScope = readAt && readAt.connectionId !== null && readAt.profile !== null ? restScope(readAt) : null
  const panelScope = readRoute ?? pendingScope ?? ''
  // and so is a Stop operation of its cards (its route's reason is reported under the same key)
  const stopKey = readRoute ?? pendingScope ?? ONE_PAGE
  useLayoutEffect(() => {
    if (readRoute && pendingScope) moveScope(pendingScope, readRoute)
  }, [readRoute, pendingScope, moveScope])
  const [historyOpen, toggleHistory] = usePanel('all-history', panelScope)
  // once REST goes elsewhere this page no longer shows that route: its open Stop is off, and says so
  const stopScope = useMemo(() => (door ? { key: stopKey, label: '', gone: MACHINE_TEXT.routeMoved } : null), [door, stopKey])
  const loadError = error ? error.message : ''

  const sessions = useMemo(() => (shelf && shelf.sessions) || [], [shelf])
  const visible = sessions.filter(s => tiers[s.tier])
  const needsYou = (shelf && shelf.counts && shelf.counts.by_tier.needs_you) || 0

  const needsNotice = useNeedsNotice(shelf)
  const now = useShelfNow(shelf ? shelf.generated_at : undefined, receivedAt)
  const cao = (shelf && shelf.cao) || ({} as ShelfResponse['cao'])
  const everRead = Boolean(shelf && shelf.last_good_at)
  const noSnapshot = Boolean(shelf) && !cao.reachable && !everRead
  const disabledReason = off
    ? MACHINE_TEXT.notConnected
    : loadError
      ? 'The CAO Shelf API is not answering.'
    : shelf && !cao.reachable
        ? 'CAO is not reachable.'
        : null

  const groups = visible.length > 0 ? groupByTier(visible) : null
  // what is typed in the cards is held under the same route (`useDraft`): a read that shows the
  // cards ends the drafts of the sessions it no longer has
  useKeepDrafts(panelScope || null, shelf && !noSnapshot ? shelf : null)
  // A Start on this machine that is not resolved yet, from either page kind and any profile
  // (`starts.ts`), holds Start here too; without the door, a Start of this page (`LOCAL`)
  const startAt = door ? restTarget(getHost()) : { connectionId: LOCAL, profile: null }
  const startOff = heldReason(startAt.connectionId)
  // the owner's Stop of this page is on only while this page's actions are (a section of the same
  // route reports for it after a switch to several machines); before the first read, off, as in a
  // machine section: a Stop planned on the machines page is not on before this page has read CAO
  const routeReason = disabledReason ?? cardsOff ?? (shelf ? null : MACHINE_TEXT.reading)
  useEffect(() => {
    if (door) report(stopKey, routeReason)
  }, [door, stopKey, routeReason, report])
  useEffect(() => () => { if (door) report(stopKey, undefined) }, [door, stopKey, report])
  // the cards' context; a form opened here has its own adapter and the page's own reason
  const ctx = useMemo(() => ({
    api: cardApi,
    disabledReason: disabledReason ?? cardsOff,
    reasonId: undefined,
    announce: setNotice,
    refresh,
    now,
  }), [cardApi, disabledReason, cardsOff, refresh, now, setNotice])

  return (
    <PanelScopeContext.Provider value={panelScope}>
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
              disabled={!shelf || Boolean(disabledReason) || startOff !== null}
              title={disabledReason || startOff || undefined}
              onClick={() => setStartApi(pin())}
            >
              Start session
            </Button>
          </div>
        </div>
        <StartHold connection={startAt.connectionId} id={door ? startAt.connectionId ?? '' : ''} />
        {shelf && shelf.stale_snapshot && everRead ? (
          <div className="text-(--ui-text-secondary)">
            Showing the last read. CAO is not answering, so actions are off.
          </div>
        ) : null}
        {off ? (
          <div className="text-(--ui-text-secondary)" data-testid="not-connected">{MACHINE_TEXT.notConnected}</div>
        ) : loadError ? <div className="text-destructive">{loadError}</div> : null}
        <div className="text-(--ui-text-secondary)" role="status" aria-live="polite" data-testid="live-region">
          {notice ? <div>{notice}</div> : null}
          {needsNotice ? <div data-testid="needs-notice">{needsNotice}</div> : null}
        </div>
        {others.length > 0 ? (
          // the machines this page cannot read: each one's status line, and nothing to act on
          <section className="flex flex-col gap-1" aria-label={MACHINE_TEXT.otherMachines} data-testid="other-machines">
            <div className="text-xs font-medium text-(--ui-text-tertiary)">{MACHINE_TEXT.otherMachines}</div>
            <StatusLines machines={others} />
          </section>
        ) : null}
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
                  // (and its drawer, held by the page owner, is that CAO's); and by the read's route
                  <CaoScope key={`${readScope}${cao.base_url}/${session.name}`} base={cao.base_url}>
                    <StopScopeContext.Provider value={stopScope}>
                      <SessionCard session={session} onNotice={setNotice} />
                    </StopScopeContext.Provider>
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
            <Button variant="outline" size="sm" aria-expanded={settingsApi !== null} onClick={() => setSettingsApi(v => (v ? null : pin()))}>
              Settings
            </Button>
          </div>
        ) : null}
        {/* keyed by the CAO address: after Settings changes it, the panel reads the new CAO's history;
            and by the read's route: another profile's history is its backend's own */}
        {historyOpen && shelf ? <AllHistory key={`${readScope}${cao.base_url}`} /> : null}
        {/* below its button, as All history is */}
        {settingsApi ? (
          <ShelfContext.Provider value={{ ...ctx, api: settingsApi, disabledReason }}>
            <Settings onClose={() => setSettingsApi(null)} />
          </ShelfContext.Provider>
        ) : null}
        {startApi ? (
          <ShelfContext.Provider value={{ ...ctx, api: startApi, disabledReason }}>
            <StartDialog onClose={() => setStartApi(null)} onNotice={setNotice} />
          </ShelfContext.Provider>
        ) : null}
      </div>
    </ShelfContext.Provider>
    </PanelScopeContext.Provider>
  )
}

/** Each machine's name and status line, with nothing to act on. */
function StatusLines({ machines }: { machines: HostMachine[] }) {
  return (
    <>
      {machines.map(m => (
        <div key={m.id} data-other-machine={m.id}>
          <span className="font-medium">{m.label}</span>
          <span className="text-(--ui-text-tertiary)">{` · ${machineView(m, null, null).line}`}</span>
        </div>
      ))}
    </>
  )
}

/** The page while where `pluginCtx.rest()` goes is not connected: each machine's status line, the
 *  page owner's notice (the answer of a Start sent before), and no read, no Start, no Settings. */
function MachineLines({ machines }: { machines: HostMachine[] }) {
  const { notice } = useOwner()
  return (
    <div className="flex h-full flex-col gap-3 overflow-auto p-4 text-sm text-(--ui-text-primary)">
      <div className="text-base font-medium">CAO Shelf</div>
      <div className="text-(--ui-text-secondary)" role="status" aria-live="polite" data-testid="live-region">
        {notice ? <div>{notice}</div> : null}
      </div>
      <section className="flex flex-col gap-1" data-testid="machine-lines">
        <StatusLines machines={machines} />
      </section>
    </div>
  )
}

/** One machine (or a Desktop without the multi-machine door): the page as it always was. Two or
 *  more connected machines, or one that is not where `pluginCtx.rest()` goes: a section for each,
 *  each read from that machine's own backend. Until
 *  the first read of the machines answers, a placeholder that reads nothing. The page owner
 *  (`owner.tsx`) is around it, so what is in flight outlives a change of kind. */
function Page() {
  const [machines, readAgain] = useMachines()
  const kind = usePageKind(machines)
  const owner = usePageOwner()
  const holding = owner?.holding ?? false
  // the page owner keeps the roster for the calls of either page kind (`onRoster`)
  const setRoster = owner?.setRoster
  useLayoutEffect(() => setRoster?.(machines))
  if (kind === undefined) return <ReadingMachines />
  if (kind === 'several') return <MachinesPage machines={machines || []} timer={hostTimer} readAgain={readAgain} />
  // where REST goes is not connected (Hermes connects it only when the user opens it): the page
  // reads and sends nothing, and shows each machine's status line (#2035). While a form is open
  // (the page kind is held) the page stays, with the form and its notice, and calls nothing there.
  if (!holding && restDisconnected(getHost(), machines)) return <MachineLines machines={machines || []} />
  // the machines this page does not read (not connected, not reachable, or run as another profile)
  // still show, each with its status line (#2035): they do not count for the page kind
  const others = (machines || []).filter(m => m.reach !== 'ready')
  // the door is the Desktop's: when its machines could not be read in time, the page still pins
  return <ShelfPage door={typeof getHost()?.agents === 'function'} machines={machines ?? null} others={others} />
}

export default {
  id: 'cao-shelf',
  name: 'CAO Shelf',
  register(ctx: HermesPluginCtx) {
    setCtx(ctx)
    clearStarts()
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
