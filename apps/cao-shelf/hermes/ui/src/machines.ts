import { host as sdkHost } from '@hermes/plugin-sdk'
import { MACHINE_TEXT, type MachineSource } from './shared/machines'
import type { RpcRequest } from './rpc'

// The Hermes Desktop multi-machine door (NousResearch/hermes-agent apps/desktop/src/sdk/index.ts):
// host.agents() lists every registered connection ("source") with its reach, host.profileRoutes()
// gives one route per (connection, profile), and host.requestProfile(route, ...) sends one gateway
// call to that route only. The page never switches the user's focused agent.

/** A credential-free route to one Hermes profile on one connection. */
export interface HermesRoute {
  connectionId: string
  mode: 'local' | 'remote'
  primary?: true
  profile: string
  targetProfile: string
}

export interface HermesRosterSource {
  connectionId: string
  label: string
  kind?: string
  reachable: boolean
  error?: string
  needsSignIn?: boolean
}

export interface HermesOwner {
  connectionId: string
  profile: string
}

/** The part of the SDK's `host` the page uses. Each member is optional: an older Desktop lacks some. */
export interface HermesHost {
  agents?: () => Promise<{ sources?: HermesRosterSource[] }>
  profileRoutes?: (connectionId?: string) => Promise<HermesRoute[]>
  requestProfile?: (
    route: HermesRoute,
    method: string,
    params?: Record<string, unknown>,
    timeoutMs?: number,
    options?: { spawnPriority?: 'background' | 'foreground' },
  ) => Promise<unknown>
  /** Keeps the route's gateway socket open between calls; gives back its release (newer Desktops). */
  retainProfileSocket?: (route: HermesRoute) => () => void
  activeConnectionId?: () => string | null
  state?: { focusedSessionOwner?: { get: () => HermesOwner | null } }
}

/** A machine of the page: the roster source and the route its calls go to (null: none to use).
 *  `door: 'rest'`: the route is read over `pluginCtx.rest()` only, never over the gateway (the
 *  focused agent's named profile on a secondary URL connection, see `toMachines`). `routes`: every
 *  route of its connection the last read found (one per profile), so the one-machine page can name
 *  the route of a read before the next read of the machines picks it (`readKey`). */
export interface HostMachine extends MachineSource {
  route: HermesRoute | null
  door?: 'rest'
  routes?: HermesRoute[]
}

/** The roster's error for an SSH source Hermes connects only when the user opens it. */
export const CONNECT_ON_DEMAND = 'connect-on-demand'

/** The SDK's `host`. Each member is checked before use: an older Desktop lacks some. */
export function getHost(): HermesHost | undefined {
  return sdkHost as HermesHost | undefined
}

/** A focus the page cannot read (`readFocus`). */
export const FOCUS_UNKNOWN = 'unknown'

/** What the focus says: the focused agent's owner; null, no focused agent; or `FOCUS_UNKNOWN`. */
export type Focus = HermesOwner | null | typeof FOCUS_UNKNOWN

/** The focus, in three states, read only and never set. An explicit null is no focused agent. A
 *  Desktop without `focusedSessionOwner` is older than Hermes REST following the focused agent
 *  (`apps/desktop/src/api/plugins.ts` `pluginRequestScope`): its REST rides the window's ambient
 *  scope, so it counts as no focused agent too, as before. A focus that throws, is undefined or
 *  names half an owner is unknown: no route is chosen by it. Ask at each use: it can move at any time. */
export function readFocus(host: HermesHost | undefined): Focus {
  const door = host?.state?.focusedSessionOwner
  if (typeof door?.get !== 'function') return null
  let owner: unknown
  try {
    owner = door.get()
  } catch {
    return FOCUS_UNKNOWN
  }
  if (owner === null) return null
  const { connectionId, profile } = (owner ?? {}) as Partial<HermesOwner>
  return connectionId && profile ? (owner as HermesOwner) : FOCUS_UNKNOWN
}

/** The machine Start chooses first: the one `pluginCtx.rest()` goes to now (`restTarget`), the
 *  focused chat's, else the window's own. None when that target is unknown (a focus that cannot be
 *  read, or no window connection): a machine whose identity was never established is not chosen
 *  (Copilot 5073056528). */
export function preferredMachines(host: HermesHost | undefined): string[] {
  const at = restTarget(host).connectionId
  return at ? [at] : []
}

/** True when `pluginCtx.rest()` goes to exactly this route now (its connection and its profile).
 *  Hermes sends it to the focused agent's connection and profile (`apps/desktop/src/api/plugins.ts`,
 *  `pluginRequestScope`). Without a focused agent it goes to the window's ambient profile, which the
 *  SDK does not tell, so that is false. Ask at each call: the focus can move at any time. */
export function restTargets(host: HermesHost | undefined, route: HermesRoute | null): boolean {
  const focus = readFocus(host)
  return focus !== FOCUS_UNKNOWN && ownsRoute(focus, route)
}

/** Where `pluginCtx.rest()` goes: the focused agent's connection and profile; or, with no focused
 *  agent (`profile` null), the window's ambient profile on the window's own connection
 *  (`connectionId`: `host.activeConnectionId()`, null there being the local machine; null here when
 *  the SDK does not tell). Both null: the page cannot tell (`restTarget`). The SDK does not tell the
 *  ambient profile. */
export interface RestTarget {
  connectionId: string | null
  profile: string | null
}

/** The window's own connection, or null when the SDK does not tell (an older Desktop, or it throws). */
function ambientConnection(host: HermesHost | undefined): string | null {
  if (typeof host?.activeConnectionId !== 'function') return null
  try {
    return host.activeConnectionId() || 'local'
  } catch {
    return null
  }
}

/** Where `pluginCtx.rest()` goes now (`RestTarget`). Ask at each call: the focus can move at any time.
 *  No focused agent (`readFocus` null: also a Desktop without `focusedSessionOwner`) is the window's
 *  own connection. An unknown focus is no target, as Hermes REST picks its owner on its own. */
export function restTarget(host: HermesHost | undefined): RestTarget {
  const focus = readFocus(host)
  if (focus === FOCUS_UNKNOWN) return { connectionId: null, profile: null }
  if (focus === null) return { connectionId: ambientConnection(host), profile: null }
  return { connectionId: focus.connectionId, profile: focus.profile }
}

/** True when `pluginCtx.rest()` still goes where it went when `target` was taken: the same focused
 *  agent's route, or still no focused agent and the same window connection. An agent focused since,
 *  or another connection made the window's own, is another target. A target whose connection is not
 *  known (no focused agent, and the SDK does not tell the window's own connection) is never one:
 *  two unknown targets are not the same machine. */
export function restStillAt(host: HermesHost | undefined, target: RestTarget): boolean {
  const now = restTarget(host)
  return target.connectionId !== null && now.connectionId === target.connectionId && now.profile === target.profile
}

/** True when `pluginCtx.rest()` goes to this machine now: to its connection (the focused agent's,
 *  else the window's own), whatever the profile (the one-machine page follows the focus there, as
 *  on main); and true when neither is known (the one-machine page, as before). */
export function restGoesTo(host: HermesHost | undefined, machine: HostMachine): boolean {
  const at = restTarget(host).connectionId
  return at === null || (machine.route?.connectionId ?? machine.id) === at
}

/** True when `owner` is exactly this route (its connection and its profile). */
function ownsRoute(owner: HermesOwner | null, route: HermesRoute | null): boolean {
  return Boolean(route && owner?.connectionId && owner.profile
    && owner.connectionId === route.connectionId && owner.profile === route.profile)
}

/** The route to call on one connection: the focused agent's profile when it is on that connection
 *  (the profile the one-machine page reads), else `default`, else the first by profile name. When
 *  the focused agent is on that connection but its routes (stale, or not read) do not list its
 *  profile, none (Copilot 5064422095): another profile's route in its place would show and steer
 *  that profile under the machine's name, and `expect_profile` would name that one too. An unknown
 *  focus (`readFocus`) chooses none on any machine: the focused agent may be on any of them. */
export function pickRoute(routes: HermesRoute[], connectionId: string, owner: Focus): HermesRoute | null {
  if (owner === FOCUS_UNKNOWN) return null
  const mine = routes
    .filter(r => r.connectionId === connectionId)
    .sort((a, b) => a.profile.localeCompare(b.profile))
  if (owner?.profile && owner.connectionId === connectionId) return mine.find(r => r.profile === owner.profile) ?? null
  return mine.find(r => r.targetProfile === 'default' || r.profile === 'default') ?? mine[0] ?? null
}

/** True when `machine.route` is still the route its connection's calls take now: `pickRoute` on
 *  the routes the last read found, with the focus as it is now. After the focus moved to another
 *  profile on that machine, the route of the last read (and its adapter) is the old profile's until
 *  the machines are read again (Copilot 5070708131). With an unknown focus no route is current
 *  (`pickRoute`), until the focus can be read. A machine without a route has no adapter.
 *  Ask at each use: the focus can move at any time. */
export function routeCurrent(host: HermesHost | undefined, machine: HostMachine): boolean {
  if (!machine.route) return true
  const now = pickRoute(machine.routes ?? [], machine.id, readFocus(host))
  return routeKey({ id: machine.id, route: now }) === routeKey(machine)
}

/** True when Hermes would run a sessionless call on this route as another profile than the
 *  route's: on a URL or cloud connection that is not the window's primary, Desktop dials a socket
 *  bound to the gateway's own profile and does not add the route's `profile` to a call without a
 *  session (NousResearch/hermes-agent#170968; `apps/desktop/src/store/gateway.ts`
 *  `requestGatewayForAgent`, `apps/desktop/src/api/client.ts` `routeUnpinnedSession`). Only the
 *  route of the gateway's default profile lands where it says. Read from the route (`primary`) and
 *  the roster's `kind` only. A route without `primary` (an older Desktop) counts as secondary. */
export function runsAsOtherProfile(source: HermesRosterSource, route: HermesRoute | null): boolean {
  return Boolean(route && (source.kind === 'remote' || source.kind === 'cloud')
    && route.primary !== true && route.targetProfile !== 'default')
}

/** The page's machines from the roster sources and the routes. */
export function toMachines(
  sources: HermesRosterSource[],
  routes: HermesRoute[],
  owner: HermesOwner | null,
): HostMachine[] {
  return sources.map(source => {
    const route = pickRoute(routes, source.connectionId, owner)
    const own = routes.filter(r => r.connectionId === source.connectionId)
    const base = { id: source.connectionId, label: source.label || source.connectionId, route, ...(own.length ? { routes: own } : {}) }
    // an SSH source (or a sleeping cloud machine, or one waiting for a sign-in) waits for the user
    // to open it: the poll does not open its tunnel or wake it
    if (source.error === CONNECT_ON_DEMAND || source.needsSignIn) return { ...base, reach: 'not_connected' as const }
    if (!source.reachable || !route) {
      // routes were read for it, but not the focused agent's profile (`pickRoute`): say so
      const missing = source.reachable && own.length > 0 && Boolean(owner?.profile) && owner?.connectionId === source.connectionId
      const error = source.error || (missing ? MACHINE_TEXT.focusedProfileMissing : undefined)
      return { ...base, reach: 'unreachable' as const, ...(error ? { error } : {}) }
    }
    if (runsAsOtherProfile(source, route)) {
      // The focused agent's own route: pluginCtx.rest() goes to that connection with that profile
      // (Desktop scopes the path with ?profile=, and the remote binds it for plugin routes), as the
      // one-machine page reads it on main. So it is read over REST only, never over the gateway.
      if (ownsRoute(owner, route)) return { ...base, reach: 'ready' as const, door: 'rest' as const }
      // no call: the gateway would read and steer its own profile under this profile's name
      return { ...base, reach: 'other_profile' as const }
    }
    return { ...base, reach: 'ready' as const }
  })
}

/** How long a read of the machines waits for one machine's routes (ms). A machine that answers
 *  later is shown when it answers (`onLate`); the others are not held up by it. */
export const ROUTES_WAIT_MS = 3000

/** Each machine's last routes, kept across reads of the machines: a machine whose routes are slow
 *  to read keeps them meanwhile. `reads` numbers each read of the machines, and `readBy` the newest
 *  read that answered for a machine (with its routes, or with a failure that kept the last good
 *  ones): an older read's answer that comes after it is dropped, so it cannot bring an old route
 *  back. */
export interface RouteCache {
  reads: number
  routes: Map<string, HermesRoute[]>
  readBy: Map<string, number>
}

export function newRouteCache(): RouteCache {
  return { reads: 0, routes: new Map(), readBy: new Map() }
}

/** One machine's routes, read on its own connection, for read number `read`. Hermes's
 *  `profileRoutes()` without a connection first refreshes the profiles of the window's own backend
 *  (`apps/desktop/src/sdk/profile-request.ts`), so a slow machine would hold up all the others. */
function readRoutes(host: HermesHost, source: HermesRosterSource, cache: RouteCache, read: number): Promise<void> {
  const id = source.connectionId
  return Promise.resolve()
    .then(() => host.profileRoutes!(id))
    .then(
      answer => {
        if ((cache.readBy.get(id) ?? 0) > read) return // a newer read already answered
        cache.readBy.set(id, read)
        cache.routes.set(id, (Array.isArray(answer) ? answer : []).filter(r => r.connectionId === id))
      },
      () => {
        // this machine keeps the routes it had (the last good ones), but this read is newer than
        // any still pending: an older read that answers later must not bring its routes back
        if ((cache.readBy.get(id) ?? 0) < read) cache.readBy.set(id, read)
      },
    )
}

/** The machines of the roster when Hermes can route a call to each (an empty roster too), else
 *  null (a Desktop without the multi-machine door). The page decides its kind from them
 *  (`usePageKind`). Each connected machine's routes are read, also when it is the only one: the
 *  one-machine page then knows the route `pluginCtx.rest()` goes to before it shows its panels, so
 *  the page owner holds its drawers from the first visit, and its forms keep the route they were
 *  opened on. `cache` holds each machine's last routes, read again here. A machine whose routes take
 *  longer than `ROUTES_WAIT_MS` keeps its last ones (none on the first read), and `onLate` gets the
 *  machines again each time one of those answers: a machine that hangs does not hold up another. */
export async function readMachines(
  host: HermesHost | undefined,
  cache: RouteCache = newRouteCache(),
  onLate?: (machines: HostMachine[]) => void,
): Promise<HostMachine[] | null> {
  if (!host?.agents || !host.profileRoutes || !host.requestProfile) return null
  const read = ++cache.reads
  const roster = await host.agents()
  const sources = Array.isArray(roster?.sources) ? roster.sources : []
  // a machine that is not connected is not asked: it has no backend to call yet
  const reads = sources.filter(s => s.reachable && s.error !== CONNECT_ON_DEMAND && !s.needsSignIn)
    .map(s => ({ id: s.connectionId, done: readRoutes(host, s, cache, read) }))
  const pending = new Set(reads.map(r => r.id))
  for (const r of reads) void r.done.then(() => pending.delete(r.id))
  // An unknown focus chooses no route (`pickRoute`), but each machine is still read on the route
  // it has with no focused agent: a read changes nothing, and the actions on what it shows go to
  // that route only. What the focused profile decides stays off until the focus can be read: Start
  // (`routeCurrent`) and the REST fallback (`restTargets`).
  const owner = () => { const focus = readFocus(host); return focus === FOCUS_UNKNOWN ? null : focus }
  const machines = () => toMachines(sources, sources.flatMap(s => cache.routes.get(s.connectionId) ?? []), owner())
    // still being read, with no route yet: the section says it is reading (no call is made)
    .map(m => (m.reach === 'unreachable' && !m.error && pending.has(m.id) ? { ...m, reach: 'ready' as const } : m))
  let timer: ReturnType<typeof setTimeout> | undefined
  const late = await Promise.race([
    Promise.all(reads.map(r => r.done)).then(() => false),
    new Promise<boolean>(resolve => { timer = setTimeout(() => resolve(true), ROUTES_WAIT_MS) }),
  ])
  clearTimeout(timer)
  if (late && onLate) {
    for (const r of reads) if (pending.has(r.id)) void r.done.then(() => onLate(machines()))
  }
  return machines()
}

/** One key per machine and route: a section, its poll, its adapter and its Start state belong to
 *  one route. Another profile on the same machine is another key; a new label is not. */
export function routeKey(machine: Pick<HostMachine, 'id' | 'route'>): string {
  const r = machine.route
  return JSON.stringify([machine.id, r?.connectionId ?? null, r?.profile ?? null, r?.targetProfile ?? null])
}

/** One key per machine and profile: where the page owner holds what the cards of that profile on
 *  that machine hold (drafts, drawers; `PanelScopeContext`) and the one-machine page's Stop. Hermes
 *  lists one route per connection and profile (`buildRegistryProfileRoutes` in
 *  `apps/desktop/electron/plugin-profile-routes.ts` keeps the first per `connectionId` and
 *  `profile`), so a machine section knows it from its route, and the one-machine page from where
 *  its read went (the focused agent's connection and profile) before the roster names that route. */
export function placeKey(connectionId: string, profile: string): string {
  return JSON.stringify([connectionId, profile])
}

/** The route key of the route `target` names (a focused agent's connection and profile: where a
 *  REST read went), from the routes the machines' last read found on that connection; null when
 *  the target names no profile (no focused agent) or that read found no such route. It is the key
 *  the machine's section has once the machines are read with that focus, also when the shelf of the
 *  new focus answers first. */
export function readKey(machines: HostMachine[] | null | undefined, target: RestTarget): string | null {
  if (target.connectionId === null || target.profile === null) return null
  const m = (machines ?? []).find(x => x.id === target.connectionId)
  const route = m?.routes?.find(r => r.profile === target.profile) ?? null
  return route ? routeKey({ id: m!.id, route }) : null
}

/** True when the machines say that where `pluginCtx.rest()` goes is not connected (Hermes connects
 *  it only when the user opens it): its machine's reach is `not_connected`, or, when the page cannot
 *  tell its connection or the roster does not list it, every machine's is. The one-machine page then
 *  reads and sends nothing. False without a roster (a Desktop without it, or one that did not answer). */
export function restDisconnected(host: HermesHost | undefined, machines: HostMachine[] | null | undefined): boolean {
  if (!machines || machines.length === 0) return false
  const at = restTarget(host).connectionId
  const target = machines.find(m => m.id === at)
  return target ? target.reach === 'not_connected' : machines.every(m => m.reach === 'not_connected')
}

/** Keeps the route's gateway socket open while its section shows, so the polls do not dial again
 *  each time (`host.retainProfileSocket`, newer Desktops). Gives back the release, or undefined. */
export function retainRoute(host: HermesHost | undefined, route: HermesRoute | null): (() => void) | undefined {
  if (!route || typeof host?.retainProfileSocket !== 'function') return undefined
  try {
    return host.retainProfileSocket(route)
  } catch {
    return undefined // the polls still work, each on its own socket
  }
}

/** The gateway call for one machine: `host.requestProfile` on its route, and no other. A user
 *  action is foreground; `timeoutMs` replaces Hermes's default deadline for that call. */
export function routeRequest(host: HermesHost, route: HermesRoute): RpcRequest {
  return (method, params, foreground, timeoutMs) => {
    if (foreground) return host.requestProfile!(route, method, params, timeoutMs, { spawnPriority: 'foreground' })
    return timeoutMs === undefined
      ? host.requestProfile!(route, method, params)
      : host.requestProfile!(route, method, params, timeoutMs)
  }
}
