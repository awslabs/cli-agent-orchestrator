// The live terminal's typing bar on a phone: a real text field and a key row.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { api } from '../api'
import { TerminalBar } from '../components/mobile/TerminalBar'
import { MessageBar } from '../components/mobile/MessageBar'
import { draftKey } from '../components/mobile/outbox'

const settle = () => act(async () => { for (let i = 0; i < 12; i++) await Promise.resolve() })
const field = () => screen.getByRole('textbox', { name: 'Message to the agent' }) as HTMLTextAreaElement
const type = (value: string) => fireEvent.change(field(), { target: { value } })
const tap = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const bar = (props = {}) => <TerminalBar terminalId="alpha001" typingInTerminal={false} disconnected={false} lost={{ current: false }} seen={() => 300} maxFieldHeight={140} onGrow={() => {}} {...props} />

const agentIs = (status: string, status_generation?: number) => vi.spyOn(api, 'getTerminal').mockResolvedValue({ status, status_generation } as never)
const keysSent = () => vi.mocked(api.sendKey).mock.calls.map(call => call[1])
function slowKey() {
  let resolve!: (value: { success: boolean }) => void
  vi.mocked(api.sendKey).mockReturnValueOnce(new Promise(done => { resolve = done }))
  return () => act(async () => { resolve({ success: true }); for (let i = 0; i < 12; i++) await Promise.resolve() })
}

const lost = { current: false }

beforeEach(() => {
  lost.current = false
  vi.spyOn(api, 'sendInput').mockResolvedValue({ success: true })
  vi.spyOn(api, 'sendKey').mockResolvedValue({ success: true })
  vi.spyOn(api, 'getPromptOptions').mockResolvedValue({ answers: [], asking: true })
  agentIs('idle')
})
afterEach(() => { cleanup(); vi.restoreAllMocks(); sessionStorage.clear() })

describe('TerminalBar', () => {
  it('is a normal field of several lines that a phone can correct', () => {
    render(bar())
    expect(field().tagName).toBe('TEXTAREA')
    expect(field()).toHaveAttribute('autocorrect', 'on')
    expect(field()).toHaveAttribute('autocapitalize', 'sentences')
    expect(field()).toHaveAttribute('spellcheck', 'true')
    expect(field()).not.toHaveAttribute('autocomplete', 'off')
  })

  it('sends several lines as one guarded text, and clears the draft', async () => {
    render(bar())
    type('first line\nsecond line\n')
    tap('Send')
    await settle()
    expect(api.sendInput).toHaveBeenCalledExactlyOnceWith('alpha001', 'first line\nsecond line', true)
    expect(field()).toHaveValue('')
    expect(sessionStorage.getItem(draftKey('alpha001'))).toBeNull()
  })

  it('makes a new line on Return and sends on Ctrl or Cmd with Return', async () => {
    render(bar())
    type('hello')
    expect(fireEvent.keyDown(field(), { key: 'Enter' })).toBe(true)
    expect(api.sendInput).not.toHaveBeenCalled()
    fireEvent.keyDown(field(), { key: 'Enter', metaKey: true })
    await settle()
    expect(api.sendInput).toHaveBeenCalledOnce()
  })

  it('sends once on a double tap, and never an empty text', async () => {
    render(bar())
    tap('Send')
    type('  \n ')
    tap('Send')
    expect(api.sendInput).not.toHaveBeenCalled()
    type('go')
    tap('Send')
    tap('Send')
    await settle()
    expect(api.sendInput).toHaveBeenCalledOnce()
  })

  it('never answers an open question: the text stays, and the notice says what to do', async () => {
    vi.mocked(api.sendInput).mockRejectedValue(Object.assign(new Error('waiting'), { status: 409, kind: 'terminal_waiting_for_answer' }))
    agentIs('waiting_user_answer')
    render(bar())
    type('yes, but not today')
    tap('Send')
    await settle()
    expect(screen.getByRole('alert')).toHaveTextContent('The agent is asking something, so your text was not sent')
    expect(field()).toHaveValue('yes, but not today')
    expect(api.sendKey).not.toHaveBeenCalled()
  })

  it.each(['Enter', 'Escape', 'Control C', 'Down'])('keeps that notice when %s was delivered but the agent still asks', async name => {
    vi.mocked(api.sendInput).mockRejectedValue(Object.assign(new Error('waiting'), { status: 409, kind: 'terminal_waiting_for_answer' }))
    agentIs('waiting_user_answer')
    render(bar())
    type('later')
    tap('Send')
    await settle()
    tap(name)
    await settle()
    expect(api.sendKey).toHaveBeenCalledOnce()
    expect(screen.getByRole('alert')).toHaveTextContent('The agent is asking something')
  })

  it.each(['', 'a draft'])('sends every key with the field holding "%s", and leaves the field alone', async draft => {
    render(bar())
    type(draft)
    for (const name of ['Escape', 'Control C', 'Tab', 'Left', 'Down', 'Up', 'Right', 'Enter']) {
      tap(name)
      await settle()
    }
    expect(vi.mocked(api.sendKey).mock.calls.map(call => call[1]))
      .toEqual(['Escape', 'C-c', 'Tab', 'Left', 'Down', 'Up', 'Right', 'Enter'])
    expect(api.sendInput).not.toHaveBeenCalled()
    expect(field()).toHaveValue(draft)
  })

  it('keeps fast taps in order: a key waits for the one before it', async () => {
    const release = slowKey()
    render(bar())
    tap('Down')
    tap('Tab')
    await settle()
    expect(keysSent()).toEqual(['Down'])
    await release()
    expect(keysSent()).toEqual(['Down', 'Tab'])
  })

  it.each([['Enter', 'Enter'], ['Escape', 'Escape'], ['Control C', 'C-c']])('never queues %s behind another key: it asks for a fresh tap', async (name, key) => {
    agentIs('waiting_user_answer', 7) // the same for the next question too
    const release = slowKey()
    render(bar())
    tap('Down')
    tap(name)
    await release()
    expect(keysSent()).toEqual(['Down'])
    expect(screen.getByRole('alert')).toHaveTextContent(`${name} was not sent, because another key was still being sent. Look, then tap again.`)
    tap(name)
    await settle()
    expect(keysSent()).toEqual(['Down', key])
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it.each([
    ['the page is hidden', 'You left the page', () => {
      vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
      fireEvent(document, new Event('visibilitychange'))
    }],
    // Not even drawn yet: the connection ends in the same moment as the key.
    ['the connection is lost', 'The connection was lost', () => { lost.current = true }],
  ])('drops the keys and the text that still wait when %s', async (_what, why, leave) => {
    const release = slowKey()
    render(bar({ lost }))
    tap('Down')
    tap('Down')
    type('and this')
    tap('Send')
    await settle()
    leave()
    await release()
    expect(keysSent()).toEqual(['Down'])
    expect(api.sendInput).not.toHaveBeenCalled()
    expect(field()).toHaveValue('and this')
    expect(screen.getByText(`${why}, so what still waited was not sent. Look, then try again.`)).toBeInTheDocument()
  })

  it('drops a key whose turn came just before the page was hidden', async () => {
    const release = slowKey()
    render(bar())
    tap('Down')
    tap('Up')
    await settle()
    let state!: (terminal: never) => void
    vi.mocked(api.getTerminal).mockReturnValueOnce(new Promise(resolve => { state = resolve }))
    await release()
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
    fireEvent(document, new Event('visibilitychange'))
    await act(async () => state({ status: 'idle' } as never))
    await settle()
    expect(keysSent()).toEqual(['Down'])
    expect(screen.getByRole('alert')).toHaveTextContent('You left the page')
  })

  it('says nothing about leaving when nothing waited', async () => {
    render(bar())
    tap('Enter')
    await settle()
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
    fireEvent(document, new Event('visibilitychange'))
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('sends nothing into a terminal it can no longer show, and keeps the text', async () => {
    render(bar({ disconnected: true, lost: { current: true } }))
    tap('Enter')
    type('later')
    tap('Send')
    await settle()
    expect(api.sendKey).not.toHaveBeenCalled()
    expect(api.sendInput).not.toHaveBeenCalled()
    expect(field()).toHaveValue('later')
    for (const name of ['Enter', 'Send']) expect(screen.getByRole('button', { name })).toHaveAttribute('aria-disabled', 'true')
  })

  it.each(['Enter', 'Escape', 'Control C'])('does not send %s while the terminal is out of view', async name => {
    let height = 10
    render(bar({ seen: () => height }))
    tap(name)
    await settle()
    expect(api.sendKey).not.toHaveBeenCalled()
    expect(screen.getByRole('alert')).toHaveTextContent(`${name} was not sent, because the terminal is out of view. Close the keyboard, look, then tap again.`)
    height = 200
    tap(name)
    await settle()
    expect(api.sendKey).toHaveBeenCalledOnce()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it.each([
    ['another state', () => agentIs('waiting_user_answer')],
    ['the next question', () => agentIs('idle', 8)],
    ['a state it cannot read', () => vi.mocked(api.getTerminal).mockRejectedValue(new Error('gone'))],
  ])('drops a key that waited if the agent now has %s, and says so', async (_what, change) => {
    agentIs('idle', 7)
    const release = slowKey()
    render(bar())
    tap('Down')
    tap('Up')
    await settle()
    change()
    await release()
    expect(keysSent()).toEqual(['Down'])
    expect(screen.getByRole('alert')).toHaveTextContent('The agent moved on, so Up was not sent. Look, then tap again.')
    tap('Up')
    await settle()
    expect(keysSent()).toEqual(['Down', 'Up'])
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it.each([['Enter', 'Enter'], ['Escape', 'Esc'], ['Control C', 'Ctrl C']])('queues nothing behind %s, and says why', async (name, label) => {
    const release = slowKey()
    render(bar())
    tap(name)
    tap('Down')
    await settle()
    expect(screen.getByRole('status')).toHaveTextContent(`↓ must wait: ${label} is still being sent.`)
    await release()
    expect(keysSent()).toHaveLength(1)
    expect(screen.queryByRole('status')).toBeNull()
    tap('Down')
    await settle()
    expect(keysSent()).toHaveLength(2)
  })

  it('drops all that waits when the user leaves the agent, and keeps the text', async () => {
    const release = slowKey()
    const view = render(bar())
    tap('Down')
    tap('Up')
    type('and this')
    tap('Send')
    await settle()
    view.unmount()
    await release()
    expect(keysSent()).toEqual(['Down'])
    expect(api.sendInput).not.toHaveBeenCalled()
    render(bar())
    expect(field()).toHaveValue('and this')
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('dims the keys while a text is held, and a tap says why', async () => {
    let done!: (value: { success: boolean }) => void
    vi.mocked(api.sendInput).mockReturnValue(new Promise(resolve => { done = resolve }))
    render(bar())
    type('hello')
    tap('Send')
    await settle()
    expect(screen.getByRole('button', { name: 'Escape' })).toHaveAttribute('aria-disabled', 'true')
    tap('Escape')
    await settle()
    expect(api.sendKey).not.toHaveBeenCalled()
    expect(screen.getByRole('status')).toHaveTextContent('Esc must wait: your text is still being sent.')
    await act(async () => { done({ success: true }) })
    expect(screen.queryByRole('status')).toBeNull()
    expect(screen.getByRole('button', { name: 'Escape' })).toHaveAttribute('aria-disabled', 'false')
  })

  it('sends a text after the keys tapped before it', async () => {
    const release = slowKey()
    render(bar())
    tap('Control C')
    type('stop, and do this')
    tap('Send')
    await settle()
    expect(api.sendInput).not.toHaveBeenCalled()
    await release()
    expect(api.sendInput).toHaveBeenCalledExactlyOnceWith('alpha001', 'stop, and do this', true)
  })

  it('drops the keys behind a failed one', async () => {
    vi.mocked(api.sendKey).mockRejectedValueOnce(Object.assign(new Error('offline'), { name: 'TypeError' }))
    render(bar())
    tap('Down')
    tap('Right')
    await settle()
    expect(vi.mocked(api.sendKey).mock.calls.map(call => call[1])).toEqual(['Down'])
    expect(screen.getByRole('alert')).toHaveTextContent('Delivery uncertain')
    tap('Up')
    await settle()
    expect(vi.mocked(api.sendKey).mock.calls.map(call => call[1])).toEqual(['Down', 'Up'])
  })

  it('drops an Enter tapped right behind a refused text: it would answer the question', async () => {
    vi.mocked(api.sendInput).mockRejectedValue(Object.assign(new Error('waiting'), { status: 409, kind: 'terminal_waiting_for_answer' }))
    agentIs('waiting_user_answer')
    render(bar())
    type('hello')
    tap('Send')
    tap('Enter')
    await settle()
    expect(api.sendKey).not.toHaveBeenCalled()
    expect(screen.getByRole('alert')).toHaveTextContent('The agent is asking something')
  })

  it('does not take the focus from the field, so the keyboard stays open', () => {
    render(bar())
    for (const button of screen.getAllByRole('button')) {
      expect(fireEvent.mouseDown(button)).toBe(false)
      expect(button).not.toBeDisabled()
    }
    expect(fireEvent.mouseDown(field())).toBe(true)
  })

  it('says in a line of its own when typing goes straight into the terminal', () => {
    const { rerender } = render(bar())
    type('a draft') // a placeholder would be hidden by it
    expect(screen.queryByRole('status')).toBeNull()
    rerender(bar({ typingInTerminal: true }))
    expect(screen.getByRole('status')).toHaveTextContent('Typing straight into the terminal')
  })

  it('says what happens when the connection is gone', () => {
    render(bar({ disconnected: true }))
    expect(screen.getByRole('alert')).toHaveTextContent('Connection lost. Close the terminal and open it again. Until then the agent keeps this window size.')
  })

  it('has the way out when the view has no room for its header', () => {
    const onClose = vi.fn()
    const { rerender } = render(bar())
    expect(screen.queryByRole('button', { name: 'Close terminal' })).toBeNull()
    rerender(bar({ onClose }))
    tap('Close terminal')
    expect(onClose).toHaveBeenCalledOnce()
  })

  it('grows with the text up to its limit, and reports by how much', () => {
    vi.spyOn(HTMLTextAreaElement.prototype, 'scrollHeight', 'get').mockImplementation(function (this: HTMLTextAreaElement) {
      return 18 + 24 * this.value.split('\n').length
    })
    const onGrow = vi.fn()
    render(bar({ onGrow }))
    expect(onGrow).toHaveBeenLastCalledWith(0)
    type('1\n2\n3')
    expect(onGrow).toHaveBeenLastCalledWith(48)
    type('1\n2\n3\n4\n5\n6\n7\n8')
    expect(onGrow).toHaveBeenLastCalledWith(96)
    expect(field().style.height).toBe('140px')
  })

  it('shares one draft with the message bar of the same agent, in both directions', () => {
    const view = render(<><MessageBar terminalId="alpha001" waiting={false} />{bar()}</>)
    const [message, terminal] = view.container.querySelectorAll<HTMLInputElement>('input, textarea')
    fireEvent.change(message, { target: { value: 'half' } })
    expect(terminal).toHaveValue('half')
    fireEvent.change(terminal, { target: { value: 'half a thought' } })
    expect(message).toHaveValue('half a thought')
    view.unmount()
    render(bar())
    expect(field()).toHaveValue('half a thought')
  })
})
