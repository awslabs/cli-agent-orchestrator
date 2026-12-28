// Page tests for desktop/plugin.js: the page is rendered in jsdom with React (the version of the
// Hermes desktop app) against a scripted plugin API, and each test drives it as a user would.
//
//   cd apps/cao-shelf/hermes/tests/page && npm ci && npm test
import assert from 'node:assert/strict'
import { register } from 'node:module'
import { afterEach, beforeEach, test } from 'node:test'
import { JSDOM } from 'jsdom'
import { createHash } from 'node:crypto'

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
      calls.push({ path, method: opts.method || 'GET', body: opts.body })
      const handler = routes[`${opts.method || 'GET'} ${path}`]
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

function shelf(cao, sessions, { stale = false, lastGood = cao.reachable ? READ_AT : null } = {}) {
  return {
    cao,
    sessions,
    stale_snapshot: stale,
    last_good_at: lastGood,
    counts: { by_tier: { needs_you: 0, live: sessions.length, parked: 0, stale: 0 } },
    // the backend always sends the thresholds (shelf.schema.json); the tier labels read stale_hours
    thresholds: { stale_hours: 24 }
  }
}

function session(name, extra = {}) {
  return { name, tier: 'live', conductor: { id: `c-${name}`, status: 'processing', profile: 'dev' }, helpers: [], ...extra }
}

beforeEach(() => {
  root = null
  localStorage.clear()
})

afterEach(async () => {
  if (root) await act(async () => root.unmount())
})

// ----------------------------------------------------------------------------- CAO down states
test('CAO down and never read: says CAO is not reachable, not "No sessions", actions off', async () => {
  await mount({ 'GET /shelf': () => shelf(DOWN, []) })
  assert.ok(text().includes('CAO is not reachable|'))
  assert.ok(!text().includes('No sessions'))
  assert.equal(button('Start session').disabled, true)
})

test('CAO down since startup, shelf marked stale by the poller: still "not reachable", no last-read banner', async () => {
  // Poller._fail marks the empty first-failure shelf stale on the next failure; last_good_at stays null.
  await mount({ 'GET /shelf': () => shelf(DOWN, [], { stale: true, lastGood: null }) })
  assert.ok(text().includes('CAO is not reachable|'))
  assert.ok(!text().includes('No sessions'))
  assert.ok(!text().includes('Showing the last read'))
})

test('CAO down with an earlier read: the cards stay, every action is off', async () => {
  await mount({ 'GET /shelf': () => shelf(DOWN, [session('pay')], { stale: true, lastGood: READ_AT }) })
  assert.ok(text().includes('Showing the last read'))
  assert.ok(text().includes('pay'))
  for (const label of ['Start session', 'Stop…', 'Ask']) {
    assert.equal(button(label).disabled, true, `${label} is off`)
    assert.equal(button(label).title, 'CAO is not reachable.', `${label} says why`)
  }
})

test('CAO up with no sessions: "No sessions" and Start on', async () => {
  await mount({ 'GET /shelf': () => shelf(UP, []) })
  assert.ok(text().includes('No sessions'))
  assert.equal(button('Start session').disabled, false)
})

// ------------------------------------------------------------------------------- session card
test('more than five helpers: five chips and "+N more" listing the rest, orphans included', async () => {
  const helpers = Array.from({ length: 7 }, (_, i) => ({ id: `h${i}`, label: `helper-${i}`, status: 'idle', orphan: i === 6 }))
  await mount({ 'GET /shelf': () => shelf(UP, [session('pay', { helpers })]) })
  assert.ok(text().includes('helper-4'))
  assert.ok(!text().includes('helper-5 '))
  const more = [...document.querySelectorAll('span')].find(s => s.textContent === '+2 more')
  assert.ok(more)
  assert.ok(more.title.includes('helper-5 idle') && more.title.includes('orphan helper-6'))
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
    await type(input('Ask the conductor'), 'status?')
    await click(button('Ask'))
    assert.deepEqual(sent('/sessions/pay/ask')[0].body, { message: 'status?', conductor_id: 'c-pay' })
    assert.ok(text().includes(said), `${delivery} -> ${said}`)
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
  await click(button('Stop…'))
  assert.equal(button('Stop session').disabled, true)
  await click(button('Stop session'))
  assert.equal(sent('/stop/execute').length, 0, 'nothing is sent before the tick')
  await click(document.querySelector('[role=dialog] input[type=checkbox]'))
  assert.equal(button('Stop session').disabled, false)
  await click(button('Stop session'))
  assert.equal(sent('/stop/execute')[0].body.sessions[0].acknowledge_working, true)
  assert.ok(text().includes('pay: stopped'))
})

test('stopping an idle session: no acknowledgement asked or sent', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, [session('idle1')]),
    'POST /stop/plan': () => ({ plan_id: 'p2', sessions: [{ name: 'idle1', last_active: 't', working: false, terminals: [] }] }),
    'POST /stop/execute': () => ({ results: [{ name: 'idle1', outcome: 'stopped' }] })
  })
  await click(button('Stop…'))
  assert.equal(document.querySelector('[role=dialog] input[type=checkbox]'), null)
  await click(button('Stop session'))
  assert.ok(!('acknowledge_working' in sent('/stop/execute')[0].body.sessions[0]))
})

test('a skipped stop shows the outcome in words and the reason; a missing result is "not confirmed"', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, [session('chg')]),
    'POST /stop/plan': () => ({ plan_id: 'p3', sessions: [{ name: 'chg', last_active: 't', working: false, terminals: [] }] }),
    'POST /stop/execute': () => ({ results: [{ name: 'chg', outcome: 'skipped_changed', message: 'last_active moved' }] })
  })
  await click(button('Stop…'))
  await click(button('Stop session'))
  assert.ok(text().includes('chg: skipped, it changed since the list was made (last_active moved)'))
  await act(async () => root.unmount())

  await mount({
    'GET /shelf': () => shelf(UP, [session('nr')]),
    'POST /stop/plan': () => ({ plan_id: 'p4', sessions: [{ name: 'nr', last_active: 't', working: false, terminals: [] }] }),
    'POST /stop/execute': () => ({ results: [] })
  })
  await click(button('Stop…'))
  await click(button('Stop session'))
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
  await type(input('Working directory'), '/tmp/x')
  await click(button('Start'))
  assert.equal(sent('/sessions')[0].body.working_directory, '/tmp/x')
  assert.ok(text().includes('Started cao-quiet-otter'))
})

// --------------------------------------------------------------------------------------- answer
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
      prompt_token: tokenOf(state)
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
  assert.ok(text().includes('helper-a asks: Allow? [y/n]'))
  assert.ok(text().includes('Sends at once:'))
  assert.ok(button('Approve') && button('Deny'))
  assert.ok(text().includes('Last 2 lines') && text().includes('Running tool: rm -rf build'))
  await click(button('Approve'))
  assert.deepEqual(sent('/terminals/w1/answer')[0].body, {
    answer: 'y',
    expect_status: 'waiting_user_answer',
    prompt_token: tokenOf(state)
  })
  assert.ok(text().includes('helper-a: answered'))
})

test('a malformed suggestion is not offered and does not break the page', async () => {
  const state = { tail: ['Allow? [y/n]'], suggested: ['y', null, { label: 'Approve' }, { label: 'Deny', send: 'n' }] }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  assert.ok(button('Deny'))
  assert.equal(button('Approve'), undefined)
})

test('a new question on the same terminal is read by the refresh and clears a typed answer', async () => {
  const state = { tail: ['Running tool: rm -rf build', 'Allow? [y/n]'] }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  await type(input('Answer'), 'yes do it')
  state.tail = ['Running tool: git push --force', 'Allow? [y/n]']
  await tick(10000)
  assert.ok(text().includes('git push --force'))
  assert.equal(input('Answer').value, '')
  assert.ok(text().includes('The question changed.'))
  assert.equal(button('Answer').disabled, true)
})

test('a read error between two questions does not let the old typed answer through', async () => {
  const state = { tail: ['Running tool: rm -rf build', 'Allow? [y/n]'] }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  await type(input('Answer'), 'y')

  state.fail = true
  await tick(10000)
  assert.ok(text().includes('The question could not be read: CAO timed out'))
  assert.equal(button('Answer').disabled, true, 'no answer while the question is unknown')

  state.fail = false
  state.tail = ['Running tool: git push --force', 'Allow? [y/n]']
  await tick(10000)
  assert.ok(text().includes('git push --force'))
  assert.equal(input('Answer').value, '', 'the answer typed for the old question is gone')
  assert.ok(text().includes('The question changed.'))
})

test('a read with no token between two questions does not let the old typed answer through', async () => {
  // pr-review F1 on #1688: a draft for A, then a read while the terminal works, then B.
  const state = { tail: ['Running tool: rm -rf build', 'Allow? [y/n]'] }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  await type(input('Answer'), 'y')

  state.tail = []
  state.token = null // no question on screen for one read
  await tick(10000)
  await type(input('Answer'), 'y') // typed while no question is shown

  delete state.token
  state.tail = ['Running tool: git push --force', 'Allow? [y/n]']
  await tick(10000)
  assert.ok(text().includes('git push --force'))
  assert.equal(input('Answer').value, '', 'the answer typed for A is gone before B can be answered')
  assert.ok(text().includes('The question changed.'))
})

test('the same question read again after an error keeps the typed answer', async () => {
  const state = { tail: ['Allow? [y/n]'] }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  await type(input('Answer'), 'y')
  state.fail = true
  await tick(10000)
  state.fail = false
  await tick(10000)
  assert.equal(input('Answer').value, 'y')
  assert.ok(!text().includes('The question changed.'))
  assert.equal(button('Answer').disabled, false)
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
  assert.ok(text().includes('helper-a asks: second?'))
})

test('answering a terminal that is no longer waiting says nothing was sent', async () => {
  const state = { tail: ['Allow? [y/n]'] }
  await mount({
    'GET /shelf': () => waitingShelf(),
    'GET /terminals/w1/prompt': promptRoute(state),
    'POST /terminals/w1/answer': () => ({ error: { code: 'not_waiting', message: 'that terminal is no longer waiting' } })
  })
  await type(input('Answer'), 'y')
  await click(button('Answer'))
  assert.ok(text().includes('helper-a is no longer waiting. Nothing was sent.'))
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
  await type(input('Answer'), 'y')
  const before = reads()
  await click(button('Answer'))
  await tick(0)
  assert.ok(text().includes('helper-a asks something new. Nothing was sent.'))
  assert.ok(reads() > before, 'read again at once, not at the next refresh')
  assert.ok(text().includes('git push --force'))
  assert.equal(input('Answer').value, '')
  assert.ok(text().includes('The question changed.'))
})

test('the same text asked again (a new prompt_token) also clears a typed answer', async () => {
  const state = { tail: ['Allow? [y/n]'], gen: 4 }
  await mount({ 'GET /shelf': () => waitingShelf(), 'GET /terminals/w1/prompt': promptRoute(state) })
  await type(input('Answer'), 'y')
  state.gen = 6
  await tick(10000)
  assert.equal(input('Answer').value, '')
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
  await type(input('Answer'), 'y')
  assert.equal(button('Answer').disabled, true)
  assert.equal(button('Approve').disabled, true)
  assert.ok(text().includes('The question has no readable text yet'))
})

test('already_answered: nothing was sent, the prompt is read again, the typed answer is gone', async () => {
  const state = { tail: ['Allow? [y/n]'] }
  await mount({
    'GET /shelf': () => waitingShelf(),
    'GET /terminals/w1/prompt': promptRoute(state),
    'POST /terminals/w1/answer': () => ({ error: { code: 'already_answered', message: 'answered' } })
  })
  const reads = () => calls.filter(c => c.path === '/terminals/w1/prompt').length
  await type(input('Answer'), 'y')
  const before = reads()
  await click(button('Answer'))
  await tick(0)
  assert.ok(text().includes('helper-a was answered moments ago. Nothing was sent.'))
  assert.ok(reads() > before)
  assert.equal(input('Answer').value, '')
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
  await type(input('Working directory'), '/tmp/x')
  await type(input('Model (optional)'), 'claude-sonnet-4-20250514')
  await click(button('Start'))
  const body = sent('/sessions')[0].body
  assert.equal(body.model, 'claude-sonnet-4-20250514')
  assert.equal(body.working_directory, '/tmp/x')
  assert.ok(text().includes('Started cao-m1'))
})

test('start with an empty model: no model key in the body', async () => {
  await mount({
    'GET /shelf': () => shelf(UP, []),
    'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
    'POST /sessions': () => ({ session: 'cao-m2', conductor_id: 'c1' })
  })
  await click(button('Start session'))
  await type(input('Working directory'), '/tmp/x')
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
  await type(input('Working directory'), '/tmp/x')
  await type(input('Model (optional)'), 'bad model!')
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
  await type(input('Working directory'), '/tmp/x')
  await type(input('Model (optional)'), 'some-model')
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
  const modelInput = input('Model (optional)')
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
  assert.ok(card('old').className.includes('opacity-60'))
  assert.equal(card('a').dataset.stale, undefined)
  assert.ok(!card('a').className.includes('opacity-60'))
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

test('every tier that holds sessions hidden: the empty state says the tiers are hidden', async () => {
  await mount({ 'GET /shelf': () => tiered([session('a')]) })
  await click(tierButton('live'))
  assert.ok(text().includes('No sessions|Start one here, or launch one with cao. The tiers that hold sessions are hidden.'))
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
  await type(input('Ask the conductor'), 'status?')
  await click(button('Ask'))
  assert.ok(text().includes(said))
  assert.equal(input('Ask the conductor').value, '')
  assert.equal(button('Ask').disabled, true)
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
  await type(input('Working directory'), '/tmp/x')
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
  await type(input('Working directory'), '/tmp/x')
  await click(button('Start'))
  assert.equal(document.querySelector('[role=dialog]') === null, true, 'the dialog stayed open after a Start that is not known')
  assert.ok(text().includes('it is not known whether the session started'), text())
  assert.equal(button('Start session').disabled, true, 'Start is on again after a Start Desktop timed out')
  // a new load of the plugin: a backend error with its envelope is a known failure
  await act(async () => root.unmount())
  started = () => { throw new Error(`502: ${JSON.stringify(refused)}`) }
  await mount(routes)
  await click(button('Start session'))
  await type(input('Working directory'), '/tmp/x')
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
  await type(input('Working directory'), '/tmp/x')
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
  await type(input('Working directory'), '/tmp/y')
  await click(button('Start'))
  const bodies = sent('/sessions').map(c => c.body)
  assert.equal(bodies.length, 2)
  for (const body of bodies) assert.deepEqual(Object.keys(body).sort(), ['agent_profile', 'idempotency_key', 'working_directory'])
  assert.equal(bodies[1].working_directory, '/tmp/y')
})
const START_HELD = "Start is off on this machine: the last start's result is not known. It stays off until that start's time has run out and this machine has read CAO since then."
const START_CHECK = "Start is off on this machine: the last start's result is not known, and it may still have made a session. Check the shelf first: Start anyway can start that session a second time."

