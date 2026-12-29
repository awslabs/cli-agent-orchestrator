import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Send, X } from 'lucide-react'
import { api, type ApiError } from '../../api'
import { OutboxLines } from './OutboxLines'
import { deliveryError, mayHaveArrived, sendDraft, useOutbox, writeDraft } from './outbox'

// The bar under the live terminal on a touch screen: the keys a phone keyboard
// lacks, and a normal text field with correction, dictation and a cursor.
//
// Both go through the server, not the terminal's socket. On tmux, a swipe leaves
// the pane in scroll mode, which swallows what the socket types; /input and /key
// leave that mode first. /input also pastes the text as one piece, presses Enter
// the way the agent's CLI needs it, and refuses if the agent waits for an answer.

// The two keys that stop something are together, far from Enter.
const KEYS: { label: string; name: string; key: string; commits?: boolean }[] = [
  { label: 'Esc', name: 'Escape', key: 'Escape', commits: true },
  { label: 'Ctrl C', name: 'Control C', key: 'C-c', commits: true },
  { label: 'Tab', name: 'Tab', key: 'Tab' },
  { label: '←', name: 'Left', key: 'Left' },
  { label: '↓', name: 'Down', key: 'Down' },
  { label: '↑', name: 'Up', key: 'Up' },
  { label: '→', name: 'Right', key: 'Right' },
  { label: 'Enter', name: 'Enter', key: 'Enter', commits: true },
]
const ONE_LINE = 44
const DROPPED = new Error('dropped')
const AMBER = 'bg-amber-950 px-3 py-2 text-sm text-amber-100'

/** What the agent is doing, to notice that it changed. Null if it can't be read. */
const agentState = (terminalId: string) =>
  api.getTerminal(terminalId).then(t => `${t.status}/${t.status_generation ?? ''}`, () => null)

interface TerminalBarProps {
  terminalId: string
  /** True while the terminal itself has the focus, so typing skips the field. */
  typingInTerminal: boolean
  /** True once the terminal's connection is gone. */
  disconnected: boolean
  maxFieldHeight: number
  /** By how many px the bar is now taller than with one line and no notice. */
  onGrow: (px: number) => void
  /** Set when the view has no room for its header: the bar then has the way out. */
  onClose?: () => void
}

export function TerminalBar({ terminalId, typingInTerminal, disconnected, maxFieldHeight, onGrow, onClose }: TerminalBarProps) {
  const { draft, sending, unsure, asking, answered, armed, arm } = useOutbox(terminalId)
  const fieldRef = useRef<HTMLTextAreaElement>(null)
  const linesRef = useRef<HTMLDivElement>(null)
  const [note, setNote] = useState<string | null>(null)
  const [mustWait, setMustWait] = useState('')
  const [keyOnItsWay, setKeyOnItsWay] = useState('')
  const keys = useRef({ queue: Promise.resolve(), waiting: 0, batch: 0, commit: '', before: Promise.resolve<string | null>(null) }).current

  // Leaving drops every key that still waits, and a text that waits behind one.
  useEffect(() => () => { keys.batch++ }, [keys])

  useEffect(() => { if (!sending && !keyOnItsWay) setMustWait('') }, [sending, keyOnItsWay])

  // After every render, because each line above the keys changes the height too.
  useLayoutEffect(() => {
    const field = fieldRef.current!
    field.style.height = 'auto'
    const height = Math.min(Math.max(field.scrollHeight + 2, ONE_LINE), maxFieldHeight) // 2: the border
    field.style.height = `${height}px`
    onGrow(height - ONE_LINE + linesRef.current!.offsetHeight)
  })

  // One key at a time, in the order tapped. Nothing queues behind a key that can
  // answer or stop something, and a key that had to wait is sent only if the
  // agent's state is still the one it was tapped for.
  const press = ({ name, label, key, commits }: (typeof KEYS)[number]) => {
    const ahead = sending ? 'your text' : keys.commit
    if (ahead) { setMustWait(`${label} must wait: ${ahead} is still being sent.`); return }
    setNote(null)
    const mine = keys.batch
    const first = keys.waiting++ === 0
    if (first) keys.before = agentState(terminalId)
    if (commits) keys.commit = label
    keys.queue = keys.queue.then(async () => {
      try {
        if (!first && mine === keys.batch) {
          const [before, now] = await Promise.all([keys.before, agentState(terminalId)])
          if (mine === keys.batch && (now === null || before !== now)) {
            keys.batch++
            setNote(`The agent moved on, so ${name} was not sent. Look, then tap again.`)
          }
        }
        if (mine !== keys.batch) return
        setKeyOnItsWay(name)
        await api.sendKey(terminalId, key)
        if (commits) answered()
      } catch (e) {
        keys.batch++
        setNote(deliveryError(e as ApiError))
      } finally {
        keys.waiting--
        if (commits) keys.commit = ''
        setKeyOnItsWay('')
      }
    })
  }

  const send = async () => {
    if (unsure && !armed) { arm(); return }
    setNote(null)
    const mine = keys.batch
    try {
      await sendDraft(terminalId, async message => {
        await keys.queue
        if (mine !== keys.batch) throw DROPPED
        await api.sendInput(terminalId, message, true)
      })
    } catch (e) {
      const err = e as ApiError
      if (err !== DROPPED && !mayHaveArrived(err) && err.kind !== 'terminal_waiting_for_answer') setNote(deliveryError(err))
    }
  }

  return (
    // A tap on a button must not take the focus: the phone would close its
    // keyboard. For the same reason Send is never `disabled`.
    <div className="shrink-0 border-t border-gray-700 bg-gray-900"
      onMouseDown={e => { if (e.target !== fieldRef.current) e.preventDefault() }}>
      <div ref={linesRef}>
        <OutboxLines sending={sending || keyOnItsWay} unsure={unsure} />
        {asking && <p role="alert" className={AMBER}>The agent is asking something, so your text was not sent. Answer with the keys, or tap the terminal and type.</p>}
        {mustWait && <p role="status" className={AMBER}>{mustWait}</p>}
        {note && <p role="alert" className={AMBER}>{note}</p>}
        {disconnected && <p role="alert" className={AMBER}>Connection lost. Close the terminal and open it again. Until then the agent keeps this window size.</p>}
        {typingInTerminal && <p role="status" className="px-3 py-1 text-sm text-emerald-300">Typing straight into the terminal</p>}
      </div>
      <div className="flex flex-col sm:flex-row sm:items-end">
        <div role="group" aria-label="Terminal keys" className="flex shrink-0 gap-px overflow-x-auto overscroll-x-contain bg-gray-950 sm:my-1 sm:ml-1">
          {KEYS.map(k => (
            <button key={k.key} type="button" aria-label={k.name} aria-disabled={Boolean(sending)} onClick={() => press(k)}
              className="min-h-11 min-w-11 flex-1 select-none touch-manipulation whitespace-nowrap bg-gray-800 text-sm font-medium text-gray-100 active:bg-emerald-700 aria-disabled:opacity-40 sm:flex-none">
              {k.label}
            </button>
          ))}
        </div>
        <div className="flex min-w-0 flex-1 items-end gap-1.5 px-1.5 py-1">
          <textarea
            ref={fieldRef}
            rows={1}
            aria-label="Message to the agent"
            value={draft}
            onChange={e => { setNote(null); writeDraft(terminalId, e.target.value) }}
            onKeyDown={e => {
              // Return makes a new line, as in the phone's own message apps.
              if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && !e.nativeEvent.isComposing) {
                e.preventDefault()
                void send()
              }
            }}
            autoCorrect="on"
            autoCapitalize="sentences"
            spellCheck
            enterKeyHint="enter"
            placeholder="Message the agent…"
            className="block min-w-0 flex-1 resize-none overscroll-contain rounded-lg border border-gray-600 bg-gray-950 px-3 py-[9px] text-base leading-6 text-gray-100 caret-emerald-400 placeholder-gray-400 focus:border-emerald-500 focus:outline-hidden"
          />
          <button type="button" aria-label={armed ? 'Send again' : 'Send'} aria-disabled={Boolean(sending) || !draft.trim()} onClick={() => void send()}
            className="flex min-h-11 min-w-11 touch-manipulation items-center justify-center rounded-lg bg-emerald-600 px-1 text-sm text-white active:bg-emerald-500 aria-disabled:opacity-40">
            {armed ? 'Send again' : <Send size={18} aria-hidden="true" />}
          </button>
          {onClose && (
            <button type="button" title="Close terminal" onClick={onClose} className="flex size-11 shrink-0 items-center justify-center text-gray-400">
              <X size={18} aria-hidden="true" />
            </button>
          )}
        </div>
      </div>
    </div>
  )
}
