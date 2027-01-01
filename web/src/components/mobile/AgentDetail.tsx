import { useEffect, useState } from 'react'
import { ArrowLeft, Monitor } from 'lucide-react'
import { api, type ApiError, type Terminal } from '../../api'
import { usePoller } from '../../hooks/usePoller'
import { useVisualViewport } from '../../hooks/useVisualViewport'
import { StatusBadge } from '../StatusBadge'
import { TerminalView } from '../TerminalView'
import { LatestOutput } from './LatestOutput'
import { MessageBar } from './MessageBar'

// One agent, for reading and replying on a phone (`#/agent/<id>`): who it is
// and its status, its latest output as plain text, and a message or answer bar.
// The screen is sized to the visual viewport, so when the soft keyboard opens
// the screen shrinks with it: the bar sits on the keyboard and the last output
// lines stay visible above the bar.

interface AgentDetailProps {
  terminalId: string
  onBack: () => void
}

export function AgentDetail({ terminalId, onBack }: AgentDetailProps) {
  const viewport = useVisualViewport()
  const [terminal, setTerminal] = useState<Terminal | null>(null)
  const [gone, setGone] = useState(false)
  const [sentCount, setSentCount] = useState(0)
  const [live, setLive] = useState(false)

  const poller = usePoller(async () => {
    try {
      setTerminal(await api.getTerminal(terminalId))
      setGone(false)
    } catch (e) {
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
          {terminal?.history_unavailable && <p className="text-xs text-amber-300">{terminal.history_unavailable}</p>}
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
          <LatestOutput terminalId={terminalId} busy={status === 'processing'} refreshToken={sentCount} compact={compact} />
          <MessageBar terminalId={terminalId} waiting={status === 'waiting_user_answer'}
            statusGeneration={terminal?.status_generation} statusReadAt={poller.lastUpdated}
            statusReadStartedAt={poller.lastStarted} onSent={onSent} onWaiting={() => poller.refresh()}
            onOpenLiveTerminal={() => setLive(true)} />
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
