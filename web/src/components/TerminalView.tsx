import { useEffect, useRef } from 'react'
import { X, Terminal as TermIcon } from 'lucide-react'
import { createXtermSession } from './terminal/xtermSession'
import { useModalPresence } from './useModalPresence'

interface TerminalViewProps {
  terminalId: string
  provider?: string
  agentProfile?: string | null
  displayName?: string | null
  onClose: () => void
}

export function TerminalView({ terminalId, provider, agentProfile, displayName, onClose }: TerminalViewProps) {
  useModalPresence()
  const containerRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const el = containerRef.current
    if (!el) return
    const session = createXtermSession(terminalId)
    el.appendChild(session.element)
    // Initial fit after layout settles
    const initialFit = requestAnimationFrame(() => session.fit())
    session.focus()
    return () => {
      cancelAnimationFrame(initialFit)
      session.dispose()
    }
  }, [terminalId])

  return (
    // The safe-area padding keeps the terminal out from under a phone's notch
    // and home indicator (the page sets viewport-fit=cover); it is 0 on desktop.
    <div
      className="fixed inset-0 z-50 flex flex-col pt-[env(safe-area-inset-top)] pr-[env(safe-area-inset-right)] pb-[env(safe-area-inset-bottom)] pl-[env(safe-area-inset-left)]"
      style={{ background: '#0d1117' }}
    >
      {/* Header */}
      <div className="flex items-center justify-between px-4 py-2 bg-gray-900 border-b border-gray-700/50 shrink-0">
        <div className="flex items-center gap-3">
          <TermIcon size={16} className="text-emerald-400" />
          {displayName && <span className="text-sm font-semibold text-white">{displayName}</span>}
          <span className="text-sm font-mono text-gray-300">{terminalId}</span>
          {provider && <span className="text-xs text-gray-500 bg-gray-800 px-2 py-0.5 rounded-sm">{provider}</span>}
          {agentProfile && <span className="text-xs text-emerald-400 bg-emerald-900/30 px-2 py-0.5 rounded-sm">{agentProfile}</span>}
        </div>
        <div className="flex items-center gap-3">
          <span className="text-[10px] text-gray-600">Click X to close</span>
          <button
            onClick={onClose}
            className="p-1 text-gray-500 hover:text-white transition-colors rounded-sm"
            title="Close terminal"
          >
            <X size={18} />
          </button>
        </div>
      </div>
      {/* Terminal — absolute positioning gives xterm.js real pixel dimensions to measure */}
      <div style={{ flex: 1, position: 'relative', overflow: 'hidden' }}>
        <div ref={containerRef} style={{ position: 'absolute', top: 0, left: 0, right: 0, bottom: 0 }} />
      </div>
    </div>
  )
}
