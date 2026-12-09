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
})
