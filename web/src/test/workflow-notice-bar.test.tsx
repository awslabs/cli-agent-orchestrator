import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, act, cleanup } from '@testing-library/react'
import { WorkflowNoticeBar, WORKFLOW_NOTICE_MS } from '../components/workflow/WorkflowNoticeBar'
import { useStore } from '../store'

const reset = () =>
  useStore.setState({ snackbar: null, workflowNotice: null, workflowNoticeHosts: 0 })

describe('Workflows message bar', () => {
  beforeEach(reset)
  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    reset()
  })

  it('shows a workflow message in the bar, not in the app-wide toast', () => {
    render(<WorkflowNoticeBar />)
    act(() => useStore.getState().showWorkflowNotice({ type: 'success', message: 'Started run r-1' }))

    const bar = screen.getByTestId('workflow-notice')
    expect(bar).toHaveTextContent('Started run r-1')
    expect(bar).toHaveAttribute('role', 'status')
    expect(bar).toHaveAttribute('data-type', 'success')
    expect(useStore.getState().snackbar).toBeNull()
  })

  it('announces an error as an alert', () => {
    render(<WorkflowNoticeBar />)
    act(() => useStore.getState().showWorkflowNotice({ type: 'error', message: 'Failed to cancel run' }))

    expect(screen.getByRole('alert')).toHaveTextContent('Failed to cancel run')
  })

  it('falls back to the toast when no Workflows bar is on screen', () => {
    useStore.getState().showWorkflowNotice({ type: 'error', message: 'Failed to load run' })

    expect(useStore.getState().snackbar).toEqual({ type: 'error', message: 'Failed to load run' })
    expect(useStore.getState().workflowNotice).toBeNull()
  })

  it('unregisters on unmount, so a later message goes to the toast and nothing stale is left', () => {
    const { unmount } = render(<WorkflowNoticeBar />)
    act(() => useStore.getState().showWorkflowNotice({ type: 'info', message: 'first' }))
    expect(useStore.getState().workflowNoticeHosts).toBe(1)

    unmount()
    expect(useStore.getState().workflowNoticeHosts).toBe(0)
    expect(useStore.getState().workflowNotice).toBeNull()

    useStore.getState().showWorkflowNotice({ type: 'info', message: 'second' })
    expect(useStore.getState().snackbar?.message).toBe('second')
  })

  it('hides after the toast timeout, and a repeated message restarts the timer', () => {
    vi.useFakeTimers()
    render(<WorkflowNoticeBar />)
    act(() => useStore.getState().showWorkflowNotice({ type: 'success', message: 'Saved workflow a' }))

    act(() => vi.advanceTimersByTime(WORKFLOW_NOTICE_MS - 500))
    act(() => useStore.getState().showWorkflowNotice({ type: 'success', message: 'Saved workflow a' }))
    act(() => vi.advanceTimersByTime(WORKFLOW_NOTICE_MS - 500))
    expect(screen.getByTestId('workflow-notice')).toBeInTheDocument()

    act(() => vi.advanceTimersByTime(600))
    expect(screen.queryByTestId('workflow-notice')).toBeNull()
  })

  it('can be dismissed', () => {
    render(<WorkflowNoticeBar />)
    act(() => useStore.getState().showWorkflowNotice({ type: 'info', message: 'Saved x' }))

    fireEvent.click(screen.getByRole('button', { name: 'Dismiss message' }))
    expect(screen.queryByTestId('workflow-notice')).toBeNull()
  })

  it('leaves other tabs on the app-wide toast', () => {
    render(<WorkflowNoticeBar />)
    act(() => useStore.getState().showSnackbar({ type: 'success', message: 'Session created' }))

    expect(useStore.getState().snackbar?.message).toBe('Session created')
    expect(screen.queryByTestId('workflow-notice')).toBeNull()
  })
})
