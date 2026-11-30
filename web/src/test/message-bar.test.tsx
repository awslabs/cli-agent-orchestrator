import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { api } from '../api'
import { MessageBar, draftKey } from '../components/mobile/MessageBar'

async function settle() {
  await act(async () => { await Promise.resolve(); await Promise.resolve() })
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  sessionStorage.clear()
})

describe('MessageBar', () => {
  it('sends the typed message and clears the field and its draft', async () => {
    const send = vi.spyOn(api, 'sendInput').mockResolvedValue({ success: true })
    const onSent = vi.fn()
    render(<MessageBar terminalId="alpha001" waiting={false} onSent={onSent} />)
    const field = screen.getByRole('textbox', { name: 'Message to the agent' })
    fireEvent.change(field, { target: { value: '  run the tests  ' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await settle()
    expect(send).toHaveBeenCalledWith('alpha001', 'run the tests')
    expect(field).toHaveValue('')
    expect(sessionStorage.getItem(draftKey('alpha001'))).toBeNull()
    expect(onSent).toHaveBeenCalledTimes(1)
  })

  it('sends on Enter and does not send an empty message', async () => {
    const send = vi.spyOn(api, 'sendInput').mockResolvedValue({ success: true })
    render(<MessageBar terminalId="alpha001" waiting={false} />)
    const field = screen.getByRole('textbox', { name: 'Message to the agent' })
    expect(screen.getByRole('button', { name: 'Send' })).toBeDisabled()
    fireEvent.keyDown(field, { key: 'Enter' })
    expect(send).not.toHaveBeenCalled()
    fireEvent.change(field, { target: { value: 'hello' } })
    fireEvent.keyDown(field, { key: 'Enter' })
    await settle()
    expect(send).toHaveBeenCalledWith('alpha001', 'hello')
  })

  it('keeps a draft per agent across a remount', () => {
    const { unmount } = render(<MessageBar terminalId="alpha001" waiting={false} />)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'half a thought' } })
    unmount()
    render(<MessageBar terminalId="alpha001" waiting={false} />)
    expect(screen.getByRole('textbox')).toHaveValue('half a thought')
    cleanup()
    render(<MessageBar terminalId="beta0001" waiting={false} />)
    expect(screen.getByRole('textbox')).toHaveValue('')
  })

  it('keeps the message and says so when sending fails', async () => {
    vi.spyOn(api, 'sendInput').mockRejectedValue(new Error('Terminal not found'))
    render(<MessageBar terminalId="alpha001" waiting={false} />)
    const field = screen.getByRole('textbox')
    fireEvent.change(field, { target: { value: 'hello' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await settle()
    expect(screen.getByRole('alert')).toHaveTextContent('Not sent: Terminal not found')
    expect(field).toHaveValue('hello')
  })

  it('offers no quick replies while the agent is not waiting', () => {
    render(<MessageBar terminalId="alpha001" waiting={false} />)
    expect(screen.queryByRole('group', { name: 'Quick replies' })).toBeNull()
  })

  it('becomes an answer bar with quick replies while the agent waits', async () => {
    const send = vi.spyOn(api, 'sendInput').mockResolvedValue({ success: true })
    const key = vi.spyOn(api, 'sendKey').mockResolvedValue({ success: true })
    render(<MessageBar terminalId="review01" waiting />)
    expect(screen.getByRole('textbox', { name: 'Answer for the agent' })).toBeInTheDocument()
    for (const [name, text] of [['Answer 1', '1'], ['Answer 2', '2'], ['Answer 3', '3'], ['Answer y', 'y'], ['Answer n', 'n'], ['Approve once', 'o']]) {
      fireEvent.click(screen.getByRole('button', { name }))
      await settle()
      expect(send).toHaveBeenLastCalledWith('review01', text)
    }
    for (const [name, k] of [['Press Enter', 'Enter'], ['Press Esc', 'Escape'], ['Press Up', 'Up'], ['Press Down', 'Down']]) {
      fireEvent.click(screen.getByRole('button', { name }))
      await settle()
      expect(key).toHaveBeenLastCalledWith('review01', k)
    }
  })

  it('keeps the quick replies to one row that scrolls sideways', () => {
    render(<MessageBar terminalId="review01" waiting />)
    const group = screen.getByRole('group', { name: 'Quick replies' })
    expect(group.className).toMatch(/\bflex-nowrap\b/)
    expect(group.className).toMatch(/\boverflow-x-auto\b/)
  })

  it('makes every control at least 44 px on touch screens', () => {
    render(<MessageBar terminalId="review01" waiting />)
    for (const button of screen.getAllByRole('button')) {
      expect(button.className).toMatch(/\bmin-h-11\b/)
      expect(button.className).toMatch(/\bmin-w-11\b/)
    }
  })
})
