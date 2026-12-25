import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { BottomBar } from '../components/mobile/BottomBar'

afterEach(cleanup)

describe('BottomBar', () => {
  it('offers Agents, Inbox, New agent and More, in that order', () => {
    render(<BottomBar active="overview" locked={false} onNavigate={() => {}} />)
    const nav = screen.getByRole('navigation', { name: 'Primary' })
    const names = within(nav).getAllByRole('button').map(b => b.getAttribute('aria-label') || b.textContent)
    expect(names).toEqual(['Agents', 'Inbox', 'New agent', 'More'])
  })

  it('sends each item to its route', () => {
    const onNavigate = vi.fn()
    render(<BottomBar active="overview" locked={false} onNavigate={onNavigate} />)
    fireEvent.click(screen.getByRole('button', { name: 'Agents' }))
    fireEvent.click(screen.getByRole('button', { name: 'Inbox' }))
    fireEvent.click(screen.getByRole('button', { name: 'New agent' }))
    fireEvent.click(screen.getByRole('button', { name: 'More' }))
    expect(onNavigate.mock.calls.map(c => c[0])).toEqual(['home', 'inbox', 'new', 'more'])
  })

  it('marks only the active item as the current page', () => {
    render(<BottomBar active="inbox" locked={false} onNavigate={() => {}} />)
    expect(screen.getByRole('button', { name: 'Inbox' })).toHaveAttribute('aria-current', 'page')
    for (const name of ['Agents', 'New agent', 'More']) {
      expect(screen.getByRole('button', { name })).not.toHaveAttribute('aria-current')
    }
  })

  it('refuses navigation while a save holds the nav lock, and says so', () => {
    const onNavigate = vi.fn()
    render(<BottomBar active="overview" locked onNavigate={onNavigate} />)
    const more = screen.getByRole('button', { name: 'More' })
    expect(more).toHaveAttribute('aria-disabled', 'true')
    expect(more).toHaveAttribute('title', 'Finish or cancel the in-flight save first')
    fireEvent.click(more)
    expect(onNavigate).not.toHaveBeenCalled()
  })

  it('pads for the home indicator and stays out of the desktop layout', () => {
    render(<BottomBar active="overview" locked={false} onNavigate={() => {}} />)
    const nav = screen.getByRole('navigation', { name: 'Primary' })
    expect(nav.className).toContain('lg:hidden')
    expect(nav.className).toContain('pb-[env(safe-area-inset-bottom)]')
  })
})
