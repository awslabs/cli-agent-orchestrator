import { afterEach, describe, it, expect, vi } from 'vitest'
import {
  CONNECT_ON_DEMAND, FOCUS_UNKNOWN, type HermesHost, type HermesRoute, ROUTES_WAIT_MS, getHost, pickRoute, readFocus,
  newRouteCache, placeKey, preferredMachines, readKey, readMachines, restDisconnected, restGoesTo, restStillAt, restTarget, restTargets,
  retainRoute, runsAsOtherProfile, routeCurrent, routeKey, routeRequest, toMachines,
} from '../src/machines'
import { MACHINE_TEXT } from '../src/shared/machines'

const r = (connectionId: string, profile = 'default', targetProfile = profile): HermesRoute =>
  ({ connectionId, mode: connectionId === 'local' ? 'local' : 'remote', profile, targetProfile })
const src = (connectionId: string, extra: Record<string, unknown> = {}) =>
  ({ connectionId, label: connectionId.toUpperCase(), reachable: true, ...extra })

function fakeHost(over: Partial<HermesHost> = {}): HermesHost {
  return {
    agents: vi.fn(async () => ({ sources: [src('local'), src('vm-1')] })),
    profileRoutes: vi.fn(async (id?: string) => [r('local'), r('vm-1')].filter(x => x.connectionId === id)),
    requestProfile: vi.fn(async () => ({ ok: true })),
    ...over,
  }
}

describe('getHost', () => {
  it('reads host from the SDK module', () => {
    expect(getHost()).toEqual({ stub: true })
  })
})

describe('readFocus and preferredMachines', () => {
  it('reads the focused owner, and never fails', () => {
    const owner = { connectionId: 'vm-1', profile: 'ops' }
    expect(readFocus({ state: { focusedSessionOwner: { get: () => owner } } })).toBe(owner)
    expect(readFocus({ state: { focusedSessionOwner: { get: () => { throw new Error('x') } } } })).toBe(FOCUS_UNKNOWN)
    expect(readFocus(undefined)).toBeNull()
  })

  it('is the machine pluginCtx.rest() goes to: the focused chat\'s, else the window\'s own (null is local)', () => {
    const owner = { connectionId: 'vm-1', profile: 'default' }
    expect(preferredMachines({ state: { focusedSessionOwner: { get: () => owner } }, activeConnectionId: () => 'vm-2' }))
      .toEqual(['vm-1'])
    expect(preferredMachines({ state: { focusedSessionOwner: { get: () => null } }, activeConnectionId: () => 'vm-2' }))
      .toEqual(['vm-2'])
    expect(preferredMachines({ activeConnectionId: () => null })).toEqual(['local'])
  })

  // Copilot 5073056528: a machine whose identity was never established is not preselected
  it('is none when that target is unknown: an unreadable focus, or no window connection', () => {
    const throws = () => { throw new Error('x') }
    expect(preferredMachines({ state: { focusedSessionOwner: { get: throws } }, activeConnectionId: () => 'vm-2' }))
      .toEqual([])
    expect(preferredMachines({ state: { focusedSessionOwner: { get: () => undefined as unknown as null } }, activeConnectionId: () => 'vm-2' }))
      .toEqual([])
    expect(preferredMachines({ activeConnectionId: throws })).toEqual([])
    expect(preferredMachines(undefined)).toEqual([])
  })
})

describe('pickRoute', () => {
  const routes = [r('vm-1', 'ops'), r('vm-1', 'default'), r('local', 'zeta'), r('local', 'alpha')]

  it('takes the focused agent\'s profile on its own machine', () => {
    expect(pickRoute(routes, 'vm-1', { connectionId: 'vm-1', profile: 'ops' })).toEqual(r('vm-1', 'ops'))
  })

  it('else default, else the first by name; the focus on another machine does not count', () => {
    expect(pickRoute(routes, 'vm-1', { connectionId: 'local', profile: 'ops' })).toEqual(r('vm-1', 'default'))
    expect(pickRoute(routes, 'local', null)).toEqual(r('local', 'alpha'))
    expect(pickRoute([r('vm-2', 'mine', 'default')], 'vm-2', null)).toEqual(r('vm-2', 'mine', 'default'))
    expect(pickRoute(routes, 'vm-9', null)).toBeNull()
  })

  it('gives no route when the routes of the focused agent\'s machine do not list its profile (5064422095)', () => {
    // a stale or failed read of that machine's routes: not `default` in its place
    expect(pickRoute(routes, 'vm-1', { connectionId: 'vm-1', profile: 'gone' })).toBeNull()
    expect(pickRoute([], 'vm-1', { connectionId: 'vm-1', profile: 'ops' })).toBeNull()
    // a focus that names no profile says nothing about the profile: as before
    expect(pickRoute(routes, 'vm-1', { connectionId: 'vm-1', profile: '' })).toEqual(r('vm-1', 'default'))
  })
})

describe('toMachines', () => {
  it('maps the roster: ready, not connected (SSH on demand, a sign-in to wait for), not reachable', () => {
    const machines = toMachines(
      [src('local'), src('ssh-1', { error: CONNECT_ON_DEMAND }), src('vm-off', { reachable: false, error: 'timed out' }),
        src('vm-bare', { reachable: false }), src('vm-noroute'), { connectionId: 'x', label: '', reachable: true },
        src('cloud-1', { kind: 'cloud', needsSignIn: true })],
      [r('local'), r('ssh-1'), r('vm-off'), r('vm-bare'), r('x'), r('cloud-1')],
      null,
    )
    expect(machines.map(m => [m.id, m.reach, m.error])).toEqual([
      ['local', 'ready', undefined],
      ['ssh-1', 'not_connected', undefined],
      ['vm-off', 'unreachable', 'timed out'],
      ['vm-bare', 'unreachable', undefined],
      ['vm-noroute', 'unreachable', undefined],
      ['x', 'ready', undefined],
      ['cloud-1', 'not_connected', undefined],
    ])
    expect(machines[0].route).toEqual(r('local'))
    expect(machines[5].label).toBe('x')
    expect('error' in machines[3]).toBe(false)
  })
})

describe('routeCurrent (Copilot 5070708131)', () => {
  const routes = [r('local'), r('local', 'ops')]
  const focusOn = (profile: string | null) => ({ state: { focusedSessionOwner: { get: () => (profile ? { connectionId: 'local', profile } : null) } } })

  it('is false once the focus moved to another profile on that machine, until the machines are read again', () => {
    const [read] = toMachines([src('local')], routes, { connectionId: 'local', profile: 'default' })
    expect(routeCurrent(focusOn('default'), read)).toBe(true)
    expect(routeCurrent(focusOn('ops'), read)).toBe(false)
    // no focused agent: the default route again
    expect(routeCurrent(focusOn(null), read)).toBe(true)
    const [again] = toMachines([src('local')], routes, { connectionId: 'local', profile: 'ops' })
    expect(routeCurrent(focusOn('ops'), again)).toBe(true)
    expect(routeCurrent(focusOn(null), again)).toBe(false)
  })

  it('a focus on another machine changes nothing; a machine without a route has no adapter to check', () => {
    const [read] = toMachines([src('local')], routes, null)
    expect(routeCurrent({ state: { focusedSessionOwner: { get: () => ({ connectionId: 'vm-1', profile: 'ops' }) } } }, read)).toBe(true)
    expect(routeCurrent(focusOn('ops'), { id: 'local', label: 'L', reach: 'unreachable', route: null })).toBe(true)
    // a route but no routes kept for it: no route is picked now
    expect(routeCurrent(focusOn('ops'), { id: 'local', label: 'L', reach: 'ready', route: r('local') })).toBe(false)
  })
})

describe('runsAsOtherProfile', () => {
  const primary = (route: HermesRoute): HermesRoute => ({ ...route, primary: true })

  it('is true for a named profile on a URL or cloud connection that is not the primary', () => {
    for (const kind of ['remote', 'cloud']) {
      expect(runsAsOtherProfile(src('url-1', { kind }), r('url-1', 'ops'))).toBe(true)
      expect(runsAsOtherProfile(src('url-1', { kind }), r('url-1', 'ops', 'default'))).toBe(false) // lands on default
      expect(runsAsOtherProfile(src('url-1', { kind }), r('url-1'))).toBe(false)
      expect(runsAsOtherProfile(src('url-1', { kind }), primary(r('url-1', 'ops')))).toBe(false)
    }
  })

  it('is false on a local or SSH connection, a source without a kind, or without a route', () => {
    for (const kind of ['local', 'ssh', undefined]) {
      expect(runsAsOtherProfile(src('m', kind ? { kind } : {}), r('m', 'ops'))).toBe(false)
    }
    expect(runsAsOtherProfile(src('url-1', { kind: 'remote' }), null)).toBe(false)
  })

  it('toMachines: the focused agent\'s own such route is read over REST only; another is other_profile (no call)', () => {
    const sources = [src('url-1', { kind: 'remote' })]
    const routes = [r('url-1'), r('url-1', 'ops')]
    const focusedOps = { connectionId: 'url-1', profile: 'ops' }
    // F1: pluginCtx.rest() goes to the focused agent's connection and profile (?profile=ops)
    expect(toMachines(sources, routes, focusedOps).map(m => [m.reach, m.route?.profile, m.door])).toEqual([['ready', 'ops', 'rest']])
    expect(toMachines(sources, routes, null).map(m => [m.reach, m.route?.profile, m.door])).toEqual([['ready', 'default', undefined]])
    // a connection with only a named profile, not focused: no door reaches that profile
    expect(toMachines(sources, [r('url-1', 'qa')], null).map(m => [m.reach, m.door])).toEqual([['other_profile', undefined]])
    // focused on a profile its routes do not list (5064422095): no route, and the line says why
    expect(toMachines(sources, [r('url-1', 'qa')], focusedOps).map(m => [m.reach, m.route, m.error]))
      .toEqual([['unreachable', null, MACHINE_TEXT.focusedProfileMissing]])
    // no routes read for it yet: no reason, so a read still pending shows it as being read
    expect(toMachines(sources, [], focusedOps)[0].error).toBeUndefined()
    // a connection that is not reachable says so first
    expect(toMachines([src('url-1', { kind: 'remote', reachable: false })], routes, focusedOps)[0].reach).toBe('unreachable')
  })
})

describe('readMachines', () => {
  it('lists two or more machines with their routes', async () => {
    const machines = await readMachines(fakeHost())
    expect(machines?.map(m => [m.id, m.reach, m.route?.connectionId])).toEqual([
      ['local', 'ready', 'local'], ['vm-1', 'ready', 'vm-1'],
    ])
  })

  it('is the current roster, one machine or none too; null only when the host cannot route a call', async () => {
    // 5060796648: one machine's route is read too, on its own connection, so the one-machine page
    // knows where pluginCtx.rest() goes before it shows its panels
    const one = fakeHost({ agents: vi.fn(async () => ({ sources: [src('local')] })) })
    const [only] = (await readMachines(one)) ?? []
    expect(only?.id).toBe('local')
    expect(only?.route?.connectionId).toBe('local')
    expect(vi.mocked(one.profileRoutes!).mock.calls).toEqual([['local']])
    expect(await readMachines(fakeHost({ agents: vi.fn(async () => ({ sources: [] })) }))).toEqual([])
    expect(await readMachines(fakeHost({ agents: vi.fn(async () => ({})) }))).toEqual([])
    expect(await readMachines(fakeHost({ requestProfile: undefined }))).toBeNull()
    expect(await readMachines(fakeHost({ profileRoutes: undefined }))).toBeNull()
    expect(await readMachines(undefined)).toBeNull()
  })

  it('one machine left is read again on its own connection', async () => {
    const cache = newRouteCache()
    const host = fakeHost()
    await readMachines(host, cache)
    host.agents = vi.fn(async () => ({ sources: [src('local')] }))
    const calls = vi.mocked(host.profileRoutes!).mock.calls.length
    expect((await readMachines(host, cache))?.map(m => [m.id, m.reach])).toEqual([['local', 'ready']])
    expect(vi.mocked(host.profileRoutes!).mock.calls.slice(calls)).toEqual([['local']])
  })

  it('shows every machine as not reachable when the routes cannot be read', async () => {
    for (const profileRoutes of [vi.fn(async () => { throw new Error('x') }), vi.fn(async () => null as never)]) {
      const machines = await readMachines(fakeHost({ profileRoutes }))
      expect(machines?.map(m => m.reach)).toEqual(['unreachable', 'unreachable'])
    }
  })

  it('reads the routes of each machine on its own connection, never through the ambient refresh', async () => {
    const host = fakeHost({
      agents: vi.fn(async () => ({ sources: [src('local'), src('vm-1'), src('ssh-1', { error: CONNECT_ON_DEMAND })] })),
    })
    await readMachines(host)
    expect((host.profileRoutes as ReturnType<typeof vi.fn>).mock.calls).toEqual([['local'], ['vm-1']])
  })

  it('a machine whose routes fail is the only one not reachable; it keeps the routes it had', async () => {
    const known = newRouteCache()
    known.routes.set('vm-1', [r('vm-1', 'ops')])
    const profileRoutes = vi.fn(async (id?: string) => {
      if (id === 'vm-1') throw new Error('x')
      return [r('local'), r('vm-1', 'other')] // a route of another machine in the answer is not taken
    })
    const machines = await readMachines(fakeHost({ profileRoutes }), known)
    expect(machines?.map(m => [m.id, m.reach, m.route?.profile])).toEqual([['local', 'ready', 'default'], ['vm-1', 'ready', 'ops']])
    const fresh = await readMachines(fakeHost({ profileRoutes }))
    expect(fresh?.map(m => m.reach)).toEqual(['ready', 'unreachable'])
  })
})

describe('readMachines with a slow machine', () => {
  afterEach(() => { vi.useRealTimers() })

  it('does not wait for it past ROUTES_WAIT_MS; its routes come with onLate', async () => {
    vi.useFakeTimers()
    let answer: (routes: HermesRoute[]) => void = () => {}
    const profileRoutes = vi.fn((id?: string) =>
      id === 'vm-1' ? new Promise<HermesRoute[]>(resolve => { answer = resolve }) : Promise.resolve([r('local')]))
    const onLate = vi.fn()
    const read = readMachines(fakeHost({ profileRoutes }), newRouteCache(), onLate)
    let done = false
    void read.then(() => { done = true })
    await vi.advanceTimersByTimeAsync(ROUTES_WAIT_MS - 1)
    expect(done).toBe(false)
    await vi.advanceTimersByTimeAsync(1)
    // still being read: shown as reading (no route, so no call), not as unreachable
    expect((await read)?.map(m => [m.id, m.reach, m.route])).toEqual([['local', 'ready', r('local')], ['vm-1', 'ready', null]])
    expect(onLate).not.toHaveBeenCalled()
    answer([r('vm-1')])
    await vi.advanceTimersByTimeAsync(0)
    expect(onLate).toHaveBeenCalledTimes(1)
    expect(onLate.mock.calls[0][0].map((m: { id: string; reach: string }) => [m.id, m.reach]))
      .toEqual([['local', 'ready'], ['vm-1', 'ready']])
  })

  it('answers at once when every machine answers in time, and then never calls onLate', async () => {
    vi.useFakeTimers()
    const onLate = vi.fn()
    const machines = await readMachines(fakeHost(), newRouteCache(), onLate)
    expect(machines?.map(m => m.reach)).toEqual(['ready', 'ready'])
    await vi.advanceTimersByTimeAsync(ROUTES_WAIT_MS * 2)
    expect(onLate).not.toHaveBeenCalled()
  })
})

describe('routeKey', () => {
  it('is the machine and its whole route: another profile is another key, the label is not part of it', () => {
    const m = (route: HermesRoute | null, label = 'VM') => ({ id: 'vm-1', label, reach: 'ready' as const, route })
    expect(routeKey(m(r('vm-1')))).toBe(routeKey(m(r('vm-1'), 'Build VM')))
    expect(routeKey(m(r('vm-1')))).not.toBe(routeKey(m(r('vm-1', 'ops'))))
    expect(routeKey(m(r('vm-1', 'a', 'b')))).not.toBe(routeKey(m(r('vm-1', 'a', 'c'))))
    expect(routeKey(m(null))).not.toBe(routeKey(m(r('vm-1'))))
  })
})

describe('retainRoute', () => {
  it('retains the route when the host can, and gives back the release', () => {
    const release = vi.fn()
    const retainProfileSocket = vi.fn(() => release)
    const stop = retainRoute({ retainProfileSocket }, r('vm-1'))
    expect(retainProfileSocket).toHaveBeenCalledWith(r('vm-1'))
    stop?.()
    expect(release).toHaveBeenCalledTimes(1)
  })

  it('does nothing without a route, or on a Desktop without retainProfileSocket, or when it throws', () => {
    const retainProfileSocket = vi.fn(() => () => undefined)
    expect(retainRoute({ retainProfileSocket }, null)).toBeUndefined()
    expect(retainProfileSocket).not.toHaveBeenCalled()
    expect(retainRoute({}, r('vm-1'))).toBeUndefined()
    expect(retainRoute(undefined, r('vm-1'))).toBeUndefined()
    expect(retainRoute({ retainProfileSocket: () => { throw new Error('x') } }, r('vm-1'))).toBeUndefined()
  })
})

describe('restTargets', () => {
  const focused = (owner: { connectionId: string; profile: string } | null) =>
    ({ state: { focusedSessionOwner: { get: () => owner } }, activeConnectionId: () => 'vm-2' })

  it('is true only for the focused agent\'s exact route: its connection and its profile', () => {
    const host = focused({ connectionId: 'vm-1', profile: 'default' })
    expect(restTargets(host, r('vm-1'))).toBe(true)
    expect(restTargets(host, r('vm-1', 'ops'))).toBe(false) // another profile on that machine
    expect(restTargets(host, r('vm-2'))).toBe(false) // the window's own machine is not enough
    expect(restTargets(focused({ connectionId: 'vm-1', profile: 'ops' }), r('vm-1', 'ops'))).toBe(true)
  })

  it('is false without a focused agent (the ambient profile is not known), or without a route', () => {
    expect(restTargets(focused(null), r('vm-2'))).toBe(false)
    expect(restTargets({ activeConnectionId: () => null }, r('local'))).toBe(false)
    expect(restTargets(undefined, r('local'))).toBe(false)
    expect(restTargets(focused({ connectionId: '', profile: 'default' }), r('local'))).toBe(false)
    expect(restTargets(focused({ connectionId: 'vm-1', profile: '' }), r('vm-1'))).toBe(false)
    expect(restTargets(focused({ connectionId: 'vm-1', profile: 'default' }), null)).toBe(false)
  })

  it('follows the focus at each call', () => {
    let owner = { connectionId: 'local', profile: 'default' }
    const host = { state: { focusedSessionOwner: { get: () => owner } } }
    expect(restTargets(host, r('local'))).toBe(true)
    owner = { connectionId: 'local', profile: 'ops' }
    expect(restTargets(host, r('local'))).toBe(false)
  })
})

describe('routeRequest', () => {
  it('sends to the given route only; a user action is foreground; a deadline is passed on', async () => {
    const host = fakeHost()
    const send = routeRequest(host, r('vm-1'))
    await send('plugin.cao-shelf.shelf', {}, false)
    await send('plugin.cao-shelf.profiles', {}, true)
    await send('plugin.cao-shelf.ask', { name: 'pay' }, true, 60000)
    await send('plugin.cao-shelf.x', {}, false, 5000)
    expect(host.requestProfile).toHaveBeenNthCalledWith(1, r('vm-1'), 'plugin.cao-shelf.shelf', {})
    expect(host.requestProfile).toHaveBeenNthCalledWith(
      2, r('vm-1'), 'plugin.cao-shelf.profiles', {}, undefined, { spawnPriority: 'foreground' })
    expect(host.requestProfile).toHaveBeenNthCalledWith(
      3, r('vm-1'), 'plugin.cao-shelf.ask', { name: 'pay' }, 60000, { spawnPriority: 'foreground' })
    expect(host.requestProfile).toHaveBeenNthCalledWith(4, r('vm-1'), 'plugin.cao-shelf.x', {}, 5000)
  })
})

describe('readMachines, round 2 of the review', () => {
  afterEach(() => { vi.useRealTimers() })

  it('an older read\'s routes that answer after a newer read\'s do not replace them, also after a failed read', async () => {
    vi.useFakeTimers()
    const cache = newRouteCache()
    const answers: Array<(routes: HermesRoute[]) => void> = []
    let fail = false
    const profileRoutes = vi.fn((id?: string) => {
      if (id !== 'vm-1') return Promise.resolve([r('local')])
      if (fail) return Promise.reject(new Error('x'))
      return new Promise<HermesRoute[]>(resolve => answers.push(resolve))
    })
    const host = fakeHost({ profileRoutes })
    const first = readMachines(host, cache) // asks vm-1 (answers last, with the old route)
    const second = readMachines(host, cache) // asks vm-1 again (answers first, with the new one)
    await vi.advanceTimersByTimeAsync(0)
    expect(answers).toHaveLength(2)
    answers[1]([r('vm-1', 'ops')])
    answers[0]([r('vm-1', 'default')])
    await vi.advanceTimersByTimeAsync(ROUTES_WAIT_MS)
    await Promise.all([first, second])
    fail = true
    const third = await readMachines(host, cache)
    expect(third?.find(m => m.id === 'vm-1')?.route).toEqual(r('vm-1', 'ops'))
  })

  it('5058557001: a newer read that fails moves the machine on too: read 1 answering after it does not overwrite', async () => {
    vi.useFakeTimers()
    const cache = newRouteCache()
    const answers: Array<(routes: HermesRoute[]) => void> = []
    let n = 0
    const profileRoutes = vi.fn((id?: string) => {
      if (id !== 'vm-1') return Promise.resolve([r('local')])
      n += 1
      if (n === 1) return Promise.resolve([r('vm-1', 'ops')]) // read 0: the last good routes
      if (n === 2) return new Promise<HermesRoute[]>(resolve => answers.push(resolve)) // read 1: pending
      return Promise.reject(new Error('x')) // read 2 fails
    })
    const host = fakeHost({ profileRoutes })
    await readMachines(host, cache)
    const one = readMachines(host, cache)
    const two = readMachines(host, cache)
    await vi.advanceTimersByTimeAsync(0)
    expect(answers).toHaveLength(1)
    // read 2 failed: the machine keeps its last good routes
    expect(cache.routes.get('vm-1')).toEqual([r('vm-1', 'ops')])
    answers[0]([r('vm-1', 'default')]) // read 1 answers last, with an old route
    await vi.advanceTimersByTimeAsync(ROUTES_WAIT_MS)
    await Promise.all([one, two])
    expect(cache.routes.get('vm-1')).toEqual([r('vm-1', 'ops')])
    expect(cache.readBy.get('vm-1')).toBe(3)
  })

  it('each slow machine is shown when it answers: one that hangs does not hold up another', async () => {
    vi.useFakeTimers()
    let answerB: (routes: HermesRoute[]) => void = () => {}
    const profileRoutes = vi.fn((id?: string) => {
      if (id === 'vm-b') return new Promise<HermesRoute[]>(resolve => { answerB = resolve })
      if (id === 'vm-c') return new Promise<HermesRoute[]>(() => {}) // hangs
      return Promise.resolve([r('local')])
    })
    const host = fakeHost({ agents: vi.fn(async () => ({ sources: [src('local'), src('vm-b'), src('vm-c')] })), profileRoutes })
    const onLate = vi.fn()
    const read = readMachines(host, newRouteCache(), onLate)
    await vi.advanceTimersByTimeAsync(ROUTES_WAIT_MS)
    await read
    answerB([r('vm-b')])
    await vi.advanceTimersByTimeAsync(0)
    expect(onLate).toHaveBeenCalledTimes(1)
    expect(onLate.mock.calls[0][0].map((m: { id: string; route: HermesRoute | null }) => [m.id, m.route?.connectionId ?? null]))
      .toEqual([['local', 'local'], ['vm-b', 'vm-b'], ['vm-c', null]])
  })
})

describe('round 4: where pluginCtx.rest() goes (5060796603, 5060796648)', () => {
  const focusedOn = (get: () => { connectionId: string; profile: string } | null) =>
    ({ state: { focusedSessionOwner: { get } } })

  it('restTarget is the focused agent\'s connection and profile; with none, no profile and the window\'s connection, if told', () => {
    expect(restTarget(focusedOn(() => ({ connectionId: 'vm-1', profile: 'ops' })))).toEqual({ connectionId: 'vm-1', profile: 'ops' })
    const none = { connectionId: null, profile: null }
    expect(restTarget(focusedOn(() => null))).toEqual(none)
    expect(restTarget(focusedOn(() => ({ connectionId: '', profile: 'ops' })))).toEqual(none)
    expect(restTarget(focusedOn(() => ({ connectionId: 'vm-1', profile: '' })))).toEqual(none)
    expect(restTarget(undefined)).toEqual(none)
  })

  it('restStillAt follows the focus at each call', () => {
    let owner: { connectionId: string; profile: string } | null = { connectionId: 'local', profile: 'default' }
    const host = focusedOn(() => owner)
    const at = restTarget(host)!
    expect(restStillAt(host, at)).toBe(true)
    owner = { connectionId: 'local', profile: 'ops' }
    expect(restStillAt(host, at)).toBe(false)
    owner = { connectionId: 'vm-1', profile: 'default' }
    expect(restStillAt(host, at)).toBe(false)
    owner = null
    expect(restStillAt(host, at)).toBe(false)
  })
})

describe('round 5: no focused agent (5063708245) and the one machine REST does not reach (5063708331)', () => {
  const host = (owner: { connectionId: string; profile: string } | null, active: () => string | null) =>
    ({ state: { focusedSessionOwner: { get: () => owner } }, activeConnectionId: active })

  it('with no focused agent, REST goes to the window\'s own connection (null there is the local machine)', () => {
    expect(restTarget(host(null, () => 'vm-1'))).toEqual({ connectionId: 'vm-1', profile: null })
    expect(restTarget(host(null, () => null))).toEqual({ connectionId: 'local', profile: null })
    expect(restTarget(host(null, () => { throw new Error('gone') }))).toEqual({ connectionId: null, profile: null })
  })

  it('a form opened with no focused agent stays on it: an agent focused since, or another window connection, is another route', () => {
    let owner: { connectionId: string; profile: string } | null = null
    let active: string | null = 'local'
    const h = { state: { focusedSessionOwner: { get: () => owner } }, activeConnectionId: () => active }
    const at = restTarget(h)
    expect(restStillAt(h, at)).toBe(true)
    owner = { connectionId: 'local', profile: 'default' }
    expect(restStillAt(h, at)).toBe(false)
    owner = null
    active = 'vm-1'
    expect(restStillAt(h, at)).toBe(false)
    active = null // the local machine, said as null
    expect(restStillAt(h, at)).toBe(true)
  })

  it('restGoesTo: the machine of REST\'s connection, whatever the profile; true when not told', () => {
    const m = (id: string) => ({ id, label: id, reach: 'ready' as const, route: r(id) })
    expect(restGoesTo(host({ connectionId: 'vm-1', profile: 'ops' }, () => 'local'), m('vm-1'))).toBe(true)
    expect(restGoesTo(host({ connectionId: 'vm-1', profile: 'default' }, () => 'local'), m('local'))).toBe(false)
    expect(restGoesTo(host(null, () => 'vm-1'), m('local'))).toBe(false)
    expect(restGoesTo(host(null, () => null), m('local'))).toBe(true)
    expect(restGoesTo(undefined, m('local'))).toBe(true)
    expect(restGoesTo(host(null, () => 'vm-1'), { ...m('vm-1'), route: null })).toBe(true)
  })
})

describe('round 6: a pin whose connection is not known is never a match (5063902661)', () => {
  it('two unknown targets are not the same machine: missing or throwing activeConnectionId', () => {
    for (const active of [undefined, () => { throw new Error('gone') }]) {
      const h = { state: { focusedSessionOwner: { get: () => null } }, ...(active ? { activeConnectionId: active } : {}) }
      const at = restTarget(h)
      expect(at).toEqual({ connectionId: null, profile: null })
      expect(restStillAt(h, at)).toBe(false)
    }
  })

  it('a known target is not matched by an unknown now, nor the other way round', () => {
    let active: (() => string | null) | undefined = () => 'local'
    const h = { state: { focusedSessionOwner: { get: () => null } }, get activeConnectionId() { return active } }
    const at = restTarget(h)
    active = undefined
    expect(restStillAt(h, at)).toBe(false)
    active = () => 'local'
    expect(restStillAt(h, at)).toBe(true)
    expect(restStillAt(h, { connectionId: null, profile: null })).toBe(false)
  })
})

describe('round 8: the route of a read and a target that is not connected (5064086828, 5064086839)', () => {
  const owner = (connectionId: string, profile: string) => ({ connectionId, profile })

  it('toMachines keeps every route of a connection; readKey names the route a focus reads before it is picked', () => {
    const routes = [r('local'), r('local', 'ops'), r('vm-1')]
    const before = toMachines([src('local'), src('vm-1')], routes, owner('local', 'default'))
    expect(before[0].routes).toEqual([r('local'), r('local', 'ops')])
    expect(before[1].routes).toEqual([r('vm-1')])
    const after = toMachines([src('local'), src('vm-1')], routes, owner('local', 'ops'))
    // the read of ops names the key ops's section has once the machines are read with that focus
    expect(readKey(before, { connectionId: 'local', profile: 'ops' })).toBe(routeKey(after[0]))
    expect(readKey(before, { connectionId: 'local', profile: 'default' })).toBe(routeKey(before[0]))
    // no focused agent, a profile the read did not find, a connection not in the roster, no roster
    expect(readKey(before, { connectionId: 'local', profile: null })).toBeNull()
    expect(readKey(before, { connectionId: null, profile: null })).toBeNull()
    expect(readKey(before, { connectionId: 'local', profile: 'new' })).toBeNull()
    expect(readKey(before, { connectionId: 'vm-9', profile: 'default' })).toBeNull()
    expect(readKey(null, { connectionId: 'local', profile: 'ops' })).toBeNull()
    expect(toMachines([src('vm-2', { reachable: false })], [], null)[0].routes).toBeUndefined()
  })

  it('restDisconnected: where REST goes is not connected, or every machine is when that is not known', () => {
    const m = (id: string, reach: 'ready' | 'not_connected' | 'unreachable' | 'other_profile') => ({ id, label: id, reach, route: null })
    const at = (connectionId: string | null) => ({ activeConnectionId: () => connectionId as string })
    const focused = { state: { focusedSessionOwner: { get: () => owner('ssh-1', 'default') } } }
    expect(restDisconnected(at('local'), [m('local', 'not_connected')])).toBe(true)
    expect(restDisconnected(focused, [m('local', 'unreachable'), m('ssh-1', 'not_connected')])).toBe(true)
    expect(restDisconnected(at('local'), [m('local', 'unreachable'), m('ssh-1', 'not_connected')])).toBe(false)
    expect(restDisconnected(at('local'), [m('local', 'ready')])).toBe(false)
    // the page cannot tell where REST goes, or the roster does not list it: every machine decides
    expect(restDisconnected(undefined, [m('a', 'not_connected'), m('b', 'not_connected')])).toBe(true)
    expect(restDisconnected(undefined, [m('a', 'not_connected'), m('b', 'unreachable')])).toBe(false)
    expect(restDisconnected(at('vm-9'), [m('a', 'not_connected')])).toBe(true)
    // no roster (a Desktop without it, or one that did not answer), or an empty one: as before
    expect(restDisconnected(at('local'), null)).toBe(false)
    expect(restDisconnected(at('local'), undefined)).toBe(false)
    expect(restDisconnected(at('local'), [])).toBe(false)
  })
})

describe('round 27: focus information that cannot be read is an unknown target (5072817310)', () => {
  const vm1 = () => 'vm-1'

  it('a throw, undefined or a half owner: no target, also when the window\'s connection is told', () => {
    const none = { connectionId: null, profile: null }
    for (const get of [() => { throw new Error('gone') }, () => undefined, () => ({ connectionId: '', profile: 'ops' }), () => ({ connectionId: 'vm-1', profile: '' })]) {
      const h = { state: { focusedSessionOwner: { get } }, activeConnectionId: vm1 } as unknown as HermesHost
      expect(restTarget(h)).toEqual(none)
      expect(restStillAt(h, restTarget(h))).toBe(false)
    }
  })

  it('an explicit null, and a Desktop without focusedSessionOwner: the window\'s own connection', () => {
    expect(restTarget({ state: { focusedSessionOwner: { get: () => null } }, activeConnectionId: vm1 })).toEqual({ connectionId: 'vm-1', profile: null })
    // REST of a Desktop without focusedSessionOwner rides the window's ambient scope
    for (const h of [{ activeConnectionId: vm1 }, { state: {}, activeConnectionId: vm1 }, { state: { focusedSessionOwner: {} }, activeConnectionId: vm1 }]) {
      expect(restTarget(h as unknown as HermesHost)).toEqual({ connectionId: 'vm-1', profile: null })
    }
  })

  it('a target taken with no focused agent does not match once the focus cannot be read', () => {
    let get: () => unknown = () => null
    const h = { state: { focusedSessionOwner: { get: () => get() } }, activeConnectionId: vm1 } as unknown as HermesHost
    const at = restTarget(h)
    expect(restStillAt(h, at)).toBe(true)
    get = () => { throw new Error('gone') }
    expect(restStillAt(h, at)).toBe(false)
    get = () => undefined
    expect(restStillAt(h, at)).toBe(false)
    get = () => null
    expect(restStillAt(h, at)).toBe(true)
  })
})

describe('round 28: a focus that cannot be read chooses no route (5073236111)', () => {
  const focusIs = (get: unknown) => ({ state: { focusedSessionOwner: { get } } }) as unknown as HermesHost
  const unreadable = [() => { throw new Error('gone') }, () => undefined, () => ({ connectionId: '', profile: 'ops' }), () => ({ connectionId: 'local', profile: '' })]
  // a Desktop older than focusedSessionOwner: no door, no state, or a door without get
  const older = [{}, { state: {} }, { state: { focusedSessionOwner: {} } }] as HermesHost[]
  const routes = [r('local'), r('local', 'ops'), r('vm-1')]

  it('readFocus keeps three states apart: an owner, no focused agent (null; also an older Desktop), unknown', () => {
    expect(readFocus(focusIs(() => ({ connectionId: 'local', profile: 'ops' })))).toEqual({ connectionId: 'local', profile: 'ops' })
    expect(readFocus(focusIs(() => null))).toBeNull()
    for (const h of older) expect(readFocus(h)).toBeNull()
    for (const get of unreadable) expect(readFocus(focusIs(get))).toBe(FOCUS_UNKNOWN)
  })

  it('pickRoute: unknown picks no route on any machine; no focused agent picks default, as before', () => {
    expect(pickRoute(routes, 'local', FOCUS_UNKNOWN)).toBeNull()
    expect(pickRoute(routes, 'vm-1', FOCUS_UNKNOWN)).toBeNull()
    expect(pickRoute(routes, 'local', null)).toEqual(r('local'))
    for (const h of older) expect(pickRoute(routes, 'local', readFocus(h))).toEqual(r('local'))
  })

  it('routeCurrent: the default route read with no focused agent is not current once the focus cannot be read', () => {
    const [read] = toMachines([src('local')], routes, null)
    expect(read.route).toEqual(r('local'))
    expect(routeCurrent(focusIs(() => null), read)).toBe(true)
    for (const h of older) expect(routeCurrent(h, read)).toBe(true)
    for (const get of unreadable) expect(routeCurrent(focusIs(get), read)).toBe(false)
    // nor the focused profile's route of an earlier read
    const [ops] = toMachines([src('local')], routes, { connectionId: 'local', profile: 'ops' })
    for (const get of unreadable) expect(routeCurrent(focusIs(get), ops)).toBe(false)
  })

  it('readMachines: each machine is still read on the route it has with no focused agent, and that route is not current', async () => {
    let get: () => unknown = () => { throw new Error('gone') }
    const host = fakeHost({ state: { focusedSessionOwner: { get: () => get() as null } } })
    const machines = (await readMachines(host))!
    expect(machines.map(m => [m.id, m.reach, m.route])).toEqual([['local', 'ready', r('local')], ['vm-1', 'ready', r('vm-1')]])
    for (const m of machines) expect(routeCurrent(host, m)).toBe(false)
    expect(preferredMachines(host)).toEqual([])
    for (const m of machines) expect(restTargets(host, m.route)).toBe(false)
    // once the focus can be read again, the same routes are current
    get = () => null
    for (const m of machines) expect(routeCurrent(host, m)).toBe(true)
  })
})

describe('round 31: one key per machine and profile (Copilot 5082074160, 5082074200, 5082074245)', () => {
  it('placeKey is the same for a route and for a read of its connection and profile, and another for another profile', () => {
    const [m] = toMachines([src('local')], [r('local')], { connectionId: 'local', profile: 'default' })
    expect(placeKey(m.route!.connectionId, m.route!.profile)).toBe(placeKey('local', 'default'))
    expect(placeKey('local', 'ops')).not.toBe(placeKey('local', 'default'))
    expect(placeKey('vm-1', 'default')).not.toBe(placeKey('local', 'default'))
    // never a route key: a section's own Stop stays on its route key
    expect(placeKey('local', 'default')).not.toBe(routeKey(m))
  })
})
