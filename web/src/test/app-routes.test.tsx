import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useState } from 'react'
import App from '../App'
import { useStore } from '../store'
import { ConfirmModal } from '../components/ConfirmModal'
import { InboxPanel } from '../components/InboxPanel'

// The panels are stubbed: this file tests the shell's routing, not the pages.
vi.mock('../components/DashboardHome', () => ({
  DashboardHome: ({ onOpenAgent }: { onOpenAgent?: (id: string) => void }) => {
    const [draft, setDraft] = useState('')
    return <div data-testid="panel">home<input aria-label="Home draft" value={draft} onChange={event => setDraft(event.target.value)} />
      <button onClick={() => onOpenAgent?.('alpha001')}>open alpha001</button></div>
  },
}))
vi.mock('../components/ProfilesPanel', () => ({ ProfilesPanel: () => <div data-testid="panel">profiles</div> }))
vi.mock('../components/AgentPanel', () => ({ AgentPanel: ({ openSpawn, onSpawnClose }: { openSpawn: boolean; onSpawnClose: () => void }) => {
  const [confirm, setConfirm] = useState(false)
  const [inbox, setInbox] = useState(false)
  return <div data-testid="panel">agents {openSpawn ? 'spawn open' : 'spawn closed'}
    <button onClick={onSpawnClose}>close spawn</button>
    <button onClick={() => setConfirm(true)}>open confirmation</button>
    <button onClick={() => setInbox(true)}>open inbox overlay</button>
    <ConfirmModal open={confirm} title="Confirm test" message="Test" onConfirm={() => setConfirm(false)} onCancel={() => setConfirm(false)} />
    {inbox && <InboxPanel terminalId="alpha001" onClose={() => setInbox(false)} />}
  </div>
} }))
vi.mock('../components/FlowsPanel', () => ({ FlowsPanel: () => <div data-testid="panel">flows</div> }))
vi.mock('../components/SettingsPanel', () => ({ SettingsPanel: () => <div data-testid="panel">settings</div> }))
vi.mock('../components/MemoryPanel', () => ({ MemoryPanel: () => <div data-testid="panel">memory</div> }))
vi.mock('../components/WorkflowsPanel', () => ({ WorkflowsPanel: () => <div data-testid="panel">workflows</div> }))
vi.mock('../components/TasksPanel', () => ({
  TasksPanel: ({ onOpenAgent }: { onOpenAgent: (id: string) => void }) => (
    <div data-testid="panel">tasks<button onClick={() => onOpenAgent('alpha001')}>open task agent</button></div>
  ),
}))
vi.mock('../components/WorkspacePanel', () => ({ WorkspacePanel: () => <div data-testid="panel">workspace</div> }))
vi.mock('../components/PluginsPanel', () => ({ PluginsPanel: () => <div data-testid="panel">plugins</div> }))
vi.mock('../components/mobile/InboxScreen', () => ({
  InboxScreen: ({ onOpenAgent }: { onOpenAgent: (id: string) => void }) => (
    <div data-testid="panel">inbox<button onClick={() => onOpenAgent('alpha001')}>open inbox agent</button></div>
  ),
}))
vi.mock('../components/mobile/AgentDetail', () => ({
  AgentDetail: ({ terminalId, onBack, onOpenAgent, initialView }: {
    terminalId: string; onBack: () => void; onOpenAgent?: (id: string) => void; initialView?: string
  }) => (
    <div data-testid="agent">agent {terminalId} on {initialView ?? 'output'}<button onClick={onBack}>back from agent</button>
      <button onClick={() => onOpenAgent?.('review01')}>open review01 from the graph</button>
      <button onClick={() => onOpenAgent?.(`${terminalId}n`)}>open the next agent from the graph</button></div>
  ),
}))

const okJson = (data: unknown) => ({
  ok: true, status: 200, statusText: 'OK',
  json: () => Promise.resolve(data), text: () => Promise.resolve(JSON.stringify(data)),
})

const refuse = (status: number) => ({ ...okJson({ detail: 'x' }), ok: false, status, statusText: 'x' })

function stubFetch(memoryEnabled: boolean, backlog: unknown = refuse(404)) {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.includes('/health')) return okJson({ status: 'ok', components: {} })
    if (url.includes('/backlog/status')) return backlog
    if (url.includes('/settings/memory')) return okJson({ enabled: memoryEnabled })
    return okJson([])
  }))
}

const initialStore = useStore.getState()

function setHash(hash: string) {
  window.history.replaceState(null, '', `/${hash}`)
}

function goHash(hash: string) {
  act(() => {
    setHash(hash)
    window.dispatchEvent(new HashChangeEvent('hashchange'))
  })
}

async function renderApp(hash = '', memoryEnabled = false, backlog?: unknown) {
  setHash(hash)
  stubFetch(memoryEnabled, backlog)
  render(<App />)
  await act(async () => { await Promise.resolve(); await Promise.resolve() })
}

const panel = () => screen.getByTestId('panel').textContent

beforeEach(() => {
  useStore.setState(initialStore, true)
})

afterEach(() => {
  cleanup()
  delete (HTMLElement.prototype as unknown as { scrollIntoView?: () => void }).scrollIntoView
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  setHash('')
})

describe('the Tasks page in the menu', () => {
  const on = okJson({ mode: 'effective' })
  const tab = () => screen.queryByRole('tab', { name: /Tasks/ })

  it('is not in the menu while the backlog is off, and a saved link still opens it', async () => {
    await renderApp()
    expect(tab()).toBeNull()
    goHash('#/more')
    expect(screen.queryByRole('button', { name: /^Tasks/ })).toBeNull()
    goHash('#/tasks')
    expect(panel()).toContain('tasks')
  })

  it.each([['on', on], ['waiting for tasks.enabled', okJson({ mode: 'diagnostic' })], ['refused', refuse(403)], ['without a login', refuse(401)]])(
    'is the last tab while the backlog is %s', async (_name, backlog) => {
      await renderApp('', true, backlog)
      const tabs = screen.getAllByRole('tab')
      expect(tabs[tabs.length - 1]).toHaveTextContent('Tasks')
      // The shortcuts of the other tabs did not move; Tasks has the next number.
      fireEvent.keyDown(window, { key: '8', altKey: true })
      expect(panel()).toBe('workspace')
      fireEvent.keyDown(window, { key: '9', altKey: true })
      expect(panel()).toContain('tasks')
    })

  it('stays out of the menu when the answer is a web page or an error', async () => {
    await renderApp('', false, { ...okJson(null), text: async () => '<!doctype html>' })
    expect(tab()).toBeNull()
    cleanup()
    await renderApp('', false, refuse(500))
    expect(tab()).toBeNull()
  })

  it('is the first row of More on a phone', async () => {
    await renderApp('#/more', false, on)
    const list = screen.getByRole('list', { name: 'More pages' })
    expect(list.querySelector('button')).toHaveTextContent('Tasks')
    fireEvent.click(screen.getByRole('button', { name: /^Tasks/ }))
    expect(window.location.hash).toBe('#/tasks')
    expect(screen.getByTestId('screen-title')).toHaveTextContent('Tasks')
    expect(screen.getByRole('button', { name: 'More' })).toHaveAttribute('aria-current', 'page')
  })

  it('opens an agent from a task', async () => {
    await renderApp('#/tasks', false, on)
    fireEvent.click(screen.getByRole('button', { name: 'open task agent' }))
    expect(screen.getByTestId('agent')).toHaveTextContent('agent alpha001')
    expect(window.location.hash).toBe('#/agent/alpha001')
  })
})

describe('tab routes', () => {
  it('makes the phone bar inert for confirmation and inbox overlays, then releases it on close or unmount', async () => {
    HTMLElement.prototype.scrollIntoView = vi.fn()
    await renderApp('#/agents')
    const bar = screen.getByRole('button', { name: 'New agent' }).closest('nav')?.parentElement
    expect(bar).not.toHaveAttribute('inert')
    fireEvent.click(screen.getByRole('button', { name: 'open confirmation' }))
    expect(bar).toHaveAttribute('inert')
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(bar).not.toHaveAttribute('inert')
    fireEvent.click(screen.getByRole('button', { name: 'open inbox overlay' }))
    expect(bar).toHaveAttribute('inert')
    goHash('#/home')
    expect(bar).not.toHaveAttribute('inert')
    goHash('#/new')
    expect(bar).toHaveAttribute('inert')
  })
  it('opens Home with no hash', async () => {
    await renderApp()
    expect(panel()).toContain('home')
    expect(screen.getByRole('tab', { name: /Home/ })).toHaveAttribute('aria-selected', 'true')
  })

  it('resumes the tab named in the hash on load', async () => {
    await renderApp('#/flows')
    expect(panel()).toBe('flows')
    expect(screen.getByRole('tab', { name: /Flows/ })).toHaveAttribute('aria-selected', 'true')
  })

  it('writes the hash when a tab is chosen', async () => {
    await renderApp()
    fireEvent.click(screen.getByRole('tab', { name: /Settings/ }))
    expect(panel()).toBe('settings')
    expect(window.location.hash).toBe('#/settings')
  })

  it('follows the hash on back and forward', async () => {
    await renderApp()
    goHash('#/workflows')
    expect(panel()).toBe('workflows')
  })

  it('falls back to Home for an unknown hash', async () => {
    await renderApp('#/no-such-page')
    expect(panel()).toContain('home')
  })

  it('falls back to Home for the Plugins hash while that tab is not offered', async () => {
    await renderApp('#/plugins')
    expect(panel()).toContain('home')
  })

  it('falls back to Home for the Memory hash once memory reports disabled', async () => {
    await renderApp('#/memory', false)
    await waitFor(() => expect(panel()).toContain('home'))
  })

  it('opens Memory from its hash when memory is enabled', async () => {
    await renderApp('#/memory', true)
    await waitFor(() => expect(panel()).toBe('memory'))
  })

  it('refuses a hash change while a save holds the nav lock, and restores the hash', async () => {
    await renderApp('#/flows')
    useStore.setState({ navLockCount: 1 })
    goHash('#/settings')
    expect(panel()).toBe('flows')
    expect(window.location.hash).toBe('#/flows')
  })
})

describe('agent route', () => {
  it('opens an agent from Home and writes its hash', async () => {
    await renderApp()
    fireEvent.click(screen.getByRole('button', { name: 'open alpha001' }))
    expect(screen.getByTestId('agent')).toHaveTextContent('agent alpha001 on output')
    expect(window.location.hash).toBe('#/agent/alpha001')
  })

  it('follows the Team graph to the next agent on its Team tab, and Back keeps that tab', async () => {
    await renderApp()
    fireEvent.click(screen.getByRole('button', { name: 'open alpha001' }))
    fireEvent.click(screen.getByRole('button', { name: 'open review01 from the graph' }))
    expect(screen.getByTestId('agent')).toHaveTextContent('agent review01 on team')
    expect(window.location.hash).toBe('#/agent/review01')
    // A real Back, which also pops the entry this test pushed: the history is shared
    // across this file, and a later test steps back through it.
    await act(async () => { window.history.back(); await new Promise(resolve => setTimeout(resolve, 30)) })
    expect(window.location.hash).toBe('#/agent/alpha001')
    expect(screen.getByTestId('agent')).toHaveTextContent('agent alpha001 on team')
  })

  it("steps the agent screen's Back through each agent opened from the graph, then Home", async () => {
    const backFromAgent = async () => {
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'back from agent' }))
        await new Promise(resolve => setTimeout(resolve, 30))
      })
    }
    await renderApp('#/home')
    fireEvent.click(screen.getByRole('button', { name: 'open alpha001' }))
    fireEvent.click(screen.getByRole('button', { name: 'open the next agent from the graph' }))
    fireEvent.click(screen.getByRole('button', { name: 'open the next agent from the graph' }))
    expect(screen.getByTestId('agent')).toHaveTextContent('agent alpha001nn on team')
    await backFromAgent()
    expect(screen.getByTestId('agent')).toHaveTextContent('agent alpha001n on team')
    await backFromAgent()
    expect(screen.getByTestId('agent')).toHaveTextContent('agent alpha001 on team')
    expect(window.location.hash).toBe('#/agent/alpha001')
    await backFromAgent()
    expect(screen.queryByTestId('agent')).toBeNull()
    expect(panel()).toContain('home')
    expect(window.location.hash).toBe('#/home')
  })

  it("stays in the app when Back leaves an agent this page did not open, even after a graph hop", async () => {
    await renderApp('#/agent/alpha001')
    fireEvent.click(screen.getByRole('button', { name: 'open the next agent from the graph' }))
    expect(window.location.hash).toBe('#/agent/alpha001n')
    // The browser's own Back, onto the agent the page was loaded with.
    await act(async () => { window.history.back(); await new Promise(resolve => setTimeout(resolve, 30)) })
    expect(screen.getByTestId('agent')).toHaveTextContent('agent alpha001 on')
    const back = vi.spyOn(window.history, 'back')
    fireEvent.click(screen.getByRole('button', { name: 'back from agent' }))
    expect(back).not.toHaveBeenCalled()
    expect(screen.queryByTestId('agent')).toBeNull()
    expect(panel()).toContain('home')
    expect(window.location.hash).toBe('#/home')
  })

  it('resumes the agent named in the hash on load, in place of the tab', async () => {
    await renderApp('#/agent/review01')
    expect(screen.getByTestId('agent')).toHaveTextContent('agent review01')
    expect(screen.getByTestId('panel').parentElement).toHaveAttribute('hidden')
    fireEvent.click(screen.getByRole('button', { name: 'back from agent' }))
    expect(screen.queryByTestId('agent')).toBeNull()
    expect(panel()).toContain('home')
    expect(window.location.hash).toBe('#/home')
  })

  it('refuses an agent hash while a save holds the nav lock', async () => {
    await renderApp('#/flows')
    useStore.setState({ navLockCount: 1 })
    goHash('#/agent/alpha001')
    expect(screen.queryByTestId('agent')).toBeNull()
    expect(panel()).toBe('flows')
    expect(window.location.hash).toBe('#/flows')
  })

  it('closes the agent when the hash moves on', async () => {
    await renderApp('#/agent/review01')
    goHash('#/flows')
    expect(screen.queryByTestId('agent')).toBeNull()
    expect(panel()).toBe('flows')
  })

  it('goes back to the tab it was opened from', async () => {
    await renderApp('#/flows')
    goHash('#/agent/alpha001')
    expect(screen.getByTestId('agent')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'back from agent' }))
    await waitFor(() => expect(screen.queryByTestId('agent')).toBeNull())
    expect(panel()).toBe('flows')
    expect(window.location.hash).toBe('#/flows')
  })

  it('uses history Back after opening from Home and preserves the Home draft', async () => {
    await renderApp('#/home')
    fireEvent.change(screen.getByRole('textbox', { name: 'Home draft' }), { target: { value: 'keep this' } })
    fireEvent.click(screen.getByRole('button', { name: 'open alpha001' }))
    expect(screen.getByTestId('panel').parentElement).toHaveAttribute('hidden')
    fireEvent.click(screen.getByRole('button', { name: 'back from agent' }))
    await waitFor(() => expect(screen.queryByTestId('agent')).toBeNull())
    expect(window.location.hash).toBe('#/home')
    expect(screen.getByRole('textbox', { name: 'Home draft' })).toHaveValue('keep this')
  })

  it('ignores an agent hash with a malformed id', async () => {
    await renderApp('#/agent/..%2f')
    expect(screen.queryByTestId('agent')).toBeNull()
    expect(panel()).toContain('home')
  })
})

describe('phone shell routes', () => {
  it('returns to Inbox when New is cancelled from its opener', async () => {
    await renderApp('#/inbox')
    fireEvent.click(screen.getByRole('button', { name: 'New agent' }))
    expect(window.location.hash).toBe('#/new')
    fireEvent.click(screen.getByRole('button', { name: 'close spawn' }))
    await waitFor(() => expect(window.location.hash).toBe('#/inbox'))
    expect(panel()).toContain('inbox')
  })

  it('opens New from Sessions and returns on close without trapping Back', async () => {
    await renderApp('#/agents')
    fireEvent.click(screen.getByRole('button', { name: 'New agent' }))
    expect(window.location.hash).toBe('#/new')
    expect(panel()).toContain('spawn open')
    fireEvent.click(screen.getByRole('button', { name: 'close spawn' }))
    await waitFor(() => expect(window.location.hash).toBe('#/agents'))
    await act(async () => { window.history.back(); await new Promise(resolve => setTimeout(resolve, 30)) })
    expect(panel()).not.toContain('spawn open')
    expect(window.location.hash).not.toBe('#/new')
  })

  it('closes New on a route change and uses Sessions for a subsequent direct New route', async () => {
    await renderApp('#/inbox')
    fireEvent.click(screen.getByRole('button', { name: 'New agent' }))
    expect(panel()).toContain('spawn open')
    goHash('#/agents')
    expect(panel()).toContain('spawn closed')
    goHash('#/new')
    expect(panel()).toContain('spawn open')
    fireEvent.click(screen.getByRole('button', { name: 'close spawn' }))
    await waitFor(() => expect(window.location.hash).toBe('#/agents'))
  })

  it('replaces a direct New route with Sessions rather than adding history', async () => {
    await renderApp('#/new')
    expect(panel()).toContain('spawn open')
    expect(screen.getByRole('tab', { name: /Agents/ })).toHaveAttribute('aria-selected', 'true')
    const replace = vi.spyOn(window.history, 'replaceState')
    fireEvent.click(screen.getByRole('button', { name: 'close spawn' }))
    expect(window.location.hash).toBe('#/agents')
    expect(replace).toHaveBeenCalledWith(null, '', '#/agents')
  })
  it('hides the tab strip and shows the bottom bar below the desktop breakpoint', async () => {
    await renderApp()
    const strip = screen.getByRole('tablist')
    expect(strip.closest('.max-lg\\:hidden')).not.toBeNull()
    expect(screen.getByRole('navigation', { name: 'Primary' }).className).toContain('lg:hidden')
  })

  it('opens the agent detail from the bottom-bar Inbox and returns on Back', async () => {
    await renderApp('#/home')
    fireEvent.click(screen.getByRole('button', { name: 'Inbox' }))
    expect(window.location.hash).toBe('#/inbox')
    fireEvent.click(screen.getByRole('button', { name: 'open inbox agent' }))
    expect(window.location.hash).toBe('#/agent/alpha001')
    expect(screen.getByTestId('agent')).toHaveTextContent('agent alpha001')
    fireEvent.click(screen.getByRole('button', { name: 'back from agent' }))
    await waitFor(() => expect(window.location.hash).toBe('#/inbox'))
    expect(screen.getByTestId('panel')).toHaveTextContent('inbox')
  })

  it('resumes the inbox and More list from their hashes', async () => {
    await renderApp('#/inbox')
    expect(panel()).toBe('inboxopen inbox agent')
    goHash('#/more')
    expect(screen.getByRole('list', { name: 'More pages' })).toBeInTheDocument()
  })

  it('renders Home for phone-only hashes at desktop width', async () => {
    vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() })))
    await renderApp('#/inbox')
    expect(panel()).toContain('home')
    expect(screen.getByRole('tab', { name: /Home/ })).toHaveAttribute('aria-selected', 'true')
    expect(screen.queryByRole('list', { name: 'More pages' })).toBeNull()
    goHash('#/more')
    expect(panel()).toContain('home')
    expect(screen.getByRole('tab', { name: /Home/ })).toHaveAttribute('aria-selected', 'true')
    expect(screen.queryByRole('list', { name: 'More pages' })).toBeNull()
  })
})
