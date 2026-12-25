import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it } from 'vitest'
import App from '../src/App'
import { mockBackend, quiet } from './helpers'
import { resetStub, stubState, withoutChatLauncher } from './sdk-stub'

beforeEach(() => resetStub())

const profiles = { profiles: [{ name: 'developer', description: 'writes code' }] }
const sessionOk = { status: 201, body: { session: 'x', conductor_id: 'cafe0001' } }
const relayOk = {
  status: 201,
  body: {
    relay_id: 'rc-aaaaaaaaaa',
    slot_key: 'cao-shelf-rc-aaaaaaaaaa',
    title: 'Remote control: x',
    session: 'x',
    conductor_id: 'cafe0001',
    label: 'x',
    origin: 'started_by_relay',
    state: 'active',
    end_reason: null,
    created_at: '2026-11-15T12:00:00Z',
    updated_at: '2026-11-15T12:00:00Z',
    not_relayed: 0,
    permission_pending: false,
    ended_notice_pending: false,
  },
}

async function openStartDialog(user: ReturnType<typeof userEvent.setup>, routes: Record<string, unknown>) {
  const b = mockBackend({ 'GET /shelf': quiet(), 'GET /profiles': profiles, ...routes })
  render(<App />)
  await screen.findAllByRole('article')
  await user.click(screen.getByRole('button', { name: 'Start session' }))
  const dlg = await screen.findByRole('dialog', { name: 'Start a session' })
  await within(dlg).findByRole('option', { name: /developer/ })
  return { dlg, b }
}

describe('Start dialog model field', () => {
  it('sends model in a plain Start request', async () => {
    const user = userEvent.setup()
    const b = mockBackend({ 'GET /shelf': quiet(), 'GET /profiles': profiles, 'POST /sessions': sessionOk })
    render(<App />)
    await screen.findAllByRole('article')
    await user.click(screen.getByRole('button', { name: 'Start session' }))
    const dlg = await screen.findByRole('dialog', { name: 'Start a session' })
    await within(dlg).findByRole('option', { name: /developer/ })
    await user.type(within(dlg).getByLabelText('Working directory (required)'), '/work')
    await user.type(within(dlg).getByLabelText('Model (optional)'), 'vendor/model:1.0')
    await user.click(within(dlg).getByRole('button', { name: 'Start' }))
    await waitFor(() => expect(b.writes()).toHaveLength(1))
    expect(b.writes()[0]).toMatchObject({ path: '/sessions', body: { model: 'vendor/model:1.0' } })
  })

  it('sends model in a Start-and-remote-control request', async () => {
    const user = userEvent.setup()
    const b = mockBackend({ 'GET /shelf': quiet(), 'GET /profiles': profiles, 'POST /relays': relayOk })
    render(<App />)
    await screen.findAllByRole('article')
    await user.click(screen.getByRole('button', { name: 'Start session' }))
    const dlg = await screen.findByRole('dialog', { name: 'Start a session' })
    await within(dlg).findByRole('option', { name: /developer/ })
    await user.type(within(dlg).getByLabelText('Working directory (required)'), '/work')
    await user.type(within(dlg).getByLabelText('Model (optional)'), 'claude-sonnet-4-6')
    await user.click(within(dlg).getByRole('checkbox', { name: 'and remote control it' }))
    await user.click(within(dlg).getByRole('checkbox', { name: 'I accept this risk' }))
    await user.click(within(dlg).getByRole('button', { name: 'Start' }))
    await waitFor(() => expect(b.writes()).toHaveLength(1))
    expect(b.writes()[0].path).toBe('/relays')
    expect(b.writes()[0].body.start).toMatchObject({ model: 'claude-sonnet-4-6' })
  })

  it('blank and whitespace-only model sends no model key', async () => {
    const user = userEvent.setup()
    const b = mockBackend({ 'GET /shelf': quiet(), 'GET /profiles': profiles, 'POST /sessions': sessionOk })
    render(<App />)
    await screen.findAllByRole('article')
    await user.click(screen.getByRole('button', { name: 'Start session' }))
    const dlg = await screen.findByRole('dialog', { name: 'Start a session' })
    await within(dlg).findByRole('option', { name: /developer/ })
    await user.type(within(dlg).getByLabelText('Working directory (required)'), '/work')
    await user.type(within(dlg).getByLabelText('Model (optional)'), '   ')
    await user.click(within(dlg).getByRole('button', { name: 'Start' }))
    await waitFor(() => expect(b.writes()).toHaveLength(1))
    expect(b.writes()[0].body).not.toHaveProperty('model')
  })

  it('a bad value shows the error, turns off Start, and sends nothing', async () => {
    const user = userEvent.setup()
    const { dlg, b } = await openStartDialog(user, { 'POST /sessions': sessionOk })
    await user.type(within(dlg).getByLabelText('Working directory (required)'), '/work')
    await user.type(within(dlg).getByLabelText('Model (optional)'), 'bad model!')
    expect(within(dlg).getByRole('alert')).toHaveTextContent('Letters, digits, dot, underscore, colon, slash and dash only')
    expect(within(dlg).getByRole('button', { name: 'Start' })).toBeDisabled()
    // a submit that does not come from Start (a script or a host shortcut) must be refused too;
    // Enter would not do here, as a disabled default button blocks implicit submission
    const form = dlg.querySelector('form')
    expect(form).not.toBeNull()
    fireEvent.submit(form as HTMLFormElement)
    await new Promise((r) => setTimeout(r, 50))
    expect(b.writes()).toHaveLength(0)
    expect(screen.getByRole('dialog', { name: 'Start a session' })).toBeTruthy()
  })

  it('a 129-character value is refused', async () => {
    const user = userEvent.setup()
    const { dlg } = await openStartDialog(user, { 'POST /sessions': sessionOk })
    await user.type(within(dlg).getByLabelText('Working directory (required)'), '/work')
    await user.type(within(dlg).getByLabelText('Model (optional)'), 'a'.repeat(129))
    expect(within(dlg).getByRole('alert')).toHaveTextContent('Letters, digits, dot, underscore, colon, slash and dash only')
    expect(within(dlg).getByRole('button', { name: 'Start' })).toBeDisabled()
  })

  it('a valid vendor/model:1.0 value is sent trimmed', async () => {
    const user = userEvent.setup()
    const b = mockBackend({ 'GET /shelf': quiet(), 'GET /profiles': profiles, 'POST /sessions': sessionOk })
    render(<App />)
    await screen.findAllByRole('article')
    await user.click(screen.getByRole('button', { name: 'Start session' }))
    const dlg = await screen.findByRole('dialog', { name: 'Start a session' })
    await within(dlg).findByRole('option', { name: /developer/ })
    await user.type(within(dlg).getByLabelText('Working directory (required)'), '/work')
    // type with leading/trailing spaces -- userEvent types character by character
    const input = within(dlg).getByLabelText('Model (optional)') as HTMLInputElement
    await user.clear(input)
    await user.type(input, ' vendor/model:1.0 ')
    await user.click(within(dlg).getByRole('button', { name: 'Start' }))
    await waitFor(() => expect(b.writes()).toHaveLength(1))
    expect(b.writes()[0].body.model).toBe('vendor/model:1.0')
  })

  it('the model help text describes what empty means', async () => {
    const user = userEvent.setup()
    const { dlg } = await openStartDialog(user, {})
    expect(dlg).toHaveTextContent("Leave empty to use the profile's model, or the provider's default.")
  })

  it('the model field has aria-describedby only when invalid', async () => {
    const user = userEvent.setup()
    const { dlg } = await openStartDialog(user, {})
    const input = within(dlg).getByLabelText('Model (optional)')
    expect(input).not.toHaveAttribute('aria-describedby')
    await user.type(input, 'bad;value')
    expect(input).toHaveAttribute('aria-describedby')
    expect(input).toHaveAttribute('aria-invalid', 'true')
  })
})

describe('Start dialog: CAO did not apply the chosen model', () => {
  async function startWith(user: ReturnType<typeof userEvent.setup>, remote: boolean, honored: boolean | null) {
    // a handler returns { status, body }; a plain route value would be sent as the body itself
    const route = remote
      ? { 'POST /relays': () => ({ status: 201, body: { ...relayOk.body, model_honored: honored } }) }
      : { 'POST /sessions': () => ({ status: 201, body: { ...sessionOk.body, model_honored: honored } }) }
    const b = mockBackend({ 'GET /shelf': quiet(), 'GET /profiles': profiles, ...route })
    render(<App />)
    await screen.findAllByRole('article')
    await user.click(screen.getByRole('button', { name: 'Start session' }))
    const dlg = await screen.findByRole('dialog', { name: 'Start a session' })
    await within(dlg).findByRole('option', { name: /developer/ })
    await user.type(within(dlg).getByLabelText('Working directory (required)'), '/work')
    await user.type(within(dlg).getByLabelText('Model (optional)'), 'pinned-elsewhere')
    if (remote) {
      await user.click(within(dlg).getByRole('checkbox', { name: 'and remote control it' }))
      await user.click(within(dlg).getByRole('checkbox', { name: 'I accept this risk' }))
    }
    await user.click(within(dlg).getByRole('button', { name: 'Start' }))
    await waitFor(() => expect(b.writes()).toHaveLength(1))
    return b
  }

  it.each([false, true])('says so, keeps the notice on the page and offers no Start (remote control: %s)', async (remote) => {
    const user = userEvent.setup()
    const b = await startWith(user, remote, false)
    const dlg = await screen.findByRole('dialog', { name: 'Start a session' })
    const note = await within(dlg).findByRole('status')
    expect(note).toHaveTextContent('Session x started, but CAO did not apply the model "pinned-elsewhere"')
    expect(screen.getByTestId('live-region')).toHaveTextContent('did not apply the model "pinned-elsewhere"')
    // the session runs: no Start is left to press, and no error is shown
    expect(within(dlg).queryByRole('button', { name: 'Start' })).toBeNull()
    expect(within(dlg).queryByRole('alert')).toBeNull()
    // the footer Close (the header X has the same name and also closes)
    const closes = within(dlg).getAllByRole('button', { name: 'Close' })
    await user.click(closes[closes.length - 1])
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Start a session' })).toBeNull())
    expect(b.writes()).toHaveLength(1)
    // the notice stays on the page: nothing navigated to the chat by itself or on Close
    expect(stubState.opened).toEqual([])
  })

  it('opens the remote control chat only when the owner asks, after reading the notice', async () => {
    const user = userEvent.setup()
    await startWith(user, true, false)
    const dlg = await screen.findByRole('dialog', { name: 'Start a session' })
    await within(dlg).findByRole('status')
    expect(stubState.opened).toEqual([])
    await user.click(within(dlg).getByRole('button', { name: 'Open chat' }))
    expect(stubState.opened).toEqual([{ slotKey: 'cao-shelf-rc-aaaaaaaaaa' }])
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Start a session' })).toBeNull())
  })

  it('without a chat launcher it names the chat to open from the sidebar, and offers only Close', async () => {
    withoutChatLauncher()
    const user = userEvent.setup()
    await startWith(user, true, false)
    const dlg = await screen.findByRole('dialog', { name: 'Start a session' })
    await within(dlg).findByRole('status')
    expect(within(dlg).getByText('Open the chat "Remote control: x" from the Kiro Crew sidebar.')).toBeTruthy()
    expect(within(dlg).queryByRole('button', { name: 'Open chat' })).toBeNull()
  })

  it('a plain Start offers no Open chat', async () => {
    const user = userEvent.setup()
    await startWith(user, false, false)
    const dlg = await screen.findByRole('dialog', { name: 'Start a session' })
    await within(dlg).findByRole('status')
    expect(within(dlg).queryByRole('button', { name: 'Open chat' })).toBeNull()
    expect(within(dlg).queryByText(/from the Kiro Crew sidebar/)).toBeNull()
  })

  it.each([
    [false, true],
    [false, null],
    [true, true],
    [true, null],
  ])('closes as usual when it applied or did not say (remote control: %s, model_honored: %s)', async (remote, honored) => {
    const user = userEvent.setup()
    await startWith(user, remote, honored)
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Start a session' })).toBeNull())
  })
})

