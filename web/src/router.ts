// Hash routes (the mobile Web UI issue).
//
// The current tab, or the agent being read, lives in the URL hash (`#/flows`,
// `#/agent/<id>`), so a reload, the back button, or iOS Safari discarding a
// background tab brings the user back to the same screen. A hash needs no
// server route: cao-server serves the same index.html whatever follows the `#`.

/** The tabs, in tab-strip order (Alt+N numbers the visible ones). */
export const TAB_KEYS = ['home', 'profiles', 'agents', 'flows', 'settings', 'memory', 'workflows', 'plugins', 'workspace', 'tasks'] as const
export type TabKey = (typeof TAB_KEYS)[number]
export const PHONE_SCREENS = ['inbox', 'more', 'new'] as const
export type ShellKey = TabKey | (typeof PHONE_SCREENS)[number]
export type PrimaryKey = 'overview' | 'inbox' | 'new' | 'more'

export type Route = { kind: 'tab'; tab: ShellKey } | { kind: 'agent'; id: string }

const TABS: ReadonlySet<string> = new Set<string>([...TAB_KEYS, ...PHONE_SCREENS])

// A terminal id as the server issues it. Anything else in an agent hash is
// ignored rather than sent to the server.
const AGENT_ID = /^[A-Za-z0-9_-]{1,64}$/

/** The route a hash names, or null for an empty, unknown or malformed one. */
export function parseRoute(hash: string): Route | null {
  const path = hash.replace(/^#/, '').split('?')[0].replace(/^\/+|\/+$/g, '')
  if (TABS.has(path)) return { kind: 'tab', tab: path as ShellKey }
  const parts = path.split('/')
  if (parts.length === 2 && parts[0] === 'agent' && AGENT_ID.test(parts[1])) return { kind: 'agent', id: parts[1] }
  return null
}

export function routeHash(route: Route): string {
  return route.kind === 'tab' ? `#/${route.tab}` : `#/agent/${route.id}`
}

export function primaryFor(key: ShellKey): PrimaryKey {
  if (key === 'home' || key === 'agents') return 'overview'
  if (key === 'inbox' || key === 'new' || key === 'more') return key
  return 'more'
}
