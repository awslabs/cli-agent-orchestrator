import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent } from 'react'
import { X, Terminal as TermIcon } from 'lucide-react'
import { createXtermSession, type XtermSession } from './terminal/xtermSession'
import { useModalPresence } from './useModalPresence'
import { TerminalBar } from './mobile/TerminalBar'
import { keyboardOpen, useVisualViewport } from '../hooks/useVisualViewport'

interface TerminalViewProps {
  terminalId: string
  provider?: string
  agentProfile?: string | null
  onClose: () => void
}

// With a finger as the pointer the keyboard is a soft one, which covers the page:
// the view then fits the visible part and gets a typing bar. A desktop has neither.
const TOUCH = '(pointer: coarse)'
const HEADER_PX = 45

export function TerminalView({ terminalId, provider, agentProfile, onClose }: TerminalViewProps) {
  useModalPresence()
  const containerRef = useRef<HTMLDivElement>(null)
  const [touch] = useState(() => window.matchMedia?.(TOUCH).matches ?? false)
  const viewport = useVisualViewport()
  const [typingInTerminal, setTypingInTerminal] = useState(false)
  const [barGrowth, setBarGrowth] = useState(0)
  const [lost, setLost] = useState(false)
  const lostRef = useRef(false)
  const slotRef = useRef<HTMLDivElement>(null)
  const rootRef = useRef<HTMLDivElement>(null)
  const sessionRef = useRef<XtermSession | null>(null)
  const linger = useRef(0)

  const keyboard = touch && keyboardOpen(viewport)
  // A phone on its side with the keyboard open has room for a few lines only.
  const tight = keyboard && viewport.height < 320
  // What the terminal gets back when the keyboard closes.
  const takenPx = useRef(0)
  takenPx.current = keyboard ? window.innerHeight - viewport.height - (tight ? HEADER_PX : 0) + barGrowth : 0
  const hostHeight = useRef('')
  hostHeight.current = `max(calc(100% + ${barGrowth}px), 13rem)`

  useEffect(() => {
    const el = containerRef.current
    if (!el) return
    const session = touch
      ? createXtermSession(terminalId, undefined, 250, () => { lostRef.current = true; setLost(true) })
      : createXtermSession(terminalId)
    sessionRef.current = session
    lostRef.current = false
    setLost(false)
    el.appendChild(session.element)
    // Initial fit after layout settles
    const initialFit = requestAnimationFrame(() => session.fit())
    // On a phone this would open the keyboard before the user has read a line.
    if (!touch) session.focus()
    return () => {
      cancelAnimationFrame(initialFit)
      session.dispose(linger.current)
    }
  }, [terminalId, touch])

  // The page behind stays put on a phone (iOS scroll chaining).
  useEffect(() => {
    if (!touch) return
    const previous = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => { document.body.style.overflow = previous }
  }, [touch])

  // The agent's window keeps the last size it was told. So when the user leaves
  // with the keyboard open, by closing the view or the page or by switching to
  // another app, tell it the size without the keyboard first.
  useLayoutEffect(() => {
    const host = containerRef.current
    if (!touch || !host) return
    const giveBack = () => {
      if (!takenPx.current) return false
      // The view leaves out the home indicator's room only while the keyboard is open.
      host.style.height = `calc(${host.parentElement!.clientHeight + takenPx.current}px - env(safe-area-inset-bottom))`
      sessionRef.current?.fit()
      return true
    }
    let gaveBack = false
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') { gaveBack = giveBack(); return }
      if (!gaveBack) return
      host.style.height = hostHeight.current
      // The session sees no change if the user was back within a moment.
      setTimeout(() => sessionRef.current?.fit(), 250)
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      document.removeEventListener('visibilitychange', onVisibility)
      linger.current = giveBack() ? 500 : 0
    }
  }, [terminalId, touch])

  // On a phone this is a dialog over the page: the focus moves in, without
  // opening the keyboard, and goes back to the button that opened it.
  useEffect(() => {
    if (!touch) return
    const opener = document.activeElement
    rootRef.current?.focus({ preventScroll: true })
    return () => { if (opener instanceof HTMLButtonElement) opener.focus() }
  }, [touch])

  // Tab stays inside. It skips the terminal, where Tab goes to the agent and
  // would leave no way out; a tap still gets there.
  const onTab = (e: KeyboardEvent) => {
    if (e.key !== 'Tab' || e.defaultPrevented) return
    e.preventDefault()
    const stops = [...rootRef.current!.querySelectorAll<HTMLElement>('button, textarea:not(.xterm-helper-textarea)')]
    const at = stops.indexOf(document.activeElement as HTMLElement)
    stops[e.shiftKey ? (at <= 0 ? stops.length : at) - 1 : (at + 1) % stops.length].focus()
  }

  return (
    // The safe-area padding keeps the terminal out from under a phone's notch
    // and home indicator (the page sets viewport-fit=cover); it is 0 on desktop.
    <div
      ref={rootRef}
      {...(touch && { role: 'dialog', 'aria-modal': true, 'aria-label': 'Live terminal', tabIndex: -1, onKeyDown: onTab })}
      className={`fixed outline-hidden ${touch ? 'inset-x-0' : 'inset-0'} z-50 flex flex-col pt-[env(safe-area-inset-top)] pr-[env(safe-area-inset-right)] ${keyboard ? '' : 'pb-[env(safe-area-inset-bottom)]'} pl-[env(safe-area-inset-left)]`}
      style={{ background: '#0d1117', ...(touch && { top: `${viewport.offsetTop}px`, height: `${viewport.height}px` }) }}
    >
      {/* Header */}
      {!tight && <div className={`flex items-center justify-between bg-gray-900 border-b border-gray-700/50 shrink-0 ${touch ? 'pl-3' : 'px-4 py-2'}`}>
        <div className={`flex items-center gap-3 ${touch ? 'min-w-0 overflow-hidden whitespace-nowrap' : ''}`}>
          <TermIcon size={16} className="text-emerald-400" />
          <span className="text-sm font-mono text-gray-300">{terminalId}</span>
          {provider && <span className="text-xs text-gray-500 bg-gray-800 px-2 py-0.5 rounded-sm">{provider}</span>}
          {agentProfile && <span className="text-xs text-emerald-400 bg-emerald-900/30 px-2 py-0.5 rounded-sm">{agentProfile}</span>}
        </div>
        <div className="flex items-center gap-3">
          {!touch && <span className="text-[10px] text-gray-600">Click X to close</span>}
          <button
            onClick={onClose}
            className={`text-gray-500 hover:text-white transition-colors rounded-sm ${touch ? 'flex size-11 items-center justify-center' : 'p-1'}`}
            title="Close terminal"
          >
            <X size={18} />
          </button>
        </div>
      </div>}
      {/* Terminal — absolute positioning gives xterm.js real pixel dimensions to measure */}
      {touch ? (
        // The host's height is the agent's real window. It hangs from the bottom,
        // so what does not fit is cut off at the top and the last lines stay in
        // view. It ignores the growth of the bar below, so a longer draft never
        // resizes the agent, and it never goes under 12 rows.
        <div ref={slotRef} className="relative min-h-0 flex-1 overflow-clip"
          onFocus={() => setTypingInTerminal(true)} onBlur={() => setTypingInTerminal(false)}>
          <div ref={containerRef} data-testid="terminal-host"
            className="absolute inset-x-0 bottom-0 [&>div]:flex [&>div]:flex-col [&>div]:justify-end [&_.xterm]:shrink-0 [&_textarea]:text-base"
            style={{ height: hostHeight.current }} />
        </div>
      ) : (
        <div style={{ flex: 1, position: 'relative', overflow: 'hidden' }}>
          <div ref={containerRef} style={{ position: 'absolute', top: 0, left: 0, right: 0, bottom: 0 }} />
        </div>
      )}
      {touch && <TerminalBar key={terminalId} terminalId={terminalId} typingInTerminal={typingInTerminal} disconnected={lost} lost={lostRef}
        seen={() => slotRef.current!.clientHeight} maxFieldHeight={!tight ? 140 : viewport.height < 240 && window.innerWidth < 640 ? 44 : 68} onGrow={setBarGrowth} onClose={tight ? onClose : undefined} />}
    </div>
  )
}
