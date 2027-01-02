import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { api, SessionDetail, Terminal } from '../api'
import { useStore } from '../store'
import { AgentPanel } from '../components/AgentPanel'
import { DashboardHome } from '../components/DashboardHome'

vi.mock('../components/TerminalView', () => ({ TerminalView: () => null }))

let detail: SessionDetail
beforeEach(() => {
  detail = {
    session: { id: 'cao-demo', name: 'cao-demo', status: 'active' },
    terminals: [{ id: 'abcd1234', tmux_session: 'cao-demo', tmux_window: 'developer-abcd1234', provider: 'kiro_cli', agent_profile: 'developer', description: 'Original responsibility', created_at: null, last_active: null }],
  }
  useStore.setState({ sessions: [detail.session], activeSession: 'cao-demo', activeSessionDetail: detail, terminalStatuses: {} })
  vi.spyOn(api, 'getSession').mockImplementation(async () => structuredClone(detail))
  vi.spyOn(api, 'listProfiles').mockResolvedValue([])
  vi.spyOn(api, 'listProviders').mockResolvedValue([])
  vi.spyOn(api, 'getTerminalStatus').mockResolvedValue('IDLE')
  vi.spyOn(api, 'getWorkingDirectory').mockResolvedValue({ working_directory: null })
  vi.spyOn(api, 'updateTerminalDescription').mockImplementation(async (id, description) => {
    detail = { ...detail, terminals: detail.terminals.map(t => t.id === id ? { ...t, description } : t) }
    return { id, description } as Terminal
  })
})
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.useRealTimers() })

for (const view of ['Home', 'Agents']) {
  for (const withOpenAgent of view === 'Home' ? [false, true] : [false]) {
    describe(`${view} ephemeral marker with onOpenAgent=${withOpenAgent}`, () => {
      it.each([true, false, undefined])('shows a badge only for ephemeral=%s', async ephemeral => {
        detail.terminals[0].ephemeral = ephemeral
        useStore.setState({ activeSessionDetail: detail })
        render(view === 'Home'
          ? <DashboardHome onNavigate={vi.fn()} onOpenAgent={withOpenAgent ? vi.fn() : undefined} />
          : <AgentPanel />)
        await screen.findByText('Original responsibility')
        if (ephemeral === true) {
          expect(screen.getByText('ephemeral')).toBeInTheDocument()
        } else {
          expect(screen.queryByText('ephemeral')).toBeNull()
        }
      })
    })
  }
  describe(`${view} quick send`, () => {
    it('opts into waiting refusal and directs the user to open the agent', async () => {
      const send = vi.spyOn(api, 'sendInput').mockRejectedValue(Object.assign(new Error('waiting'), { status: 409, kind: 'terminal_waiting_for_answer' }))
      render(view === 'Home' ? <DashboardHome onNavigate={vi.fn()} /> : <AgentPanel />)
      await screen.findByText('Original responsibility')
      fireEvent.click(screen.getByText('Message agent...'))
      fireEvent.change(screen.getByPlaceholderText('Type a message...'), { target: { value: '3' } })
      fireEvent.keyDown(screen.getByPlaceholderText('Type a message...'), { key: 'Enter' })
      await waitFor(() => expect(send).toHaveBeenCalledWith('abcd1234', '3', true))
      expect(useStore.getState().snackbar?.message).toContain('open it to answer')
    })

    it('shows why a message was refused and keeps it', async () => {
      const why = "CAO can't read this terminal's history right now. Nothing was typed: try again in a few minutes."
      detail.terminals[0].history_unavailable = "CAO can't read this terminal's history right now, so messages wait"
      const send = vi.spyOn(api, 'sendInput').mockRejectedValue(Object.assign(new Error(why), { status: 409, detail: why }))
      const [field] = await open()
      expect(screen.getByText(detail.terminals[0].history_unavailable)).toBeInTheDocument()
      fireEvent.change(field, { target: { value: 'my answer' } })
      enter(field)
      await waitFor(() => expect(send).toHaveBeenCalled())
      await waitFor(() => expect(useStore.getState().snackbar?.message).toBe(why))
      expect(field).toHaveValue('my answer')
    })

    async function open(terminals = 1) {
      for (let i = 1; i < terminals; i++) detail.terminals.push({ ...detail.terminals[0], id: `abcd000${i}`, description: null })
      useStore.setState({ activeSessionDetail: detail })
      render(view === 'Home' ? <DashboardHome onNavigate={vi.fn()} /> : <AgentPanel />)
      await screen.findByText('Original responsibility')
      for (const button of screen.getAllByText('Message agent...')) fireEvent.click(button)
      return screen.getAllByPlaceholderText('Type a message...')
    }
    function held() {
      const finish: (() => Promise<void>)[] = []
      const send = vi.spyOn(api, 'sendInput').mockImplementation(() => new Promise(resolve => {
        finish.push(() => act(async () => resolve({ success: true })))
      }))
      return { send, finish }
    }
    const enter = (field: HTMLElement) => fireEvent.keyDown(field, { key: 'Enter' })

    it('asks for the retry after a failed turn, in the request itself (#2132)', async () => {
      const fetched = vi.fn(async (_url: string) => new Response(JSON.stringify({ success: true })))
      vi.stubGlobal('fetch', fetched)
      try {
        const [field] = await open()
        fireEvent.change(field, { target: { value: 'retry' } })
        enter(field)
        await waitFor(() => expect(field).toHaveValue(''))
        expect(fetched.mock.calls.map(call => call[0]).filter(url => url.includes('/input'))).toEqual([
          '/terminals/abcd1234/input?message=retry&refuse_if_waiting=true&allow_failed_turn=true',
        ])
      } finally {
        vi.unstubAllGlobals()
      }
    })

    it('sends once on a double Enter, says so, and keeps what is typed meanwhile', async () => {
      const { send, finish } = held()
      const [field] = await open()
      fireEvent.change(field, { target: { value: 'first' } })
      enter(field)
      enter(field)
      expect(screen.getByRole('button', { name: /^Sending(…|\.\.\.)$/ })).toBeDisabled()
      fireEvent.change(field, { target: { value: 'second, unsent' } })
      enter(field)
      expect(send.mock.calls).toEqual([['abcd1234', 'first', true]])
      await finish[0]()
      expect(field).toHaveValue('second, unsent')
      expect(screen.queryByText(/^Sending/)).toBeNull()
      enter(field)
      await finish[1]()
      expect(send.mock.calls[1]).toEqual(['abcd1234', 'second, unsent', true])
      expect(field).toHaveValue('')
    })

    it.each(['run tests ', ' run tests', 'run tests n'])('keeps "%s", typed on while "run tests" was being sent', async typed => {
      const { finish } = held()
      const [field] = await open()
      fireEvent.change(field, { target: { value: 'run tests' } })
      enter(field)
      fireEvent.change(field, { target: { value: typed } })
      await finish[0]()
      expect(field).toHaveValue(typed)
    })

    it('sends without the spaces around, and clears the field with them', async () => {
      const { send, finish } = held()
      const [field] = await open()
      fireEvent.change(field, { target: { value: ' run tests ' } })
      enter(field)
      await finish[0]()
      expect(send).toHaveBeenCalledExactlyOnceWith('abcd1234', 'run tests', true)
      expect(field).toHaveValue('')
    })

    it('still guards one agent when another one is through', async () => {
      const { send, finish } = held()
      const [one, two] = await open(2)
      for (const field of [one, two]) {
        fireEvent.change(field, { target: { value: 'go' } })
        enter(field)
      }
      await finish[0]()
      expect(one).toHaveValue('')
      expect(screen.getAllByText(/^Sending/)).toHaveLength(1)
      enter(two)
      expect(send.mock.calls.map(call => call[0])).toEqual(['abcd1234', 'abcd0001'])
      await finish[1]()
      expect(two).toHaveValue('')
    })
  })
  describe(`${view} descriptions`, () => {
    it('renders, saves, clears and revalidates the confirmed value', async () => {
      render(view === 'Home' ? <DashboardHome onNavigate={vi.fn()} /> : <AgentPanel />)
      await screen.findByText('Original responsibility')
      fireEvent.click(screen.getByRole('button', { name: 'Edit agent description' }))
      fireEvent.change(screen.getByRole('textbox'), { target: { value: 'New responsibility' } })
      fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Enter' })
      await screen.findByText('New responsibility')
      expect(api.updateTerminalDescription).toHaveBeenCalledWith('abcd1234', 'New responsibility')
      fireEvent.click(screen.getByRole('button', { name: 'Edit agent description' }))
      fireEvent.change(screen.getByRole('textbox'), { target: { value: ' ' } })
      fireEvent.click(screen.getByRole('button', { name: 'Save' }))
      await waitFor(() => expect(screen.queryByText('New responsibility')).toBeNull())
      expect(api.updateTerminalDescription).toHaveBeenLastCalledWith('abcd1234', null)
      expect(useStore.getState().activeSessionDetail?.terminals[0].description).toBeNull()
      expect(api.getSession).toHaveBeenCalledWith('cao-demo')
    })

    it('preserves a draft across the five second poll', async () => {
      vi.useFakeTimers()
      await act(async () => { render(view === 'Home' ? <DashboardHome onNavigate={vi.fn()} /> : <AgentPanel />) })
      expect(screen.getByText('Original responsibility')).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: 'Edit agent description' }))
      fireEvent.change(screen.getByRole('textbox'), { target: { value: 'My draft' } })
      detail = { ...detail, terminals: detail.terminals.map(t => ({ ...t, description: 'Other operator edit' })) }
      await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
      expect(screen.getByRole('textbox')).toHaveValue('My draft')
      fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Escape' })
      expect(screen.getByText('Other operator edit')).toBeInTheDocument()
    })
  })
}
