import { Button, Input } from '@hermes/plugin-sdk'
import { useContext, useEffect, useId, useRef, useState } from 'react'
import { ageWords } from 'shelf-core-ui/format'
import type { Session } from 'shelf-core-ui/types'
import { toShelfError } from '../api'
import { useShelfCtx } from '../context'
import { ctxSetInterval } from '../ctx'
import { SectionContext, answerSlot, useDraft } from '../owner'
import { resultUnknown } from '../rpc'
import { MACHINE_TEXT } from '../shared/machines'
import { answerHeld } from '../starts'
import { Dot, ErrorNotice } from './kit'

/** Hermes reads a waiting prompt again this often, so a new question shows without a click. */
const PROMPT_REFRESH_MS = 10000

type Ask = Session['asks'][number]

interface PromptData {
  tail: string[]
  suggested: Array<{ label: string; send: string }>
  prompt_token: string | null
  /** Hermes only (option `screen_prompts`): the text above the options of a recognised Claude
   *  Code dialog. Quoted instead of the last line, which on such a dialog is its footer. */
  question?: string
  /** Hermes only: an AskUserQuestion form that a typed answer answers wrongly (several choices,
   *  or several questions). The backend refuses an answer to it (`answer_in_terminal`). */
  answer_in_terminal?: string
}

/** Why a form must be answered in the terminal, by `answer_in_terminal`. Recorded on Claude Code
 *  2.1.358: a number and Enter ticked one choice and submitted the form, or was taken as the text
 *  of the first answer. Any other value gets the general text. */
const IN_TERMINAL: Record<string, string> = {
  multi_select:
    'This question lets you pick several answers. Answer it in the terminal: an answer sent from here would pick one and submit the form.',
  multi_question:
    'This prompt asks several questions in one form. Answer it in the terminal: an answer sent from here would be recorded wrongly.',
}
const IN_TERMINAL_ANY = 'Answer this prompt in the terminal: an answer sent from here would be read wrongly.'

/** What the box says about the question it shows: `cleared` when a draft written for an earlier
 *  question was dropped, `new` when the question changed while the box was open and no draft was
 *  dropped (the 10 s refresh, Read again, a move of the terminal). */
type Notice = 'cleared' | 'new' | null

const about = (since: string, now: string) => {
  const age = ageWords(since, now)
  return age === 'age unknown' ? age : `about ${age}`
}

/** The question lives in the terminal tail, never in the shelf; the tail is shown as text only.
 *  As in Kiro Crew, except that the typed answer stays next to the suggested answers.
 *
 *  The draft and the prompt it was written for (the last prompt read) are held by the page owner
 *  under a known route (`useDraft`), so a switch between one machine and several keeps them: the
 *  box of the other page kind clears the draft when it reads a new prompt, as this one does. In a
 *  machine section the question is read only while the machine's view is available. An earlier
 *  Answer to this terminal that is pending, or whose call got no reply, may still be typed: none is
 *  offered until its reply comes or its time has run out (`answerHeld`). */
export function AnswerBox({ session, ask }: { session: string; ask: Ask }) {
  const { api, disabledReason, announce, refresh, now } = useShelfCtx()
  const id = useId()
  const [prompt, setPrompt] = useState<PromptData | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [show, setShow] = useState(false)
  const [notice, setNotice] = useState<Notice>(null)
  const [text, setText] = useDraft(session, answerSlot(ask.terminal_id), 'answer')
  const [shownToken, setShown] = useDraft(session, answerSlot(ask.terminal_id), 'prompt')
  const [busy, setBusy] = useState(false)
  const [sent, setSent] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [gone, setGone] = useState(false)
  // bumped to read the prompt again: after an answer, after prompt_changed, or from "Read again"
  const [reads, setReads] = useState(0)
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
  // the token of the prompt the user last saw, and what they have typed, as seen by the read
  const shown = useRef('')
  shown.current = shownToken
  // the token answered with when the terminal said not_waiting: a read with another token is a new question
  const goneAt = useRef<string | null>(null)
  const typed = useRef('')
  typed.current = text
  // in a machine section the question is read only while the machine's view is available: a
  // machine whose poll fails, whose CAO is down or that is not connected is not called (a
  // connect-on-demand source would be dialled again). The one-machine page reads as before.
  const paused = Boolean(useContext(SectionContext)) && Boolean(disabledReason)

  useEffect(() => {
    if (paused) return
    let dead = false
    // the reset is the point (the answer guard): nothing from an earlier read stays answerable while this one runs
    // eslint-disable-next-line @eslint-react/set-state-in-effect
    setPrompt(null)
    const read = () => {
      api
        .prompt(ask.terminal_id)
        .then(data => {
          if (dead) return
          const d = data as PromptData & { error?: unknown }
          if (d.error) throw data
          const seen = typeof d.prompt_token === 'string' ? d.prompt_token : ''
          // A draft was typed for the prompt the user saw. When the terminal now shows another prompt,
          // drop the draft so it cannot go out with the new prompt's token. Without a draft the box
          // still says the question is new: two questions with the same options (1. Yes / 2. No)
          // look alike, and their buttons send at once.
          if (seen && shown.current && seen !== shown.current) {
            if (typed.current.trim()) {
              setText('')
              setNotice('cleared')
            } else setNotice(n => n ?? 'new')
          }
          if (seen && seen !== shown.current) {
            shown.current = seen
            setShown(seen)
          }
          // the box stays mounted while the terminal asks again (it is keyed by terminal id), so a new
          // answerable prompt brings the controls back
          if (seen && goneAt.current !== null && seen !== goneAt.current) {
            goneAt.current = null
            setGone(false)
          }
          setPrompt(d)
          setLoadError(null)
        })
        .catch(err => {
          if (dead) return
          setPrompt(null) // an answer goes only with the token of a prompt the user could read
          setLoadError(toShelfError(err).message || 'The prompt could not be read.')
        })
    }
    read()
    const stop = ctxSetInterval(read, PROMPT_REFRESH_MS)
    return () => {
      dead = true
      stop()
    }
  }, [api, ask.terminal_id, ask.since, reads, paused, setText, setShown])

  useEffect(
    () => () => {
      if (timer.current) clearTimeout(timer.current)
    },
    [],
  )

  const token = (prompt && typeof prompt.prompt_token === 'string' && prompt.prompt_token) || ''
  // Asked at each render: the page renders again on each change of the record (`useStarts`). While
  // this box's own answer runs, it says nothing more than busy.
  const held = answerHeld(api, ask.terminal_id)
  const heldText = held && !busy ? MACHINE_TEXT.answerHeld : null

  const send = async (answer: string) => {
    const value = answer.trim()
    if (!value || busy || disabledReason || !token || held) return
    setBusy(true)
    setError(null)
    // A reply clears the box only if it still holds what was sent, for the prompt it was sent to: a
    // reply that comes after a switch between one machine and several (this box gone, the other
    // kind's box showing the same draft) keeps a text typed there since, and an answer to a newer
    // question. A suggested answer is sent from its button, not the box: a draft beside it stays.
    const clearSent = () => setText((now, peer) => (now.trim() === value && (peer ? peer('prompt') : shown.current) === token ? '' : now))
    try {
      await api.answer(ask.terminal_id, { answer: value, expect_status: 'waiting_user_answer', prompt_token: token })
      setSent(true)
      clearSent()
      setNotice(null) // the notice was about the question this send answered
      announce(`Answer sent to ${ask.label}`)
      timer.current = setTimeout(() => setSent(false), 2000)
      setReads(n => n + 1) // the answered prompt is not offered again until it is read again
      refresh()
    } catch (e) {
      const se = toShelfError(e)
      if (se.code === 'not_waiting') {
        goneAt.current = token
        setGone(true)
        refresh()
      } else if (se.code === 'already_answered') {
        // said on the box, and in the page notice: the box may be gone by now (a switch between one
        // machine and several), the notice is the page owner's
        const said = `${ask.label} was answered moments ago. Nothing was sent.`
        clearSent()
        setError(said)
        announce(said)
        setReads(n => n + 1)
        refresh()
      } else if (se.code === 'prompt_changed') {
        // the terminal asks something else now: show that question, and make the user answer it
        const said = `${ask.label} asks something new. Nothing was sent. Read the prompt and answer again.`
        clearSent()
        setNotice('cleared')
        setError(said)
        announce(said)
        setReads(n => n + 1)
        refresh()
      } else if (se.code === 'answer_in_terminal') {
        // the terminal shows a form the shelf cannot answer (another page may not know it yet)
        clearSent()
        setError(se.message)
        announce(`${ask.label}: ${se.message}`) // the box may be gone by now (Copilot 5109518080)
        setReads(n => n + 1)
      } else if (resultUnknown(e)) {
        // it may have been typed (the backend keeps it as answered): read the question again
        clearSent()
        setError(se.message)
        announce(se.message)
        setReads(n => n + 1)
        refresh()
      } else {
        // said in the page notice too: a poll that removes this box, or a switch of page kind,
        // while the answer is on its way must not lose why it was not sent (Copilot 5109518080)
        const said = se.message || 'The answer was not sent.'
        setError(said)
        announce(`${ask.label}: ${said}`)
      }
    } finally {
      setBusy(false)
    }
  }

  const tail = (prompt && prompt.tail) || []
  // the backend's question of a recognised dialog, else the last line of the tail
  const asked = prompt && typeof prompt.question === 'string' && prompt.question.trim() ? prompt.question.trim() : null
  // a form only the terminal answers: no buttons and no typed answer, its tail still shown
  const form = prompt && typeof prompt.answer_in_terminal === 'string' && prompt.answer_in_terminal ? prompt.answer_in_terminal : null
  // a form without a question (its review screen) quotes nothing: its last line is the footer
  const question = asked ?? (form ? undefined : [...tail].reverse().find(l => l.trim() !== ''))
  const suggested = (form ? [] : (prompt && prompt.suggested) || []).filter(
    (s): s is { label: string; send: string } => s != null && typeof s.label === 'string' && typeof s.send === 'string',
  )
  const off = busy || !!disabledReason || !token || held
  const why = disabledReason || heldText
  const readAgain = (
    <Button variant="ghost" size="xs" onClick={() => setReads(n => n + 1)}>
      Read again
    </Button>
  )

  return (
    <div className="cs-need" data-ask={ask.terminal_id}>
      <div>
        <b>{ask.label}</b> asks{question ? ': ' : ' '}
        {question ? <span className="cs-q">&ldquo;{question.length > 140 ? `${question.slice(0, 140)}...` : question}&rdquo;</span> : null}{' '}
        <em>{about(ask.since, now)}</em>
      </div>
      {gone ? (
        <ErrorNotice message={`${ask.label} is no longer waiting. Nothing was sent.`} />
      ) : (
        <>
          {tail.length > 0 ? (
            <>
              <Button variant="ghost" size="xs" aria-expanded={show} aria-controls={`${id}-tail`} onClick={() => setShow(s => !s)}>
                {show ? 'Hide prompt' : 'Show prompt'}
              </Button>
              {show ? (
                <pre id={`${id}-tail`} className="cs-pre" tabIndex={0} aria-label={`Last lines from ${ask.label}`}>
                  {tail.join('\n')}
                </pre>
              ) : null}
            </>
          ) : null}
          {loadError ? (
            <p className="cs-note">
              The prompt could not be loaded ({loadError}). An answer is sent only to a prompt you can see. {readAgain}
            </p>
          ) : null}
          {prompt && !token && !loadError ? (
            <p className="cs-note">
              {ask.label} is waiting, but its prompt has no readable text yet. An answer is sent only to a prompt you can see. {readAgain}
            </p>
          ) : null}
          {heldText && !disabledReason ? <p className="cs-note">{heldText}</p> : null}
          {notice === 'cleared' ? <p className="cs-note">The question changed. Your typed answer was cleared. Read the new question first.</p> : null}
          {notice === 'new' ? <p className="cs-note">New question. Read it before you answer.</p> : null}
          {form ? (
            <p className="cs-note" role="note">
              {IN_TERMINAL[form] ?? IN_TERMINAL_ANY}
            </p>
          ) : null}
          {suggested.length > 0 ? (
            <div className="cs-row">
              <span>Sends at once:</span>
              {suggested.map((s, i) => (
                // every suggested answer is secondary: the page cannot tell a safe answer from a risky one.
                // Two suggestions can send the same text, so the index keeps their keys apart.
                // eslint-disable-next-line @eslint-react/no-array-index-key
                <Button key={`${s.send}-${i}`} variant="chip" size="xs" disabled={off} title={why || `Sends "${s.send}" now`} onClick={() => send(s.send)}>
                  {s.label}
                </Button>
              ))}
            </div>
          ) : null}
          {form ? null : (
          <form
            className="cs-form"
            onSubmit={e => {
              e.preventDefault()
              send(text)
            }}
          >
            <label className="cs-sr" htmlFor={`${id}-a`}>
              Answer for {ask.label}
            </label>
            <Input
              id={`${id}-a`}
              className="cs-input"
              value={text}
              maxLength={2000}
              placeholder="Type an answer..."
              disabled={!!disabledReason}
              onChange={(e: React.ChangeEvent<HTMLInputElement>) => {
                setText(e.target.value)
                setNotice(null)
              }}
            />
            <Button type="submit" size="sm" disabled={off || !text.trim()} title={why ?? undefined}>
              {sent ? 'Sent' : 'Send answer'}
            </Button>
          </form>
          )}
          {/* the prompt is read again after an answer, so the note does not hang on the suggestions */}
          {sent ? (
            <p className="cs-note" role="status">
              Answer sent.
            </p>
          ) : null}
          <ErrorNotice message={error} />
        </>
      )}
    </div>
  )
}

/** A terminal in error: the shelf cannot answer it, so the card says where to look. */
export function ErrorNeed({ ask }: { ask: Ask }) {
  const { now } = useShelfCtx()
  return (
    <div className="cs-need cs-need-error" data-ask={ask.terminal_id}>
      <div>
        <Dot status="error" /> <b>{ask.label}</b> reported an error <em>{about(ask.since, now)}</em>
      </div>
      <p className="cs-note">The shelf cannot answer an error. Look at that terminal in CAO.</p>
    </div>
  )
}
