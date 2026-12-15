// CAO Shelf page for the Hermes desktop.
// Loaded uncompiled from ~/.hermes/desktop-plugins/cao-shelf/plugin.js, so this
// file is plain JavaScript (jsx() calls, no JSX syntax). It polls the plugin
// API, which polls cao-server.

import { Badge, Button, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, EmptyState, Input, ROUTES_AREA, SIDEBAR_NAV_AREA, StatusDot, Textarea } from '@hermes/plugin-sdk'
import { useEffect, useRef, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const TIERS = [
  ['needs_you', 'Needs you'],
  ['live', 'Live'],
  ['parked', 'Parked'],
  ['stale', 'Stale']
]

const TONE = {
  processing: 'good',
  waiting_user_answer: 'warn',
  error: 'bad',
  completed: 'muted',
  idle: 'muted',
  unknown: 'muted'
}

// How the page names each ask delivery code (cao_shelf actions._delivery).
const DELIVERY = {
  delivered: 'delivered',
  pending: 'queued until the conductor is idle',
  failed: 'failed',
  unknown: 'not confirmed'
}

// How the page names each stop outcome (cao_shelf actions._stop_one), as the Kiro page does.
const OUTCOME = {
  stopped: 'stopped',
  skipped_changed: 'skipped, it changed since the list was made',
  skipped_working: 'skipped, it is working or waiting',
  skipped_not_in_plan: 'skipped, it was not in the list',
  not_found: 'already gone',
  failed: 'failed'
}

const HELPER_CHIPS = 5

// The backend caches a prompt tail for 10 s (actions.PROMPT_CACHE_SECONDS); read it again after that.
const PROMPT_REFRESH_MS = 10000

let pluginCtx = null

function rest(path, options) {
  return pluginCtx.rest(path, options)
}

function messageOf(err) {
  if (err && err.error && err.error.message) return err.error.message
  if (err && err.message) return String(err.message)
  return String(err)
}

function keyOf() {
  const bytes = new Uint8Array(16)
  crypto.getRandomValues(bytes)
  return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('')
}

function ShelfPage() {
  const [shelf, setShelf] = useState(null)
  const [loadError, setLoadError] = useState('')
  const [showStale, setShowStale] = useState(false)
  const [notice, setNotice] = useState('')
  const [startOpen, setStartOpen] = useState(false)

  useEffect(() => {
    let gone = false
    const load = () => {
      rest('/shelf')
        .then(data => {
          if (gone) return
          setShelf(data)
          setLoadError('')
        })
        .catch(err => {
          if (!gone) setLoadError(messageOf(err))
        })
    }
    load()
    const stop = pluginCtx.setInterval(load, 5000)
    return () => {
      gone = true
      stop()
    }
  }, [])

  const sessions = (shelf && shelf.sessions) || []
  const visible = sessions.filter(s => showStale || s.tier !== 'stale')
  const cao = (shelf && shelf.cao) || {}
  // CAO down and never read: the empty list is not "no sessions". The poller marks even an empty
  // first-failure shelf stale on the next failure, so last_good_at (null until a read succeeds)
  // decides, not stale_snapshot.
  const everRead = Boolean(shelf && shelf.last_good_at)
  const noSnapshot = Boolean(shelf) && !cao.reachable && !everRead
  // Actions stay off while CAO or this plugin's API is not answering; the line above says why.
  const disabledReason = loadError
    ? 'The CAO Shelf API is not answering.'
    : shelf && !cao.reachable
      ? 'CAO is not reachable.'
      : ''

  return jsxs('div', {
    className: 'flex h-full flex-col gap-3 overflow-auto p-4 text-sm text-(--ui-text-primary)',
    children: [
      jsxs('div', {
        className: 'flex items-center justify-between gap-2',
        children: [
          jsxs('div', {
            children: [
              jsx('div', { className: 'text-base font-medium', children: 'CAO Shelf' }),
              jsx('div', {
                className: 'text-(--ui-text-tertiary)',
                children: cao.reachable
                  ? `${cao.base_url} · ${cao.version || 'CAO'}`
                  : `CAO unreachable${cao.error ? `: ${cao.error.message}` : ''}`
              })
            ]
          }),
          jsxs('div', {
            className: 'flex items-center gap-2',
            children: [
              jsx(Button, {
                variant: 'outline',
                size: 'sm',
                onClick: () => setShowStale(v => !v),
                children: showStale ? 'Hide stale' : 'Show stale'
              }),
              jsx(Button, {
                size: 'sm',
                disabled: !shelf || Boolean(disabledReason),
                title: disabledReason || undefined,
                onClick: () => setStartOpen(true),
                children: 'Start session'
              })
            ]
          })
        ]
      }),
      shelf && shelf.stale_snapshot && everRead
        ? jsx('div', {
            className: 'text-(--ui-text-secondary)',
            children: 'Showing the last read. CAO is not answering, so actions are off.'
          })
        : null,
      loadError ? jsx('div', { className: 'text-destructive', children: loadError }) : null,
      notice ? jsx('div', { className: 'text-(--ui-text-secondary)', children: notice }) : null,
      shelf && shelf.counts
        ? jsx('div', {
            className: 'text-(--ui-text-tertiary)',
            children: TIERS.map(([id, label]) => `${label} ${(shelf.counts.by_tier && shelf.counts.by_tier[id]) || 0}`).join(' · ')
          })
        : null,
      !shelf
        ? jsx(EmptyState, { title: 'Reading CAO…' })
        : noSnapshot
          ? jsx(EmptyState, {
              title: 'CAO is not reachable',
              description: `Sessions cannot be read${cao.base_url ? ` from ${cao.base_url}` : ''}. Check that cao-server is running. Actions are off until it answers.`
            })
        : visible.length === 0
          ? jsx(EmptyState, {
              title: 'No sessions',
              description: 'Start one here, or launch one with cao. Stale sessions are hidden.'
            })
          : TIERS.filter(([id]) => showStale || id !== 'stale').map(([id, label]) => {
              const rows = visible.filter(s => s.tier === id)
              if (!rows.length) return null
              return jsxs('section', {
                className: 'flex flex-col gap-2',
                children: [
                  jsx('div', { className: 'text-xs font-medium text-(--ui-text-tertiary)', children: label }),
                  ...rows.map(session =>
                    jsx(SessionCard, { session, disabledReason, onNotice: setNotice }, session.name)
                  )
                ]
              }, id)
            }),
      startOpen
        ? jsx(StartDialog, { onClose: () => setStartOpen(false), onNotice: setNotice })
        : null
    ]
  })
}

function SessionCard({ session, disabledReason, onNotice }) {
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(false)
  const [plan, setPlan] = useState(null)
  const conductor = session.conductor
  const waiting = [conductor, ...(session.helpers || [])].filter(
    t => t && t.status === 'waiting_user_answer'
  )

  const ask = () => {
    if (!conductor || !text.trim()) return
    setBusy(true)
    rest(`/sessions/${encodeURIComponent(session.name)}/ask`, {
      method: 'POST',
      body: { message: text.trim(), conductor_id: conductor.id }
    })
      .then(res => {
        if (res && res.error) throw res
        onNotice(`${session.name}: ${DELIVERY[res.delivery] || DELIVERY.unknown}`)
        setText('')
      })
      .catch(err => onNotice(messageOf(err)))
      .finally(() => setBusy(false))
  }

  const stop = () => {
    setBusy(true)
    rest('/stop/plan', { method: 'POST', body: { scope: 'named', sessions: [session.name] } })
      .then(res => {
        if (res && res.error) throw res
        setPlan(res)
      })
      .catch(err => onNotice(messageOf(err)))
      .finally(() => setBusy(false))
  }

  return jsxs('div', {
    className: 'flex flex-col gap-2 rounded-[4px] p-3 shadow-[inset_0_0_0_1px_var(--ui-stroke-secondary)]',
    children: [
      jsxs('div', {
        className: 'flex items-center justify-between gap-2',
        children: [
          jsxs('div', {
            className: 'flex items-center gap-2',
            children: [
              jsx(StatusDot, { tone: TONE[conductor && conductor.status] || 'muted' }),
              jsx('span', { className: 'font-medium', children: session.name }),
              session.conductor_missing ? jsx(Badge, { variant: 'destructive', children: 'no conductor' }) : null,
              conductor
                ? jsx('span', {
                    className: 'text-(--ui-text-tertiary)',
                    children: `${conductor.profile || ''} · ${conductor.status}`
                  })
                : null
            ]
          }),
          jsx(Button, {
            variant: 'destructiveOutline',
            size: 'xs',
            disabled: busy || Boolean(disabledReason),
            title: disabledReason || undefined,
            onClick: stop,
            children: 'Stop…'
          })
        ]
      }),
      (session.helpers || []).length
        ? jsx('div', {
            className: 'flex flex-wrap gap-1',
            children: [
              ...session.helpers.slice(0, HELPER_CHIPS).map(h =>
                jsxs(Badge, {
                  variant: h.orphan ? 'destructive' : h.status === 'waiting_user_answer' ? 'warn' : 'muted',
                  children: [
                    h.orphan ? 'orphan ' : '',
                    h.label || h.id,
                    ' ',
                    h.status
                  ]
                }, h.id)
              ),
              session.helpers.length > HELPER_CHIPS
                ? jsx(Badge, {
                    variant: 'muted',
                    title: session.helpers.slice(HELPER_CHIPS).map(h => `${h.orphan ? 'orphan ' : ''}${h.label || h.id} ${h.status}`).join(', '),
                    children: `+${session.helpers.length - HELPER_CHIPS} more`
                  }, 'more')
                : null
            ]
          })
        : null,
      conductor && !session.conductor_missing
        ? jsxs('div', {
            className: 'flex gap-2',
            children: [
              jsx(Input, {
                value: text,
                placeholder: 'Ask the conductor',
                onChange: e => setText(e.target.value)
              }),
              jsx(Button, {
                size: 'sm',
                disabled: busy || !text.trim() || Boolean(disabledReason),
                title: disabledReason || undefined,
                onClick: ask,
                children: 'Ask'
              })
            ]
          })
        : null,
      ...waiting.map(t => jsx(AnswerBox, { terminal: t, disabledReason, onNotice }, t.id)),
      plan ? jsx(StopDialog, { session, plan, onClose: () => setPlan(null), onNotice }) : null
    ]
  })
}

function AnswerBox({ terminal, disabledReason, onNotice }) {
  const [prompt, setPrompt] = useState(null)
  const [readError, setReadError] = useState('')
  const [changed, setChanged] = useState(false)
  const [answer, setAnswer] = useState('')
  const [busy, setBusy] = useState(false)
  // bumped to read the prompt again at once: after prompt_changed, and after an answer
  const [reads, setReads] = useState(0)
  const shown = useRef('')
  const typed = useRef('')
  typed.current = answer

  // The question lives in the terminal tail, not in the shelf, so it is read again when the
  // terminal moves (its last_active) and every PROMPT_REFRESH_MS while it waits: the same terminal
  // can reach its next question between two shelf polls with the same id and status.
  useEffect(() => {
    let gone = false
    // The terminal moved, or was just answered: what it showed before is not answerable now.
    setPrompt(null)
    const read = () => {
      rest(`/terminals/${encodeURIComponent(terminal.id)}/prompt`)
        .then(data => {
          if (gone) return
          if (data && data.error) throw data
          const text = ((data && data.tail) || []).join('\n')
          // prompt_token names the prompt (CAO's status_generation and a hash of the whole
          // output), so the same text asked again also counts as a new question.
          // Only a read with a token names a question. A read without one (the terminal is
          // working, or shows no readable text) must not reset what the user last saw, or a
          // draft typed for that question would survive into the next one.
          const seen = data && typeof data.prompt_token === 'string' ? data.prompt_token : ''
          if (seen && shown.current && seen !== shown.current && typed.current.trim()) {
            // The typed answer was for the question that has just gone: drop it.
            setAnswer('')
            setChanged(true)
          }
          if (seen) shown.current = seen
          setPrompt(data)
          setReadError('')
        })
        .catch(err => {
          if (gone) return
          // Keep shown.current: the next good read must still be compared with the question the
          // user last saw, or a typed answer for it would survive a read error into a new question.
          setPrompt(null)
          setReadError(messageOf(err))
        })
    }
    read()
    const stop = pluginCtx.setInterval(read, PROMPT_REFRESH_MS)
    return () => {
      gone = true
      stop()
    }
  }, [terminal.id, terminal.last_active, reads])

  // The backend sends an answer only to the prompt this token names (cao_shelf Actions.answer).
  const token = (prompt && typeof prompt.prompt_token === 'string' && prompt.prompt_token) || ''

  const send = text => {
    const value = (text || '').trim()
    if (!value || busy || disabledReason || !token) return
    setBusy(true)
    rest(`/terminals/${encodeURIComponent(terminal.id)}/answer`, {
      method: 'POST',
      body: { answer: value, expect_status: 'waiting_user_answer', prompt_token: token }
    })
      .then(res => {
        if (res && res.error) throw res
        onNotice(`${terminal.label || terminal.id}: answered`)
        setAnswer('')
        setChanged(false)
        setReads(n => n + 1)
      })
      .catch(err => {
        const code = err && err.error && err.error.code
        if (code === 'prompt_changed') {
          // The terminal asks something else now. Show that, and make the user answer it.
          setAnswer('')
          setChanged(true)
          setReads(n => n + 1)
          onNotice(`${terminal.label || terminal.id} asks something new. Nothing was sent.`)
        } else if (code === 'already_answered') {
          setAnswer('')
          setReads(n => n + 1)
          onNotice(`${terminal.label || terminal.id} was answered moments ago. Nothing was sent.`)
        } else
          onNotice(
            code === 'not_waiting' ? `${terminal.label || terminal.id} is no longer waiting. Nothing was sent.` : messageOf(err)
          )
      })
      .finally(() => setBusy(false))
  }

  const tail = (prompt && prompt.tail) || []
  const question = [...tail].reverse().find(line => line.trim() !== '')
  // {label, send} pairs from cao_shelf.prompts.suggest; anything else is not offered.
  const suggested = ((prompt && prompt.suggested) || []).filter(
    s => s && typeof s.label === 'string' && typeof s.send === 'string'
  )
  const off = busy || Boolean(disabledReason) || !token
  return jsxs('div', {
    className: 'flex flex-col gap-1',
    children: [
      jsx('div', {
        className: 'text-(--ui-text-secondary)',
        children: question
          ? `${terminal.label || terminal.id} asks: ${question.length > 140 ? `${question.slice(0, 140)}…` : question}`
          : `${terminal.label || terminal.id} is waiting`
      }),
      tail.length
        ? jsxs('details', {
            children: [
              jsx('summary', { className: 'cursor-pointer text-(--ui-text-tertiary)', children: `Last ${tail.length} lines` }),
              jsx('pre', {
                className: 'max-h-48 overflow-auto whitespace-pre-wrap text-xs text-(--ui-text-secondary)',
                children: tail.join('\n')
              })
            ]
          })
        : null,
      readError ? jsx('div', { className: 'text-destructive', children: `The question could not be read: ${readError}` }) : null,
      prompt && !token && !readError
        ? jsx('div', {
            className: 'text-(--ui-text-secondary)',
            children: 'The question has no readable text yet, so it cannot be answered here. It is read again shortly.'
          })
        : null,
      changed
        ? jsx('div', {
            className: 'text-(--ui-text-secondary)',
            children: 'The question changed. Your typed answer was cleared. Read the new question first.'
          })
        : null,
      suggested.length
        ? jsxs('div', {
            className: 'flex items-center gap-1',
            children: [
              jsx('span', { className: 'text-(--ui-text-tertiary)', children: 'Sends at once:' }),
              ...suggested.map(s =>
                jsx(Button, {
                  variant: 'chip',
                  size: 'xs',
                  disabled: off,
                  title: disabledReason || `Sends "${s.send}" now`,
                  onClick: () => send(s.send),
                  children: s.label
                }, `${s.label}:${s.send}`)
              )
            ]
          })
        : null,
      jsxs('div', {
        className: 'flex gap-2',
        children: [
          jsx(Input, {
            value: answer,
            placeholder: 'Answer',
            onChange: e => {
              setAnswer(e.target.value)
              setChanged(false)
            }
          }),
          jsx(Button, {
            size: 'sm',
            disabled: off || !answer.trim(),
            title: disabledReason || undefined,
            onClick: () => send(answer),
            children: 'Answer'
          })
        ]
      })
    ]
  })
}

function StopDialog({ session, plan, onClose, onNotice }) {
  const row = (plan.sessions || []).find(s => s.name === session.name)
  const [busy, setBusy] = useState(false)
  // A working or waiting session is stopped only after the user ticks the acknowledgement;
  // the backend skips it otherwise (actions._stop_one, skipped_working).
  const needAck = Boolean(row && row.working)
  const [ack, setAck] = useState(false)
  const confirm = () => {
    if (!row || (needAck && !ack)) return
    setBusy(true)
    rest('/stop/execute', {
      method: 'POST',
      body: {
        plan_id: plan.plan_id,
        sessions: [
          needAck
            ? { name: row.name, last_active: row.last_active, acknowledge_working: true }
            : { name: row.name, last_active: row.last_active }
        ]
      }
    })
      .then(res => {
        if (res && res.error) throw res
        const one = (res.results || [])[0]
        const said = one ? OUTCOME[one.outcome] || one.outcome : 'not confirmed'
        onNotice(`${session.name}: ${said}${one && one.message ? ` (${one.message})` : ''}`)
        onClose()
      })
      .catch(err => onNotice(messageOf(err)))
      .finally(() => setBusy(false))
  }
  const terminals = (row && row.terminals) || []
  return jsx(Dialog, {
    open: true,
    onOpenChange: open => {
      if (!open && !busy) onClose()
    },
    children: jsxs(DialogContent, {
      children: [
        jsxs(DialogHeader, {
          children: [
            jsx(DialogTitle, { children: `Stop ${session.name}?` }),
            jsx(DialogDescription, {
              children: row && row.working
                ? 'This session is working or waiting for an answer. Stopping ends it in CAO.'
                : 'Stopping ends this session and its terminals in CAO.'
            })
          ]
        }),
        jsx('div', {
          className: 'text-(--ui-text-secondary)',
          children: terminals.map(t => `${t.role} ${t.label || t.id} (${t.status})`).join(', ') || 'No terminals listed.'
        }),
        needAck
          ? jsxs('label', {
              className: 'flex items-center gap-2',
              children: [
                jsx('input', {
                  type: 'checkbox',
                  checked: ack,
                  disabled: busy,
                  onChange: e => setAck(e.target.checked)
                }),
                jsx('span', { children: 'I understand this throws away work in progress.' })
              ]
            })
          : null,
        jsxs(DialogFooter, {
          children: [
            jsx(Button, { variant: 'outline', disabled: busy, onClick: onClose, children: 'Cancel' }),
            jsx(Button, {
              variant: 'destructive',
              disabled: busy || !row || (needAck && !ack),
              onClick: confirm,
              children: 'Stop session'
            })
          ]
        })
      ]
    })
  })
}

function StartDialog({ onClose, onNotice }) {
  const [profiles, setProfiles] = useState([])
  const [profile, setProfile] = useState('')
  const [directory, setDirectory] = useState('')
  const [name, setName] = useState('')
  const [message, setMessage] = useState('')
  const [idem, setIdem] = useState(keyOf)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    rest('/profiles')
      .then(data => {
        const rows = (data && data.profiles) || []
        setProfiles(rows)
        if (rows[0]) setProfile(rows[0].name)
      })
      .catch(err => setError(messageOf(err)))
  }, [])

  const start = () => {
    setBusy(true)
    setError('')
    const body = {
      idempotency_key: idem,
      agent_profile: profile,
      working_directory: directory.trim()
    }
    if (name.trim()) body.name = name.trim()
    if (message.trim()) body.message = message.trim()
    rest('/sessions', { method: 'POST', body })
      .then(res => {
        if (res && res.error) throw res
        onNotice(`Started ${res.session || 'session'}`)
        onClose()
      })
      .catch(err => setError(messageOf(err)))
      .finally(() => setBusy(false))
  }

  return jsx(Dialog, {
    open: true,
    onOpenChange: open => {
      if (!open && !busy) onClose()
    },
    children: jsxs(DialogContent, {
      children: [
        jsxs(DialogHeader, {
          children: [
            jsx(DialogTitle, { children: 'Start session' }),
            jsx(DialogDescription, { children: 'Launches one CAO session. Nothing is sent until you press Start.' })
          ]
        }),
        jsxs('label', {
          className: 'flex flex-col gap-1',
          children: [
            'Profile',
            jsx('select', {
              className: 'bg-transparent p-1 text-(--ui-text-primary)',
              value: profile,
              onChange: e => setProfile(e.target.value),
              children: profiles.map(p => jsx('option', { value: p.name, children: p.name }, p.name))
            })
          ]
        }),
        jsx(Input, {
          value: directory,
          placeholder: 'Working directory',
          onChange: e => setDirectory(e.target.value)
        }),
        jsx(Input, {
          value: name,
          placeholder: 'Name (optional)',
          onChange: e => setName(e.target.value)
        }),
        jsx(Textarea, {
          value: message,
          placeholder: 'First message (optional)',
          onChange: e => setMessage(e.target.value)
        }),
        error ? jsx('div', { className: 'text-destructive', children: error }) : null,
        jsxs(DialogFooter, {
          children: [
            jsx(Button, { variant: 'outline', disabled: busy, onClick: onClose, children: 'Cancel' }),
            jsx(Button, {
              disabled: busy || !profile || !directory.trim(),
              onClick: start,
              children: 'Start'
            })
          ]
        })
      ]
    })
  })
}

export default {
  id: 'cao-shelf',
  name: 'CAO Shelf',
  register(ctx) {
    pluginCtx = ctx
    ctx.register({
      id: 'page',
      area: ROUTES_AREA,
      data: { path: '/cao-shelf' },
      render: () => jsx(ShelfPage, {})
    })
    ctx.register({
      id: 'nav',
      area: SIDEBAR_NAV_AREA,
      data: { path: '/cao-shelf', label: 'CAO Shelf', codicon: 'layers' }
    })
  }
}
