import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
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
  beforeEach(() => {
    vi.spyOn(api, 'getPromptOptions').mockResolvedValue({ answers: ['1', '2', '3', '4', 'o'] })
  })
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
    expect(screen.getByRole('alert')).toHaveTextContent('Could not send: Terminal not found')
    expect(field).toHaveValue('hello')
  })

  it('does not claim a timed-out send was not delivered', async () => {
    vi.spyOn(api, 'sendInput').mockRejectedValue(new DOMException('Timed out', 'AbortError'))
    render(<MessageBar terminalId="alpha001" waiting={false} />)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'hello' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await settle()
    expect(screen.getByRole('alert')).toHaveTextContent('Delivery uncertain; check the terminal before retrying')
  })

  it.each([
    Object.assign(new Error('Backend failed'), { status: 500 }),
    new TypeError('Network disconnected'),
  ])('treats backend and network errors as uncertain delivery', async failure => {
    vi.spyOn(api, 'sendInput').mockRejectedValue(failure)
    render(<MessageBar terminalId="alpha001" waiting={false} />)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'hello' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await settle()
    expect(screen.getByRole('alert')).toHaveTextContent('Delivery uncertain; check the terminal before retrying')
  })

  it('offers no quick replies while the agent is not waiting', () => {
    render(<MessageBar terminalId="alpha001" waiting={false} />)
    expect(screen.queryByRole('group', { name: 'Quick replies' })).toBeNull()
  })

  it('binds a quick reply to the visible generation and hides chips after sending', async () => {
    const answer = vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
    const { rerender } = render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Answer 2' }))
    await settle()
    expect(answer).toHaveBeenCalledWith('review01', { answer: '2' }, 7)
    expect(screen.queryByRole('group', { name: 'Quick replies' })).toBeNull()
    rerender(<MessageBar terminalId="review01" waiting statusGeneration={8} />)
    expect(screen.getByRole('group', { name: 'Quick replies' })).toBeInTheDocument()
  })

  it('hides stale chips after a typed answer too', async () => {
    vi.spyOn(api, 'sendInput').mockResolvedValue({ success: true })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'my answer' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await settle()
    expect(screen.queryByRole('group', { name: 'Quick replies' })).toBeNull()
  })

  it('keeps navigation chips after Down until Enter commits', async () => {
    const answer = vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    fireEvent.click(screen.getByRole('button', { name: 'Press Down' }))
    await settle()
    expect(answer).toHaveBeenCalledWith('review01', { key: 'Down' }, 7)
    expect(screen.getByRole('group', { name: 'Quick replies' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Press Enter' }))
    await settle()
    expect(answer).toHaveBeenCalledWith('review01', { key: 'Enter' }, 7)
    expect(screen.queryByRole('group', { name: 'Quick replies' })).toBeNull()
  })

  it('shows no unsupported provider answer chips', async () => {
    vi.mocked(api.getPromptOptions).mockResolvedValue({ answers: [] })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    expect(screen.queryByRole('button', { name: 'Answer 3' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Press Down' })).toBeInTheDocument()
  })

  it('shows Hermes choice four when the server maps it', async () => {
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    expect(screen.getByRole('button', { name: 'Answer 4' })).toBeInTheDocument()
  })

  it('becomes an answer bar with quick replies while the agent waits', async () => {
    const send = vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
    const { rerender } = render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    expect(screen.getByRole('textbox', { name: 'Answer for the agent' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Approve once' }))
    await settle()
    expect(send).toHaveBeenCalledWith('review01', { answer: 'o' }, 7)
    rerender(<MessageBar terminalId="review01" waiting statusGeneration={8} />)
    fireEvent.click(screen.getByRole('button', { name: 'Press Down' }))
    await settle()
    expect(send).toHaveBeenCalledWith('review01', { key: 'Down' }, 8)
  })

  it('keeps the quick replies to one row that scrolls sideways', () => {
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    const group = screen.getByRole('group', { name: 'Quick replies' })
    expect(group.className).toMatch(/\bflex-nowrap\b/)
    expect(group.className).toMatch(/\boverflow-x-auto\b/)
  })

  it('makes every control at least 44 px on touch screens', () => {
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    for (const button of screen.getAllByRole('button')) {
      expect(button.className).toMatch(/\bmin-h-11\b/)
      expect(button.className).toMatch(/\bmin-w-11\b/)
    }
  })
})
