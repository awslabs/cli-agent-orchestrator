import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { api, type SessionDetail, type TerminalMeta } from '../api'
import { useStore } from '../store'
import { DashboardHome } from '../components/DashboardHome'

vi.mock('../components/InboxPanel', () => ({ InboxPanel: () => null }))
vi.mock('../components/TerminalView', () => ({ TerminalView: () => null }))
vi.mock('../components/OutputViewer', () => ({ OutputViewer: () => null }))
vi.mock('../components/FleetStatusCard', () => ({ FleetStatusCard: () => null }))
vi.mock('../components/HealthCard', () => ({ HealthCard: () => null }))

const session = { id: 'demo', name: 'demo', status: 'active' }
const initialStore = useStore.getState()

function terminal(id: string, profile: string): TerminalMeta {
  return { id, tmux_session: 'demo', tmux_window: id, provider: 'mock_cli', agent_profile: profile,
    description: null, created_at: null, last_active: null }
}
const detail = (terminals: TerminalMeta[]): SessionDetail => ({ session, terminals })

async function settle() {
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
}

beforeEach(() => {
  vi.useFakeTimers()
  useStore.setState({ ...initialStore, sessions: [session] })
  vi.spyOn(api, 'listProfiles').mockResolvedValue([])
  vi.spyOn(api, 'getTerminalStatus').mockResolvedValue('idle')
  vi.spyOn(api, 'getSession').mockResolvedValue(detail([terminal('alpha001', 'developer'), terminal('review01', 'reviewer')]))
})

afterEach(() => {
  cleanup()
  vi.clearAllTimers()
  vi.useRealTimers()
  vi.restoreAllMocks()
  useStore.setState(initialStore, true)
})

describe('Home opens an agent', () => {
  it('stops the session poll while suspended and resumes on return', async () => {
    const read = vi.mocked(api.getSession)
    const { rerender } = render(<DashboardHome onNavigate={vi.fn()} suspended />)
    await settle()
    expect(read).not.toHaveBeenCalled()
    rerender(<DashboardHome onNavigate={vi.fn()} suspended={false} />)
    await settle()
    expect(read).toHaveBeenCalledTimes(1)
    rerender(<DashboardHome onNavigate={vi.fn()} suspended />)
    await act(async () => { await vi.advanceTimersByTimeAsync(6000) })
    expect(read).toHaveBeenCalledTimes(1)
  })
  it('opens the agent detail from its name and id', async () => {
    const onOpenAgent = vi.fn()
    render(<DashboardHome onNavigate={vi.fn()} onOpenAgent={onOpenAgent} />)
    await settle()
    const open = screen.getByRole('button', { name: 'Open reviewer review01' })
    expect(open).toHaveTextContent('reviewer')
    expect(open).toHaveTextContent('review01')
    fireEvent.click(open)
    expect(onOpenAgent).toHaveBeenCalledWith('review01')
  })

  it('gives the open target a 44 px height below the desktop breakpoint only', async () => {
    render(<DashboardHome onNavigate={vi.fn()} onOpenAgent={vi.fn()} />)
    await settle()
    const cls = screen.getByRole('button', { name: 'Open developer alpha001' }).className
    expect(cls).toMatch(/\bmax-lg:min-h-11\b/)
    expect(cls).not.toMatch(/(^|\s)min-h-/)
  })

  it('keeps the name as plain text when no handler is given', async () => {
    render(<DashboardHome onNavigate={vi.fn()} />)
    await settle()
    expect(screen.queryByRole('button', { name: /^Open developer/ })).toBeNull()
    expect(screen.getAllByText('developer').length).toBeGreaterThan(0)
  })
})
