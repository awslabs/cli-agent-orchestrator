import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { api } from '../api'
import { LatestOutput, lastLines } from '../components/mobile/LatestOutput'
import { cleanTerminalText } from '../components/terminal/text'

const many = (n: number) => Array.from({ length: n }, (_, i) => `line ${i + 1}`).join('\n')

async function settle() {
  await act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve() })
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('lastLines and cleanTerminalText', () => {
  it('keeps the last n lines and reports how many there were', () => {
    expect(lastLines(many(5), 2)).toEqual({ text: 'line 4\nline 5', total: 5, shown: 2 })
    expect(lastLines(many(2), 10)).toEqual({ text: 'line 1\nline 2', total: 2, shown: 2 })
  })

  it('drops trailing blank lines before counting', () => {
    expect(lastLines('a\nb\n\n\n', 1)).toEqual({ text: 'b', total: 2, shown: 1 })
  })

  it('strips colour codes, title sequences and carriage returns', () => {
    expect(cleanTerminalText('\x1b[1mbold\x1b[0m\r\n\x1b]0;title\x07plain')).toBe('bold\nplain')
  })
})

describe('LatestOutput', () => {
  it('shows the last 200 lines of the full output as plain text', async () => {
    const spy = vi.spyOn(api, 'getTerminalOutput').mockResolvedValue({ output: many(260), mode: 'full' })
    render(<LatestOutput terminalId="alpha001" busy={false} />)
    await settle()
    expect(spy).toHaveBeenCalledWith('alpha001', 'full')
    const log = screen.getByRole('log', { name: 'Latest output' })
    expect(log.textContent).toMatch(/^line 61\n/)
    expect(log.textContent).toMatch(/line 260$/)
    expect(screen.getByText('Showing the last 200 of 260 lines')).toBeInTheDocument()
  })

  it('shows more on request, then everything', async () => {
    vi.spyOn(api, 'getTerminalOutput').mockResolvedValue({ output: many(450), mode: 'full' })
    render(<LatestOutput terminalId="alpha001" busy={false} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Show 200 earlier lines' }))
    expect(screen.getByRole('log', { name: 'Latest output' }).textContent).toMatch(/^line 51\n/)
    fireEvent.click(screen.getByRole('button', { name: 'Show all 450 lines' }))
    expect(screen.getByRole('log', { name: 'Latest output' }).textContent).toMatch(/^line 1\n/)
    expect(screen.queryByRole('button', { name: /earlier lines/ })).toBeNull()
  })

  it('refreshes every 3 s while the agent is busy and every 10 s otherwise', async () => {
    const spy = vi.spyOn(api, 'getTerminalOutput').mockResolvedValue({ output: 'x', mode: 'full' })
    const { rerender } = render(<LatestOutput terminalId="alpha001" busy />)
    await settle()
    spy.mockClear()
    await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
    expect(spy).toHaveBeenCalledTimes(1)
    rerender(<LatestOutput terminalId="alpha001" busy={false} />)
    await settle()
    spy.mockClear()
    await act(async () => { await vi.advanceTimersByTimeAsync(9000) })
    expect(spy).not.toHaveBeenCalled()
    await act(async () => { await vi.advanceTimersByTimeAsync(1000) })
    expect(spy).toHaveBeenCalledTimes(1)
  })

  it('refetches at once when the refresh token changes', async () => {
    const spy = vi.spyOn(api, 'getTerminalOutput').mockResolvedValue({ output: 'x', mode: 'full' })
    const { rerender } = render(<LatestOutput terminalId="alpha001" busy={false} refreshToken={0} />)
    await settle()
    rerender(<LatestOutput terminalId="alpha001" busy={false} refreshToken={1} />)
    await settle()
    expect(spy).toHaveBeenCalledTimes(2)
  })

  it('keeps the last good output and says so when a refresh fails', async () => {
    const spy = vi.spyOn(api, 'getTerminalOutput').mockResolvedValueOnce({ output: 'first', mode: 'full' })
    render(<LatestOutput terminalId="alpha001" busy />)
    await settle()
    spy.mockRejectedValue(new Error('offline'))
    await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
    expect(screen.getByRole('log', { name: 'Latest output' })).toHaveTextContent('first')
    expect(screen.getByRole('status')).toHaveTextContent(/Couldn.t refresh/)
  })

  it('drops the line count and the show-more row in compact mode', async () => {
    vi.spyOn(api, 'getTerminalOutput').mockResolvedValue({ output: many(450), mode: 'full' })
    render(<LatestOutput terminalId="alpha001" busy={false} compact />)
    await settle()
    expect(screen.queryByText(/Showing the last/)).toBeNull()
    expect(screen.queryByRole('button', { name: /earlier lines|Show all/ })).toBeNull()
    expect(screen.getByRole('log', { name: 'Latest output' }).textContent).toMatch(/line 450$/)
  })

  it('stays at the end of the output when the pane shrinks, as when the keyboard opens', async () => {
    let onResize: () => void = () => {}
    const observe = vi.fn()
    vi.stubGlobal('ResizeObserver', class {
      constructor(cb: () => void) { onResize = cb }
      observe = observe
      disconnect() {}
    })
    vi.spyOn(api, 'getTerminalOutput').mockResolvedValue({ output: many(50), mode: 'full' })
    render(<LatestOutput terminalId="alpha001" busy={false} />)
    await settle()
    const log = screen.getByRole('log', { name: 'Latest output' })
    expect(observe).toHaveBeenCalledWith(log)
    Object.defineProperty(log, 'scrollHeight', { configurable: true, value: 1000 })
    Object.defineProperty(log, 'clientHeight', { configurable: true, value: 200 })
    log.scrollTop = 0
    act(() => onResize())
    expect(log.scrollTop).toBe(1000)
    vi.unstubAllGlobals()
  })

  it('says so when there is no output yet', async () => {
    vi.spyOn(api, 'getTerminalOutput').mockResolvedValue({ output: '\n\n', mode: 'full' })
    render(<LatestOutput terminalId="alpha001" busy={false} />)
    await settle()
    expect(screen.getByText('No output yet.')).toBeInTheDocument()
  })
})
