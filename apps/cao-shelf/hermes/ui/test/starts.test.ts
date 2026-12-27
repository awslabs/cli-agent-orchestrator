import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ShelfApi } from 'shelf-core-ui/api'
import { RPC_TIMEOUT_MS } from '../src/rpc'
import { clearStarts, onMachine, readOn, startHeld, startOn, subscribeStarts } from '../src/starts'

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

  it('a Start not known holds until a read of that machine shows its CAO after the expiry', async () => {
    await expect(startOn('vm-1', async () => { now += 5000; throw unknown })).rejects.toBe(unknown)
    expect(startHeld('vm-1')).toBe(true)
    // the expiry: the RPC Start's deadline after it was sent (1000 + T)
    now = 1000 + T
    readOn('vm-1', now, fresh(0)) // the snapshot can be up to 1 s older than its age says
    expect(startHeld('vm-1')).toBe(true)
    readOn('vm-1', now + 1000, fresh(1)) // the snapshot is 1-2 s old: before the expiry
    expect(startHeld('vm-1')).toBe(true)
    readOn('local', now + 5000, fresh(0)) // another machine
    readOn('vm-1', now + 5000, { ...fresh(0), stale_snapshot: true }) // CAO not read
    readOn('vm-1', now + 5000, { ...fresh(0), cao: { reachable: false } })
    readOn('vm-1', now + 5000, { stale_snapshot: false, cao: { reachable: true } }) // no age
    // Copilot 5064862690: a read that may not show every session (one session's read failed, CAO's
    // list was cut at its cap, or the backend does not say) does not show the Start is not there
    readOn('vm-1', now + 5000, { ...fresh(0), complete: false })
    readOn('vm-1', now + 5000, { stale_snapshot: false, cao: { reachable: true }, snapshot_age_seconds: 0 })
    readOn('vm-1', now + 5000, { revision: 3, unchanged: true })
    readOn('vm-1', now + 5000, null)
    expect(startHeld('vm-1')).toBe(true)
    readOn('vm-1', now + 1000, fresh(0))
    expect(startHeld('vm-1')).toBe(false)
  })

  it('a not-known answer that came after the deadline (a REST Start) expires when it came', async () => {
    const s = pending()
    const sent = startOn('local', () => s.p).catch(() => null)
    now += T + 20_000
    s.settle.fail(unknown)
    await sent
    readOn('local', 1000 + T + 1000, fresh(0))
    expect(startHeld('local')).toBe(true)
    readOn('local', now + 1000, fresh(0))
    expect(startHeld('local')).toBe(false)
  })

  it('a read while a Start is in flight does not resolve it', async () => {
    const s = pending()
    void startOn('vm-1', () => s.p)
    readOn('vm-1', now + 10 * T, fresh(0))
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
    const m = onMachine(a, 'vm-1')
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
    const m = onMachine(a, 'vm-1')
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
