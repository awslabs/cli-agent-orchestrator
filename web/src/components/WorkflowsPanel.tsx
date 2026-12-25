// WorkflowsPanel — the top-level Workflows surface (#504 / U8, FR-10), a
// sibling to Agents/Inbox/Memory. Purely client-side over the already-built
// durable-journal read APIs. It has two views, and the store's run selection
// picks between them (the app has no URL routing):
//
// - Home, with no run selected: the workflow library on the left (New workflow,
//   search, filters, every stored workflow with its last run, and "Approve a
//   plan id"), and the selected workflow on the right: its steps, Edit and
//   Delete, the run form, a few numbers, and its recent runs. A run row opens
//   the run page. Launching a run selects it too.
// - The run page (RunDetail), with a run selected. Its "Workflows" back button
//   clears the selection. While a re-select of the same run is loading (after
//   Cancel or Resume), the page keeps showing the run it had, so it does not
//   flash.
//
// New workflow opens the workflow builder, and Edit opens it on a YAML
// workflow. After a save the library re-reads its list and selects the saved
// workflow, ready to run.

import { useEffect, useMemo, useRef, useState } from 'react'
import { AlertCircle, Inbox, Loader2 } from 'lucide-react'
import { api, type RunInspection, type RunSummaryRow, type WorkflowDefRow, type WorkflowWriteResult } from '../api'
import { useStore } from '../store'
import { RunDetail } from './workflow/RunDetail'
import { BackToWorkflows } from './workflow/RunBar'
import { loadLauncherDraft } from './workflow/WorkflowLauncher'
import { WorkflowBuilder } from './workflow/WorkflowBuilder'
import { WorkflowLibrary } from './workflow/WorkflowLibrary'
import { WorkflowDetail } from './workflow/WorkflowDetail'
import { libraryEntries } from './workflow/libraryModel'
import { WorkflowNoticeBar } from './workflow/WorkflowNoticeBar'
import { shortRunId } from './workflow/runPage'
import { useFillHeight } from './workflow/runPageParts'
import { ErrorBoundary } from './ErrorBoundary'

type BuilderTarget = { mode: 'create' } | { mode: 'edit'; name: string }

/** The Workflows tab: its message bar under the tab row, then the page. */
export function WorkflowsPanel() {
  return (
    <>
      <WorkflowNoticeBar />
      <WorkflowsPage />
    </>
  )
}

function WorkflowsPage() {
  const runs = useStore(s => s.workflowRuns)
  const selectedRun = useStore(s => s.selectedRun)
  const selectedRunId = useStore(s => s.selectedRunId)
  const selectedRunError = useStore(s => s.selectedRunError)
  const fetchWorkflowRuns = useStore(s => s.fetchWorkflowRuns)
  const selectWorkflowRun = useStore(s => s.selectWorkflowRun)
  const showNotice = useStore(s => s.showWorkflowNotice)

  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const [builder, setBuilder] = useState<BuilderTarget | null>(null)
  const [reloadKey, setReloadKey] = useState(0)
  // The workflow open on the right; starts on the one the launcher last ran.
  const [selected, setSelected] = useState<string | null>(() => loadLauncherDraft()?.selected || null)

  // The stored workflows, re-read after a save or a delete.
  const [defs, setDefs] = useState<WorkflowDefRow[]>([])
  const [defsLoading, setDefsLoading] = useState(true)
  const [defsError, setDefsError] = useState<string | null>(null)
  useEffect(() => {
    let cancelled = false
    api.listWorkflows()
      .then(rows => { if (!cancelled) { setDefs(rows); setDefsError(null) } })
      .catch((e: any) => { if (!cancelled) setDefsError(e?.detail || e?.message || 'Failed to load workflows') })
      .finally(() => { if (!cancelled) setDefsLoading(false) })
    return () => { cancelled = true }
  }, [reloadKey])

  // Memoized so each workflow's run array keeps its identity between renders.
  const entries = useMemo(() => libraryEntries(defs, runs), [defs, runs])
  // A selection that is gone (deleted, or not loaded yet) falls back to the first workflow.
  const entry = entries.find(e => e.name === selected) ?? entries[0] ?? null

  const onSaved = (name: string, result: WorkflowWriteResult) => {
    setBuilder(null)
    setReloadKey(k => k + 1)
    setSelected(name)
    showNotice(
      result?.status === 'pass_reserved'
        ? { type: 'info', message: `Saved ${name}. It uses call types that are not built yet, so a run is refused until they are built.` }
        : { type: 'success', message: `Saved workflow ${name}` },
    )
  }

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    // fetchWorkflowRuns surfaces its own error via snackbar AND resolves to the
    // message (null on success) — it never rejects. We mirror that signal into
    // the list's inline error state for a self-contained panel, and clear it on
    // a later successful poll so a transient blip heals itself.
    const load = async () => {
      const message = await fetchWorkflowRuns()
      if (!cancelled) setError(message)
    }
    load().finally(() => {
      if (!cancelled) setLoading(false)
    })
    // Poll the list on the same 10s cadence the sessions poll uses. The run
    // page reads its run's freshest state from this list too.
    const interval = setInterval(load, 10000)
    return () => {
      cancelled = true
      clearInterval(interval)
    }
  }, [fetchWorkflowRuns])

  // The run last shown, kept while the same run is selected again.
  const lastRun = useRef<RunInspection | null>(null)
  useEffect(() => {
    if (selectedRun) lastRun.current = selectedRun
  }, [selectedRun])
  const shownRun =
    selectedRun ?? (selectedRunId && lastRun.current?.run_id === selectedRunId && !selectedRunError ? lastRun.current : null)

  const back = () => void selectWorkflowRun(null)

  const builderModal = builder && (
    <ErrorBoundary>
      {builder.mode === 'edit' ? (
        <WorkflowBuilder mode="edit" name={builder.name} onClose={() => setBuilder(null)} onSaved={onSaved} />
      ) : (
        <WorkflowBuilder mode="create" onClose={() => setBuilder(null)} onSaved={onSaved} />
      )}
    </ErrorBoundary>
  )

  if (selectedRunId) {
    return (
      <>
        {shownRun ? (
          <ErrorBoundary>
            <RunDetail run={shownRun} allRuns={runs} />
          </ErrorBoundary>
        ) : (
          <RunPagePending
            runId={selectedRunId}
            row={runs.find(r => r.run_id === selectedRunId) ?? null}
            error={selectedRunError}
            onBack={back}
            onRetry={() => void selectWorkflowRun(selectedRunId)}
          />
        )}
        {builderModal}
      </>
    )
  }

  return (
    <div className="grid grid-cols-1 items-start gap-6 lg:grid-cols-[22rem_minmax(0,1fr)]">
      <WorkflowLibrary
        defs={defs}
        runs={runs}
        loading={defsLoading || loading}
        error={defsError ?? error}
        selected={entry?.name ?? null}
        onSelect={setSelected}
        onNew={() => setBuilder({ mode: 'create' })}
        onUpgraded={() => setReloadKey(k => k + 1)}
      />

      {entry ? (
        <WorkflowDetail
          entry={entry}
          reloadKey={reloadKey}
          onEdit={name => setBuilder({ mode: 'edit', name })}
          onDeleted={() => { setSelected(null); setReloadKey(k => k + 1) }}
          onOpenRun={id => void selectWorkflowRun(id)}
          onUpgraded={name => {
            setReloadKey(k => k + 1)
            showNotice({ type: 'success', message: `Upgraded ${name} to the current workflow format` })
          }}
        />
      ) : (
        <section className="flex min-h-[20rem] flex-col items-center justify-center gap-2 rounded-xl border border-gray-800 bg-gray-900/40 p-8 text-sm text-gray-500" data-testid="workflows-empty">
          {error ? (
            <span role="alert" className="inline-flex items-center gap-2 text-red-400"><AlertCircle size={16} aria-hidden="true" /> {error}</span>
          ) : (
            <>
              <Inbox size={24} className="text-gray-600" aria-hidden="true" />
              {defsLoading || loading ? 'Loading workflows…' : 'No workflows yet. Create one with New workflow.'}
            </>
          )}
        </section>
      )}

      {builderModal}
    </div>
  )
}

/** The run page while its run loads, or when it could not be loaded. */
function RunPagePending({
  runId,
  row,
  error,
  onBack,
  onRetry,
}: {
  runId: string
  row: RunSummaryRow | null
  error: string | null
  onBack: () => void
  onRetry: () => void
}) {
  const ref = useRef<HTMLDivElement>(null)
  const height = useFillHeight(ref)
  return (
    <div
      ref={ref}
      style={height != null ? { height } : undefined}
      className="flex min-h-[30rem] flex-col overflow-hidden rounded-xl border border-gray-800 bg-[#0a0d12]"
      data-testid="run-page-pending"
    >
      <div className="flex shrink-0 items-center gap-3 border-b border-gray-800 bg-[#0b1017] px-5 py-3">
        <BackToWorkflows onBack={onBack} />
        <h2 className="truncate text-[17px] font-bold text-white">{row?.workflow_name ?? shortRunId(runId)}</h2>
      </div>
      <div className="flex flex-1 items-center justify-center p-6">
        {error ? (
          <div role="alert" className="flex flex-col items-center gap-3 text-sm text-red-300">
            <span className="inline-flex items-center gap-2">
              <AlertCircle size={16} aria-hidden="true" /> Could not load run {runId}: {error}
            </span>
            <button
              type="button"
              onClick={onRetry}
              className="rounded-lg border border-gray-700 px-3 py-1.5 text-xs text-gray-200 hover:bg-gray-800"
            >
              Try again
            </button>
          </div>
        ) : (
          <div role="status" className="inline-flex items-center gap-2 text-sm text-gray-400">
            <Loader2 size={16} className="motion-safe:animate-spin" aria-hidden="true" /> Loading run…
          </div>
        )}
      </div>
    </div>
  )
}
