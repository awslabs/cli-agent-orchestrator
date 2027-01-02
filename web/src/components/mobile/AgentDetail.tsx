import { useEffect, useId, useRef, useState, type KeyboardEvent } from 'react'
import { ArrowLeft, Monitor } from 'lucide-react'
import { api, type ApiError, type LaunchFact, type LaunchIdentity, type Terminal } from '../../api'
import { usePoller } from '../../hooks/usePoller'
import { useVisualViewport } from '../../hooks/useVisualViewport'
import { parseServerTime } from '../../time'
import { StatusBadge } from '../StatusBadge'
import { TeamGraph, teamSize, useLineage } from '../team/TeamGraph'
import { TerminalView } from '../TerminalView'
import { LatestOutput } from './LatestOutput'
import { MessageBar } from './MessageBar'

// One agent, for reading and replying on a phone (`#/agent/<id>`): who it is
// and its status, its latest output as plain text, and a message or answer bar.
// The screen is sized to the visual viewport, so when the soft keyboard opens
// the screen shrinks with it: the bar sits on the keyboard and the last output
// lines stay visible above the bar. The Team tab draws who started the agent
// and whom it started (#1667).

export type AgentView = 'output' | 'team'
const VIEWS: readonly AgentView[] = ['output', 'team']

interface AgentDetailProps {
  terminalId: string
  onBack: () => void
  /** Opens another agent's screen from the Team graph, on its Team tab. */
  onOpenAgent?: (terminalId: string) => void
  /** The tab to open on. Following the graph from agent to agent stays on Team. */
  initialView?: AgentView
}

const providerRules = {
  native: 'Enforced by the provider',
  installed: 'Set when the agent was installed',
  advisory: 'Told to follow the list, not forced',
  provider_profile: 'Set by the provider profile',
  off: 'Provider does not apply this setting',
  unlimited: 'No tool limits requested',
  unknown: 'Unknown',
}

const launchParents = {
  none: 'no agent recorded',
  workflow_run: 'a workflow',
  flow: 'a flow',
  unknown: 'Unknown',
}

function toolSetting(values: string[] | undefined) {
  if (!values) return 'Unknown'
  return values.includes('*') ? 'all tools' : values.join(', ') || 'none'
}

function LaunchFacts({ terminal }: { terminal: Terminal }) {
  const facts = terminal.identity
  // undefined: CAO has no record. Not the text 'unknown', which can be a real name.
  function fact<K extends LaunchFact>(name: K) {
    if (!facts || facts.not_recorded.includes(name)) return undefined
    return facts[name] as Exclude<LaunchIdentity[K], 'unknown'>
  }
  const ownerName = fact('owner')?.name
  const owner = ownerName ? `${ownerName} (local account)` : 'Unknown'
  const parentLaunch = fact('parent_launch_uid') ?? 'Unknown'
  const parentName = facts?.parent === 'launch' ? fact('parent_launch_name') : undefined
  const parent = parentName ??
    (facts?.parent === 'launch' ? parentLaunch : launchParents[facts?.parent ?? 'unknown'])
  const state = fact('last_confirmed_state')
  const confirmed = state === 'started' ? 'Started' : state === 'launch_failed' ? 'Startup failed' : 'Unknown'
  const when = fact('last_confirmed_at')
  const toolNote = facts?.provider_rule === 'installed' ? ' (the installed agent decides)' : ''
  const fields = [
    ['Launch', terminal.launch_uid || 'Unknown'],
    ['Owner', owner],
    ['Started by', parent],
    ...(parentName !== undefined ? [['Parent launch', parentLaunch]] : []),
    ['Placement', `${fact('host') ?? 'Unknown'} / ${fact('backend') ?? 'Unknown'}`],
    ['Tools requested at launch', toolSetting(fact('configured_tools')) + toolNote],
    ['Tools it may pass on to other agents', toolSetting(fact('delegation_ceiling'))],
    ['Provider tool rules', providerRules[facts?.provider_rule ?? 'unknown']],
    ['Tool checks', facts?.cao_enforcement === 'off' ? "CAO doesn't check each tool call" : 'Unknown'],
    ['Agent process', 'not checked'],
  ]
  return (
    <details className="shrink-0 border-b border-gray-700 bg-gray-900 px-4 py-2 text-gray-100">
      <summary className="mx-auto max-w-5xl cursor-pointer font-semibold">
        <span className="inline-block max-w-[94%] truncate align-middle" title={owner}>
          Identity <span className="font-normal text-gray-400">· Owner: {owner}</span>
        </span>
      </summary>
      <dl className="mx-auto mt-2 grid max-h-[40dvh] max-w-5xl grid-cols-2 gap-x-4 gap-y-2 overflow-y-auto pb-1 text-sm md:grid-cols-4">
        {fields.map(([label, value]) => (
          <div key={label} className="min-w-0">
            <dt className="text-xs text-gray-400">{label}</dt>
            <dd className="wrap-anywhere">{value}</dd>
          </div>
        ))}
        <div className="col-span-2">
          <dt className="text-xs text-gray-400">Last confirmed</dt>
          <dd>{confirmed}{when && <> · <time dateTime={when}>{parseServerTime(when).toLocaleString([], { dateStyle: 'medium', timeStyle: 'medium' })}</time></>}{state && !when && ' · time unknown'}</dd>
        </div>
      </dl>
    </details>
  )
}

export function AgentDetail({ terminalId, onBack, onOpenAgent, initialView = 'output' }: AgentDetailProps) {
  const viewport = useVisualViewport()
  const [terminal, setTerminal] = useState<Terminal | null>(null)
  const [gone, setGone] = useState(false)
  const [sentCount, setSentCount] = useState(0)
  const [live, setLive] = useState(false)
  const [view, setView] = useState<AgentView>(initialView)
  const team = useLineage(terminalId, view === 'team' && !gone)
  const size = teamSize(team.lineage)
  const uid = useId()
  const tabRefs = useRef<Partial<Record<AgentView, HTMLButtonElement | null>>>({})
  // Arrow keys, Home and End move between the tabs, as in the step console.
  const onTabKey = (event: KeyboardEvent) => {
    const index = VIEWS.indexOf(view)
    let next: number | null = null
    if (event.key === 'ArrowRight') next = (index + 1) % VIEWS.length
    else if (event.key === 'ArrowLeft') next = (index - 1 + VIEWS.length) % VIEWS.length
    else if (event.key === 'Home') next = 0
    else if (event.key === 'End') next = VIEWS.length - 1
    if (next === null) return
    event.preventDefault()
    setView(VIEWS[next])
    tabRefs.current[VIEWS[next]]?.focus()
  }

  const poller = usePoller(async () => {
    try {
      setTerminal(await api.getTerminal(terminalId))
      setGone(false)
    } catch (e) {
      if ([401, 403].includes((e as ApiError).status ?? 0)) setTerminal(null)
      if ([404, 422].includes((e as ApiError).status ?? 0)) { setGone(true); return }
      throw e
    }
  }, 5000, { enabled: !gone })

  // The page behind stays put while this screen is open (iOS scroll chaining).
  useEffect(() => {
    const previous = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => { document.body.style.overflow = previous }
  }, [])

  // With the keyboard open and under 480 px left (a phone in landscape, or a
  // small one in portrait) every row counts: drop the subtitle and the
  // output's own controls. A short screen with the keyboard closed keeps them.
  const keyboardOpen = viewport.height < window.innerHeight - 100
  const compact = keyboardOpen && viewport.height < 480
  const status = (terminal?.status || '').toLowerCase()
  const name = terminal?.agent_profile || terminal?.name || terminalId
  const onSent = () => {
    setSentCount(n => n + 1)
    poller.refresh()
  }

  return (
    <section
      role="region"
      aria-label={`Agent ${name}`}
      className="fixed inset-x-0 z-[45] flex flex-col bg-[#0f0f14] pl-[env(safe-area-inset-left)] pr-[env(safe-area-inset-right)] text-gray-200"
      style={{ top: `${viewport.offsetTop}px`, height: `${viewport.height}px` }}
    >
      <header className="flex shrink-0 items-center gap-2 border-b border-gray-800 bg-gray-900 px-2 pt-[env(safe-area-inset-top)]">
        <button type="button" aria-label="Back" onClick={onBack}
          className="flex min-h-11 min-w-11 items-center justify-center rounded-lg text-gray-300 active:bg-gray-800">
          <ArrowLeft size={22} aria-hidden="true" />
        </button>
        <div className="min-w-0 flex-1 py-1.5">
          <div className="flex min-w-0 items-center gap-2">
            <h2 className="truncate text-lg font-semibold text-white">{name}</h2>
            {terminal?.ephemeral === true && <span className="text-[10px] text-amber-300">ephemeral</span>}
            {terminal && <StatusBadge status={terminal.status} />}
          </div>
          {terminal && !compact && (
            <p className="truncate text-sm text-gray-500">
              {terminal.session_name} · {terminal.provider} · <span className="font-mono">{terminal.id}</span>
            </p>
          )}
        </div>
        {!gone && (
          <button type="button" aria-label="Live terminal" onClick={() => setLive(true)}
            className="flex min-h-11 min-w-11 shrink-0 items-center justify-center gap-1.5 rounded-lg px-2 text-sm text-gray-300 active:bg-gray-800">
            <Monitor size={18} aria-hidden="true" />
            <span className="max-sm:sr-only">Live terminal</span>
          </button>
        )}
      </header>

      {gone ? (
        <div className="flex flex-1 flex-col items-center justify-center gap-4 p-6 text-center">
          <p className="text-base text-gray-300">Agent not found or no longer running. Go Home to choose an agent.</p>
          <button type="button" onClick={onBack} className="min-h-11 rounded-lg bg-gray-800 px-4 text-base text-gray-100">Back</button>
        </div>
      ) : (
        <>
          {terminal && !compact && <LaunchFacts terminal={terminal} />}
          {!compact && (
            <div role="tablist" aria-label="Agent view" className="flex shrink-0 gap-1 border-b border-gray-800 px-2 py-2">
              {VIEWS.map(key => (
                <button key={key} ref={el => { tabRefs.current[key] = el }} type="button" role="tab"
                  id={`${uid}-tab-${key}`} aria-selected={view === key} aria-controls={`${uid}-panel`}
                  tabIndex={view === key ? 0 : -1} onClick={() => setView(key)} onKeyDown={onTabKey}
                  className={`min-h-9 flex-1 rounded-lg text-sm ${view === key ? 'bg-gray-800 text-white' : 'text-gray-400 active:bg-gray-800'}`}>
                  {key === 'output' ? 'Output' : size > 0 ? `Team · ${size}` : 'Team'}
                </button>
              ))}
            </div>
          )}
          <div className="flex min-h-0 flex-1 flex-col" {...(compact ? {} : {
            role: 'tabpanel', id: `${uid}-panel`, 'aria-labelledby': `${uid}-tab-${view}`,
          })}>
            {view === 'team' && !compact ? (
              <TeamGraph state={team} onOpenAgent={onOpenAgent} />
            ) : (
              <>
                <LatestOutput terminalId={terminalId} busy={status === 'processing'} refreshToken={sentCount} compact={compact} />
                <MessageBar terminalId={terminalId} waiting={status === 'waiting_user_answer'}
                  statusGeneration={terminal?.status_generation} statusReadAt={poller.lastUpdated}
                  statusReadStartedAt={poller.lastStarted} onSent={onSent} onWaiting={() => poller.refresh()}
                  onOpenLiveTerminal={() => setLive(true)} />
              </>
            )}
          </div>
        </>
      )}

      {live && (
        <TerminalView
          terminalId={terminalId}
          provider={terminal?.provider}
          agentProfile={terminal?.agent_profile}
          onClose={() => setLive(false)}
        />
      )}
    </section>
  )
}
