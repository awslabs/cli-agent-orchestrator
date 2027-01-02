import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, renderHook, screen } from '@testing-library/react'
import { api, type Terminal } from '../api'
import { AgentDetail } from '../components/mobile/AgentDetail'
import { useVisualViewport } from '../hooks/useVisualViewport'
import { team } from './team-fixtures'

vi.mock('../components/mobile/LatestOutput', () => ({
  LatestOutput: ({ terminalId, busy, refreshToken, compact }: { terminalId: string; busy: boolean; refreshToken?: number; compact?: boolean }) => (
    <div data-testid="latest">{`${terminalId} busy=${busy} token=${refreshToken ?? 0} compact=${!!compact}`}</div>
  ),
}))
vi.mock('../components/mobile/MessageBar', () => ({
  MessageBar: ({ waiting, onSent, onWaiting, onOpenLiveTerminal }: { waiting: boolean; onSent?: () => void; onWaiting?: () => void; onOpenLiveTerminal?: () => void }) => (
    <div data-testid="bar">
      {`waiting=${waiting}`}
      <button onClick={onSent}>pretend sent</button>
      <button onClick={onWaiting}>pretend waiting conflict</button>
      <button onClick={onOpenLiveTerminal}>pretend open live terminal</button>
    </div>
  ),
}))
vi.mock('../components/TerminalView', () => ({
  TerminalView: ({ terminalId, onClose }: { terminalId: string; onClose: () => void }) => (
    <div role="dialog">live {terminalId}<button onClick={onClose}>close live</button></div>
  ),
}))

function terminal(over: Partial<Terminal> = {}): Terminal {
  return {
    id: 'review01', name: 'reviewer-d5b3', provider: 'mock_cli', session_name: 'cao-demo-alpha',
    agent_profile: 'reviewer', status: 'waiting_user_answer', last_active: null, ...over,
  } as Terminal
}

class FakeViewport extends EventTarget {
  height = 844
  offsetTop = 0
  width = 390
}
let vv: FakeViewport

async function settle() {
  await act(async () => { await Promise.resolve(); await Promise.resolve() })
}

beforeEach(() => {
  vv = new FakeViewport()
  Object.defineProperty(window, 'visualViewport', { configurable: true, get: () => vv })
  vi.spyOn(api, 'getLineage').mockResolvedValue(team())
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  // @ts-expect-error drop the override
  delete window.visualViewport
})

describe('useVisualViewport', () => {
  it('follows the visual viewport, which shrinks when the soft keyboard opens', () => {
    const { result } = renderHook(() => useVisualViewport())
    expect(result.current).toEqual({ height: 844, offsetTop: 0 })
    act(() => { vv.height = 420; vv.offsetTop = 12; vv.dispatchEvent(new Event('resize')) })
    expect(result.current).toEqual({ height: 420, offsetTop: 12 })
    act(() => { vv.offsetTop = 30; vv.dispatchEvent(new Event('scroll')) })
    expect(result.current).toEqual({ height: 420, offsetTop: 30 })
  })

  it('falls back to the window height without a visual viewport', () => {
    // @ts-expect-error simulate a browser without the API
    delete window.visualViewport
    Object.defineProperty(window, 'visualViewport', { configurable: true, get: () => undefined })
    const { result } = renderHook(() => useVisualViewport())
    expect(result.current).toEqual({ height: window.innerHeight, offsetTop: 0 })
  })
})

describe('AgentDetail', () => {
  it.each([true, false, undefined])('shows a badge only for ephemeral=%s', async ephemeral => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal({ ephemeral }))
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    if (ephemeral === true) {
      expect(screen.getByText('ephemeral')).toBeInTheDocument()
    } else {
      expect(screen.queryByText('ephemeral')).toBeNull()
    }
  })
  it('says next to the status that the history is missing for now', async () => {
    const notice = "CAO can't read this terminal's history right now, so messages wait"
    const get = vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal({ status: 'idle', history_unavailable: notice }))
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    expect(screen.getByText('Idle')).toBeInTheDocument()
    expect(screen.getByText(notice)).toBeInTheDocument()
    cleanup()
    get.mockResolvedValue(terminal({ status: 'idle' }))
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    expect(screen.queryByText(notice)).toBeNull()
  })
  it('names the agent, its session and its status in words', async () => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    expect(screen.getByRole('heading', { name: 'reviewer' })).toBeInTheDocument()
    expect(screen.getByText(/cao-demo-alpha/)).toBeInTheDocument()
    expect(screen.getByText('Awaiting Input')).toBeInTheDocument()
  })

  it('shows the latest output and an answer bar while the agent waits', async () => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    expect(screen.getByTestId('latest')).toHaveTextContent('review01 busy=false')
    expect(screen.getByTestId('bar')).toHaveTextContent('waiting=true')
  })

  it('opens the live terminal from the answer bar', async () => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'pretend open live terminal' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('live review01')
  })

  it('refreshes faster while the agent works', async () => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal({ status: 'processing' }))
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    expect(screen.getByTestId('latest')).toHaveTextContent('busy=true')
    expect(screen.getByTestId('bar')).toHaveTextContent('waiting=false')
  })

  it('refreshes the output once a message is sent', async () => {
    const get = vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'pretend sent' }))
    await settle()
    expect(screen.getByTestId('latest')).toHaveTextContent('token=1')
    expect(get).toHaveBeenCalledTimes(2)
  })

  it('refreshes terminal status immediately after a waiting conflict', async () => {
    const get = vi.spyOn(api, 'getTerminal')
      .mockResolvedValueOnce(terminal({ status: 'idle' }))
      .mockResolvedValue(terminal({ status: 'waiting_user_answer' }))
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    expect(screen.getByTestId('bar')).toHaveTextContent('waiting=false')
    fireEvent.click(screen.getByRole('button', { name: 'pretend waiting conflict' }))
    await settle()
    expect(get).toHaveBeenCalledTimes(2)
    expect(screen.getByTestId('bar')).toHaveTextContent('waiting=true')
  })

  it('goes back with a 44 px Back button', async () => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    const onBack = vi.fn()
    render(<AgentDetail terminalId="review01" onBack={onBack} />)
    await settle()
    const back = screen.getByRole('button', { name: 'Back' })
    expect(back.className).toMatch(/\bmin-h-11\b/)
    fireEvent.click(back)
    expect(onBack).toHaveBeenCalled()
  })

  it('opens and closes the live terminal', async () => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Live terminal' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('live review01')
    fireEvent.click(screen.getByRole('button', { name: 'close live' }))
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('says so when the agent is gone', async () => {
    vi.spyOn(api, 'getTerminal').mockRejectedValue(Object.assign(new Error('Terminal not found'), { status: 404 }))
    render(<AgentDetail terminalId="gone0001" onBack={() => {}} />)
    await settle()
    expect(screen.getByText('Agent not found or no longer running. Go Home to choose an agent.')).toBeInTheDocument()
    expect(screen.queryByTestId('bar')).toBeNull()
  })

  it('treats an agent id rejected by the server as gone, not retrying forever', async () => {
    vi.spyOn(api, 'getTerminal').mockRejectedValue(Object.assign(new Error('Invalid terminal id'), { status: 422 }))
    render(<AgentDetail terminalId="ZZZZ" onBack={() => {}} />)
    await settle()
    expect(screen.getByText('Agent not found or no longer running. Go Home to choose an agent.')).toBeInTheDocument()
  })

  it('turns compact when the visible height is short, as with the keyboard open in landscape', async () => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    expect(screen.getByTestId('latest')).toHaveTextContent('compact=false')
    expect(screen.getByText(/cao-demo-alpha/)).toBeInTheDocument()
    act(() => { vv.height = 300; vv.dispatchEvent(new Event('resize')) })
    expect(screen.getByTestId('latest')).toHaveTextContent('compact=true')
    expect(screen.queryByText(/cao-demo-alpha/)).toBeNull()
  })

  it('stays full on a short screen while the keyboard is closed, as a phone in landscape', async () => {
    vv.height = window.innerHeight
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    const tall = window.innerHeight
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 375 })
    try {
      vv.height = 375
      render(<AgentDetail terminalId="review01" onBack={() => {}} />)
      await settle()
      expect(screen.getByTestId('latest')).toHaveTextContent('compact=false')
    } finally {
      Object.defineProperty(window, 'innerHeight', { configurable: true, value: tall })
    }
  })

  it('fills the visual viewport, so the bar rides above the keyboard', async () => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    const screenEl = screen.getByRole('region', { name: 'Agent reviewer' })
    expect(screenEl.style.height).toBe('844px')
    act(() => { vv.height = 420; vv.dispatchEvent(new Event('resize')) })
    expect(screenEl.style.height).toBe('420px')
    expect(screenEl.style.top).toBe('0px')
  })
})

describe('AgentDetail Team tab', () => {
  it('names the team size on its tab once the lineage is read', async () => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    expect(screen.getByRole('tab', { name: 'Output' })).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByRole('tab', { name: 'Team · 5' })).toHaveAttribute('aria-selected', 'false')
  })

  it('draws the team in place of the output, and opens a live agent from it', async () => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    const open = vi.fn()
    render(<AgentDetail terminalId="review01" onBack={() => {}} onOpenAgent={open} />)
    await settle()
    fireEvent.click(screen.getByRole('tab', { name: 'Team · 5' }))
    await settle()
    expect(screen.queryByTestId('latest')).toBeNull()
    expect(screen.queryByTestId('bar')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /^Open reviewer/ }))
    expect(open).toHaveBeenCalledWith('rev00001')
    fireEvent.click(screen.getByRole('tab', { name: 'Output' }))
    expect(screen.getByTestId('latest')).toBeInTheDocument()
  })

  it('reads the lineage once for the tab, then every 5 s only while the tab is open', async () => {
    vi.useFakeTimers()
    try {
      vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
      const lineage = vi.mocked(api.getLineage)
      render(<AgentDetail terminalId="review01" onBack={() => {}} />)
      await settle()
      expect(lineage).toHaveBeenCalledTimes(1)
      expect(lineage).toHaveBeenLastCalledWith('review01', 10)
      await act(async () => { vi.advanceTimersByTime(15_000) })
      expect(lineage).toHaveBeenCalledTimes(1)
      fireEvent.click(screen.getByRole('tab', { name: 'Team · 5' }))
      await settle()
      expect(lineage).toHaveBeenCalledTimes(2)
      await act(async () => { vi.advanceTimersByTime(5_000) })
      await settle()
      expect(lineage).toHaveBeenCalledTimes(3)
      fireEvent.click(screen.getByRole('tab', { name: 'Output' }))
      await act(async () => { vi.advanceTimersByTime(15_000) })
      expect(lineage).toHaveBeenCalledTimes(3)
    } finally {
      vi.useRealTimers()
    }
  })

  it('opens on the Team tab when asked, as when following the graph, and reads the lineage once', async () => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    render(<AgentDetail terminalId="review01" onBack={() => {}} initialView="team" />)
    await settle()
    expect(screen.getByRole('tab', { name: 'Team · 5' })).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByRole('group', { name: 'Team graph' })).toBeInTheDocument()
    expect(screen.queryByTestId('latest')).toBeNull()
    expect(api.getLineage).toHaveBeenCalledTimes(1)
  })

  it('moves between the tabs with the arrow keys, Home and End, and labels the panel by its tab', async () => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    const output = screen.getByRole('tab', { name: 'Output' })
    const teamTab = screen.getByRole('tab', { name: 'Team · 5' })
    expect([output.tabIndex, teamTab.tabIndex]).toEqual([0, -1])
    expect(screen.getByRole('tabpanel', { name: 'Output' })).toBeInTheDocument()
    fireEvent.keyDown(output, { key: 'ArrowRight' })
    await settle()
    expect(teamTab).toHaveAttribute('aria-selected', 'true')
    expect(teamTab).toHaveFocus()
    expect(screen.getByRole('tabpanel', { name: 'Team · 5' })).toBeInTheDocument()
    fireEvent.keyDown(teamTab, { key: 'Home' })
    expect(output).toHaveAttribute('aria-selected', 'true')
    expect(output).toHaveFocus()
    fireEvent.keyDown(output, { key: 'End' })
    expect(teamTab).toHaveFocus()
    fireEvent.keyDown(teamTab, { key: 'ArrowLeft' })
    expect(output).toHaveFocus()
  })

  it('asks for more levels when the walk was cut short', async () => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    const lineage = vi.mocked(api.getLineage).mockResolvedValue(team({ truncated: true }))
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    fireEvent.click(screen.getByRole('tab', { name: 'Team · 5' }))
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Show more levels' }))
    await settle()
    expect(lineage).toHaveBeenLastCalledWith('review01', 25)
  })

  it('stops reading the lineage after a 404, though the Team tab stays open', async () => {
    vi.useFakeTimers()
    try {
      vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
      const lineage = vi.mocked(api.getLineage).mockRejectedValue(Object.assign(new Error('404'), { status: 404 }))
      render(<AgentDetail terminalId="review01" onBack={() => {}} initialView="team" />)
      await settle()
      expect(screen.getByText('No team is recorded for this agent.')).toBeInTheDocument()
      const calls = lineage.mock.calls.length
      await act(async () => { vi.advanceTimersByTime(20_000) })
      await settle()
      expect(lineage.mock.calls.length).toBe(calls)
    } finally {
      vi.useRealTimers()
    }
  })

  it.each([
    [404, 'the terminal has no launch record'],
    [422, 'the route cannot take the id'],
  ])('says no team is recorded on a %i (%s)', async (status) => {
    vi.spyOn(api, 'getTerminal').mockResolvedValue(terminal())
    vi.mocked(api.getLineage).mockRejectedValue(Object.assign(new Error(`${status}`), { status }))
    render(<AgentDetail terminalId="review01" onBack={() => {}} />)
    await settle()
    fireEvent.click(screen.getByRole('tab', { name: 'Team' }))
    await settle()
    expect(screen.getByText('No team is recorded for this agent.')).toBeInTheDocument()
  })
})
