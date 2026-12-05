import { useEffect, useRef, useState } from 'react'
import { Send } from 'lucide-react'
import { api, errorDetailText, type ApiError } from '../../api'

// The bar under an agent's output: type a message and send it. While the agent
// waits for an answer (status WAITING_USER_ANSWER), it becomes an answer bar
// with quick replies: only server-approved choices use the /answer route,
// and keys a phone keyboard lacks (Enter, Esc, arrows) use the guarded route too.
//
// The field is 16 px so iOS does not zoom on focus, every control is at least
// 44 px, and an unsent draft is kept per agent for the browser session.

export const draftKey = (terminalId: string) => `cao.draft.${terminalId}`

function readDraft(terminalId: string): string {
  try { return sessionStorage.getItem(draftKey(terminalId)) ?? '' } catch { return '' }
}

function writeDraft(terminalId: string, text: string) {
  try {
    if (text) sessionStorage.setItem(draftKey(terminalId), text)
    else sessionStorage.removeItem(draftKey(terminalId))
  } catch { /* private mode: the draft lives only in memory */ }
}

// Text answers, as the label shown and the text sent.
const ANSWERS: { label: string; name: string; text: string }[] = [
  { label: '1', name: 'Answer 1', text: '1' },
  { label: '2', name: 'Answer 2', text: '2' },
  { label: '3', name: 'Answer 3', text: '3' },
  { label: '4', name: 'Answer 4', text: '4' },
  { label: 'y', name: 'Answer y', text: 'y' },
  { label: 'n', name: 'Answer n', text: 'n' },
  { label: 'p', name: 'Answer p', text: 'p' },
  { label: 'Approve once', name: 'Approve once', text: 'o' },
]

// Keys, as tmux key names (the /key route's allowlist).
const KEYS: { label: string; name: string; key: string }[] = [
  { label: 'Enter', name: 'Press Enter', key: 'Enter' },
  { label: 'Esc', name: 'Press Esc', key: 'Escape' },
  { label: '↑', name: 'Press Up', key: 'Up' },
  { label: '↓', name: 'Press Down', key: 'Down' },
]

const CHIP = 'shrink-0 min-h-11 min-w-11 rounded-lg bg-gray-800 px-3 text-base font-medium text-gray-100 active:bg-gray-700 disabled:opacity-50'

interface MessageBarProps {
  terminalId: string
  /** True while the agent waits for an answer: offer quick replies. */
  waiting: boolean
  statusGeneration?: number | null
  /** Called after anything was delivered. */
  onSent?: () => void
  onWaiting?: () => void
}

export function MessageBar({ terminalId, waiting, statusGeneration, onSent, onWaiting }: MessageBarProps) {
  const [text, setText] = useState(() => readDraft(terminalId))
  const [sending, setSending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [answeredGeneration, setAnsweredGeneration] = useState<number | null>(null)
  const [navigatedGeneration, setNavigatedGeneration] = useState<number | null>(null)
  const [options, setOptions] = useState<string[]>([])
  const shownFor = useRef(terminalId)

  useEffect(() => {
    if (!waiting || statusGeneration == null) { setOptions([]); return }
    let cancelled = false
    setOptions([])
    api.getPromptOptions(terminalId).then(result => {
      if (!cancelled) setOptions(result.answers)
    }).catch(() => { if (!cancelled) setOptions([]) })
    return () => { cancelled = true }
  }, [terminalId, waiting, statusGeneration])

  useEffect(() => {
    if (shownFor.current === terminalId) return
    shownFor.current = terminalId
    setText(readDraft(terminalId))
    setError(null)
    setAnsweredGeneration(null)
    setNavigatedGeneration(null)
  }, [terminalId])

  const change = (next: string) => {
    setText(next)
    writeDraft(terminalId, next)
  }

  const deliver = async (action: () => Promise<unknown>, clearsField: boolean) => {
    setSending(true)
    setError(null)
    try {
      await action()
      if (clearsField) change('')
      onSent?.()
    } catch (e) {
      const err = e as ApiError
      if (err.status === 409 && err.kind === 'terminal_waiting_for_answer') {
        setError('The agent is waiting for an answer: use the arrow keys and Enter, or Esc to refuse.')
        onWaiting?.()
        return
      }
      if (err.status === 422 && err.kind === 'unsupported_prompt_answer') {
        setError(`That answer is not available for this prompt. Accepted answers: ${options.join(', ') || 'none'}; open the live terminal for other answers.`)
        return
      }
      const prefix = err.name === 'AbortError' || err.name === 'TypeError' || (err.status ?? 0) >= 500
        ? 'Delivery uncertain; check the terminal before retrying' : 'Could not send'
      setError(`${prefix}: ${errorDetailText(err) || err.message || 'unknown error'}`)
    } finally {
      setSending(false)
    }
  }

  const send = () => {
    const message = text.trim()
    if (!message || sending) return
    if (waiting && (statusGeneration == null || options.length === 0 || (navigatedGeneration === statusGeneration && /^[1-4]$/.test(message)))) return
    void deliver(async () => {
      if (waiting) {
        await api.answerPrompt(terminalId, { answer: message }, statusGeneration!)
        setAnsweredGeneration(statusGeneration!)
      } else {
        await api.sendInput(terminalId, message, true)
      }
    }, true)
  }

  const label = waiting ? 'Answer for the agent' : 'Message to the agent'
  const menuHint = waiting && (statusGeneration == null || options.length === 0 || (navigatedGeneration === statusGeneration && options.every(option => /^[1-4]$/.test(option))))

  return (
    <div className="shrink-0 border-t border-gray-800 bg-gray-900 px-3 pt-2 pb-[max(0.5rem,env(safe-area-inset-bottom))]">
      {waiting && statusGeneration != null && answeredGeneration !== statusGeneration && (
        <div role="group" aria-label="Quick replies" className="-mx-3 mb-2 flex flex-nowrap gap-2 overflow-x-auto overscroll-x-contain px-3">
          {ANSWERS.filter(a => options.includes(a.text) && !(navigatedGeneration === statusGeneration && /^[1-4]$/.test(a.text))).map(a => (
            <button key={a.name} type="button" aria-label={a.name} disabled={sending} className={CHIP}
              onClick={() => void deliver(async () => {
                await api.answerPrompt(terminalId, { answer: a.text }, statusGeneration)
                setAnsweredGeneration(statusGeneration)
              }, false)}>
              {a.label}
            </button>
          ))}
          {KEYS.map(k => (
            <button key={k.name} type="button" aria-label={k.name} disabled={sending} className={`${CHIP} text-gray-300`}
              onClick={() => void deliver(async () => {
                await api.answerPrompt(terminalId, { key: k.key }, statusGeneration)
                if (k.key === 'Up' || k.key === 'Down') setNavigatedGeneration(statusGeneration)
                if (k.key !== 'Up' && k.key !== 'Down') setAnsweredGeneration(statusGeneration)
              }, false)}>
              {k.label}
            </button>
          ))}
        </div>
      )}
      {error && <p role="alert" className="mb-2 text-sm text-red-300">{error}</p>}
      {waiting && statusGeneration == null ? <p className="min-h-11 text-sm text-gray-300">Answering from the phone is not available on this backend; open the live terminal.</p> : menuHint ? <p className="min-h-11 text-sm text-gray-300">This is a menu: use the arrow keys and Enter, or Esc to refuse.</p> : <div className="flex items-center gap-2">
        <input
          type="text"
          aria-label={label}
          value={text}
          onChange={e => change(e.target.value)}
          onKeyDown={e => {
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault()
              send()
            }
          }}
          enterKeyHint="send"
          autoComplete="off"
          placeholder={waiting ? 'Type an answer…' : 'Message the agent…'}
          className="min-h-11 min-w-0 flex-1 rounded-lg border border-gray-700 bg-gray-950 px-3 text-base text-gray-100 placeholder-gray-500 focus:border-emerald-500 focus:outline-hidden"
        />
        <button
          type="button"
          aria-label="Send"
          onClick={send}
          disabled={sending || !text.trim()}
          className="flex min-h-11 min-w-11 items-center justify-center rounded-lg bg-emerald-600 px-3 text-white active:bg-emerald-500 disabled:opacity-40"
        >
          <Send size={18} aria-hidden="true" />
        </button>
      </div>}
    </div>
  )
}
