import { describe, it, expect, vi } from 'vitest'
import {
  CONNECT_ON_DEMAND, type HermesHost, type HermesRoute, focusedOwner, getHost, pickRoute, preferredMachines,
  readMachines, routeRequest, toMachines,
} from '../src/machines'

const r = (connectionId: string, profile = 'default', targetProfile = profile): HermesRoute =>
  ({ connectionId, mode: connectionId === 'local' ? 'local' : 'remote', profile, targetProfile })
const src = (connectionId: string, extra: Record<string, unknown> = {}) =>
  ({ connectionId, label: connectionId.toUpperCase(), reachable: true, ...extra })

function fakeHost(over: Partial<HermesHost> = {}): HermesHost {
  return {
    agents: vi.fn(async () => ({ sources: [src('local'), src('vm-1')] })),
    profileRoutes: vi.fn(async () => [r('local'), r('vm-1')]),
    requestProfile: vi.fn(async () => ({ ok: true })),
    ...over,
  }
}

describe('getHost', () => {
  it('reads host from the SDK module', () => {
    expect(getHost()).toEqual({ stub: true })
  })
})

describe('focusedOwner and preferredMachines', () => {
  it('reads the focused owner, and never fails', () => {
    const owner = { connectionId: 'vm-1', profile: 'ops' }
    expect(focusedOwner({ state: { focusedSessionOwner: { get: () => owner } } })).toBe(owner)
    expect(focusedOwner({ state: { focusedSessionOwner: { get: () => { throw new Error('x') } } } })).toBeNull()
    expect(focusedOwner(undefined)).toBeNull()
  })

  it('puts the focused chat\'s machine first, then the window\'s own (null is the local machine)', () => {
    const owner = { connectionId: 'vm-1', profile: 'default' }
    expect(preferredMachines({ state: { focusedSessionOwner: { get: () => owner } }, activeConnectionId: () => 'vm-2' }))
      .toEqual(['vm-1', 'vm-2'])
    expect(preferredMachines({ activeConnectionId: () => null })).toEqual(['local'])
    expect(preferredMachines({ activeConnectionId: () => { throw new Error('x') } })).toEqual(['local'])
    expect(preferredMachines(undefined)).toEqual(['local'])
  })
})

describe('pickRoute', () => {
  const routes = [r('vm-1', 'ops'), r('vm-1', 'default'), r('local', 'zeta'), r('local', 'alpha')]

  it('takes the focused agent\'s profile on its own machine', () => {
    expect(pickRoute(routes, 'vm-1', { connectionId: 'vm-1', profile: 'ops' })).toEqual(r('vm-1', 'ops'))
  })

  it('else default, else the first by name; the focus on another machine does not count', () => {
    expect(pickRoute(routes, 'vm-1', { connectionId: 'local', profile: 'ops' })).toEqual(r('vm-1', 'default'))
    expect(pickRoute(routes, 'vm-1', { connectionId: 'vm-1', profile: 'gone' })).toEqual(r('vm-1', 'default'))
    expect(pickRoute(routes, 'local', null)).toEqual(r('local', 'alpha'))
    expect(pickRoute([r('vm-2', 'mine', 'default')], 'vm-2', null)).toEqual(r('vm-2', 'mine', 'default'))
    expect(pickRoute(routes, 'vm-9', null)).toBeNull()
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

describe('readMachines', () => {
  it('lists two or more machines with their routes', async () => {
    const machines = await readMachines(fakeHost())
    expect(machines?.map(m => [m.id, m.reach, m.route?.connectionId])).toEqual([
      ['local', 'ready', 'local'], ['vm-1', 'ready', 'vm-1'],
    ])
  })

  it('is null with one machine, or when the host cannot route a call', async () => {
    const one = fakeHost({ agents: vi.fn(async () => ({ sources: [src('local')] })) })
    expect(await readMachines(one)).toBeNull()
    expect(one.profileRoutes).not.toHaveBeenCalled()
    expect(await readMachines(fakeHost({ agents: vi.fn(async () => ({})) }))).toBeNull()
    expect(await readMachines(fakeHost({ requestProfile: undefined }))).toBeNull()
    expect(await readMachines(fakeHost({ profileRoutes: undefined }))).toBeNull()
    expect(await readMachines(undefined)).toBeNull()
  })

  it('shows every machine as not reachable when the routes cannot be read', async () => {
    for (const profileRoutes of [vi.fn(async () => { throw new Error('x') }), vi.fn(async () => null as never)]) {
      const machines = await readMachines(fakeHost({ profileRoutes }))
      expect(machines?.map(m => m.reach)).toEqual(['unreachable', 'unreachable'])
    }
  })
})

describe('routeRequest', () => {
  it('sends to the given route only; a user action is foreground', async () => {
    const host = fakeHost()
    const send = routeRequest(host, r('vm-1'))
    await send('plugin.cao-shelf.shelf', {}, false)
    await send('plugin.cao-shelf.ask', { name: 'pay' }, true)
    expect(host.requestProfile).toHaveBeenNthCalledWith(1, r('vm-1'), 'plugin.cao-shelf.shelf', {})
    expect(host.requestProfile).toHaveBeenNthCalledWith(
      2, r('vm-1'), 'plugin.cao-shelf.ask', { name: 'pay' }, undefined, { spawnPriority: 'foreground' })
  })
})
