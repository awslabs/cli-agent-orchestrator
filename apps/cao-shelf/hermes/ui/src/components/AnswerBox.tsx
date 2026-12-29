import { Button, Input } from '@hermes/plugin-sdk'
import { useContext, useEffect, useRef, useState } from 'react'
import type { Terminal } from 'shelf-core-ui/types'
import { messageOf } from '../api'
import { useShelfCtx } from '../context'
import { ctxSetInterval } from '../ctx'
import { SectionContext, answerSlot, useDraft } from '../owner'
import { resultUnknown } from '../rpc'
import { MACHINE_TEXT } from '../shared/machines'
import { answerHeld } from '../starts'

const PROMPT_REFRESH_MS = 10000

interface PromptData {
  tail: string[]
  suggested: Array<{ label: string; send: string }>
  prompt_token: string | null
}

export function AnswerBox({ session, terminal, onNotice }: {
  session: string
  terminal: Terminal
  onNotice: (msg: string) => void
}) {
  const { api, disabledReason } = useShelfCtx()
  const [prompt, setPrompt] = useState<PromptData | null>(null)
  const [readError, setReadError] = useState('')
  const [changed, setChanged] = useState(false)
  // the draft and the prompt it was written for (the last prompt read), held by the page owner under
  // a known route (`useDraft`), so a switch between one machine and several keeps them: the box of
  // the other page kind clears the draft when it reads a new prompt, as this one does
  const [answer, setAnswer] = useDraft(session, answerSlot(terminal.id), 'answer')
  const [shownToken, setShown] = useDraft(session, answerSlot(terminal.id), 'prompt')
  const [busy, setBusy] = useState(false)
  const [reads, setReads] = useState(0)
  const shown = useRef('')
  shown.current = shownToken
  const typed = useRef('')
  typed.current = answer
  // in a machine section the question is read only while the machine's view is available: a
  // machine whose poll fails, whose CAO is down or that is not connected is not called (a
  // connect-on-demand source would be dialled again). The one-machine page reads as before.
  const paused = Boolean(useContext(SectionContext)) && Boolean(disabledReason)

  useEffect(() => {
    if (paused) return
    let gone = false
    setPrompt(null)
    const read = () => {
      api.prompt(terminal.id)
        .then(data => {
          if (gone) return
          const d = data as PromptData & { error?: unknown }
          if (d.error) throw data
          const seen = typeof d.prompt_token === 'string' ? d.prompt_token : ''
          if (seen && shown.current && seen !== shown.current && typed.current.trim()) {
            setAnswer('')
            setChanged(true)
          }
          if (seen && seen !== shown.current) {
            shown.current = seen
            setShown(seen)
          }
          setPrompt(d)
          setReadError('')
        })
        .catch(err => {
          if (gone) return
          setPrompt(null)
          setReadError(messageOf(err))
        })
    }
    read()
    const stop = ctxSetInterval(read, PROMPT_REFRESH_MS)
    return () => {
      gone = true
      stop()
    }
  }, [api, terminal.id, terminal.last_active, reads, paused, setAnswer, setShown])

  const token = (prompt && typeof prompt.prompt_token === 'string' && prompt.prompt_token) || ''
  // an earlier Answer to this terminal that is pending, or whose call got no reply, may still be
  // typed: none is offered until its reply comes or its time has run out (Copilot 5066347133,
  // 5066536891; the record is the page's, `starts.ts`, so a card that mounts again sees it). Asked at
  // each render: the page renders again on each change of the record (`useStarts`). While this
  // box's own answer runs, it says nothing more than busy.
  const held = answerHeld(api, terminal.id)
  const heldText = held && !busy ? MACHINE_TEXT.answerHeld : null

  const send = (text: string) => {
    const value = (text || '').trim()
    if (!value || busy || disabledReason || !token || held) return
    setBusy(true)
    // A reply clears the box only if it still holds what was sent, for the prompt it was sent to: a
    // reply that comes after a switch between one machine and several (this box gone, the other
    // kind's box showing the same draft) keeps a text typed there since, and an answer to a newer
    // question. A suggested answer is sent from its button, not the box: a draft beside it stays.
    const clearSent = () => setAnswer((now, peer) => (now.trim() === value && (peer ? peer('prompt') : shown.current) === token ? '' : now))
    api.answer(terminal.id, { answer: value, expect_status: 'waiting_user_answer', prompt_token: token })
      .then(() => {
        onNotice(`${terminal.label || terminal.id}: answered`)
        clearSent()
        setChanged(false)
        setReads(n => n + 1)
      })
      .catch(err => {
        const e = err as { error?: { code?: string } }
        const code = e?.error?.code
        if (code === 'prompt_changed') {
          clearSent()
          setChanged(true)
          setReads(n => n + 1)
          onNotice(`${terminal.label || terminal.id} asks something new. Nothing was sent.`)
        } else if (resultUnknown(err)) {
          // it may have been typed (the backend keeps it as answered): read the question again
          clearSent()
          setReads(n => n + 1)
          onNotice(messageOf(err))
        } else if (code === 'already_answered') {
          clearSent()
          setReads(n => n + 1)
          onNotice(`${terminal.label || terminal.id} was answered moments ago. Nothing was sent.`)
        } else {
          onNotice(
            code === 'not_waiting'
              ? `${terminal.label || terminal.id} is no longer waiting. Nothing was sent.`
              : messageOf(err)
          )
        }
      })
      .finally(() => setBusy(false))
  }

  const tail = (prompt && prompt.tail) || []
  const question = [...tail].reverse().find(line => line.trim() !== '')
  const suggested = ((prompt && prompt.suggested) || []).filter(
    (s): s is { label: string; send: string } => s != null && typeof s.label === 'string' && typeof s.send === 'string'
  )
  const off = busy || Boolean(disabledReason) || !token || held
  const why = disabledReason || heldText
  return (
    <div className="flex flex-col gap-1">
      <div className="text-(--ui-text-secondary)">
        {question
          ? `${terminal.label || terminal.id} asks: ${question.length > 140 ? `${question.slice(0, 140)}…` : question}`
          : `${terminal.label || terminal.id} is waiting`}
      </div>
      {tail.length ? (
        <details>
          <summary className="cursor-pointer text-(--ui-text-tertiary)">Last {tail.length} lines</summary>
          <pre className="max-h-48 overflow-auto whitespace-pre-wrap text-xs text-(--ui-text-secondary)">
            {tail.join('\n')}
          </pre>
        </details>
      ) : null}
      {readError ? (
        <div className="text-destructive">The question could not be read: {readError}</div>
      ) : null}
      {prompt && !token && !readError ? (
        <div className="text-(--ui-text-secondary)">
          The question has no readable text yet, so it cannot be answered here. It is read again shortly.
        </div>
      ) : null}
      {heldText && !disabledReason ? <div className="text-(--ui-text-secondary)">{heldText}</div> : null}
      {changed ? (
        <div className="text-(--ui-text-secondary)">
          The question changed. Your typed answer was cleared. Read the new question first.
        </div>
      ) : null}
      {suggested.length ? (
        <div className="flex items-center gap-1">
          <span className="text-(--ui-text-tertiary)">Sends at once:</span>
          {suggested.map(s => (
            <Button
              key={`${s.label}:${s.send}`}
              variant="chip"
              size="xs"
              disabled={off}
              title={why || `Sends "${s.send}" now`}
              onClick={() => send(s.send)}
            >
              {s.label}
            </Button>
          ))}
        </div>
      ) : null}
      <div className="flex gap-2">
        <Input
          value={answer}
          placeholder="Answer"
          onChange={(e: React.ChangeEvent<HTMLInputElement>) => {
            setAnswer(e.target.value)
            setChanged(false)
          }}
        />
        <Button
          size="sm"
          disabled={off || !answer.trim()}
          title={why || undefined}
          onClick={() => send(answer)}
        >
          Answer
        </Button>
      </div>
    </div>
  )
}
