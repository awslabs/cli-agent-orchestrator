import { useEffect, useState } from 'react'
import { ctxSetInterval } from './ctx'
import { type HermesHost, type HostMachine, getHost, readMachines } from './machines'

/** The machines are read again this often (ms), on the host's interval timer. */
export const MACHINES_MS = 30000

/** The page's machines, read now and every `MACHINES_MS`; null while there is one machine. A
 *  failed read keeps the last list. The list keeps its identity while nothing in it changes, so the
 *  machines' polls do not restart. */
export function useMachines(host: HermesHost | undefined = getHost()): HostMachine[] | null {
  const [machines, setMachines] = useState<HostMachine[] | null>(null)
  useEffect(() => {
    if (!host?.agents) return
    let dead = false
    const read = () => {
      readMachines(host).then(
        next => {
          if (dead) return
          setMachines(prev => (JSON.stringify(prev) === JSON.stringify(next) ? prev : next))
        },
        () => {
          /* the roster did not answer: keep the last list */
        },
      )
    }
    read()
    const stop = ctxSetInterval(read, MACHINES_MS)
    return () => {
      dead = true
      stop()
    }
  }, [host])
  return machines
}
