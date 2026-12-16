import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import App from '../App'
import { useStore } from '../store'

vi.mock('../components/DashboardHome', () => ({ DashboardHome: () => <div /> }))
vi.mock('../components/ProfilesPanel', () => ({ ProfilesPanel: () => <div /> }))
vi.mock('../components/FlowsPanel', () => ({ FlowsPanel: () => <div /> }))
vi.mock('../components/SettingsPanel', () => ({ SettingsPanel: () => <div /> }))
vi.mock('../components/MemoryPanel', () => ({ MemoryPanel: () => <div /> }))
vi.mock('../components/WorkflowsPanel', () => ({ WorkflowsPanel: () => <div /> }))
vi.mock('../components/WorkspacePanel', () => ({ WorkspacePanel: () => <div /> }))
vi.mock('../components/PluginsPanel', () => ({ PluginsPanel: () => <div /> }))
vi.mock('../components/mobile/InboxScreen', () => ({ InboxScreen: () => <div /> }))

const initialStore = useStore.getState()

beforeEach(() => {
  useStore.setState(initialStore, true)
  window.history.replaceState(null, '', '/#/agents')
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const data = /\/sessions\/alpha(\?|$)/.test(url)
      ? { session: { id: 'alpha', name: 'alpha', status: 'active' }, terminals: [] }
      : /\/sessions(\?|$)/.test(url) ? [{ id: 'alpha', name: 'alpha', status: 'active' }] : []
    return { ok: true, status: 200, json: async () => data, text: async () => JSON.stringify(data) }
  }))
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  window.history.replaceState(null, '', '/')
})

it('keeps the bottom bar usable while Add Agent is open and after deselecting the session', async () => {
  render(<App />)
  await act(async () => { await useStore.getState().fetchSessions() })
  const bar = screen.getByRole('button', { name: 'New agent' }).closest('nav')?.parentElement
  fireEvent.click(await screen.findByText('alpha'))
  fireEvent.click(await screen.findByRole('button', { name: /Add Agent/ }))
  expect(bar).not.toHaveAttribute('inert')
  fireEvent.click(screen.getAllByText('alpha')[0])
  await waitFor(() => expect(useStore.getState().activeSessionDetail).toBeNull())
  expect(bar).not.toHaveAttribute('inert')
  fireEvent.click(screen.getByRole('button', { name: 'Inbox' }))
  expect(window.location.hash).toBe('#/inbox')
})
