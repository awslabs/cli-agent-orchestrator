// Page tests for desktop/plugin.js: the page is rendered in jsdom with React (the version of the
// Hermes desktop app) against a scripted plugin API, and each test drives it as a user would.
//
//   cd apps/cao-shelf/hermes/tests/page && npm ci && npm test
import assert from 'node:assert/strict'
import { register } from 'node:module'
import { afterEach, beforeEach, test } from 'node:test'
import { JSDOM } from 'jsdom'
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'

register('./hooks.mjs', import.meta.url)

// an http origin, so the page's localStorage (the tier choice) works as in the desktop app
const dom = new JSDOM('<!doctype html><div id="root"></div>', { pretendToBeVisual: true, url: 'http://localhost/' })
globalThis.window = dom.window
globalThis.document = dom.window.document
Object.defineProperty(globalThis, 'localStorage', { value: dom.window.localStorage, configurable: true })
globalThis.IS_REACT_ACT_ENVIRONMENT = true

// the page's monotonic clock (performance.now), which a test moves on (`monoLater`); never back
const realPerf = performance.now.bind(performance)
let monoSkew = 0
performance.now = () => realPerf() + monoSkew
const monoLater = ms => { monoSkew += ms }
// the backend's wall clock (ms), which moves on with the page's (`monoLater`)
const backendNow = () => Date.now() + monoSkew
// the backend's ISO time, as tiering._iso writes it (whole seconds)
const isoSeconds = ms => new Date(ms).toISOString().replace(/\.\d{3}Z$/, 'Z')

const { act } = await import('react')
const { createRoot } = await import('react-dom/client')
const plugin = (await import('../../desktop/plugin.js')).default

// ------------------------------------------------------------------------------------ harness
let root = null
let ticks = []
let calls = []

async function flush() {
  await act(() => new Promise(resolve => setTimeout(resolve, 0)))
}

/** Render the page. `routes` maps "METHOD /path" to a handler returning the response body,
 *  or throwing to stand for a failed request. Each shelf answer names the backend's clock as this
 *  branch's REST route does (`served_at`, ms), or, with `clock: false`, does not (`main`'s
 *  backend). */
async function mount(routes, { clock = true } = {}) {
  ticks = []
  calls = []
  let page = null
  const stamp = (path, method, r) =>
    (clock && method === 'GET' && path.startsWith('/shelf') && r && typeof r === 'object' ? { ...r, served_at: backendNow() } : r)
  plugin.register({
    rest: (path, opts = {}) => {
      // a write is recorded by its route; its query (a Start's told wait) is kept as `query`
      const [route, query] = (opts.method || 'GET') === 'GET' ? [path, undefined] : path.split('?')
      calls.push({ path: route, query, method: opts.method || 'GET', body: opts.body, timeoutMs: opts.timeoutMs })
      // the shelf poll sends ?since=<revision>; a route is keyed by its path without the query.
      // A Start asks its wait first; unless a test routes it, it is the backend's 445 s.
      const routeKey = `${opts.method || 'GET'} ${path.split('?')[0]}`
      const handler =
        routes[routeKey] ??
        (/^GET \/profiles\/[^/]+\/start-timeout$/.test(routeKey) ? () => ({ start_timeout_seconds: 445 }) : undefined)
      if (!handler) return Promise.reject(new Error(`no route ${path}`))
      try {
        return Promise.resolve(handler(opts.body)).then(r => stamp(path, opts.method || 'GET', r))
      } catch (err) {
        return Promise.reject(err)
      }
    },
    setInterval: (fn, ms) => {
      const entry = { fn, ms, stops: 0 }
      ticks.push(entry)
      return () => { entry.stops++ }
    },
    register: contribution => {
      if (contribution.render) page = contribution.render
    }
  })
  document.body.innerHTML = '<div id="root"></div>'
  root = createRoot(document.getElementById('root'))
  await act(async () => root.render(page()))
  await flush()
}

async function tick(ms) {
  for (const t of ticks.filter(t => t.ms === ms)) await act(async () => t.fn())
  await flush()
}

const text = () => document.body.textContent
const button = label => [...document.querySelectorAll('button')].find(b => b.textContent === label)
const input = placeholder => document.querySelector(`input[placeholder="${placeholder}"]`)
/** The control a visible <label> names, by the label's exact text. */
const field = label => {
  const l = [...document.querySelectorAll('label')].find(x => x.textContent.trim() === label)
  assert.ok(l, `a label "${label}" exists`)
  return document.getElementById(l.htmlFor)
}
const dialog = () => document.querySelector('[role=dialog]')
const sent = path => calls.filter(c => c.path === path && c.method !== 'GET')

async function click(el) {
  assert.ok(el, 'element to click exists')
  await act(async () => el.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })))
  await flush()
}

async function type(el, value) {
  assert.ok(el, 'input exists')
  const setter = Object.getOwnPropertyDescriptor(dom.window.HTMLInputElement.prototype, 'value').set
  await act(async () => {
    setter.call(el, value)
    el.dispatchEvent(new dom.window.Event('input', { bubbles: true }))
  })
  await flush()
}

const UP = { reachable: true, base_url: 'http://127.0.0.1:9889', version: '2.x' }
const DOWN = { reachable: false, base_url: 'http://127.0.0.1:9889', error: { message: 'connection refused' } }
const READ_AT = '2026-12-14T00:00:00Z'

// The backend's asks: one per terminal waiting for an answer or in error (tiering.py).
const asksOf = s =>
  [s.conductor, ...s.helpers]
    .filter(t => t && (t.status === 'waiting_user_answer' || t.status === 'error'))
    .map(t => ({ terminal_id: t.id, label: t.label, status: t.status, since: t.last_active ?? '', since_is_approximate: true }))

function shelf(cao, sessions, { stale = false, lastGood = cao.reachable ? READ_AT : null } = {}) {
  sessions = sessions.map(s => ({ asks: asksOf(s), ...s }))
  return {
    revision: 1,
    cao,
    sessions,
    stale_snapshot: stale,
    last_good_at: lastGood,
    counts: { sessions: sessions.length, hidden_sessions: 0, by_tier: { needs_you: 0, live: sessions.length, parked: 0, stale: 0 } },
    // the backend always sends the thresholds (shelf.schema.json); the tier labels read stale_hours
    thresholds: { stale_hours: 24 }
  }
}

function session(name, extra = {}) {
  const helpers = (extra.helpers || []).map(h => ({ role: 'helper', caller_id: `c-${name}`, last_active: READ_AT, ...h }))
  return {
    name,
    tier: 'live',
    tier_reason: 'processing',
    poll_class: 'hot',
    conductor_missing: false,
    in_flight: null,
    conductor: { id: `c-${name}`, label: 'conductor', status: 'processing', profile: 'dev', role: 'conductor', caller_id: null, last_active: READ_AT },
    ...extra,
    helpers
  }
}

beforeEach(() => {
  root = null
  localStorage.clear()
})

afterEach(async () => {
  if (root) await act(async () => root.unmount())
})

// ----------------------------------------------------------------------------- CAO down states
const CANNOT_REACH = 'Cannot reach CAO.|Cannot reach CAO at http://127.0.0.1:9889. Start it with cao-server, or change the address in Settings.'

test('CAO down and never read: says CAO cannot be reached, not "No CAO sessions", actions off', async () => {
  await mount({ 'GET /shelf': () => shelf(DOWN, []) })
  assert.ok(text().includes(CANNOT_REACH))
  assert.ok(!text().includes('No CAO sessions'))
  assert.ok(button('Open Settings'), 'the empty state holds its action')
  assert.equal(button('Start session').disabled, true)
})

test('CAO down since startup, shelf marked stale by the poller: still "not reachable", no last-read banner', async () => {
  // Poller._fail marks the empty first-failure shelf stale on the next failure; last_good_at stays null.
  await mount({ 'GET /shelf': () => shelf(DOWN, [], { stale: true, lastGood: null }) })
  assert.ok(text().includes(CANNOT_REACH))
  assert.ok(!text().includes('No CAO sessions'))
  assert.ok(!text().includes('Showing the last snapshot'))
})

test('CAO down with an earlier read: the cards stay, every action is off', async () => {
  await mount({ 'GET /shelf': () => shelf(DOWN, [session('pay')], { stale: true, lastGood: READ_AT }) })
  const banner = document.getElementById('cs-reason')
  assert.ok(banner, 'one banner says why')
  assert.ok(banner.textContent.startsWith('CAO is not reachable at http://127.0.0.1:9889.Showing the last snapshot, '))
  assert.ok(banner.textContent.endsWith(' old. Actions are off until CAO answers.'))
  assert.ok(!text().includes('connection refused'), 'the raw error is not the text')
  assert.ok(card('pay'))
  for (const label of ['Start session', 'Stop...', 'Ask', 'Clean up stale (0)...']) {
    assert.equal(button(label).disabled, true, `${label} is off`)
    assert.equal(button(label).title, 'CAO is not reachable.', `${label} says why`)
    assert.equal(button(label).getAttribute('aria-describedby'), 'cs-reason', `${label} points at the banner`)
  }
})

test('CAO up with no sessions: the empty state holds the one Start session', async () => {
  await mount({ 'GET /shelf': () => shelf(UP, []) })
  assert.ok(text().includes('No CAO sessions yet.|Start one and it shows up here as a card.'))
  const starts = [...document.querySelectorAll('button')].filter(b => b.textContent === 'Start session')
  assert.equal(starts.length, 1, 'no second Start session in the header')
  assert.equal(starts[0].disabled, false)
})

// ------------------------------------------------------------------------------- session card
test('more than five helpers: five chips, and "+2" opens the details with every terminal', async () => {
  const helpers = Array.from({ length: 7 }, (_, i) => ({ id: `h${i}`, label: `helper-${i}`, status: 'idle', orphan: i === 6 }))
  await mount({ 'GET /shelf': () => shelf(UP, [session('pay', { helpers })]) })
  const chips = card('pay').querySelectorAll('ul[aria-label="helpers of pay"] li.cs-chip')
  assert.equal(chips.length, 5)
  assert.ok(!card('pay').querySelector('ul.cs-chips').textContent.includes('helper-5'))
  const more = button('+2')
  assert.equal(more.getAttribute('aria-label'), '2 more helpers, show details')
  assert.equal(card('pay').querySelector('table'), null)
  await click(more)
  const ids = [...card('pay').querySelectorAll('table tbody tr td:first-child')].map(td => td.textContent)
  assert.deepEqual(ids, ['c-pay', 'h0', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'])
  assert.ok(text().includes('helper-6: caller no longer exists'), 'the orphan note')
})

test('a helper with an empty label shows "helper <first 4 of id>"', async () => {
  const helpers = [{ id: 'abcdef99', label: '', status: 'idle', orphan: false }]
  await mount({ 'GET /shelf': () => shelf(UP, [session('pay', { helpers })]) })
  assert.ok(text().includes('helper abcd'), 'empty label falls back to id prefix')
})

test('ask: each delivery code is shown in words', async () => {
  // the shared sentences (shelf-core/ui/logic/answers.ts), as Kiro Crew shows them
  const words = {
    delivered: 'Message delivered to the conductor of pay.',
    pending: 'Message queued: the conductor of pay is busy and CAO will deliver it when it is idle.',
    failed: 'CAO could not deliver the message to the conductor of pay.',
    unknown: 'CAO accepted the message for pay; its delivery could not be confirmed.',
    something_new: 'CAO accepted the message for pay; its delivery could not be confirmed.'
  }
  for (const [delivery, said] of Object.entries(words)) {
    await mount({
      'GET /shelf': () => shelf(UP, [session('pay')]),
      'POST /sessions/pay/ask': () => ({ delivery })
    })
    await click(button('Ask'))
    await type(input('Ask the conductor...'), 'status?')
    await click(button('Send'))
    assert.deepEqual(sent('/sessions/pay/ask')[0].body, { message: 'status?', conductor_id: 'c-pay' })
    assert.ok(card('pay').querySelector('[role=status]').textContent === said, `${delivery} -> ${said} on the card`)
    await act(async () => root.unmount())
    root = null
  }
})

// ----------------------------------------------------------------------------------------- stop
test('stopping a working session needs the acknowledgement, then sends acknowledge_working', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, [session('pay')]),
    'POST /stop/plan': () => ({ plan_id: 'p1', sessions: [{ name: 'pay', last_active: 't', working: true, terminals: [] }] }),
    'POST /stop/execute': () => ({ results: [{ name: 'pay', outcome: 'stopped' }] })
  })
  await click(button('Stop...'))
  assert.deepEqual(sent('/stop/plan')[0].body, { scope: 'named', sessions: ['pay'] }, 'the list is made in the dialog')
  assert.ok(dialog().textContent.includes('Heads up:pay is working or waiting for you right now. Stopping it throws that work away.'))
  assert.equal(button('Stop 0 sessions (0 terminals)').disabled, true, 'nothing is ticked at first')
  await click(dialog().querySelector('ul.cs-list input[type=checkbox]'))
  assert.equal(button('Stop 1 session (0 terminals)').disabled, true, 'working: the acknowledgement is asked first')
  await click(button('Stop 1 session (0 terminals)'))
  assert.equal(sent('/stop/execute').length, 0, 'nothing is sent before the tick')
  await click(dialog().querySelector('[data-testid=ack]'))
  assert.equal(button('Stop 1 session (0 terminals)').disabled, false)
  await click(button('Stop 1 session (0 terminals)'))
  assert.equal(sent('/stop/execute')[0].body.sessions[0].acknowledge_working, true)
  assert.equal(dialog().querySelector('ul[aria-label=Results]').textContent, 'pay: stopped')
  await click(button('Done'))
  assert.equal(dialog(), null)
})

test('stopping an idle session: no acknowledgement asked or sent', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, [session('idle1')]),
    'POST /stop/plan': () => ({ plan_id: 'p2', sessions: [{ name: 'idle1', last_active: 't', working: false, terminals: [] }] }),
    'POST /stop/execute': () => ({ results: [{ name: 'idle1', outcome: 'stopped' }] })
  })
  await click(button('Stop...'))
  await click(dialog().querySelector('ul.cs-list input[type=checkbox]'))
  assert.equal(dialog().querySelector('[data-testid=ack]'), null)
  assert.ok(!dialog().textContent.includes('Heads up'))
  await click(button('Stop 1 session (0 terminals)'))
  assert.ok(!('acknowledge_working' in sent('/stop/execute')[0].body.sessions[0]))
})

test('a skipped stop shows the outcome in words and the reason; a missing result is "not confirmed"', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, [session('chg')]),
    'POST /stop/plan': () => ({ plan_id: 'p3', sessions: [{ name: 'chg', last_active: 't', working: false, terminals: [] }] }),
    'POST /stop/execute': () => ({ results: [{ name: 'chg', outcome: 'skipped_changed', message: 'last_active moved' }] })
  })
  await click(button('Stop...'))
  await click(dialog().querySelector('ul.cs-list input[type=checkbox]'))
  await click(button('Stop 1 session (0 terminals)'))
  assert.ok(text().includes('chg: skipped, it changed since the list was made (last_active moved)'))
  await act(async () => root.unmount())

  await mount({
    'GET /shelf': () => shelf(UP, [session('nr')]),
    'POST /stop/plan': () => ({ plan_id: 'p4', sessions: [{ name: 'nr', last_active: 't', working: false, terminals: [] }] }),
    'POST /stop/execute': () => ({ results: [] })
  })
  await click(button('Stop...'))
  await click(dialog().querySelector('ul.cs-list input[type=checkbox]'))
  await click(button('Stop 1 session (0 terminals)'))
  assert.ok(text().includes('nr: not confirmed'))
  assert.ok(!text().includes('nr: done'))
})

// ---------------------------------------------------------------------------------------- start
test('start: the notice names the session CAO started', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
    'POST /sessions': () => ({ session: 'cao-quiet-otter', conductor_id: 'c1' })
  })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await click(button('Start'))
  assert.equal(sent('/sessions')[0].body.working_directory, '/tmp/x')
  assert.equal(dialog(), null, 'the dialog closes')
  assert.ok(document.querySelector('[data-testid=live-region]').textContent.includes('Session cao-quiet-otter started'))
})

test('start: the Start waits the backend Start time plus 15 s, and only the Start sets a timeout', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }], start_timeout_seconds: 445 }),
    'POST /sessions': () => ({ session: 's1', conductor_id: 'c1' })
  })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await click(button('Start'))
  assert.equal(sent('/sessions')[0].timeoutMs, 460000)
  assert.deepEqual(calls.filter(c => c.path !== '/sessions').map(c => c.timeoutMs).filter(t => t !== undefined), [])
})

test("start: the wait is asked with the dialog's key right before each Start, and the Start waits it plus 15 s", async () => {
  // Copilot on #2048: the backend's Start with that key waits exactly what it reported, so the
  // page (15 s longer) never gives up while the backend is still waiting for CAO
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }], start_timeout_seconds: 445 }),
    'GET /profiles/dev/start-timeout': () => ({ start_timeout_seconds: 1275 }),
    'POST /sessions': () => ({ session: 's1', conductor_id: 'c1' })
  })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await click(button('Start'))
  const lookups = calls.filter(c => c.path.startsWith('/profiles/'))
  const key = sent('/sessions')[0].body.idempotency_key
  assert.deepEqual(lookups.map(c => c.path), [`/profiles/dev/start-timeout?idempotency_key=${encodeURIComponent(key)}`])
  assert.ok(calls.indexOf(lookups[0]) < calls.indexOf(sent('/sessions')[0]), 'the lookup comes first')
  assert.equal(sent('/sessions')[0].timeoutMs, (1275 + 15) * 1000)
  // Copilot 5097499269: the wait it was told goes with the Start, for a backend that lost the lookup
  assert.equal(sent('/sessions')[0].query, 'start_timeout_seconds=1275')
})

test('start: one click on Start sends one wait lookup and one Start (Copilot 5116296635)', async () => {
  // the Start button is the form's submit button, with no onClick of its own: a click submits the
  // form once; a submit from Enter in the same tick sends nothing more
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
    'POST /sessions': () => new Promise(() => {})
  })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  const start = button('Start')
  assert.equal(start.type, 'submit')
  assert.equal(start.form, dialog().querySelector('form'), 'the Start button submits the dialog form')
  await act(async () => {
    start.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
    start.form.dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true }))
  })
  await flush()
  assert.equal(calls.filter(c => c.path.startsWith('/profiles/dev/start-timeout')).length, 1, 'one wait lookup')
  assert.equal(sent('/sessions').length, 1, 'one Start')
  assert.equal(button('Cancel').type, 'button')
})

test('start: a wait lookup that fails sends no Start and shows its error in the dialog, ready to retry', async () => {
  // Copilot on #2048: a transient lookup failure must not leave the page with a shorter wait
  let lookups = 0
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }], start_timeout_seconds: 445 }),
    'GET /profiles/dev/start-timeout': () => {
      lookups++
      if (lookups === 1) throw { status: 504, error: { code: 'cao_timeout', message: 'CAO did not answer in time', retryable: true } }
      return { start_timeout_seconds: 1275 }
    },
    'POST /sessions': () => ({ session: 's1', conductor_id: 'c1' })
  })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await click(button('Start'))
  assert.equal(sent('/sessions').length, 0, 'no Start is sent')
  assert.ok(dialog(), 'the dialog stays')
  assert.ok(dialog().querySelector('[role=alert]').textContent.includes('CAO did not answer in time'))
  assert.equal(field('Working directory (required)').value, '/tmp/x', 'what was typed is kept')
  await click(button('Start'))
  assert.equal(sent('/sessions').length, 1)
  assert.equal(sent('/sessions')[0].timeoutMs, (1275 + 15) * 1000)
  assert.equal(dialog(), null, 'the dialog closes once the Start answers')
})

test('start: a wait lookup without a number sends no Start', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
    'GET /profiles/dev/start-timeout': () => ({ start_timeout_seconds: 'soon' }),
    'POST /sessions': () => ({ session: 's1', conductor_id: 'c1' })
  })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await click(button('Start'))
  assert.equal(sent('/sessions').length, 0)
  assert.ok(dialog().querySelector('[role=alert]').textContent.includes('did not say how long a Start may take'))
})

test('start: a Start whose CAO wait ran out (502 result_unknown, still_starting) closes the dialog, says to check the shelf and holds Start', async () => {
  // pr-review F1 on ac663a69: the Hermes backend's real answer (result_unknown is on, so it comes
  // before cao_timeout in actions.py; test_hermes_api.py
  // test_a_start_cao_did_not_answer_is_result_unknown_still_starting), not a 504 cao_timeout
  const said = 'CAO did not answer, so it is not known whether the session started. Check the shelf before you start it again.'
  const answer = { error: { code: 'result_unknown', message: said, retryable: false, detail: { reason: 'still_starting' } } }
  await mount({
    'GET /shelf': () => ({ ...shelf(UP, []), snapshot_age_seconds: 0 }),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }], start_timeout_seconds: 445 }),
    // Hermes Desktop's REST failure: an Error of "<status>: <body>" (api-transport.ts httpStatusError)
    'POST /sessions': () => { throw new Error(`502: ${JSON.stringify(answer)}`) }
  })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await click(button('Start'))
  assert.equal(sent('/sessions').length, 1)
  assert.equal(dialog(), null, 'the dialog closes: the Start is not sent again with its key')
  assert.ok(text().includes(said), text())
  assert.equal(button('Start session').disabled, true, 'Start is held while the outcome is not known')
  assert.ok(button('Start session').title.includes('Start is off on this machine'), button('Start session').title)
  assert.ok(!text().includes('Try again'))
  assert.ok(!text().includes('CAO is still starting the session'), 'the shelf-core cao_timeout text is not what Hermes shows')
})

test('start: while a Start is pending, Cancel and Escape do not close the dialog', async () => {
  // Copilot on #2048: closing does not stop the Start, and a dialog opened again has a new
  // idempotency key, so a second Start would make a second session.
  let finish = null
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }], start_timeout_seconds: 445 }),
    'POST /sessions': () => new Promise(resolve => { finish = resolve })
  })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await click(button('Start'))
  assert.ok(button('Starting...'))
  assert.equal(button('Cancel').disabled, true)
  await click(button('Cancel'))
  assert.ok(dialog(), 'Cancel does not close a pending Start')
  await key(field('Working directory (required)'), 'Escape')
  assert.ok(dialog(), 'Escape does not close a pending Start')
  await act(async () => finish({ session: 's1', conductor_id: 'c1' }))
  await flush()
  assert.equal(dialog(), null, 'the dialog closes once the Start answers')
  assert.equal(sent('/sessions').length, 1)
})

// --------------------------------------------------------------------------------------- answer
/** Open the prompt tail of the answer box, when it is closed. */
async function showPrompt() {
  const b = button('Show prompt')
  if (b) await click(b)
}

function waitingShelf(lastActive = 't1') {
  const waiter = { id: 'w1', label: 'helper-a', status: 'waiting_user_answer', last_active: lastActive }
  return shelf(UP, [session('ap', { helpers: [waiter] })])
}

// Shaped like cao_shelf's token ("<status_generation>:<32 hex>"). The backend hashes CAO's whole
// output; this model hashes the tail it serves, which is all the page sees. A test sets state.gen
// to model a prompt CAO earned again at a later generation, and state.token = null for a prompt
// with no readable text.
const tokenOf = state =>
  state.token !== undefined
    ? state.token
    : `${state.gen ?? 1}:${createHash('sha256').update(JSON.stringify(state.tail)).digest('hex').slice(0, 32)}`

function promptRoute(state) {
  return () => {
    if (state.fail) throw new Error('CAO timed out')
    return {
      terminal_id: 'w1',
      status: 'waiting_user_answer',
      tail: state.tail,
      suggested: state.suggested || [],
      prompt_token: tokenOf(state),
      // the Hermes backend's fields (option screen_prompts), when the test gives them
      ...(state.question !== undefined ? { question: state.question } : {}),
      ...(state.answer_in_terminal !== undefined ? { answer_in_terminal: state.answer_in_terminal } : {})
    }
  }
}

test('suggested answers ({label, send}) render by label, are marked as sending at once, and send `send`', async () => {
  const state = { tail: ['Running tool: rm -rf build', 'Allow? [y/n]'], suggested: [{ label: 'Approve', send: 'y' }, { label: 'Deny', send: 'n' }] }
  await mount({
    'GET /shelf': () => waitingShelf(),
    'GET /terminals/w1/prompt': promptRoute(state),
    'POST /terminals/w1/answer': () => ({ delivered: true })
  })
  assert.ok(text().includes('helper-a asks: \u201cAllow? [y/n]\u201d'))
  assert.ok(text().includes('Sends at once:'))
  assert.ok(button('Approve') && button('Deny'))
  assert.ok(input('Type an answer...'), 'the typed answer stays next to the buttons')
  assert.ok(!text().includes('Running tool: rm -rf build'), 'the tail is behind Show prompt')
  await click(button('Show prompt'))
  assert.ok(text().includes('Running tool: rm -rf build'))
  assert.ok(button('Hide prompt'))
  await click(button('Approve'))
  assert.deepEqual(sent('/terminals/w1/answer')[0].body, {
    answer: 'y',
    expect_status: 'waiting_user_answer',
    prompt_token: tokenOf(state)
  })
  assert.ok(text().includes('Answer sent to helper-a'))
  assert.ok(card('ap').textContent.includes('Answer sent.'))
})

test('a malformed suggestion is not offered and does not break the page', async () => {
  const state = { tail: ['Allow? [y/n]'], suggested: ['y', null, { label: 'Approve' }, { label: 'Deny', send: 'n' }] }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  assert.ok(button('Deny'))
  assert.equal(button('Approve'), undefined)
})

// ------------------------------------- a Claude Code menu's question (@tedswinyar on #2048)
// The recorded screens, as the backend reads them with mode=screen: the last 20 lines, trailing
// blank lines dropped (prompts.clean_screen). `question` and `suggested` are what the backend
// answers for them (shelf-core tests/test_cao_shelf_prompt_forms.py checks the same screens).
const recorded = name => {
  const lines = readFileSync(new URL(`../../../../../test/providers/fixtures/${name}`, import.meta.url), 'utf-8').split('\n')
  while (lines.length && !lines.at(-1).trim()) lines.pop()
  return lines.slice(-20)
}
const RECORDED_2351 = recorded('claude_code_2351_ask_user_question.txt')
const MENU_BUTTONS = [{ label: '1. Red', send: '1' }, { label: '2. Blue', send: '2' }]
const MENU_FOOTER = '\u2191/\u2193 to navigate \u00b7 enter to select \u00b7 esc to cancel'

test('a recognised Claude Code menu (recorded 2.1.351) quotes its question, never the footer', async () => {
  assert.equal(RECORDED_2351.at(-1).trim(), MENU_FOOTER, 'the recording ends with the menu footer')
  const state = { tail: RECORDED_2351, suggested: MENU_BUTTONS, question: 'Which colour do you prefer?' }
  await mount({
    'GET /shelf': () => waitingShelf(),
    'GET /terminals/w1/prompt': promptRoute(state),
    'POST /terminals/w1/answer': () => ({ delivered: true })
  })
  const head = card('ap').querySelector('[data-ask="w1"]').firstElementChild.textContent
  assert.ok(head.includes('helper-a asks: \u201cWhich colour do you prefer?\u201d'), head)
  assert.ok(!head.includes('to navigate'), 'the footer is not the question')
  assert.ok(button('1. Red') && button('2. Blue'))
  await click(button('2. Blue'))
  assert.equal(sent('/terminals/w1/answer')[0].body.answer, '2')
})

test('without a question from the backend the card still quotes the last line', async () => {
  const state = { tail: RECORDED_2351, suggested: MENU_BUTTONS }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  // the line as the screen has it, with its indent (what the card quoted before the question)
  assert.ok(text().includes(`helper-a asks: \u201c${RECORDED_2351.at(-1)}\u201d`))
})

test('a new question with the same options is told apart: its own question and a New question notice', async () => {
  const state = { tail: RECORDED_2351, suggested: MENU_BUTTONS, question: 'Which colour do you prefer?' }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  assert.ok(!text().includes('New question.'))
  state.tail = RECORDED_2351.map(l => l.replace('Which colour do you prefer?', 'Which colour should the logo be?'))
  state.question = 'Which colour should the logo be?'
  await tick(10000) // the box's own refresh
  assert.ok(text().includes('helper-a asks: \u201cWhich colour should the logo be?\u201d'))
  assert.ok(text().includes('New question. Read it before you answer.'))
  assert.ok(button('1. Red') && button('2. Blue'), 'the buttons stay: they carry the new token')
  await click(button('1. Red'))
  assert.deepEqual(sent('/terminals/w1/answer').at(-1)?.body, {
    answer: '1',
    expect_status: 'waiting_user_answer',
    prompt_token: tokenOf(state)
  })
})

test('the New question notice also comes from Read again, and the same question read again says nothing', async () => {
  const state = { tail: ['Allow? [y/n]'], token: null }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  delete state.token
  await click(button('Read again'))
  assert.ok(!text().includes('New question.'), 'the first readable question is not new')
  await tick(10000)
  assert.ok(!text().includes('New question.'), 'the same question read again is not new')
  state.gen = 2 // the same text asked again at a later generation: another prompt
  await tick(10000)
  assert.ok(text().includes('New question. Read it before you answer.'))
  await type(input('Type an answer...'), 'y')
  assert.ok(!text().includes('New question.'), 'typing an answer to it ends the notice')
})

test('a draft for the old question is still cleared, and the notice says so (not New question)', async () => {
  const state = { tail: RECORDED_2351, suggested: MENU_BUTTONS, question: 'Which colour do you prefer?' }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  await type(input('Type an answer...'), 'Green')
  state.question = 'Which colour should the logo be?'
  state.tail = [...RECORDED_2351, '']
  await tick(10000)
  assert.equal(input('Type an answer...').value, '')
  assert.ok(text().includes('The question changed. Your typed answer was cleared.'))
  assert.ok(!text().includes('New question.'))
})

// ------------------------- forms only the terminal answers (recorded live on Claude Code 2.1.358)
// "1" + Enter ticked one choice and submitted a multi-select question, and was recorded as the
// text "1" of the first of two questions: the card offers no answer for them.
const MULTISELECT_2358 = recorded('claude_code_2358_ask_multiselect.txt')
const TWO_QUESTIONS_2358 = recorded('claude_code_2358_ask_two_questions.txt')
const REVIEW_2358 = recorded('claude_code_2358_ask_two_questions_after_1.txt')

test('a multi-select question (recorded 2.1.358): its question, no buttons, no typed answer, answer in the terminal', async () => {
  const state = { tail: MULTISELECT_2358, question: 'Pick toppings', answer_in_terminal: 'multi_select' }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  assert.ok(text().includes('helper-a asks: \u201cPick toppings\u201d'))
  assert.ok(text().includes('This question lets you pick several answers. Answer it in the terminal'))
  assert.equal(input('Type an answer...'), null, 'no typed answer')
  assert.equal(button('Send answer'), undefined)
  assert.ok(!text().includes('Sends at once:'))
  await click(button('Show prompt'))
  assert.ok(text().includes('[ ] Cheese'), 'the form is still shown')
})

test('a form of several questions (recorded 2.1.358): its question, answer in the terminal, even if suggestions came', async () => {
  // a backend never sends buttons with answer_in_terminal; the card offers none either way
  const state = {
    tail: TWO_QUESTIONS_2358,
    question: 'Pick a colour',
    answer_in_terminal: 'multi_question',
    suggested: [{ label: '1. Red', send: '1' }]
  }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  assert.ok(text().includes('helper-a asks: \u201cPick a colour\u201d'))
  assert.ok(text().includes('This prompt asks several questions in one form. Answer it in the terminal'))
  assert.equal(button('1. Red'), undefined)
  assert.equal(input('Type an answer...'), null)
  assert.ok(button('Show prompt'))
})

test('the review screen of a form (recorded 2.1.358): no question quoted, never the footer, answer in the terminal', async () => {
  const state = { tail: REVIEW_2358, answer_in_terminal: 'multi_question' }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  const head = card('ap').querySelector('[data-ask="w1"]').firstElementChild.textContent
  assert.ok(head.startsWith('helper-a asks '), head)
  assert.ok(!head.includes('to navigate') && !head.includes('\u201c'), head)
  assert.ok(text().includes('Answer it in the terminal'))
  assert.equal(button('1. Submit answers'), undefined)
  assert.equal(input('Type an answer...'), null)
})

test('a form after a plain menu: the typed answer goes away, and comes back for the next plain question', async () => {
  const state = { tail: RECORDED_2351, suggested: MENU_BUTTONS, question: 'Which colour do you prefer?' }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  assert.ok(input('Type an answer...'))
  Object.assign(state, { tail: MULTISELECT_2358, suggested: [], question: 'Pick toppings', answer_in_terminal: 'multi_select' })
  await tick(10000)
  assert.ok(text().includes('New question.'))
  assert.equal(input('Type an answer...'), null)
  Object.assign(state, { tail: RECORDED_2351, suggested: MENU_BUTTONS, question: 'Which colour do you prefer?' })
  delete state.answer_in_terminal
  await tick(10000)
  assert.ok(input('Type an answer...'))
  assert.ok(button('1. Red'))
})

test('an answer the backend refuses with answer_in_terminal says so and reads the prompt again', async () => {
  // another page sent the answer before its read showed the form
  const state = { tail: ['Pick one?'] }
  await mount({
    'GET /shelf': () => waitingShelf(),
    'GET /terminals/w1/prompt': promptRoute(state),
    'POST /terminals/w1/answer': () => ({
      error: {
        code: 'answer_in_terminal',
        message: 'This question has several choices or several questions, and an answer typed from here would be read wrongly, so nothing was typed. Answer it in the terminal.',
        retryable: false,
        detail: { form: 'multi_select' }
      }
    })
  })
  const reads = () => calls.filter(c => c.path === '/terminals/w1/prompt').length
  await type(input('Type an answer...'), '1')
  const before = reads()
  await click(button('Send answer'))
  assert.ok(card('ap').querySelector('[role=alert]').textContent.includes('so nothing was typed. Answer it in the terminal.'))
  assert.ok(reads() > before, 'read again at once')
})

test('a new question on the same terminal is read by the refresh and clears a typed answer', async () => {
  const state = { tail: ['Running tool: rm -rf build', 'Allow? [y/n]'] }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  await type(input('Type an answer...'), 'yes do it')
  state.tail = ['Running tool: git push --force', 'Allow? [y/n]']
  await tick(10000)
  await showPrompt()
  assert.ok(text().includes('git push --force'))
  assert.equal(input('Type an answer...').value, '')
  assert.ok(text().includes('The question changed.'))
  assert.equal(button('Send answer').disabled, true)
})

test('a read error between two questions does not let the old typed answer through', async () => {
  const state = { tail: ['Running tool: rm -rf build', 'Allow? [y/n]'] }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  await type(input('Type an answer...'), 'y')

  state.fail = true
  await tick(10000)
  assert.ok(text().includes('The prompt could not be loaded (CAO timed out). An answer is sent only to a prompt you can see.'))
  assert.ok(button('Read again'))
  assert.equal(button('Send answer').disabled, true, 'no answer while the question is unknown')

  state.fail = false
  state.tail = ['Running tool: git push --force', 'Allow? [y/n]']
  await tick(10000)
  await showPrompt()
  assert.ok(text().includes('git push --force'))
  assert.equal(input('Type an answer...').value, '', 'the answer typed for the old question is gone')
  assert.ok(text().includes('The question changed.'))
})

test('a read with no token between two questions does not let the old typed answer through', async () => {
  // pr-review F1 on #1688: a draft for A, then a read while the terminal works, then B.
  const state = { tail: ['Running tool: rm -rf build', 'Allow? [y/n]'] }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  await type(input('Type an answer...'), 'y')

  state.tail = []
  state.token = null // no question on screen for one read
  await tick(10000)
  await type(input('Type an answer...'), 'y') // typed while no question is shown

  delete state.token
  state.tail = ['Running tool: git push --force', 'Allow? [y/n]']
  await tick(10000)
  await showPrompt()
  assert.ok(text().includes('git push --force'))
  assert.equal(input('Type an answer...').value, '', 'the answer typed for A is gone before B can be answered')
  assert.ok(text().includes('The question changed.'))
})

test('the same question read again after an error keeps the typed answer', async () => {
  const state = { tail: ['Allow? [y/n]'] }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  await type(input('Type an answer...'), 'y')
  state.fail = true
  await tick(10000)
  state.fail = false
  await tick(10000)
  assert.equal(input('Type an answer...').value, 'y')
  assert.ok(!text().includes('The question changed.'))
  assert.equal(button('Send answer').disabled, false)
})

test('the prompt is read again when the terminal moves (last_active), between refreshes', async () => {
  const state = { tail: ['first?'] }
  let lastActive = 't1'
  await mount({ 'GET /shelf': () => waitingShelf(lastActive), 'GET /terminals/w1/prompt': promptRoute(state) })
  const reads = () => calls.filter(c => c.path === '/terminals/w1/prompt').length
  const before = reads()
  state.tail = ['second?']
  lastActive = 't2'
  await tick(5000) // the shelf poll, not the prompt refresh
  assert.ok(reads() > before)
  assert.ok(text().includes('helper-a asks: \u201csecond?\u201d'))
})

test('answering a terminal that is no longer waiting says nothing was sent', async () => {
  const state = { tail: ['Allow? [y/n]'] }
  await mount({
    'GET /shelf': () => waitingShelf(),
    'GET /terminals/w1/prompt': promptRoute(state),
    'POST /terminals/w1/answer': () => ({ error: { code: 'not_waiting', message: 'that terminal is no longer waiting' } })
  })
  await type(input('Type an answer...'), 'y')
  await click(button('Send answer'))
  assert.ok(card('ap').textContent.includes('helper-a is no longer waiting. Nothing was sent.'))
  assert.equal(input('Type an answer...'), null, 'the terminal-gone state replaces the answer box')
})

test('after not_waiting, a new question on the same terminal brings the answer box back', async () => {
  // Copilot on #2048: the box is keyed by terminal id, so it stays mounted when the shelf never
  // sees the terminal leave waiting; the controls must not stay hidden for the next question.
  const state = { tail: ['Allow? [y/n]'] }
  let waiting = false
  await mount({
    'GET /shelf': () => waitingShelf(),
    'GET /terminals/w1/prompt': promptRoute(state),
    'POST /terminals/w1/answer': () =>
      waiting ? { delivered: true } : { error: { code: 'not_waiting', message: 'that terminal is no longer waiting' } }
  })
  await type(input('Type an answer...'), 'y')
  await click(button('Send answer'))
  assert.ok(card('ap').textContent.includes('helper-a is no longer waiting. Nothing was sent.'))
  await tick(10000) // the same prompt read again: still gone
  assert.equal(input('Type an answer...'), null)

  state.tail = ['Run the migration? [y/n]']
  waiting = true
  await tick(10000)
  assert.ok(!card('ap').textContent.includes('is no longer waiting'))
  assert.ok(text().includes('helper-a asks: \u201cRun the migration? [y/n]\u201d'))
  await type(input('Type an answer...'), 'n')
  await click(button('Send answer'))
  assert.deepEqual(sent('/terminals/w1/answer').at(-1).body, {
    answer: 'n',
    expect_status: 'waiting_user_answer',
    prompt_token: tokenOf(state)
  })
})

// ------------------------------------------- the answer reaches the prompt read (Copilot P1 on #1676)
test('prompt_changed: nothing was sent, the new question is read at once, the typed answer is gone', async () => {
  const state = { tail: ['Running tool: rm -rf build', 'Allow? [y/n]'] }
  await mount({
    'GET /shelf': () => waitingShelf(),
    'GET /terminals/w1/prompt': promptRoute(state),
    'POST /terminals/w1/answer': () => {
      state.tail = ['Running tool: git push --force', 'Allow? [y/n]'] // B arrived before the click
      return { error: { code: 'prompt_changed', message: 'the prompt changed since it was read' } }
    }
  })
  const reads = () => calls.filter(c => c.path === '/terminals/w1/prompt').length
  await type(input('Type an answer...'), 'y')
  const before = reads()
  await click(button('Send answer'))
  await tick(0)
  assert.ok(card('ap').querySelector('[role=alert]').textContent.includes('helper-a asks something new. Nothing was sent. Read the prompt and answer again.'))
  assert.ok(reads() > before, 'read again at once, not at the next refresh')
  await showPrompt()
  assert.ok(text().includes('git push --force'))
  assert.equal(input('Type an answer...').value, '')
  assert.ok(text().includes('The question changed.'))
})

test('the same text asked again (a new prompt_token) also clears a typed answer', async () => {
  const state = { tail: ['Allow? [y/n]'], gen: 4 }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  await type(input('Type an answer...'), 'y')
  state.gen = 6
  await tick(10000)
  assert.equal(input('Type an answer...').value, '')
  assert.ok(text().includes('The question changed.'))
})

test('after an answer, the old question is not offered again until it is read again', async () => {
  const state = { tail: ['Allow? [y/n]'], suggested: [{ label: 'Approve', send: 'y' }] }
  let hold
  await mount({
    'GET /shelf': () => waitingShelf(),
    'GET /terminals/w1/prompt': () => (hold ? new Promise(() => {}) : promptRoute(state)()),
    'POST /terminals/w1/answer': () => ({ delivered: true })
  })
  hold = true // the read after the answer does not come back
  await click(button('Approve'))
  await tick(0)
  assert.equal(button('Approve'), undefined, 'the answered prompt is gone')
  assert.equal(sent('/terminals/w1/answer').length, 1)
})

test('without a prompt_token there is no way to answer, and the page says why', async () => {
  const state = { tail: ['Allow? [y/n]'], suggested: [{ label: 'Approve', send: 'y' }], token: null }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  await type(input('Type an answer...'), 'y')
  assert.equal(button('Send answer').disabled, true)
  assert.equal(button('Approve').disabled, true)
  assert.ok(text().includes('helper-a is waiting, but its prompt has no readable text yet. An answer is sent only to a prompt you can see.'))
})

test('already_answered: nothing was sent, the prompt is read again, the typed answer is gone', async () => {
  const state = { tail: ['Allow? [y/n]'] }
  await mount({
    'GET /shelf': () => waitingShelf(),
    'GET /terminals/w1/prompt': promptRoute(state),
    'POST /terminals/w1/answer': () => ({ error: { code: 'already_answered', message: 'answered' } })
  })
  const reads = () => calls.filter(c => c.path === '/terminals/w1/prompt').length
  await type(input('Type an answer...'), 'y')
  const before = reads()
  await click(button('Send answer'))
  await tick(0)
  assert.ok(card('ap').querySelector('[role=alert]').textContent.includes('helper-a was answered moments ago. Nothing was sent.'))
  assert.ok(reads() > before)
  assert.equal(input('Type an answer...').value, '')
})

// -------------------------------------------------------------------- host timer and count line
test('after unmount, every interval the page started has been stopped', async () => {
  await mount({ 'GET /shelf': () => shelf(UP, [session('a')]) })
  assert.ok(ticks.length > 0, 'the page started at least one interval')
  await act(async () => root.unmount())
  root = null
  for (const t of ticks) {
    assert.ok(t.stops >= 1, `interval (ms=${t.ms}) was stopped at least once`)
  }
})

test('the header count line shows the tier counts and the stale threshold', async () => {
  const data = shelf(UP, [session('a')])
  data.counts.by_tier = { needs_you: 1, live: 2, parked: 3, stale: 0 }
  data.thresholds.stale_hours = 24
  await mount({ 'GET /shelf': () => data })
  assert.ok(text().includes('Needs you: 1'), 'needs_you count')
  assert.ok(text().includes('Live: 2'), 'live count')
  assert.ok(text().includes('Parked: 3'), 'parked count')
  assert.ok(text().includes('Stale, over 24 h: 0'), 'stale label with threshold')
})

// ------------------------------------------------------------------ start: model field (phase 2a)
test('start with a model: the body includes model', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
    'POST /sessions': () => ({ session: 'cao-m1', conductor_id: 'c1' })
  })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await type(field('Model (optional)'), 'claude-sonnet-4-20250514')
  await click(button('Start'))
  const body = sent('/sessions')[0].body
  assert.equal(body.model, 'claude-sonnet-4-20250514')
  assert.equal(body.working_directory, '/tmp/x')
  assert.ok(text().includes('Session cao-m1 started'))
})

test('start with an empty model: no model key in the body', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
    'POST /sessions': () => ({ session: 'cao-m2', conductor_id: 'c1' })
  })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await click(button('Start'))
  const body = sent('/sessions')[0].body
  assert.ok(!('model' in body), 'no model key when empty')
})

test('start with a bad model: Start is disabled with the shared text', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
    'POST /sessions': () => ({ session: 'x', conductor_id: 'c1' })
  })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await type(field('Model (optional)'), 'bad model!')
  assert.ok(text().includes('Letters, digits, dot, underscore, colon, slash and dash only'))
  assert.equal(button('Start').disabled, true)
})

test('start: model_honored false keeps the dialog open with the shared notice', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
    'POST /sessions': () => ({ session: 'cao-m3', conductor_id: 'c1', model_honored: false })
  })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await type(field('Model (optional)'), 'some-model')
  await click(button('Start'))
  assert.ok(text().includes('did not apply the model'), 'shows the shared notice')
  assert.ok(text().includes('some-model'), 'names the model')
  assert.ok(button('Close'), 'dialog stays open with Close')
})

// ------------------------------------------------------------- start: model accessible name (item 3)
test('model input has an accessible name via a label element', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
    'POST /sessions': () => ({ session: 'x', conductor_id: 'c1' })
  })
  await click(button('Start session'))
  const label = [...document.querySelectorAll('label')].find(l => l.textContent.trim() === 'Model (optional)')
  assert.ok(label, 'a label with text "Model (optional)" exists')
  const modelInput = document.getElementById(label.htmlFor)
  assert.ok(modelInput, 'the label points to an input via htmlFor/id')
  assert.equal(modelInput.tagName, 'INPUT')
})

test('a bad model marks the input aria-invalid and aria-describedby points at the error', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
    'POST /sessions': () => ({ session: 'x', conductor_id: 'c1' })
  })
  await click(button('Start session'))
  const modelInput = field('Model (optional)')
  await type(modelInput, 'bad model!')
  assert.equal(modelInput.getAttribute('aria-invalid'), 'true')
  const describedBy = modelInput.getAttribute('aria-describedby')
  assert.ok(describedBy, 'aria-describedby is set when invalid')
  const errorEl = document.getElementById(describedBy)
  assert.ok(errorEl, 'the described-by id points to an element')
  assert.ok(errorEl.textContent.length > 0, 'the error element has text')
})

// ------------------------------------------------------------- phase 2b: history, settings, tiers
const tierButton = key => document.querySelector(`[role=group][aria-label="Tiers to show"] button[data-tier="${key}"]`)
const card = name => document.querySelector(`[data-session="${name}"]`)

function tiered(sessions) {
  const data = shelf(UP, sessions)
  const by = { needs_you: 0, live: 0, parked: 0, stale: 0 }
  for (const s of sessions) by[s.tier]++
  data.counts.by_tier = by
  return data
}

test('history drawer: the card reads the session history, and "inbox rows" reads one helper', async () => {
  const hist = {
    session: 'pay', source: 'inbox_rows', complete: false, window_rows: 100, rows_seen: 100,
    closed: [{ terminal_id: '0a1b2c3d', label: null, rows: 2, first_at: READ_AT, last_at: READ_AT, last_status: 'delivered' }],
    external_senders: [{ sender_id: 'ffff0000', rows: 1 }]
  }
  await mount({
    'GET /shelf': () => shelf(UP, [session('pay', { history_count: 1 })]),
    'GET /sessions/pay/history': () => hist,
    'GET /sessions/pay/history/0a1b2c3d/rows': () => ({ rows: [{ id: 7, created_at: READ_AT, status: 'delivered', text: '<b>done</b>' }] })
  })
  const open = button('History (1)')
  assert.equal(open.getAttribute('aria-expanded'), 'false')
  await click(open)
  assert.equal(button('History (1)').getAttribute('aria-expanded'), 'true')
  assert.ok(text().includes('helper 0a1b'), 'helper named from its id')
  assert.ok(text().includes('2 rows'))
  assert.ok(text().includes('last status: delivered'))
  assert.ok(text().includes('Other senders (still sending, not helpers): ffff0000 (1 row)'))
  assert.ok(text().includes('Only the newest 100 inbox rows were read'), 'an incomplete window says so')
  await click(button('inbox rows'))
  const rows = document.querySelector('[data-testid=history-rows]')
  assert.ok(rows.textContent.includes('[delivered] <b>done</b>'), 'row text is shown as text')
  assert.equal(rows.querySelector('b'), null, 'row text is never parsed as HTML')
})

test('history drawer: a read error is shown in the drawer, the card stays', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, [session('pay', { history_count: null })]),
    'GET /sessions/pay/history': () => { throw { error: { code: 'cao_unreachable', message: 'CAO is down' } } }
  })
  await click(button('History'))
  assert.ok(text().includes('CAO is down'))
  assert.ok(card('pay'))
})

test('all history: newest first, eight shown, the rest counted, incomplete said', async () => {
  const closed = Array.from({ length: 10 }, (_, i) => ({
    session: `s${i}`, terminal_id: `${i}0000000`, rows: 1, last_at: `2026-12-14T00:0${i}:00Z`
  }))
  await mount({
    'GET /shelf': () => ({ ...shelf(UP, [session('pay')]), history_total: 10 }),
    'GET /history': () => ({ closed, complete: false })
  })
  await click(button('All history (10 closed helpers)'))
  const region = document.querySelector('[role=region][aria-label="All history"]')
  const items = [...region.querySelectorAll('li')].map(li => li.textContent)
  assert.equal(items.length, 8)
  assert.ok(items[0].includes('in s9'), 'newest first')
  assert.ok(region.textContent.includes('and 2 older'))
  assert.ok(region.textContent.includes('older closed helpers may be missing'))
})

test('settings: reads the config, saves the edit with PUT, says saved and refreshes the shelf', async () => {
  let config = { cao_url: 'http://127.0.0.1:9889', poll_seconds: 5, warm_hours: 1, stale_hours: 24, persist_history: false }
  let reads = 0
  await mount({
    'GET /shelf': () => { reads++; return shelf(UP, [session('pay')]) },
    'GET /config': () => config,
    'PUT /config': body => { config = body; return body }
  })
  await click(button('Settings'))
  const form = document.querySelector('form[aria-label=Settings]')
  const url = [...form.querySelectorAll('label')].find(l => l.textContent === 'CAO address')
  assert.ok(url && document.getElementById(url.htmlFor), 'the address field has a label')
  await type(document.getElementById(url.htmlFor), 'http://localhost:9890')
  await click(form.querySelector('input[type=checkbox]'))
  const before = reads
  await act(async () => form.dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true })))
  await flush()
  const put = sent('/config')
  assert.equal(put.length, 1)
  assert.deepEqual(put[0].body, { cao_url: 'http://localhost:9890', poll_seconds: 5, warm_hours: 1, stale_hours: 24, persist_history: true })
  assert.ok(form.textContent.includes('Saved.'))
  assert.ok(document.querySelector('[data-testid=live-region]').textContent.includes('Settings saved.'))
  assert.ok(reads > before, 'the shelf is read again')
})

test('settings: a refused address shows the backend message and nothing says saved', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, [session('pay')]),
    'GET /config': () => ({ cao_url: 'http://127.0.0.1:9889', poll_seconds: 5, warm_hours: 1, stale_hours: 24, persist_history: false }),
    'PUT /config': () => { throw { error: { code: 'forbidden_host', message: 'only loopback CAO addresses are allowed' } } }
  })
  await click(button('Settings'))
  const form = document.querySelector('form[aria-label=Settings]')
  await act(async () => form.dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true })))
  await flush()
  assert.ok(form.querySelector('[role=alert]').textContent.includes('only loopback CAO addresses are allowed'))
  assert.ok(!form.textContent.includes('Saved.'))
})

test('settings stay reachable while CAO is not reachable, to fix the address', async () => {
  await mount({
    'GET /shelf': () => shelf(DOWN, []),
    'GET /config': () => ({ cao_url: 'http://127.0.0.1:9889', poll_seconds: 5, warm_hours: 1, stale_hours: 24, persist_history: false })
  })
  assert.ok(!button('Settings').disabled, 'Settings is on')
  await click(button('Settings'))
  assert.ok(document.querySelector('form[aria-label=Settings]'))
})

test('tier toggles: stale is hidden by default; a toggle shows or hides a tier and is remembered', async () => {
  const data = tiered([session('a'), session('old', { tier: 'stale' })])
  await mount({ 'GET /shelf': () => data })
  assert.equal(tierButton('stale').getAttribute('aria-pressed'), 'false')
  assert.ok(tierButton('stale').textContent.endsWith('(hidden)'))
  assert.equal(card('old'), null)
  await click(tierButton('stale'))
  assert.ok(card('old'), 'stale shown')
  await click(tierButton('live'))
  assert.equal(card('a'), null, 'live hidden')
  assert.deepEqual(JSON.parse(localStorage.getItem('cao-shelf:tiers')), { needs_you: true, live: false, parked: true, stale: true })
  await act(async () => root.unmount())
  root = null
  await mount({ 'GET /shelf': () => data })
  assert.ok(card('old'), 'the choice is read back on the next page view')
  assert.equal(card('a'), null)
})

test('stale dimming: a stale card is dimmed and its section says so; a live card is not', async () => {
  localStorage.setItem('cao-shelf:tiers', JSON.stringify({ stale: true }))
  await mount({ 'GET /shelf': () => tiered([session('a'), session('old', { tier: 'stale' })]) })
  assert.equal(card('old').dataset.stale, 'true')
  assert.ok(card('old').className.includes('cs-k-stale'))
  assert.equal(card('a').dataset.stale, undefined)
  assert.ok(!card('a').className.includes('cs-k-stale'))
  assert.ok(text().includes('Stale, over 24 h, dimmed'))
})

test('the header shows the NEEDS YOU count, and none when nothing needs you', async () => {
  await mount({ 'GET /shelf': () => tiered([session('a', { tier: 'needs_you' }), session('b', { tier: 'needs_you' })]) })
  assert.equal(document.querySelector('[data-testid=needs-you-count]').textContent, 'NEEDS YOU: 2')
  await act(async () => root.unmount())
  root = null
  await mount({ 'GET /shelf': () => tiered([session('a')]) })
  assert.equal(document.querySelector('[data-testid=needs-you-count]'), null)
})

test('live region: a session that comes to need you is announced once', async () => {
  let data = tiered([session('a')])
  await mount({ 'GET /shelf': () => data })
  const live = document.querySelector('[data-testid=live-region]')
  assert.equal(live.getAttribute('role'), 'status')
  assert.equal(live.getAttribute('aria-live'), 'polite')
  assert.equal(live.textContent, '', 'nothing said on the first read')
  data = tiered([session('a', { tier: 'needs_you' })])
  // each poll schedules the next one, so run only the timers set so far
  for (const t of [...ticks]) await act(async () => t.fn())
  await flush()
  assert.equal(live.textContent, 'a needs you')
})

test('the status line counts terminals by status, so idle is not read as running', async () => {
  const data = tiered([session('a')])
  data.counts.terminals = 4
  data.counts.by_status = { processing: 1, waiting_user_answer: 1, idle: 1, error: 1, completed: 0, unknown: 0 }
  await mount({ 'GET /shelf': () => data })
  assert.equal(
    document.querySelector('[data-testid=honest-line]').textContent,
    '4 terminals: 1 processing, 1 waiting for you, 1 in error, 1 idle. Idle is not running.'
  )
})

// ------------------------------------------------------------------- phase 2b: review follow-ups
test('history ages move with the page clock while the page stays open', async () => {
  const realNow = Date.now
  const t0 = realNow()
  const closedAt = new Date(t0).toISOString()
  try {
    Date.now = () => t0
    await mount({
      'GET /shelf': () => shelf(UP, [session('pay', { history_count: 1 })]),
      'GET /sessions/pay/history': () => ({
        session: 'pay', source: 'inbox_rows', complete: true, window_rows: 100, rows_seen: 1,
        closed: [{ terminal_id: '0a1b2c3d', label: null, rows: 1, first_at: closedAt, last_at: closedAt, last_status: 'delivered' }],
        external_senders: []
      })
    })
    await click(button('History (1)'))
    assert.ok(text().includes('last message <1 min ago'))
    Date.now = () => t0 + 2 * 3600 * 1000
    await tick(15000)
    assert.ok(text().includes('last message 2 h ago'), 'the age moved on with the clock')
  } finally {
    Date.now = realNow
  }
})

test('the inbox rows say they are the newest 3 and each is cut at 2,000 characters', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, [session('pay', { history_count: 1 })]),
    'GET /sessions/pay/history': () => ({
      session: 'pay', source: 'inbox_rows', complete: true, window_rows: 100, rows_seen: 10,
      closed: [{ terminal_id: '0a1b2c3d', label: null, rows: 10, first_at: READ_AT, last_at: READ_AT, last_status: 'delivered' }],
      external_senders: []
    }),
    'GET /sessions/pay/history/0a1b2c3d/rows': () => ({ rows: [1, 2, 3].map(id => ({ id, created_at: READ_AT, status: 'delivered', text: `r${id}` })) })
  })
  await click(button('History (1)'))
  await click(button('inbox rows'))
  assert.ok(document.querySelector('[data-testid=history-rows]').textContent.includes('The newest rows, up to 3, each cut at 2,000 characters:'))
})

test('settings: the fields are off while a save is pending, so a later edit is not overwritten', async () => {
  const config = { cao_url: 'http://127.0.0.1:9889', poll_seconds: 5, warm_hours: 1, stale_hours: 24, persist_history: false }
  let answer
  await mount({
    'GET /shelf': () => shelf(UP, [session('pay')]),
    'GET /config': () => config,
    'PUT /config': body => new Promise(resolve => { answer = () => resolve(body) })
  })
  await click(button('Settings'))
  const form = document.querySelector('form[aria-label=Settings]')
  const url = () => form.querySelector('input:not([type=number]):not([type=checkbox])')
  await type(url(), 'http://localhost:9890')
  await act(async () => form.dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true })))
  await flush()
  assert.ok(url().matches(':disabled'), 'the address field is off while the save is pending')
  assert.equal(button('Save').disabled, true)
  await type(url(), 'http://localhost:9999')
  assert.equal(url().value, 'http://localhost:9890', 'an edit during the save is not taken')
  await act(async () => answer())
  await flush()
  assert.ok(!url().matches(':disabled'), 'the field is on again after the answer')
  assert.equal(url().value, 'http://localhost:9890')
})

test('Copilot 5109518017: the notice line is shown, not the shared 1px screen-reader box', async () => {
  await mount({ 'GET /shelf': () => tiered([session('a')]) })
  const live = document.querySelector('[data-testid=live-region]')
  assert.equal(live.classList.contains('cs-live-region'), false)
  assert.equal(document.querySelectorAll('.cs-live-region').length, 0, 'no notice of the page is clipped')
})

test('live region: live, needs you, live, needs you again is said twice', async () => {
  let data = tiered([session('a')])
  await mount({ 'GET /shelf': () => data })
  const live = document.querySelector('[data-testid=live-region]')
  const poll = async () => {
    for (const t of [...ticks].filter(t => t.ms !== 15000)) await act(async () => t.fn())
    await flush()
  }
  data = tiered([session('a', { tier: 'needs_you' })])
  await poll()
  assert.equal(live.textContent, 'a needs you')
  data = tiered([session('a')])
  await poll()
  assert.equal(live.textContent, '', 'cleared when nothing new needs you')
  data = tiered([session('a', { tier: 'needs_you' })])
  await poll()
  assert.equal(live.textContent, 'a needs you', 'said again on re-entry')
})

test('page clock: ages follow the backend time plus the time the page has been open', async () => {
  const realNow = Date.now
  const t0 = realNow()
  // the backend's clock is 1 h behind this browser's; the helper closed 10 min before the backend read
  const backend = t0 - 3600 * 1000
  const closedAt = new Date(backend - 10 * 60 * 1000).toISOString()
  try {
    Date.now = () => t0
    await mount({
      'GET /shelf': () => ({ ...shelf(UP, [session('pay', { history_count: 1 })]), generated_at: new Date(backend).toISOString() }),
      'GET /sessions/pay/history': () => ({
        session: 'pay', source: 'inbox_rows', complete: true, window_rows: 100, rows_seen: 1,
        closed: [{ terminal_id: '0a1b2c3d', label: null, rows: 1, first_at: closedAt, last_at: closedAt, last_status: 'delivered' }],
        external_senders: []
      })
    })
    await click(button('History (1)'))
    assert.ok(text().includes('last message 10 min ago'), 'age against the backend clock, not the browser one')
    Date.now = () => t0 + 20 * 60 * 1000
    await tick(15000)
    assert.ok(text().includes('last message 30 min ago'), 'plus the 20 min the page has been open')
  } finally {
    Date.now = realNow
  }
})

test('a new CAO address reads the history again: All history and an open drawer', async () => {
  let base = 'http://127.0.0.1:9889'
  const hist = id => ({
    session: 'pay', source: 'inbox_rows', complete: true, window_rows: 100, rows_seen: 1,
    closed: [{ terminal_id: id, label: null, rows: 1, first_at: READ_AT, last_at: READ_AT, last_status: 'delivered' }],
    external_senders: []
  })
  await mount({
    'GET /shelf': () => shelf({ ...UP, base_url: base }, [session('pay', { history_count: 1 })]),
    'GET /history': () => ({ closed: [{ session: 'pay', terminal_id: base.endsWith('9889') ? 'aaaa0000' : 'bbbb0000', rows: 1, last_at: READ_AT }], complete: true }),
    'GET /sessions/pay/history': () => hist(base.endsWith('9889') ? 'aaaa0000' : 'bbbb0000')
  })
  await click(button('History (1)'))
  await click(button('All history'))
  const allRegion = () => document.querySelector('[role=region][aria-label="All history"]')
  const drawer = () => document.querySelector('[role=region][aria-label="History of pay"]')
  assert.ok(allRegion().textContent.includes('helper aaaa'))
  assert.ok(drawer().textContent.includes('helper aaaa'))
  base = 'http://127.0.0.1:9890'
  for (const t of [...ticks].filter(t => t.ms !== 15000)) await act(async () => t.fn())
  await flush()
  assert.ok(allRegion().textContent.includes('helper bbbb'), 'All history shows the new CAO')
  assert.ok(!allRegion().textContent.includes('helper aaaa'))
  assert.equal(drawer(), null, 'the old drawer is closed with the old card')
})

// --------------------------------------------------------------- phase 2b: more branches covered
const HIST1 = (extra = {}) => ({
  session: 'pay', source: 'inbox_rows', complete: true, window_rows: 100, rows_seen: 1,
  closed: [{ terminal_id: '0a1b2c3d', label: null, rows: 1, first_at: READ_AT, last_at: READ_AT, last_status: 'delivered', ...extra }],
  external_senders: []
})
const CONFIG = { cao_url: 'http://127.0.0.1:9889', poll_seconds: 5, warm_hours: 1, stale_hours: 24, persist_history: false }

test('a time the backend could not read shows "time unknown", not "<1 min ago"; line breaks stay', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, [session('pay', { history_count: 1 })]),
    'GET /sessions/pay/history': () => HIST1({ last_at: '' }),
    'GET /sessions/pay/history/0a1b2c3d/rows': () => ({ rows: [{ id: 1, created_at: '', status: 'delivered', text: 'line one\nline two' }] })
  })
  await click(button('History (1)'))
  assert.ok(text().includes('last message time unknown, last status'))
  assert.ok(!text().includes('<1 min ago'))
  await click(button('inbox rows'))
  const row = document.querySelector('[data-testid=history-rows] .whitespace-pre-wrap')
  assert.ok(row.textContent.startsWith('time unknown [delivered] line one\nline two'))
})

test('a failed rows read is shown in place of the rows', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, [session('pay', { history_count: 1 })]),
    'GET /sessions/pay/history': () => HIST1(),
    'GET /sessions/pay/history/0a1b2c3d/rows': () => { throw { error: { code: 'not_found', message: 'no such closed helper' } } }
  })
  await click(button('History (1)'))
  await click(button('inbox rows'))
  assert.ok(text().includes('no such closed helper'))
})

test('settings: a failed config read is shown and Save stays off', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, [session('pay')]),
    'GET /config': () => { throw { error: { code: 'internal', message: 'internal error' } } }
  })
  await click(button('Settings'))
  const form = document.querySelector('form[aria-label=Settings]')
  assert.ok(form.querySelector('[role=alert]').textContent.includes('internal error'))
  assert.equal(button('Save').disabled, true)
})

test('settings: Close and Escape both close the panel', async () => {
  await mount({ 'GET /shelf': () => shelf(UP, [session('pay')]), 'GET /config': () => CONFIG })
  await click(button('Settings'))
  await type(document.querySelector('form[aria-label=Settings] input'), 'http://localhost:9999')
  await click(button('Close'))
  assert.equal(document.querySelector('form[aria-label=Settings]'), null)
  assert.equal(sent('/config').length, 0, 'Close does not save the edit')
  await click(button('Settings'))
  const form = document.querySelector('form[aria-label=Settings]')
  await act(async () => form.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true })))
  await flush()
  assert.equal(document.querySelector('form[aria-label=Settings]'), null)
})

test('every tier that holds sessions hidden: the page says so, and the shown tiers say they are empty', async () => {
  await mount({ 'GET /shelf': () => tiered([session('a')]) })
  await click(tierButton('live'))
  assert.ok(text().includes('Every session is in a hidden tier. Press a tier above to show it.'))
  assert.ok(text().includes('Needs you (0)Nothing needs you.'))
})

test('the status line says "1 terminal" for one, and Settings opens below its button', async () => {
  const data = tiered([session('a')])
  data.counts.terminals = 1
  data.counts.by_status = { processing: 1, waiting_user_answer: 0, idle: 0, error: 0, completed: 0, unknown: 0 }
  await mount({ 'GET /shelf': () => data, 'GET /config': () => CONFIG })
  assert.ok(document.querySelector('[data-testid=honest-line]').textContent.startsWith('1 terminal: '))
  await click(button('Settings'))
  const form = document.querySelector('form[aria-label=Settings]')
  const pos = button('Settings').compareDocumentPosition(form)
  assert.ok(pos & dom.window.Node.DOCUMENT_POSITION_FOLLOWING, 'the panel follows its button')
  assert.ok(card('a').compareDocumentPosition(form) & dom.window.Node.DOCUMENT_POSITION_FOLLOWING, 'and the cards')
})

// ------------------------------- PR #2040 round 3: the REST door gives the RPC door's answer
test('an ask CAO got but did not answer (result_unknown over REST): said so, the text is cleared, no blind resend', async () => {
  const said = 'CAO did not answer, so it is not known whether the message was sent. Check the conductor\'s chat before you ask again.'
  await mount({
    'GET /shelf': () => shelf(UP, [session('pay')]),
    'POST /sessions/pay/ask': () => ({ error: { code: 'result_unknown', message: said, retryable: false } })
  })
  await click(button('Ask'))
  await type(input('Ask the conductor...'), 'status?')
  await click(button('Send'))
  assert.ok(text().includes(said))
  assert.equal(input('Ask the conductor...').value, '')
  assert.equal(button('Send').disabled, true)
})

// ------------------------------- PR #2040 after the rebase: a Desktop without host.agents is main's page
test('without the multi-machine door a History drawer is the card\'s own, as on main: a tier move closes it', async () => {
  let tier = 'live'
  await mount({
    'GET /shelf': () => tiered([session('pay', { tier, history_count: 1 })]),
    'GET /sessions/pay/history': () => ({ session: 'pay', source: 'inbox_rows', complete: true, window_rows: 100, rows_seen: 0, closed: [], external_senders: [] })
  })
  await click(button('History (1)'))
  assert.ok(document.querySelector('[role=region][aria-label="History of pay"]'), 'open')
  tier = 'needs_you'
  for (const t of [...ticks].filter(t => t.ms !== 15000)) await act(async () => t.fn())
  await flush()
  assert.ok(card('pay'), 'the card moved to Needs you')
  assert.equal(document.querySelector('[role=region][aria-label="History of pay"]') === null, true, 'and its drawer closed, as on main')
})

// ------------------------------- PR #2040 round 12: a Desktop without host.agents holds an unknown Start
// With main's backend, whose REST answers do not name its clock, the way out is a new load
test('5064862657, 5065350435, 5065981858: without the multi-machine door and with main\'s backend, a REST Start whose outcome is not known holds Start until a new load of the plugin', async () => {
  const unknown = { error: { code: 'result_unknown', message: 'CAO did not answer the start.', retryable: false } }
  let read = () => ({ ...shelf(UP, []), snapshot_age_seconds: 0 })
  const routes = {
    'GET /shelf': () => read(),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
    // Hermes Desktop's REST failure: an Error of "<status>: <body>" (api-transport.ts httpStatusError)
    'POST /sessions': () => { throw new Error(`502: ${JSON.stringify(unknown)}`) }
  }
  await mount(routes, { clock: false })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await click(button('Start'))
  assert.equal(sent('/sessions').length, 1)
  assert.ok(text().includes('CAO did not answer the start.'), text())
  assert.equal(button('Start session').disabled, true, 'Start is on again after a Start whose outcome is not known')
  assert.ok(button('Start session').title.includes('Start is off on this machine'), button('Start session').title)
  // a read before the Start's time ran out shows nothing of it
  await tick(5000)
  assert.equal(button('Start session').disabled, true, 'a read before the expiry ended the hold')
  // after it: a read that did not reach CAO offers nothing
  monoLater(60000)
  read = () => ({ ...shelf(DOWN, [], { stale: true }), snapshot_age_seconds: 40 })
  await tick(5000)
  assert.equal(button('Start session').disabled, true, 'a read that did not reach CAO ended the hold')
  assert.equal([...document.querySelectorAll('[data-start-held] button')].some(b => b.textContent === 'Start anyway'), false, 'Start anyway without a read of CAO')
  // no read ends the hold, a complete one neither. main's REST answers do not carry the backend's
  // clock (Copilot 5065981858), so none shows the shelf is newer than the Start: no Start anyway
  read = () => ({ ...shelf(UP, []), snapshot_age_seconds: 0, complete: true })
  await tick(5000)
  await tick(5000)
  assert.equal(button('Start session').disabled, true, 'a read ended a Start whose outcome is not known')
  const held = document.querySelector('[data-start-held]')
  assert.equal(held && held.textContent, "Start is off on this machine: the last start's result is not known. This machine's answers do not carry its clock, so the page cannot tell when the shelf is newer than that start. Check the shelf, then use Reload desktop plugins (⌘K or Ctrl+K) to turn Start on again. That can start that session a second time.")
  assert.equal(button('Start anyway'), undefined, 'Start anyway without a read on the backend\'s clock')
  assert.equal(sent('/sessions').length, 1)
  // the way out: a new load of the plugin (Reload desktop plugins) starts with no Starts
  await act(async () => root.unmount())
  await mount(routes, { clock: false })
  assert.equal(document.querySelector('[data-start-held]') === null, true, 'a new load of the plugin kept the hold')
  assert.equal(button('Start session').disabled, false, 'a new load of the plugin did not end the hold')
})

// ------------------------------- PR #2040 round 22 (pr-review F2): a REST Start Desktop ended
// Hermes Desktop ends a REST call after 30 s with a plain Error (electron/api-transport.ts
// withRequestDeadline), while the backend may still make the session: not known, so the Start
// record holds. A backend error with its envelope stays a known failure: the form stays.
test('pr-review F2: without the multi-machine door, a REST Start that Desktop timed out is not known and holds Start; an envelope failure keeps the form', async () => {
  const refused = { error: { code: 'cao_error', message: 'CAO refused to start the session.', retryable: false } }
  let started = () => { throw new Error("Error invoking remote method 'hermes:api': Error: Timed out connecting to Hermes backend after 30000ms") }
  const routes = {
    'GET /shelf': () => ({ ...shelf(UP, []), snapshot_age_seconds: 0 }),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
    'POST /sessions': () => started()
  }
  await mount(routes)
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await click(button('Start'))
  assert.equal(document.querySelector('[role=dialog]') === null, true, 'the dialog stayed open after a Start that is not known')
  assert.ok(text().includes('it is not known whether the session started'), text())
  assert.equal(button('Start session').disabled, true, 'Start is on again after a Start Desktop timed out')
  // a new load of the plugin: a backend error with its envelope is a known failure
  await act(async () => root.unmount())
  started = () => { throw new Error(`502: ${JSON.stringify(refused)}`) }
  await mount(routes)
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await click(button('Start'))
  assert.ok(document.querySelector('[role=dialog]').textContent.includes('CAO refused to start the session.'))
  assert.equal(button('Start').disabled, false, 'a known failure did not keep the form')
  assert.equal(sent('/sessions').length, 1)
})

// ------------------------------- PR #2040 round 18b: Start anyway over REST
// This branch's REST shelf route names the backend's clock as it answers (`served_at`), so the
// one-machine page gets Start anyway as the machines page does over RPC (Copilot 5065981858): the
// first answer to a read sent after the expiry gives the mark, and a later answer whose read of CAO
// began at or after it (`last_good_at`) offers Start anyway. That clock is for the mark only:
// writes over REST stay main's, with no expires_at.
test('5065981858, round 18b: one machine over REST: a snapshot from before the expiry offers no Start anyway; the next answer with a new last_good_at does', async () => {
  const unknown = { error: { code: 'result_unknown', message: 'CAO did not answer the start.', retryable: false } }
  // the poller's last good read of CAO: half a second before each answer, unless it is busy
  let readAt = () => backendNow() - 500
  let started = () => { throw new Error(`502: ${JSON.stringify(unknown)}`) }
  await mount({
    'GET /shelf': () => ({ ...shelf(UP, []), snapshot_age_seconds: 0, last_good_at: isoSeconds(readAt()) }),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
    'POST /sessions': () => started()
  })
  const held = () => document.querySelector('[data-start-held]')
  const startAnyway = () => [...document.querySelectorAll('[data-start-held] button')].find(b => b.textContent === 'Start anyway')
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await click(button('Start'))
  assert.equal(sent('/sessions').length, 1)
  assert.equal(held() && held().textContent, START_HELD)
  // before the Start's time ran out: reads of CAO offer nothing
  for (let i = 0; i < 2; i += 1) {
    monoLater(5000)
    await tick(5000)
    assert.equal(held() && held().textContent, START_HELD)
  }
  // after it: the poller is busy, each answer carries the snapshot read before the expiry
  const old = backendNow() - 500
  readAt = () => old
  monoLater(47000)
  for (let i = 0; i < 3; i += 1) {
    await tick(5000)
    assert.equal(held() && held().textContent, START_HELD, 'Start anyway on a snapshot read before the expiry')
    assert.equal(startAnyway(), undefined)
    monoLater(5000)
  }
  // the next answer with a new last_good_at, begun after the first answer after the expiry
  readAt = () => backendNow() - 500
  await tick(5000)
  assert.ok(held() && held().textContent.startsWith(START_CHECK), held() && held().textContent)
  assert.equal(button('Start session').disabled, true, 'Start anyway is the user\'s, not the read\'s')
  await click(startAnyway())
  assert.equal(held() === null, true, 'Start anyway kept the hold')
  assert.equal(button('Start session').disabled, false)
  // the next Start goes over REST as on main: its body as the form made it, no expires_at
  started = () => ({ session: 'cao-otter', conductor_id: 'c1' })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/y')
  await click(button('Start'))
  const bodies = sent('/sessions').map(c => c.body)
  assert.equal(bodies.length, 2)
  for (const body of bodies) assert.deepEqual(Object.keys(body).sort(), ['agent_profile', 'idempotency_key', 'working_directory'])
  assert.equal(bodies[1].working_directory, '/tmp/y')
})
const START_HELD = "Start is off on this machine: the last start's result is not known. It stays off until that start's time has run out and this machine has read CAO since then."
const START_CHECK = "Start is off on this machine: the last start's result is not known, and it may still have made a session. Check the shelf first: Start anyway can start that session a second time."

// =============================================================== Kiro Crew parity (PR #2048)
async function key(el, k) {
  assert.ok(el, 'element for the key exists')
  await act(async () => el.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: k, bubbles: true })))
  await flush()
}
const reads = path => calls.filter(c => c.method === 'GET' && c.path.split('?')[0] === path).length
const poll = async () => {
  // each poll schedules the next one, so run only the timers set so far (not the 15 s clock)
  for (const t of [...ticks].filter(t => t.ms !== 15000)) await act(async () => t.fn())
  await flush()
}
const PROFILES = { profiles: [{ name: 'dev', description: 'Developer Agent in a multi-agent system', provider: 'kiro_cli' }] }
/** Freeze the page clock at `ms` (the page's now follows Date.now when the shelf has no generated_at). */
async function withClock(ms, fn) {
  const real = Date.now
  Date.now = () => ms
  try {
    await fn()
  } finally {
    Date.now = real
  }
}

// ------------------------------------------------------------------- gap 1: Start Provider field
const providerInput = () => field('Provider (optional)')
const profileSelect = () => field('Profile')

test('start with a provider typed: the body includes the trimmed provider', async () => {
  await mount({ 'GET /shelf': () => shelf(UP, []), 'GET /profiles': () => PROFILES, 'POST /sessions': () => ({ session: 'cao-p1', conductor_id: 'c1' }) })
  await click(button('Start session'))
  await type(providerInput(), '  claude_code ')
  await type(field('Working directory (required)'), '/tmp/x')
  await click(button('Start'))
  const body = sent('/sessions')[0].body
  assert.equal(body.provider, 'claude_code')
  assert.equal(body.agent_profile, 'dev')
  assert.ok(text().includes('Session cao-p1 started'))
})

test('start with an empty or blank provider: no provider key in the body', async () => {
  for (const typed of ['', '   ']) {
    await mount({ 'GET /shelf': () => shelf(UP, []), 'GET /profiles': () => PROFILES, 'POST /sessions': () => ({ session: 'cao-p2', conductor_id: 'c1' }) })
    await click(button('Start session'))
    if (typed) await type(providerInput(), typed)
    await type(field('Working directory (required)'), '/tmp/x')
    await click(button('Start'))
    assert.ok(!('provider' in sent('/sessions')[0].body), `no provider key for ${JSON.stringify(typed)}`)
    await act(async () => root.unmount())
    root = null
  }
})

test('provider placeholder: the chosen profile\'s provider, else "profile default"', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev', description: '', provider: 'claude_code' }, { name: 'plain', description: '', provider: null }] })
  })
  await click(button('Start session'))
  assert.equal(providerInput().tagName, 'INPUT')
  assert.equal(providerInput().getAttribute('placeholder'), 'claude_code')
  await act(async () => {
    profileSelect().value = 'plain'
    profileSelect().dispatchEvent(new dom.window.Event('change', { bubbles: true }))
  })
  await flush()
  assert.equal(providerInput().getAttribute('placeholder'), 'profile default')
})

// -------------------------------------------------------------- gap 6: the rest of the Start dialog
test('start dialog: every field has a visible label, in the Kiro Crew order, and the profile description shows', async () => {
  await mount({ 'GET /shelf': () => shelf(UP, []), 'GET /profiles': () => PROFILES })
  await click(button('Start session'))
  assert.equal(dialog().querySelector('h2').textContent, 'Start a session')
  assert.ok(dialog().textContent.includes('Nothing is sent until you press Start.'))
  const labels = ['Profile', 'Provider (optional)', 'Working directory (required)', 'First message (optional)', 'Session name (optional)', 'Model (optional)']
  const fields = labels.map(field)
  for (let i = 1; i < fields.length; i++) {
    assert.ok(fields[i - 1].compareDocumentPosition(fields[i]) & dom.window.Node.DOCUMENT_POSITION_FOLLOWING, `${labels[i]} follows ${labels[i - 1]}`)
  }
  assert.equal(field('First message (optional)').tagName, 'TEXTAREA')
  assert.equal(field('First message (optional)').maxLength, 8000)
  assert.ok(dialog().textContent.includes('Developer Agent in a multi-agent system'))
  assert.ok(dialog().textContent.includes("Leave empty to use the profile's model, or the provider's default."))
})

test('start dialog: "Loading profiles..." while they load, "No profiles found" and Start off when there are none', async () => {
  let answer
  await mount({ 'GET /shelf': () => shelf(UP, []), 'GET /profiles': () => new Promise(r => { answer = r }) })
  await click(button('Start session'))
  assert.equal(profileSelect().textContent, 'Loading profiles...')
  assert.equal(profileSelect().disabled, true)
  await act(async () => answer({ profiles: [] }))
  await flush()
  assert.equal(profileSelect().textContent, 'No profiles found')
  assert.equal(profileSelect().disabled, true)
  await type(field('Working directory (required)'), '/tmp/x')
  assert.equal(button('Start').disabled, true, 'no profile, no Start')
})

test('start dialog: a bad session name is refused inline with the shared rule, and a good one is sent', async () => {
  await mount({ 'GET /shelf': () => shelf(UP, []), 'GET /profiles': () => PROFILES, 'POST /sessions': () => ({ session: 'ok-1', conductor_id: 'c1' }) })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  const name = field('Session name (optional)')
  await type(name, '-bad name')
  assert.equal(name.getAttribute('aria-invalid'), 'true')
  const alert = document.getElementById(name.getAttribute('aria-describedby'))
  assert.equal(alert.getAttribute('role'), 'alert')
  assert.equal(alert.textContent, 'Letters, digits, dash and underscore only, starting with a letter or digit, up to 59 characters.')
  assert.equal(button('Start').disabled, true)
  await type(name, 'a'.repeat(60))
  assert.equal(button('Start').disabled, true, 'over 59 characters')
  await type(name, 'ok-1')
  assert.equal(name.getAttribute('aria-invalid'), 'false')
  await click(button('Start'))
  assert.equal(sent('/sessions')[0].body.name, 'ok-1')
})

test('start dialog: Escape closes an empty form, not a filled one; Cancel closes a filled one', async () => {
  await mount({ 'GET /shelf': () => shelf(UP, []), 'GET /profiles': () => PROFILES })
  await click(button('Start session'))
  await key(field('Working directory (required)'), 'Escape')
  assert.equal(dialog(), null, 'nothing typed: Escape closes it')
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await key(field('Working directory (required)'), 'Escape')
  assert.ok(dialog(), 'a filled form is not thrown away by Escape')
  assert.equal(field('Working directory (required)').value, '/tmp/x')
  await click(button('Cancel'))
  assert.equal(dialog(), null)
  assert.equal(sent('/sessions').length, 0)
})

test('start: a refused start keeps the dialog with the reason; the retry keeps the key and reads the shelf again', async () => {
  let fail = true
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => PROFILES,
    'POST /sessions': () => {
      if (fail) throw { error: { code: 'invalid_request', message: 'working_directory does not exist' } }
      return { session: 's1', conductor_id: 'c1' }
    }
  })
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/nope')
  await click(button('Start'))
  assert.ok(dialog().querySelector('[role=alert]').textContent.includes('working_directory does not exist'))
  fail = false
  const before = reads('/shelf')
  await click(button('Start'))
  assert.equal(dialog(), null)
  assert.ok(reads('/shelf') > before, 'refreshed after the start')
  const keys = sent('/sessions').map(c => c.body.idempotency_key)
  assert.equal(keys[0], keys[1], 'the retry sends the same idempotency key')
})

// -------------------------------------------------------- gap 2: the error terminal and s.asks
test('a terminal in error shows on its card: the shelf cannot answer it, and no prompt is read', async () => {
  const helpers = [{ id: 'e1', label: 'helper-e', status: 'error', orphan: false }]
  await mount({ 'GET /shelf': () => tiered([session('err', { tier: 'needs_you', tier_reason: 'error', helpers })]) })
  const need = card('err').querySelector('.cs-need-error')
  assert.ok(need, 'the error block')
  assert.ok(need.textContent.trim().startsWith('helper-e reported an error about '))
  assert.ok(need.textContent.includes('The shelf cannot answer an error. Look at that terminal in CAO.'))
  assert.equal(input('Type an answer...'), null)
  assert.equal(calls.filter(c => c.path.includes('/prompt')).length, 0)
  assert.ok(card('err').className.includes('cs-err'))
})

test('the card answers what the backend lists in asks, not what it works out from terminal status', async () => {
  const helpers = [{ id: 'w9', label: 'helper-w', status: 'waiting_user_answer', orphan: false }]
  await mount({ 'GET /shelf': () => shelf(UP, [session('ap', { helpers, asks: [] })]) })
  assert.equal(card('ap').querySelector('.cs-need'), null, 'no ask listed, no answer box')
  assert.equal(calls.filter(c => c.path.includes('/prompt')).length, 0)
})

// ------------------------------------------------------------------------- gap 4: the card
test('card: an article with its name and tier, the shared tier tag, the conductor line and the section titles', async () => {
  await withClock(Date.parse(READ_AT) + 5 * 60 * 1000, async () => {
    const idle = { id: 'c-nap', label: 'c', status: 'idle', profile: 'developer', role: 'conductor', caller_id: null, last_active: READ_AT }
    await mount({
      'GET /shelf': () => tiered([
        session('pay'),
        session('nap', { tier: 'parked', tier_reason: 'idle_under_stale_hours', last_active: READ_AT, conductor: idle }),
        session('ask', { tier: 'needs_you', tier_reason: 'waiting_user_answer', asks: [] }),
        session('err', { tier: 'needs_you', tier_reason: 'error', asks: [] })
      ])
    })
    const tag = name => card(name).querySelector('[data-testid=tier-tag]')
    assert.equal(card('pay').tagName, 'ARTICLE')
    assert.equal(card('pay').getAttribute('aria-label'), 'session pay, live')
    assert.equal(tag('pay').textContent, 'LIVE')
    assert.equal(tag('nap').textContent, 'PARKED, idle 5 min')
    assert.equal(tag('nap').dataset.variant, 'muted')
    assert.equal(tag('ask').textContent, 'NEEDS YOU')
    assert.equal(tag('ask').dataset.variant, 'warn')
    assert.equal(tag('err').textContent, 'NEEDS YOU, error')
    assert.equal(tag('err').dataset.variant, 'destructive')
    assert.equal(card('pay').querySelector('.cs-cond').textContent, 'conductor (dev)processing')
    assert.equal(card('nap').querySelector('.cs-cond').textContent, 'conductor (developer)idle 5 min')
    const titles = [...document.querySelectorAll('h2.cs-sec')].map(h => h.textContent)
    assert.deepEqual(titles, ['Needs you (2)', 'Live now (1)', 'Parked, idle under 24 h (1)'])
  })
})

test('card: pressing the name opens the terminals table with the poll class', async () => {
  const helpers = [
    { id: 'h1', label: 'helper-1', status: 'idle', orphan: false },
    { id: 'h2', label: 'helper-2', status: 'idle', orphan: true, caller_id: 'dead0000' },
    { id: 'p1', label: 'peer-1', status: 'idle', orphan: false, role: 'peer', caller_id: null }
  ]
  await mount({ 'GET /shelf': () => shelf(UP, [session('pay', { helpers, poll_class: 'hot' })]) })
  const name = card('pay').querySelector('button.cs-ttl')
  assert.equal(name.getAttribute('aria-expanded'), 'false')
  await click(name)
  assert.equal(name.getAttribute('aria-expanded'), 'true')
  const det = document.getElementById(name.getAttribute('aria-controls'))
  assert.deepEqual([...det.querySelectorAll('th')].map(th => th.textContent), ['terminal', 'status', 'last_active', 'caller_id'])
  const callers = [...det.querySelectorAll('tbody tr td:last-child')].map(td => td.textContent)
  assert.deepEqual(callers, ['none', 'c-pay', 'dead0000 (gone)', 'none (peer)'])
  assert.ok(det.textContent.includes('Status is read off the screen, so treat it as a hint. last_active is the better clock. Poll class: hot (read every poll).'))
  const chips = [...card('pay').querySelectorAll('li.cs-chip')].map(li => li.textContent)
  assert.ok(chips[1].includes('ORPHAN'), 'the orphan chip is marked')
  assert.ok(chips[2].endsWith('(peer)'), 'the peer chip says so')
  await click(name)
  assert.equal(card('pay').querySelector('table'), null)
})

test('card without a conductor: the head is an orphan chip, Ask is off and points at the note', async () => {
  const head = { id: 'o1', label: 'orphan-1', status: 'idle', profile: null, role: 'helper', caller_id: 'gone0000', orphan: true, last_active: READ_AT }
  await mount({ 'GET /shelf': () => shelf(UP, [session('lost', { conductor_missing: true, conductor: head })]) })
  const c = card('lost')
  assert.ok(c.querySelector('.cs-cond').textContent.startsWith('no conductor'))
  assert.ok(c.querySelector('li.cs-chip').textContent.includes('orphan-1'))
  const ask = button('Ask')
  assert.equal(ask.disabled, true)
  assert.equal(ask.title, 'This session has no conductor, so there is nobody to ask.')
  const note = document.getElementById(ask.getAttribute('aria-describedby'))
  assert.equal(note.textContent, 'Ask is off: with no conductor there is nobody to ask. You can still answer a waiting helper or stop the session.')
  assert.equal(button('Stop...').disabled, false, 'it can still be stopped')
})

test('card: the in-flight line names the helper the conductor waits on', async () => {
  await mount({ 'GET /shelf': () => shelf(UP, [session('pay', { in_flight: { helper_terminal_id: 'h1', label: 'helper-1' } })]) })
  assert.equal(card('pay').querySelector('.cs-hof').textContent, 'conductor working, waiting on helper helper-1')
})

// -------------------------------------------------------------------------- gap 5: the Ask form
test('ask form: opened by Ask with focus in the field, 8000 characters at most, Escape closes it', async () => {
  await mount({ 'GET /shelf': () => shelf(UP, [session('pay')]) })
  assert.equal(input('Ask the conductor...'), null, 'closed at first')
  await click(button('Ask'))
  assert.equal(button('Ask').getAttribute('aria-expanded'), 'true')
  const q = input('Ask the conductor...')
  assert.equal(document.activeElement, q, 'focus goes to the field')
  assert.equal(q.maxLength, 8000)
  assert.equal(button('Send').disabled, true, 'nothing typed')
  await key(q, 'Escape')
  assert.equal(input('Ask the conductor...'), null)
  assert.equal(button('Ask').getAttribute('aria-expanded'), 'false')
})

test('ask form: a delivered message says Sent; conflict_changed sends nothing and offers Reload', async () => {
  let code = null
  await mount({
    'GET /shelf': () => shelf(UP, [session('pay')]),
    'POST /sessions/pay/ask': () => {
      if (code) throw { error: { code, message: 'the conductor changed' } }
      return { delivery: 'delivered' }
    }
  })
  await click(button('Ask'))
  await type(input('Ask the conductor...'), 'status?')
  await click(button('Send'))
  assert.ok(button('Sent'), 'the button says Sent')
  code = 'conflict_changed'
  await type(input('Ask the conductor...'), 'again?')
  await click(button('Sent'))
  const alert = card('pay').querySelector('[role=alert]')
  assert.ok(alert.textContent.includes('This session changed, reload. Nothing was sent.'))
  const before = reads('/shelf')
  await click(button('Reload'))
  assert.ok(reads('/shelf') > before, 'Reload reads the shelf')
  code = 'cao_unreachable'
  await click(button('Sent'))
  assert.ok(card('pay').textContent.includes('the conductor changed'), 'another error shows its message on the card')
})

// -------------------------------------------------------------------- gap 7: Stop and clean up
test('stop: "Making the list..." while the plan is made, and an expired list says so', async () => {
  let answer
  await mount({
    'GET /shelf': () => shelf(UP, [session('pay')]),
    'POST /stop/plan': () => new Promise(r => { answer = r }),
    'POST /stop/execute': () => { throw { error: { code: 'plan_expired', message: 'expired' } } }
  })
  await click(button('Stop...'))
  assert.equal(dialog().querySelector('h2').textContent, 'Stop session pay?')
  assert.ok(dialog().textContent.includes('Making the list...'))
  assert.ok(dialog().textContent.includes('Nothing is stopped until you press the red button. A stopped session does not come back.'))
  const terminals = [{ id: 'c-pay', label: 'c', role: 'conductor', status: 'idle' }, { id: 'h1', label: 'helper-1', role: 'helper', status: 'idle' }]
  await act(async () => answer({ plan_id: 'p9', sessions: [{ name: 'pay', last_active: READ_AT, working: false, terminals }] }))
  await flush()
  assert.ok(dialog().querySelector('ul.cs-list').textContent.includes('stops 2 terminals: conductor, helper-1'))
  await click(dialog().querySelector('ul.cs-list input[type=checkbox]'))
  await click(button('Stop 1 session (2 terminals)'))
  assert.ok(dialog().querySelector('[role=alert]').textContent.includes('This list expired. Close the dialog and open it again.'))
  await key(dialog(), 'Escape')
  assert.equal(dialog(), null, 'closing stops nothing, so Escape closes it')
})

test('clean up stale: the footer button counts stale sessions; Select all ticks them; the results end with Done', async () => {
  const data = tiered([session('a'), session('old1', { tier: 'stale' }), session('old2', { tier: 'stale' })])
  const terms = n => Array.from({ length: n }, (_, i) => ({ id: `t${i}`, label: `t${i}`, role: i ? 'helper' : 'conductor', status: 'idle' }))
  await mount({
    'GET /shelf': () => data,
    'POST /stop/plan': () => ({ plan_id: 'ps', sessions: [{ name: 'old1', last_active: READ_AT, working: false, terminals: terms(1) }, { name: 'old2', last_active: READ_AT, working: false, terminals: terms(2) }] }),
    'POST /stop/execute': body => ({ results: body.sessions.map(s => ({ name: s.name, outcome: s.name === 'old1' ? 'stopped' : 'not_found' })) })
  })
  assert.ok(text().includes('Cleanup always asks first and starts with nothing ticked.'))
  await click(button('Clean up stale (2)...'))
  assert.deepEqual(sent('/stop/plan')[0].body, { scope: 'stale' })
  assert.equal(dialog().querySelector('h2').textContent, 'Clean up stale sessions')
  assert.equal(button('Stop 0 sessions (0 terminals)').disabled, true)
  await click(button('Select all'))
  await click(button('Stop 2 sessions (3 terminals)'))
  assert.deepEqual(sent('/stop/execute')[0].body.sessions.map(s => s.name), ['old1', 'old2'])
  assert.equal(dialog().querySelector('ul[aria-label=Results]').textContent, 'old1: stoppedold2: already gone')
  assert.equal(document.activeElement, button('Done'), 'focus moves to Done')
  assert.ok(document.querySelector('[data-testid=live-region]').textContent.includes('Stopped 1 of 2 sessions'))
  await click(button('Done'))
  assert.equal(dialog(), null)
})

test('Copilot 5097499156: without the door, a card Stop whose refresh removes the session keeps its results until Done', async () => {
  let sessions = [session('pay'), session('other')]
  const terminals = [{ id: 'c-pay', label: 'c', role: 'conductor', status: 'idle' }]
  await mount({
    'GET /shelf': () => shelf(UP, sessions),
    'POST /stop/plan': () => ({ plan_id: 'p1', sessions: [{ name: 'pay', last_active: READ_AT, working: false, terminals }] }),
    'POST /stop/execute': body => {
      sessions = [session('other')] // the stopped session is gone from the next read
      return { results: body.sessions.map(s => ({ name: s.name, outcome: 'stopped' })) }
    }
  })
  await click(button('Stop...'))
  await click(dialog().querySelector('ul.cs-list input[type=checkbox]'))
  await click(button('Stop 1 session (1 terminal)'))
  await flush()
  assert.equal(card('pay'), null, "the refresh after the stop removed the session's card")
  assert.equal(dialog().querySelector('ul[aria-label=Results]').textContent, 'pay: stopped', 'the results outlive the card')
  await click(button('Done'))
  assert.equal(dialog(), null)
})

test('clean up stale: off while nothing is stale', async () => {
  await mount({ 'GET /shelf': () => tiered([session('a')]) })
  assert.equal(button('Clean up stale (0)...').disabled, true)
})

test('hidden sessions: the page says how many it cannot show and why', async () => {
  const data = tiered([session('a')])
  data.counts.hidden_sessions = 2
  await mount({ 'GET /shelf': () => data })
  assert.ok(text().includes('2 sessions hidden (unsupported name). The shelf can only address names of letters, digits, - and _ (up to 59 characters), so it cannot show, answer or stop them. Use CAO for them.'))
})

// ----------------------------------------------------------------------- gap 8: the answer box
test('answer box: the age is "about N min", Read again reads the prompt again, an answer is 2000 characters at most', async () => {
  await withClock(Date.parse(READ_AT) + 12 * 60 * 1000, async () => {
    const state = { tail: ['Allow? [y/n]'], token: null }
    await mount({ 'GET /shelf': () => waitingShelf(READ_AT), 'GET /terminals/w1/prompt': promptRoute(state) })
    assert.equal(card('ap').querySelector('.cs-need em').textContent, 'about 12 min')
    assert.equal(input('Type an answer...').maxLength, 2000)
    const before = calls.filter(c => c.path === '/terminals/w1/prompt').length
    delete state.token
    await click(button('Read again'))
    assert.ok(calls.filter(c => c.path === '/terminals/w1/prompt').length > before)
    assert.equal(button('Read again'), undefined, 'readable now')
    assert.equal(button('Send answer').disabled, true, 'nothing typed')
  })
})

test('answer box: a refused answer shows the backend message on the card', async () => {
  const state = { tail: ['Allow? [y/n]'] }
  await mount({
    'GET /shelf': () => waitingShelf(),
    'GET /terminals/w1/prompt': promptRoute(state),
    'POST /terminals/w1/answer': () => { throw { error: { code: 'cao_error', message: 'CAO said no' } } }
  })
  await type(input('Type an answer...'), 'y')
  await click(button('Send answer'))
  assert.ok(card('ap').querySelector('[role=alert]').textContent.includes('CAO said no'))
})

test('Copilot 5109518080: an answer refused after a poll removed its box is said in the page notice', async () => {
  const state = { tail: ['Allow? [y/n]'] }
  let waiting = true
  let refuse
  await mount({
    'GET /shelf': () => (waiting ? waitingShelf() : shelf(UP, [session('ap')])),
    'GET /terminals/w1/prompt': promptRoute(state),
    'POST /terminals/w1/answer': () => new Promise((_, reject) => { refuse = reject })
  })
  await type(input('Type an answer...'), 'y')
  await click(button('Send answer'))
  waiting = false
  await poll()
  assert.equal(input('Type an answer...'), null, 'the poll removed the answer box')
  await act(async () => refuse({ error: { code: 'cao_error', message: 'CAO said no' } }))
  await flush()
  assert.ok(document.querySelector('[data-testid=live-region]').textContent.includes('CAO said no'), 'the refusal was lost with the box')
})

test('Copilot 5109518107: an Ask refused after its form was closed is said in the page notice', async () => {
  for (const [error, said] of [
    [{ code: 'conflict_changed', message: 'the conductor changed' }, 'pay: This session changed, reload. Nothing was sent.'],
    [{ code: 'cao_error', message: 'CAO said no' }, 'pay: CAO said no'],
  ]) {
    let refuse
    await mount({
      'GET /shelf': () => shelf(UP, [session('pay')]),
      'POST /sessions/pay/ask': () => new Promise((_, reject) => { refuse = reject })
    })
    await click(button('Ask'))
    await type(input('Ask the conductor...'), 'status?')
    await click(button('Send'))
    await click(button('Ask')) // close the form while the Ask is on its way
    assert.equal(input('Ask the conductor...'), null)
    await act(async () => refuse({ error }))
    await flush()
    assert.ok(document.querySelector('[data-testid=live-region]').textContent.includes(said), `${error.code} was lost with the form`)
    await act(async () => root.unmount())
    root = null
  }
})

// --------------------------------------------------------------------- gap 9: banners, empty states
test('backend down after a good read: "Lost contact" banner, the cards stay, actions say the backend is not reachable', async () => {
  let down = false
  await mount({ 'GET /shelf': () => { if (down) throw new Error('fetch failed'); return shelf(UP, [session('pay')]) } })
  down = true
  await poll()
  const banner = document.getElementById('cs-reason')
  assert.ok(banner.textContent.startsWith('Lost contact with the CAO Shelf backend.Showing the last snapshot, '))
  assert.ok(banner.textContent.endsWith(' old. Actions are off until it answers.'))
  assert.ok(card('pay'))
  assert.equal(button('Stop...').title, 'The CAO Shelf backend is not reachable.')
  assert.equal(button('Start session').disabled, true)
  assert.ok(document.querySelector('.cs-dim'), 'the cards are dimmed')
})

test('backend never answered: its own empty state with Try again', async () => {
  let ok = false
  await mount({ 'GET /shelf': () => { if (!ok) throw new Error('fetch failed'); return shelf(UP, []) } })
  assert.ok(text().includes('Cannot reach the CAO Shelf backend.|fetch failed It runs in the Hermes dashboard; check that the plugin is enabled (hermes plugins enable cao-shelf).'))
  ok = true
  await click(button('Try again'))
  assert.ok(text().includes('No CAO sessions yet.'))
})

test('CAO problems use the shared texts: a sign-in CAO, and an incompatible one with a snapshot', async () => {
  await mount({ 'GET /shelf': () => shelf({ ...DOWN, error: { code: 'cao_auth_required', message: '401' } }, []) })
  assert.ok(text().includes('This CAO needs a sign-in.|CAO answered 401 or 403: it has authentication on.'))
  await act(async () => root.unmount())
  root = null
  const incompatible = { ...DOWN, error: { code: 'cao_incompatible', message: 'no sessions key' } }
  await mount({ 'GET /shelf': () => shelf(incompatible, [session('pay')], { stale: true, lastGood: READ_AT }) })
  assert.ok(document.getElementById('cs-reason').textContent.startsWith('CAO at http://127.0.0.1:9889 answered in a shape this version does not understand: no sessions key'))
})

test('the poll sends the last revision; an unchanged answer keeps the cards', async () => {
  let n = 0
  await mount({ 'GET /shelf': () => (n++ === 0 ? shelf(UP, [session('pay')]) : { unchanged: true, revision: 1 }) })
  assert.equal(calls.filter(c => c.path.startsWith('/shelf'))[0].path, '/shelf', 'the first read is a full read')
  await poll()
  const paths = calls.filter(c => c.path.startsWith('/shelf')).map(c => c.path)
  assert.equal(paths[paths.length - 1], '/shelf?since=1')
  assert.ok(card('pay'))
  assert.ok(text().includes('1 CAO session at a glance: what needs you, what is working, what is parked.'))
})

// ------------------------------------------------------------------------------ gap 10: the look
test('the page carries the shared stylesheet on tokens of its own, read from the Hermes theme', async () => {
  await mount({ 'GET /shelf': () => shelf(UP, [session('pay')]) })
  const css = document.querySelector('style[data-cao-shelf]').textContent
  assert.ok(css.includes('--cs-text:var(--ui-text-primary'), 'the tokens are read from the Hermes theme')
  assert.ok(css.includes('.cs-grid{'), 'the shared card grid')
  assert.equal(/var\(--(?!cs-|ui-)/.test(css), false, 'no token of the shared sheet is read under its host name')
  assert.ok(document.querySelector('.cs-root .cs-grid article.cs-card'), 'cards sit in the grid')
  assert.ok(text().includes('http://127.0.0.1:9889 · 2.x'), 'the CAO address and version line stays')
})

// ------------------------------------------- Copilot on f4a3beec (the rebase merge with #2040)
test('Copilot f4a3beec StopDialog.tsx:80: polls and clock ticks while a slow plan is read do not read it again; the list comes and its ticks stay', async () => {
  const waits = []
  const plan = { plan_id: 'p1', sessions: [{ name: 'pay', last_active: 't', working: true, terminals: [] }] }
  await mount({
    'GET /shelf': () => shelf(UP, [session('pay')]),
    'POST /stop/plan': () => new Promise(resolve => waits.push(resolve)),
    'POST /stop/execute': () => ({ results: [{ name: 'pay', outcome: 'stopped' }] })
  })
  await click(button('Stop...'))
  assert.equal(sent('/stop/plan').length, 1)
  // the card renders again: polls (a new session object each) and the 15 s clock
  for (let i = 0; i < 3; i += 1) {
    await poll()
    await tick(15000)
  }
  assert.equal(sent('/stop/plan').length, 1, 'a render of the card read the plan again')
  assert.ok(dialog().textContent.includes('Making the list...'))
  await act(async () => waits[0](plan))
  await flush()
  assert.ok(!dialog().textContent.includes('Making the list...'), 'the first plan\'s answer was dropped')
  await click(dialog().querySelector('ul.cs-list input[type=checkbox]'))
  await click(dialog().querySelector('[data-testid=ack]'))
  await poll()
  await tick(15000)
  assert.equal(sent('/stop/plan').length, 1)
  assert.equal(dialog().querySelector('ul.cs-list input[type=checkbox]').checked, true, 'the tick was lost')
  assert.equal(button('Stop 1 session (0 terminals)').disabled, false)
  await click(button('Stop 1 session (0 terminals)'))
  assert.equal(sent('/stop/execute')[0].body.plan_id, 'p1')
})

test('Copilot f4a3beec App.tsx:434: Clean up stale reads its plan once, through polls and clock ticks', async () => {
  const waits = []
  const stale = () => {
    const s = shelf(UP, [session('old', { tier: 'stale' })])
    s.counts.by_tier = { needs_you: 0, live: 0, parked: 0, stale: 1 }
    return s
  }
  await mount({
    'GET /shelf': stale,
    'POST /stop/plan': () => new Promise(resolve => waits.push(resolve))
  })
  await click(button('Clean up stale (1)...'))
  for (let i = 0; i < 3; i += 1) {
    await poll()
    await tick(15000)
  }
  assert.equal(sent('/stop/plan').length, 1, 'a render of the page read the plan again')
  await act(async () => waits[0]({ plan_id: 'p9', sessions: [{ name: 'old', last_active: 't', working: false, terminals: [] }] }))
  await flush()
  assert.ok(dialog().querySelector('ul.cs-list input[type=checkbox]'), 'the plan did not show')
})

test('Copilot f4a3beec AskForm.tsx:32: without the multi-machine door, an Ask on its way is the page\'s: a closed and reopened form sends no second one, and Stop waits', async () => {
  let answer = null
  await mount({
    'GET /shelf': () => shelf(UP, [session('pay')]),
    'POST /sessions/pay/ask': () => new Promise(resolve => { answer = resolve })
  })
  await click(button('Ask'))
  await type(input('Ask the conductor...'), 'status?')
  await click(button('Send'))
  assert.equal(sent('/sessions/pay/ask').length, 1)
  assert.equal(button('Stop...').disabled, true, 'Stop is on while the Ask is on its way')
  await click(button('Ask')) // close the form
  assert.equal(input('Ask the conductor...'), null)
  await click(button('Ask')) // and open it again
  await type(input('Ask the conductor...'), 'status again?')
  assert.equal(button('Send').disabled, true, 'the reopened form offers a second Ask')
  await click(button('Send'))
  assert.equal(sent('/sessions/pay/ask').length, 1, 'a second Ask was sent')
  assert.equal(button('Stop...').disabled, true)
  await act(async () => answer({ delivery: 'delivered' }))
  await flush()
  assert.equal(button('Stop...').disabled, false, 'Stop stayed off after the Ask settled')
  assert.equal(button('Send').disabled, false)
})

test('Copilot f4a3beec App.tsx:125: on a quiet shelf the revision poll answers "unchanged"; while a Start is not known the page reads in full, so Start anyway comes', async () => {
  const unknown = { error: { code: 'result_unknown', message: 'CAO did not answer the start.', retryable: false } }
  const full = () => ({ ...shelf(UP, []), snapshot_age_seconds: 0, last_good_at: isoSeconds(backendNow() - 500) })
  await mount({
    // the backend's answer to a poll with its revision: nothing of the sessions changed
    'GET /shelf': () => (calls[calls.length - 1].path.includes('since=') ? { revision: 1, unchanged: true } : full()),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
    'POST /sessions': () => { throw new Error(`502: ${JSON.stringify(unknown)}`) }
  })
  await poll()
  const shelfPaths = (from = 0) => calls.slice(from).filter(c => c.path.startsWith('/shelf')).map(c => c.path)
  assert.ok(shelfPaths().includes('/shelf?since=1'), 'the poll sends its revision')
  await click(button('Start session'))
  await type(field('Working directory (required)'), '/tmp/x')
  await click(button('Start'))
  const held = () => document.querySelector('[data-start-held]')
  assert.equal(held() && held().textContent, START_HELD)
  const from = calls.length
  monoLater(50000) // past the Start's time
  for (let i = 0; i < 3; i += 1) {
    await poll()
    monoLater(5000)
  }
  assert.ok(held() && held().textContent.startsWith(START_CHECK), held() && held().textContent)
  assert.ok(shelfPaths(from).slice(0, 2).every(p => p === '/shelf'), 'a revision poll while the Start waited for a read')
  await click([...document.querySelectorAll('[data-start-held] button')].find(b => b.textContent === 'Start anyway'))
  const after = calls.length
  await poll()
  await poll()
  assert.ok(shelfPaths(after).includes('/shelf?since=1'), 'the revision poll did not come back')
})
