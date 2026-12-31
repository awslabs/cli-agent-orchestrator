import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { api, errorDetailText, type ApiError } from '../../api'
import { usePoller } from '../../hooks/usePoller'

// What a person writes to an agent belongs to the agent, not to the bar it was
// typed in: the message bar and the live terminal's typing bar show the same
// draft, and only one of their texts can be on its way to an agent at a time.
// The quick send on Home and in the agent panel does not use this, nor do quick replies.
//
// A text leaves the draft the moment it is sent and comes back only if it did
// not arrive, or may not have. So a finished send never touches a newer draft.
// All of it is kept for the browser session, by agent.

type Slot =
  | 'draft'
  /** The text on its way, or ''. */
  | 'sending'
  /** Why the draft came back: 'unsure' whether the text arrived, or 'asking' and a number for each time the agent asked. */
  | 'mark'

// The key of a text on its way is no longer than the draft's: what fitted as a
// draft then fits here too, and a reload can mark it.
const slotKey = (terminalId: string, slot: Slot) => `cao.${slot === 'sending' ? 'sent' : slot}.${terminalId}`
export const draftKey = (terminalId: string) => slotKey(terminalId, 'draft')

const listeners = new Set<() => void>()
// Only what the browser refused to store (private mode, storage full).
const unstored = new Map<string, string>()
// The sends this page started and still waits for.
const inFlight = new Set<string>()

function read(terminalId: string, slot: Slot): string {
  const key = slotKey(terminalId, slot)
  try { return unstored.get(key) ?? sessionStorage.getItem(key) ?? '' } catch { return '' }
}

type Values = Partial<Record<Slot, string>>

/** Store all of it or, if the browser refuses, leave what was stored before. */
function store(terminalId: string, values: Values): boolean {
  const before: [key: string, value: string | null][] = []
  const put = (key: string, value: string | null) => { if (value) sessionStorage.setItem(key, value) }
  const slots = Object.entries(values).map(([slot, value]) => [slotKey(terminalId, slot as Slot), value] as const)
  try {
    for (const [key] of slots) before.push([key, sessionStorage.getItem(key)])
    // First make room: a text that moves to another slot needs the space it had.
    for (const [key] of slots) sessionStorage.removeItem(key)
    for (const [key, value] of slots) put(key, value)
    return true
  } catch {
    try {
      for (const [key] of before) sessionStorage.removeItem(key)
      for (const [key, value] of before) put(key, value)
    } catch { /* no storage at all */ }
    return false
  }
}

/** What could not be stored goes with the next write, so a reload finds the old texts or the new ones. */
function write(terminalId: string, changes: Values) {
  const values = { ...changes }
  for (const slot of ['draft', 'sending', 'mark'] as const) {
    values[slot] ??= unstored.get(slotKey(terminalId, slot))
    if (values[slot] === undefined) delete values[slot]
  }
  const stored = store(terminalId, values)
  for (const [slot, value] of Object.entries(values)) {
    const key = slotKey(terminalId, slot as Slot)
    if (stored) unstored.delete(key)
    else unstored.set(key, value)
  }
}

const notify = () => listeners.forEach(listener => listener())

export function writeDraft(terminalId: string, text: string) {
  // An edit answers no question, and does not make a text that may have arrived new.
  const isNew = !text && read(terminalId, 'mark') === 'unsure'
  write(terminalId, { draft: text, ...(isNew && { mark: '' }) })
  notify()
}

/** Drop the notice that the agent asks something, unless a newer one took its place. */
function clearAsking(terminalId: string, notice: string) {
  if (!notice.startsWith('asking') || read(terminalId, 'mark') !== notice) return
  write(terminalId, { mark: '' })
  notify()
}

/** Put a text that did not surely arrive back, in front of what was typed since. Without `mark`, the mark stays. */
function giveBack(terminalId: string, mark?: 'asking' | 'unsure') {
  const draft = [read(terminalId, 'sending'), read(terminalId, 'draft')].filter(Boolean).join('\n')
  write(terminalId, { draft, sending: '', ...(mark && { mark: mark === 'asking' ? `asking ${Math.random()}` : mark }) })
}

/** The request ended without an answer that says what happened. */
export const mayHaveArrived = (err: ApiError) => err.name === 'AbortError' || err.name === 'TypeError' || (err.status ?? 0) >= 500

/**
 * Send the draft with `deliver`. Rejects with its error, after the text is back in the draft.
 * A `reply` keeps the notice that the agent asks something until `answered` is called. For a
 * message the server checks again, so a refusal brings a new notice.
 */
export async function sendDraft(terminalId: string, deliver: (message: string) => Promise<unknown>, reply = false): Promise<boolean> {
  const message = read(terminalId, 'draft').trim()
  if (!message || read(terminalId, 'sending')) return false
  inFlight.add(terminalId)
  const keepMark = reply && read(terminalId, 'mark') !== 'unsure'
  write(terminalId, { sending: message, draft: '', ...(!keepMark && { mark: '' }) })
  notify()
  try {
    await deliver(message)
    // It arrived: forget it, also if a newer draft still does not fit.
    store(terminalId, { sending: '' })
    write(terminalId, { sending: '' })
    return true
  } catch (e) {
    const err = e as ApiError
    giveBack(terminalId, mayHaveArrived(err) ? 'unsure' : err.kind === 'terminal_waiting_for_answer' ? 'asking' : undefined)
    throw e
  } finally {
    inFlight.delete(terminalId)
    notify()
  }
}

const subscribe = (listener: () => void) => {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

export function useOutbox(terminalId: string) {
  const slot = (name: Slot) => useSyncExternalStore(subscribe, () => read(terminalId, name))
  const draft = slot('draft')
  const sending = slot('sending')
  const mark = slot('mark')
  // The page was closed or reloaded while a text was on its way.
  useEffect(() => {
    if (!sending || inFlight.has(terminalId)) return
    giveBack(terminalId, 'unsure')
    notify()
  }, [terminalId, sending])
  const asking = mark.startsWith('asking')
  const answered = () => clearAsking(terminalId, mark)
  // The answer can come from anywhere: this page, the terminal, another device.
  // One other status can be a passing one, so it takes two in a row.
  const calm = useRef({ mark, reads: 0 })
  const open = useRef(false)
  useEffect(() => { open.current = true; return () => { open.current = false } }, [])
  usePoller(async () => {
    const { status } = await api.getTerminal(terminalId)
    if (!open.current || document.visibilityState === 'hidden') return
    if (calm.current.mark !== mark) calm.current = { mark, reads: 0 }
    calm.current.reads = status === 'waiting_user_answer' ? 0 : calm.current.reads + 1
    if (calm.current.reads > 1) answered()
  }, 3000, { enabled: asking })
  // A text that may have arrived is sent again only on a second tap.
  const [armed, setArmed] = useState(false)
  useEffect(() => { setArmed(false) }, [terminalId, mark, sending])
  return { draft, sending, unsure: mark === 'unsure', asking, answered, armed, arm: () => setArmed(true) }
}

/** True once `what` has stayed the same, and not empty, for a second. */
export function useSlow(what: string): boolean {
  const [slow, setSlow] = useState('')
  useEffect(() => {
    const timer = setTimeout(() => setSlow(what), 1000)
    return () => clearTimeout(timer)
  }, [what])
  return what !== '' && slow === what
}

export function deliveryError(err: ApiError): string {
  const prefix = mayHaveArrived(err) ? 'Delivery uncertain; check the terminal before retrying' : 'Could not send'
  return `${prefix}: ${errorDetailText(err) || err.message || 'unknown error'}`
}
