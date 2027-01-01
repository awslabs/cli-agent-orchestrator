// What a person writes belongs to the agent: two bars of the same agent share
// one draft, one text on its way, and one warning.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { api } from '../api'
import { MessageBar } from '../components/mobile/MessageBar'
import { draftKey } from '../components/mobile/outbox'

const settle = () => act(async () => { for (let i = 0; i < 12; i++) await Promise.resolve() })
const uncertain = () => Object.assign(new Error('timed out'), { name: 'AbortError' })
const WARNING = 'This may have arrived already. Look at the terminal before you send it again.'

function pending() {
  let resolve!: (value: { success: boolean }) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<{ success: boolean }>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

// Like the app, with a new bar for each agent.
const page = (terminalId = 'alpha001') => (
  <>
    <div data-testid="overview"><MessageBar key={terminalId} terminalId={terminalId} waiting={false} /></div>
    <div data-testid="live"><MessageBar key={terminalId} terminalId={terminalId} waiting={false} /></div>
  </>
)
const overview = () => within(screen.getByTestId('overview'))
const live = () => within(screen.getByTestId('live'))
const bars = [['the first bar', overview, live], ['the second bar', live, overview]] as const
const field = (bar: ReturnType<typeof within>) => bar.getByRole('textbox')
const type = (bar: ReturnType<typeof within>, value: string) => fireEvent.change(field(bar), { target: { value } })
const send = (bar: ReturnType<typeof within>, name = 'Send') => fireEvent.click(bar.getByRole('button', { name }))
const sent = () => vi.mocked(api.sendInput).mock.calls.map(call => call[1])

beforeEach(() => {
  vi.spyOn(api, 'sendInput').mockResolvedValue({ success: true })
})
afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); sessionStorage.clear() })

describe.each(bars)('a text on its way from %s', (_name, from, other) => {
  it('leaves both fields, and what is typed meanwhile in the other stays', async () => {
    const first = pending()
    vi.mocked(api.sendInput).mockReturnValueOnce(first.promise)
    render(page())
    type(from(), 'Run tests')
    send(from())
    expect(field(from())).toHaveValue('')
    expect(field(other())).toHaveValue('')
    type(other(), 'Run tests again with flags')
    await settle()
    await act(async () => first.resolve({ success: true }))
    expect(field(from())).toHaveValue('Run tests again with flags')
    expect(field(other())).toHaveValue('Run tests again with flags')
  })

  it('is the only one: the other bar cannot send until it is through', async () => {
    const first = pending()
    vi.mocked(api.sendInput).mockReturnValueOnce(first.promise)
    render(page())
    type(from(), 'one')
    send(from())
    type(other(), 'two')
    send(other())
    await settle()
    expect(sent()).toEqual(['one'])
    await act(async () => first.resolve({ success: true }))
    send(other())
    await settle()
    expect(sent()).toEqual(['one', 'two'])
  })

  it('shows its words in both bars when it takes long', async () => {
    vi.useFakeTimers()
    const first = pending()
    vi.mocked(api.sendInput).mockReturnValueOnce(first.promise)
    render(page())
    type(from(), 'please look')
    send(from())
    expect(screen.queryByText(/Still sending/)).toBeNull()
    await act(async () => { await vi.advanceTimersByTimeAsync(1100) })
    for (const bar of [from(), other()]) expect(bar.getByText('Still sending: “please look”')).toBeInTheDocument()
    await act(async () => first.resolve({ success: true }))
    expect(screen.queryByText(/Still sending/)).toBeNull()
  })
})

describe.each(bars)('a text that may have arrived, sent from %s', (_name, from, other) => {
  async function unsure() {
    vi.mocked(api.sendInput).mockRejectedValueOnce(uncertain())
    render(page())
    type(from(), 'delete it')
    send(from())
    await settle()
  }

  it('comes back marked in both bars, with one message each', async () => {
    await unsure()
    for (const bar of [from(), other()]) {
      expect(field(bar)).toHaveValue('delete it')
      expect(bar.getAllByRole('alert')).toHaveLength(1)
      expect(bar.getByRole('alert')).toHaveTextContent(WARNING)
    }
  })

  it('goes out again only on a second tap, also after an edit', async () => {
    await unsure()
    type(from(), 'delete it now')
    expect(from().getByRole('alert')).toHaveTextContent(WARNING)
    send(from())
    await settle()
    expect(sent()).toEqual(['delete it'])
    send(from(), 'Send again')
    await settle()
    expect(sent()).toEqual(['delete it', 'delete it now'])
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('is a new text once the field was emptied', async () => {
    await unsure()
    type(from(), '')
    type(from(), 'something else')
    expect(screen.queryByRole('alert')).toBeNull()
    send(from())
    await settle()
    expect(sent()).toEqual(['delete it', 'something else'])
  })
})

it('keeps the line breaks of a draft that is read and edited in the message bar', () => {
  render(page())
  type(live(), 'one\ntwo')
  expect(field(overview())).toHaveValue('one\ntwo')
  type(overview(), (field(overview()) as HTMLTextAreaElement).value + '!')
  expect(field(live())).toHaveValue('one\ntwo!')
})

it('puts a text that failed in front of what was typed since', async () => {
  const first = pending()
  vi.mocked(api.sendInput).mockReturnValueOnce(first.promise)
  render(page())
  type(live(), 'one')
  send(live())
  type(live(), 'two')
  await settle()
  await act(async () => first.reject(Object.assign(new Error('gone'), { status: 404 })))
  await settle()
  expect(field(live())).toHaveValue('one\ntwo')
  expect(live().getByRole('alert')).toHaveTextContent('Could not send: gone')
})

it('does not mark a text that the server refused: it surely did not arrive', async () => {
  vi.mocked(api.sendInput).mockRejectedValueOnce(Object.assign(new Error('waiting'), { status: 409, kind: 'terminal_waiting_for_answer' }))
  render(page())
  type(live(), 'yes')
  send(live())
  await settle()
  expect(screen.queryByText(WARNING)).toBeNull()
  expect(field(overview())).toHaveValue('yes')
})

it('gives a text back, marked, when the page was reloaded while it was on its way', async () => {
  sessionStorage.setItem('cao.sent.alpha001', 'sent before the reload')
  render(page())
  await settle()
  expect(field(live())).toHaveValue('sent before the reload')
  expect(live().getByRole('alert')).toHaveTextContent(WARNING)
  expect(sessionStorage.getItem('cao.sent.alpha001')).toBeNull()
})

it('keeps the text of one agent away from another', async () => {
  const first = pending()
  vi.mocked(api.sendInput).mockReturnValueOnce(first.promise)
  const view = render(page())
  type(live(), 'for alpha')
  send(live())
  view.rerender(page('beta0001'))
  type(live(), 'for beta')
  send(live())
  await settle()
  await act(async () => first.reject(uncertain()))
  expect(vi.mocked(api.sendInput).mock.calls.map(call => call.slice(0, 2))).toEqual([['alpha001', 'for alpha'], ['beta0001', 'for beta']])
  expect(field(live())).toHaveValue('')
  view.rerender(page())
  expect(field(live())).toHaveValue('for alpha')
})

describe('when the browser stores nothing', () => {
  const full = () => { throw new DOMException('full', 'QuotaExceededError') }
  it.each(['writes', 'reads and writes'])('keeps the input if %s fail', async what => {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(full)
    if (what !== 'writes') vi.spyOn(Storage.prototype, 'getItem').mockImplementation(full)
    const id = `full-${what.length}`
    const view = render(page(id))
    type(live(), 'keep this')
    expect(field(live())).toHaveValue('keep this')
    view.unmount()
    render(page(id))
    expect(field(overview())).toHaveValue('keep this')
    send(live())
    await settle()
    expect(sent()).toEqual(['keep this'])
    expect(field(live())).toHaveValue('')
  })

  it('shows the newer text, not the one stored before the storage was full', () => {
    sessionStorage.setItem(draftKey('alpha001'), 'old')
    render(page())
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(full)
    type(live(), 'old and new')
    expect(field(live())).toHaveValue('old and new')
  })
})

describe('when the browser storage is nearly full', () => {
  const stored = (slot: string) => sessionStorage.getItem(`cao.${slot === 'sending' ? 'sent' : slot}.alpha001`)
  /** Like a browser: a write that would go over the limit throws and changes nothing. */
  function leaveRoomFor(chars: number) {
    const used = () => Object.keys(sessionStorage).reduce((sum, key) => sum + key.length + sessionStorage.getItem(key)!.length, 0)
    const limit = used() + chars
    const setItem = Storage.prototype.setItem
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (this: Storage, key, value) {
      const old = this.getItem(key)
      if (used() - (old === null ? 0 : key.length + old.length) + key.length + value.length > limit) throw new DOMException('full', 'QuotaExceededError')
      setItem.call(this, key, value)
    })
  }
  const first = 'x'.repeat(3600)
  const second = 'y'.repeat(3000)
  const KEYS = 'cao.sent.alpha001'.length + 'cao.draft.alpha001'.length

  async function failWithNewerDraft(room: number) {
    leaveRoomFor(room)
    const held = pending()
    vi.mocked(api.sendInput).mockReturnValueOnce(held.promise)
    render(page())
    type(live(), first)
    send(live())
    type(live(), second)
    await settle()
    expect([stored('sending'), stored('draft')]).toEqual([first, second])
    await act(async () => held.reject(Object.assign(new Error('unknown'), { status: 503 })))
    expect(field(live())).toHaveValue(`${first}\n${second}`)
    expect(live().getByRole('alert')).toHaveTextContent(WARNING)
  }

  it('stores both texts as one when a send fails, in the room that they had', async () => {
    await failWithNewerDraft(first.length + second.length + KEYS + 100)
    expect([stored('sending'), stored('draft'), stored('mark')]).toEqual([null, `${first}\n${second}`, 'unsure'])
  })

  it('leaves both stored as they were if they do not fit as one, also while typing goes on', async () => {
    await failWithNewerDraft(first.length + second.length + KEYS)
    expect([stored('sending'), stored('draft')]).toEqual([first, second])
    type(live(), `${first}\n${second}!`)
    expect(field(live())).toHaveValue(`${first}\n${second}!`)
    expect([stored('sending'), stored('draft')]).toEqual([first, second])
    // As soon as it fits, the storage has what the field shows.
    type(live(), 'short')
    expect([stored('sending'), stored('draft'), stored('mark')]).toEqual([null, 'short', 'unsure'])
  })

  it('always stores a text on its way if it fitted as a draft, so a reload can mark it', async () => {
    leaveRoomFor('cao.draft.alpha001'.length + first.length)
    const held = pending()
    vi.mocked(api.sendInput).mockReturnValueOnce(held.promise)
    render(page())
    type(live(), first)
    expect(stored('draft')).toBe(first)
    send(live())
    await settle()
    const now = [stored('sending'), stored('draft')]
    await act(async () => held.resolve({ success: true }))
    expect(now).toEqual([first, null])
  })

  it('keeps the last draft that fitted, and forgets a text that arrived', async () => {
    leaveRoomFor(first.length + KEYS + 10)
    const held = pending()
    vi.mocked(api.sendInput).mockReturnValueOnce(held.promise)
    render(page())
    type(live(), first)
    send(live())
    type(live(), 'short')
    type(live(), first + second)
    await settle()
    expect([stored('sending'), stored('draft')]).toEqual([first, 'short'])
    await act(async () => held.resolve({ success: true }))
    expect([stored('sending'), stored('draft')]).toEqual([null, 'short'])
    expect(field(live())).toHaveValue(first + second)
    send(live())
    await settle()
    expect(sent()).toEqual([first, first + second])
    expect([stored('sending'), stored('draft')]).toEqual([null, null])
  })
})

// The tests above replace api.sendInput, so they can't see what the request says.
describe('every send of a draft asks for the retry after a failed turn (#2132)', () => {
  const requests: string[] = []
  const input = (message: string) => `/terminals/alpha001/input?message=${message}&refuse_if_waiting=true&allow_failed_turn=true`

  /** Answer the requests with these statuses in turn, then with 200. */
  function answer(...statuses: number[]) {
    vi.mocked(api.sendInput).mockRestore()
    requests.length = 0
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      requests.push(url)
      return new Response(JSON.stringify({ success: true, detail: 'no' }), { status: statuses.shift() ?? 200 })
    }))
  }
  afterEach(() => { vi.unstubAllGlobals() })

  it('on the first send, and again after a refusal', async () => {
    answer(409)
    render(page())
    type(overview(), 'retry')
    send(overview())
    await settle()
    expect(field(live())).toHaveValue('retry')
    send(live())
    await settle()
    expect(requests).toEqual([input('retry'), input('retry')])
    expect(field(live())).toHaveValue('')
  })

  it('when a text that may have arrived is sent again', async () => {
    answer(503)
    render(page())
    type(overview(), 'retry')
    send(overview())
    await settle()
    send(overview())
    send(overview(), 'Send again')
    await settle()
    expect(requests).toEqual([input('retry'), input('retry')])
  })

  it('when a draft kept over a reload is sent, and not before', async () => {
    answer()
    sessionStorage.setItem('cao.sent.alpha001', 'retry')
    render(page())
    await settle()
    expect(field(overview())).toHaveValue('retry')
    // Only a person's tap may carry the flag: the page itself sends nothing again.
    expect(requests).toEqual([])
    send(overview())
    send(overview(), 'Send again')
    await settle()
    expect(requests).toEqual([input('retry')])
  })
})
