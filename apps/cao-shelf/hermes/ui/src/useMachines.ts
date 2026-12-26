import { createContext, useContext, useEffect, useState } from 'react'
import { ctxSetInterval } from './ctx'
import { type HermesHost, type HostMachine, getHost, newRouteCache, readMachines } from './machines'

/** The machines are read again this often (ms), on the host's interval timer. */
export const MACHINES_MS = 30000

/** How long the page waits for the first read of the machines (ms) before it shows the
 *  one-machine page, as it did before it read them. A later read can still show several. */
export const FIRST_READ_MS = 4000

/** `undefined` until the first read of the machines answers, `null` with one machine (or a Desktop
 *  without the multi-machine door), else the machines. */
export type Machines = HostMachine[] | null | undefined

// Dialogs open now. While one is open the page keeps its kind (one machine or several): the other
// kind is another component tree, so switching would unmount the dialog, and a Start in flight
// would lose its answer. The first read after the dialog closes switches it. Meanwhile the machines
// page still gets the current roster (one machine too), so a machine that left is not offered.
let openDialogs = 0

/** Call in a dialog: while it is open, the page does not switch between one machine and several. */
export function useHoldPageKind(): void {
  useEffect(() => {
    openDialogs += 1
    return () => {
      openDialogs -= 1
    }
  }, [])
}

/** A machine section's hold, for its dialogs. `hold` is called while a dialog is open and gives back
 *  the release: the section keeps its cards under the dialog, and the page keeps the section, even
 *  when the machine cannot be read or leaves the roster, so an action in flight keeps its answer.
 *  `off` is why a new action there is off now (the machine cannot be read), else null. */
export interface SectionHoldValue {
  hold: () => () => void
  off: string | null
}

export const SectionHoldContext = createContext<SectionHoldValue | null>(null)

/** Call in a dialog of a machine section: holds the section while the dialog is open. Gives back
 *  why a new action is off now, or null (also on the one-machine page, which has no sections). */
export function useHoldSection(): string | null {
  const section = useContext(SectionHoldContext)
  const hold = section?.hold
  useEffect(() => (hold ? hold() : undefined), [hold])
  return section?.off ?? null
}

const several = (m: Machines) => Array.isArray(m)

/** The page's machines, read now and every `MACHINES_MS`. A failed read keeps the last list (the
 *  one-machine page if no read has answered). A read that answers after a newer one is dropped.
 *  The list keeps its identity while nothing in it changes. */
export function useMachines(host: HermesHost | undefined = getHost()): Machines {
  const [machines, setMachines] = useState<Machines>(host?.agents ? undefined : null)
  useEffect(() => {
    if (!host?.agents) return
    let dead = false
    let issued = 0
    let shown = 0
    // each machine's last routes: a machine whose routes are slow to read keeps them meanwhile
    const known = newRouteCache()
    const apply = (read: number, next: HostMachine[] | null) => {
      if (dead || read < shown) return
      shown = read
      setMachines(prev => {
        if (prev !== undefined && openDialogs > 0 && several(prev) !== several(next)) return prev
        return JSON.stringify(prev) === JSON.stringify(next) ? prev : next
      })
    }
    const read = () => {
      const n = ++issued
      readMachines(host, known, late => apply(n, late), openDialogs > 0).then(
        next => apply(n, next),
        () => {
          /* the roster did not answer: keep the last list, or show the one-machine page */
          if (!dead) setMachines(prev => (prev === undefined ? null : prev))
        },
      )
    }
    read()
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
      stop()
      stopWait()
    }
  }, [host])
  return machines
}
