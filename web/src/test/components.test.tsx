import { describe, it, expect, vi, beforeEach, afterAll } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { StatusBadge } from '../components/StatusBadge'
import { ErrorBoundary } from '../components/ErrorBoundary'
import { ConfirmModal } from '../components/ConfirmModal'
import { FALLBACK_PROVIDERS } from '../components/AgentPanel'

describe('StatusBadge', () => {
  it('renders idle status', () => {
    render(<StatusBadge status="idle" />)
    expect(screen.getByText('Idle')).toBeInTheDocument()
  })

  it('renders processing status', () => {
    render(<StatusBadge status="processing" />)
    expect(screen.getByText('Processing')).toBeInTheDocument()
  })

  it('renders completed status', () => {
    render(<StatusBadge status="completed" />)
    expect(screen.getByText('Completed')).toBeInTheDocument()
  })

  it('renders error status', () => {
    render(<StatusBadge status="error" />)
    expect(screen.getByText('Error')).toBeInTheDocument()
  })

  it('renders waiting_user_answer status', () => {
    render(<StatusBadge status="waiting_user_answer" />)
    expect(screen.getByText('Awaiting Input')).toBeInTheDocument()
  })

  it('renders null status as unknown', () => {
    render(<StatusBadge status={null} />)
    expect(screen.getByText('Unknown')).toBeInTheDocument()
  })
})

describe('ErrorBoundary', () => {
  // Suppress console.error for intentional error throws
  const consoleSpy = vi.spyOn(console, 'error').mockImplementation(() => {})

  afterAll(() => consoleSpy.mockRestore())

  function ThrowingComponent(): React.JSX.Element {
    throw new Error('Test error')
  }

  it('catches errors and shows fallback', () => {
    render(
      <ErrorBoundary>
        <ThrowingComponent />
      </ErrorBoundary>
    )
    expect(screen.getByText(/something went wrong/i)).toBeInTheDocument()
  })

  it('renders children when no error', () => {
    render(
      <ErrorBoundary>
        <div>Hello</div>
      </ErrorBoundary>
    )
    expect(screen.getByText('Hello')).toBeInTheDocument()
  })
})

describe('ConfirmModal', () => {
  it('resets the typed confirmation on reopen so a previous confirmation never carries over', () => {
    const props = {
      title: 'Delete profile',
      message: 'Sure?',
      details: [],
      confirmLabel: 'Delete',
      variant: 'danger' as const,
      loading: false,
      confirmationText: 'prof-x',
      onConfirm: () => {},
      onCancel: () => {},
    }
    const { rerender } = render(<ConfirmModal open={true} {...props} />)
    fireEvent.change(screen.getByRole('textbox', { name: /confirmation text/i }), { target: { value: 'prof-x' } })
    expect(screen.getByRole('button', { name: 'Delete' })).toBeEnabled()

    rerender(<ConfirmModal open={false} {...props} />)
    rerender(<ConfirmModal open={true} {...props} />)
    expect(screen.getByRole('textbox', { name: /confirmation text/i })).toHaveValue('')
    expect(screen.getByRole('button', { name: 'Delete' })).toBeDisabled()
  })

  it('renders when open', () => {
    render(
      <ConfirmModal
        open={true}
        title="Delete Item"
        message="Are you sure?"
        details={[]}
        confirmLabel="Delete"
        variant="danger"
        loading={false}
        onConfirm={() => {}}
        onCancel={() => {}}
      />
    )
    expect(screen.getByText('Delete Item')).toBeInTheDocument()
    expect(screen.getByText('Are you sure?')).toBeInTheDocument()
    expect(screen.getByText('Delete')).toBeInTheDocument()
    expect(screen.getByText('Cancel')).toBeInTheDocument()
  })

  it('does not render when closed', () => {
    render(
      <ConfirmModal
        open={false}
        title="Delete Item"
        message="Are you sure?"
        details={[]}
        confirmLabel="Delete"
        variant="danger"
        loading={false}
        onConfirm={() => {}}
        onCancel={() => {}}
      />
    )
    expect(screen.queryByText('Delete Item')).not.toBeInTheDocument()
  })

  it('shows details when provided', () => {
    render(
      <ConfirmModal
        open={true}
        title="Confirm"
        message="Check details"
        details={[{ label: 'Name', value: 'test-flow' }, { label: 'Schedule', value: '0 9 * * *' }]}
        confirmLabel="OK"
        variant="danger"
        loading={false}
        onConfirm={() => {}}
        onCancel={() => {}}
      />
    )
    expect(screen.getByText('Name')).toBeInTheDocument()
    expect(screen.getByText('test-flow')).toBeInTheDocument()
    expect(screen.getByText('Schedule')).toBeInTheDocument()
  })

  it('shows loading state', () => {
    render(
      <ConfirmModal
        open={true}
        title="Deleting"
        message="Please wait"
        details={[]}
        confirmLabel="Delete"
        variant="danger"
        loading={true}
        onConfirm={() => {}}
        onCancel={() => {}}
      />
    )
    const button = screen.getByText('Closing...').closest('button')
    expect(button).toBeDisabled()
  })
})

describe('FALLBACK_PROVIDERS', () => {
  it('includes opencode_cli', () => {
    expect(FALLBACK_PROVIDERS).toContain('opencode_cli')
  })

  it('includes all known providers', () => {
    const expected = ['kiro_cli', 'claude_code', 'q_cli', 'codex', 'gemini_cli', 'hermes', 'kimi_cli', 'qwen_cli', 'copilot_cli', 'opencode_cli', 'cursor_cli', 'grok_cli', 'vibe']
    for (const p of expected) {
      expect(FALLBACK_PROVIDERS).toContain(p)
    }
  })

  it('maps to enabled select options with default underscore label', () => {
    // Simulates the fallback option construction used in AgentPanel
    const options = FALLBACK_PROVIDERS.map(n => ({
      value: n,
      label: n.replace(/_/g, ' '),
      disabled: false,
    }))
    const opencodeOption = options.find(o => o.value === 'opencode_cli')
    expect(opencodeOption).toBeDefined()
    // opencode_cli uses the default underscore-to-space replacement
    expect(opencodeOption!.label).toBe('opencode cli')
    expect(opencodeOption!.disabled).toBe(false)

    const kiroOption = options.find(o => o.value === 'kiro_cli')
    expect(kiroOption).toBeDefined()
    expect(kiroOption!.label).toBe('kiro cli')
  })

  it('provides an opencode_cli option on empty providers', () => {
    // Simulates: when providers.length === 0, fallback is used
    const noProviders: any[] = []
    const effective = noProviders.length > 0 ? noProviders : FALLBACK_PROVIDERS.map(n => ({ name: n, binary: '', installed: true }))
    const names = effective.map(p => p.name)
    expect(names).toContain('opencode_cli')
    expect(names).toContain('grok_cli')
  })
})
