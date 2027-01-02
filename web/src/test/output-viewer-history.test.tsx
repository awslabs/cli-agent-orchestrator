import { afterEach, expect, it, vi } from 'vitest'
import { act, cleanup, render, screen } from '@testing-library/react'
import { api } from '../api'
import { OutputViewer } from '../components/OutputViewer'

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

const shown = "[CAO can't read this terminal's history right now. This is only its screen]"

it.each([[503, true], [500, false]])('a last answer refused with %i: shows the screen instead: %s', async (status, screenShown) => {
  const get = vi.spyOn(api, 'getTerminalOutput').mockImplementation(async (_id, mode) => {
    if (mode === 'last') throw Object.assign(new Error('no'), { status })
    return { output: `${shown}\nthe screen`, mode: 'full' }
  })
  render(<OutputViewer terminalId="alpha001" onClose={() => {}} />)
  await vi.waitFor(() => expect(get.mock.calls.map(c => c[1])).toEqual(screenShown ? ['last', 'full'] : ['last']))
  if (screenShown) expect(await screen.findByText(/This is only its screen/)).toBeInTheDocument()
  else expect(screen.queryByText(/This is only its screen/)).toBeNull()
})

// The server tries for 10 s. A try that starts at the end of that can hang for 10 s more.
it.each([10_100, 20_600])('waits for a refusal that comes after %i ms, then shows the screen', async refusedAfter => {
  vi.useFakeTimers()
  vi.stubGlobal('fetch', vi.fn((url: string, { signal }: RequestInit) => new Promise((resolve, reject) => {
    signal!.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
    if (url.endsWith('mode=last')) setTimeout(() => resolve(new Response('{"detail":"no"}', { status: 503 })), refusedAfter)
    else resolve(new Response(JSON.stringify({ output: `${shown}\nthe screen`, mode: 'full' })))
  })))
  render(<OutputViewer terminalId="alpha001" onClose={() => {}} />)
  await act(() => vi.advanceTimersByTimeAsync(refusedAfter))
  expect(screen.getByText(/This is only its screen/)).toBeInTheDocument()
})
