import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { api, type SessionDetail, type TerminalMeta } from '../api'
import { useStore } from '../store'
import { InboxScreen } from '../components/mobile/InboxScreen'

const initialStore = useStore.getState()

function terminal(session: string, id: string, profile: string, count?: number): TerminalMeta {
  return {
    id, tmux_session: session, tmux_window: id, provider: 'mock_cli', agent_profile: profile,
    description: null, created_at: null, last_active: null,
    ...(count === undefined ? {} : { pending_inbox_count: count }),
  }
}

function detail(name: string, terminals: TerminalMeta[]): SessionDetail {
  return { session: { id: name, name, status: 'active' }, terminals }
}

async function settle() {
  await act(async () => { await Promise.resolve(); await Promise.resolve() })
}

beforeEach(() => {
  useStore.setState({
    sessions: [
      { id: 'alpha', name: 'alpha', status: 'active' },
      { id: 'beta', name: 'beta', status: 'active' },
    ],
  })
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  useStore.setState(initialStore, true)
})

describe('InboxScreen', () => {
  it.each([59_999, 60_000])('shows the oldest age at the minute boundary (%s ms)', async age => {
    const now = Date.parse('2026-12-28T12:00:00Z')
    vi.spyOn(Date, 'now').mockReturnValue(now)
    const row = { ...terminal('alpha', 'rev1', 'reviewer', 1),
      oldest_pending_inbox_at: new Date(now - age).toISOString() }
    useStore.setState({ sessions: [{ id: 'alpha', name: 'alpha', status: 'active' }] })
    vi.spyOn(api, 'getSession').mockResolvedValue(detail('alpha', [row]))
    render(<InboxScreen onOpenAgent={() => {}} />)
    await settle()
    if (age === 60_000) {
      expect(screen.getByText('Oldest 1m ago')).toBeVisible()
      expect(screen.getByRole('button', { name: 'reviewer in alpha: 1 pending message, oldest 1m ago' })).toBeVisible()
    } else {
      expect(screen.queryByText(/Oldest/)).not.toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'reviewer in alpha: 1 pending message' })).toBeVisible()
    }
  })

  it('lists every agent, busiest inbox first, with its pending count', async () => {
    vi.spyOn(api, 'getSession').mockImplementation(async name => name === 'alpha'
      ? detail('alpha', [terminal('alpha', 'dev1', 'developer', 0), terminal('alpha', 'rev1', 'reviewer', 3)])
      : detail('beta', [terminal('beta', 'dev2', 'developer', 1)]))
    render(<InboxScreen onOpenAgent={() => {}} />)
    await settle()
    const rows = screen.getAllByRole('button', { name: /pending|No pending/ })
    expect(rows.map(r => r.getAttribute('aria-label'))).toEqual([
      'reviewer in alpha: 3 pending messages',
      'developer in beta: 1 pending message',
      'developer in alpha: No pending messages',
    ])
  })

  it('opens the PR 1 agent detail on tap', async () => {
    vi.spyOn(api, 'getSession').mockResolvedValue(detail('alpha', [terminal('alpha', 'rev1', 'reviewer', 2)]))
    useStore.setState({ sessions: [{ id: 'alpha', name: 'alpha', status: 'active' }] })
    const onOpenAgent = vi.fn()
    render(<InboxScreen onOpenAgent={onOpenAgent} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'reviewer in alpha: 2 pending messages' }))
    expect(onOpenAgent).toHaveBeenCalledWith('rev1')
  })

  it('keeps the sessions it could read when one read fails', async () => {
    vi.spyOn(api, 'getSession').mockImplementation(async name => {
      if (name === 'beta') throw new Error('boom')
      return detail('alpha', [terminal('alpha', 'dev1', 'developer', 1)])
    })
    render(<InboxScreen onOpenAgent={() => {}} />)
    await settle()
    expect(screen.getByRole('button', { name: 'developer in alpha: 1 pending message' })).toBeInTheDocument()
    expect(screen.getByText(/Could not read 1 session/)).toBeInTheDocument()
  })

  it('loads new sessions when the store changes after mount', async () => {
    useStore.setState({ sessions: [{ id: 'alpha', name: 'alpha', status: 'active' }] })
    const getSession = vi.spyOn(api, 'getSession').mockImplementation(async name => detail(name, []))
    render(<InboxScreen onOpenAgent={() => {}} />)
    await settle()
    await act(async () => { useStore.setState({ sessions: [
      { id: 'alpha', name: 'alpha', status: 'active' },
      { id: 'beta', name: 'beta', status: 'active' },
    ] }) })
    await settle()
    expect(getSession).toHaveBeenCalledWith('beta')
  })

  it('keeps existing rows visible while a changed session list refreshes', async () => {
    useStore.setState({ sessions: [{ id: 'alpha', name: 'alpha', status: 'active' }] })
    let resolveAlpha!: (value: SessionDetail) => void
    let resolveBeta!: (value: SessionDetail) => void
    let refreshing = false
    vi.spyOn(api, 'getSession').mockImplementation(name => {
      if (!refreshing) return Promise.resolve(detail('alpha', [terminal('alpha', 'old', 'reviewer', 2)]))
      return new Promise(resolve => {
        if (name === 'alpha') resolveAlpha = resolve
        else resolveBeta = resolve
      })
    })
    render(<InboxScreen onOpenAgent={() => {}} />)
    await settle()
    expect(screen.getByRole('button', { name: 'reviewer in alpha: 2 pending messages' })).toBeInTheDocument()

    refreshing = true
    await act(async () => { useStore.setState({ sessions: [
      { id: 'alpha', name: 'alpha', status: 'active' },
      { id: 'beta', name: 'beta', status: 'active' },
    ] }) })
    expect(screen.getByRole('button', { name: 'reviewer in alpha: 2 pending messages' })).toBeInTheDocument()
    expect(screen.queryByText('Loading…')).not.toBeInTheDocument()

    await act(async () => {
      resolveAlpha(detail('alpha', []))
      resolveBeta(detail('beta', [terminal('beta', 'new', 'developer', 1)]))
    })
    expect(screen.queryByRole('button', { name: 'reviewer in alpha: 2 pending messages' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'developer in beta: 1 pending message' })).toBeInTheDocument()
  })

  it('backs off after a partial read failure', async () => {
    vi.useFakeTimers()
    try {
      const getSession = vi.spyOn(api, 'getSession').mockImplementation(async name => {
        if (name === 'beta') throw new Error('unavailable')
        return detail(name, [])
      })
      render(<InboxScreen onOpenAgent={() => {}} />)
      await settle()
      expect(getSession).toHaveBeenCalledTimes(2)
      await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
      expect(getSession).toHaveBeenCalledTimes(2)
      await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
      expect(getSession).toHaveBeenCalledTimes(4)
    } finally {
      vi.useRealTimers()
    }
  })

  it('shows a load failure instead of an empty list when every read fails', async () => {
    vi.spyOn(api, 'getSession').mockRejectedValue(new Error('unavailable'))
    render(<InboxScreen onOpenAgent={() => {}} />)
    await settle()
    expect(screen.getByText('Could not read your agents. It will try again.')).toBeInTheDocument()
    expect(screen.queryByText(/showing the rest/)).not.toBeInTheDocument()
    expect(screen.queryByRole('list', { name: 'Agent inboxes' })).not.toBeInTheDocument()
  })

  it('does not show a false empty state when sessions arrive after mount', async () => {
    useStore.setState({ sessions: [], connected: false })
    let resolveDetail!: (value: SessionDetail) => void
    vi.spyOn(api, 'getSession').mockReturnValue(new Promise(resolve => { resolveDetail = resolve }))
    render(<InboxScreen onOpenAgent={() => {}} />)
    await settle()
    await act(async () => { useStore.setState({ sessions: [{ id: 'alpha', name: 'alpha', status: 'active' }], connected: true }) })
    await settle()
    expect(screen.getByText('Loading…')).toBeInTheDocument()
    expect(screen.queryByText('No agents are running.')).not.toBeInTheDocument()
    await act(async () => { resolveDetail(detail('alpha', [terminal('alpha', 'dev1', 'developer', 1)])) })
    expect(screen.getByRole('button', { name: 'developer in alpha: 1 pending message' })).toBeInTheDocument()
  })

  it('says so when there are no agents', async () => {
    useStore.setState({ sessions: [], connected: true })
    const spy = vi.spyOn(api, 'getSession')
    render(<InboxScreen onOpenAgent={() => {}} />)
    await settle()
    expect(screen.getByText('No agents are running.')).toBeInTheDocument()
    expect(spy).not.toHaveBeenCalled()
  })

  it('shows Loading until the first session list arrives', async () => {
    useStore.setState({ sessions: [], connected: false })
    render(<InboxScreen onOpenAgent={() => {}} />)
    await settle()
    expect(screen.getByText('Loading…')).toBeInTheDocument()
  })

  it('keeps Loading while the initial list fetch is pending, then reports failure and recovers on retry', async () => {
    useStore.setState({ sessions: [], connected: false })
    let rejectList!: (error: Error) => void
    vi.spyOn(api, 'listSessions').mockReturnValueOnce(new Promise((_resolve, reject) => { rejectList = reject }))
      .mockResolvedValueOnce([{ id: 'alpha', name: 'alpha', status: 'active' }])
    vi.spyOn(api, 'getSession').mockResolvedValue(detail('alpha', [terminal('alpha', 'dev1', 'developer', 1)]))
    render(<InboxScreen onOpenAgent={() => {}} />)
    const firstFetch = useStore.getState().fetchSessions()
    expect(screen.getByText('Loading…')).toBeInTheDocument()
    await act(async () => { rejectList(new Error('offline')); await firstFetch })
    expect(screen.getByText('Could not load agents. It will try again.')).toBeInTheDocument()
    expect(screen.queryByText('Loading…')).not.toBeInTheDocument()
    await act(async () => { await useStore.getState().fetchSessions() })
    await settle()
    expect(screen.getByRole('button', { name: 'developer in alpha: 1 pending message' })).toBeInTheDocument()
    expect(screen.queryByText('Could not load agents. It will try again.')).not.toBeInTheDocument()
  })
})
