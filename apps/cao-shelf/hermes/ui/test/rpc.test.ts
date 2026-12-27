import { describe, it, expect, vi } from 'vitest'
import { MACHINE_TEXT } from 'shelf-core-ui/logic/machines'
import type { ShelfApi } from 'shelf-core-ui/api'
import {
  CAO_ASK_CHECK_S, CAO_CONNECT_S, CAO_READ_S, CAO_START_READ_S, MAX_STOP_TARGETS, METHOD_NOT_FOUND, REFUSED_BEFORE_RUN, RETRY_RPC_MS,
  RPC_PREFIX, RPC_TIMEOUT_MS, type RpcRequest, STOP_LOCK_WAIT_S, isMissingMethod, notRunText, resultUnknown, makeRpcApi, restOnly,
  rpcTimeoutMs, toRpcShelfError, withRestFallback,
} from '../src/rpc'

/** The adapter of a route for the profile its gateway serves (`default`): each answer names that
 *  profile, as the backend's answers do (`plugin_rpc.py`). The answer object itself is marked, so a
 *  test can still check that an envelope is passed through as it came. */
function rpcOf(request: RpcRequest): ShelfApi {
  return makeRpcApi(async (...a: Parameters<RpcRequest>) => {
    const result = await request(...a)
    if (result && typeof result === 'object') Object.assign(result, { served_profile: 'default' })
    return result
  }, 'default')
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
    expect(request.mock.calls).toEqual([
      [`${RPC_PREFIX}shelf`, { expect_profile: 'default' }, false, undefined],
      [`${RPC_PREFIX}shelf`, { expect_profile: 'default', since: 4 }, false, undefined],
      [`${RPC_PREFIX}history`, { expect_profile: 'default', name: 'pay' }, true, undefined],
      [`${RPC_PREFIX}history.rows`, { expect_profile: 'default', name: 'pay', terminal_id: 'abcd1234' }, true, undefined],
      [`${RPC_PREFIX}history.all`, { expect_profile: 'default' }, true, undefined],
      [`${RPC_PREFIX}prompt`, { expect_profile: 'default', terminal_id: 'abcd1234' }, true, undefined],
      [`${RPC_PREFIX}ask`, { expect_profile: 'default', name: 'pay', body: { message: 'hi', conductor_id: 'abcd1234' } }, true, T.ask],
      [`${RPC_PREFIX}answer`, { expect_profile: 'default', terminal_id: 'abcd1234', body: { answer: 'y', expect_status: 'waiting_user_answer', prompt_token: 't' } }, true, T.answer],
      [`${RPC_PREFIX}profiles`, { expect_profile: 'default' }, true, undefined],
      [`${RPC_PREFIX}start`, { expect_profile: 'default', body: { idempotency_key: 'k'.repeat(16), agent_profile: 'dev', working_directory: '/w' } }, true, T.start],
      [`${RPC_PREFIX}stop.plan`, { expect_profile: 'default', body: { scope: 'named', sessions: ['pay'] } }, true, (CAO_CONNECT_S + CAO_READ_S) * 1000 + 15000],
      [`${RPC_PREFIX}stop.execute`, { expect_profile: 'default', body: { plan_id: 'p', sessions: [] } }, true, T['stop.execute']],
    ])
    for (const [, params] of request.mock.calls) {
      expect(params).not.toHaveProperty('profile')
      expect(params).not.toHaveProperty('session_id')
    }
  })

  it('returns the result, and throws an error envelope the backend returned', async () => {
    expect(await recorder({ profiles: [] }).api.profiles()).toEqual({ profiles: [] })
    const env = { status: 409, error: { code: 'not_waiting', message: 'idle', retryable: false } }
    await expect(recorder(env).api.answer('abcd1234', {} as never)).rejects.toBe(env)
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
    await expect(api.ask('pay', { message: 'hi', conductor_id: 'abcd1234' })).rejects.toBe(elsewhere)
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
      await Promise.resolve()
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
    await expect(rpcOf(async () => env).ask('pay', {} as never)).rejects.toBe(env)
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
    expect(e).toBe(env)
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
      new Error("Error invoking remote method 'hermes:request': Error: Timed out connecting to Hermes backend"),
      new Error('Error: socket is not open'),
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
    vi.fn(async (..._a: Parameters<RpcRequest>) => (profile === undefined ? { ...body } : { ...body, served_profile: profile }))

  it('every call names the route\'s profile', async () => {
    const request = served('work')
    const api = makeRpcApi(request, 'work')
    await api.profiles()
    await api.start({ idempotency_key: 'k'.repeat(16), agent_profile: 'dev', working_directory: '/w' })
    for (const [, params] of request.mock.calls) expect(params).toMatchObject({ expect_profile: 'work' })
  })

  it('a read served in the route\'s profile is its answer, without the profile', async () => {
    expect(await makeRpcApi(served('Work'), 'work').profiles()).toEqual({ profiles: [] })
  })

  it('a read served in another profile, or one that does not say, is "another profile": no sessions, no actions', async () => {
    for (const profile of ['work', null, undefined]) {
      const e = await makeRpcApi(served(profile), 'default').shelf(null).then(() => null, (x: unknown) => x)
      expect(toRpcShelfError(e)).toMatchObject({ code: 'wrong_profile', message: MACHINE_TEXT.servedOther, retryable: false })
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
    const e = await makeRpcApi(async () => refusal, 'default').start({} as never).then(() => null, (x: unknown) => x)
    expect(e).toBe(refusal)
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
    const request = vi.fn(async (..._a: Parameters<RpcRequest>) => ({ served_profile: 'default' }))
    const api = makeRpcApi(request, 'default')
    await api.stopPlan({ scope: 'named', sessions: ['pay'] })
    await api.stopExecute({ plan_id: 'p', sessions: [{ name: 'pay', last_active: 't' }] })
    expect(request.mock.calls.map(c => c[3])).toEqual([call + 15000, STOP_LOCK_WAIT_S * 1000 + 2 * call + 15000])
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
