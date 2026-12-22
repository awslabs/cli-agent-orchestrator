import { ErrorNotice, Input } from '@kirocrew/app-sdk/ui'
import { useEffect, useId, useRef, useState } from 'react'
import { toShelfError } from '../api'
import { useShelfCtx } from '../context'
import { ageWords } from 'shelf-core-ui/format'
import type { PromptResponse, Session } from 'shelf-core-ui/types'
import { Button } from './Button'
import { Dot } from './Chip'

type Ask = Session['asks'][number]

/** The question lives in the terminal tail, never in the shelf; the tail is shown as text only. */
export function AnswerBox({ ask }: { ask: Ask }) {
  const { api, disabledReason, announce, refresh, now } = useShelfCtx()
  const id = useId()
  const [prompt, setPrompt] = useState<PromptResponse | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [show, setShow] = useState(false)
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(false)
  const [sent, setSent] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [gone, setGone] = useState(false)
  // bumped to read the prompt again: after prompt_changed, or from "Read again"
  const [reads, setReads] = useState(0)
  const [changed, setChanged] = useState(false)
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
  // the token of the prompt the user last saw, and what they have typed, as seen by the read
  const seenToken = useRef<string | null>(null)
  const typed = useRef('')
  typed.current = text

  useEffect(() => {
    let dead = false
    // the reset is the point (the answer guard): nothing from an earlier read stays answerable while this one runs
    // eslint-disable-next-line @eslint-react/set-state-in-effect
    setLoadError(null)
    // eslint-disable-next-line @eslint-react/set-state-in-effect
    setPrompt(null)
    api
      .prompt(ask.terminal_id)
      .then((p) => {
        if (dead) return
        const next = p.prompt_token ?? null
        // A draft was typed for the prompt the user saw. When the terminal now shows another
        // prompt (ask.since moved, or the read came back with a new token), drop the draft so it
        // cannot go out with the new prompt's token.
        if (next && seenToken.current && next !== seenToken.current && typed.current.trim()) {
          setText('')
          setChanged(true)
        }
        if (next) seenToken.current = next
        setPrompt(p)
      })
      .catch((e) => {
        if (dead) return
        setPrompt(null) // an answer goes only with the token of a prompt the user could read
        setLoadError(toShelfError(e).message || 'The prompt could not be read.')
      })
    return () => {
      dead = true
    }
  }, [api, ask.terminal_id, ask.since, reads])

  useEffect(
    () => () => {
      if (timer.current) clearTimeout(timer.current)
    },
    [],
  )

  const token = prompt?.prompt_token ?? null

  const send = async (answer: string) => {
    if (!answer || busy || disabledReason || !token) return
    setBusy(true)
    setError(null)
    try {
      await api.answer(ask.terminal_id, { answer, expect_status: 'waiting_user_answer', prompt_token: token })
      setSent(true)
      setText('')
      setChanged(false) // the notice was about the draft that was cleared; this send is done
      announce(`Answer sent to ${ask.label}`)
      timer.current = setTimeout(() => setSent(false), 2000)
      refresh()
    } catch (e) {
      const se = toShelfError(e)
      if (se.code === 'not_waiting') {
        setGone(true)
        refresh()
      } else if (se.code === 'already_answered') {
        setText('')
        setError(`${ask.label} was answered moments ago. Nothing was sent.`)
        setReads((n) => n + 1)
        refresh()
      } else if (se.code === 'prompt_changed') {
        // the terminal asks something else now: show that question, and make the user answer it
        setText('')
        setError(`${ask.label} asks something new. Nothing was sent. Read the prompt and answer again.`)
        setReads((n) => n + 1)
        refresh()
      } else setError(se.message || 'The answer was not sent.')
    } finally {
      setBusy(false)
    }
  }

  const tail = prompt?.tail ?? []
  const question = [...tail].reverse().find((l) => l.trim() !== '')
  const since = ageWords(ask.since, now)

  return (
    <div className="cs-need">
      <div>
        <b>{ask.label}</b> asks{question ? ': ' : ' '}
        {question ? <span className="cs-q">&ldquo;{question.length > 140 ? `${question.slice(0, 140)}...` : question}&rdquo;</span> : null}{' '}
        <em>{since === 'age unknown' ? since : `about ${since}`}</em>
      </div>
      {gone ? (
        <ErrorNotice message={`${ask.label} is no longer waiting. Nothing was sent.`} />
      ) : (
        <>
          {tail.length > 0 ? (
            <>
              <Button quiet aria-expanded={show} aria-controls={`${id}-tail`} onClick={() => setShow((s) => !s)}>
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
              The prompt could not be loaded ({loadError}). An answer is sent only to a prompt you can see.{' '}
              <Button quiet onClick={() => setReads((n) => n + 1)}>
                Read again
              </Button>
            </p>
          ) : null}
          {prompt && !token && !loadError ? (
            <p className="cs-note">
              {ask.label} is waiting, but its prompt has no readable text yet. An answer is sent only to a prompt you can see.{' '}
              <Button quiet onClick={() => setReads((n) => n + 1)}>
                Read again
              </Button>
            </p>
          ) : null}
          {changed ? <p className="cs-note">The question changed. Your typed answer was cleared. Read the new question first.</p> : null}
          {!token ? null : prompt && prompt.suggested.length > 0 ? (
            <div className="cs-row">
              {prompt.suggested.map((s, i) => (
                // every suggested answer is secondary: the page cannot tell a safe answer from a risky one.
                // Two suggestions can send the same text, so the index keeps their keys apart.
                // eslint-disable-next-line @eslint-react/no-array-index-key
                <Button key={`${s.send}-${i}`} disabled={!!disabledReason} busy={busy} title={disabledReason ?? undefined} onClick={() => send(s.send)}>
                  {s.label}
                </Button>
              ))}
            </div>
          ) : (
            <form
              className="cs-form"
              onSubmit={(e) => {
                e.preventDefault()
                send(text.trim())
              }}
            >
              <label className="cs-sr" htmlFor={`${id}-a`}>
                Answer for {ask.label}
              </label>
              <Input id={`${id}-a`} className="cs-input" value={text} onChange={(e) => {
                  setText(e.target.value)
                  setChanged(false)
                }} maxLength={2000} placeholder="Type an answer..." disabled={!!disabledReason} />
              <Button type="submit" primary disabled={!!disabledReason || !text.trim()} busy={busy} title={disabledReason ?? undefined}>
                {sent ? 'Sent' : 'Send answer'}
              </Button>
            </form>
          )}
          {sent && prompt && prompt.suggested.length > 0 ? <p className="cs-note" role="status">Answer sent.</p> : null}
          <ErrorNotice message={error} />
        </>
      )}
    </div>
  )
}

export function ErrorNeed({ ask, now }: { ask: Ask; now: string }) {
  return (
    <div className="cs-need cs-need-error">
      <div>
        <Dot status="error" /> <b>{ask.label}</b> reported an error <em>{ageWords(ask.since, now) === 'age unknown' ? 'age unknown' : `about ${ageWords(ask.since, now)}`}</em>
      </div>
      <p className="cs-note">The shelf cannot answer an error. Look at that terminal in CAO.</p>
    </div>
  )
}
