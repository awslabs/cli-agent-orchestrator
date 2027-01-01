import { afterEach, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { api } from '../api'
import { OutputViewer } from '../components/OutputViewer'

afterEach(() => {
  cleanup()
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
