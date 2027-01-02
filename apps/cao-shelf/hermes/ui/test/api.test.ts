import { describe, it, expect, vi } from 'vitest'
import { makeApi, restDeadline, toShelfError, messageOf, servedAt, startTimeoutMs, type RestOptions, OLDER_BACKEND_START_WAIT_SECONDS, START_TIMEOUT_MARGIN_SECONDS, START_WAIT_UNKNOWN_MESSAGE } from '../src/api'
import { resultUnknown } from '../src/rpc'
import { MACHINE_TEXT } from '../src/shared/machines'
import { START_WAIT, isWaitPath } from './startWait'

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

  /** A rest whose start-timeout lookup answers `lookup()`; every other call answers {}. */
  function startRest(lookup: () => Promise<unknown>) {
    const seen: Array<{ path: string; o?: RestOptions }> = []
    const rest = vi.fn((path: string, o?: RestOptions) => {
      seen.push({ path, o })
      if (path.includes('/start-timeout')) return lookup()
      return Promise.resolve({})
    })
    return { rest, seen, starts: () => seen.filter(c => c.path.split('?')[0] === '/sessions') }
  }

  it("start asks the profile's Start wait with the dialog's key, then sends POST /sessions", async () => {
    const { rest, seen } = startRest(() => Promise.resolve({ start_timeout_seconds: 445 }))
    const api = makeApi(rest)
    await api.start({ idempotency_key: 'k e/y', agent_profile: 'my dev', working_directory: '/tmp' })
    expect(seen.map(c => `${c.o?.method || 'GET'} ${c.path}`)).toEqual([
      'GET /profiles/my%20dev/start-timeout?idempotency_key=k%20e%2Fy',
      'POST /sessions?start_timeout_seconds=445',
    ])
  })

  it('Copilot 5097499269: the Start carries the wait the page was told; an older backend (no lookup) is sent none', async () => {
    for (const told of [445, 1275]) {
      const { rest, starts } = startRest(() => Promise.resolve({ start_timeout_seconds: told }))
      await makeApi(rest).start({ idempotency_key: 'k', agent_profile: 'dev', working_directory: '/tmp' })
      expect(starts().map(c => c.path)).toEqual([`/sessions?start_timeout_seconds=${told}`])
      expect(starts()[0].o?.timeoutMs).toBe((told + START_TIMEOUT_MARGIN_SECONDS) * 1000)
    }
    const { rest, starts } = startRest(() => Promise.reject(new Error('404: Not Found')))
    await makeApi(rest).start({ idempotency_key: 'k', agent_profile: 'dev', working_directory: '/tmp' })
    expect(starts().map(c => c.path)).toEqual(['/sessions'])
  })

  it('start waits longer than the backend: the reported wait plus the margin, and only the Start sets a timeout', async () => {
    // Copilot on #2048: the backend's Start with this key waits exactly the reported seconds
    // (Actions._start_wait), so page wait = backend wait + 15 s > backend wait.
    for (const backendWait of [445, 1275, 3615]) {
      const { rest, seen, starts } = startRest(() => Promise.resolve({ start_timeout_seconds: backendWait }))
      const api = makeApi(rest)
      await api.start({ idempotency_key: 'k', agent_profile: 'dev', working_directory: '/tmp' })
      const pageWaitMs = starts()[0].o?.timeoutMs ?? 0
      expect(pageWaitMs).toBe((backendWait + START_TIMEOUT_MARGIN_SECONDS) * 1000)
      expect(pageWaitMs).toBeGreaterThan(backendWait * 1000)
      expect(seen.filter(c => c.path.split('?')[0] !== '/sessions').map(c => c.o?.timeoutMs).filter(t => t !== undefined)).toEqual([])
    }
    // /profiles no longer sizes a Start: its server-wide number is ignored
    const { rest, starts } = startRest(() => Promise.resolve({ start_timeout_seconds: 1275 }))
    const api = makeApi(rest)
    await api.profiles()
    await api.start({ idempotency_key: 'k', agent_profile: 'slow', working_directory: '/tmp' })
    expect(starts()[0].o?.timeoutMs).toBe((1275 + START_TIMEOUT_MARGIN_SECONDS) * 1000)
  })

  it('Copilot 5109518054: a REST stop plan and stop get the budget for their sessions, not the host default', async () => {
    const seen: Array<{ path: string; o?: RestOptions }> = []
    const api = makeApi(vi.fn((path: string, o?: RestOptions) => { seen.push({ path, o }); return Promise.resolve({}) }))
    const item = (name: string) => ({ name, terminal_ids: [] })
    await api.stopPlan({ scope: 'stale' })
    await api.stopPlan({ scope: 'named', sessions: ['a', 'b'] })
    await api.stopExecute({ plan_id: 'p', sessions: Array.from({ length: 8 }, (_, i) => item(`s${i}`)) } as never)
    // one read of 2 + 10 s per session and 15 s; a stop: 30 s for another stop, then a read and a
    // delete per session. 16 two-second reads or 8 read/delete pairs are past the host's 30 s.
    expect(seen.map(c => c.o?.timeoutMs)).toEqual([25 * 12000 + 15000, 2 * 12000 + 15000, 30000 + 8 * 2 * 12000 + 15000])
  })

  it('Copilot 5109518054: a REST stop with no answer may have stopped: result_unknown, no second press', async () => {
    const stop = (e: unknown) => makeApi(vi.fn(() => Promise.reject(e))).stopExecute({ plan_id: 'p', sessions: [] } as never).catch(x => x)
    const unanswered = await stop(new Error('Request timed out after 30000ms'))
    expect(resultUnknown(unanswered)).toBe(true)
    expect(toShelfError(unanswered).message).toBe(MACHINE_TEXT.stopUnknown)
    // the backend's own answer, or a 4xx before the plugin ran, is a known failure
    const answered = await stop(new Error(`409: ${JSON.stringify({ error: { code: 'plan_expired', message: 'expired', retryable: false } })}`))
    expect(resultUnknown(answered)).toBe(false)
    expect(toShelfError(answered).code).toBe('plan_expired')
    expect(resultUnknown(await stop(new Error('401: Unauthorized')))).toBe(false)
  })

  it('a failed wait lookup is the Start error, and no Start is sent', async () => {
    // Copilot on #2048: never a shorter server-only wait when the profile's own could not be read
    const failed = { status: 504, error: { code: 'cao_timeout', message: 'CAO did not answer in time', retryable: true } }
    const cases: Array<[() => Promise<unknown>, string, boolean]> = [
      [() => Promise.reject(failed), 'CAO did not answer in time', true],
      [() => Promise.resolve({ error: { code: 'cao_error', message: 'CAO refused the request', retryable: false } }), 'CAO refused the request', false],
      [() => Promise.reject(new Error('network')), 'network', true],
      [() => Promise.resolve({ start_timeout_seconds: 'later' }), START_WAIT_UNKNOWN_MESSAGE, true],
      [() => Promise.resolve({}), START_WAIT_UNKNOWN_MESSAGE, true],
      [() => Promise.resolve({ start_timeout_seconds: 0 }), START_WAIT_UNKNOWN_MESSAGE, true],
      [() => Promise.resolve(null), START_WAIT_UNKNOWN_MESSAGE, true],
    ]
    for (const [lookup, message, retryable] of cases) {
      const { rest, starts } = startRest(lookup)
      const api = makeApi(rest)
      const err = await api.start({ idempotency_key: 'k', agent_profile: 'dev', working_directory: '/tmp' }).then(
        () => null,
        e => toShelfError(e),
      )
      expect(err?.message).toBe(message)
      expect(err?.retryable).toBe(retryable)
      expect(starts()).toEqual([])
    }
  })

  it('pr-review F1 on c2aa71df: a backend without the lookup route gets its Start, with its fixed wait', async () => {
    // Hermes's own 404 (FastAPI's body, no backend envelope): the route is not there
    const { rest, starts } = startRest(() => Promise.reject(new Error('404: {"detail":"Not Found"}')))
    const api = makeApi(rest)
    await api.start({ idempotency_key: 'k', agent_profile: 'dev', working_directory: '/tmp' })
    expect(starts()).toHaveLength(1)
    expect(starts()[0].o?.timeoutMs).toBe(startTimeoutMs(OLDER_BACKEND_START_WAIT_SECONDS))
    // the backend's own 404 carries its envelope: that refusal is the Start error, nothing sent
    const envelope = '404: {"error":{"code":"not_found","message":"no profile dev","retryable":false}}'
    const refused = startRest(() => Promise.reject(new Error(envelope)))
    const err = await makeApi(refused.rest)
      .start({ idempotency_key: 'k', agent_profile: 'dev', working_directory: '/tmp' })
      .then(() => null, e => toShelfError(e))
    expect(err?.code).toBe('not_found')
    expect(refused.starts()).toEqual([])
  })

  it('startTimeoutMs adds the margin', () => {
    expect(startTimeoutMs(100)).toBe((100 + START_TIMEOUT_MARGIN_SECONDS) * 1000)
    expect(startTimeoutMs(0.5)).toBe(15500)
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
    // the Start's wait lookup answers; the Start itself fails with `e`
    const failingStart = (e: unknown) => makeApi(vi.fn((path: string) => (isWaitPath(path) ? Promise.resolve(START_WAIT) : Promise.reject(e))))

    it('keeps the backend envelope of "<status>: <json>", so result_unknown survives', async () => {
      const e = await failingStart(new Error(`502: ${body}`)).start({ idempotency_key: 'k', agent_profile: 'dev', working_directory: '/w' }).catch(x => x)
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
    // the Start's wait lookup answers; the Start itself fails with `e`
    const failing = (e: unknown) => makeApi(vi.fn((path: string) => (isWaitPath(path) ? Promise.resolve(START_WAIT) : Promise.reject(e))))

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

    // #2048: the lookup before the Start failed the same way: no Start was sent, so it is known
    it('the same failure of the wait lookup is known: the Start was not sent', async () => {
      const sent = new Error("Error invoking remote method 'hermes:api': Error: Timed out connecting to Hermes backend after 30000ms")
      const rest = vi.fn(() => Promise.reject(sent))
      const e = await makeApi(rest).start(START).catch(x => x)
      expect(e).toBe(sent)
      expect(resultUnknown(e)).toBe(false)
      expect(rest).toHaveBeenCalledTimes(1)
      expect((rest.mock.calls[0] as unknown[])[0]).toBe('/profiles/dev/start-timeout?idempotency_key=k')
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
      const inBody = await makeApi(vi.fn(async (path: string) => (isWaitPath(path) ? START_WAIT : { error: { code: 'cao_error', message: 'no', retryable: false } }))).start(START).catch(x => x)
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
        if (isWaitPath(path)) return START_WAIT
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
      // the Start's wait lookup is a GET with no body
      const writes = calls.slice(1).filter(c => !isWaitPath(c.path))
      expect(calls.slice(1).filter(c => isWaitPath(c.path)).map(c => [c.method, c.body])).toEqual([['GET', undefined]])
      expect(writes.map(c => c.body)).toEqual([START, ask, answer, plan, stop])
      for (const c of writes) {
        expect(c.body).not.toHaveProperty('expires_at')
        expect(c.body).not.toHaveProperty('expect_profile')
      }
    })
  })
})

// Copilot on f4a3beec
describe('makeApi with a gate', () => {
  const START = { idempotency_key: 'k', agent_profile: 'dev', working_directory: '/w' }

  it('the route is asked again right before the Start POST: moved after the wait lookup, nothing is sent and it is a known failure', async () => {
    let here = true
    const rest = vi.fn(async (path: string) => {
      if (isWaitPath(path)) {
        here = false // the focus moves to another machine while the lookup is pending
        return START_WAIT
      }
      return { session: 'x', conductor_id: 'c' }
    })
    const api = makeApi(rest, () => (here ? null : MACHINE_TEXT.routeMoved))
    const e = await api.start({ ...START }).catch(x => x)
    expect(e.message).toBe(MACHINE_TEXT.routeMoved)
    expect(resultUnknown(e)).toBe(false)
    expect(rest).toHaveBeenCalledTimes(1)
    expect(rest.mock.calls[0][0]).toContain('/start-timeout')
  })

  it('a refused gate sends no request of any kind; an open one sends each', async () => {
    const rest = vi.fn(async () => ({ sessions: [] }))
    let why: string | null = 'moved'
    const api = makeApi(rest, () => why)
    await expect(api.stopPlan({ scope: 'stale' })).rejects.toThrow('moved')
    await expect(api.shelf(null)).rejects.toThrow('moved')
    expect(rest).not.toHaveBeenCalled()
    why = null
    await api.stopPlan({ scope: 'stale' })
    expect(rest).toHaveBeenCalledTimes(1)
  })

  it('a REST Start records its deadline at the POST send, with the wait it was sent with', async () => {
    let clock = 100
    const spy = vi.spyOn(performance, 'now').mockImplementation(() => clock)
    try {
      const rest = vi.fn(async (path: string) => {
        if (isWaitPath(path)) {
          clock = 5100
          return { start_timeout_seconds: 445 }
        }
        throw new Error('socket hang up')
      })
      const body = { ...START }
      expect(restDeadline(body)).toBeUndefined()
      await makeApi(rest).start(body).catch(() => null)
      expect(restDeadline(body)).toBe(5100 + startTimeoutMs(445))
      // an answer of its backend (its own result_unknown too) means it is done: no deadline
      const answered = { ...START }
      const envelope = { error: { code: 'result_unknown', message: 'x', retryable: false } }
      await makeApi(vi.fn(async (path: string) => {
        if (isWaitPath(path)) return { start_timeout_seconds: 445 }
        throw new Error(`502: ${JSON.stringify(envelope)}`)
      })).start(answered).catch(() => null)
      expect(restDeadline(answered)).toBeUndefined()
    } finally {
      spy.mockRestore()
    }
  })
})
