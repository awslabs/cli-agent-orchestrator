import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'
import type { ShelfApi } from 'shelf-core-ui/api'
import { MACHINE_TEXT, machineNotice } from 'shelf-core-ui/logic/machines'
import type { Session } from 'shelf-core-ui/types'
import { ShelfContext } from './context'
import { StopDialog } from './components/StopDialog'

/** A Stop dialog opened in a machine section, as an operation of the page: the route it opened on
 *  (`key`, `label`), that route's adapter and the session as they were when Stop was pressed, and the
 *  plan. Nothing in it follows the section, the cards or the roster afterwards. */
export interface StopOperation {
  key: string
  label: string
  api: ShelfApi
  session: Session
  plan: Record<string, unknown>
}

/** What the page owner holds. It is mounted around the page and never unmounts while the page is
 *  open, so what it holds outlives any card, machine section or page kind. */
export interface PageOwnerValue {
  /** The page's notice line, and the one way to set it. */
  notice: string
  announce: (msg: string) => void
  /** Why each machine route's actions are off now (null: on), by route key. A route that is not on
   *  the page (it left the roster, or the focus moved to another route) has no entry: off. */
  reasons: Readonly<Record<string, string | null>>
  /** A machine section tells its view's reason (undefined: the section is gone). */
  report: (key: string, reason: string | null | undefined) => void
  /** True while a dialog is open: the page keeps its kind (one machine or several). */
  holding: boolean
  /** Taken by a dialog while it is open; gives back the release. */
  hold: () => () => void
  /** Opens a machine section's Stop dialog, owned here. */
  openStop: (op: StopOperation) => void
}

const PageOwnerContext = createContext<PageOwnerValue | null>(null)

/** The page owner, or null outside it (a component rendered alone). */
export function usePageOwner(): PageOwnerValue | null {
  return useContext(PageOwnerContext)
}

/** The page owner; the machines page is always rendered inside it. */
export function useOwner(): PageOwnerValue {
  const owner = useContext(PageOwnerContext)
  if (!owner) throw new Error('PageOwner missing')
  return owner
}

/** Call in a dialog: while it is open, the page does not switch between one machine and several. */
export function useHoldPage(): void {
  const hold = useContext(PageOwnerContext)?.hold
  useEffect(() => (hold ? hold() : undefined), [hold])
}

/** The machine section a component is in (none on the one-machine page): its route key and label. */
export interface SectionValue {
  key: string
  label: string
}

export const SectionContext = createContext<SectionValue | null>(null)

/** Why a route's actions are off now, from the owner's reasons; a route not on the page is off. */
export function reasonOf(reasons: Readonly<Record<string, string | null>>, key: string): string | null {
  return key in reasons ? reasons[key] : `${MACHINE_TEXT.unreachable}.`
}

export function PageOwner({ children }: { children: ReactNode }) {
  const [notice, setNotice] = useState('')
  const [reasons, setReasons] = useState<Record<string, string | null>>({})
  const [holds, setHolds] = useState(0)
  const [stop, setStop] = useState<StopOperation | null>(null)

  const report = useCallback((key: string, reason: string | null | undefined) => {
    setReasons(prev => {
      if (reason === undefined) {
        if (!(key in prev)) return prev
        const next = { ...prev }
        delete next[key]
        return next
      }
      return key in prev && prev[key] === reason ? prev : { ...prev, [key]: reason }
    })
  }, [])

  const hold = useCallback(() => {
    setHolds(n => n + 1)
    let done = false
    return () => {
      if (done) return
      done = true
      setHolds(n => n - 1)
    }
  }, [])

  const openStop = useCallback((op: StopOperation) => setStop(op), [])
  const closeStop = useCallback(() => setStop(null), [])

  const value = useMemo<PageOwnerValue>(() => ({
    notice,
    announce: setNotice,
    reasons,
    report,
    holding: holds > 0,
    hold,
    openStop,
  }), [notice, reasons, report, holds, hold, openStop])

  // the Stop dialog's own context: the route's adapter it opened with, and nothing that follows
  // the section (the dialog reads only `api`; its Stop button follows `reasons` below)
  const stopCtx = useMemo(() => (stop ? {
    api: stop.api,
    disabledReason: null,
    reasonId: undefined,
    announce: setNotice,
    refresh: () => {},
    now: new Date().toISOString(),
  } : null), [stop])
  const stopLabel = stop?.label ?? ''
  const stopNotice = useCallback((msg: string) => setNotice(machineNotice(stopLabel, msg)), [stopLabel])

  return (
    <PageOwnerContext.Provider value={value}>
      {children}
      {stop && stopCtx ? (
        <ShelfContext.Provider value={stopCtx}>
          <StopDialog
            key={String(stop.plan.plan_id)}
            session={stop.session}
            plan={stop.plan}
            off={reasonOf(reasons, stop.key)}
            onClose={closeStop}
            onNotice={stopNotice}
          />
        </ShelfContext.Provider>
      ) : null}
    </PageOwnerContext.Provider>
  )
}
