import { describe, it, expect, vi } from 'vitest'
import { MACHINE_TEXT } from 'shelf-core-ui/logic/machines'
import type { ShelfApi } from 'shelf-core-ui/api'
import {
  CAO_CONNECT_S, CAO_READ_S, CAO_START_READ_S, MAX_STOP_TARGETS, METHOD_NOT_FOUND, RPC_PREFIX, RPC_TIMEOUT_MS,
  isMissingMethod, makeRpcApi, toRpcShelfError, withRestFallback,
} from '../src/rpc'

function recorder(result: unknown = { ok: true }) {
  const request = vi.fn(async (_method: string, _params: Record<string, unknown>, _fg: boolean, _ms?: number) => result)
  return { request, api: makeRpcApi(request) }
}

describe('makeRpcApi', () => {
  it('sends each call to the plugin method, with the body nested and no profile or session_id', async () => {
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
      [`${RPC_PREFIX}shelf`, {}, false, undefined],
      [`${RPC_PREFIX}shelf`, { since: 4 }, false, undefined],
      [`${RPC_PREFIX}history`, { name: 'pay' }, true, undefined],
      [`${RPC_PREFIX}history.rows`, { name: 'pay', terminal_id: 'abcd1234' }, true, undefined],
      [`${RPC_PREFIX}history.all`, {}, true, undefined],
      [`${RPC_PREFIX}prompt`, { terminal_id: 'abcd1234' }, true, undefined],
      [`${RPC_PREFIX}ask`, { name: 'pay', body: { message: 'hi', conductor_id: 'abcd1234' } }, true, T.ask],
      [`${RPC_PREFIX}answer`, { terminal_id: 'abcd1234', body: { answer: 'y', expect_status: 'waiting_user_answer', prompt_token: 't' } }, true, T.answer],
      [`${RPC_PREFIX}profiles`, {}, true, undefined],
      [`${RPC_PREFIX}start`, { body: { idempotency_key: 'k'.repeat(16), agent_profile: 'dev', working_directory: '/w' } }, true, T.start],
      [`${RPC_PREFIX}stop.plan`, { body: { scope: 'named', sessions: ['pay'] } }, true, T['stop.plan']],
      [`${RPC_PREFIX}stop.execute`, { body: { plan_id: 'p', sessions: [] } }, true, T['stop.execute']],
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
    const missing = makeRpcApi(async () => { throw Object.assign(new Error('unknown method: x'), { code: -32601 }) })
    await expect(missing.profiles()).rejects.toMatchObject({ message: MACHINE_TEXT.noBackend, code: METHOD_NOT_FOUND })
    const down = new Error('connect ECONNREFUSED')
    await expect(makeRpcApi(async () => { throw down }).profiles()).rejects.toBe(down)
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
    expect(RPC_TIMEOUT_MS.ask).toBeGreaterThan(4 * call) // session, a conductor read, inbox post, delivery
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

describe('withRestFallback', () => {
  const missing = Object.assign(new Error('unknown method'), { code: -32601 })
  function apis(rpcFails: unknown = missing) {
    const rpcCall = vi.fn(async () => { throw rpcFails })
    const restCall = vi.fn(async () => ({ from: 'rest' }))
    const rpc = makeRpcApi(rpcCall)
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
    return { rpcCall, restCall, rpc: makeRpcApi(rpcCall), rest }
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
})
