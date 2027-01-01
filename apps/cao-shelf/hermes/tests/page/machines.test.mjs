// Page tests for several connected machines: desktop/plugin.js in jsdom, with the SDK's `host`
// scripted as Hermes Desktop with two (or more) machines. Each fake machine has its own backend,
// reached only through host.requestProfile on that machine's route.
//
//   cd apps/cao-shelf/hermes/tests/page && npm ci && npm test
import assert from 'node:assert/strict'
import { register } from 'node:module'
import { afterEach, beforeEach, test } from 'node:test'
import { JSDOM } from 'jsdom'

register('./hooks.mjs', import.meta.url)

// an http origin, so the page's localStorage (the tier choice) works as in the desktop app
const dom = new JSDOM('<!doctype html><div id="root"></div>', { pretendToBeVisual: true, url: 'http://localhost/' })
globalThis.window = dom.window
globalThis.document = dom.window.document
Object.defineProperty(globalThis, 'localStorage', { value: dom.window.localStorage, configurable: true })
globalThis.IS_REACT_ACT_ENVIRONMENT = true

const { act } = await import('react')
const { createRoot } = await import('react-dom/client')
// the module the page gets for '@hermes/plugin-sdk' (hooks.mjs), so the tests script its `host`
const { host } = await import('./sdk-stub.mjs')
const plugin = (await import('../../desktop/plugin.js')).default

// ------------------------------------------------------------------------------------ harness
let root = null
let ticks = []
let rest = []
let rpc = []
// every gateway call with the route's profile and deadline; the route reads; the socket retains
let calls = []
let routeReads = []
let retains = []
let focus = null
const setFocus = owner => { focus = owner }
// the page's monotonic clock (performance.now), which the test moves on (`monoLater`); never back
const realPerf = performance.now.bind(performance)
let monoSkew = 0
performance.now = () => realPerf() + monoSkew
const monoLater = ms => { monoSkew += ms }
// a machine's wall clock, which moves on with the page's (`monoLater`); `clock`: ms it is off
const machineNow = (m = {}) => Date.now() + monoSkew + (m.clock ?? 0)
// the backend's ISO time, as tiering._iso writes it (whole seconds)
const isoSeconds = ms => new Date(ms).toISOString().replace(/\.\d{3}Z$/, 'Z')
// the page's render of the last mount: `reopen` renders it again without loading the plugin again
let lastPage = null
// the last mount's arguments: a new load of the plugin mounts it again with them
let lastMount = null

const RPC = 'plugin.cao-shelf.'
// Each Start first asks its machine's backend how long it may take (#2048: the
// `profiles.start_timeout` method, `GET /profiles/{name}/start-timeout` over REST). A fake backend
// without its own answer gives this wait: 30 s, whose page deadline is the fixed Start deadline
// (`RPC_TIMEOUT_MS.start`, 47 s), so the tests of main keep their times.
const START_WAIT = { start_timeout_seconds: 30 }
const START_PROFILE_MOVED = "This machine's Hermes profile changed since Start opened, so nothing was sent. Open Start again."
const FOCUSED_CANNOT_START = "The default machine cannot start a session now. Choose a machine."
const route = id => ({ connectionId: id, mode: id === 'local' ? 'local' : 'remote', profile: 'default', targetProfile: 'default' })

async function flush() {
  for (let i = 0; i < 4; i++) await act(() => new Promise(resolve => setTimeout(resolve, 0)))
  // the Kiro Crew card (#2048) puts main's always-shown controls one press away: open each card's
  // Ask form, and tick the sessions an open Stop dialog lists, as main's card and dialog showed them
  const closed = [...document.querySelectorAll('[data-session] .cs-acts button[aria-expanded="false"]')]
    .filter(b => b.textContent === 'Ask' && !b.disabled)
  const unticked = [...document.querySelectorAll('[role=dialog] .cs-list input[type=checkbox]')].filter(c => !c.checked && !c.disabled)
  if (closed.length === 0 && unticked.length === 0) return
  await act(async () => {
    for (const b of closed) b.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
    for (const c of unticked) c.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }))
  })
  for (let i = 0; i < 2; i++) await act(() => new Promise(resolve => setTimeout(resolve, 0)))
}

/** Render the page with `machines`: { id: { label, kind, reachable, error, routes, offline,
 *  servesAs, backend: { <bare method>: params => result }, byProfile: { <profile>: backend } } }. A
 *  machine without `backend` has no cao-shelf plugin: its gateway answers -32601. `byProfile` is the
 *  backend of another Hermes profile on that machine. Each answer names the profile it was served in
 *  (`served_profile`), as the plugin's handlers do: the route's own, or `servesAs` (a gateway
 *  launched as that named profile), and the backend's clock (`served_at`; `clock`: ms it is off the
 *  test's). `focused` is the focused chat's owner (setFocus changes it),
 *  `active` the window's own connection. `restRoutes` answer pluginCtx.rest, which goes to the
 *  focused agent's machine; its shelf answers name the backend's clock as this branch's REST route
 *  does (`served_at`), or, with `restClock: false`, do not (`main`'s backend). `retain: false`
 *  mounts a Desktop without retainProfileSocket. `hang`: the roster never answers. `routesWait`: a
 *  promise each read of a machine's routes waits for (routes that are slow to read), or a function
 *  that gives it for each read. */
async function mount(args) {
  lastMount = args
  const { machines, focused = null, active = null, restRoutes = {}, retain = true, hang = false, restClock = true, routesWait = null } = args
  ticks = []
  rest = []
  rpc = []
  calls = []
  routeReads = []
  retains = []
  focus = focused
  for (const key of Object.keys(host)) delete host[key]
  host.agents = async () => ({
    agents: [],
    sources: Object.entries(machines).map(([id, m]) => ({
      connectionId: id,
      label: m.label,
      kind: m.kind || (id === 'local' ? 'local' : 'remote'),
      reachable: m.reachable !== false,
      ...(m.error ? { error: m.error } : {})
    }))
  })
  host.profileRoutes = async connectionId => {
    routeReads.push(connectionId)
    // a function: each read of the routes asks it for the promise to wait for (null: none)
    const wait = typeof routesWait === 'function' ? routesWait(connectionId) : routesWait
    if (wait) await wait
    const all = Object.entries(machines).flatMap(([id, m]) => m.routes || [route(id)])
    return connectionId === undefined ? all : all.filter(r => r.connectionId === connectionId)
  }
  host.requestProfile = async (r, method, params = {}, timeoutMs, options) => {
    rpc.push({ machine: r.connectionId, method, params, options })
    calls.push({ machine: r.connectionId, profile: r.profile, method, timeoutMs })
    const m = machines[r.connectionId]
    if (m.offline) throw new Error('connect ECONNREFUSED')
    const backend = (m.byProfile && m.byProfile[r.profile]) || m.backend
    const bare = method.slice(RPC.length)
    const handler = backend && (backend[bare] || (bare === 'profiles.start_timeout' ? () => START_WAIT : undefined))
    if (!method.startsWith(RPC) || !handler) {
      throw Object.assign(new Error(`unknown method: ${method} — not available on this Hermes backend`), { code: -32601 })
    }
    let result = await handler(params)
    // `servesAs: null`: a backend that cannot tell which profile it serves
    const served = 'servesAs' in m ? m.servesAs : r.targetProfile
    // and this backend's clock as it answers (`served_at`, ms): `clock` shifts it from the test's
    const servedAt = machineNow(m)
    if (method === `${RPC}shelf`) result = readJustNow(result, servedAt)
    return result && typeof result === 'object' && !Array.isArray(result) ? { ...result, served_profile: served, served_at: servedAt } : result
  }
  // this branch's REST shelf route names the backend's clock as it answers, as the RPC door does
  const restStamp = (path, method, result) => {
    if (!restClock || method !== 'GET' || !path.startsWith('/shelf') || !result || typeof result !== 'object') return result
    const servedAt = machineNow()
    return { ...readJustNow(result, servedAt), served_at: servedAt }
  }
  if (hang) host.agents = () => new Promise(() => {})
  host.activeConnectionId = () => active
  host.state = { focusedSessionOwner: { get: () => focus } }
  if (retain) {
    host.retainProfileSocket = r => {
      const entry = { connectionId: r.connectionId, profile: r.profile, released: 0 }
      retains.push(entry)
      return () => { entry.released++ }
    }
  }

  let page = null
  plugin.register({
    rest: (path, opts = {}) => {
      // a write is recorded by its route; its query (a Start's told wait) is kept as `query`
      const [route, query] = (opts.method || 'GET') === 'GET' ? [path, undefined] : path.split('?')
      rest.push({ path: route, query, method: opts.method || 'GET', body: opts.body })
      const handler = restRoutes[`${opts.method || 'GET'} ${path}`] ??
        restRoutes[`${opts.method || 'GET'} ${path.split('?')[0]}`] ??
        (/^\/profiles\/[^/]+\/start-timeout\?/.test(path) && (opts.method || 'GET') === 'GET' ? () => START_WAIT : undefined)
      return handler ? Promise.resolve(handler(opts.body)).then(r => restStamp(path, opts.method || 'GET', r)) : Promise.reject(new Error(`no route ${path}`))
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
  lastPage = page
  document.body.innerHTML = '<div id="root"></div>'
  root = createRoot(document.getElementById('root'))
  await act(async () => root.render(page()))
  await flush()
}

/** The user leaves the page (it unmounts) and opens it again: the plugin stays loaded. */
async function reopen() {
  await act(async () => root.unmount())
  document.body.innerHTML = '<div id="root"></div>'
  root = createRoot(document.getElementById('root'))
  await act(async () => root.render(lastPage()))
  await flush()
}

async function tick(ms) {
  for (const t of ticks.filter(t => t.ms === ms)) await act(async () => t.fn())
  await flush()
}

const text = () => document.body.textContent
const section = id => document.querySelector(`[data-machine="${id}"]`)
const status = id => document.querySelector(`[data-machine-status="${id}"]`)?.textContent
const buttonIn = (el, label) => el && [...el.querySelectorAll('button')].find(b => b.textContent === label)
const button = label => buttonIn(document.body, label)
const dialog = () => document.querySelector('[role=dialog]')
/** The control of the Start dialog's field whose label starts with `start`. */
const fieldOf = start => {
  const label = [...document.querySelectorAll('[role=dialog] label')].find(l => l.textContent.trim().startsWith(start))
  return (label && (label.querySelector('select, input, textarea') || document.getElementById(label.htmlFor))) || undefined
}
const machineSelect = () => fieldOf('Machine')
// the profiles offered; the Kiro Crew dialog's placeholder ("Loading profiles...", "No profiles found") has no value
const profileOptions = () => [...fieldOf('Profile').querySelectorAll('option')].map(o => o.value).filter(Boolean)
const dirInput = () => fieldOf('Working directory')
/** The Stop dialog's red button (the Kiro Crew dialog names what it stops). */
const stopButton = () => [...document.querySelectorAll('[role=dialog] button')].find(b => /^Stop \d+ sessions? \(/.test(b.textContent))
/** Calls a machine's backend got, other than the poll of its shelf. */
const actionsOn = id => rpc.filter(c => c.machine === id && c.method !== `${RPC}shelf`)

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

async function choose(select, value) {
  assert.ok(select, 'select exists')
  const setter = Object.getOwnPropertyDescriptor(dom.window.HTMLSelectElement.prototype, 'value').set
  await act(async () => {
    setter.call(select, value)
    select.dispatchEvent(new dom.window.Event('change', { bubbles: true }))
  })
  await flush()
}

const READ_AT = '2026-12-14T00:00:00Z'
/** A shelf of `shelf()` that reached CAO, answered at `servedAt`: its poller's last good read
 *  began half a second before, on that clock (Poller.tick, `last_good_at`). */
const readJustNow = (result, servedAt) =>
  (result && result.last_good_at === READ_AT ? { ...result, last_good_at: isoSeconds(servedAt - 500) } : result)
const up = version => ({ reachable: true, base_url: 'http://127.0.0.1:9889', version })
const DOWN = { reachable: false, base_url: 'http://127.0.0.1:9889', error: { message: 'connection refused' } }

const asksOf = s =>
  [s.conductor, ...(s.helpers || [])]
    .filter(t => t && (t.status === 'waiting_user_answer' || t.status === 'error'))
    .map(t => ({ terminal_id: t.id, label: t.label, status: t.status, since: t.last_active ?? '', since_is_approximate: true }))

function shelf(cao, sessions) {
  return {
    cao,
    sessions: sessions.map(s => ({ asks: asksOf(s), ...s })),
    stale_snapshot: false,
    snapshot_age_seconds: 0,
    last_good_at: cao.reachable ? READ_AT : null,
    counts: { by_tier: { needs_you: 0, live: sessions.length, parked: 0, stale: 0 } },
    thresholds: { stale_hours: 24 }
  }
}

function session(name, extra = {}) {
  return { name, tier: 'live', conductor: { id: `c-${name}`, status: 'processing', profile: 'dev' }, helpers: [], ...extra }
}

const waiter = { id: 'w1', label: 'helper-a', status: 'waiting_user_answer', last_active: 't1' }
const promptOf = tail => () => ({ terminal_id: 'w1', status: 'waiting_user_answer', tail, suggested: [{ label: 'Approve', send: 'y' }], prompt_token: `1:${'a'.repeat(32)}` })

/** Two machines with a session of the same name on each. */
function twoMachines(extraA = {}, extraB = {}) {
  return {
    local: {
      label: 'MacBook',
      backend: {
        shelf: () => shelf(up('2.a'), [session('pay'), session('docs')]),
        profiles: () => ({ profiles: [{ name: 'dev-a' }] }),
        ...extraA
      }
    },
    'vm-1': {
      label: 'Build VM',
      backend: {
        shelf: () => shelf(up('2.b'), [session('pay')]),
        profiles: () => ({ profiles: [{ name: 'dev-b' }, { name: 'ops-b' }] }),
        ...extraB
      }
    }
  }
}

beforeEach(() => {
  root = null
  localStorage.clear()
})

afterEach(async () => {
  if (root) await act(async () => root.unmount())
  for (const key of Object.keys(host)) delete host[key]
})

// ------------------------------------------------------------------------------- grouping
test('two machines: one section each, with its own CAO line and its own sessions', async () => {
  await mount({ machines: twoMachines() })
  assert.ok(section('local') && section('vm-1'), 'a section for each machine')
  assert.equal(section('local').getAttribute('aria-label'), 'MacBook')
  assert.equal(section('vm-1').getAttribute('aria-label'), 'Build VM')
  assert.equal(status('local'), 'http://127.0.0.1:9889 · 2.a')
  assert.equal(status('vm-1'), 'http://127.0.0.1:9889 · 2.b')
  // `pay` is on both machines, each card under its own machine
  assert.equal(section('local').querySelectorAll('input[placeholder="Ask the conductor..."]').length, 2)
  assert.equal(section('vm-1').querySelectorAll('input[placeholder="Ask the conductor..."]').length, 1)
  assert.ok(section('local').textContent.includes('docs'))
  assert.ok(!section('vm-1').textContent.includes('docs'))
  // each machine's shelf is read from its own route, as a background call
  const polls = rpc.filter(c => c.method === `${RPC}shelf`)
  assert.deepEqual([...new Set(polls.map(c => c.machine))].sort(), ['local', 'vm-1'])
  assert.ok(polls.every(c => c.options === undefined))
})

// -------------------------------------------------------------------------- actions on B only
/** A write's params without its `expires_at`, checked: a time in the backend's clock (here the
 *  test's) after now and no later than the call's deadline from now. */
function timed(call) {
  const { expires_at: at, ...params } = call.params
  assert.equal(typeof at, 'number', `${call.method} has no expires_at`)
  const deadline = calls.find(c => c.method === call.method)?.timeoutMs ?? 0
  assert.ok(at > machineNow() - 60000 && at <= machineNow() + deadline, `${call.method} expires_at ${at}`)
  return { ...call, params }
}

test('ask on machine B goes to B only, nested, as a user action, and the notice names B', async () => {
  const machines = twoMachines(
    { ask: () => assert.fail('machine A got the ask') },
    { ask: () => ({ delivery: 'delivered' }) }
  )
  await mount({ machines, focused: { connectionId: 'local', profile: 'default' } })
  const ask = section('vm-1').querySelector('input[placeholder="Ask the conductor..."]')
  await type(ask, 'status?')
  await click(buttonIn(section('vm-1'), 'Send'))
  assert.deepEqual(actionsOn('vm-1').map(timed), [{
    machine: 'vm-1',
    method: `${RPC}ask`,
    params: { expect_profile: 'default', name: 'pay', body: { message: 'status?', conductor_id: 'c-pay' } },
    options: { spawnPriority: 'foreground' }
  }])
  assert.deepEqual(actionsOn('local'), [])
  assert.deepEqual(rest.filter(c => c.method !== 'GET'), [], 'nothing went through pluginCtx.rest')
  assert.ok(text().includes('Build VM: Message delivered to the conductor of pay.'))
})

test('answer on machine B reads the prompt from B and sends the answer to B only', async () => {
  // the same session and terminal id on both machines
  const waiting = () => shelf(up('2.x'), [session('ap', { helpers: [waiter] })])
  const machines = twoMachines(
    { shelf: waiting, prompt: promptOf(['A asks: Deploy? [y/n]']), answer: () => assert.fail('machine A got the answer') },
    { shelf: waiting, prompt: promptOf(['B asks: Delete? [y/n]']), answer: () => ({ delivered: true }) }
  )
  await mount({ machines })
  assert.ok(section('local').textContent.includes('A asks: Deploy? [y/n]'))
  assert.ok(section('vm-1').textContent.includes('B asks: Delete? [y/n]'))
  await click(buttonIn(section('vm-1'), 'Approve'))
  const answers = rpc.filter(c => c.method === `${RPC}answer`)
  assert.deepEqual(answers.map(c => c.machine), ['vm-1'])
  assert.deepEqual(timed(answers[0]).params, {
    expect_profile: 'default',
    terminal_id: 'w1',
    body: { answer: 'y', expect_status: 'waiting_user_answer', prompt_token: `1:${'a'.repeat(32)}` }
  })
  assert.ok(text().includes('Build VM: Answer sent to helper-a'))
})

test('stop on machine B: the plan and the stop go to B only', async () => {
  const plan = { plan_id: 'p1', sessions: [{ name: 'pay', last_active: 't', working: false, terminals: [] }] }
  const machines = twoMachines(
    { 'stop.plan': () => assert.fail('A planned'), 'stop.execute': () => assert.fail('A stopped') },
    { 'stop.plan': () => plan, 'stop.execute': () => ({ results: [{ name: 'pay', outcome: 'stopped' }] }) }
  )
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop...'))
  await click(stopButton())
  assert.deepEqual(actionsOn('vm-1').map(c => c.method), [`${RPC}stop.plan`, `${RPC}stop.execute`])
  assert.deepEqual(timed(actionsOn('vm-1')[0]).params, { expect_profile: 'default', body: { scope: 'named', sessions: ['pay'] } })
  assert.equal(actionsOn('vm-1')[1].params.body.plan_id, 'p1')
  assert.deepEqual(actionsOn('local'), [])
  assert.ok(text().includes('Build VM: Stopped 1 of 1 sessions'))
})

test('Copilot 5097499118: each machine has its own Clean up stale, planned and stopped on that machine, whose dialog outlives its read', async () => {
  let old = true
  const staleShelf = () => {
    const data = shelf(up('2.b'), old ? [session('pay'), session('old', { tier: 'stale' })] : [session('pay')])
    data.counts.by_tier = { needs_you: 0, live: 1, parked: 0, stale: old ? 1 : 0 }
    return data
  }
  const plan = { plan_id: 'ps', sessions: [{ name: 'old', last_active: 't', working: false, terminals: [] }] }
  const machines = twoMachines(
    { 'stop.plan': () => assert.fail('A planned'), 'stop.execute': () => assert.fail('A stopped') },
    {
      shelf: staleShelf,
      'stop.plan': () => plan,
      'stop.execute': () => { old = false; return { results: [{ name: 'old', outcome: 'stopped' }] } }
    }
  )
  await mount({ machines })
  assert.equal(buttonIn(section('local'), 'Clean up stale (0)...').disabled, true, 'nothing stale on A')
  await click(buttonIn(section('vm-1'), 'Clean up stale (1)...'))
  assert.deepEqual(timed(actionsOn('vm-1')[0]).params, { expect_profile: 'default', body: { scope: 'stale' } })
  assert.equal(dialog().querySelector('h2').textContent, 'Clean up stale sessions')
  assert.equal(buttonIn(section('local'), 'Stop...').disabled, true, 'one Stop at a time')
  await click(button('Select all'))
  await click(stopButton())
  await flush()
  assert.deepEqual(actionsOn('vm-1').map(c => c.method), [`${RPC}stop.plan`, `${RPC}stop.execute`])
  assert.deepEqual(actionsOn('local'), [])
  assert.equal(buttonIn(section('vm-1'), 'Clean up stale (0)...').disabled, true, 'the read after the stop has no stale session')
  assert.equal(dialog().querySelector('ul[aria-label=Results]').textContent, 'old: stopped')
  assert.ok(text().includes('Build VM: Stopped 1 of 1 sessions'))
  await click(button('Done'))
  assert.equal(dialog(), null)
})

// ----------------------------------------------------------------------------------- start
test('start: the Machine field defaults to the focused agent\'s machine, with that machine\'s profiles', async () => {
  const machines = twoMachines(
    { start: () => ({ session: 'cao-otter', conductor_id: 'c1' }) },
    { start: () => assert.fail('machine B got the start') }
  )
  await mount({ machines, focused: { connectionId: 'vm-1', profile: 'default' }, active: 'local' })
  await click(button('Start session'))
  assert.equal(machineSelect().value, 'vm-1')
  assert.deepEqual([...machineSelect().options].map(o => o.textContent), ['MacBook', 'Build VM'])
  assert.deepEqual(profileOptions(), ['dev-b', 'ops-b'])
  assert.equal(dirInput().placeholder, 'Working directory on Build VM')
  await type(dirInput(), '/srv/b')

  // another machine: its own profiles; the path typed for B is not kept
  await choose(machineSelect(), 'local')
  assert.deepEqual(profileOptions(), ['dev-a'])
  assert.equal(dirInput().value, '')
  assert.equal(dirInput().placeholder, 'Working directory on MacBook')
  await type(dirInput(), '/Users/me/a')
  await click(button('Start'))

  const starts = rpc.filter(c => c.method === `${RPC}start`)
  assert.deepEqual(starts.map(c => c.machine), ['local'])
  // the route's profile, for the backend's check; no `profile` or `session_id` (the gateway's own keys)
  // `background`: the backend runs it off the gateway's lane (pr-review F1 on 24d821ff)
  assert.deepEqual(Object.keys(timed(starts[0]).params), ['expect_profile', 'body', 'background'], 'a top-level profile or session_id')
  assert.equal(starts[0].params.background, true)
  assert.equal(starts[0].params.expect_profile, 'default')
  assert.equal(starts[0].params.body.agent_profile, 'dev-a')
  assert.equal(starts[0].params.body.working_directory, '/Users/me/a')
  assert.deepEqual(rpc.filter(c => c.method === `${RPC}profiles`).map(c => c.machine), ['vm-1', 'local'])
  assert.deepEqual(rest.filter(c => c.method !== 'GET'), [])
  assert.ok(text().includes('MacBook: Session cao-otter started'))
})

test('start: without a focused chat the default is the window\'s own machine; a machine that cannot start is not offered', async () => {
  await mount({ machines: twoMachines(), focused: null, active: 'vm-1' })
  await click(button('Start session'))
  assert.equal(machineSelect().value, 'vm-1')
  await click(button('Cancel'))

  await act(async () => root.unmount())
  await mount({ machines: twoMachines(), focused: null, active: null })
  await click(button('Start session'))
  assert.equal(machineSelect().value, 'local', 'no window connection: the local machine')
  await click(button('Cancel'))

  // the focused machine's CAO is down: Start offers the others, and chooses none of them
  await act(async () => root.unmount())
  await mount({ machines: twoMachines({}, { shelf: () => shelf(DOWN, []) }), focused: { connectionId: 'vm-1', profile: 'default' } })
  await click(button('Start session'))
  assert.deepEqual([...machineSelect().options].map(o => o.value), ['', 'local'])
  assert.equal(machineSelect().value, '')
})

test('start: the focused agent\'s machine cannot start: no other machine is chosen, and nothing is sent until one is', async () => {
  const machines = twoMachines(
    { start: () => ({ session: 'cao-otter', conductor_id: 'c1' }) },
    { shelf: () => shelf(DOWN, []), start: () => assert.fail('B cannot start') }
  )
  await mount({ machines, focused: { connectionId: 'vm-1', profile: 'default' }, active: 'local' })
  assert.equal(status('vm-1'), 'CAO unreachable: connection refused')
  await click(button('Start session'))
  assert.equal(machineSelect().value, '', 'no machine chosen for the user')
  assert.equal(machineSelect().selectedOptions[0].textContent, FOCUSED_CANNOT_START)
  assert.equal(machineSelect().selectedOptions[0].disabled, true)
  assert.deepEqual([...machineSelect().options].map(o => o.textContent), [FOCUSED_CANNOT_START, 'MacBook'])
  assert.deepEqual(profileOptions(), [], 'no machine: no profiles read')
  await type(dirInput(), '/Users/me/a')
  assert.equal(button('Start').disabled, true)
  await click(button('Start'))
  const sent = () => rpc.filter(c => c.method === `${RPC}start` || c.method === `${RPC}profiles`)
  assert.deepEqual(sent(), [], 'a call before a machine was chosen')

  // the user chooses the machine: its profiles, then Start
  await choose(machineSelect(), 'local')
  assert.deepEqual(profileOptions(), ['dev-a'])
  await type(dirInput(), '/Users/me/a')
  await click(button('Start'))
  assert.deepEqual(sent().map(c => [c.machine, c.method]), [['local', `${RPC}profiles`], ['local', `${RPC}start`]])
  assert.ok(text().includes('MacBook: Session cao-otter started'))
})

test('start: the chosen machine stops answering while the dialog is open: Start goes off, no other machine takes its place', async () => {
  let bDown = false
  const machines = twoMachines(
    { start: () => assert.fail('machine A got the start') },
    { shelf: () => shelf(bDown ? DOWN : up('2.b'), [session('pay')]), start: () => assert.fail('B was down') }
  )
  await mount({ machines, focused: { connectionId: 'vm-1', profile: 'default' } })
  await click(button('Start session'))
  assert.equal(machineSelect().value, 'vm-1')
  await type(dirInput(), '/srv/b')
  bDown = true
  await tick(5000)
  assert.equal(status('vm-1'), 'CAO unreachable: connection refused')
  assert.equal(machineSelect().value, 'vm-1', 'still the machine the user chose')
  assert.equal(machineSelect().selectedOptions[0].textContent, 'This machine cannot start a session now.')
  assert.equal(dirInput().value, '/srv/b')
  assert.equal(button('Start').disabled, true)
  await click(button('Start'))
  assert.deepEqual(rpc.filter(c => c.method === `${RPC}start`), [])
})

// ----------------------------------------------------------------- machines that cannot be read
test('offline, no plugin, CAO down, not connected: each machine says so, and the others still work', async () => {
  const machines = {
    local: { label: 'MacBook', backend: { shelf: () => shelf(up('2.a'), [session('pay')]), ask: () => ({ delivery: 'delivered' }) } },
    'vm-off': { label: 'Old VM', reachable: false, error: 'connection timed out' },
    'vm-plain': { label: 'Plain VM' }, // Hermes without the cao-shelf plugin
    'vm-cao': { label: 'CAO VM', backend: { shelf: () => shelf(DOWN, []) } },
    'vm-gone': { label: 'Gone VM', offline: true, backend: {} }, // listed, but its gateway does not answer
    'ssh-1': { label: 'Lab box', kind: 'ssh', error: 'connect-on-demand' }
  }
  await mount({ machines })
  assert.equal(status('vm-off'), 'This machine is not reachable: connection timed out.')
  assert.equal(status('vm-plain'), 'The CAO Shelf plugin is not enabled on this machine.')
  assert.equal(status('vm-cao'), 'CAO unreachable: connection refused')
  assert.equal(status('vm-gone'), 'The CAO Shelf API on this machine is not answering: connect ECONNREFUSED')
  assert.equal(status('ssh-1'), 'Not connected. Connect to this machine, and the shelf then reads its CAO.')
  // the page never dials a machine the roster says is down, and never opens an SSH tunnel itself
  assert.deepEqual(rpc.filter(c => c.machine === 'vm-off' || c.machine === 'ssh-1'), [])

  // the working machine is not blocked
  assert.equal(status('local'), 'http://127.0.0.1:9889 · 2.a')
  await type(section('local').querySelector('input[placeholder="Ask the conductor..."]'), 'hi')
  await click(buttonIn(section('local'), 'Send'))
  assert.equal(actionsOn('local').length, 1)
  await click(button('Start session'))
  assert.deepEqual([...machineSelect().options].map(o => o.value), ['local'])
})

test('no machine can start: Start session is off and says why', async () => {
  const machines = {
    local: { label: 'MacBook', backend: { shelf: () => shelf(DOWN, []) } },
    'vm-1': { label: 'Build VM' }
  }
  await mount({ machines })
  assert.equal(button('Start session').disabled, true)
  assert.equal(button('Start session').title, 'No machine can start a session now.')
})

// --------------------------------------------------------------------------------- one machine
test('one machine: the one-machine page, over pluginCtx.rest only', async () => {
  await mount({
    machines: { local: { label: 'MacBook', backend: { shelf: () => assert.fail('RPC used with one machine') } } },
    restRoutes: { 'GET /shelf': () => shelf(up('2.a'), [session('pay')]), 'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }) }
  })
  assert.equal(document.querySelector('[data-machine]') === null, true, 'no machine sections')
  assert.deepEqual(rpc, [])
  assert.ok(rest.some(c => c.path === '/shelf'))
  assert.ok(text().includes('http://127.0.0.1:9889 · 2.a'))
  await click(button('Start session'))
  assert.equal(machineSelect() === undefined, true, 'no Machine field')
  assert.ok(dialog()?.querySelector('input[placeholder="Working directory"]'), 'the one-machine placeholder')
})

// ------------------------------------------------------------------------------ re-read, unmount
test('the machines are read again: a machine that connects later gets its own section', async () => {
  const machines = twoMachines()
  machines['ssh-1'] = { label: 'Lab box', kind: 'ssh', error: 'connect-on-demand' }
  await mount({ machines })
  assert.ok(status('ssh-1').startsWith('Not connected.'))
  machines['ssh-1'] = { label: 'Lab box', kind: 'ssh', backend: { shelf: () => shelf(up('2.c'), [session('lab')]) } }
  await tick(30000)
  assert.equal(status('ssh-1'), 'http://127.0.0.1:9889 · 2.c')
  assert.ok(section('ssh-1').textContent.includes('lab'))
})

test('after unmount, every interval the page started has been stopped, the machine read included', async () => {
  await mount({ machines: twoMachines() })
  assert.ok(ticks.some(t => t.ms === 30000), 'the machines are re-read on the host timer')
  await act(async () => root.unmount())
  root = null
  for (const t of ticks) {
    assert.ok(t.stops >= 1, `interval (ms=${t.ms}) was stopped at least once`)
  }
})

// ------------------------------------------------------------------------ review of PR #2040
const opsRoute = id => ({ ...route(id), profile: 'ops', targetProfile: 'ops' })
const deferred = () => {
  let resolve, reject
  const promise = new Promise((r, j) => { resolve = r; reject = j })
  return { promise, resolve, reject }
}
const startOptions = () => [...machineSelect().options].filter(o => !o.disabled).map(o => o.value)

test('the focus moves to another profile on the same machine: the section starts again, without the old cards', async () => {
  const work = deferred()
  const machines = twoMachines()
  machines.local.routes = [route('local'), opsRoute('local')]
  machines.local.byProfile = { ops: { shelf: () => work.promise, 'stop.plan': () => assert.fail('an old card planned on the new profile') } }
  await mount({ machines, focused: { connectionId: 'local', profile: 'default' } })
  assert.ok(section('local').textContent.includes('docs'))
  setFocus({ connectionId: 'local', profile: 'ops' })
  await tick(30000)
  // the new profile has not answered yet: nothing read from the old one is shown or acted on
  assert.equal(status('local'), 'Reading CAO…')
  assert.ok(!section('local').textContent.includes('docs'))
  assert.equal(buttonIn(section('local'), 'Stop...') === undefined, true, 'no Stop on the old cards')
  await click(button('Start session'))
  assert.deepEqual(startOptions(), ['vm-1'], 'the machine is offered again only when its new profile answers')
  await click(button('Cancel'))
  await act(async () => work.resolve(shelf(up('2.o'), [session('ops-only')])))
  await flush()
  assert.equal(status('local'), 'http://127.0.0.1:9889 · 2.o')
  assert.ok(section('local').textContent.includes('ops-only'))
  assert.deepEqual(calls.filter(c => c.machine === 'local' && c.method !== `${RPC}shelf`), [])
})

test('5070708131: the focus moves to another profile on the same machine, then Start opens before the machines are read again: no call on the old route', async () => {
  const opsProfiles = deferred()
  const machines = twoMachines({
    profiles: () => assert.fail('the old route was asked for its profiles'),
    start: () => assert.fail('the start went to the old route')
  })
  machines.local.routes = [route('local'), opsRoute('local')]
  machines.local.byProfile = {
    ops: {
      shelf: () => shelf(up('2.o'), [session('ops-only')]),
      profiles: () => opsProfiles.promise,
      start: () => ({ session: 'cao-otter', conductor_id: 'c1' })
    }
  }
  await mount({ machines, focused: { connectionId: 'local', profile: 'default' } })
  const reads = routeReads.filter(id => id === 'local').length
  // no read of the machines between the focus change and the click: the cached route is default's
  setFocus({ connectionId: 'local', profile: 'ops' })
  await click(button('Start session'))
  assert.ok(routeReads.filter(id => id === 'local').length > reads, 'the machine\'s routes were not read again')
  assert.equal(machineSelect().value, 'local', 'the focused machine is still the default')
  // the new route's profiles are not read yet: Start is off
  assert.deepEqual(profileOptions(), [])
  await type(dirInput(), '/w')
  assert.equal(button('Start').disabled, true)
  await act(async () => opsProfiles.resolve({ profiles: [{ name: 'ops-x' }] }))
  await flush()
  assert.deepEqual(profileOptions(), ['ops-x'])
  await type(dirInput(), '/w')
  await click(button('Start'))
  assert.deepEqual(
    calls.filter(c => c.machine === 'local' && c.method !== `${RPC}shelf`).map(c => [c.profile, c.method]),
    // the Start's wait is asked of the route the Start goes to, right before it (#2048)
    [['ops', `${RPC}profiles`], ['ops', `${RPC}profiles.start_timeout`], ['ops', `${RPC}start`]]
  )
  assert.ok(text().includes('MacBook: Session cao-otter started'), text())
})

test('5071389505: the focus moves to another profile while Start is open, then Start is pressed before the machines are read again: nothing is sent on either route', async () => {
  const machines = twoMachines({ start: () => assert.fail('the start went to the old route') })
  machines.local.routes = [route('local'), opsRoute('local')]
  machines.local.byProfile = {
    ops: {
      shelf: () => shelf(up('2.o'), [session('ops-only')]),
      profiles: () => assert.fail('the dialog read the new route after the route moved'),
      start: () => assert.fail('the start went to the new route')
    }
  }
  await mount({ machines, focused: { connectionId: 'local', profile: 'default' } })
  await click(button('Start session'))
  assert.equal(machineSelect().value, 'local')
  await type(dirInput(), '/w')
  assert.equal(button('Start').disabled, false)
  const before = calls.length
  const reads = routeReads.filter(id => id === 'local').length
  // no read of the machines between the focus change and the press: the dialog's adapter is default's
  setFocus({ connectionId: 'local', profile: 'ops' })
  await click(button('Start'))
  assert.deepEqual(calls.slice(before).filter(c => c.method !== `${RPC}shelf`), [], 'a request was sent')
  assert.ok(dialog().textContent.includes(START_PROFILE_MOVED), dialog().textContent)
  assert.ok(routeReads.filter(id => id === 'local').length > reads, 'the machine\'s routes were not read again')
  assert.equal(button('Start').disabled, true, 'Start is on again in the same dialog')
  await tick(30000)
  assert.deepEqual(calls.slice(before).filter(c => c.method !== `${RPC}shelf`), [], 'a request was sent later')
  assert.equal(button('Start').disabled, true)
  assert.equal(rest.filter(r => r.method !== 'GET').length, 0, 'a write went over REST')
})

const FOCUS_UNKNOWN_LINE = 'does not tell which agent is focused'
const UNREADABLE_FOCUS = [() => { throw new Error('gone') }, () => undefined, () => ({ connectionId: 'vm-1', profile: '' })]

test('5073236111: the focus cannot be read (a throw, undefined, a half owner) and the user selects a machine in Start: no Start is sent', async () => {
  for (const get of UNREADABLE_FOCUS) {
    const machines = twoMachines(
      { start: () => assert.fail('a Start went to a route the focus did not choose') },
      { start: () => assert.fail('a Start went to a route the focus did not choose') }
    )
    await mount({ machines, active: 'local' })
    host.state = { focusedSessionOwner: { get } }
    await tick(30000) // the machines are read with that focus
    // the reads go on, on the route each machine has with no focused agent
    assert.ok(section('local').textContent.includes('docs'), section('local').textContent)
    assert.ok(section('vm-1').textContent.includes('pay'), section('vm-1').textContent)
    await click(button('Start session'))
    await choose(machineSelect(), 'vm-1')
    await type(dirInput(), '/w')
    await click(button('Start'))
    assert.deepEqual(actionsOn('vm-1').filter(c => c.method === `${RPC}start`), [], 'a Start was sent')
    assert.deepEqual(actionsOn('local').filter(c => c.method === `${RPC}start`), [], 'a Start was sent')
    assert.equal(button('Start').disabled, true)
    assert.ok(dialog().textContent.includes(FOCUS_UNKNOWN_LINE), dialog().textContent)
    await act(async () => root.unmount())
    root = null
  }
})

test('5073236111: the focus stops being readable while Start is open on a machine, then Start is pressed: nothing is sent', async () => {
  for (const get of UNREADABLE_FOCUS) {
    const machines = twoMachines({}, { start: () => assert.fail('a Start went to a route the focus did not choose') })
    await mount({ machines, focused: { connectionId: 'local', profile: 'default' } })
    await click(button('Start session'))
    await choose(machineSelect(), 'vm-1')
    assert.deepEqual(profileOptions(), ['dev-b', 'ops-b'])
    await type(dirInput(), '/w')
    assert.equal(button('Start').disabled, false)
    host.state = { focusedSessionOwner: { get } }
    await click(button('Start'))
    assert.deepEqual(actionsOn('vm-1').filter(c => c.method === `${RPC}start`), [], 'a Start was sent')
    assert.ok(dialog().textContent.includes(FOCUS_UNKNOWN_LINE), dialog().textContent)
    assert.ok(!dialog().textContent.includes(START_PROFILE_MOVED), dialog().textContent)
    assert.equal(button('Start').disabled, true)
    assert.equal(rest.filter(r => r.method !== 'GET').length, 0, 'a write went over REST')
    await act(async () => root.unmount())
    root = null
  }
})

test('start: the chosen machine\'s route changes while the dialog is open: the form starts again for the new route', async () => {
  const opsProfiles = deferred()
  const machines = twoMachines({}, { start: () => assert.fail('the start went to the old route') })
  machines['vm-1'].kind = 'ssh' // a named profile on a secondary URL connection is not called (#170968)
  machines['vm-1'].routes = [route('vm-1'), opsRoute('vm-1')]
  machines['vm-1'].byProfile = {
    ops: {
      shelf: () => shelf(up('2.o'), [session('pay')]),
      profiles: () => opsProfiles.promise,
      start: () => ({ session: 'cao-otter', conductor_id: 'c1' })
    }
  }
  await mount({ machines, focused: { connectionId: 'vm-1', profile: 'default' } })
  await click(button('Start session'))
  assert.deepEqual(profileOptions(), ['dev-b', 'ops-b'])
  await type(dirInput(), '/srv/b')
  assert.equal(button('Start').disabled, false)

  setFocus({ connectionId: 'vm-1', profile: 'ops' })
  await tick(30000)
  // the new route's profiles are not read yet: the old profile and path are gone, and Start is off
  assert.equal(machineSelect().value, 'vm-1')
  assert.deepEqual(profileOptions(), [])
  assert.equal(dirInput().value, '')
  await type(dirInput(), '/srv/ops')
  assert.equal(button('Start').disabled, true)

  await act(async () => opsProfiles.resolve({ profiles: [{ name: 'ops-x' }] }))
  await flush()
  assert.deepEqual(profileOptions(), ['ops-x'])
  await click(button('Start'))
  const starts = calls.filter(c => c.method === `${RPC}start`)
  assert.deepEqual(starts.map(c => [c.machine, c.profile]), [['vm-1', 'ops']])
  assert.equal(rpc.filter(c => c.method === `${RPC}start`)[0].params.body.agent_profile, 'ops-x')
})

test('start: the new route offers no profile: no profile stays chosen, and Start stays off', async () => {
  const machines = twoMachines()
  machines['vm-1'].kind = 'ssh' // a named profile on a secondary URL connection is not called (#170968)
  machines['vm-1'].routes = [route('vm-1'), opsRoute('vm-1')]
  machines['vm-1'].byProfile = { ops: { shelf: () => shelf(up('2.o'), []), profiles: () => ({ profiles: [] }) } }
  await mount({ machines, focused: { connectionId: 'vm-1', profile: 'default' } })
  await click(button('Start session'))
  await type(dirInput(), '/srv/b')
  setFocus({ connectionId: 'vm-1', profile: 'ops' })
  await tick(30000)
  await type(dirInput(), '/srv/b')
  assert.deepEqual(profileOptions(), [])
  assert.equal(button('Start').disabled, true)
  await click(button('Start'))
  assert.deepEqual(rpc.filter(c => c.method === `${RPC}start`), [])
})

test('discovery reads that overlap: an older read that answers last does not undo a newer one', async () => {
  // a third machine that can be read keeps the machines page while vm-1 cannot be (F1)
  await mount({ machines: { ...twoMachines(), 'vm-2': { label: 'Spare', backend: { shelf: () => shelf(up('2.c'), []) } } } })
  const answers = []
  host.agents = () => new Promise(resolve => answers.push(resolve))
  await tick(30000) // read 2: slow
  await tick(30000) // read 3
  const source = (id, label, extra = {}) => ({ connectionId: id, label, kind: 'remote', reachable: true, ...extra })
  await act(async () => answers[1]({ agents: [], sources: [source('local', 'MacBook'), source('vm-2', 'Spare'), source('vm-1', 'Build VM', { reachable: false, error: 'gone' })] }))
  await flush()
  assert.equal(status('vm-1'), 'This machine is not reachable: gone.')
  await act(async () => answers[0]({ agents: [], sources: [source('local', 'MacBook'), source('vm-2', 'Spare'), source('vm-1', 'Build VM')] }))
  await flush()
  assert.equal(status('vm-1'), 'This machine is not reachable: gone.', 'the older read was dropped')
})

test('while the machines are first read, the page waits: it does not read the shelf over pluginCtx.rest', async () => {
  const roster = deferred()
  const machines = twoMachines()
  await mount({ machines, restRoutes: { 'GET /shelf': () => shelf(up('2.a'), []) } })
  await act(async () => root.unmount())
  host.agents = () => roster.promise
  rest = []
  const page = (() => { let render; plugin.register({ rest: (path, opts = {}) => { rest.push({ path, method: opts.method || 'GET' }); return Promise.reject(new Error('no route')) }, setInterval: () => () => {}, register: c => { if (c.render) render = c.render } }); return render })()
  document.body.innerHTML = '<div id="root"></div>'
  root = createRoot(document.getElementById('root'))
  await act(async () => root.render(page()))
  await flush()
  assert.deepEqual(rest, [], 'no one-machine read before the machines are known')
  assert.equal(button('Start session') === undefined, true, 'no Start session button yet')
  await act(async () => roster.resolve({ agents: [], sources: [{ connectionId: 'local', label: 'MacBook', reachable: true }, { connectionId: 'vm-1', label: 'Build VM', reachable: true }] }))
  await flush()
  assert.ok(section('local') && section('vm-1'))
  assert.deepEqual(rest, [])
})

test('a second machine connects while Start is in flight on the one-machine page: the dialog and its answer stay', async () => {
  const started = deferred()
  const machines = { local: { label: 'MacBook', backend: { shelf: () => shelf(up('2.a'), []) } } }
  await mount({
    machines,
    restRoutes: {
      'GET /shelf': () => shelf(up('2.a'), []),
      'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
      'POST /sessions': () => started.promise
    }
  })
  await click(button('Start session'))
  await type(dialog().querySelector('input[placeholder="Working directory"]'), '/w')
  await click(button('Start'))
  machines['vm-1'] = { label: 'Build VM', backend: { shelf: () => shelf(up('2.b'), []) } }
  await tick(30000)
  assert.ok(dialog(), 'the Start dialog is still open')
  assert.equal(document.querySelector('[data-machine]') === null, true, 'still the one-machine page')
  await act(async () => started.resolve({ session: 'cao-otter', conductor_id: 'c1' }))
  await flush()
  assert.equal(dialog() === null, true, 'the dialog closed')
  assert.ok(text().includes('Session cao-otter started'), 'the answer is shown')
  assert.equal(rest.filter(c => c.path === '/sessions').length, 1)
  // the next read, with no dialog open, shows both machines
  await tick(30000)
  assert.ok(section('local') && section('vm-1'))
})

test('a machine goes away while a Start dialog is open on the machines page: the dialog stays', async () => {
  const machines = twoMachines()
  await mount({ machines })
  await click(button('Start session'))
  delete machines['vm-1']
  await tick(30000)
  assert.ok(dialog(), 'the Start dialog is still open')
  assert.ok(section('local'), 'still the machines page')
  await click(button('Cancel'))
  await tick(30000)
  assert.equal(document.querySelector('[data-machine]') === null, true, 'one machine: the one-machine page')
})

test('a ready machine\'s socket is retained while its section shows; never a machine that is not connected', async () => {
  const machines = twoMachines()
  machines.local.routes = [route('local'), opsRoute('local')]
  machines['ssh-1'] = { label: 'Lab box', kind: 'ssh', error: 'connect-on-demand' }
  machines['vm-off'] = { label: 'Old VM', reachable: false, error: 'timed out' }
  await mount({ machines, focused: { connectionId: 'local', profile: 'default' } })
  assert.deepEqual(retains.map(r => [r.connectionId, r.profile]).sort(), [['local', 'default'], ['vm-1', 'default']])
  // a route change releases the old route and retains the new one
  setFocus({ connectionId: 'local', profile: 'ops' })
  await tick(30000)
  assert.deepEqual(retains.map(r => [r.connectionId, r.profile, r.released]).sort(),
    [['local', 'default', 1], ['local', 'ops', 0], ['vm-1', 'default', 0]])
  // a machine that is no longer reachable is released
  machines['vm-1'].reachable = false
  await tick(30000)
  assert.equal(retains.find(r => r.connectionId === 'vm-1').released, 1)
  await act(async () => root.unmount())
  root = null
  assert.ok(retains.every(r => r.released === 1), 'every retain released once')
})

test('a Desktop without retainProfileSocket: the page still works', async () => {
  await mount({ machines: twoMachines(), retain: false })
  assert.equal(status('vm-1'), 'http://127.0.0.1:9889 · 2.b')
})

test('the routes are read per machine, never through the ambient refresh', async () => {
  const machines = twoMachines()
  machines['ssh-1'] = { label: 'Lab box', kind: 'ssh', error: 'connect-on-demand' }
  await mount({ machines })
  assert.ok(routeReads.length > 0)
  assert.ok(routeReads.every(id => typeof id === 'string'), `every read names its machine: ${routeReads}`)
  assert.deepEqual([...new Set(routeReads)].sort(), ['local', 'vm-1'])
})

test('a change on one machine does not restart the poll of another', async () => {
  const machines = twoMachines()
  await mount({ machines })
  const polls = id => rpc.filter(c => c.machine === id && c.method === `${RPC}shelf`).length
  const before = { local: polls('local'), vm: polls('vm-1') }
  machines.local.label = 'MacBook Pro'
  await tick(30000)
  assert.equal(section('local').getAttribute('aria-label'), 'MacBook Pro')
  assert.deepEqual({ local: polls('local'), vm: polls('vm-1') }, before, 'no machine was read again at once')
})

test('writes get a deadline above the backend\'s own; the poll keeps the default', async () => {
  const plan = { plan_id: 'p1', sessions: [{ name: 'pay', last_active: 't', working: false, terminals: [] }] }
  const machines = twoMachines({}, { 'stop.plan': () => plan, 'stop.execute': () => ({ results: [{ name: 'pay', outcome: 'stopped' }] }) })
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop...'))
  await click(stopButton())
  const deadline = method => calls.find(c => c.method === `${RPC}${method}`)?.timeoutMs
  assert.equal(deadline('shelf'), undefined)
  // one session: one read for the plan; the wait for another stop, then a read and a stop
  assert.ok(deadline('stop.plan') > 12000, `stop.plan deadline ${deadline('stop.plan')}`)
  assert.ok(deadline('stop.execute') > 30000 + 2 * 12000, `stop.execute deadline ${deadline('stop.execute')}`)
})

test('the focused machine\'s Hermes has no plugin RPC: its section reads over pluginCtx.rest, as before', async () => {
  const machines = {
    local: { label: 'MacBook' }, // its gateway answers -32601
    'vm-1': twoMachines()['vm-1'],
    'vm-2': { label: 'Plain VM' }
  }
  await mount({
    machines,
    focused: { connectionId: 'local', profile: 'default' },
    restRoutes: {
      'GET /shelf': () => shelf(up('2.r'), [session('pay')]),
      'POST /sessions/pay/ask': () => ({ delivery: 'delivered' })
    }
  })
  assert.equal(status('local'), 'http://127.0.0.1:9889 · 2.r')
  assert.equal(status('vm-2'), 'The CAO Shelf plugin is not enabled on this machine.', 'another machine is not read over REST')
  await type(section('local').querySelector('input[placeholder="Ask the conductor..."]'), 'hi')
  await click(buttonIn(section('local'), 'Send'))
  assert.deepEqual(rest.filter(c => c.method === 'POST').map(c => c.path), ['/sessions/pay/ask'])
  assert.deepEqual(actionsOn('vm-1'), [])
  // once REST serves it, the section does not go back to the gateway
  const before = rpc.filter(c => c.machine === 'local').length
  await tick(5000)
  assert.equal(rpc.filter(c => c.machine === 'local').length, before)
})

// a backend in a process that does not own the profile's shelf (plugin_rpc.py): every method refuses
const ELSEWHERE = 'On this Hermes profile the CAO Shelf runs in the profile\'s plugin host, which this page cannot call.'
const elsewhere = () => ({ status: 409, error: { code: 'runtime_elsewhere', message: ELSEWHERE, retryable: false } })
const refusing = label => ({
  label,
  backend: { shelf: elsewhere, profiles: elsewhere, ask: elsewhere, start: elsewhere, 'stop.plan': elsewhere }
})

test('a gateway that does not own the profile: the focused machine reads over REST; another says why and offers nothing', async () => {
  const machines = { local: refusing('MacBook'), 'vm-1': twoMachines()['vm-1'], 'vm-2': refusing('Other VM') }
  await mount({
    machines,
    focused: { connectionId: 'local', profile: 'default' },
    restRoutes: {
      'GET /shelf': () => shelf(up('2.r'), [session('pay')]),
      'GET /profiles': () => ({ profiles: [{ name: 'dev-r' }] }),
      'POST /sessions/pay/ask': () => ({ delivery: 'delivered' })
    }
  })
  // the machine pluginCtx.rest() reaches: REST is that profile's only owner, as on -32601
  assert.equal(status('local'), 'http://127.0.0.1:9889 · 2.r')
  await type(section('local').querySelector('input[placeholder="Ask the conductor..."]'), 'hi')
  await click(buttonIn(section('local'), 'Send'))
  assert.deepEqual(rest.filter(c => c.method === 'POST').map(c => c.path), ['/sessions/pay/ask'])
  assert.deepEqual(actionsOn('local'), [], 'no action goes to the refusing gateway')
  // another machine: the backend's text, no sessions, no actions
  assert.equal(status('vm-2'), ELSEWHERE)
  assert.equal(section('vm-2').querySelectorAll('button').length, 0)
  assert.equal(status('vm-1'), 'http://127.0.0.1:9889 · 2.b', 'the others still work')
  await click(button('Start session'))
  assert.deepEqual(startOptions(), ['local', 'vm-1'], 'Start does not offer the refusing machine')
  // one way: neither refusing gateway is asked again
  const before = rpc.filter(c => c.machine !== 'vm-1').length
  await tick(5000)
  assert.equal(rpc.filter(c => c.machine !== 'vm-1').length, before)
  assert.deepEqual(rpc.filter(c => c.machine !== 'vm-1').map(c => c.method), [`${RPC}shelf`, `${RPC}shelf`])
  assert.equal(status('vm-2'), ELSEWHERE)
})

// Round 18b: the REST fallback's shelf answers name the machine's clock (`served_at`), for the
// Start anyway mark only. A not-known Start over the fallback gets Start anyway after a read of CAO
// begun after the first answer after the expiry; its writes go as on main, with no expires_at, and
// none goes to the gateway (round 11: a write needs the clock a read of the gateway gives)
for (const [name, local] of [['-32601', { label: 'MacBook' }], ['runtime_elsewhere', refusing('MacBook')]]) {
  test(`round 18b: the REST fallback (${name}): a Start not known gets Start anyway over REST; its writes take no expires_at`, async () => {
    await mount({
      machines: { local, 'vm-1': twoMachines()['vm-1'] },
      focused: { connectionId: 'local', profile: 'default' },
      restRoutes: {
        'GET /shelf': () => shelf(up('2.r'), [session('pay')]),
        'GET /profiles': () => ({ profiles: [{ name: 'dev-r' }] }),
        'POST /sessions': () => Promise.reject(new Error(`502: ${JSON.stringify(unknownEnvelope('CAO did not answer the start.'))}`))
      }
    })
    assert.equal(status('local'), 'http://127.0.0.1:9889 · 2.r')
    await click(button('Start session'))
    await choose(machineSelect(), 'local')
    await type(dirInput(), '/w')
    await click(button('Start'))
    const starts = rest.filter(r => r.path === '/sessions')
    assert.equal(starts.length, 1)
    assert.equal('expires_at' in starts[0].body || 'expect_profile' in starts[0].body, false, JSON.stringify(starts[0].body))
    assert.deepEqual(actionsOn('local'), [], 'a write went to the gateway')
    const held = () => document.querySelector('[data-start-held="local"]')
    assert.equal(held() && held().textContent, START_HELD)
    await readAgain() // reads of CAO before the expiry: nothing
    assert.equal(held() && held().textContent, START_HELD)
    monoLater(RPC_START_MS + 2000)
    await polls() // the first answer after the expiry: the mark, its snapshot older
    assert.equal(held() && held().textContent, START_HELD)
    await anywayOverRest('[data-start-held="local"]')
    assert.deepEqual(actionsOn('local'), [])
  })
}

test('the first read of the machines does not answer: the one-machine page comes after a short wait', async () => {
  await mount({
    machines: { local: { label: 'MacBook' } },
    restRoutes: { 'GET /shelf': () => shelf(up('2.a'), [session('pay')]) }
  })
  await act(async () => root.unmount())
  host.agents = () => new Promise(() => {}) // a wedged roster read
  ticks = []
  rest = []
  let page
  plugin.register({
    rest: (path, opts = {}) => {
      rest.push({ path, method: opts.method || 'GET' })
      return path === '/shelf' ? Promise.resolve(shelf(up('2.a'), [session('pay')])) : Promise.reject(new Error('no route'))
    },
    setInterval: (fn, ms) => { const entry = { fn, ms, stops: 0 }; ticks.push(entry); return () => { entry.stops++ } },
    register: c => { if (c.render) page = c.render }
  })
  document.body.innerHTML = '<div id="root"></div>'
  root = createRoot(document.getElementById('root'))
  await act(async () => root.render(page()))
  await flush()
  assert.deepEqual(rest, [])
  await tick(4000)
  assert.ok(text().includes('http://127.0.0.1:9889 · 2.a'), 'the one-machine page')
  assert.ok(rest.some(c => c.path === '/shelf'))
})

// ---------------------------------------------------------------- round 2 review of PR #2040
test('a REST fallback is bound to its route: after the focus moves to another profile, no REST call for the old one', async () => {
  const machines = { local: { label: 'MacBook', routes: [route('local'), opsRoute('local')] }, 'vm-1': twoMachines()['vm-1'] }
  await mount({
    machines,
    focused: { connectionId: 'local', profile: 'default' },
    restRoutes: {
      'GET /shelf': () => shelf(up('2.r'), [session('pay')]),
      'POST /sessions/pay/ask': () => ({ delivery: 'delivered' })
    }
  })
  assert.equal(status('local'), 'http://127.0.0.1:9889 · 2.r', 'local/default reads over REST')
  // the focus moves to local/ops: pluginCtx.rest() now goes to ops; the default section is still
  // shown until the next read of the machines
  setFocus({ connectionId: 'local', profile: 'ops' })
  const before = rest.length
  await type(section('local').querySelector('input[placeholder="Ask the conductor..."]'), 'hi')
  await click(buttonIn(section('local'), 'Send'))
  await tick(5000)
  assert.deepEqual(rest.slice(before), [], 'no REST call is made for the default section')
})

test('5064422085: each write names when the page stops waiting, in its own machine\'s clock (minutes off the page\'s)', async () => {
  const machines = twoMachines({ start: () => ({ session: 'cao-a', conductor_id: 'c1' }) }, { ask: () => ({ delivery: 'delivered' }) })
  machines.local.clock = -5 * 60000 // this machine's clock is five minutes behind the page's
  machines['vm-1'].clock = 5 * 60000 // and this one five minutes ahead
  await mount({ machines, focused: { connectionId: 'local', profile: 'default' } })
  await type(section('vm-1').querySelector('input[placeholder="Ask the conductor..."]'), 'status?')
  const askAt = machineNow()
  await click(buttonIn(section('vm-1'), 'Send'))
  await click(button('Start session'))
  await choose(machineSelect(), 'local')
  await type(dirInput(), '/w')
  const startAt = machineNow()
  await click(button('Start'))
  const sent = method => rpc.find(c => c.method === `${RPC}${method}`)
  const deadline = method => calls.find(c => c.method === `${RPC}${method}`).timeoutMs
  for (const [method, machine, skew, at] of [['ask', 'vm-1', 5 * 60000, askAt], ['start', 'local', -5 * 60000, startAt]]) {
    const { machine: to, params } = sent(method)
    assert.equal(to, machine)
    // the machine's time at the press, plus the deadline, less the margin: before the page gives up
    assert.ok(params.expires_at <= at + skew + deadline(method), `${method} expires after the page gives up`)
    assert.ok(params.expires_at >= at + skew + deadline(method) - 3000, `${method} expires too early: ${params.expires_at - at - skew}`)
  }
  assert.ok(text().includes('MacBook: Session cao-a started'), text())
})

test('5064422070: a refusal that comes after its machine is not connected, left the roster or the page closed gets no REST call', async () => {
  for (const change of ['not connected', 'left the roster', 'page closed']) {
    const answer = deferred()
    const machines = {
      local: { label: 'MacBook', backend: { shelf: () => shelf(up('2.a'), [session('pay')]), ask: () => answer.promise } },
      'vm-1': twoMachines()['vm-1'],
      'vm-2': { label: 'Other VM', backend: { shelf: () => shelf(up('2.c'), [session('ops')]) } }
    }
    await mount({
      machines,
      focused: { connectionId: 'local', profile: 'default' },
      restRoutes: { 'POST /sessions/pay/ask': () => ({ delivery: 'delivered' }) }
    })
    await type(section('local').querySelector('input[placeholder="Ask the conductor..."]'), 'hi')
    await click(buttonIn(section('local'), 'Send'))
    assert.equal(rpc.filter(c => c.method === `${RPC}ask`).length, 1, change)
    if (change === 'not connected') machines.local.error = 'connect-on-demand'
    if (change === 'left the roster') delete machines.local
    if (change === 'page closed') {
      await act(async () => root.unmount())
      root = null
    } else {
      await tick(30000) // the machines are read again
    }
    // the gateway refuses only now (it does not own the profile's shelf): the focus is still on
    // that machine, but its route is not on the page as a machine that can be read
    await act(async () => answer.resolve(elsewhere()))
    await flush()
    assert.deepEqual(rest.filter(c => c.method !== 'GET'), [], `a REST ask after: ${change}`)
  }
})

// Copilot 5064659278: the guard of a kept call (the page is open, the roster has the route) is the
// page owner's, so a Stop kept across a switch of page kind still reaches its unchanged route
test('5064659278: a Stop planned over REST on the machines page, whose plan comes after a switch to one machine, stops over REST', async () => {
  const plan = deferred()
  const machines = { local: { label: 'MacBook' }, 'vm-1': twoMachines()['vm-1'] } // local: no plugin RPC
  await mount({
    machines,
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': () => shelf(up('2.a'), [session('pay')]),
      'POST /stop/plan': () => plan.promise,
      'POST /stop/execute': () => ({ results: [{ name: 'pay', outcome: 'stopped' }] })
    }
  })
  assert.ok(section('local').querySelector('[data-session="pay"]'), 'the section did not read local over REST')
  await click(buttonIn(section('local').querySelector('[data-session="pay"]'), 'Stop...'))
  assert.equal(rest.filter(r => r.path === '/stop/plan').length, 1)
  machines['vm-1'].reachable = false
  await tick(30000)
  assert.equal(section('local') === null, true, 'still the machines page')
  await act(async () => plan.resolve(planOf('pay')))
  await flush()
  assert.ok(dialog(), 'the plan that came after the switch was lost')
  await click(stopButton())
  assert.equal(rest.filter(r => r.path === '/stop/execute').length, 1, `the kept Stop did not reach its route: ${text()}`)
})

/** Runs every pending poll (any one-shot timer of a section; not the reads of the machines). */
async function polls() {
  for (const t of ticks.filter(t => t.stops === 0 && t.ms !== 30000 && t.ms !== 4000)) await act(async () => t.fn())
  await flush()
}

/** Moves the page's clock (Date.now) on by `ms` for the rest of the test. */
function later(ms) {
  const real = Date.now
  Date.now = () => real() + ms
  return () => { Date.now = real }
}

test('a refusing gateway is asked again after a while: after a restart the section reads it, without reopening the page', async () => {
  const machines = { local: twoMachines().local, 'vm-1': { label: 'Build VM' }, 'vm-2': refusing('Other VM') }
  await mount({ machines })
  assert.equal(status('vm-1'), 'The CAO Shelf plugin is not enabled on this machine.')
  assert.equal(status('vm-2'), ELSEWHERE)
  // "hermes gateway restart" on both: the plugin's methods are served now
  machines['vm-1'].backend = twoMachines()['vm-1'].backend
  machines['vm-2'] = { label: 'Other VM', backend: { shelf: () => shelf(up('2.c'), [session('ops')]) } }
  await polls()
  assert.equal(status('vm-1'), 'The CAO Shelf plugin is not enabled on this machine.', 'within the hold: not asked yet')
  const restore = later(31000)
  try {
    await polls()
    await polls()
  } finally {
    restore()
  }
  assert.equal(status('vm-1'), 'http://127.0.0.1:9889 · 2.b')
  assert.equal(status('vm-2'), 'http://127.0.0.1:9889 · 2.c')
  assert.deepEqual(rest, [], 'never over REST: these machines are not the one pluginCtx.rest() goes to')
})

// A URL (or cloud) connection that is not the window's primary: Hermes sends a sessionless call there
// without the route's profile (NousResearch/hermes-agent#170968), so it runs as the gateway's own.
const OTHER_PROFILE = 'The desktop app sends this page\'s calls on this connection to the profile its gateway runs as'
test('a named profile on a secondary URL connection gets no gateway call; its default route, a local one and a primary one are called', async () => {
  const opsBackend = { shelf: () => assert.fail('the ops profile on a secondary URL connection was called') }
  const machines = {
    local: { ...twoMachines().local, routes: [route('local'), opsRoute('local')], byProfile: { ops: { shelf: () => shelf(up('2.lo'), []) } } },
    'url-1': { label: 'Cloud box', kind: 'remote', routes: [route('url-1'), opsRoute('url-1')], backend: twoMachines()['vm-1'].backend, byProfile: { ops: opsBackend } },
    'url-p': { label: 'Primary URL', kind: 'remote', routes: [{ ...route('url-p'), primary: true }, { ...opsRoute('url-p'), primary: true }], byProfile: { ops: { shelf: () => shelf(up('2.po'), []) } } }
  }
  // focused: it is read over pluginCtx.rest() (round 3, F1), never over the gateway
  await mount({ machines, focused: { connectionId: 'url-1', profile: 'ops' } })
  assert.deepEqual(calls.filter(c => c.machine === 'url-1'), [], 'no gateway call to the named profile')
  // the default route of the same connection still works
  setFocus(null)
  await tick(30000)
  assert.equal(status('url-1'), 'http://127.0.0.1:9889 · 2.b')
  assert.ok(calls.some(c => c.machine === 'url-1' && c.profile === 'default'))
  // a local connection and a primary URL connection: a named profile is called as before
  setFocus({ connectionId: 'local', profile: 'ops' })
  await tick(30000)
  assert.equal(status('local'), 'http://127.0.0.1:9889 · 2.lo')
  setFocus({ connectionId: 'url-p', profile: 'ops' })
  await tick(30000)
  assert.equal(status('url-p'), 'http://127.0.0.1:9889 · 2.po')
  assert.deepEqual(calls.filter(c => c.machine === 'url-1' && c.profile === 'ops'), [])
})

test('a machine that comes back: no old snapshot and no actions until a fresh read answers', async () => {
  // a third machine that can be read keeps the machines page while vm-1 cannot be (F1)
  const machines = { ...twoMachines(), 'vm-2': { label: 'Spare', backend: { shelf: () => shelf(up('2.c'), []) } } }
  await mount({ machines })
  assert.equal(status('vm-1'), 'http://127.0.0.1:9889 · 2.b')
  machines['vm-1'].reachable = false
  machines['vm-1'].error = 'gone'
  await tick(30000)
  assert.equal(status('vm-1'), 'This machine is not reachable: gone.')
  // it connects again; its CAO has not answered yet
  const fresh = deferred()
  machines['vm-1'].reachable = true
  delete machines['vm-1'].error
  machines['vm-1'].backend = { ...machines['vm-1'].backend, shelf: () => fresh.promise }
  await tick(30000)
  assert.equal(status('vm-1'), 'Reading CAO…', 'not the old read')
  assert.equal(section('vm-1').querySelectorAll('button').length, 0, 'no card, no action')
  await click(button('Start session'))
  assert.deepEqual(startOptions(), ['local', 'vm-2'], 'Start does not offer it yet')
  await click(button('Cancel'))
  await act(async () => fresh.resolve(shelf(DOWN, [])))
  await flush()
  assert.equal(status('vm-1'), 'CAO unreachable: connection refused', 'the fresh read: its CAO is down')
  assert.equal(section('vm-1').querySelectorAll('button').length, 0)
})

test('a machine becomes unreachable while its Stop runs: the dialog stays, and its answer is shown', async () => {
  const plan = { plan_id: 'p1', sessions: [{ name: 'pay', last_active: 't', working: false, terminals: [] }] }
  const stopped = deferred()
  const machines = twoMachines({}, { 'stop.plan': () => plan, 'stop.execute': () => stopped.promise })
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop...'))
  await click(stopButton())
  machines['vm-1'].reachable = false
  machines['vm-1'].error = 'gone'
  await tick(30000)
  assert.equal(status('vm-1'), 'This machine is not reachable: gone.')
  assert.ok(dialog(), 'the Stop dialog is still open')
  // two machines to one while it runs: still the machines page, the dialog holds it
  delete machines['vm-1']
  await tick(30000)
  assert.ok(dialog(), 'still open after the machine left the roster')
  await act(async () => stopped.resolve({ results: [{ name: 'pay', outcome: 'stopped' }] }))
  await flush()
  assert.equal(stopButton(), undefined, 'the results show, with no second Stop')
  await click(button('Done'))
  assert.equal(dialog() === null, true, 'Done closes the dialog')
  assert.ok(text().includes('Build VM: Stopped 1 of 1 sessions'), 'the answer is shown')
})

test('a machine becomes unreachable while its Stop dialog is open: the dialog stays, and Stop is off', async () => {
  const plan = { plan_id: 'p1', sessions: [{ name: 'pay', last_active: 't', working: false, terminals: [] }] }
  const machines = twoMachines({}, { 'stop.plan': () => plan, 'stop.execute': () => assert.fail('stopped on an unreachable machine') })
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop...'))
  machines['vm-1'].reachable = false
  await tick(30000)
  assert.ok(dialog(), 'the Stop dialog is still open')
  assert.equal(stopButton().disabled, true)
  // the page owner holds the dialog, so the section shows what the machine is now: no old card
  assert.equal(section('vm-1').querySelectorAll('button').length, 0, 'no old card, no action on it')
  await click(button('Cancel'))
  assert.equal(dialog() === null, true)
})

test('the chosen machine leaves the roster (two to one) while Start is open: the dialog stays, the machine is not offered or started', async () => {
  const machines = twoMachines({}, { start: () => assert.fail('started on a machine that left') })
  await mount({ machines })
  await click(button('Start session'))
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/srv/b')
  delete machines['vm-1']
  await tick(30000)
  assert.ok(dialog(), 'the Start dialog is still open')
  assert.deepEqual(startOptions(), ['local'], 'the machine that left is not offered')
  assert.equal(button('Start').disabled, true)
  await click(button('Start'))
  assert.deepEqual(rpc.filter(c => c.method === `${RPC}start`), [])
  assert.equal(section('vm-1') === null, true, 'its section is gone')
  // the other machine still starts
  await choose(machineSelect(), 'local')
  assert.equal(machineSelect().value, 'local')
})

test('an ask on a machine whose answer does not come: the page says it may have been sent, and offers no blind resend', async () => {
  const machines = twoMachines({}, { ask: () => { throw new Error('Request timed out') } })
  await mount({ machines })
  const input = section('vm-1').querySelector('input[placeholder="Ask the conductor..."]')
  await type(input, 'hi')
  await click(buttonIn(section('vm-1'), 'Send'))
  assert.ok(text().includes('Build VM: No answer from this machine in time'), text())
  assert.equal(section('vm-1').querySelector('input[placeholder="Ask the conductor..."]').value, '', 'the text is cleared')
  assert.equal(buttonIn(section('vm-1'), 'Send').disabled, true, 'Ask is off until a new message is typed')
  assert.equal(actionsOn('vm-1').filter(c => c.method === `${RPC}ask`).length, 1)
})

// ---------------------------------------------------------------- round 3 review of PR #2040
// The lifecycle class: dialogs, notices and timers must not live in parts of the page that unmount
// when a poll, the roster or the page kind changes. One page-level owner holds them (ui/src/owner.tsx).

/** Runs the live timers of `ms` only (a stopped interval does not fire in Hermes). */
async function live(ms) {
  for (const t of ticks.filter(t => t.ms === ms && t.stops === 0)) await act(async () => t.fn())
  await flush()
}
const callsTo = (id, from = 0, method = null) => calls.slice(from).filter(c => c.machine === id && (method === null || c.method === `${RPC}${method}`))
const planOf = (name, working = false) => ({ plan_id: 'p1', sessions: [{ name, last_active: 't', working, terminals: [] }] })

test('5058556950: a machine that cannot be read makes no prompt read, also under an open Stop dialog or after it leaves', async () => {
  const waiting = () => shelf(up('2.b'), [session('ap', { helpers: [waiter] })])
  const machines = twoMachines({}, { shelf: waiting, prompt: promptOf(['Delete? [y/n]']), 'stop.plan': () => planOf('ap', true) })
  await mount({ machines })
  assert.ok(section('vm-1').textContent.includes('Delete? [y/n]'))
  // its poll fails: the last read stays on screen with its actions off, and the question is not read
  machines['vm-1'].backend.shelf = () => { throw new Error('socket closed') }
  await live(5000)
  assert.ok(status('vm-1').startsWith('The CAO Shelf API on this machine is not answering'), status('vm-1'))
  let mark = calls.length
  await live(10000)
  assert.deepEqual(callsTo('vm-1', mark, 'prompt'), [], 'no prompt read while its poll fails')
  // it answers again; a Stop dialog opens; then it waits to be connected: still no prompt read
  machines['vm-1'].backend.shelf = waiting
  await polls() // the poll's backoff timer
  assert.equal(status('vm-1'), 'http://127.0.0.1:9889 · 2.b')
  await click(buttonIn(section('vm-1'), 'Stop...'))
  assert.ok(dialog())
  machines['vm-1'].error = 'connect-on-demand'
  await tick(30000)
  assert.ok(dialog(), 'the Stop dialog stays')
  mark = calls.length
  await live(10000)
  await live(5000)
  assert.deepEqual(callsTo('vm-1', mark), [], 'no call to a machine that is not connected')
  // it leaves the roster: still nothing
  delete machines['vm-1']
  await tick(30000)
  await live(10000)
  assert.deepEqual(callsTo('vm-1', mark), [], 'no call to a machine that left')
})

test('5058556967: an open Stop dialog follows its machine\'s view: off on a poll error, CAO down, and a reconnect without a fresh read', async () => {
  const machines = twoMachines({}, { 'stop.plan': () => planOf('pay'), 'stop.execute': () => ({ results: [{ name: 'pay', outcome: 'stopped' }] }) })
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop...'))
  assert.equal(stopButton().disabled, false)
  // the poll fails
  machines['vm-1'].backend.shelf = () => { throw new Error('socket closed') }
  await live(5000)
  assert.equal(stopButton().disabled, true, 'off while its poll fails')
  assert.equal(stopButton().title, 'The CAO Shelf API is not answering.')
  // the poll answers: CAO is down
  machines['vm-1'].backend.shelf = () => ({ ...shelf(DOWN, [session('pay')]), last_good_at: READ_AT, stale_snapshot: true })
  await live(10000)
  assert.equal(status('vm-1'), 'CAO unreachable: connection refused')
  assert.equal(stopButton().disabled, true, 'off while its CAO is down')
  // CAO is up again
  machines['vm-1'].backend.shelf = () => shelf(up('2.b'), [session('pay')])
  await live(5000)
  assert.equal(stopButton().disabled, false, 'on again with a fresh read')
  // it cannot be reached, then it connects again before a fresh read answers
  machines['vm-1'].reachable = false
  await tick(30000)
  assert.equal(stopButton().disabled, true)
  const fresh = deferred()
  machines['vm-1'].reachable = true
  machines['vm-1'].backend.shelf = () => fresh.promise
  await tick(30000)
  assert.equal(status('vm-1'), 'Reading CAO…')
  assert.equal(stopButton().disabled, true, 'off until a fresh read answers')
  await click(stopButton())
  assert.deepEqual(callsTo('vm-1', 0, 'stop.execute'), [])
  await act(async () => fresh.resolve(shelf(up('2.b'), [session('pay')])))
  await flush()
  assert.equal(stopButton().disabled, false)
  await click(stopButton())
  assert.equal(callsTo('vm-1', 0, 'stop.execute').length, 1)
  assert.ok(text().includes('Build VM: Stopped 1 of 1 sessions'))
})

test('5058556978: a poll that moves the session to another tier, then drops it, keeps the Stop dialog and its answer', async () => {
  const stopped = deferred()
  const machines = twoMachines({}, { 'stop.plan': () => planOf('pay'), 'stop.execute': () => stopped.promise })
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop...'))
  await click(stopButton())
  machines['vm-1'].backend.shelf = () => shelf(up('2.b'), [session('pay', { tier: 'needs_you' })])
  await live(5000)
  assert.ok(dialog(), 'the dialog stays when the session moves to another tier')
  machines['vm-1'].backend.shelf = () => shelf(up('2.b'), [])
  await live(5000)
  assert.ok(!section('vm-1').textContent.includes('pay'), 'the card is gone')
  assert.ok(dialog(), 'the dialog stays when the session leaves the shelf')
  assert.ok(dialog().textContent.includes('Stop session pay?'), 'with the session it opened for')
  await act(async () => stopped.resolve({ results: [{ name: 'pay', outcome: 'stopped' }] }))
  await flush()
  assert.equal(stopButton(), undefined, 'the results show, with no second Stop')
  await click(button('Done'))
  assert.equal(dialog() === null, true, 'Done closes the dialog')
  assert.ok(text().includes('Build VM: Stopped 1 of 1 sessions'), 'the answer is shown')
})

test('5058557012: a roster read that answers while a dialog is open is the roster: one machine left, or none', async () => {
  const machines = twoMachines()
  await mount({ machines })
  const agents = host.agents
  const roster = deferred()
  host.agents = () => roster.promise
  await tick(30000) // a read begins before the dialog opens
  await click(button('Start session'))
  delete machines['vm-1']
  await act(async () => roster.resolve(await agents()))
  await flush()
  host.agents = agents
  assert.ok(dialog(), 'the Start dialog stays')
  assert.equal(section('vm-1') === null, true, 'the machine that left has no section')
  assert.deepEqual(startOptions(), ['local'], 'and is not offered')
  let mark = calls.length
  await live(5000)
  assert.deepEqual(callsTo('vm-1', mark), [], 'and is not polled')
  // the roster is empty
  delete machines.local
  await tick(30000)
  assert.ok(dialog(), 'the Start dialog stays')
  assert.equal(document.querySelector('[data-machine]') === null, true, 'no machine section')
  assert.deepEqual(startOptions(), [], 'nothing is offered')
  mark = calls.length
  await live(5000)
  assert.deepEqual(calls.slice(mark), [], 'nothing is polled')
})

test('5058557043: two to one while an Ask and an Answer run: both answers are shown on the page that follows', async () => {
  const asked = deferred()
  const answered = deferred()
  const machines = twoMachines({
    shelf: () => shelf(up('2.a'), [session('pay', { helpers: [waiter] })]),
    prompt: promptOf(['Deploy? [y/n]']),
    ask: () => asked.promise,
    answer: () => answered.promise
  })
  await mount({ machines, restRoutes: { 'GET /shelf': () => shelf(up('2.r'), [session('pay')]) } })
  await type(section('local').querySelector('input[placeholder="Ask the conductor..."]'), 'status?')
  await click(buttonIn(section('local'), 'Send'))
  await click(buttonIn(section('local'), 'Approve'))
  delete machines['vm-1']
  await tick(30000)
  assert.equal(document.querySelector('[data-machine]') === null, true, 'one machine: the one-machine page')
  await act(async () => asked.resolve({ delivery: 'delivered' }))
  await flush()
  assert.ok(text().includes('MacBook: Message delivered to the conductor of pay.'), text())
  await act(async () => answered.resolve({ delivered: true }))
  await flush()
  assert.ok(text().includes('MacBook: Answer sent to helper-a'), text())
})

test('5054721599: one to two while an Ask runs on the one-machine page: its answer is shown', async () => {
  const asked = deferred()
  const machines = { local: { label: 'MacBook', backend: { shelf: () => shelf(up('2.a'), []) } } }
  await mount({
    machines,
    restRoutes: { 'GET /shelf': () => shelf(up('2.r'), [session('pay')]), 'POST /sessions/pay/ask': () => asked.promise }
  })
  await type(document.querySelector('input[placeholder="Ask the conductor..."]'), 'status?')
  await click(button('Send'))
  machines['vm-1'] = twoMachines()['vm-1']
  await tick(30000)
  assert.ok(section('local') && section('vm-1'), 'two machines: the machines page')
  await act(async () => asked.resolve({ delivery: 'delivered' }))
  await flush()
  assert.ok(text().includes('Message delivered to the conductor of pay.'), text())
})

test('5055321340: the machine cannot be reached while its Stop runs, comes back without the session: the dialog and its answer stay', async () => {
  const stopped = deferred()
  const machines = twoMachines({}, { 'stop.plan': () => planOf('pay'), 'stop.execute': () => stopped.promise })
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop...'))
  await click(stopButton())
  machines['vm-1'].reachable = false
  await tick(30000)
  machines['vm-1'].reachable = true
  machines['vm-1'].backend.shelf = () => shelf(up('2.b'), [])
  await tick(30000)
  assert.equal(status('vm-1'), 'http://127.0.0.1:9889 · 2.b', 'a fresh read: the session is gone')
  assert.ok(dialog(), 'the dialog stays')
  await act(async () => stopped.resolve({ results: [{ name: 'pay', outcome: 'stopped' }] }))
  await flush()
  assert.ok(text().includes('Build VM: Stopped 1 of 1 sessions'))
  assert.equal(callsTo('vm-1', 0, 'stop.execute').length, 1)
  assert.deepEqual(callsTo('local', 0, 'stop.execute'), [])
})

test('the class as a sequence: Stop runs, the poll drops the session, the roster goes 2, 1, 0, 2, the stop finishes', async () => {
  const stopped = deferred()
  const machines = twoMachines({}, { 'stop.plan': () => planOf('pay'), 'stop.execute': () => stopped.promise })
  const both = { ...machines }
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop...'))
  await click(stopButton())
  machines['vm-1'].backend.shelf = () => shelf(up('2.b'), [])
  await live(5000)
  assert.ok(dialog(), 'the poll dropped the session: the dialog stays')
  delete machines['vm-1']
  await tick(30000)
  const vmLeft = calls.length
  assert.equal(section('vm-1') === null, true)
  assert.ok(dialog(), 'two to one: the dialog stays')
  assert.equal(stopButton().disabled, true, 'its Stop is off: the machine left')
  delete machines.local
  await tick(30000)
  const localLeft = calls.length
  assert.ok(dialog(), 'one to none: the dialog stays')
  await live(5000)
  await live(10000)
  assert.deepEqual(callsTo('vm-1', vmLeft), [], 'no call to the machine that left')
  assert.deepEqual(callsTo('local', localLeft), [], 'no call to the machine that left')
  Object.assign(machines, both)
  await tick(30000)
  assert.ok(section('local') && section('vm-1'), 'none to two: both sections, read again')
  assert.ok(dialog(), 'the dialog stays')
  await act(async () => stopped.resolve({ results: [{ name: 'pay', outcome: 'stopped' }] }))
  await flush()
  assert.equal(stopButton(), undefined, 'the results show, with no second Stop')
  await click(button('Done'))
  assert.equal(dialog() === null, true, 'Done closes the dialog')
  assert.ok(text().includes('Build VM: Stopped 1 of 1 sessions'), 'the answer is shown')
  assert.equal(callsTo('vm-1', 0, 'stop.execute').length, 1)
})

test('5058556991: Start reads profiles only from a ready choice: a route that turns other_profile or refusing gets no profile request', async () => {
  const machines = {
    local: twoMachines().local,
    'url-1': {
      label: 'Cloud box', kind: 'remote', routes: [route('url-1'), opsRoute('url-1')],
      backend: twoMachines()['vm-1'].backend,
      byProfile: { ops: { shelf: () => assert.fail('the other-profile route was polled'), profiles: () => assert.fail('profiles read from the other-profile route') } }
    },
    'vm-2': { label: 'SSH VM', kind: 'ssh', routes: [route('vm-2'), opsRoute('vm-2')], backend: twoMachines()['vm-1'].backend, byProfile: { ops: refusing('SSH VM').backend } }
  }
  await mount({ machines })
  await click(button('Start session'))
  await choose(machineSelect(), 'url-1')
  assert.deepEqual(profileOptions(), ['dev-b', 'ops-b'])
  // the default profile is gone from that URL connection: its route is now a named profile there
  machines['url-1'].routes = [opsRoute('url-1')]
  await tick(30000)
  assert.ok(status('url-1').startsWith(OTHER_PROFILE), status('url-1'))
  assert.ok(dialog(), 'the Start dialog stays')
  assert.deepEqual(callsTo('url-1').filter(c => c.profile === 'ops'), [], 'no call to the other-profile route')
  // another machine's route turns to a profile whose gateway refuses: no profile request either
  await choose(machineSelect(), 'vm-2')
  const mark = calls.length
  setFocus({ connectionId: 'vm-2', profile: 'ops' })
  await tick(30000)
  // (its gateway refuses, and REST to the focused route has no CAO Shelf here: it cannot start)
  assert.ok(!startOptions().includes('vm-2'), 'not offered')
  assert.deepEqual(callsTo('vm-2', mark, 'profiles'), [], 'no profile request to a refusing route')
  assert.deepEqual(rest.filter(c => c.path === '/profiles'), [], 'nor over REST')
  assert.equal(button('Start').disabled, true)
})

test('F1: the focused agent\'s named profile on a secondary URL connection is read over REST only, with its actions; another named route there stays off', async () => {
  const machines = {
    local: twoMachines().local,
    'url-1': {
      label: 'Cloud box', kind: 'remote', routes: [route('url-1'), opsRoute('url-1')],
      backend: twoMachines()['vm-1'].backend, byProfile: { ops: { shelf: () => assert.fail('a gateway call to the named profile') } }
    },
    'url-2': {
      label: 'Other cloud', kind: 'cloud', routes: [{ ...route('url-2'), profile: 'qa', targetProfile: 'qa' }],
      byProfile: { qa: { shelf: () => assert.fail('a gateway call to a named profile') } }
    }
  }
  await mount({
    machines,
    focused: { connectionId: 'url-1', profile: 'ops' },
    restRoutes: {
      'GET /shelf': () => shelf(up('2.ops'), [session('pay')]),
      'POST /sessions/pay/ask': () => ({ delivery: 'delivered' }),
      'GET /profiles': () => ({ profiles: [{ name: 'ops-dev' }] }),
      'POST /sessions': () => ({ session: 'cao-otter', conductor_id: 'c1' })
    }
  })
  assert.equal(status('url-1'), 'http://127.0.0.1:9889 · 2.ops', 'read over REST, as on main')
  assert.ok(status('url-2').startsWith(OTHER_PROFILE), 'a named route that is not focused stays off')
  assert.deepEqual(callsTo('url-1').filter(c => c.profile === 'ops'), [], 'no gateway call to the named profile')
  assert.deepEqual(callsTo('url-2'), [])
  assert.deepEqual(retains.filter(r => r.connectionId !== 'local'), [], 'no gateway socket kept for them')
  // its actions, as on main, over REST
  await type(section('url-1').querySelector('input[placeholder="Ask the conductor..."]'), 'hi')
  await click(buttonIn(section('url-1'), 'Send'))
  assert.ok(text().includes('Cloud box: Message delivered to the conductor of pay.'), text())
  await click(button('Start session'))
  assert.ok(startOptions().includes('url-1'), 'Start offers it')
  assert.ok(!startOptions().includes('url-2'), 'not the other named route')
  await choose(machineSelect(), 'url-1')
  assert.deepEqual(profileOptions(), ['ops-dev'])
  await type(dirInput(), '/w')
  await click(button('Start'))
  assert.equal(rest.filter(c => c.path === '/sessions' && c.method === 'POST').length, 1)
  assert.ok(text().includes('Cloud box: Session cao-otter started'))
  // the focus moves on: no REST call for that route, also before the next read of the machines
  setFocus({ connectionId: 'local', profile: 'default' })
  const before = rest.length
  await polls()
  assert.deepEqual(rest.slice(before), [], 'no REST call once pluginCtx.rest() goes elsewhere')
  assert.deepEqual(callsTo('url-1').filter(c => c.profile === 'ops'), [])
})

// ---------------------------------------------------- 5058557026 / 5055321400: writes without an answer
const ASK_UNKNOWN_BACKEND = 'CAO did not answer, so it is not known whether the message was sent. Check the conductor\'s chat before you ask again.'
const unknownEnvelope = message => ({ status: 502, error: { code: 'result_unknown', message, retryable: false } })

test('5058557026: an ask CAO got but did not answer (the backend\'s result_unknown): said so, text cleared, no blind resend', async () => {
  const machines = twoMachines({}, { ask: () => unknownEnvelope(ASK_UNKNOWN_BACKEND) })
  await mount({ machines })
  await type(section('vm-1').querySelector('input[placeholder="Ask the conductor..."]'), 'hi')
  await click(buttonIn(section('vm-1'), 'Send'))
  assert.ok(text().includes(`Build VM: ${ASK_UNKNOWN_BACKEND}`), text())
  assert.equal(section('vm-1').querySelector('input[placeholder="Ask the conductor..."]').value, '')
  assert.equal(buttonIn(section('vm-1'), 'Send').disabled, true)
  assert.equal(callsTo('vm-1', 0, 'ask').length, 1)
})

test('5058557026: an answer, a stop and a start whose answer did not come: not known, and no blind resend', async () => {
  const waiting = () => shelf(up('2.b'), [session('ap', { helpers: [waiter] }), session('pay')])
  let startKey = null
  const machines = twoMachines({}, {
    shelf: waiting,
    prompt: promptOf(['Delete? [y/n]']),
    answer: () => { throw new Error('Request timed out') },
    'stop.plan': () => planOf('ap'), // the first card's Stop…
    'stop.execute': () => { throw new Error('Request timed out') },
    start: params => {
      assert.equal(startKey, null, 'the start was sent again')
      startKey = params.body.idempotency_key
      throw new Error('Request timed out')
    }
  })
  await mount({ machines })
  // answer: not known; the box is emptied and the question read again
  const reads = callsTo('vm-1', 0, 'prompt').length
  await click(buttonIn(section('vm-1'), 'Approve'))
  assert.ok(text().includes('Build VM: No answer from this machine in time, so it is not known whether the answer was typed.'), text())
  assert.ok(callsTo('vm-1', 0, 'prompt').length > reads, 'the question is read again')
  // stop: not known; the dialog shows it, with no second Stop, so it is not pressed again blindly
  await click(buttonIn(section('vm-1'), 'Stop...'))
  await click(stopButton())
  assert.ok(text().includes('Build VM: No answer from this machine in time, so it is not known whether the session was stopped.'), text())
  assert.equal(stopButton(), undefined, 'the results show, with no second Stop')
  await click(button('Done'))
  assert.equal(dialog() === null, true, 'Done closes the dialog')
  assert.equal(callsTo('vm-1', 0, 'stop.execute').length, 1)
  // start: not known; the dialog closes and says to check the shelf: no retry is offered
  await click(button('Start session'))
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/srv/b')
  await click(button('Start'))
  assert.equal(dialog() === null, true, 'the Start dialog stayed open after an unknown Start')
  assert.ok(text().includes(`Build VM: ${START_UNKNOWN_PAGE}`), text())
  assert.equal(callsTo('vm-1', 0, 'start').length, 1)
})

test('5058557026: a stop whose DELETE CAO did not answer reports "not known" for that session', async () => {
  const machines = twoMachines({}, {
    'stop.plan': () => planOf('pay'),
    'stop.execute': () => ({ results: [{ name: 'pay', outcome: 'unknown', message: 'CAO did not answer the stop (cao_timeout); the next read shows if it ended' }] })
  })
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop...'))
  await click(stopButton())
  // the dialog's result row for the session (the notice counts the stopped ones: none)
  assert.ok(dialog().textContent.includes('pay: not known whether it stopped (CAO did not answer the stop (cao_timeout); the next read shows if it ended)'), text())
  assert.ok(text().includes('Build VM: Stopped 0 of 1 sessions'), text())
})

// ------------------------------------------------- PR #2036 on the machines page (after the rebase)
const LOCAL = { connectionId: 'local', profile: 'default' }
const tierIn = (el, tier) => el && el.querySelector(`[data-tier="${tier}"]`)
const cardIn = (el, name) => el && el.querySelector(`[data-session="${name}"]`)
const regionIn = (el, label) => el && el.querySelector(`[role=region][aria-label="${label}"]`)
const HIST = id => ({
  session: 'pay', source: 'inbox_rows', complete: true, window_rows: 100, rows_seen: 1,
  closed: [{ terminal_id: id, label: null, rows: 1, first_at: READ_AT, last_at: READ_AT, last_status: 'delivered' }],
  external_senders: []
})
const withCounts = (data, byStatus) => ({ ...data, counts: { ...data.counts, terminals: 1, by_status: byStatus } })

test('2036 tiers: one choice for every section and the one-machine page, remembered as before', async () => {
  const both = data => shelf(up(data), [session('pay'), session('old', { tier: 'stale' })])
  const machines = twoMachines({ shelf: () => both('2.a') }, { shelf: () => both('2.b') })
  await mount({ machines, focused: LOCAL, restRoutes: { 'GET /shelf': () => both('2.r') } })
  assert.equal(button('Show stale') === undefined, true, 'the tier buttons replace Show stale')
  for (const id of ['local', 'vm-1']) {
    assert.equal(tierIn(section(id), 'stale').getAttribute('aria-pressed'), 'false', `${id}: stale off by default`)
    assert.equal(cardIn(section(id), 'old') === null, true, `${id}: no stale card`)
  }
  await click(tierIn(section('vm-1'), 'stale'))
  for (const id of ['local', 'vm-1']) {
    assert.equal(tierIn(section(id), 'stale').getAttribute('aria-pressed'), 'true', `${id}: the same choice`)
    assert.equal(cardIn(section(id), 'old').dataset.stale, 'true', `${id}: the stale card, dimmed`)
    assert.ok(section(id).textContent.includes('Stale, over 24 h, dimmed'))
  }
  assert.equal(JSON.parse(localStorage.getItem('cao-shelf:tiers')).stale, true, 'stored under the same key')
  delete machines['vm-1']
  await tick(30000)
  assert.equal(document.querySelector('[data-machine]') === null, true, 'the one-machine page')
  assert.ok(cardIn(document.body, 'old'), 'shows stale too: the same choice')
})

test('2036 history: the drawer, its rows and All history of machine B go to B only', async () => {
  const machines = twoMachines(
    { history: () => assert.fail('A got B\'s history'), 'history.rows': () => assert.fail('A got B\'s rows'), 'history.all': () => assert.fail('A got B\'s All history') },
    {
      shelf: () => ({ ...shelf(up('2.b'), [session('pay', { history_count: 1 })]), history_total: 1 }),
      history: () => HIST('0b0b0b0b'),
      'history.rows': () => ({ rows: [{ id: 3, created_at: READ_AT, status: 'delivered', text: 'done on B' }] }),
      'history.all': () => ({ closed: [{ session: 'pay', terminal_id: '0b0b0b0b', rows: 1, last_at: READ_AT }], complete: true })
    }
  )
  await mount({ machines, focused: LOCAL })
  const mark = calls.length
  await click(buttonIn(section('vm-1'), 'History (1)'))
  assert.ok(regionIn(section('vm-1'), 'History of pay').textContent.includes('helper 0b0b'))
  await click(buttonIn(section('vm-1'), 'inbox rows'))
  assert.ok(section('vm-1').textContent.includes('done on B'))
  await click(buttonIn(section('vm-1'), 'All history (1 closed helpers)'))
  assert.ok(regionIn(section('vm-1'), 'All history').textContent.includes('in pay'))
  assert.deepEqual(callsTo('vm-1', mark).filter(c => c.method !== `${RPC}shelf`).map(c => c.method),
    [`${RPC}history`, `${RPC}history.rows`, `${RPC}history.all`])
  assert.deepEqual(rpc.filter(c => c.machine === 'vm-1' && c.method === `${RPC}history.rows`).map(c => c.params),
    [{ expect_profile: 'default', name: 'pay', terminal_id: '0b0b0b0b' }])
  assert.deepEqual(actionsOn('local'), [], 'machine A got nothing')
  assert.deepEqual(rest.filter(r => r.path.includes('history')), [], 'and nothing went over REST')
})

test('2036 drawers are held by the page owner: a tier move, a roster change and a switch to one machine on the same route keep them open', async () => {
  let tier = 'live'
  const machines = twoMachines({
    shelf: () => ({ ...shelf(up('2.a'), [session('pay', { tier, history_count: 1 })]), history_total: 1 }),
    history: () => HIST('0a0a0a0a'),
    'history.all': () => ({ closed: [], complete: true })
  })
  await mount({
    machines,
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': () => ({ ...shelf(up('2.a'), [session('pay', { tier, history_count: 1 })]), history_total: 1 }),
      'GET /sessions/pay/history': () => HIST('0a0a0a0a'),
      'GET /history': () => ({ closed: [], complete: true })
    }
  })
  await click(buttonIn(section('local'), 'History (1)'))
  await click(buttonIn(section('local'), 'All history (1 closed helpers)'))
  tier = 'needs_you'
  await polls()
  assert.ok(regionIn(section('local'), 'History of pay'), 'the drawer stays when its card moves to another tier')
  machines['vm-2'] = { label: 'Spare', backend: { shelf: () => shelf(up('2.c'), []) } }
  await tick(30000)
  assert.ok(section('vm-2'), 'a machine joined')
  assert.ok(regionIn(section('local'), 'History of pay'), 'the drawer stays when the roster changes')
  assert.ok(regionIn(section('local'), 'All history'), 'and All history')
  delete machines['vm-1']
  delete machines['vm-2']
  await tick(30000)
  assert.equal(document.querySelector('[data-machine]') === null, true, 'the one-machine page')
  const drawer = document.querySelector('[role=region][aria-label="History of pay"]')
  assert.ok(drawer && drawer.textContent.includes('helper 0a0a'), 'the same route\'s drawer is open, read over REST')
  assert.ok(document.querySelector('[role=region][aria-label="All history"]'), 'and All history')
  assert.ok(rest.some(r => r.path === '/sessions/pay/history'))
})

test('2036 Settings: open on the one-machine page, it holds the page kind until it closes; the machines page says where it is', async () => {
  const machines = { local: { label: 'MacBook', backend: { shelf: () => shelf(up('2.a'), [session('pay')]) } } }
  let config = { cao_url: 'http://127.0.0.1:9889', poll_seconds: 5, warm_hours: 1, stale_hours: 24, persist_history: false }
  await mount({
    machines,
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': () => shelf(up('2.a'), [session('pay')]),
      'GET /config': () => config,
      'PUT /config': body => { config = body; return body }
    }
  })
  await click(button('Settings'))
  const form = () => document.querySelector('form[aria-label=Settings]')
  const url = [...form().querySelectorAll('label')].find(l => l.textContent === 'CAO address')
  await type(document.getElementById(url.htmlFor), 'http://localhost:9890')
  machines['vm-1'] = { label: 'Build VM', backend: { shelf: () => shelf(up('2.b'), []) } }
  await tick(30000)
  assert.equal(document.querySelector('[data-machine]') === null, true, 'still the one-machine page')
  assert.equal(document.getElementById(url.htmlFor).value, 'http://localhost:9890', 'the edit is kept')
  await act(async () => form().dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true })))
  await flush()
  assert.equal(rest.filter(r => r.path === '/config' && r.method === 'PUT').length, 1)
  assert.ok(document.querySelector('[data-testid=live-region]').textContent.includes('Settings saved.'))
  await click(button('Close'))
  await tick(30000)
  assert.ok(section('local') && section('vm-1'), 'the machines page after Settings closed')
  assert.equal(button('Settings') === undefined, true, 'no Settings there')
  assert.ok(document.querySelector('[data-testid=settings-note]').textContent.includes('only when it can read one machine'))
  assert.ok(document.querySelector('[data-testid=live-region]').textContent.includes('Settings saved.'), 'the notice is the owner\'s')
})

test('2036 header and live region: one NEEDS YOU count for every machine, one live region that names the machine', async () => {
  let vmTier = 'live'
  const needs = (v, sessions) => {
    const d = shelf(up(v), sessions)
    d.counts.by_tier = { needs_you: sessions.filter(x => x.tier === 'needs_you').length, live: sessions.filter(x => x.tier === 'live').length, parked: 0, stale: 0 }
    return d
  }
  const machines = twoMachines(
    { shelf: () => needs('2.a', [session('pay', { tier: 'needs_you' }), session('docs')]) },
    { shelf: () => needs('2.b', [session('pay', { tier: vmTier })]) }
  )
  await mount({ machines })
  assert.equal(document.querySelectorAll('[data-testid=needs-you-count]').length, 1, 'one count for the page')
  assert.equal(document.querySelector('[data-testid=needs-you-count]').textContent, 'NEEDS YOU: 1')
  assert.equal(document.querySelectorAll('[data-testid=live-region]').length, 1, 'one live region')
  assert.equal(document.querySelector('[data-testid=needs-notice]') === null, true, 'the first read says nothing')
  vmTier = 'needs_you'
  await polls()
  assert.equal(document.querySelector('[data-testid=needs-you-count]').textContent, 'NEEDS YOU: 2', 'both machines counted')
  assert.equal(document.querySelector('[data-testid=needs-notice]').textContent, 'Build VM: pay needs you')
  await polls()
  assert.equal(document.querySelector('[data-testid=needs-notice]') === null, true, 'cleared on the next read')
  delete machines['vm-1']
  machines['vm-2'] = { label: 'Spare', backend: { shelf: () => needs('2.c', []) } }
  await tick(30000)
  assert.equal(document.querySelector('[data-testid=needs-you-count]').textContent, 'NEEDS YOU: 1', 'a machine that left is not counted')
})

test('2036 each section has its machine\'s terminal status line', async () => {
  const machines = twoMachines(
    { shelf: () => withCounts(shelf(up('2.a'), [session('pay')]), { processing: 1, waiting_user_answer: 0, idle: 0, error: 0, completed: 0, unknown: 0 }) },
    { shelf: () => withCounts(shelf(up('2.b'), [session('pay')]), { processing: 0, waiting_user_answer: 0, idle: 1, error: 0, completed: 0, unknown: 0 }) }
  )
  await mount({ machines })
  assert.ok(section('local').querySelector('[data-testid=honest-line]').textContent.startsWith('1 terminal: 1 processing'))
  assert.ok(section('vm-1').querySelector('[data-testid=honest-line]').textContent.includes('1 idle. Idle is not running.'))
})

// ---------------------------------------------------------------- round 4 review of PR #2040
// A Hermes refusal before the handler ran (gateway/session_controls.py `_dispatch_checked`,
// gateway/session_plugin_rpc.py `call_plugin_rpc`): a JsonRpcGatewayError with `data.reason`.
const refusal = reason => Object.assign(new Error(reason), { name: 'JsonRpcGatewayError', code: 4001, data: { reason } })
// A Desktop transport failure (apps/shared/src/gateway-failure.ts): `kind` says whether it left.
const transport = (kind, message) => Object.assign(new Error(message), { kind })
const askBox = id => section(id).querySelector('input[placeholder="Ask the conductor..."]')
const ONE_SHELF = () => shelf(up('2.a'), [session('pay'), session('docs')])
const config0 = { cao_url: 'http://127.0.0.1:9889', poll_seconds: 5, warm_hours: 1, stale_hours: 24, persist_history: false }

test('F1: this computer and an idle SSH host: the one-machine page, with Settings', async () => {
  for (const second of [
    { label: 'Lab box', kind: 'ssh', error: 'connect-on-demand' }, // an idle SSH host
    { label: 'Old VM', reachable: false, error: 'connection timed out' }, // not reachable
    { label: 'Named URL', kind: 'remote', routes: [opsRoute('vm-n')] } // run as another profile
  ]) {
    await mount({
      machines: { local: { label: 'MacBook', backend: {} }, 'vm-n': second },
      focused: LOCAL,
      restRoutes: { 'GET /shelf': () => shelf(up('2.a'), [session('pay')]), 'GET /config': () => config0 }
    })
    assert.equal(document.querySelector('[data-machine]') === null, true, `a second machine that cannot be read (${second.label}) switched the page`)
    await click(button('Settings'))
    assert.ok(document.querySelector('form[aria-label=Settings]'), 'Settings is on the page')
    assert.ok(rest.some(r => r.path === '/config'))
    await act(async () => root.unmount())
    root = null
  }
})

test('F1: two machines that can be read and an idle one: the machines page, and its note says the rule', async () => {
  const machines = twoMachines()
  machines['ssh-1'] = { label: 'Lab box', kind: 'ssh', error: 'connect-on-demand' }
  await mount({ machines })
  assert.ok(section('local') && section('vm-1') && section('ssh-1'))
  assert.ok(document.querySelector('[data-testid=settings-note]').textContent.includes('only when it can read one machine'))
})

test('5060796688: a write Hermes refused before its handler ran keeps the text and says why', async () => {
  for (const reason of ['permission_denied', 'runtime_retired', 'invalid_params', 'runtime_draining', 'profile_mismatch']) {
    const machines = twoMachines({}, { ask: () => { throw refusal(reason) } })
    await mount({ machines })
    await type(askBox('vm-1'), 'status?')
    await click(buttonIn(section('vm-1'), 'Send'))
    assert.equal(askBox('vm-1').value, 'status?', `${reason}: the typed text was dropped`)
    // the Kiro Crew Ask form (#2048) says why under its card, in that machine's section
    assert.ok(section('vm-1').textContent.includes(`This machine refused the call before it ran (${reason}), so nothing was sent.`), text())
    assert.ok(!text().includes('No answer from this machine in time'))
    await act(async () => root.unmount())
    root = null
  }
})

test('5060796688: a call that never left keeps the text; one that may have run is still not known', async () => {
  const cases = [
    [transport('unreachable', 'Could not connect to Hermes gateway'), true],
    [transport('not_connected', 'gateway not connected'), true],
    [transport('unreachable', 'Timed out connecting to Hermes backend after 30000ms'), true], // the kind proves it
    // the same text with its kind lost over IPC: Desktop's request deadline, which may follow the send
    [new Error("Error invoking remote method 'x': Error: Timed out connecting to Hermes backend"), false],
    [transport('no_reply', 'request timed out after 63s: plugin.cao-shelf.ask'), false],
    [transport('disconnected', 'Hermes gateway connection closed'), false],
    [refusal('plugin_rpc_failed'), false], // the handler ran and raised
    [new Error('something else'), false]
  ]
  for (const [error, kept] of cases) {
    const machines = twoMachines({}, { ask: () => { throw error } })
    await mount({ machines })
    await type(askBox('vm-1'), 'status?')
    await click(buttonIn(section('vm-1'), 'Send'))
    assert.equal(askBox('vm-1').value, kept ? 'status?' : '', `${error.message}`)
    assert.equal(text().includes('No answer from this machine in time'), !kept, `${error.message}: ${text()}`)
    if (kept) assert.ok(text().includes('The call did not reach this machine, so nothing was sent'), text())
    await act(async () => root.unmount())
    root = null
  }
})

test('5060796688: a refused stop keeps its dialog; a refused start is a known outcome', async () => {
  let refuse = true
  const machines = twoMachines({}, {
    'stop.plan': () => planOf('pay'),
    'stop.execute': () => { if (refuse) throw refusal('runtime_retired'); return { results: [{ name: 'pay', outcome: 'stopped' }] } },
    start: () => { throw refusal('permission_denied') }
  })
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop...'))
  await click(stopButton())
  assert.ok(dialog(), 'the Stop dialog stays: nothing was stopped')
  assert.ok(text().includes('refused the call before it ran (runtime_retired)'), text())
  refuse = false
  await click(stopButton())
  assert.ok(text().includes('Build VM: Stopped 1 of 1 sessions'))
  await click(button('Start session'))
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/srv/b')
  await click(button('Start'))
  assert.ok(dialog().textContent.includes('refused the call before it ran (permission_denied)'))
  assert.equal(dirInput().disabled, false, 'the form can be changed: nothing was started')
})

/** A CAO that keeps one session per (fingerprint, key), as terminal_service.py scopes the key. */
function caoStarts() {
  const made = new Map()
  return {
    made,
    start(body) {
      const { idempotency_key: key, ...fields } = body
      const scoped = `${JSON.stringify(fields)}:${key}`
      if (!made.has(scoped)) made.set(scoped, `cao-s${made.size + 1}`)
      return { session: made.get(scoped), conductor_id: 'c1' }
    }
  }
}

test('5063708263/5063708291: after an unknown Start the dialog closes, says to check the shelf, and reads the machine again; the next Start is a new request', async () => {
  const cao = caoStarts()
  let lose = true
  const machines = twoMachines({}, {
    start: params => {
      const answer = cao.start(params.body) // CAO starts it...
      if (lose) { lose = false; throw transport('no_reply', 'request timed out after 62s: plugin.cao-shelf.start') } // ...the answer is lost
      return answer
    }
  })
  await mount({ machines })
  await click(button('Start session'))
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/srv/b')
  await type(fieldOf('Session name'), 'otter')
  const reads = callsTo('vm-1', 0, 'shelf').length
  await click(button('Start'))
  assert.equal(dialog() === null, true, 'the Start dialog stayed open after an unknown Start')
  assert.ok(text().includes(`Build VM: ${START_UNKNOWN_PAGE}`), text())
  assert.ok(callsTo('vm-1', 0, 'shelf').length > reads, 'the machine was not read again')
  // nothing is sent again by itself; Start on that machine is off, and says so; no read ends it
  assert.equal(callsTo('vm-1', 0, 'start').length, 1)
  assert.ok(document.querySelector('[data-start-held="vm-1"]'), 'no text says Start is off there')
  await click(button('Start session'))
  assert.deepEqual([...machineSelect().options].filter(o => !o.disabled).map(o => o.textContent), ['MacBook'])
  await click(button('Cancel'))
  await polls() // a read before the start's time ran out: still off
  assert.ok(document.querySelector('[data-start-held="vm-1"]'), 'a read before the expiry ended the hold')
  monoLater(RPC_START_MS + 2000)
  await polls() // the first answer after it: its snapshot can be older
  assert.equal(document.querySelector('[data-start-held="vm-1"]').textContent, START_HELD, 'Start anyway on the first answer after the expiry')
  await readAgain() // a read of CAO after that answer ends nothing either: the page offers Start anyway
  await startAnyway('[data-start-held="vm-1"]')
  await click(button('Start session'))
  assert.equal(dirInput().value, '', 'the old form came back')
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/srv/b')
  await click(button('Start'))
  const keys = rpc.filter(c => c.method === `${RPC}start`).map(c => c.params.body.idempotency_key)
  assert.equal(keys.length, 2)
  assert.notEqual(keys[1], keys[0], 'the new Start reused the unknown one\'s key')
})

test('5064422085: the hold outlives a switch to the one-machine page; with main\'s backend (no clock on its REST answers) Start is off until the plugin is loaded again', async () => {
  const machines = twoMachines({ start: () => { throw new Error('Request timed out') } }, {})
  await mount({
    machines,
    focused: LOCAL,
    restClock: false,
    restRoutes: {
      'GET /shelf': () => shelf(up('2.r'), [session('pay')]),
      'GET /profiles': () => ({ profiles: [{ name: 'dev' }] })
    }
  })
  await click(button('Start session'))
  await choose(machineSelect(), 'local')
  await type(dirInput(), '/w')
  await click(button('Start'))
  assert.ok(document.querySelector('[data-start-held="local"]'), 'no hold after the unknown Start')
  // the other machine goes away: the page is the one-machine page of the same route
  machines['vm-1'].reachable = false
  await tick(30000)
  assert.equal(section('local') === null, true, 'still the machines page')
  assert.equal(button('Start session').disabled, true, 'the one-machine page offered Start during the hold')
  assert.ok(button('Start session').title.includes('Start is off on this machine'), button('Start session').title)
  await tick(5000)
  assert.equal(button('Start session').disabled, true, 'a read before the expiry ended the hold')
  monoLater(RPC_START_MS + 2000)
  await tick(5000)
  await polls()
  assert.equal(button('Start session').disabled, true, 'a read after the expiry ended the hold')
  await noClockUntilReload('[data-start-held]')
  assert.equal(button('Start session').disabled, false, 'a new load of the plugin did not end the hold')
})

// Copilot 5065981838: the focus moves to a held machine after the last render: the Start button
// was on (the page showed an unheld machine), so the dialog opens on the held one; its Start is
// refused with the held text, sends nothing and records nothing
test('5065981838: one machine, the focus moves to a held machine before a render: its Start is refused and sends nothing', async () => {
  const machines = twoMachines({}, { start: () => { throw new Error('Request timed out') } })
  await mount({
    machines,
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': () => shelf(up('2.r'), [session('pay')]),
      'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
      'POST /sessions': body => ({ session: 'second', conductor_id: 'c2', body })
    }
  })
  await click(button('Start session'))
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/srv/b')
  await click(button('Start'))
  assert.ok(document.querySelector('[data-start-held="vm-1"]'), 'no hold after the unknown Start')
  // vm-1 stops answering its roster read: the one-machine page of the focused machine (local)
  machines['vm-1'].reachable = false
  await tick(30000)
  assert.equal(section('local') === null, true, 'still the machines page')
  assert.equal(button('Start session').disabled, false, 'local is not held')
  setFocus({ connectionId: 'vm-1', profile: 'default' }) // the page has not rendered since
  await click(button('Start session')) // the button was on: the dialog is pinned to vm-1
  await type(dirInput(), '/w')
  await click(button('Start'))
  assert.equal(rest.filter(r => r.path === '/sessions').length, 0, 'a Start was sent to the held machine')
  assert.equal(callsTo('vm-1', 0, 'start').length, 1, 'a second Start went to vm-1')
  assert.ok(dialog() && dialog().textContent.includes(START_HELD), dialog() && dialog().textContent)
  await click(button('Cancel'))
  // the page shows vm-1's hold as it was, and local is still free
  const held = document.querySelector('[data-start-held="vm-1"]')
  assert.equal(held && held.textContent, START_HELD)
  setFocus(LOCAL)
  await polls()
  assert.equal(button('Start session').disabled, false, 'the refusal recorded a hold on local')
})

// Copilot 5064659182: the one-machine page with no focused agent cannot name a route (its profile
// is the window's ambient one), so the hold is matched by machine: the window's own connection
test('5064659182: an unknown Start on the window\'s machine holds the one-machine page without a focused agent', async () => {
  const machines = twoMachines({ start: () => { throw new Error('Request timed out') } }, {})
  await mount({
    machines,
    active: 'local',
    restRoutes: {
      'GET /shelf': () => shelf(up('2.r'), [session('pay')]),
      'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
      'POST /sessions': body => ({ session: 'second', conductor_id: 'c2', body })
    }
  })
  await click(button('Start session'))
  await choose(machineSelect(), 'local')
  await type(dirInput(), '/w')
  await click(button('Start'))
  assert.ok(document.querySelector('[data-start-held="local"]'), 'no hold after the unknown Start')
  machines['vm-1'].reachable = false
  await tick(30000)
  assert.equal(section('local') === null, true, 'still the machines page')
  await tick(5000)
  assert.equal(button('Start session').disabled, true, 'the one-machine page without a focused agent offered Start during the hold')
  assert.equal(rest.filter(r => r.path === '/sessions').length, 0)
  monoLater(RPC_START_MS + 2000)
  await tick(5000)
  await polls()
  // Copilot 5065350435: a read of the machine after the expiry does not end the hold (its profile
  // was not known, and no read ends one); a read of CAO after it offers Start anyway, over REST too
  assert.equal(button('Start session').disabled, true, 'a read ended a Start whose profile was not known')
  assert.equal(rest.filter(r => r.path === '/sessions').length, 0)
  await anywayOverRest('[data-start-held]')
  assert.equal(button('Start session').disabled, false, 'Start anyway did not end the hold')
})

// Copilot 5064659197: the record is the page bundle's, not a page component's
test('5064659197: a Start still in flight when the user leaves holds Start on that machine after the page is opened again', async () => {
  const pending = deferred()
  const machines = twoMachines({}, { start: () => pending.promise })
  await mount({ machines })
  await click(button('Start session'))
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/srv/b')
  await click(button('Start'))
  await reopen()
  assert.ok(document.querySelector('[data-start-held="vm-1"]'), 'the reopened page forgot the Start in flight')
  assert.equal(document.querySelector('[data-start-held="local"]') === null, true, 'another machine is held')
  await click(button('Start session'))
  assert.deepEqual(startOptions(), ['local'], 'the reopened page offered a second Start on that machine')
  await click(button('Cancel'))
  // a read does not end a Start in flight, however late
  monoLater(10 * RPC_START_MS)
  await polls()
  assert.ok(document.querySelector('[data-start-held="vm-1"]'), 'a read ended a Start still in flight')
  // its answer comes (to no page component): it started, so Start is on again
  await act(async () => pending.resolve({ session: 'otter', conductor_id: 'c1' }))
  await flush()
  assert.equal(document.querySelector('[data-start-held="vm-1"]') === null, true, 'a known outcome did not end the hold')
  assert.equal(callsTo('vm-1', 0, 'start').length, 1)
})

test('5064659197: after an unknown Start the page is opened again: Start stays off until Start anyway after the expiry', async () => {
  const machines = twoMachines({}, { start: () => { throw transport('no_reply', 'request timed out') } })
  await mount({ machines })
  await click(button('Start session'))
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/srv/b')
  await click(button('Start'))
  await reopen()
  assert.ok(document.querySelector('[data-start-held="vm-1"]'), 'the reopened page forgot the unknown Start')
  await polls()
  assert.ok(document.querySelector('[data-start-held="vm-1"]'), 'a read before the expiry ended the hold')
  monoLater(RPC_START_MS + 2000)
  await polls()
  await readAgain()
  await reopen() // and again: the record and its read are kept
  await startAnyway('[data-start-held="vm-1"]')
})

test('5063708263: one machine: an unknown Start over REST closes with the backend\'s text and holds until Start anyway; a known failure keeps the form and its key; an edit gets a new key', async () => {
  const bodies = []
  let answer = () => ({ error: { code: 'result_unknown', message: START_UNKNOWN_BACKEND, retryable: false } })
  await mount({
    machines: { local: { label: 'MacBook', backend: {} } },
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': () => shelf(up('2.a'), []),
      'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
      'POST /sessions': body => { bodies.push(body); return answer() }
    }
  })
  await click(button('Start session'))
  await type(dirInput(), '/w')
  const reads = rest.filter(r => r.path === '/shelf').length
  await click(button('Start'))
  assert.equal(dialog() === null, true, 'the Start dialog stayed open after an unknown Start')
  assert.ok(text().includes(START_UNKNOWN_BACKEND), text())
  assert.ok(rest.filter(r => r.path === '/shelf').length > reads, 'the shelf was not read again')
  // Start on that machine is off (the same record). Its REST shelf answers name the machine's
  // clock (round 18b), so a read of CAO after the first answer after the expiry offers Start anyway
  assert.equal(button('Start session').disabled, true, 'Start was on again right after an unknown Start')
  monoLater(RPC_START_MS + 2000)
  await tick(5000)
  await polls()
  assert.equal(button('Start session').disabled, true, 'a read after the expiry ended the hold')
  assert.equal(document.querySelector('[data-start-held]').textContent, START_HELD, 'Start anyway on the first answer after the expiry')
  await anywayOverRest('[data-start-held]')
  assert.equal(button('Start session').disabled, false, 'Start anyway did not end the hold')
  // a new Start: a new key; a known failure keeps the form and its key...
  await click(button('Start session'))
  await type(dirInput(), '/w')
  answer = () => ({ error: { code: 'cao_error', message: 'CAO refused to start the session.', retryable: false } })
  await click(button('Start'))
  assert.notEqual(bodies[1].idempotency_key, bodies[0].idempotency_key, 'the unknown Start\'s key was used again')
  assert.ok(dialog().textContent.includes('CAO refused to start the session.'))
  assert.equal(dirInput().disabled, false)
  await click(button('Start'))
  assert.equal(bodies[2].idempotency_key, bodies[1].idempotency_key)
  // ...and an edit after it gets a new key
  await type(dirInput(), '/w2')
  answer = () => ({ session: 'cao-otter', conductor_id: 'c1' })
  await click(button('Start'))
  assert.notEqual(bodies[3].idempotency_key, bodies[1].idempotency_key, 'an edited form reused the key')
  assert.equal(bodies[3].working_directory, '/w2')
})
// the page's deadline of an RPC Start (rpc.ts RPC_TIMEOUT_MS.start): (2 s + 30 s) + 15 s
const RPC_START_MS = 47000
const START_UNKNOWN_PAGE = 'No answer from this machine in time, so it is not known whether the session started. Start stays off on this machine until the start\'s time has run out and this machine has read CAO since then. Then check the shelf before you choose Start anyway.'
// No read ends a held Start (round 17): after its time ran out and a read of its machine reached
// CAO, the page offers Start anyway; the user's click ends the hold on that machine
async function startAnyway(where) {
  const held = () => document.querySelector(where)
  assert.ok(held() && held().textContent.startsWith(START_CHECK), held() && held().textContent)
  await click(buttonIn(held(), 'Start anyway'))
  assert.equal(held() === null, true, 'Start anyway kept the hold')
}
// Copilot 5065981858: Start anyway needs a read of CAO that began after the first answer to a
// read sent after the expiry, on the machine's clock: time goes on and the machine is read again
async function readAgain() {
  monoLater(2000)
  await polls()
}
// Round 18b: this branch's REST shelf answers name the machine's clock (`served_at`), so Start
// anyway comes over REST as over RPC: after a read of CAO begun after the first answer after the
// expiry. Only for the Start anyway mark: REST writes stay main's (no `expires_at`).
async function anywayOverRest(where) {
  await readAgain()
  await startAnyway(where)
  for (const w of rest.filter(r => r.method !== 'GET')) assert.equal(w.body && 'expires_at' in w.body, false, `a REST write with expires_at: ${w.path}`)
}
// `main`'s backend: its REST answers do not carry the machine's clock, so no Start anyway. The way
// out is a new load of the plugin (Reload desktop plugins, or a restart).
async function noClockUntilReload(where) {
  const held = () => document.querySelector(where)
  assert.equal(held() && held().textContent, START_NO_CLOCK)
  assert.equal(buttonIn(held(), 'Start anyway'), undefined, 'Start anyway without a read on the machine\'s clock')
  await act(async () => root.unmount())
  await mount(lastMount)
  assert.equal(document.querySelector('[data-start-held]') === null, true, 'a new load of the plugin kept the hold')
}
const START_NO_CLOCK = "Start is off on this machine: the last start's result is not known. This machine's answers do not carry its clock, so the page cannot tell when the shelf is newer than that start. Check the shelf, then use Reload desktop plugins (⌘K or Ctrl+K) to turn Start on again. That can start that session a second time."
const START_UNKNOWN_BACKEND = 'CAO did not answer, so it is not known whether the session started. Check the shelf before you start it again.'

test('5060796634: a Stop pressed on the one-machine page whose plan comes after a second machine connects: its dialog opens', async () => {
  const plan = deferred()
  const machines = { local: { label: 'MacBook', backend: { shelf: ONE_SHELF } } }
  await mount({
    machines,
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': ONE_SHELF,
      'POST /stop/plan': () => plan.promise,
      'POST /stop/execute': () => ({ results: [{ name: 'pay', outcome: 'stopped' }] })
    }
  })
  await click(buttonIn(document.querySelector('[data-session="pay"]'), 'Stop...'))
  machines['vm-1'] = { label: 'Build VM', backend: { shelf: () => shelf(up('2.b'), []) } }
  await tick(30000)
  assert.ok(section('local') && section('vm-1'), 'the machines page')
  await act(async () => plan.resolve(planOf('pay')))
  await flush()
  assert.ok(dialog(), 'the plan that came after the switch was lost')
  await click(stopButton())
  assert.equal(rest.filter(r => r.path === '/stop/execute').length, 1, 'the stop went to the route Stop was pressed on')
  assert.ok(text().includes('pay: stopped'), text())
  assert.equal(stopButton(), undefined, 'the results show, with no second Stop')
  await click(button('Done'))
  assert.equal(dialog() === null, true, 'Done closes the dialog')
})

test('5060796673: one Stop at a time: while one is planned or running, the other Stop buttons are off, and it is never replaced', async () => {
  const plan = deferred()
  const run = deferred()
  const machines = twoMachines(
    { 'stop.plan': () => planOf('docs') },
    { 'stop.plan': () => plan.promise, 'stop.execute': () => run.promise }
  )
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop...'))
  const others = () => [...document.querySelectorAll('[data-session] button')].filter(b => b.textContent === 'Stop...')
  assert.ok(others().every(b => b.disabled), 'another Stop can be pressed while one is planned')
  assert.equal(others()[0].title, PLANNING_BUSY)
  await act(async () => plan.resolve(planOf('pay')))
  await flush()
  await click(stopButton())
  assert.ok(others().every(b => b.disabled), 'another Stop can be pressed while one runs')
  assert.equal(callsTo('local', 0, 'stop.plan').length, 0, 'a second plan was asked for')
  await act(async () => run.resolve({ results: [{ name: 'pay', outcome: 'stopped' }] }))
  await flush()
  assert.ok(text().includes('Build VM: Stopped 1 of 1 sessions'))
  assert.equal(stopButton(), undefined, 'the results show, with no second Stop')
  await click(button('Done'))
  assert.equal(dialog() === null, true, 'Done closes the dialog')
  assert.ok(others().every(b => !b.disabled), 'the Stop buttons are on again')
  // a plan that fails ends the operation too
  machines.local.backend['stop.plan'] = () => { throw refusal('permission_denied') }
  await click(buttonIn(cardIn(section('local'), 'docs'), 'Stop...'))
  assert.ok(text().includes('MacBook: permission_denied'), text()) // a plan is a read: its own reason
  assert.ok(others().every(b => !b.disabled))
})

test('5060796603: an open Start, Settings or Stop on the one-machine page sends nothing after REST moves to another route', async () => {
  let config = config0
  await mount({
    machines: { local: { label: 'MacBook', backend: {}, routes: [route('local'), opsRoute('local')] } },
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': ONE_SHELF,
      'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
      'GET /config': () => config,
      'PUT /config': body => { config = body; return body },
      'POST /sessions': () => assert.fail('the start went to the other profile'),
      'POST /stop/plan': () => planOf('pay'),
      'POST /stop/execute': () => assert.fail('the stop went to the other profile')
    }
  })
  await click(button('Start session'))
  await type(dirInput(), '/w')
  setFocus({ connectionId: 'local', profile: 'ops' }) // pluginCtx.rest() now goes to `ops`
  await click(button('Start'))
  assert.ok(dialog().textContent.includes(MOVED), dialog().textContent)
  await click(button('Cancel'))

  setFocus(LOCAL)
  await click(button('Settings'))
  setFocus({ connectionId: 'local', profile: 'ops' })
  await act(async () => document.querySelector('form[aria-label=Settings]').dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true })))
  await flush()
  assert.equal(rest.filter(r => r.path === '/config' && r.method === 'PUT').length, 0, 'Settings were saved to the other profile')
  assert.ok(document.querySelector('form[aria-label=Settings]').textContent.includes(MOVED))
  await click(button('Close'))

  setFocus(LOCAL)
  await polls() // a render with REST back on the route these cards were read from: Stop is on
  await click(buttonIn(document.querySelector('[data-session="pay"]'), 'Stop...'))
  setFocus({ connectionId: 'local', profile: 'ops' })
  await click(stopButton())
  assert.ok(dialog(), 'the dialog stays: nothing was stopped')
  assert.equal(rest.filter(r => r.path === '/stop/execute').length, 0)
  // said on the button (the route is no longer on the page) or by the refused call
  const said = `${text()} ${stopButton().title}`
  assert.ok(said.includes(MOVED), said)
})
const MOVED = 'now sends this page\'s calls to another machine or profile'

test('5060796648: a first visit with one machine learns its route first: History and All history stay open when a second machine connects', async () => {
  const machines = { local: { label: 'MacBook', backend: { shelf: () => ({ ...shelf(up('2.a'), [session('pay', { history_count: 1 })]), history_total: 1 }), history: () => HIST('0a0a0a0a'), 'history.all': () => ({ closed: [], complete: true }) } } }
  await mount({
    machines,
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': () => ({ ...shelf(up('2.a'), [session('pay', { history_count: 1 })]), history_total: 1 }),
      'GET /sessions/pay/history': () => HIST('0a0a0a0a'),
      'GET /history': () => ({ closed: [], complete: true })
    }
  })
  assert.deepEqual(routeReads, ['local'], 'the one machine\'s route is read')
  await click(button('History (1)'))
  await click(button('All history (1 closed helpers)'))
  machines['vm-1'] = { label: 'Build VM', backend: { shelf: () => shelf(up('2.b'), []) } }
  await tick(30000)
  assert.ok(section('local') && section('vm-1'), 'the machines page')
  assert.ok(regionIn(section('local'), 'History of pay'), 'the drawer closed when a second machine connected')
  assert.ok(regionIn(section('local'), 'All history'), 'All history closed')
})


// ------------------------------------------------------------------- round 5 (Copilot, 2026-12)
const PLANNING_BUSY = 'Another Stop is being planned. Wait for it, or cancel it.'
const PLANNING = 'Reading what Stop would end…'
const SERVED_OTHER = "This machine's backend runs this page's calls as another profile than this one, so the page shows nothing of it and sends nothing. Focus an agent of this profile, or make this connection the window's own."

test('5063708245: no focused agent: an open Start sends nothing once an agent is focused', async () => {
  await mount({
    machines: { local: { label: 'MacBook', backend: {} } },
    focused: null,
    active: 'local',
    restRoutes: {
      'GET /shelf': ONE_SHELF,
      'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
      'POST /sessions': () => assert.fail('the start went to the focused agent\'s route')
    }
  })
  await click(button('Start session'))
  await type(dirInput(), '/w')
  setFocus({ connectionId: 'vm-9', profile: 'default' }) // pluginCtx.rest() now goes there
  await click(button('Start'))
  assert.ok(dialog().textContent.includes(MOVED), dialog().textContent)
  assert.equal(rest.filter(r => r.path === '/sessions').length, 0)
})

test('5063708245: no focused agent: open Settings and Stop send nothing once the window\'s own connection changes', async () => {
  let active = 'local'
  await mount({
    machines: { local: { label: 'MacBook', backend: {} } },
    focused: null,
    active: 'local',
    restRoutes: {
      'GET /shelf': ONE_SHELF,
      'GET /config': () => config0,
      'PUT /config': () => assert.fail('Settings were saved to another connection'),
      'POST /stop/plan': () => planOf('pay'),
      'POST /stop/execute': () => assert.fail('the stop went to another connection')
    }
  })
  host.activeConnectionId = () => active
  await click(button('Settings'))
  active = 'vm-9'
  await act(async () => document.querySelector('form[aria-label=Settings]').dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true })))
  await flush()
  assert.equal(rest.filter(r => r.path === '/config' && r.method === 'PUT').length, 0)
  assert.ok(document.querySelector('form[aria-label=Settings]').textContent.includes(MOVED))
  active = 'local' // back before Settings close: a window on another connection is the machines page
  await click(button('Close'))
  await click(buttonIn(document.querySelector('[data-session="pay"]'), 'Stop...'))
  active = 'vm-9'
  await click(stopButton())
  assert.equal(rest.filter(r => r.path === '/stop/execute').length, 0)
})

test('5063708245: the roster does not answer in time: the one-machine page, and its open Start is pinned all the same', async () => {
  await mount({
    machines: { local: { label: 'MacBook', backend: {} } },
    hang: true,
    focused: null,
    active: 'local',
    restRoutes: {
      'GET /shelf': ONE_SHELF,
      'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
      'POST /sessions': () => assert.fail('the start went to the focused agent\'s route')
    }
  })
  await tick(4000) // the first read of the machines gives up: the one-machine page
  await click(button('Start session'))
  await type(dirInput(), '/w')
  setFocus({ connectionId: 'vm-9', profile: 'ops' })
  await click(button('Start'))
  assert.ok(dialog().textContent.includes(MOVED), dialog().textContent)
  assert.equal(rest.filter(r => r.path === '/sessions').length, 0)
})

test('5063708307: a gateway launched as a named profile serves the default route: the section shows nothing of it and sends nothing', async () => {
  const machines = twoMachines({}, {
    start: () => assert.fail('a start went to the named profile'),
    'stop.plan': () => assert.fail('a stop plan went to the named profile'),
    ask: () => assert.fail('an ask went to the named profile')
  })
  machines['vm-1'].kind = 'remote'
  machines['vm-1'].servesAs = 'work' // `hermes -p work gateway`: Desktop sends the call with no profile
  await mount({ machines, focused: LOCAL })
  assert.equal(status('vm-1'), SERVED_OTHER)
  assert.equal(section('vm-1').querySelectorAll('[data-session]').length, 0, 'its sessions were shown')
  await click(button('Start session'))
  assert.deepEqual([...machineSelect().options].map(o => o.textContent), ['MacBook'], 'Start offers the other profile')
  assert.deepEqual(callsTo('vm-1').filter(c => c.method !== `${RPC}shelf`), [])
  // every call names the route's profile, so the backend can refuse a write for another one
  assert.ok(callsTo('vm-1').length > 0)
  assert.ok(rpc.filter(c => c.machine === 'vm-1').every(c => c.params.expect_profile === 'default'), JSON.stringify(rpc))
})

test('5063708331: the one machine that can be read is not where REST goes (the focused machine is down): its section, with its sessions and Start', async () => {
  const machines = twoMachines({ start: () => ({ session: 'cao-otter', conductor_id: 'c1' }) })
  machines['vm-1'].reachable = false
  machines['vm-1'].error = 'timed out'
  await mount({ machines, focused: { connectionId: 'vm-1', profile: 'default' }, active: 'local' })
  assert.ok(section('local'), 'the healthy machine\'s section is gone')
  assert.ok(section('local').textContent.includes('docs'))
  assert.equal(status('vm-1'), 'This machine is not reachable: timed out.')
  assert.ok(text().includes("the one this page's own calls go to"), text())
  await click(button('Start session'))
  // the focused agent's machine cannot start: no other machine is chosen in its place
  assert.equal(machineSelect().value, '')
  await choose(machineSelect(), 'local')
  await type(dirInput(), '/w')
  await click(button('Start'))
  assert.deepEqual(rpc.filter(c => c.method === `${RPC}start`).map(c => c.machine), ['local'])
  assert.deepEqual(rest.filter(c => c.method !== 'GET'), [], 'a write went over pluginCtx.rest')
})

test('5063708331: no focused agent and the window\'s own connection is down: the other machine\'s section; on the window\'s own machine: the one-machine page', async () => {
  const machines = twoMachines()
  machines['vm-1'].reachable = false
  await mount({ machines, focused: null, active: 'vm-1' })
  assert.ok(section('local'), 'the healthy machine\'s section is gone')
  await mount({ machines, focused: null, active: 'local', restRoutes: { 'GET /shelf': ONE_SHELF } })
  assert.equal(section('local'), null)
  assert.ok(button('Settings'), 'the one-machine page')
})

test('5064862723: the Stop dialog says why its Stop is off in its own text, not only in a title', async () => {
  const machines = twoMachines({}, { 'stop.plan': () => planOf('pay') })
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop...'))
  assert.equal(stopButton().disabled, false)
  assert.equal(dialog().querySelector('[data-testid=stop-off]'), null, 'no reason while Stop is on')
  machines['vm-1'].backend.shelf = () => { throw new Error('socket closed') }
  await live(5000)
  assert.equal(stopButton().disabled, true, 'off while its poll fails')
  const said = dialog().querySelector('[data-testid=stop-off]')
  assert.ok(said, 'the dialog shows no text of why Stop is off')
  assert.equal(said.textContent, 'The CAO Shelf API is not answering.')
  assert.equal(stopButton().getAttribute('aria-describedby'), said.id, 'the button is described by it')
})

test('5063708324: a Stop planned on several machines whose plan comes while the one-machine page has no shelf yet: Stop stays off', async () => {
  const plan = deferred()
  const firstRead = deferred()
  const machines = twoMachines({ 'stop.plan': () => plan.promise })
  await mount({ machines, focused: LOCAL, restRoutes: { 'GET /shelf': () => firstRead.promise } })
  await click(buttonIn(cardIn(section('local'), 'pay'), 'Stop...'))
  delete machines['vm-1']
  await tick(30000)
  assert.equal(section('local'), null, 'the one-machine page')
  await act(async () => plan.resolve(planOf('pay')))
  await flush()
  assert.ok(stopButton(), 'the dialog shows')
  assert.equal(stopButton().disabled, true, 'Stop was on before the first read')
  assert.equal(stopButton().title, 'Reading CAO…')
})

test('5063708361: a pending Stop plan shows, with a Cancel that ends it; a late plan is dropped; the other Stops say it is planned', async () => {
  const plan = deferred()
  const machines = twoMachines({}, { 'stop.plan': () => plan.promise, 'stop.execute': () => assert.fail('a cancelled Stop ran') })
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop...'))
  assert.ok(dialog() && dialog().textContent.includes(PLANNING), 'no pending Stop shows')
  const others = () => [...document.querySelectorAll('[data-session] button')].filter(b => b.textContent === 'Stop...')
  assert.ok(others().every(b => b.disabled))
  assert.equal(others()[0].title, PLANNING_BUSY)
  await click(button('Cancel'))
  assert.equal(dialog() === null, true)
  assert.ok(others().every(b => !b.disabled), 'the cancelled plan still holds the Stop buttons')
  await act(async () => plan.resolve(planOf('pay')))
  await flush()
  assert.equal(dialog() === null, true, 'the late plan opened a dialog')
})

test('5063708377: the one-session Stop gets the one-session deadlines', async () => {
  const machines = twoMachines({}, { 'stop.plan': () => planOf('pay'), 'stop.execute': () => ({ results: [{ name: 'pay', outcome: 'stopped' }] }) })
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop...'))
  await click(stopButton())
  const call = (2 + 10) * 1000
  assert.deepEqual(callsTo('vm-1', 0, 'stop.plan').map(c => c.timeoutMs), [call + 15000])
  assert.deepEqual(callsTo('vm-1', 0, 'stop.execute').map(c => c.timeoutMs), [30000 + 2 * call + 15000])
})

test('5063708347: an Ask whose result is unknown clears only the text it sent; a newer draft stays', async () => {
  const pending = deferred()
  const machines = twoMachines({}, { ask: () => pending.promise })
  await mount({ machines })
  const input = () => section('vm-1').querySelector('input[placeholder="Ask the conductor..."]')
  await type(input(), 'first')
  await click(buttonIn(section('vm-1'), 'Send'))
  await type(input(), 'second, typed while it ran')
  await act(async () => pending.reject(new Error('Request timed out')))
  await flush()
  assert.ok(text().includes('not known whether the message was sent'), text())
  assert.equal(input().value, 'second, typed while it ran', 'the newer draft was erased')
  // unchanged since it was sent: cleared, as before
  machines['vm-1'].backend.ask = () => { throw new Error('Request timed out') }
  await type(input(), 'third')
  await click(buttonIn(section('vm-1'), 'Send'))
  assert.equal(input().value, '')
})

test('5063708347: an Answer whose result is unknown clears the box only if it still holds what was sent (a suggested answer too)', async () => {
  const waiting = () => shelf(up('2.b'), [session('ap', { helpers: [waiter] })])
  const machines = twoMachines({}, { shelf: waiting, prompt: promptOf(['Delete? [y/n]']), answer: () => { throw new Error('Request timed out') } })
  await mount({ machines })
  const box = () => section('vm-1').querySelector('input[placeholder="Type an answer..."]')
  await type(box(), 'my own draft')
  await click(buttonIn(section('vm-1'), 'Approve')) // sends "y"
  assert.ok(text().includes('not known whether the answer was typed'), text())
  assert.equal(box().value, 'my own draft', 'the draft was erased by the suggested answer')
  // a timeout comes at the call's deadline, past the answer's expiry: no hold is left (5066347133)
  monoLater(RPC_ANSWER_MS)
  await type(box(), 'n')
  await click(buttonIn(section('vm-1'), 'Send answer'))
  assert.equal(box().value, '', 'the answer that was sent stays in the box')
})

// ------------------------------------------------------------------- round 6 (Copilot, 2026-12)
const UNKNOWN_ROUTE = 'does not tell which machine this page\'s calls go to'
const OPS = { connectionId: 'local', profile: 'ops' }

test('5063902641: one machine: Stop goes to the route of the read it shows; after the focus moves it is off until a fresh read', async () => {
  // the same session name on both profiles: a Stop of the default profile's card must never stop ops's
  const stops = []
  await mount({
    machines: { local: { label: 'MacBook', backend: {}, routes: [route('local'), opsRoute('local')] } },
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': () => shelf(up(focus.profile === 'ops' ? '2.o' : '2.a'), [session('pay')]),
      'GET /config': () => config0,
      'POST /stop/plan': () => planOf('pay'),
      'POST /stop/execute': () => { stops.push(focus.profile); return { results: [{ name: 'pay', outcome: 'stopped' }] } }
    }
  })
  await click(button('Settings')) // holds the one-machine page
  setFocus(OPS) // pluginCtx.rest() now goes to ops; the cards are still default's
  await click(buttonIn(document.querySelector('[data-session="pay"]'), 'Stop...'))
  if (dialog() && stopButton()) await click(stopButton())
  assert.deepEqual(stops, [], 'the default card\'s Stop stopped ops\'s session')
  assert.equal(rest.filter(r => r.path === '/stop/plan').length, 0, 'a plan was read on ops for the default card')
  assert.ok(text().includes(MOVED), text())
  // a fresh read of ops: its cards, and Stop is on again for them
  await polls()
  assert.ok(text().includes('2.o'), 'the shelf was not read again')
  if (button('Cancel')) await click(button('Cancel'))
  await click(buttonIn(document.querySelector('[data-session="pay"]'), 'Stop...'))
  await click(stopButton())
  assert.deepEqual(stops, ['ops'])
})

test('5063902641: one machine, no focused agent: a Stop pressed after the window\'s connection changed sends nothing', async () => {
  let active = 'local'
  await mount({
    machines: { local: { label: 'MacBook', backend: {} } },
    focused: null,
    active: 'local',
    restRoutes: {
      'GET /shelf': ONE_SHELF,
      'POST /stop/plan': () => assert.fail('a plan was read on another connection')
    }
  })
  host.activeConnectionId = () => active
  active = 'vm-9'
  await click(buttonIn(document.querySelector('[data-session="pay"]'), 'Stop...'))
  assert.equal(rest.filter(r => r.path === '/stop/plan').length, 0)
  assert.ok(text().includes(MOVED), text())
})

test('5063902661: no focused agent and the window\'s connection unknown: Start, Settings and Stop send nothing', async () => {
  for (const unknown of [() => { delete host.activeConnectionId }, () => { host.activeConnectionId = () => { throw new Error('gone') } }]) {
    await mount({
      machines: { local: { label: 'MacBook', backend: {} } },
      focused: null,
      restRoutes: {
        'GET /shelf': ONE_SHELF,
        'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
        'GET /config': () => config0,
        'PUT /config': () => assert.fail('Settings were saved to a route the page cannot name'),
        'POST /sessions': () => assert.fail('a Start went to a route the page cannot name'),
        'POST /stop/plan': () => assert.fail('a plan was read on a route the page cannot name')
      }
    })
    unknown()
    assert.equal(document.querySelector('[data-machine]') === null, true, 'the one-machine page')
    await click(button('Start session'))
    await type(dirInput(), '/w')
    await click(button('Start'))
    assert.equal(rest.filter(r => r.path === '/sessions').length, 0, 'the Start was sent')
    assert.ok(dialog().textContent.includes(UNKNOWN_ROUTE), dialog().textContent)
    await click(button('Cancel'))
    await click(button('Settings'))
    await act(async () => document.querySelector('form[aria-label=Settings]').dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true })))
    await flush()
    assert.equal(rest.filter(r => r.method === 'PUT').length, 0, 'Settings were saved')
    await click(button('Close'))
    await click(buttonIn(document.querySelector('[data-session="pay"]'), 'Stop...'))
    assert.equal(rest.filter(r => r.path === '/stop/plan').length, 0, 'a Stop plan was read')
    // said on the button (off: the page cannot tell where REST goes) or by the refused call
    const stop = buttonIn(document.querySelector('[data-session="pay"]'), 'Stop...')
    assert.ok(`${text()} ${stop.title}`.includes(UNKNOWN_ROUTE), `${text()} ${stop.title}`)
    await act(async () => root.unmount())
    root = null
  }
})

test('5072817310: the focus cannot be read (a throw, undefined, a half owner) though the window\'s connection is told: Start, Settings and Stop send nothing', async () => {
  const unreadable = [() => { throw new Error('gone') }, () => undefined, () => ({ connectionId: '', profile: 'ops' })]
  for (const get of unreadable) {
    await mount({
      machines: { local: { label: 'MacBook', backend: {} } },
      focused: null,
      active: 'local',
      restRoutes: {
        'GET /shelf': ONE_SHELF,
        'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
        'GET /config': () => config0,
        'PUT /config': () => assert.fail('Settings were saved to a route the page cannot name'),
        'POST /sessions': () => assert.fail('a Start went to a route the page cannot name'),
        'POST /stop/plan': () => assert.fail('a plan was read on a route the page cannot name')
      }
    })
    host.state = { focusedSessionOwner: { get } }
    assert.equal(document.querySelector('[data-machine]') === null, true, 'the one-machine page')
    await click(button('Start session'))
    await type(dirInput(), '/w')
    await click(button('Start'))
    assert.equal(rest.filter(r => r.path === '/sessions').length, 0, 'the Start was sent')
    assert.ok(dialog().textContent.includes(UNKNOWN_ROUTE), dialog().textContent)
    await click(button('Cancel'))
    await click(button('Settings'))
    await act(async () => document.querySelector('form[aria-label=Settings]').dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true })))
    await flush()
    assert.equal(rest.filter(r => r.method === 'PUT').length, 0, 'Settings were saved')
    assert.ok(text().includes(UNKNOWN_ROUTE), text())
    await click(button('Close'))
    await click(buttonIn(document.querySelector('[data-session="pay"]'), 'Stop...'))
    assert.equal(rest.filter(r => r.path === '/stop/plan').length, 0, 'a Stop plan was read')
    const stop = buttonIn(document.querySelector('[data-session="pay"]'), 'Stop...')
    assert.ok(`${text()} ${stop.title}`.includes(UNKNOWN_ROUTE), `${text()} ${stop.title}`)
    await act(async () => root.unmount())
    root = null
  }
})

test('5072817310: a Desktop with host.agents but without focusedSessionOwner: the one-machine page\'s Start, Settings and Stop go out, as on main', async () => {
  for (const older of [() => { delete host.state }, () => { host.state = {} }]) {
    await mount({
      machines: { local: { label: 'MacBook', backend: {} } },
      focused: null,
      active: 'local',
      restRoutes: {
        'GET /shelf': ONE_SHELF,
        'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
        'GET /config': () => config0,
        'PUT /config': body => body,
        'POST /sessions': () => ({ session: 'cao-otter', conductor_id: 'c1' }),
        'POST /stop/plan': () => new Promise(() => {})
      }
    })
    older()
    await tick(30000) // a read on that Desktop
    assert.equal(document.querySelector('[data-machine]') === null, true, 'the one-machine page')
    await click(buttonIn(document.querySelector('[data-session="pay"]'), 'Stop...'))
    assert.equal(rest.filter(r => r.path === '/stop/plan').length, 1, 'the Stop plan was not read')
    await click(button('Cancel'))
    await click(button('Settings'))
    await act(async () => document.querySelector('form[aria-label=Settings]').dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true })))
    await flush()
    assert.equal(rest.filter(r => r.path === '/config' && r.method === 'PUT').length, 1, 'Settings were not saved')
    await click(button('Close'))
    await click(button('Start session'))
    await type(dirInput(), '/w')
    await click(button('Start'))
    assert.equal(rest.filter(r => r.path === '/sessions').length, 1, 'the Start was not sent')
    assert.ok(!text().includes(UNKNOWN_ROUTE), text())
    await act(async () => root.unmount())
    root = null
  }
})

test('5063902687: a known Start failure is in the page notice too, so a route change during the Start does not erase it', async () => {
  const pending = deferred()
  const machines = twoMachines({}, { start: () => pending.promise })
  machines['vm-1'].routes = [route('vm-1'), opsRoute('vm-1')]
  await mount({ machines, focused: { connectionId: 'vm-1', profile: 'default' } })
  await click(button('Start session'))
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/w')
  await click(button('Start'))
  setFocus({ connectionId: 'vm-1', profile: 'ops' }) // vm-1's section is now its ops route
  await tick(30000)
  await act(async () => pending.resolve({ status: 400, error: { code: 'invalid_request', message: 'the working directory does not exist', retryable: false } }))
  await flush()
  const live = document.querySelector('[data-testid=live-region]').textContent
  assert.ok(live.includes('Build VM: the working directory does not exist'), `the failure was lost: ${live}`)
})

test('5063902687: a known Start failure on the same route keeps the form, the directory typed and the notice', async () => {
  const machines = twoMachines({}, { start: () => ({ status: 400, error: { code: 'invalid_request', message: 'the working directory does not exist', retryable: false } }) })
  await mount({ machines })
  await click(button('Start session'))
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/w')
  await click(button('Start'))
  assert.ok(dialog().textContent.includes('the working directory does not exist'))
  assert.equal(dirInput().value, '/w', 'the directory typed was erased')
  assert.ok(document.querySelector('[data-testid=live-region]').textContent.includes('Build VM: the working directory does not exist'))
})

test('5063902704: the focus moves from a machine that is down to the one that can be read, the roster the same: the one-machine page, with Settings', async () => {
  const machines = twoMachines()
  machines['vm-1'].reachable = false
  machines['vm-1'].error = 'timed out'
  await mount({ machines, focused: { connectionId: 'vm-1', profile: 'default' }, active: 'local', restRoutes: { 'GET /shelf': ONE_SHELF, 'GET /config': () => config0 } })
  assert.ok(section('local'), 'the machines page while the focused machine is down')
  setFocus(LOCAL)
  await tick(30000) // the next read of the machines: the same roster
  assert.equal(section('local') === null, true, 'still the machines page after the focus moved to the machine that can be read')
  assert.ok(button('Settings'), 'no Settings')
  setFocus({ connectionId: 'vm-1', profile: 'default' })
  await tick(30000)
  assert.ok(section('local'), 'and back')
})

test('5063902716: the one-machine page shows the other machines\' status lines, with no cards and no actions; Settings stays', async () => {
  await mount({
    machines: {
      local: { label: 'MacBook', backend: {} },
      'ssh-1': { label: 'Lab box', kind: 'ssh', error: 'connect-on-demand' },
      'vm-2': { label: 'Old VM', reachable: false, error: 'connection timed out' },
      'vm-n': { label: 'Named URL', kind: 'remote', routes: [opsRoute('vm-n')] }
    },
    focused: LOCAL,
    restRoutes: { 'GET /shelf': ONE_SHELF, 'GET /config': () => config0 }
  })
  assert.equal(document.querySelector('[data-machine]') === null, true, 'the page switched kind')
  const other = id => document.querySelector(`[data-other-machine="${id}"]`)
  assert.equal(other('local') === null, true, 'the machine the page reads is not listed again')
  assert.ok(String(other('ssh-1')?.textContent).includes('Lab box'))
  assert.ok(String(other('ssh-1')?.textContent).includes('Not connected. Connect to this machine'))
  assert.ok(String(other('vm-2')?.textContent).includes('This machine is not reachable: connection timed out.'))
  assert.ok(String(other('vm-n')?.textContent).includes('sends this page\'s calls on this connection to the profile its gateway runs as'))
  // vm-n lists no default route, so the advice names the route's own profile (pr-review F1 at 52f42053)
  assert.ok(String(other('vm-n')?.textContent).includes('Focus an agent of this profile,'), 'the advice names a profile vm-n lists')
  for (const id of ['ssh-1', 'vm-2', 'vm-n']) {
    assert.equal(other(id)?.querySelectorAll('button, input').length, 0, `${id} has actions`)
  }
  assert.equal(document.querySelectorAll('[data-session]').length, 2, 'only the readable machine\'s cards')
  assert.ok(button('Settings'))
  assert.ok(calls.every(c => c.machine === 'local' || c.method !== `${RPC}shelf`), 'a machine that cannot be read was called')
})

// the owner lock's refusal (hermes/dashboard/runtimes.py own): another process on that machine runs its CAO Shelf
const OWNED = 'Another process on this machine runs this CAO Shelf (pid 4242, hermes dashboard, since 2026-12-27 10:02 UTC), and only one may, so this one does not. Use that one (with Hermes: the gateway, as Hermes Desktop does), or stop it. This page tries again by itself.'
const owned = () => ({ status: 409, error: { code: 'runtime_elsewhere', message: OWNED, retryable: false } })

test('J2: a machine whose CAO Shelf another process owns says so, offers nothing, and reads it once that process has exited', async () => {
  const machines = { local: twoMachines().local, 'vm-1': { label: 'Build VM', backend: { shelf: owned, profiles: owned, start: owned } } }
  await mount({ machines })
  assert.equal(status('vm-1'), OWNED)
  assert.equal(section('vm-1').querySelectorAll('button').length, 0)
  await click(button('Start session'))
  assert.deepEqual(startOptions(), ['local'], 'Start offers the machine whose shelf runs elsewhere')
  await click(button('Cancel'))
  machines['vm-1'].backend = twoMachines()['vm-1'].backend // the other process exited
  const restore = later(31000)
  try {
    await polls()
    await polls()
  } finally {
    restore()
  }
  assert.equal(status('vm-1'), 'http://127.0.0.1:9889 · 2.b')
})

test('J2: one machine over REST: the refusal is shown, and the next read serves once the other process has exited', async () => {
  let owner = true
  await mount({
    machines: { local: { label: 'MacBook', backend: {} } },
    focused: LOCAL,
    restRoutes: { 'GET /shelf': () => (owner ? Promise.reject(Object.assign(new Error(OWNED), { status: 409, code: 'runtime_elsewhere' })) : ONE_SHELF()) }
  })
  assert.ok(text().includes(OWNED), text())
  owner = false
  await polls()
  assert.ok(!text().includes(OWNED) && document.querySelector('[data-session="pay"]'), text())
})

// ------------------------------------------------------------------- round 8 (Copilot, 2026-12)
const ROUTES2 = [route('local'), opsRoute('local')]
/** One machine with two profiles: each REST call answers as the profile the focus is on now. */
function twoProfiles(extra = {}) {
  return {
    'GET /shelf': () => shelf(up(focus.profile === 'ops' ? '2.o' : '2.a'), [session('pay', { helpers: [waiter] })]),
    'GET /terminals/w1/prompt': () => promptOf([`question of ${focus.profile}`])(),
    'GET /sessions/pay/history': () => HIST(focus.profile === 'ops' ? '0000000f' : '0000000d'),
    'GET /config': () => config0,
    ...extra
  }
}
// a path's calls whatever their query: the one-machine page reads `/shelf?since=<revision>` on the
// route of the cards it shows (#2048)
const sent = path => rest.filter(r => r.path.split('?')[0] === path)

test('5064086801: one machine: Ask, Answer, the question and History of a card go to the route it was read from; after the focus moves, nothing is sent until a fresh read', async () => {
  await mount({
    machines: { local: { label: 'MacBook', backend: {}, routes: ROUTES2 } },
    focused: LOCAL,
    restRoutes: twoProfiles({
      'POST /sessions/pay/ask': () => ({ delivery: 'delivered' }),
      'POST /terminals/w1/answer': () => ({ delivered: true, terminal_id: 'w1' })
    })
  })
  assert.ok(text().includes('question of default'), text())
  setFocus(OPS) // pluginCtx.rest() now goes to ops; the cards (and the question) are default's
  const card = () => document.querySelector('[data-session="pay"]')
  await type(card().querySelector('input[placeholder="Ask the conductor..."]'), 'status?')
  await click(buttonIn(card(), 'Send'))
  assert.deepEqual(sent('/sessions/pay/ask'), [], 'the default card\'s Ask went to ops')
  await click(buttonIn(card(), 'Approve'))
  assert.deepEqual(sent('/terminals/w1/answer'), [], 'the default card\'s Answer went to ops')
  const reads = sent('/terminals/w1/prompt').length
  await tick(10000) // the question's own refresh (AnswerBox PROMPT_REFRESH_MS)
  assert.equal(sent('/terminals/w1/prompt').length, reads, 'the default card\'s question was read on ops')
  assert.ok(!text().includes('question of ops'), 'ops\'s question shows under the default card')
  await click([...card().querySelectorAll('button')].find(b => b.textContent.startsWith('History')))
  assert.deepEqual(sent('/sessions/pay/history'), [], 'the default card\'s History was read on ops')
  assert.ok(text().includes(MOVED), text())
  const ask = buttonIn(card(), 'Send')
  assert.equal(ask.disabled, true, 'Ask stays on after the move')
  assert.ok(ask.title.includes(MOVED), ask.title)
  // a fresh read of ops: its cards, and their calls go to ops
  await polls()
  assert.ok(text().includes('2.o'), 'the shelf was not read again')
  await type(card().querySelector('input[placeholder="Ask the conductor..."]'), 'status?')
  await click(buttonIn(card(), 'Send'))
  assert.equal(sent('/sessions/pay/ask').length, 1, 'Ask is not on again after a fresh read')
  assert.ok(text().includes('question of ops'), text())
})

test('5064086828: one machine: the shelf shows ops before the machines are read again; its Stop stays on once they are', async () => {
  const stops = []
  const machines = { local: { label: 'MacBook', backend: {}, routes: ROUTES2 } }
  await mount({
    machines,
    focused: LOCAL,
    restRoutes: twoProfiles({
      'POST /stop/plan': () => planOf('pay'),
      'POST /stop/execute': () => { stops.push(focus.profile); return { results: [{ name: 'pay', outcome: 'stopped' }] } }
    })
  })
  setFocus(OPS)
  await polls() // the shelf poll reads ops; the machines are not read again yet (no Settings open)
  assert.ok(text().includes('2.o'), 'ops was not read')
  await click(buttonIn(document.querySelector('[data-session="pay"]'), 'Stop...'))
  assert.equal(sent('/stop/plan').length, 1, 'ops\'s Stop read no plan')
  assert.equal(stopButton().disabled, false, `Stop is off: ${stopButton().title}`)
  await tick(30000) // the machines are read again: the route is ops
  await polls()
  assert.equal(stopButton().disabled, false, `Stop is off once the machines caught up: ${stopButton().title}`)
  await click(stopButton())
  assert.deepEqual(stops, ['ops'])
})

const NOT_CONNECTED = 'Not connected. Connect to this machine, and the shelf then reads its CAO.'

test('5064086839: one machine that is not connected: the page reads nothing and offers nothing, and says so; once it connects, it reads', async () => {
  const machines = { local: { label: 'MacBook', kind: 'ssh', error: 'connect-on-demand' } }
  await mount({ machines, active: 'local', restRoutes: { 'GET /shelf': ONE_SHELF, 'GET /config': () => config0 } })
  await tick(5000)
  await polls()
  assert.deepEqual(rest, [], 'the page called a machine it says is not connected')
  assert.ok(text().includes(NOT_CONNECTED), text())
  assert.equal(button('Start session'), undefined, 'Start is offered')
  assert.equal(button('Settings'), undefined, 'Settings are offered')
  assert.equal(document.querySelector('[data-session]'), null)
  // every source not connected, and the page cannot tell where REST goes: the same
  machines['ssh-2'] = { label: 'Lab box', kind: 'ssh', error: 'connect-on-demand' }
  host.activeConnectionId = () => { throw new Error('gone') }
  await tick(30000)
  await polls()
  assert.deepEqual(rest, [])
  // it connects: the page reads it as before
  delete machines['ssh-2']
  delete machines.local.error
  host.activeConnectionId = () => 'local'
  await tick(30000)
  await polls()
  assert.ok(sent('/shelf').length >= 1, 'the page did not read the machine once it connected')
  assert.ok(document.querySelector('[data-session="pay"]'), text())
})

test('5064086839: the focused machine not connected and another not reachable: nothing is read; a roster that does not answer, or a Desktop without it, reads as before', async () => {
  const machines = {
    local: { label: 'MacBook', reachable: false, error: 'socket closed' },
    'ssh-1': { label: 'Lab box', kind: 'ssh', error: 'connect-on-demand' }
  }
  await mount({ machines, focused: { connectionId: 'ssh-1', profile: 'default' }, restRoutes: { 'GET /shelf': ONE_SHELF } })
  await polls()
  assert.deepEqual(rest, [], 'the page read the focused machine, which is not connected')
  assert.ok(text().includes(NOT_CONNECTED) && text().includes('This machine is not reachable: socket closed.'), text())
  await act(async () => root.unmount())
  // the roster never answers: after the first wait, the one-machine page reads REST as on main
  await mount({ machines, hang: true, restRoutes: { 'GET /shelf': ONE_SHELF } })
  await tick(4000)
  assert.ok(sent('/shelf').length >= 1, 'a roster that does not answer stopped the page')
})

test('5064086801: one machine: a poll of the same route does not read a card\'s question again', async () => {
  await mount({ machines: { local: { label: 'MacBook', backend: {}, routes: ROUTES2 } }, focused: LOCAL, restRoutes: twoProfiles() })
  const reads = sent('/terminals/w1/prompt').length
  assert.equal(reads, 1)
  await tick(5000) // the shelf's poll only, not the question's own refresh
  await tick(5000)
  assert.ok(sent('/shelf').length >= 3, 'the shelf was not polled')
  assert.equal(sent('/terminals/w1/prompt').length, reads, 'each poll read the question again')
})

// ------------------------------------------------------------------- round 9 (Copilot, 2026-12)
test('5064298601: one machine: the focus moves to a machine the roster already says is not connected; the next poll sends nothing', async () => {
  const machines = {
    local: { label: 'MacBook', backend: {} },
    'ssh-1': { label: 'Lab box', kind: 'ssh', error: 'connect-on-demand' }
  }
  await mount({ machines, focused: LOCAL, restRoutes: { 'GET /shelf': ONE_SHELF } })
  assert.ok(document.querySelector('[data-session="pay"]'), text())
  const reads = sent('/shelf').length
  setFocus({ connectionId: 'ssh-1', profile: 'default' }) // the page has not rendered since
  await tick(5000) // the shelf's poll fires first, before any other timer renders the page
  assert.equal(sent('/shelf').length, reads, 'the poll called a machine the roster says is not connected')
  await polls()
  assert.equal(sent('/shelf').length, reads, 'a later poll called it')
  assert.ok(text().includes(NOT_CONNECTED), text())
  setFocus(LOCAL) // back: the poll reads again
  await tick(30000)
  await polls()
  assert.ok(sent('/shelf').length > reads, 'the poll did not read again once the focus came back')
})

test('5064298627: one machine: it becomes not connected while Start is in flight; the form, its answer and the notice stay, and nothing else is called', async () => {
  const started = deferred()
  const machines = { local: { label: 'MacBook', backend: {} } }
  await mount({
    machines,
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': ONE_SHELF,
      'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
      'POST /sessions': () => started.promise
    }
  })
  await click(button('Start session'))
  await type(dirInput(), '/w')
  await click(button('Start'))
  machines.local = { label: 'MacBook', kind: 'ssh', error: 'connect-on-demand' }
  await tick(30000)
  assert.ok(dialog(), 'the Start dialog closed when its machine became not connected')
  assert.ok(text().includes(NOT_CONNECTED), text())
  const before = rest.length
  await polls()
  await polls()
  assert.deepEqual(rest.slice(before), [], 'the page called the machine that is not connected')
  await act(async () => started.resolve({ session: 'cao-otter', conductor_id: 'c1' }))
  await flush()
  assert.equal(dialog() === null, true, 'the dialog closed')
  assert.ok(text().includes('Session cao-otter started'), `the answer is not shown: ${text()}`)
  assert.ok(document.querySelector('[data-testid="machine-lines"]'), 'no dialog open: the machine lines')
  assert.deepEqual(rest.slice(before), [], 'a call after the start answered')
})

test('5064298627: one machine: it becomes not connected while Settings is open; Settings stays and saves nothing', async () => {
  const machines = { local: { label: 'MacBook', backend: {} } }
  await mount({
    machines,
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': ONE_SHELF,
      'GET /config': () => config0,
      'PUT /config': () => assert.fail('Settings were saved to a machine that is not connected')
    }
  })
  await click(button('Settings'))
  machines.local = { label: 'MacBook', kind: 'ssh', error: 'connect-on-demand' }
  await tick(30000)
  const form = () => document.querySelector('form[aria-label=Settings]')
  assert.ok(form(), 'Settings closed when its machine became not connected')
  await act(async () => form().dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true })))
  await flush()
  assert.equal(rest.filter(r => r.path === '/config' && r.method === 'PUT').length, 0)
  assert.ok(form().textContent.includes(NOT_CONNECTED), form().textContent)
  // it connects again while Settings is open: the page reads it at once, not at the poll's next turn
  const reads = sent('/shelf').length
  machines.local = { label: 'MacBook', backend: {} }
  await tick(30000)
  assert.ok(sent('/shelf').length > reads, 'the page did not read the machine once it connected again')
  machines.local = { label: 'MacBook', kind: 'ssh', error: 'connect-on-demand' }
  await tick(30000)
  await click(button('Close'))
  assert.ok(document.querySelector('[data-testid="machine-lines"]'), text())
})


// ------------------------------------------------------------------- round 13 (Copilot, pr-review)
const START_HELD = "Start is off on this machine: the last start's result is not known. It stays off until that start's time has run out and this machine has read CAO since then."
const START_CHECK = "Start is off on this machine: the last start's result is not known, and it may still have made a session. Check the shelf first: Start anyway can start that session a second time."
const SERVED_UNKNOWN = "This machine's backend cannot tell which profile it serves, so the page shows nothing of it and sends nothing. The gateway log on that machine says why."
const caoAt = port => ({ reachable: true, base_url: `http://127.0.0.1:${port}`, version: `v${port}` })

// Copilot 5065350369, 5065350396: a Start that is not known holds every profile of its machine,
// and no read ends it: not a complete read of ops (another port, or one CAO by two addresses), nor
// a complete read of default, the route it went to. A read of CAO after the expiry, of either
// profile (one machine, one clock), offers Start anyway
for (const [name, opsAt] of [['two ports', 'http://127.0.0.1:9999'], ['5065350396: one CAO by two addresses', 'http://127.0.0.1:9889']]) {
  test(`one machine, two profiles (${name}): a Start not known on default holds ops; no complete read of either ends it`, async () => {
    await mount({
      machines: { local: { label: 'MacBook', backend: {}, routes: ROUTES2 } },
      focused: LOCAL,
      restRoutes: {
        'GET /shelf': () => ({
          ...(focus.profile === 'ops'
            ? shelf({ ...caoAt(9999), base_url: opsAt }, [session('pay')])
            : shelf({ ...caoAt(9889), base_url: 'http://localhost:9889' }, [session('pay')])),
          complete: true // an older backend's word that the read shows every session: it ends nothing
        }),
        'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
        'POST /sessions': () => Promise.reject(new Error(`502: ${JSON.stringify(unknownEnvelope('CAO did not answer the start.'))}`))
      }
    })
    await click(button('Start session'))
    await type(dirInput(), '/w')
    await click(button('Start'))
    assert.equal(sent('/sessions').length, 1)
    assert.equal(button('Start session').disabled, true, 'no hold after the unknown Start')
    monoLater(RPC_START_MS + 2000)
    setFocus(OPS)
    await polls()
    assert.ok(text().includes('v9999'), 'ops was not read')
    assert.equal(button('Start session').disabled, true, 'a Start not known on default left Start on for ops')
    const held = () => document.querySelector('[data-start-held]')
    assert.equal(held() && held().textContent, START_HELD)
    // back on default, the route the Start went to: its complete reads end nothing either
    setFocus(LOCAL)
    for (let i = 0; i < 3; i += 1) {
      await polls()
      assert.ok(text().includes('v9889'), 'default was not read')
      assert.equal(button('Start session').disabled, true, 'a complete read of the Start\'s own route ended the hold')
    }
    assert.equal(sent('/sessions').length, 1)
    // pr-review F2: the page says why, and offers Start anyway over REST
    await anywayOverRest('[data-start-held]')
    assert.equal(button('Start session').disabled, false)
  })
}

// Copilot 5065814993: Settings move the profile the Start went to onto another CAO; a complete read
// of the new CAO ends nothing, nor does one of the old CAO when Settings move it back
test('5065814993: one machine, a Start not known, then Settings change its profile\'s CAO address: no read ends the hold', async () => {
  let config = { cao_url: 'http://127.0.0.1:9889', poll_seconds: 5, warm_hours: 1, stale_hours: 24, persist_history: false }
  const port = () => Number(new URL(config.cao_url).port)
  await mount({
    machines: { local: { label: 'MacBook', backend: {} } },
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': () => ({ ...shelf(caoAt(port()), [session('pay')]), complete: true }),
      'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
      'GET /config': () => config,
      'PUT /config': body => { config = body; return body },
      'POST /sessions': () => Promise.reject(new Error(`502: ${JSON.stringify(unknownEnvelope('CAO did not answer the start.'))}`))
    }
  })
  await click(button('Start session'))
  await type(dirInput(), '/w')
  await click(button('Start'))
  assert.equal(sent('/sessions').length, 1)
  monoLater(RPC_START_MS + 2000)
  const save = async url => {
    await click(button('Settings'))
    const form = () => document.querySelector('form[aria-label=Settings]')
    const field = [...form().querySelectorAll('label')].find(l => l.textContent === 'CAO address')
    await type(document.getElementById(field.htmlFor), url)
    await act(async () => form().dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true })))
    await flush()
    await click(button('Close'))
  }
  await save('http://127.0.0.1:9999')
  assert.equal(config.cao_url, 'http://127.0.0.1:9999', 'Settings were not saved')
  for (let i = 0; i < 2; i += 1) {
    await polls()
    assert.ok(text().includes('v9999'), 'the new CAO was not read')
    assert.equal(button('Start session').disabled, true, 'a complete read of the new CAO ended the hold')
  }
  await save('http://127.0.0.1:9889') // back to the CAO the Start went to: no read of it ends it
  await polls()
  assert.ok(text().includes('v9889'), 'the old CAO was not read')
  assert.equal(button('Start session').disabled, true, 'a complete read of the old CAO ended the hold')
  assert.equal(sent('/sessions').length, 1)
  await anywayOverRest('[data-start-held]')
  assert.equal(button('Start session').disabled, false)
})

test('5065350435: one machine, a Start with no focused agent (profile not known), then focus on default: no read ends it', async () => {
  await mount({
    machines: { local: { label: 'MacBook', backend: {}, routes: ROUTES2 } },
    focused: null,
    restRoutes: {
      'GET /shelf': () => shelf(caoAt(9889), [session('pay')]),
      'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
      'POST /sessions': () => Promise.reject(new Error(`502: ${JSON.stringify(unknownEnvelope('CAO did not answer the start.'))}`))
    }
  })
  await click(button('Start session'))
  await type(dirInput(), '/w')
  await click(button('Start'))
  assert.equal(sent('/sessions').length, 1)
  const held = () => document.querySelector('[data-start-held]')
  setFocus(LOCAL)
  await polls() // before the expiry: it holds and says it waits
  assert.ok(held() && held().textContent === START_HELD, held() && held().textContent)
  monoLater(RPC_START_MS + 2000)
  await polls()
  // a read of the machine after the expiry: it does not end the hold; Start anyway does
  assert.equal(button('Start session').disabled, true, 'a read ended a Start whose profile was not known')
  assert.equal(sent('/sessions').length, 1)
  await anywayOverRest('[data-start-held]')
  assert.equal(button('Start session').disabled, false)
})

const DOWN_AT = { reachable: false, base_url: 'http://127.0.0.1:9999', error: { message: 'connection refused' } }
// Copilot 5065564028: after the Start's time ran out, reads of ops, that do not reach CAO or are
// never complete, end nothing; one that does not reach CAO offers no Start anyway, and one of CAO
// after the first answer after the expiry does
test('5065564028: one machine, a Start not known on default, then reads of ops that are never complete: none ends it', async () => {
  let opsUp = false
  await mount({
    machines: { local: { label: 'MacBook', backend: {}, routes: ROUTES2 } },
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': () => (focus.profile === 'ops'
        ? { ...shelf(opsUp ? caoAt(9999) : { ...DOWN_AT, version: 'v9999' }, [session('pay')]), complete: false }
        : shelf(caoAt(9889), [session('pay')])),
      'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
      'POST /sessions': () => Promise.reject(new Error(`502: ${JSON.stringify(unknownEnvelope('CAO did not answer the start.'))}`))
    }
  })
  await click(button('Start session'))
  await type(dirInput(), '/w')
  await click(button('Start'))
  assert.equal(sent('/sessions').length, 1)
  const held = () => document.querySelector('[data-start-held]')
  monoLater(RPC_START_MS + 2000)
  setFocus(OPS)
  await polls() // ops's backend does not reach CAO: nothing to check, no Start anyway
  assert.ok(held() && held().textContent === START_HELD, held() && held().textContent)
  await readAgain()
  assert.ok(held() && held().textContent === START_HELD, held() && held().textContent)
  opsUp = true
  for (let i = 0; i < 3; i += 1) {
    await polls()
    assert.ok(text().includes('v9999'), 'ops was not read')
    assert.equal(button('Start session').disabled, true, 'a read of ops ended the hold')
  }
  assert.equal(sent('/sessions').length, 1)
  await anywayOverRest('[data-start-held]')
  assert.equal(button('Start session').disabled, false)
})

test('pr-review F2, 5065981858: a machine section says why its Start is off; Start anyway only once a read of CAO began after the first answer after the expiry', async () => {
  let snapshot = 'fresh' // 'old': the poller is busy, its last snapshot was read before the Start; 'down': CAO does not answer
  let old = null
  const machines = twoMachines({}, {
    start: () => { throw new Error('Request timed out') },
    shelf: () => (snapshot === 'down'
      ? shelf(DOWN, [])
      : { ...shelf(up('2.b'), [session('pay')]), complete: true, ...(snapshot === 'old' ? { last_good_at: old } : {}) })
  })
  machines['vm-1'].clock = -3 * 86400000 // the machine's clock is three days behind the page's
  await mount({ machines })
  old = isoSeconds(machineNow(machines['vm-1']) - 1000)
  await click(button('Start session'))
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/srv/b')
  await click(button('Start'))
  const held = () => document.querySelector('[data-start-held="vm-1"]')
  assert.equal(held() && held().textContent, START_HELD)
  await polls() // a complete read before the time ran out: no Start anyway, no end
  assert.equal(held() && held().textContent, START_HELD)
  assert.equal(buttonIn(held(), 'Start anyway'), undefined, 'Start anyway before the start\'s time ran out')
  monoLater(RPC_START_MS + 2000)
  snapshot = 'old'
  for (let i = 0; i < 3; i += 1) {
    await readAgain() // answers after the expiry with a snapshot read before it: no Start anyway
    assert.equal(held() && held().textContent, START_HELD)
  }
  snapshot = 'down'
  await readAgain() // a machine whose CAO does not answer: none either
  assert.equal(held() && held().textContent, START_HELD)
  snapshot = 'fresh'
  await readAgain() // a read of CAO begun after the first answer after the expiry
  assert.equal(document.querySelector('[data-start-held="local"]') === null, true, 'another machine is held')
  await startAnyway('[data-start-held="vm-1"]')
  await click(button('Start session'))
  assert.deepEqual(startOptions(), ['local', 'vm-1'])
  await click(button('Cancel'))
})

test('pr-review F1: a machine whose backend cannot tell its profile says so, not that it runs another profile', async () => {
  const machines = twoMachines()
  machines['vm-1'].servesAs = null
  await mount({ machines })
  assert.equal(status('vm-1'), SERVED_UNKNOWN)
  assert.equal(buttonIn(section('vm-1'), 'Stop...'), undefined)
  assert.equal(status('local'), 'http://127.0.0.1:9889 · 2.a')
})

test('5065031496: one machine: History and All history opened on a new profile\'s cards before the roster has it stay open when it does', async () => {
  await mount({
    machines: { local: { label: 'MacBook', backend: {}, routes: ROUTES2 } },
    focused: LOCAL,
    restRoutes: twoProfiles({ 'GET /history': () => ({ closed: [], complete: true }) })
  })
  setFocus(OPS)
  await polls() // the shelf poll reads ops; the machines are not read again yet
  assert.ok(text().includes('2.o'), 'ops was not read')
  const card = () => document.querySelector('[data-session="pay"]')
  await click([...card().querySelectorAll('button')].find(b => b.textContent.startsWith('History')))
  await click([...document.querySelectorAll('button')].find(b => b.textContent.startsWith('All history')))
  assert.ok(regionIn(document.body, 'History of pay'), 'the drawer did not open')
  assert.ok(regionIn(document.body, 'All history'), 'All history did not open')
  await tick(30000) // the machines are read again: the roster's route is ops now
  await polls()
  assert.ok(regionIn(document.body, 'History of pay'), 'the drawer closed when the roster caught up')
  assert.ok(regionIn(document.body, 'All history'), 'All history closed when the roster caught up')
})

// ------------------------------------------------------------------ round 19 (Copilot, 2026-12)
// the page's deadline of an RPC Answer (rpc.ts RPC_TIMEOUT_MS.answer): 24 s + (2 s + 10 s) + 15 s.
// The Answer's expires_at is before it, and the backend refuses the call after that.
const RPC_ANSWER_MS = 51000
const ANSWER_HELD = "Answering is off for this terminal: the last answer has had no reply, so it may still be typed. It comes back when that answer's reply comes or its time has run out, within a minute."

test('5066347133: an Answer whose call got no reply: no other answer to that terminal until its expiry, across a reread and a reopen', async () => {
  let answers = 0
  // the same session and terminal id on the other machine
  const machines = twoMachines({
    shelf: () => shelf(up('2.a'), [session('pay', { helpers: [waiter] })]),
    prompt: promptOf(['Deploy? [y/n]']),
    answer: () => ({ delivered: true })
  }, {
    shelf: () => shelf(up('2.b'), [session('pay', { helpers: [waiter] })]),
    prompt: promptOf(['Delete? [y/n]']),
    // rejected at once: the original may still wait in the gateway's queue for this connection
    answer: () => { answers += 1; throw new Error('the connection dropped') }
  })
  await mount({ machines })
  const approve = () => buttonIn(section('vm-1'), 'Approve')
  const answerBox = () => section('vm-1').querySelector('input[placeholder="Type an answer..."]')
  const held = () => section('vm-1').textContent.includes(ANSWER_HELD)
  await click(approve())
  assert.equal(answers, 1)
  assert.ok(text().includes('Build VM: No answer from this machine in time, so it is not known whether the answer was typed.'), text())
  assert.equal(approve().disabled, true, 'a suggested answer is offered again at once')
  assert.ok(held(), section('vm-1').textContent)
  await tick(10000) // the question is read again: still off
  assert.equal(approve().disabled, true, 'a reread of the question offered the answer again')
  await type(answerBox(), 'y')
  assert.equal(buttonIn(section('vm-1'), 'Send answer').disabled, true, 'a typed answer can be sent')
  await reopen() // the cards mount again: the record is the page's, not the card's
  assert.equal(approve().disabled, true, 'a reopened page offered the answer again')
  assert.ok(held(), section('vm-1').textContent)
  await click(approve())
  monoLater(RPC_ANSWER_MS - 1000)
  await tick(10000)
  assert.equal(approve().disabled, true, 'offered again before the answer\'s time ran out')
  assert.equal(answers, 1, 'a second answer was sent before the first one\'s expiry')
  // the other machine's terminal of the same id is not held
  assert.equal(buttonIn(section('local'), 'Approve').disabled, false, 'another machine\'s terminal is held')
  monoLater(1000)
  await tick(10000) // its time ran out: the buttons are back
  assert.equal(approve().disabled, false, 'the answer stays off after its time ran out')
  assert.ok(!held(), section('vm-1').textContent)
  await click(approve())
  assert.equal(answers, 2)
})

test('5066347171, 5066347195: one machine, a switch to another profile on one CAO address: no Ask draft and no All history of the old profile', async () => {
  let hang = false
  const closed = id => ({ closed: [{ session: 'pay', terminal_id: id, rows: 1, last_at: READ_AT }], complete: true })
  await mount({
    machines: { local: { label: 'MacBook', backend: {}, routes: ROUTES2 } },
    focused: LOCAL,
    restRoutes: twoProfiles({
      'POST /sessions/pay/ask': () => ({ delivery: 'delivered' }),
      'GET /history': () => (hang ? new Promise(() => {}) : closed(focus.profile === 'ops' ? 'oooo0001' : 'dddd0001'))
    })
  })
  const card = () => document.querySelector('[data-session="pay"]')
  const askBox = () => card().querySelector('input[placeholder="Ask the conductor..."]')
  const allHistory = () => [...document.querySelectorAll('button')].find(b => b.textContent.startsWith('All history'))
  await click(allHistory())
  assert.ok(text().includes('helper dddd'), text())
  await type(askBox(), 'status of default?')
  setFocus(OPS)
  await polls() // a read of ops: the same session name, tier and CAO address
  assert.ok(text().includes('2.o'), 'ops was not read')
  assert.equal(askBox().value, '', 'the default card\'s draft is under ops\'s card')
  await click(buttonIn(card(), 'Send'))
  assert.deepEqual(sent('/sessions/pay/ask'), [], 'the default draft was sent to ops')
  await click(allHistory()) // All history is open on ops too
  assert.ok(text().includes('helper oooo'), text())
  hang = true // the next history read does not answer
  setFocus(LOCAL)
  await polls() // back on default, whose All history is open
  assert.ok(text().includes('2.a'), 'default was not read')
  assert.ok(regionIn(document.body, 'All history'), 'All history closed')
  assert.ok(!text().includes('helper oooo'), 'ops\'s history is shown under default')
  assert.ok(regionIn(document.body, 'All history').textContent.includes('Loading…'))
})

test('5066347222: a shelf poll the page drops (a new read took its place) does not offer Start anyway; the read it shows does', async () => {
  let snapshot = 'old'
  let old = null
  let wait = null // the next poll of vm-1 answers when this does
  const answer = kind => ({ ...shelf(up('2.b'), [session('pay')]), complete: true, ...(kind === 'old' ? { last_good_at: old } : {}) })
  const machines = twoMachines({}, {
    start: () => { throw new Error('Request timed out') },
    shelf: () => {
      if (wait) {
        const w = wait
        wait = null
        return w.promise
      }
      return answer(snapshot)
    }
  })
  await mount({ machines })
  old = isoSeconds(machineNow(machines['vm-1']) - 1000)
  await click(button('Start session'))
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/srv/b')
  await click(button('Start'))
  const held = () => document.querySelector('[data-start-held="vm-1"]')
  monoLater(RPC_START_MS + 2000)
  await readAgain() // the first answer after the expiry: the mark; its snapshot is older
  assert.equal(held() && held().textContent, START_HELD)
  const dropped = deferred()
  wait = dropped
  await readAgain() // a poll of vm-1 is in flight
  await act(async () => document.dispatchEvent(new dom.window.Event('visibilitychange'))) // a new read takes its place
  await flush()
  monoLater(2000)
  await act(async () => dropped.resolve(answer('fresh'))) // the dropped poll: a read of CAO after the mark
  await flush()
  assert.equal(held() && held().textContent, START_HELD, 'a dropped poll offered Start anyway')
  snapshot = 'fresh'
  await readAgain() // the page shows a read of CAO begun after the mark
  await startAnyway('[data-start-held="vm-1"]')
})

// ------------------------------------------------------------------ round 20 (Copilot, 2026-12)
// Copilot 5066536891: the Answer's hold is taken at the send, so a card that mounts again while
// the first answer is pending (a reopened page, the one-machine page's REST card) sends no second
// one; a reply ends the hold at once
test('5066536891: a pending RPC Answer, then a reopened page: no second answer; its reply turns the buttons on at once', async () => {
  const replies = []
  const machines = twoMachines({}, {
    shelf: () => shelf(up('2.b'), [session('pay', { helpers: [waiter] })]),
    prompt: promptOf(['Delete? [y/n]']),
    answer: () => { const d = deferred(); replies.push(d); return d.promise }
  })
  await mount({ machines })
  const approve = () => buttonIn(section('vm-1'), 'Approve')
  const held = () => section('vm-1').textContent.includes(ANSWER_HELD)
  await click(approve()) // pending: the gateway has not answered
  assert.equal(replies.length, 1)
  assert.equal(approve().disabled, true)
  assert.ok(!held(), 'the box that sent it says it is held')
  await reopen() // the cards mount again while the first answer is pending
  assert.equal(approve().disabled, true, 'a remounted card offered a second answer while the first was pending')
  assert.ok(held(), section('vm-1').textContent)
  await click(approve())
  assert.equal(replies.length, 1, 'a second answer went out while the first was pending')
  await act(async () => replies[0].resolve({ delivered: true }))
  await flush()
  assert.equal(approve().disabled, false, 'the reply did not turn the buttons on')
  assert.ok(!held(), section('vm-1').textContent)
  await click(approve())
  assert.equal(replies.length, 2)
})

test('5066536891: a pending RPC Answer, then the one-machine page of that machine over REST: no second answer until its reply', async () => {
  const replies = []
  const restAnswers = []
  const machines = twoMachines({
    shelf: () => shelf(up('2.a'), [session('pay', { helpers: [waiter] })]),
    prompt: promptOf(['Deploy? [y/n]']),
    answer: () => { const d = deferred(); replies.push(d); return d.promise }
  }, {})
  await mount({
    machines,
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': () => shelf(up('2.a'), [session('pay', { helpers: [waiter] })]),
      'GET /terminals/w1/prompt': promptOf(['Deploy? [y/n]']),
      'POST /terminals/w1/answer': body => { restAnswers.push(body); return { delivered: true } }
    }
  })
  await click(buttonIn(section('local'), 'Approve'))
  assert.equal(replies.length, 1)
  machines['vm-1'].reachable = false
  await tick(30000) // the other machine left: the one-machine page of local, over REST
  assert.equal(section('local') === null, true, 'still the machines page')
  const approve = () => button('Approve')
  assert.equal(approve().disabled, true, 'the REST card offered a second answer while the RPC one was pending')
  assert.ok(text().includes(ANSWER_HELD), text())
  await click(approve())
  assert.deepEqual(restAnswers, [], 'a second answer went out over REST while the first was pending')
  await act(async () => replies[0].resolve({ error: { code: 'prompt_changed', message: 'changed', retryable: false }, status: 409 }))
  await flush()
  assert.equal(approve().disabled, false, 'a known reply did not turn the buttons on')
  await click(approve())
  assert.equal(restAnswers.length, 1)
})

// Copilot 5066536935: the chosen machine goes away and comes back on the same route: the form
// keeps what was typed, but Start waits for that cycle's profile list, and stays off if it fails
test('5066536935: the chosen machine comes back on the same route: Start is off while its profiles are read again, and after that read fails', async () => {
  let bDown = false
  let profiles = () => ({ profiles: [{ name: 'dev-b' }, { name: 'ops-b' }] })
  let starts = 0
  const machines = twoMachines({}, {
    shelf: () => shelf(bDown ? DOWN : up('2.b'), [session('pay')]),
    profiles: () => profiles(),
    start: body => { starts += 1; return { session: 'second', conductor_id: 'c2', body } }
  })
  await mount({ machines, focused: { connectionId: 'vm-1', profile: 'default' } })
  await click(button('Start session'))
  assert.equal(machineSelect().value, 'vm-1')
  await type(dirInput(), '/srv/b')
  assert.equal(button('Start').disabled, false, 'the first list did not turn Start on')
  const cycle = async () => {
    bDown = true
    await tick(5000)
    assert.equal(button('Start').disabled, true, 'Start is on while the machine is down')
    bDown = false
    await tick(5000)
    assert.equal(machineSelect().value, 'vm-1')
    assert.equal(dirInput().value, '/srv/b', 'the form did not keep what was typed')
  }
  const read = deferred()
  profiles = () => read.promise
  await cycle() // back, its profiles read again: pending
  assert.equal(button('Start').disabled, true, 'Start is on with the last cycle\'s profiles while the new read is pending')
  await click(button('Start'))
  await act(async () => read.reject(new Error('the connection dropped')))
  await flush()
  assert.equal(button('Start').disabled, true, 'Start is on with the last cycle\'s profiles after the new read failed')
  await click(button('Start'))
  assert.equal(starts, 0, 'a Start was sent with the last cycle\'s profiles')
  profiles = () => ({ profiles: [{ name: 'ops-b' }] })
  await cycle() // back again, and this time its profiles are read
  assert.equal(button('Start').disabled, false, 'Start stays off after a good read')
  await click(button('Start'))
  assert.equal(starts, 1)
  assert.equal(rpc.find(c => c.machine === 'vm-1' && c.method === `${RPC}start`).params.body.agent_profile, 'ops-b')
})

// ------------------------------------------------- drafts and a pending Ask across a page switch
const ASK_BOX = 'input[placeholder="Ask the conductor..."]'
const ANSWER_BOX = 'input[placeholder="Type an answer..."]'
const QUESTION_CHANGED = 'The question changed. Your typed answer was cleared.'
const waitingPay = version => shelf(up(version), [session('pay', { helpers: [waiter] })])
const payCard = (el = document) => el && el.querySelector('[data-session="pay"]')

test('drafts: a second machine becomes ready while an Ask and an Answer are typed: both stay on the same card, and on the way back', async () => {
  const machines = { local: { label: 'MacBook', backend: { shelf: () => waitingPay('2.a'), prompt: promptOf(['Deploy? [y/n]']) } } }
  await mount({
    machines,
    focused: LOCAL,
    restRoutes: { 'GET /shelf': () => waitingPay('2.a'), 'GET /terminals/w1/prompt': promptOf(['Deploy? [y/n]']) }
  })
  assert.equal(document.querySelector('[data-machine]') === null, true, 'the one-machine page')
  await type(payCard().querySelector(ASK_BOX), 'status?')
  await type(payCard().querySelector(ANSWER_BOX), 'n, not yet')
  machines['vm-1'] = twoMachines()['vm-1']
  await tick(30000)
  assert.ok(section('local') && section('vm-1'), 'the machines page')
  const card = () => payCard(section('local'))
  assert.equal(card().querySelector(ASK_BOX).value, 'status?', 'the Ask draft was lost at the switch')
  assert.equal(card().querySelector(ANSWER_BOX).value, 'n, not yet', 'the Answer draft was lost at the switch')
  assert.equal(payCard(section('vm-1')).querySelector(ASK_BOX).value, '', 'another machine\'s card of the same session got the draft')
  // edited on the machines page, then the second machine goes away: the one-machine page keeps both
  await type(card().querySelector(ASK_BOX), 'status now?')
  delete machines['vm-1']
  await tick(30000)
  assert.equal(document.querySelector('[data-machine]') === null, true, 'the one-machine page again')
  assert.equal(payCard().querySelector(ASK_BOX).value, 'status now?', 'the Ask draft was lost on the way back')
  assert.equal(payCard().querySelector(ANSWER_BOX).value, 'n, not yet', 'the Answer draft was lost on the way back')
  assert.equal(rpc.some(c => c.method === `${RPC}ask` || c.method === `${RPC}answer`), false, 'a draft was sent')
  assert.equal(rest.some(r => r.method === 'POST'), false, 'a draft was sent')
})

test('drafts: an Answer draft belongs to its prompt; a draft whose session goes away is not kept', async () => {
  let token = `1:${'a'.repeat(32)}`
  let sessions = () => waitingPay('2.a')
  const prompt = () => ({ ...promptOf(['Deploy? [y/n]'])(), prompt_token: token })
  const machines = { local: { label: 'MacBook', backend: { shelf: () => sessions(), prompt } } }
  await mount({ machines, focused: LOCAL, restRoutes: { 'GET /shelf': () => sessions(), 'GET /terminals/w1/prompt': prompt } })
  await type(payCard().querySelector(ANSWER_BOX), 'y')
  // CAO asks something new while the page switches: the new card reads the new prompt first
  token = `2:${'b'.repeat(32)}`
  machines['vm-1'] = twoMachines()['vm-1']
  await tick(30000)
  const card = () => payCard(section('local'))
  assert.ok(card(), 'the machines page shows pay')
  assert.equal(card().querySelector(ANSWER_BOX).value, '', 'the old prompt\'s draft is offered for the new prompt')
  assert.ok(text().includes(QUESTION_CHANGED), text())
  // a draft whose session leaves the read is gone when it comes back
  await type(card().querySelector(ASK_BOX), 'status?')
  sessions = () => shelf(up('2.a'), [])
  await polls()
  assert.equal(payCard(section('local')) === null, true, 'pay left the read')
  sessions = () => waitingPay('2.a')
  await polls()
  assert.equal(card().querySelector(ASK_BOX).value, '', 'the draft of a session that went away came back')
})

test('a slow Ask: a second machine becomes ready while it is on its way: the new card shows it pending, offers no second Ask, and its outcome shows', async () => {
  const asked = deferred()
  const sends = []
  const machines = { local: { label: 'MacBook', backend: { shelf: () => shelf(up('2.a'), [session('pay')]) } } }
  await mount({
    machines,
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': () => shelf(up('2.a'), [session('pay')]),
      'POST /sessions/pay/ask': body => { sends.push(body); return asked.promise }
    }
  })
  await type(payCard().querySelector(ASK_BOX), 'status?')
  await click(buttonIn(payCard(), 'Send'))
  assert.equal(sends.length, 1)
  machines['vm-1'] = twoMachines()['vm-1']
  await tick(30000)
  const card = () => payCard(section('local'))
  assert.ok(card(), 'the machines page shows pay')
  // what a user who sees no pending Ask does: press Ask (typing the message again if it is gone)
  const kept = card().querySelector(ASK_BOX).value
  if (kept !== 'status?') await type(card().querySelector(ASK_BOX), 'status?')
  assert.equal(buttonIn(card(), 'Send').disabled, true, 'Ask is offered again while the first is on its way')
  assert.equal(buttonIn(card(), 'Stop...').disabled, true, 'Stop is on while the Ask runs, unlike on the card that sent it')
  await click(buttonIn(card(), 'Send'))
  assert.equal(sends.length + actionsOn('local').length, 1, 'the message was sent twice')
  assert.equal(kept, 'status?', 'the text on its way was lost')
  await act(async () => asked.resolve({ delivery: 'delivered' }))
  await flush()
  assert.ok(text().includes('Message delivered to the conductor of pay.'), text())
  assert.equal(card().querySelector(ASK_BOX).value, '', 'the sent text stays after it was delivered')
  await type(card().querySelector(ASK_BOX), 'and now?')
  assert.equal(buttonIn(card(), 'Send').disabled, false, 'Ask stays off after the first one settled')
  assert.equal(sends.length + actionsOn('local').length, 1)
})

test('a slow Ask on the machines page whose answer does not come: after a switch to one machine it stays pending, then is not known, with no blind resend', async () => {
  const asked = deferred()
  let asks = 0
  const machines = twoMachines({ ask: () => { asks++; return asked.promise } })
  await mount({
    machines,
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': () => shelf(up('2.a'), [session('pay'), session('docs')]),
      'POST /sessions/pay/ask': () => { asks++; return { delivery: 'delivered' } }
    }
  })
  await type(payCard(section('local')).querySelector(ASK_BOX), 'status?')
  await click(buttonIn(payCard(section('local')), 'Send'))
  assert.equal(asks, 1)
  delete machines['vm-1']
  await tick(30000)
  assert.equal(document.querySelector('[data-machine]') === null, true, 'the one-machine page')
  const kept = payCard().querySelector(ASK_BOX).value
  if (kept !== 'status?') await type(payCard().querySelector(ASK_BOX), 'status?')
  assert.equal(buttonIn(payCard(), 'Send').disabled, true, 'Ask is offered again while the first is on its way')
  await click(buttonIn(payCard(), 'Send'))
  assert.equal(asks, 1, 'the message was sent twice')
  assert.equal(kept, 'status?', 'the text on its way was lost')
  await act(async () => asked.reject(new Error('Request timed out')))
  await flush()
  assert.ok(text().includes('not known whether the message was sent'), text())
  assert.equal(payCard().querySelector(ASK_BOX).value, '', 'the text that may have been sent is offered again')
  assert.equal(asks, 1)
})

test('a slow Ask with no focused agent: the window\'s own machine is known, and after one to two its section offers no second Ask', async () => {
  const asked = deferred()
  const sends = []
  const machines = { local: { label: 'MacBook', backend: { shelf: () => shelf(up('2.a'), [session('pay')]) } } }
  await mount({
    machines,
    focused: null,
    active: 'local',
    restRoutes: {
      'GET /shelf': () => shelf(up('2.a'), [session('pay')]),
      'POST /sessions/pay/ask': body => { sends.push(body); return asked.promise }
    }
  })
  assert.equal(document.querySelector('[data-machine]') === null, true, 'the one-machine page')
  await type(payCard().querySelector(ASK_BOX), 'status?')
  await click(buttonIn(payCard(), 'Send'))
  assert.equal(sends.length, 1)
  machines['vm-1'] = twoMachines()['vm-1']
  await tick(30000)
  const card = () => payCard(section('local'))
  assert.ok(card(), 'the machines page shows pay on the window\'s machine')
  // the page cannot tell which profile REST read without a focused agent, so the draft is not
  // carried to the section (a limit); the user types the message again and presses Ask
  if (card().querySelector(ASK_BOX).value !== 'status?') await type(card().querySelector(ASK_BOX), 'status?')
  assert.equal(buttonIn(card(), 'Send').disabled, true, 'Ask is offered again while the first is on its way')
  await click(buttonIn(card(), 'Send'))
  assert.equal(sends.length + actionsOn('local').length, 1, 'the message was sent twice')
  await act(async () => asked.resolve({ delivery: 'delivered' }))
  await flush()
  assert.ok(text().includes('Message delivered to the conductor of pay.'), text())
  assert.equal(buttonIn(card(), 'Send').disabled, false, 'Ask stays off after the first one settled')
  await click(buttonIn(card(), 'Send'))
  assert.equal(actionsOn('local').filter(c => c.method === `${RPC}ask`).length, 1, 'the next Ask goes to the section\'s machine')
  assert.equal(sends.length, 1)
})

// ------------------------------------------- a late reply, or a late route, keeps what is typed since
const ANSWERED = 'Answer sent to helper-a'
const answerAcross = async (answer, prompt = promptOf(['Deploy? [y/n]'])) => {
  const machines = { local: { label: 'MacBook', backend: { shelf: () => waitingPay('2.a'), prompt } } }
  await mount({
    machines,
    focused: LOCAL,
    restRoutes: { 'GET /shelf': () => waitingPay('2.a'), 'GET /terminals/w1/prompt': prompt, 'POST /terminals/w1/answer': answer }
  })
  await type(payCard().querySelector(ANSWER_BOX), 'y')
  await click(buttonIn(payCard(), 'Send answer'))
  machines['vm-1'] = twoMachines()['vm-1']
  await tick(30000)
  assert.ok(payCard(section('local')), 'the machines page shows pay')
  return () => payCard(section('local'))
}

for (const [outcome, reply, line] of [
  ['delivered', () => ({ delivered: true }), ANSWERED],
  ['prompt_changed', () => ({ error: { code: 'prompt_changed', message: 'changed' } }), 'helper-a asks something new. Nothing was sent.'],
  ['already_answered', () => ({ error: { code: 'already_answered', message: 'answered' } }), 'helper-a was answered moments ago. Nothing was sent.']
]) {
  test(`a slow Answer across the switch (${outcome}): text typed in the new box since stays when its reply comes`, async () => {
    const replied = deferred()
    const card = await answerAcross(() => replied.promise)
    assert.equal(card().querySelector(ANSWER_BOX).value, 'y', 'the text on its way')
    await type(card().querySelector(ANSWER_BOX), 'n, wait')
    await act(async () => replied.resolve(reply()))
    await flush()
    assert.ok(text().includes(line), text())
    assert.equal(card().querySelector(ANSWER_BOX).value, 'n, wait', 'the old box\'s reply erased text typed in the new one')
  })
}

test('a slow Answer across the switch: the text that was sent, still in the new box, is cleared when it is delivered', async () => {
  const replied = deferred()
  const card = await answerAcross(() => replied.promise)
  await act(async () => replied.resolve({ delivered: true }))
  await flush()
  assert.ok(text().includes(ANSWERED), text())
  assert.equal(card().querySelector(ANSWER_BOX).value, '', 'the sent text is offered again')
})

test('a slow Answer across the switch: the same text typed for a new question stays when the old reply comes', async () => {
  const replied = deferred()
  let token = `1:${'a'.repeat(32)}`
  const prompt = () => ({ ...promptOf(['Deploy? [y/n]'])(), prompt_token: token })
  const card = await answerAcross(() => replied.promise, prompt)
  // CAO asks something new: the new box reads it and clears the old question's draft
  token = `2:${'b'.repeat(32)}`
  await polls()
  await tick(10000)
  assert.equal(card().querySelector(ANSWER_BOX).value, '', 'the old question\'s draft is offered for the new one')
  assert.ok(text().includes(QUESTION_CHANGED), text())
  await type(card().querySelector(ANSWER_BOX), 'y')
  await act(async () => replied.resolve({ error: { code: 'prompt_changed', message: 'changed' } }))
  await flush()
  assert.equal(card().querySelector(ANSWER_BOX).value, 'y', 'the old question\'s reply erased the answer to the new one')
})

const ROUTES_WAIT_MS = 3000
const routesLate = () => act(() => new Promise(resolve => setTimeout(resolve, ROUTES_WAIT_MS + 100)))
const historyPay = () => ({ ...waitingPay('2.a'), history_total: 1, sessions: waitingPay('2.a').sessions.map(s => ({ ...s, history_count: 1 })) })

test('the route of the one-machine page is read after its cards show: the drafts, their prompt and the open drawers stay', async () => {
  const routes = deferred()
  let token = `1:${'a'.repeat(32)}`
  const prompt = () => ({ ...promptOf(['Deploy? [y/n]'])(), prompt_token: token })
  await mount({
    machines: { local: { label: 'MacBook', backend: { shelf: historyPay, prompt } } },
    focused: LOCAL,
    routesWait: routes.promise,
    restRoutes: {
      'GET /shelf': historyPay,
      'GET /terminals/w1/prompt': prompt,
      'GET /sessions/pay/history': () => HIST('0a0a0a0a'),
      'GET /history': () => ({ closed: [], complete: true })
    }
  })
  await routesLate()
  await flush()
  assert.equal(document.querySelector('[data-machine]') === null, true, 'the one-machine page')
  assert.ok(payCard(), 'the cards show before the route is known')
  await type(payCard().querySelector(ASK_BOX), 'status?')
  await type(payCard().querySelector(ANSWER_BOX), 'n, not yet')
  await click(button('History (1)'))
  await click(button('All history (1 closed helpers)'))
  await act(async () => routes.resolve())
  await flush()
  assert.equal(payCard().querySelector(ASK_BOX).value, 'status?', 'the Ask draft was lost when the route came')
  assert.equal(payCard().querySelector(ANSWER_BOX).value, 'n, not yet', 'the Answer draft was lost when the route came')
  assert.ok(regionIn(document, 'History of pay'), 'the History drawer closed when the route came')
  assert.ok(regionIn(document, 'All history'), 'All history closed when the route came')
  // the prompt the draft was written for came too: a new question clears it
  token = `2:${'b'.repeat(32)}`
  await tick(10000)
  assert.equal(payCard().querySelector(ANSWER_BOX).value, '', 'the old question\'s draft is offered for the new one')
  assert.ok(text().includes(QUESTION_CHANGED), text())
})

test('the route that comes late is of another target: nothing typed for the first one is carried to it', async () => {
  const routes = deferred()
  const dev = { ...route('local'), profile: 'dev', targetProfile: 'dev' }
  await mount({
    machines: { local: { label: 'MacBook', routes: [route('local'), dev], backend: { shelf: historyPay, prompt: promptOf(['Deploy? [y/n]']) } } },
    focused: LOCAL,
    routesWait: routes.promise,
    restRoutes: {
      'GET /shelf': historyPay,
      'GET /terminals/w1/prompt': promptOf(['Deploy? [y/n]']),
      'GET /sessions/pay/history': () => HIST('0a0a0a0a'),
      'GET /history': () => ({ closed: [], complete: true })
    }
  })
  await routesLate()
  await flush()
  assert.ok(payCard(), 'the cards show before the route is known')
  await type(payCard().querySelector(ASK_BOX), 'status?')
  await type(payCard().querySelector(ANSWER_BOX), 'n, not yet')
  await click(button('History (1)'))
  await click(button('All history (1 closed helpers)'))
  // the focus moves to another profile of the machine: its read shows a session of the same name
  setFocus({ connectionId: 'local', profile: 'dev' })
  await polls()
  await act(async () => routes.resolve())
  await flush()
  assert.ok(payCard(), 'the other profile\'s pay shows')
  assert.equal(payCard().querySelector(ASK_BOX).value, '', 'the Ask draft went to another profile\'s session')
  assert.equal(payCard().querySelector(ANSWER_BOX).value, '', 'the Answer draft went to another profile\'s session')
  assert.equal(regionIn(document, 'History of pay'), null, 'the History drawer opened on another profile\'s session')
  assert.equal(regionIn(document, 'All history'), null, 'All history opened on another profile')
})

const stopOff = () => document.querySelector('[data-testid="stop-off"]')
const lateRouteStop = async (routes, extra = {}) => {
  await mount({
    machines: { local: { label: 'MacBook', backend: { shelf: () => shelf(up('2.a'), [session('pay')]) }, ...extra } },
    focused: LOCAL,
    routesWait: routes.promise,
    restRoutes: {
      'GET /shelf': () => shelf(up('2.a'), [session('pay')]),
      'POST /stop/plan': () => planOf('pay'),
      'POST /stop/execute': () => ({ results: [{ name: 'pay', outcome: 'stopped' }] })
    }
  })
  await routesLate()
  await flush()
  assert.ok(payCard() != null, 'the cards show before the route is known')
  await click(buttonIn(payCard(), 'Stop...'))
  assert.ok(dialog() !== null, 'the Stop dialog opened')
  assert.equal(stopOff() === null, true, `the Stop dialog is off before the route is known: ${stopOff()?.textContent}`)
}

test('the route of the one-machine page is read after a Stop dialog opened: it stays open and on, and stops over REST', async () => {
  const routes = deferred()
  await lateRouteStop(routes)
  await act(async () => routes.resolve())
  await flush()
  assert.ok(dialog() !== null, 'the Stop dialog closed when the route came')
  assert.equal(stopOff() === null, true, `the Stop dialog went off when the route came: ${stopOff()?.textContent}`)
  await click(stopButton())
  assert.equal(rest.filter(r => r.path === '/stop/execute').length, 1, `the Stop was not sent: ${text()}`)
})

test('a Stop dialog opened before the route is known goes off when the focus moves to another profile, and stays off when the route comes', async () => {
  const routes = deferred()
  await lateRouteStop(routes, { routes: [route('local'), { ...route('local'), profile: 'dev', targetProfile: 'dev' }] })
  setFocus({ connectionId: 'local', profile: 'dev' })
  await polls()
  assert.ok(stopOff()?.textContent.includes(MOVED), `the Stop dialog is on for another profile's read: ${stopOff()?.textContent}`)
  await act(async () => routes.resolve())
  await flush()
  assert.ok(stopOff()?.textContent.includes(MOVED), `the Stop dialog came on with the other profile's route: ${stopOff()?.textContent}`)
  assert.equal(stopButton().disabled, true)
  await click(stopButton())
  assert.equal(rest.filter(r => r.path === '/stop/execute').length, 0, 'the Stop was sent after the focus moved')
})

// ---------------------------------------- round 31: one key for drafts, drawers and Stop on both page kinds
/** The one-machine page whose first read of the routes is slow (it answers when `first` does);
 *  every later read of the routes answers at once. Its cards show before the route is known. */
const slowFirstRoutes = async ({ backend = {}, restRoutes = {} } = {}) => {
  const first = deferred()
  let reads = 0
  const machines = { local: { label: 'MacBook', backend: { shelf: historyPay, prompt: promptOf(['Deploy? [y/n]']), ...backend } } }
  await mount({
    machines,
    focused: LOCAL,
    routesWait: () => (reads++ === 0 ? first.promise : null),
    restRoutes: {
      'GET /shelf': historyPay,
      'GET /terminals/w1/prompt': promptOf(['Deploy? [y/n]']),
      'GET /sessions/pay/history': () => HIST('0a0a0a0a'),
      'GET /history': () => ({ closed: [], complete: true }),
      ...restRoutes
    }
  })
  await routesLate()
  await flush()
  assert.equal(document.querySelector('[data-machine]') === null, true, 'the one-machine page')
  assert.ok(payCard(), 'the cards show before the route is known')
  return { machines, first }
}

test('5082074160: the route comes with a second machine in one read of the machines: the drafts and the open drawers are in the new section', async () => {
  const { machines } = await slowFirstRoutes()
  await type(payCard().querySelector(ASK_BOX), 'status?')
  await type(payCard().querySelector(ANSWER_BOX), 'n, not yet')
  await click(button('History (1)'))
  await click(button('All history (1 closed helpers)'))
  // the next read of the machines names the route and a second ready machine at once
  machines['vm-1'] = twoMachines()['vm-1']
  await tick(30000)
  const card = () => payCard(section('local'))
  assert.ok(card(), 'the machines page shows pay')
  assert.equal(card().querySelector(ASK_BOX).value, 'status?', 'the Ask draft was lost at the switch')
  assert.equal(card().querySelector(ANSWER_BOX).value, 'n, not yet', 'the Answer draft was lost at the switch')
  assert.ok(regionIn(section('local'), 'History of pay'), 'the History drawer closed at the switch')
  assert.ok(regionIn(section('local'), 'All history'), 'All history closed at the switch')
  assert.equal(payCard(section('vm-1')).querySelector(ASK_BOX).value, '', 'another machine\'s card got the draft')
})

test('5082074160: a Stop planned before the route comes with a second machine in one read: its dialog is on and stops over REST', async () => {
  const planned = deferred()
  const { machines } = await slowFirstRoutes({
    restRoutes: {
      'POST /stop/plan': () => planned.promise,
      'POST /stop/execute': () => ({ results: [{ name: 'pay', outcome: 'stopped' }] })
    }
  })
  await click(buttonIn(payCard(), 'Stop...'))
  machines['vm-1'] = twoMachines()['vm-1']
  await tick(30000)
  assert.ok(section('local') && section('vm-1'), 'the machines page')
  await act(async () => planned.resolve(planOf('pay')))
  await flush()
  assert.ok(dialog() !== null, 'the Stop dialog did not open')
  assert.equal(stopOff() === null, true, `the Stop dialog is off for the same route: ${stopOff()?.textContent}`)
  await click(stopButton())
  assert.equal(rest.filter(r => r.path === '/stop/execute').length, 1, `the Stop was not sent: ${text()}`)
  assert.deepEqual(actionsOn('local').filter(c => c.method.startsWith(`${RPC}stop`)), [], 'the Stop went to another door')
})

for (const [outcome, reply, line] of [
  ['delivered', () => ({ delivery: 'delivered' }), 'Message delivered to the conductor of pay.'],
  ['result_unknown', () => ({ error: { code: 'result_unknown', message: ASK_UNKNOWN_BACKEND, retryable: false } }), ASK_UNKNOWN_BACKEND]
]) {
  test(`5082074200: an Ask sent before the route comes, its reply after (${outcome}): the sent text is cleared and no second Ask is offered`, async () => {
    const asked = deferred()
    const sends = []
    const { first } = await slowFirstRoutes({ restRoutes: { 'POST /sessions/pay/ask': body => { sends.push(body); return asked.promise } } })
    await type(payCard().querySelector(ASK_BOX), 'status?')
    await click(buttonIn(payCard(), 'Send'))
    assert.equal(sends.length, 1)
    await act(async () => first.resolve())
    await flush()
    assert.equal(payCard().querySelector(ASK_BOX).value, 'status?', 'the text on its way was lost when the route came')
    await act(async () => asked.resolve(reply()))
    await flush()
    assert.ok(text().includes(line), text())
    assert.equal(payCard().querySelector(ASK_BOX).value, '', 'the sent text stays in the box')
    // the Kiro Crew form's button reads "Sent" for a moment after a delivered Ask
    const send = () => buttonIn(payCard(), 'Send') || buttonIn(payCard(), 'Sent')
    assert.equal(send().disabled, true, 'the same Ask is offered again')
    await click(send())
    assert.equal(sends.length, 1, 'the message was sent twice')
  })
}

for (const [outcome, reply, line] of [
  ['delivered', () => ({ delivered: true }), ANSWERED],
  ['result_unknown', () => ({ error: { code: 'result_unknown', message: 'CAO did not answer, so it is not known whether the answer was typed.', retryable: false } }), 'not known whether the answer was typed']
]) {
  test(`5082074200: an Answer sent before the route comes, its reply after (${outcome}): the sent text is cleared`, async () => {
    const replied = deferred()
    const { first } = await slowFirstRoutes({ restRoutes: { 'POST /terminals/w1/answer': () => replied.promise } })
    await type(payCard().querySelector(ANSWER_BOX), 'y')
    await click(buttonIn(payCard(), 'Send answer'))
    await act(async () => first.resolve())
    await flush()
    assert.equal(payCard().querySelector(ANSWER_BOX).value, 'y', 'the text on its way was lost when the route came')
    await act(async () => replied.resolve(reply()))
    await flush()
    assert.ok(text().includes(line), text())
    assert.equal(payCard().querySelector(ANSWER_BOX).value, '', 'the sent text stays in the box')
  })
}

test('5082074245: a Stop planned before the route comes, its plan after: the dialog is on and stops over REST', async () => {
  const planned = deferred()
  const { first } = await slowFirstRoutes({
    restRoutes: {
      'POST /stop/plan': () => planned.promise,
      'POST /stop/execute': () => ({ results: [{ name: 'pay', outcome: 'stopped' }] })
    }
  })
  await click(buttonIn(payCard(), 'Stop...'))
  await act(async () => first.resolve())
  await flush()
  await act(async () => planned.resolve(planOf('pay')))
  await flush()
  assert.ok(dialog() !== null, 'the Stop dialog did not open')
  assert.equal(stopOff() === null, true, `the Stop dialog is off for the same route: ${stopOff()?.textContent}`)
  await click(stopButton())
  assert.equal(rest.filter(r => r.path === '/stop/execute').length, 1, `the Stop was not sent: ${text()}`)
})

// ------------------------------------------- Copilot on f4a3beec (the rebase merge with #2040)
test('Copilot f4a3beec App.tsx:434: one machine, Clean up stale keeps the route it opened on: after the focus and a read move to another profile, nothing is planned or stopped there', async () => {
  const plans = []
  const stops = []
  const staleShelf = () => {
    const s = shelf(up(focus.profile === 'ops' ? '2.o' : '2.a'), [session('old', { tier: 'stale' })])
    s.counts.by_tier = { needs_you: 0, live: 0, parked: 0, stale: 1 }
    return s
  }
  await mount({
    machines: { local: { label: 'MacBook', backend: {}, routes: ROUTES2 } },
    focused: LOCAL,
    restRoutes: {
      'GET /shelf': staleShelf,
      'GET /config': () => config0,
      // the same session name on both profiles
      'POST /stop/plan': () => { plans.push(focus.profile); return { plan_id: `p-${focus.profile}`, sessions: [{ name: 'old', last_active: 't', working: false, terminals: [] }] } },
      'POST /stop/execute': () => { stops.push(focus.profile); return { results: [{ name: 'old', outcome: 'stopped' }] } }
    }
  })
  await click(button('Clean up stale (1)...'))
  assert.deepEqual(plans, ['default'])
  assert.ok(stopButton() && !stopButton().disabled, 'default\'s session is ticked and Stop is on')
  setFocus(OPS)
  await polls() // a read of ops: its cards, the same name
  assert.ok(text().includes('2.o'), 'ops was not read')
  assert.deepEqual(plans, ['default'], 'the open dialog read ops\'s plan')
  assert.equal(stopButton().disabled, true, 'Stop stayed on for another profile')
  const off = document.querySelector('[data-testid=stop-off]')
  assert.ok(off && off.textContent.includes(MOVED), off && off.textContent)
  await click(stopButton())
  assert.deepEqual(stops, [], 'default\'s selection stopped ops\'s session')
  assert.equal(sent('/stop/execute').length, 0)
  // closed and opened again on ops: ops's own plan, and its Stop goes to ops
  await click(button('Cancel'))
  await click(button('Clean up stale (1)...'))
  assert.deepEqual(plans, ['default', 'ops'])
  await click(stopButton())
  assert.deepEqual(stops, ['ops'])
})

test('Copilot f4a3beec api.ts:195: one machine, the focus moves to another profile while the Start\'s wait lookup is pending: its POST is not sent anywhere', async () => {
  const lookup = deferred()
  await mount({
    machines: { local: { label: 'MacBook', backend: {}, routes: ROUTES2 } },
    focused: LOCAL,
    restRoutes: twoProfiles({
      'GET /profiles': () => ({ profiles: [{ name: 'dev' }] }),
      'GET /profiles/dev/start-timeout': () => lookup.promise,
      'POST /sessions': body => ({ session: 'second', conductor_id: 'c2', body })
    })
  })
  await click(button('Start session'))
  await type(dialog().querySelector('input[placeholder="Working directory"]'), '/w')
  await click(button('Start'))
  assert.equal(sent('/profiles/dev/start-timeout').length, 1, 'the lookup was not sent')
  setFocus(OPS) // pluginCtx.rest() now goes to ops
  await act(async () => lookup.resolve(START_WAIT))
  await flush()
  assert.equal(sent('/sessions').filter(r => r.method === 'POST').length, 0, 'default\'s Start was sent to ops')
  assert.ok(dialog() && dialog().textContent.includes(MOVED), dialog() && dialog().textContent)
  assert.equal(document.querySelector('[data-start-held]') === null, true, 'a Start that was not sent holds the machine')
})


// pr-review F1 on 24d821ff: the gateway runs one connection's calls one after another, so an RPC
// Start that waited for CAO would hold that machine's reads and writes for minutes. The backend
// answers `running` at once; the page reads `start.result` by the key until it is final, while
// that machine's shelf is still read and the Start stays held.
const realWait = ms => act(() => new Promise(resolve => setTimeout(resolve, ms)))
const runningStart = params => ({ state: 'running', idempotency_key: params.body.idempotency_key })

test('F1: a Start the backend runs off the lane: the machine is read meanwhile, and the result read by key ends it', async () => {
  let done = false
  const machines = twoMachines({}, {
    start: runningStart,
    'start.result': () => (done
      ? { state: 'done', result: { session: 'cao-otter', conductor_id: 'c1' } }
      : { state: 'running', idempotency_key: 'x' })
  })
  await mount({ machines })
  await click(button('Start session'))
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/srv/b')
  await type(fieldOf('Session name'), 'otter')
  const reads = callsTo('vm-1', 0, 'shelf').length
  await click(button('Start'))
  await realWait(300) // the first read of the result
  const asked = rpc.filter(c => c.method === `${RPC}start.result`)
  assert.ok(asked.length >= 1, 'the result was not read')
  assert.equal(asked[0].machine, 'vm-1')
  const key = rpc.find(c => c.method === `${RPC}start`).params.body.idempotency_key
  assert.deepEqual(asked[0].params, { expect_profile: 'default', idempotency_key: key })
  // meanwhile that machine is read as before, and Start is still off there
  await polls()
  assert.ok(callsTo('vm-1', 0, 'shelf').length > reads, 'the machine was not read while its Start ran')
  assert.ok(!text().includes('Build VM: Session cao-otter started'))
  done = true
  await realWait(700)
  await flush()
  assert.ok(text().includes('Build VM: Session cao-otter started'), text())
  assert.equal(callsTo('vm-1', 0, 'start').length, 1, 'the Start was sent again')
})

test('F1: a refusal the result names is the Start\'s own: the dialog keeps the form and says why', async () => {
  const machines = twoMachines({}, {
    start: runningStart,
    'start.result': () => ({
      state: 'failed',
      failure: { status: 502, error: { code: 'cao_error', message: 'A session with that name already exists.', retryable: false, detail: { reason: 'name_taken' } } }
    })
  })
  await mount({ machines })
  await click(button('Start session'))
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/srv/b')
  await click(button('Start'))
  await realWait(300)
  await flush()
  assert.ok(dialog(), 'the dialog closed on a known failure')
  assert.ok(dialog().textContent.includes('A session with that name already exists.'), dialog().textContent)
  assert.equal(dirInput().disabled, false, 'the form can be changed: nothing was started')
})

test('F1: a backend that no longer holds the key (it restarted) is a Start whose result is not known', async () => {
  const machines = twoMachines({}, {
    start: runningStart,
    'start.result': () => ({
      state: 'failed',
      failure: { status: 502, error: { code: 'result_unknown', message: START_UNKNOWN_PAGE, retryable: false } }
    })
  })
  await mount({ machines })
  await click(button('Start session'))
  await choose(machineSelect(), 'vm-1')
  await type(dirInput(), '/srv/b')
  await click(button('Start'))
  await realWait(300)
  await flush()
  assert.equal(dialog(), null, 'the Start dialog stayed open after an unknown Start')
  assert.ok(document.querySelector('[data-start-held="vm-1"]'), 'Start is not held on that machine')
})
