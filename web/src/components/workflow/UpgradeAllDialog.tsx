// UpgradeAllDialog — the one confirm step before the library's Upgrade all.
//
// On open it reads `GET /workflows/{name}/upgrade` for every target, which
// changes nothing. It then lists, for each file, the keys the upgrade drops and
// whether the file has comments, which the rewrite does not keep. Nothing is
// written until the confirm button is pressed. Cancel writes nothing.
//
// The confirm hands the previews back to the library, which writes each one
// with its own `content_hash`, so a file edited since it was shown comes back
// as a 409 for that file alone.

import { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { AlertTriangle, ArrowUpCircle, Loader2, X } from 'lucide-react'
import { api, type ApiError, type WorkflowUpgradePreview } from '../../api'
import { describeUpgradeError } from './UpgradeDialog'

/** What reading one target's upgrade gave: its preview, or why it could not be read. */
export type UpgradeTarget =
  | { name: string; preview: WorkflowUpgradePreview; error?: undefined }
  | { name: string; preview?: undefined; error: string }

export interface UpgradeAllDialogProps {
  names: string[]
  onCancel: () => void
  /** Called with every target once the user confirms. Nothing is written before this. */
  onConfirm: (targets: UpgradeTarget[]) => void
}

function TargetRow({ target }: { target: UpgradeTarget }) {
  const { name, preview, error } = target
  return (
    <li data-testid={`upgrade-all-item-${name}`} className="space-y-1 rounded-lg border border-gray-800 bg-gray-950/40 p-2 text-xs text-gray-300">
      <p className="font-mono text-sm text-gray-100">{name}</p>
      {error !== undefined ? (
        <p role="alert" className="text-red-300">{error} It is left as it is.</p>
      ) : !preview.needs_upgrade ? (
        <p className="text-gray-400">Already in the current format. Nothing is written.</p>
      ) : (
        <>
          {preview.removed_keys.length > 0 ? (
            <div data-testid={`upgrade-all-removed-${name}`}>
              <p>The upgrade drops these keys, which the old format ignored:</p>
              <ul className="mt-1 list-disc pl-5 font-mono">
                {preview.removed_keys.map(key => <li key={key}>{key}</li>)}
              </ul>
            </div>
          ) : (
            <p className="text-gray-400">No keys are dropped.</p>
          )}
          {preview.has_comments && (
            <p data-testid={`upgrade-all-comments-${name}`} className="flex items-start gap-2 text-amber-200">
              <AlertTriangle size={14} className="mt-0.5 shrink-0" aria-hidden="true" />
              This file has comments, and comments are not kept when the file is rewritten.
            </p>
          )}
        </>
      )}
    </li>
  )
}

export function UpgradeAllDialog({ names, onCancel, onConfirm }: UpgradeAllDialogProps) {
  const [targets, setTargets] = useState<UpgradeTarget[] | null>(null)
  const closeRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    let cancelled = false
    setTargets(null)
    Promise.all(
      names.map(name =>
        api.previewWorkflowUpgrade(name).then(
          (preview): UpgradeTarget => ({ name, preview }),
          (e: ApiError): UpgradeTarget => ({ name, error: describeUpgradeError(e, name) }),
        ),
      ),
    ).then(result => { if (!cancelled) setTargets(result) })
    return () => { cancelled = true }
    // The names are read once, when the dialog opens.
  }, [])

  const cancelRef = useRef(onCancel)
  cancelRef.current = onCancel
  useEffect(() => {
    closeRef.current?.focus()
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') { e.stopPropagation(); cancelRef.current() } }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  const writable = targets?.filter(t => t.preview?.needs_upgrade).length ?? 0
  const withComments = targets?.filter(t => t.preview?.needs_upgrade && t.preview.has_comments).map(t => t.name) ?? []

  // Rendered at the page root: the library column is sticky, which makes it a
  // stacking context, so a dialog left inside it would draw under the detail pane.
  return createPortal(
    <div className="fixed inset-0 z-50 flex items-center justify-center p-6" role="dialog" aria-modal="true" aria-label="Upgrade all workflows">
      <div className="absolute inset-0 bg-black/70" />
      <div className="relative flex max-h-[90vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-gray-700 bg-[#0d131d] shadow-2xl">
        <header className="flex items-center gap-3 border-b border-gray-800 px-5 py-3">
          <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-amber-900/40">
            <ArrowUpCircle size={18} className="text-amber-300" aria-hidden="true" />
          </div>
          <h2 className="flex-1 text-base font-semibold text-white">Upgrade all workflows</h2>
          <button
            ref={closeRef}
            type="button"
            onClick={onCancel}
            aria-label="Close upgrade all"
            className="rounded p-1 text-gray-400 hover:text-gray-200"
          >
            <X size={18} aria-hidden="true" />
          </button>
        </header>

        <div className="min-h-0 flex-1 space-y-3 overflow-y-auto px-5 py-4 text-sm">
          {!targets ? (
            <p role="status" className="flex items-center gap-2 text-gray-500">
              <Loader2 size={14} className="animate-spin" aria-hidden="true" /> Reading the upgrades…
            </p>
          ) : (
            <>
              <p className="text-xs text-gray-300" data-testid="upgrade-all-summary">
                Each file is rewritten in the current format. Nothing is written until you confirm.
              </p>
              {withComments.length > 0 && (
                <p role="note" data-testid="upgrade-all-comments" className="flex items-start gap-2 rounded-lg border border-amber-700/50 bg-amber-950/30 p-2 text-xs text-amber-200">
                  <AlertTriangle size={14} className="mt-0.5 shrink-0" aria-hidden="true" />
                  Comments are lost in {withComments.join(', ')}.
                </p>
              )}
              <ul aria-label="Workflows to upgrade" className="space-y-2">
                {targets.map(t => <TargetRow key={t.name} target={t} />)}
              </ul>
            </>
          )}
        </div>

        <footer className="flex items-center justify-end gap-3 border-t border-gray-800 bg-[#0f141d] px-5 py-3">
          <button
            type="button"
            onClick={onCancel}
            className="rounded-lg bg-gray-800 px-4 py-2 text-sm font-medium text-gray-300 hover:bg-gray-700"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={() => targets && onConfirm(targets)}
            disabled={!targets || writable === 0}
            className="inline-flex items-center gap-2 rounded-lg bg-amber-700 px-4 py-2 text-sm font-medium text-white hover:bg-amber-600 disabled:cursor-not-allowed disabled:opacity-50"
          >
            <ArrowUpCircle size={14} aria-hidden="true" />
            {writable === 1 ? 'Upgrade 1 workflow' : `Upgrade ${writable} workflows`}
          </button>
        </footer>
      </div>
    </div>,
    document.body,
  )
}
