import { Button, Input } from '@hermes/plugin-sdk'
import { useEffect, useId, useState } from 'react'
import type { Config } from 'shelf-core-ui/types'
import { messageOf } from '../api'
import { useShelfCtx } from '../context'
import { useHoldPage } from '../owner'

const REMEMBER = 'Remember closed helpers (ids and times only, no text)'

/** The backend's config: the CAO address, the poll period, the tier thresholds and the ledger. */
export function Settings({ onClose }: { onClose: () => void }) {
  const { api, announce, refresh } = useShelfCtx()
  // a form with edits and maybe a pending save: while it is open the page keeps its kind, as a
  // dialog does (Settings is on the one-machine page only)
  useHoldPage()
  const id = useId()
  const [cfg, setCfg] = useState<Config | null>(null)
  const [error, setError] = useState('')
  const [saved, setSaved] = useState(false)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let dead = false
    api
      .getConfig()
      .then(c => { if (!dead) setCfg(c) })
      .catch(e => { if (!dead) setError(messageOf(e)) })
    return () => { dead = true }
  }, [api])

  const set = <K extends keyof Config>(k: K, v: Config[K]) => {
    if (busy) return // the fields are off while a save is pending
    if (cfg) setCfg({ ...cfg, [k]: v })
    setSaved(false)
  }
  // an empty or non-number field is sent as 0, which the backend refuses with its own range message
  const num = (s: string) => (s === '' || Number.isNaN(Number(s)) ? 0 : Number(s))

  const save = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!cfg || busy) return
    setError('')
    setSaved(false)
    setBusy(true)
    try {
      const c = await api.putConfig(cfg)
      setCfg(c)
      setSaved(true)
      announce('Settings saved.')
      refresh()
    } catch (err) {
      setError(messageOf(err) || 'Settings were not saved.')
    } finally {
      setBusy(false)
    }
  }

  const field = 'flex flex-col gap-1'
  return (
    <form
      className="flex flex-col gap-2 rounded-[4px] p-3 shadow-[inset_0_0_0_1px_var(--ui-stroke-secondary)]"
      aria-label="Settings"
      onSubmit={save}
      onKeyDown={e => { if (e.key === 'Escape') onClose() }}
    >
      <div className="font-medium">Settings</div>
      {!cfg && !error ? <div className="text-(--ui-text-tertiary)">Loading…</div> : null}
      {cfg ? (
        // off while a save is pending, so an edit made then cannot be overwritten by the answer
        <fieldset className="contents" disabled={busy}>
          <div className={field}>
            <label htmlFor={`${id}-u`}>CAO address</label>
            <Input id={`${id}-u`} value={cfg.cao_url} aria-describedby={`${id}-uh`} onChange={e => set('cao_url', e.target.value)} />
            <small id={`${id}-uh`} className="text-(--ui-text-tertiary)">
              Must be http and loopback only: 127.0.0.1, localhost or ::1. Anything else is refused.
            </small>
          </div>
          <div className={field}>
            <label htmlFor={`${id}-s`}>Refresh every (seconds, 3 to 60)</label>
            <Input id={`${id}-s`} type="number" min={3} max={60} value={cfg.poll_seconds} onChange={e => set('poll_seconds', num(e.target.value))} />
          </div>
          <div className={field}>
            <label htmlFor={`${id}-w`}>Warm below (hours, 0.25 to 24)</label>
            <Input id={`${id}-w`} type="number" step="any" min={0.25} max={24} value={cfg.warm_hours} onChange={e => set('warm_hours', num(e.target.value))} />
          </div>
          <div className={field}>
            <label htmlFor={`${id}-t`}>Stale from (hours, 2 to 720)</label>
            <Input id={`${id}-t`} type="number" step="any" min={2} max={720} value={cfg.stale_hours} onChange={e => set('stale_hours', num(e.target.value))} />
          </div>
          <label className="flex items-center gap-2">
            <input type="checkbox" checked={cfg.persist_history} onChange={e => set('persist_history', e.target.checked)} />
            {REMEMBER}
          </label>
        </fieldset>
      ) : null}
      {error ? <div className="text-destructive" role="alert">{error}</div> : null}
      {saved ? <div role="status">Saved.</div> : null}
      <div className="flex gap-2">
        <Button type="submit" size="sm" disabled={!cfg || busy}>
          Save
        </Button>
        {/* type=button: a button in a form submits it by default, and Close must not save */}
        <Button type="button" variant="outline" size="sm" onClick={onClose}>
          Close
        </Button>
      </div>
    </form>
  )
}
