// The full-screen live terminal: on a touch screen it fits the part of the page
// the keyboard leaves visible and has a typing bar; on a desktop it has neither.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

const session = vi.hoisted(() => ({ create: vi.fn(), focus: vi.fn(), fit: vi.fn(), dispose: vi.fn(), fittedAt: vi.fn() }))
vi.mock('../components/terminal/xtermSession', () => ({
  createXtermSession: (...args: unknown[]) => {
    session.create(...args)
    const element = document.createElement('div')
    const input = element.appendChild(document.createElement('textarea'))
    input.className = 'xterm-helper-textarea'
    input.setAttribute('aria-label', 'xterm')
    return { element, focus: session.focus, fit: session.fit, dispose: session.dispose }
  },
}))
import { api } from '../api'
import { TerminalView } from '../components/TerminalView'

const vv = Object.assign(new EventTarget(), { height: 844, offsetTop: 0, scale: 1 })
const setViewport = (next: Partial<typeof vv>) => act(() => { Object.assign(vv, next); vv.dispatchEvent(new Event('resize')) })
const touch = (matches: boolean) => vi.stubGlobal('matchMedia', vi.fn((query: string) => ({
  matches: matches && query === '(pointer: coarse)', addEventListener: vi.fn(), removeEventListener: vi.fn(),
})))
const show = () => render(<TerminalView terminalId="t1" provider="codex" agentProfile="developer" onClose={() => {}} />).container.firstElementChild as HTMLElement

beforeEach(() => {
  Object.assign(vv, { height: 844, offsetTop: 0, scale: 1 })
  vi.stubGlobal('visualViewport', vv)
  vi.stubGlobal('innerHeight', 844)
})
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.clearAllMocks() })

describe('TerminalView on a desktop', () => {
  it('is unchanged: full window, focused terminal, no bar', () => {
    touch(false)
    const root = show()
    expect(root).toHaveClass('inset-0')
    expect(root.style.height).toBe('')
    expect(root.style.top).toBe('')
    expect(session.create.mock.calls[0].filter(argument => argument !== undefined)).toEqual(['t1'])
    expect(session.focus).toHaveBeenCalledOnce()
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.queryByRole('textbox', { name: 'Message to the agent' })).toBeNull()
    expect(screen.getByText('Click X to close')).toBeInTheDocument()
    setViewport({ height: 400 })
    expect(root.style.height).toBe('')
  })
})

describe('TerminalView on a touch screen', () => {
  beforeEach(() => touch(true))

  it('takes the visible part of the page, above the keyboard', () => {
    const root = show()
    setViewport({ height: 464, offsetTop: 30 })
    expect(root.style.height).toBe('464px')
    expect(root.style.top).toBe('30px')
  })

  it('does not open the keyboard by itself, and waits for the size to settle', () => {
    show()
    expect(session.focus).not.toHaveBeenCalled()
    expect(session.create).toHaveBeenCalledWith('t1', undefined, 250, expect.any(Function))
  })

  it('does not shrink while the user zooms in with two fingers', () => {
    const root = show()
    setViewport({ height: 422, offsetTop: 200, scale: 2 })
    expect(root.style.height).toBe('844px')
    expect(root.style.top).toBe('0px')
  })

  it('gives up its header only when the keyboard leaves very little, and never the way out', () => {
    show()
    setViewport({ height: 464 })
    expect(screen.getByText('codex')).toBeInTheDocument()
    expect(screen.getAllByRole('button', { name: 'Close terminal' })).toHaveLength(1)
    setViewport({ height: 215 })
    expect(screen.queryByText('codex')).toBeNull()
    expect(screen.getAllByRole('button', { name: 'Close terminal' })).toHaveLength(1)
  })

  it('keeps the only way out on a short screen without a keyboard', () => {
    vi.stubGlobal('innerHeight', 275)
    vv.height = 275
    show()
    expect(screen.getByRole('button', { name: 'Close terminal' })).toBeInTheDocument()
  })

  it('shows in the bar when the terminal itself has the focus', () => {
    show()
    fireEvent.focus(screen.getByRole('textbox', { name: 'xterm' }))
    expect(screen.getByText('Typing straight into the terminal')).toBeInTheDocument()
    fireEvent.blur(screen.getByRole('textbox', { name: 'xterm' }))
    expect(screen.queryByText('Typing straight into the terminal')).toBeNull()
  })

  // The agent's window keeps the last size it was told.
  describe('leaving with the keyboard open', () => {
    const host = () => screen.getByTestId('terminal-host')
    // Without the keyboard, the home indicator's room is left out again.
    const room = (px: number) => `calc(${px}px - env(safe-area-inset-bottom))`
    beforeEach(() => {
      session.fit.mockImplementation(() => { session.fittedAt(document.querySelector<HTMLElement>('[data-testid=terminal-host]')?.style.height) })
      vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(300)
    })
    afterEach(() => vi.restoreAllMocks())

    it('gives the agent its size without the keyboard, before the connection closes', () => {
      const view = render(<TerminalView terminalId="t1" onClose={() => {}} />)
      setViewport({ height: 464 })
      session.fittedAt.mockClear()
      view.unmount()
      expect(session.fittedAt).toHaveBeenCalledExactlyOnceWith(room(680)) // 300 + 844 - 464
      expect(session.dispose).toHaveBeenCalledExactlyOnceWith(500)
      expect(Math.max(...session.fit.mock.invocationCallOrder)).toBeLessThan(session.dispose.mock.invocationCallOrder[0])
    })

    it('counts the header that comes back on a phone on its side', () => {
      vi.stubGlobal('innerHeight', 390)
      vv.height = 390
      const view = render(<TerminalView terminalId="t1" onClose={() => {}} />)
      setViewport({ height: 215 })
      session.fittedAt.mockClear()
      view.unmount()
      expect(session.fittedAt).toHaveBeenCalledExactlyOnceWith(room(430)) // 300 + 390 - 215 - 45
    })

    it('does so too when the user switches to another app, and takes the room back after', () => {
      show()
      setViewport({ height: 464 })
      const before = host().style.height
      session.fittedAt.mockClear()
      vi.useFakeTimers()
      const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
      fireEvent(document, new Event('visibilitychange'))
      expect(session.fittedAt).toHaveBeenCalledExactlyOnceWith(room(680))
      visibility.mockReturnValue('visible')
      fireEvent(document, new Event('visibilitychange'))
      expect(host().style.height).toBe(before)
      vi.advanceTimersByTime(250)
      expect(session.fittedAt).toHaveBeenLastCalledWith(before)
      vi.useRealTimers()
    })

    it('sends nothing more when the keyboard is closed', () => {
      const view = render(<TerminalView terminalId="t1" onClose={() => {}} />)
      session.fittedAt.mockClear()
      view.unmount()
      expect(session.fittedAt).not.toHaveBeenCalled()
      expect(session.dispose).toHaveBeenCalledExactlyOnceWith(0)
    })
  })

  it('sends nothing that waited when the connection ends in the same moment as the key before it', async () => {
    let done!: (value: { success: boolean }) => void
    const key = vi.spyOn(api, 'sendKey').mockResolvedValue({ success: true }).mockReturnValueOnce(new Promise(resolve => { done = resolve }))
    const input = vi.spyOn(api, 'sendInput').mockResolvedValue({ success: true })
    vi.spyOn(api, 'getTerminal').mockResolvedValue({ status: 'idle' } as never)
    show()
    fireEvent.click(screen.getByRole('button', { name: 'Down' }))
    fireEvent.click(screen.getByRole('button', { name: 'Up' }))
    const field = screen.getByRole('textbox', { name: 'Message to the agent' })
    fireEvent.change(field, { target: { value: 'and this' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await act(async () => { await Promise.resolve() })
    expect(key).toHaveBeenCalledExactlyOnceWith('t1', 'Down')
    await act(async () => {
      session.create.mock.calls[0][3]() // the socket closed
      done({ success: true })
      for (let i = 0; i < 20; i++) await Promise.resolve()
    })
    expect(key).toHaveBeenCalledOnce()
    expect(input).not.toHaveBeenCalled()
    expect(field).toHaveValue('and this')
    sessionStorage.clear()
    vi.restoreAllMocks()
  })

  it('says so when the connection is lost', () => {
    show()
    expect(screen.queryByRole('alert')).toBeNull()
    act(() => session.create.mock.calls[0][3]())
    expect(screen.getByRole('alert')).toHaveTextContent('Connection lost')
  })

  it('is a dialog that takes the focus, keeps it, and gives it back', () => {
    const opener = document.body.appendChild(document.createElement('button'))
    opener.focus()
    const view = render(<TerminalView terminalId="t1" onClose={() => {}} />)
    const dialog = screen.getByRole('dialog', { name: 'Live terminal' })
    expect(dialog).toHaveFocus()
    const visited = (shiftKey: boolean) => Array.from({ length: 11 }, () => {
      fireEvent.keyDown(document.activeElement!, { key: 'Tab', shiftKey })
      expect(dialog).toContainElement(document.activeElement as HTMLElement)
      return document.activeElement!.getAttribute('aria-label') ?? document.activeElement!.getAttribute('title')
    })
    expect(visited(true)).toEqual(['Send', 'Message to the agent', 'Enter', 'Right', 'Up', 'Down', 'Left', 'Tab', 'Control C', 'Escape', 'Close terminal'])
    dialog.focus()
    expect(visited(false)).toEqual(['Close terminal', 'Escape', 'Control C', 'Tab', 'Left', 'Down', 'Up', 'Right', 'Enter', 'Message to the agent', 'Send'])
    view.unmount()
    expect(opener).toHaveFocus()
    opener.remove()
  })
})
