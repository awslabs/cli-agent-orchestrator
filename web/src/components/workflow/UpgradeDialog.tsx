// UpgradeDialog — rewrite one YAML workflow in the current format.
//
// On open it reads `GET /workflows/{name}/upgrade`, which returns the file as it
// is and the file as the upgrade would write it, without changing anything. The
// dialog shows the two side by side, names the keys the upgrade drops, and warns
// when the file has comments, because the rewritten file does not keep them.
//
// Save posts the preview's `content_hash` back. The server recomputes the
// upgraded text from the file itself, so only that hash travels: a file edited
// since the preview comes back as a 409, and the dialog asks for it to be
// opened again instead of writing over the change.

import { useEffect, useRef, useState } from 'react'
import { AlertTriangle, ArrowUpCircle, Loader2, X } from 'lucide-react'
import { api, type ApiError, type WorkflowUpgradePreview } from '../../api'

export interface UpgradeDialogProps {
  name: string
  onClose: () => void
  /** Called after the upgrade is written, so the page re-reads the workflow. */
  onUpgraded: (name: string) => void
}

export const UPGRADE_STALE_MESSAGE =
  'This workflow changed since the upgrade was shown. Close this and open the upgrade again.'

/**
 * Whether a failed upgrade is the file changing after its preview. The server says so
 * with `kind: stale_hash`; a 409 with no kind (an older server) is read as stale too.
 */
export function isStaleUpgrade(err: ApiError | undefined): boolean {
  return err?.status === 409 && (err.kind === undefined || err.kind === 'stale_hash')
}

/** The inline message for a failed upgrade. */
export function describeUpgradeError(err: ApiError | undefined, name: string): string {
  if (err?.status === 404) return `No workflow named '${name}' exists any more.`
  // Only a stale file is fixed by reopening. Another 409 (a .py file with the same
  // name, a file outside the workflows folder) shows the server's reason.
  if (isStaleUpgrade(err)) return UPGRADE_STALE_MESSAGE
  return err?.detail || err?.message || 'Failed to upgrade this workflow.'
}

function Source({ title, text, testid }: { title: string; text: string; testid: string }) {
  return (
    <div className="min-w-0">
      <h3 className="mb-1 text-[11px] font-semibold uppercase tracking-wider text-gray-500">{title}</h3>
      <pre
        data-testid={testid}
        className="max-h-80 overflow-auto rounded-lg border border-gray-800 bg-gray-950 p-2 font-mono text-[11px] leading-relaxed text-gray-300"
      >
        {text}
      </pre>
    </div>
  )
}

export function UpgradeDialog({ name, onClose, onUpgraded }: UpgradeDialogProps) {
  const [preview, setPreview] = useState<WorkflowUpgradePreview | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const closeRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    let cancelled = false
    setPreview(null)
    setLoadError(null)
    api.previewWorkflowUpgrade(name)
      .then(result => { if (!cancelled) setPreview(result) })
      .catch((e: ApiError) => { if (!cancelled) setLoadError(describeUpgradeError(e, name)) })
    return () => { cancelled = true }
  }, [name])

  // Escape closes the dialog, except while the write is in flight: Close and
  // Cancel are disabled then, and Escape follows them.
  const savingRef = useRef(false)
  savingRef.current = saving
  useEffect(() => {
    closeRef.current?.focus()
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      e.stopPropagation()
      if (!savingRef.current) onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  const save = async () => {
    if (!preview || saving) return
    setSaving(true)
    setSaveError(null)
    try {
      await api.upgradeWorkflow(name, preview.content_hash)
      onUpgraded(name)
      onClose()
    } catch (e) {
      setSaveError(describeUpgradeError(e as ApiError, name))
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-6" role="dialog" aria-modal="true" aria-label={`Upgrade ${name}`}>
      <div className="absolute inset-0 bg-black/70" />
      <div className="relative flex max-h-[90vh] w-full max-w-5xl flex-col overflow-hidden rounded-2xl border border-gray-700 bg-[#0d131d] shadow-2xl">
        <header className="flex items-center gap-3 border-b border-gray-800 px-5 py-3">
          <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-amber-900/40">
            <ArrowUpCircle size={18} className="text-amber-300" aria-hidden="true" />
          </div>
          <h2 className="flex-1 text-base font-semibold text-white">
            Upgrade <span className="font-mono">{name}</span>
          </h2>
          <button
            ref={closeRef}
            type="button"
            onClick={saving ? undefined : onClose}
            disabled={saving}
            aria-label="Close upgrade"
            className="rounded p-1 text-gray-400 hover:text-gray-200 disabled:opacity-50"
          >
            <X size={18} aria-hidden="true" />
          </button>
        </header>

        <div className="min-h-0 flex-1 space-y-3 overflow-y-auto px-5 py-4 text-sm">
          {loadError ? (
            <p role="alert" className="text-red-300">{loadError}</p>
          ) : !preview ? (
            <p role="status" className="flex items-center gap-2 text-gray-500">
              <Loader2 size={14} className="animate-spin" aria-hidden="true" /> Reading the upgrade…
            </p>
          ) : (
            <>
              <p className="text-xs text-gray-300" data-testid="upgrade-summary">
                {preview.needs_upgrade
                  ? `This file is written in YAML format ${preview.from_version}. The upgrade rewrites it in format ${preview.to_version}, giving every step a next that keeps the order it runs in today.`
                  : `This file is already written in YAML format ${preview.to_version}. There is nothing to upgrade.`}
              </p>
              {preview.removed_keys.length > 0 && (
                <div role="note" data-testid="upgrade-removed" className="rounded-lg border border-gray-800 bg-gray-950/40 p-2 text-xs text-gray-300">
                  <p>The upgrade drops these keys, which the old format ignored:</p>
                  <ul className="mt-1 list-disc pl-5 font-mono">
                    {preview.removed_keys.map(key => <li key={key}>{key}</li>)}
                  </ul>
                </div>
              )}
              {preview.has_comments && (
                <p role="note" data-testid="upgrade-comments" className="flex items-start gap-2 rounded-lg border border-amber-700/50 bg-amber-950/30 p-2 text-xs text-amber-200">
                  <AlertTriangle size={14} className="mt-0.5 shrink-0" aria-hidden="true" />
                  This file has comments, and comments are not kept when the file is rewritten.
                </p>
              )}
              <div className="grid gap-3 lg:grid-cols-2">
                <Source title="Now" text={preview.source} testid="upgrade-before" />
                <Source title={`Format ${preview.to_version}`} text={preview.upgraded_source} testid="upgrade-after" />
              </div>
              <p className="text-[11px] text-gray-500">
                Runs that already started keep the version they started with. The file's path does not change:{' '}
                <code className="break-all font-mono text-gray-400">{preview.path}</code>
              </p>
            </>
          )}
          {saveError && <p role="alert" className="text-xs text-red-300">{saveError}</p>}
        </div>

        <footer className="flex items-center justify-end gap-3 border-t border-gray-800 bg-[#0f141d] px-5 py-3">
          <button
            type="button"
            onClick={onClose}
            disabled={saving}
            className="rounded-lg bg-gray-800 px-4 py-2 text-sm font-medium text-gray-300 hover:bg-gray-700 disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={save}
            disabled={saving || !preview || !preview.needs_upgrade}
            className="inline-flex items-center gap-2 rounded-lg bg-amber-700 px-4 py-2 text-sm font-medium text-white hover:bg-amber-600 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {saving ? <Loader2 size={14} className="animate-spin" aria-hidden="true" /> : <ArrowUpCircle size={14} aria-hidden="true" />}
            {saving ? 'Saving…' : 'Save the upgrade'}
          </button>
        </footer>
      </div>
    </div>
  )
}
