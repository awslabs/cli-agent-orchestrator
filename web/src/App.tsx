import { useEffect, useRef, useState, Suspense } from 'react'
import { api, type ApiError } from './api'
import { useStore } from './store'
import { ErrorBoundary } from './components/ErrorBoundary'
import { DashboardHome } from './components/DashboardHome'
import { AgentPanel } from './components/AgentPanel'
import { FlowsPanel } from './components/FlowsPanel'
import { MemoryPanel } from './components/MemoryPanel'
import { ProfilesPanel } from './components/ProfilesPanel'
import { SettingsPanel } from './components/SettingsPanel'
import { WorkflowsPanel } from './components/WorkflowsPanel'
import { PluginsPanel } from './components/PluginsPanel'
import { WorkspacePanel } from './components/WorkspacePanel'
import { TasksPanel } from './components/TasksPanel'
import { PLUGINS_TAB_ENABLED } from './featureFlags'
import { CaoMark } from './components/CaoMark'
import { AgentDetail, type AgentView } from './components/mobile/AgentDetail'
import { BottomBar } from './components/mobile/BottomBar'
import { MoreScreen, type MoreItem } from './components/mobile/MoreScreen'
import { InboxScreen } from './components/mobile/InboxScreen'
import { usePoller } from './hooks/usePoller'
import { parseRoute, primaryFor, routeHash, type ShellKey, type TabKey } from './router'
import { Bot, Home, Clock, Settings, Brain, Workflow, Puzzle, PanelsTopLeft, CheckCircle, XCircle, Info, Wifi, WifiOff, Package, ListChecks } from 'lucide-react'

// Kept in step with <title> in web/index.html, which shows before the app loads.
const APP_TITLE = 'CLI Agent Orchestrator'


// Profiles sits between Home and Agents (#510): browsing/authoring profiles
// precedes launching agents, and AgentPanel stays the launch picker. This was
// a one-time Alt+N renumbering of the tabs after it; Workflows + Memory remain
// appended last (Memory is conditional, so keeping it last stops the numbering
// of the always-visible tabs shifting with the memory backend's status).
//
// Plugins is appended after them, always. Alt+N numbers the VISIBLE tabs in
// array order, so inserting anywhere but the end renumbers every shortcut after
// the insertion point — which is why Memory, then Workflows, then Plugins each
// went last rather than into a "logical" slot. (Agent Plugins, not the
// event-plugin system — see docs/agent-plugins.md.)
const TABS: { key: TabKey; label: string; icon: React.ReactNode }[] = [
  { key: 'home', label: 'Home', icon: <Home size={16} /> },
  { key: 'profiles', label: 'Profiles', icon: <Package size={16} /> },
  { key: 'agents', label: 'Agents', icon: <Bot size={16} /> },
  { key: 'flows', label: 'Flows', icon: <Clock size={16} /> },
  { key: 'settings', label: 'Settings', icon: <Settings size={16} /> },
  { key: 'memory', label: 'Memory', icon: <Brain size={16} /> },
  { key: 'workflows', label: 'Workflows', icon: <Workflow size={16} /> },
  { key: 'plugins', label: 'Plugins', icon: <Puzzle size={16} /> },
  // Appended last so the Alt+N numbers of the existing tabs do not shift.
  { key: 'workspace', label: 'Workspace', icon: <PanelsTopLeft size={16} /> },
  { key: 'tasks', label: 'Tasks', icon: <ListChecks size={16} /> },
]

const SCREEN_TITLE: Record<ShellKey, string> = {
  home: 'Agents', profiles: 'Profiles', agents: 'Sessions', flows: 'Flows', settings: 'Settings',
  memory: 'Memory', workflows: 'Workflows', plugins: 'Plugins', workspace: 'Workspace', tasks: 'Tasks',
  inbox: 'Inbox', more: 'More', new: 'New agent',
}
const MORE_DESCRIPTION: Partial<Record<TabKey, string>> = {
  profiles: 'Browse, install and author agent profiles', agents: 'Spawn agents and manage sessions',
  flows: 'Scheduled flows', settings: 'Agent folders and server access', memory: 'Stored memories',
  workflows: 'Workflows and their runs', plugins: 'Agent plugins',
  workspace: 'Terminals side by side; best on a larger screen',
  tasks: 'What waits for you, and what is going on',
}

// What a hash shows (see router.ts): a tab, and maybe one agent's screen on top
// of it. An unknown hash, or the hash of a gated tab (Plugins behind its build
// flag), shows Home.
// An agent screen this page opened has its own history entry, marked here, so the
// screen's Back can pop it instead of adding one. The mark rides with the entry:
// after a chain of agents opened from the Team graph, or the browser's own Back
// and Forward, each entry still says whether this page pushed it. An entry the page
// did not push (a typed or reloaded agent hash) has no mark, and Back stays in the app.
const OPENED_HERE = 'caoOpenedHere'
function markOpenedHere() {
  window.history.replaceState({ [OPENED_HERE]: true }, '')
}
function openedHere(): boolean {
  const state: unknown = window.history.state
  return typeof state === 'object' && state !== null && (state as Record<string, unknown>)[OPENED_HERE] === true
}

function screenFromHash(hash: string): { tab: ShellKey | null; agentId: string | null } {
  const route = parseRoute(hash)
  if (!route) return { tab: 'home', agentId: null }
  if (route.kind === 'agent') return { tab: null, agentId: route.id }
  if (route.tab === 'plugins' && !PLUGINS_TAB_ENABLED) return { tab: 'home', agentId: null }
  return { tab: route.tab, agentId: null }
}

function Snackbar() {
  const { snackbar, hideSnackbar } = useStore()

  useEffect(() => {
    if (snackbar) {
      const timer = setTimeout(hideSnackbar, 3000)
      return () => clearTimeout(timer)
    }
  }, [snackbar, hideSnackbar])

  if (!snackbar) return null

  const colors = {
    success: 'bg-emerald-600 border-emerald-500',
    error: 'bg-red-600 border-red-500',
    info: 'bg-blue-600 border-blue-500',
  }
  const icons = {
    success: <CheckCircle size={18} />,
    error: <XCircle size={18} />,
    info: <Info size={18} />,
  }

  return (
    <div role="alert" className={`fixed bottom-4 right-4 z-50 px-4 py-3 rounded-lg border shadow-lg flex items-center gap-2 text-white max-lg:left-3 max-lg:right-3 max-lg:bottom-[calc(4.5rem+env(safe-area-inset-bottom))] ${colors[snackbar.type]}`}>
      {icons[snackbar.type]}
      <span className="text-sm whitespace-pre-line">{snackbar.message}</span>
    </div>
  )
}

export default function App() {
  const [desktop, setDesktop] = useState(() => window.matchMedia?.('(min-width: 1024px)').matches ?? false)
  useEffect(() => {
    const media = window.matchMedia?.('(min-width: 1024px)')
    if (!media) return
    const onChange = () => setDesktop(media.matches)
    media.addEventListener('change', onChange)
    return () => media.removeEventListener('change', onChange)
  }, [])
  // The screen lives in the URL hash, so a reload, Back, or Safari discarding
  // a background tab returns to it. An agent hash opens over Home.
  const [tab, setTab] = useState<ShellKey>(() => screenFromHash(window.location.hash).tab ?? 'home')
  const [agentId, setAgentId] = useState<string | null>(() => screenFromHash(window.location.hash).agentId)
  const tabRef = useRef(tab)
  tabRef.current = tab
  const openedSpawnHere = useRef(false)

  // The ONLY way any surface changes tabs. Refuses while an in-flight
  // interaction (an authoring modal's save) holds the navigation lock:
  // switching tabs unmounts the panel and its modal, so a deferred
  // validation/write rejection would land on an unmounted component and the
  // unsaved draft would be unrecoverable (#692 review round 7). Reads the
  // lock through getState() so the keydown listener never closes over a
  // stale value.
  const requestTabChange = (t: ShellKey) => {
    if (useStore.getState().navLockCount > 0) return
    openedSpawnHere.current = t === 'new' && tabRef.current !== 'new'
    setTab(t)
    setAgentId(null)
    if (window.location.hash !== routeHash({ kind: 'tab', tab: t })) window.location.hash = routeHash({ kind: 'tab', tab: t })
  }

  // The agent screen covers the tab's content without unmounting Home, so
  // filters, drafts, and expanded sessions survive Back.
  // Opening from a list starts on Output; following the Team graph stays on Team,
  // and so does Back along that path.
  const [agentView, setAgentView] = useState<AgentView>('output')
  const openAgent = (id: string, view: AgentView = 'output') => {
    if (useStore.getState().navLockCount > 0) return
    setAgentView(view)
    setAgentId(id)
    const before = window.location.hash
    window.location.hash = routeHash({ kind: 'agent', id })
    if (window.location.hash !== before) markOpenedHere()
  }

  const closeAgent = () => {
    if (openedHere()) {
      window.history.back()
      return
    }
    setAgentId(null)
    window.history.replaceState(null, '', routeHash({ kind: 'tab', tab: tabRef.current }))
  }
  // Default false (fail-closed): a dead backend hides the tab rather than showing a broken panel
  const [memoryEnabled, setMemoryEnabled] = useState(false)
  const [memoryKnown, setMemoryKnown] = useState(false)
  // The backlog is off by default. A refused read still shows the tab: the page then says why.
  const [tasksEnabled, setTasksEnabled] = useState(false)
  const { sessions, connected, fetchSessions } = useStore()
  // Subscribed (not just read via getState) so the tab strip re-renders
  // and visibly reflects the refusal while a save owns navigation --
  // matching the modal's own disabled Close/Cancel/mode-tab affordances
  // rather than silently ignoring clicks.
  const navLocked = useStore(s => s.navLockCount > 0)
  const modalOpen = useStore(s => s.modalCount > 0)

  // Three independent gates, all fail-closed. Memory and Tasks are runtime capability
  // checks; Plugins is the build-time graduation gate (#1393) and mirrors
  // `hidden=True` on the Click group and `Policy::Hidden` on the TUI rows.
  const fullBleed = tab === 'workspace'

  const visibleTabs = TABS.filter(
    t => (t.key !== 'memory' || memoryEnabled) && (t.key !== 'plugins' || PLUGINS_TAB_ENABLED) && (t.key !== 'tasks' || tasksEnabled)
  )
  const moreItems: MoreItem[] = visibleTabs.filter(t => t.key !== 'home').map(t => ({
    key: t.key, label: t.key === 'agents' ? 'Sessions' : t.label,
    description: MORE_DESCRIPTION[t.key], icon: t.icon,
  }))
  // Tasks leads the phone list: it is what a phone user looks for. The tab strip keeps it last.
  moreItems.sort((a, b) => Number(b.key === 'tasks') - Number(a.key === 'tasks'))
  const desktopPhoneRoute = desktop && (tab === 'inbox' || tab === 'more')
  const stripTab = tab === 'new' ? 'agents' : desktopPhoneRoute ? 'home' : tab

  // The operator's name for this server (CAO_INSTANCE_LABEL via GET /health). A
  // local server and a cluster supervisor serve the same build, so without it two
  // open UIs look identical. Read once; an older server or a failed read shows none.
  const [instanceLabel, setInstanceLabel] = useState<string | null>(null)
  useEffect(() => {
    let cancelled = false
    api.getHealth()
      .then(h => {
        const label = typeof h?.instance_label === 'string' ? h.instance_label.trim() : ''
        if (!cancelled) setInstanceLabel(label || null)
      })
      .catch(() => {})
    return () => { cancelled = true }
  }, [])
  useEffect(() => {
    // Keep the Workspace tab's "(N) " attention prefix, which it adds only when its
    // flag count changes: a /health that answers late must not wipe it.
    const prefix = document.title.match(/^\(\d+\)\s*/)?.[0] ?? ''
    document.title = prefix + (instanceLabel ? `${instanceLabel} · ${APP_TITLE}` : APP_TITLE)
  }, [instanceLabel])

  // The session list refreshes every 10 s while the page is visible, and at
  // once when it comes back; a hidden tab makes no requests for it.
  usePoller(fetchSessions, 10000)

  useEffect(() => {
    api.getMemoryStatus()
      .then(s => setMemoryEnabled(s.enabled))
      .catch(() => {})
      .finally(() => setMemoryKnown(true))
    api.getBacklogStatus()
      .then(s => setTasksEnabled(typeof s?.mode === 'string'))
      .catch(e => setTasksEnabled([401, 403].includes((e as ApiError).status ?? 0)))
  }, [])

  // Back, forward and edited hashes follow the same rules as a tab click: a
  // tab change is refused while the nav lock is held, and the current route
  // goes back in the address bar. An agent screen opens over the current tab.
  useEffect(() => {
    const onHash = () => {
      const next = screenFromHash(window.location.hash)
      if (next.agentId) {
        if (useStore.getState().navLockCount > 0) {
          window.history.replaceState(null, '', routeHash({ kind: 'tab', tab: tabRef.current }))
          return
        }
        setAgentId(next.agentId)
        return
      }
      const nextTab = next.tab ?? 'home'
      if (nextTab !== tabRef.current && useStore.getState().navLockCount > 0) {
        window.history.replaceState(null, '', routeHash({ kind: 'tab', tab: tabRef.current }))
        return
      }
      setAgentId(null)
      if (nextTab !== 'new') openedSpawnHere.current = false
      setTab(nextTab)
    }
    window.addEventListener('hashchange', onHash)
    return () => window.removeEventListener('hashchange', onHash)
  }, [])

  // A Memory hash waits for the memory status; if memory is off, go Home.
  useEffect(() => {
    if (tab === 'memory' && memoryKnown && !memoryEnabled) setTab('home')
  }, [tab, memoryKnown, memoryEnabled])

  // The nav lock stops IN-APP navigation from unmounting an in-flight
  // save, but browser chrome (reload, tab close) bypasses it entirely --
  // the same draft-loss path one level up. While the lock is held, ask
  // the browser to confirm leaving.
  useEffect(() => {
    if (!navLocked) return
    const handler = (e: BeforeUnloadEvent) => { e.preventDefault() }
    window.addEventListener('beforeunload', handler)
    return () => window.removeEventListener('beforeunload', handler)
  }, [navLocked])

  // Keyboard shortcuts: Alt+1-N over the visible tabs
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.altKey && e.key >= '1' && e.key <= String(visibleTabs.length)) {
        e.preventDefault()
        requestTabChange(visibleTabs[parseInt(e.key) - 1].key)
      }
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [memoryEnabled, tasksEnabled])

  return (
    <div className={`bg-[#0f0f14] text-gray-200 ${fullBleed ? 'h-screen max-lg:h-dvh flex flex-col overflow-hidden' : 'min-h-screen'}`}>
      {/* Header */}
      <header className="border-b border-gray-800 bg-gray-900/80 backdrop-blur-xs sticky top-0 z-40 pt-[env(safe-area-inset-top)]">
        <div className="max-w-7xl mx-auto px-6 py-3 flex items-center justify-between max-lg:gap-3 max-lg:py-2 max-lg:pl-[max(0.75rem,env(safe-area-inset-left))] max-lg:pr-[max(0.75rem,env(safe-area-inset-right))]">
          {/* min-w-0 only with a label, so a long one truncates on a narrow window
              instead of pushing Live/Offline off screen; the logo keeps its size.
              Without a label, nothing changes. */}
          <div className={`flex items-center gap-3 ${instanceLabel ? 'min-w-0 [&>svg]:shrink-0' : ''}`}>
            <CaoMark size={32} />
            <h1 className="text-lg font-bold text-white max-lg:hidden">{APP_TITLE}</h1>
            <h1 className="lg:hidden min-w-0 truncate text-lg font-bold text-white" data-testid="screen-title">{agentId ? 'Agent' : SCREEN_TITLE[tab]}</h1>
            {instanceLabel && (
              <span
                className="min-w-0 max-w-xs truncate rounded-md border border-amber-400/70 bg-amber-500/15 px-2.5 text-lg font-bold text-amber-300"
                title={instanceLabel}
                data-testid="instance-label"
              >
                {instanceLabel}
              </span>
            )}
          </div>
          <div className="flex items-center gap-4">
            <span className="text-xs text-gray-500 max-sm:hidden">{sessions.length} session{sessions.length !== 1 ? 's' : ''}</span>
            <div className="flex items-center gap-1.5" title={connected ? 'Connected' : 'Disconnected'}>
              {connected ? (
                <Wifi size={14} className="text-emerald-400" />
              ) : (
                <WifiOff size={14} className="text-red-400" />
              )}
              <span className={`text-xs ${connected ? 'text-emerald-400' : 'text-red-400'}`}>
                {connected ? 'Live' : 'Offline'}
              </span>
            </div>
          </div>
        </div>
      </header>

      {/* Tab Bar */}
      <div className="border-b border-gray-800 max-lg:hidden">
        <div className="max-w-7xl mx-auto px-6">
          <nav className="flex gap-1 py-2" role="tablist">
            {visibleTabs.map((t, i) => (
              <button
                key={t.key}
                role="tab"
                aria-selected={stripTab === t.key}
                aria-disabled={navLocked && stripTab !== t.key}
                onClick={() => requestTabChange(t.key)}
                className={`px-4 py-2 rounded-lg text-sm font-medium transition-all duration-200 flex items-center gap-2 ${
                  stripTab === t.key
                    ? 'bg-linear-to-r from-emerald-600 to-emerald-500 text-white shadow-lg shadow-emerald-500/20'
                    : navLocked
                      ? 'text-gray-600 cursor-not-allowed'
                      : 'text-gray-400 hover:text-white hover:bg-gray-800/50'
                }`}
                title={navLocked && stripTab !== t.key ? 'Finish or cancel the in-flight save first' : `Alt+${i + 1}`}
              >
                {t.icon}
                {t.label}
                {t.key === 'agents' && sessions.length > 0 && (
                  <span className={`px-1.5 py-0.5 text-xs rounded-full ${stripTab === t.key ? 'bg-white/20' : 'bg-gray-700'}`}>
                    {sessions.length}
                  </span>
                )}
              </button>
            ))}
          </nav>
        </div>
      </div>

      {/* Content */}
      {/* The Workspace fills the viewport below the tab bar: its terminals size
          to their panes, so it cannot live in the centred, scrolling column. */}
      <main className={fullBleed
        ? 'flex-1 min-h-0 w-full px-4 py-3 max-lg:px-2 max-lg:pb-[calc(4rem+env(safe-area-inset-bottom))]'
        : 'max-w-7xl mx-auto px-6 py-6 max-lg:py-4 max-lg:pl-[max(0.75rem,env(safe-area-inset-left))] max-lg:pr-[max(0.75rem,env(safe-area-inset-right))] max-lg:pb-[calc(5rem+env(safe-area-inset-bottom))]'}>
        <ErrorBoundary>
          <Suspense fallback={<div className="text-gray-500 text-sm py-12 text-center">Loading...</div>}>
            {(tab === 'home' || desktopPhoneRoute) && <div hidden={Boolean(agentId)}><DashboardHome onNavigate={(t) => requestTabChange(t as TabKey)} onOpenAgent={openAgent} suspended={Boolean(agentId)} /></div>}
            {!agentId && <>
            {tab === 'profiles' && <ProfilesPanel />}
            {(tab === 'agents' || tab === 'new') && <AgentPanel openSpawn={tab === 'new'} onSpawnClose={() => {
              if (tabRef.current !== 'new') return
              if (openedSpawnHere.current) {
                openedSpawnHere.current = false
                window.history.back()
              } else {
                setTab('agents')
                window.history.replaceState(null, '', routeHash({ kind: 'tab', tab: 'agents' }))
              }
            }} />}
            {tab === 'flows' && <FlowsPanel />}
            {tab === 'settings' && <SettingsPanel />}
            {tab === 'memory' && memoryEnabled && <MemoryPanel />}
            {tab === 'workflows' && <WorkflowsPanel />}
            {tab === 'plugins' && PLUGINS_TAB_ENABLED && <PluginsPanel />}
            {tab === 'workspace' && <WorkspacePanel />}
            {tab === 'tasks' && <TasksPanel onOpenAgent={openAgent} />}
            {tab === 'inbox' && !desktopPhoneRoute && <InboxScreen onOpenAgent={openAgent} />}
            {tab === 'more' && !desktopPhoneRoute && <MoreScreen items={moreItems} locked={navLocked} onNavigate={requestTabChange} />}
            </>}
          </Suspense>
        </ErrorBoundary>
      </main>

      {agentId && (
        <AgentDetail key={agentId} terminalId={agentId} onBack={closeAgent}
          onOpenAgent={id => openAgent(id, 'team')} initialView={agentView} />
      )}

      <div inert={Boolean(agentId) || tab === 'new' || modalOpen}>
        <BottomBar active={primaryFor(tab)} locked={navLocked} onNavigate={requestTabChange} />
      </div>

      <Snackbar />
    </div>
  )
}
