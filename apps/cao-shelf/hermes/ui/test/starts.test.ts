import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ShelfApi } from 'shelf-core-ui/api'
import { RPC_TIMEOUT_MS } from '../src/rpc'
import { MACHINE_TEXT } from '../src/shared/machines'
import { clearStarts, heldReason, onMachine, readOn, startAnyway, startHeld, startOn, subscribeStarts } from '../src/starts'

// The page's record of its Starts (Copilot 5064659182, 5064659197): one rule, by machine, on the
// page's monotonic clock, kept outside the page components.
let now = 0
const unknown = { error: { code: 'result_unknown', message: 'not known', retryable: false } }
const known = { error: { code: 'cao_error', message: 'refused', retryable: false } }
const fresh = (age = 0) => ({ stale_snapshot: false, cao: { reachable: true }, snapshot_age_seconds: age, complete: true })
const T = RPC_TIMEOUT_MS.start

beforeEach(() => {
  now = 1000
  vi.spyOn(performance, 'now').mockImplementation(() => now)
  clearStarts()
})
afterEach(() => vi.restoreAllMocks())

function pending() {
  let settle!: { ok: (v: unknown) => void; fail: (e: unknown) => void }
  const p = new Promise((ok, fail) => { settle = { ok, fail } })
  return { p, settle }
}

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

  it('a Start not known holds until a read of its route shows its CAO after the expiry', async () => {
    await expect(startOn('vm-1', async () => { now += 5000; throw unknown }, 'default')).rejects.toBe(unknown)
    expect(startHeld('vm-1')).toBe(true)
    // the expiry: the RPC Start's deadline after it was sent (1000 + T)
    now = 1000 + T
    readOn('vm-1', now, fresh(0), 'default') // the snapshot can be up to 1 s older than its age says
    expect(startHeld('vm-1')).toBe(true)
    readOn('vm-1', now + 1000, fresh(1), 'default') // the snapshot is 1-2 s old: before the expiry
    expect(startHeld('vm-1')).toBe(true)
    readOn('local', now + 5000, fresh(0), 'default') // another machine
    readOn('vm-1', now + 5000, { ...fresh(0), stale_snapshot: true }, 'default') // CAO not read
    readOn('vm-1', now + 5000, { ...fresh(0), cao: { reachable: false } }, 'default')
    readOn('vm-1', now + 5000, { stale_snapshot: false, cao: { reachable: true } }, 'default') // no age
    // Copilot 5064862690: a read that may not show every session (one session's read failed, CAO's
    // list was cut at its cap, or the backend does not say) does not show the Start is not there
    readOn('vm-1', now + 5000, { ...fresh(0), complete: false }, 'default')
    readOn('vm-1', now + 5000, { stale_snapshot: false, cao: { reachable: true }, snapshot_age_seconds: 0 }, 'default')
    readOn('vm-1', now + 5000, { revision: 3, unchanged: true }, 'default')
    readOn('vm-1', now + 5000, null, 'default')
    expect(startHeld('vm-1')).toBe(true)
    readOn('vm-1', now + 1000, fresh(0), 'default')
    expect(startHeld('vm-1')).toBe(false)
  })

  it('a not-known answer that came after the deadline (a REST Start) expires when it came', async () => {
    const s = pending()
    const sent = startOn('local', () => s.p, 'default').catch(() => null)
    now += T + 20_000
    s.settle.fail(unknown)
    await sent
    readOn('local', 1000 + T + 1000, fresh(0), 'default')
    expect(startHeld('local')).toBe(true)
    readOn('local', now + 1000, fresh(0), 'default')
    expect(startHeld('local')).toBe(false)
  })

  it('a read while a Start is in flight does not resolve it', async () => {
    const s = pending()
    void startOn('vm-1', () => s.p, 'default')
    readOn('vm-1', now + 10 * T, fresh(0), 'default')
    expect(startHeld('vm-1')).toBe(true)
  })

  it('tells each change to the pages that show it, until they stop listening', async () => {
    const seen = vi.fn()
    const stop = subscribeStarts(seen)
    await startOn('vm-1', async () => ({ session: 'x' }))
    expect(seen).toHaveBeenCalledTimes(2) // sent, then resolved
    readOn('vm-1', now, fresh(0)) // nothing to resolve: no change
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

describe('onMachine: the adapter of one machine', () => {
  const api = () => {
    const shelf = vi.fn(async () => fresh(0))
    const start = vi.fn(async () => { throw unknown })
    return { shelf, start, ask: vi.fn() } as unknown as ShelfApi & { shelf: typeof shelf; start: typeof start }
  }

  it('records its Starts, and its reads resolve them from the time each read was sent', async () => {
    const a = api()
    const m = onMachine(a, 'vm-1', 'default')
    await expect(m.start({} as never)).rejects.toBe(unknown)
    expect(startHeld('vm-1')).toBe(true)
    now = 1000 + T
    await m.shelf(null) // sent at the expiry: its snapshot may be a second older
    expect(startHeld('vm-1')).toBe(true)
    now += 1000
    await m.shelf(null)
    expect(startHeld('vm-1')).toBe(false)
    expect(m.ask).toBe(a.ask)
  })

  it('a read sent before the expiry that answers after it does not resolve it', async () => {
    const a = api()
    const m = onMachine(a, 'vm-1', 'default')
    await m.start({} as never).catch(() => null)
    let answer!: (v: ReturnType<typeof fresh>) => void
    a.shelf.mockImplementationOnce(() => new Promise(ok => { answer = ok }))
    const read = m.shelf(null)
    now = 1000 + T + 60_000
    answer(fresh(0))
    await read
    expect(startHeld('vm-1')).toBe(true)
  })

  it('no connection: the adapter itself, nothing recorded', () => {
    const a = api()
    expect(onMachine(a, null)).toBe(a)
  })
})

// Copilot 5065350369, 5065350396, 5065350435: the page cannot tell which CAO a route's backend
// sends a Start to (its settings can change before a read says; two addresses can be one CAO), so a
// Start holds its whole machine, every profile. Only a complete read of its own route ends it; a
// Start whose profile the page did not know is ended by no read, only by Start anyway after a
// complete read of its machine.
describe('starts: by the route a Start went to, held on its whole machine', () => {
  const at = (url: string, extra: Record<string, unknown> = {}) =>
    ({ ...fresh(0), cao: { reachable: true, base_url: url }, ...extra })
  const A = 'http://127.0.0.1:9889'
  const B = 'http://127.0.0.1:9999'
  const failed = async (profile: string | null) =>
    expect(startOn('vm-1', async () => { throw unknown }, profile)).rejects.toBe(unknown)
  const after = () => { now = 1000 + T + 5000 }

  it('5065350369: settings change between the read and the Start: the hold stays on the route', async () => {
    readOn('vm-1', now, at(A), 'default') // default reads A
    readOn('vm-1', now, at(B), 'ops')
    // Settings move default to B; the Start goes to B before a read says so
    await failed('default')
    after()
    // a complete read of ops (B, where the Start went) does not end it: ops is another route; it
    // lets the user end it (Start anyway), no more
    readOn('vm-1', now, at(B), 'ops')
    expect(startHeld('vm-1')).toBe(true)
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startIncomplete)
    // nor does a read of default sent before the expiry, whatever CAO it names
    readOn('vm-1', 1000 + T - 1, at(B), 'default')
    expect(startHeld('vm-1')).toBe(true)
    // a complete read of default after the expiry (of B now) does
    readOn('vm-1', now, at(B), 'default')
    expect(startHeld('vm-1')).toBe(false)
  })

  it('5065350396: two profiles reach one CAO by two addresses: the other profile stays held', async () => {
    readOn('vm-1', now, at('http://localhost:9889'), 'default')
    readOn('vm-1', now, at('http://127.0.0.1:9889'), 'ops')
    await failed('default')
    expect(startHeld('vm-1')).toBe(true)
    after()
    readOn('vm-1', now, at('http://127.0.0.1:9889'), 'ops')
    expect(startHeld('vm-1')).toBe(true)
    readOn('vm-1', now, at('http://localhost:9889'), 'default')
    expect(startHeld('vm-1')).toBe(false)
  })

  it('two profiles with distinct ports: the Start of one holds the other, and only its own route ends it', async () => {
    readOn('vm-1', now, at(A), 'default')
    readOn('vm-1', now, at(B), 'ops')
    await failed('default')
    expect(startHeld('vm-1')).toBe(true) // ops too: the whole machine
    after()
    readOn('vm-1', now, at(B), 'ops') // complete, of another route: Start anyway, not an end
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startIncomplete)
    readOn('vm-1', now, at(A), 'default')
    expect(startHeld('vm-1')).toBe(false)
  })

  it('a Start on a known profile, then reads only through a route with no profile: Start anyway, never an end', async () => {
    await failed('default')
    after()
    readOn('vm-1', now, at(A), null) // no profile: of no Start's route
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startIncomplete)
    readOn('vm-1', now, at(A), null) // nor does a second one end it
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startIncomplete)
    startAnyway('vm-1')
    expect(startHeld('vm-1')).toBe(false)
  })

  it('a read of another machine does not end it', async () => {
    await failed('default')
    after()
    readOn('vm-2', now, at(A), 'default')
    expect(startHeld('vm-1')).toBe(true)
    expect(startHeld('vm-2')).toBe(false)
  })

  it('5065350435: a Start whose profile was not known, then a focus change: Start anyway after a complete read', async () => {
    await failed(null)
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    readOn('vm-1', now, at(A), 'default') // before the expiry: nothing
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    startAnyway('vm-1')
    expect(startHeld('vm-1')).toBe(true)
    after()
    readOn('vm-1', now, at(A), null) // a read of its own route does not end it on its own
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startIncomplete)
    // focus moved to default: its complete read ends nothing either
    readOn('vm-1', now, at(A), 'default')
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startIncomplete)
    readOn('vm-1', now, at(A), 'default') // no change once marked
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startIncomplete)
    startAnyway('vm-1')
    expect(startHeld('vm-1')).toBe(false)
  })

  it('onMachine passes its profile on', async () => {
    const a = { shelf: vi.fn(async () => at(A)), start: vi.fn(async () => { throw unknown }) } as unknown as ShelfApi
    const m = onMachine(a, 'vm-1', 'default')
    await expect(m.start({} as never)).rejects.toBe(unknown)
    after()
    readOn('vm-1', now, at(A), 'ops')
    expect(startHeld('vm-1')).toBe(true)
    await m.shelf(null)
    expect(startHeld('vm-1')).toBe(false)
  })
})

// pr-review F2: a held Start says why, and once its time ran out and no read can end it, the user
// can end the hold after checking the shelf (Start anyway).
describe('starts: why Start is off, and Start anyway', () => {
  it('says it waits for the time to run out, then that the read was not complete', async () => {
    expect(heldReason('vm-1')).toBeNull()
    const s = pending()
    const sent = startOn('vm-1', () => s.p, 'default').catch(() => null)
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld) // in flight
    startAnyway('vm-1') // a Start in flight is not released
    expect(startHeld('vm-1')).toBe(true)
    s.settle.fail(unknown)
    await sent
    readOn('vm-1', now, { ...fresh(0), complete: false }, 'default') // before the time ran out
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    startAnyway('vm-1') // its time has not run out: not released
    expect(startHeld('vm-1')).toBe(true)
    now = 1000 + T + 5000
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld) // no read since
    readOn('vm-1', now, { ...fresh(0), complete: false }, 'default')
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startIncomplete)
    expect(heldReason(null)).toBe(MACHINE_TEXT.startIncomplete)
    startAnyway('vm-1')
    expect(startHeld('vm-1')).toBe(false)
  })

  it('Start anyway shows only once every hold of the machine is past its time, and ends those', async () => {
    await startOn('vm-1', async () => { throw unknown }, 'default').catch(() => null)
    now += 20_000
    await startOn('vm-1', async () => { throw unknown }, 'ops').catch(() => null)
    now = 1000 + T + 5000 // after default's time, before ops's
    readOn('vm-1', now, { ...fresh(0), complete: false }, 'default')
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld) // ops's time has not run out
    startAnyway('vm-1') // ends default's; ops's still holds
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    now += 20_000
    readOn('vm-1', now, fresh(0), 'ops')
    expect(startHeld('vm-1')).toBe(false)
  })
})

// Copilot 5065564028: after a held Start's time ran out, any read of its machine makes Start anyway
// available, complete or not; only a complete read of its own route ends a hold by itself.
describe('starts: repeated reads that are not complete', () => {
  const partial = { ...fresh(0), complete: false }
  const failed = async (profile: string | null) =>
    expect(startOn('vm-1', async () => { throw unknown }, profile)).rejects.toBe(unknown)
  const after = () => { now = 1000 + T + 5000 }

  it('a Start whose profile was not known: Start anyway after reads that are never complete', async () => {
    await failed(null)
    readOn('vm-1', now, partial, 'default') // before its time ran out: nothing
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    after()
    for (const profile of ['default', null, 'default']) {
      readOn('vm-1', now, partial, profile)
      expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startIncomplete)
      now += 3000
    }
    startAnyway('vm-1')
    expect(startHeld('vm-1')).toBe(false)
  })

  it('the route changed profile: Start anyway after reads of the new one that are never complete', async () => {
    await failed('default')
    after()
    for (let i = 0; i < 3; i += 1) {
      readOn('vm-1', now, partial, 'ops') // the machine's route is ops now
      expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startIncomplete)
      now += 3000
    }
    readOn('vm-2', now, partial, 'default') // another machine's read ends nothing here
    expect(startHeld('vm-1')).toBe(true)
    startAnyway('vm-1')
    expect(startHeld('vm-1')).toBe(false)
  })

  it('a read that shows no CAO counts too, and only a complete read of its route ends it alone', async () => {
    await failed('default')
    after()
    readOn('vm-1', now, { ...fresh(0), cao: { reachable: false } }, 'ops')
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startIncomplete)
    readOn('vm-1', now, partial, 'default')
    expect(startHeld('vm-1')).toBe(true) // not ended: the user ends it, or a complete read
    readOn('vm-1', now, fresh(0), 'default')
    expect(startHeld('vm-1')).toBe(false)
  })
})
