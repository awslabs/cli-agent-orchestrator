import { describe, it, expect, vi } from 'vitest'
import { MACHINE_TEXT } from 'shelf-core-ui/logic/machines'
import { METHOD_NOT_FOUND, RPC_PREFIX, isMissingMethod, makeRpcApi, toRpcShelfError } from '../src/rpc'

function recorder(result: unknown = { ok: true }) {
  const request = vi.fn(async (_method: string, _params: Record<string, unknown>, _fg: boolean) => result)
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
    expect(request.mock.calls).toEqual([
      [`${RPC_PREFIX}shelf`, {}, false],
      [`${RPC_PREFIX}shelf`, { since: 4 }, false],
      [`${RPC_PREFIX}history`, { name: 'pay' }, true],
      [`${RPC_PREFIX}history.rows`, { name: 'pay', terminal_id: 'abcd1234' }, true],
      [`${RPC_PREFIX}history.all`, {}, true],
      [`${RPC_PREFIX}prompt`, { terminal_id: 'abcd1234' }, true],
      [`${RPC_PREFIX}ask`, { name: 'pay', body: { message: 'hi', conductor_id: 'abcd1234' } }, true],
      [`${RPC_PREFIX}answer`, { terminal_id: 'abcd1234', body: { answer: 'y', expect_status: 'waiting_user_answer', prompt_token: 't' } }, true],
      [`${RPC_PREFIX}profiles`, {}, true],
      [`${RPC_PREFIX}start`, { body: { idempotency_key: 'k'.repeat(16), agent_profile: 'dev', working_directory: '/w' } }, true],
      [`${RPC_PREFIX}stop.plan`, { body: { scope: 'named', sessions: ['pay'] } }, true],
      [`${RPC_PREFIX}stop.execute`, { body: { plan_id: 'p', sessions: [] } }, true],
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
