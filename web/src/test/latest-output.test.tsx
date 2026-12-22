import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { api } from '../api'
import { LatestOutput, lastLines } from '../components/mobile/LatestOutput'
import { cleanTerminalText } from '../components/terminal/text'
import { PIPE_PANE_SAMPLE } from './fixtures/pipe-pane'
import { existsSync, readFileSync } from 'node:fs'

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
    expect(cleanTerminalText('hello\r\r\nworld')).toBe('hello\nworld')
  })

  it.each(['completed', 'idle', 'processing'])('retains lines in Kimi %s capture', kind => {
    const directory = existsSync('test/providers/fixtures') ? 'test' : '../test'
    const text = readFileSync(`${directory}/providers/fixtures/kimi_code_tui_${kind}_raw.txt`, 'utf-8')
    const actual = cleanTerminalText(text).split('\n').filter(line => line.trim()).length
    const expected = cleanTerminalText(text.replace(/\r+\n/g, '\n')).split('\n').filter(line => line.trim()).length
    expect(actual).toBe(expected)
    if (kind === 'completed') expect(actual).toBeGreaterThanOrEqual(68)
  })

  it('preserves text after unterminated OSC and supports cursor positioning and erase', () => {
    expect(cleanTerminalText('a\x1b]0;title\x1b[1mvisible text\nmore')).toBe('avisible text\nmore')
    expect(cleanTerminalText('a\x1b[5Gz')).toBe('a   z')
    expect(cleanTerminalText('abcdef\x1b[3D\x1b[1K')).toBe('    ef')
    expect(cleanTerminalText('abcdef\x1b[3D\x1b[K')).toBe('abc')
    expect(cleanTerminalText('ab\n\x1b[5G\x1b[3;1Hxy')).toBe('ab\nxy')
    expect(cleanTerminalText('x\x1b[4096Gx\x1b[H'.repeat(128)).length).toBeLessThan(40000)
  })

  it('renders cursor redraws, bare carriage returns, private CSI and string controls', () => {
    expect(cleanTerminalText('old\rnew\x1b[3;2Hnext\x1b[>4:2m\x1bPsecret\x1b\\\x1b_ignored\x1b\\')).toBe('new\nnext')
    expect(cleanTerminalText('old\r\x1b[2Knew')).toBe('new')
    expect(cleanTerminalText('longer output\rshort')).toBe('shortr output')
    expect(cleanTerminalText('last line\r')).toBe('last line')
    expect(cleanTerminalText('before\x1b[?25l\x1b[<4m\x1b[=2m\x1b[1:2m after')).toBe('before after')
    expect(cleanTerminalText('a\x1b]0;title\x1b\\b\x1b^private\x1b\\c\x1b_ignored\x07d')).toBe('abcd')
  })

  it('keeps the real Claude Code permission menu and strips tmux DCS wrappers', () => {
    const directory = existsSync('test/providers/fixtures') ? 'test' : '../test'
    const capture = readFileSync(`${directory}/providers/fixtures/claude_code_2332_write_permission_prompt_raw.txt`, 'utf-8')
    const cleaned = cleanTerminalText(capture)
    expect(cleaned).toContain('Create file')
    expect(cleaned).toContain('1. Yes')
    expect(cleaned).toContain('3. No')
    expect(cleaned).not.toContain(']9;Claude needs your permission')
    expect(cleaned).not.toContain(']11;?')
  })

  it('cleans real Vim pipe-pane bytes before they reach the log', () => {
    const result = cleanTerminalText(PIPE_PANE_SAMPLE)
    expect(result).toContain('◽')
    expect(result).not.toContain('zz')
    expect(result).not.toContain('\x1b')
  })
})

describe('LatestOutput', () => {
  it('displays a scrubbed real pipe-pane sample without control bytes', async () => {
    vi.spyOn(api, 'getTerminalOutput').mockResolvedValue({ output: PIPE_PANE_SAMPLE, mode: 'full' })
    render(<LatestOutput terminalId="alpha001" busy={false} />)
    await settle()
    const log = screen.getByRole('log', { name: 'Latest output' })
    expect(log).toHaveTextContent('◽')
    expect(log.textContent).not.toContain('\x1b')
  })
  it('shows the last 200 lines of the full output as plain text', async () => {
    const spy = vi.spyOn(api, 'getTerminalOutput').mockResolvedValue({ output: many(260), mode: 'full' })
    render(<LatestOutput terminalId="alpha001" busy={false} />)
    await settle()
    expect(spy).toHaveBeenCalledWith('alpha001', 'full')
    const log = screen.getByRole('log', { name: 'Latest output' })
    expect(log.textContent).toMatch(/^line 61\n/)
    expect(log.textContent).toMatch(/line 260$/)
    expect(screen.getByText('Showing 200 of 260 recent lines since the last input')).toBeInTheDocument()
  })

  it('shows more on request, then everything', async () => {
    vi.spyOn(api, 'getTerminalOutput').mockResolvedValue({ output: many(450), mode: 'full' })
    render(<LatestOutput terminalId="alpha001" busy={false} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Show 200 earlier lines' }))
    expect(screen.getByRole('log', { name: 'Latest output' }).textContent).toMatch(/^line 51\n/)
    fireEvent.click(screen.getByRole('button', { name: 'Show 450 recent lines' }))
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
