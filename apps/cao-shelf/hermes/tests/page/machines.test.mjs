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

const dom = new JSDOM('<!doctype html><div id="root"></div>', { pretendToBeVisual: true })
globalThis.window = dom.window
globalThis.document = dom.window.document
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

const RPC = 'plugin.cao-shelf.'
const route = id => ({ connectionId: id, mode: id === 'local' ? 'local' : 'remote', profile: 'default', targetProfile: 'default' })

async function flush() {
  for (let i = 0; i < 4; i++) await act(() => new Promise(resolve => setTimeout(resolve, 0)))
}

/** Render the page with `machines`: { id: { label, kind, reachable, error, routes, offline,
 *  backend: { <bare method>: params => result } } }. A machine without `backend` has no cao-shelf
 *  plugin: its gateway answers -32601. `focused` is the focused chat's owner, `active` the window's
 *  own connection. `restRoutes` answer pluginCtx.rest, which goes to the focused agent's machine. */
async function mount({ machines, focused = null, active = null, restRoutes = {} }) {
  ticks = []
  rest = []
  rpc = []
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
  host.profileRoutes = async () => Object.entries(machines).flatMap(([id, m]) => m.routes || [route(id)])
  host.requestProfile = async (r, method, params = {}, timeoutMs, options) => {
    rpc.push({ machine: r.connectionId, method, params, options })
    const m = machines[r.connectionId]
    if (m.offline) throw new Error('connect ECONNREFUSED')
    const handler = m.backend && m.backend[method.slice(RPC.length)]
    if (!method.startsWith(RPC) || !handler) {
      throw Object.assign(new Error(`unknown method: ${method} — not available on this Hermes backend`), { code: -32601 })
    }
    return handler(params)
  }
  host.activeConnectionId = () => active
  host.state = { focusedSessionOwner: { get: () => focused } }

  let page = null
  plugin.register({
    rest: (path, opts = {}) => {
      rest.push({ path, method: opts.method || 'GET', body: opts.body })
      const handler = restRoutes[`${opts.method || 'GET'} ${path}`]
      return handler ? Promise.resolve(handler(opts.body)) : Promise.reject(new Error(`no route ${path}`))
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
const section = id => document.querySelector(`[data-machine="${id}"]`)
const status = id => document.querySelector(`[data-machine-status="${id}"]`)?.textContent
const buttonIn = (el, label) => el && [...el.querySelectorAll('button')].find(b => b.textContent === label)
const button = label => buttonIn(document.body, label)
const dialog = () => document.querySelector('[role=dialog]')
const machineSelect = () => [...document.querySelectorAll('[role=dialog] label')].find(l => l.textContent.startsWith('Machine'))?.querySelector('select')
const profileOptions = () => {
  const label = [...document.querySelectorAll('[role=dialog] label')].find(l => l.textContent.startsWith('Profile'))
  return [...label.querySelectorAll('option')].map(o => o.value)
}
const dirInput = () => dialog().querySelector('input[placeholder^="Working directory"]')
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
const up = version => ({ reachable: true, base_url: 'http://127.0.0.1:9889', version })
const DOWN = { reachable: false, base_url: 'http://127.0.0.1:9889', error: { message: 'connection refused' } }

function shelf(cao, sessions) {
  return {
    cao,
    sessions,
    stale_snapshot: false,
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
  assert.equal(section('local').querySelectorAll('input[placeholder="Ask the conductor"]').length, 2)
  assert.equal(section('vm-1').querySelectorAll('input[placeholder="Ask the conductor"]').length, 1)
  assert.ok(section('local').textContent.includes('docs'))
  assert.ok(!section('vm-1').textContent.includes('docs'))
  // each machine's shelf is read from its own route, as a background call
  const polls = rpc.filter(c => c.method === `${RPC}shelf`)
  assert.deepEqual([...new Set(polls.map(c => c.machine))].sort(), ['local', 'vm-1'])
  assert.ok(polls.every(c => c.options === undefined))
})

// -------------------------------------------------------------------------- actions on B only
test('ask on machine B goes to B only, nested, as a user action, and the notice names B', async () => {
  const machines = twoMachines(
    { ask: () => assert.fail('machine A got the ask') },
    { ask: () => ({ delivery: 'delivered' }) }
  )
  await mount({ machines, focused: { connectionId: 'local', profile: 'default' } })
  const ask = section('vm-1').querySelector('input[placeholder="Ask the conductor"]')
  await type(ask, 'status?')
  await click(buttonIn(section('vm-1'), 'Ask'))
  assert.deepEqual(actionsOn('vm-1'), [{
    machine: 'vm-1',
    method: `${RPC}ask`,
    params: { name: 'pay', body: { message: 'status?', conductor_id: 'c-pay' } },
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
  assert.deepEqual(answers[0].params, {
    terminal_id: 'w1',
    body: { answer: 'y', expect_status: 'waiting_user_answer', prompt_token: `1:${'a'.repeat(32)}` }
  })
  assert.ok(text().includes('Build VM: helper-a: answered'))
})

test('stop on machine B: the plan and the stop go to B only', async () => {
  const plan = { plan_id: 'p1', sessions: [{ name: 'pay', last_active: 't', working: false, terminals: [] }] }
  const machines = twoMachines(
    { 'stop.plan': () => assert.fail('A planned'), 'stop.execute': () => assert.fail('A stopped') },
    { 'stop.plan': () => plan, 'stop.execute': () => ({ results: [{ name: 'pay', outcome: 'stopped' }] }) }
  )
  await mount({ machines })
  await click(buttonIn(section('vm-1'), 'Stop…'))
  await click(button('Stop session'))
  assert.deepEqual(actionsOn('vm-1').map(c => c.method), [`${RPC}stop.plan`, `${RPC}stop.execute`])
  assert.deepEqual(actionsOn('vm-1')[0].params, { body: { scope: 'named', sessions: ['pay'] } })
  assert.equal(actionsOn('vm-1')[1].params.body.plan_id, 'p1')
  assert.deepEqual(actionsOn('local'), [])
  assert.ok(text().includes('Build VM: pay: stopped'))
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
  assert.deepEqual(Object.keys(starts[0].params), ['body'], 'no top-level profile or session_id')
  assert.equal(starts[0].params.body.agent_profile, 'dev-a')
  assert.equal(starts[0].params.body.working_directory, '/Users/me/a')
  assert.deepEqual(rpc.filter(c => c.method === `${RPC}profiles`).map(c => c.machine), ['vm-1', 'local'])
  assert.deepEqual(rest.filter(c => c.method !== 'GET'), [])
  assert.ok(text().includes('MacBook: Started cao-otter'))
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

  // the focused machine's CAO is down: Start offers the others, and defaults to the first of them
  await act(async () => root.unmount())
  await mount({ machines: twoMachines({}, { shelf: () => shelf(DOWN, []) }), focused: { connectionId: 'vm-1', profile: 'default' } })
  await click(button('Start session'))
  assert.deepEqual([...machineSelect().options].map(o => o.value), ['local'])
  assert.equal(machineSelect().value, 'local')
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
  await type(section('local').querySelector('input[placeholder="Ask the conductor"]'), 'hi')
  await click(buttonIn(section('local'), 'Ask'))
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
