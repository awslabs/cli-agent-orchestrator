import { host as sdkHost } from '@hermes/plugin-sdk'
import type { MachineSource } from 'shelf-core-ui/logic/machines'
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
  activeConnectionId?: () => string | null
  state?: { focusedSessionOwner?: { get: () => HermesOwner | null } }
}

/** A machine of the page: the roster source and the route its calls go to (null: none to use). */
export interface HostMachine extends MachineSource {
  route: HermesRoute | null
}

/** The roster's error for an SSH source Hermes connects only when the user opens it. */
export const CONNECT_ON_DEMAND = 'connect-on-demand'

/** The SDK's `host`. Each member is checked before use: an older Desktop lacks some. */
export function getHost(): HermesHost | undefined {
  return sdkHost as HermesHost | undefined
}

/** The focused agent's connection and profile, or null. Read only, never set. */
export function focusedOwner(host: HermesHost | undefined): HermesOwner | null {
  try {
    return host?.state?.focusedSessionOwner?.get() ?? null
  } catch {
    return null
  }
}

/** The connections the focused agent's machine may be, in order: the focused chat's owner, then
 *  the window's own connection (null there means the local machine). */
export function preferredMachines(host: HermesHost | undefined): string[] {
  const out: string[] = []
  const owner = focusedOwner(host)
  if (owner?.connectionId) out.push(owner.connectionId)
  try {
    out.push(host?.activeConnectionId?.() || 'local')
  } catch {
    out.push('local')
  }
  return out
}

/** The route to call on one connection: the focused agent's profile when it is on that connection
 *  (the profile the one-machine page reads), else `default`, else the first by profile name. */
export function pickRoute(routes: HermesRoute[], connectionId: string, owner: HermesOwner | null): HermesRoute | null {
  const mine = routes
    .filter(r => r.connectionId === connectionId)
    .sort((a, b) => a.profile.localeCompare(b.profile))
  if (owner && owner.connectionId === connectionId) {
    const focused = mine.find(r => r.profile === owner.profile)
    if (focused) return focused
  }
  return mine.find(r => r.targetProfile === 'default' || r.profile === 'default') ?? mine[0] ?? null
}

/** The page's machines from the roster sources and the routes. */
export function toMachines(
  sources: HermesRosterSource[],
  routes: HermesRoute[],
  owner: HermesOwner | null,
): HostMachine[] {
  return sources.map(source => {
    const route = pickRoute(routes, source.connectionId, owner)
    const base = { id: source.connectionId, label: source.label || source.connectionId, route }
    // an SSH source (or a sleeping cloud machine, or one waiting for a sign-in) waits for the user
    // to open it: the poll does not open its tunnel or wake it
    if (source.error === CONNECT_ON_DEMAND || source.needsSignIn) return { ...base, reach: 'not_connected' as const }
    if (!source.reachable || !route) {
      return { ...base, reach: 'unreachable' as const, ...(source.error ? { error: source.error } : {}) }
    }
    return { ...base, reach: 'ready' as const }
  })
}

/** The machines when Hermes has two or more connections and can route a call to each; null when
 *  it has one (or cannot route), so the page stays the one-machine page. */
export async function readMachines(host: HermesHost | undefined): Promise<HostMachine[] | null> {
  if (!host?.agents || !host.profileRoutes || !host.requestProfile) return null
  const roster = await host.agents()
  const sources = Array.isArray(roster?.sources) ? roster.sources : []
  if (sources.length < 2) return null
  let routes: HermesRoute[] = []
  try {
    const read = await host.profileRoutes()
    routes = Array.isArray(read) ? read : []
  } catch {
    // no routes: every machine shows as not reachable, and the next read tries again
  }
  return toMachines(sources, routes, focusedOwner(host))
}

/** The gateway call for one machine: `host.requestProfile` on its route, and no other. */
export function routeRequest(host: HermesHost, route: HermesRoute): RpcRequest {
  return (method, params, foreground) =>
    foreground
      ? host.requestProfile!(route, method, params, undefined, { spawnPriority: 'foreground' })
      : host.requestProfile!(route, method, params)
}
