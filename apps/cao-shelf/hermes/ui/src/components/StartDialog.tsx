import { Button, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, Input, Textarea } from '@hermes/plugin-sdk'
import { useEffect, useId, useState } from 'react'
import { modelNotApplied, modelProblem, newStartKey, startModel } from 'shelf-core-ui/logic/shelf'
import type { Profiles, StartRequest } from 'shelf-core-ui/types'
import { messageOf } from '../api'
import { useShelfCtx } from '../context'

export function StartDialog({ onClose, onNotice }: {
  onClose: () => void
  onNotice: (msg: string) => void
}) {
  const { api } = useShelfCtx()
  const [profiles, setProfiles] = useState<Profiles['profiles']>([])
  const [profile, setProfile] = useState('')
  const [directory, setDirectory] = useState('')
  const [name, setName] = useState('')
  const [message, setMessage] = useState('')
  const [model, setModel] = useState('')
  const [idem] = useState(newStartKey)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notApplied, setNotApplied] = useState<string | null>(null)
  const id = useId()

  useEffect(() => {
    api.profiles()
      .then(data => {
        const rows = data.profiles || []
        setProfiles(rows)
        if (rows[0]) setProfile(rows[0].name)
      })
      .catch(err => setError(messageOf(err)))
  }, [api])

  const modelBad = modelProblem(model)

  const start = () => {
    setBusy(true)
    setError('')
    const chosenModel = startModel(model)
    // keys that are not set are left out: an empty model lets CAO use the profile's or provider's
    const body: StartRequest = {
      idempotency_key: idem,
      agent_profile: profile,
      working_directory: directory.trim(),
      ...(name.trim() ? { name: name.trim() } : {}),
      ...(message.trim() ? { message: message.trim() } : {}),
      ...(chosenModel !== undefined ? { model: chosenModel } : {}),
    }
    api.start(body)
      .then(res => {
        if (chosenModel && res.model_honored === false) {
          const text = modelNotApplied(res.session || 'session', chosenModel)
          setNotApplied(text)
          onNotice(text)
          setBusy(false)
          return
        }
        onNotice(`Started ${res.session || 'session'}`)
        onClose()
      })
      .catch(err => setError(messageOf(err)))
      .finally(() => setBusy(false))
  }

  if (notApplied) {
    return (
      <Dialog
        open={true}
        onOpenChange={(open: boolean) => { if (!open) onClose() }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Start session</DialogTitle>
            <DialogDescription>{notApplied}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={onClose}>Close</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    )
  }

  return (
    <Dialog
      open={true}
      onOpenChange={(open: boolean) => {
        if (!open && !busy) onClose()
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Start session</DialogTitle>
          <DialogDescription>Launches one CAO session. Nothing is sent until you press Start.</DialogDescription>
        </DialogHeader>
        <label className="flex flex-col gap-1">
          Profile
          <select
            className="bg-transparent p-1 text-(--ui-text-primary)"
            value={profile}
            onChange={(e: React.ChangeEvent<HTMLSelectElement>) => setProfile(e.target.value)}
          >
            {profiles.map(p => <option key={p.name} value={p.name}>{p.name}</option>)}
          </select>
        </label>
        <Input
          value={directory}
          placeholder="Working directory"
          onChange={(e: React.ChangeEvent<HTMLInputElement>) => setDirectory(e.target.value)}
        />
        <Input
          value={name}
          placeholder="Name (optional)"
          onChange={(e: React.ChangeEvent<HTMLInputElement>) => setName(e.target.value)}
        />
        <Textarea
          value={message}
          placeholder="First message (optional)"
          onChange={(e: React.ChangeEvent<HTMLTextAreaElement>) => setMessage(e.target.value)}
        />
        <label htmlFor={`${id}-model`}>Model (optional)</label>
        <Input
          id={`${id}-model`}
          value={model}
          placeholder="Model (optional)"
          onChange={(e: React.ChangeEvent<HTMLInputElement>) => setModel(e.target.value)}
          aria-invalid={!!modelBad}
          aria-describedby={modelBad ? `${id}-model-err` : undefined}
        />
        {modelBad ? (
          <div id={`${id}-model-err`} className="text-destructive" role="alert">{modelBad}</div>
        ) : null}
        {error ? <div className="text-destructive">{error}</div> : null}
        <DialogFooter>
          <Button variant="outline" disabled={busy} onClick={onClose}>Cancel</Button>
          <Button
            disabled={busy || !profile || !directory.trim() || Boolean(modelBad)}
            onClick={start}
          >
            Start
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
