import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ShelfApi } from 'shelf-core-ui/api'
import { RPC_TIMEOUT_MS, makeRpcApi, withRestFallback } from '../src/rpc'
import { makeApi } from '../src/api'
import { MACHINE_TEXT } from '../src/shared/machines'
import { answerHeld, awaitingRead, clearStarts, heldReason, onMachine, readOn, shelfShown, startAnyway, startHeld, startOn, subscribeStarts } from '../src/starts'
import { START_WAIT, isWaitMethod, isWaitPath } from './startWait'

// The page's record of its Starts (Copilot 5064659182, 5064659197): one rule, by machine, kept
// outside the page components. No read ends a held Start (round 17). Start anyway only after a
// read of CAO that began after the first answer to a read sent after the expiry (Copilot
// 5065981858), both on the backend's clock.
let now = 0
// the machine's wall clock (ms): years from the page's monotonic clock
let backend = 0
const unknown = { error: { code: 'result_unknown', message: 'not known', retryable: false } }
const known = { error: { code: 'cao_error', message: 'refused', retryable: false } }
// the backend's ISO time, as tiering._iso writes it (whole seconds)
const iso = (ms: number) => new Date(ms).toISOString().replace(/\.\d{3}Z$/, 'Z')
// a shelf that reached CAO, whose last good read began at `readAt` on the backend's clock
const fresh = (readAt: number, url = 'http://127.0.0.1:9889') =>
  ({ stale_snapshot: false, cao: { reachable: true, base_url: url }, snapshot_age_seconds: 0, last_good_at: iso(readAt) })
const down = (readAt: number) => ({ stale_snapshot: true, cao: { reachable: false }, snapshot_age_seconds: 40, last_good_at: iso(readAt) })
const T = RPC_TIMEOUT_MS.start

/** `shelf` as the RPC door gives it: the backend's clock as it answered (`served_at`, `at`). */
async function viaRpc(shelf: object, at = backend): Promise<unknown> {
  const api = makeRpcApi(async () => ({ ...shelf, served_profile: 'default', served_at: at }), 'default', () => now)
  return api.shelf(null)
}
/** A read of `machine` sent now, through the RPC door: the backend answers at `backend`, and its
 *  last good read of CAO began half a second before (`readAt`). */
async function read(machine: string, shelf: (readAt: number) => object = fresh, readAt = backend - 500): Promise<void> {
  readOn(machine, now, await viaRpc(shelf(readAt)))
}
/** The page's next poll: time goes on, on both clocks. */
async function poll(machine: string, shelf: (readAt: number) => object = fresh): Promise<void> {
  now += 5000
  backend += 5000
  await read(machine, shelf)
}

beforeEach(() => {
  now = 1000
  backend = Date.UTC(2031, 0, 1)
  vi.spyOn(performance, 'now').mockImplementation(() => now)
  clearStarts()
})
afterEach(() => vi.restoreAllMocks())

function pending() {
  let settle!: { ok: (v: unknown) => void; fail: (e: unknown) => void }
  const p = new Promise((ok, fail) => { settle = { ok, fail } })
  return { p, settle }
}
const after = () => { now = 1000 + T + 5000 }
const failed = async (machine = 'vm-1') => expect(startOn(machine, async () => { throw unknown })).rejects.toBe(unknown)
/** The page shows the shelf answer of this read (its poll took it: `shelfShown`). */
const show = async (read: Promise<unknown>) => shelfShown(await read)

describe('starts: one rule for Start on a machine', () => {
  it('a Start in flight holds its machine only, by connection', async () => {
    const s = pending()
    const sent = startOn('vm-1', () => s.p)
    expect(startHeld('vm-1')).toBe(true)
    expect(startHeld('local')).toBe(false)
    // a machine the page cannot tell is held while any machine is
    expect(startHeld(null)).toBe(true)
    s.settle.ok({ session: 'x' })
    await sent
    expect(startHeld('vm-1')).toBe(false)
    expect(startHeld(null)).toBe(false)
  })

  it('a known failure resolves it, and the error is passed on', async () => {
    await expect(startOn('vm-1', async () => { throw known })).rejects.toBe(known)
    expect(startHeld('vm-1')).toBe(false)
    expect(() => startOn('vm-1', () => { throw new Error('sync') })).toThrow('sync')
    expect(startHeld('vm-1')).toBe(false)
  })

  it('a Start not known holds its machine; no read ends it, before or after its expiry', async () => {
    await expect(startOn('vm-1', async () => { now += 5000; throw unknown })).rejects.toBe(unknown)
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    await read('vm-1') // before the expiry (1000 + T): a read shows nothing of the Start
    await poll('vm-1')
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    startAnyway('vm-1') // its time has not run out: the user cannot end it yet
    expect(startHeld('vm-1')).toBe(true)
    after()
    await read('vm-1') // the first answer after the expiry: its snapshot can be older
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    for (let i = 0; i < 3; i += 1) {
      await poll('vm-1') // a read of CAO after that answer: Start anyway, never an end
      expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
    }
    startAnyway('vm-1')
    expect(startHeld('vm-1')).toBe(false)
  })

  it('a not-known answer that came after the deadline (a REST Start) expires when it came', async () => {
    const s = pending()
    const sent = startOn('local', () => s.p).catch(() => null)
    now += T + 20_000
    s.settle.fail(unknown)
    await sent
    readOn('local', 1000 + T + 1000, await viaRpc(fresh(backend - 500))) // sent before the answer came
    await poll('local')
    expect(heldReason('local')).toBe(MACHINE_TEXT.startHeld)
    await poll('local') // the first one sent after it
    await poll('local')
    expect(heldReason('local')).toBe(MACHINE_TEXT.startCheck)
  })

  it('pr-review F2: a REST Start that Hermes Desktop ended (no envelope) holds its machine; a backend error does not', async () => {
    // what pluginCtx.rest rejects with: a plain Error at Desktop's 30 s deadline
    // (electron/api-transport.ts withRequestDeadline), an HTTP error as "<status>: <body>" (httpStatusError)
    let fail: unknown = new Error("Error invoking remote method 'hermes:api': Error: Timed out connecting to Hermes backend after 30000ms")
    // the Start's wait lookup answers; the Start itself fails with `fail`
    const rest = onMachine(makeApi(vi.fn((path: string) => (isWaitPath(path) ? Promise.resolve(START_WAIT) : Promise.reject(fail)))), 'local')
    const START = { idempotency_key: 'k', agent_profile: 'dev', working_directory: '/w' }
    await expect(rest.start(START)).rejects.toMatchObject({ error: { code: 'result_unknown' }, message: MACHINE_TEXT.startUnknown })
    expect(heldReason('local')).toBe(MACHINE_TEXT.startHeld)
    clearStarts()
    fail = new Error(`502: ${JSON.stringify(known)}`)
    await expect(rest.start(START)).rejects.toMatchObject({ status: 502, error: { code: 'cao_error' } })
    expect(startHeld('local')).toBe(false)
  })

  it('a read while a Start is in flight does nothing to it', async () => {
    const s = pending()
    void startOn('vm-1', () => s.p)
    now += 10 * T
    await read('vm-1')
    await poll('vm-1')
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    startAnyway('vm-1')
    expect(startHeld('vm-1')).toBe(true)
  })

  it('tells each change to the pages that show it, until they stop listening', async () => {
    const seen = vi.fn()
    const stop = subscribeStarts(seen)
    await startOn('vm-1', async () => ({ session: 'x' }))
    expect(seen).toHaveBeenCalledTimes(2) // sent, then resolved
    await read('vm-1') // nothing to mark: no change
    expect(seen).toHaveBeenCalledTimes(2)
    stop()
    await startOn('vm-1', async () => ({ session: 'y' }))
    expect(seen).toHaveBeenCalledTimes(2)
  })

  it('a new load of the plugin starts with none', async () => {
    void startOn('vm-1', () => new Promise(() => {}))
    clearStarts()
    expect(startHeld('vm-1')).toBe(false)
  })
})

// Copilot 5065981858: a shelf answer after the expiry can carry a snapshot read before it (the
// poller was busy), so reaching CAO is not enough. The first answer to a read sent after the expiry
// gives a mark: its backend's clock as it answered (`served_at`). Start anyway needs a read of CAO
// that began at or after the mark (`last_good_at`), on that same clock: no skew to the page's.
describe('starts: Start anyway only after a read of CAO that began after the expiry', () => {
  it('a snapshot read before the expiry and answered after it does not offer Start anyway', async () => {
    await failed()
    const before = backend // the poller's last good read began before the Start's time ran out
    after()
    backend += T + 5000
    for (let i = 0; i < 3; i += 1) {
      now += 5000
      backend += 5000
      await read('vm-1', fresh, before) // the poller is busy: the same old snapshot, answered later
      expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    }
    // the next answer with a new read, begun after the first answer: Start anyway
    await read('vm-1', fresh, backend - 1000)
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
  })

  it('a new read begun before the mark does not count; one at or after it does, also in the same answer', async () => {
    await failed()
    after()
    const mark = backend
    await read('vm-1', fresh, mark - 2000) // the first answer: the mark
    now += 5000
    backend += 5000
    await read('vm-1', fresh, mark - 1) // a newer read, but begun before the mark
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    await read('vm-1', fresh, mark) // begun at the mark (whole seconds)
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
    startAnyway('vm-1')
    // the same answer can do both, when its read began as it answered
    await failed()
    now += T + 5000
    backend = Date.UTC(2031, 0, 2)
    await read('vm-1', fresh, backend)
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
  })

  it('a read sent before the expiry gives no mark, though it was answered after it', async () => {
    await failed()
    const sentAt = now // before the expiry
    after()
    backend += T + 5000
    readOn('vm-1', sentAt, await viaRpc(fresh(backend - 500)))
    now += 5000
    backend += 5000
    readOn('vm-1', sentAt, await viaRpc(fresh(backend - 500))) // its new read counts for no mark
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    await read('vm-1') // sent after it: the mark
    await poll('vm-1')
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
  })

  it('a machine whose CAO is down does not offer Start anyway, whatever its read times', async () => {
    await failed()
    after()
    await read('vm-1', down)
    for (let i = 0; i < 3; i += 1) {
      await poll('vm-1', down)
      await read('vm-1', down, backend + 60_000)
      expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    }
    await poll('vm-1') // CAO answers again, a read begun after the mark
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
  })

  it('a backend clock far behind or ahead of the page works: only the backend\'s own times are compared', async () => {
    for (const at of [Date.UTC(1999, 0, 1), Date.UTC(2125, 5, 1), 5000]) {
      clearStarts()
      now = 1000
      backend = at
      await failed()
      after()
      await read('vm-1')
      expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
      await poll('vm-1')
      expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
    }
  })

  it('an answer without the backend\'s clock (main\'s backend) gives no mark: it says so, and the way out', async () => {
    await failed()
    after()
    const rest = (readAt: number) => fresh(readAt) // no served_at
    readOn('vm-1', now, rest(backend + 60_000))
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startNoClock)
    now += 5000
    readOn('vm-1', now, rest(backend + 120_000))
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startNoClock)
    startAnyway('vm-1') // not offered: nothing ends
    expect(startHeld('vm-1')).toBe(true)
    // an answer with the clock gives the mark; a read after it Start anyway, with the clock or not
    await read('vm-1')
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    backend += 5000
    readOn('vm-1', now, rest(backend - 500))
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
    // a new load of the plugin (Reload desktop plugins) starts with none
    clearStarts()
    expect(startHeld('vm-1')).toBe(false)
  })

  it('reads that are not shelves, or bad times, do nothing', async () => {
    await failed()
    after()
    for (const bad of [null, 'x', { revision: 3, unchanged: true }, { ...fresh(backend), last_good_at: 'soon' }, { ...fresh(backend), last_good_at: null }]) {
      readOn('vm-1', now, await viaRpc(bad === null || typeof bad !== 'object' ? {} : bad))
      readOn('vm-1', now, bad)
    }
    await poll('vm-1', () => ({ ...fresh(backend), last_good_at: 'soon' }))
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    await poll('vm-1')
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
  })
})

// round 18b: the REST shelf route names the backend's clock too (`served_at`), so a Start over
// REST (the one-machine page, the REST fallback) gets Start anyway the same way as over RPC
describe('starts: Start anyway over REST', () => {
  /** The one-machine page's adapter: `pluginCtx.rest()` to this branch's backend, whose shelf
   *  answers name its clock as it answers (`served_at`); a Start CAO got and did not answer. */
  function overRest(readAt: () => number) {
    const rest = vi.fn(async (path: string) => {
      if (isWaitPath(path)) return START_WAIT
      if (path.split('?')[0] === '/sessions') {
        now += 5000 // the backend answers once it is done: before the page's deadline
        throw new Error(`502: ${JSON.stringify(unknown)}`)
      }
      return { ...fresh(readAt()), served_at: backend }
    })
    return { rest, m: onMachine(makeApi(rest), 'local') }
  }

  it('a snapshot read before the expiry does not offer it; the next answer with a new last_good_at does', async () => {
    let readAt = backend - 500
    const { m } = overRest(() => readAt)
    await show(m.shelf(null))
    await expect(m.start({} as never)).rejects.toMatchObject({ error: { code: 'result_unknown' } })
    expect(heldReason('local')).toBe(MACHINE_TEXT.startHeld)
    // before the expiry: reads of CAO end nothing and offer nothing
    for (let i = 0; i < 3; i += 1) {
      now += 5000
      backend += 5000
      readAt = backend - 500
      await show(m.shelf(null))
      expect(heldReason('local')).toBe(MACHINE_TEXT.startHeld)
    }
    startAnyway('local')
    expect(startHeld('local')).toBe(true)
    // after it: the poller is busy, each answer carries the snapshot read before the expiry
    const before = readAt
    after()
    for (let i = 0; i < 3; i += 1) {
      backend += 5000
      readAt = before
      await show(m.shelf(null))
      expect(heldReason('local')).toBe(MACHINE_TEXT.startHeld)
      now += 5000
    }
    // the next answer with a new read of CAO, begun after the first answer after the expiry
    backend += 5000
    readAt = backend - 500
    await show(m.shelf(null))
    expect(heldReason('local')).toBe(MACHINE_TEXT.startCheck)
    startAnyway('local')
    expect(startHeld('local')).toBe(false)
  })

  it('a REST answer whose CAO is down offers nothing; main\'s backend (no served_at) keeps the way out', async () => {
    const down = vi.fn(async (path: string) => {
      if (isWaitPath(path)) return START_WAIT
      if (path.split('?')[0] === '/sessions') throw new Error(`502: ${JSON.stringify(unknown)}`)
      return { ...fresh(backend - 500), cao: { reachable: false }, served_at: backend }
    })
    const m = onMachine(makeApi(down), 'local')
    await m.start({} as never).catch(() => null)
    after()
    await show(m.shelf(null))
    backend += 5000
    await show(m.shelf(null))
    expect(heldReason('local')).toBe(MACHINE_TEXT.startHeld)
    clearStarts()
    const main = onMachine(makeApi(async (path: string) => {
      if (isWaitPath(path)) return START_WAIT
      if (path.split('?')[0] === '/sessions') throw new Error(`502: ${JSON.stringify(unknown)}`)
      return fresh(backend + 60_000)
    }), 'local')
    await main.start({} as never).catch(() => null)
    now += T + 5000
    await show(main.shelf(null))
    expect(heldReason('local')).toBe(MACHINE_TEXT.startNoClock)
  })
})

describe('onMachine: the adapter of one machine', () => {
  // a machine read through the RPC door; each answer comes at the backend's clock then
  const api = () => {
    const request = vi.fn(async (method: string): Promise<unknown> => {
      if (isWaitMethod(method)) return { ...START_WAIT, served_profile: 'default', served_at: backend }
      if (method.endsWith('.start')) return { ...unknown, status: 502, served_profile: 'default', served_at: backend }
      return { ...fresh(backend - 500), served_profile: 'default', served_at: backend }
    })
    const rpc = makeRpcApi(request, 'default', () => now)
    return { rpc, request }
  }

  it('records its Starts; its reads after the expiry offer Start anyway and end nothing', async () => {
    const { rpc } = api()
    const m = onMachine(rpc, 'vm-1')
    await show(m.shelf(null)) // the first answer gives the RPC door its clock
    await expect(m.start({} as never)).rejects.toMatchObject({ error: { code: 'result_unknown' } })
    expect(startHeld('vm-1')).toBe(true)
    now = 1000 + T - 1
    await show(m.shelf(null)) // sent before the expiry
    backend += 5000
    await show(m.shelf(null))
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    now = 1000 + T
    await show(m.shelf(null)) // sent at the expiry: the mark
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    backend += 5000
    await show(m.shelf(null))
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
    expect(m.ask).toBe(rpc.ask)
  })

  it('the time of a read is when it was sent, not when it finished', async () => {
    const { rpc, request } = api()
    const m = onMachine(rpc, 'vm-1')
    await show(m.shelf(null))
    await m.start({} as never).catch(() => null)
    let answer!: (v: unknown) => void
    request.mockImplementationOnce(() => new Promise(ok => { answer = ok }))
    const slow = m.shelf(null) // sent before the expiry
    now = 1000 + T + 60_000
    backend += T + 60_000
    answer({ ...fresh(backend - 500), served_profile: 'default', served_at: backend })
    await show(slow)
    backend += 5000
    await show(m.shelf(null)) // the mark
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    backend += 5000
    await show(m.shelf(null))
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
  })

  it('no connection: the adapter itself, nothing recorded', () => {
    const a = { shelf: vi.fn(), start: vi.fn() } as unknown as ShelfApi
    expect(onMachine(a, null)).toBe(a)
  })
})

// Rounds 11-16 found a way for each automatic end to trust the wrong read: a read of another
// profile, a settings change of the same profile's cao_url (Copilot 5065814993), two addresses of
// one CAO, a Start whose profile the page did not know. CAO cannot say a Start is over, so no read
// ends a held Start, whatever it shows; the user ends it with Start anyway.
describe('starts: no read ends a held Start', () => {
  const A = 'http://127.0.0.1:9889'
  const B = 'http://127.0.0.1:9999'
  const at = (url: string) => (readAt: number) => fresh(readAt, url)

  it('5065814993: Settings move the profile to another cao_url: a read there ends nothing', async () => {
    await read('vm-1', at(A)) // the profile reads A
    await failed() // the Start went to A
    after()
    await read('vm-1', at(B)) // Settings moved it to B
    await poll('vm-1', at(B))
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
    await poll('vm-1', at(A)) // and back to A
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
  })

  it('reads of its own CAO, of another profile, by another address of one CAO: none ends it', async () => {
    await failed()
    after()
    for (const url of [A, B, 'http://localhost:9889', A]) {
      await poll('vm-1', at(url))
      expect(startHeld('vm-1')).toBe(true)
    }
    startAnyway('vm-1')
    expect(startHeld('vm-1')).toBe(false)
  })

  it('a read of another machine does nothing to it', async () => {
    await failed()
    after()
    await read('vm-2')
    await poll('vm-2')
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    expect(startHeld('vm-2')).toBe(false)
    startAnyway('vm-2')
    expect(startHeld('vm-1')).toBe(true)
  })
})

// pr-review F2: a held Start says why; once its time ran out and a read of its machine reached CAO
// after it, the user who checked the shelf can end the hold (Start anyway).
describe('starts: why Start is off, and Start anyway', () => {
  it('says it waits, then offers Start anyway; a machine the page cannot tell is held too', async () => {
    expect(heldReason('vm-1')).toBeNull()
    const s = pending()
    const sent = startOn('vm-1', () => s.p).catch(() => null)
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld) // in flight
    s.settle.fail(unknown)
    await sent
    after()
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld) // no read since
    await read('vm-1')
    await poll('vm-1')
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
    expect(heldReason(null)).toBe(MACHINE_TEXT.startCheck)
    startAnyway('vm-1')
    expect(startHeld('vm-1')).toBe(false)
    expect(startHeld(null)).toBe(false)
  })

  it('5065981838: a Start on a held machine is refused with the held text: nothing sent, nothing recorded', async () => {
    await startOn('vm-1', async () => { throw unknown }).catch(() => null)
    const seen = vi.fn()
    const stop = subscribeStarts(seen)
    const send = vi.fn(async () => ({ session: 'x' }))
    await expect(startOn('vm-1', send)).rejects.toThrow(MACHINE_TEXT.startHeld)
    expect(send).not.toHaveBeenCalled()
    expect(seen).not.toHaveBeenCalled() // nothing recorded
    after()
    await read('vm-1')
    await poll('vm-1')
    seen.mockClear()
    await expect(startOn('vm-1', send)).rejects.toThrow(MACHINE_TEXT.startCheck)
    expect(send).not.toHaveBeenCalled()
    expect(seen).not.toHaveBeenCalled()
    stop()
    // the click ended the hold first: the next Start is sent
    startAnyway('vm-1')
    await expect(startOn('vm-1', send)).resolves.toEqual({ session: 'x' })
    expect(send).toHaveBeenCalledTimes(1)
    // a Start in flight holds its machine too; another machine is free
    const s = pending()
    void startOn('vm-1', () => s.p)
    await expect(startOn('vm-1', send)).rejects.toThrow(MACHINE_TEXT.startHeld)
    await expect(startOn('vm-2', send)).resolves.toEqual({ session: 'x' })
    expect(send).toHaveBeenCalledTimes(2)
  })

  it('a known outcome ends its own record at once, and only that one', async () => {
    await startOn('vm-1', async () => { throw unknown }).catch(() => null)
    const s = pending()
    const sent = startOn('vm-2', () => s.p)
    s.settle.ok({ session: 'x' })
    await sent
    expect(startHeld('vm-2')).toBe(false)
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld) // the not-known one still holds
    await expect(startOn('vm-3', async () => { throw known })).rejects.toBe(known)
    expect(startHeld('vm-3')).toBe(false)
  })
})

// Copilot 5066347222: the poll hook drops an answer that a newer poll replaced; only the answers
// the page shows (`shelfShown`, from the Hermes poll hook) count for the Starts
describe('starts: only a shelf the page shows counts', () => {
  it('a dropped answer with a read of CAO after the mark offers nothing; the one shown does', async () => {
    const rpc = makeRpcApi(async (method: string) => (isWaitMethod(method) ? { ...START_WAIT, served_profile: 'default', served_at: backend }
      : method.endsWith('.start')
      ? { ...unknown, status: 502, served_profile: 'default', served_at: backend }
      : { ...fresh(backend - 500), served_profile: 'default', served_at: backend }), 'default', () => now)
    const m = onMachine(rpc, 'vm-1')
    await show(m.shelf(null))
    await m.start({} as never).catch(() => null)
    after()
    await show(m.shelf(null)) // the mark
    backend += 5000
    const dropped = await m.shelf(null) // its poll was replaced: the page does not show it
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    shelfShown(dropped) // the same answer, once shown
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
  })

  it('an answer no machine adapter gave, or none, counts for nothing', async () => {
    await failed()
    after()
    shelfShown(null)
    shelfShown({ ...fresh(backend), served_at: backend })
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
  })
})

// Copilot 5066347133: an Answer whose call got no reply may still wait in the gateway's queue and
// run until its expiry, so no other answer to that terminal goes out until the page's deadline
describe('answers: an Answer whose call got no reply holds its terminal until its expiry', () => {
  const A = RPC_TIMEOUT_MS.answer
  const body = { answer: 'y', expect_status: 'waiting_user_answer', prompt_token: 't' } as never
  /** A machine over the RPC door whose answer call is `answer`; its clock read first. */
  async function machine(id: string, answer: () => Promise<unknown>) {
    const request = vi.fn(async (method: string): Promise<unknown> => (method.endsWith('.answer')
      ? answer()
      : { ...fresh(backend - 500), served_profile: 'default', served_at: backend }))
    const m = onMachine(makeRpcApi(request, 'default', () => now), id)
    await m.shelf(null)
    return { m, request, answers: () => request.mock.calls.filter(([method]) => method.endsWith('.answer')).length }
  }

  it('a rejection at once holds that terminal of that machine to the deadline; a call then is refused with no call', async () => {
    const { m, answers } = await machine('vm-1', async () => { throw new Error('the connection dropped') })
    const free = await machine('local', async () => ({ delivered: true, served_profile: 'default', served_at: backend }))
    await expect(m.answer('w1', body)).rejects.toMatchObject({ error: { code: 'result_unknown' } })
    expect(answerHeld(m, 'w1')).toBe(true)
    expect(answerHeld(m, 'w2')).toBe(false)
    expect(answerHeld(free.m, 'w1')).toBe(false)
    await expect(m.answer('w1', body)).rejects.toThrow(MACHINE_TEXT.answerHeld)
    expect(answers()).toBe(1)
    await expect(free.m.answer('w1', body)).resolves.toMatchObject({ delivered: true })
    // another adapter of that machine (a card mounted again, another page kind) is held too
    const again = onMachine(makeApi(async () => ({ delivered: true })), 'vm-1')
    expect(answerHeld(again, 'w1')).toBe(true)
    now += A - 1
    expect(answerHeld(m, 'w1')).toBe(true)
    now += 1
    expect(answerHeld(m, 'w1')).toBe(false)
    await expect(m.answer('w1', body)).rejects.toMatchObject({ error: { code: 'result_unknown' } })
    expect(answers()).toBe(2)
  })

  it('a call that timed out at its deadline holds nothing more', async () => {
    const { m } = await machine('vm-1', async () => { now += A; throw new Error('Request timed out') })
    await m.answer('w1', body).catch(() => null)
    expect(answerHeld(m, 'w1')).toBe(false)
  })

  it('a reply holds nothing: the backend\'s own result_unknown, a refusal, a call that never left, REST', async () => {
    const replies: Array<() => Promise<unknown>> = [
      async () => ({ ...unknown, status: 502, served_profile: 'default', served_at: backend }),
      async () => ({ error: { code: 'prompt_changed', message: 'changed', retryable: false }, status: 409, served_profile: 'default', served_at: backend }),
      async () => { throw Object.assign(new Error('not connected'), { kind: 'not_connected' }) },
      async () => { throw Object.assign(new Error('refused'), { code: 4003, data: { reason: 'permission_denied' } }) },
    ]
    for (const reply of replies) {
      const { m } = await machine('vm-1', reply)
      await m.answer('w1', body).catch(() => null)
      expect(answerHeld(m, 'w1')).toBe(false)
    }
    const rest = onMachine(makeApi(async () => { throw new Error(`502: ${JSON.stringify(unknown)}`) }), 'local')
    await expect(rest.answer('w1', body)).rejects.toMatchObject({ error: { code: 'result_unknown' } })
    expect(answerHeld(rest, 'w1')).toBe(false)
  })

  // Copilot 5066536891: the hold is taken at the send, so a card that mounts again (another adapter
  // of the machine: a reopened page, or the one-machine page's REST adapter) sends no second answer
  // while the first is pending; a reply of any kind ends it at once
  it('a pending call holds that terminal from its send, on every adapter of the machine; its reply ends it at once', async () => {
    const replies: Array<{ give: (s: ReturnType<typeof pending>['settle']) => void; holds: boolean }> = [
      { give: s => s.ok({ delivered: true, served_profile: 'default', served_at: backend }), holds: false },
      { give: s => s.ok({ error: { code: 'prompt_changed', message: 'changed', retryable: false }, status: 409, served_profile: 'default', served_at: backend }), holds: false },
      { give: s => s.ok({ ...unknown, status: 502, served_profile: 'default', served_at: backend }), holds: false },
      { give: s => s.fail(new Error('the connection dropped')), holds: true },
    ]
    for (const { give, holds } of replies) {
      clearStarts()
      const call = pending()
      const { m, answers } = await machine('vm-1', () => call.p)
      const sent = m.answer('w1', body).catch(() => null)
      expect(answerHeld(m, 'w1')).toBe(true)
      const rest = vi.fn(async () => ({ delivered: true }))
      const again = onMachine(makeApi(rest), 'vm-1') // the one-machine page's REST adapter
      expect(answerHeld(again, 'w1')).toBe(true)
      await expect(again.answer('w1', body)).rejects.toThrow(MACHINE_TEXT.answerHeld)
      expect(rest).not.toHaveBeenCalled()
      expect(answers()).toBe(1)
      give(call.settle)
      await sent
      expect(answerHeld(m, 'w1')).toBe(holds)
      expect(answerHeld(again, 'w1')).toBe(holds)
    }
  })

  // Copilot 5066704942: a REST write carries no expires_at and its handler has no expiry, so a
  // REST Answer (the one-machine page, the REST fallback) holds until its call settles, with no
  // deadline; only a write that carried an expires_at the backend enforces (RPC) ends at one
  it('a REST answer holds its terminal while pending, past the RPC deadline, and ends when its call settles', async () => {
    for (const end of ['ok', 'fail'] as const) {
      clearStarts()
      const call = pending()
      const rest = onMachine(makeApi(() => call.p as Promise<never>), 'local')
      const sent = rest.answer('w1', body).catch(() => null)
      expect(answerHeld(rest, 'w1')).toBe(true)
      now += A + 60000
      expect(answerHeld(rest, 'w1')).toBe(true)
      await expect(rest.answer('w1', body)).rejects.toThrow(MACHINE_TEXT.answerHeld)
      if (end === 'ok') call.settle.ok({ delivered: true })
      else call.settle.fail(new Error(`502: ${JSON.stringify(unknown)}`))
      await sent
      expect(answerHeld(rest, 'w1')).toBe(false)
    }
  })

  it('a REST fallback answer holds until it settles: one sent for want of the clock, one after a refusal', async () => {
    const rpcs: Array<() => Promise<unknown>> = [
      async () => { throw new Error('never called') }, // no read yet: the write goes to REST unsent
      async () => { throw Object.assign(new Error('unknown method'), { code: -32601 }) }, // RPC sent, refused
    ]
    for (const [i, answerRpc] of rpcs.entries()) {
      clearStarts()
      const request = vi.fn(async (method: string): Promise<unknown> => (method.endsWith('.answer')
        ? answerRpc()
        : { ...fresh(backend - 500), served_profile: 'default', served_at: backend }))
      const call = pending()
      const restAnswer = vi.fn(() => call.p as Promise<never>)
      const rest = { ...makeApi(async () => null), answer: restAnswer } as ShelfApi
      const m = onMachine(withRestFallback(makeRpcApi(request, 'default', () => now), rest, () => true), 'vm-1')
      if (i === 1) await m.shelf(null) // the clock: the write is sent over RPC, and refused
      const sent = m.answer('w1', body).catch(() => null)
      await vi.waitFor(() => expect(restAnswer).toHaveBeenCalledTimes(1))
      now += A + 60000
      expect(answerHeld(m, 'w1')).toBe(true)
      call.settle.ok({ delivered: true })
      await sent
      expect(answerHeld(m, 'w1')).toBe(false)
    }
  })

  it('an RPC answer with no reply at all ends at its deadline, while its call is still pending', async () => {
    const hung = pending()
    const { m } = await machine('vm-1', () => hung.p)
    void m.answer('w1', body).catch(() => null)
    now += A - 1
    expect(answerHeld(m, 'w1')).toBe(true)
    now += 1
    expect(answerHeld(m, 'w1')).toBe(false)
  })

  it('a reply that comes after a later answer was sent ends only its own hold', async () => {
    const first = pending()
    let n = 0
    const later = pending()
    const { m } = await machine('vm-1', () => (++n === 1 ? first.p : later.p))
    const one = m.answer('w1', body).catch(() => null)
    now += A // the first one's hold ran out: a second answer goes out
    const two = m.answer('w1', body).catch(() => null)
    expect(answerHeld(m, 'w1')).toBe(true)
    first.settle.ok({ delivered: true, served_profile: 'default', served_at: backend })
    await one
    expect(answerHeld(m, 'w1')).toBe(true)
    later.settle.ok({ delivered: true, served_profile: 'default', served_at: backend })
    await two
    expect(answerHeld(m, 'w1')).toBe(false)
  })

  it('an adapter onMachine did not make holds nothing; a new load of the plugin starts with none', async () => {
    const { m } = await machine('vm-1', async () => { throw new Error('the connection dropped') })
    await m.answer('w1', body).catch(() => null)
    expect(answerHeld(makeApi(async () => null), 'w1')).toBe(false)
    expect(answerHeld(m, 'w1')).toBe(true)
    clearStarts()
    expect(answerHeld(m, 'w1')).toBe(false)
  })
})

// Copilot on f4a3beec
describe('a REST Start holds to its own deadline, and the shelf is read in full meanwhile', () => {
  const START = { idempotency_key: 'k', agent_profile: 'dev', working_directory: '/w' }
  const WAIT = 445

  it('an early disconnect of a REST Start holds its machine to the POST send plus its wait, not the fixed RPC deadline', async () => {
    const rest = onMachine(makeApi(vi.fn(async (path: string) => {
      if (isWaitPath(path)) {
        now += 2000 // the lookup takes a while: the deadline counts from the POST's own send
        return { start_timeout_seconds: WAIT }
      }
      throw new Error('socket hang up') // the connection drops at once
    })), 'local')
    const postAt = now + 2000
    await expect(rest.start({ ...START })).rejects.toMatchObject({ error: { code: 'result_unknown' } })
    expect(heldReason('local')).toBe(MACHINE_TEXT.startHeld)
    // past the old 47 s expiry: still held, and no read can offer Start anyway yet
    now = postAt + T + 5000
    backend += T + 5000
    await read('local')
    await poll('local')
    await poll('local')
    expect(heldReason('local')).toBe(MACHINE_TEXT.startHeld)
    expect(awaitingRead('local')).toBe(true)
    // past the POST's send plus its wait and the page's margin: the usual way out
    now = postAt + (WAIT + 15) * 1000
    backend += (WAIT + 15) * 1000
    await read('local')
    await poll('local')
    expect(heldReason('local')).toBe(MACHINE_TEXT.startCheck)
    expect(awaitingRead('local')).toBe(false)
  })

  it('the REST fallback too: a Start the gateway refused goes to REST, and an early disconnect there holds to that POST plus its wait', async () => {
    // the gateway answers reads but has no start method (an older plugin): the Start goes to REST
    const request = vi.fn(async (method: string): Promise<unknown> => {
      if (isWaitMethod(method) || method.endsWith('.start')) throw Object.assign(new Error('unknown method'), { code: -32601 })
      return { ...fresh(backend - 500), served_profile: 'default', served_at: backend }
    })
    const rest = makeApi(vi.fn(async (path: string) => {
      if (isWaitPath(path)) return { start_timeout_seconds: WAIT }
      throw new Error('socket hang up')
    }))
    const m = onMachine(withRestFallback(makeRpcApi(request, 'default', () => now), rest, () => true), 'vm-1')
    await m.shelf(null) // the clock
    const postAt = now
    await expect(m.start({ ...START })).rejects.toMatchObject({ error: { code: 'result_unknown' } })
    now = postAt + T + 5000
    backend += T + 5000
    await read('vm-1')
    await poll('vm-1')
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    now = postAt + (WAIT + 15) * 1000
    backend += (WAIT + 15) * 1000
    await read('vm-1')
    await poll('vm-1')
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
  })

  it('awaitingRead: only a Start whose outcome is not known and that no read has marked', async () => {
    const s = pending()
    const sent = startOn('vm-1', () => s.p).catch(() => null)
    expect(awaitingRead('vm-1')).toBe(false) // in flight: its answer ends it
    s.settle.fail(unknown)
    await sent
    expect(awaitingRead('vm-1')).toBe(true)
    expect(awaitingRead('vm-2')).toBe(false)
    expect(awaitingRead(null)).toBe(true)
  })
})
