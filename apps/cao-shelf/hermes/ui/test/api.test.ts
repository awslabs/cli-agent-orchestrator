import { describe, it, expect, vi } from 'vitest'
import { makeApi, toShelfError, messageOf } from '../src/api'
import { resultUnknown } from '../src/rpc'

describe('toShelfError', () => {
  it('extracts a shelf-core error envelope', () => {
    const raw = { error: { code: 'not_found', message: 'gone', retryable: false }, status: 404 }
    const e = toShelfError(raw)
    expect(e.code).toBe('not_found')
    expect(e.message).toBe('gone')
    expect(e.retryable).toBe(false)
    expect(e.status).toBe(404)
  })

  it('falls back to backend_unreachable for a plain Error', () => {
    const e = toShelfError(new Error('network'))
    expect(e.code).toBe('backend_unreachable')
    expect(e.message).toBe('network')
    expect(e.retryable).toBe(true)
  })

  it('handles null/undefined', () => {
    const e = toShelfError(null)
    expect(e.code).toBe('backend_unreachable')
    expect(e.retryable).toBe(true)
  })

  it('preserves detail from the error envelope', () => {
    const raw = { error: { code: 'not_waiting', message: 'idle', retryable: false, detail: { status: 'idle' } } }
    const e = toShelfError(raw)
    expect(e.detail).toEqual({ status: 'idle' })
  })
})

describe('messageOf', () => {
  it('extracts error.message from an envelope', () => {
    expect(messageOf({ error: { message: 'nope' } })).toBe('nope')
  })

  it('extracts .message from a plain error', () => {
    expect(messageOf(new Error('boom'))).toBe('boom')
  })

  it('stringifies other values', () => {
    expect(messageOf(42)).toBe('42')
  })
})

describe('makeApi', () => {
  function mockRest() {
    const calls: Array<{ path: string; method: string; body: unknown }> = []
    const rest = vi.fn((path: string, opts?: { method?: string; body?: unknown }) => {
      calls.push({ path, method: opts?.method || 'GET', body: opts?.body })
      return Promise.resolve({})
    })
    return { rest, calls }
  }

  it('shelf calls GET /shelf', async () => {
    const { rest, calls } = mockRest()
    const api = makeApi(rest)
    await api.shelf(null)
    expect(calls[0]).toEqual({ path: '/shelf', method: 'GET', body: undefined })
  })

  it('shelf with since appends a query parameter', async () => {
    const { rest, calls } = mockRest()
    const api = makeApi(rest)
    await api.shelf(5)
    expect(calls[0].path).toBe('/shelf?since=5')
  })

  it('ask sends POST with body', async () => {
    const { rest, calls } = mockRest()
    const api = makeApi(rest)
    await api.ask('test-session', { message: 'hello', conductor_id: 'c1' })
    expect(calls[0]).toEqual({
      path: '/sessions/test-session/ask',
      method: 'POST',
      body: { message: 'hello', conductor_id: 'c1' },
    })
  })

  it('answer sends POST with body', async () => {
    const { rest, calls } = mockRest()
    const api = makeApi(rest)
    await api.answer('t1', { answer: 'y', expect_status: 'waiting_user_answer', prompt_token: 'tok' })
    expect(calls[0]).toEqual({
      path: '/terminals/t1/answer',
      method: 'POST',
      body: { answer: 'y', expect_status: 'waiting_user_answer', prompt_token: 'tok' },
    })
  })

  it('start sends POST /sessions', async () => {
    const { rest, calls } = mockRest()
    const api = makeApi(rest)
    await api.start({ idempotency_key: 'k', agent_profile: 'dev', working_directory: '/tmp' })
    expect(calls[0].path).toBe('/sessions')
    expect(calls[0].method).toBe('POST')
  })

  it('stopPlan sends POST /stop/plan', async () => {
    const { rest, calls } = mockRest()
    const api = makeApi(rest)
    await api.stopPlan({ scope: 'named', sessions: ['s'] })
    expect(calls[0].path).toBe('/stop/plan')
  })

  it('stopExecute sends POST /stop/execute', async () => {
    const { rest, calls } = mockRest()
    const api = makeApi(rest)
    await api.stopExecute({ plan_id: 'p', sessions: [{ name: 's', last_active: 't' }] })
    expect(calls[0].path).toBe('/stop/execute')
  })

  it('profiles sends GET /profiles', async () => {
    const { rest, calls } = mockRest()
    const api = makeApi(rest)
    await api.profiles()
    expect(calls[0].path).toBe('/profiles')
  })

  it('prompt sends GET with encoded terminal id', async () => {
    const { rest, calls } = mockRest()
    const api = makeApi(rest)
    await api.prompt('a/b')
    expect(calls[0].path).toBe('/terminals/a%2Fb/prompt')
  })

  it('rejects when the response has an error envelope', async () => {
    const rest = vi.fn(() => Promise.resolve({ error: { code: 'not_found', message: 'gone' } }))
    const api = makeApi(rest)
    await expect(api.shelf(null)).rejects.toEqual({ error: { code: 'not_found', message: 'gone' } })
  })

  it('getConfig sends GET /config', async () => {
    const { rest, calls } = mockRest()
    const api = makeApi(rest)
    await api.getConfig()
    expect(calls[0].path).toBe('/config')
  })

  it('putConfig sends PUT /config', async () => {
    const { rest, calls } = mockRest()
    const api = makeApi(rest)
    await api.putConfig({ cao_url: 'http://127.0.0.1:9889' })
    expect(calls[0]).toEqual({
      path: '/config',
      method: 'PUT',
      body: { cao_url: 'http://127.0.0.1:9889' },
    })
  })

  it('history encodes session name', async () => {
    const { rest, calls } = mockRest()
    const api = makeApi(rest)
    await api.history('a b')
    expect(calls[0].path).toBe('/sessions/a%20b/history')
  })

  // Copilot 5064862672: Hermes Desktop throws an HTTP error as an Error whose message is
  // "<status>: <body>" (electron/api-transport.ts httpStatusError), and Electron IPC puts its own
  // prefix before it
  describe('a REST error from Hermes Desktop', () => {
    const body = JSON.stringify({ error: { code: 'result_unknown', message: 'not known', retryable: false } })
    const failing = (e: unknown) => makeApi(vi.fn(() => Promise.reject(e)))

    it('keeps the backend envelope of "<status>: <json>", so result_unknown survives', async () => {
      const e = await failing(new Error(`502: ${body}`)).start({ idempotency_key: 'k', agent_profile: 'dev', working_directory: '/w' }).catch(x => x)
      expect(resultUnknown(e)).toBe(true)
      expect(toShelfError(e)).toEqual({ status: 502, code: 'result_unknown', message: 'not known', retryable: false, detail: undefined })
    })

    it('reads the same envelope after the Electron IPC prefix, with its detail', async () => {
      const withDetail = JSON.stringify({ error: { code: 'not_waiting', message: 'idle', retryable: false, detail: { status: 'idle' } } })
      const e = await failing(new Error(`Error invoking remote method 'hermes:api': Error: 409: ${withDetail}`)).answer('t', { answer: 'y', expect_status: 'waiting_user_answer', prompt_token: 'p' }).catch(x => x)
      expect(toShelfError(e)).toEqual({ status: 409, code: 'not_waiting', message: 'idle', retryable: false, detail: { status: 'idle' } })
    })

    it('leaves a body that is not JSON, or not the envelope, a plain failure', async () => {
      for (const text of ['502: Bad Gateway', '502: <html>oops</html>', '502: {not json}', '502: {"error":"down"}', '502: {"error":{"code":1}}',
        '502: {"error":{"code":"result_unknown","message":"m","retryable":"no"}}', '502: {"error":{"code":"x","message":"m","retryable":false,"detail":[1]}}',
        `502: ${body} trailing`, 'timeout']) {
        const sent = new Error(text)
        const e = await failing(sent).ask('s', { message: 'hi', conductor_id: 'c' }).catch(x => x)
        expect(e).toBe(sent)
        expect(resultUnknown(e)).toBe(false)
        expect(toShelfError(e).code).toBe('backend_unreachable')
      }
      // a rejection that is not an Error is passed on as it is
      const raw = `502: ${body}`
      expect(await failing(raw).shelf(null).catch(x => x)).toBe(raw)
    })
  })
})
