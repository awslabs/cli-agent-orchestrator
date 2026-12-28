import { ErrorNotice, Input, Modal } from '@kirocrew/app-sdk/ui'
import { useEffect, useId, useState } from 'react'
import { toShelfError } from '../api'
import { relayErrorText, useOpenChat } from '../chat'
import { useShelfCtx } from '../context'
import { modelNotApplied, modelProblem, NAME_RE, newStartKey, startModel } from 'shelf-core-ui/logic/shelf'
import type { Profiles } from 'shelf-core-ui/types'
import { Button } from './Button'
import { Select } from './kit'
import { RiskText } from './RelayDialog'

export { newStartKey } from 'shelf-core-ui/logic/shelf'

export function StartDialog({ onClose }: { onClose: () => void }) {
  const { api, announce, refresh } = useShelfCtx()
  const id = useId()
  const [profiles, setProfiles] = useState<Profiles['profiles'] | null>(null)
  const [error, setError] = useState<string | null>(null)
  // set when the session started but CAO did not apply the chosen model: the dialog stays open to say so.
  // slotKey and chatTitle are set when the Start also made a remote control chat.
  const [notApplied, setNotApplied] = useState<{ text: string; slotKey?: string; chatTitle?: string } | null>(null)
  const [profile, setProfile] = useState('')
  const [provider, setProvider] = useState('')
  const [cwd, setCwd] = useState('')
  const [message, setMessage] = useState('')
  const [name, setName] = useState('')
  const [model, setModel] = useState('')
  const [busy, setBusy] = useState(false)
  const [remote, setRemote] = useState(false)
  const [accepted, setAccepted] = useState(false)
  const [key] = useState(newStartKey)
  const openChat = useOpenChat()

  useEffect(() => {
    let dead = false
    api
      .profiles()
      .then((r) => {
        if (dead) return
        setProfiles(r.profiles)
        if (r.profiles[0]) setProfile((p) => p || r.profiles[0].name)
      })
      .catch((e) => !dead && setError(toShelfError(e).message || 'Profiles could not be read.'))
    return () => {
      dead = true
    }
  }, [api])

  const nameBad = name !== '' && !NAME_RE.test(name)
  const modelBad = modelProblem(model)
  // the host Select has no `required`: Start stays off until a profile is chosen
  const complete = profile !== '' && cwd.trim() !== '' && !nameBad && !modelBad && (!remote || accepted)
  const ready = complete && !busy
  // a part-filled form ignores Escape and a backdrop click; Cancel and the X still close it
  const dirty = provider !== '' || cwd !== '' || message !== '' || name !== '' || model !== '' || remote
  const chosen = profiles?.find((p) => p.name === profile)

  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!ready) return
    setBusy(true)
    setError(null)
    const chosenModel = startModel(model)
    const fields = {
      idempotency_key: key,
      agent_profile: profile,
      working_directory: cwd.trim(),
      ...(provider.trim() ? { provider: provider.trim() } : {}),
      ...(name ? { name } : {}),
      ...(chosenModel !== undefined ? { model: chosenModel } : {}),
    }
    if (remote) {
      // the handshake is the session's first message; the owner's first message goes through the chat
      try {
        const r = await api.relayCreate({ start: fields, acknowledge_risk: true })
        const warning = chosenModel && r.model_honored === false ? modelNotApplied(r.session, chosenModel) : null
        refresh()
        if (warning) {
          // the chat does not open by itself here: opening it leaves the page before the owner reads this
          announce(warning)
          setNotApplied({ text: warning, slotKey: r.slot_key, chatTitle: r.title })
          setBusy(false)
          return
        }
        if (openChat) {
          openChat(r.slot_key)
          announce(`Session ${r.session} started; its remote control chat is open`)
        } else {
          announce(`Session ${r.session} started. Open the chat "${r.title}" from the Kiro Crew sidebar.`)
        }
        onClose()
      } catch (err) {
        setError(relayErrorText(toShelfError(err)))
        setBusy(false)
      }
      return
    }
    try {
      const r = await api.start({ ...fields, ...(message.trim() ? { message: message.trim() } : {}) })
      const warning = chosenModel && r.model_honored === false ? modelNotApplied(r.session, chosenModel) : null
      announce(warning ?? `Session ${r.session} started`)
      refresh()
      if (warning) {
        setNotApplied({ text: warning })
        setBusy(false)
      } else onClose()
    } catch (err) {
      setError(toShelfError(err).message || 'The session was not started.')
      setBusy(false)
    }
  }

  const formId = `${id}-f`
  const chatKey = notApplied?.slotKey
  const footer = notApplied ? (
    // the session has started: nothing here can start it a second time
    <div className="cs-actions">
      <Button onClick={onClose} primary={!(openChat && chatKey)}>
        Close
      </Button>
      {openChat && chatKey ? (
        <Button
          primary
          onClick={() => {
            openChat(chatKey)
            onClose()
          }}
        >
          Open chat
        </Button>
      ) : null}
    </div>
  ) : (
    <div className="cs-actions">
      <Button onClick={onClose}>Cancel</Button>
      <Button type="submit" form={formId} primary disabled={!complete} busy={busy}>
        {busy ? 'Starting...' : 'Start'}
      </Button>
    </div>
  )

  if (notApplied) {
    return (
      <Modal open onClose={onClose} title="Start a session" maxWidth={520} footer={footer}>
        {/* a caution, not an error: the session started; CAO did not apply the model */}
        <div className="cs-notice" data-tone="warn" role="status">
          {notApplied.text}
        </div>
        {notApplied.chatTitle && !openChat ? (
          <p className="cs-small">Open the chat "{notApplied.chatTitle}" from the Kiro Crew sidebar.</p>
        ) : null}
      </Modal>
    )
  }

  return (
    <Modal open onClose={onClose} title="Start a session" maxWidth={520} guardAccidentalDismiss={dirty} dismissDisabled={busy} footer={footer}>
      <small className="cs-small">Nothing is sent until you press Start.</small>
      <form id={formId} onSubmit={submit}>
        <span className="cs-field">Profile</span>
        <Select
          aria-label="Profile"
          className="cs-select"
          options={profiles?.map((p) => p.name) ?? []}
          value={profile}
          // '' is never a choice here (the clear row shows only while the list is off). The host's Radix
          // select reports '' once while its options register, which would undo the preselected profile.
          onChange={(v) => v && setProfile(v)}
          clearLabel={profiles === null ? 'Loading profiles...' : profiles.length === 0 ? 'No profiles found' : undefined}
          disabled={!profiles || profiles.length === 0}
        />
        {chosen?.description ? <small className="cs-help">{chosen.description}</small> : null}
        <label className="cs-field" htmlFor={`${id}-v`}>
          Provider (optional)
        </label>
        <Input id={`${id}-v`} className="cs-input" value={provider} placeholder={chosen?.provider ?? 'profile default'} onChange={(e) => setProvider(e.target.value)} />
        <label className="cs-field" htmlFor={`${id}-d`}>
          Working directory (required)
        </label>
        <Input id={`${id}-d`} className="cs-input" value={cwd} onChange={(e) => setCwd(e.target.value)} required />
        {remote ? (
          <small className="cs-help">Your first message goes through the relay chat. The session&apos;s first message is the remote-control handshake.</small>
        ) : (
          <>
            <label className="cs-field" htmlFor={`${id}-m`}>
              First message (optional)
            </label>
            <textarea id={`${id}-m`} className="cs-textarea" rows={3} maxLength={8000} value={message} onChange={(e) => setMessage(e.target.value)} />
          </>
        )}
        <label className="cs-field" htmlFor={`${id}-n`}>
          Session name (optional)
        </label>
        <Input id={`${id}-n`} className="cs-input" value={name} onChange={(e) => setName(e.target.value)} aria-invalid={nameBad} aria-describedby={nameBad ? `${id}-ne` : undefined} />
        {nameBad ? (
          <small id={`${id}-ne`} className="cs-bad" role="alert">
            Letters, digits, dash and underscore only, starting with a letter or digit, up to 59 characters.
          </small>
        ) : null}
        <label className="cs-field" htmlFor={`${id}-o`}>
          Model (optional)
        </label>
        <Input id={`${id}-o`} className="cs-input" value={model} onChange={(e) => setModel(e.target.value)} aria-invalid={!!modelBad} aria-describedby={modelBad ? `${id}-oe` : undefined} />
        <small className="cs-help">Leave empty to use the profile&apos;s model, or the provider&apos;s default.</small>
        {modelBad ? (
          <small id={`${id}-oe`} className="cs-bad" role="alert">
            {modelBad}
          </small>
        ) : null}
        <label className="cs-checkrow">
          <input type="checkbox" className="cs-check" checked={remote} onChange={(e) => setRemote(e.target.checked)} />
          and remote control it
        </label>
        {remote ? (
          <>
            <RiskText shortId={`${id}-risk`} />
            <label className="cs-checkrow">
              <input type="checkbox" className="cs-check" checked={accepted} onChange={(e) => setAccepted(e.target.checked)} aria-describedby={`${id}-risk`} />I accept this risk
            </label>
          </>
        ) : null}
        <ErrorNotice className="cs-gap" message={error} />
      </form>
    </Modal>
  )
}
