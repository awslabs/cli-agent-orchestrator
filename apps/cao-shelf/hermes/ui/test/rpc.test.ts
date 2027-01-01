import { describe, it, expect, vi } from 'vitest'
import { MACHINE_TEXT, notSent } from '../src/shared/machines'
import type { ShelfApi } from 'shelf-core-ui/api'
import {
  CAO_ASK_CHECK_S, CLOCK_MARGIN_MS, CAO_CONNECT_S, CAO_READ_S, CAO_START_READ_S, MAX_STOP_TARGETS, METHOD_NOT_FOUND, REFUSED_BEFORE_RUN, RETRY_RPC_MS,
  RPC_PREFIX, RPC_TIMEOUT_MS, type RpcRequest, STOP_LOCK_WAIT_S, isMissingMethod, notRunText, resultUnknown, makeRpcApi, restOnly,
  START_POLL_MS, rpcTimeoutMs, startRpcTimeoutMs, toRpcShelfError, withRestFallback,
} from '../src/rpc'
import { makeApi, servedAt, START_WAIT_UNKNOWN_MESSAGE } from '../src/api'
import { START_WAIT, START_WAIT_S, isWaitMethod, isWaitPath, withoutWait } from './startWait'

/** The adapter of a route for the profile its gateway serves (`default`): each answer names that
 *  profile, as the backend's answers do (`plugin_rpc.py`). The answer object itself is marked, so a
 *  test can still check that an envelope is passed through as it came. A Start's wait lookup is
 *  answered here (`START_WAIT`), so `request` sees the Start itself (the lookup has its own tests). */
function rpcOf(request: RpcRequest): ShelfApi {
  // the page's clock stands still at 0, and the backend's answers say 0 too: a write's expires_at
  // is its deadline less CLOCK_MARGIN_MS. The adapter has read the backend's clock once (a write
  // before any answer is refused), from an answer `request` does not see.
  let primed = false
  const api = makeRpcApi(async (...a: Parameters<RpcRequest>) => {
    if (!primed) return { served_profile: 'default', served_at: 0 }
    if (isWaitMethod(a[0])) return { ...START_WAIT, served_profile: 'default', served_at: 0 }
    const result = await request(...a)
    if (result && typeof result === 'object') Object.assign(result, { served_profile: 'default', served_at: 0 })
    return result
  }, 'default', () => 0)
  const ready = api.shelf(null).then(() => { primed = true })
  const out = {} as Record<string, (...args: unknown[]) => Promise<unknown>>
  for (const key of Object.keys(api) as Array<keyof ShelfApi>) {
    const fn = api[key] as (...args: unknown[]) => Promise<unknown>
    out[key] = (...args: unknown[]) => ready.then(() => fn(...args))
  }
  return out as unknown as ShelfApi
}

function recorder(result: unknown = { ok: true }) {
  const request = vi.fn(async (_method: string, _params: Record<string, unknown>, _fg: boolean, _ms?: number) => result)
  return { request, api: rpcOf(request) }
}

describe('makeRpcApi', () => {
  it('sends each call to the plugin method, with the body nested, the route\'s profile and no session_id', async () => {
    const { request, api } = recorder()
    await api.shelf(null)
    await api.shelf(4)
    await api.history('pay')
    await api.historyRows('pay', 'abcd1234')
    await api.allHistory()
    await api.prompt('abcd1234')
    await api.ask('pay', { message: 'hi', conductor_id: 'abcd1234' })
    await api.answer('abcd1234', { answer: 'y', expect_status: 'waiting_user_answer', prompt_token: 't' })
    await api.profiles()
    await api.start({ idempotency_key: 'k'.repeat(16), agent_profile: 'dev', working_directory: '/w' })
    await api.stopPlan({ scope: 'named', sessions: ['pay'] })
    await api.stopExecute({ plan_id: 'p', sessions: [] } as never)
    const T = RPC_TIMEOUT_MS
    const M = CLOCK_MARGIN_MS
    const plan1 = (CAO_CONNECT_S + CAO_READ_S) * 1000 + 15000
    expect(request.mock.calls).toEqual([
      [`${RPC_PREFIX}shelf`, { expect_profile: 'default' }, false, undefined],
      [`${RPC_PREFIX}shelf`, { expect_profile: 'default', since: 4 }, false, undefined],
      [`${RPC_PREFIX}history`, { expect_profile: 'default', name: 'pay' }, true, undefined],
      [`${RPC_PREFIX}history.rows`, { expect_profile: 'default', name: 'pay', terminal_id: 'abcd1234' }, true, undefined],
      [`${RPC_PREFIX}history.all`, { expect_profile: 'default' }, true, undefined],
      [`${RPC_PREFIX}prompt`, { expect_profile: 'default', terminal_id: 'abcd1234' }, true, undefined],
      // each write: the time the page stops waiting, in the backend's clock (here the page's)
      [`${RPC_PREFIX}ask`, { expect_profile: 'default', name: 'pay', body: { message: 'hi', conductor_id: 'abcd1234' }, expires_at: T.ask - M }, true, T.ask],
      [`${RPC_PREFIX}answer`, { expect_profile: 'default', terminal_id: 'abcd1234', body: { answer: 'y', expect_status: 'waiting_user_answer', prompt_token: 't' }, expires_at: T.answer - M }, true, T.answer],
      [`${RPC_PREFIX}profiles`, { expect_profile: 'default' }, true, undefined],
      [`${RPC_PREFIX}start`, { expect_profile: 'default', body: { idempotency_key: 'k'.repeat(16), agent_profile: 'dev', working_directory: '/w' }, background: true, expires_at: T.start - M }, true, T.start],
      [`${RPC_PREFIX}stop.plan`, { expect_profile: 'default', body: { scope: 'named', sessions: ['pay'] }, expires_at: plan1 - M }, true, plan1],
      [`${RPC_PREFIX}stop.execute`, { expect_profile: 'default', body: { plan_id: 'p', sessions: [] }, expires_at: T['stop.execute'] - M }, true, T['stop.execute']],
    ])
    for (const [, params] of request.mock.calls) {
      expect(params).not.toHaveProperty('profile')
      expect(params).not.toHaveProperty('session_id')
    }
  })

  it('returns the result, and throws an error envelope the backend returned', async () => {
    expect(await recorder({ profiles: [] }).api.profiles()).toEqual({ profiles: [] })
    const env = { status: 409, error: { code: 'not_waiting', message: 'idle', retryable: false } }
    // a write's refusal is the envelope as it came
    await expect(recorder(env).api.answer('abcd1234', {} as never)).rejects.toEqual({ ...env, served_profile: 'default', served_at: 0 })
  })

  it('turns "method not found" into the page\'s own text, and passes other failures through', async () => {
    const missing = rpcOf(async () => { throw Object.assign(new Error('unknown method: x'), { code: -32601 }) })
    await expect(missing.profiles()).rejects.toMatchObject({ message: MACHINE_TEXT.noBackend, code: METHOD_NOT_FOUND })
    const down = new Error('connect ECONNREFUSED')
    await expect(rpcOf(async () => { throw down }).profiles()).rejects.toBe(down)
  })

  it('refuses the calls no machine serves over RPC, without a request', async () => {
    const { request, api } = recorder()
    for (const call of [
      () => api.getConfig(),
      () => api.putConfig({}),
      () => api.relays(),
      () => api.relayCreate({} as never),
      () => api.relayEnd('r', {} as never),
      () => api.relayTakeover('r', {} as never),
    ]) {
      await expect(call()).rejects.toThrow(MACHINE_TEXT.notOnMachine)
    }
    expect(request).not.toHaveBeenCalled()
  })
})

describe('isMissingMethod', () => {
  it('reads the JSON-RPC code first', () => {
    expect(isMissingMethod({ code: -32601 })).toBe(true)
    expect(isMissingMethod({ code: 4001, message: 'unknown method' })).toBe(false)
  })

  it('matches the message when the code was lost', () => {
    expect(isMissingMethod(new Error('unknown method: plugin.cao-shelf.shelf — not available'))).toBe(true)
    expect(isMissingMethod('Method not found')).toBe(true)
    expect(isMissingMethod(new Error('timed out'))).toBe(false)
    expect(isMissingMethod(null)).toBe(false)
    expect(isMissingMethod({ message: 42 })).toBe(false)
  })
})

describe('toRpcShelfError', () => {
  it('is backend_missing for a gateway without the plugin', () => {
    expect(toRpcShelfError({ code: -32601, message: 'unknown method' })).toEqual({
      status: null, code: 'backend_missing', message: MACHINE_TEXT.noBackend, retryable: false,
    })
  })

  it('keeps an error envelope as the backend sent it', () => {
    const e = toRpcShelfError({ status: 502, error: { code: 'cao_unreachable', message: 'down', retryable: true } })
    expect(e).toMatchObject({ status: 502, code: 'cao_unreachable', message: 'down', retryable: true })
  })

  it('is backend_unreachable for any other failure', () => {
    expect(toRpcShelfError(new Error('connect ECONNREFUSED'))).toMatchObject({
      code: 'backend_unreachable', message: 'connect ECONNREFUSED', retryable: true,
    })
  })
})

describe('RPC_TIMEOUT_MS', () => {
  // the backend's worst case, from shelf-core: each CAO call connects in at most 2 s and reads for at
  // most 10 s (cao.py), the create call reads for 30 s (actions.py START_READ_TIMEOUT), and a stop
  // has at most 25 sessions (MAX_STOP_TARGETS); test_hermes_rpc.py pins these numbers to shelf-core
  const call = (CAO_CONNECT_S + CAO_READ_S) * 1000
  it('is above the backend\'s own time for each write, and over Hermes\'s 30 s default', () => {
    expect(RPC_TIMEOUT_MS.start).toBeGreaterThan((CAO_CONNECT_S + CAO_START_READ_S) * 1000)
    expect(RPC_TIMEOUT_MS.answer).toBeGreaterThan(3 * call) // terminal, output, input
    // the checks end within CAO_ASK_CHECK_S or nothing is sent; then the inbox post and the delivery read
    expect(RPC_TIMEOUT_MS.ask).toBeGreaterThan(CAO_ASK_CHECK_S * 1000 + 2 * call)
    expect(RPC_TIMEOUT_MS['stop.plan']).toBeGreaterThan(MAX_STOP_TARGETS * call)
    expect(RPC_TIMEOUT_MS['stop.execute']).toBeGreaterThan(MAX_STOP_TARGETS * 2 * call)
    for (const ms of Object.values(RPC_TIMEOUT_MS)) expect(ms).toBeGreaterThan(30000)
  })

  it('sets no deadline for a read: Hermes keeps its own', () => {
    for (const read of ['shelf', 'profiles', 'history', 'history.rows', 'history.all', 'prompt']) {
      expect(RPC_TIMEOUT_MS[read]).toBeUndefined()
    }
  })
})

describe('restOnly', () => {
  it('calls REST only while it reaches the route, else refuses with no call', async () => {
    const restCall = vi.fn(async () => ({ from: 'rest' }))
    const rest = { shelf: restCall, ask: restCall } as unknown as ShelfApi
    let reaches = true
    const api = restOnly(rest, () => reaches)
    expect(await api.shelf(null)).toEqual({ from: 'rest' })
    expect(await api.ask('pay', { message: 'hi', conductor_id: 'abcd1234' })).toEqual({ from: 'rest' })
    reaches = false
    await expect(api.shelf(null)).rejects.toThrow(MACHINE_TEXT.otherProfile)
    expect(restCall).toHaveBeenCalledTimes(2)
  })
})

describe('withRestFallback', () => {
  const missing = Object.assign(new Error('unknown method'), { code: -32601 })
  function apis(rpcFails: unknown = missing) {
    const rpcCall = vi.fn(async () => { throw rpcFails })
    const restCall = vi.fn(async () => ({ from: 'rest' }))
    const rpc = rpcOf(rpcCall)
    const rest = { shelf: restCall, ask: restCall, getConfig: restCall } as unknown as ShelfApi
    return { rpcCall, restCall, rpc, rest }
  }

  it('uses REST when the gateway has no plugin RPC and REST reaches this machine; then stays on REST', async () => {
    const { rpcCall, restCall, rpc, rest } = apis()
    const api = withRestFallback(rpc, rest, () => true)
    expect(await api.shelf(null)).toEqual({ from: 'rest' })
    expect(await api.ask('pay', { message: 'hi', conductor_id: 'abcd1234' })).toEqual({ from: 'rest' })
    expect(rpcCall).toHaveBeenCalledTimes(1)
    expect(restCall).toHaveBeenNthCalledWith(2, 'pay', { message: 'hi', conductor_id: 'abcd1234' })
  })

  it('says the plugin is missing when REST goes to another machine, and never calls REST', async () => {
    let focused = false
    const { rpcCall, restCall, rpc, rest } = apis()
    const api = withRestFallback(rpc, rest, () => focused)
    await expect(api.shelf(null)).rejects.toMatchObject({ code: METHOD_NOT_FOUND, message: MACHINE_TEXT.noBackend })
    expect(restCall).not.toHaveBeenCalled()
    // the focus comes to this machine: REST now reaches it; no RPC call is made again
    focused = true
    expect(await api.shelf(null)).toEqual({ from: 'rest' })
    focused = false
    await expect(api.shelf(null)).rejects.toMatchObject({ code: METHOD_NOT_FOUND })
    expect(rpcCall).toHaveBeenCalledTimes(1)
  })

  it('passes any other failure through, and keeps using RPC', async () => {
    const down = new Error('connect ECONNREFUSED')
    const { rpcCall, restCall, rpc, rest } = apis(down)
    const api = withRestFallback(rpc, rest, () => true)
    await expect(api.shelf(null)).rejects.toBe(down)
    await expect(api.shelf(null)).rejects.toBe(down)
    expect(rpcCall).toHaveBeenCalledTimes(2)
    expect(restCall).not.toHaveBeenCalled()
  })

  // the backend refuses in a process that does not own this profile's shelf (plugin_rpc.py)
  const elsewhere = { status: 409, error: { code: 'runtime_elsewhere', message: 'runs in the plugin host', retryable: false } }
  const answers = (result: unknown) => {
    const rpcCall = vi.fn(async () => result)
    const restCall = vi.fn(async () => ({ from: 'rest' }))
    const rest = { shelf: restCall, ask: restCall } as unknown as ShelfApi
    return { rpcCall, restCall, rpc: rpcOf(rpcCall), rest }
  }

  it('the gateway does not own the profile and REST reaches this machine: REST, one way, as on -32601', async () => {
    const { rpcCall, restCall, rpc, rest } = answers(elsewhere)
    const api = withRestFallback(rpc, rest, () => true)
    expect(await api.shelf(null)).toEqual({ from: 'rest' })
    expect(await api.ask('pay', { message: 'hi', conductor_id: 'abcd1234' })).toEqual({ from: 'rest' })
    expect(rpcCall).toHaveBeenCalledTimes(1)
    expect(restCall).toHaveBeenCalledTimes(2)
  })

  it('the gateway does not own the profile and REST goes elsewhere: the refusal and its text, never REST', async () => {
    let focused = false
    const { rpcCall, restCall, rpc, rest } = answers(elsewhere)
    const api = withRestFallback(rpc, rest, () => focused)
    for (let i = 0; i < 2; i++) {
      const e = await api.shelf(null).then(() => null, (x: unknown) => x)
      expect(toRpcShelfError(e)).toMatchObject({ code: 'runtime_elsewhere', message: 'runs in the plugin host' })
    }
    await expect(api.ask('pay', { message: 'hi', conductor_id: 'abcd1234' })).rejects.toMatchObject(elsewhere)
    expect(restCall).not.toHaveBeenCalled()
    expect(rpcCall).toHaveBeenCalledTimes(1) // the RPC door is not asked again
    focused = true
    expect(await api.shelf(null)).toEqual({ from: 'rest' })
    expect(rpcCall).toHaveBeenCalledTimes(1)
  })

  it('another refusal in the envelope is passed through, and RPC stays the door', async () => {
    const other = { status: 409, error: { code: 'not_waiting', message: 'no', retryable: false } }
    const { rpcCall, restCall, rpc, rest } = answers(other)
    const api = withRestFallback(rpc, rest, () => true)
    await expect(api.shelf(null)).rejects.toBe(other)
    await expect(api.shelf(null)).rejects.toBe(other)
    expect(rpcCall).toHaveBeenCalledTimes(2)
    expect(restCall).not.toHaveBeenCalled()
  })

  // round 18b: the REST shelf route names the backend's clock (`served_at`), for the Start anyway
  // mark only. It must not end a gateway's refusal (round 11: a write needs the clock a read of
  // the gateway gives), give the RPC door a clock, or put an `expires_at` on a REST write.
  describe('a REST shelf answer with the backend\'s clock changes no door', () => {
    const START = { idempotency_key: 'k', agent_profile: 'dev', working_directory: '/w' }
    function doors(gateway: (method: string) => unknown) {
      const request = vi.fn(async (method: string, _params: Record<string, unknown>) => {
        const out = isWaitMethod(method) ? { ...START_WAIT, served_profile: 'default', served_at: 50_000 } : gateway(method)
        if (out instanceof Error) throw out
        return out
      })
      const restCalls: Array<{ path: string; body: unknown }> = []
      const rest = makeApi(async (path, opts) => {
        restCalls.push({ path, body: opts?.body })
        if (isWaitPath(path)) return START_WAIT
        return path === '/shelf' ? { revision: 1, last_good_at: '2031-01-01T00:00:00Z', served_at: 7_000_000 } : { session: 'cao-x', conductor_id: 'c1' }
      })
      let clock = 1000
      const api = withRestFallback(makeRpcApi(request, 'default', () => 0), rest, () => true, () => clock)
      return { request, restCalls, api, later: (ms: number) => { clock += ms } }
    }

    for (const [name, gateway] of [
      ['no plugin RPC (-32601)', () => missing],
      ['runtime_elsewhere', () => ({ ...elsewhere, served_profile: 'default', served_at: 0 })],
    ] as const) {
      it(`${name}: the write stays on REST, with its body as given`, async () => {
        const d = doors(gateway)
        const shelf = await d.api.shelf(null)
        expect(servedAt(shelf)).toBe(7_000_000) // readable for the Start anyway mark
        expect(shelf).not.toHaveProperty('served_at')
        expect(await d.api.start(START)).toEqual({ session: 'cao-x', conductor_id: 'c1' })
        expect(d.request).toHaveBeenCalledTimes(1) // the shelf only: the write was not sent to the gateway
        // the Start's wait is asked of the door the Start goes to, right before it
        expect(d.restCalls.map(c => c.path)).toEqual(['/shelf', '/profiles/dev/start-timeout?idempotency_key=k', `/sessions?start_timeout_seconds=${START_WAIT_S}`])
        expect(d.restCalls[2].body).toBe(START)
        expect(d.restCalls[2].body).not.toHaveProperty('expires_at')
        // the refusal is asked again only by a read of the gateway, as before
        d.later(RETRY_RPC_MS)
        await d.api.shelf(null)
        expect(d.request).toHaveBeenCalledTimes(2)
        await d.api.start(START)
        expect(d.request).toHaveBeenCalledTimes(2)
        expect(d.restCalls.filter(c => c.path.split('?')[0] === '/sessions').every(c => c.body === START)).toBe(true)
      })
    }

    it('a gateway that answers: its own clock times its writes, not the REST answer\'s', async () => {
      let served = false
      const d = doors(method => (served || !method.endsWith('.shelf') ? { revision: 1, served_profile: 'default', served_at: 50_000 } : missing))
      await d.api.shelf(null) // REST, with a clock of 7_000_000
      served = true
      d.later(RETRY_RPC_MS)
      await d.api.shelf(null) // the gateway answers: RPC again, its clock 50_000 at the page's 0
      await d.api.start(START)
      const write = d.request.mock.calls.at(-1)!
      expect(write[0]).toBe(`${RPC_PREFIX}start`)
      expect(write[1].expires_at).toBe(50_000 + RPC_TIMEOUT_MS.start - CLOCK_MARGIN_MS)
    })
  })

  describe('a refusal is asked again later', () => {
    // a gateway that refuses until it is "restarted", then serves; a clock the test moves
    function restartable(refusal: unknown) {
      let served = false
      let clock = 1000
      const rpcCall = vi.fn(async () => (served ? { from: 'rpc' } : refusal))
      const restCall = vi.fn(async () => ({ from: 'rest' }))
      const rest = { shelf: restCall, ask: restCall } as unknown as ShelfApi
      const rpc = rpcOf(async (...a: Parameters<typeof rpcCall>) => {
        const out = await rpcCall(...a)
        if (out instanceof Error) throw out
        return out
      })
      return {
        rpcCall, restCall, rpc, rest,
        restart: () => { served = true },
        later: (ms: number) => { clock += ms },
        now: () => clock,
      }
    }

    for (const [name, refusal] of [['-32601', missing], ['runtime_elsewhere', elsewhere]] as const) {
      it(`${name} on a machine REST does not reach: the gateway is asked again after RETRY_RPC_MS, and serves after a restart`, async () => {
        const g = restartable(refusal)
        const api = withRestFallback(g.rpc, g.rest, () => false, g.now)
        await expect(api.shelf(null)).rejects.toBeTruthy()
        g.restart()
        g.later(RETRY_RPC_MS - 1)
        await expect(api.shelf(null)).rejects.toBeTruthy() // still within the hold: no call
        expect(g.rpcCall).toHaveBeenCalledTimes(1)
        g.later(1)
        expect(await api.shelf(null)).toEqual({ from: 'rpc' })
        expect(g.rpcCall).toHaveBeenCalledTimes(2)
        expect(await api.shelf(null)).toEqual({ from: 'rpc' }) // RPC is the door again
        expect(g.restCall).not.toHaveBeenCalled()
      })

      it(`${name} on the route REST goes to: REST meanwhile, then back to the gateway once it serves`, async () => {
        const g = restartable(refusal)
        const api = withRestFallback(g.rpc, g.rest, () => true, g.now)
        expect(await api.shelf(null)).toEqual({ from: 'rest' })
        g.later(RETRY_RPC_MS)
        expect(await api.shelf(null)).toEqual({ from: 'rest' }) // asked again, still refuses: REST
        expect(g.rpcCall).toHaveBeenCalledTimes(2)
        g.restart()
        g.later(RETRY_RPC_MS)
        expect(await api.shelf(null)).toEqual({ from: 'rpc' })
        expect(g.restCall).toHaveBeenCalledTimes(2)
      })
    }

    it('never calls the two doors at once: no RPC retry while a REST call runs, no REST while an RPC call runs', async () => {
      let clock = 0
      let restOpen = 0
      let rpcOpen = 0
      let overlap = false
      const releaseRest: Array<() => void> = []
      const releaseRpc: Array<() => void> = []
      const restCall = vi.fn(() => {
        restOpen += 1
        if (rpcOpen > 0) overlap = true
        return new Promise(resolve => releaseRest.push(() => { restOpen -= 1; resolve({ from: 'rest' }) }))
      })
      const rpcCall = vi.fn(() => {
        rpcOpen += 1
        if (restOpen > 0) overlap = true
        return new Promise((_resolve, reject) => releaseRpc.push(() => { rpcOpen -= 1; reject(missing) }))
      })
      const rest = { shelf: restCall, ask: restCall } as unknown as ShelfApi
      const api = withRestFallback(rpcOf(rpcCall), rest, () => true, () => clock)
      // two RPC calls in flight; the first is refused while the second still runs: no REST yet
      const a = api.shelf(null)
      const b = api.ask('pay', { message: 'hi', conductor_id: 'abcd1234' })
      await vi.waitFor(() => expect(releaseRpc).toHaveLength(2))
      releaseRpc[0]()
      await expect(a).rejects.toMatchObject({ code: METHOD_NOT_FOUND })
      expect(restCall).not.toHaveBeenCalled()
      releaseRpc[1]()
      const bAnswer = b.then(x => x, x => x)
      await vi.waitFor(() => expect(restCall).toHaveBeenCalledTimes(1)) // the last one falls back
      releaseRest[0]()
      expect(await bAnswer).toEqual({ from: 'rest' })
      // a REST call runs when the hold ends: the next call stays on REST, the gateway is not asked
      const c = api.shelf(null)
      await vi.waitFor(() => expect(restCall).toHaveBeenCalledTimes(2))
      clock += RETRY_RPC_MS
      const d = api.shelf(null)
      await vi.waitFor(() => expect(restCall).toHaveBeenCalledTimes(3))
      expect(rpcCall).toHaveBeenCalledTimes(2)
      releaseRest[1]()
      releaseRest[2]()
      await Promise.all([c, d])
      expect(overlap).toBe(false)
    })
  })
})

describe('an ask whose answer did not come', () => {
  it('is "result unknown", with the page\'s text: the message may have been sent', async () => {
    const api = rpcOf(async () => { throw new Error('Request timed out') })
    const e = await api.ask('pay', { message: 'hi', conductor_id: 'abcd1234' }).then(() => null, (x: unknown) => x)
    expect(resultUnknown(e)).toBe(true)
    expect((e as Error).message).toBe(MACHINE_TEXT.askUnknown)
  })

  it('a refusal the backend sent, or no plugin on the gateway, is known: not "unknown"', async () => {
    const env = { status: 409, error: { code: 'conflict_changed', message: 'changed', retryable: false } }
    await expect(rpcOf(async () => env).ask('pay', {} as never)).rejects.toMatchObject(env)
    const missing = rpcOf(async () => { throw Object.assign(new Error('unknown method'), { code: -32601 }) })
    const e = await missing.ask('pay', {} as never).then(() => null, (x: unknown) => x)
    expect(resultUnknown(e)).toBe(false)
  })

  it('another call keeps its own failure', async () => {
    const down = new Error('Request timed out')
    await expect(rpcOf(async () => { throw down }).shelf(null)).rejects.toBe(down)
    expect(resultUnknown(down)).toBe(false)
    expect(resultUnknown(null)).toBe(false)
  })
})

describe('round 3: every write whose answer did not come is "result unknown" (5058557026)', () => {
  const timedOut = () => rpcOf(async () => { throw new Error('Request timed out') })
  const failure = (p: Promise<unknown>) => p.then(() => null, (x: unknown) => x)

  it('answer, start and stop.execute too, each with its own text', async () => {
    const api = timedOut()
    const cases: Array<[Promise<unknown>, string]> = [
      [api.answer('abcd1234', {} as never), MACHINE_TEXT.answerUnknown],
      [api.start({} as never), MACHINE_TEXT.startUnknown],
      [api.stopExecute({} as never), MACHINE_TEXT.stopUnknown],
    ]
    for (const [call, text] of cases) {
      const e = await failure(call)
      expect(resultUnknown(e)).toBe(true)
      expect((e as Error).message).toBe(text)
    }
  })

  it('a read and a stop plan keep their own failure: nothing was changed', async () => {
    const api = timedOut()
    for (const call of [api.prompt('abcd1234'), api.profiles(), api.stopPlan({} as never)]) {
      expect(resultUnknown(await failure(call))).toBe(false)
    }
  })

  it('the backend\'s own result_unknown (CAO got the write, its answer did not come) is "result unknown" too', async () => {
    const env = { status: 502, error: { code: 'result_unknown', message: 'CAO did not answer', retryable: false } }
    const e = await failure(rpcOf(async () => env).ask('pay', {} as never))
    expect(e).toMatchObject(env)
    expect(resultUnknown(e)).toBe(true)
    // the same envelope from the REST door
    expect(resultUnknown(env)).toBe(true)
  })
})

describe('round 4: only a write that may have run is "result unknown" (5060796688, F2)', () => {
  const refusal = (reason: string, code = 4001) => Object.assign(new Error(reason), { code, data: { reason } })
  const transport = (kind: string, message: string) => Object.assign(new Error(message), { kind })
  const failure = (p: Promise<unknown>) => p.then(() => null, (x: unknown) => x)

  it('a refusal Hermes answers before the handler runs is passed through with its reason', async () => {
    expect([...REFUSED_BEFORE_RUN].sort()).toEqual(['invalid_params', 'permission_denied', 'profile_mismatch', 'runtime_draining', 'runtime_retired'])
    for (const reason of REFUSED_BEFORE_RUN) {
      const api = rpcOf(async () => { throw refusal(reason) })
      for (const call of [api.ask('pay', {} as never), api.answer('abcd1234', {} as never), api.start({} as never), api.stopExecute({} as never)]) {
        const e = await failure(call)
        expect(resultUnknown(e)).toBe(false)
        expect((e as Error).message).toBe(`This machine refused the call before it ran (${reason}), so nothing was sent.`)
      }
    }
  })

  it('a call that never left (no connection, or it never opened) is passed through, by kind or by its text', async () => {
    const cases = [
      transport('not_connected', 'gateway not connected'),
      transport('unreachable', 'whatever the text'),
      new Error('Could not connect to Hermes gateway'),
      new Error('Error: socket is not open'),
      // the kind proves it, whatever the text
      transport('unreachable', 'Timed out connecting to Hermes backend after 30000ms'),
    ]
    for (const err of cases) {
      const e = await failure(rpcOf(async () => { throw err }).ask('pay', {} as never))
      expect(resultUnknown(e)).toBe(false)
      expect((e as Error).message.startsWith('The call did not reach this machine, so nothing was sent')).toBe(true)
    }
    expect(notRunText(transport('unreachable', ''))).toBe('The call did not reach this machine, so nothing was sent.')
  })

  it('anything that may have run stays "result unknown"', async () => {
    const cases: unknown[] = [
      refusal('plugin_rpc_failed'), // the handler ran and raised
      refusal('storage_unavailable', 5001),
      Object.assign(new Error('permission_denied'), { data: { reason: 'permission_denied' } }), // no JSON-RPC code
      { code: 4001, data: 'permission_denied' },
      transport('no_reply', 'request timed out after 63s: plugin.cao-shelf.ask'),
      transport('disconnected', 'Hermes gateway connection closed'),
      transport('connection_changed', 'Hermes gateway connection changed; reopen the session'),
      new Error('Request timed out'),
      // Desktop's request deadline, which may come after the send (api-transport.ts 251-257,
      // main.ts 6826): without the kind, not proof that the call never left (pr-review F1)
      new Error("Error invoking remote method 'hermes:request': Error: Timed out connecting to Hermes backend"),
      new Error('Timed out connecting to Hermes backend after 30000ms'),
      'a bare string',
      null,
    ]
    for (const err of cases) {
      expect(notRunText(err)).toBeNull()
      const e = await failure(rpcOf(async () => { throw err }).ask('pay', {} as never))
      expect(resultUnknown(e)).toBe(true)
    }
  })

  it('a read keeps its own failure, refused or not', async () => {
    const err = refusal('permission_denied')
    expect(await failure(rpcOf(async () => { throw err }).stopPlan({} as never))).toBe(err)
  })
})

describe('round 4: the stop deadline counts the wait for another stop (5060796581)', () => {
  it('is the lock wait plus a read and a stop per session, plus the margin', () => {
    expect(STOP_LOCK_WAIT_S).toBe(30)
    const call = (CAO_CONNECT_S + CAO_READ_S) * 1000
    expect(RPC_TIMEOUT_MS['stop.execute']).toBe(STOP_LOCK_WAIT_S * 1000 + MAX_STOP_TARGETS * 2 * call + 15000)
  })
})

describe('round 4: restOnly with its own refusal (5060796603)', () => {
  it('refuses with the text it is given', async () => {
    const rest = { getConfig: vi.fn(async () => ({})) } as unknown as ShelfApi
    const pinned = restOnly(rest, () => false, MACHINE_TEXT.routeMoved)
    await expect(pinned.getConfig()).rejects.toThrow(MACHINE_TEXT.routeMoved)
    expect(rest.getConfig).not.toHaveBeenCalled()
  })
})

describe('round 5: the profile a call ran in (5063708307)', () => {
  const served = (profile: unknown, body: Record<string, unknown> = { profiles: [] }) =>
    vi.fn(async (..._a: Parameters<RpcRequest>) => (profile === undefined ? { ...body, served_at: 0 } : { ...body, served_profile: profile, served_at: 0 }))

  it('every call names the route\'s profile', async () => {
    const request = served('work', { profiles: [], ...START_WAIT })
    const api = makeRpcApi(request, 'work')
    await api.profiles()
    await api.start({ idempotency_key: 'k'.repeat(16), agent_profile: 'dev', working_directory: '/w' })
    for (const [, params] of request.mock.calls) expect(params).toMatchObject({ expect_profile: 'work' })
  })

  it('a read served in the route\'s profile is its answer, without the profile', async () => {
    expect(await makeRpcApi(served('Work'), 'work').profiles()).toEqual({ profiles: [] })
  })

  it('a read served in another profile is "another profile": no sessions, no actions', async () => {
    const e = await makeRpcApi(served('work'), 'default').shelf(null).then(() => null, (x: unknown) => x)
    expect(toRpcShelfError(e)).toMatchObject({ code: 'wrong_profile', message: MACHINE_TEXT.servedOther, retryable: false })
    expect(resultUnknown(e)).toBe(false)
  })

  // pr-review F1: a backend that cannot tell its profile (`served_profile` null, or none) is not
  // one that runs another profile: its own text, and still no sessions and no actions
  it('a read whose backend does not say its profile says that it cannot tell', async () => {
    for (const profile of [null, undefined, '', 7]) {
      const e = await makeRpcApi(served(profile), 'default').shelf(null).then(() => null, (x: unknown) => x)
      expect(toRpcShelfError(e)).toMatchObject({ code: 'wrong_profile', message: MACHINE_TEXT.servedUnknown, retryable: false })
      expect(resultUnknown(e)).toBe(false)
    }
  })

  it('a refusal served in another profile is "another profile" too, not its own text', async () => {
    const elsewhere = { status: 409, error: { code: 'runtime_elsewhere', message: 'x', retryable: false }, served_profile: 'work' }
    const e = await makeRpcApi(async () => elsewhere, 'default').profiles().then(() => null, (x: unknown) => x)
    expect(toRpcShelfError(e).code).toBe('wrong_profile')
  })

  it('a write the backend refused for another profile is its refusal: nothing ran, so not "unknown"', async () => {
    const refusal = { status: 409, error: { code: 'wrong_profile', message: 'nothing was done', retryable: false }, served_profile: 'work' }
    const api = makeRpcApi(async (m: string) => (m.endsWith('.profiles') ? { profiles: [], served_profile: 'default', served_at: 0 }
      : isWaitMethod(m) ? { ...START_WAIT, served_profile: 'default', served_at: 0 } : refusal), 'default')
    await api.profiles() // the backend's clock is read first
    const e = await api.start({} as never).then(() => null, (x: unknown) => x)
    expect(e).toMatchObject(refusal)
    expect(resultUnknown(e)).toBe(false)
  })

  it('on the route REST goes to, "another profile" is read over REST; elsewhere it is the answer, with no REST call', async () => {
    const restCall = vi.fn(async () => ({ from: 'rest' }))
    const rest = { shelf: restCall, start: restCall } as unknown as ShelfApi
    let reaches = true
    const api = withRestFallback(makeRpcApi(served('work', {}), 'default'), rest, () => reaches)
    expect(await api.shelf(null)).toEqual({ from: 'rest' })
    reaches = false
    const e = await api.shelf(null).then(() => null, (x: unknown) => x)
    expect(toRpcShelfError(e).code).toBe('wrong_profile')
    expect(restCall).toHaveBeenCalledTimes(1)
  })
})

describe('round 5: the Stop deadlines count the request\'s sessions (5063708377)', () => {
  const call = (CAO_CONNECT_S + CAO_READ_S) * 1000
  const names = (n: number) => Array.from({ length: n }, (_, i) => `s${i}`)

  it('a named plan: one read per session it names', () => {
    expect(rpcTimeoutMs('stop.plan', { body: { scope: 'named', sessions: ['pay'] } })).toBe(call + 15000)
    expect(rpcTimeoutMs('stop.plan', { body: { scope: 'named', sessions: names(3) } })).toBe(3 * call + 15000)
  })

  it('a stale plan, or one that names more than a stop takes, or none: the maximum', () => {
    for (const body of [{ scope: 'stale' }, { scope: 'named', sessions: names(40) }, { scope: 'named' }, {}]) {
      expect(rpcTimeoutMs('stop.plan', { body })).toBe(RPC_TIMEOUT_MS['stop.plan'])
    }
    expect(rpcTimeoutMs('stop.plan', {})).toBe(RPC_TIMEOUT_MS['stop.plan'])
    expect(RPC_TIMEOUT_MS['stop.plan']).toBe(MAX_STOP_TARGETS * call + 15000)
  })

  it('a stop: the lock wait, then a read and a stop per session it sends', () => {
    const one = { body: { plan_id: 'p', sessions: [{ name: 'pay', last_active: 't' }] } }
    expect(rpcTimeoutMs('stop.execute', one)).toBe(STOP_LOCK_WAIT_S * 1000 + 2 * call + 15000)
    for (const params of [{ body: { plan_id: 'p', sessions: names(30) } }, { body: { plan_id: 'p' } }, {}]) {
      expect(rpcTimeoutMs('stop.execute', params)).toBe(RPC_TIMEOUT_MS['stop.execute'])
    }
  })

  it('the one-session Stop the page sends gets the one-session deadline', async () => {
    const request = vi.fn(async (..._a: Parameters<RpcRequest>) => ({ served_profile: 'default', served_at: 0 }))
    const api = makeRpcApi(request, 'default')
    await api.profiles()
    await api.stopPlan({ scope: 'named', sessions: ['pay'] })
    await api.stopExecute({ plan_id: 'p', sessions: [{ name: 'pay', last_active: 't' }] })
    expect(request.mock.calls.map(c => c[3])).toEqual([undefined, call + 15000, STOP_LOCK_WAIT_S * 1000 + 2 * call + 15000])
  })

  it('other calls keep theirs', () => {
    expect(rpcTimeoutMs('start', {})).toBe(RPC_TIMEOUT_MS.start)
    expect(rpcTimeoutMs('shelf', {})).toBeUndefined()
  })
})

describe('round 6: restOnly with a refusal asked when it refuses (5063902661)', () => {
  it('says the text of the moment it refuses', async () => {
    const rest = { shelf: vi.fn(async () => ({})) } as unknown as ShelfApi
    let text = 'first'
    const pinned = restOnly(rest, () => false, () => text)
    await expect(pinned.shelf(null)).rejects.toThrow('first')
    text = 'second'
    await expect(pinned.shelf(null)).rejects.toThrow('second')
    expect(rest.shelf).not.toHaveBeenCalled()
  })
})

describe('round 10: the time a write expires, in the backend\'s clock (5064422085)', () => {
  /** A backend whose wall clock is `skew` ms off the page's, answering after `half` ms each way. */
  function backend(skew: number, half = 50) {
    const page = { now: 1_000_000 } // the page's monotonic clock (ms)
    const request = vi.fn(async (..._a: Parameters<RpcRequest>): Promise<Record<string, unknown>> => {
      page.now += half
      const servedAt = page.now + skew
      page.now += half
      return { served_profile: 'default', served_at: servedAt, ...START_WAIT }
    })
    const api = makeRpcApi(request, 'default', () => page.now)
    return { page, request, api }
  }
  const sentAt = (request: ReturnType<typeof backend>['request'], i: number) =>
    request.mock.calls[i][1].expires_at as number

  for (const skew of [-5 * 60_000, -90_000, 0, 90_000, 5 * 60_000]) {
    it(`a backend clock ${skew / 1000} s off the page's gets expires_at in its own clock`, async () => {
      const { page, request, api } = backend(skew)
      await api.shelf(null)
      page.now += 2000 // the user presses Start two seconds after the read
      const press = page.now
      await api.start({} as never)
      // the Start's wait lookup (call 1) takes one round trip (100 ms) first; the Start is sent then:
      // the backend's time at that send (+ skew), plus the deadline, less half the round trip (50 ms)
      // and the margin: the write expires before the page stops waiting
      expect(isWaitMethod(request.mock.calls[1][0])).toBe(true)
      const send = press + 100
      expect(sentAt(request, 2)).toBe(Math.floor(send + skew + RPC_TIMEOUT_MS.start - 50 - CLOCK_MARGIN_MS))
      const givesUp = send + skew + RPC_TIMEOUT_MS.start // in the backend's clock
      expect(sentAt(request, 2)).toBeLessThan(givesUp)
    })
  }

  it('the estimate is off by at most half the round trip, so a slow read gives less time, never more', async () => {
    const { page, request, api } = backend(60_000, 2000) // a 4 s round trip
    await api.profiles()
    const press = page.now
    await api.ask('pay', {} as never)
    // served_at was taken somewhere in the round trip: assume the worst (the read's receive)
    expect(sentAt(request, 1)).toBe(Math.floor(press + 60_000 + RPC_TIMEOUT_MS.ask - 2000 - CLOCK_MARGIN_MS))
  })

  it('takes the clock of the latest answer', async () => {
    const { page, request, api } = backend(0)
    await api.shelf(null)
    request.mockImplementationOnce(async () => ({ served_profile: 'default', served_at: page.now + 30_000 }))
    await api.shelf(null) // the backend's clock was stepped 30 s ahead
    await api.answer('abcd1234', {} as never)
    const press = page.now - 100
    expect(sentAt(request, 2)).toBe(Math.floor(press + 30_000 + RPC_TIMEOUT_MS.answer - 0 - CLOCK_MARGIN_MS))
  })

  it('a write before any answer is refused with no call: nothing was sent', async () => {
    const { request, api } = backend(0)
    for (const call of [
      () => api.ask('pay', {} as never), () => api.answer('abcd1234', {} as never), () => api.start({} as never),
      () => api.stopPlan({} as never), () => api.stopExecute({} as never),
    ]) {
      const e = await call().then(() => null, (x: unknown) => x)
      expect((e as Error).message).toBe(`The call did not reach this machine, so nothing was sent (${MACHINE_TEXT.noClock}).`)
      expect(resultUnknown(e)).toBe(false)
    }
    expect(request).not.toHaveBeenCalled()
  })

  it('an answer without served_at does not set the clock; a refusal with it does', async () => {
    const page = { now: 0 }
    const answers: unknown[] = [
      { served_profile: 'default' },
      { status: 409, error: { code: 'not_found', message: 'x', retryable: false }, served_profile: 'default', served_at: 777 },
      { ...START_WAIT, served_profile: 'default' }, // the Start's wait lookup, without a clock of its own
      {},
    ]
    const request = vi.fn(async (..._a: Parameters<RpcRequest>) => answers.shift())
    const api = makeRpcApi(request, 'default', () => page.now)
    await api.shelf(null)
    await expect(api.start({} as never)).rejects.toThrow(MACHINE_TEXT.noClock)
    await api.history('pay').catch(() => null)
    await api.start({} as never)
    expect(request.mock.calls[3][1].expires_at).toBe(777 + RPC_TIMEOUT_MS.start - CLOCK_MARGIN_MS)
  })

  it('a write\'s answer that is not an object is passed through as it came', async () => {
    const answers: unknown[] = [{ served_profile: 'default', served_at: 0 }, { ...START_WAIT, served_profile: 'default' }, null]
    const api = makeRpcApi(async () => answers.shift(), 'default', () => 0)
    await api.shelf(null)
    expect(await api.start({} as never)).toBeNull()
  })

  it('every write has a deadline to count from', () => {
    for (const name of ['ask', 'answer', 'start', 'stop.plan', 'stop.execute']) {
      expect(typeof rpcTimeoutMs(name, {})).toBe('number')
    }
  })

  it('a served_at that is not a finite number does not set the clock', async () => {
    const answers: unknown[] = [{ served_profile: 'default', served_at: Infinity }, { served_profile: 'default', served_at: '5' }]
    const api = makeRpcApi(async () => answers.shift(), 'default', () => 0)
    await api.shelf(null)
    await api.shelf(null)
    await expect(api.ask('pay', {} as never)).rejects.toThrow(MACHINE_TEXT.noClock)
  })

  it('served_at is the backend\'s word, not the route\'s data', async () => {
    const api = makeRpcApi(async () => ({ profiles: [], served_profile: 'default', served_at: 5 }), 'default', () => 0)
    expect(await api.profiles()).toEqual({ profiles: [] })
  })

})

describe('round 11: writes stay on REST until a shelf read of the gateway gives its clock (pr-review F1, 5064659309)', () => {
  const missing = Object.assign(new Error('unknown method'), { code: METHOD_NOT_FOUND })
  const ASK = { message: 'hi', conductor_id: 'abcd1234' }
  // a gateway without the plugin's methods until it is restarted; then it serves, with its clock
  function gateway() {
    let serving = false
    let clock = 1000
    const rpcCall = vi.fn(async (method: string) => {
      if (!serving) throw missing
      return method.endsWith('.shelf') ? { from: 'rpc', served_profile: 'default', served_at: 5 } : { from: 'rpc', served_profile: 'default', served_at: 5 }
    })
    const restCall = vi.fn(async () => ({ from: 'rest' }))
    const rest = { shelf: restCall, ask: restCall, start: restCall } as unknown as ShelfApi
    return {
      rpcCall, restCall, rest,
      rpc: makeRpcApi(rpcCall, 'default', () => 0),
      restart: () => { serving = true },
      later: (ms: number) => { clock += ms },
      now: () => clock,
    }
  }

  it('the refusal hold ends and the first call is a write: it goes to REST, and the refusal stays', async () => {
    const g = gateway()
    const api = withRestFallback(g.rpc, g.rest, () => true, g.now)
    expect(await api.shelf(null)).toEqual({ from: 'rest' }) // -32601: REST
    g.restart()
    g.later(RETRY_RPC_MS)
    expect(await api.ask('pay', ASK)).toEqual({ from: 'rest' })
    expect(await api.ask('pay', ASK)).toEqual({ from: 'rest' })
    expect(g.rpcCall).toHaveBeenCalledTimes(1) // no write was tried on the gateway
    // a shelf read asks the gateway: it serves and gives its clock, so writes go there again
    expect(await api.shelf(null)).toEqual({ from: 'rpc' })
    expect(await api.ask('pay', ASK)).toEqual({ from: 'rpc' })
    expect(g.rpcCall.mock.calls.map(c => c[0])).toEqual([`${RPC_PREFIX}shelf`, `${RPC_PREFIX}shelf`, `${RPC_PREFIX}ask`])
    expect(g.restCall).toHaveBeenCalledTimes(3)
  })

  it('a gateway that refused after it gave its clock: after the hold, writes stay on REST and a shelf read asks it again', async () => {
    let refusing = false
    const own = { error: { code: 'runtime_elsewhere', message: 'another process', retryable: false } }
    const rpcCall = vi.fn(async () => (refusing ? { ...own, served_profile: 'default', served_at: 5 } : { served_profile: 'default', served_at: 5 }))
    const restCall = vi.fn(async () => ({ from: 'rest' }))
    const rest = { shelf: restCall, ask: restCall } as unknown as ShelfApi
    let clock = 0
    const api = withRestFallback(makeRpcApi(rpcCall, 'default', () => 0), rest, () => true, () => clock)
    await api.shelf(null) // the gateway's clock is read
    refusing = true
    expect(await api.shelf(null)).toEqual({ from: 'rest' }) // it refuses: REST
    clock += RETRY_RPC_MS
    expect(await api.ask('pay', ASK)).toEqual({ from: 'rest' })
    expect(rpcCall).toHaveBeenCalledTimes(2) // the write did not go to the refusing gateway
    refusing = false
    await api.shelf(null) // a shelf read asks it again, and it serves
    expect(await api.ask('pay', ASK)).toEqual({}) // the gateway's answer, without its served_*
    expect(rpcCall).toHaveBeenCalledTimes(4)
    expect(restCall).toHaveBeenCalledTimes(2)
  })

  it('a write the gateway adapter does not send for want of a clock goes to REST on REST\'s route, else is not sent', async () => {
    // the gateway serves reads, but without its clock (an older plugin): no write can name expires_at
    const rpcCall = vi.fn(async () => ({ served_profile: 'default' }))
    const restCall = vi.fn(async () => ({ from: 'rest' }))
    const rest = { shelf: restCall, ask: restCall } as unknown as ShelfApi
    let reaches = true
    const api = withRestFallback(makeRpcApi(rpcCall, 'default', () => 0), rest, () => reaches)
    await api.shelf(null)
    expect(await api.ask('pay', ASK)).toEqual({ from: 'rest' })
    reaches = false
    await expect(api.ask('pay', ASK)).rejects.toThrow(MACHINE_TEXT.noClock)
    expect(rpcCall).toHaveBeenCalledTimes(1) // only the read: no write reached the gateway
    expect(restCall).toHaveBeenCalledTimes(1)
    // no refusal came of it: the next read is the gateway's
    await api.shelf(null)
    expect(rpcCall).toHaveBeenCalledTimes(2)
  })
})

describe('round 12: no gateway call while a REST call of that route runs (Copilot 5064862737)', () => {
  const ASK = { message: 'hi', conductor_id: 'abcd1234' }

  it('a read or a write while a clockless write is on REST is not sent, and the gateway is asked after it', async () => {
    // the gateway serves reads, but without its clock (an older plugin): its writes go to REST
    const rpcCall = vi.fn(async () => ({ from: 'rpc', served_profile: 'default' }))
    let done: (v: unknown) => void = () => {}
    const restCall = vi.fn(() => new Promise(resolve => { done = resolve }))
    const rest = { shelf: restCall, ask: restCall } as unknown as ShelfApi
    const api = withRestFallback(makeRpcApi(rpcCall, 'default', () => 0), rest, () => true)
    await api.shelf(null)
    const write = api.ask('pay', ASK) // NoClock: on REST, and it has not answered yet
    await vi.waitFor(() => expect(restCall).toHaveBeenCalledTimes(1))
    const blocked = notSent(MACHINE_TEXT.restBusy)
    await expect(api.shelf(null)).rejects.toThrow(blocked)
    await expect(api.ask('pay', ASK)).rejects.toThrow(blocked)
    expect(rpcCall).toHaveBeenCalledTimes(1) // only the first read reached the gateway
    expect(restCall).toHaveBeenCalledTimes(1) // and nothing more went to REST
    done({ from: 'rest' })
    expect(await write).toEqual({ from: 'rest' })
    expect(await api.shelf(null)).toEqual({ from: 'rpc' }) // the gateway again, once REST is done
    expect(rpcCall).toHaveBeenCalledTimes(2)
  })
})


describe('round 22: a late RPC refusal sends nothing over REST (Copilot 5070708167)', () => {
  const missing = Object.assign(new Error('unknown method'), { code: METHOD_NOT_FOUND })
  // the gateway serves its clock on a read, then refuses each write with -32601 when `refuse` is
  // called: Hermes starts a call's deadline only once its socket is open, so a refusal can come
  // after the page's deadline of that write
  function gateway() {
    const page = { now: 0 }
    let refuse: () => void = () => {}
    const rpcCall = vi.fn(async (method: string) => {
      if (method.endsWith('.shelf')) return { served_profile: 'default', served_at: 0 }
      if (isWaitMethod(method)) return { ...START_WAIT, served_profile: 'default', served_at: 0 }
      await new Promise<void>(resolve => { refuse = resolve })
      throw missing
    })
    const restCall = vi.fn(async () => ({ from: 'rest' }))
    const rest = { shelf: restCall, answer: restCall, start: restCall, stopPlan: restCall, stopExecute: restCall } as unknown as ShelfApi
    const api = withRestFallback(makeRpcApi(rpcCall, 'default', () => page.now), rest, () => true)
    return { page, rpcCall, restCall, api, refuse: () => refuse() }
  }

  for (const [name, ms, send, text] of [
    ['answer', RPC_TIMEOUT_MS.answer, (api: ShelfApi) => api.answer('abcd1234', { send: 'y' } as never), MACHINE_TEXT.answerUnknown],
    ['start', RPC_TIMEOUT_MS.start, (api: ShelfApi) => api.start({ idempotency_key: 'k' } as never), MACHINE_TEXT.startUnknown],
    ['stop', rpcTimeoutMs('stop.execute', { body: { sessions: [{}] } }) as number,
      (api: ShelfApi) => api.stopExecute({ sessions: [{}] } as never), MACHINE_TEXT.stopUnknown],
  ] as const) {
    it(`${name}: a refusal after its deadline, on the RPC adapter's clock, is not known, and REST gets nothing`, async () => {
      const g = gateway()
      await g.api.shelf(null)
      const sent = send(g.api).then(() => null, (e: unknown) => e)
      await vi.waitFor(() => expect(withoutWait(g.rpcCall.mock.calls)).toHaveLength(2))
      g.page.now = ms // the page's deadline of that write has come
      g.refuse()
      const e = await sent
      expect(resultUnknown(e)).toBe(true)
      expect((e as Error).message).toBe(text)
      expect(g.restCall).not.toHaveBeenCalled()
    })

    it(`${name}: a refusal before its deadline still goes to REST`, async () => {
      const g = gateway()
      await g.api.shelf(null)
      const sent = send(g.api)
      await vi.waitFor(() => expect(withoutWait(g.rpcCall.mock.calls)).toHaveLength(2))
      g.page.now = ms - 1
      g.refuse()
      expect(await sent).toEqual({ from: 'rest' })
      expect(g.restCall).toHaveBeenCalledTimes(1)
    })
  }

  it('a stop plan refused after its deadline gets the refusal: it changes nothing, and REST gets nothing', async () => {
    const g = gateway()
    await g.api.shelf(null)
    const sent = g.api.stopPlan({ scope: 'named', sessions: ['pay'] } as never).then(() => null, (e: unknown) => e)
    await vi.waitFor(() => expect(g.rpcCall).toHaveBeenCalledTimes(2))
    g.page.now = rpcTimeoutMs('stop.plan', { body: { scope: 'named', sessions: ['pay'] } }) as number
    g.refuse()
    const e = await sent
    expect(resultUnknown(e)).toBe(false)
    expect((e as Error).message).toBe(MACHINE_TEXT.noBackend)
    expect(g.restCall).not.toHaveBeenCalled()
  })
})


describe('#2048: the Start wait lookup on the machine the Start goes to', () => {
  // a gateway that has served its clock, answering the lookup with `wait` and recording each call
  function gateway(wait: unknown, startAnswer: unknown = { session: 'cao-x', conductor_id: 'c1' }) {
    const request = vi.fn(async (method: string, _params: Record<string, unknown>, _fg: boolean, _ms?: number) => {
      if (isWaitMethod(method)) {
        if (wait instanceof Error) throw wait
        return { ...(wait as object), served_profile: 'default', served_at: 0 }
      }
      return { ...(startAnswer as object), served_profile: 'default', served_at: 0 }
    })
    const api = makeRpcApi(request, 'default', () => 0)
    return { request, api }
  }
  const BODY = { idempotency_key: 'k'.repeat(16), agent_profile: 'dev', working_directory: '/w' }

  it('asks the wait with the profile and the dialog\'s key, then sends the Start with a deadline past it', async () => {
    const { request, api } = gateway({ start_timeout_seconds: 445 })
    await api.profiles()
    await api.start(BODY)
    const [, lookup, start] = request.mock.calls
    expect(lookup).toEqual([`${RPC_PREFIX}profiles.start_timeout`, { expect_profile: 'default', name: 'dev', idempotency_key: BODY.idempotency_key }, true, undefined])
    // the lookup is a read: no expires_at, Hermes keeps its own deadline
    expect(lookup[1]).not.toHaveProperty('expires_at')
    const ms = (CAO_CONNECT_S + 445) * 1000 + 15000
    expect(startRpcTimeoutMs(445)).toBe(ms)
    expect(start[0]).toBe(`${RPC_PREFIX}start`)
    expect(start[3]).toBe(ms)
    expect(start[1].expires_at).toBe(ms - CLOCK_MARGIN_MS)
  })

  it('never waits less than the fixed Start deadline', () => {
    expect(startRpcTimeoutMs(1)).toBe(RPC_TIMEOUT_MS.start)
    expect(startRpcTimeoutMs(START_WAIT_S)).toBe(RPC_TIMEOUT_MS.start)
  })

  it('a lookup with no usable number sends no Start, and is not "result unknown"', async () => {
    for (const wait of [{}, { start_timeout_seconds: 0 }, { start_timeout_seconds: -3 }, { start_timeout_seconds: '445' }, { start_timeout_seconds: Infinity }]) {
      const { request, api } = gateway(wait)
      await api.profiles()
      const e = await api.start(BODY).then(() => null, (x: unknown) => x)
      expect(e).toEqual({ error: { code: 'internal', message: START_WAIT_UNKNOWN_MESSAGE, retryable: true } })
      expect(resultUnknown(e)).toBe(false)
      expect(request.mock.calls.map(c => c[0])).toEqual([`${RPC_PREFIX}profiles`, `${RPC_PREFIX}profiles.start_timeout`])
    }
  })

  it('a lookup that fails sends no Start: its failure is a read\'s, not "result unknown"', async () => {
    const { request, api } = gateway(new Error('Request timed out'))
    await api.profiles()
    const e = await api.start(BODY).then(() => null, (x: unknown) => x)
    expect((e as Error).message).toBe('Request timed out')
    expect(resultUnknown(e)).toBe(false)
    expect(request.mock.calls.map(c => c[0])).toEqual([`${RPC_PREFIX}profiles`, `${RPC_PREFIX}profiles.start_timeout`])
  })

  it('the backend\'s refusal of the lookup (an unknown profile) is passed through, and no Start is sent', async () => {
    const refusal = { status: 404, error: { code: 'not_found', message: 'no profile dev', retryable: false } }
    const { request, api } = gateway(refusal)
    await api.profiles()
    const e = await api.start(BODY).then(() => null, (x: unknown) => x)
    expect(e).toMatchObject(refusal)
    expect(request.mock.calls).toHaveLength(2)
  })

  it('pr-review F1 on c2aa71df, Copilot 5097499200: a backend without the lookup method gets its Start, with the fixed deadline', async () => {
    const missing = Object.assign(new Error('unknown method'), { code: METHOD_NOT_FOUND })
    const { request, api } = gateway(missing)
    await api.profiles()
    expect(await api.start(BODY)).toEqual({ session: 'cao-x', conductor_id: 'c1' })
    const [, , start] = request.mock.calls
    expect(start[0]).toBe(`${RPC_PREFIX}start`)
    expect(start[3]).toBe(RPC_TIMEOUT_MS.start)
    expect(start[1].expires_at).toBe(RPC_TIMEOUT_MS.start - CLOCK_MARGIN_MS)
    // the machine is not taken for one without the plugin: no REST, the next read stays on RPC
    const rest = makeApi(async () => { throw new Error('REST was used') })
    const both = withRestFallback(makeRpcApi(request, 'default', () => 0), rest, () => true)
    await both.profiles()
    await both.start(BODY)
    await both.profiles()
    expect(request.mock.calls.slice(3).map(c => c[0])).toEqual([
      `${RPC_PREFIX}profiles`, `${RPC_PREFIX}profiles.start_timeout`, `${RPC_PREFIX}start`, `${RPC_PREFIX}profiles`,
    ])
  })

  it('over REST the lookup goes to REST too, with the Start: never one door for each', async () => {
    const restCalls: string[] = []
    const rest = makeApi(async path => {
      restCalls.push(path)
      return isWaitPath(path) ? START_WAIT : { session: 'cao-x', conductor_id: 'c1' }
    })
    const missing = Object.assign(new Error('unknown method'), { code: METHOD_NOT_FOUND })
    const request = vi.fn(async () => { throw missing })
    const api = withRestFallback(makeRpcApi(request, 'default', () => 0), rest, () => true)
    await api.shelf(null).catch(() => null)
    await api.start(BODY)
    expect(restCalls.filter(p => p !== '/shelf')).toEqual([`/profiles/dev/start-timeout?idempotency_key=${BODY.idempotency_key}`, `/sessions?start_timeout_seconds=${START_WAIT_S}`])
    expect(request.mock.calls.map(c => (c as unknown[])[0])).not.toContain(`${RPC_PREFIX}profiles.start_timeout`)
  })
})


describe('pr-review F1 on 24d821ff: an RPC Start runs off the gateway lane, and the page reads its result', () => {
  const BODY = { idempotency_key: 'k'.repeat(16), agent_profile: 'dev', working_directory: '/w' }
  const ms = startRpcTimeoutMs(445)
  // a gateway whose Start answers `running`, then each `start.result` read with the next of
  // `results` (an Error is thrown); a clock the sleeps move
  function gateway(results: unknown[]) {
    let now = 0
    const sleeps: number[] = []
    const request = vi.fn(async (method: string, _params: Record<string, unknown>, _fg: boolean, _ms?: number) => {
      const named = { served_profile: 'default', served_at: now }
      if (isWaitMethod(method)) return { start_timeout_seconds: 445, ...named }
      if (method.endsWith('.start')) return { state: 'running', idempotency_key: BODY.idempotency_key, ...named }
      if (method.endsWith('.start.result')) {
        const next = results.length > 1 ? results.shift() : results[0]
        if (next instanceof Error) throw next
        return { ...(next as object), ...named }
      }
      return named
    })
    const sleep = async (t: number) => { sleeps.push(t); now += t }
    const api = makeRpcApi(request, 'default', () => now, sleep)
    return { request, api, sleeps, at: () => now }
  }
  const running = { state: 'running', idempotency_key: BODY.idempotency_key }
  const polls = (request: ReturnType<typeof gateway>['request']) => request.mock.calls.filter(c => c[0].endsWith('.start.result'))

  it('sends the Start with `background`, then reads its result by key until it is done', async () => {
    const { request, api, sleeps } = gateway([running, running, { state: 'done', result: { session: 'cao-x', conductor_id: 'c1' } }])
    await api.profiles()
    expect(await api.start(BODY)).toEqual({ session: 'cao-x', conductor_id: 'c1' })
    const start = request.mock.calls.find(c => c[0] === `${RPC_PREFIX}start`)!
    expect(start[1]).toMatchObject({ background: true, body: BODY })
    expect(start[3]).toBe(ms)
    const asked = polls(request)
    expect(asked).toHaveLength(3)
    for (const [, params, fg, t] of asked) {
      // a read: no expiry, the profile named, the key only
      expect(params).toEqual({ expect_profile: 'default', idempotency_key: BODY.idempotency_key })
      expect(fg).toBe(true)
      expect(t).toBeLessThanOrEqual(30000)
    }
    expect(sleeps).toEqual(START_POLL_MS.slice(0, 3))
  })

  it('a refusal the result names is thrown as the Start\'s own answer would be', async () => {
    const failure = { status: 502, error: { code: 'cao_error', message: 'A session with that name already exists.', retryable: false, detail: { reason: 'name_taken' } } }
    const { api } = gateway([{ state: 'failed', failure }])
    await api.profiles()
    const e = await api.start(BODY).then(() => null, (x: unknown) => x)
    expect(e).toEqual(failure)
    expect(resultUnknown(e)).toBe(false)
  })

  it('a key the backend does not hold (it restarted) is "result unknown"', async () => {
    const failure = { status: 502, error: { code: 'result_unknown', message: MACHINE_TEXT.startUnknown, retryable: false } }
    const { api } = gateway([{ state: 'failed', failure }])
    await api.profiles()
    const e = await api.start(BODY).then(() => null, (x: unknown) => x)
    expect(resultUnknown(e)).toBe(true)
  })

  it('a read that fails or answers something else is asked again, every 2 s at most', async () => {
    const { api, sleeps } = gateway([new Error('Request timed out'), { error: { code: 'wrong_profile' } }, { nonsense: 1 }, running, { state: 'done', result: { session: 'cao-x', conductor_id: 'c1' } }])
    await api.profiles()
    expect(await api.start(BODY)).toEqual({ session: 'cao-x', conductor_id: 'c1' })
    expect(sleeps).toEqual([250, 500, 1000, 2000, 2000])
  })

  it('a Start still running at its deadline is "result unknown", and no read is sent after it', async () => {
    const { request, api, at } = gateway([running])
    await api.profiles()
    const e = await api.start(BODY).then(() => null, (x: unknown) => x)
    expect(resultUnknown(e)).toBe(true)
    expect((e as Error).message).toBe(MACHINE_TEXT.startUnknown)
    expect(at()).toBe(ms)
    // each read's own deadline ends by the Start's
    for (const [, , , t] of polls(request)) expect(t).toBeGreaterThan(0)
    expect(polls(request).length).toBeGreaterThan(200)
  })

  it('waits on the page\'s own timer between reads by default', async () => {
    let reads = 0
    const request = vi.fn(async (method: string) => {
      const named = { served_profile: 'default', served_at: 0 }
      if (isWaitMethod(method)) return { start_timeout_seconds: 445, ...named }
      if (method.endsWith('.start')) return { ...running, ...named }
      if (!method.endsWith('.start.result')) return named
      reads += 1
      return { state: 'done', result: { session: 'cao-x', conductor_id: 'c1' }, ...named }
    })
    const api = makeRpcApi(request, 'default')
    await api.profiles()
    const began = performance.now()
    expect(await api.start(BODY)).toEqual({ session: 'cao-x', conductor_id: 'c1' })
    expect(reads).toBe(1)
    expect(performance.now() - began).toBeGreaterThanOrEqual(START_POLL_MS[0] - 5)
  })

  it('an older backend that answers the Start when it ends is taken as it is, with no read', async () => {
    const request = vi.fn(async (method: string) => {
      const named = { served_profile: 'default', served_at: 0 }
      if (isWaitMethod(method)) return { start_timeout_seconds: 445, ...named }
      return method.endsWith('.start') ? { session: 'cao-x', conductor_id: 'c1', ...named } : named
    })
    const api = makeRpcApi(request, 'default', () => 0, async () => { throw new Error('no sleep') })
    await api.profiles()
    expect(await api.start(BODY)).toEqual({ session: 'cao-x', conductor_id: 'c1' })
    expect(request.mock.calls.map(c => c[0])).not.toContain(`${RPC_PREFIX}start.result`)
  })
})
