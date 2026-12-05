// Upgrading a YAML workflow to the current format from the Workflows page: the
// library's badge, filter chip and Upgrade all, the detail pane refusing to run
// an older file and offering Upgrade, and the UpgradeDialog that shows the
// rewrite and writes it.
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { api, type ApiError, type RunSummaryRow, type WorkflowDefRow, type WorkflowUpgradePreview } from '../api'
import { useStore } from '../store'
import { WorkflowLibrary } from '../components/workflow/WorkflowLibrary'
import { WorkflowDetail, OLD_FORMAT_MESSAGE } from '../components/workflow/WorkflowDetail'
import { UpgradeDialog, UPGRADE_STALE_MESSAGE, describeUpgradeError } from '../components/workflow/UpgradeDialog'
import { libraryEntries, matchesLibrary, needsUpgrade } from '../components/workflow/libraryModel'

const def = (name: string, over: Partial<WorkflowDefRow> = {}): WorkflowDefRow => ({
  name, source_path: `/wf/${name}.yaml`, mode: 'sequential', step_count: 2, description: '', indexed_at: '',
  format_version: 2, ...over,
})
const OLD = def('nightly-check', { format_version: 1 })
const CURRENT = def('dlq-triage')
const PYTHON = def('release-smoke', { source_path: '/wf/release-smoke.py', format_version: null })

const preview = (over: Partial<WorkflowUpgradePreview> = {}): WorkflowUpgradePreview => ({
  name: 'nightly-check',
  path: '/wf/nightly-check.yaml',
  from_version: 1,
  to_version: 2,
  needs_upgrade: true,
  source: 'name: nightly-check\nsteps:\n  - id: a\n',
  upgraded_source: 'version: 2\nname: nightly-check\nsteps:\n- id: a\n  next:\n',
  removed_keys: [],
  has_comments: false,
  content_hash: 'hash-1',
  ...over,
})

const apiError = (status: number, detail?: string): ApiError =>
  Object.assign(new Error(detail || `HTTP ${status}`), { status, detail }) as ApiError

const writeResult = { name: 'nightly-check', path: '/wf/nightly-check.yaml', content_hash: 'hash-2', findings: [] }

beforeEach(() => {
  localStorage.clear()
  useStore.setState({ workflowRuns: [], selectedRun: null, selectedRunId: null, snackbar: null, workflowNotice: null, workflowNoticeHosts: 0 })
  vi.spyOn(api, 'inspectWorkflowRun').mockImplementation(() => new Promise(() => {}))
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('needsUpgrade', () => {
  it('is true only for a YAML file older than the current format', () => {
    expect(needsUpgrade(OLD)).toBe(true)
    expect(needsUpgrade(CURRENT)).toBe(false)
    expect(needsUpgrade(PYTHON)).toBe(false)
    // A row from a server that does not send the field reads as current.
    expect(needsUpgrade(def('x', { format_version: undefined }))).toBe(false)
    expect(needsUpgrade(null)).toBe(false)
  })

  it('filters the library to the workflows that need one', () => {
    const [dlq, nightly, release] = libraryEntries([OLD, CURRENT, PYTHON], [])
    expect([dlq.name, nightly.name, release.name]).toEqual(['dlq-triage', 'nightly-check', 'release-smoke'])
    expect(matchesLibrary(nightly, '', 'upgrade')).toBe(true)
    expect(matchesLibrary(dlq, '', 'upgrade')).toBe(false)
    expect(matchesLibrary(release, '', 'upgrade')).toBe(false)
  })
})

describe('WorkflowLibrary: needs upgrade', () => {
  const runs: RunSummaryRow[] = []
  const renderLibrary = (defs: WorkflowDefRow[], onUpgraded = vi.fn()) => {
    render(
      <WorkflowLibrary
        defs={defs}
        runs={runs}
        loading={false}
        error={null}
        selected={null}
        onSelect={() => {}}
        onNew={() => {}}
        onUpgraded={onUpgraded}
      />,
    )
    return onUpgraded
  }

  it('badges each older workflow and offers a filter chip for them', () => {
    renderLibrary([OLD, CURRENT, PYTHON])
    expect(screen.getByTestId('library-upgrade-badge-nightly-check')).toHaveTextContent('Needs upgrade')
    expect(screen.queryByTestId('library-upgrade-badge-dlq-triage')).toBeNull()
    expect(screen.queryByTestId('library-upgrade-badge-release-smoke')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Needs upgrade 1' }))
    const rows = within(screen.getByRole('list', { name: 'Workflows' })).getAllByRole('button')
    expect(rows).toHaveLength(1)
    expect(rows[0]).toHaveTextContent('nightly-check')
  })

  it('shows neither the chip nor Upgrade all when every workflow is current', () => {
    renderLibrary([CURRENT, PYTHON])
    expect(screen.queryByRole('button', { name: /Needs upgrade/ })).toBeNull()
    expect(screen.queryByTestId('library-upgrade-all')).toBeNull()
  })

  it('Upgrade all upgrades every older workflow and lists what each one did', async () => {
    const show = vi.spyOn(api, 'previewWorkflowUpgrade').mockImplementation(async name => preview({ name, content_hash: `h-${name}` }))
    const write = vi.spyOn(api, 'upgradeWorkflow').mockResolvedValue(writeResult)
    const second = def('other', { format_version: 1 })
    const onUpgraded = renderLibrary([OLD, CURRENT, second])

    expect(screen.getByRole('button', { name: 'Upgrade all 2' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Upgrade all 2' }))
    await waitFor(() => expect(screen.getByTestId('library-upgrade-results')).toBeInTheDocument())
    expect(show.mock.calls.map(c => c[0])).toEqual(['nightly-check', 'other'])
    expect(write.mock.calls).toEqual([['nightly-check', 'h-nightly-check'], ['other', 'h-other']])
    const results = screen.getByTestId('library-upgrade-results')
    expect(results).toHaveTextContent('nightly-check: upgraded')
    expect(results).toHaveTextContent('other: upgraded')
    expect(onUpgraded).toHaveBeenCalled()
  })

  it('keeps going after one failure and names the reason', async () => {
    vi.spyOn(api, 'previewWorkflowUpgrade').mockImplementation(async name => preview({ name }))
    vi.spyOn(api, 'upgradeWorkflow').mockImplementation(async name => {
      if (name === 'nightly-check') throw apiError(409, 'it changed on disk')
      return writeResult
    })
    const second = def('other', { format_version: 1 })
    renderLibrary([OLD, second])

    fireEvent.click(screen.getByRole('button', { name: 'Upgrade all 2' }))
    await waitFor(() => expect(screen.getByTestId('library-upgrade-results')).toBeInTheDocument())
    const results = screen.getByTestId('library-upgrade-results')
    expect(results).toHaveTextContent('nightly-check: it changed on disk')
    expect(results).toHaveTextContent('other: upgraded')
  })

  it('writes nothing for a workflow the server says is already current', async () => {
    vi.spyOn(api, 'previewWorkflowUpgrade').mockResolvedValue(preview({ needs_upgrade: false }))
    const write = vi.spyOn(api, 'upgradeWorkflow')
    renderLibrary([OLD])
    fireEvent.click(screen.getByRole('button', { name: 'Upgrade all 1' }))
    await waitFor(() => expect(screen.getByTestId('library-upgrade-results')).toHaveTextContent('nightly-check: upgraded'))
    expect(write).not.toHaveBeenCalled()
  })
})

describe('WorkflowDetail on an older format', () => {
  const mount = (over: Partial<WorkflowDefRow> = {}, onEdit = vi.fn(), onUpgraded = vi.fn()) => {
    vi.spyOn(api, 'listWorkflows').mockResolvedValue([def('nightly-check', over)])
    const [entry] = libraryEntries([def('nightly-check', over)], [])
    render(
      <WorkflowDetail
        entry={entry}
        reloadKey={0}
        onEdit={onEdit}
        onDeleted={() => {}}
        onOpenRun={() => {}}
        onUpgraded={onUpgraded}
      />,
    )
    return { onEdit, onUpgraded }
  }

  it('refuses to run it, says why, and offers Upgrade', async () => {
    vi.spyOn(api, 'getWorkflowSpec').mockResolvedValue({
      name: 'nightly-check', version: 2, format_version: 1, needs_upgrade: true, steps: [], path: '/wf/nightly-check.yaml',
    })
    mount({ format_version: 1 })
    expect(await screen.findByTestId('run-blocked')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Run workflow' })).toBeDisabled()
    expect(screen.getByText(OLD_FORMAT_MESSAGE)).toBeInTheDocument()
    expect(screen.queryByTestId('run-form')).toBeNull()
    expect(screen.getByRole('button', { name: 'Upgrade workflow nightly-check' })).toBeInTheDocument()
  })

  it('offers the run form and no Upgrade button when the file is current', async () => {
    vi.spyOn(api, 'getWorkflowSpec').mockResolvedValue({
      name: 'nightly-check', version: 2, format_version: 2, needs_upgrade: false, steps: [], path: '/wf/nightly-check.yaml',
    })
    mount()
    expect(await screen.findByTestId('run-form')).toBeInTheDocument()
    expect(screen.queryByTestId('run-blocked')).toBeNull()
    expect(screen.queryByRole('button', { name: /^Upgrade workflow/ })).toBeNull()
  })

  it('opens the upgrade instead of the builder when Edit is pressed', async () => {
    vi.spyOn(api, 'getWorkflowSpec').mockResolvedValue({
      name: 'nightly-check', version: 2, format_version: 1, needs_upgrade: true, steps: [], path: '/wf/nightly-check.yaml',
    })
    vi.spyOn(api, 'previewWorkflowUpgrade').mockResolvedValue(preview())
    const { onEdit } = mount({ format_version: 1 })
    fireEvent.click(await screen.findByRole('button', { name: 'Edit workflow nightly-check' }))
    expect(await screen.findByRole('dialog', { name: 'Upgrade nightly-check' })).toBeInTheDocument()
    expect(onEdit).not.toHaveBeenCalled()
  })

  it('reads the spec, not only the index row, so a stale row still blocks the run', async () => {
    vi.spyOn(api, 'getWorkflowSpec').mockResolvedValue({
      name: 'nightly-check', version: 2, format_version: 1, needs_upgrade: true, steps: [], path: '/wf/nightly-check.yaml',
    })
    mount({ format_version: 2 })
    expect(await screen.findByTestId('run-blocked')).toBeInTheDocument()
  })
})

describe('UpgradeDialog', () => {
  it('shows the file as it is and as the upgrade writes it, then saves it', async () => {
    const show = vi.spyOn(api, 'previewWorkflowUpgrade').mockResolvedValue(preview())
    const write = vi.spyOn(api, 'upgradeWorkflow').mockResolvedValue(writeResult)
    const onClose = vi.fn()
    const onUpgraded = vi.fn()
    render(<UpgradeDialog name="nightly-check" onClose={onClose} onUpgraded={onUpgraded} />)

    expect(await screen.findByTestId('upgrade-before')).toHaveTextContent('name: nightly-check')
    expect(screen.getByTestId('upgrade-after')).toHaveTextContent('version: 2')
    expect(screen.getByTestId('upgrade-summary')).toHaveTextContent('written in YAML format 1')
    expect(show).toHaveBeenCalledWith('nightly-check')
    // Nothing to report, so no removed keys and no comment warning.
    expect(screen.queryByTestId('upgrade-removed')).toBeNull()
    expect(screen.queryByTestId('upgrade-comments')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: /Save the upgrade/ }))
    await waitFor(() => expect(write).toHaveBeenCalledWith('nightly-check', 'hash-1'))
    expect(onUpgraded).toHaveBeenCalledWith('nightly-check')
    expect(onClose).toHaveBeenCalled()
  })

  it('lists the keys the upgrade drops and warns about comments', async () => {
    vi.spyOn(api, 'previewWorkflowUpgrade').mockResolvedValue(
      preview({ removed_keys: ["step 'a': timeout_s", 'owner'], has_comments: true }),
    )
    render(<UpgradeDialog name="nightly-check" onClose={() => {}} onUpgraded={() => {}} />)

    const removed = await screen.findByTestId('upgrade-removed')
    expect(within(removed).getAllByRole('listitem').map(li => li.textContent)).toEqual(["step 'a': timeout_s", 'owner'])
    expect(screen.getByTestId('upgrade-comments')).toHaveTextContent('comments are not kept when the file is rewritten')
  })

  it('offers no save for a file that is already current', async () => {
    vi.spyOn(api, 'previewWorkflowUpgrade').mockResolvedValue(preview({ needs_upgrade: false, from_version: 2 }))
    render(<UpgradeDialog name="nightly-check" onClose={() => {}} onUpgraded={() => {}} />)
    expect(await screen.findByTestId('upgrade-summary')).toHaveTextContent('There is nothing to upgrade.')
    expect(screen.getByRole('button', { name: /Save the upgrade/ })).toBeDisabled()
  })

  it('says to reopen the upgrade when the file changed since it was shown', async () => {
    vi.spyOn(api, 'previewWorkflowUpgrade').mockResolvedValue(preview())
    vi.spyOn(api, 'upgradeWorkflow').mockRejectedValue(apiError(409, 'it changed since its upgrade was shown'))
    const onUpgraded = vi.fn()
    render(<UpgradeDialog name="nightly-check" onClose={() => {}} onUpgraded={onUpgraded} />)
    fireEvent.click(await screen.findByRole('button', { name: /Save the upgrade/ }))
    expect(await screen.findByText(UPGRADE_STALE_MESSAGE)).toBeInTheDocument()
    expect(onUpgraded).not.toHaveBeenCalled()
  })

  it('shows a failed read instead of an empty diff', async () => {
    vi.spyOn(api, 'previewWorkflowUpgrade').mockRejectedValue(apiError(400, 'it is a Python workflow'))
    render(<UpgradeDialog name="nightly-check" onClose={() => {}} onUpgraded={() => {}} />)
    expect(await screen.findByText('it is a Python workflow')).toBeInTheDocument()
    expect(screen.queryByTestId('upgrade-before')).toBeNull()
  })

  it('closes on Escape and on the close button', async () => {
    vi.spyOn(api, 'previewWorkflowUpgrade').mockResolvedValue(preview())
    const onClose = vi.fn()
    render(<UpgradeDialog name="nightly-check" onClose={onClose} onUpgraded={() => {}} />)
    fireEvent.keyDown(window, { key: 'Escape' })
    fireEvent.click(await screen.findByRole('button', { name: 'Close upgrade' }))
    expect(onClose).toHaveBeenCalledTimes(2)
  })

  it('maps the upgrade failures to their messages', () => {
    expect(describeUpgradeError(apiError(404), 'wf')).toBe("No workflow named 'wf' exists any more.")
    expect(describeUpgradeError(apiError(409, 'stale'), 'wf')).toBe(UPGRADE_STALE_MESSAGE)
    expect(describeUpgradeError(apiError(400, 'bad yaml'), 'wf')).toBe('bad yaml')
    expect(describeUpgradeError(undefined, 'wf')).toBe('Failed to upgrade this workflow.')
  })
})
