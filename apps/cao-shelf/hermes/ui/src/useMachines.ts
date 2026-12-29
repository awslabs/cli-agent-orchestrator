import { useCallback, useEffect, useRef, useState } from 'react'
import { pageKindOf } from './shared/machines'
import { ctxSetInterval } from './ctx'
import { type HermesHost, type HostMachine, getHost, newRouteCache, readMachines, restGoesTo, restTarget } from './machines'
import { usePageOwner } from './owner'

/** The machines are read again this often (ms), on the host's interval timer. */
export const MACHINES_MS = 30000

/** How long the page waits for the first read of the machines (ms) before it shows the
 *  one-machine page, as it did before it read them. A later read can still show several. */
export const FIRST_READ_MS = 4000

/** `undefined` until the first read of the machines answers, `null` on a Desktop without the
 *  multi-machine door, else the machines of the current roster (one, or none, too). */
export type Machines = HostMachine[] | null | undefined

/** What the page shows: `undefined` until the machines are known, `one` (the one-machine page) or
 *  `several` (a section per machine). */
export type PageKind = 'one' | 'several' | undefined

/** The page kind, decided at each render from the current roster: several when two or more
 *  machines can be read (`pageKindOf`: reach `ready`), or when the one that can be read is not where
 *  `pluginCtx.rest()` goes (`restGoesTo`: the one-machine page would read another machine), else
 *  one. A machine that is not connected, not reachable or run as another profile does not count.
 *  While the page owner holds (a dialog is open) the page keeps the kind it has,
 *  since the other kind is another component tree and would unmount the dialog; the roster itself is
 *  never held, so a machine that left has no section, no poll and no Start choice meanwhile. */
export function usePageKind(machines: Machines): PageKind {
  const holding = usePageOwner()?.holding ?? false
  const want: PageKind = machines === undefined ? undefined
    : machines === null ? 'one'
      : pageKindOf(machines, m => restGoesTo(getHost(), m))
  const [kind, setKind] = useState<PageKind>(want)
  const next = kind === undefined || !holding ? want : kind
  if (next !== kind) setKind(next)
  return next
}

/** The page's machines, read now and every `MACHINES_MS`, and a read of them now (`readAgain`: the
 *  machines page asks it when a machine's route is not the current one, `routeCurrent`). A failed
 *  read keeps the last list (the one-machine page if no read has answered). A read that answers
 *  after a newer one is dropped. The list keeps its identity while nothing in it changes and
 *  `pluginCtx.rest()` still goes where it went at the last read: a focus that moved with the same
 *  roster is a new list, so the page renders again and its kind (`usePageKind`) and Settings follow
 *  it. */
export function useMachines(host: HermesHost | undefined = getHost()): [Machines, () => void] {
  const [machines, setMachines] = useState<Machines>(host?.agents ? undefined : null)
  const again = useRef<() => void>(() => {})
  useEffect(() => {
    if (!host?.agents) return
    let dead = false
    let issued = 0
    let shown = 0
    // each machine's last routes: a machine whose routes are slow to read keeps them meanwhile
    const known = newRouteCache()
    // where pluginCtx.rest() went at the last read that answered
    let restAt = ''
    const apply = (read: number, next: HostMachine[] | null) => {
      if (dead || read < shown) return
      shown = read
      const at = JSON.stringify(restTarget(host))
      const moved = at !== restAt
      restAt = at
      setMachines(prev => (!moved && JSON.stringify(prev) === JSON.stringify(next) ? prev : next))
    }
    const read = () => {
      const n = ++issued
      readMachines(host, known, late => apply(n, late)).then(
        next => apply(n, next),
        () => {
          /* the roster did not answer: keep the last list, or show the one-machine page */
          if (!dead) setMachines(prev => (prev === undefined ? null : prev))
        },
      )
    }
    read()
    again.current = read
    const stop = ctxSetInterval(read, MACHINES_MS)
    let waited = false
    const stopWait = ctxSetInterval(() => {
      if (waited) return
      waited = true
      stopWait()
      setMachines(prev => (prev === undefined ? null : prev))
    }, FIRST_READ_MS)
    return () => {
      dead = true
      again.current = () => {}
      stop()
      stopWait()
    }
  }, [host])
  const readAgain = useCallback(() => again.current(), [])
  return [machines, readAgain]
}
