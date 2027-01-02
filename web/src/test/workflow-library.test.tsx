import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, within, cleanup, waitFor } from '@testing-library/react'
import { api, type RunSummaryRow, type WorkflowDefRow } from '../api'
import { useStore } from '../store'
import {
  OTHER_RUNS,
  RUN_PAGE_LIMIT,
  formatAgo,
  libraryEntries,
  matchesLibrary,
  stepConditionLabel,
  workflowStats,
} from '../components/workflow/libraryModel'
import { WorkflowLibrary } from '../components/workflow/WorkflowLibrary'
import { WorkflowDetail, RECENT_RUNS } from '../components/workflow/WorkflowDetail'
import { WorkflowsPanel } from '../components/WorkflowsPanel'

const def = (name: string, ext = 'yaml', extra: Partial<WorkflowDefRow> = {}): WorkflowDefRow => ({
  name, source_path: `/wf/${name}.${ext}`, mode: 'sequential', step_count: 2, description: '', indexed_at: '', ...extra,
})
const T0 = Date.parse('2026-11-23T12:00:00Z')
const iso = (msAgo: number) => new Date(T0 - msAgo).toISOString()
let n = 0
const run = (workflow: string, state: string, startedAgo: number, seconds: number | null = 60): RunSummaryRow => ({
  run_id: `run-${workflow}-${n++}`,
  workflow_name: workflow,
  state,
  tier: 'yaml',
  started_at: iso(startedAgo),
  finished_at: seconds == null ? null : iso(startedAgo - seconds * 1000),
  current_step_id: null,
})

beforeEach(() => {
  n = 0
  localStorage.clear()
  useStore.setState({ workflowRuns: [], selectedRun: null, selectedRunId: null, snackbar: null, workflowNotice: null, workflowNoticeHosts: 0 })
  vi.spyOn(api, 'inspectWorkflowRun').mockImplementation(() => new Promise(() => {}))
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('libraryEntries', () => {
  it('lists stored workflows by name, each with its runs newest first and its last run', () => {
    const runs = [run('b', 'failed', 5000), run('a', 'completed', 9000), run('b', 'completed', 1000)]
    const [a, b] = libraryEntries([def('b'), def('a', 'py')], runs)

    expect([a.name, b.name]).toEqual(['a', 'b'])
    expect(a.kind).toBe('python')
    expect(b.kind).toBe('yaml')
    expect(b.runs.map(r => r.state)).toEqual(['completed', 'failed'])
    expect(b.lastRun?.state).toBe('completed')
  })

  it('keeps runs of a workflow that is not stored under one Other runs entry, last', () => {
    const entries = libraryEntries([def('a')], [run('gone', 'failed', 1000), run('a', 'completed', 2000)])

    expect(entries.map(e => e.name)).toEqual(['a', OTHER_RUNS])
    expect(entries[1].def).toBeNull()
    expect(entries[1].runs.map(r => r.workflow_name)).toEqual(['gone'])
  })

  it('has no Other runs entry when every run has a stored workflow', () => {
    expect(libraryEntries([def('a')], [run('a', 'completed', 1)]).map(e => e.name)).toEqual(['a'])
  })
})

describe('matchesLibrary', () => {
  const [nightly, report] = libraryEntries(
    [def('nightly-check', 'yaml', { description: 'Reads the orders table' }), def('report', 'py')],
    [run('nightly-check', 'failed', 1)],
  )

  it('searches the name and the description, ignoring case', () => {
    expect(matchesLibrary(nightly, 'NIGHT', 'all')).toBe(true)
    expect(matchesLibrary(nightly, 'orders', 'all')).toBe(true)
    expect(matchesLibrary(report, 'orders', 'all')).toBe(false)
    expect(matchesLibrary(report, '  ', 'all')).toBe(true)
  })

  it('filters by last run failed, YAML and Python', () => {
    expect(matchesLibrary(nightly, '', 'failed')).toBe(true)
    expect(matchesLibrary(report, '', 'failed')).toBe(false)
    expect(matchesLibrary(nightly, '', 'python')).toBe(false)
    expect(matchesLibrary(report, '', 'python')).toBe(true)
    expect(matchesLibrary(nightly, '', 'yaml')).toBe(true)
  })
})

describe('workflowStats and formatAgo', () => {
  it('counts runs and completions and takes the median of the finished durations', () => {
    const stats = workflowStats([run('a', 'completed', 1, 30), run('a', 'failed', 2, 90), run('a', 'completed', 3, 60), run('a', 'running', 4, null)])
    expect(stats).toEqual({ total: 4, completed: 2, typicalSeconds: 60 })
    expect(workflowStats([]).typicalSeconds).toBeNull()
    // A run that waits at a gate has a finished_at too, but it is not finished.
    expect(workflowStats([run('a', 'completed', 1, 30), run('a', 'awaiting_approval', 2, 90)]).typicalSeconds).toBe(30)
  })

  it('says how long ago, in words', () => {
    expect(formatAgo(iso(20_000), T0)).toBe('just now')
    expect(formatAgo(iso(5 * 60_000), T0)).toBe('5 min ago')
    expect(formatAgo(null, T0)).toBe('')
  })

  it('words a step condition for its chip', () => {
    expect(stepConditionLabel({ when: "steps.check.output.aaa != 'Failure'" })).toBe('if aaa is not Failure')
    expect(stepConditionLabel({ when: 'steps.check.output.n contains "x"' })).toBe('if n contains x')
    expect(stepConditionLabel({ when: null })).toBeNull()
  })
})

describe('WorkflowLibrary', () => {
  const defs = [def('nightly-check'), def('dlq-triage'), def('release-smoke', 'py')]
  const runs = [run('dlq-triage', 'failed', 1000), run('nightly-check', 'completed', 2000)]
  const renderLibrary = (onSelect = vi.fn()) => {
    render(<WorkflowLibrary defs={defs} runs={runs} loading={false} error={null} selected="nightly-check" onSelect={onSelect} onNew={() => {}} />)
    return onSelect
  }

  it('lists every workflow with its last run, and marks the selected one', () => {
    renderLibrary()
    const list = screen.getByRole('list', { name: 'Workflows' })
    expect(within(list).getAllByRole('button')).toHaveLength(3)
    expect(screen.getByTestId('library-row-nightly-check')).toHaveAttribute('aria-current', 'true')
    expect(screen.getByTestId('library-row-dlq-triage')).toHaveTextContent('Failed')
    expect(screen.getByTestId('library-row-release-smoke')).toHaveTextContent('Never run')
    expect(screen.getByRole('button', { name: 'All 3' })).toHaveAttribute('aria-pressed', 'true')
  })

  it('narrows the list as you type, and says so when nothing matches', () => {
    renderLibrary()
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search workflows' }), { target: { value: 'dlq' } })
    expect(within(screen.getByRole('list', { name: 'Workflows' })).getAllByRole('button')).toHaveLength(1)
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search workflows' }), { target: { value: 'zzz' } })
    expect(screen.getByTestId('library-no-match')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Clear search' }))
    expect(within(screen.getByRole('list', { name: 'Workflows' })).getAllByRole('button')).toHaveLength(3)
  })

  it('filters to workflows whose last run failed, and selects a workflow on click', () => {
    const onSelect = renderLibrary()
    fireEvent.click(screen.getByRole('button', { name: 'Last run failed 1' }))
    const rows = within(screen.getByRole('list', { name: 'Workflows' })).getAllByRole('button')
    expect(rows).toHaveLength(1)
    fireEvent.click(rows[0])
    expect(onSelect).toHaveBeenCalledWith('dlq-triage')
  })
})

describe('WorkflowDetail', () => {
  it('shows the last runs, then all of them on request, and opens one', () => {
    vi.spyOn(api, 'getWorkflowSpec').mockResolvedValue({ name: 'a', steps: [] })
    vi.spyOn(api, 'listWorkflows').mockResolvedValue([def('a')])
    const runs = Array.from({ length: RECENT_RUNS + 2 }, (_, i) => run('a', i % 2 ? 'failed' : 'completed', (i + 1) * 1000))
    const [entry] = libraryEntries([def('a')], runs)
    const onOpenRun = vi.fn()
    render(<WorkflowDetail entry={entry} reloadKey={0} onEdit={() => {}} onDeleted={() => {}} onOpenRun={onOpenRun} />)

    const list = screen.getByRole('list', { name: 'Runs of a' })
    expect(within(list).getAllByRole('button')).toHaveLength(RECENT_RUNS)
    expect(screen.getByTestId('stat-runs')).toHaveTextContent(String(RECENT_RUNS + 2))
    expect(screen.getByTestId('stat-completed')).toHaveTextContent(`4 of ${RECENT_RUNS + 2}`)
    fireEvent.click(screen.getByRole('button', { name: `Show all ${RECENT_RUNS + 2} runs` }))
    expect(within(list).getAllByRole('button')).toHaveLength(RECENT_RUNS + 2)
    fireEvent.click(within(list).getAllByRole('button')[0])
    expect(onOpenRun).toHaveBeenCalledWith(runs[0].run_id)
  })

  it('draws the flow preview, with each guarded step and where the run ends', async () => {
    vi.spyOn(api, 'listWorkflows').mockResolvedValue([def('a')])
    vi.spyOn(api, 'getWorkflowSpec').mockResolvedValue({
      name: 'a',
      version: 2,
      steps: [
        { id: 'check', provider: 'p', agent: 'g', prompt: 'x', next: 'fix' },
        { id: 'fix', provider: 'p', agent: 'g', prompt: 'y', when: "steps.check.output.verdict == 'fail'", next: null },
      ],
    })
    const [entry] = libraryEntries([def('a')], [])
    render(<WorkflowDetail entry={entry} reloadKey={0} onEdit={() => {}} onDeleted={() => {}} onOpenRun={() => {}} />)

    const preview = await screen.findByTestId('flow-preview')
    expect(within(preview).getByTestId('flow-node-check')).toHaveTextContent('check')
    expect(within(preview).getByTestId('flow-node-fix')).toHaveTextContent('fixif verdict is fail')
    // check goes to fix, and the run ends after fix.
    expect(within(preview).getByTestId('flow-edge-check-fix')).toBeInTheDocument()
    expect(within(preview).getByTestId('flow-end-fix')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Open flow/ })).toBeInTheDocument()
    expect(screen.getByTestId('stat-last')).toHaveTextContent('Never')
  })

  it('keeps Open flow off the diagram, so it covers no Run ends box, and a click on either opens the flow', async () => {
    vi.spyOn(api, 'listWorkflows').mockResolvedValue([def('a')])
    vi.spyOn(api, 'listWorkflowRuns').mockResolvedValue([])
    // A short flow: its end marker sits at the top right, where the button used to be.
    vi.spyOn(api, 'getWorkflowSpec').mockResolvedValue({
      name: 'a', version: 2, steps: [{ id: 'only', provider: 'p', agent: 'g', prompt: 'x', next: null }],
    })
    const [entry] = libraryEntries([def('a')], [])
    render(<WorkflowDetail entry={entry} reloadKey={0} onEdit={() => {}} onDeleted={() => {}} onOpenRun={() => {}} />)
    const preview = await screen.findByTestId('flow-preview')
    expect(within(preview).getByTestId('flow-end-only')).toBeInTheDocument()
    const open = screen.getByRole('button', { name: /Open flow/ })
    expect(preview.contains(open)).toBe(false)
    fireEvent.click(open)
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
    fireEvent.keyDown(window, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    fireEvent.click(preview)
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
  })

  it('labels its numbers as a lower bound when the run page is full', () => {
    vi.spyOn(api, 'getWorkflowSpec').mockResolvedValue({ name: 'a', steps: [] })
    vi.spyOn(api, 'listWorkflows').mockResolvedValue([def('a'), def('b')])
    // A full page: 200 runs of a, the rest of other workflows.
    const runs = Array.from({ length: RUN_PAGE_LIMIT }, (_, i) => run(i < 200 ? 'a' : 'z', 'completed', (i + 1) * 1000))
    const [a, b] = libraryEntries([def('a'), def('b')], runs)
    render(<WorkflowDetail entry={a} reloadKey={0} onEdit={() => {}} onDeleted={() => {}} onOpenRun={() => {}} />)
    expect(screen.getByTestId('stat-runs')).toHaveTextContent('200+')
    expect(screen.getByTestId('stat-completed')).toHaveTextContent('200 of the newest 200')
    expect(screen.getByRole('button', { name: 'Show the newest 200 runs' })).toBeInTheDocument()
    cleanup()

    render(<WorkflowDetail entry={b} reloadKey={0} onEdit={() => {}} onDeleted={() => {}} onOpenRun={() => {}} />)
    expect(screen.getByTestId('stat-last')).toHaveTextContent('No recent runs')
    expect(screen.getByTestId('stat-runs')).toHaveTextContent('0+')
  })
})

describe('fetchWorkflowRuns', () => {
  it('asks for the server\'s largest page', async () => {
    const list = vi.spyOn(api, 'listWorkflowRuns').mockResolvedValue([])
    await useStore.getState().fetchWorkflowRuns()
    expect(list).toHaveBeenCalledWith(RUN_PAGE_LIMIT)
    expect(RUN_PAGE_LIMIT).toBe(500)
  })
})

describe('WorkflowsPanel library', () => {
  it('opens on the first workflow, switches on click, and keeps the library while doing so', async () => {
    vi.spyOn(api, 'listWorkflows').mockResolvedValue([def('alpha'), def('beta')])
    vi.spyOn(api, 'getWorkflowSpec').mockImplementation(async name => ({ name, steps: [] }))
    vi.spyOn(api, 'listWorkflowRuns').mockResolvedValue([run('beta', 'failed', 1000)])
    render(<WorkflowsPanel />)

    expect(await screen.findByRole('heading', { name: 'alpha' })).toBeInTheDocument()
    fireEvent.click(await screen.findByTestId('library-row-beta'))
    expect(screen.getByRole('heading', { name: 'beta' })).toBeInTheDocument()
    await waitFor(() => expect(within(screen.getByRole('list', { name: 'Runs of beta' })).getAllByRole('button')).toHaveLength(1))
    expect(screen.getByRole('complementary', { name: 'Workflow library' })).toBeInTheDocument()
    // The run form follows the selection.
    expect(screen.getByTestId('run-form')).toBeInTheDocument()
  })
})
