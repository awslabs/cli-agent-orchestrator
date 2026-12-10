// WorkflowDetail — the Workflows page's right side for the workflow picked in
// the library: its steps (with each condition), Edit and Delete, the run form,
// a few numbers from its runs, and its recent runs. "Other runs" shows only the
// runs whose workflow is no longer stored.
//
// A workflow whose file is in an older YAML format cannot run: the run form is
// replaced by a disabled Run button and the reason, and an Upgrade button opens
// the UpgradeDialog. Edit opens that dialog too, because the builder writes the
// current format only.

import { useEffect, useLayoutEffect, useMemo, useRef, useState, type RefObject } from 'react'
import { ArrowUpCircle, Maximize2, Pencil } from 'lucide-react'
import { api, type WorkflowSpec } from '../../api'
import { UpgradeDialog } from './UpgradeDialog'
import { RunList } from './RunList'
import { WorkflowLauncher } from './WorkflowLauncher'
import { DeleteWorkflowButton } from './DeleteWorkflowButton'
import { useRunProgress } from './useRunProgress'
import { formatDuration } from './runView'
import { runCue } from './stateCues'
import { needsUpgrade, workflowStats, type LibraryEntry } from './libraryModel'
import { FlowDiagram, flowLayout } from './FlowDiagram'
import { FlowModal } from './FlowModal'
import { buildFlow, type FlowModel } from './flowModel'

/** How many runs the page lists before "Show all". */
export const RECENT_RUNS = 5

interface WorkflowDetailProps {
  entry: LibraryEntry
  reloadKey: number
  onEdit: (name: string) => void
  onDeleted: (name: string) => void
  onOpenRun: (runId: string) => void
  /** Called after an upgrade is written, so the page re-reads the list and this spec. */
  onUpgraded?: (name: string) => void
}

export const OLD_FORMAT_MESSAGE = 'This workflow uses an older format. Upgrade it to run.'

function Stat({ label, children, testid }: { label: string; children: React.ReactNode; testid: string }) {
  return (
    <div className="rounded-lg border border-gray-800 bg-gray-950/40 px-3 py-2" data-testid={testid}>
      <div className="text-[11px] text-gray-500">{label}</div>
      <div className="mt-0.5 text-base font-semibold text-gray-100">{children}</div>
    </div>
  )
}

/** The workflow's spec, re-read after a save. null while it loads or when it cannot be read. */
function useSpec(name: string | null, reloadKey: number): WorkflowSpec | null {
  const [spec, setSpec] = useState<WorkflowSpec | null>(null)
  useEffect(() => {
    let cancelled = false
    setSpec(null)
    if (!name) return
    api.getWorkflowSpec(name).then(s => { if (!cancelled) setSpec(s) }).catch(() => { /* the preview is a summary */ })
    return () => { cancelled = true }
  }, [name, reloadKey])
  return spec
}

/** The flow, small and still, in the workflow's header. A click or F opens the full flow. */
function FlowPreview({ model, onOpen, buttonRef }: { model: FlowModel; onOpen: () => void; buttonRef: RefObject<HTMLButtonElement | null> }) {
  const boxRef = useRef<HTMLDivElement>(null)
  const layout = useMemo(() => flowLayout(model, true), [model])
  const [scale, setScale] = useState(1)
  useLayoutEffect(() => {
    const el = boxRef.current
    if (!el) return
    const measure = () => setScale(Math.min(1, (el.clientWidth - 24) / layout.width, 150 / layout.height))
    measure()
    const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(measure) : null
    ro?.observe(el)
    return () => ro?.disconnect()
  }, [layout])
  // The Open flow button sits in the row under the canvas, not on it, so it
  // never covers a node or the "Run ends" box of a short flow.
  return (
    <div>
      <div
        ref={boxRef}
        onClick={onOpen}
        data-testid="flow-preview"
        className="relative cursor-pointer overflow-hidden rounded-lg border border-gray-700 bg-[#0a0f17] px-3 py-2 [background-image:radial-gradient(#1b2433_1px,transparent_1.2px)] [background-size:18px_18px] hover:border-gray-500"
        style={{ height: layout.height * scale + 16 }}
      >
        <div className="origin-top-left" style={{ transform: `scale(${scale})` }}>
          <FlowDiagram model={model} compact />
        </div>
      </div>
      <div className="mt-1 flex items-center justify-between gap-2">
        <p className="text-[11px] text-gray-500">Click the diagram, or press F, to open the full flow.</p>
        <button
          ref={buttonRef}
          type="button"
          onClick={onOpen}
          data-testid="flow-preview-open"
          className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-gray-700 bg-gray-950/90 px-2 py-1 text-xs text-gray-200 hover:bg-gray-800"
        >
          <Maximize2 size={12} aria-hidden="true" /> Open flow
        </button>
      </div>
    </div>
  )
}

export function WorkflowDetail({ entry, reloadKey, onEdit, onDeleted, onOpenRun, onUpgraded }: WorkflowDetailProps) {
  const [showAll, setShowAll] = useState(false)
  useEffect(() => setShowAll(false), [entry.name])
  // Kept stable across renders: useRunProgress re-reads whenever the array changes.
  const runs = useMemo(() => (showAll ? entry.runs : entry.runs.slice(0, RECENT_RUNS)), [entry.runs, showAll])
  const progress = useRunProgress(runs)
  const stats = workflowStats(entry.runs)
  const other = entry.def === null
  const title = other ? 'Other runs' : entry.name
  const spec = useSpec(other ? null : entry.name, reloadKey)
  const model = useMemo(() => (spec && Array.isArray(spec.steps) ? buildFlow(spec.steps) : null), [spec])
  const [flowOpen, setFlowOpen] = useState(false)
  useEffect(() => setFlowOpen(false), [entry.name])
  const openRef = useRef<HTMLButtonElement>(null)

  // The file is in an older YAML format: it cannot run, and the builder, which
  // only writes the current format, opens the upgrade first. The library's row
  // badge reads the index; this reads the spec, which is the file itself.
  const old = spec?.needs_upgrade === true || needsUpgrade(entry.def)
  const [upgradeOpen, setUpgradeOpen] = useState(false)
  useEffect(() => setUpgradeOpen(false), [entry.name])
  const edit = () => (old ? setUpgradeOpen(true) : onEdit(entry.name))

  // F opens the flow, unless the user is typing or another dialog is open.
  useEffect(() => {
    if (!model || model.order.length === 0) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'f' && e.key !== 'F') return
      if (e.metaKey || e.ctrlKey || e.altKey) return
      const el = e.target as HTMLElement | null
      if (el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName))) return
      if (document.querySelector('[role="dialog"]')) return
      e.preventDefault()
      setFlowOpen(true)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [model])

  return (
    <section aria-labelledby="workflow-detail-heading" className="min-w-0 rounded-xl border border-gray-800 bg-gray-900/40">
      <header className="flex flex-wrap items-start gap-3 border-b border-gray-800 px-5 py-4">
        <div className="min-w-0 flex-1 space-y-2">
          <div className="flex items-center gap-2">
            <h2 id="workflow-detail-heading" className="truncate text-lg font-bold text-white">{title}</h2>
            {!other && <span className="rounded-md bg-gray-800 px-1.5 py-0.5 font-mono text-[11px] text-gray-400">{entry.kind}</span>}
          </div>
          {other ? (
            <p className="text-xs text-gray-500">Runs of workflows that are deleted, or that were run from a file path.</p>
          ) : (
            <>
              {entry.def!.description && <p className="text-xs text-gray-400">{entry.def!.description}</p>}
              {spec && !Array.isArray(spec.steps) && (
                <p className="text-xs text-gray-500">A Python workflow. Its steps are read from the script when it runs.</p>
              )}
              {model && model.order.length > 0 && (
                <FlowPreview model={model} onOpen={() => setFlowOpen(true)} buttonRef={openRef} />
              )}
            </>
          )}
        </div>
        {!other && entry.kind === 'yaml' && (
          <div className="flex shrink-0 items-center gap-2">
            {old && (
              <button
                type="button"
                onClick={() => setUpgradeOpen(true)}
                aria-label={`Upgrade workflow ${entry.name}`}
                className="inline-flex items-center gap-1 rounded-lg border border-amber-700/60 bg-amber-950/30 px-2.5 py-1 text-xs text-amber-200 hover:bg-amber-900/40"
              >
                <ArrowUpCircle size={13} aria-hidden="true" /> Upgrade
              </button>
            )}
            <button
              type="button"
              onClick={edit}
              aria-label={`Edit workflow ${entry.name}`}
              className="inline-flex items-center gap-1 rounded-lg border border-gray-700 px-2.5 py-1 text-xs text-gray-200 hover:bg-gray-800"
            >
              <Pencil size={13} aria-hidden="true" /> Edit
            </button>
            <DeleteWorkflowButton name={entry.name} onDeleted={onDeleted} />
          </div>
        )}
      </header>

      <div className="space-y-5 px-5 py-4">
        {!other && (
          <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_16rem]">
            <div className="rounded-lg border border-gray-800 p-3">
              <h3 className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-gray-500">Run</h3>
              {old ? (
                <div data-testid="run-blocked" className="space-y-2">
                  {/* No run form at all: the engine refuses a run of an older
                      format, so offering inputs and a Run button would only
                      lead to a 400. */}
                  <button
                    type="button"
                    disabled
                    className="inline-flex cursor-not-allowed items-center justify-center gap-2 rounded-lg bg-emerald-700 px-3 py-1.5 text-sm font-medium text-white opacity-50"
                  >
                    Run workflow
                  </button>
                  <p className="text-xs text-amber-200">{OLD_FORMAT_MESSAGE}</p>
                </div>
              ) : (
                <WorkflowLauncher embedded name={entry.name} reloadKey={reloadKey} />
              )}
            </div>
            <div className="grid grid-cols-2 content-start gap-2">
              {/* A full run page holds only the newest runs, so the numbers
                  are lower bounds and no run in it does not mean never run. */}
              <Stat label="Last run" testid="stat-last">
                {entry.lastRun
                  ? <span className={runCue(entry.lastRun.state).color}>{runCue(entry.lastRun.state).label}</span>
                  : <span className="text-gray-500">{entry.partial ? 'No recent runs' : 'Never'}</span>}
              </Stat>
              <Stat label="Runs" testid="stat-runs">{entry.partial ? `${stats.total}+` : stats.total}</Stat>
              <Stat label="Completed" testid="stat-completed">
                {stats.total ? `${stats.completed} of ${entry.partial ? `the newest ${stats.total}` : stats.total}` : '–'}
              </Stat>
              <Stat label="Typical duration" testid="stat-duration">{stats.typicalSeconds != null ? formatDuration(stats.typicalSeconds) : '–'}</Stat>
            </div>
          </div>
        )}

        <div>
          <div className="mb-1 flex items-center gap-2">
            <h3 className="text-[11px] font-semibold uppercase tracking-wider text-gray-500">
              {other ? 'Runs' : 'Recent runs'}
            </h3>
            {entry.runs.length > RECENT_RUNS && (
              <button
                type="button"
                onClick={() => setShowAll(s => !s)}
                className="ml-auto text-xs text-gray-400 hover:text-gray-200"
              >
                {showAll
                  ? `Show the last ${RECENT_RUNS}`
                  : entry.partial ? `Show the newest ${entry.runs.length} runs` : `Show all ${entry.runs.length} runs`}
              </button>
            )}
          </div>
          <div className="overflow-hidden rounded-lg border border-gray-800">
            <RunList
              runs={runs}
              loading={false}
              error={null}
              onSelect={onOpenRun}
              progress={progress}
              showWorkflow={other}
              label={`Runs of ${title}`}
            />
          </div>
        </div>
      </div>
      {upgradeOpen && (
        <UpgradeDialog
          name={entry.name}
          onClose={() => setUpgradeOpen(false)}
          onUpgraded={name => onUpgraded?.(name)}
        />
      )}
      {flowOpen && model && (
        <FlowModal
          name={entry.name}
          kind={entry.kind}
          model={model}
          runs={entry.runs}
          onClose={() => setFlowOpen(false)}
          onOpenRun={id => { setFlowOpen(false); onOpenRun(id) }}
          returnFocusRef={openRef}
        />
      )}
    </section>
  )
}
