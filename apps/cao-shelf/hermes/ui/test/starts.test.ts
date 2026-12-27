import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ShelfApi } from 'shelf-core-ui/api'
import { RPC_TIMEOUT_MS } from '../src/rpc'
import { MACHINE_TEXT } from '../src/shared/machines'
import { clearStarts, heldReason, onMachine, readOn, startAnyway, startHeld, startOn, subscribeStarts } from '../src/starts'

// The page's record of its Starts (Copilot 5064659182, 5064659197): one rule, by machine, on the
// page's monotonic clock, kept outside the page components. No read ends a held Start (round 17).
let now = 0
const unknown = { error: { code: 'result_unknown', message: 'not known', retryable: false } }
const known = { error: { code: 'cao_error', message: 'refused', retryable: false } }
// a read that reached CAO, with every field the backend can send, `complete` too
const fresh = (url = 'http://127.0.0.1:9889') =>
  ({ stale_snapshot: false, cao: { reachable: true, base_url: url }, snapshot_age_seconds: 0, complete: true })
const down = { stale_snapshot: true, cao: { reachable: false }, snapshot_age_seconds: 40 }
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

  it('a Start not known holds its machine; no read ends it, before or after its expiry', async () => {
    await expect(startOn('vm-1', async () => { now += 5000; throw unknown })).rejects.toBe(unknown)
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    readOn('vm-1', now, fresh()) // before the expiry (1000 + T): a read shows nothing of the Start
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    startAnyway('vm-1') // its time has not run out: the user cannot end it yet
    expect(startHeld('vm-1')).toBe(true)
    now = 1000 + T + 5000
    for (let i = 0; i < 3; i += 1) {
      readOn('vm-1', now, fresh()) // complete reads after the expiry: Start anyway, never an end
      expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
      now += 3000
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
    readOn('local', 1000 + T + 1000, fresh()) // a read that finished before the answer came
    expect(heldReason('local')).toBe(MACHINE_TEXT.startHeld)
    readOn('local', now, fresh())
    expect(heldReason('local')).toBe(MACHINE_TEXT.startCheck)
  })

  it('a read while a Start is in flight does nothing to it', async () => {
    const s = pending()
    void startOn('vm-1', () => s.p)
    readOn('vm-1', now + 10 * T, fresh())
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    startAnyway('vm-1')
    expect(startHeld('vm-1')).toBe(true)
  })

  it('tells each change to the pages that show it, until they stop listening', async () => {
    const seen = vi.fn()
    const stop = subscribeStarts(seen)
    await startOn('vm-1', async () => ({ session: 'x' }))
    expect(seen).toHaveBeenCalledTimes(2) // sent, then resolved
    readOn('vm-1', now, fresh()) // nothing to mark: no change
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
    const shelf = vi.fn(async () => fresh())
    const start = vi.fn(async () => { throw unknown })
    return { shelf, start, ask: vi.fn() } as unknown as ShelfApi & { shelf: typeof shelf; start: typeof start }
  }

  it('records its Starts; its reads after the expiry offer Start anyway and end nothing', async () => {
    const a = api()
    const m = onMachine(a, 'vm-1')
    await expect(m.start({} as never)).rejects.toBe(unknown)
    expect(startHeld('vm-1')).toBe(true)
    now = 1000 + T - 1
    await m.shelf(null) // finished before the expiry
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    now = 1000 + T
    await m.shelf(null)
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
    expect(m.ask).toBe(a.ask)
  })

  it('a read sent before the expiry that finished after it counts: the time is when it finished', async () => {
    const a = api()
    const m = onMachine(a, 'vm-1')
    await m.start({} as never).catch(() => null)
    let answer!: (v: ReturnType<typeof fresh>) => void
    a.shelf.mockImplementationOnce(() => new Promise(ok => { answer = ok }))
    const read = m.shelf(null)
    now = 1000 + T + 60_000
    answer(fresh())
    await read
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
  })

  it('no connection: the adapter itself, nothing recorded', () => {
    const a = api()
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
  const failed = async () => expect(startOn('vm-1', async () => { throw unknown })).rejects.toBe(unknown)
  const after = () => { now = 1000 + T + 5000 }

  it('5065814993: Settings move the profile to another cao_url: a complete read there ends nothing', async () => {
    readOn('vm-1', now, fresh(A)) // the profile reads A
    await failed() // the Start went to A
    after()
    readOn('vm-1', now, fresh(B)) // Settings moved it to B: a complete read of B
    readOn('vm-1', now, fresh(B))
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
    readOn('vm-1', now, fresh(A)) // and back to A
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
  })

  it('complete reads of its own CAO, of another profile, by another address of one CAO: none ends it', async () => {
    await failed()
    after()
    for (const url of [A, B, 'http://localhost:9889', A]) {
      readOn('vm-1', now, fresh(url))
      expect(startHeld('vm-1')).toBe(true)
    }
    startAnyway('vm-1')
    expect(startHeld('vm-1')).toBe(false)
  })

  it('a read of another machine does nothing to it', async () => {
    await failed()
    after()
    readOn('vm-2', now, fresh(A))
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    expect(startHeld('vm-2')).toBe(false)
    startAnyway('vm-2')
    expect(startHeld('vm-1')).toBe(true)
  })

  it('a read that did not reach CAO, or is not a shelf, does not offer Start anyway', async () => {
    await failed()
    after()
    readOn('vm-1', now, down)
    readOn('vm-1', now, { ...fresh(), cao: { reachable: false } })
    readOn('vm-1', now, { revision: 3, unchanged: true })
    readOn('vm-1', now, null)
    readOn('vm-1', now, 'x')
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld)
    // one that reached CAO does, complete or not, stale age or not
    readOn('vm-1', now, { stale_snapshot: false, cao: { reachable: true }, complete: false })
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startCheck)
  })
})

// pr-review F2: a held Start says why; once its time ran out and a read of its machine reached CAO,
// the user who checked the shelf can end the hold (Start anyway).
describe('starts: why Start is off, and Start anyway', () => {
  it('says it waits, then offers Start anyway; a machine the page cannot tell is held too', async () => {
    expect(heldReason('vm-1')).toBeNull()
    const s = pending()
    const sent = startOn('vm-1', () => s.p).catch(() => null)
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld) // in flight
    s.settle.fail(unknown)
    await sent
    now = 1000 + T + 5000
    expect(heldReason('vm-1')).toBe(MACHINE_TEXT.startHeld) // no read since
    readOn('vm-1', now, fresh())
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
    now = 1000 + T + 5000
    readOn('vm-1', now, fresh())
    await expect(startOn('vm-1', send)).rejects.toThrow(MACHINE_TEXT.startCheck)
    expect(send).not.toHaveBeenCalled()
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
