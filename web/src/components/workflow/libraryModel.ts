// The Workflows page's library: one entry per stored workflow, with its runs, for
// the always-visible list on the left and the selected workflow on the right.
// Pure functions over GET /workflows and the run list the page already polls.

import { WORKFLOW_RUN_PAGE_MAX, type RunSummaryRow, type WorkflowDefRow, type WorkflowSpecStep } from '../../api'
import { eventTimeMs } from './runView'
import { runSeconds } from './runPage'
import { CONDITION_OP_LABELS, FORMAT_VERSION, readCondition } from './workflowYaml'

export { FORMAT_VERSION }

/** The pseudo-entry that holds runs whose workflow is no longer stored. */
export const OTHER_RUNS = '\u0000other-runs'

export type LibraryFilter = 'all' | 'failed' | 'yaml' | 'python' | 'upgrade'

/**
 * How many runs the page asks for: the server's largest page. The run list is
 * the newest runs of every workflow, so when it comes back full, older runs
 * exist that it does not hold.
 */
export const RUN_PAGE_LIMIT = WORKFLOW_RUN_PAGE_MAX

/** Whether a run list filled its page, so older runs may exist that it does not hold. */
export function runPageFull(runs: RunSummaryRow[]): boolean {
  return runs.length >= RUN_PAGE_LIMIT
}

export interface LibraryEntry {
  name: string
  /** null for OTHER_RUNS. */
  def: WorkflowDefRow | null
  kind: 'yaml' | 'python' | 'other'
  /** Newest first. Only the runs in the page, see `partial`. */
  runs: RunSummaryRow[]
  /**
   * The newest run. The page is the newest runs of every workflow, so when an
   * entry has any run in it, this is its real last run.
   */
  lastRun: RunSummaryRow | null
  /**
   * True when the run page was full. Then `runs` is a lower bound, and an
   * entry with no run in the page may still have older runs.
   */
  partial: boolean
}

/**
 * Whether a listed workflow's file is in an older YAML format, so it needs an
 * upgrade before it can run. A Python workflow has no YAML format, and a row
 * from a server that does not send `format_version` reads as current.
 */
export function needsUpgrade(def: Pick<WorkflowDefRow, 'format_version'> | null | undefined): boolean {
  return typeof def?.format_version === 'number' && def.format_version < FORMAT_VERSION
}

const startMs = (run: RunSummaryRow) => eventTimeMs(run.started_at) ?? 0

export function workflowKind(def: Pick<WorkflowDefRow, 'source_path'>): 'yaml' | 'python' {
  return /\.ya?ml$/i.test(def.source_path) ? 'yaml' : 'python'
}

/**
 * One entry per stored workflow, in name order, each with its runs newest first.
 * Runs of a workflow that is not stored (deleted, or run from a path) are kept in
 * one last OTHER_RUNS entry, so no run in the page is hidden. The page holds only
 * the newest RUN_PAGE_LIMIT runs; when it is full, every entry is `partial`.
 */
export function libraryEntries(defs: WorkflowDefRow[], runs: RunSummaryRow[]): LibraryEntry[] {
  const partial = runPageFull(runs)
  const byName = new Map<string, RunSummaryRow[]>()
  for (const run of [...runs].sort((a, b) => startMs(b) - startMs(a))) {
    const list = byName.get(run.workflow_name)
    if (list) list.push(run)
    else byName.set(run.workflow_name, [run])
  }
  const stored = new Set(defs.map(d => d.name))
  const entries: LibraryEntry[] = [...defs]
    .sort((a, b) => a.name.localeCompare(b.name))
    .map(def => {
      const own = byName.get(def.name) ?? []
      return { name: def.name, def, kind: workflowKind(def), runs: own, lastRun: own[0] ?? null, partial }
    })
  const other = [...byName.entries()]
    .filter(([name]) => !stored.has(name))
    .flatMap(([, list]) => list)
    .sort((a, b) => startMs(b) - startMs(a))
  if (other.length) {
    entries.push({ name: OTHER_RUNS, def: null, kind: 'other', runs: other, lastRun: other[0], partial })
  }
  return entries
}

/** Whether an entry passes the search text and the filter chip. The search is a case-insensitive name or description match. */
export function matchesLibrary(entry: LibraryEntry, query: string, filter: LibraryFilter): boolean {
  if (filter === 'failed' && entry.lastRun?.state !== 'failed') return false
  if (filter === 'yaml' && entry.kind !== 'yaml') return false
  if (filter === 'python' && entry.kind !== 'python') return false
  if (filter === 'upgrade' && !needsUpgrade(entry.def)) return false
  const q = query.trim().toLowerCase()
  if (!q) return true
  if (entry.def === null) return 'other runs'.includes(q)
  return entry.name.toLowerCase().includes(q) || entry.def.description.toLowerCase().includes(q)
}

export interface WorkflowStats {
  total: number
  completed: number
  /** The median duration of the runs that finished, in seconds, or null. */
  typicalSeconds: number | null
}

export function workflowStats(runs: RunSummaryRow[]): WorkflowStats {
  const durations = runs
    .filter(run => run.state !== 'awaiting_approval') // stopped at a gate, not finished
    .map(run => runSeconds(run.started_at, run.finished_at))
    .filter((s): s is number => s != null)
    .sort((a, b) => a - b)
  const mid = Math.floor(durations.length / 2)
  const typicalSeconds = durations.length
    ? durations.length % 2 ? durations[mid] : Math.round((durations[mid - 1] + durations[mid]) / 2)
    : null
  return { total: runs.length, completed: runs.filter(r => r.state === 'completed').length, typicalSeconds }
}

/** A short "when" for the list: "just now", "5 min ago", "3 h ago", "Yesterday", or a date such as "Nov 13". */
export function formatAgo(ts: string | null | undefined, nowMs: number = Date.now()): string {
  const ms = eventTimeMs(ts)
  if (ms == null) return ''
  const diff = Math.max(0, nowMs - ms)
  const min = Math.floor(diff / 60000)
  if (min < 1) return 'just now'
  if (min < 60) return `${min} min ago`
  const at = new Date(ms)
  const now = new Date(nowMs)
  if (at.toDateString() === now.toDateString()) return `${Math.floor(min / 60)} h ago`
  const yesterday = new Date(nowMs)
  yesterday.setDate(now.getDate() - 1)
  if (at.toDateString() === yesterday.toDateString()) return 'Yesterday'
  return at.toLocaleDateString([], { month: 'short', day: 'numeric' })
}

/** A step's condition in plain words for its chip, such as "if aaa is not Failure". null without a readable `when`. */
export function stepConditionLabel(step: Pick<WorkflowSpecStep, 'when'>): string | null {
  const condition = readCondition(step.when)
  if (!condition) return null
  return `if ${condition.field} ${CONDITION_OP_LABELS[condition.op]} ${condition.value}`
}
