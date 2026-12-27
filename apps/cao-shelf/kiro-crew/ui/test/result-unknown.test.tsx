// shelf-core's result_unknown (#2035 round 3): a write that CAO got but did not answer. Kiro Crew's
// page is unchanged; these pin what it shows: shelf-core's own text (for a Start: check the shelf
// before starting again; no retry is called safe), no resend by itself, its form keeping its key as
// on main, and the shared stop outcome text.
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it } from 'vitest'
import App from '../src/App'
import { mockBackend, quiet } from './helpers'
import { resetStub } from './sdk-stub'

beforeEach(() => resetStub())

const card = (name: string) => screen.getByRole('article', { name: new RegExp(name) })
const unknown = (message: string) => ({ status: 502, body: { error: { code: 'result_unknown', message, retryable: false } } })
const ASK_TEXT = "CAO did not answer, so it is not known whether the message was sent. Check the conductor's chat before you ask again."
const START_TEXT = 'CAO did not answer, so it is not known whether the session started. Check the shelf before you start it again.'

describe('result_unknown on the Kiro Crew page', () => {
  it('an ask: shows shelf-core\'s text and sends it once', async () => {
    const user = userEvent.setup()
    const b = mockBackend({ 'GET /shelf': quiet(), 'POST /sessions/payments-fix/ask': () => unknown(ASK_TEXT) })
    render(<App />)
    await screen.findAllByRole('article')
    const c = card('payments-fix')
    await user.click(within(c).getByRole('button', { name: 'Ask' }))
    await user.type(within(c).getByLabelText(/Message to the conductor/), 'how is it going{Enter}')
    expect(await within(c).findByText(ASK_TEXT)).toBeInTheDocument()
    expect(b.writes().filter((w) => w.path === '/sessions/payments-fix/ask')).toHaveLength(1)
  })

  it('a start: shows the text, sends nothing by itself, and its form keeps its key (as on main)', async () => {
    const user = userEvent.setup()
    let n = 0
    const b = mockBackend({
      'GET /shelf': quiet(),
      'GET /profiles': { profiles: [{ name: 'developer', description: 'writes code', provider: 'claude_code' }] },
      'POST /sessions': () => (n++ === 0 ? unknown(START_TEXT) : { status: 201, body: { session: 'new-one', conductor_id: 'cafe0001' } }),
    })
    render(<App />)
    await screen.findAllByRole('article')
    await user.click(screen.getByRole('button', { name: 'Start session' }))
    const dlg = await screen.findByRole('dialog', { name: 'Start a session' })
    await within(dlg).findByRole('option', { name: /developer/ })
    await user.type(within(dlg).getByLabelText('Working directory (required)'), '/work/area')
    await user.click(within(dlg).getByRole('button', { name: 'Start' }))
    expect(await within(dlg).findByText(START_TEXT)).toBeInTheDocument()
    expect(b.writes().filter((w) => w.path === '/sessions')).toHaveLength(1)
    await user.click(within(dlg).getByRole('button', { name: 'Start' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    const starts = b.writes().filter((w) => w.path === '/sessions')
    expect(starts).toHaveLength(2)
    expect(starts[1].body.idempotency_key).toBe(starts[0].body.idempotency_key)
  })

  it('a stop whose DELETE CAO did not answer: "not known whether it stopped"', async () => {
    const user = userEvent.setup()
    const plan = {
      plan_id: 'p1',
      expires_at: '2026-11-15T12:05:00Z',
      truncated: false,
      sessions: [{ name: 'ci-flakes', tier: 'stale', last_active: '2026-11-10T08:00:00.000000Z', working: false, terminals: [{ id: 'aaaa0001', label: 'conductor', role: 'conductor', status: 'idle' }] }],
    }
    mockBackend({
      'GET /shelf': quiet(),
      'POST /stop/plan': plan,
      'POST /stop/execute': {
        results: [{ name: 'ci-flakes', outcome: 'unknown', message: 'CAO did not answer the stop (cao_timeout); the next read shows if it ended', retryable: true }],
      },
    })
    render(<App />)
    await screen.findAllByRole('article')
    await user.click(screen.getByRole('button', { name: /Clean up stale/ }))
    const dlg = await screen.findByRole('dialog')
    await user.click((await within(dlg).findAllByRole('checkbox'))[0])
    await user.click(within(dlg).getByRole('button', { name: /^Stop 1 session/ }))
    expect(await within(dlg).findByRole('list', { name: 'Results' })).toHaveTextContent('ci-flakes: not known whether it stopped')
  })
})
