// WorkflowLibrary — the Workflows page's left column: New workflow, a search box,
// filter chips and every stored workflow with its last run. It stays on screen
// while a workflow is open on the right. A last "Other runs" entry holds runs
// whose workflow is no longer stored, so no run in the page is hidden.
//
// A workflow whose file is in an older YAML format carries a "Needs upgrade"
// badge, a filter chip gathers them, and "Upgrade all" rewrites every one of
// them to the current format. It first shows one confirm step that lists what
// each upgrade drops, then lists what each one did.

import { useMemo, useState } from 'react'
import { ArrowUpCircle, Loader2, Plus, Search, X } from 'lucide-react'
import { api, type ApiError, type RunSummaryRow, type WorkflowDefRow } from '../../api'
import { runCue } from './stateCues'
import { PlanApprovalForm } from './PlanApprovalForm'
import { UpgradeAllDialog, type UpgradeTarget } from './UpgradeAllDialog'
import { describeUpgradeError, isStaleUpgrade } from './UpgradeDialog'

/** An Upgrade all write refused because the file changed after its preview. */
export const UPGRADE_ALL_STALE_MESSAGE = 'changed on disk after it was read, so it was not written. Run Upgrade all again.'
import {
  OTHER_RUNS,
  formatAgo,
  libraryEntries,
  matchesLibrary,
  needsUpgrade,
  type LibraryEntry,
  type LibraryFilter,
} from './libraryModel'

const DOT: Record<string, string> = {
  completed: 'bg-emerald-500',
  failed: 'bg-red-400',
  running: 'bg-sky-400 ring-2 ring-sky-400/25',
  cancelled: 'bg-orange-400',
}

interface WorkflowLibraryProps {
  defs: WorkflowDefRow[]
  runs: RunSummaryRow[]
  loading: boolean
  error: string | null
  selected: string | null
  onSelect: (name: string) => void
  onNew: () => void
  /** Called after Upgrade all wrote at least one file, so the page re-reads the list. */
  onUpgraded?: () => void
}

function EntryMeta({ entry }: { entry: LibraryEntry }) {
  if (entry.def === null) {
    const n = entry.runs.length
    return <>{n}{entry.partial ? '+' : ''} run{n === 1 && !entry.partial ? '' : 's'} of deleted or path workflows</>
  }
  const steps = entry.def.step_count
  return <>{steps != null ? `${steps} step${steps === 1 ? '' : 's'} · ` : ''}{entry.kind}</>
}

/** What one workflow's upgrade did, for the result list Upgrade all shows. */
interface UpgradeOutcome {
  name: string
  ok: boolean
  /** Why it failed, when it did. */
  reason?: string
  /** False when the file was already current, so nothing was written. */
  wrote?: boolean
  /** The keys the upgrade dropped from the file. */
  removed?: string[]
}

function OutcomeText({ outcome }: { outcome: UpgradeOutcome }) {
  if (!outcome.ok) return <>{outcome.reason}</>
  if (outcome.wrote === false) return <>already current</>
  return (
    <>
      upgraded
      {outcome.removed && outcome.removed.length > 0 && (
        <span className="text-gray-400">, removed <span className="font-mono">{outcome.removed.join(', ')}</span></span>
      )}
    </>
  )
}

export function WorkflowLibrary({ defs, runs, loading, error, selected, onSelect, onNew, onUpgraded }: WorkflowLibraryProps) {
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState<LibraryFilter>('all')
  const entries = useMemo(() => libraryEntries(defs, runs), [defs, runs])
  const shown = entries.filter(e => matchesLibrary(e, query, filter))
  const stored = entries.filter(e => e.def !== null)
  const old = stored.filter(e => needsUpgrade(e.def))
  const counts = {
    all: stored.length,
    failed: entries.filter(e => e.lastRun?.state === 'failed').length,
    yaml: stored.filter(e => e.kind === 'yaml').length,
    python: stored.filter(e => e.kind === 'python').length,
    upgrade: old.length,
  }
  const chips: { key: LibraryFilter; label: string }[] = [
    { key: 'all', label: `All ${counts.all}` },
    { key: 'failed', label: `Last run failed ${counts.failed}` },
    { key: 'yaml', label: 'YAML' },
    { key: 'python', label: 'Python' },
    ...(counts.upgrade > 0 ? [{ key: 'upgrade' as LibraryFilter, label: `Needs upgrade ${counts.upgrade}` }] : []),
  ]

  // Upgrade all: every listed workflow in an older format, with the same two
  // calls the Upgrade button makes. UpgradeAllDialog reads every upgrade first
  // and lists what each drops; only its confirm writes, one file at a time,
  // each with the hash its preview gave. One failure does not stop the others;
  // each outcome is listed with the keys it removed.
  const [confirming, setConfirming] = useState<string[] | null>(null)
  const [upgrading, setUpgrading] = useState(false)
  const [outcomes, setOutcomes] = useState<UpgradeOutcome[] | null>(null)
  const startUpgradeAll = () => {
    if (upgrading || old.length === 0) return
    setOutcomes(null)
    setConfirming(old.map(e => e.name))
  }
  const upgradeAll = async (targets: UpgradeTarget[]) => {
    setConfirming(null)
    setUpgrading(true)
    const done: UpgradeOutcome[] = []
    for (const target of targets) {
      const { name, preview } = target
      if (!preview) {
        done.push({ name, ok: false, reason: target.error })
        continue
      }
      if (!preview.needs_upgrade) {
        done.push({ name, ok: true, wrote: false })
        continue
      }
      try {
        await api.upgradeWorkflow(name, preview.content_hash)
        done.push({ name, ok: true, wrote: true, removed: preview.removed_keys })
      } catch (e) {
        const err = e as ApiError
        // A stale file's 409 text carries two full hashes; say what happened instead.
        // Any other 409 keeps the server's reason, since running again cannot fix it.
        const reason = isStaleUpgrade(err) ? UPGRADE_ALL_STALE_MESSAGE : describeUpgradeError(err, name)
        done.push({ name, ok: false, reason })
      }
    }
    setOutcomes(done)
    setUpgrading(false)
    if (done.some(o => o.wrote)) onUpgraded?.()
  }

  return (
    <aside
      aria-label="Workflow library"
      className="flex min-w-0 flex-col gap-3 rounded-xl border border-gray-800 bg-gray-900/40 p-3 lg:sticky lg:top-4 lg:max-h-[calc(100vh-11rem)] lg:self-start"
    >
      <button
        type="button"
        onClick={onNew}
        className="inline-flex w-full items-center justify-center gap-2 rounded-xl bg-emerald-700 px-3 py-2 text-sm font-medium text-white hover:bg-emerald-600"
      >
        <Plus size={15} aria-hidden="true" /> New workflow
      </button>

      {counts.upgrade > 0 && (
        <div data-testid="library-upgrade-all">
          <button
            type="button"
            onClick={startUpgradeAll}
            disabled={upgrading || confirming !== null}
            className="inline-flex w-full items-center justify-center gap-2 rounded-xl border border-amber-700/60 bg-amber-950/30 px-3 py-1.5 text-xs font-medium text-amber-200 hover:bg-amber-900/40 disabled:opacity-60"
          >
            {upgrading ? <Loader2 size={14} className="animate-spin" aria-hidden="true" /> : <ArrowUpCircle size={14} aria-hidden="true" />}
            {upgrading ? 'Upgrading…' : `Upgrade all ${counts.upgrade}`}
          </button>
          <p className="mt-1 text-[11px] text-gray-500">
            {counts.upgrade === 1 ? 'One workflow uses' : `${counts.upgrade} workflows use`} an older format and cannot run until upgraded.
            You see what each upgrade drops before anything is written.
          </p>
        </div>
      )}
      {confirming && (
        <UpgradeAllDialog names={confirming} onCancel={() => setConfirming(null)} onConfirm={upgradeAll} />
      )}

      {outcomes && (
        <ul role="status" aria-label="Upgrade results" data-testid="library-upgrade-results" className="space-y-1 text-[11px]">
          {outcomes.map(o => (
            <li key={o.name} className={`break-words ${o.ok ? 'text-emerald-300' : 'text-red-300'}`}>
              <span className="font-mono">{o.name}</span>: <OutcomeText outcome={o} />
            </li>
          ))}
        </ul>
      )}

      <label className="flex items-center gap-2 rounded-lg border border-gray-700 bg-gray-950 px-2.5 py-1.5 focus-within:border-emerald-600">
        <Search size={14} aria-hidden="true" className="shrink-0 text-gray-500" />
        <input
          type="search"
          aria-label="Search workflows"
          value={query}
          onChange={e => setQuery(e.target.value)}
          placeholder="Search workflows"
          className="min-w-0 flex-1 bg-transparent text-sm text-gray-200 placeholder:text-gray-600 focus:outline-hidden"
        />
        {query && (
          <button type="button" onClick={() => setQuery('')} aria-label="Clear search" className="text-gray-500 hover:text-gray-300">
            <X size={14} aria-hidden="true" />
          </button>
        )}
      </label>

      <div role="group" aria-label="Filter workflows" className="flex flex-wrap gap-1.5">
        {chips.map(chip => (
          <button
            key={chip.key}
            type="button"
            aria-pressed={filter === chip.key}
            onClick={() => setFilter(chip.key)}
            className={`rounded-full border px-2.5 py-0.5 text-xs ${
              filter === chip.key
                ? 'border-emerald-600/60 bg-emerald-900/30 text-emerald-300'
                : 'border-gray-700 text-gray-400 hover:text-gray-200'
            }`}
          >
            {chip.label}
          </button>
        ))}
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto">
        {loading && entries.length === 0 ? (
          <p role="status" className="px-1 py-4 text-sm text-gray-500">Loading workflows…</p>
        ) : error && entries.length === 0 ? (
          <p role="alert" className="px-1 py-4 text-sm text-red-400">{error}</p>
        ) : entries.length === 0 ? (
          <p className="px-1 py-4 text-sm text-gray-500" data-testid="library-empty">
            No stored workflows yet. Create one with New workflow, or author one with the workflow agent.
          </p>
        ) : shown.length === 0 ? (
          <p className="px-1 py-4 text-sm text-gray-500" data-testid="library-no-match">No workflow matches.</p>
        ) : (
          <ul aria-label="Workflows" className="space-y-1">
            {shown.map(entry => {
              const last = entry.lastRun
              const active = entry.name === selected
              const label = entry.def === null ? 'Other runs' : entry.name
              return (
                <li key={entry.name}>
                  <button
                    type="button"
                    onClick={() => onSelect(entry.name)}
                    aria-current={active ? 'true' : undefined}
                    data-testid={`library-row-${entry.name === OTHER_RUNS ? 'other-runs' : entry.name}`}
                    className={`flex w-full items-center gap-2.5 rounded-lg border px-2.5 py-2 text-left transition-colors focus:outline-hidden focus-visible:ring-2 focus-visible:ring-emerald-500 ${
                      active ? 'border-sky-500/40 bg-sky-950/40' : 'border-transparent hover:bg-gray-800/50'
                    }`}
                  >
                    <span
                      aria-hidden="true"
                      className={`h-2 w-2 shrink-0 rounded-full ${last ? DOT[last.state] ?? 'bg-gray-500' : 'bg-gray-700'}`}
                    />
                    <span className="min-w-0 flex-1">
                      <span className={`block truncate text-sm font-medium ${entry.def === null ? 'italic text-gray-300' : 'text-gray-100'}`}>{label}</span>
                      <span className="block truncate text-[11px] text-gray-500"><EntryMeta entry={entry} /></span>
                      {needsUpgrade(entry.def) && (
                        <span
                          data-testid={`library-upgrade-badge-${entry.name}`}
                          title={`This workflow is written in YAML format ${entry.def?.format_version}. Upgrade it to run it.`}
                          className="mt-0.5 inline-block rounded-full border border-amber-700/60 bg-amber-950/40 px-1.5 text-[10px] text-amber-200"
                        >
                          Needs upgrade
                        </span>
                      )}
                    </span>
                    <span className="shrink-0 text-right text-[11px] leading-tight">
                      {last ? (
                        <>
                          <span className="block text-gray-400">{formatAgo(last.started_at)}</span>
                          <span className={`block ${runCue(last.state).color}`}>{runCue(last.state).label}</span>
                        </>
                      ) : (
                        <span className="text-gray-600">{entry.partial ? 'No recent runs' : 'Never run'}</span>
                      )}
                    </span>
                  </button>
                </li>
              )
            })}
          </ul>
        )}
      </div>

      <div className="border-t border-gray-800 pt-2">
        <PlanApprovalForm />
      </div>
    </aside>
  )
}
