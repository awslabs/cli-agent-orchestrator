import { describe, it, expect, vi } from 'vitest'
import { makeApi, toShelfError, messageOf, servedAt } from '../src/api'
import { resultUnknown } from '../src/rpc'
import { MACHINE_TEXT } from '../src/shared/machines'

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

  // pr-review F2 (round 22): Hermes Desktop ends a REST call after 30 s with a plain Error
  // ("Timed out connecting to Hermes backend after 30000ms", electron/api-transport.ts
  // withRequestDeadline), and a transport failure is the socket's own error. Neither carries the
  // backend's envelope, and the backend may still make that session (up to 32 s): not known
  describe('a REST Start that fails without the backend\'s envelope', () => {
    const START = { idempotency_key: 'k', agent_profile: 'dev', working_directory: '/w' }
    const failing = (e: unknown) => makeApi(vi.fn(() => Promise.reject(e)))

    it('is not known: a Desktop timeout, a transport error, a body that is not the envelope', async () => {
      for (const sent of [
        new Error("Error invoking remote method 'hermes:api': Error: Timed out connecting to Hermes backend after 30000ms"),
        new Error('socket hang up'), new Error('read ECONNRESET'), new Error('502: Bad Gateway'), 'raw',
      ]) {
        const e = await failing(sent).start(START).catch(x => x)
        expect(resultUnknown(e)).toBe(true)
        expect(messageOf(e)).toBe(MACHINE_TEXT.startUnknown)
      }
    })

    // Copilot 5070891777: Hermes's auth middleware answers a plain 401 before the plugin runs, and
    // an unknown route a plain 404: the request was refused, so the failure is known
    it('a plain HTTP 4xx (no envelope) is a known failure: Hermes refused it before the plugin ran', async () => {
      for (const sent of [
        new Error("Error invoking remote method 'hermes:api': Error: 401: Unauthorized"),
        new Error('404: {"detail":"Not Found"}'), new Error('403: Forbidden'),
      ]) {
        const e = await failing(sent).start(START).catch(x => x)
        expect(resultUnknown(e)).toBe(false)
        expect(e).toBe(sent)
      }
    })

    it('a backend error with its envelope stays a known failure; the backend\'s result_unknown stays its own', async () => {
      const refused = JSON.stringify({ error: { code: 'cao_error', message: 'CAO refused', retryable: false } })
      const e = await failing(new Error(`Error invoking remote method 'hermes:api': Error: 502: ${refused}`)).start(START).catch(x => x)
      expect(resultUnknown(e)).toBe(false)
      expect(toShelfError(e)).toMatchObject({ status: 502, code: 'cao_error', message: 'CAO refused' })
      const inBody = await makeApi(vi.fn(async () => ({ error: { code: 'cao_error', message: 'no', retryable: false } }))).start(START).catch(x => x)
      expect(toShelfError(inBody).code).toBe('cao_error')
      const unknown = JSON.stringify({ error: { code: 'result_unknown', message: 'CAO did not answer', retryable: false } })
      const u = await failing(new Error(`502: ${unknown}`)).start(START).catch(x => x)
      expect(messageOf(u)).toBe('CAO did not answer')
    })
  })

  // round 18b (Copilot 5065981858): the REST shelf route names the backend's clock as it answers
  // (`served_at`), for the page's Start anyway mark and nothing else. A write over REST stays
  // main's: its body as given, no `expires_at` (the RPC door's write clock is its own).
  describe('the backend\'s clock on a REST shelf answer', () => {
    const START = { idempotency_key: 'k', agent_profile: 'dev', working_directory: '/w' }

    it('is kept off the shelf and readable for the Start anyway mark (servedAt); the answer itself is not changed', async () => {
      const answer = { revision: 3, last_good_at: '2031-01-01T00:00:00Z', served_at: 1234 }
      const r = await makeApi(vi.fn(async () => answer)).shelf(null)
      expect(r).toEqual({ revision: 3, last_good_at: '2031-01-01T00:00:00Z' })
      expect(servedAt(r)).toBe(1234)
      expect(answer.served_at).toBe(1234)
      const stub = await makeApi(vi.fn(async () => ({ revision: 3, unchanged: true, served_at: 99 }))).shelf(3)
      expect(stub).toEqual({ revision: 3, unchanged: true })
      expect(servedAt(stub)).toBe(99)
    })

    it('an answer without it (main\'s backend) is the answer itself, with no clock; one that is not a time gives none', async () => {
      const main = { revision: 3 }
      const r = await makeApi(vi.fn(async () => main)).shelf(null)
      expect(r).toBe(main)
      expect(servedAt(r)).toBeNull()
      for (const bad of ['1234', null, Number.NaN, Infinity]) {
        const odd = await makeApi(vi.fn(async () => ({ revision: 3, served_at: bad }))).shelf(null)
        expect(odd).toEqual({ revision: 3 })
        expect(servedAt(odd)).toBeNull()
      }
      expect(servedAt(null)).toBeNull()
      expect(servedAt(7)).toBeNull()
    })

    it('a write after it is main\'s: the body as given, no expires_at', async () => {
      const calls: Array<{ path: string; method: string; body: unknown }> = []
      const rest = vi.fn(async (path: string, opts?: { method?: string; body?: unknown }) => {
        calls.push({ path, method: opts?.method || 'GET', body: opts?.body })
        return path === '/shelf' ? { revision: 3, served_at: 5_000_000 } : {}
      })
      const api = makeApi(rest)
      await api.shelf(null)
      const ask = { message: 'hi', conductor_id: 'c' }
      const answer = { answer: 'y', expect_status: 'waiting_user_answer' as const, prompt_token: 'p' }
      const plan = { scope: 'named' as const, sessions: ['pay'] }
      const stop = { plan_token: 't', sessions: [] }
      await api.start(START)
      await api.ask('pay', ask)
      await api.answer('t1', answer)
      await api.stopPlan(plan as never)
      await api.stopExecute(stop as never)
      expect(calls.slice(1).map(c => c.body)).toEqual([START, ask, answer, plan, stop])
      for (const c of calls.slice(1)) {
        expect(c.body).not.toHaveProperty('expires_at')
        expect(c.body).not.toHaveProperty('expect_profile')
      }
    })
  })
})
