import { Badge, Button, EmptyState, ROUTES_AREA, SIDEBAR_NAV_AREA } from '@hermes/plugin-sdk'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { ageSince, fmtAge, hours } from 'shelf-core-ui/format'
import type { PollTimer } from 'shelf-core-ui/hooks/useShelf'
import { caoProblem, groupByTier, type TierKey } from 'shelf-core-ui/logic/shelf'
import { Section } from 'shelf-core-ui/Section'
import type { ShelfResponse } from 'shelf-core-ui/types'
import { useShelfCore } from './shared/useShelf'
import { MACHINE_TEXT, machineView } from './shared/machines'
import { MachinesPage, ReadingMachines } from './components/MachinesPage'
import { usePageKind, useMachines } from './useMachines'
import { CaoScope, PageOwner, PanelScopeContext, StopScopeContext, reasonOf, useKeepDrafts, useOwner, usePageOwner, usePanel } from './owner'
import { useShelfNow } from './clock'
import { type HostMachine, type RestTarget, getHost, placeKey, readKey, restDisconnected, restStillAt, restTarget } from './machines'
import { restOnly } from './rpc'
import { awaitingRead, clearStarts, heldReason, onMachine, useStarts } from './starts'
import { StartHold } from './components/StartHold'
import { useNeedsNotice } from './needs'
import { makeApi, toShelfError } from './api'
import { AllHistory } from './components/AllHistory'
import { ErrorNotice } from './components/kit'
import { SessionCard } from './components/SessionCard'
import { Settings } from './components/Settings'
import { StartDialog } from './components/StartDialog'
import { StopDialog } from './components/StopDialog'
import { HonestLine, TierToggles } from './components/TierToggles'
import { ShelfContext } from './context'
import { type HermesPluginCtx, ctxSetInterval, getCtx, setCtx } from './ctx'
import { HERMES_CSS } from './styles'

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

/** Clean up stale's target: one object, so the dialog's plan is read once. */
const STALE = { scope: 'stale' } as const

/** The id of the banner that says why actions are off; the controls it turns off point at it. */
const REASON_ID = 'cs-reason'

/** The machine of the one-machine page's Starts on a Desktop without the multi-machine door: the
 *  SDK names no connection there, and the page reads one machine only (Copilot 5064862657). */
const LOCAL = '\nthe page\'s machine'

/** Where each full read of the one-machine page went (`restTarget` when it was sent), by its
 *  answer: the cards of a read are that route's, so every call of theirs goes there and nowhere
 *  else. */
const READ_AT = new WeakMap<object, RestTarget>()

/** Why a call pinned to `at` is refused now: the page cannot tell where REST goes (then or now),
 *  or it goes elsewhere. */
const pinRefusal = (at: RestTarget) => () =>
  at.connectionId === null || restTarget(getHost()).connectionId === null ? MACHINE_TEXT.routeUnknown : MACHINE_TEXT.routeMoved

/** The one-machine page, laid out as the Kiro Crew page. `door`: the Desktop has the multi-machine
 *  door (`host.agents`), so the page kind and the route `pluginCtx.rest()` goes to can change under
 *  it, also when the machines could not be read. `machines`: the roster's machines (null: none
 *  read), which name the route of each read. `others`: the machines it does not read, each shown
 *  with its status line. */
function ShelfPage({ door, machines, others = [] }: { door: boolean; machines: HostMachine[] | null; others?: HostMachine[] }) {
  // the page owner's notice and tier choice: a result that comes after the page switched kind is
  // still shown, and the machines page shows the same tiers
  const owner = usePageOwner()
  const { notice, announce: setNotice, tiers, toggleTier: toggle, report, roster, reasons } = useOwner()
  useStarts()
  // an open Start or Settings keeps the adapter it was opened with (pinned to its route)
  const [startApi, setStartApi] = useState<ShelfApi | null>(null)
  const [settingsApi, setSettingsApi] = useState<ShelfApi | null>(null)
  // Clean up stale: the page's own Stop dialog. It keeps what it opened with (Copilot on f4a3beec):
  // the cards' adapter (pinned to the read's route) and that route's Stop key, so after the focus
  // and a read move to another profile it sends nothing there and its Stop is off
  const [cleanup, setCleanup] = useState<{ api: ShelfApi; key: string } | null>(null)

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
  // The route is asked again right before each request it makes (Copilot on f4a3beec): a Start asks
  // its wait first, and the focus can move before its POST.
  const pinTo = useCallback(
    (at: RestTarget): ShelfApi => {
      const reaches = () => !offNow() && restStillAt(getHost(), at)
      const why = () => (offNow() ? MACHINE_TEXT.notConnected : pinRefusal(at)())
      return onMachine(restOnly(makeApi(getCtx().rest, () => (reaches() ? null : why())), reaches, why), at.connectionId)
    },
    [offNow],
  )
  const local = useMemo(() => onMachine(api, LOCAL), [api])
  const pin = useCallback((): ShelfApi => (door ? pinTo(restTarget(getHost())) : local), [local, door, pinTo])
  // Each answer keeps the route it was sent to, and is a read of that machine for its Starts
  // (`onMachine`). The last revision seen goes with a read (#2048), so an unchanged shelf comes back
  // as a short answer, only while that answer can be the shown cards' own: on a Desktop without the
  // door (one machine), or while REST still goes to the route the shown read came from. After the
  // route moved, or before it is known, a full read, as on main: another backend's "unchanged" is
  // not these cards'. While a Start of that machine is not known and waits for a read of CAO after
  // its time ran out, a full read too (Copilot on f4a3beec): an unchanged answer is not shown, so on
  // a quiet shelf it would never end the hold (`awaitingRead`).
  const shown = useRef<ShelfResponse | null>(null)
  const apiFn = useMemo(() => (since: number | null) => {
    if (offNow()) return Promise.reject(new Error(MACHINE_TEXT.notConnected))
    const at = restTarget(getHost())
    const was = shown.current && READ_AT.get(shown.current)
    const same = !door || Boolean(was && restStillAt(getHost(), was))
    const machine = door ? at.connectionId : LOCAL
    return onMachine(api, machine).shelf(same && !awaitingRead(machine) ? since : null).then(r => {
      if (r && typeof r === 'object') READ_AT.set(r, at)
      return r
    })
  }, [api, door, offNow])
  const { data, receivedAt, error, loading, refresh } = useShelfCore({ apiFn, toError: toShelfError, enabled: !off, timer: hostTimer })
  const shelf = data as ShelfResponse | null
  shown.current = shelf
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
  // Without the door, the page's machine (`local`): an Ask on its way is then held by the page owner
  // (`askKey`), so closing and reopening the form, or the card's Stop, sees it (Copilot on f4a3beec)
  const cardApi = useMemo(
    () => (read ? pinTo({ connectionId: readConnection, profile: readProfile }) : door ? api : local),
    [read, readConnection, readProfile, pinTo, api, door, local],
  )
  // the cards and All history are the read route's (Copilot 5066347171, 5066347195): after a read of
  // another connection or profile they mount again, so no draft, busy state or history of the old
  // route is kept, also for a session of the same name, tier and CAO address. Without a known route
  // (no door): '' and main's keys
  const readScope = read ? `${readConnection ?? ''}\n${readProfile ?? ''}\n` : ''
  const readMoved = readAt !== null && !restStillAt(getHost(), readAt)
  const cardsOff = readMoved ? (pinRefusal(readAt)() === MACHINE_TEXT.routeUnknown ? MACHINE_TEXT.routeUnknown : MACHINE_TEXT.readMoved) : null
  // the key of that read's route, once the roster names it (`readKey`): this page tells its reason
  // there too (below)
  const readRoute = door ? readKey(machines, readAt ?? restTarget(getHost())) : null
  // the drawers and panels (a card's History, All history) and the drafts are held under the
  // machine and profile the cards were read from (`placeKey`; Copilot 5065031496), which a machine
  // section of that route has too: they show there after a switch to several machines, also when
  // the roster names the route only then. A read of another connection or profile is another key,
  // so nothing typed for one shows on another's cards. Without a focused agent the profile is not
  // told: '' (the cards' own state, as on main)
  const place = readAt && readAt.connectionId !== null && readAt.profile !== null ? placeKey(readAt.connectionId, readAt.profile) : null
  const panelScope = place ?? ''
  // and so is a Stop operation of its cards (its reason is reported under the same key)
  const stopKey = place ?? ONE_PAGE
  const [historyOpen, toggleHistory] = usePanel('all-history', panelScope)
  // once REST goes elsewhere this page no longer shows that route: its open Stop is off, and says so
  const stopScope = useMemo(() => (door ? { key: stopKey, label: '', gone: MACHINE_TEXT.routeMoved } : null), [door, stopKey])

  const sessions = useMemo(() => (shelf && shelf.sessions) || [], [shelf])
  const needsYou = (shelf && shelf.counts && shelf.counts.by_tier.needs_you) || 0

  const needsNotice = useNeedsNotice(shelf)
  const now = useShelfNow(shelf ? shelf.generated_at : undefined, receivedAt)
  const cao = (shelf && shelf.cao) || ({} as ShelfResponse['cao'])
  const problem = shelf ? caoProblem(shelf) : null
  // never read: CAO has not answered since the backend started, so there is no snapshot to show
  // (the poller can mark that empty shelf stale, so last_good_at is the test, not stale_snapshot)
  const noSnapshot = Boolean(shelf) && !cao.reachable && !(shelf && shelf.last_good_at)
  const backendDown = !off && Boolean(error)
  // one banner says why actions are off; the controls it turns off point at it
  const disabledReason = off
    ? MACHINE_TEXT.notConnected
    : backendDown
      ? 'The CAO Shelf backend is not reachable.'
      : problem
        ? 'CAO is not reachable.'
        : null
  const problemBanner = !off && Boolean(problem) && Boolean(shelf) && !noSnapshot
  const backendBanner = backendDown && Boolean(shelf)
  const reasonId = disabledReason && (problemBanner || backendBanner) ? REASON_ID : undefined
  const snapshotAge = shelf ? fmtAge(ageSince(shelf.last_good_at ?? shelf.generated_at, now)) : ''

  const grouped = useMemo(() => groupByTier(sessions), [sessions])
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
  // and under the key of its route once the roster names it: a Stop opened in that route's section
  // before a switch to one machine stays on here
  useEffect(() => {
    if (readRoute) report(readRoute, routeReason)
  }, [readRoute, routeReason, report])
  useEffect(() => () => { if (readRoute) report(readRoute, undefined) }, [readRoute, report])
  // the cards' context; a form opened here has its own adapter and the page's own reason
  const ctx = useMemo(() => ({
    api: cardApi,
    disabledReason: disabledReason ?? cardsOff,
    reasonId,
    announce: setNotice,
    refresh,
    now,
  }), [cardApi, disabledReason, cardsOff, reasonId, refresh, now, setNotice])

  const subtitle =
    shelf && !noSnapshot
      ? `${shelf.counts.sessions} CAO session${shelf.counts.sessions === 1 ? '' : 's'} at a glance: what needs you, what is working, what is parked.`
      : 'Your CAO sessions at a glance: what needs you, what is working, what is parked.'
  const hidden = (shelf && shelf.counts && shelf.counts.hidden_sessions) || 0
  const hiddenNote =
    hidden > 0 ? (
      <p className="cs-note" role="status">
        {hidden} session{hidden === 1 ? '' : 's'} hidden (unsupported name). The shelf can only address names of letters, digits, - and _ (up to 59 characters), so it cannot show, answer or stop {hidden === 1 ? 'it' : 'them'}. Use CAO for {hidden === 1 ? 'it' : 'them'}.
      </p>
    ) : null

  // with zero sessions the empty state holds the one Start session
  const zeroSessions = Boolean(shelf) && !noSnapshot && sessions.length === 0
  const startWhy = disabledReason || startOff
  const startButton = (
    <Button
      size="sm"
      onClick={() => setStartApi(pin())}
      disabled={!shelf || Boolean(startWhy)}
      title={startWhy ?? undefined}
      aria-describedby={disabledReason ? reasonId : undefined}
    >
      Start session
    </Button>
  )
  const staleCount = (shelf && shelf.counts && shelf.counts.by_tier.stale) || 0
  // one Stop at a time: while the page owner holds a card's Stop, Clean up stale waits too
  const busyStop = door ? owner?.stopping : null
  const cleanupOff = disabledReason ?? cardsOff ?? (busyStop === 'planning' ? MACHINE_TEXT.stopPlanning : busyStop ? MACHINE_TEXT.stopBusy : null)

  let body
  if (!shelf && (loading || off)) {
    body = off ? null : (
      <div className="cs-grid" aria-busy="true" aria-label={MACHINE_TEXT.reading}>
        {[0, 1, 2].map(i => (
          <div key={i} className="cs-skel" />
        ))}
      </div>
    )
  } else if (!shelf) {
    body = (
      <div className="cs-empty">
        <EmptyState
          title="Cannot reach the CAO Shelf backend."
          description={`${(error && error.message) || 'No answer yet.'} It runs in the Hermes dashboard; check that the plugin is enabled (hermes plugins enable cao-shelf).`}
        />
        <Button size="sm" onClick={refresh}>
          Try again
        </Button>
      </div>
    )
  } else if (noSnapshot) {
    body = (
      <div className="cs-empty">
        <EmptyState
          title={problem && problem.kind === 'auth' ? 'This CAO needs a sign-in.' : 'Cannot reach CAO.'}
          description={
            problem && problem.kind === 'unreachable'
              ? `Cannot reach CAO at ${cao.base_url}. Start it with cao-server, or change the address in Settings.`
              : problem
                ? problem.text
                : undefined
          }
        />
        <Button size="sm" onClick={() => setSettingsApi(pin())}>
          Open Settings
        </Button>
      </div>
    )
  } else if (sessions.length === 0) {
    body = (
      <>
        <div className="cs-empty">
          <EmptyState title="No CAO sessions yet." description="Start one and it shows up here as a card." />
          {startButton}
        </div>
        {hiddenNote}
      </>
    )
  } else {
    const dim = Boolean(problem) || backendDown
    const sections: Array<[TierKey, string, string | undefined]> = [
      ['needs_you', 'Needs you', 'Nothing needs you.'],
      ['live', 'Live now', 'Nothing is working.'],
      ['parked', `Parked, idle under ${hours(shelf.thresholds.stale_hours)} h`, undefined],
      ['stale', `Stale, over ${hours(shelf.thresholds.stale_hours)} h, dimmed`, undefined],
    ]
    const allHidden = sessions.every(s => !tiers[s.tier])
    body = (
      <div className={dim ? 'cs-dim' : undefined}>
        <TierToggles data={shelf} visible={tiers} onToggle={toggle} />
        <HonestLine data={shelf} />
        {hiddenNote}
        {allHidden ? <p className="cs-note">Every session is in a hidden tier. Press a tier above to show it.</p> : null}
        {sections.map(([k, title, empty]) =>
          tiers[k] ? (
            <Section key={k} title={title} count={grouped[k].length} empty={empty}>
              {grouped[k].map(session => (
                // keyed by the CAO address too: a session of the same name on another CAO is a new card,
                // so an open history drawer does not keep the old server's rows
                // (and its drawer, held by the page owner, is that CAO's); and by the read's route
                <CaoScope key={`${readScope}${cao.base_url}/${session.name}`} base={cao.base_url}>
                  <StopScopeContext.Provider value={stopScope}>
                    <SessionCard session={session} />
                  </StopScopeContext.Provider>
                </CaoScope>
              ))}
            </Section>
          ) : null,
        )}
      </div>
    )
  }

  return (
    <PanelScopeContext.Provider value={panelScope}>
    <ShelfContext.Provider value={ctx}>
      <style data-cao-shelf="">{HERMES_CSS}</style>
      <div className="cs-root flex h-full flex-col gap-3 overflow-auto p-4">
        <header className="cs-head-row">
          <div>
            <h1 className="cs-title">
              CAO Shelf
              {/* the Hermes sidebar has no badge for a plugin item, so the count is shown here */}
              {needsYou > 0 ? <Badge variant="warn" data-testid="needs-you-count">{`NEEDS YOU: ${needsYou}`}</Badge> : null}
            </h1>
            <p className="cs-sub">{subtitle}</p>
            {cao.reachable ? (
              <p className="cs-sub" data-testid="cao-line">
                {`${cao.base_url} · ${cao.version || 'CAO'}`}
              </p>
            ) : null}
          </div>
          {zeroSessions ? null : startButton}
        </header>
        <StartHold connection={startAt.connectionId} id={door ? startAt.connectionId ?? '' : ''} />
        {off ? (
          <p className="cs-note" data-testid="not-connected">{MACHINE_TEXT.notConnected}</p>
        ) : null}
        {problemBanner && problem ? (
          // a problem banner implies an earlier read: without one the page shows the empty state instead
          <ErrorNotice
            id={backendBanner ? undefined : REASON_ID}
            title={problem.text}
            message={`Showing the last snapshot, ${snapshotAge} old. Actions are off until CAO answers.`}
          />
        ) : null}
        {backendBanner ? (
          <ErrorNotice
            id={REASON_ID}
            title="Lost contact with the CAO Shelf backend."
            message={`Showing the last snapshot, ${snapshotAge} old. Actions are off until it answers.`}
          />
        ) : null}
        <div className="cs-live-region" role="status" aria-live="polite" data-testid="live-region">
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
        {body}
        {shelf ? (
          // history and settings are the backend's own data, so they stay on while CAO is down
          <div className="cs-foot">
            {!noSnapshot && sessions.length > 0 ? (
              <Button
                variant="destructiveOutline"
                size="sm"
                aria-haspopup="dialog"
                onClick={() => setCleanup({ api: cardApi, key: stopKey })}
                disabled={Boolean(cleanupOff) || staleCount === 0 || cleanup !== null}
                title={cleanupOff ?? undefined}
                aria-describedby={disabledReason ? reasonId : undefined}
              >
                {`Clean up stale (${staleCount})...`}
              </Button>
            ) : null}
            <Button variant="outline" size="sm" aria-expanded={historyOpen} onClick={toggleHistory}>
              {`All history${shelf.history_total == null ? '' : ` (${shelf.history_total} closed helpers)`}`}
            </Button>
            <Button variant="outline" size="sm" aria-expanded={settingsApi !== null} onClick={() => setSettingsApi(v => (v ? null : pin()))}>
              Settings
            </Button>
            {!noSnapshot && sessions.length > 0 ? <span>Cleanup always asks first and starts with nothing ticked.</span> : null}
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
        {cleanup ? (
          // with the adapter it opened with; with the door its Stop is off once that route is not
          // this page's (the key's reason, as for a card's Stop the page owner holds)
          <ShelfContext.Provider value={{ ...ctx, api: cleanup.api }}>
            <StopDialog
              target={STALE}
              off={door ? reasonOf(reasons, cleanup.key, MACHINE_TEXT.routeMoved) : null}
              onClose={() => setCleanup(null)}
            />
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
