import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { api } from '../api'
import { MessageBar } from '../components/mobile/MessageBar'
import { draftKey } from '../components/mobile/outbox'

async function settle() {
  await act(async () => { await Promise.resolve(); await Promise.resolve() })
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  sessionStorage.clear()
})

describe('MessageBar', () => {
  it('refreshes the status and retains the draft on an input waiting conflict', async () => {
    const onWaiting = vi.fn()
    const send = vi.spyOn(api, 'sendInput').mockRejectedValue(Object.assign(new Error('waiting'), { status: 409, kind: 'terminal_waiting_for_answer' }))
    render(<MessageBar terminalId="alpha001" waiting={false} onWaiting={onWaiting} />)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'hello' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await settle()
    expect(send).toHaveBeenCalledWith('alpha001', 'hello', true)
    expect(onWaiting).toHaveBeenCalledOnce()
    expect(screen.getByRole('alert')).toHaveTextContent('waiting for an answer')
    expect(screen.getByRole('textbox')).toHaveValue('hello')
  })
  it('keeps a backend-neutral waiting alert when no phone controls are available', async () => {
    const onWaiting = vi.fn()
    vi.spyOn(api, 'sendInput').mockRejectedValue(Object.assign(new Error('waiting'), { status: 409, kind: 'terminal_waiting_for_answer' }))
    const { rerender } = render(<MessageBar terminalId="alpha001" waiting={false} onWaiting={onWaiting} />)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'hello' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await settle()
    rerender(<MessageBar terminalId="alpha001" waiting statusGeneration={null} onWaiting={onWaiting} />)
    await settle()
    expect(onWaiting).toHaveBeenCalledOnce()
    expect(screen.getByRole('alert')).toHaveTextContent('answer below or in the live terminal')
    expect(screen.queryByText(/use the arrow keys and Enter, or Esc/)).toBeNull()
    expect(screen.getByText(/Answering from the phone is not available on this backend/)).toBeInTheDocument()
  })
  beforeEach(() => {
    vi.spyOn(api, 'getPromptOptions').mockResolvedValue({ answers: ['o'], prompt_digest: 'ready', server_run_id: 'run' })
  })
  it('distinguishes a failed options read from a successful empty menu and retries', async () => {
    vi.mocked(api.getPromptOptions)
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ answers: ['o'], prompt_digest: 'ready', server_run_id: 'server-1' })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    expect(screen.getByRole('alert')).toHaveTextContent('Could not load quick replies')
    expect(screen.getByRole('textbox', { name: 'Answer for the agent' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Press Enter' })).toBeDisabled()
    expect(screen.queryByText(/No quick replies for this prompt yet/)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Retry quick replies' }))
    await settle()
    expect(screen.getByRole('button', { name: 'Approve once' })).toBeInTheDocument()
    expect(screen.queryByRole('alert')).toBeNull()
  })
  it('keeps the menu hint after a successful empty options read', async () => {
    vi.mocked(api.getPromptOptions).mockResolvedValue({ answers: [], prompt_digest: 'ready', server_run_id: 'run' })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    expect(screen.getByText(/No quick replies for this prompt yet/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Retry quick replies' })).toBeNull()
  })
  it('blocks key taps until options provide a complete binding', async () => {
    let resolveOptions!: (result: { answers: string[]; prompt_digest: string; server_run_id: string }) => void
    vi.mocked(api.getPromptOptions).mockImplementation(() => new Promise(resolve => { resolveOptions = resolve }))
    const answer = vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    expect(screen.getByRole('button', { name: 'Press Enter' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'Press Enter' }))
    expect(answer).not.toHaveBeenCalled()
    await act(async () => { resolveOptions({ answers: [], prompt_digest: 'ready', server_run_id: 'run' }) })
    expect(screen.getByRole('button', { name: 'Press Enter' })).toBeEnabled()
  })
  it('rebinds after Down so Enter targets the repainted menu', async () => {
    const options = vi.mocked(api.getPromptOptions)
    options.mockResolvedValueOnce({ answers: [], prompt_digest: 'before', server_run_id: 'run' })
      .mockResolvedValueOnce({ answers: [], prompt_digest: 'after', server_run_id: 'run' })
    const answer = vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Press Down' }))
    await settle()
    expect(answer).toHaveBeenCalledWith('review01', {
      key: 'Down', prompt_digest: 'before', server_run_id: 'run',
    }, 7)
    expect(options).toHaveBeenCalledTimes(2)
    expect(screen.getByRole('status')).toHaveTextContent('Menu moved; check it, then tap Enter.')
    expect(screen.queryByRole('alert')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Press Enter' }))
    await settle()
    expect(answer).toHaveBeenLastCalledWith('review01', {
      key: 'Enter', prompt_digest: 'after', server_run_id: 'run',
    }, 7)
  })

  it('rebinds after a stale-prompt 409 and asks the user to check the prompt', async () => {
    const options = vi.mocked(api.getPromptOptions)
    options.mockResolvedValueOnce({ answers: ['o'], prompt_digest: 'before', server_run_id: 'run' })
      .mockResolvedValueOnce({ answers: ['o'], prompt_digest: 'after', server_run_id: 'run' })
    const answer = vi.spyOn(api, 'answerPrompt')
      .mockRejectedValueOnce(Object.assign(new Error('The visible prompt has changed'), { status: 409, detail: 'The visible prompt has changed' }))
      .mockResolvedValueOnce({ success: true })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Approve once' }))
    await settle()
    expect(options).toHaveBeenCalledTimes(2)
    expect(screen.getByRole('alert')).toHaveTextContent('check the prompt before tapping again')
    fireEvent.click(screen.getByRole('button', { name: 'Approve once' }))
    await settle()
    expect(answer).toHaveBeenLastCalledWith('review01', {
      answer: 'o', prompt_digest: 'after', server_run_id: 'run',
    }, 7)
  })
  it('sends the typed message and clears the field and its draft', async () => {
    const send = vi.spyOn(api, 'sendInput').mockResolvedValue({ success: true })
    const onSent = vi.fn()
    render(<MessageBar terminalId="alpha001" waiting={false} onSent={onSent} />)
    const field = screen.getByRole('textbox', { name: 'Message to the agent' })
    fireEvent.change(field, { target: { value: '  run the tests  ' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await settle()
    expect(send).toHaveBeenCalledWith('alpha001', 'run the tests', true)
    expect(field).toHaveValue('')
    expect(sessionStorage.getItem(draftKey('alpha001'))).toBeNull()
    expect(onSent).toHaveBeenCalledTimes(1)
  })

  it('sends on Enter and does not send an empty message', async () => {
    const send = vi.spyOn(api, 'sendInput').mockResolvedValue({ success: true })
    render(<MessageBar terminalId="alpha001" waiting={false} />)
    const field = screen.getByRole('textbox', { name: 'Message to the agent' })
    expect(screen.getByRole('button', { name: 'Send' })).toBeDisabled()
    fireEvent.keyDown(field, { key: 'Enter', prompt_digest: 'ready', server_run_id: 'run' })
    expect(send).not.toHaveBeenCalled()
    fireEvent.change(field, { target: { value: 'hello' } })
    fireEvent.keyDown(field, { key: 'Enter', prompt_digest: 'ready', server_run_id: 'run' })
    await settle()
    expect(send).toHaveBeenCalledWith('alpha001', 'hello', true)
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
    expect(screen.getByRole('alert')).toHaveTextContent('This may have arrived already. Look at the terminal before you send it again.')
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
    expect(screen.getByRole('alert')).toHaveTextContent('This may have arrived already. Look at the terminal before you send it again.')
  })

  it('offers no quick replies while the agent is not waiting', () => {
    render(<MessageBar terminalId="alpha001" waiting={false} />)
    expect(screen.queryByRole('group', { name: 'Quick replies' })).toBeNull()
  })

  it('directs waiting users without a generation to the live terminal', async () => {
    render(<MessageBar terminalId="review01" waiting statusGeneration={null} />)
    await settle()
    expect(screen.getByText(/answering from the phone is not available on this backend; open the live terminal/i)).toBeInTheDocument()
    expect(screen.queryByRole('group', { name: 'Quick replies' })).toBeNull()
    expect(screen.queryByRole('textbox')).toBeNull()
    expect(api.getPromptOptions).not.toHaveBeenCalled()
  })

  it('explains which answers are accepted when the server refuses a chip', async () => {
    vi.spyOn(api, 'answerPrompt').mockRejectedValue(Object.assign(new Error('unsupported'), { status: 422, kind: 'unsupported_prompt_answer' }))
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Approve once' }))
    await settle()
    expect(screen.getByRole('alert')).toHaveTextContent('o')
  })

  it.each([
    Object.assign(new Error('timed out'), { name: 'AbortError' }),
    Object.assign(new Error('Backend failed'), { status: 503 }),
  ])('says when a quick reply may have arrived: $message', async failure => {
    vi.spyOn(api, 'answerPrompt').mockRejectedValue(failure)
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Approve once' }))
    await settle()
    expect(screen.getByRole('alert')).toHaveTextContent('Delivery uncertain; check the terminal before retrying')
  })

  it.each([
    ['Approve once', 'accepted', false],
    ['Press Enter', 'accepted', false],
    ['Press Down', 'accepted', true],
    ['Approve once', 'refused', true],
  ])('%s, %s: the notice of a refused text stays: %s', async (name, reply, stays) => {
    const answer = vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
    if (reply === 'refused') answer.mockRejectedValue(Object.assign(new Error('gone'), { status: 404 }))
    vi.spyOn(api, 'sendInput').mockRejectedValue(Object.assign(new Error('waiting'), { status: 409, kind: 'terminal_waiting_for_answer' }))
    const { rerender } = render(<MessageBar terminalId="review01" waiting={false} statusGeneration={6} />)
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'later' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await settle()
    rerender(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    const notice = () => screen.queryByText(/The agent is waiting for an answer/)
    expect(notice()).not.toBeNull()
    fireEvent.click(screen.getByRole('button', { name }))
    expect(notice()).not.toBeNull()
    await settle()
    expect(answer).toHaveBeenCalledOnce()
    expect(notice() !== null).toBe(stays)
    expect(sessionStorage.getItem(draftKey('review01'))).toBe('later')
  })

  describe('the notice of a refused text, when the reply is typed', () => {
    const notice = () => screen.queryByText(/The agent is waiting for an answer/)
    async function reply(words: string) {
      let answer!: { accept: () => void; refuse: (e: unknown) => void }
      vi.spyOn(api, 'answerPrompt').mockReturnValue(new Promise((resolve, refuse) => {
        answer = { accept: () => resolve({ success: true }), refuse }
      }))
      vi.spyOn(api, 'sendInput').mockRejectedValue(Object.assign(new Error('waiting'), { status: 409, kind: 'terminal_waiting_for_answer' }))
      const { rerender } = render(<MessageBar terminalId="review01" waiting={false} statusGeneration={6} />)
      fireEvent.change(screen.getByRole('textbox'), { target: { value: 'later' } })
      fireEvent.click(screen.getByRole('button', { name: 'Send' }))
      await settle()
      rerender(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
      await settle()
      for (const value of ['', words]) {
        if (words !== 'later') fireEvent.change(screen.getByRole('textbox'), { target: { value } })
        expect(notice()).not.toBeNull()
      }
      fireEvent.click(screen.getByRole('button', { name: 'Send' }))
      await settle()
      expect(api.answerPrompt).toHaveBeenCalledOnce()
      return answer
    }

    it.each(['later', 'o'])('stays while "%s" is on its way, and goes once it was accepted', async words => {
      const answer = await reply(words)
      expect(sessionStorage.getItem(draftKey('review01'))).toBeNull()
      expect(notice()).not.toBeNull()
      answer.accept()
      await settle()
      expect(notice()).toBeNull()
    })

    it('clears the notice after an accepted typed answer whose draft may have arrived before', async () => {
      vi.spyOn(api, 'sendInput')
        .mockRejectedValueOnce(new DOMException('Timed out', 'AbortError'))
        .mockRejectedValueOnce(Object.assign(new Error('waiting'), { status: 409, kind: 'terminal_waiting_for_answer' }))
      const answer = vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
      const { rerender } = render(<MessageBar terminalId="review01" waiting={false} statusGeneration={6} />)
      const send = (name = 'Send') => fireEvent.click(screen.getByRole('button', { name }))
      fireEvent.change(screen.getByRole('textbox'), { target: { value: 'o' } })
      send()
      await settle()
      send()
      send('Send again')
      await settle()
      rerender(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
      await settle()
      expect(screen.getByText(/This may have arrived already/)).toBeInTheDocument()
      expect(notice()).toBeInTheDocument()
      send()
      send('Send again')
      await settle()
      expect(answer).toHaveBeenCalledWith('review01', { answer: 'o', prompt_digest: 'ready', server_run_id: 'run' }, 7)
      expect(screen.getByText('Answer sent; waiting for the agent.')).toBeInTheDocument()
      expect(notice()).toBeNull()
    })

    it.each([
      [409, 'The visible prompt has changed', undefined, /The visible prompt has changed; check/],
      [422, 'Unsupported', 'unsupported_prompt_answer', /That answer is not available/],
    ])('stays when the reply is refused with %i', async (status, detail, kind, error) => {
      const answer = await reply('o')
      answer.refuse(Object.assign(new Error('refused'), { status, detail, kind }))
      await settle()
      expect(notice()).not.toBeNull()
      expect(screen.getByText(error)).toBeInTheDocument()
      expect(screen.getByRole('textbox')).toHaveValue('o')
    })

    it('gives way to the warning on a reply that may have arrived, which goes when that is sent again', async () => {
      const answer = await reply('o')
      answer.refuse(Object.assign(new Error('Backend failed'), { status: 503 }))
      await settle()
      expect(screen.getByRole('alert')).toHaveTextContent('This may have arrived already')
      vi.mocked(api.answerPrompt).mockResolvedValue({ success: true })
      fireEvent.click(screen.getByRole('button', { name: 'Send' }))
      fireEvent.click(screen.getByRole('button', { name: 'Send again' }))
      expect(screen.queryByRole('alert')).toBeNull()
      await settle()
      expect(api.answerPrompt).toHaveBeenCalledTimes(2)
      expect(screen.queryByRole('alert')).toBeNull()
    })

    it('does not come back with a reply that failed after the question was gone', async () => {
      vi.useFakeTimers()
      try {
        const answer = await reply('o')
        vi.mocked(api.getPromptOptions).mockResolvedValue({ answers: ['o'], prompt_digest: 'ready', server_run_id: 'run', asking: false })
        await act(async () => { await vi.advanceTimersByTimeAsync(6_000) })
        expect(notice()).toBeNull()
        answer.refuse(Object.assign(new Error('refused'), { status: 409, detail: 'The visible prompt has changed' }))
        await settle()
        expect(notice()).toBeNull()
        expect(screen.getByRole('textbox')).toHaveValue('o')
      } finally { vi.useRealTimers() }
    })
  })

  it('binds a quick reply to the visible generation and hides chips after sending', async () => {
    const answer = vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
    const { rerender } = render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Approve once' }))
    await settle()
    expect(answer).toHaveBeenCalledWith('review01', { answer: 'o', prompt_digest: 'ready', server_run_id: 'run' }, 7)
    expect(screen.queryByRole('group', { name: 'Quick replies' })).toBeNull()
    rerender(<MessageBar terminalId="review01" waiting statusGeneration={8} />)
    expect(screen.getByRole('group', { name: 'Quick replies' })).toBeInTheDocument()
  })

  it('sends the options binding so a newer prompt at the same generation is refused', async () => {
    vi.mocked(api.getPromptOptions).mockResolvedValue({
      answers: ['o'], prompt_digest: 'prompt-A', server_run_id: 'server-1',
    })
    const answer = vi.spyOn(api, 'answerPrompt').mockRejectedValue(Object.assign(
      new Error('The visible prompt has changed'), { status: 409 },
    ))
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Approve once' }))
    await settle()
    expect(answer).toHaveBeenCalledWith('review01', {
      answer: 'o', prompt_digest: 'prompt-A', server_run_id: 'server-1',
    }, 7)
    expect(screen.getByRole('alert')).toHaveTextContent('The visible prompt has changed')
  })

  it('hides stale chips after a typed answer too', async () => {
    const input = vi.spyOn(api, 'sendInput').mockResolvedValue({ success: true })
    const answer = vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '2' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await settle()
    expect(answer).toHaveBeenCalledWith('review01', { answer: '2', prompt_digest: 'ready', server_run_id: 'run' }, 7)
    expect(input).not.toHaveBeenCalled()
    expect(screen.queryByRole('group', { name: 'Quick replies' })).toBeNull()
  })
  it('binds typed answers to the options read', async () => {
    vi.mocked(api.getPromptOptions).mockResolvedValue({ answers: ['n'], prompt_digest: 'visible', server_run_id: 'active' })
    const answer = vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'n' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await settle()
    expect(answer).toHaveBeenCalledWith('review01', {
      answer: 'n', prompt_digest: 'visible', server_run_id: 'active',
    }, 7)
  })

  it('routes typed Codex refusals through the guarded answer route', async () => {
    vi.mocked(api.getPromptOptions).mockResolvedValue({ answers: ['y', 'n'], prompt_digest: 'ready', server_run_id: 'run' })
    const input = vi.spyOn(api, 'sendInput').mockResolvedValue({ success: true })
    const answer = vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'n' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await settle()
    expect(answer).toHaveBeenCalledWith('review01', { answer: 'n', prompt_digest: 'ready', server_run_id: 'run' }, 7)
    expect(input).not.toHaveBeenCalled()
  })

  it.each(['3', 'no'])('never sends typed %s on an unmapped menu', async typed => {
    vi.mocked(api.getPromptOptions).mockResolvedValue({ answers: [], prompt_digest: 'ready', server_run_id: 'run' })
    const input = vi.spyOn(api, 'sendInput')
    const answer = vi.spyOn(api, 'answerPrompt')
    sessionStorage.setItem(draftKey('review01'), typed)
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    expect(screen.queryByRole('textbox')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Send' })).toBeNull()
    expect(sessionStorage.getItem(draftKey('review01'))).toBe(typed)
    expect(input).not.toHaveBeenCalled()
    expect(answer).not.toHaveBeenCalled()
    expect(screen.getByText(/No quick replies for this prompt yet/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Press Down' }))
    await settle()
    expect(input).not.toHaveBeenCalled()
    expect(answer).toHaveBeenCalledWith('review01', { key: 'Down', prompt_digest: 'ready', server_run_id: 'run' }, 7)
  })

  it('refetches options when the prompt generation changes', async () => {
    const options = vi.mocked(api.getPromptOptions)
    options.mockResolvedValueOnce({ answers: ['o'], prompt_digest: 'ready', server_run_id: 'run' }).mockResolvedValueOnce({ answers: ['y', 'n'], prompt_digest: 'ready', server_run_id: 'run' })
    const { rerender } = render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    expect(screen.getByRole('button', { name: 'Approve once' })).toBeInTheDocument()
    rerender(<MessageBar terminalId="review01" waiting statusGeneration={8} />)
    await settle()
    expect(options).toHaveBeenCalledTimes(2)
    expect(screen.getByRole('button', { name: 'Answer n' })).toBeInTheDocument()
  })

  it('renders the mapped Codex p shortcut', async () => {
    vi.mocked(api.getPromptOptions).mockResolvedValue({ answers: ['y', 'n', 'p'], prompt_digest: 'ready', server_run_id: 'run' })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    expect(screen.getByRole('button', { name: 'Answer p' })).toBeInTheDocument()
  })

  it('keeps navigation chips after Down until Enter commits', async () => {
    const answer = vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Press Down' }))
    await settle()
    expect(answer).toHaveBeenCalledWith('review01', { key: 'Down', prompt_digest: 'ready', server_run_id: 'run' }, 7)
    expect(screen.getByRole('group', { name: 'Quick replies' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Press Enter' }))
    await settle()
    expect(answer).toHaveBeenCalledWith('review01', { key: 'Enter', prompt_digest: 'ready', server_run_id: 'run' }, 7)
    expect(screen.queryByRole('group', { name: 'Quick replies' })).toBeNull()
  })

  it('sends a still-open answered prompt to the live terminal without retry controls', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(10_000)
    const openLiveTerminal = vi.fn()
    const answer = vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
    const { rerender } = render(<MessageBar terminalId="review01" waiting statusGeneration={7} statusReadAt={10_000} statusReadStartedAt={10_000} onOpenLiveTerminal={openLiveTerminal} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Press Enter' }))
    await settle()
    expect(screen.getByText('Answer sent; waiting for the agent.')).toBeInTheDocument()
    expect(screen.queryByText(/Prompt still open/)).toBeNull()
    vi.setSystemTime(17_000)
    rerender(<MessageBar terminalId="review01" waiting statusGeneration={7} statusReadAt={17_000} statusReadStartedAt={15_000} onOpenLiveTerminal={openLiveTerminal} />)
    expect(screen.getByText('Answer sent; waiting for the agent.')).toBeInTheDocument()
    rerender(<MessageBar terminalId="review01" waiting statusGeneration={7} statusReadAt={17_001} statusReadStartedAt={17_000} onOpenLiveTerminal={openLiveTerminal} />)
    expect(screen.getByText('Prompt still open: open the live terminal.')).toBeInTheDocument()
    expect(screen.queryByText(/use the arrow keys/i)).toBeNull()
    expect(screen.queryByRole('group', { name: 'Quick replies' })).toBeNull()
    expect(screen.queryByRole('textbox')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Open live terminal' }))
    expect(openLiveTerminal).toHaveBeenCalledOnce()
    expect(answer).toHaveBeenCalledTimes(1)
    rerender(<MessageBar terminalId="review01" waiting statusGeneration={8} statusReadAt={18_000} statusReadStartedAt={18_000} onOpenLiveTerminal={openLiveTerminal} />)
    await settle()
    expect(screen.queryByText('Prompt still open: open the live terminal.')).toBeNull()
    expect(screen.getByRole('button', { name: 'Press Down' })).toBeInTheDocument()
    vi.useRealTimers()
  })

  it('never reports a normal progressing answer as still open', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(10_000)
    vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
    const { rerender } = render(<MessageBar terminalId="review01" waiting statusGeneration={7} statusReadAt={10_000} statusReadStartedAt={10_000} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Approve once' }))
    await settle()
    expect(screen.getByText('Answer sent; waiting for the agent.')).toBeInTheDocument()
    rerender(<MessageBar terminalId="review01" waiting statusGeneration={7} statusReadAt={11_000} statusReadStartedAt={10_500} />)
    expect(screen.queryByText(/Prompt still open/)).toBeNull()
    vi.setSystemTime(17_000)
    rerender(<MessageBar terminalId="review01" waiting={false} statusGeneration={8} statusReadAt={17_000} statusReadStartedAt={17_000} />)
    expect(screen.queryByText(/Prompt still open/)).toBeNull()
    vi.useRealTimers()
  })

  it('shows no unsupported provider answer chips', async () => {
    vi.mocked(api.getPromptOptions).mockResolvedValue({ answers: [], prompt_digest: 'ready', server_run_id: 'run' })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    expect(screen.queryByRole('button', { name: 'Answer 3' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Press Down' })).toBeInTheDocument()
  })

  it('shows navigation keys and neutral guidance for a Hermes numbered prompt without mapped answers', async () => {
    vi.mocked(api.getPromptOptions).mockResolvedValue({ answers: [], prompt_digest: 'ready', server_run_id: 'run' })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    for (const name of ['Press Up', 'Press Down', 'Press Enter', 'Press Esc']) {
      expect(screen.getByRole('button', { name })).toBeInTheDocument()
    }
    expect(screen.queryByRole('button', { name: /Answer [1-4]/ })).toBeNull()
    expect(screen.getByText(/No quick replies for this prompt yet/)).toBeInTheDocument()
  })

  it('does not describe an unmapped typed prompt as a menu', async () => {
    vi.mocked(api.getPromptOptions).mockResolvedValue({ answers: [], prompt_digest: 'ready', server_run_id: 'run' })
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    expect(screen.getByText(/No quick replies for this prompt yet/)).toBeInTheDocument()
    expect(screen.queryByText(/This is a menu/)).toBeNull()
    expect(screen.queryByRole('textbox')).toBeNull()
    expect(screen.getByRole('button', { name: 'Press Enter' })).toBeInTheDocument()
  })

  it('shows the Hermes numbered-answer refusal and keeps the keys available', async () => {
    vi.spyOn(api, 'answerPrompt').mockRejectedValue(Object.assign(new Error('unavailable'), {
      status: 422,
      kind: 'hermes_numbered_answer_unavailable',
      detail: 'Use the arrow keys and Enter, or open the live terminal.',
    }))
    render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    fireEvent.change(screen.getByRole('textbox', { name: 'Answer for the agent' }), { target: { value: '2' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await settle()
    expect(screen.getByRole('alert')).toHaveTextContent('Use the arrow keys and Enter, or open the live terminal.')
    expect(screen.getByRole('button', { name: 'Press Down' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Press Enter' })).toBeInTheDocument()
  })

  it('becomes an answer bar with quick replies while the agent waits', async () => {
    const send = vi.spyOn(api, 'answerPrompt').mockResolvedValue({ success: true })
    const { rerender } = render(<MessageBar terminalId="review01" waiting statusGeneration={7} />)
    await settle()
    expect(screen.getByRole('textbox', { name: 'Answer for the agent' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Approve once' }))
    await settle()
    expect(send).toHaveBeenCalledWith('review01', { answer: 'o', prompt_digest: 'ready', server_run_id: 'run' }, 7)
    rerender(<MessageBar terminalId="review01" waiting statusGeneration={8} />)
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Press Down' }))
    await settle()
    expect(send).toHaveBeenCalledWith('review01', { key: 'Down', prompt_digest: 'ready', server_run_id: 'run' }, 8)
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
